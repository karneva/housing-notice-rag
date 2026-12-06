"""PostgreSQL 적재·게시 저장소 (psycopg3).

적재 순서 (Airflow 태스크 하나가 대략 함수 하나)

    apply_migrations(conn, embedder.dimension)    # 스키마 (embedding_dim·storage 기록)
    set_embedding_identity(conn, *embedding_identity_of(embedder), dim=embedder.dimension)
                                                  # 임베딩 출처 기록 (서빙이 비교·거절)
    upsert_documents(conn, docs)                  # 공고·문서 메타데이터
    begin_batch(conn, batch_id[, data_as_of])     # 배치 시작 (재실행이면 failed -> loading)
    mark_notice_validating(conn, nid, version)    # 화면: "새 정정공고 검증 중"
    upsert_chunk_versions(conn, batch_id, versions, embeddings)
    close_chunk_versions(conn, batch_id, closed)  # 정정으로 닫을 이전 버전 (게시 때 반영)
    close_chunk_versions(conn, batch_id, deleted, kind="delete")  # 삭제 항목 (후속 버전 없음)
    mark_batch_validated(conn, batch_id, stats)   # 또는 mark_batch_failed
    publish_batch(conn, batch_id)                 # 한 트랜잭션에서 포인터 교체

데이터 기준일 (응답 화면의 "데이터 기준일")
- 배치마다 data_as_of(날짜)를 기록한다. begin_batch에 명시하거나, 생략하면 게시할 때 그
  배치가 다룬 문서(청크·공고 버전·닫기 예약이 가리키는 문서)의 수집 시각(collected_at) 중
  가장 늦은 것을 한국 시간(DATA_TIMEZONE) 날짜로 바꿔 채운다.
- 서비스의 기준일(published_data_as_of)은 현재 게시본에 포함된 배치(publish_seq가 포인터
  이하) 기준일 중 가장 늦은 날짜다. 게시본이 없으면 None.

멱등성과 재실행
- 청크는 UNIQUE(chunk_key, valid_from_version) 한 행이다. 같은 키가 다시 오면
  · 게시된 배치가 가진 행: 손대지 않는다 (게시본은 불변, skipped)
  · 게시되지 않은 배치가 가진 행: 이 배치가 내용과 소유권을 넘겨받는다 (reowned)
  게시 안 된 행은 검색에 안 보이므로 넘겨받아도 서비스에 영향이 없다. 실패한 배치가 먼저
  넣은 정정 청크를 다른 ID의 다음 배치가 넘겨받지 못하면, 다음 배치가 게시될 때 이전
  버전만 닫히고 새 버전은 안 보이는 구멍이 생긴다.
- 배치 ID는 입력 문서 체크섬에서 결정적으로 만든다(make_batch_id). 실패·중단된 배치를
  같은 ID로 재실행하면 begin_batch가 이전 실행이 남긴 청크와 닫기 예약을 지우고 처음부터
  다시 적재한다. 검증에 실패한 내용을 그대로 이어받아 게시하는 일을 막기 위해서다.
- 청크 적재·닫기 예약은 'loading' 상태 배치에만 허용한다. 이미 게시된 배치 ID에 쓰면
  검증 없이 곧바로 검색에 보이기 때문이다.
- 닫기 예약에는 종류(closure_kind)가 있다. 게시할 때 종류마다 이렇게 확인하고, 어긋나면
  게시를 거부한다.
  · 'replace'(기본값, 정정본으로 교체): 같은 공고의 새 버전 청크가 (이 배치나 이미 게시된
    배치에) 있어야 한다. 없으면 "closure without successor". 이전 버전만 닫혀 조항이
    사라지는 일을 막는다.
  · 'delete'(정정공고의 DELETE 항목): 후속 청크 없이 닫히는 것이 정상이다. 대신 같은 항목
    (같은 공고·item_no)의 새 버전 청크가 있으면 "deletion with successor"로 거부한다.
    삭제한다고 해 놓고 같은 버전에 그 항목이 다시 열리면 매핑(REPLACE를 DELETE로 잘못
    적음)이나 버전 관리가 어긋난 것이라, 어느 쪽이 맞는지 사람이 봐야 한다.
  삭제는 호출자가 명시해야만 예외가 된다. 그래서 종류를 모르는 옛 호출자와 옛 DB의 예약
  행(마이그레이션 기본값 'replace')은 예전과 같은 엄격한 검사를 받는다.

트랜잭션
- 쓰기 함수는 모두 `with conn.transaction():` 블록 안에서 실행된다. autocommit=True
  연결을 넘기면 블록 하나가 곧 트랜잭션 하나다. 바깥 트랜잭션이 열려 있으면 savepoint가
  되므로 커밋은 호출자 책임이다.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, fields
from datetime import date
from typing import Any, Literal

import psycopg
from psycopg import sql as pgsql
from psycopg.types.json import Jsonb

from housing_rag.domain import (
    ChunkVersion,
    CompetitionRecord,
    DocumentKind,
    RegionStats,
    SourceDocument,
)
from housing_rag.ingest.correction_notice import (
    META_SECTION,
    NON_CITABLE_SECTIONS,
    CorrectionEntry,
    CorrectionNote,
    DocumentCorrectionNote,
)
from housing_rag.store import schema

# ---------------------------------------------------------------------------
# 마이그레이션
# ---------------------------------------------------------------------------


class SchemaMismatchError(RuntimeError):
    """이미 만들어진 스키마가 요청(임베딩 차원·저장 형식, HNSW 파라미터)과 다를 때."""


class BatchStateError(RuntimeError):
    """배치 상태가 요청한 작업을 허용하지 않을 때 (예: 게시된 배치에 청크 적재)."""


# 수집 시각(timestamptz)을 데이터 기준일(date)로 바꿀 때 쓰는 시간대. 서비스 기준은 한국 시간.
DATA_TIMEZONE = "Asia/Seoul"


# 인덱스는 항상 current_schema()(search_path의 첫 존재 스키마) 안에서만 찾고 지운다.
# to_regclass('이름')이나 스키마 없는 DROP INDEX는 search_path를 따라가므로, 현재 스키마에 인덱스가
# 없으면 뒤쪽 스키마(public의 운영 인덱스 등)를 잡는다.
_CURRENT_SCHEMA_INDEX_SQL = """
SELECT c.oid, c.reloptions
  FROM pg_class c
 WHERE c.relname = %s
   AND c.relkind = 'i'
   AND c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())"""


def current_schema_name(conn: psycopg.Connection) -> str:
    """current_schema(). search_path에 존재하는 스키마가 하나도 없으면 SchemaMismatchError."""
    row = conn.execute("SELECT current_schema()").fetchone()
    if row is None or row[0] is None:
        raise SchemaMismatchError("search_path에 존재하는 스키마가 없다")
    return str(row[0])


def index_exists(conn: psycopg.Connection, name: str) -> bool:
    """현재 스키마(current_schema())에 이 이름의 인덱스가 있는가."""
    return conn.execute(_CURRENT_SCHEMA_INDEX_SQL, (name,)).fetchone() is not None


def drop_index(conn: psycopg.Connection, name: str) -> None:
    """현재 스키마의 인덱스를 지운다 (없으면 아무것도 하지 않는다). 스키마 이름을 붙여 지우므로
    search_path 뒤쪽 스키마의 같은 이름 인덱스는 건드리지 않는다."""
    conn.execute(
        pgsql.SQL("DROP INDEX IF EXISTS {}.{}").format(
            pgsql.Identifier(current_schema_name(conn)), pgsql.Identifier(name)
        )
    )


def vector_index_params(conn: psycopg.Connection) -> dict[str, int] | None:
    """현재 스키마 HNSW 인덱스의 생성 파라미터 {'m': .., 'ef_construction': ..}. 없으면 None."""
    row = conn.execute(_CURRENT_SCHEMA_INDEX_SQL, (schema.VECTOR_INDEX_NAME,)).fetchone()
    if row is None:
        return None
    params: dict[str, int] = {}
    for option in row[1] or []:
        key, _, value = option.partition("=")
        if key in ("m", "ef_construction"):
            params[key] = int(value)
    return params


@dataclass(frozen=True)
class EmbeddingSpec:
    """chunks.embedding 열의 실제 저장 형식과 차원."""

    storage: schema.EmbeddingStorage
    dim: int

    @property
    def column_type(self) -> str:
        return schema.embedding_column_type(self.storage, self.dim)


# chunks.embedding 열 타입을 카탈로그에서 읽는다 (질의와 같은 search_path 해석).
# pgvector는 typmod = 차원.
EMBEDDING_COLUMN_SQL = """
SELECT t.typname, a.atttypmod
  FROM pg_attribute a
  JOIN pg_type t ON t.oid = a.atttypid
 WHERE a.attrelid = to_regclass('chunks')
   AND a.attname = 'embedding'
   AND NOT a.attisdropped"""

# 마이그레이션용: CREATE TABLE IF NOT EXISTS가 보는 스키마(current_schema())의 chunks만 본다.
# search_path 뒤쪽 스키마(public 등)의 같은 이름 테이블을 잘못 고치지 않게 한다.
_EMBEDDING_COLUMN_CURRENT_SCHEMA_SQL = """
SELECT t.typname, a.atttypmod
  FROM pg_attribute a
  JOIN pg_type t ON t.oid = a.atttypid
  JOIN pg_class c ON c.oid = a.attrelid
 WHERE c.relname = 'chunks'
   AND c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())
   AND a.attname = 'embedding'
   AND NOT a.attisdropped"""


def embedding_spec_from_rows(rows: Sequence[Sequence[Any]]) -> EmbeddingSpec | None:
    """EMBEDDING_COLUMN_SQL 결과 -> EmbeddingSpec. 열이 없거나 모르는 타입이면 None."""
    if not rows:
        return None
    typname, typmod = rows[0][0], rows[0][1]
    if typname not in schema.EMBEDDING_STORAGES or typmod is None or int(typmod) <= 0:
        return None
    return EmbeddingSpec(storage=typname, dim=int(typmod))


def embedding_spec(
    conn: psycopg.Connection, *, current_schema_only: bool = False
) -> EmbeddingSpec | None:
    """현재 chunks.embedding의 저장 형식과 차원. 테이블이 없으면 None.

    current_schema_only=True면 search_path의 첫 스키마(current_schema())만 본다.
    """
    sql = _EMBEDDING_COLUMN_CURRENT_SCHEMA_SQL if current_schema_only else EMBEDDING_COLUMN_SQL
    return embedding_spec_from_rows(conn.execute(sql).fetchall())


def vector_index_opclass(conn: psycopg.Connection) -> str | None:
    """현재 스키마 HNSW 인덱스의 연산자 클래스 이름 (예: 'halfvec_cosine_ops'). 없으면 None."""
    row = conn.execute(
        """
        SELECT opc.opcname
          FROM pg_index i
          JOIN pg_class c ON c.oid = i.indexrelid
          JOIN pg_opclass opc ON opc.oid = i.indclass[0]
         WHERE c.relname = %s
           AND c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())
        """,
        (schema.VECTOR_INDEX_NAME,),
    ).fetchone()
    return None if row is None else str(row[0])


# 저장 키워드 열(옛 스키마)이 있는가. 질의와 같은 search_path 해석(to_regclass('chunks')).
LEGACY_SEARCH_TOKENS_COLUMN_SQL = f"""
SELECT 1
  FROM pg_attribute a
 WHERE a.attrelid = to_regclass('chunks')
   AND a.attname = '{schema.LEGACY_SEARCH_TOKENS_COLUMN}'
   AND NOT a.attisdropped"""

# 현재 스키마의 키워드 tsvector 함수 본문 (없으면 행 없음)
_SEARCH_TOKENS_FUNCTION_SRC_SQL = """
SELECT p.prosrc
  FROM pg_proc p
 WHERE p.proname = %s
   AND p.pronamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())"""


def has_legacy_search_tokens(
    conn: psycopg.Connection, *, current_schema_only: bool = False
) -> bool:
    """chunks에 옛 저장 키워드 열(search_tokens)이 남아 있는가 (마이그레이션 전 DB).

    current_schema_only=True면 current_schema()의 chunks만 본다 (마이그레이션·게시 대상 확인용).
    """
    if not current_schema_only:
        return conn.execute(LEGACY_SEARCH_TOKENS_COLUMN_SQL).fetchone() is not None
    row = conn.execute(
        """
        SELECT 1
          FROM pg_attribute a
          JOIN pg_class c ON c.oid = a.attrelid
         WHERE c.relname = 'chunks'
           AND c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())
           AND a.attname = %s
           AND NOT a.attisdropped
        """,
        (schema.LEGACY_SEARCH_TOKENS_COLUMN,),
    ).fetchone()
    return row is not None


def _check_search_tokens_function(conn: psycopg.Connection) -> None:
    """현재 스키마의 키워드 tsvector 함수가 이 코드의 본문과 같은지 (없으면 통과).

    본문이 다른 같은 이름 함수를 CREATE OR REPLACE로 덮으면 그 함수로 만든 식 인덱스가 조용히
    틀린 값이 된다. 토큰 규칙을 바꿀 때는 함수 이름의 판을 올려 새 인덱스를 만들어야 한다.
    """
    row = conn.execute(_SEARCH_TOKENS_FUNCTION_SRC_SQL, (schema.SEARCH_TOKENS_FUNCTION,)).fetchone()
    if row is not None and str(row[0]).strip() != schema.search_tokens_function_body():
        raise SchemaMismatchError(
            f"키워드 tsvector 함수 {schema.SEARCH_TOKENS_FUNCTION}의 본문이 이 코드와 다르다. "
            "식 인덱스가 틀린 값이 되므로 덮어쓰지 않는다 (토큰 규칙을 바꿨다면 함수 판을 올릴 것)"
        )


def _change_embedding_column(
    conn: psycopg.Connection, existing: EmbeddingSpec, requested: EmbeddingSpec
) -> None:
    """임베딩 열의 형식·차원을 바꾼다. 빈 테이블일 때만 허용 (같은 트랜잭션 안에서 부를 것).

    행이 있으면 SchemaMismatchError. 저장된 임베딩을 다른 차원으로 바꿀 방법이 없고, 형식만
    바꾸는 변환도 조용히 정밀도를 잃으므로 새 스키마에 다시 적재하거나 deploy.publish
    --replace로 비우고 다시 싣게 한다.
    """
    row = conn.execute("SELECT count(*) FROM (SELECT 1 FROM chunks LIMIT 1) s").fetchone()
    if row is not None and int(row[0]) > 0:
        rows = conn.execute("SELECT count(*) FROM chunks").fetchone()
        count = 0 if rows is None else int(rows[0])
        raise SchemaMismatchError(
            f"임베딩 저장 형식 변경 거부: chunks에 {count}행이 있다 "
            f"(기존 {existing.column_type} != 요청 {requested.column_type}). "
            "빈 스키마에 새로 적재하거나 deploy.publish --replace로 비우고 다시 실을 것"
        )
    # 빈 테이블이라 USING 식은 타입 검사만 받고 실행되지 않는다. 옛 인덱스는 연산자 클래스가
    # 달라 그대로 둘 수 없으므로 지우고, 마이그레이션 문장이 새 형식으로 다시 만든다.
    drop_index(conn, schema.VECTOR_INDEX_NAME)
    conn.execute(
        f"ALTER TABLE chunks ALTER COLUMN embedding TYPE {requested.column_type} "
        f"USING NULL::{requested.column_type}"
    )


def apply_migrations(
    conn: psycopg.Connection,
    dim: int,
    *,
    storage: schema.EmbeddingStorage | None = None,
    hnsw_m: int | None = None,
    hnsw_ef_construction: int | None = None,
    create_vector_index: bool = True,
) -> EmbeddingSpec:
    """스키마를 만든다. 여러 번 호출해도 안전하다. 적용 후의 임베딩 열 형식을 돌려준다.

    - storage: 'vector'(float4) 또는 'halfvec'(float2). None이면 기존 열 형식을 그대로 쓰고,
      테이블이 없으면 'vector'로 만든다. 그래서 형식을 모르는 기존 호출자(apply_migrations(conn,
      dim))도 halfvec DB에서 그대로 돈다.
    - 기존 열과 차원·형식이 다르면: chunks가 비어 있으면 열을 바꾸고(인덱스도 새 연산자
      클래스로 다시 만든다), 행이 있으면 SchemaMismatchError (메시지에 행 수와 두 형식).
    - 실제 형식·차원은 schema_meta('embedding_dim', 'embedding_storage')에 기록한다.
    - hnsw_m / hnsw_ef_construction은 인덱스를 처음 만들 때 쓰인다(None이면 기본값).
      인덱스가 이미 있는데 다른 값을 명시하면 CREATE INDEX IF NOT EXISTS가 조용히 옛 인덱스를
      남기므로 SchemaMismatchError를 던진다. 파라미터를 바꾸려면 rebuild_vector_index를 쓴다.
    - create_vector_index=False면 HNSW 인덱스를 만들지 않는다(대량 적재 후 따로 만든다).
      이미 있는 인덱스는 지우지 않는다.
    - 키워드 검색은 저장 열이 아니라 식 GIN 인덱스(schema.SEARCH_TOKENS_FUNCTION)를 쓴다. 옛 DB의
      search_tokens 열은 지우고(공간은 VACUUM FULL 뒤에 돌아온다), 식 인덱스는 기존 행으로 새로
      만든다. 같은 이름 함수의 본문이 이 코드와 다르면 SchemaMismatchError.
    - 검색 토큰 문서 빈도(schema '키워드 질의 고르기')가 아직 없거나 다른 토큰 함수로 센 값이면
      지금 게시된 청크로 다시 센다(rebuild_search_token_df). 이미 있으면 건드리지 않는다.
    """
    if storage is not None:
        schema.check_storage(storage)
    with conn.transaction():
        existing = embedding_spec(conn, current_schema_only=True)
        target_storage = storage or (
            existing.storage if existing is not None else schema.DEFAULT_EMBEDDING_STORAGE
        )
        requested = EmbeddingSpec(storage=target_storage, dim=dim)
        statements = schema.migration_statements(
            dim,
            storage=target_storage,
            hnsw_m=schema.DEFAULT_HNSW_M if hnsw_m is None else hnsw_m,
            hnsw_ef_construction=(
                schema.DEFAULT_HNSW_EF_CONSTRUCTION
                if hnsw_ef_construction is None
                else hnsw_ef_construction
            ),
            include_vector_index=create_vector_index,
        )
        if existing is not None and existing != requested:
            _change_embedding_column(conn, existing, requested)
        _check_search_tokens_function(conn)
        for statement in statements:
            conn.execute(statement)
        actual = embedding_spec(conn, current_schema_only=True)
        if actual != requested:  # pragma: no cover - 위에서 맞췄으니 일어나면 버그
            raise SchemaMismatchError(f"임베딩 열 {actual} != 요청 {requested}")
        conn.execute(
            "INSERT INTO schema_meta (key, value) VALUES (%s, %s), (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (
                schema.META_EMBEDDING_DIM,
                str(actual.dim),
                schema.META_EMBEDDING_STORAGE,
                actual.storage,
            ),
        )
        # 검색 토큰 문서 빈도: 처음이거나(옛 DB) 다른 토큰 함수로 센 값이면 지금 청크로 센다.
        token_stats = search_token_stats(conn)
        if token_stats is None or not token_stats.current:
            rebuild_search_token_df(conn)
        opclass = vector_index_opclass(conn)
        if opclass is not None and opclass != schema.hnsw_opclass(actual.storage):
            raise SchemaMismatchError(
                f"HNSW 인덱스 연산자 클래스 {opclass}가 열 형식 {actual.storage}와 다르다 "
                "(rebuild_vector_index로 다시 만들 것)"
            )
        index_params = vector_index_params(conn)
        if index_params is not None:
            for key, requested_value in (
                ("m", hnsw_m),
                ("ef_construction", hnsw_ef_construction),
            ):
                if requested_value is not None and index_params.get(key) != requested_value:
                    raise SchemaMismatchError(
                        f"기존 HNSW {key}={index_params.get(key)} != 요청 {requested_value} "
                        "(rebuild_vector_index로 다시 만들 것)"
                    )
        return actual


def rebuild_vector_index(
    conn: psycopg.Connection,
    *,
    m: int,
    ef_construction: int,
    maintenance_work_mem: str | None = None,
) -> float:
    """HNSW 인덱스를 지우고 현재 열 형식에 맞는 연산자 클래스로 다시 만든다. 걸린 초를 돌려준다.

    파라미터 실험이나 대량 적재 뒤의 인덱스 생성에 쓴다. maintenance_work_mem('256MB' 등)을
    주면 이 트랜잭션 안에서만 올린다. 그래프가 메모리에 들어가야 빌드가 빠르다.
    """
    # 현재 스키마의 chunks만 본다. 없을 때 search_path 뒤쪽 chunks에 인덱스를 만들지 않게 한다.
    spec = embedding_spec(conn, current_schema_only=True)
    if spec is None:
        raise SchemaMismatchError(
            "현재 스키마에 chunks 테이블이 없다: apply_migrations를 먼저 부를 것"
        )
    statement = schema.hnsw_index_statement(m, ef_construction, storage=spec.storage)
    with conn.transaction():
        if maintenance_work_mem is not None:
            conn.execute(maintenance_work_mem_statement(maintenance_work_mem))
        drop_index(conn, schema.VECTOR_INDEX_NAME)
        started = time.perf_counter()
        conn.execute(statement)
        return time.perf_counter() - started


# ---------------------------------------------------------------------------
# 검색 토큰 문서 빈도 (store.schema '키워드 질의 고르기')
# ---------------------------------------------------------------------------


def citable_section_sql(alias: str = "c") -> str:
    """정정 안내 박스의 변경전·섞인 구역 청크를 빼는 조건 (검색·문서 빈도가 같은 식을 쓴다).

    값은 코드 상수라 직접 넣는다. 키가 없는 청크(박스 밖)는 COALESCE로 ''가 되어 포함된다.
    """
    if not alias.isidentifier():
        raise ValueError(f"별칭: {alias!r}")
    values = sorted(NON_CITABLE_SECTIONS)
    if not all(re.fullmatch(r"[a-z_]+", v) for v in [META_SECTION, *values]):
        raise ValueError(f"구역 키·이름은 소문자와 밑줄만: {META_SECTION!r}, {values}")
    listed = ", ".join(f"'{v}'" for v in values)
    return f"COALESCE({alias}.metadata->>'{META_SECTION}', '') NOT IN ({listed})"


# 문서 빈도가 세는 청크: 검색이 볼 수 있는 행 (게시 범위 + 현재 버전 + 인용 가능 구역).
# 별칭 c = chunks. {lateral}에 토큰 펼치기를 넣거나 비우고, {extra}에 AND 조건을 덧붙인다.
_DF_ROWS_SQL = f"""
  FROM chunks c{{lateral}}
  JOIN ingest_batches b ON b.batch_id = c.batch_id
  JOIN serving_pointer sp ON sp.id = 1
 WHERE b.publish_seq <= sp.publish_seq
   AND c.valid_to_version IS NULL
   AND {citable_section_sql("c")}{{extra}}"""

# 청크 하나의 고유 토큰 (tsvector의 lexeme은 이미 중복이 없다)
_CHUNK_TOKENS_LATERAL = (
    f"\n  CROSS JOIN LATERAL unnest(tsvector_to_array({schema.keyword_tsvector_sql('c')}))"
    " AS tok(token)"
)


def _df_rows(extra: str = "", *, tokens: bool) -> str:
    return _DF_ROWS_SQL.format(
        lateral=_CHUNK_TOKENS_LATERAL if tokens else "",
        extra=f"\n   AND ({extra})" if extra else "",
    )


@dataclass(frozen=True)
class SearchTokenStats:
    """search_token_stats 한 행. n_docs = 문서 빈도를 센 청크 수."""

    tokens_function: str
    n_docs: int

    @property
    def current(self) -> bool:
        """이 코드의 토큰 함수로 센 값인가 (다르면 다시 세야 한다)."""
        return self.tokens_function == schema.SEARCH_TOKENS_FUNCTION


# 문서 빈도 표 두 개가 질의가 보는 chunks와 같은 스키마에 있는가 (search_path 해석).
# 작업 스키마(search_path '<work>, public')에 표가 없을 때 public의 운영 문서 빈도를 읽거나
# 고치지 않게 한다: 다른 스키마의 표는 없는 것으로 본다 (검색은 옛 질의, 증분은 건너뜀).
TOKEN_DF_PRESENT_SQL = f"""
SELECT COALESCE((
    SELECT count(*) = 2
      FROM pg_class t
     WHERE t.oid IN (to_regclass('{schema.SEARCH_TOKEN_STATS_TABLE}'),
                     to_regclass('{schema.SEARCH_TOKEN_DF_TABLE}'))
       AND t.relnamespace = (SELECT relnamespace FROM pg_class
                              WHERE oid = to_regclass('chunks'))
), false) AS present"""


def search_token_df_present(conn: psycopg.Connection) -> bool:
    """문서 빈도 표가 chunks와 같은 스키마에 있는가 (TOKEN_DF_PRESENT_SQL)."""
    row = conn.execute(TOKEN_DF_PRESENT_SQL).fetchone()
    return bool(row and row[0])


def search_token_stats(conn: psycopg.Connection) -> SearchTokenStats | None:
    """문서 빈도 통계 행. 표나 행이 없으면 None (아직 세지 않은 DB).

    표가 chunks와 다른 스키마에만 있으면(작업 스키마 + public) 없는 것으로 본다.
    """
    if not search_token_df_present(conn):
        return None
    row = conn.execute(
        f"SELECT tokens_function, n_docs FROM {schema.SEARCH_TOKEN_STATS_TABLE} WHERE id = 1"
    ).fetchone()
    return None if row is None else SearchTokenStats(str(row[0]), int(row[1]))


def expected_search_token_df(conn: psycopg.Connection) -> tuple[dict[str, int], int]:
    """지금 청크에서 센 문서 빈도와 청크 수 (표에 쓰지 않는다; 검사·테스트용)."""
    rows = conn.execute(
        f"SELECT tok.token, count(*) {_df_rows(tokens=True)} GROUP BY tok.token"
    ).fetchall()
    count = conn.execute(f"SELECT count(*) {_df_rows(tokens=False)}").fetchone()
    return {str(t): int(n) for t, n in rows}, int(count[0]) if count else 0


def stored_search_token_df(conn: psycopg.Connection) -> dict[str, int]:
    """표에 저장된 문서 빈도 (검사·테스트용)."""
    rows = conn.execute(f"SELECT token, df FROM {schema.SEARCH_TOKEN_DF_TABLE}").fetchall()
    return {str(t): int(n) for t, n in rows}


def rebuild_search_token_df(conn: psycopg.Connection) -> int:
    """문서 빈도를 처음부터 다시 센다. 센 청크 수(n_docs)를 돌려준다.

    포인터 행을 잠가 게시(publish_batch)와 겹치지 않게 한다. 청크마다 토큰 함수를 한 번
    부르므로 약 0.25~0.3 ms/청크가 든다 (1년치 약 16.7만 청크에 약 1분).
    """
    with conn.transaction():
        conn.execute("SELECT 1 FROM serving_pointer WHERE id = 1 FOR UPDATE")
        conn.execute(f"DELETE FROM {schema.SEARCH_TOKEN_DF_TABLE}")
        conn.execute(
            f"INSERT INTO {schema.SEARCH_TOKEN_DF_TABLE} (token, df) "
            f"SELECT tok.token, count(*) {_df_rows(tokens=True)} GROUP BY tok.token"
        )
        row = conn.execute(f"SELECT count(*) {_df_rows(tokens=False)}").fetchone()
        n_docs = int(row[0]) if row else 0
        conn.execute(
            f"""
            INSERT INTO {schema.SEARCH_TOKEN_STATS_TABLE} (id, tokens_function, n_docs)
            VALUES (1, %s, %s)
            ON CONFLICT (id) DO UPDATE SET tokens_function = EXCLUDED.tokens_function,
                                           n_docs = EXCLUDED.n_docs, updated_at = now()
            """,
            (schema.SEARCH_TOKENS_FUNCTION, n_docs),
        )
    return n_docs


def apply_search_token_df_delta(
    conn: psycopg.Connection, sign: Literal[1, -1], where: str, params: Mapping[str, Any]
) -> int:
    """검색이 지금 볼 수 있는 청크 중 where(별칭 c)에 맞는 청크의 토큰을 문서 빈도에 더하거나
    뺀다(sign). 바뀐 청크 수를 돌려준다. 호출자의 트랜잭션 안에서 부른다.

    - 게시: 닫힐 청크를 닫기 전에 빼고(-1), 포인터를 옮긴 뒤 이 배치의 청크를 더한다(+1).
    - 원격 게시: 바뀐 공고의 청크를 병합 전에 빼고, 포인터 교체 뒤 더한다.
    통계 행이 없거나 다른 토큰 함수로 센 값이면 증분 대신 처음부터 다시 센다(스스로 고친다).
    0이 된 토큰 행은 지운다.
    """
    if sign not in (1, -1):
        raise ValueError(f"sign은 1 또는 -1: {sign!r}")
    if not search_token_df_present(conn):
        # 아직 마이그레이션하지 않은 DB (또는 표가 다른 스키마에만 있음):
        # apply_migrations가 처음 셀 때 반영된다
        return 0
    function_ready = conn.execute(
        "SELECT to_regprocedure(%s) IS NOT NULL",
        (f"{schema.SEARCH_TOKENS_FUNCTION}(text, text)",),
    ).fetchone()
    if not function_ready or not function_ready[0]:
        # 토큰 함수가 없는 모양(옛 저장 열 DB 등): 셀 수 없으니 통계 행을 지워 다음
        # 마이그레이션이 처음부터 다시 세게 한다 (어긋난 값으로 검색하지 않게).
        conn.execute(f"DELETE FROM {schema.SEARCH_TOKEN_STATS_TABLE}")
        return 0
    stats = search_token_stats(conn)
    if stats is None or not stats.current:
        rebuild_search_token_df(conn)
        return 0
    row = conn.execute(f"SELECT count(*) {_df_rows(where, tokens=False)}", params).fetchone()
    changed = int(row[0]) if row else 0
    if changed == 0:
        return 0
    conn.execute(
        f"""
        INSERT INTO {schema.SEARCH_TOKEN_DF_TABLE} AS t (token, df)
        SELECT tok.token, {sign} * count(*) {_df_rows(where, tokens=True)}
         GROUP BY tok.token
        ON CONFLICT (token) DO UPDATE SET df = t.df + EXCLUDED.df
        """,
        params,
    )
    if sign < 0:
        conn.execute(f"DELETE FROM {schema.SEARCH_TOKEN_DF_TABLE} WHERE df <= 0")
    conn.execute(
        f"UPDATE {schema.SEARCH_TOKEN_STATS_TABLE} "
        "SET n_docs = n_docs + %s, updated_at = now() WHERE id = 1",
        (sign * changed,),
    )
    return changed


@dataclass(frozen=True)
class EmbeddingIdentity:
    """schema_meta에 기록된 임베딩 출처. 기록이 없는 값은 None (옛 DB)."""

    provider: str | None = None
    model: str | None = None
    dim: int | None = None
    storage: str | None = None

    @property
    def recorded(self) -> bool:
        """공급자·모델이 둘 다 기록돼 있는지 (차원·형식은 apply_migrations가 늘 기록한다)."""
        return bool(self.provider and self.model)

    def same_space(self, other: EmbeddingIdentity) -> bool:
        """둘 다 기록돼 있고 같은 벡터 공간이면 True (schema.same_embedding_space + 차원)."""
        if not (self.recorded and other.recorded):
            return False
        if self.dim is not None and other.dim is not None and self.dim != other.dim:
            return False
        return schema.same_embedding_space(
            self.provider,
            self.model,  # type: ignore[arg-type]
            other.provider,
            other.model,  # type: ignore[arg-type]
        )


def _current_schema_table_exists(conn: psycopg.Connection, table: str) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM pg_class
         WHERE relname = %s AND relkind IN ('r', 'p')
           AND relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())
        """,
        (table,),
    ).fetchone()
    return row is not None


def get_embedding_identity(conn: psycopg.Connection) -> EmbeddingIdentity:
    """현재 스키마 schema_meta의 임베딩 출처. 테이블이 없으면 모두 None."""
    if not _current_schema_table_exists(conn, "schema_meta"):
        return EmbeddingIdentity()
    rows = conn.execute(
        "SELECT key, value FROM schema_meta WHERE key = ANY(%s)",
        (list(schema.EMBEDDING_IDENTITY_KEYS),),
    ).fetchall()
    meta = {str(k): str(v) for k, v in rows if v is not None}
    dim = meta.get(schema.META_EMBEDDING_DIM)
    return EmbeddingIdentity(
        provider=meta.get(schema.META_EMBEDDING_PROVIDER) or None,
        model=meta.get(schema.META_EMBEDDING_MODEL) or None,
        dim=int(dim) if dim else None,
        storage=meta.get(schema.META_EMBEDDING_STORAGE) or None,
    )


def set_embedding_identity(
    conn: psycopg.Connection,
    provider: str,
    model: str,
    *,
    dim: int | None = None,
) -> EmbeddingIdentity:
    """청크를 쓰는 쪽이 임베딩 출처를 schema_meta에 기록한다 (apply_migrations 뒤에 부른다).

    네 키를 함께 쓴다: embedding_provider·embedding_model(인자), embedding_dim·
    embedding_storage(실제 chunks.embedding 열에서 읽은 값). 서빙은 이 값으로 서빙 임베더가
    같은 공간인지 확인하고, 다르면 근거 카드를 거절한다(composition.check_stored_embedding).

    거부(SchemaMismatchError):
    - 현재 스키마에 chunks가 없다 (apply_migrations를 먼저).
    - dim을 주었는데 열 차원과 다르다 (임베더 차원 ≠ 테이블).
    - 이미 다른 공간(schema.same_embedding_space)이 기록돼 있고 chunks에 행이 있다. 다른 모델의
      벡터를 같은 테이블에 섞지 않는다. 빈 테이블이면 새 값으로 덮는다.
    같은 공간이면(예: local ↔ openai_compatible의 같은 bge-m3) 마지막으로 쓴 값을 남긴다.
    """
    provider, model = provider.strip(), model.strip()
    if not provider or not model:
        raise ValueError("임베딩 공급자·모델 이름이 비어 있다")
    with conn.transaction():
        spec = embedding_spec(conn, current_schema_only=True)
        if spec is None:
            raise SchemaMismatchError(
                "현재 스키마에 chunks 테이블이 없다: apply_migrations를 먼저 부를 것"
            )
        if dim is not None and dim != spec.dim:
            raise SchemaMismatchError(
                f"임베더 차원 {dim} != chunks.embedding {spec.column_type} ({provider}:{model})"
            )
        requested = EmbeddingIdentity(provider, model, spec.dim, spec.storage)
        current = get_embedding_identity(conn)
        if current.recorded and not current.same_space(requested):
            row = conn.execute("SELECT 1 FROM chunks LIMIT 1").fetchone()
            if row is not None:
                raise SchemaMismatchError(
                    f"임베딩 출처 변경 거부: chunks에 {current.provider}:{current.model} 벡터가 "
                    f"있다 (요청 {provider}:{model}). 새 스키마에 적재하거나 비우고 다시 실을 것"
                )
        conn.execute(
            "INSERT INTO schema_meta (key, value) VALUES (%s, %s), (%s, %s), (%s, %s), (%s, %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (
                schema.META_EMBEDDING_PROVIDER,
                provider,
                schema.META_EMBEDDING_MODEL,
                model,
                schema.META_EMBEDDING_DIM,
                str(spec.dim),
                schema.META_EMBEDDING_STORAGE,
                spec.storage,
            ),
        )
    return requested


def embedding_identity_of(embedder: Any) -> tuple[str, str]:
    """Embedder 객체의 (공급자, 모델). set_embedding_identity에 넘길 값.

    store.embedding의 구현은 provider·model 속성을 가진다. 없으면(HashingEmbedder 등)
    공급자는 클래스 이름에서 'Embedder'를 뗀 소문자, 모델은 공급자 이름과 같다
    (HashingEmbedder(64) → ('hashing', 'hashing'), llm.settings와 같은 규칙. 차원은 따로 기록).
    """
    provider = getattr(embedder, "provider", None)
    if not isinstance(provider, str) or not provider.strip():
        provider = type(embedder).__name__.removesuffix("Embedder").lower() or "unknown"
    model = getattr(embedder, "model", None)
    if not isinstance(model, str) or not model.strip():
        model = provider
    return provider, model


_MEMORY_SETTING = re.compile(r"[1-9][0-9]{0,6}(kB|MB|GB)")


def maintenance_work_mem_statement(value: str) -> str:
    """'SET LOCAL maintenance_work_mem = ...'. 값은 '64MB'처럼 숫자+단위만 받는다."""
    if not _MEMORY_SETTING.fullmatch(value):
        raise ValueError(f"maintenance_work_mem은 '256MB' 같은 형식이어야 한다: {value!r}")
    return f"SET LOCAL maintenance_work_mem = '{value}'"


# ---------------------------------------------------------------------------
# 공고·문서
# ---------------------------------------------------------------------------


def upsert_documents(conn: psycopg.Connection, documents: Iterable[SourceDocument]) -> int:
    """공고 행을 보장하고 문서 메타데이터를 넣거나 갱신한다. 처리한 문서 수를 돌려준다."""
    # 원공고를 먼저 넣는다 (정정공고가 같은 배치에 함께 올 수 있다).
    docs = sorted(documents, key=lambda d: d.kind != DocumentKind.ORIGINAL)
    if not docs:
        return 0
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO notices (notice_id) VALUES (%s) ON CONFLICT (notice_id) DO NOTHING",
            [(nid,) for nid in dict.fromkeys(d.notice_id for d in docs)],
        )
        cur.executemany(
            """
            INSERT INTO documents (document_id, notice_id, kind, corrects_document_id,
                                   checksum, base_date, collected_at, source_url,
                                   source_name, path)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (document_id) DO UPDATE SET
                checksum = EXCLUDED.checksum,
                collected_at = EXCLUDED.collected_at,
                source_url = EXCLUDED.source_url,
                path = EXCLUDED.path
            """,
            [
                (
                    d.document_id,
                    d.notice_id,
                    str(d.kind),
                    d.corrects_document_id,
                    d.checksum,
                    d.base_date,
                    d.collected_at,
                    d.source_url,
                    d.source_name,
                    d.path,
                )
                for d in docs
            ],
        )
    return len(docs)


def mark_notice_validating(
    conn: psycopg.Connection,
    notice_id: str,
    version: int,
    *,
    batch_id: str | None = None,
    document_id: str | None = None,
) -> None:
    """공고 버전을 '검증 중'으로 표시한다. 이미 게시된 버전은 되돌리지 않는다.

    - 어떤 배치든 이 공고를 이 버전 이상으로 게시하면 'published'로 바뀐다.
    - batch_id를 주면 그 배치가 실패했을 때 'failed'로, 재실행되면 다시 'validating'으로
      바뀐다. batch_id가 없으면 실패를 알 수 없어 게시될 때까지 'validating'으로 남는다.
    """
    with conn.transaction():
        conn.execute(
            "INSERT INTO notices (notice_id) VALUES (%s) ON CONFLICT (notice_id) DO NOTHING",
            (notice_id,),
        )
        conn.execute(
            """
            INSERT INTO notice_versions (notice_id, version, document_id, batch_id, status)
            VALUES (%s, %s, %s, %s, 'validating')
            ON CONFLICT (notice_id, version) DO UPDATE SET
                document_id = COALESCE(EXCLUDED.document_id, notice_versions.document_id),
                batch_id = COALESCE(EXCLUDED.batch_id, notice_versions.batch_id),
                status = 'validating',
                updated_at = now()
            WHERE notice_versions.status <> 'published'
            """,
            (notice_id, version, document_id, batch_id),
        )


def validating_versions(conn: psycopg.Connection, notice_id: str) -> list[int]:
    """화면 표시용: 검증 중인 공고 버전 목록 (오름차순)."""
    rows = conn.execute(
        "SELECT version FROM notice_versions "
        "WHERE notice_id = %s AND status = 'validating' ORDER BY version",
        (notice_id,),
    ).fetchall()
    return [r[0] for r in rows]


def notice_version_statuses(conn: psycopg.Connection, notice_id: str) -> dict[int, str]:
    """화면 표시용: {버전: 'validating' | 'published' | 'failed'}."""
    rows = conn.execute(
        "SELECT version, status FROM notice_versions WHERE notice_id = %s ORDER BY version",
        (notice_id,),
    ).fetchall()
    return {int(r[0]): str(r[1]) for r in rows}


# ---------------------------------------------------------------------------
# 정정 안내 박스 (정정 반영본 1쪽의 '정정내용' 박스)
# ---------------------------------------------------------------------------


def upsert_correction_note(
    conn: psycopg.Connection,
    batch_id: str,
    notice_id: str,
    document_id: str,
    note: CorrectionNote,
) -> bool:
    """문서의 정정 안내 박스를 배치에 싣는다. 쓰면 True.

    배치가 게시될 때 함께 보인다(청크와 같은 게시 규칙). 'loading' 배치에만 쓸 수 있다.
    같은 문서의 행이 이미 게시된 배치의 것이면 바꾸지 않는다(게시본은 불변) → False.
    문서 행(upsert_documents)이 먼저 있어야 한다.
    """
    entries = [entry.to_json() for entry in note.entries]
    with conn.transaction():
        _require_loading(conn, batch_id)
        written = conn.execute(
            """
            INSERT INTO correction_notes (document_id, notice_id, batch_id, correction_date,
                                          reason, entries)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (document_id) DO UPDATE SET
                notice_id = EXCLUDED.notice_id,
                batch_id = EXCLUDED.batch_id,
                correction_date = EXCLUDED.correction_date,
                reason = EXCLUDED.reason,
                entries = EXCLUDED.entries,
                updated_at = now()
            WHERE NOT EXISTS (
                SELECT 1 FROM ingest_batches b
                 WHERE b.batch_id = correction_notes.batch_id AND b.status = 'published')
            """,
            (document_id, notice_id, batch_id, note.correction_date, note.reason, Jsonb(entries)),
        ).rowcount
    return bool(written)


# 게시된 배치의 정정 안내 박스만 (serving_pointer 이하 순번). 정정일 순, 모르면 뒤로.
PUBLISHED_CORRECTION_NOTES_SQL = """
SELECT cn.notice_id, cn.document_id, cn.correction_date, cn.reason, cn.entries
  FROM correction_notes cn
  JOIN ingest_batches b ON b.batch_id = cn.batch_id
  JOIN serving_pointer sp ON sp.id = 1
 WHERE cn.notice_id = ANY(%(notice_ids)s::text[])
   AND b.publish_seq <= sp.publish_seq
 ORDER BY cn.notice_id, cn.correction_date NULLS LAST, cn.document_id"""


_CORRECTION_NOTE_COLUMNS = ("notice_id", "document_id", "correction_date", "reason", "entries")


def correction_note_from_row(row: Sequence[Any] | Mapping[str, Any]) -> DocumentCorrectionNote:
    """PUBLISHED_CORRECTION_NOTES_SQL 한 행 (튜플 행이나 dict_row 모두)."""
    values = [row[c] for c in _CORRECTION_NOTE_COLUMNS] if isinstance(row, Mapping) else row
    notice_id, document_id, correction_date, reason, entries = values
    return DocumentCorrectionNote(
        notice_id=str(notice_id),
        document_id=str(document_id),
        note=CorrectionNote(
            correction_date=correction_date,
            reason=reason,
            entries=tuple(CorrectionEntry.from_json(e) for e in entries or []),
        ),
    )


def published_correction_notes(
    conn: psycopg.Connection, notice_ids: Iterable[str]
) -> dict[str, list[DocumentCorrectionNote]]:
    """공고별 게시된 정정 안내 박스 (정정 이력). 없는 공고는 키가 없다."""
    ids = sorted(set(notice_ids))
    if not ids:
        return {}
    rows = conn.execute(PUBLISHED_CORRECTION_NOTES_SQL, {"notice_ids": ids}).fetchall()
    history: dict[str, list[DocumentCorrectionNote]] = {}
    for row in rows:
        note = correction_note_from_row(row)
        history.setdefault(note.notice_id, []).append(note)
    return history


# ---------------------------------------------------------------------------
# 배치 상태
# ---------------------------------------------------------------------------


def make_batch_id(checksums: Iterable[str], *, prefix: str = "batch") -> str:
    """입력 문서 체크섬 집합에서 결정적인 배치 ID를 만든다 (순서 무관)."""
    digest = hashlib.sha256("\n".join(sorted(set(checksums))).encode()).hexdigest()
    return f"{prefix}-{digest[:16]}"


def begin_batch(conn: psycopg.Connection, batch_id: str, *, data_as_of: date | None = None) -> str:
    """배치를 'loading'으로 시작한다. 현재 상태를 돌려준다.

    - 새 배치: 'loading'
    - failed/validated/loading 재실행: 이전 실행이 남긴 청크·닫기 예약·정정 안내 박스를 지우고
      'loading'으로
      되돌린다. 게시 전 배치의 행은 검색에 안 보이므로 지워도 안전하다. 지우지 않으면
      검증에 실패한 텍스트·임베딩이나 이번 실행에선 나오지 않는 청크가 그대로 게시된다.
    - 이미 published: 그대로 'published'. 이 ID로는 더 쓸 수 없다(쓰기 함수가 거부).

    data_as_of: 이 배치의 데이터 기준일. None이면 게시할 때 문서 수집 시각에서 채운다
    (모듈 설명 '데이터 기준일'). 재실행이면 이번 값으로 바꾼다(처음부터 다시 적재하므로).
    게시된 배치의 기준일은 바꾸지 않는다.
    """
    with conn.transaction():
        created = conn.execute(
            "INSERT INTO ingest_batches (batch_id, status, data_as_of) "
            "VALUES (%s, 'loading', %s) ON CONFLICT (batch_id) DO NOTHING",
            (batch_id, data_as_of),
        ).rowcount
        if created:
            return "loading"
        # 같은 배치의 게시·적재와 겹치지 않도록 행을 잠근다.
        row = conn.execute(
            "SELECT status, stats FROM ingest_batches WHERE batch_id = %s FOR UPDATE",
            (batch_id,),
        ).fetchone()
        assert row is not None
        previous_status, previous_stats = str(row[0]), row[1] or {}
        if previous_status == "published":
            return "published"

        conn.execute("DELETE FROM chunk_closures WHERE batch_id = %s", (batch_id,))
        conn.execute("DELETE FROM chunks WHERE batch_id = %s", (batch_id,))
        conn.execute("DELETE FROM correction_notes WHERE batch_id = %s", (batch_id,))
        conn.execute(
            "UPDATE notice_versions SET status = 'validating', updated_at = now() "
            "WHERE batch_id = %s AND status = 'failed'",
            (batch_id,),
        )
        history = {
            "reruns": int(previous_stats.get("reruns", 0)) + 1,
            "previous_status": previous_status,
        }
        if "failure_reason" in previous_stats:
            history["previous_failure_reason"] = previous_stats["failure_reason"]
        conn.execute(
            "UPDATE ingest_batches SET status = 'loading', stats = %s, data_as_of = %s, "
            "updated_at = now() WHERE batch_id = %s",
            (Jsonb(history), data_as_of, batch_id),
        )
    return "loading"


def _require_loading(conn: psycopg.Connection, batch_id: str) -> None:
    """쓰기 함수용 가드. 같은 트랜잭션 안에서 불러야 하며, 게시와 겹치지 않게 행을 잠근다."""
    row = conn.execute(
        "SELECT status FROM ingest_batches WHERE batch_id = %s FOR SHARE", (batch_id,)
    ).fetchone()
    if row is None:
        raise BatchStateError(f"모르는 배치 {batch_id}: begin_batch를 먼저 부를 것")
    if row[0] != "loading":
        raise BatchStateError(
            f"배치 {batch_id} 상태가 {row[0]}: 'loading' 배치에만 쓸 수 있다"
            + (" (게시된 배치는 새 ID로 적재할 것)" if row[0] == "published" else "")
        )


def mark_batch_validated(
    conn: psycopg.Connection, batch_id: str, stats: dict[str, Any] | None = None
) -> bool:
    """검증 통과 표시 (loading -> validated). 바뀌었으면 True."""
    with conn.transaction():
        cur = conn.execute(
            """
            UPDATE ingest_batches
               SET status = 'validated', stats = stats || %s, updated_at = now()
             WHERE batch_id = %s AND status = 'loading'
            """,
            (Jsonb(stats or {}), batch_id),
        )
        return cur.rowcount == 1


def mark_batch_failed(conn: psycopg.Connection, batch_id: str, reason: str) -> bool:
    """검증 실패 표시. 이미 게시된 배치는 바꾸지 않는다. 바뀌었으면 True."""
    with conn.transaction():
        cur = conn.execute(
            """
            UPDATE ingest_batches
               SET status = 'failed',
                   stats = stats || jsonb_build_object('failure_reason', %s::text),
                   updated_at = now()
             WHERE batch_id = %s AND status IN ('loading', 'validated')
            """,
            (reason, batch_id),
        )
        if cur.rowcount != 1:
            return False
        # 화면: 이 배치가 가져온 정정공고 버전은 '검증 실패' (재실행하면 다시 '검증 중')
        conn.execute(
            "UPDATE notice_versions SET status = 'failed', updated_at = now() "
            "WHERE batch_id = %s AND status = 'validating'",
            (batch_id,),
        )
        return True


def batch_status(conn: psycopg.Connection, batch_id: str) -> str | None:
    row = conn.execute(
        "SELECT status FROM ingest_batches WHERE batch_id = %s", (batch_id,)
    ).fetchone()
    return None if row is None else str(row[0])


# ---------------------------------------------------------------------------
# 청크 적재
# ---------------------------------------------------------------------------


def _check_closed_by(version: ChunkVersion) -> None:
    """닫히지 않은 버전에 닫은 문서가 붙어 있으면 청커·버전 관리 버그다."""
    if version.closed_by_document_id is not None and version.valid_to_version is None:
        raise ValueError(
            f"닫히지 않은 버전에 closed_by_document_id가 있다: {version.chunk.chunk_key}"
        )


def vector_literal(values: Sequence[float]) -> str:
    """pgvector 텍스트 입력 형식 '[0.1,0.2,...]'. NaN/inf는 거부한다."""
    parts = []
    for v in values:
        f = float(v)
        if not math.isfinite(f):
            raise ValueError("임베딩에 NaN/inf가 있다")
        parts.append(repr(f))
    return "[" + ",".join(parts) + "]"


_STAGING_COLUMNS = (
    "chunk_key",
    "notice_id",
    "document_id",
    "page",
    "end_page",
    "item_no",
    "kind",
    "heading",
    "text",
    "content_hash",
    "metadata",
    "valid_from_version",
    "valid_to_version",
    "closed_by_document_id",
    "embedding",
)


def filter_new_chunk_versions(
    conn: psycopg.Connection, versions: Sequence[ChunkVersion]
) -> list[ChunkVersion]:
    """DB에 아직 없는 (chunk_key, valid_from_version)만 남긴다.

    증분 적재에서 임베딩 API를 부르기 전에 걸러 호출 수·비용을 줄이는 용도.
    현재 운영 적재 경로는 이 함수를 호출하지 않는다(통합 테스트에서만 쓴다).
    """
    if not versions:
        return []
    rows = conn.execute(
        """
        SELECT c.chunk_key, c.valid_from_version
          FROM chunks c
          JOIN unnest(%s::text[], %s::int[]) AS k(chunk_key, valid_from_version)
            ON c.chunk_key = k.chunk_key AND c.valid_from_version = k.valid_from_version
        """,
        (
            [v.chunk.chunk_key for v in versions],
            [v.valid_from_version for v in versions],
        ),
    ).fetchall()
    existing = {(r[0], r[1]) for r in rows}
    return [v for v in versions if (v.chunk.chunk_key, v.valid_from_version) not in existing]


@dataclass(frozen=True)
class UpsertResult:
    """upsert_chunk_versions 결과.

    inserted: 새로 만든 행
    reowned:  게시 안 된 배치(실패한 배치·이 배치의 이전 호출)가 가진 행을 넘겨받아 덮어씀
    skipped:  이미 게시된 배치가 가진 행이라 건드리지 않음 (게시본은 불변)
    """

    inserted: int
    reowned: int
    skipped: int

    @property
    def written(self) -> int:
        """이 배치 소유가 된 행 수 (게시되면 보일 행)."""
        return self.inserted + self.reowned


def upsert_chunk_versions(
    conn: psycopg.Connection,
    batch_id: str,
    versions: Sequence[ChunkVersion],
    embeddings: Sequence[Sequence[float]],
) -> UpsertResult:
    """청크 버전과 임베딩을 넣는다. 배치는 'loading' 상태여야 한다.

    대량 적재를 위해 COPY로 임시 테이블에 올린 뒤, 한 번의
    INSERT ... SELECT ... ON CONFLICT (chunk_key, valid_from_version) DO UPDATE ... WHERE
    (기존 소유 배치가 게시되지 않았을 때만)로 옮긴다. 키가 유일하므로 중복 행은 생기지 않는다.
    """
    if len(versions) != len(embeddings):
        raise ValueError(f"청크 {len(versions)}건과 임베딩 {len(embeddings)}건 수가 다르다")
    if not versions:
        return UpsertResult(0, 0, 0)
    # 같은 키가 한 번에 두 번 오면 ON CONFLICT DO UPDATE가 같은 행을 두 번 고치려다 실패한다.
    # 청커 버그일 가능성이 커서 조용히 고르지 않고 알린다.
    seen: set[tuple[str, int]] = set()
    for version in versions:
        key = (version.chunk.chunk_key, version.valid_from_version)
        if key in seen:
            raise ValueError(f"같은 청크 버전이 두 번 들어왔다: {key}")
        seen.add(key)
        _check_closed_by(version)

    columns = ", ".join(_STAGING_COLUMNS)
    with conn.transaction(), conn.cursor() as cur:
        _require_loading(conn, batch_id)
        cur.execute(
            """
            CREATE TEMP TABLE _chunk_staging (
                chunk_key text, notice_id text, document_id text, page integer,
                end_page integer, item_no text, kind text, heading text, text text,
                content_hash text, metadata jsonb, valid_from_version integer,
                valid_to_version integer, closed_by_document_id text,
                embedding vector
            ) ON COMMIT DROP
            """
        )
        with cur.copy(f"COPY _chunk_staging ({columns}) FROM STDIN") as copy:
            for version, embedding in zip(versions, embeddings, strict=True):
                chunk = version.chunk
                copy.write_row(
                    (
                        chunk.chunk_key,
                        chunk.notice_id,
                        chunk.document_id,
                        chunk.page,
                        chunk.end_page,
                        chunk.item_no,
                        str(chunk.kind),
                        chunk.heading,
                        chunk.text,
                        chunk.content_hash,
                        json.dumps(chunk.metadata, ensure_ascii=False),
                        version.valid_from_version,
                        version.valid_to_version,
                        version.closed_by_document_id,
                        vector_literal(embedding),
                    )
                )
        cur.execute(
            """
            INSERT INTO chunks (chunk_key, notice_id, document_id, page, end_page, item_no,
                                kind, heading, text, content_hash, metadata,
                                valid_from_version, valid_to_version, closed_by_document_id,
                                batch_id, embedding)
            SELECT chunk_key, notice_id, document_id, page, end_page, item_no,
                   kind, heading, text, content_hash, metadata,
                   valid_from_version, valid_to_version, closed_by_document_id,
                   %s, embedding
              FROM _chunk_staging
            ON CONFLICT (chunk_key, valid_from_version) DO UPDATE SET
                notice_id = EXCLUDED.notice_id,
                document_id = EXCLUDED.document_id,
                page = EXCLUDED.page,
                end_page = EXCLUDED.end_page,
                item_no = EXCLUDED.item_no,
                kind = EXCLUDED.kind,
                heading = EXCLUDED.heading,
                text = EXCLUDED.text,
                content_hash = EXCLUDED.content_hash,
                metadata = EXCLUDED.metadata,
                valid_to_version = EXCLUDED.valid_to_version,
                closed_by_document_id = EXCLUDED.closed_by_document_id,
                batch_id = EXCLUDED.batch_id,
                embedding = EXCLUDED.embedding
            WHERE NOT EXISTS (
                SELECT 1 FROM ingest_batches owner
                 WHERE owner.batch_id = chunks.batch_id AND owner.status = 'published'
            )
            -- xmax = 0이면 새로 넣은 행, 아니면 UPDATE로 넘겨받은 행
            RETURNING (xmax = 0) AS inserted
            """,
            (batch_id,),
        )
        flags = [bool(r[0]) for r in cur.fetchall()]
        cur.execute("DROP TABLE _chunk_staging")
    inserted = sum(flags)
    reowned = len(flags) - inserted
    return UpsertResult(inserted, reowned, len(versions) - len(flags))


ClosureKind = Literal["replace", "delete"]
CLOSURE_REPLACE: ClosureKind = "replace"  # 정정본으로 교체: 게시 때 후속 버전 청크가 있어야 함
CLOSURE_DELETE: ClosureKind = "delete"  # 항목 삭제: 게시 때 같은 항목의 후속 청크가 없어야 함
CLOSURE_KINDS: tuple[ClosureKind, ...] = (CLOSURE_REPLACE, CLOSURE_DELETE)


def close_chunk_versions(
    conn: psycopg.Connection,
    batch_id: str,
    closed: Iterable[ChunkVersion],
    *,
    kind: ClosureKind = CLOSURE_REPLACE,
) -> int:
    """정정공고로 대체·삭제된 이전 청크 버전을 닫도록 '예약'한다. 예약한 건수를 돌려준다.

    closed의 각 항목은 (chunk_key, valid_from_version)로 기존 행을 가리키고
    valid_to_version에 닫을 버전(= 정정공고 버전)을, closed_by_document_id에 닫은 정정공고
    문서를 담는다(없으면 NULL로 기록). 실제 UPDATE는
    publish_batch가 포인터 교체와 같은 트랜잭션에서 한다. 검증이 끝나기 전에 닫으면
    새 버전은 아직 안 보이는데 옛 버전만 사라지는 구간이 생기기 때문이다.

    kind: 'replace'(기본값)는 정정본으로 교체하는 닫기, 'delete'는 정정공고의 DELETE 항목이다.
    게시할 때의 검사가 다르다(모듈 설명 '멱등성과 재실행'). 교체와 삭제가 섞인 정정공고는
    종류별로 한 번씩 부른다. 같은 (chunk_key, valid_from_version)를 다시 예약하면 마지막
    호출의 종류·버전으로 바뀐다.
    """
    if kind not in CLOSURE_KINDS:
        raise ValueError(f"모르는 닫기 종류 {kind!r}: {CLOSURE_KINDS} 중 하나")
    rows = []
    for version in closed:
        if version.valid_to_version is None:
            raise ValueError(f"닫을 버전이 없다: {version.chunk.chunk_key}")
        rows.append(
            (
                batch_id,
                version.chunk.chunk_key,
                version.valid_from_version,
                version.valid_to_version,
                version.closed_by_document_id,
                kind,
            )
        )
    if not rows:
        return 0
    with conn.transaction(), conn.cursor() as cur:
        _require_loading(conn, batch_id)
        cur.executemany(
            """
            INSERT INTO chunk_closures (batch_id, chunk_key, valid_from_version,
                                        valid_to_version, closed_by_document_id, closure_kind)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (batch_id, chunk_key, valid_from_version)
            DO UPDATE SET valid_to_version = EXCLUDED.valid_to_version,
                          closed_by_document_id = EXCLUDED.closed_by_document_id,
                          closure_kind = EXCLUDED.closure_kind
            """,
            rows,
        )
    return len(rows)


# ---------------------------------------------------------------------------
# 게시
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublishResult:
    published: bool
    batch_id: str
    serving_batch_id: str | None  # 호출 후 서비스가 보는 배치
    reason: str = ""
    closed_chunks: int = 0  # 이번 게시로 닫힌 이전 버전 수 (교체 + 삭제)
    deleted_chunks: int = 0  # 그중 삭제(closure_kind='delete')로 닫힌 수


def current_serving_batch(conn: psycopg.Connection) -> str | None:
    row = conn.execute("SELECT batch_id FROM serving_pointer WHERE id = 1").fetchone()
    return None if row is None else row[0]


def publish_batch(conn: psycopg.Connection, batch_id: str) -> PublishResult:
    """검증된 배치를 게시한다. 모든 변경은 한 트랜잭션이라 중간 상태가 보이지 않는다.

    다음 경우에는 아무것도 바꾸지 않고 마지막 게시본을 그대로 둔다.
    - 'validated'가 아닌 배치 (loading/failed/이미 published)
    - 'replace' 닫기 예약 중 같은 공고의 새 버전 청크가 이 배치에도, 이미 게시된 배치에도
      없는 것 (이전 버전만 닫혀 조항이 검색에서 사라진다): "closure without successor"
    - 'delete' 닫기 예약인데 같은 항목(공고·item_no)의 새 버전 청크가 이 배치나 이미 게시된
      배치에 있는 것 (삭제와 교체가 엇갈림): "deletion with successor"
    호출자는 배치를 실패 처리하면 된다. 도중에 예외가 나도 롤백되어 포인터는 그대로다.

    공고의 게시 버전은 이 배치가 가져온 버전(공고 버전 표시, 새 청크의 시작 버전, 닫기
    예약의 닫는 버전) 중 최댓값으로 올린다. 삭제만 있는 정정공고는 새 청크가 없으므로 닫는
    버전이 곧 새 공고 버전이다.

    검색 토큰 문서 빈도(schema '키워드 질의 고르기')도 같은 트랜잭션에서 고친다: 닫히는 청크를
    빼고 이 배치의 현재 청크를 더한다. 배치는 한 번만 게시되므로(validated -> published) 다시
    불러도 두 번 세지 않는다.
    """
    with conn.transaction():
        # 포인터 행을 먼저 잠가 동시 게시를 직렬화한다.
        pointer = conn.execute(
            "SELECT batch_id, publish_seq FROM serving_pointer WHERE id = 1 FOR UPDATE"
        ).fetchone()
        serving = None if pointer is None else pointer[0]
        row = conn.execute(
            "SELECT status FROM ingest_batches WHERE batch_id = %s FOR UPDATE", (batch_id,)
        ).fetchone()
        if row is None:
            return PublishResult(False, batch_id, serving, reason="unknown batch")
        if row[0] != "validated":
            return PublishResult(False, batch_id, serving, reason=f"status={row[0]}")

        orphans = conn.execute(
            """
            SELECT cl.chunk_key, cl.valid_from_version, cl.valid_to_version
              FROM chunk_closures cl
              JOIN chunks old
                ON old.chunk_key = cl.chunk_key AND old.valid_from_version = cl.valid_from_version
             WHERE cl.batch_id = %(b)s
               AND cl.closure_kind = 'replace'
               AND old.valid_to_version IS NULL
               AND NOT EXISTS (
                    SELECT 1
                      FROM chunks nw
                      JOIN ingest_batches nb ON nb.batch_id = nw.batch_id
                     WHERE nw.notice_id = old.notice_id
                       AND nw.valid_from_version = cl.valid_to_version
                       AND (nw.batch_id = %(b)s OR nb.status = 'published')
               )
             ORDER BY cl.chunk_key
             LIMIT 5
            """,
            {"b": batch_id},
        ).fetchall()
        if orphans:
            detail = ", ".join(f"{key} v{frm}->v{to}" for key, frm, to in orphans)
            return PublishResult(
                False, batch_id, serving, reason=f"closure without successor: {detail}"
            )
        # 삭제는 후속 청크 없이 닫히는 것이 정상이다. 같은 항목이 같은 버전에 다시 열리면
        # 삭제인지 교체인지 어긋난 것이라 게시하지 않는다.
        revived = conn.execute(
            """
            SELECT cl.chunk_key, cl.valid_from_version, cl.valid_to_version
              FROM chunk_closures cl
              JOIN chunks old
                ON old.chunk_key = cl.chunk_key AND old.valid_from_version = cl.valid_from_version
             WHERE cl.batch_id = %(b)s
               AND cl.closure_kind = 'delete'
               AND old.valid_to_version IS NULL
               AND EXISTS (
                    SELECT 1
                      FROM chunks nw
                      JOIN ingest_batches nb ON nb.batch_id = nw.batch_id
                     WHERE nw.notice_id = old.notice_id
                       AND nw.item_no = old.item_no
                       AND nw.valid_from_version = cl.valid_to_version
                       AND (nw.batch_id = %(b)s OR nb.status = 'published')
               )
             ORDER BY cl.chunk_key
             LIMIT 5
            """,
            {"b": batch_id},
        ).fetchall()
        if revived:
            detail = ", ".join(f"{key} v{frm}->v{to}" for key, frm, to in revived)
            return PublishResult(
                False, batch_id, serving, reason=f"deletion with successor: {detail}"
            )

        seq_row = conn.execute(
            "SELECT COALESCE(MAX(publish_seq), 0) + 1 FROM ingest_batches"
        ).fetchone()
        assert seq_row is not None
        seq = int(seq_row[0])

        # 데이터 기준일: 명시하지 않았으면 이 배치가 다룬 문서의 마지막 수집일로 채운다.
        conn.execute(
            f"""
            UPDATE ingest_batches b
               SET status = 'published', publish_seq = %(seq)s, updated_at = now(),
                   data_as_of = COALESCE(b.data_as_of, (
                       SELECT max((d.collected_at AT TIME ZONE '{DATA_TIMEZONE}')::date)
                         FROM documents d
                        WHERE d.document_id IN (
                              SELECT document_id FROM chunks WHERE batch_id = %(b)s
                              UNION
                              SELECT document_id FROM notice_versions WHERE batch_id = %(b)s
                              UNION
                              SELECT closed_by_document_id FROM chunk_closures
                               WHERE batch_id = %(b)s
                        )
                   ))
             WHERE b.batch_id = %(b)s
            """,
            {"seq": seq, "b": batch_id},
        )
        # 공고의 게시 버전 = 이 배치가 가져온 버전(공고 버전 표시·새 청크 시작 버전·닫기
        # 예약의 닫는 버전) 중 최댓값. 닫기 예약은 실제로 닫히는 행(아직 열린 행)만 센다.
        # 아래 UPDATE chunks가 행을 닫기 전에 계산해야 한다.
        conn.execute(
            """
            UPDATE notices n
               SET published_version = GREATEST(COALESCE(n.published_version, 0), v.version)
              FROM (
                    SELECT notice_id, MAX(version) AS version FROM (
                        SELECT notice_id, version FROM notice_versions WHERE batch_id = %(b)s
                        UNION ALL
                        SELECT notice_id, valid_from_version FROM chunks WHERE batch_id = %(b)s
                        UNION ALL
                        SELECT old.notice_id, cl.valid_to_version
                          FROM chunk_closures cl
                          JOIN chunks old
                            ON old.chunk_key = cl.chunk_key
                           AND old.valid_from_version = cl.valid_from_version
                         WHERE cl.batch_id = %(b)s AND old.valid_to_version IS NULL
                    ) s GROUP BY notice_id
                   ) v
             WHERE n.notice_id = v.notice_id
            """,
            {"b": batch_id},
        )
        # 검색 토큰 문서 빈도: 닫힐 청크(지금 검색에 보이는 현재 버전)를 닫기 전에 뺀다.
        apply_search_token_df_delta(
            conn,
            -1,
            "c.id IN (SELECT old.id FROM chunk_closures cl JOIN chunks old"
            " ON old.chunk_key = cl.chunk_key AND old.valid_from_version = cl.valid_from_version"
            " WHERE cl.batch_id = %(b)s)",
            {"b": batch_id},
        )
        # 정정공고로 대체·삭제된 이전 청크 버전을 닫는다.
        closed_kinds = conn.execute(
            """
            UPDATE chunks c
               SET valid_to_version = cl.valid_to_version,
                   closed_by_document_id = cl.closed_by_document_id
              FROM chunk_closures cl
             WHERE cl.batch_id = %s
               AND c.chunk_key = cl.chunk_key
               AND c.valid_from_version = cl.valid_from_version
               AND c.valid_to_version IS NULL
            RETURNING cl.closure_kind
            """,
            (batch_id,),
        ).fetchall()
        closed = len(closed_kinds)
        deleted = sum(1 for (kind,) in closed_kinds if kind == CLOSURE_DELETE)
        # 이 배치가 건드린 공고에서 게시 버전 이하인 '검증 중'·'실패' 표시를 '게시'로 바꾼다.
        # batch_id 없이 표시한 버전도 여기서 정리된다.
        conn.execute(
            """
            UPDATE notice_versions nv
               SET status = 'published', updated_at = now()
              FROM notices n
             WHERE n.notice_id = nv.notice_id
               AND nv.status <> 'published'
               AND nv.version <= n.published_version
               AND n.notice_id IN (
                    SELECT notice_id FROM notice_versions WHERE batch_id = %(b)s
                    UNION
                    SELECT notice_id FROM chunks WHERE batch_id = %(b)s
                    UNION
                    SELECT old.notice_id
                      FROM chunk_closures cl
                      JOIN chunks old
                        ON old.chunk_key = cl.chunk_key
                       AND old.valid_from_version = cl.valid_from_version
                     WHERE cl.batch_id = %(b)s
               )
            """,
            {"b": batch_id},
        )
        conn.execute(
            "UPDATE serving_pointer SET batch_id = %s, publish_seq = %s, published_at = now() "
            "WHERE id = 1",
            (batch_id, seq),
        )
        # 이제 보이는 이 배치의 현재 청크를 문서 빈도에 더한다 (포인터를 옮긴 뒤라야 보인다).
        apply_search_token_df_delta(conn, 1, "c.batch_id = %(b)s", {"b": batch_id})
    return PublishResult(True, batch_id, batch_id, closed_chunks=closed, deleted_chunks=deleted)


def published_data_as_of(conn: psycopg.Connection) -> date | None:
    """현재 게시본의 데이터 기준일. 게시본이 없거나 기준일을 모르면 None.

    게시본 = publish_seq가 포인터 이하인 배치 전부이므로, 그 배치들의 data_as_of 중 가장
    늦은 날짜를 쓴다. 보통은 포인터가 가리키는 마지막 배치의 값과 같다. 수집이 늦은
    배치(예: 실패했다가 며칠 뒤 재실행된 배치)가 나중에 게시되어도 기준일이 뒤로 가지 않게
    하려고 최댓값을 쓴다.
    """
    row = conn.execute(
        """
        SELECT max(b.data_as_of)
          FROM ingest_batches b
          JOIN serving_pointer sp ON sp.id = 1
         WHERE b.publish_seq <= sp.publish_seq
        """
    ).fetchone()
    return None if row is None else row[0]


class PublishedDataVersion:
    """domain.DataVersionTool 구현: 응답에 표시할 데이터 기준일.

    conn_factory: 호출마다 psycopg 연결(또는 풀의 pool.connection())을 주는 컨텍스트 매니저.
    """

    def __init__(self, conn_factory: Callable[[], AbstractContextManager[Any]]) -> None:
        self._conn_factory = conn_factory

    def data_as_of(self) -> date | None:
        with self._conn_factory() as conn:
            return published_data_as_of(conn)


# ---------------------------------------------------------------------------
# 경쟁률·지역 지표 (집계는 analytics 트랙이 SQL로 한다)
# ---------------------------------------------------------------------------


def upsert_competition_records(
    conn: psycopg.Connection, records: Iterable[CompetitionRecord]
) -> int:
    rows = [
        (
            r.notice_id,
            r.region,
            r.notice_date,
            r.supply_type,
            r.housing_type,
            r.supply_count,
            r.applicant_count,
            r.aggregation_unit,
        )
        for r in records
    ]
    if not rows:
        return 0
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO competition_records (notice_id, region, notice_date, supply_type,
                                             housing_type, supply_count, applicant_count,
                                             aggregation_unit)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (notice_id, supply_type, housing_type, aggregation_unit)
            DO UPDATE SET supply_count = EXCLUDED.supply_count,
                          applicant_count = EXCLUDED.applicant_count,
                          region = EXCLUDED.region,
                          notice_date = EXCLUDED.notice_date
            """,
            rows,
        )
    return len(rows)


# region_stats.indicator로 쓸 수 있는 이름 = domain.RegionStats의 지표 필드 (선언 순서)
REGION_INDICATORS: tuple[str, ...] = tuple(
    f.name for f in fields(RegionStats) if f.name not in ("region", "ref_date")
)


@dataclass(frozen=True)
class RegionIndicator:
    """지역 지표 한 값. 예: ("세종", "population", 390000.0, date(2025, 12, 31)).

    indicator는 REGION_INDICATORS 중 하나여야 한다. 모르는 이름을 받아 두면
    load_region_stats가 읽지 못해 조용히 사라지기 때문이다.
    """

    region: str
    indicator: str
    value: float
    ref_date: date

    def __post_init__(self) -> None:
        if self.indicator not in REGION_INDICATORS:
            raise ValueError(f"모르는 지역 지표 {self.indicator!r}: {REGION_INDICATORS} 중 하나")
        if not math.isfinite(float(self.value)):
            raise ValueError(f"지역 지표 값이 유한하지 않다: {self.region} {self.indicator}")


def upsert_region_stats(conn: psycopg.Connection, stats: Iterable[RegionIndicator]) -> int:
    rows = [(s.region, s.indicator, s.value, s.ref_date) for s in stats]
    if not rows:
        return 0
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO region_stats (region, indicator, value, ref_date)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (region, indicator, ref_date) DO UPDATE SET value = EXCLUDED.value
            """,
            rows,
        )
    return len(rows)


def load_region_stats(
    conn: psycopg.Connection, regions: Sequence[str] | None = None
) -> list[RegionStats]:
    """세로형 region_stats를 (지역, 기준일)마다 domain.RegionStats 한 개로 펼친다.

    - regions: 지역명 정확히 일치. None이면 전부, 빈 목록이면 빈 결과.
    - 그 기준일에 없는 지표는 None. REGION_INDICATORS에 없는 지표 행은 읽지 않는다.
    - (지역, 기준일) 오름차순. 기준일 이전 값만 쓰는 판단은 analytics가 한다.
    """
    rows = conn.execute(
        """
        SELECT region, ref_date, indicator, value
          FROM region_stats
         WHERE indicator = ANY(%(indicators)s::text[])
           AND (%(regions)s::text[] IS NULL OR region = ANY(%(regions)s::text[]))
         ORDER BY region, ref_date, indicator
        """,
        {
            "indicators": list(REGION_INDICATORS),
            "regions": None if regions is None else list(regions),
        },
    ).fetchall()
    pivoted: dict[tuple[str, date], dict[str, float]] = {}
    for region, ref_date, indicator, value in rows:
        pivoted.setdefault((region, ref_date), {})[indicator] = float(value)
    return [
        RegionStats(region=region, ref_date=ref_date, **values)
        for (region, ref_date), values in pivoted.items()
    ]


class PostgresRegionStats:
    """analytics.tools.RegionStatsSource 구현 (호출마다 연결을 빌려 전체 지표를 읽는다)."""

    def __init__(
        self,
        conn_factory: Callable[[], AbstractContextManager[Any]],
        *,
        regions: Sequence[str] | None = None,
    ) -> None:
        self._conn_factory = conn_factory
        self._regions = regions

    def region_stats(self) -> list[RegionStats]:
        with self._conn_factory() as conn:
            return load_region_stats(conn, self._regions)
