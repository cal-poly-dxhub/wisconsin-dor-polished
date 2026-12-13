"""
Embed: embed every chunk with Amazon Titan Embed v2 (pipeline step 2 of 3:
extract → embed → load).

Embeds documents whose extraction is newer than their embedding (all of them
with --force), removes embeddings of documents that no longer have an
extraction, and exits non-zero if any document failed.

Usage:
    python -m tools.ingestion.embed \
        --work-bucket <work-bucket> \
        --config tools/ingestion/config/ingest_config.yaml
"""

import argparse
import hashlib
import json
import logging
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import boto3
import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "../.."))

# The enrichment policy lives in lib/aliases.py so extract.py (which GENERATES
# aliases) and this module (which USES them) apply exactly the same rules.
# Re-exported here under their historical names.
from tools.ingestion.lib import corpus
from tools.ingestion.lib.aliases import (
    ENRICH_EXCLUDE_DOC_TYPES,
    ENRICH_EXCLUDE_HEADING_PATTERNS,  # noqa: F401 — re-exported for callers/tests
    EnrichPolicy,  # noqa: F401 — re-exported for callers/tests
    compose_embed_input,
    policy_from_config,
    superseded_wpam_doc_ids,  # noqa: F401 — re-exported for callers/tests
)
from tools.ingestion.lib.aliases import as_policy as _as_policy

EMBED_INPUT_MODES = ("plain", "enriched")

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

s3 = boto3.client("s3")
bedrock = boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "us-east-1"))


def load_config(config_path: str) -> dict:
    with open(config_path) as f:
        return yaml.safe_load(f)


def embed_text(
    text: str, model_id: str, dimension: int = 1024, max_retries: int = 6
) -> list[float]:
    """Embed text using Titan Embed v2 with exponential backoff."""
    truncated = text[:8000]

    body = json.dumps(
        {
            "inputText": truncated,
            "dimensions": dimension,
            "normalize": True,
        }
    )

    for attempt in range(max_retries):
        try:
            response = bedrock.invoke_model(
                modelId=model_id,
                body=body,
                contentType="application/json",
                accept="application/json",
            )
            result = json.loads(response["body"].read())
            return result["embedding"]
        except Exception as e:
            if attempt == max_retries - 1:
                raise
            wait = min(30, 2**attempt)
            logger.warning(f"Embed retry {attempt + 1}/{max_retries}: {e}, waiting {wait}s")
            time.sleep(wait)

    raise RuntimeError("unreachable")


def extracted_key(doc_id: str, cache_prefix: str = "") -> str:
    return f"{cache_prefix}extracted/{doc_id}.json"


def embedded_key(doc_id: str, cache_prefix: str = "") -> str:
    return f"{cache_prefix}embedded/{doc_id}.json"


def load_extracted_docs(work_bucket: str, cache_prefix: str = "") -> list[dict]:
    """Load all extracted document JSONs from the work bucket in parallel."""
    keys: list[str] = []
    prefix = f"{cache_prefix}extracted/"
    manifest = f"{prefix}manifest.json"
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=work_bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.endswith(".json") and key != manifest:
                keys.append(key)
    logger.info(f"Found {len(keys)} extracted JSONs under '{prefix}'; downloading in parallel...")

    def fetch(key: str) -> dict:
        return json.loads(s3.get_object(Bucket=work_bucket, Key=key)["Body"].read())

    docs: list[dict] = []
    with ThreadPoolExecutor(max_workers=32) as pool:
        for i, doc in enumerate(pool.map(fetch, keys), start=1):
            docs.append(doc)
            if i % 500 == 0 or i == len(keys):
                logger.info(f"  Loaded {i}/{len(keys)} extracted JSONs")
    return docs


def chunk_embed_input(
    doc: dict, chunk: dict, embed_input: str, exclude_doc_types=ENRICH_EXCLUDE_DOC_TYPES
) -> str:
    """The string sent to Titan for one chunk.

    ``plain``    → chunk["text"] exactly as before.
    ``enriched`` → title/heading header + gold queries + generated questions +
                   aliases, then the chunk text (see lib/aliases.compose_embed_input),
                   except for doc types in ``exclude_doc_types`` (plain).
    The stored chunk text is never modified.
    """
    if embed_input == "enriched" and _as_policy(exclude_doc_types).chunk_enriched(doc, chunk):
        return compose_embed_input(doc, chunk, chunk.get("aliases"), chunk.get("gold_queries", []))
    return chunk["text"]


def embed_chunks(
    doc: dict,
    model_id: str,
    dimension: int,
    embed_input: str = "plain",
    exclude_doc_types=ENRICH_EXCLUDE_DOC_TYPES,
) -> dict:
    """Embed all chunks for a single document.

    Case-law opinions with extracted text are embedded chunk-by-chunk like the
    rest of the corpus. Cases without opinion text have no chunks and are not
    embedded.

    Records ``doc["embed_input_mode"]`` and per-chunk ``embed_input_chars`` for
    provenance. Only chunks are embedded: nothing reads a document-level vector
    (load.py Phase 8 upserts chunk vectors only).
    """
    doc_id = doc["doc_id"]
    chunks = doc.get("chunks", [])
    if embed_input not in EMBED_INPUT_MODES:
        raise ValueError(f"embed_input must be one of {EMBED_INPUT_MODES}, got {embed_input!r}")

    if doc.get("doc_type") == "case_law" and not chunks:
        return doc

    effective = (
        "plain"
        if embed_input == "enriched" and not _as_policy(exclude_doc_types).doc_enriched(doc)
        else embed_input
    )
    doc["embed_input_mode"] = effective
    for i, chunk in enumerate(chunks):
        text = chunk_embed_input(doc, chunk, embed_input, exclude_doc_types)
        chunk["embed_input_chars"] = len(text)
        chunk["embedding"] = embed_text(text, model_id, dimension)
        if (i + 1) % 50 == 0:
            logger.info(f"  {doc_id}: embedded {i + 1}/{len(chunks)} chunks")

    return doc


def _effective_mode(doc: dict, embed_input: str, policy) -> str:
    return (
        "plain"
        if embed_input == "enriched" and not _as_policy(policy).doc_enriched(doc)
        else embed_input
    )


def chunk_fingerprints(
    doc: dict, embed_input: str = "plain", exclude_doc_types=ENRICH_EXCLUDE_DOC_TYPES
) -> list[str]:
    """sha256 of the exact string Titan would receive for each chunk.

    In ``plain`` mode this is the sha256 of ``chunk["text"]``. In ``enriched``
    mode the header/aliases/gold queries are part of the input, so a changed
    alias (or title, via the header) correctly reads as "vector would move".
    """
    return [
        hashlib.sha256(
            chunk_embed_input(doc, chunk, embed_input, exclude_doc_types).encode("utf-8")
        ).hexdigest()
        for chunk in doc.get("chunks", [])
    ]


def try_metadata_refresh(
    extracted: dict,
    embedded: dict | None,
    embed_input: str = "plain",
    exclude_doc_types=ENRICH_EXCLUDE_DOC_TYPES,
) -> dict | None:
    """Metadata-only refresh for changed docs: reuse existing vectors when nothing
    that feeds Titan changed.

    Returns a new embedded doc (the EXTRACTED doc — fresh title/summary/citation/
    source_url/... — with the existing per-chunk ``embedding`` /
    ``embed_input_chars`` copied over) when:
      - an embedded copy exists,
      - chunk count matches,
      - every chunk's embed input (see ``chunk_fingerprints``) is identical,
      - every embedded chunk actually carries an embedding,
      - the embedded copy was produced in the same effective embed-input mode.
    Returns None otherwise → caller falls through to a full re-embed.

    Rationale: ``embedded/{doc_id}.json`` is only rewritten on re-embed, so
    extract-time metadata fixes never propagated and the graph regressed on
    case-law titles 4x. This lets a routine embed flush those fixes for the
    price of two S3 calls per doc instead of a Titan call per chunk.
    """
    if not embedded:
        return None
    ext_chunks = extracted.get("chunks", [])
    emb_chunks = embedded.get("chunks", [])
    if len(ext_chunks) != len(emb_chunks):
        return None
    if _effective_mode(extracted, embed_input, exclude_doc_types) != embedded.get(
        "embed_input_mode", "plain"
    ):
        return None
    if ext_chunks:
        # Embeddings are compared on the stored chunk (its text + aliases), so
        # the old fingerprint is computed over the embedded copy with the OLD
        # title in the header — a title change under enriched mode therefore
        # forces a re-embed, which is the correct outcome (the vector moves).
        if chunk_fingerprints(extracted, embed_input, exclude_doc_types) != chunk_fingerprints(
            embedded, embed_input, exclude_doc_types
        ):
            return None
        if any(not c.get("embedding") for c in emb_chunks):
            return None
    elif extracted.get("doc_type") == "case_law":
        # Chunk-less case-law stubs are never embedded; embed_chunks() returns
        # them unchanged, so the refreshed copy is simply the extracted doc.
        return dict(extracted)

    refreshed = dict(extracted)
    refreshed["chunks"] = [
        {**ext, "embedding": emb["embedding"], "embed_input_chars": emb.get("embed_input_chars")}
        for ext, emb in zip(ext_chunks, emb_chunks, strict=True)
    ]
    refreshed["embed_input_mode"] = embedded.get("embed_input_mode", "plain")
    return refreshed


def refresh_metadata_only(
    work_bucket: str,
    cache_prefix: str,
    stale_docs: list[dict],
    embed_input: str = "plain",
    exclude_doc_types=ENRICH_EXCLUDE_DOC_TYPES,
    max_workers: int = 16,
) -> tuple[list[dict], int]:
    """Apply ``try_metadata_refresh`` to every stale doc.

    Docs whose vectors could be reused are rewritten to ``embedded/`` with the
    fresh metadata and dropped from the returned list; the rest are returned
    for a full re-embed. Returns ``(docs_still_needing_embed, refreshed_count)``.
    """

    def _fetch_embedded(doc: dict) -> dict | None:
        try:
            body = s3.get_object(Bucket=work_bucket, Key=embedded_key(doc["doc_id"], cache_prefix))[
                "Body"
            ].read()
        except Exception as e:  # noqa: BLE001 — missing embedded copy → full embed
            if "NoSuchKey" in type(e).__name__ or "NoSuchKey" in str(e) or "404" in str(e):
                return None
            raise
        return json.loads(body)

    remaining: list[dict] = []
    refreshed_count = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for doc, embedded in zip(stale_docs, pool.map(_fetch_embedded, stale_docs), strict=True):
            refreshed = try_metadata_refresh(doc, embedded, embed_input, exclude_doc_types)
            if refreshed is None:
                remaining.append(doc)
                continue
            s3.put_object(
                Bucket=work_bucket,
                Key=embedded_key(doc["doc_id"], cache_prefix),
                Body=json.dumps(refreshed, default=str).encode("utf-8"),
                ContentType="application/json",
            )
            refreshed_count += 1
            if refreshed.get("title") != (embedded or {}).get("title"):
                logger.info(
                    f"  metadata refresh {doc['doc_id']}: title "
                    f"{(embedded or {}).get('title')!r} -> {refreshed.get('title')!r}"
                )
    return remaining, refreshed_count


def list_times(bucket: str, prefix: str) -> dict:
    """Return {doc_id: LastModified} for every ``{prefix}{doc_id}.json``."""
    times = {}
    manifest = f"{prefix}manifest.json"
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            if key.endswith(".json") and key != manifest:
                times[key.removeprefix(prefix).removesuffix(".json")] = obj["LastModified"]
    return times


def list_already_embedded(bucket: str, cache_prefix: str = "") -> set[str]:
    """Return set of doc_ids that already have embedding output in the work bucket."""
    return set(list_times(bucket, f"{cache_prefix}embedded/"))


def main():
    parser = argparse.ArgumentParser(description="Embed documents and chunks for GraphRAG")
    parser.add_argument("--work-bucket", required=True)
    parser.add_argument("--config", default="tools/ingestion/config/ingest_config.yaml")
    parser.add_argument("--max-workers", type=int, default=5)
    parser.add_argument(
        "--cache-prefix",
        default="",
        help="Prefix for every work-bucket key (extracted/, embedded/). "
        "e.g. 'staging/' reads staging/extracted/ and writes staging/embedded/.",
    )
    parser.add_argument(
        "--embed-input",
        choices=EMBED_INPUT_MODES,
        default=None,
        help="What to send to Titan per chunk: 'plain' (chunk text, default) or 'enriched' "
        "(title/heading + gold queries + generated questions + aliases + chunk text). "
        "Falls back to config alias_enrichment.embed_input, then 'plain'.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-embed every selected document. By default only documents whose extraction "
        "is newer than their embedding are processed.",
    )
    parser.add_argument(
        "--doc-ids",
        default="",
        help="Only these doc_ids (comma-separated, exact match).",
    )
    parser.add_argument(
        "--allow-mass-delete",
        action="store_true",
        help="Allow removing more stale embeddings than the safety limit.",
    )
    parser.add_argument(
        "--source-filter",
        default="",
        help="Only embed doc_ids starting with this prefix, or one of several comma-separated prefixes (e.g., 'wpam-' to re-embed WPAM only).",
    )
    parser.add_argument(
        "--no-metadata-refresh",
        action="store_true",
        help="Always re-embed changed docs, even when only document metadata "
        "changed (default reuses the existing vectors when every chunk's embed input is "
        "byte-identical and just rewrites embedded/ with the fresh metadata).",
    )
    args = parser.parse_args()

    config = load_config(args.config)
    model_id = config.get("bedrock_embed_model", "amazon.titan-embed-text-v2:0")
    dimension = config.get("embed_dimension", 1024)
    embed_input = args.embed_input or (config.get("alias_enrichment") or {}).get(
        "embed_input", "plain"
    )
    if embed_input not in EMBED_INPUT_MODES:
        parser.error(f"alias_enrichment.embed_input must be one of {EMBED_INPUT_MODES}")
    cache_prefix = args.cache_prefix

    docs = load_extracted_docs(args.work_bucket, cache_prefix)
    # Enrichment policy is computed over the FULL corpus (before --source-filter)
    # so 'latest WPAM edition' is the real latest, not the latest in the subset.
    exclude_doc_types = policy_from_config(config, docs)
    logger.info(
        f"Embed input mode: {embed_input}; cache prefix: '{cache_prefix}'; "
        f"enrichment include doc types: {sorted(exclude_doc_types.include_doc_types or [])} "
        f"(empty = all); excluded: {sorted(exclude_doc_types.exclude_doc_types)}; "
        f"superseded WPAM editions excluded: {len(exclude_doc_types.exclude_doc_ids)}; "
        f"heading exclusions: {len(exclude_doc_types._heading_re)}"
    )
    logger.info(f"Loaded {len(docs)} extracted documents")

    if args.source_filter:
        before = len(docs)
        docs = [d for d in docs if corpus.matches_filter(d["doc_id"], args.source_filter)]
        logger.info(f"Source filter '{args.source_filter}': {before} → {len(docs)} documents")
    if args.doc_ids:
        wanted = set(args.doc_ids.split(","))
        docs = [d for d in docs if d["doc_id"] in wanted]
        logger.info(f"Doc ids: {len(docs)} of {len(wanted)} found in extracted/")

    losers = corpus.load_dedup_losers(s3, args.work_bucket, cache_prefix)
    if losers:
        before = len(docs)
        docs = [d for d in docs if d["doc_id"] not in losers]
        logger.info(f"Skipping {before - len(docs)} dedup losers")

    if not args.force:
        ext_times = list_times(args.work_bucket, f"{cache_prefix}extracted/")
        emb_times = list_times(args.work_bucket, f"{cache_prefix}embedded/")
        stale = [
            d
            for d in docs
            if d["doc_id"] not in emb_times
            or ext_times.get(d["doc_id"], emb_times[d["doc_id"]]) > emb_times[d["doc_id"]]
        ]
        logger.info(f"{len(stale)} of {len(docs)} documents have new or changed extractions")
        if not args.no_metadata_refresh:
            stale, metadata_refreshed = refresh_metadata_only(
                args.work_bucket, cache_prefix, stale, embed_input, exclude_doc_types
            )
            logger.info(
                f"metadata_refreshed={metadata_refreshed} (vectors reused, no Titan "
                f"calls); {len(stale)} documents still need a full re-embed"
            )
        docs = stale

    total_chunks = sum(len(d.get("chunks", [])) for d in docs)
    logger.info(f"Total chunks to embed: {total_chunks}")

    embedded_count = 0
    failed: list[str] = []
    with ThreadPoolExecutor(max_workers=args.max_workers) as executor:
        futures = {
            executor.submit(
                embed_chunks, doc, model_id, dimension, embed_input, exclude_doc_types
            ): doc["doc_id"]
            for doc in docs
        }
        for future in as_completed(futures):
            doc_id = futures[future]
            try:
                result = future.result()
                n_chunks = len(result.get("chunks", []))
                embedded_count += n_chunks

                cache_key = embedded_key(result["doc_id"], cache_prefix)
                s3.put_object(
                    Bucket=args.work_bucket,
                    Key=cache_key,
                    Body=json.dumps(result, default=str).encode("utf-8"),
                    ContentType="application/json",
                )
                logger.info(
                    f"Embedded {doc_id}: {n_chunks} chunks ({embedded_count}/{total_chunks} total)"
                )

            except Exception as e:
                logger.error(f"FAILED embedding {doc_id}: {e}", exc_info=True)
                failed.append(doc_id)

    logger.info(f"Embedding complete: {embedded_count}/{total_chunks} chunks embedded")

    # GC: delete embedded files not present in the extracted set.
    # The extracted/ prefix is the authoritative document set; anything in
    # embedded/ that doesn't have a matching extracted/ record is stale.
    extracted_ids = set(list_times(args.work_bucket, f"{cache_prefix}extracted/"))
    embedded_ids = list_already_embedded(args.work_bucket, cache_prefix)
    stale_ids = embedded_ids - extracted_ids
    if stale_ids:
        corpus.check_deletion(
            "embedded documents",
            len(stale_ids),
            len(embedded_ids),
            allow_mass_delete=args.allow_mass_delete,
        )
        logger.info(f"GC: removing {len(stale_ids)} stale embedded files (not in extracted set)")
        for doc_id in sorted(stale_ids):
            s3.delete_object(Bucket=args.work_bucket, Key=embedded_key(doc_id, cache_prefix))
        logger.info(f"GC: deleted {len(stale_ids)} stale embedded files")
    else:
        logger.info("GC: no stale embedded files found")

    if failed:
        logger.error(f"FAILED ({len(failed)}): {sorted(failed)}")
        sys.exit(corpus.EXIT_SOME_FAILED)


if __name__ == "__main__":
    main()
