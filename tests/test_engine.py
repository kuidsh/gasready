"""AC-2: multi-RPC estimation engine, JSON-RPC client and configuration."""

from __future__ import annotations

import json
import time
from typing import Any

import httpx
import pytest
from conftest import (
    CONTRACT,
    NEW,
    OLD,
    SENDER,
    FakeNode,
    make_settings,
    make_transport,
    run,
    url_map,
)

from gasready.config import ProviderConfig, env_var_name, load_chains, load_settings
from gasready.engine import (
    AllProvidersFailed,
    EstimateResult,
    EstimationEngine,
    NoProvidersConfigured,
    TxRequest,
    UnknownChain,
)
from gasready.rpc import JsonRpcClient, ProviderFailure, RpcError, parse_quantity, to_quantity

pytestmark = pytest.mark.ac("AC-2")


def estimate(
    nodes: dict[str, FakeNode], tx: TxRequest, chain: str = "test", **kw: Any
) -> EstimateResult:
    async def go() -> EstimateResult:
        async with httpx.AsyncClient(transport=make_transport(url_map(nodes))) as http:
            engine = EstimationEngine(make_settings(nodes, **kw), http)
            return await engine.estimate(chain, tx)

    return run(go())  # type: ignore[no-any-return]


def transfer(to: str = NEW, value: int = 1, gas: int | None = None) -> TxRequest:
    return TxRequest(sender=SENDER, to=to, value=value, gas=gas)


def test_queries_every_provider_and_reports_each() -> None:
    nodes = {"a": FakeNode(estimate=204_600), "b": FakeNode(estimate=21_000)}
    res = estimate(nodes, transfer())
    assert [p.provider for p in res.providers] == ["a", "b"]
    assert all(p.ok for p in res.providers)
    assert all("eth_estimateGas" in n.calls for n in nodes.values())


def test_fan_out_is_parallel() -> None:
    nodes = {n: FakeNode(estimate=21_000, delay_s=0.3) for n in ("a", "b", "c")}
    start = time.perf_counter()
    estimate(nodes, transfer(OLD))
    # 3 providers x (estimate + 3 probe calls) sequentially would take >= 1.2 s
    assert time.perf_counter() - start < 0.9


def test_new_account_transfer_aware_and_legacy_providers() -> None:
    nodes = {"aware": FakeNode(estimate=204_600), "legacy": FakeNode(estimate=21_000)}
    res = estimate(nodes, transfer(NEW))
    assert (res.execution_gas, res.state.state_gas, res.buffer) == (21_000, 183_600, 0)
    assert res.recommended == 204_600
    by_name = {p.provider: p for p in res.providers}
    assert by_name["aware"].includes_state_gas is True
    assert by_name["aware"].execution == 21_000
    assert by_name["legacy"].includes_state_gas is False


def test_existing_account_transfer_is_21000() -> None:
    res = estimate({"a": FakeNode(estimate=21_000)}, transfer(OLD))
    assert res.recommended == 21_000
    assert res.providers[0].includes_state_gas is None


def test_prague_chain_has_no_state_gas() -> None:
    res = estimate({"a": FakeNode(estimate=21_000)}, transfer(NEW), chain="mainnet")
    assert res.recommended == 21_000
    assert res.state.state_gas == 0


def test_contract_call_gets_buffer_and_max_estimate() -> None:
    nodes = {"a": FakeNode(estimate=50_000), "b": FakeNode(estimate=52_000)}
    tx = TxRequest(sender=SENDER, to=CONTRACT, data=b"\xa9\x05\x9c\xbb" + b"\x00" * 64)
    res = estimate(nodes, tx)
    assert res.is_contract_interaction
    assert res.execution_gas == 52_000
    assert res.buffer == 5_200
    assert res.recommended == 57_200


def test_contract_creation_adds_state_gas_conservatively() -> None:
    initcode = b"\x60" * 100
    tx = TxRequest(sender=SENDER, to=None, data=initcode)
    res = estimate({"a": FakeNode(estimate=120_000)}, tx)
    assert res.state.new_accounts == 1
    assert res.providers[0].includes_state_gas is None  # single provider: ambiguous
    assert res.execution_gas == 120_000
    assert res.recommended == 120_000 + res.state.state_gas + 12_000


def test_multi_provider_detects_state_inclusive_estimate_on_call() -> None:
    tx = TxRequest(sender=SENDER, to=None, data=b"\x60" * 10)
    state = 183_600 + 10 * 1_530
    nodes = {"aware": FakeNode(estimate=100_000 + state), "legacy": FakeNode(estimate=100_000)}
    res = estimate(nodes, tx)
    by_name = {p.provider: p for p in res.providers}
    assert by_name["aware"].includes_state_gas is True
    assert by_name["aware"].execution == 100_000
    assert by_name["legacy"].includes_state_gas is False
    assert res.execution_gas == 100_000


@pytest.mark.parametrize("mode", ["timeout", "http500", "rpc_error", "garbage"])
def test_single_provider_failure_does_not_fail_request(mode: str) -> None:
    nodes = {"bad": FakeNode(mode=mode), "good": FakeNode(estimate=21_000)}
    res = estimate(nodes, transfer(OLD))
    assert res.recommended == 21_000
    bad = res.providers[0]
    assert not bad.ok
    assert bad.error_kind in {"timeout", "http", "rpc", "invalid"}


def test_rpc_timeout_is_a_total_deadline_per_call() -> None:
    # httpx's timeout is per phase (connect/read/...), so a provider that stalls or
    # trickles bytes could hold a request far past GASREADY_RPC_TIMEOUT_S. The client
    # must enforce one overall deadline per call, whatever the transport does.
    nodes = {"stalled": FakeNode(delay_s=5.0), "good": FakeNode(estimate=21_000)}
    started = time.perf_counter()
    res = estimate(nodes, transfer(OLD), rpc_timeout_s=0.2)
    elapsed = time.perf_counter() - started
    assert elapsed < 1.5, f"request took {elapsed:.2f}s with a 0.2s provider timeout"
    assert res.recommended == 21_000
    assert res.providers[0].error_kind == "timeout"


def test_all_providers_failing_raises() -> None:
    nodes = {"x": FakeNode(mode="timeout"), "y": FakeNode(mode="http500")}
    with pytest.raises(AllProvidersFailed) as info:
        estimate(nodes, transfer(OLD))
    assert len(info.value.results) == 2
    assert not info.value.all_reverted


def test_all_providers_reverting_is_reported_as_revert() -> None:
    nodes = {"x": FakeNode(mode="revert"), "y": FakeNode(mode="revert")}
    with pytest.raises(AllProvidersFailed) as info:
        estimate(nodes, TxRequest(sender=SENDER, to=CONTRACT, data=b"\x01"))
    assert info.value.all_reverted


def test_account_probe_falls_back_to_next_provider() -> None:
    nodes = {"a": FakeNode(mode="probe_fail", estimate=21_000), "b": FakeNode(estimate=21_000)}
    res = estimate(nodes, transfer(NEW))
    assert res.to_account is not None and res.to_account.is_empty
    assert not res.account_probe_failed
    assert res.recommended == 204_600


def test_account_probe_failure_assumes_new_account_for_value_transfer() -> None:
    res = estimate({"a": FakeNode(mode="probe_fail", estimate=21_000)}, transfer(OLD))
    assert res.account_probe_failed
    assert res.state.state_gas == 183_600
    assert res.notes


def test_invalid_estimate_value_is_provider_failure() -> None:
    nodes = {"a": FakeNode(estimate=21_000)}
    nodes["a"].result = lambda m, p: "nothex" if m == "eth_estimateGas" else "0x0"  # type: ignore[method-assign]
    with pytest.raises(AllProvidersFailed) as info:
        estimate(nodes, transfer(OLD))
    assert info.value.results[0].error_kind == "invalid"


def test_unknown_chain_and_unconfigured_chain() -> None:
    nodes = {"a": FakeNode()}
    with pytest.raises(UnknownChain):
        estimate(nodes, transfer(), chain="nope")
    with pytest.raises(NoProvidersConfigured):
        estimate(nodes, transfer(), chain="empty")


def test_tx_to_rpc_shape() -> None:
    from gasready.gas_model import AccessListEntry

    tx = TxRequest(
        sender=SENDER,
        to=None,
        value=5,
        data=b"\x01",
        access_list=(AccessListEntry(OLD, ("0x01",)),),
    )
    rpc = tx.to_rpc()
    assert rpc == {
        "from": SENDER,
        "value": "0x5",
        "data": "0x01",
        "accessList": [{"address": OLD, "storageKeys": ["0x01"]}],
    }


def test_quantity_helpers() -> None:
    assert parse_quantity("0x5208") == 21_000
    assert to_quantity(21_000) == "0x5208"
    for bad in ("5208", "0x", 12, None):
        with pytest.raises(ValueError):
            parse_quantity(bad)
    with pytest.raises(ValueError):
        to_quantity(-1)


def test_rpc_client_error_shapes() -> None:
    responses = {
        "https://e.mock/": httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": "x"}),
        "https://l.mock/": httpx.Response(200, json=[1, 2]),
        "https://m.mock/": httpx.Response(200, json={"jsonrpc": "2.0", "id": 1}),
        "https://r.mock/": httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "revert"}}
        ),
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        return responses[str(request.url)]

    async def go(url: str) -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            return await JsonRpcClient(ProviderConfig("p", url), http, 1.0).call("m", [])

    for url in ("https://e.mock/", "https://l.mock/", "https://m.mock/"):
        with pytest.raises(ProviderFailure) as info:
            run(go(url))
        assert info.value.kind == "invalid"
    with pytest.raises(RpcError) as rpc_info:
        run(go("https://r.mock/"))
    assert rpc_info.value.is_revert


def test_unreachable_provider_is_http_failure() -> None:
    nodes = {"good": FakeNode(estimate=21_000)}
    settings = make_settings(nodes)
    settings.chains["test"] = settings.chains["test"].__class__(
        "test", 560048, "glamsterdam", (ProviderConfig("ghost", "https://ghost.mock/rpc"),)
    )

    async def go() -> None:
        async with httpx.AsyncClient(transport=make_transport(url_map(nodes))) as http:
            await EstimationEngine(settings, http).estimate("test", transfer(OLD))

    with pytest.raises(AllProvidersFailed) as info:
        run(go())
    assert info.value.results[0].error_kind == "http"


def test_load_chains_resolves_env_urls_and_skips_missing(tmp_path: Any) -> None:
    path = tmp_path / "chains.json"
    path.write_text(
        json.dumps(
            {
                "chains": [
                    {
                        "key": "hoodi",
                        "chain_id": 560048,
                        "fork": "glamsterdam",
                        "providers": ["provider-a", "provider-b"],
                        "bundlers": ["bundler-a"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    env = {
        "GASREADY_RPC_HOODI_PROVIDER_A": "https://a.example/rpc",
        "GASREADY_BUNDLER_HOODI_BUNDLER_A": "https://b.example/bundler",
    }
    chains = load_chains(path, env)
    hoodi = chains["hoodi"]
    assert [p.name for p in hoodi.providers] == ["provider-a"]
    assert [b.name for b in hoodi.bundlers] == ["bundler-a"]
    assert hoodi.fork_params.state_gas_enabled
    assert env_var_name("GASREADY_RPC", "hoodi", "provider-a") == "GASREADY_RPC_HOODI_PROVIDER_A"


def test_load_settings_defaults_with_example_file() -> None:
    settings = load_settings({"GASREADY_CHAINS_FILE": "config/chains.example.json"})
    assert set(settings.chains) == {"ethereum", "hoodi"}
    assert settings.rpc_timeout_s == 3.0
    assert settings.buffer_bps == 1_000
    assert all(not c.providers for c in settings.chains.values())
