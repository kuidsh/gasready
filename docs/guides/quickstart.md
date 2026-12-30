# GasReady quickstart (≈ 10 minutes)

GasReady returns one `gas` number that covers **execution + state gas** (Glamsterdam, EIP-8037/8038), plus risk flags, a confidence score and a per-provider comparison.

## 1. Run it locally
```bash
py -3.12 -m venv .venv                              # Linux/macOS: python3.12 -m venv .venv
.venv/Scripts/python.exe -m pip install -e ".[dev]"
cp .env.example .env                                # Hoodi URLs are preset to free public nodes
```
Create an API key and configure only its hash:
```bash
.venv/Scripts/python.exe -c "import hashlib; print(hashlib.sha256(b'gr_test_yourkey').hexdigest())"
# .env:  GASREADY_API_KEYS=<that hex>:free:me
.venv/Scripts/python.exe -m uvicorn gasready.main:app --env-file .env --port 8000
curl http://127.0.0.1:8000/healthz
curl http://127.0.0.1:8000/v1/chains
```

## 2. Estimate a transaction
```bash
curl -s http://127.0.0.1:8000/v1/estimate \
  -H "X-API-Key: gr_test_yourkey" -H "Content-Type: application/json" \
  -d '{"chain":"hoodi","transaction":{"from":"0x1111111111111111111111111111111111111111","to":"0x2222222222222222222222222222222222222222","value":"0x1","gas":"0x5208"}}'
```
The `to` address above is already in use on Hoodi, so it returns **21,000**. Put any unused address in `to` to see a new-account transfer. Illustrative response (abridged), with one provider that has not been upgraded; some nodes return slightly more than 204,600:
```json
{
  "gas": {"recommended": 204600, "execution": 21000, "state": 183600, "buffer": 0, "intrinsic": 21000},
  "risk_level": "high",
  "confidence": 0.4,
  "flags": [
    {"code": "HARDCODED_LIMIT_RISK", "severity": "high", "details": {"client_gas": 21000, "recommended": 204600, "shortfall": 183600}},
    {"code": "NEW_ACCOUNT_STATE_GAS", "severity": "medium"},
    {"code": "LEGACY_ESTIMATOR", "severity": "medium", "details": {"providers": ["provider-b"]}},
    {"code": "STATE_GAS_PROVISIONAL", "severity": "info"}
  ],
  "providers": [{"name": "provider-a", "ok": true, "estimate": 204600, "includes_state_gas": true}, {"name": "provider-b", "ok": true, "estimate": 21000, "includes_state_gas": false}],
  "model": {"version": "2026-12-10.glamsterdam-provisional.1", "fork": "glamsterdam", "provisional": true}
}
```
For a transfer to an existing account the recommendation is **21,000**.

**Use `gas.recommended` as your gas limit.** Pass your currently planned limit in `transaction.gas` to get `HARDCODED_LIMIT_RISK` when it is too low.

## 3. Estimate an ERC-4337 UserOperation
```bash
curl -s http://127.0.0.1:8000/v1/estimate/userop \
  -H "X-API-Key: gr_test_yourkey" -H "Content-Type: application/json" \
  -d '{"chain":"hoodi","entry_point":"0x0000000071727de22e5e9d8baf0edac6f37da032",
       "user_operation":{"sender":"0x1111111111111111111111111111111111111111","nonce":"0x0",
         "factory":"0xfafafafafafafafafafafafafafafafafafafafa","factoryData":"0x","callData":"0x"},
       "hints":{"account_code_bytes":45}}'
```
Use `gas.verification_gas_limit`, `gas.call_gas_limit` and `gas.pre_verification_gas`. Deployments on Glamsterdam chains add state gas to the verification limit and raise `RESERVOIR_METERING_RISK`.

## 4. Errors
| Status | `error` | Meaning |
|---|---|---|
| 400 | `empty_creation` | Contract creation without init code |
| 401 | `missing_api_key` / `invalid_api_key` | Send a valid `X-API-Key` |
| 404 | `unknown_chain` | See `GET /v1/chains` |
| 422 | validation / `execution_reverted` | Bad input, or the transaction reverts on every provider |
| 429 | `rate_limited` / `quota_exceeded` | Respect `Retry-After` |
| 503 | `providers_unavailable` / `no_providers` | No provider answered; `providers[]` explains why |

Every response carries `X-Request-ID`; quote it in support requests. Full schema: [`docs/api/openapi.json`](../api/openapi.json). Flag reference: [risk-flags.md](risk-flags.md).
