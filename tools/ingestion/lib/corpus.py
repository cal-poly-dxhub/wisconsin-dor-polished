"""Corpus-wide rules shared by the extract, embed and load phases.

Each phase mirrors deletions from the one before it: a document removed from the
raw bucket loses its extract caches, then its embeddings, then its graph node.
``check_deletion`` stops any of those sweeps from removing a large share of the
corpus at once, which would mean a listing failed or a bucket was emptied by
mistake rather than that documents were retired.
"""

from __future__ import annotations

import json
import logging

logger = logging.getLogger(__name__)

# A sweep may remove at most this many documents, or this share of the corpus,
# whichever is larger, unless the caller passes allow_mass_delete.
MAX_DELETE_COUNT = 25
MAX_DELETE_SHARE = 0.05


# Exit code of extract and embed when some documents failed but the rest were
# processed. A crash exits 1. The refresh CLI continues past this code and reports
# the failures at the end.
EXIT_SOME_FAILED = 3


class MassDeletionRefused(RuntimeError):
    """A sweep would delete more documents than check_deletion allows."""


def check_deletion(
    what: str, to_delete: int, total: int, *, allow_mass_delete: bool = False
) -> None:
    limit = max(MAX_DELETE_COUNT, int(total * MAX_DELETE_SHARE))
    if to_delete > limit and not allow_mass_delete:
        raise MassDeletionRefused(
            f"Refusing to delete {to_delete} of {total} {what} (limit {limit}). "
            "If that many documents really were retired, re-run with --allow-mass-delete."
        )


def losers_key(cache_prefix: str = "") -> str:
    """Doc ids a dedup pass removed; they must never be extracted, embedded or loaded."""
    return f"{cache_prefix}dedup/losers.json"


def load_dedup_losers(s3, work_bucket: str, cache_prefix: str = "") -> set[str]:
    """Read the dedup loser ids. A missing file means there are none.

    The file is ``{"losers": {doc_id: {...}}}`` or a bare list of ids.
    """
    try:
        body = s3.get_object(Bucket=work_bucket, Key=losers_key(cache_prefix))["Body"].read()
    except Exception as e:  # noqa: BLE001 - NoSuchKey shapes differ across clients and fakes
        if "NoSuchKey" in type(e).__name__ or "NoSuchKey" in str(e) or "404" in str(e):
            return set()
        raise
    data = json.loads(body)
    losers = data.get("losers", data) if isinstance(data, dict) else data
    return set(losers.keys()) if isinstance(losers, dict) else set(losers)


def matches_filter(doc_id: str, source_filter: str) -> bool:
    """--source-filter: a doc-id prefix, or several separated by commas."""
    return doc_id.startswith(tuple(p for p in source_filter.split(",") if p))
