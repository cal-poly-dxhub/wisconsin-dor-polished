# Engineering tools

Harnesses for measuring retrieval quality. None of them is needed to run or update the
chatbot, and none is shipped in the ingestion image. See `docs/testing.md` for how the
accuracy harness is run and graded.

| Script | Purpose |
| --- | --- |
| `run_graph_regression.py` | End-to-end accuracy harness over `tests/graph_regression_queries.yaml` |
| `run_recall_probe.py` | Raw vector recall@k and MRR against any graph, before and after a change |
| `build_recall_eval.py` | Build `tests/recall_eval_queries.yaml` from rated chat history |
| `attach_gold_queries.py` | Attach up-rated tester questions to the chunks they cited |
| `diversity_probe.py` | Probe how varied the retrieved documents are |
| `simulate_chunking.py` | Run the chunker on raw documents locally and report the chunks |

Results are written next to the scripts and are not committed.
