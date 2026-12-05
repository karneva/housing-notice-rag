"""로컬 게시본의 일부(최근 N년 공고)를 원격 PostgreSQL(Neon)로 옮긴다.

    python -m housing_rag.deploy.publish --source-env DATABASE_URL --target-env NEON_DIRECT_URL \
        --since 2025-12-05 [--dry-run] [--storage halfvec] [--replace] [--rebuild-index]

무엇을 옮기나 (원본의 '게시된' 서비스 상태만)
- 공고 범위: 게시된 공고(notices.published_version 있음) 중 문서 기준일(documents.base_date)이
  --since 이상인 문서가 하나라도 있는 공고. 범위에 든 공고는 모든 게시 버전을 옮긴다.
  원격에 이미 있는 공고(예전에 더 넓은 범위로 실은 공고)는 범위 밖이어도 함께 비교한다.
  그래야 그 공고에 새로 게시된 정정공고가 원격에도 반영된다 (--replace면 제외).
- 그 공고의 청크 버전(닫힌 옛 버전 포함), 게시된 공고 버전 표시(notice_versions), 게시된 배치의
  정정 안내 박스(correction_notes), 그것들이 가리키는 문서(documents).
- 게시된 배치 전부(ingest_batches, publish_seq <= 원본 포인터): 데이터 기준일과 게시 순번이
  원본과 같아지도록. 원본 publish_seq를 그대로 쓰므로 원격의 포인터도 원본 순번을 가리킨다.
- 경쟁률(competition_records): 범위 공고의 행 + 공고일이 --competition-since(기본: --since)
  이상인 행. 경쟁률 비교는 공고 본문보다 긴 기간(기본 3년 창)을 보므로 따로 정한다.
- 지역 지표(region_stats): 전부 (작은 참조 데이터).
- 옮기지 않는 것: 게시 전 배치의 행, 'validating'/'failed' 표시, 닫기 예약(chunk_closures;
  게시 때 이미 청크의 valid_to_version에 반영됨).
- 검색 토큰 문서 빈도(search_token_df·search_token_stats, store.schema '키워드 질의 고르기')는
  옮기지 않고 원격에서 센다: 원격에 실린 청크만 세야 하기 때문이다. 병합 트랜잭션에서 바뀐 공고의
  원격 청크를 병합 전에 빼고 포인터 교체 뒤 더한다(repository.apply_search_token_df_delta). 표가
  없던 원격은 마이그레이션(1단계)이 기존 청크로 처음부터 센다.

어떻게 옮기나
1. 원본은 REPEATABLE READ READ ONLY 트랜잭션 하나로 읽는다 (일관된 스냅숏).
2. 원격 세션의 임시 테이블(_stage_*)로 테이블별 COPY (binary). 테이블 묶음마다 트랜잭션 하나.
   임시 테이블은 원격 저장 용량에 잡히지 않고, 실패하면 세션과 함께 사라진다.
   청크는 공고별 지문(키·유효 범위·내용 해시)을 원격과 비교해 달라진 공고만 옮긴다.
   그래서 같은 범위를 다시 돌리면 청크 전송이 없고, 범위를 넓히면 새 공고만 옮긴다(증분).
3. 병합 트랜잭션 하나에서: 테이블별 INSERT ... ON CONFLICT DO UPDATE (값이 다를 때만) ->
   (필요하면) HNSW 인덱스 생성 -> ANALYZE -> serving_pointer 교체 -> publish_runs 기록.
   커밋 전에는 다른 세션에 아무것도 보이지 않으므로 교체가 원자적이다.
   바뀐 행이 하나도 없고 포인터도 같으면 롤백한다 (no-op).

HNSW 인덱스
- 원격 chunks가 비어 있거나(첫 적재) --rebuild-index면 적재 전에 인덱스를 지우고 적재 뒤에
  maintenance_work_mem을 올려 만든다 (빌드 시간 보고). 옮길 청크 수가 원격 기존 청크 수 이상이면
  (5년 확장 등) 자동으로 같은 경로를 탄다. 이 경로는 인덱스를 지우는 순간부터 커밋까지 chunks에
  배타 잠금이 걸려 검색이 기다린다. 작은 증분은 인덱스를 둔 채 넣는다(검색은 계속 된다).

안전장치
- 원격 데이터를 지우는 일은 --replace일 때만 한다 (같은 병합 트랜잭션 안에서 TRUNCATE).
- 원격이 원본과 갈라졌으면(원격에만 있는 게시 배치, 같은 배치의 다른 순번, 원격 포인터가 원본보다
  앞섬: 원본 DB를 새로 만든 경우 등) 거부하고 --replace를 안내한다.
- 저장 형식·차원이 다른 비어 있지 않은 원격 테이블은 store.repository.apply_migrations가
  거부한다(SchemaMismatchError). --replace면 비운 뒤 새 형식으로 바꾼다.
- 임베딩 출처(schema_meta의 embedding_provider·embedding_model)를 원본에서 원격으로 복사한다
  (repository.set_embedding_identity, 병합 트랜잭션 안). 서빙은 이 값으로 서빙 임베더를 검사한다.
  원격 청크가 다른 공간(다른 모델)으로 기록돼 있으면 갈라짐으로 보고 거부한다(--replace 안내).
  원본에 기록이 없으면 경고만 하고 원격 값을 건드리지 않는다(서빙은 차원만 비교하게 된다).
- 원격 예상 크기(deploy.sizing 실측 계수)가 --max-target-mb(기본 717 = Neon Free 1 GB의 70%)를
  넘으면 dry-run은 경고하고, 실제 게시는 원격에 쓰기 전에 거부한다. 0이면 검사하지 않는다.
- 원격 테이블·인덱스는 current_schema()에서만 찾고 지운다. search_path 뒤쪽(public 등)의 같은
  이름 테이블·인덱스는 읽지도 건드리지도 않는다.
- 출력·오류에는 접속 주소를 남기지 않는다 (deploy.connection.redact).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any

import psycopg
from psycopg import sql as pgsql

from housing_rag.deploy.connection import (
    DeployError,
    check_identifier,
    connect,
    redact,
    resolve_env_url,
)
from housing_rag.store import repository as repo
from housing_rag.store import schema
from housing_rag.store.ops import apply_ops_migrations, ops_size_estimate

Log = Callable[[str], None]

DEFAULT_MAINTENANCE_WORK_MEM = "256MB"
DEFAULT_NOTICES_PER_COPY = 25
# 원격 예상 크기 상한: Neon Free 1 GB(=1 GiB)에 30% 여유. 넘으면 dry-run은 경고, 실제 게시는 거부
# (--max-target-mb로 올리거나 0으로 끈다). 기간·행 크기를 사람이 정하기 전의 안전장치.
DEFAULT_MAX_TARGET_MB = 717


class PublishDivergedError(DeployError):
    """원격이 원본과 갈라졌다 (--replace가 필요)."""


# ---------------------------------------------------------------------------
# 테이블 명세
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Column:
    name: str
    type: str  # 임시 테이블 타입 = 원본 SELECT의 캐스트 타입 (binary COPY는 타입이 같아야 한다)
    source_expr: str | None = None  # 원본 SELECT 식 (None이면 별칭.열 이름)


@dataclass(frozen=True)
class TableSpec:
    table: str
    alias: str
    columns: tuple[Column, ...]
    keys: tuple[str, ...]
    source_from: str  # FROM ... WHERE ... (파라미터: since, pseq, ids)
    update_columns: tuple[str, ...] | None = None  # None = 키가 아닌 모든 열

    @property
    def stage(self) -> str:
        return f"_stage_{self.table}"

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    @property
    def updatable(self) -> tuple[str, ...]:
        if self.update_columns is not None:
            return self.update_columns
        return tuple(c for c in self.column_names if c not in self.keys)

    def source_select(self) -> str:
        exprs = ", ".join(
            f"({c.source_expr or f'{self.alias}.{c.name}'})::{c.type} AS {c.name}"
            for c in self.columns
        )
        return f"SELECT {exprs}\n{self.source_from}"

    def stage_ddl(self) -> str:
        cols = ", ".join(f"{c.name} {c.type}" for c in self.columns)
        return f"CREATE TEMP TABLE {self.stage} ({cols})"

    def merge_sql(self, casts: dict[str, str] | None = None) -> str:
        """임시 테이블 -> 실제 테이블. 값이 다를 때만 갱신한다 (rowcount = 삽입 + 갱신)."""
        casts = casts or {}
        names = ", ".join(self.column_names)
        select = ", ".join(f"{c}::{casts[c]}" if c in casts else c for c in self.column_names)
        sets = ", ".join(f"{c} = EXCLUDED.{c}" for c in self.updatable)
        current = ", ".join(f"{self.table}.{c}" for c in self.updatable)
        incoming = ", ".join(f"EXCLUDED.{c}" for c in self.updatable)
        return (
            f"INSERT INTO {self.table} ({names})\n"
            f"SELECT {select} FROM {self.stage}\n"
            f"ON CONFLICT ({', '.join(self.keys)}) DO UPDATE SET {sets}\n"
            f"WHERE ROW({current}) IS DISTINCT FROM ROW({incoming})"
        )


def _cols(*items: tuple[str, str] | tuple[str, str, str]) -> tuple[Column, ...]:
    return tuple(Column(*item) for item in items)


# 게시된 배치 = publish_seq가 원본 포인터 이하
_PUBLISHED_BATCH = (
    "EXISTS (SELECT 1 FROM ingest_batches pb WHERE pb.batch_id = {a}.batch_id "
    "AND pb.publish_seq <= %(pseq)s)"
)

BATCHES = TableSpec(
    table="ingest_batches",
    alias="b",
    columns=_cols(
        ("batch_id", "text"),
        ("status", "text"),
        ("stats", "jsonb"),
        ("publish_seq", "bigint"),
        ("created_at", "timestamptz"),
        ("updated_at", "timestamptz"),
        ("data_as_of", "date"),
    ),
    keys=("batch_id",),
    source_from="FROM ingest_batches b WHERE b.status = 'published' AND b.publish_seq <= %(pseq)s",
    # publish_seq는 갈라짐 검사(_check_divergence)가 같음을 확인한다. 바꾸지 않는다.
    update_columns=("status", "stats", "created_at", "updated_at", "data_as_of"),
)

NOTICES = TableSpec(
    table="notices",
    alias="n",
    columns=_cols(
        ("notice_id", "text"),
        ("region", "text"),
        ("title", "text"),
        ("published_version", "integer"),
        ("created_at", "timestamptz"),
    ),
    keys=("notice_id",),
    source_from="FROM notices n WHERE n.notice_id = ANY(%(ids)s::text[])",
)

DOCUMENTS = TableSpec(
    table="documents",
    alias="d",
    columns=_cols(
        ("document_id", "text"),
        ("notice_id", "text"),
        ("kind", "text"),
        ("corrects_document_id", "text"),
        ("checksum", "text"),
        ("base_date", "date"),
        ("collected_at", "timestamptz"),
        ("source_url", "text"),
        ("source_name", "text"),
        ("path", "text"),
    ),
    keys=("document_id",),
    # 게시된 내용(청크·공고 버전 표시·정정 안내 박스)이 가리키는 문서만
    source_from=(
        "FROM documents d WHERE d.notice_id = ANY(%(ids)s::text[]) AND (\n"
        "  EXISTS (SELECT 1 FROM chunks c WHERE c.document_id = d.document_id AND "
        + _PUBLISHED_BATCH.format(a="c")
        + ")\n"
        "  OR EXISTS (SELECT 1 FROM notice_versions nv WHERE nv.document_id = d.document_id "
        "AND nv.status = 'published')\n"
        "  OR EXISTS (SELECT 1 FROM correction_notes cn WHERE cn.document_id = d.document_id AND "
        + _PUBLISHED_BATCH.format(a="cn")
        + "))"
    ),
)

NOTICE_VERSIONS = TableSpec(
    table="notice_versions",
    alias="nv",
    columns=_cols(
        ("notice_id", "text"),
        ("version", "integer"),
        ("document_id", "text"),
        # 게시되지 않은 배치(옮기지 않음)를 가리키면 외래키가 깨지므로 비운다.
        (
            "batch_id",
            "text",
            "CASE WHEN " + _PUBLISHED_BATCH.format(a="nv") + " THEN nv.batch_id END",
        ),
        ("status", "text"),
        ("updated_at", "timestamptz"),
    ),
    keys=("notice_id", "version"),
    source_from=(
        "FROM notice_versions nv WHERE nv.notice_id = ANY(%(ids)s::text[]) "
        "AND nv.status = 'published'"
    ),
)


def chunks_spec(source_storage: str) -> TableSpec:
    """청크 명세. 임베딩은 원본 형식 그대로 옮기고 병합할 때 원격 형식으로 캐스팅한다."""
    schema.check_storage(source_storage)
    return TableSpec(
        table="chunks",
        alias="c",
        columns=_cols(
            ("chunk_key", "text"),
            ("notice_id", "text"),
            ("document_id", "text"),
            ("page", "integer"),
            ("end_page", "integer"),
            ("item_no", "text"),
            ("kind", "text"),
            ("heading", "text"),
            ("text", "text"),
            ("content_hash", "text"),
            ("metadata", "jsonb"),
            ("valid_from_version", "integer"),
            ("valid_to_version", "integer"),
            ("closed_by_document_id", "text"),
            ("batch_id", "text"),
            ("embedding", source_storage),
            # 키워드 tsvector는 저장하지 않는다: 원격도 heading·text에서 식 인덱스로 만든다
            # (store.schema.SEARCH_TOKENS_FUNCTION). 옛 원본의 search_tokens 열은 옮기지 않는다.
        ),
        keys=("chunk_key", "valid_from_version"),
        source_from=(
            "FROM chunks c WHERE c.notice_id = ANY(%(ids)s::text[]) AND "
            + _PUBLISHED_BATCH.format(a="c")
        ),
    )


CORRECTION_NOTES = TableSpec(
    table="correction_notes",
    alias="cn",
    columns=_cols(
        ("document_id", "text"),
        ("notice_id", "text"),
        ("batch_id", "text"),
        ("correction_date", "date"),
        ("reason", "text"),
        ("entries", "jsonb"),
        ("updated_at", "timestamptz"),
    ),
    keys=("document_id",),
    source_from=(
        "FROM correction_notes cn WHERE cn.notice_id = ANY(%(ids)s::text[]) AND "
        + _PUBLISHED_BATCH.format(a="cn")
    ),
)

COMPETITION = TableSpec(
    table="competition_records",
    alias="cr",
    columns=_cols(
        ("notice_id", "text"),
        ("region", "text"),
        ("notice_date", "date"),
        ("supply_type", "text"),
        ("housing_type", "text"),
        ("supply_count", "integer"),
        ("applicant_count", "integer"),
        ("aggregation_unit", "text"),
    ),
    keys=("notice_id", "supply_type", "housing_type", "aggregation_unit"),
    source_from=(
        "FROM competition_records cr "
        "WHERE cr.notice_id = ANY(%(ids)s::text[]) OR cr.notice_date >= %(competition_since)s"
    ),
)

REGION_STATS = TableSpec(
    table="region_stats",
    alias="rs",
    columns=_cols(
        ("region", "text"),
        ("indicator", "text"),
        ("value", "double precision"),
        ("ref_date", "date"),
    ),
    keys=("region", "indicator", "ref_date"),
    source_from="FROM region_stats rs",
)

# 외래키 순서대로 (병합 순서)
SMALL_TABLES: tuple[TableSpec, ...] = (
    BATCHES,
    NOTICES,
    DOCUMENTS,
    NOTICE_VERSIONS,
    CORRECTION_NOTES,
    COMPETITION,
    REGION_STATS,
)
MERGE_ORDER = (
    "ingest_batches",
    "notices",
    "documents",
    "notice_versions",
    "chunks",
    "correction_notes",
    "competition_records",
    "region_stats",
)

# 공고별 청크 지문: 키·유효 범위·닫은 문서·내용 해시·배치. 임베딩은 넣지 않는다
# (같은 차원의 다른 모델로 바꿨다면 --replace).
_FINGERPRINT_SELECT = """
SELECT c.notice_id, count(*) AS n,
       md5(string_agg(concat_ws('|', c.chunk_key, c.valid_from_version,
                                coalesce(c.valid_to_version::text, '-'),
                                coalesce(c.closed_by_document_id, '-'),
                                c.content_hash, c.batch_id),
                      ',' ORDER BY c.chunk_key, c.valid_from_version)) AS fp
  FROM chunks c
 WHERE c.notice_id = ANY(%(ids)s::text[])"""
SOURCE_FINGERPRINT_SQL = (
    _FINGERPRINT_SELECT + "\n   AND " + _PUBLISHED_BATCH.format(a="c") + "\n GROUP BY c.notice_id"
)
TARGET_FINGERPRINT_SQL = _FINGERPRINT_SELECT + "\n GROUP BY c.notice_id"

# 옮길 공고 = 범위(base_date >= since) 안의 게시된 공고 ∪ 원격에 이미 있는 공고(carried).
# 원격에 있는 공고는 범위 밖이어도 다시 비교한다. 그러지 않으면 예전에 더 넓은 범위로 실은
# 공고에 정정공고가 게시됐을 때 원격이 옛 버전을 현재 버전으로 계속 내보내면서 포인터만 앞선다.
SELECTED_NOTICES_SQL = """
SELECT n.notice_id,
       EXISTS (SELECT 1 FROM documents d
                WHERE d.notice_id = n.notice_id AND d.base_date >= %(since)s) AS in_range
  FROM notices n
 WHERE n.published_version IS NOT NULL
   AND (EXISTS (SELECT 1 FROM documents d
                 WHERE d.notice_id = n.notice_id AND d.base_date >= %(since)s)
        OR n.notice_id = ANY(%(carried)s::text[]))
 ORDER BY n.notice_id"""

PUBLISH_RUNS_DDL = """
CREATE TABLE IF NOT EXISTS publish_runs (
    run_id              text PRIMARY KEY,
    since               date NOT NULL,
    source_batch_id     text,
    source_publish_seq  bigint NOT NULL,
    embedding_storage   text NOT NULL,
    embedding_dim       integer NOT NULL,
    replaced            boolean NOT NULL,
    changed             jsonb NOT NULL,
    index_build_seconds double precision,
    started_at          timestamptz NOT NULL,
    finished_at         timestamptz NOT NULL DEFAULT now()
)"""
# 실행 종류: 'publish'(이 모듈), 'retention'(deploy.retention 롤링 창 지우기). 옛 원격도 같은
# 문장으로 올라온다 (기존 행은 'publish').
PUBLISH_RUNS_MIGRATIONS = (
    PUBLISH_RUNS_DDL,
    "ALTER TABLE publish_runs ADD COLUMN IF NOT EXISTS kind text NOT NULL DEFAULT 'publish'",
)


# ---------------------------------------------------------------------------
# 결과
# ---------------------------------------------------------------------------


@dataclass
class PublishReport:
    since: str
    dry_run: bool
    source_batch_id: str | None = None
    source_publish_seq: int | None = None
    source_embedding: str | None = None
    target_embedding: str | None = None
    source_embedding_model: str | None = None  # "<공급자>:<모델>" (schema_meta), 없으면 None
    target_embedding_model: str | None = None  # 게시 전 원격 값
    notices_in_range: int = 0
    notices_carried_over: int = 0  # 범위 밖이지만 원격에 이미 있어 다시 비교한 공고
    source_rows: dict[str, int] = field(default_factory=dict)
    source_bytes: dict[str, int] = field(default_factory=dict)
    estimated_target_bytes: int | None = None
    max_target_bytes: int | None = None
    over_budget: bool = False
    target_rows_before: dict[str, int] = field(default_factory=dict)
    notices_to_stage: int = 0
    chunk_rows_staged: int = 0
    changed: dict[str, int] = field(default_factory=dict)
    target_only_chunk_notices: int = 0
    divergence: list[str] = field(default_factory=list)
    replaced: bool = False
    index_rebuilt: bool = False
    index_build_seconds: float | None = None
    index_spilled: bool = False  # HNSW 그래프가 maintenance_work_mem을 넘었다는 NOTICE
    pointer_switched: bool = False
    token_df_chunks: int = 0  # 검색 토큰 문서 빈도에 다시 더한 원격 청크 수
    noop: bool = False
    target_bytes_after: int | None = None
    timings: dict[str, float] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2, default=str)


# ---------------------------------------------------------------------------
# 원본 읽기
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceSnapshot:
    batch_id: str | None
    publish_seq: int
    spec: repo.EmbeddingSpec
    notice_ids: list[str]  # 범위 안 공고 ∪ 원격에 이미 있는 공고
    in_range: int = 0  # notice_ids 중 범위(base_date >= since) 안의 공고 수
    identity: repo.EmbeddingIdentity = field(default_factory=repo.EmbeddingIdentity)

    def params(
        self,
        since: date,
        ids: Sequence[str] | None = None,
        *,
        competition_since: date | None = None,
    ) -> dict[str, Any]:
        return {
            "since": since,
            "competition_since": competition_since or since,
            "pseq": self.publish_seq,
            "ids": list(self.notice_ids if ids is None else ids),
        }


def open_source_snapshot(conn: psycopg.Connection) -> None:
    """원본 연결을 REPEATABLE READ READ ONLY 트랜잭션으로 연다 (autocommit=False여야 한다)."""
    if conn.autocommit:
        raise DeployError("원본 연결은 autocommit=False여야 한다 (스냅숏 트랜잭션)")
    conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    conn.read_only = True


def read_source_snapshot(
    conn: psycopg.Connection, since: date, carried: Sequence[str] = ()
) -> SourceSnapshot:
    """carried: 원격에 이미 있는 공고 ID. 범위 밖이어도 원본에 게시돼 있으면 함께 고른다."""
    row = conn.execute("SELECT batch_id, publish_seq FROM serving_pointer WHERE id = 1").fetchone()
    if row is None or row[1] is None:
        raise DeployError("원본에 게시본이 없다 (serving_pointer.publish_seq가 비어 있음)")
    spec = repo.embedding_spec(conn)
    if spec is None:
        raise DeployError("원본에 chunks.embedding 열이 없다")
    rows = conn.execute(SELECTED_NOTICES_SQL, {"since": since, "carried": list(carried)}).fetchall()
    return SourceSnapshot(
        batch_id=row[0],
        publish_seq=int(row[1]),
        spec=spec,
        notice_ids=[r[0] for r in rows],
        in_range=sum(1 for r in rows if r[1]),
        identity=repo.get_embedding_identity(conn),
    )


def _identity_label(identity: repo.EmbeddingIdentity) -> str | None:
    return f"{identity.provider}:{identity.model}" if identity.recorded else None


def embedding_identity_divergence(
    source: repo.EmbeddingIdentity, target: repo.EmbeddingIdentity, target_chunks: int
) -> str | None:
    """원격 청크가 원본과 다른 임베딩 공간으로 기록돼 있으면 사유, 아니면 None.

    둘 중 하나라도 기록이 없거나 원격 청크가 비어 있으면 None (덮어써도 섞이지 않는다).
    차원·형식은 apply_migrations가 따로 검사한다.
    """
    if not (source.recorded and target.recorded) or target_chunks <= 0:
        return None
    if schema.same_embedding_space(
        target.provider,
        target.model,  # type: ignore[arg-type]
        source.provider,
        source.model,  # type: ignore[arg-type]
    ):
        return None
    return (
        f"원격 임베딩 출처 {_identity_label(target)} != 원본 {_identity_label(source)} "
        "(다른 모델의 벡터를 섞지 않는다)"
    )


def _count_source(
    conn: psycopg.Connection, spec: TableSpec, params: dict[str, Any]
) -> tuple[int, int]:
    """(행 수, 행 바이트 합). 바이트는 pg_column_size 기준 (압축·TOAST 전후가 섞인 근사값)."""
    row = conn.execute(
        f"SELECT count(*), coalesce(sum(pg_column_size(s.*)), 0) FROM ({spec.source_select()}) s",
        params,
    ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def fingerprints(
    conn: psycopg.Connection, sql: str, params: dict[str, Any]
) -> dict[str, tuple[int, str]]:
    return {r[0]: (int(r[1]), str(r[2])) for r in conn.execute(sql, params).fetchall()}


# ---------------------------------------------------------------------------
# 원격 상태
# ---------------------------------------------------------------------------


def _table_exists(conn: psycopg.Connection, table: str) -> bool:
    """현재 스키마(current_schema())에 테이블이 있는가. search_path 뒤쪽(public 등)은 보지 않는다.

    여기서 True면 스키마 없이 쓴 이름도 현재 스키마의 테이블로 풀린다 (search_path 첫 스키마).
    """
    row = conn.execute(
        """
        SELECT EXISTS (SELECT 1 FROM pg_class c
                        WHERE c.relname = %s AND c.relkind IN ('r', 'p')
                          AND c.relnamespace = (SELECT oid FROM pg_namespace
                                                 WHERE nspname = current_schema()))
        """,
        (table,),
    ).fetchone()
    return bool(row and row[0])


def target_notice_ids(conn: psycopg.Connection) -> list[str]:
    """원격(현재 스키마)에 이미 있는 공고 ID."""
    if not _table_exists(conn, "notices"):
        return []
    return [r[0] for r in conn.execute("SELECT notice_id FROM notices ORDER BY 1").fetchall()]


def target_counts(conn: psycopg.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in MERGE_ORDER:
        if _table_exists(conn, table):
            row = conn.execute(
                pgsql.SQL("SELECT count(*) FROM {}").format(pgsql.Identifier(table))
            ).fetchone()
            out[table] = int(row[0]) if row else 0
    return out


def _target_pointer(conn: psycopg.Connection) -> tuple[str | None, int | None]:
    if not _table_exists(conn, "serving_pointer"):
        return None, None
    row = conn.execute("SELECT batch_id, publish_seq FROM serving_pointer WHERE id = 1").fetchone()
    return (None, None) if row is None else (row[0], row[1])


def find_divergence(
    source_batches: dict[str, int],
    target_batches: dict[str, int],
    source_seq: int,
    target_seq: int | None,
) -> list[str]:
    """원격이 원본과 갈라진 이유 목록 (비어 있으면 증분 적재 가능).

    source_batches / target_batches: 게시된 배치 {batch_id: publish_seq}.
    """
    problems: list[str] = []
    for batch_id, seq in sorted(target_batches.items(), key=lambda item: item[1]):
        if batch_id not in source_batches:
            problems.append(f"원격에만 있는 게시 배치 {batch_id} (순번 {seq})")
        elif source_batches[batch_id] != seq:
            problems.append(
                f"배치 {batch_id} 순번이 다르다: 원본 {source_batches[batch_id]}, 원격 {seq}"
            )
    taken = {seq: batch_id for batch_id, seq in target_batches.items()}
    for batch_id, seq in sorted(source_batches.items(), key=lambda item: item[1]):
        owner = taken.get(seq)
        if owner is not None and owner != batch_id:
            problems.append(f"순번 {seq}을 원격에선 다른 배치 {owner}가 쓴다 (원본 {batch_id})")
    if target_seq is not None and target_seq > source_seq:
        problems.append(f"원격 포인터 순번 {target_seq}이 원본 {source_seq}보다 앞선다")
    return problems[:10]


def _target_batches(conn: psycopg.Connection) -> dict[str, int]:
    if not _table_exists(conn, "ingest_batches"):
        return {}
    rows = conn.execute(
        "SELECT batch_id, publish_seq FROM ingest_batches "
        "WHERE status = 'published' AND publish_seq IS NOT NULL"
    ).fetchall()
    return {r[0]: int(r[1]) for r in rows}


def _source_batches(conn: psycopg.Connection, pseq: int) -> dict[str, int]:
    rows = conn.execute(
        "SELECT batch_id, publish_seq FROM ingest_batches "
        "WHERE status = 'published' AND publish_seq <= %s",
        (pseq,),
    ).fetchall()
    return {r[0]: int(r[1]) for r in rows}


# ---------------------------------------------------------------------------
# 용량 추정 (deploy.sizing의 실측 계수)
# ---------------------------------------------------------------------------


def estimate_target_bytes(
    chunk_rows: int,
    storage: str,
    dim: int,
    other_source_bytes: int,
) -> int:
    """원격 예상 크기. 청크는 sizing 실측 계수, 나머지 테이블은 행 바이트의 1.5배(인덱스 포함),
    검색 토큰 문서 빈도 표는 sizing의 고유 토큰 수 추정식, 운영 테이블은 store.ops 추정치."""
    from housing_rag.deploy.sizing import estimated_bytes_per_chunk, estimated_token_df_bytes

    return int(
        chunk_rows * estimated_bytes_per_chunk(storage, dim)
        + other_source_bytes * 1.5
        + estimated_token_df_bytes(chunk_rows)
        + ops_size_estimate()
    )


# ---------------------------------------------------------------------------
# 복사
# ---------------------------------------------------------------------------


def _copy_table(
    source: psycopg.Connection,
    target: psycopg.Connection,
    spec: TableSpec,
    params: dict[str, Any],
) -> int:
    """원본 SELECT -> 원격 임시 테이블 (binary COPY). 원격 쪽은 트랜잭션 하나. 행 수를 돌려준다."""
    columns = ", ".join(spec.column_names)
    with (
        source.cursor() as src_cur,
        src_cur.copy(
            f"COPY ({spec.source_select()}) TO STDOUT (FORMAT BINARY)", params
        ) as copy_out,
        target.transaction(),
        target.cursor() as tgt_cur,
    ):
        with tgt_cur.copy(f"COPY {spec.stage} ({columns}) FROM STDIN (FORMAT BINARY)") as copy_in:
            for data in copy_out:
                copy_in.write(data)
        row = tgt_cur.execute(f"SELECT count(*) FROM {spec.stage}").fetchone()
    return int(row[0]) if row else 0


def _create_stage(target: psycopg.Connection, specs: Iterable[TableSpec]) -> None:
    for spec in specs:
        target.execute(f"DROP TABLE IF EXISTS {spec.stage}")
        target.execute(spec.stage_ddl())


def _batched(items: Sequence[str], size: int) -> Iterable[Sequence[str]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


# ---------------------------------------------------------------------------
# 본체
# ---------------------------------------------------------------------------


def _print(message: str) -> None:
    print(message, flush=True)


def publish_subset(
    source: psycopg.Connection,
    target: psycopg.Connection,
    since: date,
    *,
    storage: schema.EmbeddingStorage | None = None,
    dry_run: bool = False,
    replace: bool = False,
    rebuild_index: bool | None = None,
    maintenance_work_mem: str = DEFAULT_MAINTENANCE_WORK_MEM,
    hnsw_m: int | None = None,
    hnsw_ef_construction: int | None = None,
    notices_per_copy: int = DEFAULT_NOTICES_PER_COPY,
    max_target_bytes: int | None = DEFAULT_MAX_TARGET_MB * 1024 * 1024,
    competition_since: date | None = None,
    log: Log = _print,
) -> PublishReport:
    """원본 게시본 중 since 이후 공고를 원격으로 옮긴다 (모듈 설명).

    source: autocommit=False 연결 (이 함수가 스냅숏 트랜잭션을 열고 끝나면 롤백한다).
    target: autocommit=True 연결. search_path가 대상 스키마를 가리켜야 한다.
    rebuild_index: None이면 자동 (원격이 비었거나 옮길 청크가 기존 청크 수 이상일 때).
    max_target_bytes: 원격 예상 크기 상한 (None이면 검사하지 않는다). 넘으면 dry-run은 경고만,
        실제 게시는 원격에 쓰기 전에 DeployError.
    competition_since: 경쟁률 행을 옮길 공고일 하한 (None이면 since). since보다 늦으면 거부한다.
    """
    if competition_since is not None and competition_since > since:
        raise ValueError("competition_since는 since보다 늦을 수 없다 (범위 공고의 경쟁률이 빠진다)")
    if storage is not None:
        schema.check_storage(storage)
    repo.maintenance_work_mem_statement(maintenance_work_mem)  # 값 검사
    if notices_per_copy < 1:
        raise ValueError("notices_per_copy는 1 이상")
    if not target.autocommit:
        raise DeployError("원격 연결은 autocommit=True여야 한다")
    report = PublishReport(
        since=since.isoformat(),
        dry_run=dry_run,
        replaced=replace,
        max_target_bytes=max_target_bytes,
    )
    started = time.perf_counter()
    # --replace는 원격을 비우므로 범위만 싣는다. 아니면 원격에 이미 있는 공고도 다시 비교한다.
    carried = [] if replace else target_notice_ids(target)
    open_source_snapshot(source)
    try:
        snap = read_source_snapshot(source, since, carried)
        report.source_batch_id = snap.batch_id
        report.source_publish_seq = snap.publish_seq
        report.source_embedding = snap.spec.column_type
        report.notices_in_range = snap.in_range
        report.notices_carried_over = len(snap.notice_ids) - snap.in_range
        log(
            f"원본: 게시 순번 {snap.publish_seq}, 임베딩 {snap.spec.column_type}, "
            f"범위 공고 {snap.in_range}건 (base_date >= {since})"
            + (
                f" + 원격에 이미 있는 범위 밖 공고 {report.notices_carried_over}건"
                if report.notices_carried_over
                else ""
            )
        )
        chunks = chunks_spec(snap.spec.storage)
        params = snap.params(since, competition_since=competition_since)

        existing = repo.embedding_spec(target, current_schema_only=True)
        target_storage = storage or (existing.storage if existing else snap.spec.storage)
        target_spec = repo.EmbeddingSpec(target_storage, snap.spec.dim)
        report.target_embedding = target_spec.column_type
        report.target_rows_before = target_counts(target)
        target_identity = repo.get_embedding_identity(target)
        report.source_embedding_model = _identity_label(snap.identity)
        report.target_embedding_model = _identity_label(target_identity)
        if not snap.identity.recorded:
            log(
                "주의: 원본 schema_meta에 임베딩 출처(embedding_provider·embedding_model)가 "
                "없다. 원격 값을 그대로 두므로 서빙은 차원만 비교한다 "
                "(적재 쪽이 repository.set_embedding_identity를 불러야 한다)"
            )
        identity_problem = (
            None
            if replace
            else embedding_identity_divergence(
                snap.identity, target_identity, report.target_rows_before.get("chunks", 0)
            )
        )

        if dry_run:
            if identity_problem:
                report.divergence.append(identity_problem + " (--replace가 필요)")
            _dry_run(source, target, snap, chunks, params, target_spec, existing, report, log)
            report.timings["total"] = round(time.perf_counter() - started, 3)
            return report

        if identity_problem:
            report.divergence.append(identity_problem)
            raise PublishDivergedError(
                f"원격이 원본과 갈라졌다: {identity_problem} "
                "(원격을 비우고 다시 실으려면 --replace)"
            )

        # 0. 용량 상한 (원격에 쓰기 전에)
        source_fp = fingerprints(source, SOURCE_FINGERPRINT_SQL, params)
        other_bytes = sum(_count_source(source, spec, params)[1] for spec in SMALL_TABLES)
        report.estimated_target_bytes = estimate_target_bytes(
            sum(n for n, _ in source_fp.values()), target_spec.storage, target_spec.dim, other_bytes
        )
        if _check_budget(report, log):
            raise DeployError(
                f"원격 예상 크기 {_mb(report.estimated_target_bytes)}가 상한 "
                f"{_mb(max_target_bytes)}을 넘는다 (기간·저장 형식을 줄이거나 "
                "--max-target-mb로 상한을 올릴 것, 0이면 검사 안 함)"
            )

        # 1. 원격 스키마 보장. 형식이 다른 비어 있지 않은 테이블은 여기서 거부된다
        #    (--replace면 병합 트랜잭션에서 비운 뒤 바꾼다).
        #    옛 원격의 저장 키워드 열(search_tokens)은 여기서 지워지지만 자리는 VACUUM FULL(또는
        #    --replace로 다시 싣기) 전까지 돌아오지 않는다.
        t0 = time.perf_counter()
        if repo.has_legacy_search_tokens(target, current_schema_only=True):
            log(
                "원격 chunks의 저장 키워드 열(search_tokens)을 지우고 식 인덱스로 바꾼다. "
                "자리를 돌려받으려면 게시 뒤 VACUUM FULL chunks (또는 --replace)"
            )
        if replace and existing is not None:
            repo.apply_migrations(target, existing.dim, create_vector_index=False)
        else:
            repo.apply_migrations(
                target, target_spec.dim, storage=target_spec.storage, create_vector_index=False
            )
        for statement in PUBLISH_RUNS_MIGRATIONS:
            target.execute(statement)
        # 운영 테이블(사용량·IP 제한·의견)은 원격에서만 쌓이는 값이라 복사하지 않고 만들기만 한다.
        apply_ops_migrations(target)
        _create_stage(target, (*SMALL_TABLES, chunks))
        report.timings["migrate"] = round(time.perf_counter() - t0, 3)

        # 2. 작은 테이블 스테이징 (테이블마다 트랜잭션 하나)
        t0 = time.perf_counter()
        for spec in SMALL_TABLES:
            rows = _copy_table(source, target, spec, params)
            report.source_rows[spec.table] = rows
        report.timings["stage_small"] = round(time.perf_counter() - t0, 3)

        # 3. 갈라짐 검사 (청크를 옮기기 전에 빨리 멈춘다)
        target_pointer = _target_pointer(target)
        if not replace:
            report.divergence = find_divergence(
                _source_batches(source, snap.publish_seq),
                _target_batches(target),
                snap.publish_seq,
                target_pointer[1],
            )
            if report.divergence:
                raise PublishDivergedError(
                    "원격이 원본과 갈라졌다: "
                    + "; ".join(report.divergence)
                    + " (원격을 비우고 다시 실으려면 --replace)"
                )

        # 4. 청크: 지문이 다른 공고만 옮긴다
        t0 = time.perf_counter()
        target_fp = (
            {}
            if replace
            else fingerprints(target, TARGET_FINGERPRINT_SQL, {"ids": snap.notice_ids})
        )
        to_stage = sorted(nid for nid, fp in source_fp.items() if target_fp.get(nid) != fp)
        report.target_only_chunk_notices = sum(1 for nid in target_fp if nid not in source_fp)
        report.notices_to_stage = len(to_stage)
        report.source_rows["chunks"] = sum(n for n, _ in source_fp.values())
        staged = 0
        for group in _batched(to_stage, notices_per_copy):
            staged = _copy_table(source, target, chunks, snap.params(since, group))
            log(f"  청크 스테이징: 공고 {len(group)}건, 누적 {staged}행")
        report.chunk_rows_staged = staged
        report.timings["stage_chunks"] = round(time.perf_counter() - t0, 3)
        log(
            f"스테이징: 공고 {len(to_stage)}/{len(snap.notice_ids)}건의 청크 {staged}행 "
            f"({report.timings['stage_chunks']}s)"
        )

        # 5. 병합 + 인덱스 + ANALYZE + 포인터 교체 (트랜잭션 하나)
        t0 = time.perf_counter()
        _merge(
            target,
            snap,
            since,
            chunks,
            target_spec,
            report,
            target_pointer=target_pointer,
            replace=replace,
            rebuild_index=rebuild_index,
            maintenance_work_mem=maintenance_work_mem,
            hnsw_m=hnsw_m,
            hnsw_ef_construction=hnsw_ef_construction,
            log=log,
        )
        report.timings["merge"] = round(time.perf_counter() - t0, 3)
        size = target.execute("SELECT pg_database_size(current_database())").fetchone()
        report.target_bytes_after = int(size[0]) if size else None
    finally:
        source.rollback()
    report.timings["total"] = round(time.perf_counter() - started, 3)
    return report


def _dry_run(
    source: psycopg.Connection,
    target: psycopg.Connection,
    snap: SourceSnapshot,
    chunks: TableSpec,
    params: dict[str, Any],
    target_spec: repo.EmbeddingSpec,
    existing: repo.EmbeddingSpec | None,
    report: PublishReport,
    log: Log,
) -> None:
    """원격에 아무것도 쓰지 않고 행 수·예상 크기·옮길 공고 수를 센다."""
    other_bytes = 0
    for spec in (*SMALL_TABLES, chunks):
        rows, nbytes = _count_source(source, spec, params)
        report.source_rows[spec.table] = rows
        report.source_bytes[spec.table] = nbytes
        if spec is not chunks:
            other_bytes += nbytes
    report.estimated_target_bytes = estimate_target_bytes(
        report.source_rows["chunks"], target_spec.storage, target_spec.dim, other_bytes
    )
    _check_budget(report, log)
    if existing is not None and existing != target_spec and report.target_rows_before.get("chunks"):
        report.divergence.append(
            f"원격 임베딩 {existing.column_type} != 요청 {target_spec.column_type} "
            "(비어 있지 않아 --replace가 필요)"
        )
    if _table_exists(target, "chunks"):
        source_fp = fingerprints(source, SOURCE_FINGERPRINT_SQL, params)
        target_fp = fingerprints(target, TARGET_FINGERPRINT_SQL, {"ids": snap.notice_ids})
        changed = [nid for nid, fp in source_fp.items() if target_fp.get(nid) != fp]
        report.notices_to_stage = len(changed)
        report.chunk_rows_staged = sum(source_fp[nid][0] for nid in changed)
        report.target_only_chunk_notices = sum(1 for nid in target_fp if nid not in source_fp)
        report.divergence += find_divergence(
            _source_batches(source, snap.publish_seq),
            _target_batches(target),
            snap.publish_seq,
            _target_pointer(target)[1],
        )
    else:
        report.notices_to_stage = len(snap.notice_ids)
        report.chunk_rows_staged = report.source_rows["chunks"]
    log("[dry-run] 원격에 쓰지 않았다")
    log(format_counts(report))


def _check_budget(report: PublishReport, log: Log) -> bool:
    """예상 크기가 상한을 넘으면 report.over_budget을 세우고 경고를 남긴다. 넘었는지 돌려준다."""
    limit, estimate = report.max_target_bytes, report.estimated_target_bytes
    report.over_budget = bool(limit and estimate is not None and estimate > limit)
    if report.over_budget:
        log(f"주의: 원격 예상 크기 {_mb(estimate)} > 상한 {_mb(limit)}")
    return report.over_budget


def _merge(
    target: psycopg.Connection,
    snap: SourceSnapshot,
    since: date,
    chunks: TableSpec,
    target_spec: repo.EmbeddingSpec,
    report: PublishReport,
    *,
    target_pointer: tuple[str | None, int | None],
    replace: bool,
    rebuild_index: bool | None,
    maintenance_work_mem: str,
    hnsw_m: int | None,
    hnsw_ef_construction: int | None,
    log: Log,
) -> None:
    notices: list[str] = []

    def on_notice(diag: psycopg.errors.Diagnostic) -> None:
        if diag.message_primary:
            notices.append(diag.message_primary)

    target.add_notice_handler(on_notice)
    run_started = target.execute("SELECT now()").fetchone()
    try:
        with target.transaction() as tx:
            target.execute("SET LOCAL statement_timeout = 0")
            target.execute("SELECT 1 FROM serving_pointer WHERE id = 1 FOR UPDATE")
            if replace:
                # serving_pointer도 ingest_batches를 참조하므로 CASCADE로 함께 비워진다.
                # 이어지는 마이그레이션이 포인터 행(id=1, 빈 값)을 다시 넣고, 빈 테이블이니
                # 요청한 형식·차원으로 임베딩 열을 바꾼다.
                target.execute(
                    "TRUNCATE chunk_closures, correction_notes, chunks, notice_versions, "
                    "documents, notices, competition_records, region_stats, ingest_batches, "
                    f"serving_pointer, {schema.SEARCH_TOKEN_DF_TABLE}, "
                    f"{schema.SEARCH_TOKEN_STATS_TABLE} RESTART IDENTITY CASCADE"
                )
                repo.apply_migrations(
                    target, target_spec.dim, storage=target_spec.storage, create_vector_index=False
                )
            # 임베딩 출처 복사. 다른 공간이 기록된 비어 있지 않은 원격은 publish_subset이 먼저
            # 거부했고, 여기서도 set_embedding_identity가 한 번 더 막는다.
            identity_before = repo.get_embedding_identity(target)
            identity_changes = False
            if snap.identity.recorded:
                assert snap.identity.provider is not None and snap.identity.model is not None
                repo.set_embedding_identity(
                    target, snap.identity.provider, snap.identity.model, dim=target_spec.dim
                )
                identity_changes = (identity_before.provider, identity_before.model) != (
                    snap.identity.provider,
                    snap.identity.model,
                )
            elif replace and identity_before.recorded:
                # 비운 원격에 옛 출처가 남으면 서빙이 새 벡터를 옛 모델로 잘못 판단한다.
                target.execute(
                    "DELETE FROM schema_meta WHERE key IN (%s, %s)",
                    (schema.META_EMBEDDING_PROVIDER, schema.META_EMBEDDING_MODEL),
                )
            count_row = target.execute("SELECT count(*) FROM chunks").fetchone()
            chunks_before = int(count_row[0]) if count_row else 0
            old_params = repo.vector_index_params(target)
            m = hnsw_m or (old_params or {}).get("m") or schema.DEFAULT_HNSW_M
            ef = (
                hnsw_ef_construction
                or (old_params or {}).get("ef_construction")
                or schema.DEFAULT_HNSW_EF_CONSTRUCTION
            )
            rebuild = (
                rebuild_index
                if rebuild_index is not None
                else chunks_before == 0 or report.chunk_rows_staged >= chunks_before
            )
            if rebuild and report.chunk_rows_staged > 0:
                # 벡터·키워드 인덱스 모두 적재 뒤에 새로 만든다. GIN도 한 번에 만들면 행마다
                # 넣은 것보다 작다 (deploy.sizing 실측).
                repo.drop_index(target, schema.VECTOR_INDEX_NAME)
                repo.drop_index(target, schema.KEYWORD_INDEX_NAME)

            # 검색 토큰 문서 빈도(store.schema '키워드 질의 고르기'): 바뀐 공고의 청크를 병합 전에
            # 빼고, 포인터 교체 뒤 다시 더한다. 원격 df는 원격에 실린 청크만 센다.
            staged_notices = [
                r[0]
                for r in target.execute(
                    f"SELECT DISTINCT notice_id FROM {chunks.stage} ORDER BY 1"
                ).fetchall()
            ]
            df_scope = "c.notice_id = ANY(%(ids)s::text[])"
            if staged_notices:
                repo.apply_search_token_df_delta(target, -1, df_scope, {"ids": staged_notices})

            specs = {s.table: s for s in (*SMALL_TABLES, chunks)}
            for table in MERGE_ORDER:
                spec = specs[table]
                casts = {"embedding": target_spec.column_type} if spec is chunks else None
                cur = target.execute(spec.merge_sql(casts))
                report.changed[table] = max(cur.rowcount, 0)

            pointer_changes = target_pointer != (snap.batch_id, snap.publish_seq)
            if (
                not replace
                and sum(report.changed.values()) == 0
                and not pointer_changes
                and not identity_changes
            ):
                report.noop = True
                log("바뀐 행이 없고 포인터도 같다: no-op (롤백)")
                raise psycopg.Rollback(tx)

            index_missing = repo.vector_index_params(target) is None
            if index_missing:
                target.execute(repo.maintenance_work_mem_statement(maintenance_work_mem))
                t0 = time.perf_counter()
                target.execute(schema.keyword_index_statement())  # 이미 있으면 그대로
                report.timings["gin_build"] = round(time.perf_counter() - t0, 3)
                statement = schema.hnsw_index_statement(m, ef, storage=target_spec.storage)
                t0 = time.perf_counter()
                target.execute(statement)
                report.index_build_seconds = round(time.perf_counter() - t0, 3)
                report.index_rebuilt = True
                report.index_spilled = any("maintenance_work_mem" in n for n in notices)
                log(
                    f"HNSW 인덱스 생성 {report.index_build_seconds}s "
                    f"(m={m}, ef_construction={ef}, maintenance_work_mem={maintenance_work_mem}"
                    + (", 메모리 초과로 디스크 사용" if report.index_spilled else "")
                    + ")"
                )
            t0 = time.perf_counter()
            for table in MERGE_ORDER:
                if report.changed.get(table) or replace:
                    target.execute(pgsql.SQL("ANALYZE {}").format(pgsql.Identifier(table)))
            report.timings["analyze"] = round(time.perf_counter() - t0, 3)

            target.execute(
                "UPDATE serving_pointer SET batch_id = %s, publish_seq = %s, published_at = now() "
                "WHERE id = 1",
                (snap.batch_id, snap.publish_seq),
            )
            report.pointer_switched = True
            if staged_notices:
                t0 = time.perf_counter()
                report.token_df_chunks = repo.apply_search_token_df_delta(
                    target, 1, df_scope, {"ids": staged_notices}
                )
                report.timings["token_df"] = round(time.perf_counter() - t0, 3)
            # 지금까지 실은 범위의 시작일 (범위를 좁혀 다시 돌려도 지우지 않으므로 최솟값)
            target.execute(
                """
                INSERT INTO schema_meta (key, value) VALUES ('published_since', %(since)s)
                ON CONFLICT (key) DO UPDATE SET value = CASE
                    WHEN %(replace)s THEN EXCLUDED.value
                    ELSE least(schema_meta.value, EXCLUDED.value) END
                """,
                {"since": since.isoformat(), "replace": replace},
            )
            target.execute(
                """
                INSERT INTO publish_runs (run_id, since, source_batch_id, source_publish_seq,
                                          embedding_storage, embedding_dim, replaced, changed,
                                          index_build_seconds, started_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    uuid.uuid4().hex,
                    since,
                    snap.batch_id,
                    snap.publish_seq,
                    target_spec.storage,
                    target_spec.dim,
                    replace,
                    json.dumps(report.changed),
                    report.index_build_seconds,
                    run_started[0] if run_started else None,
                ),
            )
    finally:
        target.remove_notice_handler(on_notice)
    if report.pointer_switched:
        log(f"게시: 원격 포인터 -> 순번 {snap.publish_seq} ({snap.batch_id})")


# ---------------------------------------------------------------------------
# 출력
# ---------------------------------------------------------------------------


def _mb(value: int | None) -> str:
    """바이트 -> 'x.x MB' (MiB 기준. deploy.sizing·Neon 한도 표기와 같은 단위)."""
    return "-" if value is None else f"{value / (1024 * 1024):,.1f} MB"


def format_counts(report: PublishReport) -> str:
    lines = [
        f"범위: base_date >= {report.since}, 공고 {report.notices_in_range}건"
        + (
            f" + 원격에 이미 있는 범위 밖 공고 {report.notices_carried_over}건"
            if report.notices_carried_over
            else ""
        ),
        f"임베딩: 원본 {report.source_embedding} -> 원격 {report.target_embedding}",
        f"임베딩 출처: 원본 {report.source_embedding_model or '(기록 없음)'} "
        f"-> 원격 현재 {report.target_embedding_model or '(기록 없음)'}",
        "",
        "| 테이블 | 원본 행 | 원본 행 바이트 | 원격 현재 행 |",
        "|---|---:|---:|---:|",
    ]
    for table in MERGE_ORDER:
        lines.append(
            f"| {table} | {report.source_rows.get(table, 0):,} | "
            f"{_mb(report.source_bytes.get(table))} | "
            f"{report.target_rows_before.get(table, 0):,} |"
        )
    lines += [
        "",
        f"옮길 공고(청크가 다름) {report.notices_to_stage}건, 청크 {report.chunk_rows_staged:,}행",
        f"원격 예상 크기 (전체 범위, 인덱스 포함): {_mb(report.estimated_target_bytes)}"
        + (f" / 상한 {_mb(report.max_target_bytes)}" if report.max_target_bytes else ""),
    ]
    if report.over_budget:
        lines.append("주의: 예상 크기가 상한을 넘는다. 실제 게시는 거부된다 (--max-target-mb).")
    if report.target_only_chunk_notices:
        lines.append(
            f"원격에만 청크가 있는 공고: {report.target_only_chunk_notices}건 (지우지 않음)"
        )
    if report.divergence:
        lines.append("주의: " + "; ".join(report.divergence))
    return "\n".join(lines)


def format_report(report: PublishReport) -> str:
    if report.dry_run:
        return format_counts(report)
    changed = ", ".join(f"{k} {v:,}" for k, v in report.changed.items() if v) or "없음"
    lines = [
        f"범위 base_date >= {report.since}: 공고 {report.notices_in_range}건, "
        f"임베딩 {report.source_embedding} -> {report.target_embedding} "
        f"({report.source_embedding_model or '출처 기록 없음'})",
        f"청크 스테이징: 공고 {report.notices_to_stage}건, {report.chunk_rows_staged:,}행",
        f"바뀐 행: {changed}",
        "결과: "
        + (
            "no-op (원격이 이미 같다)"
            if report.noop
            else f"포인터 교체 -> 순번 {report.source_publish_seq}"
        ),
    ]
    if report.index_rebuilt:
        lines.append(
            f"HNSW 빌드 {report.index_build_seconds}s"
            + (" (maintenance_work_mem 초과)" if report.index_spilled else "")
        )
    lines.append(f"원격 DB 크기: {_mb(report.target_bytes_after)}")
    lines.append("소요: " + ", ".join(f"{k} {v}s" for k, v in report.timings.items()))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def use_target_schema(conn: psycopg.Connection, name: str, *, create: bool) -> None:
    """원격 search_path를 '<name>, public'으로. create=False(dry-run)이고 스키마가 없으면
    public을 빼서 public의 테이블을 대상으로 착각하지 않게 한다."""
    ident = pgsql.Identifier(check_identifier(name))
    if create:
        conn.execute(pgsql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(ident))
    row = conn.execute("SELECT to_regnamespace(%s) IS NOT NULL", (name,)).fetchone()
    if row and row[0]:
        conn.execute(pgsql.SQL("SET search_path TO {}, public").format(ident))
    else:
        conn.execute(pgsql.SQL("SET search_path TO {}").format(ident))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m housing_rag.deploy.publish",
        description="로컬 게시본의 최근 공고를 원격 PostgreSQL로 옮긴다 (증분·멱등).",
    )
    p.add_argument("--source-env", default="DATABASE_URL", help="원본 주소 환경 변수 이름")
    p.add_argument("--target-env", default="NEON_DIRECT_URL", help="원격 주소 환경 변수 이름")
    p.add_argument("--since", required=True, type=date.fromisoformat, help="YYYY-MM-DD")
    p.add_argument(
        "--competition-since",
        type=date.fromisoformat,
        default=None,
        help="경쟁률 행의 공고일 하한 YYYY-MM-DD (기본: --since)",
    )
    p.add_argument("--dry-run", action="store_true", help="원격에 쓰지 않고 행 수·예상 크기만")
    p.add_argument("--storage", choices=schema.EMBEDDING_STORAGES, default=None)
    p.add_argument("--replace", action="store_true", help="원격 데이터를 비우고 다시 싣는다")
    index = p.add_mutually_exclusive_group()
    index.add_argument("--rebuild-index", dest="rebuild_index", action="store_true", default=None)
    index.add_argument("--keep-index", dest="rebuild_index", action="store_false")
    p.add_argument("--source-schema", default=None)
    p.add_argument("--target-schema", default=None)
    p.add_argument("--maintenance-work-mem", default=DEFAULT_MAINTENANCE_WORK_MEM)
    p.add_argument("--hnsw-m", type=int, default=None)
    p.add_argument("--hnsw-ef-construction", type=int, default=None)
    p.add_argument("--notices-per-copy", type=int, default=DEFAULT_NOTICES_PER_COPY)
    p.add_argument(
        "--max-target-mb",
        type=int,
        default=DEFAULT_MAX_TARGET_MB,
        help="원격 예상 크기 상한 MiB (기본: Neon Free 1 GB의 70%%). 0이면 검사 안 함",
    )
    p.add_argument("--env-file", default=".env")
    p.add_argument("--json", action="store_true", help="결과를 JSON으로도 출력")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        source_url = resolve_env_url(args.source_env, args.env_file)
        target_url = resolve_env_url(args.target_env, args.env_file)
        if source_url == target_url and args.source_schema == args.target_schema:
            raise DeployError("원본과 원격이 같은 DB·스키마다")
        source = connect(source_url, schema=args.source_schema, autocommit=False)
        target = connect(target_url, autocommit=True)
        try:
            if args.target_schema:
                use_target_schema(target, args.target_schema, create=not args.dry_run)
            report = publish_subset(
                source,
                target,
                args.since,
                storage=args.storage,
                dry_run=args.dry_run,
                replace=args.replace,
                rebuild_index=args.rebuild_index,
                maintenance_work_mem=args.maintenance_work_mem,
                hnsw_m=args.hnsw_m,
                hnsw_ef_construction=args.hnsw_ef_construction,
                notices_per_copy=args.notices_per_copy,
                competition_since=args.competition_since,
                max_target_bytes=(
                    args.max_target_mb * 1024 * 1024 if args.max_target_mb > 0 else None
                ),
            )
        finally:
            source.close()
            target.close()
    except (DeployError, repo.SchemaMismatchError, psycopg.Error, ValueError) as exc:
        print(f"publish 실패: {redact(exc)}", file=sys.stderr)
        return 1
    print(format_report(report))
    if args.json:
        print(redact(report.to_json()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
