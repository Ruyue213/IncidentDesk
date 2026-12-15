"""Run a local-only MCP server or query it over stdio."""

import argparse
import asyncio
import json
from datetime import datetime

from .bridge import BridgeError, Options
from .skills import skill_catalog


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(required=True, dest="mode")
    for mode in ("serve", "call"):
        command = modes.add_parser(mode)
        command.add_argument("--port", type=int, required=True, help="IncidentDesk loopback port")
        command.add_argument("--project", required=True, help="Registered project ID")
        command.add_argument("--metrics-port", type=int, help="Optional local /metrics port")
        command.add_argument("--metric", help="One allowed Prometheus sample name")
        command.add_argument("--peer-port", type=int, help="Trusted stateless MCP port at /mcp")
        command.add_argument("--peer-tool", help="One permitted zero-argument read-only tool")
        command.add_argument("--peer-field", help="One permitted numeric result field")
        command.add_argument(
            "--allow-diagnosis",
            choices=[s["id"] for s in skill_catalog()],
            help="Allow one fixed, read-only investigation. May use paid cloud inference.",
        )
        command.add_argument("--project-version", type=int, help="Pin project for diagnosis")
        command.add_argument("--end", type=datetime.fromisoformat, help="Pin window end with zone")
        if mode == "call":
            command.add_argument(
                "tool", choices=["status", "metric", "knowledge", "run", "diagnose", "observation"]
            )
            args = command.add_mutually_exclusive_group()
            args.add_argument("--query", help="Short local knowledge search")
            args.add_argument("--run-id", help="Run UUID from this project")

    params = vars(parser.parse_args())
    mode = params.pop("mode")
    tool = params.pop("tool", None)
    arguments = {k: params.pop(k) for k in ("query", "run_id") if k in params}
    try:
        options = Options.model_validate(params)
    except ValueError:
        parser.error("Check the project, ports, metric, peer and optional diagnosis binding.")
    try:
        from .protocol import call, serve
    except ModuleNotFoundError:
        parser.error("Install the mcp extra, e.g. uv sync --frozen --extra rag --extra mcp")
    if mode == "serve":
        asyncio.run(serve(options))
        return
    try:
        result = asyncio.run(
            call(options, tool, {k: v for k, v in arguments.items() if v is not None})
        )
    except BridgeError as exc:
        parser.exit(1, str(exc) + "\n")
    except (ValueError, TimeoutError, OSError, ExceptionGroup):
        parser.exit(1, "Invalid tool parameters or peer unavailable.\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
