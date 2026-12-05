"""운영 테이블(store.ops)과 운영 장치를 실제 PostgreSQL로 확인한다.

docker compose up -d postgres
.venv\\Scripts\\python.exe -m pytest tests/api/test_ops_integration.py -m integration -q

- 동시 증가가 정확한가 (하루 비용 합계, 호출 창 횟수): 여러 연결·스레드에서 한꺼번에 더한다.
- 하루 소금은 동시에 만들어도 하나다. 지난 창·소금은 정리된다.
- 의견은 같은 request_id면 덮어쓰고, DB 제약이 코드 밖의 값을 거절한다.
- 데이터 범위 질의가 실제 게시 스키마에서 돈다.
- 운영 조립(create_serving_app) 두 개(= 인스턴스 둘)가 같은 DB로 호출 제한을 나누고, 비용 상한을
  넘으면 LLM 없이 카드만 답한다.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

psycopg = pytest.importorskip("psycopg")

from housing_rag.composition import create_serving_app  # noqa: E402
from housing_rag.store import repository as repo  # noqa: E402
from housing_rag.store.ops import (  # noqa: E402
    FEEDBACK_TABLE,
    OPS_TABLES,
    FeedbackRecord,
    PostgresOpsStore,
    apply_ops_migrations,
)

pytestmark = pytest.mark.integration

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"


@pytest.fixture
def schema_url() -> Iterator[tuple[str, Callable[[], Any]]]:
    base = os.environ.get("DATABASE_URL") or DEFAULT_DATABASE_URL
    try:
        admin = psycopg.connect(base, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL 연결 실패 ({type(exc).__name__}): docker compose up -d postgres")
    schema = f"test_ops_{uuid.uuid4().hex[:10]}"
    admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
    admin.execute(f"CREATE SCHEMA {schema}")
    options = quote(f"-csearch_path={schema},public")
    url = f"{base}{'&' if '?' in base else '?'}options={options}"

    @contextmanager
    def connect() -> Iterator[Any]:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
        try:
            yield conn
        finally:
            conn.close()

    try:
        yield url, connect
    finally:
        admin.execute(f"DROP SCHEMA {schema} CASCADE")
        admin.close()


def _parallel(n: int, fn: Callable[[int], Any]) -> list[Any]:
    results: list[Any] = [None] * n
    errors: list[BaseException] = []
    barrier = threading.Barrier(n)

    def work(i: int) -> None:
        try:
            barrier.wait()
            results[i] = fn(i)
        except BaseException as exc:  # pragma: no cover - 실패 보고용
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors
    return results


def test_migrations_are_idempotent(schema_url: tuple[str, Callable[[], Any]]) -> None:
    _url, connect = schema_url
    with connect() as conn:
        apply_ops_migrations(conn)
        apply_ops_migrations(conn)
        names = {
            r[0]
            for r in conn.execute(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = current_schema()"
            ).fetchall()
        }
    assert set(OPS_TABLES) <= names


def test_concurrent_usage_increments_are_exact(schema_url: tuple[str, Callable[[], Any]]) -> None:
    _url, connect = schema_url
    store = PostgresOpsStore(connect)
    day = date(2026, 12, 5)
    store.spent_usd(day)  # 첫 사용: 테이블 생성
    threads, per_thread = 8, 25

    def add(_i: int) -> list[float]:
        return [store.add_usage(day, 0.013, 2) for _ in range(per_thread)]

    totals = sorted(t for chunk in _parallel(threads, add) for t in chunk)
    n = threads * per_thread
    assert len(set(totals)) == n  # 더할 때마다 다른 합계를 봤다 (잃어버린 갱신 없음)
    assert store.spent_usd(day) == pytest.approx(0.013 * n)
    with connect() as conn:
        row = conn.execute(
            "SELECT cost_usd, requests, llm_calls FROM usage_daily WHERE day = %s", (day,)
        ).fetchone()
    assert row == (Decimal("2.600000"), n, 2 * n)
    assert store.spent_usd(date(2026, 12, 6)) == 0.0


def test_concurrent_rate_window_hits_and_shared_salt(
    schema_url: tuple[str, Callable[[], Any]],
) -> None:
    _url, connect = schema_url
    store = PostgresOpsStore(connect)
    day = date(2026, 12, 5)
    salts = _parallel(8, lambda _i: store.daily_salt(day))
    assert len(set(salts)) == 1 and len(salts[0]) == 32

    window = datetime(2026, 12, 5, 3, 0, tzinfo=UTC)
    hits = _parallel(10, lambda _i: [store.hit("ask", "k" * 32, window) for _ in range(5)])
    assert sorted(h for chunk in hits for h in chunk) == list(range(1, 51))

    old = window - timedelta(minutes=10)
    store.hit("ask", "k" * 32, old)
    store.daily_salt(day - timedelta(days=3))
    store.cleanup(window - timedelta(minutes=2), day - timedelta(days=1))
    with connect() as conn:
        windows = conn.execute("SELECT window_start FROM rate_limit_windows").fetchall()
        days = conn.execute("SELECT day FROM ops_salts").fetchall()
    assert windows == [(window,)]
    assert days == [(day,)]


def test_feedback_upsert_summary_and_db_constraints(
    schema_url: tuple[str, Callable[[], Any]],
) -> None:
    _url, connect = schema_url
    store = PostgresOpsStore(connect)
    store.save_feedback(FeedbackRecord("r-1", "up", cards={"competition": "ok"}, models=("m",)))
    store.save_feedback(
        FeedbackRecord("r-1", "down", "missing_info", answer_source="llm", latency_bucket="lt5s")
    )
    store.save_feedback(FeedbackRecord("r-2", "down", "wrong_citation", answer_source="fallback"))
    summary = store.feedback_summary()
    assert summary.total == 2
    assert summary.by_rating == {"down": 2}
    assert summary.by_source_rating == {"llm": {"down": 1}, "fallback": {"down": 1}}
    assert store.feedback_summary(datetime.now(UTC) + timedelta(hours=1)).total == 0
    with connect() as conn:
        columns = [
            r[0]
            for r in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = %s",
                (FEEDBACK_TABLE,),
            ).fetchall()
        ]
    # 질문·자유 입력·IP를 담을 열이 없다
    assert not {"question", "comment", "text", "ip", "client"} & set(columns)
    with pytest.raises(psycopg.errors.CheckViolation):
        store.save_feedback(FeedbackRecord("r-3", "up", reason="자유 입력"))


def test_coverage_query_on_published_schema(schema_url: tuple[str, Callable[[], Any]]) -> None:
    _url, connect = schema_url
    with connect() as conn:
        repo.apply_migrations(conn, 8)
        conn.execute(
            "INSERT INTO notices (notice_id, region, title, published_version) VALUES "
            "('N1', '세종', 't', 2), ('N2', '서울', 't', 1), ('N3', '부산', 't', NULL)"
        )
        conn.execute(
            "INSERT INTO documents (document_id, notice_id, kind, checksum, base_date, "
            "collected_at, source_url, path) VALUES "
            "('D1', 'N1', 'original', 'c', '2025-12-08', now(), 'u', 'p'), "
            "('D1c', 'N1', 'correction', 'c', '2026-12-01', now(), 'u', 'p'), "
            "('D2', 'N2', 'original', 'c', '2026-11-30', now(), 'u', 'p'), "
            "('D3', 'N3', 'original', 'c', '2020-01-01', now(), 'u', 'p')"
        )
        conn.execute(
            "INSERT INTO competition_records (notice_id, region, notice_date, supply_type, "
            "housing_type) VALUES ('C1', '세종', '2022-01-03', 'x', 'y'), "
            "('C2', '세종', '2026-11-28', 'x', 'y')"
        )
    coverage = PostgresOpsStore(connect).coverage()
    assert coverage == {
        "notices": {"count": 2, "from": "2025-12-08", "to": "2026-11-30"},
        "competition": {"from": "2022-01-03", "to": "2026-11-28"},
    }


def _env(url: str, **extra: str) -> dict[str, str]:
    return {
        "DATABASE_URL": url,
        "HOUSING_RAG_DATABASE": "local",
        "EMBEDDING_PROVIDER": "hashing",
        "ALLOW_HASHING_EMBEDDER": "1",
        "EMBEDDING_DIM": "8",
        "LLM_PROVIDER": "rule",
        **extra,
    }


def _close(app: Any) -> None:
    for built in app.state.serving_components:
        built.close()
    if app.state.close_ops is not None:
        app.state.close_ops()


def test_two_serving_instances_share_limits_and_budget(
    schema_url: tuple[str, Callable[[], Any]],
) -> None:
    url, connect = schema_url
    env = _env(
        url, RATE_LIMIT_PER_MINUTE="2", DAILY_LLM_BUDGET_USD="0.5", VERCEL="1", PG_RETRY_AFTER_S="1"
    )
    first, second = create_serving_app(env, env_file=None), create_serving_app(env, env_file=None)
    vercel = {"x-vercel-forwarded-for": "203.0.113.9"}
    question = {"question": "세종 신혼부부 특별공급 확인 항목"}
    try:
        with TestClient(first) as a, TestClient(second) as b:
            one = a.post("/api/ask", json=question, headers=vercel)
            assert one.status_code == 200
            assert one.json()["llm_skipped"] is None
            assert b.post("/api/ask", json=question, headers=vercel).status_code == 200
            # 세 번째는 인스턴스 a의 메모리로는 2번째지만 DB 창으로는 3번째 → 거절
            third = a.post("/api/ask", json=question, headers=vercel)
            assert third.status_code == 429 and "Retry-After" in third.headers

            # 다른 인스턴스가 오늘 상한을 다 썼다 → LLM 없이 카드만 (요청은 200)
            from housing_rag.api.ops import DailyBudget

            today = DailyBudget(None, 1).today()  # type: ignore[arg-type]
            with connect() as conn:
                conn.execute(
                    "INSERT INTO usage_daily (day, cost_usd, requests, llm_calls) "
                    "VALUES (%s, 0.75, 30, 60)",
                    (today,),
                )
            other = {"x-vercel-forwarded-for": "203.0.113.10"}
            over = b.post("/api/ask", json=question, headers=other)
            assert over.status_code == 200
            assert over.json()["llm_skipped"] == "daily_budget"
            assert over.json()["notice"] == "오늘 사용량 한도에 도달해 근거 카드만 보여 드립니다"
            assert b.get("/api/health").json()["daily_llm_budget"] == "over"

            fb = {"request_id": over.json()["request_id"], "rating": "up"}
            assert a.post("/api/feedback", json=fb, headers=other).status_code == 200
    finally:
        _close(first)
        _close(second)
    with connect() as conn:
        keys = [r[0] for r in conn.execute("SELECT key_hash FROM rate_limit_windows").fetchall()]
        stored = conn.execute("SELECT request_id, rating FROM answer_feedback").fetchall()
    assert keys and all("203.0.113" not in k for k in keys)  # 원래 IP는 저장하지 않는다
    assert stored == [(fb["request_id"], "up")]
