# Operations

Day-to-day running of a deployed chatbot: checking that it is healthy, reacting to alarms,
finding logs, tracing a single question, reading feedback, managing users, changing
prompts, sizing the graph and knowing what it costs. Deploying is covered in
[Deploying](deploy.md) and corpus updates in [Updating the knowledge base](update-knowledge-base.md).

## Shell setup

Every command below reads the account, region and stack from the environment:

```bash
export AWS_PROFILE=<your-profile>
export AWS_REGION=us-east-1
export STACK_NAME=WisconsinBotGraphRAG   # the default; change it if you deployed under another name
```

Most AWS resources have generated names. Look them up rather than copying them from
anywhere:

```bash
# Stack outputs: API and WebSocket URLs, web app URL, Cognito pool and client ids,
# bucket names, the pinned graph id, the model-config table, ingestion settings.
aws cloudformation describe-stacks --stack-name "$STACK_NAME" --query "Stacks[0].Outputs"

# The retrieval Lambda (one invocation per question) and the REST API Lambda.
RETRIEVAL_FN=$(aws lambda list-functions \
  --query "Functions[?contains(FunctionName, '$STACK_NAME') && contains(FunctionName, 'AgenticRetrievalFunction')].FunctionName | [0]" \
  --output text)
API_FN=$(aws lambda list-functions \
  --query "Functions[?contains(FunctionName, '$STACK_NAME') && contains(FunctionName, 'ApiHandler')].FunctionName | [0]" \
  --output text)

# The chat history table, read from the retrieval Lambda's configuration.
CHAT_TABLE=$(aws lambda get-function-configuration --function-name "$RETRIEVAL_FN" \
  --query "Environment.Variables.CHAT_HISTORY_TABLE_NAME" --output text)

# The Cognito user pool and the pinned graph.
POOL_ID=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[?OutputKey=='CognitoUserPoolId'].OutputValue" --output text)
GRAPH_ID=$(aws cloudformation describe-stacks --stack-name "$STACK_NAME" \
  --query "Stacks[0].Outputs[?OutputKey=='GraphRAGNeptuneGraphId'].OutputValue" --output text)
```

The later sections use `$RETRIEVAL_FN`, `$API_FN`, `$CHAT_TABLE`, `$POOL_ID` and `$GRAPH_ID`.

## Checking health

Three checks, from cheapest to most complete.

**Account and graph.**

```bash
bun run setup preflight
```

Prints `ok`, `warn` or `FAIL` for CDK bootstrap, Docker, whether the stack exists, the
pinned graph (exists, `AVAILABLE`, 1024-dimension vectors, current m-NCU) and the allowed
web origins. Docker only matters for deploying; a Docker failure on an operations laptop
can be ignored. Add `--bedrock` to make one tiny call to each of the four models, which
catches lost model access.

**Graph contents.**

```bash
bun run refresh verify
```

Prints the graph's status and size, the number of documents and chunks loaded, and
reports as `PROBLEM` any manifest document missing from the graph, any manifest document
with no chunks, any graph document no longer in the corpus, and any chunk not attached to
a document. It exits non-zero when it finds a problem. Fixes are in
[Updating the knowledge base](update-knowledge-base.md#when-something-goes-wrong).

**End to end.** Sign in to the web app (`WebAppUrl` output) and ask a question with a
known answer, for example *"When is the deadline to file an objection with the board of
review?"* An answer that streams with source cards confirms Cognito, both APIs, the
retrieval Lambda, the graph, the FAQ knowledge base and the models are all connected.

## Alarms and the Bedrock budget

The stack creates one SNS topic (display name *Wisconsin DOR chatbot cost alerts*) and
three notifications that publish to it:

| Notification | Fires when | Default |
| --- | --- | --- |
| Questions-per-hour alarm | Retrieval Lambda invocations in one hour exceed the threshold | 120 |
| Questions-per-day alarm | Retrieval Lambda invocations in one day exceed the threshold | 600 |
| Budget `<stack-name>-bedrock-monthly` | Bedrock spend for the month, actual or forecast, exceeds 100% of the limit | $500 |

The alarms count retrieval Lambda invocations because each question is exactly one
invocation. The budget covers every Bedrock charge in the account, including ingestion
and test runs, not only the chatbot's questions.

Settings live in the `costAlerts` context in `infra/cdk.json` and take effect on the next
deploy:

```json
"costAlerts": {
  "email": "<alerts-address>",
  "questionsPerHour": 120,
  "questionsPerDay": 600,
  "monthlyBedrockUsd": 500
}
```

Nothing is notified until `email` is set. AWS then sends a confirmation message to that
address, and the subscription only becomes active once someone clicks the link in it.

The budget filters on billing service names. Claude models bill under their own names
(for example *Claude Sonnet 4.6 (Amazon Bedrock Edition)*), so switching to a different
model means adding its billing name to `BEDROCK_BILLING_SERVICES` in
`infra/stacks/cost-alarms.ts`. Cost Explorer's *Service* filter lists the exact names.

To see alarm state:

```bash
aws cloudwatch describe-alarms \
  --query "MetricAlarms[?contains(AlarmName, 'QuestionsPer')].[AlarmName,StateValue,StateUpdatedTimestamp]" \
  --output table
```

**When an alarm fires.** Open `/admin/activity`, narrow the time range to the alarm
window and look at who asked what (each row shows the user's email). A training session
or demo explains a burst. Automated or abusive use from one account can be stopped by
disabling that user (see [Managing users and admins](#managing-users-and-admins)). Each
account is already limited to 8 questions a minute and 60 an hour; see
[Security](security.md#api-protections).

## Logs

| Component | Log group | Retention |
| --- | --- | --- |
| Retrieval Lambda (research loop, judge, answer stream) | `/aws/lambda/<retrieval function name>` | 90 days |
| REST API Lambda (sessions, history, feedback, `/admin/*`) | `/aws/lambda/<ApiHandler function name>` | 90 days |
| WebSocket `$connect` / `$disconnect` Lambdas | `/aws/lambda/<ConnectHandler / DisconnectHandler function name>` | 90 days |
| Ingestion Fargate tasks | `/ecs/wis-dor-ingestion` | 30 days |

Lambda log groups are always `/aws/lambda/` followed by the function name, so
`/aws/lambda/$RETRIEVAL_FN` is the one to read for answer problems. To follow a log live:

```bash
bun run stream "$RETRIEVAL_FN"          # wraps: aws logs tail /aws/lambda/<name> --follow
aws logs tail /ecs/wis-dor-ingestion --follow
```

The retrieval Lambda writes one JSON object per structured event, each with an `event`
name and the `query_id`. It also has X-Ray tracing on, so per-invocation timing is
available in the X-Ray console. What these logs contain about users is described in
[Security](security.md#logging-of-user-content).

## Investigating a query

Every question gets a `queryId` (a UUID). It is the key of the question's row in the chat
history table and appears in every structured log line for that question. Get it from
the `/admin/activity` page (open the row) or from the user.

**Step 1: the stored question and answer.**

```bash
aws dynamodb get-item --table-name "$CHAT_TABLE" \
  --key '{"queryId": {"S": "<query-id>"}}' --output json
```

The useful attributes are `query`, `answer`, `timestamp`, `resources` (the source cards,
under `.M.data.M`), `trace` (the research trace shown in the UI), optional `clarification`
and `flowchart`, and any feedback (`thumbUp`, `rating`, `feedback`, `richFeedback`). A
row with an empty `answer` is the placeholder written when the question was sent: the
retrieval Lambda never finished, so go straight to its logs.

**Step 2: the trace in CloudWatch.**

The stored `timestamp` is when the answer finished streaming. The Lambda starts 30 to 60
seconds earlier, so search a window that begins about 90 seconds before it.

The quickest search is CloudWatch Logs Insights in the console: choose the log group
`/aws/lambda/<retrieval function name>`, set the time range around the timestamp, and run

```
fields @timestamp, @message
| filter @message like "<query-id>"
| sort @timestamp asc
```

From the command line, read the most recent log streams and search them locally.
`filter-log-events` with a UUID as the pattern often finds nothing because CloudWatch
splits patterns on hyphens.

```bash
# Recent log streams, newest first
aws logs describe-log-streams --log-group-name "/aws/lambda/$RETRIEVAL_FN" \
  --order-by LastEventTime --descending --limit 5 \
  --query "logStreams[].[logStreamName, lastEventTimestamp]" --output text

# Epoch milliseconds for 90 seconds before the DynamoDB timestamp
START=$(python3 -c "from datetime import datetime; print(int(datetime.fromisoformat('<timestamp>').timestamp() * 1000) - 90000)")

aws logs get-log-events --log-group-name "/aws/lambda/$RETRIEVAL_FN" \
  --log-stream-name '<stream-name>' --start-time "$START" --no-paginate --output json \
  | jq -r '.events[].message' | grep "<query-id>"
```

**Structured events to look for**, in the order they occur:

| Event | Meaning |
| --- | --- |
| `agentic_retrieval_request_received` | The question reached the Lambda; the true start time |
| `agent_tool_call` | One research tool call, with its input |
| `agent_tool_result` | That tool's result summary: chunk counts and documents found |
| `wpam_dedup` | Which WPAM editions were kept or dropped |
| `agent_loop_complete` | End of research: turns used, cited documents, where each document was found |
| `adequacy_judged` | The judge's verdict: ANSWER, CLARIFY or DECLINE |
| `answer_stream_complete` | The answer finished streaming; close to the DynamoDB timestamp |

Token use per model call is in `agent_turn_model_response` (research turns) and
`answer_stream_usage` (the answer). What the research loop, tools and judge do is
explained in [Architecture](architecture.md).

**Writing it up.** A useful report has: a summary (query id, timestamps, total time split
into research and streaming, turns, documents found by search versus by graph neighbors,
cited documents, feedback); one row per tool call (turn, tool, input, latency); the cited
sources; and observations (good behavior to keep, missing documents, wrong citations,
wasted turns).

## Chat history and feedback

Every question and answer is stored in the chat history table, with the feedback users
leave on it: `thumbUp` (true/false), `rating` (`up`, `mid` or `down`), the comment in
`feedback`, and the structured feedback form in `richFeedback` with its
`feedbackSubmittedAt` time.

**In the web app.** `/admin/activity` (Admins only) lists every question newest first,
with the user's email, feedback, a time-range filter, a feedback filter (up, mixed, down)
and text search. Opening a row shows the full answer, all feedback and the research trace. The list is
cached in the browser for five minutes; the sync button refreshes it. `/admin/canvas`
draws the research trace of a question as a diagram.

**From the command line.** The `activityIndexV3` index orders all rows by time, so a
time-range read is a query rather than a full scan. It holds `sessionId`, `query`,
`thumbUp`, `feedback` and `rating`; fetch a row with `get-item` for the answer and trace.

```bash
# Questions since a date
aws dynamodb query --table-name "$CHAT_TABLE" --index-name activityIndexV3 \
  --key-condition-expression "gsi1pk = :all AND #ts >= :since" \
  --expression-attribute-names '{"#ts": "timestamp"}' \
  --expression-attribute-values '{":all": {"S": "ALL"}, ":since": {"S": "<YYYY-MM-DD>"}}' \
  --output json

# Thumbs-down answers since a date
aws dynamodb query --table-name "$CHAT_TABLE" --index-name activityIndexV3 \
  --key-condition-expression "gsi1pk = :all AND #ts >= :since" \
  --filter-expression "#r = :down" \
  --expression-attribute-names '{"#ts": "timestamp", "#r": "rating"}' \
  --expression-attribute-values '{":all": {"S": "ALL"}, ":since": {"S": "<YYYY-MM-DD>"}, ":down": {"S": "down"}}' \
  --output json

# Everything, with answers (a full scan)
aws dynamodb scan --table-name "$CHAT_TABLE" --output json > chat_history.json
```

Filter on `rating` rather than `thumbUp`: a *mixed* rating is stored with
`thumbUp = false`, so `thumbUp` alone cannot tell mixed from down.

## Managing users and admins

Users live in the Cognito user pool (`CognitoUserPoolId` output). Anyone with the web
app URL can create an account with a verified email address; the
[Security](security.md#authentication) page covers that and the single sign-on option.

**Admins.** Membership of the Cognito group `Admins` gives access to every `/admin` page
and API: activity, chunk browser, canvas and document ingest. The stack creates the group;
members are added by hand. The user must have signed up (or signed in once through single
sign-on) first.

```bash
bun run setup add-admin <email>
```

The user must sign out and back in before the change takes effect, because group
membership is read from the sign-in token.

**Other user tasks** use the Cognito CLI or console:

```bash
# Who is an admin
aws cognito-idp list-users-in-group --user-pool-id "$POOL_ID" --group-name Admins \
  --query "Users[].Attributes[?Name=='email'].Value" --output text

# Find a user's username from their email
aws cognito-idp list-users --user-pool-id "$POOL_ID" --filter 'email = "<email>"' \
  --query "Users[].Username" --output text

# Remove admin rights
aws cognito-idp admin-remove-user-from-group --user-pool-id "$POOL_ID" \
  --username <username> --group-name Admins

# Block a user (reversible with admin-enable-user), or delete them
aws cognito-idp admin-disable-user --user-pool-id "$POOL_ID" --username <username>
aws cognito-idp admin-delete-user  --user-pool-id "$POOL_ID" --username <username>

# Create an account for someone (Cognito emails a temporary password)
aws cognito-idp admin-create-user --user-pool-id "$POOL_ID" --username <email> \
  --user-attributes Name=email,Value=<email> Name=email_verified,Value=true
```

A disabled user cannot sign in again, but a sign-in token they already hold stays valid
until it expires (one hour by default).

Signing in through DOR's identity provider (SAML or OIDC) is set up with the `sso`
context; see [DOR single sign-on](../infra/README.md#dor-single-sign-on).

## Updating prompts

The prompts are in `config/model_configs.toml`: `agenticRetrieval` (research loop),
`answerStream` (the answer), `adequacyJudge` (the judge) and the two persona suffixes
`personaGovernment` and `personaCitizen`. The retrieval Lambda reads them from the
model-config DynamoDB table when an instance starts. After editing the file:

```bash
bun run upload-prompts                                   # all entries
bun run upload-prompts --only agenticRetrieval           # one entry
bun run upload-prompts --dry-run                         # validate only
```

No deploy is needed. Running Lambda instances keep the prompts they loaded until Lambda
replaces them; new instances pick up the new text. A deploy replaces every instance at
once. Commit the TOML change together with the upload so the table and git agree.

If the table cannot be read, the Lambda logs `Failed to load prompt ... Using bundled
fallback` and uses a copy bundled with the code; the rule for keeping that copy in step
with the TOML is in [CLAUDE.md](../CLAUDE.md#rules). Run the accuracy harness
in [Testing](testing.md) before uploading a prompt change to production.

## Scaling the graph

The Neptune Analytics graph is billed by provisioned memory (m-NCU) for every hour it
exists.

| Size | When |
| --- | --- |
| 32 m-NCU | Normal running. The smallest size that holds the corpus; 16 is rejected. |
| 128 m-NCU | Full loads. A full load fails at smaller sizes. |

`bun run refresh run` handles this: when more than 50 documents changed it scales the
graph to 128, runs the load and scales it back to its previous size when the load task
stops. Targeted refreshes of up to 50 documents run at the normal size. If the command
loses track of a running load (Ctrl-C, expired credentials) it leaves the graph at 128 and
prints the command to scale back. Check the current size with `bun run setup preflight`
and change it by hand with:

```bash
aws neptune-graph update-graph --graph-identifier "$GRAPH_ID" --provisioned-memory 32
```

A resize takes 10 to 20 minutes. Queries keep working while it runs.

Full loads and other work that rewrites most of the graph run outside DOR business hours
(before 7 AM or after 6 PM Central, or weekends). While a full load replaces the chunks
and their vectors, live questions can get thin or empty answers with no error. The
refresh commands refuse to start a full load during business hours unless given `--now`.
Single-document loads are safe at any time.

## Costs

Approximate us-east-1 on-demand figures, from measured usage.

| Item | Cost |
| --- | --- |
| Neptune Analytics graph at 32 m-NCU | about $0.96 an hour, about $700 a month |
| OpenSearch Serverless collection behind the FAQ knowledge base | about $350 a month |
| Bedrock models per question (research loop, judge, answer, embeddings) | about $0.27 |
| Everything else (Lambda, API Gateway, DynamoDB, S3, CloudFront, EventBridge, logs) | about $15 to $40 a month |
| A full corpus refresh (larger graph during the load, plus model calls) | about $10 to $60 per refresh |

Monthly cost is therefore roughly:

```
$1,070 + $0.27 × questions asked that month
```

The graph and the FAQ collection run around the clock, so most of the bill does not
depend on how many questions are asked. The graph at 128 m-NCU costs four times its
32 m-NCU rate, which is why it is scaled back after every full load. A second graph kept
for a blue/green swap ([infra/README.md](../infra/README.md#moving-to-a-new-graph-bluegreen))
doubles the graph cost until the old one is deleted.

Cost Explorer, filtered by service, shows the actual spend. Claude models appear as their
own services (for example *Claude Sonnet 4.6 (Amazon Bedrock Edition)*), separate from
*Amazon Bedrock*.

## Troubleshooting

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| A question never gets an answer; the chat history row has an empty `answer` | The retrieval Lambda failed or timed out (limit 120 seconds) | Find the query in the retrieval Lambda log ([Investigating a query](#investigating-a-query)) and read the error |
| An error message appears in the chat instead of an answer | The retrieval Lambda caught an error and reported it over the WebSocket | Same as above; the frame carries the `queryId` |
| `429` when sending a message | The user passed 8 messages a minute or 60 an hour, or the whole API is at its throttle limit | Wait for the window to pass; see [Security](security.md#api-protections) for the limits |
| `403` on `/admin` pages or APIs, or *Admin access required* | The user is not in `Admins`, or added but not yet signed out and in | `bun run setup add-admin <email>`, then sign out and back in |
| Browser console shows CORS errors | The page's origin is not in `allowedOrigins` (for example after adding a custom domain) | `bun run setup set-origins`, or edit `allowedOrigins` in `infra/cdk.json`, then deploy |
| The WebSocket will not connect, or answers never stream | Expired sign-in token, or the session belongs to another user (`$connect` returns 401 or 404) | Sign out and back in; check the `ConnectHandler` log |
| Answers are thin or say nothing was found, everywhere at once | A full load is running, or the graph is not `AVAILABLE` | `bun run setup preflight`; check `/ecs/wis-dor-ingestion` for a running load |
| One document's content is missing or stale | It failed to load or was never loaded | `bun run refresh verify`, then `bun run refresh run --doc <doc-id>` |
| `Bedrock ... AccessDeniedException` or throttling errors in the logs | Model access removed, or account quota reached | `bun run setup preflight --bedrock`; request a quota increase in Service Quotas |
| A prompt change has no effect | Old Lambda instances still hold the previous prompt, or the upload went to another stack | Confirm `STACK_NAME` and `AWS_REGION`, upload again, wait for instances to recycle or deploy |
| The graph is still at 128 m-NCU after a refresh | The refresh lost track of the load | Wait for the ECS task to stop, then scale back ([Scaling the graph](#scaling-the-graph)) |
| A cost alarm fired | A burst of questions | [When an alarm fires](#alarms-and-the-bedrock-budget) |
