"""Load test POST /v1/estimate against simulated RPC providers and enforce latency budgets.

No real network is used: RPC providers are simulated (httpx.MockTransport) with a
configurable latency. By default the app runs under uvicorn in a child process on
127.0.0.1 and is driven over real HTTP, so server, middleware (auth, audit) and JSON
handling are all measured; ``--in-process`` drives the ASGI app directly instead.
Over HTTP each virtual client keeps one keep-alive connection of its own (plain
asyncio streams), like independent callers: a shared httpx pool in one process
queued requests for seconds before sending them and measured itself, not the API.

Usage:
    .venv/Scripts/python.exe ops/scripts/load_test.py                  # both scenarios
    .venv/Scripts/python.exe ops/scripts/load_test.py --scenario healthy --requests 5000

Scenarios:
  healthy   every provider answers within latency +/- jitter.
  degraded  the first provider stalls past the RPC timeout; requests must still succeed
            (with PROVIDER_DEGRADED) and stay bounded by the timeout.

Budgets (exit 1 if any is broken):
  * every response is 200 and returns the same gas as an unloaded request
    (known values 204,600 new-account transfer / 21,000 existing-account transfer);
  * healthy p95 <= --budget-p95-ms (default 2500 ms = ops/monitoring alert threshold);
  * degraded p95 <= rpc timeout + latency + jitter + --budget-overhead-ms
    (estimates wait for the stalled provider's timeout; the account probe then falls
    back to the next provider, adding one provider round trip);
  * load overhead: loaded p95 - unloaded p95 <= --budget-overhead-ms (default 250 ms).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import secrets
import socket
import statistics
import subprocess  # nosec B404 - spawns this script with fixed argv
import sys
import tempfile
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

import httpx

from gasready.api import create_app
from gasready.audit import JsonlAuditSink
from gasready.auth import Authenticator, Tier, parse_api_keys
from gasready.config import ChainConfig, ProviderConfig, Settings

CHAIN = "load"
SENDER = "0x" + "11" * 20
NEW = "0x" + "22" * 20  # empty account
OLD = "0x" + "33" * 20  # existing EOA
CONTRACT = "0x" + "44" * 20
ACCOUNTS: dict[str, tuple[int, int, str]] = {
    NEW: (0, 0, "0x"),
    OLD: (5, 10**18, "0x"),
    CONTRACT: (1, 0, "0x" + "60" * 50),
    SENDER: (7, 10**19, "0x"),
}
# Request mix: (transaction, gas a correct answer must recommend, or None = take it
# from the unloaded warm-up request).
CASES: list[tuple[dict[str, Any], int | None]] = [
    ({"from": SENDER, "to": NEW, "value": "1"}, 204_600),
    ({"from": SENDER, "to": OLD, "value": "1"}, 21_000),
    ({"from": SENDER, "to": CONTRACT, "data": "0xa9059cbb" + "00" * 64}, None),
]
KEY_ENV = "GASREADY_LOADTEST_KEY"
# Load-test tier: the per-key token bucket would otherwise cap one key at 50 req/s.
LOAD_TIER = Tier("load", 1e9, 10**9, 10**12)


@dataclass
class Scenario:
    name: str = "healthy"
    providers: int = 3
    latency_ms: float = 100.0
    jitter_ms: float = 50.0
    rpc_timeout_s: float = 3.0

    @property
    def stalled(self) -> set[int]:
        return {0} if self.name == "degraded" else set()


# --------------------------------------------------------------------------- app


def simulated_providers(scenario: Scenario, seed: int = 7) -> httpx.MockTransport:
    """JSON-RPC providers with latency; stalled providers never answer in time."""
    rng = random.Random(seed)  # noqa: S311  # nosec B311 - latency jitter, not crypto

    def estimate(tx: dict[str, Any]) -> int:
        to = str(tx.get("to", "")).lower()
        if to == NEW and int(str(tx.get("value", "0x0")), 16) > 0:
            return 204_600  # Glamsterdam-aware: includes new-account state gas
        if to == CONTRACT:
            return 52_000
        return 21_000

    async def handler(request: httpx.Request) -> httpx.Response:
        index = int(request.url.host.split(".")[0].removeprefix("p"))
        if index in scenario.stalled:
            await asyncio.sleep(scenario.rpc_timeout_s * 10)
        jitter = rng.uniform(-scenario.jitter_ms, scenario.jitter_ms)
        await asyncio.sleep(max(0.0, scenario.latency_ms + jitter) / 1000)
        body = json.loads(request.content)
        method, params = body["method"], body["params"]
        if method == "eth_estimateGas":
            result: Any = hex(estimate(params[0]))
        else:
            nonce, balance, code = ACCOUNTS.get(params[0].lower(), (0, 0, "0x"))
            result = {
                "eth_getTransactionCount": hex(nonce),
                "eth_getBalance": hex(balance),
                "eth_getCode": code,
            }[method]
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

    return httpx.MockTransport(handler)


def build_app(scenario: Scenario, api_key: str, audit_dir: Path) -> Any:
    providers = tuple(
        ProviderConfig(f"p{i}", f"https://p{i}.loadtest.invalid/rpc")
        for i in range(scenario.providers)
    )
    settings = Settings(
        chains={CHAIN: ChainConfig(CHAIN, 560048, "glamsterdam", providers, ())},
        rpc_timeout_s=scenario.rpc_timeout_s,
        audit_log_path=str(audit_dir / "audit.jsonl"),
    )
    digest = hashlib.sha256(api_key.encode()).hexdigest()
    auth = Authenticator(parse_api_keys(f"{digest}:load:loadtest", tiers={"load": LOAD_TIER}))
    return create_app(
        settings,
        transport=simulated_providers(scenario),
        authenticator=auth,
        audit_sink=JsonlAuditSink(audit_dir / "audit.jsonl"),
    )


# ------------------------------------------------------------------------- drive


@dataclass
class RunStats:
    requests: int
    concurrency: int
    wall_s: float
    rps: float
    p50_ms: float
    p95_ms: float
    p99_ms: float
    max_ms: float
    statuses: dict[str, int]
    wrong_gas: int
    degraded_flag: int


def _percentiles(latencies: list[float]) -> tuple[float, float, float]:
    if len(latencies) < 2:
        only = latencies[0] if latencies else 0.0
        return only, only, only
    q = statistics.quantiles(latencies, n=100, method="inclusive")
    return q[49], q[94], q[98]


Post = Callable[[dict[str, Any]], Awaitable[tuple[int, Any]]]


class Target(Protocol):
    """Where the load goes; each virtual client gets its own ``worker()``."""

    def worker(self) -> AbstractAsyncContextManager[Post]: ...


def _body(tx: dict[str, Any]) -> dict[str, Any]:
    return {"chain": CHAIN, "transaction": tx}


async def drive(target: Target, total: int, concurrency: int, expected: list[int]) -> RunStats:
    latencies: list[float] = []
    statuses: Counter[str] = Counter()
    wrong = degraded = 0
    jobs = iter(range(total))

    async def worker() -> None:
        nonlocal wrong, degraded
        async with target.worker() as post:
            for i in jobs:
                tx, _ = CASES[i % len(CASES)]
                started = time.perf_counter()
                status, data = await post(_body(tx))
                latencies.append((time.perf_counter() - started) * 1000)
                statuses[str(status)] += 1
                if status == 200:
                    if data["gas"]["recommended"] != expected[i % len(CASES)]:
                        wrong += 1
                    if any(f["code"] == "PROVIDER_DEGRADED" for f in data["flags"]):
                        degraded += 1

    started = time.perf_counter()
    await asyncio.gather(*(worker() for _ in range(concurrency)))
    wall = time.perf_counter() - started
    p50, p95, p99 = _percentiles(latencies)
    return RunStats(
        requests=total,
        concurrency=concurrency,
        wall_s=round(wall, 3),
        rps=round(total / wall, 1) if wall else 0.0,
        p50_ms=round(p50, 1),
        p95_ms=round(p95, 1),
        p99_ms=round(p99, 1),
        max_ms=round(max(latencies, default=0.0), 1),
        statuses=dict(statuses),
        wrong_gas=wrong,
        degraded_flag=degraded,
    )


async def warm_up(target: Target) -> list[int]:
    """One unloaded request per case: the gas every loaded response must match."""
    expected: list[int] = []
    async with target.worker() as post:
        for tx, known in CASES:
            status, data = await post(_body(tx))
            if status != 200:
                raise RuntimeError(f"warm-up request failed: HTTP {status} {data}")
            got = int(data["gas"]["recommended"])
            if known is not None and got != known:
                raise RuntimeError(f"warm-up: expected {known} gas for {tx}, got {got}")
            expected.append(got)
    return expected


class InProcessTarget:
    """Drives the ASGI app directly (no server, no sockets)."""

    def __init__(self, client: httpx.AsyncClient, api_key: str) -> None:
        self.client = client
        self.api_key = api_key

    @asynccontextmanager
    async def worker(self) -> AsyncIterator[Post]:
        async def post(body: dict[str, Any]) -> tuple[int, Any]:
            resp = await self.client.post(
                "/v1/estimate", json=body, headers={"X-API-Key": self.api_key}
            )
            return resp.status_code, resp.json()

        yield post


class HttpTarget:
    """One persistent HTTP/1.1 keep-alive connection per virtual client."""

    def __init__(self, host: str, port: int, api_key: str) -> None:
        self.host, self.port, self.api_key = host, port, api_key

    @asynccontextmanager
    async def worker(self) -> AsyncIterator[Post]:
        conn: list[Any] = []  # [reader, writer] while open

        async def post(body: dict[str, Any]) -> tuple[int, Any]:
            if not conn:
                conn.extend(await asyncio.open_connection(self.host, self.port))
            reader, writer = conn
            payload = json.dumps(body).encode()
            head = (
                f"POST /v1/estimate HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
                f"Content-Type: application/json\r\nX-API-Key: {self.api_key}\r\n"
                f"Content-Length: {len(payload)}\r\n\r\n"
            )
            writer.write(head.encode() + payload)
            await writer.drain()
            raw = await reader.readuntil(b"\r\n\r\n")
            lines = raw.decode("latin-1").split("\r\n")
            status = int(lines[0].split(" ", 2)[1])
            headers = {
                k.strip().lower(): v.strip()
                for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)
            }
            data = json.loads(await reader.readexactly(int(headers["content-length"])))
            if headers.get("connection", "").lower() == "close":
                writer.close()
                conn.clear()
            return status, data

        try:
            yield post
        finally:
            if conn:
                conn[1].close()


@dataclass
class Budgets:
    p95_ms: float = 2500.0
    overhead_ms: float = 250.0


@dataclass
class ScenarioResult:
    scenario: Scenario
    baseline: RunStats
    loaded: RunStats
    p95_budget_ms: float
    violations: list[str] = field(default_factory=list)


def evaluate(
    scenario: Scenario, baseline: RunStats, loaded: RunStats, b: Budgets
) -> ScenarioResult:
    if scenario.stalled:
        limit = (
            scenario.rpc_timeout_s * 1000 + scenario.latency_ms + scenario.jitter_ms + b.overhead_ms
        )
    else:
        limit = b.p95_ms
    result = ScenarioResult(scenario, baseline, loaded, round(limit, 1))
    for label, run in (("baseline", baseline), ("loaded", loaded)):
        bad = {s: n for s, n in run.statuses.items() if s != "200"}
        if bad:
            result.violations.append(f"{label}: non-200 responses {bad}")
        if run.wrong_gas:
            result.violations.append(f"{label}: {run.wrong_gas} responses with different gas")
        ok = run.statuses.get("200", 0)
        if scenario.stalled and run.degraded_flag != ok:
            result.violations.append(
                f"{label}: {ok - run.degraded_flag} responses without PROVIDER_DEGRADED"
            )
    if loaded.p95_ms > limit:
        result.violations.append(f"p95 {loaded.p95_ms} ms > budget {limit:.0f} ms")
    overhead = loaded.p95_ms - baseline.p95_ms
    if overhead > b.overhead_ms:
        result.violations.append(
            f"load overhead {overhead:.1f} ms (p95 {loaded.p95_ms} vs unloaded "
            f"{baseline.p95_ms}) > budget {b.overhead_ms:.0f} ms"
        )
    return result


async def measure(
    target: Target,
    scenario: Scenario,
    requests: int,
    concurrency: int,
    baseline_requests: int,
    budgets: Budgets,
) -> ScenarioResult:
    expected = await warm_up(target)
    baseline = await drive(target, baseline_requests, 1, expected)
    loaded = await drive(target, requests, concurrency, expected)
    return evaluate(scenario, baseline, loaded, budgets)


@asynccontextmanager
async def in_process_target(scenario: Scenario, api_key: str) -> AsyncIterator[Target]:
    with tempfile.TemporaryDirectory() as tmp:
        app = build_app(scenario, api_key, Path(tmp))
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://loadtest", timeout=60
            ) as client:
                yield InProcessTarget(client, api_key)


@asynccontextmanager
async def http_target(scenario: Scenario, api_key: str) -> AsyncIterator[Target]:
    """Serve the app with uvicorn in a child process and connect over loopback HTTP."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    argv = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--serve",
        str(port),
        "--scenario",
        scenario.name,
        "--providers",
        str(scenario.providers),
        "--latency-ms",
        str(scenario.latency_ms),
        "--jitter-ms",
        str(scenario.jitter_ms),
        "--rpc-timeout-s",
        str(scenario.rpc_timeout_s),
    ]
    env = {**os.environ, KEY_ENV: api_key}
    server = subprocess.Popen(argv, env=env)  # noqa: S603  # nosec B603 - fixed argv
    base = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(base_url=base, timeout=5) as client:
            for _ in range(200):
                if server.poll() is not None:
                    raise RuntimeError(f"server exited with code {server.returncode}")
                try:
                    if (await client.get("/healthz")).status_code == 200:
                        break
                except httpx.TransportError:
                    pass
                await asyncio.sleep(0.05)
            else:
                raise RuntimeError("server did not become healthy within 10 s")
        yield HttpTarget("127.0.0.1", port, api_key)
    finally:
        server.terminate()
        server.wait(timeout=10)


def serve(port: int, scenario: Scenario) -> None:
    import uvicorn

    api_key = os.environ[KEY_ENV]
    with tempfile.TemporaryDirectory() as tmp:
        app = build_app(scenario, api_key, Path(tmp))
        uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)


# --------------------------------------------------------------------------- CLI


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--scenario", choices=["healthy", "degraded", "all"], default="all")
    p.add_argument("--requests", type=int, default=2000, help="loaded requests (healthy)")
    p.add_argument("--degraded-requests", type=int, default=500)
    p.add_argument("--concurrency", type=int, default=50)
    p.add_argument("--baseline-requests", type=int, default=50, help="unloaded, concurrency 1")
    p.add_argument("--providers", type=int, default=3)
    p.add_argument("--latency-ms", type=float, default=100.0)
    p.add_argument("--jitter-ms", type=float, default=50.0)
    p.add_argument("--rpc-timeout-s", type=float, default=3.0)
    p.add_argument("--budget-p95-ms", type=float, default=2500.0)
    p.add_argument("--budget-overhead-ms", type=float, default=250.0)
    p.add_argument("--in-process", action="store_true", help="skip uvicorn; ASGI in-process")
    p.add_argument("--json", type=Path, help="also write results to this JSON file")
    p.add_argument("--serve", type=int, metavar="PORT", help=argparse.SUPPRESS)
    return p


def _print(result: ScenarioResult) -> None:
    s = result.scenario
    print(
        f"[{s.name}] providers={s.providers} latency={s.latency_ms:g}+/-{s.jitter_ms:g} ms "
        f"rpc_timeout={s.rpc_timeout_s:g} s"
    )
    for label, run in (("unloaded", result.baseline), ("loaded", result.loaded)):
        print(
            f"  {label:<8} n={run.requests:<5} c={run.concurrency:<3} rps={run.rps:<7} "
            f"p50={run.p50_ms} p95={run.p95_ms} p99={run.p99_ms} max={run.max_ms} ms "
            f"statuses={run.statuses}"
        )
    verdict = "PASS" if not result.violations else "FAIL: " + "; ".join(result.violations)
    print(f"  p95 budget {result.p95_budget_ms:.0f} ms -> {verdict}")


async def run_all(args: argparse.Namespace) -> list[ScenarioResult]:
    names = ["healthy", "degraded"] if args.scenario == "all" else [args.scenario]
    budgets = Budgets(args.budget_p95_ms, args.budget_overhead_ms)
    # Random per run; only valid on the throwaway local server started below.
    api_key = "gr_load_" + secrets.token_urlsafe(18)  # pragma: allowlist secret
    results = []
    for name in names:
        scenario = Scenario(
            name, args.providers, args.latency_ms, args.jitter_ms, args.rpc_timeout_s
        )
        total = args.requests if name == "healthy" else args.degraded_requests
        open_target = in_process_target if args.in_process else http_target
        async with open_target(scenario, api_key) as target:
            result = await measure(
                target,
                scenario,
                total,
                args.concurrency,
                args.baseline_requests,
                budgets,
            )
        _print(result)
        results.append(result)
    return results


def main(argv: list[str]) -> int:
    args = _parser().parse_args(argv)
    if args.serve is not None:
        serve(
            args.serve,
            Scenario(
                args.scenario, args.providers, args.latency_ms, args.jitter_ms, args.rpc_timeout_s
            ),
        )
        return 0
    results = asyncio.run(run_all(args))
    if args.json:
        args.json.write_text(
            json.dumps([asdict(r) for r in results], indent=2) + "\n", encoding="utf-8"
        )
    failed = [r.scenario.name for r in results if r.violations]
    print("LOADTEST: " + ("PASS" if not failed else f"FAIL ({', '.join(failed)})"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
