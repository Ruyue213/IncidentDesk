"""Start, inspect, reset, or stop the isolated offline RouteLab interview workspace."""

import argparse
import fcntl
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]


def offline_environment():
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "LANG": "en_US.UTF-8",
        "PYTHONPATH": str(ROOT / "src"),
        "LANGSMITH_TRACING": "false",
        "LANGCHAIN_TRACING_V2": "false",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "TOKENIZERS_PARALLELISM": "false",
    }


def serve(port, lexical):
    # The foreground command must be as isolated as the detached launcher.
    environment = offline_environment()
    os.environ.clear()
    os.environ.update(environment)

    import uvicorn

    from incident_desk.interview import InterviewHost
    from incident_desk.runtime_paths import RESOURCE_ROOT

    if not (RESOURCE_ROOT / "frontend/dist/index.html").is_file():
        raise RuntimeError("Build the frontend before starting the interview workbench")

    def stop():
        server.should_exit = True

    demo = InterviewHost(stop, None if lexical else ROOT / ".local")
    server = uvicorn.Server(
        uvicorn.Config(
            demo.app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            timeout_graceful_shutdown=5,
        )
    )
    server.run()


def status(client):
    try:
        response = client.get("/api/demo")
    except httpx.ConnectError:
        return None
    response.raise_for_status()
    data = response.json()
    if data.get("project_id") != "route-demo" or not data.get("session_id"):
        raise RuntimeError("The port is already in use by a different application")
    return data


def start(client, port, lexical):
    # Confirm the socket is free before launching. Never displace another listener.
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))
    command = [sys.executable, str(Path(__file__).resolve()), "serve", "--port", str(port)]
    if lexical:
        command.append("--lexical")
    with tempfile.TemporaryFile() as logs:
        child = subprocess.Popen(
            command,
            cwd=ROOT,
            env=offline_environment(),
            stdin=subprocess.DEVNULL,
            stdout=logs,
            stderr=logs,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if child.poll() is not None:
                    logs.seek(0)
                    detail = logs.read().decode(errors="replace")[-1800:]
                    raise RuntimeError(f"RouteLab startup failed. {detail}")
                current = status(client)
                if current:
                    return current
                time.sleep(0.2)
            raise RuntimeError("RouteLab did not become ready in 90 seconds")
        except BaseException:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", nargs="?", default="start", choices=["start", "serve", "status", "reset", "stop"]
    )
    parser.add_argument("--port", type=int, default=8791)
    parser.add_argument(
        "--lexical", action="store_true", help="Use only the bundled runbooks and BM25"
    )
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Choose a port from 1 through 65535")
    if args.command == "serve":
        serve(args.port, args.lexical)
        return
    url = f"http://127.0.0.1:{args.port}"
    # Serialize Finder launches while the first process is still loading models.
    # The lock is released on exit, including a failed or interrupted launch.
    with (
        Path(__file__).open("rb") as lock,
        httpx.Client(base_url=url, trust_env=False, timeout=30) as client,
    ):
        if args.command == "start":
            fcntl.flock(lock, fcntl.LOCK_EX)
        current = status(client)
        if current is None:
            if args.command == "start":
                current = start(client, args.port, args.lexical)
            elif args.command == "stop":
                current = {"stopped": True}
            else:
                raise RuntimeError("The interview workspace is stopped. Start it first.")
        elif args.command in {"reset", "stop"}:
            response = client.post(
                f"/api/demo/{args.command}", json={"session_id": current["session_id"]}
            )
            response.raise_for_status()
            current = response.json()
            if args.command == "stop":
                deadline = time.monotonic() + 10
                while status(client):
                    if time.monotonic() > deadline:
                        raise RuntimeError("The demo is still stopping")
                    time.sleep(0.1)
                current = {"stopped": True}
        print(json.dumps({"url": url, **current}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, httpx.HTTPError) as error:
        sys.exit(f"IncidentDesk interview: {error}")
