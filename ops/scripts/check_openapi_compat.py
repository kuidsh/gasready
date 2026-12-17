"""Fail if docs/api/openapi.json breaks the contract published on a base git ref.

Published response fields and request shapes are a public contract: additive
changes only (CLAUDE.md invariants). This script diffs the committed OpenAPI
document against the same file at ``--base`` and exits 1 on any breaking change.

Usage:
    .venv/Scripts/python.exe ops/scripts/check_openapi_compat.py  # base: origin/main or main
    .venv/Scripts/python.exe ops/scripts/check_openapi_compat.py --base v0.1.0

Breaking (exit 1):
  * a path, operation, documented response status or security scheme is removed;
  * an operation gains a security requirement;
  * a parameter is removed, added as required, or becomes required;
  * a request body becomes required;
  * response schemas: a property is removed, stops being required, or its type
    gains a variant (e.g. becomes nullable) — clients would see values they never saw;
  * request schemas: a property becomes required, a property is removed while
    unknown fields are rejected, unknown fields start being rejected, a type loses
    a variant, or an enum loses a value — requests that worked would now fail.

Not breaking (printed as notes): new response enum values. If the base ref has
no openapi.json yet, nothing is published and the check passes.
"""

from __future__ import annotations

import json
import subprocess  # nosec B404 - fixed git argv only
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
DOC_PATH = "docs/api/openapi.json"
HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")

Schema = dict[str, Any]


class Diff:
    """Collects breaking changes and non-blocking notes."""

    def __init__(self) -> None:
        self.breaking: list[str] = []
        self.notes: list[str] = []

    def brk(self, where: str, what: str) -> None:
        self.breaking.append(f"{where}: {what}")

    def note(self, where: str, what: str) -> None:
        self.notes.append(f"{where}: {what}")


class SchemaComparer:
    """Compares two schemas, resolving ``$ref`` against each document's components."""

    def __init__(self, old_doc: Schema, new_doc: Schema, diff: Diff) -> None:
        self.old_doc = old_doc
        self.new_doc = new_doc
        self.diff = diff
        self._seen: set[tuple[str, str, str]] = set()

    @staticmethod
    def _resolve(doc: Schema, schema: Schema) -> Schema:
        hops = 0
        while "$ref" in schema and hops < 32:
            ref = str(schema["$ref"])
            if not ref.startswith("#/"):
                return schema
            node: Any = doc
            for part in ref[2:].split("/"):
                node = node.get(part, {}) if isinstance(node, dict) else {}
            schema = node if isinstance(node, dict) else {}
            hops += 1
        return schema

    @staticmethod
    def _variants(schema: Schema) -> list[Schema]:
        for key in ("anyOf", "oneOf"):
            if key in schema:
                return [v for v in schema[key] if isinstance(v, dict)]
        return [schema]

    def _variant_key(self, doc: Schema, schema: Schema) -> str:
        if "$ref" in schema:
            return "ref:" + str(schema["$ref"]).rsplit("/", 1)[-1]
        resolved = self._resolve(doc, schema)
        if "type" in resolved:
            return "type:" + str(resolved["type"])
        if "properties" in resolved:
            return "type:object"
        return "any"

    def compare(self, old: Schema, new: Schema, where: str, direction: str) -> None:
        """``direction`` is ``"request"`` (data clients send) or ``"response"``."""
        guard = (json.dumps(old, sort_keys=True), json.dumps(new, sort_keys=True), direction)
        if guard in self._seen:
            return
        self._seen.add(guard)

        old_list, new_list = self._variants(old), self._variants(new)
        if len(old_list) == 1 and len(new_list) == 1:
            old_one = self._resolve(self.old_doc, old_list[0])
            new_one = self._resolve(self.new_doc, new_list[0])
            old_t, new_t = old_one.get("type"), new_one.get("type")
            widened_ok = (old_t, new_t) == (
                ("integer", "number") if direction == "request" else ("number", "integer")
            )
            if old_t != new_t and not widened_ok:
                if old_t is None and direction == "request":
                    self.diff.brk(where, f"request value was untyped and is now {new_t}")
                elif new_t is None and direction == "response":
                    self.diff.brk(where, f"response value was {old_t} and is now untyped")
                elif old_t is not None and new_t is not None:
                    self.diff.brk(where, f"type changed from {old_t} to {new_t}")
            self._compare_one(old_one, new_one, where, direction)
            return

        old_vars = {self._variant_key(self.old_doc, v): v for v in old_list}
        new_vars = {self._variant_key(self.new_doc, v): v for v in new_list}
        if "any" not in old_vars and "any" not in new_vars:
            if direction == "response":
                for key in sorted(set(new_vars) - set(old_vars)):
                    self.diff.brk(where, f"response type gains variant {key}")
            else:
                for key in sorted(set(old_vars) - set(new_vars)):
                    self.diff.brk(where, f"request type loses accepted variant {key}")
        elif "any" in old_vars and "any" not in new_vars and direction == "request":
            self.diff.brk(where, "request value was untyped and is now restricted")
        elif "any" not in old_vars and "any" in new_vars and direction == "response":
            self.diff.brk(where, "response value was typed and is now untyped")

        for key in sorted(set(old_vars) & set(new_vars)):
            sub = where if len(old_vars) == 1 else f"{where}<{key}>"
            self._compare_one(
                self._resolve(self.old_doc, old_vars[key]),
                self._resolve(self.new_doc, new_vars[key]),
                sub,
                direction,
            )

    def _compare_one(self, old: Schema, new: Schema, where: str, direction: str) -> None:
        old_enum, new_enum = old.get("enum"), new.get("enum")
        if isinstance(old_enum, list) or isinstance(new_enum, list):
            old_vals = {json.dumps(v) for v in old_enum or []}
            new_vals = {json.dumps(v) for v in new_enum or []}
            if direction == "request" and isinstance(new_enum, list):
                lost = old_vals - new_vals if isinstance(old_enum, list) else {"<any value>"}
                for val in sorted(lost):
                    self.diff.brk(where, f"request enum no longer accepts {val}")
            if direction == "response" and isinstance(old_enum, list):
                gained = new_vals - old_vals if isinstance(new_enum, list) else {"<any value>"}
                for val in sorted(gained):
                    self.diff.note(where, f"response enum gains {val}")

        old_props: Schema = old.get("properties", {})
        new_props: Schema = new.get("properties", {})
        old_req = set(old.get("required", []))
        new_req = set(new.get("required", []))
        if direction == "response":
            for name in sorted(set(old_props) - set(new_props)):
                self.diff.brk(where, f"response property '{name}' removed")
            for name in sorted((old_req - new_req) & set(new_props)):
                self.diff.brk(where, f"response property '{name}' is no longer required")
        else:
            for name in sorted(new_req - old_req):
                state = "new required" if name not in old_props else "now required"
                self.diff.brk(where, f"request property '{name}' is {state}")
            closed_now = new.get("additionalProperties") is False
            if closed_now:
                for name in sorted(set(old_props) - set(new_props)):
                    self.diff.brk(where, f"request property '{name}' removed (now rejected)")
                if old.get("additionalProperties") is not False and "properties" in old:
                    self.diff.brk(where, "request object now rejects unknown properties")
        for name in sorted(set(old_props) & set(new_props)):
            self.compare(old_props[name], new_props[name], f"{where}.{name}", direction)

        if "items" in old and "items" in new:
            self.compare(old["items"], new["items"], f"{where}[]", direction)


def _security_names(op: Schema, doc: Schema) -> set[str]:
    reqs = op.get("security", doc.get("security", []))
    return {name for req in reqs for name in req}


def _json_schema(container: Schema) -> Schema | None:
    content = container.get("content", {})
    media = content.get("application/json")
    if isinstance(media, dict) and isinstance(media.get("schema"), dict):
        return dict(media["schema"])
    return None


def compare_docs(old: Schema, new: Schema) -> Diff:
    """Return every breaking change (and note) from ``old`` to ``new``."""
    diff = Diff()
    schemas = SchemaComparer(old, new, diff)

    old_sec = old.get("components", {}).get("securitySchemes", {})
    new_sec = new.get("components", {}).get("securitySchemes", {})
    for name, scheme in sorted(old_sec.items()):
        if name not in new_sec:
            diff.brk(f"securitySchemes.{name}", "removed")
        elif {k: v for k, v in scheme.items() if k != "description"} != {
            k: v for k, v in new_sec[name].items() if k != "description"
        }:
            diff.brk(f"securitySchemes.{name}", "changed (type, header name or location)")

    for path, old_item in sorted(old.get("paths", {}).items()):
        new_item = new.get("paths", {}).get(path)
        if new_item is None:
            diff.brk(path, "path removed")
            continue
        for method in HTTP_METHODS:
            if method not in old_item:
                continue
            where = f"{method.upper()} {path}"
            if method not in new_item:
                diff.brk(where, "operation removed")
                continue
            _compare_operation(old_item[method], new_item[method], where, old, new, diff, schemas)
    return diff


def _compare_operation(
    old_op: Schema,
    new_op: Schema,
    where: str,
    old_doc: Schema,
    new_doc: Schema,
    diff: Diff,
    schemas: SchemaComparer,
) -> None:
    gained = _security_names(new_op, new_doc) - _security_names(old_op, old_doc)
    for name in sorted(gained):
        diff.brk(where, f"now requires security scheme '{name}'")

    def params(op: Schema) -> dict[tuple[str, str], Schema]:
        return {(str(p.get("in")), str(p.get("name"))): p for p in op.get("parameters", [])}

    old_params, new_params = params(old_op), params(new_op)
    for key, param in sorted(old_params.items()):
        if key not in new_params:
            diff.brk(where, f"{key[0]} parameter '{key[1]}' removed")
        else:
            if new_params[key].get("required") and not param.get("required"):
                diff.brk(where, f"{key[0]} parameter '{key[1]}' is now required")
            schemas.compare(
                param.get("schema", {}),
                new_params[key].get("schema", {}),
                f"{where} {key[0]}:{key[1]}",
                "request",
            )
    for key, param in sorted(new_params.items()):
        if key not in old_params and param.get("required"):
            diff.brk(where, f"new required {key[0]} parameter '{key[1]}'")

    old_body, new_body = old_op.get("requestBody"), new_op.get("requestBody")
    if new_body and new_body.get("required") and not (old_body and old_body.get("required")):
        diff.brk(where, "request body is now required")
    if old_body and new_body:
        old_s, new_s = _json_schema(old_body), _json_schema(new_body)
        if old_s is not None and new_s is None:
            diff.brk(where, "request body no longer accepts application/json")
        elif old_s is not None and new_s is not None:
            schemas.compare(old_s, new_s, f"{where} body", "request")

    old_resps, new_resps = old_op.get("responses", {}), new_op.get("responses", {})
    for status in sorted(old_resps):
        if status not in new_resps:
            diff.brk(where, f"documented response {status} removed")
            continue
        old_s, new_s = _json_schema(old_resps[status]), _json_schema(new_resps[status])
        if old_s is not None and new_s is None:
            diff.brk(where, f"response {status} no longer returns application/json")
        elif old_s is not None and new_s is not None:
            schemas.compare(old_s, new_s, f"{where} {status}", "response")


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # nosec B603 B607 - fixed git argv, no shell
        ["git", *args],  # noqa: S607
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def default_base() -> str:
    for ref in ("origin/main", "main"):
        if _git("rev-parse", "--verify", "--quiet", ref).returncode == 0:
            return ref
    return "main"


def load_base(ref: str) -> Schema | None:
    """The published document at ``ref``; ``None`` if the ref has no such file."""
    if _git("rev-parse", "--verify", "--quiet", ref).returncode != 0:
        raise SystemExit(f"base ref '{ref}' not found (fetch it, e.g. git fetch origin main)")
    shown = _git("show", f"{ref}:{DOC_PATH}")
    if shown.returncode != 0:
        return None
    loaded: Schema = json.loads(shown.stdout)
    return loaded


def main(argv: list[str]) -> int:
    base = argv[argv.index("--base") + 1] if "--base" in argv else default_base()
    old = load_base(base)
    if old is None:
        print(f"openapi-compat: {base} has no {DOC_PATH}; nothing published yet -> OK")
        return 0
    new: Schema = json.loads((ROOT / DOC_PATH).read_text(encoding="utf-8"))
    diff = compare_docs(old, new)
    for line in diff.notes:
        print(f"note: {line}")
    for line in diff.breaking:
        print(f"BREAKING: {line}")
    if diff.breaking:
        print(
            f"openapi-compat: {len(diff.breaking)} breaking change(s) vs {base}. Published "
            "fields are additive-only; restore them or record an owner-approved ADR."
        )
        return 1
    print(f"openapi-compat: no breaking changes vs {base}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
