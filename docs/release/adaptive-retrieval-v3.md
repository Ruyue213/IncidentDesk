# Adaptive runbook retrieval

[Recorded per-query results](adaptive-retrieval-v3.json) · [Dataset and labels](../../evals/retrieval-v2/README.md) · [Runner](../../scripts/evaluate_adaptive_retrieval.py)

**Keep adaptive retrieval opt-in.** On this machine a warm Cross-Encoder made the interactive path much faster. Screening withheld context for six of eight unanswerable queries, but also for one answerable query. Hard negatives still appeared in 20 of 24 answerable results. These measurements cover a previously inspected synthetic corpus. They do not establish production diagnosis accuracy or an end-to-end latency guarantee.

## Results

The frozen v2 acceptance corpus contains 28 English runbooks, 84 chunks and 32 questions in English and Chinese. All 96 requests finished without fallback. Each strategy used up to 50 candidates per channel, 20 after RRF and 5 final chunks. Quality metrics below use the same 24 answerable queries, including any answerable query with zero hits. Counts in the two empty-result columns have different denominators.

| Hybrid search | Span Recall@5 | MRR@5 | nDCG@5 | Correct empty / 8 | False empty / 24 | Hard negative / 24 | Median | p95 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| RRF | 56.25% | 0.5813 | 0.4186 | 0 | 0 | 19 | 8.69 ms | 12.47 ms |
| RRF + per-request Cross-Encoder | 79.17% | 0.7986 | 0.7361 | 0 | 0 | 20 | 2,401.93 ms | 2,584.73 ms |
| Adaptive + resident Cross-Encoder | 77.08% | 0.7778 | 0.7341 | 6 | 1 | 20 | 119.97 ms | 137.23 ms |

- The initial v3 query took **2,080.74 ms**, including Cross-Encoder startup. Indexing had already loaded E5. The subsequent 32 v3 requests all reused that worker. Both CE variants scored 640 pairs. This experiment demonstrates warm reuse, with **zero avoided CE calls** in this sample. Separate deterministic tests exercise the skip decisions.
- Child peak RSS was 885.33 MiB in v3 and 876.06 MiB for per-request workers. Each value covers one process. Keeping the model resident trades idle memory for lower latency.
- With v3, retrieval p95 fell by 94.7% compared with v2 loading CE per request. The two policies also differ in lexical expansion and screening, so this is a policy comparison. RRF alone was still faster.
- `acceptance-030` was incorrectly withheld. `acceptance-024` and `acceptance-028` still returned context on unanswerable questions. Downstream diagnosis needs independent evidence checks even on accepted retrievals.
- Timing covers only the retrieval stage, in serial order rotated across strategies. The reported p95 uses the nearest rank. A single warmup query (`queue`) ran outside the timed sample. The local CPU used macOS arm64, Python 3.12.15 and pinned local E5 and multilingual Cross-Encoder weights. Model identities, package versions, source hashes and query-level scores are in the JSON.

## Configuration and safeguards

In **项目设置** (project settings), enable **自适应检索** and choose the reranker separately. The optional **检索范围** path applies even if adaptive retrieval is off. Save the project and use **建立 / 更新知识索引** to index this version. Try a question in **知识库试检索** before submitting a live task. Press Enter to search or **取消试检索** to cancel. The preview uses the saved version and makes no LLM calls.

Check **检索审计** within a task to inspect the filtering, ranking and admission decisions. Existing jobs retain their original index generation and policy. To enable v3 via the project API, include this fragment with your project configuration and replace the example path with an indexed directory.

```json
{
  "retrieval_config": {
    "candidate_n": 50,
    "rerank_top_n": 20,
    "top_k": 5,
    "reranker": "cross_encoder",
    "adaptive": true,
    "path_prefix": "runbooks/checkout",
    "min_evidence_coverage": 0.34
  }
}
```

1. The optional relative path matches a file or complete directory components within one project and generation. Filtering precedes both BM25 and dense scoring. It does not read new files, confer access rights or select historical material by incident time. Omit the prefix to search the entire frozen generation.
2. With `adaptive` enabled, BM25 can add up to 12 terms from a fixed bilingual operations glossary. E5 and the Cross-Encoder see the original query. With `reranker` set to `off`, expansion and evidence screening still run. A requested CE step skips empty pools, single candidates, queries without meaningful terms, and a front-runner covering all concepts when every competitor covers at most half.
3. For the selected chunks, coverage is the largest fraction of distinct meaningful query concepts matched in any single chunk's text. Aliases count once. A candidate path alone cannot satisfy this test. Cross-language semantic support may also pass via a pinned E5 cosine of at least 0.84 or a pinned CE logit of at least −4. These development heuristics are model-specific and are not calibrated probabilities. Queries containing underscore identifiers require those literal identifiers in the selected text. Missing identifiers or no meaningful terms override semantic scores.
4. An insufficient result returns zero items and an explicit `adaptive.abstained` flag and reason. Both the agent and v3 trial search omit rejected candidate text. Local retrieval audit retains candidate IDs, ranks, scores and decision codes. A missing index, unavailable model or failed search remains visible separately. An error never earns credit for correct abstention.
5. With adaptive CE, one child per parent process handles at most four queued and in-flight requests in total. Requests run separately, in batches of two pairs within each request. A file lock also bounds simultaneous local inference across processes. The default deadline is 60 seconds including queue wait. Cancellation, timeout, invalid output and worker death discard the affected channel. A subsequent request can create a fresh worker. An idle timer releases the child after 90 seconds. The child monitors its parent and has an independent deadline. Each request validates a payload digest before accepting scores. The worker receives an offline environment without provider keys.

## Reproduce

Install the locked RAG extra and both pinned models following the [source setup](../../README.md). The script uses a temporary index, model links and an isolated worker lock. It never downloads models or invokes an LLM provider. Use a fresh output filename to preserve earlier attempts.

```sh
PYTHONPATH=src .venv/bin/python scripts/evaluate_adaptive_retrieval.py --model-dir .local --split acceptance --output /tmp/incidentdesk-retrieval-v3-local.json
PYTHONPATH=src .venv/bin/python -m pytest -q tests/test_adaptive_retrieval.py
```

Use an independent collection before changing defaults. Measure how often support actually justifies a diagnosis, false abstentions, hard negatives, p95 under concurrent requests, and process memory with the real workload.
