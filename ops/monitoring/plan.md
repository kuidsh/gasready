# Monitoring plan (pre-launch checklist §7.1)

| Signal | Source | Alert threshold | Channel |
|---|---|---|---|
| 5xx rate | CloudWatch API Gateway metrics | > 2% over 5 min | Discord/Telegram webhook |
| Provider failure rate | audit log `providers[].ok == false` | > 20% for one provider over 10 min | Discord/Telegram |
| `PROVIDER_DIVERGENCE` rate | audit log flags | > 10% of requests over 1 h | Discord/Telegram |
| p95 latency | CloudWatch | > 2.5 s | Discord/Telegram |
| Underestimation reports | support channel | any | manual triage |

Status page: TBD (SETUP_REQUIREMENTS I-4).

Load test and capacity baseline: `load-test.md` (one worker ≈ 330 req/s; one stalled provider puts every request at ≈ the RPC timeout, see SETUP_REQUIREMENTS I-9).
