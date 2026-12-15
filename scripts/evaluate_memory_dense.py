"""Paired lexical and local E5 case ranking over the frozen synthetic acceptance split."""

import argparse
import json
import os
import platform
import time
from importlib.metadata import version
from pathlib import Path

from incident_desk.agent import memory_rank
from incident_desk.knowledge.embeddings import LocalEmbeddings
from incident_desk.knowledge.vectors import pack_vector
from scripts import evaluate_memory as bench

ARMS = ("C_reviewed", "C_reviewed_E5")


def evaluate(local_dir):
    data = bench.load_data()
    hashes = bench.validate(data)
    encoder = LocalEmbeddings(local_dir)
    if encoder.status()["state"] != "ready":
        raise RuntimeError("Install the optional rag extra and pinned E5 model before running")
    aliases = {k: group[0] for group in data["equivalent"] for k in group}
    results = []
    vectors = {}
    for key, hour, question, gold in data["queries"]:
        if hour < data["split_hour"]:
            continue
        current = [r for r in bench.snapshot(data, hour).values() if not r["invalid"]]
        reviewed = bench.governed(data, hour, current)
        rows = [dict(r, helpful=0, harmful=0) for r in reviewed if r["state"] == "active"]
        missing = sorted({r["note"] for r in rows} - vectors.keys())
        # Compute each eligible note once. The production service stores float32 BLOBs.
        encoded = encoder.encode(missing, kind="passage")
        vectors.update({k: pack_vector(v) for k, v in zip(missing, encoded, strict=True)})
        dense_rows = [dict(r, vector=vectors[r["note"]]) for r in rows]
        now = bench.instant(data, hour)
        record = {"id": key, "hour": hour, "gold": gold, "candidates": len(rows)}
        valid_ids = {r["run_id"] for r in rows}
        for arm, candidates in zip(ARMS, (rows, dense_rows), strict=True):
            start = time.perf_counter_ns()
            query = encoder.encode([question], kind="query")[0] if arm == ARMS[1] else None
            hits = memory_rank.rank_cases(question, candidates, now=now, query_vector=query)
            elapsed = (time.perf_counter_ns() - start) / 1e6
            ids = [h["run_id"] for h in hits]
            if len(ids) > 3 or set(ids) - valid_ids or len(set(ids)) != len(ids):
                raise ValueError(f"Invalid result for {key}")
            if query is not None and any(h["dense"] is None for h in hits):
                raise ValueError(f"Missing E5 scores for {key}")
            record[arm] = {
                "ids": ids,
                "cosines": [round(h["dense"], 6) for h in hits] if query else None,
                "ms": round(elapsed, 5),
                "stale": len(set(ids) - {r["run_id"] for r in current}),
                "quarantined": sum(
                    r["state"] == "conflict" and r["run_id"] in ids for r in reviewed
                ),
                "merged": sum(r["state"] == "merged" and r["run_id"] in ids for r in reviewed),
                **bench.quality(ids, gold, aliases),
            }
        results.append(record)
    return {
        "schema": "memory-local-e5-v1",
        "runtime": {
            "os": platform.system(),
            "arch": platform.machine(),
            "python": platform.python_version(),
            "sentence_transformers": version("sentence-transformers"),
            "torch": version("torch"),
            "device": "cpu",
        },
        "sha256": {
            **hashes,
            "baseline.json": bench.BASELINE_SHA,
            "memory_rank.py": bench.digest(Path(memory_rank.__file__)),
            "evaluate_memory.py": bench.digest(Path(bench.__file__)),
            "evaluate_memory_dense.py": bench.digest(Path(__file__)),
        },
        "encoder": encoder.fingerprint,
        "encoded_notes": len(vectors),
        "summary": {arm: bench.summarize(results, arm) for arm in ARMS},
        "queries": results,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-dir", type=Path, default=bench.ROOT / ".local")
    parser.add_argument("--output", type=Path, help="Write a new JSON file without overwriting.")
    args = parser.parse_args()
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
    report = evaluate(args.local_dir)
    if args.output:
        with args.output.open("x", encoding="utf-8") as out:
            json.dump(report, out, ensure_ascii=False, indent=2)
            out.write("\n")
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
