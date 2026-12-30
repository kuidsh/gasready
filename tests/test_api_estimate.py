"""AC-4: POST /v1/estimate — contract, known cases end-to-end, error mapping."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from conftest import (
    AUTH_HEADERS,
    CONTRACT,
    NEW,
    OLD,
    SENDER,
    FakeNode,
    make_settings,
    make_transport,
    url_map,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gasready.api import create_app
from gasready.gas_model import MODEL_VERSION

pytestmark = pytest.mark.ac("AC-4")


def build_app(nodes: dict[str, FakeNode], **kw: Any) -> FastAPI:
    return create_app(make_settings(nodes, **kw), transport=make_transport(url_map(nodes)))


@contextmanager
def client_for(nodes: dict[str, FakeNode], **kw: Any) -> Iterator[TestClient]:
    with TestClient(build_app(nodes, **kw), headers=AUTH_HEADERS) as client:
        yield client


def body(to: str | None = NEW, chain: str = "test", **tx: Any) -> dict[str, Any]:
    transaction: dict[str, Any] = {"from": SENDER, "value": "0x1", **tx}
    if to is not None:
        transaction["to"] = to
    return {"chain": chain, "transaction": transaction}


AWARE_LEGACY = {"aware": 204_600, "legacy": 21_000}


def nodes_of(estimates: dict[str, int]) -> dict[str, FakeNode]:
    return {name: FakeNode(estimate=est) for name, est in estimates.items()}


def test_new_account_transfer_returns_204600_with_breakdown() -> None:
    with client_for(nodes_of(AWARE_LEGACY)) as c:
        r = c.post("/v1/estimate", json=body(NEW, gas="0x5208"))
    assert r.status_code == 200
    data = r.json()
    assert data["gas"] == {
        "recommended": 204_600,
        "execution": 21_000,
        "state": 183_600,
        "buffer": 0,
        "intrinsic": 21_000,
    }
    assert data["chain"] == "test" and data["chain_id"] == 560048
    assert data["state_detail"]["reasons"] == ["new_account_transfer"]
    assert {f["code"] for f in data["flags"]} >= {"HARDCODED_LIMIT_RISK", "NEW_ACCOUNT_STATE_GAS"}
    assert data["risk_level"] == "high"
    assert 0.05 <= data["confidence"] <= 1.0
    assert [p["name"] for p in data["providers"]] == ["aware", "legacy"]
    assert data["model"] == {"version": MODEL_VERSION, "fork": "glamsterdam", "provisional": True}
    assert r.headers["X-Request-ID"] == data["request_id"]


def test_existing_account_transfer_returns_21000() -> None:
    with client_for(nodes_of({"a": 21_000, "b": 21_000})) as c:
        r = c.post("/v1/estimate", json=body(OLD, gas=21_000))
    data = r.json()
    assert data["gas"]["recommended"] == 21_000
    assert "HARDCODED_LIMIT_RISK" not in {f["code"] for f in data["flags"]}


def test_mainnet_new_account_is_21000_and_not_provisional() -> None:
    with client_for(nodes_of({"a": 21_000, "b": 21_000})) as c:
        data = c.post("/v1/estimate", json=body(NEW, chain="mainnet", value="1")).json()
    assert data["gas"]["recommended"] == 21_000
    assert data["model"]["provisional"] is False
    assert data["flags"] == []


def test_contract_call_with_access_list() -> None:
    tx = {
        "data": "0xa9059cbb" + "00" * 64,
        "value": 0,
        "accessList": [{"address": CONTRACT, "storageKeys": ["0x01"]}],
    }
    with client_for(nodes_of({"a": 60_000, "b": 61_000})) as c:
        data = c.post("/v1/estimate", json=body(CONTRACT, **tx)).json()
    assert data["gas"]["execution"] == 61_000
    assert data["gas"]["buffer"] == 6_100
    assert data["gas"]["recommended"] == 67_100


@pytest.mark.parametrize(
    "tx",
    [
        {"to": "0x1234"},
        {"value": -1},
        {"value": "abc"},
        {"value": "0x"},
        {"value": True},
        {"data": "0x123"},
        {"unexpected": 1},
    ],
)
def test_invalid_input_is_422(tx: dict[str, Any]) -> None:
    payload = body(NEW)
    payload["transaction"].update(tx)
    with client_for(nodes_of({"a": 21_000})) as c:
        r = c.post("/v1/estimate", json=payload)
    assert r.status_code == 422


def test_unknown_chain_is_404() -> None:
    with client_for(nodes_of({"a": 21_000})) as c:
        r = c.post("/v1/estimate", json=body(OLD, chain="nope"))
    assert r.status_code == 404
    assert r.json()["error"] == "unknown_chain"
    assert r.json()["request_id"] == r.headers["X-Request-ID"]


def test_empty_creation_is_400() -> None:
    with client_for(nodes_of({"a": 21_000})) as c:
        r = c.post("/v1/estimate", json=body(None))
    assert r.status_code == 400
    assert r.json()["error"] == "empty_creation"


def test_all_providers_down_is_503_with_provider_details() -> None:
    nodes = {"x": FakeNode(mode="timeout"), "y": FakeNode(mode="http500")}
    with client_for(nodes) as c:
        r = c.post("/v1/estimate", json=body(OLD))
    assert r.status_code == 503
    data = r.json()
    assert data["error"] == "providers_unavailable"
    assert [p["error_kind"] for p in data["providers"]] == ["timeout", "http"]


def test_all_providers_reverting_is_422_execution_reverted() -> None:
    nodes = {"x": FakeNode(mode="revert"), "y": FakeNode(mode="revert")}
    with client_for(nodes) as c:
        r = c.post("/v1/estimate", json=body(CONTRACT, data="0x01", value=0))
    assert r.status_code == 422
    assert r.json()["error"] == "execution_reverted"


def test_chain_without_providers_is_503() -> None:
    with client_for(nodes_of({"a": 21_000})) as c:
        r = c.post("/v1/estimate", json=body(OLD, chain="empty"))
    assert r.status_code == 503
    assert r.json()["error"] == "no_providers"


def test_contract_creation_end_to_end() -> None:
    with client_for(nodes_of({"a": 100_000})) as c:
        data = c.post("/v1/estimate", json=body(None, data="0x" + "60" * 10, value=0)).json()
    assert data["state_detail"]["new_accounts"] == 1
    assert data["gas"]["state"] == 183_600 + 10 * 1_530


def test_main_module_exposes_app() -> None:
    from gasready import main

    assert isinstance(main.app, FastAPI)
