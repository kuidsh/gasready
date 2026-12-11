"""AC-6: API-key auth, per-tier rate limiting and monthly quotas."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from conftest import (
    OLD,
    SENDER,
    TEST_API_KEY,
    TEST_KEY_HASH,
    FakeNode,
    make_settings,
    make_transport,
    url_map,
)
from fastapi.testclient import TestClient

from gasready.api import create_app
from gasready.auth import (
    TIERS,
    Authenticator,
    AuthError,
    MonthlyQuota,
    Tier,
    TokenBucket,
    hash_key,
    parse_api_keys,
)

pytestmark = pytest.mark.ac("AC-6")

BODY = {"chain": "test", "transaction": {"from": SENDER, "to": OLD, "value": "0x1"}}


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def app_with(auth: Authenticator | None = None, api_keys: str | None = None) -> TestClient:
    nodes = {"a": FakeNode(estimate=21_000)}
    kw = {} if api_keys is None else {"api_keys": api_keys}
    settings = make_settings(nodes, **kw)
    return TestClient(
        create_app(settings, transport=make_transport(url_map(nodes)), authenticator=auth)
    )


def test_missing_and_invalid_keys_are_401() -> None:
    with app_with() as c:
        r = c.post("/v1/estimate", json=BODY)
        assert r.status_code == 401
        assert r.json()["error"] == "missing_api_key"
        r = c.post("/v1/estimate", json=BODY, headers={"X-API-Key": "gr_wrong"})
        assert r.status_code == 401
        assert r.json()["error"] == "invalid_api_key"
        r = c.post("/v1/estimate/userop", json={}, headers={"X-API-Key": "gr_wrong"})
        assert r.status_code == 401


def test_valid_key_is_accepted() -> None:
    with app_with() as c:
        r = c.post("/v1/estimate", json=BODY, headers={"X-API-Key": TEST_API_KEY})
    assert r.status_code == 200


def test_no_keys_configured_fails_closed() -> None:
    with app_with(api_keys="") as c:
        r = c.post("/v1/estimate", json=BODY, headers={"X-API-Key": TEST_API_KEY})
    assert r.status_code == 401


def test_rate_limit_returns_429_with_retry_after_then_recovers() -> None:
    clock = Clock(1_765_000_000.0)
    records = parse_api_keys(f"{TEST_KEY_HASH}:free:demo")
    auth = Authenticator(records, clock=clock)
    headers = {"X-API-Key": TEST_API_KEY}
    with app_with(auth) as c:
        statuses = [
            c.post("/v1/estimate", json=BODY, headers=headers).status_code for _ in range(6)
        ]
        assert statuses == [200] * 5 + [429]
        r = c.post("/v1/estimate", json=BODY, headers=headers)
        assert r.json()["error"] == "rate_limited"
        assert int(r.headers["Retry-After"]) >= 1
        clock.now += 1.0  # free tier refills 2 tokens/s
        assert c.post("/v1/estimate", json=BODY, headers=headers).status_code == 200
    # rate-limited requests do not consume quota
    assert auth.quota.used("demo", clock.now) == 6


def test_monthly_quota_exceeded_then_resets_next_month() -> None:
    tiny = {"tiny": Tier("tiny", 1000.0, 1000, 2)}
    clock = Clock(datetime(2026, 12, 31, 23, 0, tzinfo=UTC).timestamp())
    auth = Authenticator(parse_api_keys(f"{TEST_KEY_HASH}:tiny", tiers=tiny), clock=clock)
    headers = {"X-API-Key": TEST_API_KEY}
    with app_with(auth) as c:
        assert c.post("/v1/estimate", json=BODY, headers=headers).status_code == 200
        assert c.post("/v1/estimate", json=BODY, headers=headers).status_code == 200
        r = c.post("/v1/estimate", json=BODY, headers=headers)
        assert r.status_code == 429
        assert r.json()["error"] == "quota_exceeded"
        assert int(r.headers["Retry-After"]) == 3600
        clock.now = datetime(2027, 1, 1, 0, 0, 1, tzinfo=UTC).timestamp()
        assert c.post("/v1/estimate", json=BODY, headers=headers).status_code == 200


def test_only_hashes_are_stored() -> None:
    records = parse_api_keys(f"{TEST_KEY_HASH}:pro:acme, {hash_key('other')}:free")
    assert [(r.tier.name, r.key_id) for r in records] == [
        ("pro", "acme"),
        ("free", hash_key("other")[:8]),
    ]
    assert all(TEST_API_KEY not in repr(r) for r in records)
    with pytest.raises(ValueError, match="never raw keys"):
        parse_api_keys(f"{TEST_API_KEY}:free")


@pytest.mark.parametrize("spec", ["abc", f"{TEST_KEY_HASH}:gold", f"{TEST_KEY_HASH}:free:a:b"])
def test_malformed_key_specs_are_rejected(spec: str) -> None:
    with pytest.raises(ValueError):
        parse_api_keys(spec)


def test_empty_spec_and_tier_table() -> None:
    assert parse_api_keys("") == []
    assert parse_api_keys(" , ") == []
    assert TIERS["free"].monthly_quota == 1_000
    assert set(TIERS) == {"free", "starter", "pro", "team"}


def test_token_bucket_refill_math() -> None:
    bucket = TokenBucket()
    assert bucket.allow("k", rate=1.0, burst=1, now=0.0) == (True, 0.0)
    ok, wait = bucket.allow("k", rate=1.0, burst=1, now=0.25)
    assert not ok and wait == pytest.approx(0.75)
    assert bucket.allow("k", rate=1.0, burst=1, now=1.25)[0]


def test_quota_counts_per_key_and_month() -> None:
    q = MonthlyQuota()
    now = datetime(2026, 6, 15, tzinfo=UTC).timestamp()
    assert q.consume("a", 1, now)[0]
    assert not q.consume("a", 1, now)[0]
    assert q.consume("b", 1, now)[0]


def test_authenticator_unit_errors() -> None:
    auth = Authenticator([])
    with pytest.raises(AuthError) as info:
        auth.check(None)
    assert (info.value.status, info.value.error) == (401, "missing_api_key")
