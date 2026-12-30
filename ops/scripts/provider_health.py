"""Per-provider health from the audit log: find the stalled or failing provider.

Runbook step after a p95-latency or provider-failure alert (ops/monitoring/plan.md):
this names the provider to remove or replace and the env var that configures it.

Usage:
    .venv/Scripts/python.exe ops/scripts/provider_health.py                       # logs/audit.jsonl
    .venv/Scripts/python.exe ops/scripts/provider_health.py --since-minutes 15 --log path.jsonl

Exit code 1 if any provider's failure rate is at or above ``--threshold`` (default 0.20,
the provider-failure alert threshold), so it can also run from a scheduler.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from gasready.config import env_var_name

USEROP_ENDPOINT = "/v1/estimate/userop"


@dataclass
class Health:
    chain: str
    provider: str
    env_var: str
    calls: int = 0
    failures: int = 0
    timeouts: int = 0
    latencies: list[float] = field(default_factory=list)

    @property
    def failure_rate(self) -> float:
        return self.failures / self.calls if self.calls else 0.0

    @property
    def p95_ms(self) -> float:
        if not self.latencies:
            return 0.0
        ordered = sorted(self.latencies)
        return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]

    def verdict(self, threshold: float) -> str:
        if self.calls and self.timeouts / self.calls >= threshold:
            return "STALLED"
        if self.failure_rate >= threshold:
            return "FAILING"
        return "ok"


def read_records(path: Path, since: datetime | None) -> Iterable[dict[str, Any]]:
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            record = json.loads(line)
            if since is not None:
                stamp = datetime.fromisoformat(str(record.get("timestamp")))
                if stamp < since:
                    continue
            yield record


def summarize(records: Iterable[dict[str, Any]]) -> list[Health]:
    table: dict[tuple[str, str], Health] = {}
    for record in records:
        chain = str(record.get("chain") or "?")
        prefix = "GASREADY_BUNDLER" if record.get("endpoint") == USEROP_ENDPOINT else "GASREADY_RPC"
        for result in record.get("providers") or []:
            name = str(result.get("name"))
            key = (chain, name)
            if key not in table:
                table[key] = Health(chain, name, env_var_name(prefix, chain, name))
            health = table[key]
            health.calls += 1
            health.latencies.append(float(result.get("latency_ms") or 0.0))
            if not result.get("ok"):
                health.failures += 1
                if result.get("error_kind") == "timeout":
                    health.timeouts += 1
    return sorted(table.values(), key=lambda h: (h.chain, h.provider))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--log", type=Path, default=Path("logs/audit.jsonl"))
    parser.add_argument("--since-minutes", type=float, help="only records this recent")
    parser.add_argument("--threshold", type=float, default=0.20)
    args = parser.parse_args(argv)
    if not args.log.exists():
        print(f"no audit log at {args.log}")
        return 2
    since = (
        datetime.now(tz=UTC) - timedelta(minutes=args.since_minutes) if args.since_minutes else None
    )
    rows = summarize(read_records(args.log, since))
    if not rows:
        print("no provider results in the selected window")
        return 0
    print(
        f"{'chain':<10} {'provider':<16} {'calls':>6} {'fail%':>6} "
        f"{'timeout%':>8} {'p95 ms':>8}  verdict"
    )
    flagged = []
    for h in rows:
        verdict = h.verdict(args.threshold)
        print(
            f"{h.chain:<10} {h.provider:<16} {h.calls:>6} {100 * h.failure_rate:>6.1f} "
            f"{100 * h.timeouts / h.calls:>8.1f} {h.p95_ms:>8.0f}  {verdict}"
        )
        if verdict != "ok":
            flagged.append(h)
    for h in flagged:
        print(
            f"ACTION: {h.provider} on {h.chain} is {h.verdict(args.threshold)} -> unset "
            f"{h.env_var} (or point it to a backup provider) and redeploy; "
            "see ops/monitoring/plan.md"
        )
    return 1 if flagged else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
