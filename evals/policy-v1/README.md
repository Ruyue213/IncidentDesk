# Evaluation center · policy-v1

Open **评测中心** on a local task. The upper panel reviews persisted observations. The lower panel runs a separate synthetic policy comparison in memory. Playback never resends an approval, runs a tool, probes a service, replays a prompt or contacts a model. The downloaded report contains only the public synthetic comparison.

## Reproduce the contract check

From the checkout with the Python environment installed, run these commands. Output files must be new.

```sh
PYTHONPATH=src .venv/bin/python scripts/evaluate_policies.py --output /tmp/policy-a.json
PYTHONPATH=src .venv/bin/python scripts/evaluate_policies.py --baseline /tmp/policy-a.json --output /tmp/policy-b.json
PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_evaluation_center.py
```

The CLI and `GET /api/evaluations/benchmark` use the same grader. The CLI exits 0 on pass, 1 on a policy regression, and 2 on invalid inputs or an unavailable output path. A baseline must cover the same case IDs, schema, scope and dataset hash. Its diff lists new failures and fixes by case ID. The mandatory gate always checks the frozen contract even if an earlier version also failed.

[Cases](cases.json) are public synthetic examples written for this codebase. The loader checks SHA-256 `63188d0ec5653dedb63b6ae390108fd9f487651614ebc4228e9a451d6123da2c` before scoring. For a revised suite use a new version and digest. Report fields include the dataset hash, the SHA-256 of the routing and claim-check module, the first decision, all attempts, and the gate. Keep the checkout revision and dependency lock with reports when comparing releases.

### Observed behavior

Each case goes directly to the production decision function with only its input signals. The labels stay in the grader. The two constant controls choose fast collection and further investigation respectively. The adaptive contract specifies quick decisions on scoped normal observations or a stopped target, deeper investigation of ambiguous observations or requested changes, and an insufficient-evidence outcome after available checks are exhausted.

| Policy | Decisions matching the adaptive contract | Premature fast decisions | Suggested follow-up items |
| --- | ---: | ---: | ---: |
| Fixed collection | 4/18 | 14 | 0 |
| Full agent | 9/18 | 0 | 40 |
| Adaptive | 18/18 | 0 | 20 |

The claim checker matched 12/12 binary flags on six paired examples covering times, units, values, instance identity, percentages and multiple references. Across three evaluations each, all 66 comparisons produced consistent outputs (18 signals × 3 strategies plus 12 claim cases). The gate requires every adaptive routing and claim case to match consistently, and both controls to preserve their defined behavior. Errors remain in the denominator. Repetitions do not increase the number of independent examples.

These results measure deterministic behavior on developer-authored contracts. Suggested follow-ups count entries in the planner's checklist. They do not measure executed tool calls, model savings, diagnosis accuracy, or recovery rates. A matched token cannot establish causal support. Use separate real-service and provider evaluations for those questions.

### Optional second review

```sh
PYTHONPATH=src .venv/bin/python scripts/evaluate_policies.py --review-sheet --output /tmp/unlabelled.json
PYTHONPATH=src .venv/bin/python scripts/evaluate_policies.py --review /tmp/labelled.json --output /tmp/review-report.json
```

Give the first file to a reviewer before disclosing model outputs or developer labels. Save a copy with only the values under `labels` filled in. Each S case needs `fast`, `investigate`, or `insufficient`. Each Q case needs a JSON boolean where true indicates that a factual token lacks support in the supplied quotes. The second command checks the full case set, reports disagreement IDs and scores the three policies against that reviewer. External labels do not override the release gate. The tool cannot verify the reviewer's credentials or independence. No independent review is claimed here.

## Local task review

`GET /api/runs/{run_id}/evaluation` projects the first 400 persisted events onto an allowlist of categories, relative times, tool names, durations, statuses and counts. Longer histories carry a truncation warning. The timeline uses even playback steps and displays measured wall time relative to submission. Tool identifiers, prompts, file paths, raw evidence, exception text and operator comments are excluded. Manual refresh retrieves the latest data. The reviewer counts only explicit operator business checks for the recovery indicator. A prior manual recovery label and a later failed check produce an explicit conflict.

The history view groups the newest 100 terminal tasks for the same service, registration version and task mode by execution source (including scripted), routing strategy, model profile revision, retrieval mode and a configuration fingerprint of knowledge generation, retrieval settings, skill, memory and action permissions. Active p50/p95 use nearest rank. Cost per completed workflow includes failed or cancelled tasks in the numerator, divided by the number of succeeded workflows. It is withheld without a ledger, a positive denominator, or fully reconciled usage. Confirmation counts use annotated tasks only. Recovery counts use attempted interventions in the operator labels. These groups are observational and can include correlated follow-ups and different incidents. An operator annotation is not independent ground truth.
