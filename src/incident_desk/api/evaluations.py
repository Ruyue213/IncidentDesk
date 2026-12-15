"""Read-only evaluation APIs. No action, provider or model is invoked during playback."""

from fastapi import APIRouter, HTTPException

from incident_desk.evaluation.benchmark import benchmark
from incident_desk.evaluation.review import review
from incident_desk.storage.repository import NotFound


def create_evaluations_router(settings, repository):
    router = APIRouter(tags=["evaluations"])

    @router.get("/api/runs/{run_id}/evaluation")
    async def task_evaluation(run_id: str):
        try:
            return await review(repository, run_id)
        except NotFound:
            raise HTTPException(404, "Task not found") from None

    @router.get("/api/evaluations/benchmark")
    def offline_benchmark():
        try:
            return benchmark()
        except (OSError, ValueError):
            raise HTTPException(503, "Frozen evaluation resources missing or changed") from None

    return router
