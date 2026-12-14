# Updating the knowledge base

The chatbot answers from a knowledge base built from public documents: Wisconsin
statutes and administrative rules, the Wisconsin Property Assessment Manual (WPAM), DOR
guides, form instructions, news items and FAQ pages, court decisions, and professional
standards. This page covers keeping that knowledge base current.

## How it fits together

| Piece | Source of truth | Updated by |
| --- | --- | --- |
| Documents in the graph | `tools/ingestion/config/document_manifest.yaml` | `bun run refresh` |
| Court decisions | discovered from statute hyperlinks | `ingest_case_law.py`, then `bun run refresh run` |
| FAQ knowledge base | DOR FAQ pages listed in `update_faqs.py` | `update_faqs.py` |
| TID worksheets | DOR's `.xlsx` forms | `extract_worksheets` |
| Decision flowcharts | `tools/ingestion/flowcharts/data/*.json` (hand-made) | `upload_flowcharts` |

`bun run refresh run` downloads every document in the manifest and processes only what
changed:

1. **Scrape.** Each URL is downloaded and compared with the stored copy. New and changed
   documents are saved to the raw bucket, and so are changes to a document's manifest
   entry (its URL, title or date). Documents whose URL was removed from the manifest are
   deleted. A download that looks wrong (an error page, a web page where a PDF was
   expected, or less than half the size of the stored copy) is reported and the stored
   copy is kept.
2. **Back up.** The processing caches are copied to `backups/<date>` in the work bucket.
   The three newest backups are kept.
3. **Extract.** Each new or changed document is split into chunks and classified.
4. **Embed.** Each chunk gets a vector embedding for search.
5. **Load.** The documents and chunks are written to the Neptune graph, and documents
   that were removed are deleted from it.
6. **Verify.** Every manifest document is checked to be in the graph with chunks, and no
   removed document is left behind.

Steps 3 to 5 run as tasks on AWS Fargate. The command itself runs on your machine: it
scrapes, starts each task, waits for it and prints its log, so keep the machine awake and
online until it finishes. If it is interrupted during a full load, the task keeps running
and the command prints how to scale the graph back down once the task has stopped.

Up to 50 changed documents are processed in a single targeted pass that touches only
those documents, at any time of day. More than that is a full load: the graph is scaled up to 128 m-NCU for it and back down afterwards, and it
must run outside business hours (before 7 AM or after 6 PM Central, or on a weekend)
because answers can be incomplete while it runs.

## Before you start

- Set up your shell as described in [Deploying](deploy.md#set-up-your-shell).
- Make sure the ingestion image matches your checkout. `bun run refresh` refuses to run
  if `tools/ingestion/` changed since the image was pushed. To rebuild it:
  ```bash
  tools/ingestion/docker/build_and_push.sh
  ```

## Check what changed

```bash
bun run refresh check
```

This downloads every source and reports what is new, changed, removed or failing,
without changing anything. It takes about 30 minutes because it downloads every PDF.

## Run a refresh

```bash
bun run refresh run
```

The output ends with the verify report. A refresh with a handful of changes takes 15 to
30 minutes and costs under $1. A full load takes two to four hours and costs $10 to $60,
most of it the larger graph size while loading.

If some sources failed to download, the refresh still processes the rest and exits with
an error listing them. Check each failed URL in a browser. If the page moved, update the
manifest. If it is temporarily down, run the refresh again later.

## Add, replace or remove a document

Edit `tools/ingestion/config/document_manifest.yaml`, then run `bun run refresh run`.

The manifest is grouped by category. Each category has a few settings that stay as they
are, followed by its URLs:

```yaml
  wpam:
    framework_id: FW-WPAM
    authority_level: 5
    doc_type: assessment_manual
    urls:
      - https://www.revenue.wi.gov/documents/wpam26.pdf
      - https://www.revenue.wi.gov/documents/wpam27.pdf   # a new edition
```

| Category | Holds | Typical change |
| --- | --- | --- |
| `constitution` | Wisconsin Constitution | none |
| `statutes` | one PDF per statute chapter | none; the content behind the URL updates |
| `admin_rules` | one PDF per Tax chapter | none; the content behind the URL updates |
| `wpam` | one PDF per WPAM edition | add each new edition |
| `faq_pages` | revenue.wi.gov FAQ pages | add new pages |
| `gov_publications` | DOR guides and publications | add new guides, remove retired ones |
| `form_instructions` | form instruction PDFs | add new versions |
| `complex_inquiry_pages` | DOR topic pages | occasionally |
| `news_pages` | Assessor News items | add each new item |
| `iaao`, `uspap` | professional standards | rarely |

- **Add** a document with one line under its category's `urls:`, indented like the
  lines around it.
- **Keep old WPAM editions.** The chatbot uses the newest edition by default and the
  older ones for questions about earlier years.
- **Remove** a document by deleting its line. The next refresh deletes it from the
  bucket, the caches and the graph. A refresh refuses to remove more than 25 documents
  or 5% of the corpus at once, in case the manifest was damaged; if the removal is
  intended, run it again with `--allow-mass-delete`.
- **Override the title or date** when the derived one is wrong, with the long form:
  ```yaml
      - url: https://www.revenue.wi.gov/Pages/SLF/Assessor-News/20203-05-15.aspx
        effective_date: "2023-05-15"
      - url: https://www.revenue.wi.gov/documents/wpam-vol2.pdf
        doc_id: wpam-volume-2-residential-apartments-agricultural
        title: "WPAM Volume 2: Residential, Apartments and Agricultural"
  ```

Documents added through the web app's **Admin → Ingest** page are not in the manifest
and are kept by the refresh. Add their URLs to the manifest so future refreshes pick up
changes to them.

Each document gets an id from its category and URL, for example
`wpam-wisconsin-property-assessment-manual-2026`. `bun run refresh check` lists the ids of
new documents.

## Refresh specific documents

```bash
bun run refresh run --doc <doc-id-or-url> [--doc ...]
```

Downloads and reprocesses just those documents, even if they did not change, as a
targeted load that is safe at any time of day. A value can be the document's id or the
URL exactly as it appears in the manifest, so adding one document mid-year is:

1. Add its URL to the manifest.
2. `bun run refresh run --doc <that URL>`

Use it also after fixing a manifest entry's title, or when one document looks wrong in
answers. A plain `bun run refresh run` would instead process every source that changed,
which can turn into a full load.

## Undo a refresh

```bash
bun run refresh rollback              # list backups
bun run refresh rollback <backup>     # restore one
```

A rollback restores the processing caches from the backup and reloads the whole graph
from them, so it takes two to four hours and runs outside business hours. Documents
added since the backup are removed from the graph. The raw bucket is not rolled back:
source files downloaded after the backup are marked, and the next refresh processes them
again, so fix the cause first.

## FAQs

The FAQ knowledge base holds one file per question and answer from DOR's FAQ pages,
separate from the graph. To add new questions:

```bash
uv run python tools/ingestion/update_faqs.py --dry-run   # preview
uv run python tools/ingestion/update_faqs.py
```

The script reads the pages listed in `FAQ_URLS` at the top of the file, uploads only
questions that are not already in the bucket, records each question's page so its source
card links there, and re-indexes the knowledge base. To add an FAQ page, add its URL to
`FAQ_URLS` first. To re-index without adding anything, run `bun run setup sync-faqs`.

## TID worksheets

The four TID base-value forms (`tidbase`, `tidsub`, `decrement`, `tidbase-ppremoval`) are
Excel spreadsheets, so they are described to the chatbot through a separate tool rather
than the graph. When DOR reissues them:

```bash
uv run python -m tools.ingestion.worksheets.extract_worksheets
```

The script downloads each form from `revenue.wi.gov/DORForms/<name>.xlsx`, unless a copy
is stored in the raw bucket at `raw/form_instructions-<name>/form_instructions-<name>.xlsx`,
which takes precedence. If such a copy exists from an earlier year, delete it so the
script downloads the current form.

## Decision flowcharts

Six WPAM decision charts are hand-transcribed into JSON in
`tools/ingestion/flowcharts/data/`, because the manual prints them as images. Each new
WPAM edition can change their page numbers and occasionally their logic, and no test can
catch either. After loading a new edition, for each chart:

1. Find the chart in the new WPAM PDF by its title.
2. In its JSON, update `source.pdf_page` (the page in the PDF file), `source.wpam_page`
   (the printed page, such as `18-22`), the `#page=N` at the end of `source.source_url`,
   the edition file name in `source.source_url`, and `source.doc_id`.
3. Compare every decision and outcome box with `nodes`, and every arrow with `edges`.
4. If a chart was removed or a new one added, the chart registry in
   `backend/lambdas/agentic_retrieval/flowcharts.py` needs to change too.

Then check the structure, upload, and commit the JSON files:

```bash
uv run pytest backend/lambdas/agentic_retrieval/tests/test_flowcharts.py -q
uv run python -m tools.ingestion.flowcharts.upload_flowcharts
```

Ask the chatbot a question that uses a chart, such as *"Is my camping trailer exempt from
property tax?"*, and check that the chart's WPAM link opens the right page.

## Court decisions

Court decisions are found from the hyperlinks in the statute PDFs, and their opinions
are downloaded from CourtListener. Existing decisions stay in the graph whether or not
this runs, so it is optional at each refresh. It needs a free CourtListener API token:

```bash
export COURTLISTENER_TOKEN=<token>
uv run python tools/ingestion/ingest_case_law.py --from-s3 --resume
bun run refresh run
```

## Yearly refresh checklist

1. Update the manifest: the new WPAM edition, new guides and form instructions, new
   news items, and removals.
2. `bun run refresh check`, then `bun run refresh run` (outside business hours if it is
   a full load).
3. Add new FAQs.
4. Update the TID worksheets if DOR reissued them.
5. Re-check the decision flowcharts against the new WPAM.
6. Optionally, add new court decisions.
7. Ask the chatbot a few questions you know the answers to, including one about the new
   WPAM year, and check that the source cards open the right pages.
8. Commit the manifest and flowchart changes.

## When something goes wrong

| Message | Meaning |
| --- | --- |
| `tools/ingestion has changed since the image was built` | Run `tools/ingestion/docker/build_and_push.sh`. |
| `Refusing to delete N of M ...` | More documents would be removed than the safety limit. Check the manifest; if the removal is intended, add `--allow-mass-delete`. |
| `A full load rewrites much of the graph ...` | Run outside business hours, or pass `--now`. |
| `Some documents could not be processed` | The `FAILED (n): [...]` line in the log names them; they kept their previous version, and the log above it has the error for each. The rest of the refresh completed. |
| `The load task ... may still be running, so the graph was left at 128 m-NCU` | The command stopped following a full load (for example after Ctrl-C or expired credentials). Check the task in the ECS console; when it has stopped, run the printed command to scale the graph back. |
| `PROBLEM: ... manifest documents missing from the graph` | Run `bun run refresh run --doc <doc-id>` for them. |

The Fargate logs are in the CloudWatch log group `/ecs/wis-dor-ingestion`.

## Advanced: running one phase

`bun run refresh phase <extract|embed|load>` runs a single pipeline phase with options
the routine commands do not need. Run `bun run refresh phase --help` for the full list.
Common cases:

```bash
# Re-extract every document after a change to the chunking code (hours; then embed and load)
bun run refresh phase extract --force

# Redo the LLM classification (summary, topics, type) of a family of documents
bun run refresh phase extract --source-filter wpam- --force --reclassify

# Re-run part of a load
bun run refresh phase load --start-phase 5 --stop-after-phase 8
```

To build and test a new graph alongside the live one, see the blue/green procedure in
[`infra/README.md`](../infra/README.md).
