"""AC-7: every /v1/estimate* request produces exactly one audit record."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from conftest import (
    AUTH_HEADERS,
    NEW,
    OLD,
    SENDER,
    TEST_API_KEY,
    FakeNode,
    make_settings,
    make_transport,
    url_map,
)
from fastapi.testclient import TestClient

from gasready.api import create_app
from gasready.audit import JsonlAuditSink, MemoryAuditSink

pytestmark = pytest.mark.ac("AC-7")

BODY = {"chain": "test", "transaction": {"from": SENDER, "to": NEW, "value": "0x1"}}


def client(sink: Any, nodes: dict[str, FakeNode] | None = None, bundlers: Any = None) -> TestClient:
    nodes = nodes or {"aware": FakeNode(estimate=204_600), "legacy": FakeNode(estimate=21_000)}
    settings = make_settings(nodes, bundlers=bundlers)
    app = create_app(settings, transport=make_transport(url_map(nodes, bundlers)), audit_sink=sink)
    return TestClient(app)


def test_successful_estimate_is_recorded_once_with_all_fields() -> None:
    sink = MemoryAuditSink()
    with client(sink) as c:
        r = c.post("/v1/estimate", json=BODY, headers=AUTH_HEADERS)
    assert r.status_code == 200
    assert len(sink.records) == 1
    rec = sink.records[0]
    assert rec["request_id"] == r.json()["request_id"] == r.headers["X-Request-ID"]
    assert rec["key_id"] == "test"
    assert rec["endpoint"] == "/v1/estimate"
    assert rec["method"] == "POST"
    assert rec["status_code"] == 200
    assert rec["chain"] == "test"
    assert rec["input"] == BODY
    assert rec["output"]["gas"]["recommended"] == 204_600
    assert rec["error"] is None
    assert [p["name"] for p in rec["providers"]] == ["aware", "legacy"]
    assert rec["latency_ms"] >= 0
    assert rec["timestamp"].endswith("+00:00")


def test_raw_api_key_never_appears_in_audit_records() -> None:
    sink = MemoryAuditSink()
    with client(sink) as c:
        c.post("/v1/estimate", json=BODY, headers=AUTH_HEADERS)
        c.post("/v1/estimate", json=BODY, headers={"X-API-Key": TEST_API_KEY + "x"})
    assert TEST_API_KEY not in json.dumps(sink.records)


@pytest.mark.parametrize(
    ("headers", "payload", "status", "error"),
    [
        ({}, BODY, 401, "missing_api_key"),
        (AUTH_HEADERS, {"chain": "nope", "transaction": BODY["transaction"]}, 404, "unknown_chain"),
        (AUTH_HEADERS, {"chain": "test"}, 422, None),
    ],
)
def test_failures_are_recorded(
    headers: dict[str, str], payload: dict[str, Any], status: int, error: str | None
) -> None:
    sink = MemoryAuditSink()
    with client(sink) as c:
        r = c.post("/v1/estimate", json=payload, headers=headers)
    assert r.status_code == status
    assert len(sink.records) == 1
    rec = sink.records[0]
    assert rec["status_code"] == status
    assert rec["output"] is None
    if error:
        assert rec["error"]["error"] == error
    assert rec["request_id"] == r.headers["X-Request-ID"]


def test_provider_outage_records_provider_results() -> None:
    sink = MemoryAuditSink()
    nodes = {"x": FakeNode(mode="timeout"), "y": FakeNode(mode="http500")}
    with client(sink, nodes) as c:
        r = c.post("/v1/estimate", json=BODY, headers=AUTH_HEADERS)
    assert r.status_code == 503
    rec = sink.records[0]
    assert [p["error_kind"] for p in rec["providers"]] == ["timeout", "http"]


def test_userop_requests_record_bundler_results() -> None:
    sink = MemoryAuditSink()
    bundlers = {"b1": FakeNode()}
    body = {
        "chain": "test",
        "entry_point": "0x0000000071727de22e5e9d8baf0edac6f37da032",
        "user_operation": {"sender": SENDER, "nonce": "0x0", "callData": "0x"},
    }
    with client(sink, {"rpc": FakeNode()}, bundlers) as c:
        r = c.post("/v1/estimate/userop", json=body, headers=AUTH_HEADERS)
    assert r.status_code == 200
    assert sink.records[0]["endpoint"] == "/v1/estimate/userop"
    assert sink.records[0]["providers"][0]["name"] == "b1"


def test_non_estimate_paths_are_not_audited() -> None:
    sink = MemoryAuditSink()
    with client(sink) as c:
        c.get("/openapi.json")
    assert sink.records == []


def test_non_json_body_is_recorded_as_text() -> None:
    sink = MemoryAuditSink()
    with client(sink) as c:
        r = c.post(
            "/v1/estimate",
            content=b"not json",
            headers={**AUTH_HEADERS, "Content-Type": "application/json"},
        )
    assert r.status_code == 422
    assert sink.records[0]["input"] == "not json"
    assert sink.records[0]["chain"] is None


def test_sink_failure_does_not_break_the_response() -> None:
    class Broken:
        def write(self, record: dict[str, Any]) -> None:
            raise OSError("disk full")

    with client(Broken()) as c:
        r = c.post("/v1/estimate", json=BODY, headers=AUTH_HEADERS)
    assert r.status_code == 200


def test_jsonl_sink_appends_lines_and_creates_dirs(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "audit.jsonl"
    sink = JsonlAuditSink(path)
    with client(sink) as c:
        c.post("/v1/estimate", json=BODY, headers=AUTH_HEADERS)
        c.post("/v1/estimate", json=BODY)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first, second = (json.loads(line) for line in lines)
    assert first["status_code"] == 200 and second["status_code"] == 401
    assert first["output"]["gas"]["recommended"] == 204_600


def test_default_sink_uses_settings_path(tmp_path: Path) -> None:
    path = tmp_path / "default.jsonl"
    nodes = {"a": FakeNode(estimate=21_000)}
    settings = make_settings(nodes, audit_log_path=str(path))
    app = create_app(settings, transport=make_transport(url_map(nodes)))
    body = {"chain": "test", "transaction": {"from": SENDER, "to": OLD}}
    with TestClient(app, headers=AUTH_HEADERS) as c:
        c.post("/v1/estimate", json=body)
    assert json.loads(path.read_text(encoding="utf-8"))["status_code"] == 200
