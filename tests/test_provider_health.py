"""AC-7: the audit log is enough to name a stalled or failing provider."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.ac("AC-7")

ROOT = Path(__file__).resolve().parents[1]


def health_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "provider_health", ROOT / "ops" / "scripts" / "provider_health.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["provider_health"] = module
    spec.loader.exec_module(module)
    return module


def record(providers: list[dict[str, Any]], *, age_min: float = 0, userop: bool = False) -> str:
    stamp = datetime.now(tz=UTC) - timedelta(minutes=age_min)
    return json.dumps(
        {
            "timestamp": stamp.isoformat(),
            "chain": "hoodi",
            "endpoint": "/v1/estimate/userop" if userop else "/v1/estimate",
            "providers": providers,
        }
    )


OK_A = {"name": "chainstack", "ok": True, "latency_ms": 120.0}
SLOW_B = {"name": "alchemy", "ok": False, "latency_ms": 3000.0, "error_kind": "timeout"}
OK_B = {"name": "alchemy", "ok": True, "latency_ms": 90.0}


def write_log(tmp_path: Path, lines: list[str]) -> Path:
    log = tmp_path / "audit.jsonl"
    log.write_text("\n".join(lines) + "\n\n", encoding="utf-8")
    return log


def test_names_the_stalled_provider_and_its_env_var(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log = write_log(tmp_path, [record([OK_A, SLOW_B]) for _ in range(8)] + [record([OK_A, OK_B])])
    assert health_module().main(["--log", str(log)]) == 1
    out = capsys.readouterr().out
    assert "alchemy" in out and "STALLED" in out
    assert "unset GASREADY_RPC_HOODI_ALCHEMY" in out
    assert "chainstack" in out and "ACTION: chainstack" not in out


def test_healthy_window_and_time_filter(tmp_path: Path) -> None:
    module = health_module()
    old_incident = [record([OK_A, SLOW_B], age_min=120) for _ in range(5)]
    log = write_log(tmp_path, [*old_incident, record([OK_A, OK_B])])
    assert module.main(["--log", str(log), "--since-minutes", "15"]) == 0
    assert module.main(["--log", str(log)]) == 1


def test_failures_bundlers_and_edge_cases(tmp_path: Path) -> None:
    module = health_module()
    http_fail = {"name": "pimlico", "ok": False, "latency_ms": 10.0, "error_kind": "http"}
    rows = module.summarize(json.loads(record([http_fail], userop=True)) for _ in range(3))
    assert rows[0].env_var == "GASREADY_BUNDLER_HOODI_PIMLICO"
    assert rows[0].verdict(0.2) == "FAILING"
    assert rows[0].p95_ms == 10.0
    empty = module.Health("hoodi", "x", "GASREADY_RPC_HOODI_X")
    assert (empty.failure_rate, empty.p95_ms, empty.verdict(0.2)) == (0.0, 0.0, "ok")

    assert module.main(["--log", str(tmp_path / "missing.jsonl")]) == 2
    assert module.main(["--log", str(write_log(tmp_path, [record([])]))]) == 0
