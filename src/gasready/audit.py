"""Audit logging: one record per /v1/estimate* request, whatever the outcome.

Recorded by a pure ASGI middleware so success, auth errors (401/429), validation
errors (422) and provider failures (503) all go through one place. Request headers
are never recorded, so the raw API key cannot leak into the audit trail; only the
key id set by the auth dependency is stored.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("gasready.audit")

AUDITED_PREFIX = "/v1/estimate"
MAX_RAW_INPUT = 4_096


class AuditSink(Protocol):
    def write(self, record: dict[str, Any]) -> None: ...


class MemoryAuditSink:
    def __init__(self) -> None:
        self.records: list[dict[str, Any]] = []

    def write(self, record: dict[str, Any]) -> None:
        self.records.append(record)


class JsonlAuditSink:
    """Append-only JSON Lines file (local MVP; S3/DynamoDB sinks come later)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def write(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line)


def _parse(raw: bytes) -> Any:
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return raw[:MAX_RAW_INPUT].decode("utf-8", errors="replace")


def build_record(
    *,
    scope: Scope,
    request_body: bytes,
    status: int,
    response_body: bytes,
    latency_ms: float,
    request_id: str | None,
) -> dict[str, Any]:
    state = scope.get("state") or {}
    payload = _parse(request_body)
    output = _parse(response_body)
    ok = 200 <= status < 300
    record: dict[str, Any] = {
        "request_id": state.get("request_id") or request_id,
        "timestamp": datetime.now(tz=UTC).isoformat(),
        "key_id": state.get("key_id"),
        "endpoint": scope.get("path"),
        "method": scope.get("method"),
        "status_code": status,
        "latency_ms": latency_ms,
        "chain": payload.get("chain") if isinstance(payload, dict) else None,
        "input": payload,
        "output": output if ok else None,
        "error": None,
        "providers": [],
    }
    if isinstance(output, dict):
        if not ok:
            record["error"] = {k: output.get(k) for k in ("error", "detail") if k in output}
        record["providers"] = output.get("providers") or output.get("bundlers") or []
    return record


class AuditMiddleware:
    """Pure ASGI middleware that records every request under ``/v1/estimate``."""

    def __init__(self, app: ASGIApp, sink: AuditSink) -> None:
        self.app = app
        self.sink = sink

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not str(scope.get("path", "")).startswith(AUDITED_PREFIX):
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        request_chunks: list[bytes] = []
        response_chunks: list[bytes] = []
        meta: dict[str, Any] = {"status": 500, "request_id": None}

        async def receive_wrapper() -> Message:
            message = await receive()
            if message["type"] == "http.request":
                request_chunks.append(message.get("body", b""))
            return message

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                meta["status"] = message["status"]
                for name, value in message.get("headers", []):
                    if name.lower() == b"x-request-id":
                        meta["request_id"] = value.decode()
            elif message["type"] == "http.response.body":
                response_chunks.append(message.get("body", b""))
            await send(message)

        try:
            await self.app(scope, receive_wrapper, send_wrapper)
        finally:
            record = build_record(
                scope=scope,
                request_body=b"".join(request_chunks),
                status=meta["status"],
                response_body=b"".join(response_chunks),
                latency_ms=round((time.perf_counter() - start) * 1000, 2),
                request_id=meta["request_id"],
            )
            try:
                await asyncio.to_thread(self.sink.write, record)
            except Exception:  # an audit failure must never break the response
                logger.exception("audit sink write failed for %s", record["request_id"])
