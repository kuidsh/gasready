"""API-key authentication, per-tier rate limiting and monthly quotas.

Raw API keys are never stored: configuration holds SHA-256 hex digests only
(``GASREADY_API_KEYS="<sha256hex>:<tier>[:<key_id>],..."``). In-memory limiter
state is MVP-only (ADR-0003). Fails closed: with no keys configured every
request is rejected.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

_HASH = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Tier:
    name: str
    requests_per_second: float
    burst: int
    monthly_quota: int


TIERS: dict[str, Tier] = {
    t.name: t
    for t in (
        Tier("free", 2.0, 5, 1_000),
        Tier("starter", 10.0, 20, 50_000),
        Tier("pro", 25.0, 50, 250_000),
        Tier("team", 50.0, 100, 1_000_000),
    )
}


@dataclass(frozen=True)
class ApiKeyRecord:
    key_hash: str
    tier: Tier
    key_id: str


class AuthError(Exception):
    def __init__(self, status: int, error: str, detail: str, retry_after: int | None = None):
        super().__init__(detail)
        self.status = status
        self.error = error
        self.detail = detail
        self.retry_after = retry_after


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def parse_api_keys(spec: str, tiers: dict[str, Tier] | None = None) -> list[ApiKeyRecord]:
    """Parse ``hash:tier[:key_id]`` entries. Raises ValueError on malformed entries."""
    tiers = tiers or TIERS
    records = []
    for entry in (e.strip() for e in spec.split(",")):
        if not entry:
            continue
        parts = entry.split(":")
        if len(parts) not in (2, 3):
            raise ValueError("API key entry must be '<sha256hex>:<tier>[:<key_id>]'")
        digest, tier_name = parts[0].lower(), parts[1]
        if not _HASH.match(digest):
            raise ValueError("API key entries must be SHA-256 hex digests, never raw keys")
        if tier_name not in tiers:
            raise ValueError(f"unknown tier {tier_name!r}")
        key_id = parts[2] if len(parts) == 3 and parts[2] else digest[:8]
        records.append(ApiKeyRecord(digest, tiers[tier_name], key_id))
    return records


class TokenBucket:
    """Per-key token bucket."""

    def __init__(self) -> None:
        self._state: dict[str, tuple[float, float]] = {}

    def allow(self, key: str, rate: float, burst: int, now: float) -> tuple[bool, float]:
        tokens, last = self._state.get(key, (float(burst), now))
        tokens = min(float(burst), tokens + (now - last) * rate)
        if tokens >= 1.0:
            self._state[key] = (tokens - 1.0, now)
            return True, 0.0
        self._state[key] = (tokens, now)
        return False, (1.0 - tokens) / rate


def _month(now: float) -> tuple[str, float]:
    """Return ('YYYY-MM', seconds until next month) for a UNIX timestamp (UTC)."""
    dt = datetime.fromtimestamp(now, tz=UTC)
    nxt = datetime(dt.year + (dt.month == 12), dt.month % 12 + 1, 1, tzinfo=UTC)
    return f"{dt.year:04d}-{dt.month:02d}", (nxt - dt).total_seconds()


class MonthlyQuota:
    def __init__(self) -> None:
        self._counts: dict[tuple[str, str], int] = {}

    def consume(self, key_id: str, limit: int, now: float) -> tuple[bool, float]:
        month, remaining = _month(now)
        used = self._counts.get((key_id, month), 0)
        if used >= limit:
            return False, remaining
        self._counts[(key_id, month)] = used + 1
        return True, 0.0

    def used(self, key_id: str, now: float) -> int:
        return self._counts.get((key_id, _month(now)[0]), 0)


class Authenticator:
    def __init__(self, records: list[ApiKeyRecord], clock: Callable[[], float] = time.time) -> None:
        self._records = list(records)
        self._clock = clock
        self.buckets = TokenBucket()
        self.quota = MonthlyQuota()

    def authenticate(self, raw_key: str | None) -> ApiKeyRecord:
        if not raw_key:
            raise AuthError(401, "missing_api_key", "send your API key in the X-API-Key header")
        digest = hash_key(raw_key)
        match = None
        for record in self._records:
            if hmac.compare_digest(digest, record.key_hash):
                match = record
        if match is None:
            raise AuthError(401, "invalid_api_key", "the API key is not valid")
        return match

    def check(self, raw_key: str | None) -> ApiKeyRecord:
        record = self.authenticate(raw_key)
        now = self._clock()
        tier = record.tier
        allowed, wait = self.buckets.allow(record.key_id, tier.requests_per_second, tier.burst, now)
        if not allowed:
            raise AuthError(
                429,
                "rate_limited",
                f"rate limit of {tier.requests_per_second:g} req/s for tier {tier.name}",
                max(1, math.ceil(wait)),
            )
        ok, until_reset = self.quota.consume(record.key_id, tier.monthly_quota, now)
        if not ok:
            raise AuthError(
                429,
                "quota_exceeded",
                f"monthly quota of {tier.monthly_quota} requests for tier {tier.name} is used up",
                max(1, math.ceil(until_reset)),
            )
        return record
