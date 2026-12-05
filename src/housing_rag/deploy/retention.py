"""원격 게시본의 롤링 창: 기준일이 최근 N개월보다 오래된 공고를 원격(Neon)에서 지운다.

    python -m housing_rag.deploy.retention --target-env NEON_DIRECT_URL --months 12 --dry-run
    python -m housing_rag.deploy.retention --target-env NEON_DIRECT_URL --months 12
        [--as-of YYYY-MM-DD] [--max-delete-fraction 0.25] [--target-schema S]
        [--competition-months 60] [--no-vacuum] [--json]

창의 정의
- 공고 기준일 = 그 공고 문서들의 base_date 중 가장 늦은 날(모집공고일, 정정공고가 따로 적재됐으면
  정정일). deploy.publish의 범위(base_date >= --since인 문서가 하나라도 있는 공고)와 같은 식이라,
  창의 시작일(cutoff)로 게시하면 창 밖 공고를 다시 싣지 않는다.
- 기준 시점(as_of)은 원격 게시본의 데이터 기준일(repository.published_data_as_of)이다. 오늘
  날짜를 쓰지 않는 이유: 갱신이 몇 달 멈춰도 창이 혼자 줄어들어 공고가 사라지지 않게 한다.
  cutoff = as_of에서 N개월 전 같은 날(그 달에 없는 날이면 말일). 기준일 >= cutoff면 남긴다.
- 문서가 하나도 없는 공고(기준일을 모름)는 지우지 않고 센다(undated).

지우는 것 (공고 하나에 딸린 모든 행, 외래키 순서)
- 검색 토큰 문서 빈도(search_token_df·stats): 그 공고의 검색 가능 청크를 먼저 뺀다
  (repository.apply_search_token_df_delta -1, 게시와 같은 함수).
- chunk_closures(그 청크를 가리키는 닫기 예약, 원격에는 보통 없다) → correction_notes → chunks
  (HNSW·GIN·B-tree 항목은 행과 함께 지워지고 VACUUM이 자리를 정리한다) → notice_versions →
  documents → notices.
- 지우지 않는 것: ingest_batches·serving_pointer(게시 순번과 갈라짐 검사가 쓴다. 한 줄씩이라
  작다), region_stats, notice_catalog(이름 목록은 창 밖 공고도 담아야 "데이터에 없다"고 답한다),
  운영 테이블(store.ops), publish_runs.
- 경쟁률(competition_records)은 공고 창과 따로다(deploy.publish --competition-since). 명시적으로
  --competition-months를 줄 때만 공고일이 그보다 오래된 행을 지운다.

안전장치
- --dry-run은 읽기만 한다: 지울 공고·행 수, 월별 분포, 창 길이별 예상 크기를 출력한다.
- 지울 공고가 원격 공고의 --max-delete-fraction(기본 0.25)을 넘거나 남는 공고가 0건이면 거부한다
  (as_of가 잘못됐거나 창을 잘못 줬을 때 원격을 비우지 않게).
- 지우기는 트랜잭션 하나다. serving_pointer 행을 잠가 게시(deploy.publish,
  repository.publish_batch)와 겹치지 않는다. 트랜잭션 안에서 대상을 다시 계산하고 안전장치를
  다시 검사한다. 계획(plan.delete_notice_ids)에 없던 공고가 창 밖으로 잡히면 지우지 않고 거부한다.
- 멱등: 같은 창으로 다시 돌리면 지울 것이 없어 아무것도 쓰지 않는다(no-op, 기록도 남기지 않음).
- 실제로 지운 실행은 publish_runs에 kind='retention', changed=지운 행 수로 남긴다.
- 지운 뒤 VACUUM (ANALYZE)로 자리를 재사용할 수 있게 한다(VACUUM FULL은 하지 않는다: 테이블을 통째로
  다시 써서 잠깐 두 배 공간이 들고 잠금이 길다). 그래서 파일 크기(pg_total_relation_size)는 바로
  줄지 않고, 다음 게시가 빈 자리를 다시 쓴다. Neon의 저장 용량 표시는 몇 분~몇 시간 늦게 반영된다.
- 원격 테이블은 current_schema()에서만 찾는다(deploy.publish와 같다). 접속 주소는 출력하지 않는다.
"""

from __future__ import annotations

import argparse
import calendar
import json
import sys
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

import psycopg
from psycopg import sql as pgsql

from housing_rag.deploy import sizing
from housing_rag.deploy.connection import DeployError, connect, redact, resolve_env_url
from housing_rag.deploy.publish import (
    DEFAULT_MAX_TARGET_MB,
    PUBLISH_RUNS_MIGRATIONS,
    _table_exists,
    use_target_schema,
)
from housing_rag.store import repository as repo

Log = Callable[[str], None]

DEFAULT_WINDOW_MONTHS = 12
DEFAULT_MAX_DELETE_FRACTION = 0.25
MIB = 1024 * 1024

# 공고에 딸린 테이블 (지우는 순서 = 외래키 역순)
NOTICE_TABLES = ("correction_notes", "chunks", "notice_versions", "documents", "notices")
VACUUM_TABLES = (
    "chunks",
    "documents",
    "notices",
    "notice_versions",
    "correction_notes",
    "chunk_closures",
    "search_token_df",
)
SIZE_TABLES = (*VACUUM_TABLES, "competition_records", "ingest_batches", "region_stats")

# 공고별 기준일과 딸린 행 수. 청크는 공고마다 하위 질의로 세면 공고 수만큼 큰 테이블을 훑으므로
# 한 번만 묶어 센다.
NOTICE_STATS_SQL = """
SELECT n.notice_id, d.last_date, coalesce(d.documents, 0), coalesce(c.chunks, 0),
       coalesce(v.versions, 0), coalesce(cn.notes, 0)
  FROM notices n
  LEFT JOIN (SELECT notice_id, max(base_date) AS last_date, count(*) AS documents
               FROM documents GROUP BY notice_id) d ON d.notice_id = n.notice_id
  LEFT JOIN (SELECT notice_id, count(*) AS chunks FROM chunks GROUP BY notice_id) c
         ON c.notice_id = n.notice_id
  LEFT JOIN (SELECT notice_id, count(*) AS versions FROM notice_versions GROUP BY notice_id) v
         ON v.notice_id = n.notice_id
  LEFT JOIN (SELECT notice_id, count(*) AS notes FROM correction_notes GROUP BY notice_id) cn
         ON cn.notice_id = n.notice_id
 ORDER BY n.notice_id"""

_IDS = "%(ids)s::text[]"
DELETE_STATEMENTS: tuple[tuple[str, str], ...] = (
    (
        "chunk_closures",
        "DELETE FROM chunk_closures cl USING chunks c "
        f"WHERE c.notice_id = ANY({_IDS}) AND cl.chunk_key = c.chunk_key "
        "AND cl.valid_from_version = c.valid_from_version",
    ),
    ("correction_notes", f"DELETE FROM correction_notes WHERE notice_id = ANY({_IDS})"),
    ("chunks", f"DELETE FROM chunks WHERE notice_id = ANY({_IDS})"),
    ("notice_versions", f"DELETE FROM notice_versions WHERE notice_id = ANY({_IDS})"),
    ("documents", f"DELETE FROM documents WHERE notice_id = ANY({_IDS})"),
    ("notices", f"DELETE FROM notices WHERE notice_id = ANY({_IDS})"),
)


class RetentionRefused(DeployError):
    """안전장치가 지우기를 거부했다."""


# ---------------------------------------------------------------------------
# 날짜
# ---------------------------------------------------------------------------


def months_before(day: date, months: int) -> date:
    """day에서 months개월 전 같은 날 (그 달에 없는 날이면 말일)."""
    if months < 0:
        raise ValueError("months는 0 이상")
    index = day.year * 12 + (day.month - 1) - months
    year, month = divmod(index, 12)
    month += 1
    last = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last))


def window_cutoff(as_of: date, months: int) -> date:
    """최근 months개월 창의 시작일 (이 날 이후 기준일인 공고를 남긴다)."""
    if months < 1:
        raise ValueError("창은 1개월 이상")
    return months_before(as_of, months)


# ---------------------------------------------------------------------------
# 계획
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NoticeStat:
    notice_id: str
    last_date: date | None
    documents: int = 0
    chunks: int = 0
    versions: int = 0
    notes: int = 0


@dataclass
class RetentionPlan:
    as_of: str
    months: int
    cutoff: str
    target_notices: int = 0
    delete_notice_ids: list[str] = field(default_factory=list)
    keep_notices: int = 0
    undated_notices: int = 0
    rows: dict[str, int] = field(default_factory=dict)  # 지울 행 수 (테이블별)
    competition_cutoff: str | None = None
    by_month: list[dict[str, Any]] = field(default_factory=list)  # 공고 기준일 월별
    storage: str | None = None
    dim: int | None = None
    database_bytes: int | None = None
    relation_bytes: dict[str, int] = field(default_factory=dict)
    estimated_freed_bytes: int = 0
    projected_live_bytes: int | None = None
    windows: list[dict[str, Any]] = field(default_factory=list)  # 창 길이별 예측
    max_delete_fraction: float = DEFAULT_MAX_DELETE_FRACTION
    refused: str | None = None

    @property
    def delete_notices(self) -> int:
        return len(self.delete_notice_ids)

    @property
    def noop(self) -> bool:
        return not self.delete_notice_ids and not self.rows.get("competition_records")

    def to_dict(self, *, ids: bool = False) -> dict[str, Any]:
        out = asdict(self)
        out["delete_notices"] = self.delete_notices
        if not ids:
            out["delete_notice_ids"] = self.delete_notice_ids[:20]
        return out


def read_notice_stats(conn: psycopg.Connection) -> list[NoticeStat]:
    if not _table_exists(conn, "notices"):
        return []
    return [
        NoticeStat(str(r[0]), r[1], int(r[2]), int(r[3]), int(r[4]), int(r[5]))
        for r in conn.execute(NOTICE_STATS_SQL).fetchall()
    ]


def select_expired(
    stats: Sequence[NoticeStat], cutoff: date
) -> tuple[list[NoticeStat], list[NoticeStat], list[NoticeStat]]:
    """(지울 공고, 남길 공고, 기준일 모름). 기준일 < cutoff면 지운다."""
    expired = [s for s in stats if s.last_date is not None and s.last_date < cutoff]
    keep = [s for s in stats if s.last_date is not None and s.last_date >= cutoff]
    undated = [s for s in stats if s.last_date is None]
    return expired, keep, undated


def guard_problem(target: int, delete: int, keep: int, max_fraction: float) -> str | None:
    """안전장치 위반 사유 (없으면 None)."""
    if delete == 0:
        return None
    if keep == 0:
        return f"창 밖 공고 {delete}건을 지우면 원격에 공고가 하나도 남지 않는다"
    if target and delete / target > max_fraction:
        return (
            f"지울 공고 {delete}/{target}건({delete / target:.0%})이 상한 {max_fraction:.0%}을 "
            "넘는다 (--max-delete-fraction, 창·기준일을 확인할 것)"
        )
    return None


def chunks_by_month(stats: Sequence[NoticeStat]) -> dict[str, int]:
    out: dict[str, int] = defaultdict(int)
    for s in stats:
        if s.last_date is not None:
            out[s.last_date.strftime("%Y-%m")] += s.chunks
    return dict(out)


def _month_rows(stats: Sequence[NoticeStat], cutoff: date) -> list[dict[str, Any]]:
    months: dict[str, dict[str, Any]] = {}
    for s in stats:
        if s.last_date is None:
            continue
        key = s.last_date.strftime("%Y-%m")
        row = months.setdefault(key, {"month": key, "notices": 0, "chunks": 0, "delete": 0})
        row["notices"] += 1
        row["chunks"] += s.chunks
        if s.last_date < cutoff:
            row["delete"] += 1
    return [months[k] for k in sorted(months)]


def _relation_bytes(conn: psycopg.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in SIZE_TABLES:
        if _table_exists(conn, table):
            row = conn.execute("SELECT pg_total_relation_size(%s::regclass)", (table,)).fetchone()
            out[table] = int(row[0]) if row and row[0] is not None else 0
    return out


def database_bytes(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT pg_database_size(current_database())").fetchone()
    return int(row[0]) if row else 0


def resolve_as_of(conn: psycopg.Connection, as_of: date | None) -> date:
    if as_of is not None:
        return as_of
    found = repo.published_data_as_of(conn) if _table_exists(conn, "ingest_batches") else None
    if found is None:
        raise RetentionRefused("원격 게시본의 데이터 기준일을 모른다 (--as-of로 기준 시점을 줄 것)")
    return found


def plan_retention(
    conn: psycopg.Connection,
    months: int = DEFAULT_WINDOW_MONTHS,
    *,
    as_of: date | None = None,
    max_delete_fraction: float = DEFAULT_MAX_DELETE_FRACTION,
    competition_months: int | None = None,
    budget_bytes: int | None = DEFAULT_MAX_TARGET_MB * MIB,
    window_options: Sequence[int] = (),
    stats: Sequence[NoticeStat] | None = None,
    measure: bool = True,
) -> RetentionPlan:
    """읽기만 한다. 지울 공고·행 수와 예상 크기를 낸다. 안전장치 위반은 plan.refused에 적는다.

    window_options: 같은 데이터로 함께 예측할 창 길이들 (dry-run 표).
    measure: False면 원격 크기를 재지 않는다 (트랜잭션 안 재검사용).
    """
    if not 0 < max_delete_fraction <= 1:
        raise ValueError("max_delete_fraction은 (0, 1]")
    if competition_months is not None and competition_months < 1:
        raise ValueError("competition_months는 1 이상")
    reference = resolve_as_of(conn, as_of)
    cutoff = window_cutoff(reference, months)
    stats = list(read_notice_stats(conn) if stats is None else stats)
    expired, keep, undated = select_expired(stats, cutoff)
    plan = RetentionPlan(
        as_of=reference.isoformat(),
        months=months,
        cutoff=cutoff.isoformat(),
        target_notices=len(stats),
        delete_notice_ids=sorted(s.notice_id for s in expired),
        keep_notices=len(keep) + len(undated),
        undated_notices=len(undated),
        rows={
            "notices": len(expired),
            "documents": sum(s.documents for s in expired),
            "chunks": sum(s.chunks for s in expired),
            "notice_versions": sum(s.versions for s in expired),
            "correction_notes": sum(s.notes for s in expired),
        },
        by_month=_month_rows(stats, cutoff),
        max_delete_fraction=max_delete_fraction,
    )
    if competition_months is not None:
        competition_cutoff = window_cutoff(reference, competition_months)
        plan.competition_cutoff = competition_cutoff.isoformat()
        if _table_exists(conn, "competition_records"):
            row = conn.execute(
                "SELECT count(*) FROM competition_records WHERE notice_date < %s",
                (competition_cutoff,),
            ).fetchone()
            plan.rows["competition_records"] = int(row[0]) if row else 0
    plan.refused = guard_problem(len(stats), len(expired), plan.keep_notices, max_delete_fraction)

    spec = repo.embedding_spec(conn, current_schema_only=True) if stats else None
    if spec is not None:
        plan.storage, plan.dim = spec.storage, spec.dim
    if measure:
        plan.database_bytes = database_bytes(conn)
        plan.relation_bytes = _relation_bytes(conn)
    if spec is not None:
        per_chunk = sizing.estimated_bytes_per_chunk(spec.storage, spec.dim)
        plan.estimated_freed_bytes = int(plan.rows["chunks"] * per_chunk)
        if plan.database_bytes is not None:
            plan.projected_live_bytes = plan.database_bytes - plan.estimated_freed_bytes
        by_month = chunks_by_month(stats)
        for option in sorted({months, *window_options}):
            opt_cutoff = window_cutoff(reference, option)
            opt_expired, _, _ = select_expired(stats, opt_cutoff)
            projection = sizing.project_window(
                by_month, option, spec.storage, spec.dim, budget_bytes=budget_bytes
            )
            deleted_chunks = sum(s.chunks for s in opt_expired)
            plan.windows.append(
                {
                    "months": option,
                    "cutoff": opt_cutoff.isoformat(),
                    "delete_notices": len(opt_expired),
                    "delete_chunks": deleted_chunks,
                    "keep_chunks": sum(s.chunks for s in stats) - deleted_chunks,
                    "projected_live_bytes": (
                        None
                        if plan.database_bytes is None
                        else int(plan.database_bytes - deleted_chunks * per_chunk)
                    ),
                    "worst_window_bytes": projection.worst_bytes,
                    "worst_window_fits": projection.worst_fits,
                }
            )
    return plan


# ---------------------------------------------------------------------------
# 지우기
# ---------------------------------------------------------------------------


@dataclass
class RetentionResult:
    plan: RetentionPlan
    deleted: dict[str, int] = field(default_factory=dict)
    token_df_chunks: int = 0
    noop: bool = False
    run_id: str | None = None
    vacuum_seconds: float | None = None
    database_bytes_after: int | None = None
    relation_bytes_after: dict[str, int] = field(default_factory=dict)
    timings: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["plan"] = self.plan.to_dict()
        return out


def apply_retention(
    conn: psycopg.Connection,
    plan: RetentionPlan,
    *,
    vacuum: bool = True,
    log: Log = print,
) -> RetentionResult:
    """plan의 창으로 지운다 (autocommit 연결). 트랜잭션 안에서 대상을 다시 계산하고 안전장치를
    다시 본다. 지울 것이 없으면 아무것도 쓰지 않는다 (no-op)."""
    if not conn.autocommit:
        raise DeployError("원격 연결은 autocommit=True여야 한다 (VACUUM)")
    if plan.refused:
        raise RetentionRefused(plan.refused)
    result = RetentionResult(plan=plan)
    cutoff = date.fromisoformat(plan.cutoff)
    competition_cutoff = (
        date.fromisoformat(plan.competition_cutoff) if plan.competition_cutoff else None
    )
    started = time.perf_counter()
    with conn.transaction():
        conn.execute("SET LOCAL statement_timeout = 0")
        pointer = conn.execute(
            "SELECT batch_id, publish_seq FROM serving_pointer WHERE id = 1 FOR UPDATE"
        ).fetchone()
        stats = read_notice_stats(conn)
        expired, keep, undated = select_expired(stats, cutoff)
        problem = guard_problem(
            len(stats), len(expired), len(keep) + len(undated), plan.max_delete_fraction
        )
        if problem:
            raise RetentionRefused(problem)
        ids = sorted(s.notice_id for s in expired)
        # 계획(dry-run에서 본 목록) 밖의 공고는 지우지 않는다: 계획 뒤 원격이 바뀌었다
        unplanned = sorted(set(ids) - set(plan.delete_notice_ids))
        if unplanned:
            raise RetentionRefused(
                f"계획에 없던 공고 {len(unplanned)}건이 창 밖이 됐다 ({', '.join(unplanned[:5])}): "
                "다시 계획한다"
            )
        competition = 0
        if competition_cutoff is not None and _table_exists(conn, "competition_records"):
            row = conn.execute(
                "SELECT count(*) FROM competition_records WHERE notice_date < %s",
                (competition_cutoff,),
            ).fetchone()
            competition = int(row[0]) if row else 0
        if not ids and not competition:
            result.noop = True
            log(f"롤링 창: 기준일 {plan.cutoff} 이전 공고가 없다 (no-op)")
            return result
        params = {"ids": ids}
        if ids:
            # 검색 토큰 문서 빈도에서 먼저 뺀다 (행이 있어야 셀 수 있다)
            result.token_df_chunks = repo.apply_search_token_df_delta(
                conn, -1, f"c.notice_id = ANY({_IDS})", params
            )
            for table, statement in DELETE_STATEMENTS:
                if _table_exists(conn, table):
                    result.deleted[table] = max(conn.execute(statement, params).rowcount, 0)
        if competition:
            result.deleted["competition_records"] = max(
                conn.execute(
                    "DELETE FROM competition_records WHERE notice_date < %s",
                    (competition_cutoff,),
                ).rowcount,
                0,
            )
        # 지금 원격에 실린 범위의 시작일 (publish가 least로 기록하는 값을 창 시작으로 올린다)
        conn.execute(
            """
            INSERT INTO schema_meta (key, value) VALUES ('published_since', %(cutoff)s)
            ON CONFLICT (key) DO UPDATE SET value = greatest(schema_meta.value, EXCLUDED.value)
            """,
            {"cutoff": cutoff.isoformat()},
        )
        conn.execute(
            """
            INSERT INTO schema_meta (key, value) VALUES ('retention_months', %s)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """,
            (str(plan.months),),
        )
        for statement in PUBLISH_RUNS_MIGRATIONS:
            conn.execute(statement)
        spec = repo.embedding_spec(conn, current_schema_only=True)
        result.run_id = uuid.uuid4().hex
        conn.execute(
            """
            INSERT INTO publish_runs (run_id, kind, since, source_batch_id, source_publish_seq,
                                      embedding_storage, embedding_dim, replaced, changed,
                                      index_build_seconds, started_at)
            VALUES (%s, 'retention', %s, %s, %s, %s, %s, false, %s, NULL, now())
            """,
            (
                result.run_id,
                cutoff,
                pointer[0] if pointer else None,
                int(pointer[1]) if pointer and pointer[1] is not None else 0,
                spec.storage if spec else "unknown",
                spec.dim if spec else 0,
                json.dumps({"deleted": result.deleted, "months": plan.months}),
            ),
        )
    result.timings["delete"] = round(time.perf_counter() - started, 3)
    log(
        "롤링 창: "
        + ", ".join(f"{k} {v:,}" for k, v in result.deleted.items())
        + f" 지움 (기준일 < {plan.cutoff})"
    )
    if vacuum:
        result.vacuum_seconds = vacuum_tables(conn, log=log)
    result.database_bytes_after = database_bytes(conn)
    result.relation_bytes_after = _relation_bytes(conn)
    return result


def vacuum_tables(conn: psycopg.Connection, *, log: Log = print) -> float:
    """VACUUM (ANALYZE): 지운 행의 자리를 재사용 가능하게 하고 통계를 갱신한다.

    파일은 줄지 않는다(VACUUM FULL이 아니다)."""
    started = time.perf_counter()
    for table in (*VACUUM_TABLES, "competition_records"):
        if _table_exists(conn, table):
            conn.execute(pgsql.SQL("VACUUM (ANALYZE) {}").format(pgsql.Identifier(table)))
    seconds = round(time.perf_counter() - started, 1)
    log(f"VACUUM (ANALYZE) {seconds}s")
    return seconds


# ---------------------------------------------------------------------------
# 출력
# ---------------------------------------------------------------------------


def _mb(value: int | None) -> str:
    return "-" if value is None else f"{value / MIB:,.1f} MB"


def format_plan(plan: RetentionPlan) -> str:
    lines = [
        f"롤링 창: 최근 {plan.months}개월 (기준 시점 {plan.as_of}, 기준일 >= {plan.cutoff} 남김)",
        f"원격 공고 {plan.target_notices}건 → 지울 공고 {plan.delete_notices}건, 남길 공고 "
        f"{plan.keep_notices}건"
        + (f" (기준일 모름 {plan.undated_notices}건)" if plan.undated_notices else ""),
        "지울 행: " + (", ".join(f"{k} {v:,}" for k, v in plan.rows.items() if v) or "없음"),
    ]
    if plan.competition_cutoff:
        lines.append(f"경쟁률: 공고일 < {plan.competition_cutoff} 행도 지운다")
    else:
        lines.append("경쟁률: 지우지 않음 (공고 창과 따로. 지우려면 --competition-months)")
    lines += [
        f"원격 DB 크기 {_mb(plan.database_bytes)}, 지울 청크 추정 {_mb(plan.estimated_freed_bytes)}"
        f" → 재사용 가능 공간을 뺀 예상 {_mb(plan.projected_live_bytes)}",
        "",
        "| 공고 기준월 | 공고 | 청크 | 지울 공고 |",
        "|---|---:|---:|---:|",
    ]
    for row in plan.by_month:
        lines.append(f"| {row['month']} | {row['notices']} | {row['chunks']:,} | {row['delete']} |")
    if plan.windows:
        lines += [
            "",
            "| 창(개월) | 시작일 | 지울 공고 | 지울 청크 | 남는 청크 | 지운 뒤 예상 "
            "| 가장 큰 연속 창 |",
            "|---:|---|---:|---:|---:|---:|---:|",
        ]
        for w in plan.windows:
            lines.append(
                f"| {w['months']} | {w['cutoff']} | {w['delete_notices']} | "
                f"{w['delete_chunks']:,} | {w['keep_chunks']:,} | "
                f"{_mb(w['projected_live_bytes'])} | {_mb(w['worst_window_bytes'])}"
                f"{'' if w['worst_window_fits'] else ' (예산 초과)'} |"
            )
    if plan.refused:
        lines.append(f"거부: {plan.refused}")
    return "\n".join(lines)


def format_result(result: RetentionResult) -> str:
    if result.noop:
        return "롤링 창: 지울 것이 없다 (no-op, 원격에 쓰지 않았다)"
    sizes = result.plan.relation_bytes
    after = result.relation_bytes_after
    lines = [
        "지운 행: " + ", ".join(f"{k} {v:,}" for k, v in result.deleted.items()),
        f"검색 토큰 문서 빈도에서 뺀 청크 {result.token_df_chunks:,}",
        f"원격 DB 크기 {_mb(result.plan.database_bytes)} → {_mb(result.database_bytes_after)} "
        "(VACUUM은 자리를 재사용 가능하게만 한다. 파일 크기와 Neon 표시는 바로 줄지 않는다)",
        "| 테이블 | 전 | 후 |",
        "|---|---:|---:|",
    ]
    for table in SIZE_TABLES:
        if table in sizes or table in after:
            lines.append(f"| {table} | {_mb(sizes.get(table))} | {_mb(after.get(table))} |")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m housing_rag.deploy.retention",
        description="원격 게시본에서 최근 N개월 창 밖의 공고를 지운다 (먼저 --dry-run).",
    )
    p.add_argument("--target-env", default="NEON_DIRECT_URL", help="원격 주소 환경 변수 이름")
    p.add_argument("--target-schema", default=None)
    p.add_argument("--months", type=int, default=DEFAULT_WINDOW_MONTHS, help="창 길이(개월)")
    p.add_argument(
        "--as-of", type=date.fromisoformat, default=None, help="기준 시점 (기본: 데이터 기준일)"
    )
    p.add_argument(
        "--max-delete-fraction",
        type=float,
        default=DEFAULT_MAX_DELETE_FRACTION,
        help="지울 공고 비율 상한 (넘으면 거부)",
    )
    p.add_argument(
        "--competition-months",
        type=int,
        default=None,
        help="경쟁률도 공고일이 최근 N개월보다 오래된 행을 지운다 (기본: 지우지 않음)",
    )
    p.add_argument("--max-target-mb", type=int, default=DEFAULT_MAX_TARGET_MB)
    p.add_argument("--dry-run", action="store_true", help="읽기만 한다")
    p.add_argument("--no-vacuum", action="store_true")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--json", action="store_true")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        url = resolve_env_url(args.target_env, args.env_file)
        conn = connect(url, autocommit=True, application_name="housing-rag-retention")
        try:
            if args.target_schema:
                use_target_schema(conn, args.target_schema, create=False)
            if args.dry_run:
                # autocommit 연결의 모든 문장을 읽기 전용 트랜잭션으로 (실수로 쓰면 오류)
                conn.execute("SET default_transaction_read_only = on")
            plan = plan_retention(
                conn,
                args.months,
                as_of=args.as_of,
                max_delete_fraction=args.max_delete_fraction,
                competition_months=args.competition_months,
                budget_bytes=args.max_target_mb * MIB if args.max_target_mb > 0 else None,
                window_options=range(max(1, args.months - 6), args.months + 1),
            )
            print(format_plan(plan))
            payload: Mapping[str, Any] = {"plan": plan.to_dict()}
            if not args.dry_run:
                result = apply_retention(conn, plan, vacuum=not args.no_vacuum)
                print(format_result(result))
                payload = result.to_dict()
        finally:
            conn.close()
    except RetentionRefused as exc:
        print(f"retention 거부: {exc}", file=sys.stderr)
        return 2
    except (DeployError, repo.SchemaMismatchError, psycopg.Error, ValueError) as exc:
        print(f"retention 실패: {redact(exc)}", file=sys.stderr)
        return 1
    if args.json:
        print(redact(json.dumps(payload, ensure_ascii=False, indent=2, default=str)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
