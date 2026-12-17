"""Minimal async JSON-RPC 2.0 client over httpx."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from gasready.config import ProviderConfig

REVERT_CODES = {3}


class RpcError(Exception):
    """The provider answered with a JSON-RPC error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"rpc error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data

    @property
    def is_revert(self) -> bool:
        return self.code in REVERT_CODES or "revert" in self.message.lower()


class ProviderFailure(Exception):
    """The provider could not be reached or returned something unusable."""

    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail


def parse_quantity(value: Any) -> int:
    """Parse a JSON-RPC hex quantity (``"0x5208"``) into an int."""
    if not isinstance(value, str) or not value.startswith("0x") or len(value) < 3:
        raise ValueError(f"not a hex quantity: {value!r}")
    return int(value, 16)


def to_quantity(value: int) -> str:
    if value < 0:
        raise ValueError("quantities are non-negative")
    return hex(value)


class JsonRpcClient:
    """Calls one provider. Never logs the URL (it may embed an API key).

    ``timeout_s`` is one overall deadline per call. httpx's own ``timeout`` applies to
    each phase (connect / write / read chunk / pool) separately, so a stalled or
    trickling provider could otherwise exceed it many times over.
    """

    def __init__(self, provider: ProviderConfig, http: httpx.AsyncClient, timeout_s: float):
        self.provider = provider
        self._http = http
        self._timeout = timeout_s

    async def call(self, method: str, params: list[Any]) -> Any:
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        try:
            async with asyncio.timeout(self._timeout):
                resp = await self._http.post(self.provider.url, json=payload, timeout=self._timeout)
        except (httpx.TimeoutException, TimeoutError):
            raise ProviderFailure("timeout", f"{method} timed out") from None
        except httpx.HTTPError as exc:
            raise ProviderFailure("http", f"{method}: {type(exc).__name__}") from None
        if resp.status_code != 200:
            raise ProviderFailure("http", f"{method}: HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError:
            raise ProviderFailure("invalid", f"{method}: non-JSON response") from None
        if not isinstance(body, dict):
            raise ProviderFailure("invalid", f"{method}: response is not an object")
        if body.get("error") is not None:
            err = body["error"]
            if not isinstance(err, dict):
                raise ProviderFailure("invalid", f"{method}: malformed error")
            raise RpcError(int(err.get("code", 0)), str(err.get("message", "")), err.get("data"))
        if "result" not in body:
            raise ProviderFailure("invalid", f"{method}: missing result")
        return body["result"]
