"""Update the knowledge base: scrape the sources, process what changed, load the graph.

Run with `bun run refresh <command>` (or `uv run python -m tools.ingestion.refresh`).
Credentials come from AWS_PROFILE / the default chain, the region from AWS_REGION
(default us-east-1), and the stack from STACK_NAME (default WisconsinBotGraphRAG).

Commands:
    check                 Show what changed at the sources. Changes nothing.
    run                   Scrape, then extract, embed and load whatever changed.
    run --doc <doc-id>    Refresh only these documents (repeatable), even if unchanged.
    verify                Check that the graph matches the manifest.
    rollback [<backup>]   List backups, or restore one and reload the graph.
    phase <name>          Run one pipeline phase on Fargate with advanced options.

See docs/update-knowledge-base.md.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from tools.ingestion import extract, scrape_documents
from tools.ingestion.lib import corpus
from tools.stack_setup import REPO_ROOT, client, region, require_outputs

CENTRAL = ZoneInfo("America/Chicago")
BUSINESS_HOURS = range(7, 18)  # 7:00-17:59 Central, Monday to Friday

# Up to this many changed documents are refreshed one by one at the graph's
# normal size. More than that is a full load, which needs the graph at
# FULL_LOAD_MEMORY and runs outside business hours.
TARGETED_MAX_DOCS = 50
FULL_LOAD_MEMORY = 128

CACHE_PREFIXES = ("classified", "extracted", "aliases", "embedded", "dedup")
BACKUP_ROOT = "backups/"
BACKUPS_KEPT = 3

OUTPUT_KEYS = (
    "GraphRAGRawBucketName",
    "GraphRAGWorkBucketName",
    "GraphRAGNeptuneGraphId",
    "IngestionClusterArn",
    "IngestionTaskDefinitionArn",
    "IngestionSubnetIds",
    "IngestionSecurityGroupId",
    "IngestionRepositoryUri",
)


class Stack:
    def __init__(self) -> None:
        out = require_outputs(*OUTPUT_KEYS)
        self.raw_bucket = out["GraphRAGRawBucketName"]
        self.work_bucket = out["GraphRAGWorkBucketName"]
        self.graph_id = out["GraphRAGNeptuneGraphId"]
        self.cluster = out["IngestionClusterArn"]
        self.task_definition = out["IngestionTaskDefinitionArn"]
        self.subnets = [s for s in out["IngestionSubnetIds"].split(",") if s]
        self.security_group = out["IngestionSecurityGroupId"]
        self.repository_uri = out["IngestionRepositoryUri"]


def say(msg: str = "") -> None:
    print(msg, flush=True)


def fail(msg: str) -> None:
    sys.exit(f"\nERROR: {msg}")


# --- guards ------------------------------------------------------------------


def in_business_hours(now: datetime | None = None) -> bool:
    now = (now or datetime.now(UTC)).astimezone(CENTRAL)
    return now.weekday() < 5 and now.hour in BUSINESS_HOURS


def require_after_hours(what: str, override: bool) -> None:
    if in_business_hours() and not override:
        fail(
            f"{what} rewrites much of the graph, and answers can be incomplete while it runs. "
            "Run it outside business hours (before 7 AM or after 6 PM Central, or on a "
            "weekend), or pass --now to run it anyway."
        )


def image_commit(stack: Stack) -> str | None:
    """The git commit the pushed `latest` image was built from, from its git-<sha> tag."""
    repo = stack.repository_uri.split("/", 1)[1]
    try:
        images = client("ecr").describe_images(
            repositoryName=repo, imageIds=[{"imageTag": "latest"}]
        )["imageDetails"]
    except client("ecr").exceptions.ImageNotFoundException:
        return None
    for tag in images[0].get("imageTags", []) if images else []:
        if tag.startswith("git-"):
            return tag.removeprefix("git-")
    return None


def require_current_image(stack: Stack) -> None:
    """Fail if the pushed image was built from different ingestion code than this checkout."""
    commit = image_commit(stack)
    rebuild = "Run tools/ingestion/docker/build_and_push.sh first."
    if commit is None:
        fail(f"The ingestion image has no git-<commit> tag. {rebuild}")
    known = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{commit}^{{commit}}"],
        capture_output=True,
    )
    if known.returncode != 0:
        fail(
            f"The ingestion image was built from commit {commit[:12]}, which this checkout "
            f"does not have. Pull the latest code, then rebuild. {rebuild}"
        )
    diff = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "diff", "--quiet", commit, "--", "tools/ingestion"],
    )
    if diff.returncode != 0:
        fail(f"tools/ingestion has changed since the image was built ({commit[:12]}). {rebuild}")


# --- graph size --------------------------------------------------------------


def graph_state(graph_id: str) -> dict:
    return client("neptune-graph").get_graph(graphIdentifier=graph_id)


def wait_for_graph(graph_id: str) -> dict:
    while (graph := graph_state(graph_id))["status"] != "AVAILABLE":
        say(f"  graph is {graph['status']}...")
        time.sleep(30)
    return graph


def resize_graph(graph_id: str, memory: int) -> None:
    say(f"Resizing graph {graph_id} to {memory} m-NCU (10-20 minutes)...")
    client("neptune-graph").update_graph(graphIdentifier=graph_id, provisionedMemory=memory)
    time.sleep(30)
    wait_for_graph(graph_id)
    say(f"Graph is at {memory} m-NCU.")


# --- Fargate -----------------------------------------------------------------


def run_task(stack: Stack, phase: str, env: dict[str, str]) -> bool:
    """Run one pipeline phase on Fargate and stream its log.

    Returns False when some documents failed and the rest were processed (the
    task's log names them); any other failure stops the refresh.
    """
    overrides = [{"name": "PHASE", "value": phase}] + [
        {"name": k, "value": v} for k, v in env.items() if v
    ]
    detail = " ".join(f"{k}={v}" for k, v in env.items() if v)
    say(f"\n=== {phase} {detail}".rstrip())
    ecs = client("ecs")
    task = ecs.run_task(
        cluster=stack.cluster,
        taskDefinition=stack.task_definition,
        launchType="FARGATE",
        networkConfiguration={
            "awsvpcConfiguration": {
                "subnets": stack.subnets,
                "securityGroups": [stack.security_group],
                "assignPublicIp": "ENABLED",
            }
        },
        overrides={"containerOverrides": [{"name": "ingestion", "environment": overrides}]},
    )["tasks"][0]
    task_id = task["taskArn"].rsplit("/", 1)[1]
    stream = f"ingestion/ingestion/{task_id}"
    say(f"Task {task_id}. Log stream {stream} in /ecs/wis-dor-ingestion.")

    logs = client("logs")
    token = None
    while True:
        desc = ecs.describe_tasks(cluster=stack.cluster, tasks=[task["taskArn"]])["tasks"][0]
        try:
            kwargs = {"logGroupName": "/ecs/wis-dor-ingestion", "logStreamName": stream}
            if token:
                kwargs["nextToken"] = token
            else:
                kwargs["startFromHead"] = True
            page = logs.get_log_events(**kwargs)
            for event in page["events"]:
                say(f"  {event['message']}")
            token = page["nextForwardToken"]
        except logs.exceptions.ResourceNotFoundException:
            pass  # the stream appears once the container starts
        if desc["lastStatus"] == "STOPPED":
            code = desc["containers"][0].get("exitCode")
            if code == corpus.EXIT_SOME_FAILED:
                say(f"=== {phase} finished; some documents failed (see FAILED above)")
                return False
            if code != 0:
                reason = desc["containers"][0].get("reason") or desc.get("stoppedReason", "")
                fail(f"{phase} failed (exit code {code}). {reason}".strip())
            say(f"=== {phase} finished")
            return True
        time.sleep(15)


# --- backups -----------------------------------------------------------------


def s3_sync(src: str, dst: str, *extra: str) -> None:
    cmd = ["aws", "s3", "sync", src, dst, "--region", region(), "--only-show-errors", *extra]
    subprocess.run(cmd, check=True)


def list_backups(work_bucket: str) -> list[str]:
    pages = (
        client("s3")
        .get_paginator("list_objects_v2")
        .paginate(Bucket=work_bucket, Prefix=BACKUP_ROOT, Delimiter="/")
    )
    names = [
        p["Prefix"].removeprefix(BACKUP_ROOT).rstrip("/")
        for page in pages
        for p in page.get("CommonPrefixes", [])
    ]
    return sorted(names)


def take_backup(work_bucket: str) -> str:
    name = datetime.now(CENTRAL).strftime("%Y-%m-%d-%H%M")
    say(f"\nBacking up the caches to s3://{work_bucket}/{BACKUP_ROOT}{name}/ ...")
    for prefix in CACHE_PREFIXES:
        s3_sync(
            f"s3://{work_bucket}/{prefix}/", f"s3://{work_bucket}/{BACKUP_ROOT}{name}/{prefix}/"
        )
    for old in list_backups(work_bucket)[:-BACKUPS_KEPT]:
        say(f"  removing old backup {old}")
        subprocess.run(
            [
                "aws",
                "s3",
                "rm",
                f"s3://{work_bucket}/{BACKUP_ROOT}{old}/",
                "--recursive",
                "--region",
                region(),
                "--only-show-errors",
            ],
            check=True,
        )
    return name


# --- what changed ------------------------------------------------------------


def pending_changes(stack: Stack) -> tuple[list[str], list[str]]:
    """(changed, retired) doc ids: raw files newer than their extraction, and
    extractions whose raw file is gone."""
    s3 = client("s3")
    docs = extract.list_documents(stack.raw_bucket, "raw/")
    extracted = extract.list_extracted_times(stack.work_bucket)
    losers = corpus.load_dedup_losers(s3, stack.work_bucket)
    changed = [d["doc_id"] for d in extract.select_changed(docs, extracted)]
    changed = sorted(set(changed) - losers)
    retired = sorted(set(extracted) - {d["doc_id"] for d in docs})
    return changed, retired


def print_scrape(outcome: dict) -> None:
    counts = scrape_documents.summarize(outcome)
    say("\nSources: " + ", ".join(f"{v} {k}" for k, v in counts.items()))
    for r in outcome["results"]:
        if r["status"] in ("new", "changed"):
            say(f"  {r['status']:8} {r['doc_id']}")
    for doc_id in outcome["retired"]:
        say(f"  retired  {doc_id}")
    for r in outcome["results"]:
        if r["status"] == "failed":
            say(f"  FAILED   {r['doc_id']}\n           {r['url']}\n           {r['error']}")


# --- commands ----------------------------------------------------------------


def cmd_check(args) -> int:
    stack = Stack()
    say(
        f"Checking {len(scrape_documents.manifest_entries(scrape_documents.load_manifest()))} "
        "sources against the raw bucket. Nothing is changed."
    )
    outcome = scrape_documents.scrape(stack.raw_bucket, check=True, prune=True)
    print_scrape(outcome)
    changed, retired = pending_changes(stack)
    if changed or retired:
        say(
            f"\nAlready in the raw bucket but not yet processed: {len(changed)} changed, "
            f"{len(retired)} removed."
        )
    try:
        require_current_image(stack)
        say("\nThe ingestion image matches this checkout.")
    except SystemExit as e:
        say(str(e))
    return 1 if any(r["status"] == "failed" for r in outcome["results"]) else 0


def load_env(ids: list[str] | None) -> dict[str, str]:
    return {"SOURCE_FILTER": ",".join(ids) if ids else ""}


def cmd_run(args) -> int:
    stack = Stack()
    require_current_image(stack)
    graph = wait_for_graph(stack.graph_id)
    mass = "true" if args.allow_mass_delete else ""

    if args.doc:
        manifest_ids = {
            e["doc_id"] for e in scrape_documents.manifest_entries(scrape_documents.load_manifest())
        }
        unknown = [d for d in args.doc if d not in manifest_ids and not d.startswith("case-law-")]
        if unknown:
            fail(f"Not in the manifest: {', '.join(unknown)}")
        # Court decisions are not in the manifest; they are reprocessed from the raw bucket.
        scraped = [d for d in args.doc if d in manifest_ids]
        outcome = (
            scrape_documents.scrape(stack.raw_bucket, only=scraped, force=True)
            if scraped
            else {"results": [], "retired": []}
        )
    else:
        outcome = scrape_documents.scrape(
            stack.raw_bucket, prune=True, allow_mass_delete=args.allow_mass_delete
        )
    print_scrape(outcome)
    failed = [r for r in outcome["results"] if r["status"] == "failed"]
    if failed and args.doc:
        fail("The documents could not be downloaded; nothing was changed.")

    changed, retired = pending_changes(stack)
    if args.doc:
        changed = sorted(set(changed) | set(args.doc))
    if not changed and not retired:
        say("\nNothing to process. The knowledge base is up to date.")
        return 1 if failed else 0

    full = len(changed) > TARGETED_MAX_DOCS
    say(
        f"\nTo process: {len(changed)} changed, {len(retired)} removed "
        f"({'full load' if full else 'targeted load'})."
    )
    if full:
        require_after_hours("A full load", args.now)

    backup = take_backup(stack.work_bucket)
    say(f"Backup: {backup}  (undo with: bun run refresh rollback {backup})")

    force = "true" if args.doc else ""
    ok = True
    if full:
        ok &= run_task(stack, "extract", {"ALLOW_MASS_DELETE": mass})
        ok &= run_task(stack, "embed", {"ALLOW_MASS_DELETE": mass})
        original = graph["provisionedMemory"]
        if original < FULL_LOAD_MEMORY:
            resize_graph(stack.graph_id, FULL_LOAD_MEMORY)
        try:
            run_task(stack, "load", {"ALLOW_MASS_DELETE": mass})
        finally:
            if original < FULL_LOAD_MEMORY:
                resize_graph(stack.graph_id, original)
    elif changed:
        selected = {**load_env(changed), "ALLOW_MASS_DELETE": mass}
        ok &= run_task(stack, "extract", {**selected, "FORCE": force})
        ok &= run_task(stack, "embed", {**selected, "FORCE": force})
        run_task(stack, "load", selected)
    else:
        # Only removals: extract and embed drop the caches, Phase 9 the graph nodes.
        run_task(stack, "extract", {"ALLOW_MASS_DELETE": mass})
        run_task(stack, "embed", {"ALLOW_MASS_DELETE": mass})
        run_task(stack, "load", {"START_PHASE": "9", "ALLOW_MASS_DELETE": mass})

    say("")
    problems = verify(stack)
    if failed:
        say(
            f"\n{len(failed)} source(s) could not be downloaded and kept their previous copy. "
            "See the list above."
        )
    if not ok:
        say(
            "\nSome documents could not be processed and kept their previous version. "
            "Search the log above for FAILED."
        )
    return 1 if failed or problems or not ok else 0


def graph_query(graph_id: str, query: str) -> list[dict]:
    out = client("neptune-graph").execute_query(
        graphIdentifier=graph_id, language="OPEN_CYPHER", queryString=query
    )
    return json.loads(out["payload"].read())["results"]


def verify(stack: Stack) -> int:
    """Print the graph's health and return the number of problems found."""
    say("Verifying the graph...")
    problems = 0
    graph = graph_state(stack.graph_id)
    say(f"  graph {stack.graph_id}: {graph['status']}, {graph['provisionedMemory']} m-NCU")
    loaded = {
        r["id"]: r["chunks"]
        for r in graph_query(
            stack.graph_id,
            "MATCH (d) WHERE d.source_key IS NOT NULL AND coalesce(d.stub, false) = false "
            "OPTIONAL MATCH (c:Chunk)-[:EXTRACTED_FROM]->(d) "
            "RETURN d.id AS id, count(c) AS chunks",
        )
    }
    say(f"  {len(loaded)} documents, {sum(loaded.values())} chunks")

    manifest_ids = {
        e["doc_id"] for e in scrape_documents.manifest_entries(scrape_documents.load_manifest())
    }
    missing = sorted(manifest_ids - set(loaded))
    empty = sorted(i for i in manifest_ids & set(loaded) if loaded[i] == 0)
    extracted = set(extract.list_extracted_times(stack.work_bucket))
    stale = sorted(set(loaded) - extracted)
    orphans = graph_query(
        stack.graph_id,
        "MATCH (c:Chunk) WHERE NOT (c)-[:EXTRACTED_FROM]->() RETURN count(c) AS n",
    )[0]["n"]

    for label, ids in (
        ("manifest documents missing from the graph", missing),
        ("manifest documents with no chunks", empty),
        ("graph documents that are no longer in the corpus", stale),
    ):
        if ids:
            problems += 1
            say(
                f"  PROBLEM: {len(ids)} {label}: {', '.join(ids[:20])}"
                f"{' ...' if len(ids) > 20 else ''}"
            )
    if orphans:
        problems += 1
        say(f"  PROBLEM: {orphans} chunks with no document")
    say("  OK" if not problems else f"  {problems} problem(s) found")
    return problems


def cmd_verify(args) -> int:
    return 1 if verify(Stack()) else 0


def cmd_rollback(args) -> int:
    stack = Stack()
    backups = list_backups(stack.work_bucket)
    if not args.backup:
        if not backups:
            say("No backups yet. `bun run refresh run` takes one before it changes anything.")
        for name in backups:
            say(name)
        return 0
    if args.backup not in backups:
        fail(f"No backup named {args.backup}. Backups: {', '.join(backups) or 'none'}")
    require_after_hours("A rollback", args.now)
    require_current_image(stack)
    graph = wait_for_graph(stack.graph_id)

    say(f"Restoring the caches from backup {args.backup}...")
    for prefix in CACHE_PREFIXES:
        s3_sync(
            f"s3://{stack.work_bucket}/{BACKUP_ROOT}{args.backup}/{prefix}/",
            f"s3://{stack.work_bucket}/{prefix}/",
            "--delete",
        )
    original = graph["provisionedMemory"]
    if original < FULL_LOAD_MEMORY:
        resize_graph(stack.graph_id, FULL_LOAD_MEMORY)
    try:
        run_task(stack, "load", {"ALLOW_MASS_DELETE": "true" if args.allow_mass_delete else ""})
    finally:
        if original < FULL_LOAD_MEMORY:
            resize_graph(stack.graph_id, original)
    say(
        "\nThe raw bucket was not rolled back, so the next `bun run refresh run` processes "
        "the newer source files again. Fix the cause first."
    )
    return 1 if verify(stack) else 0


def cmd_phase(args) -> int:
    stack = Stack()
    if not args.skip_image_check:
        require_current_image(stack)
    if args.name == "load" and not args.doc and not args.start_phase:
        require_after_hours("A full load", args.now)
    env = {
        **load_env(args.doc),
        "FORCE": "true" if args.force else "",
        "RECLASSIFY": "true" if args.reclassify else "",
        "START_PHASE": str(args.start_phase or ""),
        "STOP_AFTER_PHASE": str(args.stop_after_phase or ""),
        "CACHE_PREFIX": args.cache_prefix or "",
        "GRAPH_ID": args.graph_id or "",
        "MAX_WORKERS": str(args.max_workers or ""),
        "ALIASES_ONLY": "true" if args.aliases_only else "",
        "EMBED_INPUT": args.embed_input or "",
        "ALLOW_MASS_DELETE": "true" if args.allow_mass_delete else "",
    }
    if args.source_filter:
        env["SOURCE_FILTER"] = args.source_filter
    run_task(stack, args.name, env)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bun run refresh",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("check", help="show what changed at the sources; changes nothing")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("run", help="scrape and process whatever changed")
    p.add_argument("--doc", action="append", help="refresh only this doc id (repeatable)")
    p.add_argument("--now", action="store_true", help="allow a full load during business hours")
    p.add_argument(
        "--allow-mass-delete",
        action="store_true",
        help="allow removing more retired documents than the safety limit",
    )
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("verify", help="check that the graph matches the manifest")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("rollback", help="list backups, or restore one and reload the graph")
    p.add_argument("backup", nargs="?")
    p.add_argument("--now", action="store_true", help="allow during business hours")
    p.add_argument("--allow-mass-delete", action="store_true")
    p.set_defaults(func=cmd_rollback)

    p = sub.add_parser("phase", help="advanced: run one phase on Fargate")
    p.add_argument("name", choices=("extract", "embed", "load"))
    p.add_argument("--doc", action="append", help="only this doc id (repeatable)")
    p.add_argument("--source-filter", help="only doc ids starting with this prefix")
    p.add_argument("--force", action="store_true", help="extract/embed: redo even if unchanged")
    p.add_argument("--reclassify", action="store_true", help="extract: redo LLM classification")
    p.add_argument("--aliases-only", action="store_true", help="extract: only backfill aliases")
    p.add_argument("--embed-input", choices=("plain", "enriched"), help="embed: Titan input")
    p.add_argument("--start-phase", type=int, help="load: first sub-phase (1-10)")
    p.add_argument("--stop-after-phase", type=int, help="load: last sub-phase (1-10)")
    p.add_argument("--cache-prefix", help="namespace the work-bucket caches, e.g. staging/")
    p.add_argument("--graph-id", help="load a graph other than the pinned one")
    p.add_argument("--max-workers", type=int)
    p.add_argument("--allow-mass-delete", action="store_true")
    p.add_argument("--now", action="store_true", help="allow a full load during business hours")
    p.add_argument("--skip-image-check", action="store_true")
    p.set_defaults(func=cmd_phase)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
