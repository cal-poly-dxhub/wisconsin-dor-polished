"""Extract Q/A pairs from Wisconsin DOR SharePoint FAQ pages and upload
them to the Bedrock FAQ knowledge base bucket.

The agentic retrieval Lambda seeds every query with a faq_search against this
KB (backend/lambdas/agentic_retrieval/faq.py) before its tool loop runs, and a
FAQ that scores at or above FAQ_SCORE_THRESHOLD (0.70) is shown as a source
card. So common questions are best served by keeping the SharePoint content in
the KB, split into single-Q/A files matching the existing bucket format.

Reads the FAQ bucket and FAQ URL table from the deployed stack's outputs
(STACK_NAME, default WisconsinBotGraphRAG; AWS_REGION, default us-east-1),
uploads only questions the bucket does not already have, records each
question's source page in the FAQ URL table, then re-indexes the knowledge base.

Usage:
    # Preview what would be added
    uv run python tools/ingestion/ops/extract_faq_qa_pairs.py --dry-run

    # Add new FAQs and re-index
    uv run python tools/ingestion/ops/extract_faq_qa_pairs.py
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from collections.abc import Iterable
from pathlib import Path

import boto3
import requests
from bs4 import BeautifulSoup, NavigableString, Tag

# Ensure the repo root is importable when run directly, regardless of CWD.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from tools.ingestion.lib.faq_url_map import normalize_question  # noqa: E402
from tools.stack_setup import (  # noqa: E402
    open_faq_url_table,
    region,
    require_outputs,
    sync_faq_knowledge_base,
)

logger = logging.getLogger(__name__)

FAQ_URLS = [
    "https://www.revenue.wi.gov/Pages/FAQS/slf-agfores6.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-agfores2.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-agforest.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-agfores3.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-agfores5.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-agfores4.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-aar.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-bor5.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-bor.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-bor3.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-bor4.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-bor2.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-lottcr.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-fdolcred.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-ptrecred.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-slevytcr.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-useassmt.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-usevalue.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-chargebk.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-finrep.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-ead.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-excmptraid.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-levy.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-newconst.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/Act-12-Personal-Property-Aid.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-ppaid.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-wirmtxrpt.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-soa.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-sot.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-nmomittx.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-taxempt.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tiw.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-telco.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-setsh.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-waste.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-pp-exemption.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-allocation-amendments.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-annexations.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-audreport.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-basevalue.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-creation.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-devagree.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-extensions.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-general.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-jrboard.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-money.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-muniown.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-overlaps.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-parcels.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-projexp.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-projplan.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-pubnotif.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-taxincre.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-audterm.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-amends.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-tid-sect-6023.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-vallimit.aspx",
    "https://www.revenue.wi.gov/Pages/FAQS/slf-tif-internal.aspx",
]

USER_AGENT = "Mozilla/5.0 (WI-DOR-Bot/1.0)"
MAIN_DIV_ID = "ctl00_PlaceHolderMain_ctl01__ControlWrapper_RichHtmlField"

# Filename slug: drop non-word chars, cap at 100 chars, match existing `qa_N_slug`
_SLUG_DROP = re.compile(r"[^A-Za-z0-9]+")
_MAX_SLUG_LEN = 100


def _clean(text: str) -> str:
    """Collapse SharePoint zero-width/nbsp noise and whitespace runs."""
    cleaned = text.replace("​", "").replace(" ", " ").replace("﻿", "")
    return re.sub(r"\s+", " ", cleaned).strip()


def _slugify(question: str) -> str:
    slug = _SLUG_DROP.sub("_", question).strip("_")
    return slug[:_MAX_SLUG_LEN]


def extract_qa_pairs(html: str) -> list[tuple[str, str]]:
    """Extract (question, answer) pairs from a SharePoint FAQ page.

    Algorithm: anchor positions in the DOM (`<a name="qN">`) mark each
    question block. The first `<strong>` inside an anchor's slot is the
    question; remaining text until the next anchor is the answer. This
    handles both `<ol class="listLinks">`-wrapped pages and loosely nested
    `<ol>` structures (e.g., slf-agforest.aspx).
    """
    soup = BeautifulSoup(html, "html.parser")
    main = soup.find("div", id=MAIN_DIV_ID)
    if not main:
        return []

    # Flatten DOM to a list of descendants in document order. Using the
    # list index as a position key is simpler than comparing sourceline/
    # sourcepos tuples, which bs4 doesn't always populate reliably.
    nodes = list(main.descendants)

    # <hr/> separates the TOC (before) from the answer region (after). On
    # the rare page without one, fall through and process the whole div.
    hr_idx = next(
        (i for i, n in enumerate(nodes) if isinstance(n, Tag) and n.name == "hr"),
        -1,
    )
    answer_start = hr_idx + 1 if hr_idx >= 0 else 0
    answer_nodes = nodes[answer_start:]

    anchor_positions = [
        (i, n)
        for i, n in enumerate(answer_nodes)
        if isinstance(n, Tag) and n.name == "a" and n.has_attr("name")
    ]

    pairs: list[tuple[str, str]] = []
    for idx, (start_i, _anchor) in enumerate(anchor_positions):
        end_i = (
            anchor_positions[idx + 1][0] if idx + 1 < len(anchor_positions) else len(answer_nodes)
        )
        slot = answer_nodes[start_i + 1 : end_i]

        # First <strong> in the slot is the question.
        strong_idx = next(
            (j for j, n in enumerate(slot) if isinstance(n, Tag) and n.name == "strong"),
            None,
        )
        if strong_idx is None:
            continue

        strong_tag = slot[strong_idx]
        question = _clean(strong_tag.get_text(" ", strip=True))
        if len(question) < 5:
            continue

        # Answer: every NavigableString after the strong, excluding text
        # that's a descendant of the strong tag (which is the question
        # itself; we don't want it duplicated into the answer).
        strong_descendants = {id(x) for x in strong_tag.descendants}
        answer_parts = [
            str(n)
            for n in slot[strong_idx + 1 :]
            if isinstance(n, NavigableString) and id(n) not in strong_descendants
        ]
        answer = _clean(" ".join(answer_parts))

        if len(answer) >= 10:
            pairs.append((question, answer))

    # Dedup by normalized question. Some pages have multiple anchors
    # pointing at the same question block (TOC anchor vs answer anchor).
    seen: set[str] = set()
    unique: list[tuple[str, str]] = []
    for q, a in pairs:
        key = q.lower().rstrip("?.").strip()
        if key not in seen:
            seen.add(key)
            unique.append((q, a))
    return unique


def fetch_page(url: str) -> str:
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=60)
    resp.raise_for_status()
    return resp.text


def format_qa_file(question: str, answer: str) -> str:
    """Match the existing wis-faq-bucket format exactly: two lines, no trailing newline."""
    return f"Q: {question}\nA: {answer}\n"


def iter_qa_records(urls: Iterable[str], sleep_seconds: float) -> list[tuple[str, str, str]]:
    """Return a list of (source_url, question, answer) triples."""
    records: list[tuple[str, str, str]] = []
    total_urls = len(list(urls)) if isinstance(urls, list) else None
    for i, url in enumerate(urls, start=1):
        prefix = f"[{i}/{total_urls}]" if total_urls else f"[{i}]"
        try:
            html = fetch_page(url)
        except requests.RequestException as e:
            logger.warning(f"{prefix} FETCH FAILED {url}: {e}")
            continue
        pairs = extract_qa_pairs(html)
        logger.info(f"{prefix} {url} -> {len(pairs)} Q/A pairs")
        for q, a in pairs:
            records.append((url, q, a))
        if sleep_seconds > 0:
            time.sleep(sleep_seconds)
    return records


def scan_faq_bucket(bucket: str) -> tuple[set[str], int]:
    """Return the filename slugs already in the FAQ bucket and the highest file number."""
    client = boto3.client("s3", region_name=region())
    paginator = client.get_paginator("list_objects_v2")
    slugs: set[str] = set()
    max_id = 0
    for page in paginator.paginate(Bucket=bucket):
        for obj in page.get("Contents", []):
            name = Path(obj["Key"]).stem  # e.g. qa_457_How_to_file_objection
            # Strip the leading `qa_N_` or `faq_N_` prefix to compare slug portion
            m = re.match(r"^(qa|faq)_(\d+)(?:_(.*))?$", name)
            if not m:
                continue
            max_id = max(max_id, int(m.group(2)))
            if m.group(3):
                slugs.add(m.group(3))
    return slugs, max_id


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--dry-run", action="store_true", help="Print without uploading")
    parser.add_argument("--sleep", type=float, default=0.5, help="Seconds between fetches")
    parser.add_argument("--limit", type=int, default=None, help="Process only first N URLs (debug)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    logging.basicConfig(level=args.log_level, format="%(asctime)s %(levelname)s %(message)s")

    outputs = require_outputs("GraphRAGFaqBucketName", "GraphRAGFaqUrlTableName")
    bucket = outputs["GraphRAGFaqBucketName"]

    urls = FAQ_URLS[: args.limit] if args.limit else FAQ_URLS
    logger.info(f"Processing {len(urls)} FAQ pages")

    records = iter_qa_records(urls, sleep_seconds=args.sleep)
    logger.info(f"Extracted {len(records)} total Q/A pairs")

    existing, max_id = scan_faq_bucket(bucket)
    records = [(url, q, a) for url, q, a in records if _slugify(q) not in existing]
    logger.info(f"{len(records)} new questions ({len(existing)} already in s3://{bucket})")
    if not records:
        return 0

    s3 = boto3.client("s3", region_name=region())
    faq_url_table = open_faq_url_table(outputs)
    next_id = max_id + 1
    for source_url, q, a in records:
        key = f"qa_{next_id}_{_slugify(q)}.txt"
        body = format_qa_file(q, a)
        if args.dry_run:
            print(f"[DRY] {key}  <- {source_url}")
            print(f"       Q: {q[:90]}")
            print(f"       A: {a[:150]}")
        else:
            s3.put_object(
                Bucket=bucket, Key=key, Body=body.encode("utf-8"), ContentType="text/plain"
            )
            faq_url_table.put_item(
                Item={"normalized_question": normalize_question(q), "source_url": source_url}
            )
            logger.info(f"uploaded s3://{bucket}/{key} ({len(body)} bytes)")
        next_id += 1

    if args.dry_run:
        logger.info(f"DRY RUN: {len(records)} files would be added")
        return 0
    logger.info(f"Added {len(records)} files")
    sync_faq_knowledge_base()
    return 0


if __name__ == "__main__":
    sys.exit(main())
