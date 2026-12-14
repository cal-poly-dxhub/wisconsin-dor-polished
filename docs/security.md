# Security

The security model of the deployed chatbot: who can sign in, what each caller may do,
how the APIs are protected, what each AWS role may touch, what is reachable from the
internet, what user data is stored and logged, and the open items that need a decision.
Every statement here is taken from the stack code in `infra/stacks/` and the Lambda code
in `backend/lambdas/`.

## Components and trust boundaries

| Component | Reachable from | Protected by |
| --- | --- | --- |
| Web app (CloudFront, Next.js server function) | Internet | Nothing; the pages are public, data comes from the APIs |
| HTTP API (sessions, messages, history, feedback, `/admin/*`) | Internet | Cognito JWT authorizer on every route |
| WebSocket API (answer streaming) | Internet | Cognito ID token checked in the `$connect` Lambda |
| Lambdas, EventBridge, DynamoDB, S3 | AWS APIs only | IAM |
| Neptune Analytics graph | Public endpoint | IAM (SigV4-signed requests only) |
| OpenSearch Serverless collection (FAQ knowledge base) | Public endpoint | IAM data-access policy |
| Ingestion Fargate tasks | No inbound access | Security group with no inbound rules |

## Authentication

**Cognito user pool.** Users sign in with email and password against one Cognito user
pool:

| Setting | Value |
| --- | --- |
| Self sign-up | Enabled; anyone with the web app URL can create an account |
| Sign-in name | Email address, verified by an emailed code |
| Password policy | At least 8 characters with lowercase, uppercase, digit and symbol |
| Account recovery | Email only |
| MFA | Not configured |
| App client | Public client (no secret); SRP and username/password flows enabled |
| Removal policy | Retained if the stack is deleted |

**Single sign-on.** The optional `sso` context federates DOR's identity provider (SAML 2.0
or OIDC) into the same pool. Email/password sign-in and self sign-up keep working when
SSO is on. Setup is in [infra/README.md](../infra/README.md#dor-single-sign-on).

**HTTP API.** Every route has an API Gateway JWT authorizer that checks the token's
signature against the pool's issuer and requires the audience to be the app client id,
so it accepts the pool's ID tokens for this app only. The Lambda identifies the caller by
the token's `sub` claim. There is one stage, `dev`.

**WebSocket API.** API Gateway cannot put a JWT authorizer on a WebSocket route, so the
`$connect` Lambda does the check itself. The browser passes its ID token and session id
in the connection URL's query string. The Lambda verifies the RS256 signature against
the pool's published keys, the expiry, issuer and audience, and that `token_use` is `id`,
then binds the connection to the session with a conditional write that succeeds only if
the session exists and its `userId` is the caller's `sub`. A bad token gets 401; someone
else's session, or a session with no owner, gets 404, the same as a missing one. The
`$connect` Lambda never logs the raw event, because its query string holds the token.
`$disconnect` only clears the connection id. There is no `$default` route, so the server
accepts no messages from the browser over the socket.

## Authorization

**Session ownership.** Each session records the `userId` that created it.

| Route | Check |
| --- | --- |
| `POST /session/{id}/message`, `GET /session/{id}/history`, `POST /session/{id}/feedback` | Session must exist and belong to the caller; otherwise 404 |
| `PATCH /session/{id}`, `DELETE /session/{id}` | Session must exist (404) and belong to the caller (400 *Not authorized*) |
| `GET /sessions` | Lists only the caller's sessions (`userIdIndex`) |

**Admins group.** Every `/admin/*` API route calls `require_admin()`, which returns 403
unless the token's `cognito:groups` claim contains `Admins`. The web app also hides the
admin pages from non-members, but that is presentation only; the API check is the
control. The group is created by the stack and members are added by hand
([Operations](operations.md#managing-users-and-admins)).

Admins can:

- read every user's questions, answers, feedback and email address (`/admin/activity`);
- read the text of every extracted chunk in the work bucket (`/admin/chunks`);
- add documents to the corpus by URL (`/admin/ingest`), which downloads them into the
  raw bucket and starts an ingestion Fargate task.

`/admin/ingest` only fetches `https` URLs on port 443 with no embedded credentials, on
an allowlist of the corpus publishers' hosts (`INGEST_ALLOWED_HOSTS` in
`backend/lambdas/chat_api/main.py`: revenue.wi.gov, docs.legis.wisconsin.gov, iaao.org
and the USPAP host). Every redirect is checked against the same allowlist. A request
takes at most 10 URLs and each download is capped at 50 MB. Documents are written under
`raw/` only.

## API protections

| Protection | Setting |
| --- | --- |
| CORS (HTTP API) | Origins from the `allowedOrigins` context in `infra/cdk.json`: the web app's URL, plus `http://localhost:3000` if local development is allowed. An empty list allows any origin. `bun run setup preflight` fails when the list names a CloudFront domain outside the account or misses the web app. |
| HTTP API throttle | 25 requests a second, burst 50, for all users together |
| Message route throttle | `POST /session/{id}/message`: 10 a second, burst 30, for all users together |
| WebSocket throttle | 20 a second, burst 40 (answer frames sent by the server are not counted) |
| Per-user message limit | 8 messages a minute and 60 an hour per account, counted in a DynamoDB table; over the limit returns 429 with the seconds to wait. A DynamoDB error lets the message through. |
| Request validation | Pydantic models for message and feedback bodies; the persona must be `citizen` or `government` |
| Cost alarms | Question-rate alarms and a monthly Bedrock budget ([Operations](operations.md#alarms-and-the-bedrock-budget)) |

The message route is the only one that spends model money, which is why it has its own
throttle and the per-user limit. Each question is one retrieval Lambda invocation with a
120-second timeout; the EventBridge rule that starts it does not retry.

**Model and tool exposure.** The research loop gives the model 14 tools, all read-only:
graph, vector and FAQ search, document and section reads, case-law lookup, worksheets,
flowcharts, and `prepare_answer`. None writes data, sends anything, or fetches a URL. A
malicious instruction hidden in a corpus document can therefore at worst produce a wrong
or incomplete answer. The corpus comes from public government and standards sources;
only Admins can add documents. The adequacy judge checks whether the retrieved material
answers the question; it is not a content-safety filter and allows the answer when it
fails. Bedrock Guardrails is not used.

## IAM

Each Lambda and the Fargate task has its own role. CDK `grant*` helpers add the DynamoDB
and S3 permissions shown, scoped to the named table or bucket and its indexes.

| Role | Can do |
| --- | --- |
| Retrieval Lambda | Read and write the chat history table; read the sessions, FAQ-URL and model-config tables; `s3:GetObject` and `s3:ListBucket` on the raw bucket; `neptune-graph:ExecuteQuery` and `ReadDataViaQuery` on the pinned graph's ARN only; `bedrock:InvokeModel*` on this account's `us.anthropic.*` inference profiles, `anthropic.*` foundation models (any US region the profiles route to) and Titan Embed Text v2; `bedrock:Retrieve` on the FAQ knowledge base; `execute-api:ManageConnections` on the chat WebSocket API |
| REST API Lambda (`ApiHandler`) | Read and write the sessions, chat history and rate-limit tables; `events:PutEvents` on the default event bus; `s3:PutObject` on `raw/*` of the raw bucket; `s3:GetObject` on `extracted/*` and `s3:ListBucket` on the work bucket; `ecs:RunTask` on the ingestion task definition; `iam:PassRole` on the ingestion task and execution roles. The last three serve `/admin/ingest` only. |
| `$connect` / `$disconnect` Lambdas | Read and write the sessions table |
| Ingestion task | Read, write, list and delete in the raw and work buckets; `bedrock:InvokeModel` on `us.anthropic.*` and `us.amazon.nova-*` inference profiles, the matching foundation models and Titan Embed Text v2; read, write and delete data in the pinned graph's ARN only. No Textract. |
| FAQ knowledge base | Read the FAQ bucket; read and write its OpenSearch Serverless collection (data-access policy names this role only) |

The graph is not part of the stack, so loading a graph other than the pinned one from
Fargate requires adding that graph's ARN to the ingestion role for the duration of the
load ([infra/README.md](../infra/README.md#moving-to-a-new-graph-bluegreen)). Model
permissions are scoped by model family rather than exact model id so a model can be
changed through configuration without an IAM change.

## Network exposure

- **CloudFront and both API Gateways** are public endpoints. There is no AWS WAF web ACL
  on any of them.
- **No Lambda runs in a VPC.** They reach AWS services over public AWS endpoints.
- **Neptune Analytics** is created with public connectivity (`bun run setup
  create-graph`). The endpoint is on the internet, but every request must be signed with
  SigV4 by a principal that has `neptune-graph` permissions on the graph's ARN; there is
  no password or anonymous access. Check the setting with
  `aws neptune-graph get-graph --graph-identifier <graph-id> --query publicConnectivity`.
- **The OpenSearch Serverless collection** behind the FAQ knowledge base has a network
  policy that allows public access, with a data-access policy limited to the knowledge
  base's role and the index-setup role. The collection is encrypted with an AWS-owned key.
- **Ingestion Fargate tasks** run in public subnets with a public IP and no NAT gateway.
  Their security group allows all outbound traffic and no inbound traffic. The container
  runs as a non-root user (`ingest`).

## Data stored and retention

| Store | Contents | Protection | Kept |
| --- | --- | --- | --- |
| Chat history table | Every question, answer, source list, research trace, clarification, and feedback | AWS-managed KMS key; point-in-time recovery (35 days); retained if the stack is deleted | Indefinitely (no TTL) |
| Sessions table | Session owner (`userId`), the user's email, title, timestamps, WebSocket connection id | Default encryption; point-in-time recovery; retained | Indefinitely (no TTL on the table) |
| Rate-limit table | Per-user message counters | Default encryption | Expired by TTL within about an hour; deleted with the stack |
| Model-config table | Prompts | AWS-managed KMS key; retained | Until replaced |
| FAQ-URL table | FAQ question to public URL map | Default encryption; retained | Until replaced |
| Cognito user pool | Email addresses and password hashes | Cognito | Retained if the stack is deleted |
| Raw bucket | Source documents, worksheet and flowchart sidecars | TLS required (`enforceSSL`), public access blocked, S3-managed encryption; retained | Until removed by a refresh |
| Work bucket | Extraction, alias and embedding caches, backups | TLS required, public access blocked; deleted with the stack | Until replaced |
| FAQ bucket | FAQ documents | TLS required, public access blocked; retained | Until replaced |
| Neptune graph | Corpus chunks and vectors | Deletion protection on (set by `create-graph`) | Until replaced |

Users can type anything into a question, including parcel numbers, owner names and case
details, and all of it is stored in the chat history table. Deleting a session in the
web app deletes that session's chat history rows.

**Log retention.** The retrieval, REST API, `$connect` and `$disconnect` Lambda log
groups keep 90 days. The ingestion log group `/ecs/wis-dor-ingestion` keeps 30 days.
Log groups of the web app's server functions and CDK helper functions keep the CDK
default of 731 days. API Gateway access logging is off.

## Logging of user content

The flags are in `config/retrieval.toml` and become the retrieval Lambda's environment
on deploy:

| Flag | Default | Effect |
| --- | --- | --- |
| `LOG_QUERY_TEXT` | `true` | Questions and tool search text appear in log events as `query_preview` (up to `LOG_MAX_TEXT_CHARS`, 500). When `false`, only a hash and the length are logged. |
| `LOG_NEPTUNE_QUERY_TEXT` | `true` | Graph query text appears in Neptune trace events (up to `LOG_MAX_QUERY_CHARS`, 1000) |
| `LOG_AGENT_TRACE` | `true` | Turn-level research events (warnings and errors are logged regardless) |
| `LOG_TOOL_TRACE`, `LOG_NEPTUNE_TRACE` | `true` | Per-tool and per-graph-query events |
| `EMIT_AGENT_TRACE` | `true` | Sends the research trace to the user's browser over the WebSocket; it is also stored with the answer |

The REST API Lambda logs every incoming request event in full. That event includes the
request body (the question text on `POST /message`, feedback text) and the token claims
the authorizer passes through, among them the user's email address.

To keep question text out of CloudWatch, set `LOG_QUERY_TEXT` and
`LOG_NEPTUNE_QUERY_TEXT` to `"false"` and deploy, and change the REST API Lambda's
request log line in `backend/lambdas/chat_api/main.py` to omit the body and claims. The
investigation workflow in [Operations](operations.md#investigating-a-query) still works,
because the question text is in the chat history table.

## Secrets

- No credentials, keys or passwords are stored in the repository. Runtime configuration
  is passed to the Lambdas as environment variables set by CDK: table names, bucket
  names, the graph id and URLs, none of them secret.
- The web app embeds only public values: the user pool id, the app client id and the two
  API URLs.
- An OIDC client secret for single sign-on is read from AWS Secrets Manager by name
  (`clientSecretName` in the `sso` context) and never written to `cdk.json`. Nothing else
  uses Secrets Manager.
- Local `.env` files are ignored by git.

## Dependency and infrastructure checks

**cdk-nag.** Runs the AWS Solutions rule pack over the synthesized templates and fails on
any rule not explicitly accepted. Docker must be running for the synth.

```bash
cd infra && bun run nag
```

Rules accepted in `infra/scripts/cdk-nag.js`, with the reason recorded there:

| Rule | Accepted because |
| --- | --- |
| IAM4 | `AWSLambdaBasicExecutionRole` on Lambda roles (logging only) |
| IAM5 | Wildcards from CDK `grant*` helpers (table indexes, bucket objects), Bedrock model-family ARNs and third-party constructs |
| APIG4 | `$connect` verifies the token in its Lambda; `$disconnect` cannot take an authorizer |
| DDB3 | Tables without point-in-time recovery can be rebuilt (FAQ-URL, model config) or are throwaway (rate limits) |
| ECS2 | Ingestion task environment variables are not secret |
| SQS3, CFR7 | Resources created by the Next.js hosting construct |
| CFR1 | No geographic restriction wanted |
| CFR4 | Default CloudFront certificate; its TLS policy is fixed without a custom domain |

The remaining accepted rules are open decisions, listed under
[Known open items](#known-open-items): L1, APIG1, S1, CFR3, CFR2, VPC7, ECS4, COG2, COG8.

**Dependency audits.** No CI pipeline runs these; run them before a release.

```bash
cd frontend && bun audit
uvx pip-audit -r backend/lambdas/agentic_retrieval/requirements.txt
uvx pip-audit -r backend/lambdas/chat_api/requirements.txt
uvx pip-audit -r backend/lambdas/websocket/requirements.txt
uvx pip-audit -r tools/ingestion/docker/requirements.txt
```

Repeat `pip-audit` for the `requirements.txt` files of the two layers under
`backend/layers/`.

## Known open items

Each item needs a decision by DOR. They are ordered roughly by risk.

| Item | Current state | Recommendation |
| --- | --- | --- |
| Open self sign-up | Anyone who finds the web app URL can create an account with any email address, read answers drawn from the corpus and spend Bedrock money up to the per-user limit. | Once SSO is live, set `selfSignUpEnabled: false` in `infra/stacks/sessions-stack.ts` and remove the `/signup` page. Until then, either do the same and create accounts with `admin-create-user`, or accept the exposure with the cost alarms as the backstop. |
| No MFA (COG2, COG8) | MFA is not configured, including for Admins, who can read every user's questions and email. | Rely on the identity provider's MFA once SSO is live; until then, enable optional TOTP MFA for the pool and require it of Admins. |
| Question text in logs | `LOG_QUERY_TEXT` and `LOG_NEPTUNE_QUERY_TEXT` are on, and the REST API Lambda logs whole request events including email. | Turn both flags off and trim the REST API log line ([Logging of user content](#logging-of-user-content)). |
| No retention policy | Chat history and sessions are kept indefinitely. | Decide a retention period, then add a TTL attribute to both tables and write it on every row. |
| No WAF (CFR2) | CloudFront and the APIs have no web ACL. API Gateway throttles and the per-user limit are the only rate controls. | Add an AWS WAF web ACL with the AWS managed core rule set and a rate-based rule on the CloudFront distribution. |
| No content filter | The model has only read-only tools, and the adequacy judge is not a safety filter. | If a content or prompt-attack filter is required, add Bedrock Guardrails to the model calls and re-run the accuracy harness ([Testing](testing.md)) to measure the effect. |
| Neptune public endpoint | The graph accepts SigV4-signed requests from the internet. | Acceptable while IAM is the control. If a private data plane is required, turn off public connectivity, put the retrieval Lambda and the Fargate task in a VPC with a Neptune Analytics interface endpoint, and add VPC endpoints or NAT for Bedrock, S3, DynamoDB and the API Gateway management API. |
| OpenSearch Serverless public network policy | The FAQ collection allows public network access, guarded by its IAM data-access policy. | Acceptable while IAM is the control; a VPC endpoint policy is the private option. |
| `/admin/ingest` privileges | The REST API role can write to `raw/`, start the ingestion task and pass its roles. | If documents are only added through `bun run refresh`, remove the route and those three permissions. |
| Access and audit logs (APIG1, S1, CFR3, VPC7, ECS4) | No API Gateway access logs, S3 server access logs, CloudFront logs, VPC flow logs or Container Insights. | Turn on API Gateway access logs at least, for an audit trail of who called what. The others trade cost for forensic value. |
| Lambda runtimes (L1) | Python Lambdas run on Python 3.12; some CDK helper functions are not on the newest Node.js runtime. | Move to the latest supported runtimes and re-run the test suites. |
| Long-lived web app logs | Web app and CDK helper function logs keep 731 days. | Set a shorter retention to match the 90-day application logs. |
| No CI | Tests, cdk-nag and dependency audits run only by hand. | Run them on every pull request. |
