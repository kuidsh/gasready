"""Risk flags, confidence score and risk level. Pure functions only.

Flag codes are a public contract: never rename or remove one (additive changes only).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from gasready.engine import EstimateResult

HARDCODED_LIMIT_RISK = "HARDCODED_LIMIT_RISK"
NEW_ACCOUNT_STATE_GAS = "NEW_ACCOUNT_STATE_GAS"
LEGACY_ESTIMATOR = "LEGACY_ESTIMATOR"
FAILED_INTERNAL_CALL_RISK = "FAILED_INTERNAL_CALL_RISK"
RESERVOIR_METERING_RISK = "RESERVOIR_METERING_RISK"
PROVIDER_DIVERGENCE = "PROVIDER_DIVERGENCE"
PROVIDER_DEGRADED = "PROVIDER_DEGRADED"
STATE_GAS_PROVISIONAL = "STATE_GAS_PROVISIONAL"

ALL_FLAG_CODES: tuple[str, ...] = (
    HARDCODED_LIMIT_RISK,
    NEW_ACCOUNT_STATE_GAS,
    LEGACY_ESTIMATOR,
    FAILED_INTERNAL_CALL_RISK,
    RESERVOIR_METERING_RISK,
    PROVIDER_DIVERGENCE,
    PROVIDER_DEGRADED,
    STATE_GAS_PROVISIONAL,
)

SEVERITY_ORDER = ("info", "low", "medium", "high")
SEVERITY_PENALTY = {"info": 0.0, "low": 0.05, "medium": 0.15, "high": 0.30}
SINGLE_PROVIDER_PENALTY = 0.10
MIN_CONFIDENCE = 0.05


@dataclass(frozen=True)
class Flag:
    code: str
    severity: str
    message: str
    details: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class RiskAssessment:
    flags: tuple[Flag, ...]
    confidence: float
    risk_level: str


def score(flags: Iterable[Flag], ok_providers: int) -> RiskAssessment:
    """Confidence = 1 - severity penalties (- 0.10 if one provider), floored at 0.05."""
    flag_tuple = tuple(flags)
    confidence = 1.0 - sum(SEVERITY_PENALTY[f.severity] for f in flag_tuple)
    if ok_providers <= 1:
        confidence -= SINGLE_PROVIDER_PENALTY
    confidence = round(max(MIN_CONFIDENCE, min(1.0, confidence)), 2)
    ranked = [SEVERITY_ORDER.index(f.severity) for f in flag_tuple if f.severity != "info"]
    level = SEVERITY_ORDER[max(ranked)] if ranked else "low"
    return RiskAssessment(flags=flag_tuple, confidence=confidence, risk_level=level)


def hardcoded_limit_flag(client_gas: int | None, recommended: int) -> Flag | None:
    if client_gas is None or client_gas >= recommended:
        return None
    return Flag(
        HARDCODED_LIMIT_RISK,
        "high",
        f"Planned gas limit {client_gas} is below the recommended {recommended}; "
        "the transaction would be included but run out of gas.",
        {
            "client_gas": client_gas,
            "recommended": recommended,
            "shortfall": recommended - client_gas,
        },
    )


def provisional_flag() -> Flag:
    return Flag(
        STATE_GAS_PROVISIONAL,
        "info",
        "State-gas parameters for this fork are provisional until verified on a testnet.",
    )


def reservoir_flag(state_gas: int) -> Flag:
    return Flag(
        RESERVOIR_METERING_RISK,
        "high",
        "This UserOperation creates state; bundlers that meter with gasleft() deltas cannot "
        "see state gas drawn from the reservoir and may undercharge or fail the bundle.",
        {"state_gas": state_gas},
    )


def degraded_flag(failed: list[str], account_probe_failed: bool = False) -> Flag | None:
    if not failed and not account_probe_failed:
        return None
    details: dict[str, object] = {"failed_providers": failed}
    if account_probe_failed:
        details["account_probe_failed"] = True
    return Flag(
        PROVIDER_DEGRADED,
        "low",
        "Some providers failed; the result was built from the remaining ones.",
        details,
    )


def assess_estimate(res: EstimateResult, divergence_threshold_bps: int = 500) -> RiskAssessment:
    flags: list[Flag] = []
    ok = [p for p in res.providers if p.ok]

    limit = hardcoded_limit_flag(res.client_gas, res.recommended)
    if limit:
        flags.append(limit)

    if "new_account_transfer" in res.state.reasons:
        flags.append(
            Flag(
                NEW_ACCOUNT_STATE_GAS,
                "medium",
                "The recipient is an empty account; this transfer creates it and pays "
                f"{res.state.state_gas} state gas on top of execution gas.",
                {"state_gas": res.state.state_gas},
            )
        )

    some_aware = any(p.includes_state_gas is True for p in ok)
    definitive = (not res.is_contract_interaction and not res.account_probe_failed) or some_aware
    legacy = [p.provider for p in ok if p.includes_state_gas is False]
    if legacy and definitive:
        flags.append(
            Flag(
                LEGACY_ESTIMATOR,
                "medium",
                "These providers returned execution gas only and would under-estimate.",
                {"providers": legacy},
            )
        )

    reverted = [p.provider for p in res.providers if p.error_kind == "revert"]
    if reverted:
        flags.append(
            Flag(
                FAILED_INTERNAL_CALL_RISK,
                "high",
                "At least one provider reports the transaction reverts during simulation.",
                {"providers": reverted},
            )
        )

    executions = [p.execution for p in ok if p.execution is not None]
    if len(executions) >= 2:
        high, low = max(executions), min(executions)
        spread_bps = (high - low) * 10_000 // high if high else 0
        if spread_bps > divergence_threshold_bps:
            flags.append(
                Flag(
                    PROVIDER_DIVERGENCE,
                    "medium",
                    "Providers disagree on execution gas; the highest value was used.",
                    {"min": low, "max": high, "spread_bps": spread_bps},
                )
            )

    failed = [p.provider for p in res.providers if not p.ok and p.error_kind != "revert"]
    degraded = degraded_flag(failed, res.account_probe_failed)
    if degraded:
        flags.append(degraded)

    if res.fork.provisional:
        flags.append(provisional_flag())

    return score(flags, len(ok))
