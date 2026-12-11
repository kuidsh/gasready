"""AC-5: POST /v1/estimate/userop — bundler fan-out, state gas, reservoir risk."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from conftest import AUTH_HEADERS, SENDER, FakeNode, make_settings, make_transport, url_map
from fastapi.testclient import TestClient

from gasready.api import create_app
from gasready.userop import DEFAULT_ACCOUNT_CODE_BYTES, deploys_account

pytestmark = pytest.mark.ac("AC-5")

ENTRY_POINT = "0x0000000071727de22e5e9d8baf0edac6f37da032"
FACTORY = "0x" + "fa" * 20
STATE_DEPLOY = 183_600 + DEFAULT_ACCOUNT_CODE_BYTES * 1_530


def bundler(pvg: int = 50_000, vgl: int = 100_000, cgl: int = 60_000, **extra: int) -> FakeNode:
    gas = {"preVerificationGas": pvg, "verificationGasLimit": vgl, "callGasLimit": cgl, **extra}
    return FakeNode(userop={k: hex(v) for k, v in gas.items()})


@contextmanager
def client_for(bundlers: dict[str, FakeNode], fork: str = "glamsterdam") -> Iterator[TestClient]:
    providers = {"rpc": FakeNode()}
    settings = make_settings(providers, fork=fork, bundlers=bundlers)
    app = create_app(settings, transport=make_transport(url_map(providers, bundlers)))
    with TestClient(app, headers=AUTH_HEADERS) as client:
        yield client


def body(deploy: bool = True, chain: str = "test", **op: Any) -> dict[str, Any]:
    user_op: dict[str, Any] = {"sender": SENDER, "nonce": "0x0", "callData": "0x", **op}
    if deploy:
        user_op.update({"factory": FACTORY, "factoryData": "0xabcd"})
    return {"chain": chain, "entry_point": ENTRY_POINT, "user_operation": user_op}


def codes(data: dict[str, Any]) -> set[str]:
    return {f["code"] for f in data["flags"]}


def test_deployment_adds_state_gas_and_flags_reservoir_risk() -> None:
    with client_for({"b1": bundler()}) as c:
        r = c.post("/v1/estimate/userop", json=body(verificationGasLimit="0x186a0"))
    assert r.status_code == 200
    data = r.json()
    assert data["deploys_account"] is True
    assert data["gas"]["state_gas"] == STATE_DEPLOY
    assert data["gas"]["verification_gas_limit"] == 100_000 + STATE_DEPLOY
    assert data["gas"]["call_gas_limit"] == 60_000
    assert data["gas"]["total"] == 50_000 + 100_000 + STATE_DEPLOY + 60_000
    assert data["bundler_estimate"]["verificationGasLimit"] == 100_000
    assert {"RESERVOIR_METERING_RISK", "HARDCODED_LIMIT_RISK"} <= codes(data)
    assert data["risk_level"] == "high"
    assert data["notes"]
    assert data["bundlers"][0]["gas"]["callGasLimit"] == 60_000


def test_existing_account_without_hints_has_no_state_gas() -> None:
    with client_for({"b1": bundler(), "b2": bundler(cgl=61_000)}) as c:
        data = c.post("/v1/estimate/userop", json=body(deploy=False)).json()
    assert data["deploys_account"] is False
    assert data["gas"]["state_gas"] == 0
    assert data["gas"]["call_gas_limit"] == 61_000
    assert "RESERVOIR_METERING_RISK" not in codes(data)


def test_storage_hint_adds_state_gas_to_call_gas() -> None:
    payload = body(deploy=False)
    payload["hints"] = {"new_storage_slots": 2}
    with client_for({"b1": bundler()}) as c:
        data = c.post("/v1/estimate/userop", json=payload).json()
    assert data["gas"]["call_gas_limit"] == 60_000 + 2 * 64 * 1_530
    assert "RESERVOIR_METERING_RISK" in codes(data)


def test_explicit_code_size_hint_and_state_aware_bundler() -> None:
    state = 183_600 + 45 * 1_530
    bundlers = {"aware": bundler(vgl=100_000 + state), "legacy": bundler(vgl=100_000)}
    payload = body()
    payload["hints"] = {"account_code_bytes": 45}
    with client_for(bundlers) as c:
        data = c.post("/v1/estimate/userop", json=payload).json()
    assert data["gas"]["verification_gas_limit"] == 100_000 + state
    assert data["notes"] == []


def test_prague_chain_has_no_state_gas_or_reservoir_flag() -> None:
    with client_for({"b1": bundler()}, fork="prague") as c:
        data = c.post("/v1/estimate/userop", json=body()).json()
    assert data["gas"]["state_gas"] == 0
    assert data["model"]["provisional"] is False
    assert codes(data) == set()


def test_paymaster_fields_pass_through() -> None:
    b = bundler(paymasterVerificationGasLimit=30_000, paymasterPostOpGasLimit=10_000)
    with client_for({"b1": b}) as c:
        data = c.post("/v1/estimate/userop", json=body(deploy=False)).json()
    assert data["gas"]["paymaster_verification_gas_limit"] == 30_000
    assert data["gas"]["paymaster_post_op_gas_limit"] == 10_000
    assert data["gas"]["total"] == 50_000 + 100_000 + 60_000 + 40_000


def test_bundler_failures_divergence_and_revert() -> None:
    bundlers = {
        "down": FakeNode(mode="timeout"),
        "bad": FakeNode(userop={"preVerificationGas": "0x1"}),
        "rev": FakeNode(mode="revert"),
        "a": bundler(cgl=60_000),
        "b": bundler(cgl=80_000),
    }
    with client_for(bundlers) as c:
        data = c.post("/v1/estimate/userop", json=body(deploy=False)).json()
    by_name = {b["name"]: b for b in data["bundlers"]}
    assert by_name["down"]["error_kind"] == "timeout"
    assert by_name["bad"]["error_kind"] == "invalid"
    assert {"PROVIDER_DEGRADED", "PROVIDER_DIVERGENCE"} <= codes(data)
    assert data["gas"]["call_gas_limit"] == 80_000


def test_rpc_error_on_all_bundlers_is_503() -> None:
    with client_for({"x": FakeNode(mode="rpc_error")}) as c:
        r = c.post("/v1/estimate/userop", json=body())
    assert r.status_code == 503
    assert r.json()["error"] == "providers_unavailable"


def test_all_bundlers_revert_is_422_and_one_revert_flags() -> None:
    from conftest import _RpcFail

    def revert(method: str, params: list[Any]) -> Any:
        raise _RpcFail(-32500, "AA23 reverted: account validation")

    rev = FakeNode()
    rev.result = revert  # type: ignore[method-assign]
    with client_for({"r": rev}) as c:
        r = c.post("/v1/estimate/userop", json=body())
    assert r.status_code == 422
    assert r.json()["error"] == "execution_reverted"

    rev2 = FakeNode()
    rev2.result = revert  # type: ignore[method-assign]
    with client_for({"r": rev2, "ok": bundler()}) as c:
        data = c.post("/v1/estimate/userop", json=body()).json()
    assert "FAILED_INTERNAL_CALL_RISK" in codes(data)


def test_no_bundlers_is_503_and_unknown_chain_404() -> None:
    with client_for({}) as c:
        assert c.post("/v1/estimate/userop", json=body()).status_code == 503
        assert c.post("/v1/estimate/userop", json=body(chain="nope")).status_code == 404


@pytest.mark.parametrize(
    "op", [{"nonce": "zz"}, {"nonce": 1.5}, {"sender": "0x12"}, {"callData": "0x1"}, {"x": 1}]
)
def test_invalid_userop_is_422(op: dict[str, Any]) -> None:
    with client_for({"b1": bundler()}) as c:
        assert c.post("/v1/estimate/userop", json=body(**op)).status_code == 422


def test_int_nonce_is_normalised_and_bad_client_gas_ignored() -> None:
    with client_for({"b1": bundler()}) as c:
        r = c.post("/v1/estimate/userop", json=body(deploy=False, nonce=5, callGasLimit=1000))
    assert r.status_code == 200
    assert "HARDCODED_LIMIT_RISK" in codes(r.json())


def test_deploys_account_detection() -> None:
    assert deploys_account({"factory": FACTORY})
    assert deploys_account({"initCode": "0xab"})
    assert not deploys_account({"initCode": "0x"})
    assert not deploys_account({})
