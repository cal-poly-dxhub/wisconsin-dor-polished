# infra

The CDK app that deploys the chatbot as one CloudFormation stack, `WisconsinBotGraphRAG` by
default, made of nested stacks. The entry point is `bin/wisconsin-app.ts`; the root stack is
`WisconsinBotStack` in `stacks/stack.ts`. For a first deployment into a new account, follow
[docs/deploy.md](../docs/deploy.md).

## Stacks

| Nested stack | File | Contents |
| --- | --- | --- |
| `LambdaLayersStack` | `stacks/lambda-layers-stack.ts` | Lambda layers `websocket_utils` and `chat_contracts` |
| `WisconsinGraphRAGStack` | `stacks/graphrag-stack.ts` | Raw, work and FAQ S3 buckets; the FAQ Bedrock knowledge base and its data source; the FAQ-URL and model-config DynamoDB tables |
| `WisconsinSessionsStack` | `stacks/sessions-stack.ts` | Cognito user pool, app client and `Admins` group (`stacks/admins-group.ts`); optional single sign-on (`stacks/sso.ts`); HTTP API and chat API Lambda; WebSocket API with `$connect` / `$disconnect`; sessions, chat-history and rate-limit tables |
| `WisconsinGraphRAGMessagesStack` | `stacks/graphrag-messages-stack.ts` | Agentic retrieval Lambda, its EventBridge trigger, and the cost alarms (`stacks/cost-alarms.ts`) |
| `WisconsinIngestionStack` | `stacks/ingestion-stack.ts` | VPC, ECS cluster `wis-dor-ingestion`, ECR repository, Fargate task definition and task role, log group `/ecs/wis-dor-ingestion` |
| `WisconsinWebAppStack` | `stacks/webapp-stack.ts` | Next.js web app on CloudFront (`cdk-nextjs-standalone`), with an optional custom domain |

The chat API, WebSocket and retrieval Lambdas keep 90 days of logs (`stacks/log-retention.ts`).

The root stack's outputs (`ApiBaseUrl`, `WebSocketUrl`, `WebAppUrl`, bucket names, table names, the FAQ knowledge base
ids and `GraphRAGNeptuneGraphId`) are what `bun run setup`, `bun run refresh` and the other
tools read:

```bash
aws cloudformation describe-stacks --stack-name WisconsinBotGraphRAG --query "Stacks[0].Outputs"
```

## Context settings

Settings live under `context` in `infra/cdk.json`; any of them can be overridden for one
command with `-c key=value`.

| Key | Required | Meaning |
| --- | --- | --- |
| `neptuneGraphId` | yes | The Neptune Analytics graph the stack reads and loads. Synth fails without it. See [The pinned graph](#the-pinned-graph). |
| `allowedOrigins` | no | Browser origins the HTTP API accepts (CORS): the web app's CloudFront URL, plus `http://localhost:3000` for local development. Empty or unset allows any origin. `bun run setup set-origins` writes it. |
| `costAlerts` | no | `{ "email", "questionsPerHour", "questionsPerDay", "monthlyBedrockUsd" }`. Alarms on questions per hour (default 120) and per day (default 600) and a monthly Bedrock budget (default 500 USD), all sent to one SNS topic. Set `email` to subscribe an address; AWS sends a confirmation email that must be accepted. |
| `domainName`, `hostedZoneName`, `hostedZoneId` | no | A custom domain for the web app. All three must be set; the certificate is validated through the Route 53 zone. Empty strings mean the CloudFront domain. |
| `sso` | no | Single sign-on through DOR's identity provider. See [DOR single sign-on](#dor-single-sign-on). |
| `stackName` | no | Stack name, default `WisconsinBotGraphRAG`. Pass `-c stackName=<name>` or set `STACK_NAME`; the setup and refresh CLIs read `STACK_NAME`. |

## Commands

From the repository root:

```bash
bun run bundle   # copy Lambda sources into infra/bundle/ (bundles.toml); synth reads from there
bun run deploy   # bundle, run `bun run setup preflight`, then cdk deploy --all
```

From `infra/`, after `bun run bundle`:

```bash
bunx cdk diff        # compare with the deployed stack
bun run test         # Jest synth tests
bun run nag          # synth, then run the cdk-nag AWS Solutions rules
```

Credentials come from `AWS_PROFILE` and the region from `AWS_REGION`. Synth bundles the
Lambda dependencies in Docker, so Docker must be running.

Run `cdk diff` before every deploy and read the resource list. A change that replaces a
table, bucket or the user pool shows there before it happens.

`bun run nag` exits non-zero when a rule fires that is not in the reviewed list at the top of
`scripts/cdk-nag.js`. Each accepted rule carries its reason; entries marked `TODO` are open
items, described in [docs/security.md](../docs/security.md).

## The pinned graph

The Neptune Analytics graph is not a CDK resource. It is created and loaded outside
CloudFormation, and the stack selects one by id:

```jsonc
// infra/cdk.json -> "context"
"neptuneGraphId": "<graph-id>"
```

`stacks/stack.ts` passes the id to two consumers: the retrieval Lambda (environment variable
`NEPTUNE_GRAPH_ID` and an IAM statement scoped to that graph) and the ingestion task
definition (the same variable and a task-role statement scoped to that graph). A load with no
`--graph-id` therefore targets the pinned graph.

Keeping the graph out of the stack means a deploy can never replace or delete the corpus, and
moving to a different graph is a one-line change that is just as easy to undo.

## Moving to a new graph (blue/green)

Use this to rebuild the graph from scratch, or to test a pipeline change on a full corpus,
without touching the graph that serves users.

1. Create the new graph with 1024-dimension vector search and public connectivity, at
   128 m-NCU for the load:
   ```bash
   aws neptune-graph create-graph --graph-name <name> --provisioned-memory 128 \
     --public-connectivity --replica-count 0 --vector-search-configuration dimension=1024
   ```
   (`bun run setup create-graph` also creates a graph, but it writes the new id into
   `cdk.json` immediately, which is the promotion step below.)
2. Grant the ingestion task role access to it. The role is scoped to the pinned graph, so add
   the new graph's ARN to the `neptune-graph` statement in `stacks/ingestion-stack.ts` and
   deploy. Remove it again after promotion.
3. Load it:
   ```bash
   bun run refresh phase load --graph-id <new-graph-id> --now
   ```
4. Test it without touching production: run the harnesses in
   [docs/testing.md](../docs/testing.md) with `NEPTUNE_GRAPH_ID=<new-graph-id>` and
   `run_recall_probe.py --graph-id <new-graph-id>`.
5. Scale it to the serving size (32 m-NCU):
   ```bash
   aws neptune-graph update-graph --graph-identifier <new-graph-id> --provisioned-memory 32
   ```
6. Promote: set `neptuneGraphId` in `cdk.json` to the new id and run `cdk diff`. Only the
   graph id in the retrieval Lambda and ingestion task environments, their two IAM
   statements and the `GraphRAGNeptuneGraphId` output change. Commit and deploy.
7. Roll back, if needed, by setting `neptuneGraphId` back to the previous id and deploying.
   Keep the old graph until the new one has served for a while, then delete it. A graph made
   by `bun run setup create-graph` has deletion protection on; turn it off before deleting.

## DOR single sign-on

Users can sign in through DOR's identity provider, federated into the Cognito user pool over
SAML 2.0 or OIDC. The optional `sso` context value controls it (`stacks/sso.ts`). Without
`sso`, or with `"enabled": false`, a deploy adds nothing. Email and password sign-in keep
working in every mode.

The values DOR's identity team registers include the user pool id, so register the provider
against the pool in the account that serves users. A new pool means registering again.

### Step 1: redirect flow without DOR's provider (optional)

```jsonc
// infra/cdk.json -> "context"
"sso": {
  "enabled": true,
  "domainPrefix": "<cognito-domain-prefix>",
  "appUrls": ["https://<web-app-origin>", "http://localhost:3000"]
}
```

This adds a Cognito domain and turns on the authorization-code flow for the app client, with
callback `<origin>/auth/callback` and sign-out `<origin>/login` for each origin in `appUrls`.
The login page shows a single sign-on button that opens Cognito's own sign-in page, so the
round trip can be tested with an ordinary pool account. `cdk diff` shows one new
`AWS::Cognito::UserPoolDomain` and the app client updated in place.

`domainPrefix` is lowercase letters, digits and hyphens, and must be unique in the region.
`appUrls` are origins with no trailing slash.

### Step 2: DOR's provider

Give DOR's identity team the outputs of the `WisconsinSessionsStack` nested stack:
`SamlAcsUrl` and `SamlEntityId` for SAML, or `OidcRedirectUri` for OIDC. They return:

| | SAML | OIDC |
| --- | --- | --- |
| From DOR | federation metadata URL | issuer URL, client id, client secret |
| Email claim (default) | `http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress` | `email` |

Store an OIDC client secret in Secrets Manager, never in `cdk.json`. Then add a `provider`
block to `sso`:

```jsonc
"provider": {
  "type": "saml",                          // or "oidc"
  "name": "DOR",                           // provider name in Cognito
  "label": "Sign in with your DOR account",
  "metadataUrl": "https://..."             // SAML
  // OIDC instead: "issuerUrl": "...", "clientId": "...", "clientSecretName": "<secret-name>"
  // "emailAttribute": "..."               // only if DOR's email claim differs from the default
}
```

The button now goes straight to DOR. The pool requires an email address, so sign-in fails if
DOR's provider does not send the email claim.

Federated users appear in the pool as `<provider-name>_<id>`. Admin rights still come from
membership in the `Admins` group, added by hand (`bun run setup add-admin <email>`, see
[docs/operations.md](../docs/operations.md)).
