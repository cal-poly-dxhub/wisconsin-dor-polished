"""Set up and check a deployment of the chatbot stack in an AWS account.

Run with `bun run setup <command>` (or `uv run python -m tools.stack_setup`).
Credentials come from AWS_PROFILE / the default chain, the region from
AWS_REGION (default us-east-1), and the stack name from STACK_NAME (default
WisconsinBotGraphRAG).

Commands:
    preflight      Check the account before `bun run deploy`.
    create-graph   Create the Neptune Analytics graph and pin it in infra/cdk.json.
    set-origins    Pin the deployed web app URL as the API's allowed CORS origin.
    export-data    Copy documents, caches and FAQ data from a deployed stack to a folder.
    import-data    Copy a folder written by export-data into this account's stack.
    sync-faqs      Index the FAQ bucket into the FAQ knowledge base.
    add-admin      Add a user to the Admins group.

See docs/deploy.md for the order these run in.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

REPO_ROOT = Path(__file__).resolve().parents[1]
CDK_JSON = REPO_ROOT / "infra" / "cdk.json"
LOCAL_DEV_ORIGIN = "http://localhost:3000"
VECTOR_DIMENSION = 1024

# Work-bucket prefixes worth copying. They hold the LLM classification, alias
# and embedding caches, so a graph load from a copy costs no Bedrock calls.
WORK_PREFIXES = ("classified", "extracted", "aliases", "embedded", "dedup")

# One tiny call per model the stack uses, to catch missing Bedrock access.
BEDROCK_CHAT_MODELS = (
    "us.anthropic.claude-sonnet-4-6",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    "us.amazon.nova-2-lite-v1:0",
)
BEDROCK_EMBED_MODEL = "amazon.titan-embed-text-v2:0"


def region() -> str:
    return os.environ.get("AWS_REGION", "us-east-1")


def stack_name() -> str:
    return os.environ.get("STACK_NAME", "WisconsinBotGraphRAG")


def client(service: str):
    return boto3.client(service, region_name=region())


def stack_outputs(name: str | None = None) -> dict[str, str]:
    """Root-stack outputs as {key: value}; empty if the stack is not deployed."""
    try:
        stacks = client("cloudformation").describe_stacks(StackName=name or stack_name())
    except ClientError as e:
        if "does not exist" in str(e):
            return {}
        raise
    return {o["OutputKey"]: o["OutputValue"] for o in stacks["Stacks"][0].get("Outputs", [])}


def stack_bucket(output_key: str) -> str:
    """A bucket name from the stack outputs, e.g. GraphRAGRawBucketName."""
    return require_outputs(output_key)[output_key]


def require_outputs(*keys: str) -> dict[str, str]:
    outputs = stack_outputs()
    missing = [k for k in keys if not outputs.get(k)]
    if missing:
        sys.exit(
            f"Stack {stack_name()} in {region()} is missing outputs {missing}. "
            "Deploy it first (bun run deploy)."
        )
    return outputs


def read_cdk_context() -> dict:
    return json.loads(CDK_JSON.read_text())["context"]


def write_cdk_context(**values) -> None:
    data = json.loads(CDK_JSON.read_text())
    data["context"].update(values)
    CDK_JSON.write_text(json.dumps(data, indent=2) + "\n")


# --- preflight ---------------------------------------------------------------


class Report:
    def __init__(self) -> None:
        self.failures = 0

    def ok(self, msg: str) -> None:
        print(f"  ok    {msg}")

    def warn(self, msg: str) -> None:
        print(f"  warn  {msg}")

    def fail(self, msg: str) -> None:
        self.failures += 1
        print(f"  FAIL  {msg}")


def check_graph(graph_id: str | None, account: str, report: Report) -> None:
    if not graph_id:
        report.fail("neptuneGraphId is not set in infra/cdk.json. Run: bun run setup create-graph")
        return
    try:
        graph = client("neptune-graph").get_graph(graphIdentifier=graph_id)
    except ClientError as e:
        code = e.response["Error"]["Code"]
        if code in ("ResourceNotFoundException", "ValidationException"):
            report.fail(
                f"Graph {graph_id} (pinned in infra/cdk.json) does not exist in account "
                f"{account} / {region()}. Run: bun run setup create-graph"
            )
        else:
            report.fail(f"Could not read graph {graph_id}: {code}")
        return
    if graph["status"] != "AVAILABLE":
        report.fail(f"Graph {graph_id} is {graph['status']}, not AVAILABLE")
        return
    dim = graph.get("vectorSearchConfiguration", {}).get("dimension")
    if dim != VECTOR_DIMENSION:
        report.fail(f"Graph {graph_id} has vector dimension {dim}; it must be {VECTOR_DIMENSION}")
        return
    report.ok(f"graph {graph_id} is AVAILABLE at {graph['provisionedMemory']} m-NCU")


def origin_problems(
    origins: list[str], own_domains: set[str], web_app_url: str | None
) -> list[str]:
    """Return why the allowedOrigins pin is wrong for this account, if it is."""
    problems = []
    for origin in origins:
        host = origin.removeprefix("https://")
        if host.endswith(".cloudfront.net") and host not in own_domains:
            problems.append(
                f"allowedOrigins has {origin}, which is not a CloudFront distribution in "
                "this account. Clear it before the first deploy, then after it run: "
                "bun run setup set-origins"
            )
    if web_app_url and origins and web_app_url not in origins:
        problems.append(
            f"allowedOrigins does not include the web app ({web_app_url}). "
            "Run: bun run setup set-origins"
        )
    return problems


def check_origins(origins: list[str], report: Report) -> None:
    domains: set[str] = set()
    for page in client("cloudfront").get_paginator("list_distributions").paginate():
        for dist in page.get("DistributionList", {}).get("Items", []):
            domains.add(dist["DomainName"])
    problems = origin_problems(origins, domains, stack_outputs().get("WebAppUrl"))
    for p in problems:
        report.fail(p)
    if not problems:
        if origins:
            report.ok(f"allowedOrigins: {', '.join(origins)}")
        else:
            report.warn(
                "allowedOrigins is empty, so the API accepts any origin. "
                "After the first deploy run: bun run setup set-origins"
            )


def check_bedrock(report: Report) -> None:
    runtime = client("bedrock-runtime")
    for model in BEDROCK_CHAT_MODELS:
        try:
            runtime.converse(
                modelId=model,
                messages=[{"role": "user", "content": [{"text": "ping"}]}],
                inferenceConfig={"maxTokens": 1},
            )
            report.ok(f"Bedrock {model}")
        except ClientError as e:
            report.fail(f"Bedrock {model}: {e.response['Error']['Message']}")
    try:
        runtime.invoke_model(modelId=BEDROCK_EMBED_MODEL, body=json.dumps({"inputText": "ping"}))
        report.ok(f"Bedrock {BEDROCK_EMBED_MODEL}")
    except ClientError as e:
        report.fail(f"Bedrock {BEDROCK_EMBED_MODEL}: {e.response['Error']['Message']}")


def cmd_preflight(args) -> int:
    report = Report()
    account = boto3.client("sts").get_caller_identity()["Account"]
    print(f"Account {account}, region {region()}, stack {stack_name()}")

    try:
        client("cloudformation").describe_stacks(StackName="CDKToolkit")
        report.ok("CDK is bootstrapped")
    except ClientError:
        report.fail(
            f"CDK is not bootstrapped. Run: cd infra && bunx cdk bootstrap aws://{account}/{region()}"
        )

    if subprocess.run(["docker", "info"], capture_output=True).returncode == 0:
        report.ok("Docker is running")
    else:
        report.fail("Docker is not running (the deploy builds Lambda bundles in Docker)")

    if not region().startswith("us-"):
        report.fail(f"Region {region()}: the Bedrock us.* inference profiles need a US region")
    if stack_outputs():
        report.ok(f"stack {stack_name()} exists here; the deploy updates it")
    else:
        report.warn(
            f"no stack {stack_name()} in {region()}; the deploy creates a new one. "
            "Check AWS_REGION if you meant to update an existing deployment."
        )

    context = read_cdk_context()
    check_graph(context.get("neptuneGraphId"), account, report)
    check_origins(context.get("allowedOrigins") or [], report)
    if args.bedrock:
        check_bedrock(report)

    if report.failures:
        print(f"\n{report.failures} check(s) failed.")
        return 1
    print("\nReady to deploy.")
    return 0


# --- graph and origins -------------------------------------------------------


def cmd_create_graph(args) -> int:
    graphs = client("neptune-graph")
    graph = graphs.create_graph(
        graphName=args.name,
        provisionedMemory=args.memory,
        publicConnectivity=True,
        replicaCount=0,
        deletionProtection=True,
        vectorSearchConfiguration={"dimension": VECTOR_DIMENSION},
    )
    graph_id = graph["id"]
    print(f"Creating graph {graph_id} ({args.memory} m-NCU). This takes 10-20 minutes...")
    while (status := graphs.get_graph(graphIdentifier=graph_id)["status"]) != "AVAILABLE":
        if status == "FAILED":
            sys.exit(f"Graph {graph_id} failed to create")
        time.sleep(30)
    write_cdk_context(neptuneGraphId=graph_id)
    print(f"Graph {graph_id} is available and pinned in infra/cdk.json.")
    return 0


def cmd_set_origins(args) -> int:
    url = require_outputs("WebAppUrl")["WebAppUrl"]
    origins = [url, LOCAL_DEV_ORIGIN] if args.local_dev else [url]
    write_cdk_context(allowedOrigins=origins)
    print(f"allowedOrigins set to {origins} in infra/cdk.json. Deploy again to apply it.")
    return 0


def open_faq_url_table(outputs: dict[str, str]):
    dynamodb = boto3.resource("dynamodb", region_name=region())
    return dynamodb.Table(outputs["GraphRAGFaqUrlTableName"])


# --- data copy ---------------------------------------------------------------


def s3_sync(src: str, dst: str, *extra: str) -> None:
    if not shutil.which("aws"):
        sys.exit("The AWS CLI is required for data copies.")
    cmd = ["aws", "s3", "sync", src, dst, "--region", region(), "--only-show-errors", *extra]
    print(f"  {src} -> {dst}")
    subprocess.run(cmd, check=True)


def cmd_export_data(args) -> int:
    out = Path(args.out)
    outputs = require_outputs(
        "GraphRAGRawBucketName",
        "GraphRAGWorkBucketName",
        "GraphRAGFaqBucketName",
        "GraphRAGFaqUrlTableName",
    )
    print(f"Exporting from stack {stack_name()} to {out}/")
    s3_sync(f"s3://{outputs['GraphRAGRawBucketName']}", str(out / "raw"))
    for prefix in WORK_PREFIXES:
        s3_sync(f"s3://{outputs['GraphRAGWorkBucketName']}/{prefix}", str(out / "work" / prefix))
    s3_sync(f"s3://{outputs['GraphRAGFaqBucketName']}", str(out / "faq"))

    table = open_faq_url_table(outputs)
    items, kwargs = [], {}
    while True:
        page = table.scan(**kwargs)
        items.extend(page["Items"])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    (out / "faq-url-table.json").write_text(json.dumps(items, indent=1, sort_keys=True))
    print(f"  FAQ URL table: {len(items)} items")
    print("Done.")
    return 0


def cmd_import_data(args) -> int:
    src = Path(args.src)
    if not (src / "faq-url-table.json").exists():
        sys.exit(f"{src} is not an export-data folder (no faq-url-table.json)")
    outputs = require_outputs(
        "GraphRAGRawBucketName",
        "GraphRAGWorkBucketName",
        "GraphRAGFaqBucketName",
        "GraphRAGFaqUrlTableName",
    )
    print(f"Importing {src}/ into stack {stack_name()}")
    s3_sync(str(src / "raw"), f"s3://{outputs['GraphRAGRawBucketName']}")
    for prefix in WORK_PREFIXES:
        if (src / "work" / prefix).exists():
            s3_sync(
                str(src / "work" / prefix), f"s3://{outputs['GraphRAGWorkBucketName']}/{prefix}"
            )
    s3_sync(str(src / "faq"), f"s3://{outputs['GraphRAGFaqBucketName']}")

    items = json.loads((src / "faq-url-table.json").read_text())
    table = open_faq_url_table(outputs)
    with table.batch_writer() as batch:
        for item in items:
            batch.put_item(Item=item)
    print(f"  FAQ URL table: {len(items)} items")
    print("Done. Next: bun run setup sync-faqs")
    return 0


# --- FAQ knowledge base and users -------------------------------------------


def sync_faq_knowledge_base() -> None:
    """Start an ingestion job on the FAQ knowledge base and wait for it."""
    outputs = require_outputs("GraphRAGFaqKnowledgeBaseId", "GraphRAGFaqDataSourceId")
    kb, ds = outputs["GraphRAGFaqKnowledgeBaseId"], outputs["GraphRAGFaqDataSourceId"]
    agent = client("bedrock-agent")
    job = agent.start_ingestion_job(knowledgeBaseId=kb, dataSourceId=ds)["ingestionJob"]
    print(f"Indexing FAQ bucket into knowledge base {kb} (job {job['ingestionJobId']})...")
    while True:
        job = agent.get_ingestion_job(
            knowledgeBaseId=kb, dataSourceId=ds, ingestionJobId=job["ingestionJobId"]
        )["ingestionJob"]
        if job["status"] == "COMPLETE":
            stats = job.get("statistics", {})
            print(
                f"Done: {stats.get('numberOfDocumentsScanned', '?')} scanned, "
                f"{stats.get('numberOfNewDocumentsIndexed', 0)} new, "
                f"{stats.get('numberOfModifiedDocumentsIndexed', 0)} modified, "
                f"{stats.get('numberOfDocumentsDeleted', 0)} deleted, "
                f"{stats.get('numberOfDocumentsFailed', 0)} failed."
            )
            return
        if job["status"] in ("FAILED", "STOPPED"):
            sys.exit(f"Ingestion job {job['status']}: {job.get('failureReasons')}")
        time.sleep(10)


def cmd_sync_faqs(args) -> int:
    sync_faq_knowledge_base()
    return 0


def cmd_add_admin(args) -> int:
    pool = require_outputs("CognitoUserPoolId")["CognitoUserPoolId"]
    cognito = client("cognito-idp")
    users = cognito.list_users(UserPoolId=pool, Filter=f'email = "{args.email}"')["Users"]
    if not users:
        sys.exit(f"No user with email {args.email}. They must sign up (or sign in once) first.")
    username = users[0]["Username"]
    cognito.admin_add_user_to_group(UserPoolId=pool, Username=username, GroupName="Admins")
    print(f"Added {args.email} to Admins. They need to sign out and back in.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bun run setup",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("preflight", help="check the account before deploying")
    p.add_argument("--bedrock", action="store_true", help="also call each Bedrock model once")
    p.set_defaults(func=cmd_preflight)

    p = sub.add_parser("create-graph", help="create the Neptune graph and pin it in infra/cdk.json")
    p.add_argument("--name", default="wis-dor-graph")
    p.add_argument(
        "--memory", type=int, default=128, help="m-NCU (default 128, for the first load)"
    )
    p.set_defaults(func=cmd_create_graph)

    p = sub.add_parser("set-origins", help="pin the web app URL as the allowed CORS origin")
    p.add_argument("--local-dev", action="store_true", help=f"also allow {LOCAL_DEV_ORIGIN}")
    p.set_defaults(func=cmd_set_origins)

    p = sub.add_parser("export-data", help="copy stack data to a local folder")
    p.add_argument("out", help="destination folder")
    p.set_defaults(func=cmd_export_data)

    p = sub.add_parser("import-data", help="copy an export-data folder into this stack")
    p.add_argument("src", help="folder written by export-data")
    p.set_defaults(func=cmd_import_data)

    p = sub.add_parser("sync-faqs", help="index the FAQ bucket into the FAQ knowledge base")
    p.set_defaults(func=cmd_sync_faqs)

    p = sub.add_parser("add-admin", help="add a user to the Admins group")
    p.add_argument("email")
    p.set_defaults(func=cmd_add_admin)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
