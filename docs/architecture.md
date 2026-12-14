# Architecture

The chatbot answers Wisconsin property-tax questions from a corpus of statutes, case law,
administrative rules, the Wisconsin Property Assessment Manual (WPAM), DOR guides, FAQs and
appraisal standards. A single Lambda researches each question with Claude over a Neptune
Analytics graph, checks the research with a second model, and streams a cited answer to the
browser over a WebSocket.

How the corpus gets into the graph is in [ingestion.md](ingestion.md). Running the system
(logs, investigating a query, prompts, scaling) is in [operations.md](operations.md). The
CDK stacks are described in [infra/README.md](../infra/README.md).

![Architecture diagram](architecture/architecture.png)

## Components

| Component | Code | Role |
| --- | --- | --- |
| Web app | `frontend/` (Next.js on CloudFront) | Chat UI, source cards, live trace, admin pages |
| HTTP API + Chat API Lambda | `backend/lambdas/chat_api/main.py` | Sessions, history, feedback, `/admin/*`; accepts a question and emits an EventBridge event |
| WebSocket API | `backend/lambdas/websocket/` | `$connect` / `$disconnect` only; the server pushes frames, the client never sends any |
| AgenticRetrieval Lambda | `backend/lambdas/agentic_retrieval/` | Research loop, adequacy judge, answer stream, persistence |
| Neptune Analytics graph | created outside CDK, pinned by `neptuneGraphId` in `infra/cdk.json` | Documents, chunks, citation edges, 1024-dim vector index |
| Bedrock FAQ knowledge base | `infra/stacks/graphrag-stack.ts` | DOR FAQ question/answer pairs, one file per pair |
| S3 raw bucket | `infra/stacks/graphrag-stack.ts` | Full case-law opinion text, worksheet and flowchart sidecars |
| DynamoDB | sessions, chat history, model config, FAQ URLs, rate limits | State and prompts |
| Lambda layers | `backend/layers/websocket_utils`, `backend/layers/chat_contracts` | WebSocket message models and sender; shared chat request/response contracts |

Models, all through Amazon Bedrock:

| Use | Default model | Setting |
| --- | --- | --- |
| Research loop, query refinement, answer stream | `us.anthropic.claude-sonnet-4-6` | `AGENTIC_MODEL_ID` |
| Adequacy judge | `us.anthropic.claude-haiku-4-5-20251001-v1:0` | `ADEQUACY_JUDGE_MODEL_ID` |
| Query and router embeddings | Titan Embed Text V2, 1024 dimensions | fixed |

Model ids must be inference-profile ids (`us.anthropic....`). The Bedrock adapter
(`streaming/bedrock.py`) sends `temperature` only to models that accept it; Claude Sonnet 5
and Opus 5 class models reject it and take `output_config.effort` instead.

## Request lifecycle

1. The browser calls `POST /session/{id}/message`. The Chat API checks session ownership
   and the per-user rate limit (see [security.md](security.md)), writes a pending row
   (query, empty answer) to the chat-history table so a reload can restore the in-flight
   question, and puts a `ChatMessageReceived` event with source `wisconsin-dor.chat-api`
   on the default bus. The event detail is a `UserQuery {query, query_id, session_id,
   persona}` from `backend/layers/chat_contracts/models.py`; `persona` is `citizen` or
   `government`. The HTTP response returns the `queryId`.
2. The EventBridge rule `TriggerGraphRAGMessageProcessing` passes `$.detail` straight to
   the AgenticRetrieval Lambda (`retryAttempts: 0`, `maxEventAge: 3 minutes`). The Lambda
   runs Python 3.12 with a 120 s timeout and 512 MB. Its entry point is
   `handler.py::handler`.
3. The handler loads the session's chat history and runs `resolve_pending_clarification`
   (see [Clarification round trip](#clarification-round-trip)).
4. Phase A, the research loop (`loop/phase_a.py`), seeds turn 0 and lets Claude call tools
   until it calls `prepare_answer` with the cited document ids and an answer plan.
5. The adequacy judge (`adequacy_judge.py`) reads the plan against everything retrieved and
   returns a `Finding` with verdict `ANSWER`, `CLARIFY` or `DECLINE`.
6. Phase B (`loop/phase_b.py`) sends source cards, then streams the answer with no tools,
   with the finding injected into its context. A `CLARIFY` finding also sends a `choices`
   frame.
7. `save_chat_history` (`chat_history.py`) overwrites the pending row with the query,
   answer, resources, trace, any flowchart and any pending clarification.

On an unhandled exception the handler logs `agentic_retrieval_failed` and sends an `error`
frame carrying the `queryId` (`websocket_utils/reporting.py::report_error`).

A single `query_id` threads through the logs, the WebSocket frames and the DynamoDB row.
The structured log events and how to follow one query are in
[operations.md](operations.md).

## Phase A: the research loop

`run_agentic_loop` in `loop/phase_a.py`.

### Turn 0 seeds

Before Claude takes a turn, the loop runs these deterministic steps and writes their
results into the message list as synthetic `toolUse` / `toolResult` pairs:

1. **Follow-up refinement.** When the session has history, `_auto_refine`
   (`agent_tools/executor.py`) asks the agent model to rewrite the question so it stands on
   its own and to extract an optional `target_wpam_year`. The rewrite is the search query
   for the seeds below. Without history the user's text is used as is.
2. **Flowchart router** (`flowchart_router.py`). Embeds candidate phrasings and scores them
   by cosine similarity against each flowchart's router description. Candidates are scored
   in order, user's own words first: the message, then the previous question when the
   message is a short follow-up, then the refined query. The first candidate that clears
   the gate wins:
   `top >= 0.45` and `top - second >= 0.20` and `top >= 1.6 * second`
   (`FLOWCHART_SEED_ABS`, `FLOWCHART_SEED_GAP`, `FLOWCHART_SEED_MARGIN`;
   `FLOWCHART_ROUTER_ENABLED=false` turns the router off). On a match the chart sidecar is
   fetched and seeded as a `get_flowchart` result. A missing sidecar or any router error
   means no seed.
3. **FAQ seed.** `faq_search_direct` (`faq.py`) runs `faq_search` against the Bedrock FAQ
   knowledge base (`toolUseId="faq_search_turn0"`). Claude never writes this query.
4. **Vector-search seed.** `vector_search` runs on the same query
   (`toolUseId="vector_search_turn0"`), with the user's original text passed as
   `original_user_query` so the broad-discovery arm can run (see below).
5. **Steering messages.** If the top FAQ score is at least `FAQ_SCORE_THRESHOLD` (0.70, in
   `config.py`), a user message tells Claude to treat the FAQ as the primary source, still
   ground it in the graph, not contradict it, and cite the FAQ id. If a flowchart was
   seeded, a message tells Claude to walk the chart, ground each step, carry its
   disclaimer, and cite it by its flowchart id. Neither ends the loop early.

Prior turns are prepended as user/assistant messages. Prior answers are flattened to plain
text first (`sanitize_answer_for_history`): link syntax, headings and emphasis are removed.

### The tool loop

`MAX_TURNS = 10` (`config.py`). Each turn calls Bedrock, executes every `toolUse` block in
the reply, and appends the results. The loop:

- calls Bedrock through `converse_with_cache` (`streaming/bedrock.py`), which uses
  `invoke_model` with the Anthropic Messages format and `cache_control` breakpoints for
  prompt caching, and maps the reply back to the Converse shape; `maxTokens=4096`,
  `temperature=0.0` where accepted;
- injects "You are running low on turns. Call prepare_answer NOW..." before the 8th turn;
- turns any tool exception into an `{"error": ...}` result so the model can correct itself;
- compacts `vector_search`, `search_document` and `get_section` results before they go
  back to the model (drops nulls, scores and internal fields); the full chunks stay in
  `all_chunks` for the judge and Phase B;
- records how each document was found (`discovery`: `vector-search`, `statute-backfill`,
  `caselaw-backfill`, `broad-discovery`, `search-document`, `get-section`,
  `graph-neighbor`, `fetched`, `opinion-fetched`, `flowchart-seed`, `flowchart-tool`);
- runs the WebSocket heartbeat thread during each Bedrock call.

The loop ends in one of three ways:

| Exit | What Phase B gets |
| --- | --- |
| `prepare_answer(cited_doc_ids, answer_plan)` | The plan and the cited documents |
| Claude replies with text and no tool call | The text becomes the plan; nothing is cited |
| 10 turns without `prepare_answer` | The last assistant text (marked incomplete) becomes the plan |

### Statute grounding at `prepare_answer`

`ground_plan_statutes` (`loop/grounding.py`) parses statute section references in the
plan (`§ 74.37(4)(a)`, `s. 70.995`, `sec. 70.1105`). For each section whose text was not
retrieved, it fetches up to 4 substantive chunks of that section from the graph and adds
the chapter to the cited documents, at most 3 sections per answer. Only chapters in the
corpus are fetched. The section's conditions and exceptions then reach both the judge and
the writer. Failures are skipped and logged as `plan_statute_grounding`.

### Tools

`TOOL_DEFINITIONS` in `agent_tools/definitions.py` defines 14 tools, dispatched by
`execute_tool` in `agent_tools/executor.py`. All of them only read data.

| Tool | What it does |
| --- | --- |
| `faq_search` | Bedrock FAQ KB retrieve (semantic, `top_k` default 5, max 10). Already run at turn 0; its description tells the model not to call it again. |
| `vector_search` | The 10-stage pipeline below. `top_k` default 10, max 25. |
| `search_document` | Embeds the query, runs a global vector search over-fetched to `SEARCH_DOCUMENT_FETCH_K` (800) and keeps chunks of the target `doc_id` (`top_k` default 5, max 10). If nothing matches and the document has at most `SEARCH_DOC_FALLBACK_MAX` (150) chunks, it falls back to keyword matching. |
| `list_sections` | A document's distinct headings with chunk counts and page ranges. Graph traversal only. |
| `get_section` | Chunks under an exact heading. Without `query`: all chunks in document order. With `query`: loads the stored vectors (`neptune.algo.vectors.get`), ranks by cosine, keeps chunks with z-score at least 0.5 (always at least the top one; plain cosine order on a flat distribution), `top_k` default 5, max 10. With `subsection` (e.g. `49`): returns the chunk(s) that introduce that numbered subsection verbatim, ignoring `query`. |
| `get_document` | Node metadata by id. On a miss, returns the 5 nearest chunks to the id string as `fallback_matches`. |
| `get_neighbors` | Edges from a node, optionally filtered by `edge_types` (`CITES`, `PART_OF`, `BELONGS_TO`, `DERIVED_FROM`, `EXTRACTED_FROM`) and `direction`. Citation stubs are replaced by the chunk they resolve to through `DEFINED_BY`. With `query` the neighbors are ranked semantically (`top_k` default 5, max 10). WPAM dedup applies; `target_wpam_year` selects an edition. |
| `find_case_law` | Resolves a case name, neutral cite (`2018 WI 45`) or reporter cite (`381 Wis. 2d 311`) against a cached index of CaseLaw nodes (refreshed every 15 minutes per container). At most 5 hits, each with `match_kind`; optional `statute_id` limits it to cases that cite that statute. |
| `fetch_case_opinion` | Full opinion text from `raw/case-law/{reporter}/{slug}.txt` in the raw bucket, cut at 40,000 characters (`MAX_OPINION_CHARS`). Returns a Google Scholar search URL when the text is not stored. |
| `list_worksheets` / `get_worksheet` | TID worksheet registry and one worksheet's structure. See [Worksheets and flowcharts](#worksheets-and-flowcharts). |
| `list_flowcharts` / `get_flowchart` | Flowchart registry and one chart. A close misspelling of an id resolves to the registered chart. |
| `prepare_answer` | Terminal. `cited_doc_ids` (required) and `answer_plan`. No answer text. |

Only documents in `cited_doc_ids` become source cards.

`frontend/src/app/admin/canvas/backend-tools.ts` mirrors the tool list for the admin
canvas page, and a frontend test fails if a tool has no pane there. Adding a tool means
updating `definitions.py`, `executor.py`, the trace summaries in `tracing/summaries.py`,
the canvas mirror, and the `agenticRetrieval` prompt.

### The `vector_search` pipeline

`VECTOR_SEARCH_STAGES` in `agent_tools/pipeline.py` runs these stages in order. Each is a
module in `agent_tools/stages/` with `run(ctx: StageContext)`. Stages 1-6 build the main
result set; stages 7-10 add related material under separate keys in the tool result.

| # | Stage | What it does |
| --: | --- | --- |
| 1 | `auto_refine` | Rewrites the query with the agent model into assessment vocabulary, using chat history, and extracts `target_wpam_year`. On error the query is used unchanged. Runs on every `vector_search` call. |
| 2 | `neptune_search` | Embeds the refined query and fetches `top_k * 6` chunks from the vector index. |
| 3 | `wpam_dedup` | Collapses WPAM editions (see [WPAM editions](#wpam-editions)). |
| 4 | `diversity_cap` | At most `DIVERSITY_CAP_PER_DOC` (3) chunks per document. |
| 5 | `authority_quota` | Fills `top_k` by reserving slots, in relevance order, for statutes and constitution (`authority_level` 1-2, `AUTHORITY_QUOTA_STATUTE` = 3), WPAM (level 5, `AUTHORITY_QUOTA_WPAM` = 2) and FAQs/guides (levels 6-7, `AUTHORITY_QUOTA_GUIDES` = 2), then the rest. Snapshots the top `STATUTE_BACKFILL_SOURCE_GATE` (3) chunks for stage 8. |
| 6 | `authority_tiebreak` | Buckets scores in steps of 0.03; inside a bucket, higher authority sorts first. |
| 7 | `citation_extraction` | Regex-extracts Wisconsin case citations (`\d+ Wis. 2d \d+`, `\d+ N.W.2d/3d \d+`, `\d{4} WI [App] \d+`) from the result text and resolves them with `MATCH (n:CaseLaw) WHERE n.citation IN $citations`. Output: `related_case_law` (metadata only). |
| 8 | `statute_backfill` | From the snapshot chunks that are not statutes, follows chunk-level `CITES` to a statute stub and `DEFINED_BY` to the statute's own chunk. Ranked by how many source chunks cite it, then best source rank; skips chunks already in the results; at most `STATUTE_BACKFILL_CAP` (3). Output: `statute_backfill`. |
| 9 | `caselaw_backfill` | Takes the statute stubs from stage 8 plus statute chunks in the results (first 5 stubs), traverses `(:Statute)<-[:CITES]-(:Chunk)-[:EXTRACTED_FROM]->(:CaseLaw)`, fetches up to `CASELAW_CHUNK_FETCH_K` (200, ceiling `CASELAW_CHUNK_HARD_CAP` 300) candidate chunks with their vectors, ranks them against the query, prefers distinct cases (`CASELAW_CHUNK_MAX_PER_CASE` = 1, then one more each), up to `CASELAW_BACKFILL_CAP` (5). Output: `caselaw_backfill`. |
| 10 | `broad_discovery` | Only when `original_user_query` is passed, which is the turn-0 seed, and it differs from the refined query: searches again on the user's own words with the same dedup and cap and keeps chunks from documents not already in the results. Catches news and guides that a keyword-heavy query misses. Output: `broad_discovery`. |

Stages 7-10 are best effort: a failure logs a warning and leaves the rest of the result
intact. Chunks from `statute_backfill`, `caselaw_backfill` and `broad_discovery` are added
to `all_chunks` and can be cited.

All numeric settings above are Lambda environment variables. Their defaults, types and
ranges are in `config/retrieval.toml`: CDK reads that file (`infra/lib/retrieval-config.ts`)
to set the Lambda environment, and `config_validator.py` checks any variable that is
present against it at cold start. The validator logs mismatches and never fails the Lambda.

## Adequacy judge

`judge_answer_plan` in `adequacy_judge.py` runs on every question, between Phase A and
Phase B. It reads the question, chat history, the answer plan (or the fallback text) and
the text of every retrieved chunk. Cited documents come first and are labelled
`CITED BY THE PLAN`; the rest are labelled `retrieved, not cited`, so the judge can see
branches the plan did not take. Evidence is capped at `ADEQUACY_JUDGE_MAX_CONTEXT_CHARS`
(40,000) characters, 2,400 per chunk, and is spent document by document in that order. The
judge answers through a forced tool call with a fixed schema and returns a `Finding`:

| Verdict | Meaning | Effect |
| --- | --- | --- |
| `ANSWER` | The plan rests on retrieved material (gaps are listed as unsupported). An honest "not in my materials" plan is an ANSWER. | Phase B writes the answer. |
| `CLARIFY` | The answer turns on a fact the user did not give and the sources diverge on it. | Phase B writes what the evidence supports; the question and options go out as a `choices` frame. |
| `DECLINE` | Nothing retrieved bears on the question. | Phase B writes a short, plain refusal. |

The `Finding` also carries `supported`, `unsupported`, a one-line `rationale`, and for
`CLARIFY` a `Clarification(axis, question, options)` derived from the sources.

Code-level guards in `parse_finding`:

- `DECLINE` becomes `ANSWER` when the judge also reports `relevant_material_found: true`.
- `CLARIFY` becomes `ANSWER` when `question_omits_the_fact` is `false`, or when there is no
  question or fewer than 2 options.
- Options are capped at 6: up to 5 alternatives plus the escape option ("Answer in general
  terms"), which is always last.
- An unknown verdict becomes `ANSWER`.
- Any exception returns `ANSWER` (fail open). `judge_answer_plan` never raises.

The judge never writes text the user sees. `render_finding_block` turns the finding into a
`## RETRIEVAL FINDING` block in the Phase B context, and the `answerStream` prompt says the
finding wins where it and the plan disagree. The verdict is logged as `adequacy_judged` and
emitted as a trace phase.

### Clarification round trip

When the finding is `CLARIFY`, the handler sends `ChoicesMessage(choices, question, axis)`
after the answer stream and stores `{axis, question, options, original_query}` as
`clarification` on the chat-history row. `original_query` is the resolved query, so a
chain of clarifications keeps accumulating context.

On the next message, `resolve_pending_clarification` looks at the last turn's stored
`clarification`:

- The message equals an option (case-insensitive): the question becomes
  `"<original> (<axis>: <option>)"`. The last option, the escape, restores the original
  question unannotated.
- The message is free text of at most 12 words with no `?`: treated as the user typing the
  value, annotated the same way.
- Anything else is a new question and passes through unchanged.

The resolved question drives retrieval, the router and the judge; the raw message is what
is saved. A resolution is logged as `clarification_reply_resolved`.

## Phase B: the answer stream

`handler.py` orchestrates Phase B; the parts are in `loop/phase_b.py`.

1. **Opinion backfill.** For up to 3 cited case-law documents (`case-law-*`) whose opinion
   was not already fetched with `fetch_case_opinion`, the handler looks up the citation
   and fetches the opinion text from S3. The opinion then replaces that case's card
   content. Cases ingested without opinion text are skipped.
2. **Source cards.** `build_rag_documents` (`rag_documents.py`) builds one `RAGDocument`
   per cited document from its chunks and graph metadata. Case-law cards with the same
   case title are collapsed, and a cited `flowcharts-*` id gets a card pointing at the
   printed chart in the WPAM. The FAQ card is the high-confidence FAQ set (top 3) when the
   seed cleared 0.70, otherwise only the FAQs the plan cited.
3. **Delivery.** `send_resources` (`streaming/delivery.py`) sends documents in batches,
   then the FAQ card, then the flowchart if one was seeded or fetched.
4. **Context.** `build_answer_context` assembles the last 3 history turns (answers cut to
   500 characters), the question, the answer plan, the `## RETRIEVAL FINDING` block, the
   cited documents with their chunks grouped by heading (2,000 characters per chunk, the
   first 3,000 characters of any opinion), a section-to-page index for each statute
   chapter involved, and the list of document ids to cite.
5. **Stream.** `stream_answer` calls `converse_stream_with_cache`
   (`invoke_model_with_response_stream`, no tools) with the `answerStream` system prompt
   plus the persona suffix for `citizen` or `government`. It sends `answer-event: start`,
   batches text deltas into fragments of at least 30 characters, runs the heartbeat, and
   ends with `answer-event: stop` carrying the complete answer.
6. **Clarification and persistence** as described above.

### Link repair and URL guard

Every fragment passes through two deterministic filters before it is sent, and the full
answer passes through them again before it is saved (`finalize_answer_links`). A fragment
is held back while a Markdown link or URL is still open, up to 600 characters, so each
link is checked whole. Both filters are idempotent.

- **`repair_citation_links`** (`loop/link_repair.py`) only touches links whose label
  carries a statute section or a `Tax` rule number.
  - A citation-style label pointing at the wrong document (`[§ 61.19](doc:wpam-...)`) is
    repointed to `statutes-61`, provided that chapter was retrieved or is in the corpus
    list `KNOWN_STATUTE_CHAPTERS`. Otherwise the link is stripped to plain text.
  - Admin-rule links (`Tax 18.06`) are repointed to `admin_rules-tax-18` when that
    document was retrieved, otherwise stripped.
  - A sentence-length label that states a claim from a retrieved document keeps its
    target and gains the statute as a second target: a dual link,
    `doc:<primary>#page=<p>&ref=<secondary>#page=<n>`.
  - `#page=N` comes from a retrieved chunk of that section, or from the section index
    built by `statute_section_pages`. That index is built from `list_sections` of each
    statute chapter that is cited or referenced in the chunks or plan, and cached per
    container. A section with no known page is left without one; the repair never
    invents a page.
  - Changes are logged as `answer_link_repaired`.
- **`guard_external_urls`** (`loop/url_guard.py`) cuts any URL that does not appear in the
  answer context back to its bare host name, so the model cannot hand the reader an
  invented page. Email addresses and phone numbers are not edited; ungrounded ones are
  logged for review.

### Fallbacks

- If streaming throws, a non-streaming `bedrock.converse()` regenerates the answer, and
  the handler sends `answer-event: stop` with it so the client replaces the partial text.
- With no WebSocket connection the answer is generated without streaming, only so it can
  be saved.
- When Phase A ended in prose without citing anything (and the verdict is not `DECLINE`),
  Phase B gets every chunk the agent saw. After the stream, cards are built and sent only
  for the retrieved documents the answer actually links.

### Heartbeat

`loop/heartbeat.py` starts a daemon thread during each Bedrock call in Phase A and during
the Phase B stream. Every `WS_HEARTBEAT_INTERVAL` (15) seconds it posts a raw
`{"streamId": "heartbeat", "body": {}}` frame so the API Gateway idle timeout does not
close the connection. A failed post marks the connection dead, and later sends are
skipped.

## Graph data model

Neptune Analytics graph, 1024-dimension vector index, IAM authentication. The retrieval
Lambda's role has only `neptune-graph:ExecuteQuery` and `ReadDataViaQuery` on the pinned
graph. The graph is not a CloudFormation resource; see
[infra/README.md](../infra/README.md) for the pin and blue/green swaps.

### Nodes

| Label | Key properties |
| --- | --- |
| `Framework` | `id` (`FW-STATUTES`, `FW-WPAM`, ...), `title`, `authority_level` |
| One label per document type: `Constitution`, `Statute`, `CaseLaw`, `AdminRule`, `AssessmentManual`, `FAQ`, `Guide`, `Advisory`, `FormInstruction`, `IAOStandard`, `USPAPStandard` | `id`, `title`, `source_key`, `summary`, `source_url`, `doc_type`, `authority_level`, `citation`, `effective_date`, `edition_year` |
| `Chunk` | `id`, `text`, `doc_id`, `source_url`, `chunk_index`, `s3_key`, `start_page`, `end_page`, `heading`, `subheading`, `edition_year`, `content_role`, plus its vector |

- The label map is `doc_types` in `tools/ingestion/config/ingest_config.yaml`.
- Retrieval queries mostly match documents by `id` rather than by label.
- `edition_year` is set on WPAM documents and their chunks only.
- Case-law chunks have no page fields. Their `content_role` marks the holding summary and
  the opinion sections they came from.
- Citation stubs are `Statute` or `AdminRule` nodes with `stub = true` (for example
  `WIS-STAT-70.32`). A stub carries an identity only and resolves to text through
  `DEFINED_BY`.

### Authority levels

| Level | Framework | Parent |
| --: | --- | --- |
| 1 | Constitution | none |
| 2 | Statutes | Constitution |
| 3 | Case Law | Statutes |
| 4 | Admin Rules | Statutes |
| 5 | WPAM | Admin Rules |
| 6 | FAQ | WPAM |
| 7 | Gov Pubs | WPAM |
| 8 | IAAO | Gov Pubs |
| 9 | USPAP | Gov Pubs |

Lower is more authoritative. `authority_quota` and `authority_tiebreak` use these numbers,
and the source cards are grouped by them.

### Edges

| Edge | Direction | Meaning |
| --- | --- | --- |
| `DERIVED_FROM` | Framework → Framework | Precedence chain (e.g. IAAO → Gov Pubs) |
| `BELONGS_TO` | Document or stub → Framework | Framework membership |
| `PART_OF` | Section → Chapter, Subsection → Section | Statute hierarchy |
| `EXTRACTED_FROM` | Chunk → Document | Chunk provenance |
| `CITES` | Chunk → Statute/AdminRule; Statute → CaseLaw | Citation |
| `DEFINED_BY` | Statute/AdminRule stub → Chunk | Resolves a stub to the chunk that holds its text |

The load phases that write each node and edge are described in [ingestion.md](ingestion.md).

## Neptune Analytics constraints

These explain patterns that recur across `graph/neptune_client.py` and the loader.

| Constraint | Consequence |
| --- | --- |
| `execute_query` returns a streaming body under `response["payload"]` | Every helper decodes `json.loads(payload.read())`. Reading `response["results"]` silently yields nothing. |
| `$parameters` are rejected inside `CALL` procedure arguments and variable-length path bounds | `vector_search` inlines the 1,024 floats and `topK` as literals in the Cypher string; the loader upserts one inlined vector per query. |
| `topKByEmbedding` has no pre-filter | Filtering by `edition_year` or document type happens after the search, which is why `vector_search` over-fetches 6× and why `search_document` over-fetches 800 chunks and filters to one document. |
| Overload surfaces as `ThrottlingException` or as `UnprocessableException` about suppressed retries | The retrieval client (`NeptuneClient.query`) retries 3 times with backoff `min(30, 2**attempt)` s, on throttling only, because a long retry chain inside a 120 s Lambda is worse than a failed tool call. The loader (`tools/ingestion/load.py`) retries 8 times, up to 60 s, on both. |
| Large `UNWIND` batches run out of memory | The loader caps batches by total text bytes (`PHASE_5_MAX_BYTES_PER_FLUSH = 50_000`) as well as row count. |
| Capacity floor | 32 m-NCU is the smallest size the corpus fits; 16 is rejected. A full load needs 128. Scaling is in [operations.md](operations.md). |

## FAQ layer

DOR's FAQ pages are a Bedrock knowledge base (Titan V2 embeddings, no chunking, so one file
is one Q&A pair). They are also loaded into the graph under the `FAQ` label.

- The turn-0 `faq_search` runs in code, not by Claude, so the query is the user's text (or
  its follow-up rewrite).
- A top score of at least 0.70 makes the FAQ the primary source for the answer. The loop
  still runs to find citable authority behind it.
- Each FAQ's public page is resolved by `lookup_faq_url` (`faq.py`), a `get_item` on the
  FAQ-URL table keyed by the normalized question. The normalizer must stay identical to
  `tools/ingestion/lib/faq_url_map.py`; `tests/test_faq.py` checks this.

Refreshing FAQs is in [update-knowledge-base.md](update-knowledge-base.md).

## WPAM editions

The graph holds many annual WPAM editions with nearly identical text. Only the current
edition should surface unless the user asks about a specific year.

- **Current year.** `NeptuneClient.current_wpam_year` is the maximum `edition_year` among
  `FW-WPAM` documents, queried once per container.
- **Over-fetch.** `vector_search` always fetches `top_k * 6` candidates, because the
  search cannot filter by edition.
- **Two-pass dedup** (`wpam_dedup.py::dedupe_wpam_chunks`), applied in `vector_search`,
  broad discovery and `get_neighbors`:
  1. WPAM chunks with an `edition_year` and a heading are grouped by normalized heading.
     Each group keeps the chunk from `target_wpam_year` if present, otherwise the newest.
  2. Only WPAM chunks from the allowed years survive: `{current}` or
     `{current, target}`.
- **Target year.** `target_wpam_year` comes from `auto_refine` when the user names an
  edition year. `get_neighbors` accepts it directly.
- **Volume 2.** WPAM chunks without an `edition_year` pass through untouched. WPAM Volume 2
  (Residential, Apartments and Agricultural) is loaded with a year-less doc id and a null
  `edition_year`, so it is never treated as an old edition of Volume 1.
- **Prompt.** The `agenticRetrieval` prompt also tells the model to cite the current
  edition.

How `edition_year` is stamped at ingestion is in [ingestion.md](ingestion.md).

## Case law at query time

Case law is in the graph as `CaseLaw` documents. Most have chunks: a holding summary plus
selected parts of the majority opinion, with chunk-level `CITES` to the statutes they name.
Cases without opinion text are metadata-only nodes. The full opinion text stays in S3. How
cases are found, fetched and chunked is in [ingestion.md](ingestion.md).

A question reaches case law through:

1. plain `vector_search` hits on case-law chunks;
2. `citation_extraction`, for cases named in retrieved text;
3. `caselaw_backfill`, for cases citing the statutes in the results;
4. `find_case_law` and `get_neighbors` on a statute with `edge_types=["CITES"]`;
5. `fetch_case_opinion` on demand, and the Phase B opinion backfill for cited cases.

Case-law cards link to the node's `source_url` (CourtListener or
docs.legis.wisconsin.gov), never to S3. A Google Scholar search link is used only when a
node has no `source_url`.

## Worksheets and flowcharts

Two kinds of content live outside the graph as JSON sidecars in the raw bucket, read by
dedicated tools with per-container caching.

| | TID worksheets | Decision flowcharts |
| --- | --- | --- |
| Source | 4 TID base-value `.xlsx` forms | 6 WPAM decision charts (raster images in the PDF) |
| Sidecar | `worksheets/{worksheet_id}.json` | `flowcharts/{flowchart_id}.json` |
| Registry in code | `WORKSHEET_REGISTRY` in `worksheets.py` (`worksheets-tidbase`, `-tidsub`, `-decrement`, `-tidbase-ppremoval`) | `FLOWCHART_REGISTRY` in `flowcharts.py` (`flowcharts-ag-classification`, `-manufacturing`, `-mobile-home`, `-exempt-70-11`, `-bible-camp`, `-trust-public`), with the router descriptions |
| Tools | `list_worksheets`, `get_worksheet` (optional `sheet`) | `list_flowcharts`, `get_flowchart`, plus the turn-0 router seed |

Worksheet formulas are described, never evaluated: the agent explains the method and the
user applies their own numbers. The prompt tells the agent to pair a worksheet with the
instruction PDFs (`form_instructions-*`, `tif-manual`) and cite it by `worksheet_id`.

A flowchart is general guidance: the model must carry its disclaimer and not give a
definitive exempt/taxable verdict for a specific property. A seeded or fetched chart is
sent as a `flowchart` frame (the frontend's "Walk the flowchart" view) and saved on the
chat-history row. When cited, it also gets a source card linked to the chart's page in the
WPAM PDF.

Producing and re-verifying the sidecars is in
[update-knowledge-base.md](update-knowledge-base.md).

## Citations and source cards

The answer cites inline as `[label](doc:<document_id>#page=N)`. The frontend
(`frontend/src/components/messages/animated-markdown.tsx`, `resolveHref`) rewrites each
`doc:` link to a public URL using a per-message `docUrls` map built from the source cards:

- `#page=N` is appended when present.
- A statute link with no page whose label names a section goes to the legislature's
  per-section page (`docs.legis.wisconsin.gov/document/statutes/74.37`).
- A `statutes-N` id without a card falls back to the chapter PDF on
  docs.legis.wisconsin.gov.
- A dual link (`&ref=`) offers both destinations on click.
- Any other `doc:` id without a card renders without a link.

Every card links to the document's public `source_url` (docs.legis.wisconsin.gov,
revenue.wi.gov, iaao.org, courtlistener.com, ...) through `chooseSourceTarget` and
`appendPageFragment` (`document-card/source-target.ts`), opening in a new tab. A card with
no `source_url` has no link. No presigned S3 URLs are generated. `s3_key` and the page
range travel with each card for provenance only.

Cards are tinted by kind and grouped by authority in this order (`source-taxonomy.ts`,
`source-group-grid.tsx`):

1. Statutes & Constitution
2. Case Law
3. Admin Rules
4. Assessment Manual (WPAM)
5. Government Publications & Forms
6. FAQs & News
7. Other (IAAO, USPAP)

## WebSocket contract

Every frame is `{"streamId": ..., "body": ...}`. Message shapes live in exactly two
places: `backend/layers/websocket_utils/models.py` (Pydantic, the wire truth, camelCase
via `CamelCaseModel`) and `frontend/types/message-types.ts` (Zod). The sender
`websocket_utils/utils.py::post_message` takes `streamId` from the `STREAM_IDS` map keyed
by model class.

| `streamId` | `responseType` | Model | Carries |
| --- | --- | --- | --- |
| `resources` | `documents` | `DocumentsMessage` | Source cards (`SourceDocument`: id, title, content, sourceUrl, discoveryTag, authorityLevel, s3Key, startPage, endPage, editionYear, page snippets) |
| `resources` | `faq` | `FAQMessage` | FAQ card (faqId, question, answer, sourceUrl) |
| `resources` | `flowchart` | `FlowchartMessage` | flowchartId, title, summary, statute, disclaimer, wpamPage, sourceUrl, startNode, nodes (each with its authorities), edges, routerScore |
| `answer-event` | `answer-event` | `AnswerEventType` | `start`, or `stop` with the complete saved `answer`; on `stop` the client replaces its assembled text when the two differ |
| `answer` | `fragment` | `FragmentMessage` | A piece of answer text |
| `agent-trace` | `agent-event` | `AgentEventMessage` | One trace event (see [Agent trace](#agent-trace)) |
| `choices` | `choices` | `ChoicesMessage` | `choices`, plus optional `question` and `axis`, rendered as one clarification block between the answer and the sources |
| `error` | `error` | `ErrorMessage` | A user-facing error message and the failed `queryId` |

Heartbeat frames (`streamId: "heartbeat"`) are outside the typed contract on both ends:
the heartbeat thread posts them directly, and the frontend drops them before validation.

Documents are split across frames by `batch_documents_for_ws`
(`websocket_utils/batching.py`). Each frame is kept under `WS_FRAME_BUDGET_BYTES =
100_000`, leaving headroom below API Gateway's 128 KB frame limit for the envelope and
escaping, and each document's content is capped at `MAX_DOC_CONTENT_BYTES = 60_000`.

On the frontend, `frontend/src/hooks/use-validated-websocket.ts` parses every frame with
`WebSocketMessageSchema.parse()`. A frame whose `streamId` or body is not in the schema is
dropped whole and the user sees an error. Valid bodies go to the `messageHandler` switch
in `frontend/src/hooks/use-websocket-chat.ts`, which routes by `responseType`.

### Changing a message

Any change to a frame (a new field, a new `responseType`, a new message type, a trace
payload change) updates these together:

1. `backend/layers/websocket_utils/models.py`, and `STREAM_IDS` in
   `backend/layers/websocket_utils/utils.py` for a new message type.
2. `frontend/types/message-types.ts`: the schema, `MessageUnionSchema`, and the
   `streamId` enum in `WebSocketMessageSchema` for a new stream.
3. The `messageHandler` switch in `frontend/src/hooks/use-websocket-chat.ts`.

Adding a source-card field also touches `RAGDocument` in
`backend/layers/chat_contracts/models.py`, `rag_documents.py` (populate it),
`streaming/delivery.py` (map it to `SourceDocument`), `chat_history.py` (persist it, or
resumed sessions lose it) and `SourceDocumentSchema`.

For new optional fields, use `.nullish()` in Zod, not `.optional()`. Pydantic serializes
an unset `Optional` as `null`, which `.optional()` rejects. The helpers `optStr`, `optInt`
and `optNum` in `message-types.ts` already do this.

## Agent trace

The research loop streams its progress to the UI as `agent-event` frames. A matching trace
log of tool calls and results is saved as `trace` on the chat-history row.

**Backend.** `emit_trace` (`tracing/emitter.py`, wrapped by `tracing/runtime.py::emit`)
sends one `AgentEventMessage`:

| Field | Values |
| --- | --- |
| `kind` | `loop_start`, `reasoning`, `tool_call`, `tool_result`, `loop_complete`, `phase`, `turn_usage` |
| `turn` | The loop turn, or none |
| `seq` | Per-request sequence number |
| `timestamp` | Epoch milliseconds |
| `payload` | Text and metadata for the UI |
| `devPayload` | Raw tool inputs and outputs, truncated |

- It does nothing when `EMIT_AGENT_TRACE` is false or there is no connection, and it
  swallows send errors.
- Phases include `request_received`, `history_loaded`, `faq_transition`,
  `adequacy_judged` and `answer_streaming`.
- The backend pre-formats summary strings (`tracing/summaries.py`); the UI only renders
  them.
- Metadata passes through `filter_metadata`, which drops any key not in
  `ALLOWED_METADATA_KEYS`, so raw query or chunk text cannot leak into the compact
  summary.

**Frontend.** `appendAgentTraceEvent` (`frontend/src/stores/chat-store.ts`):

- ignores a repeated `seq`;
- for a `tool_result`, replaces the most recent `pending` event with the same step key
  in place, so one row goes from "Searching" to "Found N".

`frontend/src/components/messages/trace-metadata.ts` keeps a smaller allow-list: only the
keys the summary line renders. `format-trace-metadata.test.ts` fails if a frontend key is
missing from the backend list. When a tool emits a new metadata key, add it to
`emitter.py`, and to the frontend set only if the summary line should show it.

## Prompts

Prompts are stored in `config/model_configs.toml`, which is the source of truth, and
uploaded to the model-config DynamoDB table. `prompt.py` reads them once per Lambda cold
start.

| Entry | Used by |
| --- | --- |
| `agenticRetrieval` | Phase A system prompt: tool use, citation rules, WPAM edition rule, worksheet and flowchart guidance |
| `answerStream` | Phase B system prompt: answer format, `doc:` citation syntax, how to honor `## RETRIEVAL FINDING` |
| `adequacyJudge` | The judge's rubric |
| `personaGovernment`, `personaCitizen` | Suffixes appended to `answerStream` for the request's persona |

If the DynamoDB read fails, `agenticRetrieval`, `answerStream` and `adequacyJudge` fall
back to `_prompt_fallback.py`, a byte-identical copy of the TOML that must be regenerated
whenever a prompt changes. `tests/test_prompt.py` pins key phrases. The persona suffixes
have no fallback and are empty without DynamoDB.

`cdk deploy` does not write prompts. An upload takes effect as Lambda execution
environments are recycled, because prompts are cached for the life of each container. The
upload procedure is in [operations.md](operations.md).

The query-refinement prompt used by `auto_refine` (`_REFINE_PROMPT` in
`agent_tools/executor.py`) and the tool descriptions in `agent_tools/definitions.py` are
in code, not in the TOML.
