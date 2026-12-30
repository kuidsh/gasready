# Load test: `POST /v1/estimate`

Tool: `ops/scripts/load_test.py`. RPC providers are simulated (no real network), and the app runs under uvicorn in a child process on 127.0.0.1. Each virtual client keeps its own keep-alive connection.

```bash
.venv/Scripts/python.exe ops/scripts/load_test.py                     # healthy + degraded, default budgets
.venv/Scripts/python.exe ops/scripts/load_test.py --scenario healthy --concurrency 100 --requests 3000
.venv/Scripts/python.exe ops/scripts/load_test.py --in-process         # no server: app + engine only
.venv/Scripts/python.exe ops/scripts/load_test.py --json out.json      # machine-readable results
```

When to run it: before a release, and after changes to `engine.py`, `rpc.py`, `audit.py` or middleware. It is not part of `run_gates.py` because a full run takes about 45 s. Small in-process runs live in `tests/test_load_harness.py` (AC-2) and run with every pytest.

## Budgets (exit 1 if any is broken)

| Check | Default | Where it comes from |
|---|---|---|
| Every response 200 and the same gas as an unloaded request | 0 errors, 0 mismatches | Correctness under concurrency |
| Healthy p95 | ≤ 2,500 ms | p95 alert threshold in `plan.md` |
| Load overhead: loaded p95 − unloaded p95 | ≤ 250 ms | Owner-confirmed latency SLO (2026-12-17) |
| Degraded p95 (one provider stalled) | ≤ RPC timeout + latency + jitter + 250 ms | Estimates wait out the stalled provider; the account probe then falls back to the next provider |

## Baseline results: 2026-12-16

Machine: owner's Windows 11 dev box (22 logical CPUs), one uvicorn worker, Python 3.12. Simulated providers: 3, latency 100 ± 50 ms, RPC timeout 3 s.

| Scenario | Requests | Concurrency | req/s | p50 | p95 | p99 | max | Result |
|---|---|---|---|---|---|---|---|---|
| healthy, unloaded | 50 | 1 | 7 | 141 ms | 156 ms | 164 ms | 171 ms | all 200 |
| healthy | 2,000 | 50 | 294 | 167 ms | **216 ms** | 236 ms | 256 ms | PASS (overhead 59 ms) |
| healthy | 3,000 | 100 | 330 | 282 ms | 424 ms | 450 ms | 475 ms | overhead 266 ms > 250: saturated |
| healthy | 3,000 | 200 | 326 | 620 ms | 722 ms | 752 ms | 772 ms | saturated, still 0 errors |
| degraded, unloaded | 50 | 1 | 0.3 | 3,148 ms | 3,175 ms | 3,179 ms | 3,182 ms | all 200 + `PROVIDER_DEGRADED` |
| degraded | 500 | 50 | 16 | 3,146 ms | **3,214 ms** | 3,264 ms | 3,265 ms | PASS (budget 3,400 ms) |

What this shows:
- **Capacity:** one worker tops out at about **330 req/s**. It is CPU-bound in one Python process. Past that, latency grows through queueing; there are no errors and no wrong gas. A team key is capped at 50 req/s, so one worker serves about six team keys at full rate. To scale, add workers or Lambda concurrency.
- **Fan-out is parallel:** unloaded latency is about one provider round trip (≈ 150 ms), not the sum of six calls.
- **One stalled provider slows every request to about the RPC timeout (3.15 s).** Requests still succeed, but this is above the 2.5 s p95 alert, so the alert fires during any single-provider stall. **Decision (2026-12-17):** keep the 3 s timeout and treat that alert as the incident signal. Then remove or replace the stalled provider (runbook in `plan.md`).
- Measured server-side (audit `latency_ms`), app time under load is p95 ≈ 156 ms. The rest is HTTP and queueing.

## Lessons

- Don't share one httpx connection pool across many concurrent tasks in a load generator. In the first runs, requests waited up to 5 s in the client before being sent. That showed a false p95 of 1.5–2 s while server-side latency was 156 ms. Compare client latency with the audit log's `latency_ms` before blaming the service.
- `GASREADY_RPC_TIMEOUT_S` used to be httpx's per-phase timeout. It is now one overall deadline per call (see CHANGELOG, Fixed), so a stalled provider costs at most the timeout.
