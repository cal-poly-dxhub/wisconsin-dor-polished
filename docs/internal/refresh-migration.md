# Old ingestion flags and their replacements

For engineers who used the pipeline before `bun run refresh`. Configuration files are
unchanged: `document_manifest.yaml`, `ingest_config.yaml`, `retrieval.toml` and
`model_configs.toml`.

| Before | Now |
| --- | --- |
| `extract --smart`, `embed --smart` | The default: only new or changed documents are processed |
| `--force` for specific documents | `bun run refresh run --doc <id>` |
| `--force` on everything (e.g. after a chunker change) | `bun run refresh phase extract --force`, then `phase embed`, then `phase load` |
| `--reclassify`, `--aliases-only`, `--embed-input` | `bun run refresh phase extract|embed ...` |
| `--start-phase`, `--stop-after-phase` | `bun run refresh phase load ...` |
| `--source-filter`, `--max-workers` | `bun run refresh phase ... --source-filter / --max-workers`; exact ids with `--doc` |
| `--cache-prefix staging/`, `--graph-id` | `bun run refresh phase ... --cache-prefix / --graph-id` |
| `run_fargate.sh <phase>` | `bun run refresh phase <phase>` (waits and streams the log) |
| `run_full_ingest.sh` | `bun run refresh run` |
| Scaling Neptune to 128 and back by hand | Automatic in `refresh run` (and `rollback`) for full loads |
| Checking business hours | `refresh run` refuses a full load in business hours without `--now` |
| Manual `rollback-YYYYMMDD/` cache copies | Automatic `backups/<timestamp>/` before each run; `bun run refresh rollback` |
| `scrape_documents.py --dry-run` | `bun run refresh check` (downloads and compares, changes nothing) |
| `scrape_documents.py --only <id> --force` | `bun run refresh run --doc <id>` |
| `sync_faq_bucket.sh`, `seed_faq_url_table.py` | `uv run python tools/ingestion/update_faqs.py`; `bun run setup sync-faqs` |
| `ops/run_graph_regression.py` etc. | `tools/ingestion/dev/` |
| `ops/purge_dedup_losers.py` and helpers | Removed; `dedup/losers.json` is frozen and still honored |

The underlying scripts (`scrape_documents.py`, `extract.py`, `embed.py`, `load.py`) keep
their remaining flags and can still be run directly; see `docs/ingestion.md`.
