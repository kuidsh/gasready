# Monitoring plan (pre-launch checklist §7.1)

| Signal | Source | Alert threshold | Channel |
|---|---|---|---|
| 5xx rate | CloudWatch API Gateway metrics | > 2% over 5 min | Discord/Telegram webhook |
| Provider failure rate | audit log `providers[].ok == false` | > 20% for one provider over 10 min | Discord/Telegram |
| `PROVIDER_DIVERGENCE` rate | audit log flags | > 10% of requests over 1 h | Discord/Telegram |
| p95 latency | CloudWatch | > 2.5 s | Discord/Telegram |
| Underestimation reports | support channel | any | manual triage |

Status page: TBD.

## Runbook: stalled or failing RPC provider (ADR-0004)

Symptoms: the p95 latency alert fires at about the RPC timeout (≈ 3.15 s with the 3 s default), and/or the provider-failure alert fires. Responses still return 200 with `PROVIDER_DEGRADED`.

1. **Identify:** run `python ops/scripts/provider_health.py --since-minutes 15 --log <audit log>`. It prints per-provider failure and timeout rates and p95. A provider marked `STALLED` or `FAILING` gets an `ACTION:` line with its env var (`GASREADY_RPC_<CHAIN>_<PROVIDER>`, or `GASREADY_BUNDLER_...` for bundlers).
2. **Act:** unset that env var, or point it at a backup provider, in the secret store, then redeploy. Keep at least 2 providers per chain; if only 1 would remain, add the backup first.
3. **Verify:** p95 is back to normal (about 0.2 s), `PROVIDER_DEGRADED` has stopped, and `provider_health.py` shows all `ok`.
4. **Restore:** once the provider's status page shows it is resolved, re-enable it and watch one alert window.
5. **Record:** a changelog or postmortem entry with provider, chain, start and end times.

Load test and capacity baseline: `load-test.md` (one worker ≈ 330 req/s; one stalled provider puts every request at ≈ the RPC timeout, see SETUP_REQUIREMENTS I-9).
