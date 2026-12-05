"""인스턴스 사이에 나누는 호출 횟수 제한 (api.ops.SharedRateLimiter)과 클라이언트 IP 고르기.

- 서버리스 인스턴스 둘이 같은 저장소(DB)를 보면 한 클라이언트의 횟수가 합쳐진다.
- 저장소에는 그날 소금으로 HMAC한 키만 있고 원래 IP는 없다.
- 1차 메모리 제한은 그대로 두고, DB 오류면 메모리 제한만 남는다(fail-open).
- Vercel 안에서만 Vercel이 넣는 IP 헤더를 믿는다.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient

from housing_rag.agent.graph import AskResult
from housing_rag.api.app import RateLimiter, create_app
from housing_rag.api.ops import (
    OpsServices,
    SharedRateLimiter,
    client_ip,
    hash_client,
    normalize_ip,
)
from housing_rag.domain import QueryConditions
from housing_rag.store.ops import MemoryOpsStore


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def run(coro: Any) -> Any:
    return asyncio.run(coro)


START = datetime(2026, 12, 5, 3, 0, 10, tzinfo=UTC)


def test_client_ip_trusts_vercel_headers_only_when_told() -> None:
    headers = {
        "x-vercel-forwarded-for": "203.0.113.7",
        "x-real-ip": "198.51.100.1",
        "x-forwarded-for": "192.0.2.1, 10.0.0.1",
    }
    assert client_ip(headers, "10.1.1.1", trust_proxy_headers=True) == "203.0.113.7"
    # 직접 붙는 클라이언트가 헤더로 키를 바꾸지 못한다
    assert client_ip(headers, "10.1.1.1", trust_proxy_headers=False) == "10.1.1.1"
    # 형식이 틀린 헤더는 건너뛰고 다음 헤더를 쓴다
    bad = {"x-vercel-forwarded-for": "not-an-ip", "x-real-ip": "198.51.100.1"}
    assert client_ip(bad, None, trust_proxy_headers=True) == "198.51.100.1"
    assert client_ip(
        {"x-forwarded-for": "192.0.2.1, 10.0.0.1"}, None, trust_proxy_headers=True
    ) == ("192.0.2.1")
    assert client_ip({}, None, trust_proxy_headers=True) == "unknown"
    assert client_ip({}, "testclient", trust_proxy_headers=False) == "testclient"


def test_ipv6_is_grouped_by_64_prefix() -> None:
    a = normalize_ip("2001:db8:1:2:aaaa::1")
    b = normalize_ip("2001:db8:1:2:bbbb::9")
    assert a == b == "2001:db8:1:2::/64"
    assert normalize_ip("::ffff:192.0.2.5") == "192.0.2.5"
    assert normalize_ip("x") is None


def test_two_instances_share_one_window_and_store_no_raw_ip() -> None:
    store = MemoryOpsStore()
    clock = Clock(START)
    a = SharedRateLimiter(store, {"ask": 2}, clock=clock)
    b = SharedRateLimiter(store, {"ask": 2}, clock=clock)
    ip = "203.0.113.7"
    assert run(a.check("ask", ip)) is None
    assert run(b.check("ask", ip)) is None
    retry = run(a.check("ask", ip))  # 세 번째: 다른 인스턴스의 횟수와 합쳐 거절
    assert retry is not None and 49 <= retry <= 50
    assert run(b.check("ask", "198.51.100.1")) is None  # 다른 클라이언트는 따로

    keys = {k[1] for k in store.windows}
    assert all(ip not in k and len(k) == 32 for k in keys)
    assert hash_client(store.salts[date(2026, 12, 5)], ip) in keys

    clock.now = START + timedelta(seconds=50)  # 다음 창
    assert run(a.check("ask", ip)) is None


def test_scopes_are_counted_separately_and_unknown_scope_is_free() -> None:
    store = MemoryOpsStore()
    limiter = SharedRateLimiter(store, {"ask": 1, "feedback": 1}, clock=Clock(START))
    assert run(limiter.check("ask", "1.2.3.4")) is None
    assert run(limiter.check("feedback", "1.2.3.4")) is None
    assert run(limiter.check("ask", "1.2.3.4")) is not None
    assert run(limiter.check("other", "1.2.3.4")) is None


def test_salt_rotates_daily_so_keys_change() -> None:
    store = MemoryOpsStore()
    clock = Clock(START)
    limiter = SharedRateLimiter(store, {"ask": 5}, clock=clock)
    run(limiter.check("ask", "1.2.3.4"))
    clock.now = START + timedelta(days=1)
    run(limiter.check("ask", "1.2.3.4"))
    first, second = sorted(store.windows, key=lambda k: k[2])
    assert first[1] != second[1]


def test_cleanup_removes_old_windows_and_salts_at_most_every_interval() -> None:
    store = MemoryOpsStore()
    clock = Clock(START)
    mono = [0.0]
    limiter = SharedRateLimiter(
        store, {"ask": 5}, clock=clock, cleanup_every_s=600, monotonic=lambda: mono[0]
    )
    run(limiter.check("ask", "1.2.3.4"))
    clock.now = START + timedelta(days=2)
    mono[0] = 60.0  # 정리 간격 전: 지우지 않는다
    run(limiter.check("ask", "1.2.3.4"))
    assert len(store.windows) == 2 and len(store.salts) == 2
    mono[0] = 700.0
    run(limiter.check("ask", "1.2.3.4"))
    assert len(store.windows) == 1  # 지금 창만 남는다
    assert set(store.salts) == {date(2026, 12, 7)}  # 이틀 지난 소금은 지운다


class BrokenStore(MemoryOpsStore):
    def hit(self, scope: str, key_hash: str, window_start: datetime) -> int:
        raise ConnectionError("db down")


def test_db_failure_fails_open() -> None:
    limiter = SharedRateLimiter(BrokenStore(), {"ask": 1}, clock=Clock(START))
    assert run(limiter.check("ask", "1.2.3.4")) is None
    assert run(limiter.check("ask", "1.2.3.4")) is None


# ---------------------------------------------------------------------------
# 미들웨어
# ---------------------------------------------------------------------------


class Runner:
    async def run(self, question: str, overrides: dict[str, Any] | None = None) -> AskResult:
        return AskResult(
            conditions=QueryConditions(), cards=[], tools_called=[], status="ok", data_as_of=None
        )


def _client(store: MemoryOpsStore, *, trust: bool, limit: int = 1) -> TestClient:
    ops = OpsServices(store=store, shared_limiter=SharedRateLimiter(store, {"ask": limit}))
    app = create_app(
        Runner, rate_limiter=RateLimiter(max_requests=100), trust_forwarded_for=trust, ops=ops
    )
    return TestClient(app)


def test_middleware_rejects_from_shared_window_with_retry_after() -> None:
    store = MemoryOpsStore()
    first = _client(store, trust=True)
    second = _client(store, trust=True)  # 다른 인스턴스 (메모리 제한은 따로)
    vercel = {"x-vercel-forwarded-for": "203.0.113.7"}
    assert first.post("/api/ask", json={"question": "세종"}, headers=vercel).status_code == 200
    limited = second.post("/api/ask", json={"question": "세종"}, headers=vercel)
    assert limited.status_code == 429
    assert limited.json()["error"] == "rate_limited"
    assert 1 <= int(limited.headers["Retry-After"]) <= 60
    other = {"x-vercel-forwarded-for": "203.0.113.8"}
    assert second.post("/api/ask", json={"question": "세종"}, headers=other).status_code == 200


def test_spoofed_forwarded_for_is_ignored_outside_vercel() -> None:
    client = _client(MemoryOpsStore(), trust=False)
    assert (
        client.post(
            "/api/ask", json={"question": "세종"}, headers={"x-forwarded-for": "1.1.1.1"}
        ).status_code
        == 200
    )
    # 헤더를 바꿔도 같은 소켓 주소라 같은 창이다
    assert (
        client.post(
            "/api/ask", json={"question": "세종"}, headers={"x-forwarded-for": "2.2.2.2"}
        ).status_code
        == 429
    )


def test_memory_limiter_still_applies_first() -> None:
    store = MemoryOpsStore()
    ops = OpsServices(store=store, shared_limiter=SharedRateLimiter(store, {"ask": 100}))
    client = TestClient(create_app(Runner, rate_limiter=RateLimiter(max_requests=1), ops=ops))
    assert client.post("/api/ask", json={"question": "세종"}).status_code == 200
    assert client.post("/api/ask", json={"question": "세종"}).status_code == 429
