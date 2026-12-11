"""AC-0: harness — package installs, imports, and the project contract is declared."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import pytest

import gasready

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.ac("AC-0")
def test_package_imports_with_version() -> None:
    assert gasready.__version__ == "0.1.0"


@pytest.mark.ac("AC-0")
def test_python_version_is_312_or_newer() -> None:
    assert sys.version_info >= (3, 12)


@pytest.mark.ac("AC-0")
def test_pyproject_declares_runtime_and_dev_dependencies() -> None:
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = " ".join(data["project"]["dependencies"])
    for name in ("fastapi", "httpx", "pydantic", "uvicorn"):
        assert name in deps
    dev = " ".join(data["project"]["optional-dependencies"]["dev"])
    for name in ("pytest", "pytest-cov", "ruff", "black", "mypy", "bandit"):
        assert name in dev
    assert "--cov-fail-under=85" in data["tool"]["pytest"]["ini_options"]["addopts"]
