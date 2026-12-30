"""AC-2: fan-out stays parallel and degradation stays bounded under concurrent load.

Small in-process runs of ops/scripts/load_test.py (simulated providers, no sockets).
The full HTTP run is a manual/ops command: ``ops/scripts/load_test.py``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.ac("AC-2")

ROOT = Path(__file__).resolve().parents[1]


def load_test() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "load_test", ROOT / "ops" / "scripts" / "load_test.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["load_test"] = module  # dataclasses resolve annotations via sys.modules
    spec.loader.exec_module(module)
    return module


def run_in_process(scenario: Any, requests: int, concurrency: int, baseline: int) -> Any:
    lt = load_test()

    async def go() -> Any:
        async with lt.in_process_target(scenario, "gr_load_test_key") as target:
            return await lt.measure(target, scenario, requests, concurrency, baseline, lt.Budgets())

    return asyncio.run(go())


def test_concurrent_load_is_correct_and_fan_out_stays_parallel() -> None:
    lt = load_test()
    scenario = lt.Scenario("healthy", providers=3, latency_ms=50, jitter_ms=0)
    result = run_in_process(scenario, requests=60, concurrency=10, baseline=5)
    assert result.violations == []
    assert result.loaded.statuses == {"200": 60}
    assert result.loaded.wrong_gas == 0
    # 3 estimates + 3 probe calls at 50 ms each: sequential would take >= 200 ms.
    assert result.loaded.p50_ms < 140, result.loaded


def test_stalled_provider_under_load_is_bounded_by_the_timeout() -> None:
    lt = load_test()
    scenario = lt.Scenario("degraded", providers=3, latency_ms=20, jitter_ms=0, rpc_timeout_s=0.2)
    result = run_in_process(scenario, requests=10, concurrency=5, baseline=3)
    assert result.violations == []
    assert result.loaded.degraded_flag == 10  # every response says PROVIDER_DEGRADED
    assert result.loaded.max_ms < 200 + 20 + 500, result.loaded


def test_evaluate_reports_each_broken_budget() -> None:
    lt = load_test()

    def stats(p95: float, statuses: dict[str, int], wrong: int = 0, flagged: int = 0) -> Any:
        return lt.RunStats(10, 1, 1.0, 10.0, p95, p95, p95, p95, statuses, wrong, flagged)

    healthy = lt.Scenario("healthy")
    ok = lt.evaluate(healthy, stats(150, {"200": 10}), stats(200, {"200": 10}), lt.Budgets())
    assert ok.violations == []
    assert ok.p95_budget_ms == 2500

    bad = lt.evaluate(
        healthy, stats(150, {"200": 10}), stats(2600, {"200": 8, "503": 2}, wrong=1), lt.Budgets()
    )
    text = "; ".join(bad.violations)
    assert "non-200 responses {'503': 2}" in text
    assert "1 responses with different gas" in text
    assert "p95 2600" in text
    assert "load overhead" in text

    degraded = lt.Scenario("degraded", latency_ms=100, jitter_ms=50, rpc_timeout_s=3.0)
    res = lt.evaluate(
        degraded,
        stats(3100, {"200": 10}, flagged=10),
        stats(3200, {"200": 10}, flagged=9),
        lt.Budgets(),
    )
    assert res.p95_budget_ms == 3000 + 100 + 50 + 250
    assert res.violations == ["loaded: 1 responses without PROVIDER_DEGRADED"]
