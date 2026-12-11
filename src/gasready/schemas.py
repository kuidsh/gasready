"""Public API contract (Pydantic v2). Additive changes only."""

from __future__ import annotations

import re
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field

_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
_HEX = re.compile(r"^0x([0-9a-fA-F]{2})*$")


def _quantity(value: Any) -> Any:
    """Accept non-negative ints, decimal strings and 0x-hex strings."""
    if isinstance(value, bool):
        raise ValueError("quantity must be an integer or hex string")
    if isinstance(value, str):
        text = value.strip()
        if text.lower().startswith("0x"):
            if len(text) == 2:
                raise ValueError("empty hex quantity")
            return int(text, 16)
        if text.isdigit():
            return int(text)
        raise ValueError("quantity must be an integer or hex string")
    return value


def _non_negative(value: int) -> int:
    if value < 0:
        raise ValueError("quantity must be non-negative")
    return value


def _address(value: str) -> str:
    if not _ADDRESS.match(value):
        raise ValueError("address must be 0x followed by 40 hex characters")
    return value.lower()


def _hex_data(value: str) -> str:
    if not _HEX.match(value):
        raise ValueError("data must be 0x-prefixed, even-length hex")
    return value.lower()


Quantity = Annotated[
    int,
    BeforeValidator(_quantity),
    AfterValidator(_non_negative),
    Field(description="Non-negative integer, decimal string or 0x-hex string"),
]
Address = Annotated[str, AfterValidator(_address), Field(examples=["0x" + "11" * 20])]
HexData = Annotated[str, AfterValidator(_hex_data)]


class AccessListItem(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    address: Address
    storage_keys: list[str] = Field(default_factory=list, alias="storageKeys")


class Transaction(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")

    from_: Address = Field(alias="from")
    to: Address | None = Field(default=None, description="Omit for contract creation")
    value: Quantity = 0
    data: HexData = "0x"
    gas: Quantity | None = Field(
        default=None, description="The gas limit you plan to use; enables HARDCODED_LIMIT_RISK"
    )
    access_list: list[AccessListItem] = Field(default_factory=list, alias="accessList")


class EstimateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chain: str = Field(examples=["hoodi"])
    transaction: Transaction


class GasBreakdown(BaseModel):
    recommended: int = Field(description="Gas limit to use: execution + state + buffer")
    execution: int
    state: int
    buffer: int
    intrinsic: int


class StateDetail(BaseModel):
    new_accounts: int
    code_bytes: int
    storage_slots: int
    reasons: list[str]


class FlagOut(BaseModel):
    code: str
    severity: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ProviderOut(BaseModel):
    name: str
    ok: bool
    latency_ms: float
    estimate: int | None = None
    execution: int | None = None
    includes_state_gas: bool | None = None
    error_kind: str | None = None
    error: str | None = None


class ModelInfo(BaseModel):
    version: str
    fork: str
    provisional: bool


class EstimateResponse(BaseModel):
    request_id: str
    chain: str
    chain_id: int
    gas: GasBreakdown
    state_detail: StateDetail
    confidence: float
    risk_level: str
    flags: list[FlagOut]
    providers: list[ProviderOut]
    model: ModelInfo
    notes: list[str] = Field(default_factory=list)


class ErrorResponse(BaseModel):
    request_id: str
    error: str
    detail: str
    providers: list[ProviderOut] = Field(default_factory=list)


def _hex_quantity(value: Any) -> str:
    parsed = _quantity(value)
    if not isinstance(parsed, int):
        raise ValueError("quantity must be an integer or hex string")
    return hex(_non_negative(parsed))


HexQuantity = Annotated[
    str,
    BeforeValidator(_hex_quantity),
    Field(description="Integer or 0x-hex quantity; normalised to 0x-hex"),
]


class UserOperation(BaseModel):
    """ERC-4337 UserOperation (v0.7 unpacked RPC form; v0.6 ``initCode`` also accepted)."""

    model_config = ConfigDict(extra="forbid")

    sender: Address
    nonce: HexQuantity
    factory: Address | None = None
    factoryData: HexData | None = None
    initCode: HexData | None = None
    callData: HexData
    callGasLimit: HexQuantity | None = None
    verificationGasLimit: HexQuantity | None = None
    preVerificationGas: HexQuantity | None = None
    maxFeePerGas: HexQuantity | None = None
    maxPriorityFeePerGas: HexQuantity | None = None
    paymaster: Address | None = None
    paymasterVerificationGasLimit: HexQuantity | None = None
    paymasterPostOpGasLimit: HexQuantity | None = None
    paymasterData: HexData | None = None
    signature: HexData = "0x"


class UserOpHints(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_code_bytes: int | None = Field(default=None, ge=0, le=24_576)
    new_storage_slots: int = Field(default=0, ge=0, le=10_000)


class UserOpEstimateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chain: str
    entry_point: Address
    user_operation: UserOperation
    hints: UserOpHints = Field(default_factory=UserOpHints)


class UserOpGas(BaseModel):
    pre_verification_gas: int
    verification_gas_limit: int
    call_gas_limit: int
    paymaster_verification_gas_limit: int | None = None
    paymaster_post_op_gas_limit: int | None = None
    state_gas: int
    total: int


class BundlerOut(ProviderOut):
    gas: dict[str, int] = Field(default_factory=dict)


class UserOpEstimateResponse(BaseModel):
    request_id: str
    chain: str
    chain_id: int
    entry_point: str
    deploys_account: bool
    gas: UserOpGas
    bundler_estimate: dict[str, int]
    state_detail: StateDetail
    confidence: float
    risk_level: str
    flags: list[FlagOut]
    bundlers: list[BundlerOut]
    model: ModelInfo
    notes: list[str] = Field(default_factory=list)


class HealthResponse(BaseModel):
    status: str
    version: str
    model_version: str


class ChainOut(BaseModel):
    key: str
    chain_id: int
    fork: str
    state_gas: bool
    provisional: bool
    providers: int = Field(description="Number of configured RPC providers (URLs never exposed)")
    bundlers: int
