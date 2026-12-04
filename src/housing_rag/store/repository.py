"""PostgreSQL 적재·게시 저장소 (psycopg3).

적재 순서 (Airflow 태스크 하나가 대략 함수 하나)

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
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, fields
from datetime import date
from typing import Any, Literal

import psycopg
from psycopg.types.json import Jsonb

from housing_rag.domain import (
    ChunkVersion,
    CompetitionRecord,
    DocumentKind,
    RegionStats,
    SourceDocument,
)
from housing_rag.store import schema
from housing_rag.store.tokenize import to_document_text

# ---------------------------------------------------------------------------
# 마이그레이션
# ---------------------------------------------------------------------------


class SchemaMismatchError(RuntimeError):
    """이미 만들어진 스키마가 요청(임베딩 차원, HNSW 파라미터)과 다를 때."""


class BatchStateError(RuntimeError):
    """배치 상태가 요청한 작업을 허용하지 않을 때 (예: 게시된 배치에 청크 적재)."""


# 수집 시각(timestamptz)을 데이터 기준일(date)로 바꿀 때 쓰는 시간대. 서비스 기준은 한국 시간.
DATA_TIMEZONE = "Asia/Seoul"


def vector_index_params(conn: psycopg.Connection) -> dict[str, int] | None:
    """현재 HNSW 인덱스의 생성 파라미터 {'m': .., 'ef_construction': ..}. 없으면 None."""
    row = conn.execute(
        "SELECT reloptions FROM pg_class WHERE oid = to_regclass(%s)",
        (schema.VECTOR_INDEX_NAME,),
    ).fetchone()
    if row is None:
        return None
    params: dict[str, int] = {}
    for option in row[0] or []:
        key, _, value = option.partition("=")
        if key in ("m", "ef_construction"):
            params[key] = int(value)
    return params


def apply_migrations(
    conn: psycopg.Connection,
    dim: int,
    *,
    hnsw_m: int | None = None,
    hnsw_ef_construction: int | None = None,
) -> None:
    """스키마를 만든다. 여러 번 호출해도 안전하다.

    - 기존 임베딩 차원과 다르면 SchemaMismatchError.
    - hnsw_m / hnsw_ef_construction은 인덱스를 처음 만들 때 쓰인다(None이면 기본값).
      인덱스가 이미 있는데 다른 값을 명시하면 CREATE INDEX IF NOT EXISTS가 조용히 옛 인덱스를
      남기므로 SchemaMismatchError를 던진다. 파라미터를 바꾸려면 rebuild_vector_index를 쓴다.
    """
    statements = schema.migration_statements(
        dim,
        hnsw_m=schema.DEFAULT_HNSW_M if hnsw_m is None else hnsw_m,
        hnsw_ef_construction=(
            schema.DEFAULT_HNSW_EF_CONSTRUCTION
            if hnsw_ef_construction is None
            else hnsw_ef_construction
        ),
    )
    with conn.transaction():
        for statement in statements:
            conn.execute(statement)
        row = conn.execute(
            "INSERT INTO schema_meta (key, value) VALUES ('embedding_dim', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = schema_meta.value "
            "RETURNING value",
            (str(dim),),
        ).fetchone()
        if row is None or int(row[0]) != dim:
            existing = None if row is None else row[0]
            raise SchemaMismatchError(f"기존 임베딩 차원 {existing} != 요청 {dim}")
        actual = vector_index_params(conn) or {}
        for key, requested in (("m", hnsw_m), ("ef_construction", hnsw_ef_construction)):
            if requested is not None and actual.get(key) != requested:
                raise SchemaMismatchError(
                    f"기존 HNSW {key}={actual.get(key)} != 요청 {requested} "
                    "(rebuild_vector_index로 다시 만들 것)"
                )


def rebuild_vector_index(conn: psycopg.Connection, *, m: int, ef_construction: int) -> None:
    """HNSW 파라미터 실험용: 인덱스를 지우고 새 파라미터로 다시 만든다."""
    statement = schema.hnsw_index_statement(m, ef_construction)
    with conn.transaction():
        conn.execute(f"DROP INDEX IF EXISTS {schema.VECTOR_INDEX_NAME}")
        conn.execute(statement)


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
# 배치 상태
# ---------------------------------------------------------------------------


def make_batch_id(checksums: Iterable[str], *, prefix: str = "batch") -> str:
    """입력 문서 체크섬 집합에서 결정적인 배치 ID를 만든다 (순서 무관)."""
    digest = hashlib.sha256("\n".join(sorted(set(checksums))).encode()).hexdigest()
    return f"{prefix}-{digest[:16]}"


def begin_batch(conn: psycopg.Connection, batch_id: str, *, data_as_of: date | None = None) -> str:
    """배치를 'loading'으로 시작한다. 현재 상태를 돌려준다.

    - 새 배치: 'loading'
    - failed/validated/loading 재실행: 이전 실행이 남긴 청크·닫기 예약을 지우고 'loading'으로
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
    "search_text",
)


def filter_new_chunk_versions(
    conn: psycopg.Connection, versions: Sequence[ChunkVersion]
) -> list[ChunkVersion]:
    """DB에 아직 없는 (chunk_key, valid_from_version)만 남긴다.

    증분 적재에서 임베딩 API를 부르기 전에 걸러 호출 수·비용을 줄이는 용도.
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
                embedding vector, search_text text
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
                        # 제목도 키워드 검색에 넣는다.
                        to_document_text(f"{chunk.heading} {chunk.text}"),
                    )
                )
        cur.execute(
            f"""
            INSERT INTO chunks (chunk_key, notice_id, document_id, page, end_page, item_no,
                                kind, heading, text, content_hash, metadata,
                                valid_from_version, valid_to_version, closed_by_document_id,
                                batch_id, embedding, search_tokens)
            SELECT chunk_key, notice_id, document_id, page, end_page, item_no,
                   kind, heading, text, content_hash, metadata,
                   valid_from_version, valid_to_version, closed_by_document_id,
                   %s, embedding, to_tsvector('{schema.TS_CONFIG}', search_text)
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
                embedding = EXCLUDED.embedding,
                search_tokens = EXCLUDED.search_tokens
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
    return PublishResult(
        True, batch_id, batch_id, closed_chunks=closed, deleted_chunks=deleted
    )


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
