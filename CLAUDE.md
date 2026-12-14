# CLAUDE.md

Guidance for AI coding agents working in this repository. Human-facing documentation is
listed in [README.md](README.md#documentation); read the doc that owns a topic before
changing it.

## The system

A property-tax question-answering assistant for the Wisconsin Department of Revenue. A
Next.js frontend talks to an HTTP API and a WebSocket API (API Gateway, Cognito auth). Each
question goes through EventBridge to the agentic retrieval Lambda, which researches a
Neptune Analytics graph of statutes, rules, manuals, guides and case law with Claude on
Bedrock, has an adequacy judge check the evidence, and streams a cited answer back over the
WebSocket. The corpus is built by a separate ingestion pipeline on Fargate. Details:
[docs/architecture.md](docs/architecture.md), [docs/ingestion.md](docs/ingestion.md).

## Commands

```bash
bun install && uv sync          # all JS and Python dependencies (uv installs every group)
bun run test                    # frontend bun tests + infra Jest synth tests
bun run pytest                  # all Python tests (testpaths: backend, tools)
uv run pytest backend/lambdas/agentic_retrieval/tests/test_x.py -k name   # one test
cd frontend && bun run lint     # TypeScript lint
uv run ruff check . && uv run ruff format .                              # Python lint/format
cd frontend && bun dev          # local frontend (needs frontend/.env.local, see README)

bun run deploy                  # bundle Lambdas, preflight checks, cdk deploy
bun run bundle && (cd infra && bunx cdk diff)   # always diff before deploying
bun run nag                     # cdk-nag over the synthesized templates (from infra/)
bun run upload-prompts          # config/model_configs.toml -> DynamoDB (no deploy needed)
bun run setup <command>         # preflight, create-graph, set-origins, export/import data, sync-faqs, add-admin
bun run refresh <command>       # check, run [--doc], verify, rollback, phase (knowledge base)
tools/ingestion/docker/build_and_push.sh        # after any change to the ingestion image's code
```

Every command reads `AWS_PROFILE`, `AWS_REGION` (default `us-east-1`) and `STACK_NAME`
(default `WisconsinBotGraphRAG`) from the environment.

## Rules

- **Never hardcode account-specific values** (bucket, table, function or graph names,
  account ids, CloudFront domains, AWS profile names) in code or docs. The repository is
  public and will be deployed into other accounts. Read names from stack outputs
  (`tools/stack_setup.py: stack_outputs()`), Lambda env vars, or CLI arguments.
- **Deploys, full graph loads and graph resizes happen outside business hours** (before
  7 AM or after 6 PM Central, or weekends). `bun run refresh` enforces this for full loads.
- **Prompt changes**: `config/model_configs.toml` is the source of truth;
  `backend/lambdas/agentic_retrieval/_prompt_fallback.py` must mirror `agenticRetrieval`,
  `answerStream` and `adequacyJudge` byte for byte (`tests/test_prompt.py` pins load-bearing
  phrases). After a TOML change run `bun run upload-prompts`; `cdk deploy` does not upload
  prompts. Prompt and tool-description edits change model behavior: get them reviewed.
- **No fixes that name the failing case**: do not add prompt rules, code branches or test
  tweaks keyed to one statute, document or question. Fix the general mechanism.
- **Ingestion runs from the ECR image, not your checkout.** Rebuild and push after changing
  `tools/ingestion/` (except `dev/` and `tests/`); `bun run refresh` refuses a stale image.
  The image ships only `tools/__init__.py` and `tools/ingestion/`, so code in it must not
  import `tools/stack_setup.py` at module level.
- **Deletion paths are guarded.** Scraper prune, extract/embed cache cleanup and load Phase 9
  all go through `tools/ingestion/lib/corpus.check_deletion`. Keep any new deletion path
  behind it.
- Run `bun run bundle` before any `cdk` command; CDK synthesizes from `infra/bundle/`.

## WebSocket contract

Every message shape lives in exactly two files: `backend/layers/websocket_utils/models.py`
(Pydantic, the wire truth) and `frontend/types/message-types.ts` (Zod). A change to any
message (new field, new `responseType`, new message type, trace payloads) must update all
three of:

1. `backend/layers/websocket_utils/models.py`, and the sender in `utils.py`, which derives
   each frame's `streamId` from the model class.
2. `frontend/types/message-types.ts` (`MessageUnionSchema` and `WebSocketMessageSchema`).
3. The `messageHandler` switch in `frontend/src/hooks/use-websocket-chat.ts`.

The frontend validates every frame with `WebSocketMessageSchema.parse()` and drops frames
that do not match. Use `.nullish()`, not `.optional()`, for optional Zod fields: Pydantic
serializes an unset `Optional` as `null`. Heartbeats (`{"streamId": "heartbeat", "body": {}}`)
are deliberately outside the typed contract.

## Code map

| Path | Contents |
| --- | --- |
| `backend/lambdas/agentic_retrieval/` | Retrieval Lambda: `handler.py`, `loop/` (Phase A tool loop, Phase B answer, link repair), `agent_tools/` (the tool registry in `definitions.py`), `adequacy_judge.py`, `graph/`, `streaming/`, `tracing/`, worksheet and flowchart tools |
| `backend/lambdas/chat_api/` | REST API: sessions, history, feedback, `/admin/*` (requires the `Admins` group) |
| `backend/lambdas/websocket/` | `$connect` (token check, session ownership) and `$disconnect` |
| `backend/layers/` | `websocket_utils` (sender, message models, `report_error`), `chat_contracts` (request/response models) |
| `frontend/` | Next.js app |
| `infra/` | CDK app; root stack `infra/stacks/stack.ts`; see [infra/README.md](infra/README.md) |
| `tools/stack_setup.py` | `bun run setup` |
| `tools/ingestion/` | `refresh.py`, `scrape_documents.py`, `extract.py`, `embed.py`, `load.py`, `ingest_case_law.py`, `update_faqs.py`, `chunking/`, `lib/`, `worksheets/`, `flowcharts/`, `config/` (manifest and ingest config), `docker/` |
| `tools/ingestion/dev/` | Accuracy and recall harnesses (not in the image) |
| `config/` | `model_configs.toml` (prompts), `retrieval.toml` (Lambda env and tool params) |
| `docs/internal/` | Engineering task log; not user documentation |

## Retrieval path in brief

1. `resolve_pending_clarification` folds a clarification reply into the original question.
2. Deterministic `faq_search` and `vector_search` seed turn 0, plus `get_flowchart` when the
   flowchart router clears its gate.
3. Phase A: Claude calls the tools in `agent_tools/definitions.py` until `prepare_answer`.
4. The adequacy judge (Haiku) returns ANSWER, CLARIFY or DECLINE; it never writes user
   text and fails open to ANSWER.
5. Phase B streams the answer with the judge's finding injected; statute link pages are
   filled deterministically. CLARIFY also sends `choices`.

## Conventions

- Python Lambdas use Pydantic v2; shared models serialize to camelCase via `CamelCaseModel`.
- Each Lambda has its own `requirements.txt`; bundling is defined in `bundles.toml`.
- Bedrock calls use cross-region inference profile ids such as
  `us.anthropic.claude-sonnet-4-6`; embeddings are Titan Text Embeddings V2 (1024
  dimensions) everywhere.
- The Neptune graph is not a CDK resource; the stack reads its id from the
  `neptuneGraphId` context in `infra/cdk.json` and fails synth without it.
- boto3 clients in tools take the region from `AWS_REGION`. On macOS, long local ingestion
  runs need `AWS_CA_BUNDLE` set to certifi's bundle.

## Investigating a query

Given a query id: read the item from the chat-history table (O(1) by `queryId`), then the
retrieval Lambda's CloudWatch logs starting about 90 seconds before the item's timestamp.
The full procedure, including how to find the table and log group, is in
[docs/operations.md](docs/operations.md). Prefer DynamoDB over logs for anything about
questions, answers or feedback.
