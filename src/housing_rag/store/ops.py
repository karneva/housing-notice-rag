"""서비스 운영 테이블: 하루 LLM 비용 상한, 인스턴스 사이에 나누는 호출 횟수 제한, 답변 의견.

서버리스(Vercel)에서는 인스턴스마다 메모리가 따로라서, 모든 인스턴스가 함께 봐야 하는 값은
PostgreSQL에 둔다. 테이블은 게시본(store.schema)과 따로 이 모듈의 마이그레이션
(apply_ops_migrations)이 만든다. 서빙은 첫 사용 때 한 번 부르고(PostgresOpsStore), 게시
(deploy.publish)도 같은 함수를 부른다. 게시본 데이터가 아니므로 원본에서 복사하지 않는다.

테이블 (모두 작다. ops_size_estimate 참고)
- usage_daily: 날짜(Asia/Seoul) 하나 = 한 행. 요청이 끝날 때마다 그 요청의 LLM 추정 비용을
  더한다(INSERT ... ON CONFLICT DO UPDATE, 행 잠금으로 동시 증가가 안전하다).
- rate_limit_windows: (범위, 해시한 클라이언트 키, 고정 창 시작) = 한 행. 창마다 hits를 1 올린다.
  지난 창은 요청 때 가끔 지운다(cleanup). 원래 IP는 저장하지 않는다.
- ops_salts: 날짜(UTC) 하나 = 임의 소금 한 행. 모든 인스턴스가 같은 날 같은 소금으로 IP를
  해시해야 창을 나눌 수 있다. 이틀 지난 소금은 지운다: 소금이 없어지면 해시를 IP로 되돌릴 수
  없다(IPv4 전체를 대입해 보는 공격 차단).
- answer_feedback: request_id 하나 = 한 행(다시 보내면 덮어쓴다). 평가(up/down)·정해진 사유
  코드·화면에 보인 카드 종류/상태·답변 출처·모델 이름·지연 구간만. 질문 원문·자유 입력·IP 없음.

Neon(scale-to-zero): 이 모듈은 요청을 처리하는 중에만 DB를 쓴다. 주기 작업·백그라운드
스레드가 없어서 이 모듈 때문에 DB가 깨어 있지는 않는다.
"""

from __future__ import annotations

import json
import logging
import secrets
import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

logger = logging.getLogger("housing_rag.store.ops")

ConnFactory = Callable[[], AbstractContextManager[Any]]

USAGE_DAILY_TABLE = "usage_daily"
RATE_LIMIT_TABLE = "rate_limit_windows"
SALT_TABLE = "ops_salts"
FEEDBACK_TABLE = "answer_feedback"
OPS_TABLES = (USAGE_DAILY_TABLE, RATE_LIMIT_TABLE, SALT_TABLE, FEEDBACK_TABLE)

RATINGS = ("up", "down")
FEEDBACK_REASONS = ("wrong_citation", "missing_info", "outdated", "judged_eligibility", "other")
ANSWER_SOURCES = ("llm", "fallback", "none")
CARD_KINDS = ("notice_checklist", "competition", "commute")
CARD_STATUSES = ("ok", "empty", "needs_info", "temporary_failure")
LATENCY_BUCKETS = ("lt5s", "5to10s", "10to20s", "ge20s")


def _in_list(values: Sequence[str]) -> str:
    return ", ".join(f"'{v}'" for v in values)


def ops_migration_statements() -> list[str]:
    """운영 테이블 DDL. 여러 번 돌려도 같다(IF NOT EXISTS)."""
    return [
        f"""
        CREATE TABLE IF NOT EXISTS {USAGE_DAILY_TABLE} (
            day        date PRIMARY KEY,
            cost_usd   numeric(14, 6) NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
            requests   integer NOT NULL DEFAULT 0,
            llm_calls  integer NOT NULL DEFAULT 0,
            updated_at timestamptz NOT NULL DEFAULT now()
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {RATE_LIMIT_TABLE} (
            scope        text NOT NULL,
            key_hash     text NOT NULL,
            window_start timestamptz NOT NULL,
            hits         integer NOT NULL,
            PRIMARY KEY (scope, key_hash, window_start)
        )
        """,
        f"CREATE INDEX IF NOT EXISTS {RATE_LIMIT_TABLE}_start_idx "
        f"ON {RATE_LIMIT_TABLE} (window_start)",
        f"""
        CREATE TABLE IF NOT EXISTS {SALT_TABLE} (
            day  date PRIMARY KEY,
            salt bytea NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {FEEDBACK_TABLE} (
            request_id     text PRIMARY KEY,
            rating         text NOT NULL CHECK (rating IN ({_in_list(RATINGS)})),
            reason         text CHECK (reason IN ({_in_list(FEEDBACK_REASONS)})),
            cards          jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            answer_source  text CHECK (answer_source IN ({_in_list(ANSWER_SOURCES)})),
            models         text[] NOT NULL DEFAULT '{{}}',
            latency_bucket text CHECK (latency_bucket IN ({_in_list(LATENCY_BUCKETS)})),
            created_at     timestamptz NOT NULL DEFAULT now(),
            updated_at     timestamptz NOT NULL DEFAULT now()
        )
        """,
        f"CREATE INDEX IF NOT EXISTS {FEEDBACK_TABLE}_created_idx ON {FEEDBACK_TABLE} (created_at)",
    ]


def apply_ops_migrations(conn: Any) -> None:
    """운영 테이블을 만든다 (한 트랜잭션). 게시(deploy.publish)와 서빙 첫 사용이 부른다."""
    with conn.transaction():
        for statement in ops_migration_statements():
            conn.execute(statement)


# 크기 추정 (deploy.sizing용). 행 크기는 튜플 머리(24B)·인덱스 항목을 넉넉히 더한 값이다.
_ROW_BYTES = {
    USAGE_DAILY_TABLE: 120,  # 하루 한 행
    RATE_LIMIT_TABLE: 200,  # 정리 주기 안의 (범위, 클라이언트, 창) 수만 남는다
    SALT_TABLE: 100,  # 이틀치만 남는다
    FEEDBACK_TABLE: 400,  # 의견 하나
}
_EMPTY_TABLE_BYTES = 16 * 1024  # 빈 테이블 + 인덱스 페이지


def ops_size_estimate(
    *, days: int = 365, feedback_rows: int = 5_000, active_clients: int = 500
) -> int:
    """운영 테이블 예상 크기(바이트). 기본값(1년, 의견 5천 건, 정리 주기 안 클라이언트 500)으로
    약 2.5 MB: Neon Free 용량 예산에서는 무시해도 되는 크기다."""
    rows = {
        USAGE_DAILY_TABLE: days,
        RATE_LIMIT_TABLE: active_clients * 2,  # ask + feedback 범위
        SALT_TABLE: 2,
        FEEDBACK_TABLE: feedback_rows,
    }
    return sum(_EMPTY_TABLE_BYTES + rows[t] * _ROW_BYTES[t] for t in OPS_TABLES)


# ---------------------------------------------------------------------------
# 값 객체
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FeedbackRecord:
    """저장하는 의견 한 건. 텍스트는 정해진 코드·모델 이름뿐이다(질문·자유 입력 없음)."""

    request_id: str
    rating: str
    reason: str | None = None
    cards: Mapping[str, str] = field(default_factory=dict)  # 카드 종류 → 상태
    answer_source: str | None = None
    models: tuple[str, ...] = ()
    latency_bucket: str | None = None


@dataclass(frozen=True)
class FeedbackSummary:
    total: int
    by_rating: dict[str, int]
    by_reason: dict[str, int]
    by_source: dict[str, int]
    by_source_rating: dict[str, dict[str, int]]


def latency_bucket(total_ms: float | None) -> str | None:
    if total_ms is None or total_ms < 0:
        return None
    seconds = total_ms / 1000
    if seconds < 5:
        return "lt5s"
    if seconds < 10:
        return "5to10s"
    if seconds < 20:
        return "10to20s"
    return "ge20s"


def summarize_feedback(rows: Sequence[tuple[str, str | None, str | None]]) -> FeedbackSummary:
    """(rating, reason, answer_source) 행 → 집계. 순수 함수 (CLI·메모리 저장소가 같이 쓴다)."""
    by_rating: Counter[str] = Counter()
    by_reason: Counter[str] = Counter()
    by_source: Counter[str] = Counter()
    by_source_rating: dict[str, Counter[str]] = {}
    for rating, reason, source in rows:
        src = source or "unknown"
        by_rating[rating] += 1
        by_reason[reason or "none"] += 1
        by_source[src] += 1
        by_source_rating.setdefault(src, Counter())[rating] += 1
    return FeedbackSummary(
        total=len(rows),
        by_rating=dict(by_rating),
        by_reason=dict(by_reason),
        by_source=dict(by_source),
        by_source_rating={k: dict(v) for k, v in by_source_rating.items()},
    )


# ---------------------------------------------------------------------------
# 저장소 계약과 구현
# ---------------------------------------------------------------------------


class OpsStore(Protocol):
    """운영 값 저장소. 메서드는 동기(스레드에서 부른다)이고 실패하면 예외를 올린다."""

    def spent_usd(self, day: date) -> float: ...

    def add_usage(self, day: date, cost_usd: float, llm_calls: int) -> float:
        """더한 뒤의 그날 합계를 돌려준다."""
        ...

    def daily_salt(self, day: date) -> bytes: ...

    def hit(self, scope: str, key_hash: str, window_start: datetime) -> int:
        """창의 횟수를 1 올리고 올린 뒤 값을 돌려준다."""
        ...

    def cleanup(self, windows_before: datetime, salts_before: date) -> None: ...

    def save_feedback(self, record: FeedbackRecord) -> None: ...

    def feedback_summary(self, since: datetime | None = None) -> FeedbackSummary: ...

    def coverage(self) -> dict[str, Any]: ...


class MemoryOpsStore:
    """DB가 없을 때(demo mode)와 단위 테스트용. 인스턴스 하나 안에서만 나뉜다."""

    def __init__(self, coverage: Mapping[str, Any] | None = None) -> None:
        self._lock = threading.Lock()
        self.usage: dict[date, dict[str, float]] = {}
        self.windows: dict[tuple[str, str, datetime], int] = {}
        self.salts: dict[date, bytes] = {}
        self.feedback: dict[str, tuple[FeedbackRecord, datetime]] = {}
        self._coverage = dict(coverage or {})

    def spent_usd(self, day: date) -> float:
        with self._lock:
            return float(self.usage.get(day, {}).get("cost_usd", 0.0))

    def add_usage(self, day: date, cost_usd: float, llm_calls: int) -> float:
        with self._lock:
            row = self.usage.setdefault(day, {"cost_usd": 0.0, "requests": 0, "llm_calls": 0})
            row["cost_usd"] += max(0.0, cost_usd)
            row["requests"] += 1
            row["llm_calls"] += llm_calls
            return float(row["cost_usd"])

    def daily_salt(self, day: date) -> bytes:
        with self._lock:
            return self.salts.setdefault(day, secrets.token_bytes(32))

    def hit(self, scope: str, key_hash: str, window_start: datetime) -> int:
        with self._lock:
            key = (scope, key_hash, window_start)
            self.windows[key] = self.windows.get(key, 0) + 1
            return self.windows[key]

    def cleanup(self, windows_before: datetime, salts_before: date) -> None:
        with self._lock:
            for key in [k for k in self.windows if k[2] < windows_before]:
                del self.windows[key]
            for day in [d for d in self.salts if d < salts_before]:
                del self.salts[day]

    def save_feedback(self, record: FeedbackRecord) -> None:
        with self._lock:
            self.feedback[record.request_id] = (record, datetime.now().astimezone())

    def feedback_summary(self, since: datetime | None = None) -> FeedbackSummary:
        with self._lock:
            rows = [
                (r.rating, r.reason, r.answer_source)
                for r, at in self.feedback.values()
                if since is None or at >= since
            ]
        return summarize_feedback(rows)

    def coverage(self) -> dict[str, Any]:
        return dict(self._coverage)


_SPENT_SQL = f"SELECT cost_usd FROM {USAGE_DAILY_TABLE} WHERE day = %s"
_ADD_USAGE_SQL = f"""
INSERT INTO {USAGE_DAILY_TABLE} AS u (day, cost_usd, requests, llm_calls)
VALUES (%s, %s, 1, %s)
ON CONFLICT (day) DO UPDATE
   SET cost_usd = u.cost_usd + EXCLUDED.cost_usd,
       requests = u.requests + 1,
       llm_calls = u.llm_calls + EXCLUDED.llm_calls,
       updated_at = now()
RETURNING cost_usd
"""
_HIT_SQL = f"""
INSERT INTO {RATE_LIMIT_TABLE} AS w (scope, key_hash, window_start, hits)
VALUES (%s, %s, %s, 1)
ON CONFLICT (scope, key_hash, window_start) DO UPDATE SET hits = w.hits + 1
RETURNING hits
"""
_SALT_INSERT_SQL = f"""
INSERT INTO {SALT_TABLE} (day, salt) VALUES (%s, %s)
ON CONFLICT (day) DO NOTHING
RETURNING salt
"""
_SALT_SELECT_SQL = f"SELECT salt FROM {SALT_TABLE} WHERE day = %s"
_SAVE_FEEDBACK_SQL = f"""
INSERT INTO {FEEDBACK_TABLE}
       (request_id, rating, reason, cards, answer_source, models, latency_bucket)
VALUES (%s, %s, %s, %s::jsonb, %s, %s, %s)
ON CONFLICT (request_id) DO UPDATE
   SET rating = EXCLUDED.rating,
       reason = EXCLUDED.reason,
       cards = EXCLUDED.cards,
       answer_source = EXCLUDED.answer_source,
       models = EXCLUDED.models,
       latency_bucket = EXCLUDED.latency_bucket,
       updated_at = now()
"""
# 화면의 '데이터 범위' 안내. 게시된 공고 수와 원공고 기준일 범위, 경쟁률 공고일 범위.
COVERAGE_SQL = """
SELECT
    (SELECT count(*) FROM notices WHERE published_version IS NOT NULL),
    (SELECT min(d.base_date) FROM documents d JOIN notices n ON n.notice_id = d.notice_id
      WHERE n.published_version IS NOT NULL AND d.kind = 'original'),
    (SELECT max(d.base_date) FROM documents d JOIN notices n ON n.notice_id = d.notice_id
      WHERE n.published_version IS NOT NULL AND d.kind = 'original'),
    (SELECT min(notice_date) FROM competition_records),
    (SELECT max(notice_date) FROM competition_records)
"""


def _iso(value: Any) -> str | None:
    return value.isoformat() if isinstance(value, date) else None


def data_coverage(conn: Any) -> dict[str, Any]:
    """게시본의 데이터 범위 (화면 안내용). 읽기 전용 질의 하나."""
    row = conn.execute(COVERAGE_SQL).fetchone()
    count, notice_from, notice_to, comp_from, comp_to = row if row else (0, None, None, None, None)
    return {
        "notices": {"count": int(count or 0), "from": _iso(notice_from), "to": _iso(notice_to)},
        "competition": {"from": _iso(comp_from), "to": _iso(comp_to)},
    }


class PostgresOpsStore:
    """OpsStore의 PostgreSQL 구현. conn_factory는 autocommit 연결을 빌려준다(서빙 풀).

    첫 사용 때 apply_ops_migrations를 한 번 시도한다. 연결은 됐는데 DDL이 실패하면(권한 없음,
    여러 인스턴스가 동시에 만들다 충돌) 경고만 남기고 다시 시도하지 않는다: 테이블은 게시가
    이미 만들었을 수 있고, 없으면 다음 질의가 실패해 호출한 쪽 정책(fail-open/closed)을 따른다.
    """

    def __init__(self, conn_factory: ConnFactory, *, migrate: bool = True) -> None:
        self._conn_factory = conn_factory
        self._migrated = not migrate
        self._lock = threading.Lock()

    def _ensure(self, conn: Any) -> None:
        if self._migrated:
            return
        with self._lock:
            if self._migrated:
                return
            try:
                apply_ops_migrations(conn)
            except Exception as exc:  # DB가 거절한 DDL: 다시 시도하지 않는다
                if not _is_db_level_error(exc):
                    raise
                logger.warning("ops tables migration skipped: %s", type(exc).__name__)
            self._migrated = True

    def _run(self, fn: Callable[[Any], Any]) -> Any:
        with self._conn_factory() as conn:
            self._ensure(conn)
            return fn(conn)

    def spent_usd(self, day: date) -> float:
        row = self._run(lambda c: c.execute(_SPENT_SQL, (day,)).fetchone())
        return float(row[0]) if row and row[0] is not None else 0.0

    def add_usage(self, day: date, cost_usd: float, llm_calls: int) -> float:
        cost = Decimal(str(round(max(0.0, cost_usd), 6)))
        row = self._run(lambda c: c.execute(_ADD_USAGE_SQL, (day, cost, llm_calls)).fetchone())
        return float(row[0])

    def daily_salt(self, day: date) -> bytes:
        def go(conn: Any) -> bytes:
            row = conn.execute(_SALT_INSERT_SQL, (day, secrets.token_bytes(32))).fetchone()
            if row is None:  # 다른 인스턴스가 먼저 만들었다
                row = conn.execute(_SALT_SELECT_SQL, (day,)).fetchone()
            if row is None:  # pragma: no cover - 바로 지워진 경우뿐
                raise RuntimeError("daily salt missing")
            return bytes(row[0])

        return self._run(go)

    def hit(self, scope: str, key_hash: str, window_start: datetime) -> int:
        row = self._run(lambda c: c.execute(_HIT_SQL, (scope, key_hash, window_start)).fetchone())
        return int(row[0])

    def cleanup(self, windows_before: datetime, salts_before: date) -> None:
        def go(conn: Any) -> None:
            conn.execute(
                f"DELETE FROM {RATE_LIMIT_TABLE} WHERE window_start < %s", (windows_before,)
            )
            conn.execute(f"DELETE FROM {SALT_TABLE} WHERE day < %s", (salts_before,))

        self._run(go)

    def save_feedback(self, record: FeedbackRecord) -> None:
        params = (
            record.request_id,
            record.rating,
            record.reason,
            json.dumps(dict(record.cards), ensure_ascii=False, sort_keys=True),
            record.answer_source,
            list(record.models),
            record.latency_bucket,
        )
        self._run(lambda c: c.execute(_SAVE_FEEDBACK_SQL, params))

    def feedback_summary(self, since: datetime | None = None) -> FeedbackSummary:
        sql = f"SELECT rating, reason, answer_source FROM {FEEDBACK_TABLE}"
        params: tuple[Any, ...] = ()
        if since is not None:
            sql += " WHERE created_at >= %s"
            params = (since,)
        rows = self._run(lambda c: c.execute(sql, params).fetchall())
        return summarize_feedback([(r[0], r[1], r[2]) for r in rows])

    def coverage(self) -> dict[str, Any]:
        with self._conn_factory() as conn:  # 게시본 읽기만 한다: 운영 테이블 마이그레이션 불필요
            return data_coverage(conn)


def _is_db_level_error(exc: BaseException) -> bool:
    """연결은 됐고 DB가 문장을 거절했는가 (권한·동시 생성 충돌 등). 연결 실패는 아니다."""
    try:
        import psycopg
    except ImportError:  # pragma: no cover
        return False
    return isinstance(exc, psycopg.Error) and not isinstance(exc, psycopg.OperationalError)


def windows_cutoff(now: datetime, window_s: float) -> datetime:
    """이보다 이른 창은 지워도 된다 (지금 창과 바로 앞 창만 남긴다)."""
    return now - timedelta(seconds=2 * window_s)
