# Risk flag reference

Flag codes are a stable public contract: they are never renamed or removed. Severity drives `risk_level` (the highest non-info severity; `low` if none) and `confidence` (1.0 − 0.30 per high − 0.15 per medium − 0.05 per low, − 0.10 if only one provider answered, floor 0.05).

| Code | Severity | When it fires | What to do |
|---|---|---|---|
| `HARDCODED_LIMIT_RISK` | high | The gas limit you sent in `transaction.gas` (or a UserOp gas field) is below the recommendation | Use `gas.recommended`; stop hardcoding limits such as 21,000 |
| `NEW_ACCOUNT_STATE_GAS` | medium | A value transfer creates a new account on a Glamsterdam chain (state gas 183,600) | Expected; budget 204,600 for a plain transfer to a fresh address |
| `LEGACY_ESTIMATOR` | medium | A provider returned execution gas only where state gas applies | Do not use that provider's raw `eth_estimateGas` after Glamsterdam |
| `FAILED_INTERNAL_CALL_RISK` | high | A provider or bundler reports the transaction / UserOp reverts in simulation | Inspect the call; it may be included and still fail |
| `RESERVOIR_METERING_RISK` | high | A UserOp creates state (deployment or new storage) on a Glamsterdam chain | Bundlers metering with `gasleft()` deltas cannot see reservoir state gas; verify bundler support |
| `PROVIDER_DIVERGENCE` | medium | Providers' execution estimates differ by more than 5% | The highest value was used; investigate the outlier |
| `PROVIDER_DEGRADED` | low | Some providers failed (or the recipient probe failed); result built from the rest | No action; persistent occurrences indicate a provider outage |
| `STATE_GAS_PROVISIONAL` | info | The chain's fork uses state-gas parameters not yet verified on a testnet | Treat state-gas amounts as provisional |
