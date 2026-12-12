# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Wisconsin DOR Chatbot — a property tax Q&A assistant for the Wisconsin Department of Revenue. NextJS frontend + CDK-managed AWS backend with agentic retrieval via Neptune Analytics graph.

## Commands

### Build & Deploy
```bash
bun install                    # install all workspace deps
bun run bundle                 # copy Python lambdas to infra/bundle/ (uses bundles.toml)
bun run deploy                 # bundle + cdk deploy (stack defaults to WisconsinBotGraphRAG; uses --profile and region from env)

# CDK must be run from infra/:
cd infra
AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 cdk diff -c stackName=WisconsinBotGraphRAG
AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 cdk deploy -c stackName=WisconsinBotGraphRAG --require-approval never
```

### Testing
```bash
bun run test                   # run all Jest tests (TypeScript)
bun run pytest                 # run all pytest tests (Python, via uv)
uv run pytest -v               # run Python tests directly (testpaths: backend, tools)
uv run pytest backend/lambdas/agentic_retrieval/tests/test_x.py -k "test_name"  # single Python test
```

### Linting & Formatting
```bash
cd frontend && bun run lint    # TypeScript/JS linting (next lint; there is no root eslint config)
uv run ruff check .            # Python linting
uv run ruff format .           # Python formatting
```

### Frontend
```bash
cd frontend
bun dev                        # local dev server (Next.js + Turbopack)
```

### Knowledge base (ingestion)

Operator procedure: `docs/update-knowledge-base.md`. Internals: `docs/fargate-ingestion.md`.

```bash
bun run refresh check                 # what changed at the sources; changes nothing
bun run refresh run                   # scrape, back up caches, extract/embed/load what changed, verify
bun run refresh run --doc <doc-id>    # reprocess specific documents
bun run refresh verify                # graph vs manifest health check
bun run refresh rollback [<backup>]   # list backups / restore one and reload
bun run refresh phase <extract|embed|load> [--force --reclassify --source-filter ... --start-phase N ...]
tools/ingestion/docker/build_and_push.sh   # REQUIRED after any tools/ingestion change (refresh refuses a stale image)
```

- The manifest `tools/ingestion/config/document_manifest.yaml` lists every corpus URL except
  case law. Removing a URL removes the document everywhere on the next `refresh run`
  (scraper prune → extract cache GC → embed GC → load Phase 9). Each deletion step is capped
  by `lib/corpus.check_deletion` (25 docs or 5%; `--allow-mass-delete` lifts it).
- extract/embed process only new or changed docs unless `--force`, skip `dedup/losers.json`
  ids, and exit 3 when some docs failed (1 on a crash). `--doc-ids a,b` (env `DOC_IDS`) is an
  exact match; `--source-filter` matches prefixes (`statutes-70` also matches `statutes-706`).
- The scraper keeps the stored copy when a download looks like an error page, is truncated,
  or is under half the stored size (`--force` accepts it). Docs from `/admin/ingest` carry
  `origin: admin-ingest` and are never pruned.
- ≤50 changed docs load as a targeted (`SOURCE_FILTER`) load at 32 m-NCU, any time. More is a
  full load: refresh scales the graph to 128 m-NCU and back, and refuses business hours
  (7 AM–6 PM Central weekdays) without `--now`. 16 m-NCU is rejected by the service; 32 is the floor.
- Document expansion (`alias_enrichment` in `ingest_config.yaml`): extract generates aliases
  with Nova 2 Lite for the doc types the embed enriches (shared `EnrichPolicy`,
  `lib/aliases.py`); embed prepends them for STATUTE, ADMIN-RULE and ADVISORY chunks only.
  Stored chunk text never changes, only the vector.
- Staging / A-B: every phase takes `--cache-prefix staging/`; load takes `--graph-id` (the task
  role must be granted that graph first, see `infra/README.md`). Raw recall:
  `tools/ingestion/ops/run_recall_probe.py --mode baseline|after --graph-id ...`.
- Side steps (not Fargate phases; all default to the stack's buckets):
  FAQs `uv run python tools/ingestion/ops/extract_faq_qa_pairs.py`;
  TID worksheets `uv run python -m tools.ingestion.worksheets.extract_worksheets`;
  flowcharts (hand-transcribed JSON, re-verify page anchors and branches each WPAM edition)
  `uv run python -m tools.ingestion.flowcharts.upload_flowcharts`;
  case law `uv run python tools/ingestion/ingest_case_law.py --from-s3 --resume` (needs
  `COURTLISTENER_TOKEN`), then `bun run refresh run`;
  gold tester queries `uv run python -m tools.ingestion.ops.attach_gold_queries`.
- Local runs of a phase: `uv run python -m tools.ingestion.<extract|embed|load> --raw-bucket ...
  --work-bucket ...` (load also needs `NEPTUNE_GRAPH_ID` or `--graph-id`). On macOS set
  `AWS_CA_BUNDLE` to certifi's bundle for long runs.

## Architecture

### Monorepo Structure

Flat layout: `backend/` (lambdas + layers), `infra/` (CDK stacks), `frontend/` (Next.js app), `tools/` (ingestion scripts), `config/`. Python deps managed by uv (pyproject.toml at root). Lambda bundling is defined in `bundles.toml` — a Python script copies lambda source into `infra/bundle/` before CDK synth.

### Retrieval Path

EventBridge rule `wisconsin-dor.chat-api:ChatMessageReceived` → AgenticRetrieval Lambda directly (no Step Function). Single Lambda, single DynamoDB write. In order:

1. **Clarification resolve** — `resolve_pending_clarification` (`adequacy_judge.py`) folds a chip click or short reply into the question that prompted it, deterministically, before anything else runs.
2. **Pre-loop seeds** — a deterministic `faq_search` and `vector_search` are seeded into turn-0 context, plus a `get_flowchart` result when the semantic flowchart router (`flowchart_router.py`) clears its gate. There is no pre-loop query classifier: the old `disambiguation.py` path (scope gate, DISAMBIGUATE chips, topic-shift suggestion) was removed on 2026-10-10.
3. **Phase A** — the Claude tool loop over the 14 tools in `agent_tools/definitions.py`, ending at `prepare_answer(cited_doc_ids, answer_plan)`.
4. **Adequacy judge** (`adequacy_judge.py`, Haiku 4.5, always on — there is no off switch) — reads the plan against every retrieved chunk and returns a `Finding` with verdict ANSWER / CLARIFY / DECLINE. It owns scope and clarification; it never writes user-facing text, and it fails open to ANSWER.
5. **Phase B** — the Finding is injected as a `## RETRIEVAL FINDING` block and the answer always streams. Statute link pages are filled deterministically (`loop/link_repair.py`) from the section→page index built in `loop/phase_b.py::statute_section_pages`. A CLARIFY also sends chips over the `choices` WebSocket message.

`refine_query`, `clarify`, `cite_documents`, `get_authority_chain`, `list_framework_docs`, the `vocab_swap` / `auto_enrichment` stages, the pre-loop classifier and the judge-off fallback path no longer exist.

### Directory Responsibilities

- **infra/** — CDK stacks (root stack class `WisconsinBotStack` in `stacks/stack.ts`, deployed as `WisconsinBotGraphRAG`). Entry point: `infra/bin/wisconsin-app.ts`
  - `stacks/sessions-stack.ts` — Cognito auth, HTTP API, WebSocket API, DynamoDB sessions/chat history
  - `stacks/graphrag-stack.ts` — raw/work/FAQ S3 buckets, Bedrock FAQ KB + data source, FAQ-URL and model-config DynamoDB tables (the Neptune graph is not here)
  - `stacks/graphrag-messages-stack.ts` — Agentic retrieval Lambda + EventBridge trigger
  - `stacks/webapp-stack.ts` — Next.js frontend (deployed via CloudFront + `cdk-nextjs-standalone`)
  - `stacks/ingestion-stack.ts` — Fargate compute for ingestion (VPC, ECS cluster, task def, ECR)
  - `stacks/lambda-layers-stack.ts` — Shared Lambda layers
  - helpers: `admins-group.ts` (ensures the `Admins` Cognito group), `sso.ts` (optional DOR SSO), `log-retention.ts` (90-day log retention)
- **backend/lambdas/** — three Lambda packages, and only three:
  - `agentic_retrieval/` — the retrieval loop, adequacy judge, and answer stream. Entry point `handler.py` (there is no `main.py`); subpackages `loop/`, `agent_tools/` (+ `stages/`), `graph/`, `streaming/`, `tracing/`
  - `chat_api/` — Powertools REST handler: sessions, history, feedback, `/admin/*`
  - `websocket/` — `$connect` / `$disconnect` route handlers (the client never sends frames, so there is no `$default` route)
- **backend/layers/** — Lambda layers: `websocket_utils` (connection management, message models, the WebSocket sender and `report_error`), `chat_contracts` (shared chat request/response Pydantic contracts)
- **frontend/** — Next.js frontend app
- **tools/ingestion/** — Ingestion pipeline (renamed from `graphrag/`): scrape, extract, embed, load, case law
  - `extract.py` / `embed.py` / `load.py` — core pipeline phases
  - `refresh.py` — the operator CLI (`bun run refresh`): scrape, backup, Fargate phases, verify, rollback
  - `scrape_documents.py` — manifest-driven scraper: change detection, content checks, prune
  - `ingest_case_law.py` — case law discovery from statute hyperlinks + CourtListener enrichment + full opinion text download to `raw/case-law/{reporter}/{slug}.txt` (chunked selectively by extract via `chunking/case_law.py`)
  - `chunking/` — PDF extraction and chunking library (`pdfChunker.py`; used by `extract.py`) and `case_law.py` (selective opinion chunker)
  - `config/` — `ingest_config.yaml` (framework/doc-type/chunking params) + `document_manifest.yaml` (all corpus URLs)
  - `lib/` — shared helpers (`corpus.py` (deletion guard, dedup losers, source filter), `aliases.py` (the shared `EnrichPolicy`), `case_annotations.py`, `faq_url_map.py`, `wpam_year.py`)
  - `worksheets/` / `flowcharts/` — sidecar producers for the `get_worksheet` / `get_flowchart` tools (local steps, not Fargate phases)
  - `ops/` — harnesses and one-shot maintenance scripts. The harnesses: `run_graph_regression.py` (65-case end-to-end accuracy harness; `--no-judge` / `--export-rubrics` / `--import-grades` for grading in Claude Code), `run_recall_probe.py` (raw vector recall@k / MRR against any graph id), `build_recall_eval.py` + `attach_gold_queries.py` (gold-query mining and attachment). One-shots: `purge_dedup_losers.py` (with its helpers `purge_corrupt_case_law.py` and `dedup_case_law_docket.py`), `extract_faq_qa_pairs.py`
  - `docker/` — `Dockerfile`, `entrypoint.sh`, `build_and_push.sh`, `requirements.txt`
- **config/** — Shared configuration (model configs, etc.)

### WebSocket Streaming

Responses stream to the frontend via API Gateway WebSocket. The `websocket_utils` layer provides connection management. Lambdas need `WEBSOCKET_CALLBACK_URL` and `SESSIONS_TABLE_NAME` env vars.

### GraphRAG Data Model

Neptune Analytics graph with 1024-dim vectors and IAM auth. **Live graph: `g-svphgiu4k6`** (re-indexed WPAM, 2026-09-18).

The graph is **not a CDK resource**: it is created and loaded out of band and selected by the single `neptuneGraphId` context pinned in `infra/cdk.json`. `infra/stacks/stack.ts` reads it and fails synth if it is missing (no fallback), then feeds both consumers — the retrieval Lambda (env + IAM) and the Fargate ingestion task (env `NEPTUNE_GRAPH_ID` + task-role IAM). So a routine load with no flags lands on the live graph; `--graph-id` remains an explicit override for a staging/blue-green graph (whose ARN must be added to the task role first — see `infra/README.md` for the blue/green and rollback procedure).

**Node labels:** `Framework`; one label per document type (`Constitution`, `Statute`, `CaseLaw`, `AdminRule`, `AssessmentManual`, `Advisory`, `Guide`, `FormInstruction`, `FAQ`, `IAOStandard`, `USPAPStandard`); `Chunk` (with vector embeddings). Citation stubs are `Statute`/`AdminRule` nodes with `stub = true`; there is no `Document` label.

**Authority hierarchy (9 levels, by legal precedence):**
Constitution (1) → Statutes (2) → Case Law (3) → Admin Rules (4) → WPAM (5) → FAQs (6) → Gov Pubs (7) → IAAO (8) → USPAP (9)

**Edge types (what the loader actually writes):**
- Authority: `CITES` (Chunk→Statute, Chunk→AdminRule, Statute→CaseLaw)
- Hierarchy: `PART_OF` (Section→Chapter, Subsection→Section), `BELONGS_TO` (Doc→Framework), `EXTRACTED_FROM` (Chunk→Doc), `DERIVED_FROM` (Framework→Framework, e.g., IAAO→Gov Pubs)
- Resolution: `DEFINED_BY` (Statute/AdminRule stub→Chunk)

`IMPLEMENTS`, `HAS_SUBSECTION`, and `COVERS_TOPIC` appear in older docs but no
load phase creates them; `get_neighbors` no longer offers them as `edge_types`.

**S3 bucket structure:** `raw/{category}-{clean-name}/{category}-{clean-name}.pdf` + `.metadata.json`; case law is `raw/case-law/{reporter}/{slug}.txt` + `.metadata.json`

**Ingestion config:** `tools/ingestion/config/ingest_config.yaml` — defines frameworks, doc types, chunking params and alias enrichment.

**Document manifest:** `tools/ingestion/config/document_manifest.yaml` — single source of truth for every corpus URL except case law (~850 entries; news pages dominate). Most entries are plain URL strings; an entry may instead be a `{url, doc_id, title, effective_date}` dict when the derived id or title is wrong (e.g. WPAM Volume 2, registered with a year-less `doc_id` so it is never edition-deduped against Volume 1 — see docs/tasks.md Task 69). `make_doc_id()` in `scrape_documents.py` derives stable S3 keys from category + URL with special handling for statutes (chapter number), admin rules (Tax chapter), WPAM (year), IAAO (CamelCase splitting + typo fix), and USPAP.

### PDF Processing Pipeline (`tools/ingestion/chunking/`)

PyMuPDF-first extraction. `pdfChunker.py` routes by source-id prefix to strategy-specific chunking (statute, admin_rule, wpam, general). Each chunk gets `start_page`/`end_page` metadata for citation linking. Quality gate in `pymupdf_extractor.py` (`extraction_looks_good()`) decides whether the PyMuPDF result is usable.

**The Textract fallback is skipped unless `TEXTRACT_STAGING_BUCKET` is set.** The async Textract path needs a staging bucket for its output, and the Fargate task definition deliberately leaves that var unset. When PyMuPDF fails the gate and no staging bucket is configured, `pdfChunker` logs the skip and keeps the PyMuPDF result rather than failing the document. The corpus is digital-native, so this is rare — but treat "Textract fallback" as opt-in infrastructure, not an automatic safety net.

### TID Worksheet Tool (`.xlsx` — separate from the graph)

The 4 TID base-value workbooks on the master list (`tidbase`, `tidsub`, `decrement`, `tidbase-ppremoval`) are Excel *data-entry forms*, not PDFs, so they never enter the Neptune graph. Instead they are served to the agent through a dedicated retrieval-side tool pair — chosen over graph ingestion because the forms are re-issued annually, embed poorly as flattened grids, and need exact line/column lookup.

- **Offline extractor** (`tools/ingestion/worksheets/extract_worksheets.py`): openpyxl parses each `.xlsx` into a structured JSON sidecar (labels / formulas / instructions per *visible* sheet), dropping the hidden `CoMuniData` lookup sheet and formula plumbing (`=SUM`, `VLOOKUP`, cross-sheet refs). Writes `s3://{raw-bucket}/worksheets/{worksheet_id}.json`. Run at the annual refresh (see command under Scraping & Content Refresh) — a lightweight local step, NOT a Fargate phase.
- **Retrieval tools** (`backend/lambdas/agentic_retrieval/worksheets.py` + `list_worksheets` / `get_worksheet` in `agent_tools/`): read the sidecars with per-container caching, mirroring the `list_sections` / `get_section` idiom. Formulas are **described, never evaluated** — the agent presents the method and lets the user apply their own numbers (no computed-dollar liability). Registry of available worksheets lives in `WORKSHEET_REGISTRY`.
- **Answer pattern** (see the TID WORKSHEETS section of the `agenticRetrieval` prompt): stitch the worksheet skeleton with the already-ingested narrative rules in the instruction PDFs (`form_instructions-*`) and `tif-manual`. Cite the worksheet by its `worksheet_id`.
- Reuses the existing raw-bucket read grant — no IAM/CDK change to add a worksheet. Scope: TID base-value work only; does NOT cover the levy limit worksheet, TID net-new-construction, or the TID Annual Report.

### Citation Support

Chunks carry `s3_key`, `start_page`, `end_page` metadata through the full pipeline (case-law chunks carry no page fields). Citation cards link to each document's public `source_url` (docs.legis.wisconsin.gov, revenue.wi.gov, iaao.org, courtlistener.com, ...) with `#page=N` fragments for direct PDF page links; no presigned URLs are generated.

**Case law is ingested as selective opinion chunks, not stubs.** `ingest_case_law.py` finds citations in statute-PDF hyperlinks and pulls metadata and full opinion text from CourtListener into `raw/case-law/{reporter}/{slug}.txt`. Extract (which prefers that `.txt` over any JSON stub beside it) writes a Nova 2 Lite holding-summary chunk, then the majority opinion's issue/holding synopsis, legal analysis and disposition via `chunking/case_law.py`; captions, facts, separate opinions and notes are dropped. About 1,117 of 1,146 cases are chunked (~9k chunks, no page numbers), with chunk-level `CITES` to the statutes each chunk names. Cases without opinion text stay chunkless metadata nodes. Cards link to the node's `source_url` (CourtListener, or docs.legis.wisconsin.gov); a Google Scholar search link is only a fallback. The full opinion stays in S3 for `fetch_case_opinion` and the Phase B opinion backfill.

## Key Conventions

- **Python Lambdas use Pydantic v2** for input validation and serialization. Models use `BaseModel` with `model_validate()` / `model_dump()`.
- **CamelCase serialization** — `CamelCaseModel` base class in shared types converts snake_case Python to camelCase JSON via alias generator.
- **Lambda bundling** — Python deps are installed during CDK synth via Docker bundling (pip install in bundling image). Each Lambda in `backend/lambdas/` has its own `requirements.txt`.
- **CDK context flags** — `stackName`, `domainName`, `hostedZoneName`, `hostedZoneId` are passed via `-c` flag. `neptuneGraphId` is pinned in `infra/cdk.json` (synth fails without it; `-c neptuneGraphId=...` overrides for a one-off). There is no `useGraphRAG` flag — nothing reads it. `sso` (optional, off when absent) federates DOR's identity provider into Cognito — see `infra/README.md` "DOR single sign-on".
- **Embedding model** — Titan Embed Text V2 (1024 dimensions) used throughout for both Bedrock KBs and Neptune vector search.
- **Bedrock model IDs** — Inference profiles require the full format: `us.anthropic.claude-sonnet-4-6` (not bare model IDs or old `-v1:0` suffix forms). Check `aws bedrock list-inference-profiles` for valid IDs.
- **Region in scripts** — `tools/ingestion/*.py` use `os.environ.get("AWS_REGION", "us-east-1")` for boto3 clients. Always set `AWS_REGION` explicitly when running locally.
- **SSL certs on macOS** — Set `AWS_CA_BUNDLE` to the certifi cert path when running ingestion scripts. Without this, Python 3.13+/3.14 may fail with `SSLError: [Errno 2] No such file or directory` after ~200 S3 calls.
- **Ingestion Docker image** — The Fargate task runs from a Docker image in ECR, NOT from the local filesystem. Any change to `tools/ingestion/` (including `chunking/`) or `tools/ingestion/docker/requirements.txt` will NOT take effect on Fargate until you rebuild and push: `cd tools/ingestion/docker && ./build_and_push.sh`. Forgetting this is the #1 cause of "my fix didn't work" on Fargate.

## WebSocket Contract

**Every message shape lives in exactly two files: `backend/layers/websocket_utils/models.py` (Pydantic, the wire truth) and `frontend/types/message-types.ts` (Zod). Read those before assuming a field exists.** Today the union covers `documents`, `faq`, `flowchart`, `answer-event`, `fragment`, `agent-event`, `error` (which carries the failed `queryId`) and `choices`. Note that `streamId` and `responseType` differ (`agent-trace`→`agent-event`; `resources`→`documents`/`faq`/`flowchart`) — the frontend only validates `streamId` against its enum (and skips `heartbeat`); routing is by `responseType`. Keepalive heartbeats are raw `{"streamId": "heartbeat", "body": {}}` frames, deliberately outside the typed contract on both ends.

`ChoicesContent` (sent only by the adequacy judge's CLARIFY) carries `choices: list[str]` plus two optional fields the frontend uses to render one lifted clarification block between the answer and the sources:

- `question` — the single question to put to the user
- `axis` — short noun phrase naming the fact being asked about ("property classification")

Any change to messages sent over WebSocket (adding fields, changing `responseType` values, adding new message types, modifying trace/logging payloads) **must** update all three of:

1. **Backend** — Python models in `backend/layers/websocket_utils/models.py` and the sender in `backend/layers/websocket_utils/utils.py`, which derives each frame's `streamId` from the model class
2. **Frontend** — Zod schemas in `frontend/types/message-types.ts` (the `MessageUnionSchema` discriminated union and `WebSocketMessageSchema`)
3. **Handler** — The `messageHandler` switch in `frontend/src/hooks/use-websocket-chat.ts`

The frontend validates every WebSocket message via `WebSocketMessageSchema.parse()`. If the backend sends a `responseType` or shape that isn't in the Zod union, the **entire frame is dropped** and an error is shown to the user. This applies to trace/logging messages too. Use `.nullish()` not `.optional()` for new Zod optional fields — Pydantic serializes unset `Optional` as `null`, which `z.optional()` rejects.

## Chat History & Activity Data (DynamoDB)

The **ChatHistoryTable** stores every user query and bot response. When the user asks for recent queries, chat responses, or activity data, query DynamoDB directly rather than parsing CloudWatch logs — DynamoDB has the complete structured data.

**Table name:** `WisconsinBotGraphRAG-WisconsinSessionsStackNestedStackWisconsinSessionsStackNestedStac-1P3H46X50M51H-ChatHistoryTableA22BA13C-GTH2UH9SGD0W`

**Schema:**
- Partition key: `queryId` (String, UUID)
- GSIs: `sessionIdKey` (partition `sessionId`, sort `timestamp`) and `activityIndexV3` (partition `gsi1pk`, sort `timestamp`)
- Attributes: `queryId`, `sessionId`, `gsi1pk` (`"ALL"`), `query`, `answer`, `timestamp` (ISO 8601), `resources`, `trace` (JSON), optional `clarification`, `flowchart`; legacy items may carry `faqs`/`documents`
- Feedback attributes (set via `POST /session/{id}/feedback`): `thumbUp` (BOOL), `feedback` (String), `rating` (`up`/`mid`/`down`), `richFeedback`, `feedbackSubmittedAt`

**CLI examples:**
```bash
# Get all items (full scan):
AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 aws dynamodb scan \
  --table-name "WisconsinBotGraphRAG-WisconsinSessionsStackNestedStackWisconsinSessionsStackNestedStac-1P3H46X50M51H-ChatHistoryTableA22BA13C-GTH2UH9SGD0W" \
  --output json > /tmp/chat_history.json

# Filter to recent items (e.g. last week):
AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 aws dynamodb scan \
  --table-name "WisconsinBotGraphRAG-WisconsinSessionsStackNestedStackWisconsinSessionsStackNestedStac-1P3H46X50M51H-ChatHistoryTableA22BA13C-GTH2UH9SGD0W" \
  --filter-expression "#ts >= :cutoff" \
  --expression-attribute-names '{"#ts": "timestamp"}' \
  --expression-attribute-values '{":cutoff": {"S": "2026-06-14"}}' \
  --output json

# Get items with thumbs-down feedback:
AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 aws dynamodb scan \
  --table-name "WisconsinBotGraphRAG-WisconsinSessionsStackNestedStackWisconsinSessionsStackNestedStac-1P3H46X50M51H-ChatHistoryTableA22BA13C-GTH2UH9SGD0W" \
  --filter-expression "thumbUp = :val" \
  --expression-attribute-values '{":val": {"BOOL": false}}' \
  --output json
```

**Admin dashboard:** `/admin/activity` in the frontend. **Every `/admin/*` page requires the `Admins` Cognito group** — server-side via `require_admin()` on each `/admin/*` API route, and client-side via `hasAdminGroup` in `auth-context` + `<ProtectedRoute requireAdmin>` in the admin layout (non-members see an "Admin access required" panel). The group itself is ensured by CDK (`infra/stacks/admins-group.ts`, an idempotent CreateGroup, since `cdk import` cannot reach the nested stack); **membership** is still added by hand (`aws cognito-idp admin-add-user-to-group ... --group-name Admins`). The activity page fetches a paginated summary via `GET /admin/activity` (detail via `/admin/activity/{queryId}`), caches it locally for 5 minutes with a manual sync override, and filters by time range, feedback status, and text search.

Other admin pages: `/admin/chunks` reads the pre-embedding `extracted/` artifacts from S3 via `GET /admin/chunks/{docId}/index` (metadata only, paginated) + `GET /admin/chunks/{docId}/text` (text on demand) — never Neptune. `/admin/canvas` visualizes a retrieval run and mirrors the current tool registry. `/admin/ingest` ingests a document by URL.

**When user asks about recent queries or chat activity:** Prefer DynamoDB scan over CloudWatch logs — it returns structured data with the full question, answer, feedback, and timestamps. Offer to use the admin API endpoint or direct CLI scan depending on context.

## Investigating a Query (Feedback Triage)

When the user provides a **queryId** (UUID), follow this two-step process to get full context:

**Step 1 — Get chat history from DynamoDB (instant, O(1) lookup by partition key):**
```bash
AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 aws dynamodb get-item \
  --table-name "WisconsinBotGraphRAG-WisconsinSessionsStackNestedStackWisconsinSessionsStackNestedStac-1P3H46X50M51H-ChatHistoryTableA22BA13C-GTH2UH9SGD0W" \
  --key '{"queryId": {"S": "<QUERY_ID>"}}' \
  --output json
```
Extract: `query`, `answer`, `feedback`, `thumbUp`, `timestamp`, and `resources` (nested under `.M.data.M`).

**Step 2 — Get the agentic retrieval trace from CloudWatch:**

Log group: `/aws/lambda/WisconsinBotGraphRAG-Wisc-AgenticRetrievalFunction-AsC0c2SWW4Hf`

**IMPORTANT TIMING NOTE:** The DynamoDB `timestamp` is when the response finished streaming (end of Phase B). The Lambda logs start 30-60 seconds BEFORE that timestamp (Phase A retrieval + Phase B streaming). Always search a window starting **90 seconds before** the DynamoDB timestamp.

**Preferred approach — get-log-events on the most recent stream, then grep:**

Lambda reuses log streams within the same execution environment. The most recent stream(s) usually contain the query. This is faster and more reliable than `filter-log-events` (which has indexing lag and tokenizes UUIDs poorly).

```bash
# 1. List recent streams:
AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 aws logs describe-log-streams \
  --log-group-name "/aws/lambda/WisconsinBotGraphRAG-Wisc-AgenticRetrievalFunction-AsC0c2SWW4Hf" \
  --order-by LastEventTime --descending --limit 5 \
  --output json | jq '.logStreams[] | {name: .logStreamName, lastEvent: (.lastEventTimestamp / 1000 | todate)}'

# 2. Fetch events from the stream and grep for queryId:
#    Use a start-time ~90s before the DynamoDB timestamp to catch Phase A start.
#    Example: if DynamoDB says 04:03:18, compute epoch for 04:01:45.
AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 aws logs get-log-events \
  --log-group-name "/aws/lambda/WisconsinBotGraphRAG-Wisc-AgenticRetrievalFunction-AsC0c2SWW4Hf" \
  --log-stream-name '<STREAM_NAME>' \
  --start-time <EPOCH_MS_MINUS_90s> \
  --no-paginate --output json | jq '.events[] | .message' -r | grep "<QUERY_ID>"
```

**Epoch conversion (macOS):**
```bash
# ISO to epoch ms (strip timezone suffix first):
python3 -c "from datetime import datetime; print(int(datetime.fromisoformat('2026-06-28T04:03:18+00:00').timestamp() * 1000))"
```

**Fallback — filter-log-events (slower, but no stream guessing):**
```bash
# Compute EPOCH_MS from the DynamoDB timestamp, then search a wide window BEFORE it:
AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 aws logs filter-log-events \
  --log-group-name "/aws/lambda/WisconsinBotGraphRAG-Wisc-AgenticRetrievalFunction-AsC0c2SWW4Hf" \
  --start-time $((EPOCH_MS - 90000)) --end-time $((EPOCH_MS + 5000)) \
  --filter-pattern "<QUERY_ID>" \
  --output json | jq '.events[] | .message' -r
```

**If filter-log-events returns nothing:** The CloudWatch filter pattern tokenizer splits on hyphens, so UUID patterns may not match. Fall back to `get-log-events` on the stream + local grep (Step 2 above), which does a simple string search on the full message text.

**Key structured log events to look for (all keyed by `query_id`):**
- `agentic_retrieval_request_received` — confirms the request hit the Lambda (this is the TRUE start time)
- `agent_tool_call` — each tool invocation (vector_search, search_document, get_section, get_neighbors, prepare_answer)
- `agent_tool_result` — tool output summary (chunk counts, doc IDs discovered)
- `wpam_dedup` — shows edition filtering/dedup decisions
- `agent_loop_complete` — final stats (turns, cited docs, discovery map)
- `answer_stream_complete` — Phase B finished (this timestamp ≈ DynamoDB timestamp)

**What to provide:** The **queryId** is the fastest identifier — it's a direct DynamoDB key and a unique grep token in logs. A timestamp alone requires a scan + stream correlation.

**Report format:** When presenting investigation results, use this structure:

1. **Summary table** — query ID, timestamps, total latency (retrieval vs. streaming breakdown), turns used, docs discovered (by source: vector-search vs. graph-neighbor), chunks accumulated, cited doc count, feedback status.
2. **Tool loop table** — columns: Turn, Tool, Input/Query, Latency. One row per tool call.
3. **Cited sources list** — doc ID + short description for each cited document/FAQ.
4. **Notable observations** — good agent behavior worth preserving, potential issues (e.g., missing nodes, hallucinated citations, unnecessary turns), and performance notes.

## Prompt Management

All LLM prompts are externalized to `config/model_configs.toml` and loaded from DynamoDB at Lambda cold-start. The TOML is the source of truth; DynamoDB is the runtime store.

**Entries:** `agenticRetrieval` (Phase A system prompt), `answerStream` (Phase B answer generation, including how to honor the `## RETRIEVAL FINDING` block), `adequacyJudge` (the judge's rubric + output schema), and `personaGovernment` / `personaCitizen` (persona suffixes).

`backend/lambdas/agentic_retrieval/_prompt_fallback.py` mirrors `agenticRetrieval`, `answerStream` and `adequacyJudge` byte-identically as the fallback used when the DynamoDB read fails (the persona suffixes have no fallback). Regenerate it from the TOML whenever a prompt changes — `backend/lambdas/agentic_retrieval/tests/test_prompt.py` pins load-bearing phrases.

**Iteration workflow:**
```bash
# Edit the prompt in the TOML, then push to DynamoDB without a full deploy:
AWS_PROFILE=<your-profile> AWS_REGION=us-east-1 python tools/upload_model_configs.py --only agenticRetrieval
```

**Convention:** When committing changes to `config/model_configs.toml`, always run `tools/upload_model_configs.py` afterward so DynamoDB matches git. `cdk deploy` does NOT write prompt content to DynamoDB — only the upload script does. `cdk deploy` is only needed when the infra itself changes (new env vars, table permissions, etc.).

## Deployment

- **us-east-1** — GraphRAG production stack (`WisconsinBotGraphRAG`). All GraphRAG development deploys here.
- **AWS profile** — commands throughout this doc use `<your-profile>` as a placeholder. Substitute the name of your own AWS CLI/SSO profile (the one with access to this account), or export `AWS_PROFILE` once so you can drop the flag. The ingestion shell scripts and Python CLIs read `AWS_PROFILE` and otherwise fall back to the CLI's `default` profile.
- Run `cdk diff` before every deploy to verify only additive changes.
