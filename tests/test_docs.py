"""AC-8: OpenAPI export in sync, user docs complete, /healthz and /v1/chains."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest
from conftest import FakeNode, make_settings, make_transport, url_map
from fastapi.testclient import TestClient

from gasready import __version__
from gasready.api import create_app
from gasready.gas_model import MODEL_VERSION
from gasready.risk import ALL_FLAG_CODES

pytestmark = pytest.mark.ac("AC-8")

ROOT = Path(__file__).resolve().parents[1]


def export_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "export_openapi", ROOT / "ops" / "scripts" / "export_openapi.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_openapi_file_matches_the_app() -> None:
    committed = (ROOT / "docs" / "api" / "openapi.json").read_text(encoding="utf-8")
    assert committed == export_module().render_openapi(), "run ops/scripts/export_openapi.py"


def test_openapi_documents_endpoints_errors_and_auth() -> None:
    doc = json.loads((ROOT / "docs" / "api" / "openapi.json").read_text(encoding="utf-8"))
    assert set(doc["paths"]) == {"/healthz", "/v1/chains", "/v1/estimate", "/v1/estimate/userop"}
    responses = doc["paths"]["/v1/estimate"]["post"]["responses"]
    assert {"200", "400", "401", "404", "422", "429", "503"} <= set(responses)
    assert "APIKeyHeader" in doc["components"]["securitySchemes"]


def test_export_check_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    module = export_module()
    assert module.main(["--check"]) == 0
    module.TARGET = tmp_path / "openapi.json"
    assert module.main(["--check"]) == 1
    assert module.main([]) == 0
    assert module.main(["--check"]) == 0
    assert "stale" in capsys.readouterr().out


def test_risk_flag_docs_list_every_code() -> None:
    text = (ROOT / "docs" / "guides" / "risk-flags.md").read_text(encoding="utf-8")
    for code in ALL_FLAG_CODES:
        assert f"`{code}`" in text, code


def test_quickstart_covers_endpoints_and_known_numbers() -> None:
    text = (ROOT / "docs" / "guides" / "quickstart.md").read_text(encoding="utf-8")
    for needle in ("/v1/estimate", "/v1/estimate/userop", "X-API-Key", "204600", "21,000"):
        assert needle in text


def test_healthz_and_chains_need_no_key_and_hide_urls() -> None:
    nodes = {"a": FakeNode()}
    bundlers = {"b": FakeNode()}
    app = create_app(
        make_settings(nodes, bundlers=bundlers), transport=make_transport(url_map(nodes))
    )
    with TestClient(app) as c:
        health = c.get("/healthz").json()
        chains = c.get("/v1/chains")
    assert health == {"status": "ok", "version": __version__, "model_version": MODEL_VERSION}
    data = chains.json()
    test_chain = next(ch for ch in data if ch["key"] == "test")
    assert test_chain == {
        "key": "test",
        "chain_id": 560048,
        "fork": "glamsterdam",
        "state_gas": True,
        "provisional": True,
        "providers": 1,
        "bundlers": 1,
    }
    assert "mock" not in chains.text
