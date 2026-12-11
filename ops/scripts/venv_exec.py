"""Run a tool from the project's .venv, whether or not the venv is activated.

Used by .pre-commit-config.yaml so git hooks work from any shell or GUI client
(the hooks are `language: system`, which would otherwise resolve tools on PATH
and pick up the wrong interpreter). Falls back to PATH when there is no .venv,
e.g. in CI where dependencies are installed into the runner's Python.

Standard library only, so it can be launched by any Python 3 on PATH.

Usage: python ops/scripts/venv_exec.py <tool> [args...]
"""

from __future__ import annotations

import os
import shutil
import subprocess  # nosec B404 - runs dev tools chosen by the pre-commit config
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def venv_bin_dir(root: Path = ROOT) -> Path | None:
    """Return the venv's executables directory, or None when there is no .venv."""
    for name in ("Scripts", "bin"):
        candidate = root / ".venv" / name
        if candidate.is_dir():
            return candidate
    return None


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: venv_exec.py <tool> [args...]", file=sys.stderr)
        return 2
    tool, args = argv[0], argv[1:]
    env = os.environ.copy()
    bin_dir = venv_bin_dir()
    if bin_dir is not None:
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        env["VIRTUAL_ENV"] = str(bin_dir.parent)
    exe = shutil.which(tool, path=env["PATH"])
    if exe is None:
        print(f"venv_exec: `{tool}` not found in .venv or on PATH", file=sys.stderr)
        return 127
    completed = subprocess.run([exe, *args], env=env, check=False)  # noqa: S603  # nosec B603
    return completed.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
