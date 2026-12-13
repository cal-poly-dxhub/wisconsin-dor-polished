# Deploying

The chatbot runs as one CloudFormation stack (default name `WisconsinBotGraphRAG`) plus a
Neptune Analytics graph that lives outside the stack. This page covers a first deployment
into an empty AWS account and routine updates after that.

## Requirements

**Tools on the deploying machine**

| Tool | Version | Used for |
| --- | --- | --- |
| AWS CLI | v2 | credentials, data copies |
| Bun | 1.3 | JavaScript dependencies, CDK, the web app build |
| Node.js | 22 or later | the CDK app and the web app build |
| uv | 0.11 or later | Python dependencies (installs Python 3.13 itself) |
| Docker | running | Lambda bundling and the ingestion image |

**AWS access**

- An administrator role in the target account.
- A US region. The models are called through Bedrock's `us.` cross-region inference
  profiles, which only exist in US regions. These instructions use `us-east-1`.
- Access to four Bedrock models: Claude Sonnet 4.6, Claude Haiku 4.5, Amazon Nova 2 Lite and
  Amazon Titan Text Embeddings V2. Anthropic models ask for a one-time use-case form the
  first time they are used in an account; submit it from the model's page in the Bedrock
  console's model catalog.

## Set up your shell

Every command reads the account and region from the environment:

```bash
export AWS_PROFILE=<your-profile>
export AWS_REGION=us-east-1
# Optional: export STACK_NAME=<name> to deploy under a name other than WisconsinBotGraphRAG
```

Then install dependencies from the repository root:

```bash
bun install
uv sync
```

## Deploy to a new account

### 1. Bootstrap CDK

```bash
(cd infra && bunx cdk bootstrap)
```

### 2. Check access

```bash
bun run setup preflight --bedrock
```

Preflight reports the account, region and stack it will act on, then checks CDK
bootstrap, Docker, the pinned graph, the allowed web origins and, with `--bedrock`, one
small call to each model. At this point expect two failures, the graph and the origins,
which the next two steps fix. Any Bedrock failure means model access is missing.

### 3. Create the graph

```bash
bun run setup create-graph
```

This creates a Neptune Analytics graph with 1024-dimension vector search at 128 m-NCU,
waits until it is available (10 to 20 minutes) and writes its id to `neptuneGraphId` in
`infra/cdk.json`. Commit that change. The graph starts at 128 m-NCU because the first
load needs it; step 10 scales it down.

### 4. Clear the allowed origins

The API only accepts browser requests from the origins in `allowedOrigins` in
`infra/cdk.json`. The web app's URL is not known until after the first deploy, so empty
the list for now:

```json
"allowedOrigins": []
```

An empty list accepts any origin. Step 6 sets the real value.

### 5. Deploy the stack

```bash
bun run deploy
```

This bundles the Lambda code, runs preflight and deploys. The first deploy takes 30
minutes or more, most of it building the web app and creating the CloudFront distribution.
When it finishes it prints the stack outputs, including `WebAppUrl`.

### 6. Pin the web app origin

```bash
bun run setup set-origins
bun run deploy
```

`set-origins` writes the deployed `WebAppUrl` to `allowedOrigins`. Add `--local-dev` to
also allow `http://localhost:3000` for running the frontend locally. Commit the change.

### 7. Upload the prompts

```bash
bun run upload-prompts
```

The Lambda reads its prompts from DynamoDB. `config/model_configs.toml` is the source;
this command copies it into the table.

### 8. Copy the knowledge base data

Copying from an existing deployment avoids re-scraping every document and re-running the
paid classification, alias and embedding steps. Run the export with credentials for the
**existing** account and the import with credentials for the **new** one:

```bash
AWS_PROFILE=<existing-account-profile> bun run setup export-data ./kb-export
AWS_PROFILE=<new-account-profile>      bun run setup import-data ./kb-export
bun run setup sync-faqs
```

The export is about 1.7 GB: the source documents, the extraction and embedding caches,
the FAQ files and the FAQ link table. `sync-faqs` indexes the FAQ files into the FAQ
knowledge base and waits for it to finish.

Without an existing deployment to copy from, skip the export and import, push the image
(step 9), and run `bun run refresh run --now` instead of step 10. It downloads every
source and builds the corpus from scratch, which takes several hours and costs roughly
$30 to $60 in model calls. Court decisions are added separately; see
[Updating the knowledge base](update-knowledge-base.md#court-decisions).

### 9. Push the ingestion image

```bash
tools/ingestion/docker/build_and_push.sh
```

Ingestion runs on Fargate from this image. Rebuild and push it whenever anything under
`tools/ingestion/` changes; the script refuses to build uncommitted ingestion code.

### 10. Load the graph

```bash
bun run refresh phase load --now
```

The load reads the embeddings copied in step 8 and writes every document, chunk and
citation into the graph, streaming the task's log as it goes. It takes one to two hours.
`--now` lets it run during business hours, which is fine before anyone uses the new
deployment. When it finishes, scale the graph down to its normal size:

```bash
aws neptune-graph update-graph --graph-identifier <graph-id> --provisioned-memory 32
```

32 m-NCU is the smallest size that holds the corpus. A full load fails below 128.

### 11. Add an administrator

Sign up in the web app at `WebAppUrl`, confirm the email, then:

```bash
bun run setup add-admin <email>
```

Administrators see the `/admin` pages (activity, chunk browser, document ingest). Sign
out and back in for the change to take effect.

### 12. Check the deployment

```bash
bun run setup preflight
```

Then sign in and ask a question, for example *"When is the deadline to file an objection
with the board of review?"* An answer that streams with source cards confirms the API,
WebSocket, graph, FAQ knowledge base and models are all connected.

## Update a deployment

**Code or infrastructure changes**

```bash
bun run bundle && (cd infra && bunx cdk diff)
bun run deploy
```

Read the diff before deploying. A deploy replaces the Lambda functions in place and
answers in progress at that moment can fail, so deploy outside business hours.

**Prompt changes only**

```bash
bun run upload-prompts
```

No deploy is needed. Each Lambda instance reads the prompts when it starts, so running
instances keep the previous prompts until Lambda replaces them.

**Ingestion code changes**

Commit, then push a new image with `tools/ingestion/docker/build_and_push.sh`. Fargate
tasks run the latest pushed image, and `bun run refresh` refuses to start until the
image matches the code.

## Optional settings

All of these live in `infra/cdk.json` under `context` and take effect on the next deploy.

| Setting | Purpose | Details |
| --- | --- | --- |
| `costAlerts` | Email alerts on question volume and monthly Bedrock spend | `infra/stacks/cost-alarms.ts` |
| `domainName`, `hostedZoneName`, `hostedZoneId` | Serve the web app from a custom domain | `infra/README.md` |
| `sso` | Sign in through an external identity provider (SAML or OIDC) | `infra/README.md` |

## Remove a deployment

```bash
(cd infra && bunx cdk destroy --all)
```

The raw document bucket, FAQ bucket, user pool and DynamoDB tables are retained and must
be deleted by hand. The work bucket, which holds the extraction and embedding caches, is
deleted with the stack; export it first if you may redeploy. The graph is not part of the
stack: turn off its deletion protection and delete it separately.
