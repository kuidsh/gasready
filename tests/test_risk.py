"""AC-3: risk flags, confidence score and risk level."""

from __future__ import annotations

import pytest
from conftest import CONTRACT, NEW, OLD, SENDER, FakeNode
from test_engine import estimate, transfer

from gasready import risk
from gasready.engine import TxRequest
from gasready.risk import Flag, assess_estimate, reservoir_flag, score

pytestmark = pytest.mark.ac("AC-3")


def codes(assessment: risk.RiskAssessment) -> set[str]:
    return {f.code for f in assessment.flags}


def test_flag_codes_are_the_published_contract() -> None:
    assert risk.ALL_FLAG_CODES == (
        "HARDCODED_LIMIT_RISK",
        "NEW_ACCOUNT_STATE_GAS",
        "LEGACY_ESTIMATOR",
        "FAILED_INTERNAL_CALL_RISK",
        "RESERVOIR_METERING_RISK",
        "PROVIDER_DIVERGENCE",
        "PROVIDER_DEGRADED",
        "STATE_GAS_PROVISIONAL",
    )


def test_hardcoded_21000_to_new_account_is_high_risk() -> None:
    nodes = {"aware": FakeNode(estimate=204_600), "legacy": FakeNode(estimate=21_000)}
    a = assess_estimate(estimate(nodes, transfer(NEW, gas=21_000)))
    assert codes(a) == {
        "HARDCODED_LIMIT_RISK",
        "NEW_ACCOUNT_STATE_GAS",
        "LEGACY_ESTIMATOR",
        "STATE_GAS_PROVISIONAL",
    }
    limit = next(f for f in a.flags if f.code == "HARDCODED_LIMIT_RISK")
    assert limit.details["shortfall"] == 183_600
    assert a.risk_level == "high"
    assert a.confidence == pytest.approx(1.0 - 0.30 - 0.15 - 0.15)


def test_sufficient_client_gas_has_no_limit_flag() -> None:
    nodes = {"aware": FakeNode(estimate=204_600), "b": FakeNode(estimate=204_600)}
    a = assess_estimate(estimate(nodes, transfer(NEW, gas=250_000)))
    assert "HARDCODED_LIMIT_RISK" not in codes(a)
    assert "LEGACY_ESTIMATOR" not in codes(a)


def test_clean_mainnet_transfer_is_low_risk_full_confidence() -> None:
    nodes = {"a": FakeNode(estimate=21_000), "b": FakeNode(estimate=21_000)}
    a = assess_estimate(estimate(nodes, transfer(OLD, gas=21_000), chain="mainnet"))
    assert a.flags == ()
    assert a.confidence == 1.0
    assert a.risk_level == "low"


def test_single_provider_lowers_confidence_and_ambiguity_is_not_legacy() -> None:
    tx = TxRequest(sender=SENDER, to=None, data=b"\x60" * 10)
    a = assess_estimate(estimate({"a": FakeNode(estimate=90_000)}, tx))
    assert "LEGACY_ESTIMATOR" not in codes(a)
    assert a.confidence == pytest.approx(0.90)


def test_revert_on_one_provider_flags_failed_internal_call() -> None:
    nodes = {"r": FakeNode(mode="revert"), "ok": FakeNode(estimate=60_000)}
    a = assess_estimate(estimate(nodes, TxRequest(sender=SENDER, to=CONTRACT, data=b"\x01")))
    assert "FAILED_INTERNAL_CALL_RISK" in codes(a)
    assert "PROVIDER_DEGRADED" not in codes(a)
    assert a.risk_level == "high"


def test_divergence_above_threshold() -> None:
    nodes = {"a": FakeNode(estimate=100_000), "b": FakeNode(estimate=120_000)}
    res = estimate(nodes, TxRequest(sender=SENDER, to=CONTRACT, data=b"\x01"), chain="mainnet")
    a = assess_estimate(res, divergence_threshold_bps=500)
    div = next(f for f in a.flags if f.code == "PROVIDER_DIVERGENCE")
    assert div.details == {"min": 100_000, "max": 120_000, "spread_bps": 1_666}
    assert "PROVIDER_DIVERGENCE" not in codes(assess_estimate(res, divergence_threshold_bps=2_000))


def test_degraded_provider_and_probe_failure() -> None:
    nodes = {"down": FakeNode(mode="timeout"), "ok": FakeNode(estimate=21_000)}
    a = assess_estimate(estimate(nodes, transfer(OLD), chain="mainnet"))
    deg = next(f for f in a.flags if f.code == "PROVIDER_DEGRADED")
    assert deg.details == {"failed_providers": ["down"]}
    assert a.risk_level == "low"

    probe = {"p": FakeNode(mode="probe_fail", estimate=21_000)}
    b = assess_estimate(estimate(probe, transfer(OLD), chain="mainnet"))
    deg_b = next(f for f in b.flags if f.code == "PROVIDER_DEGRADED")
    assert deg_b.details["account_probe_failed"] is True


def test_score_floor_and_levels() -> None:
    many = [Flag("X", "high", "m")] * 5
    assert score(many, 2).confidence == 0.05
    assert score([Flag("X", "info", "m")], 2).risk_level == "low"
    assert score([Flag("X", "medium", "m"), Flag("Y", "low", "m")], 3).risk_level == "medium"


def test_reservoir_flag_shape() -> None:
    f = reservoir_flag(183_600)
    assert (f.code, f.severity, f.details) == (
        "RESERVOIR_METERING_RISK",
        "high",
        {"state_gas": 183_600},
    )
