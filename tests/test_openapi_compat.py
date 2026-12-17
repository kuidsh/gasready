"""AC-8: the OpenAPI breaking-change check guards the additive-only public contract.

Each case mutates a copy of the committed docs/api/openapi.json, so the checker is
exercised against the real schema shapes FastAPI/Pydantic emit (``$ref``,
``anyOf`` with null, ``additionalProperties: false``).
"""

from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

pytestmark = pytest.mark.ac("AC-8")

ROOT = Path(__file__).resolve().parents[1]
DOC = json.loads((ROOT / "docs" / "api" / "openapi.json").read_text(encoding="utf-8"))
EST = "/v1/estimate"


def compat() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_openapi_compat", ROOT / "ops" / "scripts" / "check_openapi_compat.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def schema(doc: dict[str, Any], name: str) -> dict[str, Any]:
    return doc["components"]["schemas"][name]  # type: ignore[no-any-return]


def breaking_after(mutate: Callable[[dict[str, Any]], None]) -> list[str]:
    new = copy.deepcopy(DOC)
    mutate(new)
    return compat().compare_docs(DOC, new).breaking  # type: ignore[no-any-return]


def test_unchanged_document_has_no_breaking_changes() -> None:
    diff = compat().compare_docs(DOC, copy.deepcopy(DOC))
    assert diff.breaking == []
    assert diff.notes == []


def _additive(doc: dict[str, Any]) -> None:
    schema(doc, "EstimateResponse")["properties"]["new_field"] = {"type": "string"}
    schema(doc, "Transaction")["properties"]["nonce"] = {"type": "integer"}
    doc["paths"]["/v1/new"] = {"get": {"responses": {"200": {"description": "ok"}}}}
    doc["paths"][EST]["post"]["responses"]["409"] = {"description": "new error"}
    doc["paths"][EST]["post"].setdefault("parameters", []).append(
        {"in": "query", "name": "verbose", "required": False, "schema": {"type": "boolean"}}
    )
    schema(doc, "GasBreakdown")["properties"]["state"]["description"] = "reworded"


def test_additive_changes_pass() -> None:
    assert breaking_after(_additive) == []


@pytest.mark.parametrize(
    ("mutate", "expected"),
    [
        (lambda d: d["paths"].pop("/v1/chains"), "/v1/chains: path removed"),
        (lambda d: d["paths"][EST].pop("post"), "POST /v1/estimate: operation removed"),
        (
            lambda d: d["paths"][EST]["post"]["responses"].pop("429"),
            "documented response 429 removed",
        ),
        (
            lambda d: d["components"]["securitySchemes"].pop("APIKeyHeader"),
            "securitySchemes.APIKeyHeader: removed",
        ),
        (
            lambda d: d["components"]["securitySchemes"]["APIKeyHeader"].update(name="X-Key"),
            "securitySchemes.APIKeyHeader: changed",
        ),
        (
            lambda d: d["paths"]["/healthz"]["get"].update(security=[{"APIKeyHeader": []}]),
            "GET /healthz: now requires security scheme 'APIKeyHeader'",
        ),
        (
            lambda d: schema(d, "EstimateResponse")["properties"].pop("confidence"),
            "response property 'confidence' removed",
        ),
        (
            lambda d: schema(d, "GasBreakdown")["required"].remove("state"),
            "response property 'state' is no longer required",
        ),
        (
            lambda d: schema(d, "GasBreakdown")["properties"].update(
                recommended={"anyOf": [{"type": "integer"}, {"type": "null"}]}
            ),
            "response type gains variant type:null",
        ),
        (
            lambda d: schema(d, "GasBreakdown")["properties"]["recommended"].update(type="string"),
            "type changed from integer to string",
        ),
        (
            lambda d: schema(d, "GasBreakdown")["properties"]["recommended"].update(type="number"),
            "type changed from integer to number",
        ),
        (
            lambda d: schema(d, "Transaction")["required"].append("to"),
            "request property 'to' is now required",
        ),
        (
            lambda d: schema(d, "Transaction")["required"].append("nonce"),
            "request property 'nonce' is new required",
        ),
        (
            lambda d: schema(d, "Transaction")["properties"].pop("accessList"),
            "request property 'accessList' removed (now rejected)",
        ),
        (
            lambda d: schema(d, "Transaction")["properties"].update(to={"type": "string"}),
            "request type loses accepted variant type:null",
        ),
        (
            lambda d: d["paths"][EST]["post"]
            .setdefault("parameters", [])
            .append({"in": "query", "name": "mode", "required": True, "schema": {}}),
            "new required query parameter 'mode'",
        ),
    ],
)
def test_breaking_changes_are_reported(
    mutate: Callable[[dict[str, Any]], None], expected: str
) -> None:
    found = breaking_after(mutate)
    assert any(expected in line for line in found), found


def test_parameter_and_body_rules() -> None:
    module = compat()
    param = {"in": "query", "name": "mode", "required": False, "schema": {"type": "string"}}
    body = {"content": {"application/json": {"schema": {"type": "object"}}}}
    old = {"paths": {"/x": {"post": {"parameters": [param], "requestBody": body}}}}

    def changed(**op: Any) -> list[str]:
        return module.compare_docs(old, {"paths": {"/x": {"post": op}}}).breaking  # type: ignore[no-any-return]

    assert changed(parameters=[], requestBody=body) == ["POST /x: query parameter 'mode' removed"]
    assert "now required" in changed(parameters=[{**param, "required": True}], requestBody=body)[0]
    assert changed(parameters=[param], requestBody={**body, "required": True}) == [
        "POST /x: request body is now required"
    ]
    assert changed(parameters=[param], requestBody={"content": {"text/plain": {}}}) == [
        "POST /x: request body no longer accepts application/json"
    ]


def test_enum_rules_by_direction() -> None:
    module = compat()

    def doc(req_enum: list[str], resp_enum: list[str]) -> dict[str, Any]:
        return {
            "paths": {
                "/x": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {"schema": {"type": "string", "enum": req_enum}}
                            }
                        },
                        "responses": {
                            "200": {
                                "content": {
                                    "application/json": {
                                        "schema": {"type": "string", "enum": resp_enum}
                                    }
                                }
                            }
                        },
                    }
                }
            }
        }

    widened = module.compare_docs(doc(["a"], ["a"]), doc(["a", "b"], ["a", "b"]))
    assert widened.breaking == []
    assert widened.notes == ['POST /x 200: response enum gains "b"']
    narrowed = module.compare_docs(doc(["a", "b"], ["a", "b"]), doc(["a"], ["a"]))
    assert narrowed.breaking == ['POST /x body: request enum no longer accepts "b"']


def test_request_object_that_starts_rejecting_unknown_fields_breaks() -> None:
    module = compat()
    old = {"type": "object", "properties": {"a": {"type": "string"}}}
    new = {**old, "additionalProperties": False}
    diff = module.Diff()
    module.SchemaComparer({}, {}, diff).compare(old, new, "body", "request")
    assert diff.breaking == ["body: request object now rejects unknown properties"]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_main_against_a_git_base(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    module = compat()
    module.ROOT = tmp_path
    doc_file = tmp_path / "docs" / "api" / "openapi.json"
    doc_file.parent.mkdir(parents=True)
    (tmp_path / "README").write_text("x", encoding="utf-8")
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "no contract yet")

    doc_file.write_text(json.dumps(DOC), encoding="utf-8")
    assert module.main(["--base", "main"]) == 0
    assert "nothing published yet" in capsys.readouterr().out

    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "publish contract")
    assert module.default_base() == "main"
    assert module.main([]) == 0
    assert "no breaking changes" in capsys.readouterr().out

    broken = copy.deepcopy(DOC)
    schema(broken, "EstimateResponse")["properties"].pop("providers")
    doc_file.write_text(json.dumps(broken), encoding="utf-8")
    assert module.main(["--base", "main"]) == 1
    assert "response property 'providers' removed" in capsys.readouterr().out

    with pytest.raises(SystemExit, match="not found"):
        module.main(["--base", "no-such-ref"])
