"""ERC-4337 UserOperation estimation over bundler JSON-RPC endpoints."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

from gasready.config import ChainConfig
from gasready.engine import (
    AllProvidersFailed,
    EstimationEngine,
    NoProvidersConfigured,
    ProviderResult,
    timed_call,
)
from gasready.gas_model import ForkParams, StateGasPrediction, predict_state_gas
from gasready.risk import FAILED_INTERNAL_CALL_RISK as _FAILED
from gasready.risk import (
    PROVIDER_DIVERGENCE,
    Flag,
    RiskAssessment,
    degraded_flag,
    hardcoded_limit_flag,
    provisional_flag,
    reservoir_flag,
    score,
)
from gasready.rpc import JsonRpcClient, parse_quantity

# Provisional: typical smart-account proxy runtime size (ERC-1967 proxy ~ 100-200 bytes).
DEFAULT_ACCOUNT_CODE_BYTES = 128

GAS_FIELDS = ("preVerificationGas", "verificationGasLimit", "callGasLimit")
OPTIONAL_FIELDS = ("paymasterVerificationGasLimit", "paymasterPostOpGasLimit")


@dataclass
class BundlerResult(ProviderResult):
    gas: dict[str, int] = field(default_factory=dict)


@dataclass
class UserOpResult:
    chain: ChainConfig
    fork: ForkParams
    entry_point: str
    deploys_account: bool
    bundler_gas: dict[str, int]
    recommended: dict[str, int]
    state: StateGasPrediction
    deploy_state_gas: int
    storage_state_gas: int
    total: int
    bundlers: list[BundlerResult]
    client_gas: dict[str, int]
    notes: list[str] = field(default_factory=list)


def deploys_account(userop: dict[str, Any]) -> bool:
    if userop.get("factory"):
        return True
    init_code = userop.get("initCode")
    return isinstance(init_code, str) and len(init_code) > 2


async def _estimate_on(client: JsonRpcClient, userop: dict[str, Any], ep: str) -> BundlerResult:
    res, raw = await timed_call(client, "eth_estimateUserOperationGas", [userop, ep])
    out = BundlerResult(**vars(res))
    if not out.ok:
        return out
    try:
        if not isinstance(raw, dict):
            raise ValueError("result is not an object")
        out.gas = {k: parse_quantity(raw[k]) for k in GAS_FIELDS}
        out.gas.update({k: parse_quantity(raw[k]) for k in OPTIONAL_FIELDS if raw.get(k)})
    except (KeyError, ValueError) as exc:
        out.ok, out.error_kind, out.error = False, "invalid", f"bad bundler result: {exc}"
    return out


def _with_state(values: list[int], state_gas: int) -> int:
    """Max execution-side value, then add state gas (conservative, like engine._classify)."""
    lowest = min(values)
    execution = [
        v - state_gas if state_gas and len(values) > 1 and v - lowest >= state_gas else v
        for v in values
    ]
    return max(execution) + state_gas


async def estimate_userop(
    engine: EstimationEngine,
    chain_key: str,
    userop: dict[str, Any],
    entry_point: str,
    *,
    account_code_bytes: int | None = None,
    new_storage_slots: int = 0,
) -> UserOpResult:
    chain = engine.chain(chain_key)
    if not chain.bundlers:
        raise NoProvidersConfigured(chain_key)
    fork = chain.fork_params
    clients = engine.clients(chain.bundlers)
    results = list(await asyncio.gather(*(_estimate_on(c, userop, entry_point) for c in clients)))
    ok = [r for r in results if r.ok]
    if not ok:
        raise AllProvidersFailed(list(results))

    deploys = deploys_account(userop)
    code_bytes = DEFAULT_ACCOUNT_CODE_BYTES if account_code_bytes is None else account_code_bytes
    deploy = predict_state_gas(
        fork=fork, to_account=None, value=0, is_create=deploys, code_bytes=code_bytes
    )
    deploy_state = deploy.state_gas if deploys else 0
    storage = predict_state_gas(
        fork=fork,
        to_account=None,
        value=0,
        is_create=False,
        new_storage_slots=new_storage_slots,
    )
    state = StateGasPrediction(
        state_gas=deploy_state + storage.state_gas,
        new_accounts=deploy.new_accounts if deploys else 0,
        code_bytes=deploy.code_bytes if deploys else 0,
        storage_slots=storage.storage_slots,
        reasons=(deploy.reasons if deploys else ()) + storage.reasons,
    )

    bundler_gas = {k: max(r.gas[k] for r in ok) for k in GAS_FIELDS}
    for k in OPTIONAL_FIELDS:
        vals = [r.gas[k] for r in ok if k in r.gas]
        if vals:
            bundler_gas[k] = max(vals)
    recommended = dict(bundler_gas)
    recommended["verificationGasLimit"] = _with_state(
        [r.gas["verificationGasLimit"] for r in ok], deploy_state
    )
    recommended["callGasLimit"] = _with_state(
        [r.gas["callGasLimit"] for r in ok], storage.state_gas
    )

    client_gas = {}
    for k in GAS_FIELDS:
        if isinstance(userop.get(k), str):
            try:
                client_gas[k] = parse_quantity(userop[k])
            except ValueError:
                continue
    notes = []
    if deploys and fork.state_gas_enabled and account_code_bytes is None:
        notes.append(
            f"account code size unknown; assumed {DEFAULT_ACCOUNT_CODE_BYTES} bytes (provisional)"
        )
    return UserOpResult(
        chain=chain,
        fork=fork,
        entry_point=entry_point,
        deploys_account=deploys,
        bundler_gas=bundler_gas,
        recommended=recommended,
        state=state,
        deploy_state_gas=deploy_state,
        storage_state_gas=storage.state_gas,
        total=sum(recommended.values()),
        bundlers=results,
        client_gas=client_gas,
        notes=notes,
    )


def assess_userop(res: UserOpResult, divergence_threshold_bps: int = 500) -> RiskAssessment:
    flags: list[Flag] = []
    for k, planned in res.client_gas.items():
        flag = hardcoded_limit_flag(planned, res.recommended[k])
        if flag:
            flags.append(Flag(flag.code, flag.severity, f"{k}: {flag.message}", flag.details))
    if res.state.state_gas > 0:
        flags.append(reservoir_flag(res.state.state_gas))
    ok = [b for b in res.bundlers if b.ok]
    reverted = [b.provider for b in res.bundlers if b.error_kind == "revert"]
    if reverted:
        flags.append(
            Flag(
                _FAILED,
                "high",
                "At least one bundler reports the UserOperation reverts in simulation.",
                {"providers": reverted},
            )
        )
    calls = [b.gas["callGasLimit"] for b in ok]
    if len(calls) >= 2 and max(calls):
        spread = (max(calls) - min(calls)) * 10_000 // max(calls)
        if spread > divergence_threshold_bps:
            flags.append(
                Flag(
                    PROVIDER_DIVERGENCE,
                    "medium",
                    "Bundlers disagree on callGasLimit; the highest value was used.",
                    {"min": min(calls), "max": max(calls), "spread_bps": spread},
                )
            )
    failed = [b.provider for b in res.bundlers if not b.ok and b.error_kind != "revert"]
    degraded = degraded_flag(failed)
    if degraded:
        flags.append(degraded)
    if res.fork.provisional:
        flags.append(provisional_flag())
    return score(flags, len(ok))
