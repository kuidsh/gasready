# Changelog

All notable changes to GasReady. Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]
### Added
- Project scaffold and quality gates.
- `POST /v1/estimate`: recommended gas covering execution + EIP-8037 state gas, breakdown, 8 risk flags, confidence, risk level, per-provider comparison (parallel multi-RPC with fallback).
- `POST /v1/estimate/userop`: ERC-4337 estimates from bundlers with Glamsterdam deployment/storage state gas and `RESERVOIR_METERING_RISK`.
- API-key auth (SHA-256 hashes), per-tier rate limits and monthly quotas (in-memory).
- Audit log of every estimate request (JSONL sink).
- `GET /healthz`, `GET /v1/chains`, OpenAPI document, quickstart and risk-flag reference.
- OpenAPI breaking-change check (`ops/scripts/check_openapi_compat.py`), run by the gate runner and in CI on pull requests.
- Load test for `POST /v1/estimate` (`ops/scripts/load_test.py`): simulated providers, healthy and stalled-provider scenarios, p95 and overhead budgets. Baseline in `ops/monitoring/load-test.md`.
- `ops/scripts/provider_health.py`: per-provider failure/timeout rates and p95 from the audit log, naming the env var to change; stalled-provider runbook in `ops/monitoring/plan.md`.
- Project landing page (`docs/index.html`, served by GitHub Pages) with a live comparison of public testnet nodes.
- MIT license; `.env.example` now uses free public Hoodi nodes.

### Fixed
- Quickstart: `.env` was never loaded; the documented command now passes `--env-file .env`.
- `GASREADY_RPC_TIMEOUT_S` is now one overall deadline per provider call. It used to be httpx's per-phase timeout, so a stalled or trickling provider could hold a request far longer.
