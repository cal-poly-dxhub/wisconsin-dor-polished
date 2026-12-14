# Collaboration

Thanks for your interest in our solution. Having specific examples of replication and cloning allows us to continue to grow and scale our work. If you clone or download this repository, kindly shoot us a quick email to let us know you are interested in this work!

[wwps-cic@amazon.com]

---

# Disclaimers 

Customers are responsible for making their own independent assessment of the information in this document. 

This document: 

(a) is for informational purposes only, 

(b) references AWS product offerings and practices, which are subject to change without notice, 

(c) does not create any commitments or assurances from AWS and its affiliates, suppliers or licensors. AWS products or services are provided "as is" without warranties, representations, or conditions of any kind, whether express or implied. The responsibilities and liabilities of AWS to its customers are controlled by AWS agreements, and this document is not part of, nor does it modify, any agreement between AWS and its customers, and 

(d) is not to be considered a recommendation or viewpoint of AWS. 

Additionally, you are solely responsible for testing, security and optimizing all code and assets on GitHub repo, and all such code and assets should be considered: 

(a) as-is and without warranties or representations of any kind, 

(b) not suitable for production environments, or on production or other critical data, and 

(c) to include shortcuts in order to support rapid prototyping such as, but not limited to, relaxed authentication and authorization and a lack of strict adherence to security best practices. 

All work produced is open source. More information can be found in the GitHub repo.

---

# Wisconsin DOR Chatbot

A property tax question-and-answer assistant for the Wisconsin Department of Revenue (DOR).
A user asks a question in the web app; a research loop on Claude searches a Neptune Analytics
graph of Wisconsin statutes, administrative rules, case law, the Wisconsin Property Assessment
Manual (WPAM) and DOR publications, and streams back an answer that cites its sources.

The system is one AWS CDK stack: a Next.js web app on CloudFront, Cognito sign-in, HTTP and
WebSocket APIs, the retrieval Lambda, and a Fargate pipeline that builds the graph from the
public source documents.

## Architecture

![Architecture of the Wisconsin DOR property tax assistant](docs/architecture/architecture.png)

The diagram is generated. Edit [`docs/architecture/make_svg.py`](docs/architecture/make_svg.py),
then write the SVG and render the PNG at 2x with headless Chrome:

```bash
python3 docs/architecture/make_svg.py
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless \
  --hide-scrollbars --force-device-scale-factor=2 --window-size=1920,1080 \
  --screenshot=docs/architecture/architecture.png docs/architecture/architecture.svg
```

How a question is answered is described in [docs/architecture.md](docs/architecture.md).

## Repository layout

```
├── backend/
│   ├── lambdas/
│   │   ├── agentic_retrieval/   # research loop, adequacy judge, answer stream
│   │   ├── chat_api/            # REST API: sessions, history, feedback, /admin/*
│   │   └── websocket/           # $connect / $disconnect handlers
│   └── layers/
│       ├── chat_contracts/      # shared chat request/response models
│       └── websocket_utils/     # WebSocket message models and sender
├── frontend/                    # Next.js web app
├── infra/                       # CDK app (see infra/README.md)
│   ├── bin/                     # entry point, wisconsin-app.ts
│   ├── lib/                     # shared helpers
│   ├── scripts/                 # cdk-nag runner
│   ├── stacks/                  # root stack and nested stacks
│   └── test/                    # Jest synth tests
├── tools/
│   ├── stack_setup.py           # bun run setup: preflight, graph creation, data copy, admins
│   ├── bundle.py                # copies Lambda sources into infra/bundle/
│   ├── upload_model_configs.py  # bun run upload-prompts: prompts to DynamoDB
│   └── ingestion/
│       ├── refresh.py           # bun run refresh: update the knowledge base
│       ├── update_faqs.py       # add DOR FAQ pages to the FAQ knowledge base
│       ├── scrape_documents.py  # manifest-driven scraper
│       ├── extract.py, embed.py, load.py   # pipeline phases
│       ├── ingest_case_law.py   # case-law discovery and opinion download
│       ├── chunking/            # PDF extraction and chunking
│       ├── config/              # ingest_config.yaml, document_manifest.yaml
│       ├── lib/                 # shared helpers
│       ├── worksheets/          # TID worksheet sidecar extractor
│       ├── flowcharts/          # WPAM decision-chart sidecars and uploader
│       ├── docker/              # Fargate ingestion image
│       ├── dev/                 # accuracy and recall harnesses
│       └── tests/               # ingestion tests and harness question sets
├── config/                      # model_configs.toml (prompts), retrieval.toml
├── docs/                        # documentation
└── bundles.toml                 # which sources go into each Lambda bundle
```

## Local development

### Prerequisites

- [Bun](https://bun.sh) 1.3 or later
- [uv](https://docs.astral.sh/uv/); it installs the pinned Python (3.13.0)
- Docker, for Lambda bundling during `cdk synth` and for the ingestion image
- The AWS CLI, with credentials for the account (only needed for anything that talks to AWS)

### Install

From the repository root:

```bash
bun install   # JavaScript dependencies for infra/ and frontend/
uv sync       # Python dependencies, all groups
```

### Test

```bash
bun run test     # frontend (bun test) and infra (Jest) suites
bun run pytest   # every Python suite
```

The suites, what they cover and the accuracy harnesses are described in
[docs/testing.md](docs/testing.md).

### Lint and format

```bash
cd frontend && bun run lint   # TypeScript and JavaScript (run from frontend/)
uv run ruff check .           # Python lint
uv run ruff format .          # Python format
```

### Running the frontend locally

The local web app talks to a deployed stack's APIs. Create `frontend/.env.local` with four
values from the stack outputs:

```bash
aws cloudformation describe-stacks --stack-name WisconsinBotGraphRAG \
  --query "Stacks[0].Outputs[].[OutputKey,OutputValue]" --output table
```

| Stack output | Variable in `frontend/.env.local` |
| --- | --- |
| `ApiBaseUrl` | `NEXT_PUBLIC_API_BASE_URL` |
| `WebSocketUrl` | `NEXT_PUBLIC_WEBSOCKET_URL` |
| `CognitoUserPoolId` | `NEXT_PUBLIC_USER_POOL_ID` |
| `CognitoUserPoolClientId` | `NEXT_PUBLIC_USER_POOL_CLIENT_ID` |

```
NEXT_PUBLIC_API_BASE_URL=<ApiBaseUrl>
NEXT_PUBLIC_WEBSOCKET_URL=<WebSocketUrl>
NEXT_PUBLIC_USER_POOL_ID=<CognitoUserPoolId>
NEXT_PUBLIC_USER_POOL_CLIENT_ID=<CognitoUserPoolClientId>
```

Then start the dev server:

```bash
cd frontend
bun dev   # http://localhost:3000
```

The API accepts browser requests only from the origins in `allowedOrigins` in
`infra/cdk.json`, so that list must include `http://localhost:3000`
(`bun run setup set-origins --local-dev` adds it; see [docs/deploy.md](docs/deploy.md)).

## Documentation

| Doc | Covers |
| --- | --- |
| [docs/deploy.md](docs/deploy.md) | First deployment into a new AWS account and routine updates |
| [docs/update-knowledge-base.md](docs/update-knowledge-base.md) | Refreshing the corpus, editing the document manifest, FAQs, worksheets, flowcharts, case law, rollback |
| [docs/operations.md](docs/operations.md) | Day-to-day running: health checks, alarms, logs, investigating a query, users and admins, prompts, scaling, costs, troubleshooting |
| [docs/security.md](docs/security.md) | Authentication, authorization, API protections, IAM, data retention, known open items |
| [docs/architecture.md](docs/architecture.md) | How a question is answered: components, research loop and tools, adequacy judge, graph data model, citations, WebSocket contract |
| [docs/ingestion.md](docs/ingestion.md) | How the corpus is built: scraping, extraction and chunking, embedding, load phases, case law, Fargate task |
| [docs/testing.md](docs/testing.md) | Test suites and the accuracy and recall harnesses |
| [infra/README.md](infra/README.md) | CDK stacks, context settings, the pinned graph and blue/green swap, single sign-on |
