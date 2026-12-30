"""Runtime configuration. Secrets (provider URLs, API key hashes) come only from env vars."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from gasready.gas_model import ForkParams, get_fork

DEFAULT_CHAINS_FILE = "config/chains.example.json"


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    url: str


@dataclass(frozen=True)
class ChainConfig:
    key: str
    chain_id: int
    fork: str
    providers: tuple[ProviderConfig, ...] = ()
    bundlers: tuple[ProviderConfig, ...] = ()

    @property
    def fork_params(self) -> ForkParams:
        return get_fork(self.fork)


@dataclass(frozen=True)
class Settings:
    chains: dict[str, ChainConfig]
    rpc_timeout_s: float = 3.0
    buffer_bps: int = 1_000
    divergence_threshold_bps: int = 500
    api_keys: str = ""
    audit_log_path: str = "logs/audit.jsonl"
    extra: dict[str, str] = field(default_factory=dict)


def env_var_name(prefix: str, chain_key: str, provider_name: str) -> str:
    """``GASREADY_RPC_<CHAIN>_<PROVIDER>`` with non-alphanumerics mapped to ``_``."""
    raw = f"{prefix}_{chain_key}_{provider_name}".upper()
    return re.sub(r"[^A-Z0-9]", "_", raw)


def _providers(
    names: list[str], prefix: str, chain_key: str, env: Mapping[str, str]
) -> tuple[ProviderConfig, ...]:
    out = []
    for name in names:
        url = env.get(env_var_name(prefix, chain_key, name), "").strip()
        if url:
            out.append(ProviderConfig(name=name, url=url))
    return tuple(out)


def load_chains(path: str | Path, env: Mapping[str, str]) -> dict[str, ChainConfig]:
    """Load chain definitions from JSON; resolve provider URLs from ``env``.

    Providers whose env var is unset are skipped (never an error at load time).
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    chains: dict[str, ChainConfig] = {}
    for item in data["chains"]:
        key = str(item["key"])
        get_fork(str(item["fork"]))  # validate early
        chains[key] = ChainConfig(
            key=key,
            chain_id=int(item["chain_id"]),
            fork=str(item["fork"]),
            providers=_providers(list(item.get("providers", [])), "GASREADY_RPC", key, env),
            bundlers=_providers(list(item.get("bundlers", [])), "GASREADY_BUNDLER", key, env),
        )
    return chains


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    env = dict(os.environ) if env is None else dict(env)
    chains_file = env.get("GASREADY_CHAINS_FILE", DEFAULT_CHAINS_FILE)
    return Settings(
        chains=load_chains(chains_file, env),
        rpc_timeout_s=float(env.get("GASREADY_RPC_TIMEOUT_S", "3.0")),
        buffer_bps=int(env.get("GASREADY_BUFFER_BPS", "1000")),
        divergence_threshold_bps=int(env.get("GASREADY_DIVERGENCE_BPS", "500")),
        api_keys=env.get("GASREADY_API_KEYS", ""),
        audit_log_path=env.get("GASREADY_AUDIT_LOG", "logs/audit.jsonl"),
    )
