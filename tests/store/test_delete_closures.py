"""삭제 닫기(closure_kind='delete'): DELETE 항목만 있는 정정공고도 게시할 수 있다.

docker compose up -d postgres
.venv\\Scripts\\python.exe -m pytest tests/store -m integration -q

테스트 데이터 (손으로 정한 기대값)
- 공고 N1, 원공고 D1(v1): 1항 "신청 자격 무주택", 2항 "소득 기준 120%", 3항 "특별 가점 항목"
  → 배치 b1로 게시. 공고 게시 버전 1.
- 정정공고 D2(v2):
  · 삭제만: 3항 삭제 → 3항 행 (D1:3:0, v1, valid_to=2, closed_by=D2), 새 청크 없음.
    게시 후 공고 게시 버전 2, 1·2항은 D1 청크가 v2 기준(valid_from=1)으로 인용, 3항은 안 보임.
  · 교체+삭제: 2항 교체(D2:2:0 "소득 기준 140%", v2), 3항 삭제 → 닫힘 2건 중 삭제 1건.
"""

from contextlib import nullcontext
from datetime import UTC, date, datetime

import pytest

from housing_rag.domain import (
    BlockKind,
    Chunk,
    ChunkVersion,
    DocumentKind,
    QueryConditions,
    SourceDocument,
)
from housing_rag.store import repository as repo
from housing_rag.store import schema
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.retrieval import HybridNoticeSearch

DIM = 16
EMBEDDER = HashingEmbedder(DIM)
QUERY = "소득 기준 신청 자격 특별 가점 항목"


def _doc(document_id: str, *, collected_at: datetime, correction_of: str | None = None):
    return SourceDocument(
        notice_id="N1",
        document_id=document_id,
        kind=DocumentKind.CORRECTION if correction_of else DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=collected_at.date(),
        collected_at=collected_at,
        checksum=f"sha-{document_id}",
        path=f"/snapshots/{document_id}.pdf",
        corrects_document_id=correction_of,
    )


def _chunk(document_id: str, item_no: str, text: str) -> Chunk:
    return Chunk(
        chunk_key=f"{document_id}:{item_no}:0",
        notice_id="N1",
        document_id=document_id,
        page=1,
        item_no=item_no,
        kind=BlockKind.TEXT,
        heading=f"{item_no}항",
        text=text,
        content_hash=f"hash-{document_id}-{item_no}",
    )


ITEM1 = _chunk("D1", "1", "신청 자격 무주택")
ITEM2 = _chunk("D1", "2", "소득 기준 120%")
ITEM3 = _chunk("D1", "3", "특별 가점 항목")
ITEM2_V2 = _chunk("D2", "2", "소득 기준 140%")

# 수집 시각(UTC) → 한국 날짜: 3/2 01:00Z = 3/2 10:00 KST, 3/9 20:00Z = 3/10 05:00 KST
ORIGINAL_AT = datetime(2026, 3, 2, 1, 0, tzinfo=UTC)
CORRECTION_AT = datetime(2026, 3, 9, 20, 0, tzinfo=UTC)


def _upsert(conn, batch_id: str, versions: list[ChunkVersion]) -> None:
    embeddings = EMBEDDER.embed([v.chunk.text for v in versions])
    repo.upsert_chunk_versions(conn, batch_id, versions, embeddings)


def _publish_original(conn) -> None:
    repo.apply_migrations(conn, DIM)
    repo.upsert_documents(conn, [_doc("D1", collected_at=ORIGINAL_AT)])
    repo.begin_batch(conn, "b1")
    repo.mark_notice_validating(conn, "N1", 1, batch_id="b1", document_id="D1")
    _upsert(conn, "b1", [ChunkVersion(c, 1) for c in (ITEM1, ITEM2, ITEM3)])
    repo.mark_batch_validated(conn, "b1")
    assert repo.publish_batch(conn, "b1").published
    repo.upsert_documents(conn, [_doc("D2", collected_at=CORRECTION_AT, correction_of="D1")])


def _closed(chunk: Chunk) -> ChunkVersion:
    """v1 청크를 정정공고 D2(v2)가 닫는 모양 (versioning.CorrectionResult.closed와 같음)."""
    return ChunkVersion(chunk, 1, 2, closed_by_document_id="D2")


def _citations(conn) -> list[tuple]:
    search = HybridNoticeSearch(lambda: nullcontext(conn), EMBEDDER)
    return sorted(
        (c.document_id, c.item_no, c.notice_version, c.valid_from_version)
        for c in search.search(QUERY, QueryConditions(), k=10)
    )


def _published_version(conn) -> int | None:
    return conn.execute("SELECT published_version FROM notices WHERE notice_id = 'N1'").fetchone()[
        0
    ]


def _chunk_rows(conn) -> list[tuple]:
    return conn.execute(
        "SELECT chunk_key, valid_from_version, valid_to_version, closed_by_document_id "
        "FROM chunks ORDER BY chunk_key, valid_from_version"
    ).fetchall()


# ---------------------------------------------------------------------------
# 단위: DB 없이 확인할 수 있는 것
# ---------------------------------------------------------------------------


def test_migration_adds_closure_kind_after_closures_table():
    statements = schema.migration_statements(8)
    joined = "\n".join(statements)
    assert (
        "ALTER TABLE chunk_closures ADD COLUMN IF NOT EXISTS closure_kind text "
        "NOT NULL DEFAULT 'replace'"
    ) in joined
    assert "CHECK (closure_kind IN ('replace', 'delete'))" in joined

    def index_of(fragment: str) -> int:
        return next(i for i, s in enumerate(statements) if fragment in s)

    create_closures = index_of("CREATE TABLE IF NOT EXISTS chunk_closures")
    add_kind = index_of("ADD COLUMN IF NOT EXISTS closure_kind")
    drop_check = index_of("DROP CONSTRAINT IF EXISTS chunk_closures_closure_kind_check")
    add_check = index_of("ADD CONSTRAINT chunk_closures_closure_kind_check")
    # 옛 DB도 같은 문장으로 올라오도록 CREATE TABLE에는 넣지 않는다
    assert "closure_kind" not in statements[create_closures]
    assert create_closures < add_kind < drop_check < add_check


def test_close_chunk_versions_rejects_unknown_kind_before_touching_db():
    with pytest.raises(ValueError, match="닫기 종류"):
        repo.close_chunk_versions(None, "b", [_closed(ITEM3)], kind="drop")  # type: ignore[arg-type]
    assert repo.CLOSURE_KINDS == ("replace", "delete")


# ---------------------------------------------------------------------------
# 통합: PostgreSQL
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_delete_only_closure_publishes_without_successor(pg_conn):
    _publish_original(pg_conn)
    repo.begin_batch(pg_conn, "b2")
    repo.mark_notice_validating(pg_conn, "N1", 2, batch_id="b2", document_id="D2")
    assert repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM3)], kind="delete") == 1
    assert pg_conn.execute(
        "SELECT chunk_key, valid_to_version, closed_by_document_id, closure_kind "
        "FROM chunk_closures"
    ).fetchall() == [("D1:3:0", 2, "D2", "delete")]
    repo.mark_batch_validated(pg_conn, "b2")

    # 검증 전: 3항이 아직 v1 기준으로 보인다
    assert ("D1", "3", 1, 1) in _citations(pg_conn)

    result = repo.publish_batch(pg_conn, "b2")
    assert result.published, result.reason
    assert (result.closed_chunks, result.deleted_chunks) == (1, 1)
    assert repo.current_serving_batch(pg_conn) == "b2"

    # 공고 버전 2로 올라가고, 3항은 사라지고, 1·2항은 원공고(valid_from=1)를 v2 기준으로 인용
    assert _published_version(pg_conn) == 2
    assert repo.notice_version_statuses(pg_conn, "N1") == {1: "published", 2: "published"}
    assert _citations(pg_conn) == [("D1", "1", 2, 1), ("D1", "2", 2, 1)]
    assert _chunk_rows(pg_conn) == [
        ("D1:1:0", 1, None, None),
        ("D1:2:0", 1, None, None),
        ("D1:3:0", 1, 2, "D2"),
    ]
    # 데이터 기준일: 명시하지 않았으므로 삭제 정정공고(D2)의 수집일 3/10 (KST)
    assert repo.published_data_as_of(pg_conn) == date(2026, 3, 10)


@pytest.mark.integration
def test_delete_only_bumps_published_version_without_notice_version_mark(pg_conn):
    """공고 버전 표시를 하지 않은 호출자도 닫는 버전(v2)으로 게시 버전이 오른다."""
    _publish_original(pg_conn)
    repo.begin_batch(pg_conn, "b2", data_as_of=date(2026, 3, 11))
    repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM3)], kind="delete")
    repo.mark_batch_validated(pg_conn, "b2")
    assert repo.publish_batch(pg_conn, "b2").published
    assert _published_version(pg_conn) == 2
    assert _citations(pg_conn) == [("D1", "1", 2, 1), ("D1", "2", 2, 1)]
    assert repo.published_data_as_of(pg_conn) == date(2026, 3, 11)


@pytest.mark.integration
@pytest.mark.parametrize("explicit", [False, True])
def test_replace_closure_without_successor_is_still_refused(pg_conn, explicit):
    _publish_original(pg_conn)
    repo.begin_batch(pg_conn, "b2")
    repo.mark_notice_validating(pg_conn, "N1", 2, batch_id="b2", document_id="D2")
    if explicit:
        repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM3)], kind="replace")
    else:  # 기본값은 교체 닫기 (옛 호출자)
        repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM3)])
    repo.mark_batch_validated(pg_conn, "b2")

    refused = repo.publish_batch(pg_conn, "b2")
    assert not refused.published
    assert refused.reason == "closure without successor: D1:3:0 v1->v2"
    assert refused.serving_batch_id == "b1"
    assert repo.batch_status(pg_conn, "b2") == "validated"
    # 아무것도 바뀌지 않았다
    assert _published_version(pg_conn) == 1
    assert ("D1:3:0", 1, None, None) in _chunk_rows(pg_conn)
    assert _citations(pg_conn) == [("D1", "1", 1, 1), ("D1", "2", 1, 1), ("D1", "3", 1, 1)]


@pytest.mark.integration
def test_deletion_whose_item_reopens_in_same_batch_is_refused(pg_conn):
    """삭제한다는 항목이 같은 버전에 다시 열리면 매핑이 어긋난 것이라 게시하지 않는다."""
    _publish_original(pg_conn)
    repo.begin_batch(pg_conn, "b2")
    _upsert(pg_conn, "b2", [ChunkVersion(ITEM2_V2, 2)])
    repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM2)], kind="delete")
    repo.mark_batch_validated(pg_conn, "b2")

    refused = repo.publish_batch(pg_conn, "b2")
    assert not refused.published
    assert refused.reason == "deletion with successor: D1:2:0 v1->v2"
    assert refused.serving_batch_id == "b1"
    assert _published_version(pg_conn) == 1
    assert ("D1:2:0", 1, None, None) in _chunk_rows(pg_conn)

    # 같은 내용을 교체로 고쳐 다시 적재하면 게시된다
    repo.begin_batch(pg_conn, "b2")
    _upsert(pg_conn, "b2", [ChunkVersion(ITEM2_V2, 2)])
    repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM2)], kind="replace")
    repo.mark_batch_validated(pg_conn, "b2")
    fixed = repo.publish_batch(pg_conn, "b2")
    assert fixed.published and (fixed.closed_chunks, fixed.deleted_chunks) == (1, 0)


@pytest.mark.integration
def test_deletion_whose_item_is_already_published_at_new_version_is_refused(pg_conn):
    """같은 항목의 v2 청크가 다른 배치로 이미 게시되어 있어도 삭제 닫기를 거부한다."""
    _publish_original(pg_conn)
    repo.begin_batch(pg_conn, "bp")
    _upsert(pg_conn, "bp", [ChunkVersion(ITEM2_V2, 2)])
    repo.mark_batch_validated(pg_conn, "bp")
    assert repo.publish_batch(pg_conn, "bp").published

    repo.begin_batch(pg_conn, "b3")
    repo.close_chunk_versions(pg_conn, "b3", [_closed(ITEM2)], kind="delete")
    repo.mark_batch_validated(pg_conn, "b3")
    refused = repo.publish_batch(pg_conn, "b3")
    assert refused.reason == "deletion with successor: D1:2:0 v1->v2"
    assert refused.serving_batch_id == "bp"


@pytest.mark.integration
def test_mixed_replace_and_delete_closures_publish_together(pg_conn):
    _publish_original(pg_conn)
    repo.begin_batch(pg_conn, "b2")
    repo.mark_notice_validating(pg_conn, "N1", 2, batch_id="b2", document_id="D2")
    _upsert(pg_conn, "b2", [ChunkVersion(ITEM2_V2, 2)])
    repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM2)])
    repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM3)], kind="delete")
    repo.mark_batch_validated(pg_conn, "b2")

    result = repo.publish_batch(pg_conn, "b2")
    assert result.published, result.reason
    assert (result.closed_chunks, result.deleted_chunks) == (2, 1)
    assert _published_version(pg_conn) == 2
    assert _citations(pg_conn) == [("D1", "1", 2, 1), ("D2", "2", 2, 2)]
    assert _chunk_rows(pg_conn) == [
        ("D1:1:0", 1, None, None),
        ("D1:2:0", 1, 2, "D2"),
        ("D1:3:0", 1, 2, "D2"),
        ("D2:2:0", 2, None, None),
    ]


@pytest.mark.integration
def test_rerun_can_change_closure_kind_and_db_rejects_unknown_kind(pg_conn):
    _publish_original(pg_conn)
    repo.begin_batch(pg_conn, "b2")
    repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM3)])
    # 같은 키를 다시 예약하면 마지막 호출의 종류로 바뀐다
    repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM3)], kind="delete")
    assert pg_conn.execute("SELECT closure_kind FROM chunk_closures").fetchall() == [("delete",)]

    psycopg = pytest.importorskip("psycopg")
    with pytest.raises(psycopg.errors.CheckViolation):
        pg_conn.execute(
            "INSERT INTO chunk_closures (batch_id, chunk_key, valid_from_version, "
            "valid_to_version, closure_kind) VALUES ('b2', 'D1:1:0', 1, 2, 'drop')"
        )


@pytest.mark.integration
def test_migration_adds_closure_kind_to_old_schema_in_place(pg_conn):
    """closure_kind가 없던 옛 DB(게시 대기 중인 닫기 예약 있음)를 그 자리에서 올린다."""
    _publish_original(pg_conn)
    repo.begin_batch(pg_conn, "b2")
    repo.mark_notice_validating(pg_conn, "N1", 2, batch_id="b2", document_id="D2")
    # 옛 모양: closure_kind 열(과 그 제약)이 없고, 옛 코드가 넣은 예약 행이 있다
    pg_conn.execute("ALTER TABLE chunk_closures DROP COLUMN closure_kind")
    pg_conn.execute(
        "INSERT INTO chunk_closures (batch_id, chunk_key, valid_from_version, valid_to_version, "
        "closed_by_document_id) VALUES ('b2', 'D1:3:0', 1, 2, 'D2')"
    )

    repo.apply_migrations(pg_conn, DIM)
    repo.apply_migrations(pg_conn, DIM)  # 올린 뒤에도 멱등

    # 옛 예약 행은 'replace'로 채워져 예전처럼 엄격한 검사를 받는다
    assert pg_conn.execute("SELECT chunk_key, closure_kind FROM chunk_closures").fetchall() == [
        ("D1:3:0", "replace")
    ]
    constraints = pg_conn.execute(
        "SELECT conname FROM pg_constraint "
        "WHERE conrelid = 'chunk_closures'::regclass AND contype = 'c'"
    ).fetchall()
    assert ("chunk_closures_closure_kind_check",) in constraints
    repo.mark_batch_validated(pg_conn, "b2")
    assert repo.publish_batch(pg_conn, "b2").reason == "closure without successor: D1:3:0 v1->v2"

    # 올라간 스키마에서 삭제로 다시 적재하면 게시된다
    repo.mark_batch_failed(pg_conn, "b2", "교체 닫기에 후속 청크 없음")
    repo.begin_batch(pg_conn, "b2")
    repo.close_chunk_versions(pg_conn, "b2", [_closed(ITEM3)], kind="delete")
    repo.mark_batch_validated(pg_conn, "b2")
    published = repo.publish_batch(pg_conn, "b2")
    assert published.published and published.deleted_chunks == 1
    assert _published_version(pg_conn) == 2
    assert _citations(pg_conn) == [("D1", "1", 2, 1), ("D1", "2", 2, 1)]
