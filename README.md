# GasReady

Reliable, Glamsterdam-aware gas estimation API. One `gas` number that covers **execution + state gas** (EIP-8037/8038), plus risk flags, a confidence score and a multi-provider comparison — for transactions and ERC-4337 UserOperations.

> Status: working prototype, open for reuse under the [MIT license](LICENSE). Not a hosted service and never run in production. Project page: <https://kuidsh.github.io/gasready/>

**Do you need it?** Upgraded Ethereum nodes already include state gas in `eth_estimateGas` (checked on public Hoodi and Sepolia nodes, 2026-12-30). For a single estimate, call your node directly. GasReady is a starting point for comparing providers, explaining estimates, logging them, or catching hardcoded limits.

## Quick start
```bash
py -3.12 -m venv .venv                       # Linux/macOS: python3.12 -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[dev]"
.venv/Scripts/python.exe -m pytest           # full suite, offline (mocked RPCs)
```

Run the API. `.env.example` points at free public Hoodi nodes, so you only need to set a key hash in `GASREADY_API_KEYS` ([how](docs/guides/quickstart.md)):
```bash
cp .env.example .env    # then set GASREADY_API_KEYS
.venv/Scripts/python.exe -m uvicorn gasready.main:app --env-file .env --reload
```

Example:
```bash
curl -s http://127.0.0.1:8000/v1/estimate \
  -H "X-API-Key: gr_test_yourkey" -H "Content-Type: application/json" \
  -d '{"chain":"hoodi","transaction":{"from":"0x1111111111111111111111111111111111111111","to":"0x2222222222222222222222222222222222222222","value":"0x1","gas":"0x5208"}}'
```
That address is already in use on Hoodi, so the answer is **21,000**. Put an unused address in `to` and the response recommends about **204,600** gas (21,000 execution + 183,600 state) and raises `HARDCODED_LIMIT_RISK` because the client planned 21,000.

Docs: [quickstart](docs/guides/quickstart.md) · [risk flags](docs/guides/risk-flags.md) · [OpenAPI](docs/api/openapi.json) · [monitoring & runbook](ops/monitoring/plan.md) · [load test](ops/monitoring/load-test.md).

## Limits
- Only plain transfers have been checked on a live testnet; storage and code state-gas sizes are provisional.
- State gas for ordinary contract calls comes from the providers: new storage can't be predicted without tracing.
- Rate limits and quotas are in memory and reset on restart.

## Contributing
Fork it, or open an issue or pull request. Run `python ops/scripts/run_gates.py` before submitting: it runs the tests (offline) and every quality check. Never put RPC keys or private keys in an issue or commit.
