"""Shared fixtures and the AC_STATUS summary used by the autoloop.

Every test must carry ``@pytest.mark.ac("AC-n")``. At the end of the run one
machine-readable line is printed::

    AC_STATUS: AC-0=pass AC-1=pass AC-2=pending ...

An AC is ``pass`` only if it has at least one test and all of its tests passed;
``fail`` if any of its tests failed, errored or was skipped; ``pending`` if it
has no tests. Untagged tests make AC-0 fail.
"""

from __future__ import annotations

from typing import Any

import pytest

AC_IDS = [f"AC-{i}" for i in range(9)]

_item_ac: dict[str, str] = {}
_untagged: list[str] = []
_ac_outcomes: dict[str, list[bool]] = {ac: [] for ac in AC_IDS}
_failed_nodes: set[str] = set()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        marker = item.get_closest_marker("ac")
        if marker is None or not marker.args or marker.args[0] not in AC_IDS:
            _untagged.append(item.nodeid)
        else:
            _item_ac[item.nodeid] = str(marker.args[0])


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    ac = _item_ac.get(report.nodeid)
    if ac is None:
        return
    if report.failed or report.skipped:
        if report.nodeid not in _failed_nodes:
            _failed_nodes.add(report.nodeid)
            _ac_outcomes[ac].append(False)
    elif report.when == "call" and report.passed:
        _ac_outcomes[ac].append(True)


def ac_status() -> dict[str, str]:
    status: dict[str, str] = {}
    for ac in AC_IDS:
        outcomes = _ac_outcomes[ac]
        if not outcomes:
            status[ac] = "pending"
        elif all(outcomes):
            status[ac] = "pass"
        else:
            status[ac] = "fail"
    if _untagged:
        status["AC-0"] = "fail"
    return status


def pytest_terminal_summary(terminalreporter: Any) -> None:
    status = ac_status()
    line = " ".join(f"{ac}={state}" for ac, state in status.items())
    terminalreporter.write_line(f"AC_STATUS: {line}")
    if _untagged:
        terminalreporter.write_line(f"AC_UNTAGGED: {len(_untagged)} -> {_untagged[:5]}")


# ---------------------------------------------------------------------------
# Mock JSON-RPC providers (all network traffic in tests goes through these).
# ---------------------------------------------------------------------------
import asyncio  # noqa: E402
import json  # noqa: E402
from collections.abc import Callable  # noqa: E402
from dataclasses import dataclass, field  # noqa: E402

import httpx  # noqa: E402

from gasready.config import ChainConfig, ProviderConfig, Settings  # noqa: E402

NEW = "0x" + "22" * 20  # empty account
OLD = "0x" + "33" * 20  # existing EOA
CONTRACT = "0x" + "44" * 20  # contract account
SENDER = "0x" + "11" * 20

# Test-only key; only its hash is configured.
TEST_API_KEY = "gr_test_" + "k" * 24  # pragma: allowlist secret
TEST_KEY_HASH = __import__("hashlib").sha256(TEST_API_KEY.encode()).hexdigest()
AUTH_HEADERS = {"X-API-Key": TEST_API_KEY}

DEFAULT_ACCOUNTS: dict[str, tuple[int, int, str]] = {
    NEW: (0, 0, "0x"),
    OLD: (5, 10**18, "0x"),
    CONTRACT: (1, 0, "0x" + "60" * 50),
    SENDER: (7, 10**19, "0x"),
}


@dataclass
class FakeNode:
    """Behaviour of one fake JSON-RPC provider.

    mode: ok | timeout | http500 | rpc_error | revert | garbage | probe_fail
    estimate: value returned by eth_estimateGas, or a callable(tx) -> int.
    """

    mode: str = "ok"
    estimate: int | Callable[[dict[str, Any]], int] = 21_000
    delay_s: float = 0.0
    accounts: dict[str, tuple[int, int, str]] = field(
        default_factory=lambda: dict(DEFAULT_ACCOUNTS)
    )
    userop: dict[str, str] | None = None
    calls: list[str] = field(default_factory=list)

    def result(self, method: str, params: list[Any]) -> Any:
        if method == "eth_estimateGas":
            est = self.estimate(params[0]) if callable(self.estimate) else self.estimate
            return hex(est)
        if method in ("eth_getTransactionCount", "eth_getBalance", "eth_getCode"):
            if self.mode == "probe_fail":
                raise _RpcFail(-32603, "internal error")
            nonce, bal, code = self.accounts.get(params[0].lower(), (0, 0, "0x"))
            return {"eth_getTransactionCount": hex(nonce), "eth_getBalance": hex(bal)}.get(
                method, code
            )
        if method == "eth_estimateUserOperationGas":
            return self.userop or {
                "preVerificationGas": hex(50_000),
                "verificationGasLimit": hex(100_000),
                "callGasLimit": hex(60_000),
            }
        raise _RpcFail(-32601, "method not found")


class _RpcFail(Exception):
    def __init__(self, code: int, message: str) -> None:
        self.code, self.message = code, message


def make_transport(nodes: dict[str, FakeNode]) -> httpx.MockTransport:
    """Route requests by URL to FakeNodes. Unknown URLs raise ConnectError."""

    async def handler(request: httpx.Request) -> httpx.Response:
        node = nodes.get(str(request.url))
        if node is None:
            raise httpx.ConnectError("unknown host", request=request)
        body = json.loads(request.content)
        node.calls.append(body["method"])
        if node.delay_s:
            await asyncio.sleep(node.delay_s)
        if node.mode == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if node.mode == "http500":
            return httpx.Response(500, text="boom")
        if node.mode == "garbage":
            return httpx.Response(200, text="<html>")
        rid = body.get("id", 1)
        if node.mode == "rpc_error" or (node.mode == "revert" and "estimate" in body["method"]):
            code, msg = (3, "execution reverted") if node.mode == "revert" else (-32603, "oops")
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}}
            )
        try:
            result = node.result(body["method"], body["params"])
        except _RpcFail as exc:
            err = {"code": exc.code, "message": exc.message}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "error": err})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": rid, "result": result})

    return httpx.MockTransport(handler)


def make_settings(
    nodes: dict[str, FakeNode],
    *,
    fork: str = "glamsterdam",
    bundlers: dict[str, FakeNode] | None = None,
    **kwargs: Any,
) -> Settings:
    """One chain ``test`` (plus ``mainnet`` on prague) using the given fake nodes."""
    providers = tuple(ProviderConfig(name, f"https://{name}.mock/rpc") for name in nodes)
    bundler_cfg = tuple(
        ProviderConfig(name, f"https://{name}.mock/bundler") for name in (bundlers or {})
    )
    chains = {
        "test": ChainConfig("test", 560048, fork, providers, bundler_cfg),
        "mainnet": ChainConfig("mainnet", 1, "prague", providers, bundler_cfg),
        "empty": ChainConfig("empty", 999, "prague", (), ()),
    }
    kwargs.setdefault("api_keys", f"{TEST_KEY_HASH}:team:test")
    # never write audit logs into the repo during tests
    kwargs.setdefault(
        "audit_log_path",
        str(__import__("pathlib").Path(__import__("tempfile").mkdtemp()) / "audit.jsonl"),
    )
    return Settings(chains=chains, **kwargs)


def url_map(
    nodes: dict[str, FakeNode], bundlers: dict[str, FakeNode] | None = None
) -> dict[str, FakeNode]:
    out = {f"https://{name}.mock/rpc": node for name, node in nodes.items()}
    out.update({f"https://{name}.mock/bundler": node for name, node in (bundlers or {}).items()})
    return out


def run(coro: Any) -> Any:
    return asyncio.run(coro)
