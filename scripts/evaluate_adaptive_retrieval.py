"""Offline regression on the existing, non-blind synthetic v2 corpus.

The project, index, worker lock and query data are disposable. No private project
state or credentials are required. Never interpret these as diagnosis metrics.
"""

import argparse
import importlib.metadata
import json
import os
import platform
import statistics
import tempfile
from collections import Counter
from pathlib import Path

from evaluate_reranking import (
    DATASET,
    PROJECT_ID,
    ROOT,
    distribution,
    metrics,
    sha,
    validate_dataset,
    write_new,
)

from incident_desk.knowledge.embeddings import LocalEmbeddings
from incident_desk.knowledge.project_store import ProjectKnowledgeStore
from incident_desk.knowledge.reranker import LocalCrossEncoder
from incident_desk.knowledge.resident import resident
from incident_desk.knowledge.retrieval_config import RetrievalConfig
from incident_desk.projects import ProjectProfile

CONFIGS = {
    "v2_rrf": RetrievalConfig(),
    "v2_cross_encoder": RetrievalConfig(reranker="cross_encoder"),
    "v3_adaptive": RetrievalConfig(adaptive=True, reranker="cross_encoder"),
}


def summarize(records):
    total = [row for row in records if row["answerable"]]
    absent = [row for row in records if not row["answerable"]]
    return {
        "requests": len(records),
        "failed_or_degraded": sum(not row["complete"] for row in records),
        "answerable": len(total),
        "answerable_empty": sum(not row["count"] for row in total),
        "unanswerable": len(absent),
        "correct_empty": sum(row["complete"] and not row["count"] for row in absent),
        "answerable_quality": {
            key: round(statistics.mean(row[key] for row in total), 6)
            for key in ("span_recall", "mrr@5", "ndcg@5")
        },
        "answerable_hard_negative_at5": sum(row["hard_negative_at5"] for row in total),
        "reasons": dict(Counter(row["reason"] for row in records)),
        "cross_encoder_calls": sum(bool(row["pairs"]) for row in records),
        "resident_reuses": sum(row["reused"] for row in records),
        "child_peak_rss_mib": max(row["rss"] for row in records),
        "retrieval_ms": distribution([row["ms"] for row in records]),
    }


def run(model_dir, split):
    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
    validation = validate_dataset()
    queries = validation["splits"][split]
    code = [
        Path(__file__).resolve(),
        *sorted((ROOT / "src/incident_desk/knowledge").glob("*.py")),
        ROOT / "scripts/evaluate_reranking.py",
    ]
    hashes = {path.relative_to(ROOT).as_posix(): sha(path) for path in code}
    records = {name: [] for name in CONFIGS}
    with tempfile.TemporaryDirectory(prefix="incidentdesk-rag-regression-") as temp:
        home = Path(temp)
        model_ids = []
        for cls in (LocalEmbeddings, LocalCrossEncoder):
            source = cls(model_dir)
            if source.status()["state"] != "ready":
                raise ValueError("Both pinned models must already be installed")
            destination = cls(home).path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.symlink_to(source.path.resolve(), target_is_directory=True)
            model_ids.append(source.fingerprint)
        store = ProjectKnowledgeStore(home)
        profile = ProjectProfile(
            id=PROJECT_ID, name="Retrieval regression", root=DATASET, knowledge_paths=["corpus"]
        )
        generation = store.ingest(profile)["generation"]
        try:
            # Explicit warmup keeps startup out of the resident p95. v2's CE
            # still loads per request by design. Report warmup time separately.
            warmup = store.search(
                PROJECT_ID,
                generation,
                "queue",
                retrieval_config=CONFIGS["v3_adaptive"],
            )["retrieval"]
            if warmup["reranker"]["status"] != "complete":
                raise RuntimeError("Offline resident worker warmup failed")
            names = list(CONFIGS)
            for i, query in enumerate(queries):
                # Rotate ordering rather than systematically running v3 last.
                offset = i % len(names)
                for name in names[offset:] + names[:offset]:
                    batch = store.search(
                        PROJECT_ID, generation, query["query"], retrieval_config=CONFIGS[name]
                    )
                    retrieval = batch["retrieval"]
                    model = retrieval["reranker"]
                    complete = batch["status"] == "complete"
                    records[name].append(
                        {
                            "id": query["id"],
                            "answerable": query["answerable"],
                            "complete": complete,
                            "error": (batch["error"] or {}).get("code"),
                            "count": len(batch["items"]),
                            "reason": retrieval.get("adaptive", {}).get("reason", "disabled"),
                            "pairs": model["pair_count"],
                            "rss": model.get("peak_rss_mib", 0),
                            "reused": model.get("resident_reused", False),
                            "ms": retrieval["latency_ms"],
                            **metrics(query, batch["items"], valid=complete),
                        }
                    )
        finally:
            resident.close()
    if any(sha(ROOT / path) != value for path, value in hashes.items()):
        raise ValueError("Retrieval source changed during run")
    return {
        "scope": "Historical synthetic corpus regression only. No production or blinded claims.",
        "dataset_sha256": validation["sha256"],
        "split": split,
        "source_sha256": hashes,
        "platform": [platform.system(), platform.machine(), platform.python_version()],
        "versions": {
            name: importlib.metadata.version(name)
            for name in ("torch", "transformers", "sentence-transformers", "tokenizers", "numpy")
        },
        "model_fingerprints": model_ids,
        "configs": {name: cfg.model_dump() for name, cfg in CONFIGS.items()},
        "v3_initial_query_ms": warmup["latency_ms"],
        "summary": {name: summarize(rows) for name, rows in records.items()},
        "records": records,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--split", choices=("development", "acceptance"), default="acceptance")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Output already exists. Use a new file to preserve previous results.")
    report = run(args.model_dir, args.split)
    write_new(args.output, report)
    print(json.dumps(report["summary"], indent=2))
    if any(item["failed_or_degraded"] for item in report["summary"].values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
