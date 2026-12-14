# Testing

The repository has offline unit suites for the Python code, the frontend and the CDK app, and
two harnesses in `tools/ingestion/dev/` that run against AWS and are started by hand. The unit suites gate every change; the harnesses measure
answer accuracy and retrieval recall when a change could move them.

## Running the unit suites

From the repository root:

```bash
bun run pytest   # every Python suite (same as: uv run pytest)
bun run test     # frontend (bun test) and infra (Jest)
```

One suite at a time:

```bash
uv run pytest backend/lambdas/agentic_retrieval/tests
uv run pytest backend/lambdas/chat_api
uv run pytest tools/ingestion/tests
uv run pytest backend/lambdas/agentic_retrieval/tests/test_adequacy_judge.py -k fails_open
cd frontend && bun test src
cd infra && bun run test
```

Pytest settings live in the root `pyproject.toml`: `testpaths = ["backend", "tools"]` and
`pythonpath = ["backend/layers", "backend/lambdas/websocket", "tools"]`. `uv` installs every
dependency group by default (`default-groups = "all"`), so the chat API's Powertools and the
ingestion libraries are present without extra flags.

Lint is separate:

```bash
uv run ruff check .
uv run ruff format --check .
cd frontend && bun run lint
```

## What each suite covers

| Suite | Location | Runner | Covers |
| --- | --- | --- | --- |
| Agentic retrieval | `backend/lambdas/agentic_retrieval/tests/` | pytest | The research loop, tool definitions and execution, adequacy judge, flowchart router and sidecars, worksheets, statute link repair, case-law lookup, FAQ handling, Neptune client, tracing, prompt pins, retrieval config schema |
| Chat API | `backend/lambdas/chat_api/test_*.py` | pytest | Sessions, history, feedback, admin routes, ingest categories |
| WebSocket handlers | `backend/lambdas/websocket/test_websocket.py` | pytest | `$connect` token verification and session binding, `$disconnect` |
| Shared layers | `backend/layers/test_*.py` | pytest | WebSocket message models, the sender, error reporting |
| Ingestion | `tools/ingestion/tests/` | pytest | Chunkers, extraction, boilerplate and table-of-contents detection, aliases, embedding input, load phases, metadata integrity, scraper, case law, refresh safety checks, and the accuracy harness's grader |
| Setup CLI | `tools/test_stack_setup.py` | pytest | `bun run setup` checks such as the allowed-origins validation |
| Frontend | `frontend/src/**/test/*.test.ts(x)` and a few files beside their source | `bun test src` | Components, hooks (including the WebSocket message handler), stores, admin pages |
| Infra | `infra/test/infra.test.ts` | Jest | Synth assertions: no graph resource in the stack, the required `neptuneGraphId` pin, SSO, the Admins group, cost alarms |

No unit test calls AWS. Module-level boto3 clients are patched at import; the
`fresh_modules` fixture in `backend/lambdas/agentic_retrieval/tests/conftest.py` re-imports
the retrieval package with clients mocked and restores `sys.modules` afterwards.
`tools/ingestion/tests/fixtures/` holds sample inputs (case-law opinion text) and contains
no tests.

## Where to add a test

| Change | Tests |
| --- | --- |
| Research loop or handler (`loop/`, `handler.py`) | `agentic_retrieval/tests/test_handler.py` |
| Tools (`agent_tools/`) | `test_tools.py`; `test_pipeline.py` for stage order |
| Adequacy judge (`adequacy_judge.py`) | `test_adequacy_judge.py`, then the `scope` slice of the accuracy harness |
| Flowcharts (`flowchart_router.py`, `flowcharts.py`, `tools/ingestion/flowcharts/data/`) | `test_flowchart_router.py`, `test_flowchart_loop.py`, `test_flowcharts.py` |
| Statute link pages (`loop/link_repair.py`) | `test_link_repair.py`, `test_statute_section_pages.py` |
| Worksheets (`worksheets.py`) | `test_worksheets.py` |
| Prompts (`config/model_configs.toml`) | `test_prompt.py` pins required phrases; change a pin deliberately rather than delete it |
| WebSocket messages | `backend/layers/test_websocket_utils.py` and `frontend/src/hooks/test/use-websocket-chat.test.tsx` |
| Ingestion (`tools/ingestion/`) | the matching file in `tools/ingestion/tests/` |
| CDK stacks | `infra/test/infra.test.ts`, and `cdk diff` before deploying |
| Frontend | a `test/` directory beside the changed file |

Lambda bundles exclude `tests/`, `conftest.py` and `test_*.py` (`tools/bundle.py`), so test
files never ship.

## Accuracy harness

`tools/ingestion/dev/run_graph_regression.py` runs the 65 questions in
`tools/ingestion/tests/graph_regression_queries.yaml` through the real retrieval path: the
research loop, the adequacy judge, and a non-streaming answer. **It calls Bedrock (Claude
Sonnet and Haiku) for every question and queries the live graph, so each run costs money and
takes tens of minutes.** It is not part of `uv run pytest`.

### Environment

The harness imports the retrieval Lambda's code and reads the same environment variables.
Take the values from the stack outputs
(`aws cloudformation describe-stacks --stack-name <stack> --query "Stacks[0].Outputs"`):

| Variable | Stack output |
| --- | --- |
| `NEPTUNE_GRAPH_ID` | `GraphRAGNeptuneGraphId` (or a staging graph's id) |
| `RAW_BUCKET` | `GraphRAGRawBucketName` |
| `FAQ_KNOWLEDGE_BASE_ID` | `GraphRAGFaqKnowledgeBaseId` |
| `FAQ_URL_TABLE_NAME` | `GraphRAGFaqUrlTableName` |
| `MODEL_CONFIG_TABLE_NAME` | `ModelConfigTableName` |

Without `MODEL_CONFIG_TABLE_NAME` the prompts come from the Lambda's built-in fallback copy.
Set `AWS_PROFILE` and `AWS_REGION` as for any other command.

### Running

```bash
uv run python tools/ingestion/dev/run_graph_regression.py --mode baseline --workers 6 --no-judge
# ... make the change ...
uv run python tools/ingestion/dev/run_graph_regression.py --mode after --workers 6 --no-judge
uv run python tools/ingestion/dev/run_graph_regression.py --compare-only
```

`--mode baseline` writes `graph_regression_baseline.json` and `--mode after` writes
`graph_regression_after.json`, both in `tools/ingestion/dev/` and not committed.
`--compare-only` reads the two and reports, per question, documents cited, dropped and added,
research turns, lost `must_cite` documents, newly invented case citations and adequacy-verdict
flips, then the number of regressions.

| Option | Effect |
| --- | --- |
| `--workers N` | Run N questions at once (default 1). 4 to 6 stays inside Bedrock rate limits. |
| `--tags a,b` | Only questions carrying one of these tags, e.g. `--tags scope` for the 16 ANSWER / CLARIFY / DECLINE cases |
| `--ids a,b` | Only these question ids (combines with `--tags`) |
| `--only <id>` | Run one question, print the result, write nothing |
| `--out <path>` | Write to, or regrade, a different results file |
| `--no-resume` | Rerun every question; by default a run resumes from its saved results |
| `--no-judge` | Skip the paid Bedrock rubric grader; rubric cases stay ungraded |
| `--candidate-agenticretrieval [toml]` | Use the research-loop prompt from local `config/model_configs.toml` instead of DynamoDB |
| `--candidate-answerstream [toml]` | Same for the answer prompt |
| `--phase-b-only` | With `--candidate-answerstream`, rerun only answer generation and grading on a saved run's stored context |
| `--regrade` | Regrade a saved run against the current YAML without rerunning it |

### Grading

A question passes when all of these hold:

- every document in its `must_cite` list is cited (a nested list accepts any one of its documents);
- the answer meets its `rubric`, a written pass/fail criterion, as judged against the rubric only;
- every case-law document it cites exists in the graph;
- the adequacy judge's verdict matches `expected_verdict`, and the clarification axis matches
  `expected_clarification_axis`, where the question sets them.

`must_contain` and `must_not_contain` patterns are recorded but do not decide the grade.

The rubric can be graded by the built-in Bedrock grader (Claude Sonnet, on by default) or
outside the harness at no Bedrock cost. To grade outside:

1. Run with `--no-judge`.
2. Export the rubric cases:
   ```bash
   uv run python tools/ingestion/dev/run_graph_regression.py --mode after \
     --export-rubrics rubrics.json
   ```
   The file holds the grader's instructions, the expected output format and, per question,
   the question, rubric, cited documents and the answer as the user sees it (clarification
   included).
3. Grade each case against its rubric and write the verdicts as
   `{"<query-id>": {"judge_pass": true, "judge_reason": "..."}}`.
4. Merge them back and print the summary:
   ```bash
   uv run python tools/ingestion/dev/run_graph_regression.py --mode after \
     --regrade --no-judge --import-grades grades.json
   ```

Imported grades take precedence. `--no-judge` keeps any question missing from the grades file
ungraded; without it, `--regrade` sends those questions to the Bedrock grader.
`tools/ingestion/tests/test_graph_regression_grade.py` tests the grading logic itself.

## Recall probe

`tools/ingestion/dev/run_recall_probe.py` measures raw vector search alone: for each case in
`tools/ingestion/tests/recall_eval_queries.yaml` it embeds the question with Titan Embed Text
v2 and asks the graph for its nearest chunks, with no research loop, FAQ search or
reranking. It reports, per case, the rank of the first expected document, chunk and
subsection, and overall recall@10, recall@30, recall@k and mean reciprocal rank. Use it to
judge a change to chunking or embeddings. It calls Titan (a small Bedrock charge) and queries
the graph you name.

```bash
uv run python tools/ingestion/dev/run_recall_probe.py --mode baseline --graph-id <graph-id> --label "before"
uv run python tools/ingestion/dev/run_recall_probe.py --mode after --graph-id <new-graph-id> --label "after"
uv run python tools/ingestion/dev/run_recall_probe.py --compare-only
```

`--graph-id` defaults to `$NEPTUNE_GRAPH_ID`. Other options: `--only a,b` (case ids),
`--top-k` (default 60), `--workers` (default 4), `--queries <yaml>`, `--include-unlabeled`
(run cases with no expected documents; they are left out of the metrics) and `--worst N`
(how many worst cases to list, default 10). Results go to `recall_probe_<mode>.json` in
`tools/ingestion/dev/`, with the question embeddings cached so an `after` run against
another graph does not embed again.

The case file is built from rated chat history by `tools/ingestion/dev/build_recall_eval.py`.
