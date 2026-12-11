"""Pure gas math: intrinsic execution gas and EIP-8037 state-gas prediction.

All amounts are ``int``. No I/O here.

Parameter provenance
--------------------
* Execution-side constants (21,000 base, 4/16 calldata, EIP-7623 floor of 10 per
  token, 32,000 creation, EIP-3860 initcode word cost, EIP-2930 access lists) are
  current mainnet (Prague) rules.
* State gas (Glamsterdam, EIP-8037): the new-account total of 183,600 comes from the
  business spec §1 (new-account transfer ≈ 204,600 = 21,000 + 183,600), expressed as
  120 state bytes x 1,530 gas per state byte. Storage-slot and code-byte sizes are
  **provisional** (SETUP_REQUIREMENTS C-1) and every Glamsterdam response carries the
  ``STATE_GAS_PROVISIONAL`` flag until they are verified on a testnet.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

MODEL_VERSION = "2026-12-10.glamsterdam-provisional.1"


@dataclass(frozen=True)
class ForkParams:
    """Gas parameters for one fork."""

    name: str
    state_gas_enabled: bool
    provisional: bool
    tx_base_gas: int = 21_000
    calldata_zero_byte_gas: int = 4
    calldata_nonzero_byte_gas: int = 16
    calldata_floor_gas_per_token: int = 10
    create_gas: int = 32_000
    initcode_word_gas: int = 2
    access_list_address_gas: int = 2_400
    access_list_storage_key_gas: int = 1_900
    cost_per_state_byte: int = 1_530
    new_account_state_bytes: int = 120
    storage_slot_state_bytes: int = 64
    code_byte_state_bytes: int = 1

    @property
    def new_account_state_gas(self) -> int:
        return self.new_account_state_bytes * self.cost_per_state_byte

    @property
    def storage_slot_state_gas(self) -> int:
        return self.storage_slot_state_bytes * self.cost_per_state_byte

    @property
    def code_byte_state_gas(self) -> int:
        return self.code_byte_state_bytes * self.cost_per_state_byte


PRAGUE = ForkParams(name="prague", state_gas_enabled=False, provisional=False)
GLAMSTERDAM = ForkParams(name="glamsterdam", state_gas_enabled=True, provisional=True)

FORKS: dict[str, ForkParams] = {f.name: f for f in (PRAGUE, GLAMSTERDAM)}


def get_fork(name: str) -> ForkParams:
    try:
        return FORKS[name]
    except KeyError:
        raise ValueError(f"unknown fork {name!r}; known: {sorted(FORKS)}") from None


@dataclass(frozen=True)
class AccessListEntry:
    address: str
    storage_keys: tuple[str, ...] = ()


@dataclass(frozen=True)
class AccountState:
    """On-chain state of an account, as read through JSON-RPC."""

    nonce: int
    balance: int
    code_size: int

    @property
    def is_empty(self) -> bool:
        """EIP-161 emptiness: no nonce, no balance, no code."""
        return self.nonce == 0 and self.balance == 0 and self.code_size == 0


def calldata_tokens(data: bytes) -> int:
    """EIP-7623 tokens: zero bytes count 1, non-zero bytes count 4."""
    zeros = data.count(0)
    return zeros + 4 * (len(data) - zeros)


def intrinsic_gas(
    data: bytes,
    *,
    is_create: bool,
    fork: ForkParams,
    access_list: Sequence[AccessListEntry] = (),
) -> int:
    """Minimum execution gas a transaction needs before any EVM execution.

    Returns ``max(standard intrinsic cost, EIP-7623 calldata floor)``.
    """
    zeros = data.count(0)
    nonzeros = len(data) - zeros
    standard = (
        fork.tx_base_gas
        + zeros * fork.calldata_zero_byte_gas
        + nonzeros * fork.calldata_nonzero_byte_gas
    )
    if is_create:
        words = (len(data) + 31) // 32
        standard += fork.create_gas + words * fork.initcode_word_gas
    for entry in access_list:
        standard += fork.access_list_address_gas
        standard += len(entry.storage_keys) * fork.access_list_storage_key_gas
    floor = fork.tx_base_gas + calldata_tokens(data) * fork.calldata_floor_gas_per_token
    return max(standard, floor)


@dataclass(frozen=True)
class StateGasPrediction:
    """Predicted EIP-8037 state gas and what it is made of."""

    state_gas: int = 0
    new_accounts: int = 0
    code_bytes: int = 0
    storage_slots: int = 0
    reasons: tuple[str, ...] = field(default_factory=tuple)


def predict_state_gas(
    *,
    fork: ForkParams,
    to_account: AccountState | None,
    value: int,
    is_create: bool,
    code_bytes: int = 0,
    new_storage_slots: int = 0,
) -> StateGasPrediction:
    """Predict state gas for the state a transaction is known to create.

    * Value transfer (> 0) to an EIP-161-empty account creates one account.
      A zero-value transfer to an empty account creates nothing.
    * Contract creation creates one account plus ``code_bytes`` of code.
    * ``new_storage_slots`` is only known for some callers (e.g. UserOps); it is 0
      for plain calls, whose storage writes cannot be predicted without tracing.
    """
    if not fork.state_gas_enabled:
        return StateGasPrediction()
    new_accounts = 0
    reasons: list[str] = []
    if is_create:
        new_accounts = 1
        reasons.append("contract_creation")
    elif to_account is not None and to_account.is_empty and value > 0:
        new_accounts = 1
        reasons.append("new_account_transfer")
    if new_storage_slots:
        reasons.append("new_storage_slots")
    code = code_bytes if is_create else 0
    state_gas = (
        new_accounts * fork.new_account_state_gas
        + code * fork.code_byte_state_gas
        + new_storage_slots * fork.storage_slot_state_gas
    )
    return StateGasPrediction(
        state_gas=state_gas,
        new_accounts=new_accounts,
        code_bytes=code,
        storage_slots=new_storage_slots,
        reasons=tuple(reasons),
    )
