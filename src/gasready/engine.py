"""Multi-provider estimation engine (see planning/architecture/overview.md)."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

import httpx

from gasready.config import ChainConfig, ProviderConfig, Settings
from gasready.gas_model import (
    AccessListEntry,
    AccountState,
    ForkParams,
    StateGasPrediction,
    intrinsic_gas,
    predict_state_gas,
)
from gasready.rpc import JsonRpcClient, ProviderFailure, RpcError, parse_quantity, to_quantity


class UnknownChain(Exception):
    """The requested chain is not configured."""


class NoProvidersConfigured(Exception):
    """The chain exists but has no provider URLs configured."""


class AllProvidersFailed(Exception):
    """No provider returned a usable estimate."""

    def __init__(self, results: list[ProviderResult]) -> None:
        super().__init__("all providers failed")
        self.results = results

    @property
    def all_reverted(self) -> bool:
        return bool(self.results) and all(r.error_kind == "revert" for r in self.results)


@dataclass(frozen=True)
class TxRequest:
    sender: str
    to: str | None
    value: int = 0
    data: bytes = b""
    gas: int | None = None
    access_list: tuple[AccessListEntry, ...] = ()

    @property
    def is_create(self) -> bool:
        return self.to is None

    def to_rpc(self) -> dict[str, object]:
        tx: dict[str, object] = {
            "from": self.sender,
            "value": to_quantity(self.value),
            "data": "0x" + self.data.hex(),
        }
        if self.to is not None:
            tx["to"] = self.to
        if self.access_list:
            tx["accessList"] = [
                {"address": e.address, "storageKeys": list(e.storage_keys)}
                for e in self.access_list
            ]
        return tx


@dataclass
class ProviderResult:
    provider: str
    ok: bool
    latency_ms: float
    estimate: int | None = None
    execution: int | None = None
    includes_state_gas: bool | None = None
    error_kind: str | None = None
    error: str | None = None


@dataclass
class EstimateResult:
    chain: ChainConfig
    fork: ForkParams
    intrinsic: int
    execution_gas: int
    state: StateGasPrediction
    buffer: int
    recommended: int
    providers: list[ProviderResult]
    to_account: AccountState | None
    account_probe_failed: bool
    client_gas: int | None
    is_contract_interaction: bool
    notes: list[str] = field(default_factory=list)


def _ms(start: float) -> float:
    return round((time.perf_counter() - start) * 1000, 2)


async def timed_call(
    client: JsonRpcClient, method: str, params: list[object]
) -> tuple[ProviderResult, object]:
    """Call one provider and capture the outcome as a ProviderResult (never raises)."""
    start = time.perf_counter()
    name = client.provider.name
    try:
        result = await client.call(method, params)
    except RpcError as exc:
        kind = "revert" if exc.is_revert else "rpc"
        return ProviderResult(name, False, _ms(start), error_kind=kind, error=exc.message), None
    except ProviderFailure as exc:
        return ProviderResult(name, False, _ms(start), error_kind=exc.kind, error=exc.detail), None
    return ProviderResult(name, True, _ms(start)), result


class EstimationEngine:
    def __init__(self, settings: Settings, http: httpx.AsyncClient) -> None:
        self.settings = settings
        self.http = http

    def chain(self, key: str) -> ChainConfig:
        try:
            return self.settings.chains[key]
        except KeyError:
            raise UnknownChain(key) from None

    def clients(self, providers: tuple[ProviderConfig, ...]) -> list[JsonRpcClient]:
        return [JsonRpcClient(p, self.http, self.settings.rpc_timeout_s) for p in providers]

    async def _estimate_one(self, client: JsonRpcClient, tx: TxRequest) -> ProviderResult:
        res, raw = await timed_call(client, "eth_estimateGas", [tx.to_rpc(), "latest"])
        if res.ok:
            try:
                res.estimate = parse_quantity(raw)
            except ValueError as exc:
                res.ok, res.error_kind, res.error = False, "invalid", str(exc)
        return res

    async def probe_account(
        self, clients: list[JsonRpcClient], address: str
    ) -> AccountState | None:
        """Read nonce/balance/code, falling back across providers in order."""
        for client in clients:
            try:
                nonce, balance, code = await asyncio.gather(
                    client.call("eth_getTransactionCount", [address, "latest"]),
                    client.call("eth_getBalance", [address, "latest"]),
                    client.call("eth_getCode", [address, "latest"]),
                )
                code_hex = str(code)[2:] if str(code).startswith("0x") else ""
                return AccountState(
                    nonce=parse_quantity(nonce),
                    balance=parse_quantity(balance),
                    code_size=len(code_hex) // 2,
                )
            except (RpcError, ProviderFailure, ValueError):
                continue
        return None

    async def estimate(self, chain_key: str, tx: TxRequest) -> EstimateResult:
        chain = self.chain(chain_key)
        if not chain.providers:
            raise NoProvidersConfigured(chain_key)
        fork = chain.fork_params
        clients = self.clients(chain.providers)

        probe = self.probe_account(clients, tx.to) if tx.to is not None else _none()
        estimates = asyncio.gather(*(self._estimate_one(c, tx) for c in clients))
        provider_results, to_account = await asyncio.gather(estimates, probe)
        ok = [r for r in provider_results if r.ok and r.estimate is not None]
        if not ok:
            raise AllProvidersFailed(provider_results)

        account_probe_failed = tx.to is not None and to_account is None
        assumed = to_account
        if account_probe_failed and tx.value > 0:
            # Unknown recipient state: assume empty (conservative, never under-estimates).
            assumed = AccountState(nonce=0, balance=0, code_size=0)

        intrinsic = intrinsic_gas(
            tx.data, is_create=tx.is_create, fork=fork, access_list=tx.access_list
        )
        state = predict_state_gas(
            fork=fork,
            to_account=assumed,
            value=tx.value,
            is_create=tx.is_create,
            code_bytes=len(tx.data) if tx.is_create else 0,
        )
        recipient_has_code = assumed is not None and assumed.code_size > 0
        is_contract = tx.is_create or bool(tx.data) or recipient_has_code
        plain_transfer = not is_contract and not account_probe_failed

        _classify(ok, state.state_gas, intrinsic, plain_transfer)
        execution_gas = max([intrinsic, *(r.execution or 0 for r in ok)])
        buffer = execution_gas * self.settings.buffer_bps // 10_000 if is_contract else 0
        notes = []
        if account_probe_failed:
            notes.append("recipient state unknown; assumed empty for value transfers")
        return EstimateResult(
            chain=chain,
            fork=fork,
            intrinsic=intrinsic,
            execution_gas=execution_gas,
            state=state,
            buffer=buffer,
            recommended=execution_gas + state.state_gas + buffer,
            providers=provider_results,
            to_account=to_account,
            account_probe_failed=account_probe_failed,
            client_gas=tx.gas,
            is_contract_interaction=is_contract,
            notes=notes,
        )


async def _none() -> None:
    return None


def _classify(
    ok: list[ProviderResult], state_gas: int, intrinsic: int, plain_transfer: bool
) -> None:
    """Decide per provider whether its estimate already includes state gas.

    * No state gas predicted → ``includes_state_gas`` is None; execution = estimate.
    * Plain EOA transfer → execution is exactly ``intrinsic``, so an estimate of at
      least ``intrinsic + state_gas`` includes state gas.
    * Otherwise an estimate at least ``state_gas`` above the lowest estimate includes
      state gas; the rest are treated as execution-only (unknown when only one
      provider answered). Treating an ambiguous value as execution-only can only
      over-estimate, never under-estimate.
    """
    lowest = min(r.estimate or 0 for r in ok)
    for r in ok:
        est = r.estimate or 0
        if state_gas == 0:
            r.includes_state_gas, r.execution = None, est
        elif plain_transfer:
            r.includes_state_gas = est >= intrinsic + state_gas
            r.execution = est - state_gas if r.includes_state_gas else est
        elif len(ok) > 1 and est - lowest >= state_gas:
            r.includes_state_gas, r.execution = True, est - state_gas
        else:
            r.includes_state_gas = False if len(ok) > 1 else None
            r.execution = est
