"""Small projections of one trusted loopback workspace for use by local MCP clients."""

import asyncio
import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

import httpx
from prometheus_client.parser import text_string_to_metric_families
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .skills import select_skill

Port = Annotated[int, Field(strict=True, ge=1025, le=65535)]
MAX_HTTP_BYTES = 512 * 1024
MAX_RESULT_BYTES = 4096
MAX_SECONDS = 6
RUN_STATES = {"QUEUED", "RUNNING", "SUCCEEDED", "WAITING_APPROVAL", "FAILED", "CANCELLED"}


class Options(BaseModel):
    """Only the process owner can bind addresses, projects, and opt-in capabilities."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    port: Port
    project: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    metrics_port: Port | None = None
    metric: str | None = Field(default=None, pattern=r"^[a-zA-Z_:][a-zA-Z0-9_:]{0,99}$")
    peer_port: Port | None = None
    peer_tool: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,63}$")
    peer_field: str | None = Field(default=None, pattern=r"^[a-zA-Z_][a-zA-Z0-9_]{0,63}$")
    allow_diagnosis: str | None = None
    project_version: int | None = Field(default=None, ge=1)
    end: datetime | None = None

    @model_validator(mode="after")
    def explicit_bindings(self):
        if (self.metrics_port is None) != (self.metric is None):
            raise ValueError("Bind both the metrics port and a permitted metric")
        peer = (self.peer_port, self.peer_tool, self.peer_field)
        if any(peer) and not all(peer):
            raise ValueError("Bind the MCP peer port, tool and numeric result field together")
        if any(x is not None for x in (self.allow_diagnosis, self.project_version, self.end)):
            if not self.allow_diagnosis or not self.project_version or not self.end:
                raise ValueError("Bind the diagnosis skill, project version, and end time")
            if self.allow_diagnosis == "auto" or not self.end.tzinfo:
                raise ValueError("Choose an explicit skill and a timezone-aware end time")
            select_skill("", self.allow_diagnosis)
        return self


class NoArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class RunQuery(NoArguments):
    run_id: UUID


class SearchQuery(NoArguments):
    query: str = Field(min_length=2, max_length=200, pattern=r"^[^\r\n\x00]+$")


class BridgeError(Exception):
    """No upstream body, model output, or private endpoint detail crosses this boundary."""


async def _read(port: int, path: str, *, data=None, key=None) -> bytes:
    headers = {"Accept-Encoding": "identity"}
    if key is not None:
        headers["Idempotency-Key"] = key
    async with (
        httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            timeout=4,
            follow_redirects=False,
            trust_env=False,
        ) as client,
        client.stream("GET" if data is None else "POST", path, headers=headers, json=data) as res,
    ):
        if (
            res.status_code not in {200, 202}
            or res.headers.get("content-encoding", "identity") != "identity"
        ):
            raise BridgeError("Local request refused or unavailable")
        raw = bytearray()
        async for chunk in res.aiter_raw():
            if len(raw) + len(chunk) > MAX_HTTP_BYTES:
                raise BridgeError("Local response exceeds the size limit")
            raw.extend(chunk)
        return bytes(raw)


class Workspace:
    def __init__(self, options: Options):
        self.options = options
        self.project_path = "/api/projects/" + options.project
        self.tools = {
            "status": (NoArguments, self.status),
            "knowledge": (SearchQuery, self.knowledge),
            "run": (RunQuery, self.run),
        }
        if options.metric:
            self.tools["metric"] = (NoArguments, self.metric)
        if options.peer_port:
            self.tools["observation"] = (NoArguments, self.observation)
        if options.allow_diagnosis:
            self.tools["diagnose"] = (NoArguments, self.diagnose)

    async def call(self, name: str, arguments: dict) -> dict:
        if name not in self.tools:
            raise BridgeError("Tool not enabled")
        schema, function = self.tools[name]
        try:
            inputs = schema.model_validate(arguments)
            async with asyncio.timeout(MAX_SECONDS):
                result = await function(**inputs.model_dump())
            if len(json.dumps(result, allow_nan=False).encode()) > MAX_RESULT_BYTES:
                raise BridgeError("Projected result exceeds the size limit")
            return result
        except BridgeError:
            raise
        except Exception:
            raise BridgeError("Invalid arguments or local data unavailable") from None

    async def request(self, path, **kwargs):
        return json.loads(await _read(self.options.port, path, **kwargs))

    async def status(self):
        """Check IncidentDesk worker readiness and the bound project's local index."""
        ready = await self.request("/api/readiness")
        knowledge = await self.request(self.project_path + "/knowledge")
        return {
            "worker_ready": ready["worker"]["status"] == "ready",
            "demo": ready.get("demo") is True,
            "project_version": int(knowledge["project_version"]),
            "index_available": bool(knowledge.get("usable_generation")),
        }

    async def metric(self):
        """Summarize only the operator-selected Prometheus sample, without its labels."""
        body = await _read(self.options.metrics_port, "/metrics")
        values = [
            sample.value
            for family in text_string_to_metric_families(body.decode())
            for sample in family.samples
            if sample.name == self.options.metric
        ]
        if not values or not all(math.isfinite(v) for v in values):
            raise BridgeError("Metric absent or non-finite")
        return {"series": len(values), "min": min(values), "max": max(values)}

    async def observation(self):
        """Read a single number from an operator-bound local read-only MCP tool."""
        from .peer import read_observation

        return {"value": await read_observation(self.options)}

    async def knowledge(self, query):
        """Search the bound local index. Return ranked content fingerprints, never raw text."""
        status = await self.request(self.project_path + "/knowledge")
        generation = status.get("usable_generation")
        if not generation:
            raise BridgeError("No current index")
        result = await self.request(
            self.project_path + "/knowledge/search",
            data={
                "mode": "lexical",
                "query": query,
                "generation": generation,
                "project_version": status["project_version"],
            },
        )
        if result["status"] not in {"complete", "degraded"}:
            raise BridgeError("Search unavailable")
        hits = []
        for item in result["items"][:5]:
            source = item["provenance"]
            if (
                source["project_id"] != self.options.project
                or source["generation"] != generation
                or source["project_version"] != status["project_version"]
            ):
                raise BridgeError("Search scope changed")
            hits.append(
                {
                    "rank": len(hits) + 1,
                    "sha256": hashlib.sha256(item["content"].encode()).hexdigest(),
                    "start": int(source["line_start"]),
                    "end": int(source["line_end"]),
                }
            )
        return {"matches": hits, "degraded": result["status"] == "degraded"}

    def run_summary(self, row):
        request = row["request"]
        if (
            request["service_id"] != self.options.project
            or request["mode"] != "live"
            or row["status"] not in RUN_STATES
        ):
            raise BridgeError("Local request refused or unavailable")
        diagnosis = row.get("diagnosis") or {}
        return {
            "run_id": str(UUID(row["id"])),
            "status": row["status"],
            "report_ready": bool(diagnosis),
            "support_count": len(diagnosis.get("supporting_evidence", [])),
            "conflict_count": len(diagnosis.get("contradicting_evidence", [])),
            "needs_human": diagnosis.get("needs_human") is True if diagnosis else None,
        }

    async def run(self, run_id):
        """Read task status and evidence counts. Completion does not establish recovery."""
        row = await self.request(f"/api/runs/{run_id}")
        if UUID(row["id"]) != run_id:
            raise BridgeError("Unexpected run")
        return self.run_summary(row)

    async def diagnose(self):
        """Submit the one pre-authorized read-only investigation. Can incur model fees."""
        options = self.options
        status = await self.status()
        if status["demo"] or status["project_version"] != options.project_version:
            raise BridgeError("Project binding changed or workspace does not allow diagnosis")
        skill = select_skill("", options.allow_diagnosis)
        end = options.end.astimezone(UTC)
        body = {
            "mode": "live",
            "service_id": options.project,
            "project_version": options.project_version,
            "action_scope": "read_only",
            "strategy": "adaptive",
            "skill_id": skill.id,
            "use_memory": False,
            "question": f"请只读排查{skill.title}。{skill.goal}",
            "start": (end - timedelta(minutes=30)).isoformat(),
            "end": end.isoformat(),
        }
        # Bind the charge to the operator's authorization, independent of generated
        # prompts. If a skill changes its wording, the API must reject the changed
        # body under the same key rather than enqueue a second paid investigation.
        authorization = [
            options.project,
            options.project_version,
            options.allow_diagnosis,
            end.isoformat(),
        ]
        key = "mcp-" + hashlib.sha256(json.dumps(authorization).encode()).hexdigest()
        row = await self.request("/api/runs", data=body, key=key)
        if (
            row["request"]["action_scope"] != "read_only"
            or row["request"]["project_version"] != options.project_version
        ):
            raise BridgeError("Read-only scope was not confirmed")
        return self.run_summary(row)
