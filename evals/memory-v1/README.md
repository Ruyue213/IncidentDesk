# Case memory ranking benchmark v1

Run from a checkout with Python 3.12 and the locked dependencies.

```bash
uv run --frozen python scripts/evaluate_memory.py --repeats 9 --output memory-results.json
uv run --frozen pytest -q tests/test_memory_benchmark.py
```

The CLI creates a new file and refuses to overwrite one. Omit `--output` to print aggregates only. All cases, queries and human decisions are synthetic. No profile, model weights, network request, private case or database is used by the evaluator. See the [measurements and failures](../../docs/release/memory-benchmark.md) and [raw results](../../docs/release/memory-benchmark.json).

## Frozen inputs

- [cases.json](cases.json) contains 29 authored incidents, a template for 120 background cases, graded queries, independent relationship labels and timestamped votes. Each query tuple contains ID, clock hour, question and a map of relevant case IDs to grades. Grade 2 marks a direct match, 1 a useful secondary hypothesis. An empty map requires abstention. Equivalent cases share one unit of credit.
- [actions.json](actions.json) records simulated operator decisions. Merge and quarantine actions are explicit events. The ranker sees resulting states, never the pair labels or query grades. Pair classification runs separately on the underlying fields without those actions. Manually resolved conflicts count as human input even when automatic detection fails.
- [baseline.json](baseline.json) locks the data and old source hashes plus all 41 baseline predictions. The harness pins this manifest by SHA-256. A changed dataset needs a new version. The frozen lexical adapter was checked against the [published implementation](https://github.com/Ruyue213/IncidentDesk/blob/6b4e9e22a620975a2037e0837c8b1de1cb8f12a2/src/incident_desk/agent/case_memory.py) on identical active snapshots with embeddings disabled. The 41 ordered note lists matched. The test suite verifies the adapter against the frozen IDs without downloading historical code.

The clock starts on 2026-01-01 UTC. Hours below 300 are development (9 queries). Hours 300 and above are temporal acceptance (32 queries). Only earlier approvals, votes and review events are visible. Revocation, expiry and failed verification take effect at the specified hour. The benchmark replays the same history for every query and never learns from the answer key. The split tests changes over time for recurring cases. It does not guarantee disjoint services or novel incident families. Published inputs must be treated as regression data for future ranking changes.

## Comparisons

| Arm | Inputs and decision rule |
|---|---|
| A | No hints |
| B | Frozen lexical mode, latest 100 project/version records after removal and expiry, verify outcomes after truncation, Jaccard threshold 0.08, exact note deduplication |
| C | Current production ranker over all verified rows with structured fields, no reviewed relationships or feedback |
| C_reviewed | Same ranker, reviewed merges and quarantines applied, experimental adjustment disabled |
| D | C_reviewed with the experimental adjustment enabled at the fixed query time using earlier helpful and misleading votes. An irrelevant vote is neutral. |

Every searchable arm receives the same note text, composed of symptoms, cause, scope and check. C through D also receive these fields separately. No arm uses embeddings. The extra C_reviewed control separates the observed contribution of review decisions from the experimental adjustment.

## Measurement contract

Recall@3, Precision@3, MRR@3 and nDCG@3 are macro averages over answerable queries. Precision divides distinct relevant hits by three, including unused result slots. A duplicate consumes a slot and cannot earn the same credit twice. MRR uses the first relevant rank. DCG uses exponential gain and base-two log discount. The false recall denominator is queries with no applicable case. Stale rate divides IDs outside the current eligible snapshot by all returned IDs and remains undefined for an empty arm. Counts of merged and quarantined IDs use the same journal as a separate reference for all arms.

The evaluator applies scope and time eligibility in memory. The stale check detects invalid IDs at the ranking boundary. Persistent revocation, concurrent writes and authorization require integration tests. The pair task reports conflict vs all other labels, including missing suggestions. It evaluates classification given a pair, without candidate generation.

Timing includes ranking and ID extraction after one warm-up. Each per-query number is a median of repeated calls. Summary p50 and p95 use nearest ranks over those medians. The scale probe holds one old applicable case and one question fixed while increasing unrelated history to 100, 1,000 and 5,000 total records. It excludes database access, model inference, HTTP and UI. Do not infer diagnosis accuracy, recovery time or production throughput from this dataset.

The regression checks protect the frozen adapter and time boundaries. They also require no ineligible reviewed hints and guard against a drop below legacy Recall@3 or an increase in false recalls for C_reviewed. Conflicts and false recalls remain visible in the report even when the suite passes.
