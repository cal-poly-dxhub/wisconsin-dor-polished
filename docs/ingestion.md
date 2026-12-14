# Ingestion

The ingestion pipeline turns the public source documents into the Neptune Analytics
graph the chatbot searches: it downloads the sources into the raw bucket, splits and
classifies them, embeds every chunk, and writes documents, chunks, citation edges and
vectors into the graph. The routine operator procedure is in
[Updating the knowledge base](update-knowledge-base.md); this page describes how each
step works, for changing or debugging it.

## Pipeline

| Step | Code | Runs | Reads | Writes |
| --- | --- | --- | --- | --- |
| Scrape | `scrape_documents.py` | locally, inside `bun run refresh` | `config/document_manifest.yaml`, source URLs | raw bucket `raw/` |
| Case law | `ingest_case_law.py` | locally, by hand | statute PDFs in `raw/`, CourtListener | raw bucket `raw/case-law/` |
| Extract | `extract.py` + `chunking/` | Fargate | `raw/` | work bucket `classified/`, `extracted/`, `aliases/` |
| Embed | `embed.py` | Fargate | `extracted/` | `embedded/` |
| Load | `load.py` | Fargate | `embedded/`, `extracted/` | the graph |

All paths are under `tools/ingestion/`. The TID worksheets, the decision flowcharts and
the FAQ knowledge base are built by separate local scripts and never enter the graph
(see [Content outside the graph](#content-outside-the-graph)).

Extract, embed and load each process only what changed since the previous run, and
each mirrors deletions from the step before it: a document removed from the raw bucket
loses its extract caches, then its embedding, then its graph node.

## Storage layout

Bucket names come from the root stack outputs `GraphRAGRawBucketName` and
`GraphRAGWorkBucketName`:

```bash
aws cloudformation describe-stacks --stack-name WisconsinBotGraphRAG \
  --query "Stacks[0].Outputs"
```

Raw bucket:

| Key | Content |
| --- | --- |
| `raw/<doc-id>/<doc-id>.pdf` or `.txt` | One source document. Web pages are stored as their extracted text. |
| `raw/<doc-id>/<doc-id>.<pdf\|txt>.metadata.json` | Sidecar `{"metadataAttributes": {...}}`: `doc_id`, `source_url`, `doc_type`, `framework_id`, `authority_level`, `category`, optional `effective_date`, `title`, `origin` |
| `raw/case-law/<reporter>/<slug>.txt` | Full opinion text from CourtListener |
| `raw/case-law/<reporter>/<slug>.json` | Stub for a case with no opinion text |
| `raw/case-law/<reporter>/<slug>.metadata.json` | Case metadata, including `citation`, `case_name`, `citing_statutes` |
| `raw/form_instructions-<name>/form_instructions-<name>.xlsx` | Optional stored copy of a TID worksheet form |
| `worksheets/<worksheet-id>.json` | TID worksheet sidecars |
| `flowcharts/<flowchart-id>.json` | Decision flowchart sidecars |

A case-law document's id is `case-law-<slug>`; every other document's id is its folder
name under `raw/`.

Work bucket:

| Key | Written by | Content |
| --- | --- | --- |
| `classified/<doc-id>.json` | extract | Cached LLM classification (title, doc type, summary, statute and rule references) |
| `extracted/<doc-id>.json` | extract | Document metadata and its chunks with text, pages, headings, references and aliases. This prefix is the authoritative document set. |
| `aliases/<doc-id>.json` | extract | Generated aliases keyed by a hash of chunk text |
| `embedded/<doc-id>.json` | embed | The extracted document plus one 1024-dimension vector per chunk |
| `dedup/losers.json` | by hand | Document ids that must never be extracted, embedded or loaded |
| `backups/<YYYY-MM-DD-HHMM>/...` | refresh | Copies of the five cache prefixes above |
| `refresh/reprocess.json` | refresh rollback | Doc ids the next refresh must reprocess |
| `<prefix>/...` | any phase with `--cache-prefix` | A staging copy of the caches (see [Staging](#staging-and-bluegreen-loads)) |

## Scraping

`scrape_documents.py` reads every manifest entry and downloads it. URLs containing
`pdf` are downloaded as files; anything else is fetched as a web page and reduced to its
main content text (the SharePoint rich-text field, falling back to `<main>`, `<article>`
or `<body>`). A page that serves a PDF is stored as a PDF.

**Document ids.** `make_doc_id()` derives the id from the category and URL:
`statutes-<chapter>`, `admin_rules-tax-<chapter>`,
`wpam-wisconsin-property-assessment-manual-<year>` (from `wpamNN` in the URL), IAAO
file names split from CamelCase with known typos corrected, `uspap-standards-<year>`,
and otherwise `<category>-<file-stem>` (with the parent folder added for generic stems
such as `index` and for news folders). A manifest entry written as a dict can set
`doc_id`, `title` and `effective_date` directly. News items get `effective_date` from
the date in their URL. A manifest `title` wins over the LLM-classified title at extract.

**Content checks.** A download is rejected, and the stored copy kept, when it is not a
PDF where one was expected, is a PDF under 1,000 bytes, is a page with under 200
characters of text, is a short page (3,000 characters or less) containing an error
phrase such as "page not found", or is less than half the size of the stored copy.
`--force` accepts the smaller download.

**Change detection.** The download's MD5 is compared with the stored object's ETag (or
with the stored body's MD5 when the ETag is a multipart one). A document whose bytes
match but whose sidecar fields differ from the manifest (new URL, title or date) also
counts as changed. Each document gets a status of `new`, `changed`, `unchanged`,
`forced` or `failed`. When a page switches between HTML and PDF, the copy of the other
type is deleted.

**Pruning.** With `--prune` (always on in `bun run refresh run`), raw documents whose id
is no longer in the manifest are deleted, under the [deletion guard](#deletion-guards).
Only `raw/<doc-id>/` folders holding a `.pdf` or `.txt` count, so `raw/case-law/` and
the `.xlsx` forms are never pruned. Documents whose sidecar has
`origin: admin-ingest` are kept: these come from the web app's **Admin → Ingest** page,
which uploads to `raw/` and starts a Fargate task with `PHASE=full`, `FORCE=true` and
`SOURCE_FILTER` set to the common prefix of the uploaded ids.

## Extraction

`extract.py` lists `raw/`, selects documents, processes them in a thread pool
(`--max-workers`, default 3), and writes `extracted/<doc-id>.json`. A document is routed
by type:

| Document | Path |
| --- | --- |
| `doc_type: case_law` or a `case-law-` id | [Case-law extraction](#case-law); no classifier call |
| A `.pdf` key | `chunking/pdfChunker.py` ([PDF chunking](#pdf-chunking)) |
| Anything else (web-page text) | Sliding window of `chunk_size` 2000 characters with `chunk_overlap` 200 (from `ingest_config.yaml`); windows under 50 characters are dropped |

Every chunk then gets `statute_refs` and `admin_rule_refs` from a regex over its own
text: `s.`/`ss.`/`Wis. Stat.` references, bare section numbers in chapters 17 to 77, and
`Tax N.NN` rule numbers. Load turns these into chunk-level `CITES` edges.

**Classification.** The first 4,000 characters of the document go to
`bedrock_llm_model` (Claude Sonnet) for doc type, title, statute and rule references and
a two-to-three sentence summary. The result is cached in `classified/<doc-id>.json` and
reused on every later extraction unless `--reclassify` is passed, so re-chunking costs
nothing in Bedrock. The sidecar's `doc_type`, `framework_id` and `title` take precedence
over the classifier's.

**Authority level** comes from the sidecar's `authority_level`, else from the
framework's level in `ingest_config.yaml`, else it is left empty. There is no default
level.

**Selection.** Without `--force`, a document is processed when it has no extraction or
its raw file is newer than its extraction. The raw time is the later of the content
file's and the sidecar's `LastModified`, so a manifest title change re-extracts the
document. `--source-filter` (a prefix, or comma-separated prefixes) and `--doc-ids`
(exact ids) narrow the set; ids in `dedup/losers.json` are always skipped.

After processing, extract deletes the `extracted/`, `classified/` and `aliases/` entries
of documents no longer in `raw/`, across the whole corpus regardless of filters.

`--aliases-only` skips extraction and backfills aliases onto existing `extracted/` files,
rewriting them so the next embed picks them up.

## PDF chunking

`process_pdf_from_s3()` in `chunking/pdfChunker.py` turns one PDF into chunks that carry
`heading`, `subheading`, `start_page`, `end_page` and a `source_url` ending in
`#page=<start_page>`. Every line is tracked as a `(text, page)` pair from extraction
onward, and a chunk's pages are the minimum and maximum of its lines' pages.

### Extraction and the quality gate

`pymupdf_extractor.py` reads the PDF with PyMuPDF. It finds the body font size (the
character-weighted most common span size) and classifies each line: a title at 1.4
times body size (or 1.15 times and all bold), a header at 1.1 times (or all bold and
1.05 times), otherwise body. Tables come from `page.find_tables()` and are kept only if
`looks_like_real_table()` accepts them (at least two rows, no more than 60% empty cells,
not multi-column prose); kept tables are rendered as ` | `-joined rows. Non-statute text
is tagged with `<titles>`, `<headers>` and `<tables>` markers for splitting.

`extraction_looks_good()` requires at least 5 lines, at least one non-empty line and an
average line length of 3 or more characters.

**The Textract fallback is opt-in.** When PyMuPDF fails the gate, the async Textract
path runs only if `TEXTRACT_STAGING_BUCKET` is set, because Textract needs a bucket for
its output. The Fargate task definition does not set it and the task role has no
`textract:*` permissions, so on Fargate the PyMuPDF result is kept and a warning is
logged. If PyMuPDF raises outright and no staging bucket is set, the document fails. To
enable the fallback, set the variable on the task definition in
`infra/stacks/ingestion-stack.ts` and grant the task role that bucket and the
`textract:Start*`/`Get*` actions.

### Order of operations

```
PyMuPDF extraction (Textract only if configured)
  -> strip_boilerplate           all PDFs, patterns per strategy
  -> strategy chunker            statute | admin_rule | wpam | general
  -> is_toc_chunk removal        all PDFs
  -> filter_wpam_chunks          WPAM only
  -> repair_wpam_subheadings     WPAM only
  -> extract_clean_plaintext     all PDFs
  -> _enforce_chunk_cap          all PDFs
  -> merge_short_chunks          WPAM only
```

### Strategies

`get_chunking_strategy()` picks the strategy from the document id prefix:

| Prefix | Strategy | Character cap | Boundaries |
| --- | --- | ---: | --- |
| `statutes-` | `statute` | 3500 | Section numbers anchored on the chapter (`70.32 Real estate, how valued.`); fragments of the same section across pages are merged |
| `admin_rules-` | `admin_rule` | 3500 | `Tax N.NN` rule numbers; all fragments of a rule are grouped together, and rules with under 80 characters of body are dropped |
| `wpam-` | `wpam` | 2500 | Chapter headings and tight section-header patterns (all-caps up to 6 words, `A. Title`, `1. Title`, `IV. Title`, at most 8 words and 80 characters) |
| anything else | `general` | 2500 | Roman-numeral and capital-letter section markers |

**Subsection split (statutes and admin rules).** A section with two or more top-level
numbered subsections (`(1)`, `(4m)`, `(49)` at line start) is split one subsection per
chunk, and adjacent small subsections are merged back up to
`STATUTE_SUBSECTION_TARGET_CHARS` (environment variable, default 1200). Each piece keeps
the section heading and gets a subheading such as `70.11(49)` or `70.11(45)–(48)`.
Oversized sections without that structure split at subsection markers, then sentences,
then lines; fragments under 200 characters merge back into the previous piece when the
result stays under 3,000.

**WPAM.** The chunker flushes at 1,200 words or the 2,500 character cap, and merges a
chunk under 80 words into the next one when both share a chapter heading and the result
stays under 500 words. Before flushing it drops a buffer that looks like a table of
contents (`wpam_is_probably_toc`), judged on body lines only: three or more lines that
end a dot-leader run at a page number and make up over 30% of the lines, or (with five
or more lines) over 30% short bare page references such as `7-40`. Dot-leader cost
tables that end in a unit or price are kept.

**General.** Flushes at 1,200 words or the 2,500 character cap. A line containing a
dot-leader run is never taken as a heading, in any strategy.

The 2,500 and 3,500 character caps keep the chunk, plus the enriched embedding header,
under Titan Embed v2's 8,000-character input limit.

### Quality filters

| Filter | Applies to | Removes |
| --- | --- | --- |
| `strip_boilerplate` (`boilerplate.py`) | all | Bare page numbers, "Wisconsin Department of Revenue", "Back to table of contents", Revised/Published/Effective/Updated date lines; plus statute running headers, admin-code headers and register lines, WPAM manual and `Vol. N, page N-N` lines |
| WPAM running headers | WPAM | A `Chapter N Title` line seen more than 3 times keeps only its first occurrence outside a TOC |
| `is_toc_chunk` (`toc_detector.py`) | all | A chunk with a pure roman-numeral heading and a dot-leader run, or one of at most 1,500 characters with two or more dot-leader runs covering at least 20% of its text |
| `filter_wpam_chunks` (`wpam_chunk_filter.py`) | WPAM | Body under 60 characters; garbled columns (8+ pipes, under 30 characters per pipe, over 40% short lines); vertical table cells (over 30% single-character lines, or over 70% lines under 10 characters with more than 5 lines) |
| `repair_wpam_subheadings` | WPAM | Clears a subheading that appears on more than 5 chunks (a numbered list item mistaken for a section title) |
| `extract_clean_plaintext` | all | Leftover tags; empty chunks; non-statute chunks under 15 words; chunks under 50 words that are a single sentence, unless the first line looks like a heading |
| `_enforce_chunk_cap` | all | Splits an over-cap chunk at a blank line or newline in the last 20% of the window, else hard-cuts; pieces keep the metadata |
| `merge_short_chunks` | WPAM | Merges a chunk under 200 characters backward into its predecessor with the same heading, if the result is at most 3,000 characters |

All filters are pattern and count rules; none calls a model.

### Debugging chunking

Set `CHUNK_DEBUG_LOGS=1` to write each document's raw, removed (with reasons) and final
chunks as JSONL under `./pdf_chunking/chunk_logs/`. `tools/ingestion/dev/simulate_chunking.py`
runs the chunker on raw documents locally and reports the chunks. The chunker's tests are
in `tools/ingestion/tests/` (see [Testing](testing.md)).

## Aliases and the enrich policy

Statute, admin-rule and DOR news (`advisory`) chunks are embedded with a header of
plain-language questions and synonyms, so that everyday phrasing ("camper",
"my land") retrieves legal text. The stored chunk text never changes; only the vector
does. Settings are under `alias_enrichment` in `config/ingest_config.yaml`, and the code
is `lib/aliases.py`.

**Generation (extract).** For each eligible chunk of at least `min_chunk_chars` (200),
`alias_model` (Nova 2 Lite) writes up to 3 questions the chunk answers and up to 6
`legal term = everyday words` aliases, using `workers` (4) concurrent calls per document.
`filter_aliases()` drops questions over 160 characters, aliases whose left side does not
appear in the chunk text, and generic terms such as "property" and "tax". Results are
cached in `aliases/<doc-id>.json` keyed by a hash of the chunk text, so re-chunking pays
only for changed text. Changing the prompt requires bumping `PROMPT_VERSION`, which
regenerates every entry. A failed call leaves the chunk without aliases and does not fail
the document.

**The enrich policy.** One `EnrichPolicy`, built by `policy_from_config()`, decides both
what extract generates and what embed uses, so nothing is generated that the embed would
discard. Skipped chunks are counted as `skipped_policy` in the extract log.

| Setting | Value | Effect |
| --- | --- | --- |
| `include_doc_types` | `statute`, `admin_rule`, `advisory` | Only these types are enriched (empty means all) |
| `exclude_doc_types` | `case_law`, `iaao_standard`, `uspap_standard` | Always plain |
| `wpam_latest_only` | `true` | Older WPAM editions are plain (applies only if WPAM is included) |
| `exclude_heading_patterns` | index and table-of-contents patterns | Matching chunks are plain |

The policy is built from the whole corpus before `--source-filter`, so "latest WPAM
edition" is the real latest.

**Embed input.** With `embed_input: enriched`, `compose_embed_input()` sends:

```
<document title> > <heading> > <subheading>
Q: <gold query> ...
Q: <generated question> ...
<alias>; <alias>; ...

<chunk text, trimmed at the end so the whole is at most 8,000 characters>
```

Gold queries are real tester questions attached to a chunk's `gold_queries` field by
`tools/ingestion/dev/attach_gold_queries.py`; they live only in `extracted/`, so a full
re-extraction of a document drops them.

## Embedding

`embed.py` loads every `extracted/` document and embeds each chunk with
`bedrock_embed_model` (Titan Embed Text v2, 1024 dimensions, normalized), truncating the
input at 8,000 characters and retrying up to 6 times. Only chunks are embedded; a
case-law document without chunks is written through unchanged. Each document records
`embed_input_mode` and each chunk `embed_input_chars`.

**Selection.** Without `--force`, a document is embedded when it has no embedding or its
extraction is newer. Before calling Titan, embed checks whether the change was metadata
only: if the chunk count, the embed mode and the SHA-256 of every chunk's exact Titan
input all match the existing embedding, it copies the old vectors onto the fresh
extracted document and rewrites `embedded/` without any Titan calls. A title change on an
enriched document changes the header and therefore re-embeds. `--no-metadata-refresh`
disables the shortcut.

After embedding, files in `embedded/` with no matching `extracted/` file are deleted,
under the deletion guard. `--embed-input plain|enriched` overrides the config.

## Loading the graph

`load.py` reads every `embedded/` document, skips dedup losers, and overlays
document-level fields (`title`, `summary`, `citation`, `case_name`, `source_url`,
`doc_type`, `framework_id`, `authority_level`, `effective_date`, `statute_refs`,
`admin_rule_refs`, `s3_key`) from `extracted/`, so a metadata fix reaches the graph even
when the vectors were not rebuilt. Chunks and vectors always come from `embedded/`.
Case-law documents that share a `source_url` are collapsed to the highest-priority
reporter. `--source-filter` and `--doc-ids` then narrow the documents; the graph-wide
phases still run.

The target graph is `--graph-id`, else `$NEPTUNE_GRAPH_ID`, which the Fargate task
definition sets to the pinned graph. The node and edge model is described in
[Architecture](architecture.md).

| # | Phase | What it does |
| ---: | --- | --- |
| 1 | Scaffold | MERGE `Framework` nodes from `ingest_config.yaml`, `DERIVED_FROM` edges to parents, and the `statute_families` chapter nodes with `BELONGS_TO` |
| 2 | Document Nodes | MERGE one node per document with the label from `doc_types`, set its properties (including WPAM `edition_year` from the id), and `BELONGS_TO` its framework. Repairs case-law titles that are empty, a bare or doubled citation, or start with a digit, using the case name |
| 3 | Statute Hierarchy | `PART_OF` from each section to its chapter and each subsection to its parent, creating missing parents as stubs |
| 4 | Hierarchy Links | `BELONGS_TO` from unattached `Statute` and `AdminRule` stubs to their framework |
| 5 | Chunk Nodes | DETACH DELETE every existing chunk of the loaded documents, then MERGE `Chunk` nodes (`<doc-id>_chunk_NNNN`), `EXTRACTED_FROM` edges, citation stubs, and chunk-level `CITES` to `Statute` (`WIS-STAT-<ref>`) and `AdminRule` (`ADMIN-<ref>`) |
| 6 | Case Law CITES | `(Statute)-[:CITES]->(CaseLaw)` for each case's document-level statute references, where the statute node exists |
| 7 | Stub Resolution | `DEFINED_BY` from each section-level `Statute` and `AdminRule` stub to the chunks of its chapter document whose heading starts with the section number. Restricted to the loaded documents' chapters when the load is filtered |
| 8 | Vector Upserts | `neptune.algo.vectors.upsert` per chunk, 8 threads |
| 9 | Orphan Cleanup | Delete statute stubs with no edges; delete graph documents (nodes with `source_key`, not stubs) missing from `extracted/`, with their chunks, under the deletion guard; delete dedup losers and their chunks |
| 10 | Integrity Checks | Fails the load if any `CaseLaw` title is `"<citation>, <citation>"`; logs bare-citation titles and chunks with no `EXTRACTED_FROM` parent |

`--start-phase` and `--stop-after-phase` take 1 to 10. Phase 9 always compares against
the whole of `extracted/`, so a filtered load still removes retired documents.

**Batching.** Phase 5 flushes every 10 chunks, 80 reference pairs or 50,000 bytes of
chunk text, whichever comes first (`PHASE_5_BATCH_SIZE`, `PHASE_5_MAX_PAIRS_PER_FLUSH`,
`PHASE_5_MAX_BYTES_PER_FLUSH`), because a count limit alone lets one query exceed
Neptune's per-query memory. Phases 3 and 6 send 400 rows per `UNWIND`, phase 7 sends 200.
Vector upserts cannot be batched because the upsert is a `CALL` procedure, and the vector
is inlined as a literal.

**Retries.** `execute_query` makes up to 8 attempts with a `min(60, 2^attempt)` second
backoff, only on `ThrottlingException` or a message containing "resubmit the query" or
"retry is suppressed".

**What a change needs.**

| Change | Run |
| --- | --- |
| Source document changed | `bun run refresh run` (targeted extract, embed, load) |
| Chunking code | `refresh phase extract --force`, `refresh phase embed`, then `refresh phase load` with the graph scaled to 128 m-NCU first (`refresh phase` does not resize the graph; see [Graph sizing](#graph-sizing)) |
| Classification prompt or model | `refresh phase extract --force --reclassify` |
| Alias prompt or policy | extract (or `--aliases-only`), embed, load |
| Document metadata only | extract and embed (vectors are reused), then load |
| Edge logic in phases 3, 4, 6 or 7 | A full load. MERGE never removes edges an earlier load wrote, except those attached to chunks (rebuilt in phase 5) and to deleted documents, so removing a kind of edge needs a fresh graph ([blue/green](#staging-and-bluegreen-loads)) |

## Deletion guards

Every sweep that removes documents calls `lib/corpus.check_deletion()`:

| Sweep | Removes |
| --- | --- |
| Scrape with `--prune` | Raw documents whose id left the manifest |
| Extract | Caches of documents gone from `raw/` |
| Embed | Embeddings of documents gone from `extracted/` |
| Load phase 9 | Graph documents gone from `extracted/` |

A sweep may remove at most 25 documents or 5% of the set, whichever is larger. Beyond
that it raises `MassDeletionRefused` (`Refusing to delete N of M ...`) before deleting
anything, because a listing failure or an emptied bucket looks the same as a mass
retirement. `--allow-mass-delete` (or `ALLOW_MASS_DELETE` on Fargate) lifts the limit.

## Dedup losers

`dedup/losers.json` in the work bucket lists document ids removed as duplicates, either
as `{"losers": {"<doc-id>": {...}}}` or as a plain list. Extract and embed skip them,
load skips them and phase 9 deletes their nodes and chunks, and the refresh CLI never
counts them as changed. Without the file, a full load would recreate those nodes from
caches that still hold them. No pipeline step writes the file; edit it by hand to retire
a duplicate that still has caches. A missing file means no losers.

Case law has two further duplicate guards: `ingest_case_law.py` merges parallel
citations of one case before upload, and load collapses case-law documents sharing a
`source_url`.

## Case law

Court decisions are not in the manifest. `ingest_case_law.py` runs locally with a
CourtListener API token (`COURTLISTENER_TOKEN`) and takes its bucket names from the
stack outputs.

1. **Discover.** With `--from-s3`, it reads every `raw/statutes-*.pdf` and collects
   hyperlinks to `/document/courts/<citation>` on docs.legis.wisconsin.gov, recording the
   statute file and page of each.
2. **Enrich.** Citations already in `extracted/case-law-*.json` (by id, citation or
   alternate citation) reuse that metadata. The rest are searched on CourtListener (API
   v4); only a result whose citation list contains the exact citation is accepted. A
   citation without an exact match keeps its docs.legis.wisconsin.gov link as
   `source_url` and gets no opinion text.
3. **Deduplicate.** Citations sharing a CourtListener cluster or URL, or Wisconsin and
   North Western reporter citations found on exactly the same statute pages, are merged.
   The winner is the first reporter in `REPORTER_PRIORITY` (`wis-2d`, `wi-app`, `wi`,
   `n-w-2d`, ...); the others become `alternate_citations`. `--clean-losers` deletes the
   losers' raw files and `extracted/` entries.
4. **Upload.** The opinion text goes to `raw/case-law/<reporter>/<slug>.txt`; a case
   without text gets a `.json` stub, unless a `.txt` is already stored, which is kept.
   The metadata sidecar is always rewritten.

Progress is kept in `tools/ingestion/.ingest-case-law-progress.json` for `--resume`.
Other flags: `--stubs-only` (no text download), `--dry-run`, `--limit`, `--concurrency`
(default 3), `--no-cache`, `--from-ids <file>`.

**Extraction** of a case skips the classifier. It reads the `.txt` (preferred over a
stub), builds the title as `<case name>, <citation>`, and asks Nova 2 Lite
(`CASE_LAW_SUMMARY_MODEL`) for a two-to-three sentence holding summary, which becomes
chunk 0 (`content_role: summary_holding`). `chunking/case_law.py::select_and_chunk` then
keeps the majority opinion's opening issue/holding synopsis, its legal analysis from a
detected transition ("standard of review", an ANALYSIS heading, ...), and its
disposition, and drops captions, counsel, facts, notes and separate opinions. When no
transition is found it keeps the whole majority opinion (`fallback_majority`). Pieces
target 3,500 characters with a 4,200 hard cap and 160 characters of overlap. Case chunks
have no page numbers.

Each chunk's own statute references become chunk-level `CITES` edges. The document's
references (sections named in the opinion text plus the chapters of the citing statute
PDFs) feed the phase 6 `Statute -> CaseLaw` edges. A case without opinion text has no
chunks and is loaded as a metadata-only node.

## Content outside the graph

| Content | Producer | Output |
| --- | --- | --- |
| TID worksheets | `worksheets/extract_worksheets.py` (openpyxl) | `worksheets/<id>.json` in the raw bucket |
| Decision flowcharts | Hand-written JSON in `flowcharts/data/`, uploaded by `flowcharts/upload_flowcharts.py` | `flowcharts/<id>.json` in the raw bucket |
| FAQ knowledge base | `update_faqs.py` | One Q/A file per question in the FAQ bucket, a row per question in the FAQ URL table, then a knowledge-base sync |

The worksheet extractor reads the four forms listed in its `WORKSHEETS` table from
`raw/form_instructions-<name>/form_instructions-<name>.xlsx`, or downloads them from
revenue.wi.gov when no copy is stored. It keeps visible sheets' labels, instructions and
meaningful formulas, and drops the hidden `CoMuniData` lookup sheet and plumbing
formulas (`SUM`, `VLOOKUP`, cross-sheet references). All three run locally, not on
Fargate. When to run them is in [Updating the knowledge base](update-knowledge-base.md);
how the chatbot uses them is in [Architecture](architecture.md).

## Fargate task

The `WisconsinIngestionStack` nested stack (`infra/stacks/ingestion-stack.ts`) provides:

| Resource | Setting |
| --- | --- |
| Task definition | 2 vCPU, 8 GB, one container named `ingestion` running the ECR image tagged `latest` |
| Environment | `RAW_BUCKET`, `WORK_BUCKET`, `NEPTUNE_GRAPH_ID` (the pinned graph), `MAX_WORKERS=3` |
| Task role | S3 get/put/list/delete on the raw and work buckets; `bedrock:InvokeModel` on Anthropic and Nova inference profiles and Titan Embed v2; Neptune `ExecuteQuery`, `ReadDataViaQuery`, `WriteDataViaQuery`, `DeleteDataViaQuery` on the pinned graph only |
| Network | VPC with two public subnets and no NAT gateway; tasks get a public IP; security group with no ingress |
| Cluster, repository | `wis-dor-ingestion`; the repository keeps the 5 newest images |
| Logs | `/ecs/wis-dor-ingestion`, 30-day retention, stream `ingestion/ingestion/<task-id>` |

The root stack exports the cluster, task definition, subnets, security group and
repository as `Ingestion*` outputs, which the refresh CLI and the image build read.

**Image.** `docker/Dockerfile` builds from `python:3.13-slim`, installs
`docker/requirements.txt`, copies `tools/ingestion/` (without `tests/` and `dev/`) and
runs as an unprivileged user. `docker/build_and_push.sh` builds for `linux/amd64`,
refuses to build while `tools/ingestion/` has uncommitted changes, and pushes the tags
`latest` and `git-<commit>`. The task always runs the pushed image, so a code change
takes effect on Fargate only after a rebuild and push; no CDK deploy is needed.

**Entrypoint.** `docker/entrypoint.sh` runs the phase named by `PHASE` with the config
at `/app/tools/ingestion/config/ingest_config.yaml` and maps container environment
variables to flags:

| Variable | Flag | Phases |
| --- | --- | --- |
| `PHASE` | `extract`, `embed`, `load` or `full` (all three in order) | |
| `SOURCE_FILTER` | `--source-filter` | all |
| `DOC_IDS` | `--doc-ids` | all |
| `FORCE` | `--force` | extract, embed |
| `RECLASSIFY` | `--reclassify` | extract |
| `ALIASES`, `ALIASES_ONLY` | `--aliases`, `--aliases-only` | extract |
| `EMBED_INPUT` | `--embed-input` | embed |
| `MAX_WORKERS` | `--max-workers` | extract, embed |
| `CACHE_PREFIX` | `--cache-prefix` | all |
| `GRAPH_ID` | `--graph-id` | load |
| `START_PHASE`, `STOP_AFTER_PHASE` | `--start-phase`, `--stop-after-phase` | load |
| `ALLOW_MASS_DELETE` | `--allow-mass-delete` | all |

The task definition sets `MAX_WORKERS=3`, so embed also runs with 3 workers on Fargate
unless `--max-workers` is passed.

**Exit codes.**

| Code | Meaning |
| --- | --- |
| 0 | Success |
| 1 | Crash, refused deletion, failed phase 10, or `PHASE` unset or unknown |
| 3 | Extract or embed: some documents failed (listed on a `FAILED (n): [...]` line) and the rest were processed. Failed documents keep their previous caches. With `PHASE=full`, the task continues to load and exits 3 at the end. |
| 137 | Out of memory |

## The refresh CLI

`bun run refresh` (`tools/ingestion/refresh.py`) runs locally with your credentials,
reads the bucket names, graph id and `Ingestion*` values from the stack outputs, and
starts Fargate tasks through `ecs.run_task` with container environment overrides. It
streams each task's log and waits for it to stop.

**Image check.** Before `run`, `rollback` and `phase` (unless `--skip-image-check`), it
reads the `git-<commit>` tag of the `latest` image and fails if this checkout does not
contain that commit or if `git diff <commit>` shows changes under `tools/ingestion/`
(excluding `dev/`, `tests/` and `refresh.py`).

**`run`.**

1. Scrape the whole manifest with pruning, or with `--doc`, force-scrape just those ids
   (case-law ids skip the scrape and are reprocessed from the raw bucket).
2. Compute the work: documents whose raw files are newer than their extraction, plus
   ids in `refresh/reprocess.json`, minus dedup losers; and retired documents (in
   `extracted/` but gone from `raw/`).
3. Up to 50 changed documents is a **targeted** load: extract, embed and load run with
   `DOC_IDS` set (and `FORCE` when `--doc` was given), at the graph's current size.
   More than 50 is a **full** load: extract and embed run unfiltered (still only on
   changed documents) and load runs over every document. A full load refuses to start
   during business hours (7:00 to 17:59 Central, Monday to Friday) without `--now`.
   With only removals, extract and embed run to drop the caches and load runs from phase 9.
4. Before any task, copy `classified/`, `extracted/`, `aliases/`, `embedded/` and
   `dedup/` to `backups/<YYYY-MM-DD-HHMM>/`, keeping the three newest backups.
5. For a full load, scale the graph to 128 m-NCU, run the load, and scale back to its
   previous size once the task has stopped. If the CLI loses track of a running load
   (Ctrl-C, expired credentials, repeated API errors) it leaves the graph at 128 and
   prints the `aws neptune-graph update-graph` command to scale it back.
6. Verify, and exit 1 if any source failed, any document failed, or verify found a problem.

**`verify`** reports problems for manifest documents missing from the graph or loaded
with no chunks, graph documents missing from `extracted/`, and chunks with no document.

**`rollback <backup>`** deletes and recopies the five cache prefixes from the backup
(a sync would skip files rewritten with the same size), writes the ids of raw files
newer than the backup to `refresh/reprocess.json`, and runs a full load at 128 m-NCU.
Phase 9 then removes documents added since the backup.

**`phase <extract|embed|load>`** runs one phase with any of the entrypoint options.
A load with no `--doc`, `--source-filter`, `--start-phase` or `--graph-id` counts as a
full load for the business-hours check, but `phase` never resizes the graph.

## Staging and blue/green loads

`--cache-prefix staging/` makes every phase read and write `staging/classified/`,
`staging/extracted/` and so on, leaving the production caches untouched. Extract copies
a missing classification forward from the production `classified/`, so staging does not
pay for classification again; aliases are not copied and are regenerated under the
prefix. `--aliases-only` seeds missing staging extractions from the production
`extracted/`.

A staging load must target another graph: `load.py` refuses `--cache-prefix` when the
graph is `$NEPTUNE_GRAPH_ID`, and `refresh phase load --cache-prefix` requires
`--graph-id`, because phase 9 would delete every production document the staging caches
lack. The task role can only reach the pinned graph, so loading a new graph from Fargate
needs its ARN added to the role first. Creating, loading, validating and promoting a new
graph is described in [infra/README.md](../infra/README.md#moving-to-a-new-graph-bluegreen).
The recall and accuracy harnesses that compare graphs are in [Testing](testing.md).

## Graph sizing

| Provisioned memory | Use |
| --- | --- |
| 16 m-NCU | Rejected by Neptune Analytics for this corpus ("storage memory constraints") |
| 32 m-NCU | Serving floor and targeted loads |
| 128 m-NCU | Full loads; phase 8 runs out of memory below this |

During a full load, phase 5 deletes and recreates every chunk and phase 8 rewrites every
vector, so for a period answers can be thin or empty without an error. This is why full
loads run outside business hours. Single-document loads only touch their own chunks.
Scaling by hand is covered in [Operations](operations.md).

## Running a phase locally

Each phase also runs from a checkout with your own credentials, which is the quickest
way to debug one document. Your credentials need the same S3, Bedrock and Neptune access
as the task role.

```bash
export AWS_PROFILE=<your-profile> AWS_REGION=us-east-1
export AWS_CA_BUNDLE=$(uv run python -c "import certifi; print(certifi.where())")
CONFIG=tools/ingestion/config/ingest_config.yaml

uv run python -m tools.ingestion.extract --raw-bucket <raw-bucket> \
  --work-bucket <work-bucket> --config $CONFIG --doc-ids <doc-id> --force
uv run python -m tools.ingestion.embed --work-bucket <work-bucket> \
  --config $CONFIG --doc-ids <doc-id>
uv run python -m tools.ingestion.load --work-bucket <work-bucket> \
  --config $CONFIG --graph-id <graph-id> --doc-ids <doc-id>
```

`AWS_CA_BUNDLE` avoids `SSLError: [Errno 2]` failures that Python 3.13 and later on
macOS can hit after many S3 calls. Load has no default graph locally unless
`NEPTUNE_GRAPH_ID` is exported; the pinned id is `neptuneGraphId` in `infra/cdk.json`.
Extract and embed also take `--cache-prefix`, and load takes `--no-metadata-overlay` and
`--no-skip-losers` for debugging.
