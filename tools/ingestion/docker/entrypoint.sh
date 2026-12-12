#!/bin/bash
set -euo pipefail

PHASE="${PHASE:-}"
CONFIG="/app/tools/ingestion/config/ingest_config.yaml"

# Optional env → flag mappings (set by tools/ingestion/refresh.py):
#   CACHE_PREFIX   → --cache-prefix <p>   (staging runs: "staging/")
#   GRAPH_ID       → --graph-id           (blue/green override only, set by
#                                          refresh phase --graph-id; when unset,
#                                          load.py falls back to NEPTUNE_GRAPH_ID
#                                          from the task definition = the pinned
#                                          production graph)
#   ALIASES        → --aliases            (extract: generate chunk aliases)
#   ALIASES_ONLY   → --aliases-only       (extract: backfill aliases, no re-extraction)
#   EMBED_INPUT    → --embed-input plain|enriched
#   DOC_IDS        → --doc-ids a,b,c     (exact doc ids; SOURCE_FILTER matches prefixes)
#   ALLOW_MASS_DELETE → --allow-mass-delete (lift the retired-document safety limit)
CACHE_PREFIX="${CACHE_PREFIX:-}"
GRAPH_ID="${GRAPH_ID:-}"

run_extract() {
  python -m tools.ingestion.extract \
    --raw-bucket "${RAW_BUCKET}" \
    --work-bucket "${WORK_BUCKET}" \
    --config "$CONFIG" \
    --max-workers "${MAX_WORKERS:-3}" \
    ${CACHE_PREFIX:+--cache-prefix "$CACHE_PREFIX"} \
    ${SOURCE_FILTER:+--source-filter "$SOURCE_FILTER"} \
    ${DOC_IDS:+--doc-ids "$DOC_IDS"} \
    ${FORCE:+--force} \
    ${ALLOW_MASS_DELETE:+--allow-mass-delete} \
    ${RECLASSIFY:+--reclassify} \
    ${ALIASES:+--aliases} \
    ${ALIASES_ONLY:+--aliases-only}
}

run_embed() {
  python -m tools.ingestion.embed \
    --work-bucket "${WORK_BUCKET}" \
    --config "$CONFIG" \
    --max-workers "${MAX_WORKERS:-5}" \
    ${CACHE_PREFIX:+--cache-prefix "$CACHE_PREFIX"} \
    ${EMBED_INPUT:+--embed-input "$EMBED_INPUT"} \
    ${SOURCE_FILTER:+--source-filter "$SOURCE_FILTER"} \
    ${DOC_IDS:+--doc-ids "$DOC_IDS"} \
    ${FORCE:+--force} \
    ${ALLOW_MASS_DELETE:+--allow-mass-delete}
}

run_load() {
  python -m tools.ingestion.load \
    --work-bucket "${WORK_BUCKET}" \
    ${GRAPH_ID:+--graph-id "$GRAPH_ID"} \
    --config "$CONFIG" \
    ${CACHE_PREFIX:+--cache-prefix "$CACHE_PREFIX"} \
    ${SOURCE_FILTER:+--source-filter "$SOURCE_FILTER"} \
    ${DOC_IDS:+--doc-ids "$DOC_IDS"} \
    ${ALLOW_MASS_DELETE:+--allow-mass-delete} \
    "$@"
}

case "$PHASE" in
  extract)
    run_extract
    ;;
  embed)
    run_embed
    ;;
  load)
    run_load \
      ${START_PHASE:+--start-phase "$START_PHASE"} \
      ${STOP_AFTER_PHASE:+--stop-after-phase "$STOP_AFTER_PHASE"}
    ;;
  full)
    echo "=== Running full pipeline: extract → embed → load ==="
    [[ -n "$CACHE_PREFIX" ]] && echo "    cache prefix: $CACHE_PREFIX  graph: ${GRAPH_ID:-$NEPTUNE_GRAPH_ID}"
    # Exit 3 means some documents failed and the rest were processed: keep going
    # so the rest are loaded, and report 3 at the end.
    status=0
    echo "--- Phase: extract ---"
    run_extract || { rc=$?; [[ $rc == 3 ]] || exit $rc; status=3; }
    echo "--- Phase: embed ---"
    run_embed || { rc=$?; [[ $rc == 3 ]] || exit $rc; status=3; }
    echo "--- Phase: load ---"
    run_load
    echo "=== Full pipeline complete ==="
    exit $status
    ;;
  *)
    echo "ERROR: PHASE must be one of: extract, embed, load, full"
    echo "Got: '$PHASE'"
    exit 1
    ;;
esac
