"""One bounded offline Cross-Encoder subprocess per caller process.

Only the weights and tokenizer persist. Requests are never co-batched across
tasks. A failed or cancelled frame invalidates the entire channel; no retries.
"""

import atexit
import hashlib
import json
import socket
import subprocess
import threading
import time
from contextlib import contextmanager

from incident_desk.knowledge.reranker import (
    MAX_OUTPUT_BYTES,
    REQUIRED_FILES,
    RerankerUnavailable,
    _validated_scores,
)

IDLE_SECONDS = 90
MAX_PENDING = 4  # Includes in-flight inference.


def _remaining(deadline, cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise RerankerUnavailable("reranker_cancelled", "Local rerank was cancelled")
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise RerankerUnavailable("reranker_timeout", "Local rerank exceeded its deadline")
    return min(remaining, 0.05)


class Resident:
    def __init__(self):
        self.gate = threading.Lock()
        self.slots = threading.BoundedSemaphore(MAX_PENDING)
        self.process = self.channel = self.timer = self.key = None

    def _stop(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if not self.process:
            return "not_started"
        self.channel.close()
        active = self.process.poll() is None
        if active:
            self.process.kill()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            raise RerankerUnavailable(
                "worker_reap_unconfirmed",
                "Local worker exit could not be confirmed",
                {"termination": "unconfirmed"},
            ) from None
        self.process = self.channel = self.key = None
        return "killed_and_reaped" if active else "exited_and_reaped"

    def close(self):
        with self.gate:
            self._stop()

    def _expire(self):
        with self.gate:
            if self.timer is threading.current_thread():
                self._stop()

    @contextmanager
    def _slot(self, deadline, cancel_event):
        if not self.slots.acquire(blocking=False):
            raise RerankerUnavailable("reranker_busy", "Local rerank queue is full")
        try:
            while not self.gate.acquire(timeout=_remaining(deadline, cancel_event)):
                pass
            try:
                _remaining(deadline, cancel_event)
                yield
            finally:
                self.gate.release()
        finally:
            self.slots.release()

    def _connect(self, model):
        command = [*model._command(), "--resident"]
        # Avoid stale weights across a local model update or workspace change.
        files = [
            (model.path / name).stat() for name in (*REQUIRED_FILES, "incidentdesk-reranker.json")
        ]
        key = (
            command,
            [(stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size) for stat in files],
        )
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if self.key == key and self.process.poll() is None:
            return True
        self._stop()
        parent, child = socket.socketpair()
        try:
            with child:
                self.process = subprocess.Popen(
                    command,
                    env=model._environment(),
                    stdin=child,
                    stdout=child,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
        except BaseException:
            parent.close()
            raise
        self.channel, self.key = parent, key
        return False

    def _exchange(self, payload, deadline, cancel_event):
        outgoing = memoryview(payload + b"\n")
        incoming = bytearray()
        while True:
            self.channel.settimeout(_remaining(deadline, cancel_event))
            try:
                if outgoing:
                    sent = self.channel.send(outgoing)
                    if not sent:
                        raise RerankerUnavailable("worker_failed", "Local rerank disconnected")
                    outgoing = outgoing[sent:]
                    continue
                block = self.channel.recv(8192)
            except TimeoutError:
                continue
            if not block:
                raise RerankerUnavailable("worker_failed", "Local rerank exited unexpectedly")
            incoming.extend(block)
            if len(incoming) > MAX_OUTPUT_BYTES:
                raise RerankerUnavailable("invalid_worker_output", "Local rerank output too large")
            if b"\n" in block:
                break
        result = json.loads(incoming)
        expected = hashlib.sha256(payload).hexdigest()
        if not isinstance(result, dict) or result.pop("input_sha256", None) != expected:
            raise RerankerUnavailable("invalid_worker_output", "Mismatched local rerank result")
        return result

    def score(self, model, payload, count, cancel_event):
        started = time.monotonic()
        deadline = started + model.timeout_seconds
        with self._slot(deadline, cancel_event), model._file_lock():
            queue_ms = round((time.monotonic() - started) * 1000, 3)
            try:
                reused = self._connect(model)
                result = self._exchange(payload, deadline, cancel_event)
                result["scores"] = _validated_scores(result, count)
                _remaining(deadline, cancel_event)
                self.timer = threading.Timer(IDLE_SECONDS, self._expire)
                self.timer.daemon = True
                self.timer.start()
            except BaseException as error:
                termination = self._stop()
                if isinstance(error, RerankerUnavailable):
                    error.metadata.update(termination=termination, queue_ms=queue_ms)
                elif isinstance(error, (OSError, ValueError, RuntimeError)):
                    raise RerankerUnavailable(
                        "worker_failed",
                        "Local rerank process failed",
                        {"termination": termination, "queue_ms": queue_ms},
                    ) from None
                raise
            result.update(
                latency_ms=round((time.monotonic() - started) * 1000, 3),
                queue_ms=queue_ms,
                resident_reused=reused,
            )
            return result


resident = Resident()
atexit.register(resident.close)
