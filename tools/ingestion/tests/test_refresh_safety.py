"""Safety rules of the refresh path: what counts as changed, what may be deleted,
and which downloads are rejected."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from tools.ingestion import extract, refresh, scrape_documents
from tools.ingestion.lib import corpus
from tools.ingestion.tests.fake_s3 import FakeS3

RAW, WORK = "raw-bucket", "work-bucket"
TEXT = ("Assessment notice for property owners. " * 20).encode()


# --- corpus --------------------------------------------------------------------


def test_deletion_limit_scales_with_the_corpus():
    corpus.check_deletion("docs", 25, 100)  # floor of 25
    corpus.check_deletion("docs", 100, 2000)  # 5% of 2000
    with pytest.raises(corpus.MassDeletionRefused):
        corpus.check_deletion("docs", 26, 100)
    corpus.check_deletion("docs", 90, 100, allow_mass_delete=True)


def test_source_filter_accepts_several_prefixes():
    assert corpus.matches_filter("wpam-2026", "statutes-70,wpam-")
    assert not corpus.matches_filter("news_pages-x", "statutes-70,wpam-")


# --- extract -------------------------------------------------------------------


def test_extract_selects_new_and_changed_documents_only():
    fake = FakeS3()
    fake.put_bytes(RAW, "raw/a/a.pdf", b"a")
    fake.put_bytes(RAW, "raw/b/b.pdf", b"b")
    fake.put_bytes(WORK, "extracted/a.json", b"{}")  # newer than raw a
    fake.put_bytes(WORK, "extracted/b.json", b"{}")
    fake.put_bytes(RAW, "raw/b/b.pdf", b"b2")  # b changed after extraction
    fake.put_bytes(RAW, "raw/c/c.pdf", b"c")  # c is new
    with patch.object(extract, "s3", fake):
        docs = extract.list_documents(RAW, "raw/")
        changed = extract.select_changed(docs, extract.list_extracted_times(WORK))
    assert sorted(d["doc_id"] for d in changed) == ["b", "c"]


def test_extract_counts_a_changed_sidecar_as_a_change():
    fake = FakeS3()
    fake.put_bytes(RAW, "raw/a/a.pdf", b"a")
    fake.put_bytes(WORK, "extracted/a.json", b"{}")
    fake.put_bytes(RAW, "raw/a/a.pdf.metadata.json", b"{}")  # e.g. a new manifest title
    with patch.object(extract, "s3", fake):
        docs = extract.list_documents(RAW, "raw/")
        assert extract.select_changed(docs, extract.list_extracted_times(WORK)) == docs


def test_extract_removes_caches_of_documents_gone_from_raw():
    fake = FakeS3()
    for doc_id in ("kept", "gone"):
        for folder in ("extracted", "classified", "aliases"):
            fake.put_bytes(WORK, f"{folder}/{doc_id}.json", b"{}")
    with patch.object(extract, "s3", fake):
        retired = extract.remove_retired(WORK, {"kept"}, {"kept", "gone"})
    assert retired == ["gone"]
    assert fake.keys(WORK) == ["aliases/kept.json", "classified/kept.json", "extracted/kept.json"]


def test_extract_refuses_to_remove_most_caches():
    fake = FakeS3()
    ids = {f"d{i}" for i in range(100)}
    with patch.object(extract, "s3", fake), pytest.raises(corpus.MassDeletionRefused):
        extract.remove_retired(WORK, set(), ids)


# --- scraper -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "content_type", "problem"),
    [
        (b"%PDF-1.7" + b"x" * 2000, "application/pdf", None),
        (b"<html>oops</html>" * 100, "application/pdf", "not a PDF"),
        (b"%PDF-1.7", "application/pdf", "PDF is only"),
        (TEXT, "text/plain", None),
        (b"Short page", "text/plain", "characters of text"),
        (b"We're sorry. This site is under maintenance. " * 10, "text/plain", "error page"),
        (b"page not found. " * 4000, "text/plain", None),  # long documents are not checked
    ],
)
def test_content_problem(data, content_type, problem):
    result = scrape_documents.content_problem(data, content_type)
    assert (result is None) if problem is None else (problem in result)


def _entry(doc_id="news_pages-a", url="https://www.revenue.wi.gov/a.aspx"):
    config = {"doc_type": "advisory", "framework_id": "FW-GOV-PUBS", "authority_level": 7}
    return {
        "category": "news_pages",
        "config": config,
        "url": url,
        "doc_id": doc_id,
        "effective_date": None,
        "title": None,
    }


def _process(fake, data, content_type="text/plain", **kwargs):
    with (
        patch.object(scrape_documents, "s3", fake),
        patch.object(scrape_documents, "scrape_html_page", return_value=(data, content_type)),
    ):
        return scrape_documents.process_document(
            _entry(), bucket=RAW, prefix="raw/", force=kwargs.get("force", False), check=False
        )


def test_scraper_keeps_the_stored_copy_when_the_download_shrinks():
    fake = FakeS3()
    fake.put_bytes(RAW, "raw/news_pages-a/news_pages-a.txt", TEXT * 5)
    result = _process(fake, TEXT)
    assert result["status"] == "failed" and "under half" in result["error"]
    assert fake.objects[(RAW, "raw/news_pages-a/news_pages-a.txt")] == TEXT * 5
    assert _process(fake, TEXT, force=True)["status"] == "forced"


def test_scraper_removes_the_other_file_type_when_a_page_switches_to_pdf():
    fake = FakeS3()
    fake.put_bytes(RAW, "raw/news_pages-a/news_pages-a.txt", TEXT)
    fake.put_bytes(RAW, "raw/news_pages-a/news_pages-a.txt.metadata.json", b"{}")
    result = _process(fake, b"%PDF-1.7" + b"x" * 5000, "application/pdf")
    assert result["status"] == "new"
    assert fake.keys(RAW) == [
        "raw/news_pages-a/news_pages-a.pdf",
        "raw/news_pages-a/news_pages-a.pdf.metadata.json",
    ]


def test_scraper_unchanged_and_changed():
    fake = FakeS3()
    assert _process(fake, TEXT)["status"] == "new"
    assert _process(fake, TEXT)["status"] == "unchanged"
    assert _process(fake, TEXT + b" Updated.")["status"] == "changed"


def test_prune_finds_retired_documents_but_keeps_admin_ingested_ones():
    fake = FakeS3()

    def put(doc_id, origin=None):
        attrs = {"doc_id": doc_id, **({"origin": origin} if origin else {})}
        fake.put_bytes(RAW, f"raw/{doc_id}/{doc_id}.txt", TEXT)
        meta = json.dumps({"metadataAttributes": attrs}).encode()
        fake.put_bytes(RAW, f"raw/{doc_id}/{doc_id}.txt.metadata.json", meta)

    put("news_pages-listed")
    put("news_pages-dropped")
    put("gov_publications-added", origin="admin-ingest")
    fake.put_bytes(RAW, "raw/case-law/n-w-2d/1-n-w-2d-1.txt", TEXT)
    with patch.object(scrape_documents, "s3", fake):
        retired = scrape_documents.find_retired(RAW, "raw/", {"news_pages-listed"})
    assert list(retired) == ["news_pages-dropped"]


# --- refresh -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("utc", "busy"),
    [
        (datetime(2026, 12, 14, 15, 0, tzinfo=UTC), True),  # Monday 9:00 Central
        (datetime(2026, 12, 15, 1, 0, tzinfo=UTC), False),  # Monday 19:00 Central
        (datetime(2026, 12, 12, 18, 0, tzinfo=UTC), False),  # Saturday noon Central
    ],
)
def test_business_hours_are_central_weekdays(utc, busy):
    assert refresh.in_business_hours(utc) is busy


class _Stack:
    raw_bucket, work_bucket, graph_id = RAW, WORK, "g-test"


def _run(monkeypatch, changed, retired, *, busy=False, args=()):
    calls = []
    monkeypatch.setattr(refresh, "Stack", _Stack)
    monkeypatch.setattr(refresh, "require_current_image", lambda stack: None)
    monkeypatch.setattr(refresh, "wait_for_graph", lambda gid: {"provisionedMemory": 32})
    monkeypatch.setattr(
        refresh.scrape_documents, "scrape", lambda *a, **k: {"results": [], "retired": []}
    )
    monkeypatch.setattr(refresh, "pending_changes", lambda stack: (changed, retired))
    monkeypatch.setattr(refresh, "take_backup", lambda bucket: calls.append("backup") or "b1")
    monkeypatch.setattr(refresh, "resize_graph", lambda gid, mem: calls.append(f"resize {mem}"))
    monkeypatch.setattr(refresh, "verify", lambda stack: calls.append("verify") or 0)
    monkeypatch.setattr(refresh, "in_business_hours", lambda now=None: busy)
    monkeypatch.setattr(refresh, "read_reprocess", lambda bucket: set())

    def run_task(stack, phase, env):
        calls.append(f"{phase} {env.get('DOC_IDS', '')} {env.get('START_PHASE', '')}".strip())
        return True

    monkeypatch.setattr(refresh, "run_task", run_task)
    code = refresh.main(["run", *args])
    return code, calls


def test_run_with_nothing_changed_does_nothing(monkeypatch):
    assert _run(monkeypatch, [], []) == (0, [])


def test_run_processes_only_the_changed_documents(monkeypatch):
    code, calls = _run(monkeypatch, ["a", "b"], [], busy=True)
    assert code == 0
    assert calls == ["backup", "extract a,b", "embed a,b", "load a,b", "verify"]


def test_run_with_only_removals_runs_the_cleanup_phase(monkeypatch):
    _, calls = _run(monkeypatch, [], ["gone"])
    assert calls == ["backup", "extract", "embed", "load  9", "verify"]


def test_large_run_is_a_full_load_at_full_size(monkeypatch):
    many = [f"d{i}" for i in range(refresh.TARGETED_MAX_DOCS + 1)]
    _, calls = _run(monkeypatch, many, [])
    assert calls == ["backup", "extract", "embed", "resize 128", "load", "resize 32", "verify"]


def test_large_run_refuses_business_hours(monkeypatch):
    many = [f"d{i}" for i in range(refresh.TARGETED_MAX_DOCS + 1)]
    with pytest.raises(SystemExit):
        _run(monkeypatch, many, [], busy=True)
    _, calls = _run(monkeypatch, many, [], busy=True, args=["--now"])
    assert "load" in calls


def test_graph_is_scaled_back_down_when_the_load_fails(monkeypatch):
    calls = []
    many = [f"d{i}" for i in range(refresh.TARGETED_MAX_DOCS + 1)]

    def failing_load(stack, phase, env):
        if phase == "load":
            raise SystemExit("load failed")
        return True

    monkeypatch.setattr(refresh, "run_task", failing_load)
    with pytest.raises(SystemExit):
        _run_with(monkeypatch, many, calls)
    assert calls[-1] == "resize 32"


def test_graph_stays_scaled_up_while_a_lost_load_may_still_run(monkeypatch):
    calls = []
    many = [f"d{i}" for i in range(refresh.TARGETED_MAX_DOCS + 1)]

    def lost_load(stack, phase, env):
        if phase == "load":
            raise refresh.TaskLeftRunning("t1", KeyboardInterrupt())
        return True

    monkeypatch.setattr(refresh, "run_task", lost_load)
    with pytest.raises(refresh.TaskLeftRunning):
        _run_with(monkeypatch, many, calls)
    assert calls == ["resize 128"]


def _run_with(monkeypatch, changed, calls):
    monkeypatch.setattr(refresh, "Stack", _Stack)
    monkeypatch.setattr(refresh, "require_current_image", lambda stack: None)
    monkeypatch.setattr(refresh, "wait_for_graph", lambda gid: {"provisionedMemory": 32})
    monkeypatch.setattr(
        refresh.scrape_documents, "scrape", lambda *a, **k: {"results": [], "retired": []}
    )
    monkeypatch.setattr(refresh, "pending_changes", lambda stack: (changed, []))
    monkeypatch.setattr(refresh, "take_backup", lambda bucket: "b1")
    monkeypatch.setattr(refresh, "resize_graph", lambda gid, mem: calls.append(f"resize {mem}"))
    monkeypatch.setattr(refresh, "in_business_hours", lambda now=None: False)
    monkeypatch.setattr(refresh, "read_reprocess", lambda bucket: set())
    refresh.main(["run"])


def test_scraper_rejects_html_from_a_pdf_link_and_keeps_the_pdf():
    fake = FakeS3()
    pdf = b"%PDF-1.7" + b"x" * 5000
    fake.put_bytes(RAW, "raw/statutes-70/statutes-70.pdf", pdf)
    entry = _entry("statutes-70", "https://docs.legis.wisconsin.gov/document/statutes/ch.%2070.pdf")
    with (
        patch.object(scrape_documents, "s3", fake),
        patch.object(scrape_documents, "download_file", return_value=(TEXT * 20, "text/html")),
    ):
        result = scrape_documents.process_document(
            entry, bucket=RAW, prefix="raw/", force=False, check=False
        )
    assert result["status"] == "failed" and "expected a PDF" in result["error"]
    assert fake.objects[(RAW, "raw/statutes-70/statutes-70.pdf")] == pdf


def test_scraper_updates_a_changed_manifest_field_and_keeps_extra_ones():
    fake = FakeS3()
    _process(fake, TEXT)
    key = "raw/news_pages-a/news_pages-a.txt.metadata.json"
    meta = json.loads(fake.objects[(RAW, key)])
    meta["metadataAttributes"]["title"] = "Hand-set title"
    meta["metadataAttributes"]["source_url"] = "https://old.example/a"
    fake.put_bytes(RAW, key, json.dumps(meta).encode())
    assert _process(fake, TEXT)["status"] == "changed"
    attrs = json.loads(fake.objects[(RAW, key)])["metadataAttributes"]
    assert attrs["source_url"] == "https://www.revenue.wi.gov/a.aspx"
    assert attrs["title"] == "Hand-set title"
    assert _process(fake, TEXT)["status"] == "unchanged"


def test_prune_ignores_folders_without_a_document():
    fake = FakeS3()
    fake.put_bytes(RAW, "raw/form_instructions-tidbase/form_instructions-tidbase.xlsx", b"x")
    with patch.object(scrape_documents, "s3", fake):
        assert scrape_documents.find_retired(RAW, "raw/", set()) == {}


def test_extract_sees_case_law_sidecar_changes():
    fake = FakeS3()
    fake.put_bytes(RAW, "raw/case-law/n-w-2d/1-n-w-2d-1.txt", b"opinion")
    fake.put_bytes(WORK, "extracted/case-law-1-n-w-2d-1.json", b"{}")
    fake.put_bytes(RAW, "raw/case-law/n-w-2d/1-n-w-2d-1.metadata.json", b"{}")
    with patch.object(extract, "s3", fake):
        docs = extract.list_documents(RAW, "raw/")
        assert extract.select_changed(docs, extract.list_extracted_times(WORK)) == docs


def test_doc_accepts_a_manifest_url():
    entries = [
        {
            "url": "https://www.revenue.wi.gov/documents/pb065.pdf",
            "doc_id": "gov_publications-pb065",
        }
    ]
    assert refresh.resolve_docs(
        ["https://www.revenue.wi.gov/documents/pb065.pdf", "statutes-70"], entries
    ) == ["gov_publications-pb065", "statutes-70"]
    with pytest.raises(SystemExit):
        refresh.resolve_docs(["https://example.gov/not-listed.pdf"], entries)
