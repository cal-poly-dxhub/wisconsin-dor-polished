# Fargate Ingestion Pipeline

The ingestion pipeline (extract → embed → load) runs on AWS Fargate instead of a
local machine. This provides reliable, reproducible ingestion without depending
on a developer's laptop staying online for hours.

> **Paths note.** The pipeline lives under `tools/ingestion/` (it was formerly
> `tools/graphrag/`). The Python phases are `tools/ingestion/{extract,embed,load}.py`,
> the run scripts are in `tools/ingestion/scripts/`, and the Docker assets are in
> `tools/ingestion/docker/`.

## Architecture

```
┌──────────────┐     ┌──────────────────┐     ┌─────────────────┐
│  Developer   │────▶│  ECS Fargate     │────▶│  AWS Services   │
│  (CLI)       │     │  (2 vCPU / 8 GB) │     │  S3, Bedrock,   │
└──────────────┘     └──────────────────┘     │  Neptune,       │
                                               │  Textract       │
                                               └─────────────────┘
```

A single Docker image contains all three ingestion phases. The `PHASE`
environment variable selects which one runs. `docker/entrypoint.sh` maps it to a
Python module invocation:

| `PHASE` | Command | What it does |
|---------|---------|--------------|
| `extract` | `python -m tools.ingestion.extract` | Pulls PDFs from S3, extracts text (PyMuPDF/Textract), classifies, chunks |
| `embed` | `python -m tools.ingestion.embed` | Generates Titan Embed v2 vectors for each chunk |
| `load` | `python -m tools.ingestion.load` | Writes nodes, edges, and vectors into Neptune Analytics |
| `full` | runs all three sequentially in one container | extract → embed → load, in-process |

`extract`/`embed`/`load` `exec` the module (replacing PID 1). `full` runs them as
sequential commands in one task. The container hard-codes
`CONFIG=/app/tools/ingestion/config/ingest_config.yaml`. Env vars map to CLI
flags via `${VAR:+--flag}` expansion: `SOURCE_FILTER` (a doc-id prefix, or several
comma-separated), `DOC_IDS` (exact doc ids, comma-separated), `FORCE`, `RECLASSIFY`, `START_PHASE`, `STOP_AFTER_PHASE`,
`MAX_WORKERS`, `CACHE_PREFIX` (`--cache-prefix`, staging runs), `GRAPH_ID`
(`--graph-id`, blue/green override only), `ALIASES` / `ALIASES_ONLY` (extract alias
generation / alias-only backfill), `EMBED_INPUT` (`--embed-input plain|enriched`) and
`ALLOW_MASS_DELETE` (lift the retired-document safety limit).

Extract and embed process only new and changed documents unless `FORCE` is set. Both
exit 3 when some documents failed and the rest were processed, and 1 on a crash; `full`
continues past a 3 and returns it at the end. `load` refuses `CACHE_PREFIX` on the pinned
graph, because Phase 9 would delete every document the staging caches lack.

## Prerequisites

1. **CDK stack deployed** — `IngestionStack` creates the ECS cluster, task
   definition, ECR repo, VPC, and IAM roles.
2. **Docker image pushed** — `tools/ingestion/docker/build_and_push.sh`.

## Building the image

`build_and_push.sh` reads `IngestionRepositoryUri` from the root stack's outputs,
builds `--platform linux/amd64` from the repo root (the Dockerfile `COPY`s `tools/...`
paths), and pushes two tags: `latest` (what the task definition runs) and
`git-<commit>`. It refuses to build while `tools/ingestion/` has uncommitted changes, so
the tag always names the code inside. `bun run refresh` compares that tag with the
checkout and refuses to start when `tools/ingestion/` has changed since.

## Running ingestion

`bun run refresh` (`tools/ingestion/refresh.py`) launches the tasks, streams their logs,
and waits for each; see [Updating the knowledge base](update-knowledge-base.md). It
reads the cluster, task definition, subnets, security group and repository from the
root stack's `Ingestion*` outputs.

To run a single phase with specific options:

```bash
bun run refresh phase extract --source-filter wpam- --force
bun run refresh phase load --start-phase 5 --stop-after-phase 8
bun run refresh phase --help
```

| Option | Phases | Description |
|--------|--------|-------------|
| `--doc <id>` (repeatable) | all | Only these doc ids |
| `--source-filter <prefix>` | all | Only doc ids starting with this prefix (e.g. `wpam-`) |
| `--force` | extract, embed | Re-process even if unchanged |
| `--reclassify` | extract | Redo the LLM classification even if cached |
| `--aliases-only` | extract | Skip extraction; backfill aliases onto existing `extracted/` JSONs |
| `--embed-input <mode>` | embed | `plain` or `enriched` (default from `alias_enrichment.embed_input`) |
| `--max-workers <N>` | extract, embed | Override concurrency |
| `--start-phase <N>` / `--stop-after-phase <N>` | load | Run a range of load sub-phases (1–10) |
| `--cache-prefix <p>` | all | Namespace every work-bucket key (e.g. `staging/`) so a staging run never touches production caches |
| `--graph-id <id>` | load | **Blue/green only.** The task role must be granted the graph first (see [`infra/README.md`](../infra/README.md)). |
| `--allow-mass-delete` | all | Allow removing more retired documents than the safety limit |
| `--now` | load | Allow a full load during business hours |

> **Concurrency defaults are pinned by the task def.** `extract.py` defaults to
> `--max-workers 3` and `embed.py` to `5`, but the CDK task definition always sets
> `MAX_WORKERS=3` in the container environment, which wins. So on Fargate **embed
> runs with 3 workers unless you pass `--max-workers` explicitly**. `load` takes
> no `--max-workers` (its per-phase concurrency is a code constant).

## Load Sub-Phases

`load.py` runs **10 sequential sub-phases**, numbered 1–10 with a 1:1 mapping to their
`phase_N_*` functions (there is no CLI-step vs. function offset).
`--start-phase`/`--stop-after-phase` take integers in `[1, 10]`.

**The phase-by-phase table lives in one place:
[graphrag-engineering-guide § Load phases](graphrag-engineering-guide.md#load-phases).**
It also records what Phase 4 and Phase 9 stopped doing on 2026-09-19 (no
`HAS_SUBSECTION` edges, no orphan-`Topic` GC) and why old notes mention "phases 1–11".

Phase 10 (integrity checks, added 2026-09-14) exits 1 on a failed assertion — do not
re-run blindly after a `Phase 10 FAILED` line.

## Monitoring

### Logs

All output goes to CloudWatch log group `/ecs/wis-dor-ingestion` (stream prefix
`ingestion`):

```bash
# Follow logs in real-time
aws logs tail /ecs/wis-dor-ingestion --follow --profile <your-profile> --region us-east-1

# View logs for a specific time range
aws logs filter-log-events \
  --log-group-name /ecs/wis-dor-ingestion \
  --start-time $(date -v-2H +%s000) \
  --profile <your-profile> --region us-east-1
```

### Task Status

```bash
aws ecs describe-tasks \
  --cluster wis-dor-ingestion \
  --tasks <task-arn> \
  --profile <your-profile> --region us-east-1 \
  --query 'tasks[0].{status:lastStatus,exit:containers[0].exitCode}'
```

## Updating the Image

After changing any ingestion code (`extract.py`, `embed.py`, `load.py`, anything under
`chunking/`, or `docker/requirements.txt`), commit and run
`tools/ingestion/docker/build_and_push.sh`. No CDK deploy is needed for code-only
changes. The task runs the ECR image, never your local files.

## Resource Sizing

Defined in `infra/stacks/ingestion-stack.ts` (`FargateTaskDefinition`):

| Resource | Value | Reason |
|----------|-------|--------|
| CPU | 2 vCPU (`cpu: 2048`) | PDF extraction runs several workers in parallel |
| Memory | 8 GB (`memoryLimitMiB: 8192`) | Load phase holds batches of chunk text in memory |
| VPC | 2 public subnets, no NAT (`natGateways: 0`) | All AWS services reached via public endpoints |

### Cost

~$0.12/hour when running; Fargate is about $2 per full refresh. The September 2026 load
alone took about 14.5 h, and Neptune at 128 m-NCU for that window ($3.84/h, ≈ $56)
dominates the refresh bill; a full refresh costs about $60–100 in all. The VPC and cluster cost nothing when no tasks are
running.

## Infrastructure (CDK)

`IngestionStack` (`infra/stacks/ingestion-stack.ts`) provisions:

- **VPC** — 2 public subnets, no NAT gateways, `maxAzs: 2`
- **ECS Cluster** — `wis-dor-ingestion`
- **ECR Repository** — `wis-dor-ingestion`, keeps the last **5** images (`removalPolicy: DESTROY`, `emptyOnDelete: true`)
- **Fargate Task Definition** — 2 vCPU / 8 GB, container name `ingestion`, pre-set env: `AWS_REGION`, `RAW_BUCKET`, `WORK_BUCKET`, `NEPTUNE_GRAPH_ID` (the graph pinned by the `neptuneGraphId` CDK context; `load.py` defaults to it), `MAX_WORKERS=3`. `TEXTRACT_STAGING_BUCKET` is intentionally unset: the Textract fallback is skipped (PyMuPDF result kept) until a staging bucket is configured.
- **IAM Task Role** — S3 (raw + work buckets), Bedrock (`InvokeModel`), Neptune Graph (execute/read/write/delete/get) on the pinned graph, Textract (analyze/detect/start/get)
- **CloudWatch Log Group** — `/ecs/wis-dor-ingestion`, `ONE_MONTH` (30-day) retention
- **Security Group** — outbound-only (`allowAllOutbound: true`, no ingress)

The root stack (`infra/stacks/stack.ts`) exports the cluster, task definition,
subnets, security group and ECR repository as `Ingestion*` outputs, which the refresh
CLI and the image build read; nothing is typed literally.

## Differences from Local Execution

| Aspect | Local | Fargate |
|--------|-------|---------|
| Auth | `AWS_PROFILE=<your-profile>` | IAM task role (automatic) |
| SSL certs | `AWS_CA_BUNDLE=$CERT` | Not needed (base image has certs) |
| `state_laws_dir` | Read only for case law: page-header section refs from local statute PDFs under `docs/state-laws/`, which is not in the repo | Absent on Fargate too, so those refs fall back to chapter level; the main source of case-law statute refs is the opinion-text regex (`_extract_statute_refs_from_text`) |
| Textract staging | `TEXTRACT_STAGING_BUCKET`, unset by default | Not set on the task def — so the Textract fallback is **skipped** and the PyMuPDF result is kept |
| Logs | Terminal stdout | CloudWatch `/ecs/wis-dor-ingestion` |
| Failure recovery | Restart manually | Re-run the same command; only unfinished documents are processed again |

## Troubleshooting

**Task exits immediately with code 1:**
`PHASE` was unset or not one of `extract|embed|load|full` (entrypoint prints the
valid values and exits 1). Also confirm the image is pushed.

**Out of memory (exit code 137):**
The pressure is in the batched chunk writes (Phase 5) and the vector upserts (Phase 8) —
scale Neptune to 128 m-NCU before a full load. The batch sizes are guarded by module
constants in `load.py`: `PHASE_5_BATCH_SIZE`, `PHASE_5_MAX_PAIRS_PER_FLUSH`, and
`PHASE_5_MAX_BYTES_PER_FLUSH = 50_000` (a cumulative-text-byte cap per flush, because a
count-only cap does not prevent per-query OOM). These are code constants, not env vars:
to change them, edit `load.py` and rebuild the image. If the corpus grows substantially,
also consider raising `memoryLimitMiB` in `ingestion-stack.ts`.

**Neptune throttling (slow load phase):**
`load.py`'s `execute_query` makes up to **8 attempts** (7 retries) with backoff of
`min(60, 2**attempt)` seconds. It retries only on a `ThrottlingException` or on the
"resubmit the query" / "retry is suppressed" message Neptune puts on some
`UnprocessableException`s — not on `UnprocessableException` as a class. (The
retrieval Lambda's client is deliberately more impatient — 3 attempts, 30 s cap.) Scale
the graph to 128 m-NCU for a full re-ingestion, then back down to 32 afterward; 16 m-NCU
is rejected by the service even on a fresh graph.

**Image not found error:**
Run `tools/ingestion/docker/build_and_push.sh` to push the latest code to ECR.
