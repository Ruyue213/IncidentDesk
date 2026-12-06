"""Measure the actual knowledge search path over deterministic synthetic vectors.

The caller selects the source revision via PYTHONPATH. No local project, live
service, downloaded model weights, or provider credentials are used.
"""

import argparse
import hashlib
import inspect
import json
import math
import os
import platform
import resource
import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from incident_desk.knowledge.project_store import MAX_CHUNKS, ProjectKnowledgeStore
from incident_desk.projects import ProjectProfile


class SyntheticEmbeddings:
    fingerprint = "vector-storage-bench:384:normalized-f32:v1"

    def status(self):
        return {"state": "ready", "fingerprint": self.fingerprint}

    def encode(self, texts, *, kind):
        vectors = []
        for value in texts:
            seed = int.from_bytes(hashlib.sha256(f"{kind}:{value}".encode()).digest()[:8], "big")
            vector = np.random.default_rng(seed).standard_normal(384).astype(np.float32)
            vectors.append((vector / np.linalg.norm(vector)).tolist())
        return vectors


def percentiles(samples):
    return {
        "n": len(samples),
        "p50": round(statistics.median(samples), 3),
        "p95": round(sorted(samples)[math.ceil(0.95 * len(samples)) - 1], 3),
        "max": round(max(samples), 3),
    }


def benchmark(size, queries, workers):
    with tempfile.TemporaryDirectory(prefix="incidentdesk-vector-bench-") as temporary:
        root = Path(temporary)
        docs = root / "docs"
        docs.mkdir()
        for offset in range(0, size, 40):
            text = "".join(
                f"# Scenario {i:04d}\nQueue saturation, active workers and rejected requests.\n\n"
                for i in range(offset, min(offset + 40, size))
            )
            (docs / f"part-{offset:04d}.md").write_text(text)
        project = ProjectProfile(
            id="vector-bench", name="Synthetic", root=root, knowledge_paths=["docs"]
        )
        state = root / "state"
        store = ProjectKnowledgeStore(state, embeddings=SyntheticEmbeddings())
        index = store.ingest(project)
        if index["chunks"] != size or not index["embedding"]["indexed"]:
            raise RuntimeError("Synthetic fixture did not produce the requested vector index")

        def search(index_number):
            start = time.perf_counter()
            batch = store.search(
                project.id, index["generation"], f"queue saturation scenario {index_number:04d}"
            )
            elapsed = (time.perf_counter() - start) * 1000
            if batch["status"] != "complete":
                raise RuntimeError("Benchmark search unexpectedly failed or degraded")
            ranking = batch["retrieval"]
            dense = ranking["candidates"]["dense"]
            return (
                elapsed,
                ranking["stage_timings_ms"],
                [[row["id"] for row in dense], [row["id"] for row in batch["items"]]],
            )

        first, _, _ = search(0)
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(search, range(1, queries + 1)))
        elapsed = time.perf_counter() - started
        phases = {
            key: percentiles([stages[key] for _, stages, _ in outcomes]) for key in outcomes[0][1]
        }
        return {
            "chunks": size,
            "workers": workers,
            "synthetic_index_ms": index["latency_ms"],
            "first_search_ms": round(first, 3),
            "total_ms": percentiles([total for total, _, _ in outcomes]),
            "phases_ms": phases,
            "requests_per_second": round(queries / elapsed, 2),
            "ranking_sha256": hashlib.sha256(
                json.dumps([ids for _, _, ids in outcomes]).encode()
            ).hexdigest(),
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chunks", type=int, nargs="+", default=[200, 2000])
    parser.add_argument("--queries", type=int, default=30)
    parser.add_argument("--workers", type=int, nargs="+", default=[1, 2])
    args = parser.parse_args()
    if not (
        all(40 <= size <= MAX_CHUNKS for size in args.chunks)
        and 20 <= args.queries <= 200
        and all(1 <= workers <= 8 for workers in args.workers)
    ):
        parser.error("Choose supported chunk counts, 20–200 queries and 1–8 callers")
    source = Path(inspect.getfile(ProjectKnowledgeStore))
    results = [
        benchmark(size, args.queries, workers) for size in args.chunks for workers in args.workers
    ]
    mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (
        2**20 if sys.platform == "darwin" else 1024
    )
    print(
        json.dumps(
            {
                "schema": 1,
                "scope": "Synthetic embeddings, actual search, no Cross-Encoder or provider",
                "runtime": {
                    "platform": platform.system(),
                    "machine": platform.machine(),
                    "python": platform.python_version(),
                    "numpy": np.__version__,
                },
                "threads": {
                    key: os.getenv(key)
                    for key in ("VECLIB_MAXIMUM_THREADS", "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS")
                },
                "project_store_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "process_peak_rss_mib": round(mib, 2),
                "results": results,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
