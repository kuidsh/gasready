"""AC-1: gas model — intrinsic execution gas and EIP-8037 state gas."""

from __future__ import annotations

import pytest

from gasready.gas_model import (
    GLAMSTERDAM,
    PRAGUE,
    AccessListEntry,
    AccountState,
    calldata_tokens,
    get_fork,
    intrinsic_gas,
    predict_state_gas,
)

pytestmark = pytest.mark.ac("AC-1")

EMPTY = AccountState(nonce=0, balance=0, code_size=0)
EXISTING = AccountState(nonce=3, balance=10**18, code_size=0)


def _total(fork, to_account, value):  # type: ignore[no-untyped-def]
    exec_gas = intrinsic_gas(b"", is_create=False, fork=fork)
    state = predict_state_gas(fork=fork, to_account=to_account, value=value, is_create=False)
    return exec_gas + state.state_gas


def test_new_account_state_gas_matches_spec() -> None:
    assert GLAMSTERDAM.new_account_state_gas == 183_600


def test_new_account_transfer_on_glamsterdam_is_204600() -> None:
    assert _total(GLAMSTERDAM, EMPTY, 1) == 204_600


def test_existing_account_transfer_is_21000() -> None:
    assert _total(GLAMSTERDAM, EXISTING, 1) == 21_000


def test_new_account_transfer_before_glamsterdam_is_21000() -> None:
    assert _total(PRAGUE, EMPTY, 1) == 21_000


def test_zero_value_transfer_to_empty_account_creates_no_account() -> None:
    assert _total(GLAMSTERDAM, EMPTY, 0) == 21_000


def test_account_with_only_nonce_or_code_is_not_empty() -> None:
    assert not AccountState(nonce=1, balance=0, code_size=0).is_empty
    assert not AccountState(nonce=0, balance=0, code_size=10).is_empty
    assert EMPTY.is_empty


def test_calldata_tokens_and_costs() -> None:
    assert calldata_tokens(b"\x00\x01") == 5
    # standard 21000+4+16=21020 < floor 21000+5*10=21050
    assert intrinsic_gas(b"\x00\x01", is_create=False, fork=PRAGUE) == 21_050


def test_eip7623_floor_dominates_for_pure_data() -> None:
    data = b"\x01" * 100  # standard 22,600 ; floor 25,000
    assert intrinsic_gas(data, is_create=False, fork=PRAGUE) == 25_000


def test_standard_cost_dominates_for_creation() -> None:
    data = b"\x01" * 64  # 21000 + 1024 + 32000 + 2 words * 2 = 54,028 ; floor 23,560
    assert intrinsic_gas(data, is_create=True, fork=PRAGUE) == 54_028


def test_access_list_costs() -> None:
    entries = [AccessListEntry(address="0x" + "11" * 20, storage_keys=("0x01", "0x02"))]
    assert intrinsic_gas(b"", is_create=False, fork=PRAGUE, access_list=entries) == 27_200


def test_contract_creation_state_gas() -> None:
    pred = predict_state_gas(
        fork=GLAMSTERDAM, to_account=None, value=0, is_create=True, code_bytes=100
    )
    assert pred.new_accounts == 1
    assert pred.code_bytes == 100
    assert pred.state_gas == 183_600 + 100 * GLAMSTERDAM.code_byte_state_gas
    assert pred.reasons == ("contract_creation",)


def test_storage_slot_state_gas() -> None:
    pred = predict_state_gas(
        fork=GLAMSTERDAM, to_account=EXISTING, value=0, is_create=False, new_storage_slots=2
    )
    assert pred.state_gas == 2 * GLAMSTERDAM.storage_slot_state_gas
    assert pred.reasons == ("new_storage_slots",)


def test_no_state_gas_before_glamsterdam() -> None:
    pred = predict_state_gas(fork=PRAGUE, to_account=None, value=0, is_create=True, code_bytes=50)
    assert pred.state_gas == 0


def test_fork_lookup_and_provisional_labels() -> None:
    assert get_fork("glamsterdam") is GLAMSTERDAM
    assert GLAMSTERDAM.provisional is True
    assert PRAGUE.provisional is False
    with pytest.raises(ValueError, match="unknown fork"):
        get_fork("osaka-x")
