# GasReady

Reliable, Glamsterdam-aware gas estimation API. One `gas` number that covers **execution + state gas** (EIP-8037/8038), plus risk flags, a confidence score and a multi-provider comparison — for transactions and ERC-4337 UserOperations.

> Status: Phase-1 MVP, runs locally against configured JSON-RPC providers. Not deployed.

## Quick start
```bash
py -3.12 -m venv .venv                       # Linux/macOS: python3.12 -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[dev]"
.venv/Scripts/python.exe -m pytest           # full suite, offline (mocked RPCs)
```

Run the API (needs real provider URLs and at least one API key hash):
```bash
cp .env.example .env    # fill in GASREADY_RPC_* URLs and GASREADY_API_KEYS
.venv/Scripts/python.exe -m uvicorn gasready.main:app --reload
```

Example:
```bash
curl -s http://127.0.0.1:8000/v1/estimate \
  -H "X-API-Key: gr_test_yourkey" -H "Content-Type: application/json" \
  -d '{"chain":"hoodi","transaction":{"from":"0x1111111111111111111111111111111111111111","to":"0x2222222222222222222222222222222222222222","value":"0x1","gas":"0x5208"}}'
```
For a transfer to a brand-new account on a Glamsterdam chain the response recommends **204,600** gas (21,000 execution + 183,600 state) and raises `HARDCODED_LIMIT_RISK` because the client planned 21,000.

Docs: [quickstart](docs/guides/quickstart.md) · [risk flags](docs/guides/risk-flags.md) · [OpenAPI](docs/api/openapi.json) · [monitoring & runbook](ops/monitoring/plan.md) · [load test](ops/monitoring/load-test.md).
