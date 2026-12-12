"""
Scrape the documents in the manifest into the raw bucket.

Reads document_manifest.yaml (the list of every corpus URL except case law),
downloads each document, and uploads it only when its content changed. A
download that looks like an error page, a truncated file or a much smaller copy
of the stored document is reported as a failure and the stored copy is kept.
With --prune, documents whose URL was removed from the manifest are deleted
from the raw bucket. The run exits non-zero if any document failed.

Normally run through `bun run refresh`. Directly:

    python -m tools.ingestion.scrape_documents --bucket <raw-bucket> --check
    python -m tools.ingestion.scrape_documents --bucket <raw-bucket> --prune
    python -m tools.ingestion.scrape_documents --bucket <raw-bucket> --only <doc-id> --force
"""

import argparse
import hashlib
import json
import logging
import re
import time
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urlparse

import boto3
import requests
import yaml
from botocore.exceptions import ClientError

from tools.ingestion.lib import corpus

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Generic filename stems that need parent-directory disambiguation
GENERIC_STEMS = {"home", "index", "default", "main", "page"}

# News category parent path segments (used for URL-based ID construction)
NEWS_PARENT_SEGMENTS = {"cotvc-news", "assessor-news", "mfg-news"}

# Regex patterns for document ID extraction by category
STATUTE_CHAPTER_RE = re.compile(r"ch\.\s*(\d+)", re.I)
ADMIN_RULE_CHAPTER_RE = re.compile(r"ch\.\s*Tax\s*(\d+)", re.I)

# Known typos in IAAO source filenames that need correction
IAAO_TYPO_CORRECTIONS = {"responibilities": "responsibilities", "comunication": "communication"}

# Date extraction from news page URLs (supports YYYY-MM-DD and YYYYMMDD formats)
NEWS_DATE_RE = re.compile(
    r"/(?:COTVC-News|Assessor-News|MFG-News)/"
    r"(?:"
    r"(?P<y1>\d{4})-(?P<m1>\d{1,2})-(?P<d1>\d{1,2})[a-z]?"
    r"|(?P<y2>\d{4})(?P<m2>\d{2})(?P<d2>\d{2})"
    r")",
    re.I,
)

MANIFEST_PATH = Path(__file__).parent / "config" / "document_manifest.yaml"

# ---------------------------------------------------------------------------
# Module setup
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

s3 = boto3.client("s3")


# ---------------------------------------------------------------------------
# make_doc_id and helpers
# ---------------------------------------------------------------------------


def _split_camel_case(text: str) -> str:
    """Insert hyphens at CamelCase boundaries: 'StandardValuation' -> 'standard-valuation'."""
    text = re.sub(r"([a-z])([A-Z])", r"\1-\2", text)
    text = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1-\2", text)
    return text.lower()


def make_doc_id(category: str, url: str, explicit_id: str | None = None) -> str:
    """Generate a stable document ID from category and URL.

    If explicit_id is provided (from the manifest), use it directly.
    Special cases for statutes/admin_rules/wpam/iaao/uspap to produce
    clean, consistent names. Otherwise: `{category}-{filename-stem}`.
    """
    if explicit_id:
        return explicit_id

    decoded_path = unquote(urlparse(url).path)

    # Statutes: extract chapter number to produce "statutes-70"
    if category == "statutes":
        match = STATUTE_CHAPTER_RE.search(decoded_path)
        if match:
            return f"statutes-{match.group(1)}"

    # Admin rules: extract Tax chapter number to produce "admin_rules-tax-16"
    if category == "admin_rules":
        match = ADMIN_RULE_CHAPTER_RE.search(decoded_path)
        if match:
            return f"admin_rules-tax-{match.group(1)}"

    # WPAM: extract year suffix to produce "wpam-wisconsin-property-assessment-manual-2026"
    if category == "wpam":
        match = re.search(r"wpam(\d{2})", decoded_path, re.I)
        if match:
            year_short = int(match.group(1))
            full_year = 2000 + year_short if year_short < 50 else 1900 + year_short
            return f"wpam-wisconsin-property-assessment-manual-{full_year}"

    # IAAO: split CamelCase filenames and fix known typos in source URLs
    if category == "iaao":
        filename = Path(decoded_path).stem
        stem = _split_camel_case(filename)
        stem = re.sub(r"[^a-z0-9]+", "-", stem).strip("-")
        for typo, correction in IAAO_TYPO_CORRECTIONS.items():
            stem = stem.replace(typo, correction)
        return f"iaao-{stem}"

    # USPAP: third-party URLs with useless filenames — derive from path keywords
    if category == "uspap":
        match = re.search(r"uspap", decoded_path, re.I)
        if match:
            year_match = re.search(r"20\d{2}", url)
            year_suffix = f"-{year_match.group(0)}" if year_match else ""
            return f"uspap-standards{year_suffix}"

    # Generic fallback: use filename stem, with parent disambiguation if needed
    path_parts = [part for part in decoded_path.split("/") if part]
    filename = Path(decoded_path).stem
    clean_stem = re.sub(r"[^a-z0-9]+", "-", filename.lower()).strip("-")

    if clean_stem in GENERIC_STEMS and len(path_parts) >= 2:
        parent = re.sub(r"[^a-z0-9]+", "-", path_parts[-2].lower()).strip("-")
        if parent:
            return f"{category}-{parent}-{clean_stem}"

    if len(path_parts) >= 2:
        parent = re.sub(r"[^a-z0-9]+", "-", path_parts[-2].lower()).strip("-")
        if parent in NEWS_PARENT_SEGMENTS:
            return f"{category}-{parent}-{clean_stem}"

    return f"{category}-{clean_stem}"


# ---------------------------------------------------------------------------
# Network functions
# ---------------------------------------------------------------------------

HEADERS = {"User-Agent": "Mozilla/5.0 (WI-DOR-Bot/1.0)"}


def fetch(url: str, max_retries: int = 3) -> requests.Response:
    """GET with retries. Client errors other than 429 are not retried."""
    for attempt in range(max_retries):
        try:
            response = requests.get(url, headers=HEADERS, timeout=60)
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            status = getattr(exc.response, "status_code", None)
            # A missing or forbidden page will not come back on retry; rate limits might.
            if attempt == max_retries - 1 or (status and 400 <= status < 500 and status != 429):
                raise
            logger.warning("  Retry %d/%d for %s: %s", attempt + 1, max_retries, url, exc)
            time.sleep(2**attempt)
    raise RuntimeError("unreachable")


def download_file(url: str, max_retries: int = 3) -> tuple[bytes, str]:
    """Download a file. Returns (content_bytes, content_type)."""
    response = fetch(url, max_retries)
    content_type = response.headers.get("Content-Type", "application/octet-stream")
    if response.content.startswith(b"%PDF"):
        content_type = "application/pdf"
    return response.content, content_type


def html_to_text(html: str) -> str:
    """Reduce a revenue.wi.gov (SharePoint) page to its main content text."""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    content = soup.find("div", id="ctl00_PlaceHolderMain_ctl01__ControlWrapper_RichHtmlField")
    if not content:
        content = soup.find("div", class_="ms-rtestate-field")
    if not content:
        content = soup.find("main") or soup.find("article") or soup.body
    return content.get_text("\n", strip=True) if content else soup.get_text("\n", strip=True)


def scrape_html_page(url: str) -> tuple[bytes, str]:
    """Download an HTML page and return its main content as UTF-8 text.

    Some extension-less URLs serve a PDF (the Wisconsin Constitution page does).
    Those come back as the raw PDF bytes, so they are stored and chunked as a
    PDF rather than as the PDF's bytes run through an HTML parser.
    """
    response = fetch(url)
    content_type = response.headers.get("Content-Type", "")
    if "pdf" in content_type.lower() or response.content.startswith(b"%PDF"):
        return response.content, "application/pdf"
    return html_to_text(response.text).encode("utf-8"), "text/plain"


# ---------------------------------------------------------------------------
# Content checks
# ---------------------------------------------------------------------------

MIN_PDF_BYTES = 1_000
MIN_TEXT_CHARS = 200
# A download this much smaller than the stored copy is treated as a broken page.
MAX_SHRINK = 0.5
# Phrases that mark an error or maintenance page. Only checked on short pages,
# so a long document that mentions one of them is not rejected.
ERROR_PAGE_PHRASES = (
    "page not found",
    "page cannot be found",
    "404 not found",
    "under maintenance",
    "temporarily unavailable",
    "access denied",
    "sorry, something went wrong",
)
ERROR_PAGE_MAX_CHARS = 3_000


def content_problem(data: bytes, content_type: str) -> str | None:
    """Return why a download is not a usable document, or None if it is."""
    if "pdf" in content_type:
        if not data.startswith(b"%PDF"):
            return "not a PDF"
        if len(data) < MIN_PDF_BYTES:
            return f"PDF is only {len(data)} bytes"
        return None
    text = data.decode("utf-8", errors="replace")
    if len(text.strip()) < MIN_TEXT_CHARS:
        return f"page has only {len(text.strip())} characters of text"
    if len(text) <= ERROR_PAGE_MAX_CHARS:
        lowered = text.lower()
        for phrase in ERROR_PAGE_PHRASES:
            if phrase in lowered:
                return f"looks like an error page ({phrase!r})"
    return None


# ---------------------------------------------------------------------------
# S3 functions
# ---------------------------------------------------------------------------


def stored_object(bucket: str, key: str) -> dict | None:
    try:
        return s3.head_object(Bucket=bucket, Key=key)
    except ClientError as exc:
        if exc.response["Error"]["Code"] in ("404", "NoSuchKey"):
            return None
        raise


def content_changed(bucket: str, key: str, new_data: bytes, head: dict) -> bool:
    """Whether new_data differs from the stored object described by head."""
    new_hash = hashlib.md5(new_data).hexdigest()
    existing_etag = head["ETag"].strip('"')
    # Multipart uploads have ETags like "abc123-2" — can't compare MD5
    if "-" in existing_etag:
        existing_body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
        return hashlib.md5(existing_body).hexdigest() != new_hash
    return existing_etag != new_hash


def doc_key(prefix: str, doc_id: str, content_type: str) -> str:
    extension = ".pdf" if "pdf" in content_type else ".txt"
    return f"{prefix}{doc_id}/{doc_id}{extension}"


def upload_to_s3(bucket: str, key: str, data: bytes, content_type: str, metadata: dict) -> None:
    """Upload a document and its metadata sidecar, removing a copy of the other type.

    A page can switch between serving HTML and a PDF; without the cleanup the old
    file would stay beside the new one under the same doc_id.
    """
    s3.put_object(Bucket=bucket, Key=key, Body=data, ContentType=content_type)
    meta_json = json.dumps({"metadataAttributes": metadata}, indent=2).encode("utf-8")
    s3.put_object(
        Bucket=bucket, Key=f"{key}.metadata.json", Body=meta_json, ContentType="application/json"
    )
    other = _other_key(key)
    for stale in (other, f"{other}.metadata.json"):
        s3.delete_object(Bucket=bucket, Key=stale)


def _other_key(key: str) -> str:
    return key.removesuffix(".pdf") + ".txt" if key.endswith(".pdf") else key[:-4] + ".pdf"


def list_raw_documents(bucket: str, prefix: str) -> dict[str, list[str]]:
    """Return {doc_id: [keys]} for every scraped document in the raw bucket.

    Only folders holding a .pdf or .txt document count. Case law (raw/case-law/,
    managed by ingest_case_law.py) and other files such as the TID worksheet
    .xlsx forms are not listed, so they are never pruned.
    """
    folders: dict[str, list[str]] = {}
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            parts = obj["Key"].removeprefix(prefix).split("/")
            if len(parts) == 2 and parts[0] != "case-law":
                folders.setdefault(parts[0], []).append(obj["Key"])
    return {
        doc_id: keys
        for doc_id, keys in folders.items()
        if any(k.endswith((".pdf", ".txt")) for k in keys)
    }


def is_admin_ingested(bucket: str, keys: list[str]) -> bool:
    """Documents added through /admin/ingest are kept even though they are not in the manifest."""
    for key in keys:
        if key.endswith(".metadata.json"):
            body = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
            attrs = json.loads(body).get("metadataAttributes", {})
            return attrs.get("origin") == "admin-ingest"
    return False


def find_retired(bucket: str, prefix: str, manifest_ids: set[str]) -> dict[str, list[str]]:
    """Raw documents whose URL is no longer in the manifest."""
    return {
        doc_id: keys
        for doc_id, keys in list_raw_documents(bucket, prefix).items()
        if doc_id not in manifest_ids and not is_admin_ingested(bucket, keys)
    }


# ---------------------------------------------------------------------------
# Date extraction
# ---------------------------------------------------------------------------


def extract_news_date(url: str) -> str | None:
    """Return ISO date string (YYYY-MM-DD) from a news URL, or None."""
    match = NEWS_DATE_RE.search(url)
    if not match:
        return None
    if match.group("y1"):
        year, month, day = int(match.group("y1")), int(match.group("m1")), int(match.group("d1"))
    else:
        year, month, day = int(match.group("y2")), int(match.group("m2")), int(match.group("d2"))
    try:
        return date(year, month, day).isoformat()
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def load_manifest(path: Path = MANIFEST_PATH) -> dict:
    """Load the document manifest YAML."""
    with open(path) as manifest_file:
        return yaml.safe_load(manifest_file)


def manifest_entries(manifest: dict) -> list[dict]:
    """Every manifest entry as {category, config, url, doc_id, effective_date, title}."""
    entries = []
    for category, config in manifest["categories"].items():
        for entry in config["urls"]:
            item = entry if isinstance(entry, dict) else {"url": entry}
            entries.append(
                {
                    "category": category,
                    "config": config,
                    "url": item["url"],
                    "doc_id": make_doc_id(category, item["url"], item.get("doc_id")),
                    "effective_date": item.get("effective_date"),
                    "title": item.get("title"),
                }
            )
    return entries


# ---------------------------------------------------------------------------
# Per-document processing
# ---------------------------------------------------------------------------


def process_document(entry: dict, *, bucket: str, prefix: str, force: bool, check: bool) -> dict:
    """Download one manifest entry and upload it if it changed.

    Returns {"doc_id", "url", "status", "error"?}. status is one of new, changed,
    unchanged, forced or failed. With check=True nothing is uploaded.
    """
    doc_id, url = entry["doc_id"], entry["url"]
    result = {"doc_id": doc_id, "url": url}
    try:
        is_pdf = "pdf" in url.lower().split("?")[0]
        data, content_type = download_file(url) if is_pdf else scrape_html_page(url)

        problem = content_problem(data, content_type)
        if not problem and is_pdf and "pdf" not in content_type:
            problem = f"expected a PDF, got {content_type or 'no content type'}"
        key = doc_key(prefix, doc_id, content_type)
        head = stored_object(bucket, key)
        # The stored copy may be the other file type (a page that switched between
        # HTML and PDF); compare sizes against whichever copy exists.
        stored = head or stored_object(bucket, _other_key(key))
        if (
            not problem
            and stored
            and not force
            and len(data) < stored["ContentLength"] * MAX_SHRINK
        ):
            problem = (
                f"download is {len(data)} bytes, under half the stored copy "
                f"({stored['ContentLength']} bytes); pass --force to accept it"
            )
        if problem:
            return {**result, "status": "failed", "error": problem}

        metadata = build_metadata(entry)
        stored_meta = (stored_metadata(bucket, key) if head else None) or {}
        if head is None:
            status = "new"
        elif force:
            status = "forced"
        elif content_changed(bucket, key, data, head):
            status = "changed"
        elif any(stored_meta.get(k) != v for k, v in metadata.items()):
            status = "changed"  # e.g. a new source URL, title or date in the manifest
        else:
            return {**result, "status": "unchanged"}
        # Fields the manifest does not set (such as a title added by hand) are kept.
        metadata = {**stored_meta, **metadata}

        if not check:
            upload_to_s3(bucket, key, data, content_type, metadata)
        return {**result, "status": status}
    except Exception as exc:  # noqa: BLE001 - every failure is reported per document
        return {**result, "status": "failed", "error": str(exc)}


def build_metadata(entry: dict) -> dict:
    config, url = entry["config"], entry["url"]
    metadata = {
        "doc_id": entry["doc_id"],
        "source_url": url,
        "doc_type": config["doc_type"],
        "framework_id": config["framework_id"],
        "authority_level": str(config["authority_level"]),
        "category": entry["category"],
    }
    effective_date = entry["effective_date"] or extract_news_date(url)
    if effective_date:
        metadata["effective_date"] = effective_date
    # A manifest `title:` wins over the LLM-classified title at extract time
    # (extract.py reads metadata["title"] first). Use it when the PDF's
    # opening pages don't name the document (e.g. WPAM Volume 2).
    if entry["title"]:
        metadata["title"] = entry["title"]
    return metadata


def stored_metadata(bucket: str, key: str) -> dict | None:
    try:
        body = s3.get_object(Bucket=bucket, Key=f"{key}.metadata.json")["Body"].read()
    except Exception:  # noqa: BLE001 - a missing sidecar reads as "different"
        return None
    return json.loads(body).get("metadataAttributes")


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def scrape(
    bucket: str,
    *,
    prefix: str = "raw/",
    categories: list[str] | None = None,
    only: list[str] | None = None,
    force: bool = False,
    check: bool = False,
    prune: bool = False,
    allow_mass_delete: bool = False,
    sleep_seconds: float = 0.5,
    manifest_path: Path = MANIFEST_PATH,
) -> dict:
    """Scrape the manifest. Returns {"results": [...], "retired": [doc_id, ...]}.

    prune deletes retired documents (with check, only reports them). It needs the
    whole manifest, so it cannot be combined with categories or only.
    """
    if prune and (categories or only):
        raise ValueError("--prune needs the whole manifest; drop --category / --only")
    all_entries = manifest_entries(load_manifest(manifest_path))
    entries = [
        e
        for e in all_entries
        if (not categories or e["category"] in categories) and (not only or e["doc_id"] in only)
    ]
    if only and len(entries) < len(set(only)):
        missing = set(only) - {e["doc_id"] for e in entries}
        raise ValueError(f"Not in the manifest: {sorted(missing)}")

    results = []
    for i, entry in enumerate(entries, start=1):
        result = process_document(entry, bucket=bucket, prefix=prefix, force=force, check=check)
        results.append(result)
        detail = f": {result['error']}" if result.get("error") else ""
        logger.info("  [%d/%d] %s %s%s", i, len(entries), result["status"], entry["doc_id"], detail)
        if sleep_seconds > 0 and i < len(entries):
            time.sleep(sleep_seconds)

    retired: list[str] = []
    if prune:
        found = find_retired(bucket, prefix, {e["doc_id"] for e in all_entries})
        retired = sorted(found)
        if retired and not check:
            corpus.check_deletion(
                "raw documents",
                len(retired),
                len(all_entries),
                allow_mass_delete=allow_mass_delete,
            )
            for doc_id in retired:
                for key in found[doc_id]:
                    s3.delete_object(Bucket=bucket, Key=key)
        for doc_id in retired:
            logger.info("  %s %s", "retired" if not check else "would retire", doc_id)
    return {"results": results, "retired": retired}


def summarize(outcome: dict) -> dict[str, int]:
    counts = {"new": 0, "changed": 0, "forced": 0, "unchanged": 0, "failed": 0}
    for result in outcome["results"]:
        counts[result["status"]] += 1
    counts["retired"] = len(outcome["retired"])
    return counts


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(format="%(message)s", level=logging.INFO)

    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0].strip())
    parser.add_argument("--bucket", required=True, help="raw bucket name")
    parser.add_argument("--prefix", default="raw/", help="key prefix (default: raw/)")
    parser.add_argument(
        "--check", action="store_true", help="download and compare, but change nothing"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="upload even when unchanged, and accept a much smaller download",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="delete raw documents whose URL is no longer in the manifest",
    )
    parser.add_argument(
        "--allow-mass-delete",
        action="store_true",
        help="let --prune delete more documents than the safety limit",
    )
    parser.add_argument(
        "--category", action="append", default=None, help="only this category (repeatable)"
    )
    parser.add_argument(
        "--only", action="append", default=None, help="only this doc_id (repeatable)"
    )
    parser.add_argument(
        "--sleep", type=float, default=0.5, help="seconds between requests (default 0.5)"
    )
    parser.add_argument(
        "--failures-file", type=Path, help="write failed documents to this JSON file"
    )
    parser.add_argument(
        "--manifest", type=Path, default=MANIFEST_PATH, help="path to the document manifest"
    )
    args = parser.parse_args(argv)

    if args.category:
        known = set(load_manifest(args.manifest)["categories"])
        unknown = set(args.category) - known
        if unknown:
            parser.error(f"Unknown --category values: {sorted(unknown)}")

    try:
        outcome = scrape(
            args.bucket,
            prefix=args.prefix,
            categories=args.category,
            only=args.only,
            force=args.force,
            check=args.check,
            prune=args.prune,
            allow_mass_delete=args.allow_mass_delete,
            sleep_seconds=args.sleep,
            manifest_path=args.manifest,
        )
    except (ValueError, corpus.MassDeletionRefused) as exc:
        logger.error(str(exc))
        return 2

    counts = summarize(outcome)
    logger.info(
        "\n%s%s",
        "CHECK ONLY: " if args.check else "",
        ", ".join(f"{k} {v}" for k, v in counts.items()),
    )
    failed = [r for r in outcome["results"] if r["status"] == "failed"]
    if args.failures_file:
        args.failures_file.write_text(json.dumps(failed, indent=2))
    if failed:
        logger.info("\nFailed (%d):", len(failed))
        for result in failed:
            logger.info("  %s  %s\n    %s", result["doc_id"], result["url"], result["error"])
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
