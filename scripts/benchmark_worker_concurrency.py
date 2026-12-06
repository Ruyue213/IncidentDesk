"""Measure local bounded worker concurrency with scripted waits and real checkpoints.

No provider requests or business services are used. These synthetic timings are
not production capacity, provider throughput, or diagnosis-quality measurements.
"""

import argparse
import asyncio
import hashlib
import json
import os
import platform
import statistics
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

from pydantic import PrivateAttr

import incident_desk
from incident_desk.__main__ import request_for
from incident_desk.agent.budget import CallLedger
from incident_desk.agent.reliability_model import ReliabilityModel
from incident_desk.settings import Settings
from incident_desk.storage import Repository
from incident_desk.worker.runtime import Worker

ROOT = Path(__file__).resolve().parents[1]
SOURCE_FILES = (
    "src/incident_desk/worker/runtime.py",
    "src/incident_desk/storage/repository.py",
    "src/incident_desk/settings.py",
    "src/incident_desk/agent/budget.py",
    "src/incident_desk/agent/reliability_model.py",
    "src/incident_desk/agent/diagnostics.py",
    "scripts/benchmark_worker_concurrency.py",
    "uv.lock",
)


class DelayedModel(ReliabilityModel):
    _first = PrivateAttr(default=True)
    _counter = PrivateAttr()
    _delay = PrivateAttr()

    async def _agenerate(self, *args, **kwargs):
        if self._first:
            self._first = False
            self._counter["active"] += 1
            self._counter["peak"] = max(self._counter["peak"], self._counter["active"])
            try:
                await asyncio.sleep(self._delay)
            finally:
                self._counter["active"] -= 1
        return await super()._agenerate(*args, **kwargs)


def hashes():
    return {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in SOURCE_FILES}


def source_matches_checkout():
    return Path(incident_desk.__file__).resolve().parent == (ROOT / "src/incident_desk").resolve()


async def trial(directory, capacity, number, jobs, delay):
    counter = {"active": 0, "peak": 0}
    config = Settings(
        _env_file=None, api_key=None, local_dir=directory, worker_concurrency=capacity
    )
    repo = Repository(config.app_db)
    await repo.init()
    ids = []
    try:
        for index in range(jobs):
            request = request_for("dev-001")
            request["question"] = "Read the synthetic evidence and report missing information."
            run, _ = await repo.create_run(request, str(index))
            ids.append(run["id"])

        def factory(settings, run_id):
            model = DelayedModel()
            model._ledger = CallLedger(settings.app_db, settings)
            model._run_id, model._counter, model._delay = run_id, counter, delay
            return model

        start = time.perf_counter()
        await Worker(config, model_factory=factory).run(once=True)
        elapsed = time.perf_counter() - start
        outcomes = [(await repo.get_run(run_id))["status"] for run_id in ids]
        claims = (await repo.workload_counts())["claimed_count"]
        if outcomes != ["SUCCEEDED"] * jobs or claims:
            raise RuntimeError("Benchmark failed: incomplete tasks or unreleased claims")
        return {
            "capacity": capacity,
            "trial": number,
            "jobs": jobs,
            "elapsed_seconds": round(elapsed, 6),
            "completed_per_second": round(jobs / elapsed, 6),
            "max_model_wait_overlap": counter["peak"],
            "all_succeeded": True,
            "claims_left": claims,
        }
    finally:
        await repo.close()


async def measure(args):
    if not await asyncio.to_thread(source_matches_checkout):
        raise RuntimeError("Install this checkout in editable mode before benchmarking it")
    before = hashes()
    with tempfile.TemporaryDirectory(prefix="incidentdesk-concurrency-benchmark-") as temporary:
        directory = Path(temporary)
        await trial(directory / "warmup", 1, -1, 1, args.wait_seconds)
        results = []
        for number in range(args.trials):
            for capacity in args.capacities:
                results.append(
                    await trial(
                        directory / f"capacity-{capacity}-trial-{number}",
                        capacity,
                        number,
                        args.jobs,
                        args.wait_seconds,
                    )
                )
    if before != hashes():
        raise RuntimeError("Source changed during the experiment; repeat on a frozen checkout")
    summary = {
        str(capacity): {
            "median_elapsed_seconds": round(
                statistics.median(
                    row["elapsed_seconds"] for row in results if row["capacity"] == capacity
                ),
                6,
            ),
            "median_completed_per_second": round(
                statistics.median(
                    row["completed_per_second"] for row in results if row["capacity"] == capacity
                ),
                6,
            ),
            "max_model_wait_overlap": max(
                row["max_model_wait_overlap"] for row in results if row["capacity"] == capacity
            ),
        }
        for capacity in args.capacities
    }
    return {
        "schema": 1,
        "measured_at": datetime.now(UTC).isoformat(),
        "scope": "Local single-worker synthetic end-to-end graph/checkpoint comparison",
        "limitations": [
            "Not provider throughput, production capacity or diagnosis quality",
            "No business service, provider request or embedding inference used",
            "A small local sample; host load and scheduling affect timings",
        ],
        "python": platform.python_version(),
        "os": platform.system(),
        "architecture": platform.machine(),
        "source_checkout_verified": True,
        "transport": "One scripted async wait per run, then deterministic tool/report calls",
        "wait_seconds": args.wait_seconds,
        "jobs_per_trial": args.jobs,
        "trials_per_capacity": args.trials,
        "timing": "Worker initialization, graphs, checkpoint/claim persistence and cleanup "
        "included; queued-run creation/imports excluded; one warmup excluded",
        "external_model_api_calls": 0,
        "source_sha256": before,
        "runs": results,
        "summary": summary,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=6, choices=range(1, 25))
    parser.add_argument("--trials", type=int, default=3, choices=range(1, 6))
    parser.add_argument("--capacities", type=int, nargs="+", default=[1, 2], choices=range(1, 9))
    parser.add_argument("--wait-seconds", type=float, default=0.3)
    parser.add_argument(
        "--output", type=Path, help="optional new JSON file; existing files are refused"
    )
    args = parser.parse_args()
    if not 0.01 <= args.wait_seconds <= 3 or len(set(args.capacities)) != len(args.capacities):
        parser.error("wait must be 0.01–3 seconds and capacities must be unique")
    os.environ["LANGSMITH_TRACING"] = "false"
    os.environ["LANGCHAIN_TRACING_V2"] = "false"
    report = asyncio.run(measure(args))
    raw = json.dumps(report, indent=2) + "\n"
    if args.output:
        with args.output.open("x") as output:
            output.write(raw)
    print(raw, end="")


if __name__ == "__main__":
    main()
