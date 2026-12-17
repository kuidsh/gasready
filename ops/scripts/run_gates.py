"""Run the test command and every quality gate; print one compact evidence block.

Usage: .venv/Scripts/python.exe ops/scripts/run_gates.py
Exit code 0 only if pytest and every gate exit 0.
"""

from __future__ import annotations

import re
import subprocess  # nosec B404 - fixed local commands only
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable

GATES: list[tuple[str, list[str]]] = [
    ("ruff", [PY, "-m", "ruff", "check", "src", "tests", "ops/scripts"]),
    ("black", [PY, "-m", "black", "--check", "-q", "src", "tests", "ops/scripts"]),
    ("mypy", [PY, "-m", "mypy", "src"]),
    ("bandit", [PY, "-m", "bandit", "-q", "-r", "src"]),
    ("openapi-compat", [PY, "ops/scripts/check_openapi_compat.py"]),
]


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # nosec B603 - no shell, fixed argv
        cmd, cwd=ROOT, capture_output=True, text=True, check=False
    )


def main() -> int:
    test = _run([PY, "-m", "pytest"])
    out = test.stdout + test.stderr
    ac_line = next((ln for ln in out.splitlines() if ln.startswith("AC_STATUS:")), "AC_STATUS: ?")
    total = next((ln for ln in out.splitlines() if ln.startswith("TOTAL")), "TOTAL ?")
    counts = re.findall(r"\d+ (?:passed|failed|error|errors|skipped)", out)
    print(f"PYTEST exit={test.returncode} {' '.join(counts)}")
    print(total)
    print(ac_line)
    if test.returncode != 0:
        failing = [ln for ln in out.splitlines() if ln.startswith(("FAILED", "ERROR"))]
        print("\n".join(failing[:20]) or out[-3000:])
    worst = test.returncode
    results = []
    for name, cmd in GATES:
        res = _run(cmd)
        results.append(f"{name}={res.returncode}")
        if res.returncode != 0:
            worst = worst or res.returncode
            print(f"--- {name} output ---\n{(res.stdout + res.stderr)[-2500:]}")
    print("GATES: " + " ".join(results))
    return 0 if worst == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
