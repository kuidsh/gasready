"""Export the OpenAPI document to docs/api/openapi.json.

Usage:
    .venv/Scripts/python.exe ops/scripts/export_openapi.py          # write
    .venv/Scripts/python.exe ops/scripts/export_openapi.py --check  # exit 1 if stale

Uses config/chains.example.json and no environment secrets; the schema does not
depend on configured providers or keys.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from gasready.api import create_app
from gasready.audit import MemoryAuditSink
from gasready.config import load_settings

ROOT = Path(__file__).resolve().parents[2]
TARGET = ROOT / "docs" / "api" / "openapi.json"


def render_openapi() -> str:
    settings = load_settings({"GASREADY_CHAINS_FILE": str(ROOT / "config" / "chains.example.json")})
    app = create_app(settings, audit_sink=MemoryAuditSink())
    return json.dumps(app.openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    rendered = render_openapi()
    if "--check" in argv:
        current = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
        if current != rendered:
            print("docs/api/openapi.json is stale; run ops/scripts/export_openapi.py")
            return 1
        print("docs/api/openapi.json is up to date")
        return 0
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    with TARGET.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(rendered)
    print(f"wrote {TARGET}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
