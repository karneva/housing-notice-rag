"""정정 안내 박스 저장(correction_notes)과 검색의 박스 구역 필터.

단위: 구역 필터 SQL이 모든 질의에 들어간다.
통합(PostgreSQL): 마이그레이션 멱등, 게시 전에는 안 보이고 게시 후 보임, 게시본 불변, 재실행 정리,
변경전·섞인 구역 청크는 검색에서 빠짐.
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from housing_rag.domain import (
    META_REGION,
    BlockKind,
    Chunk,
    DocumentKind,
    QueryConditions,
    SourceDocument,
)
from housing_rag.ingest.correction_notice import (
    META_SECTION,
    SECTION_AFTER,
    SECTION_BEFORE,
    SECTION_MIXED,
    SECTION_NOTICE,
    CorrectionAwareCitation,
    CorrectionEntry,
    CorrectionNote,
    DocumentCorrectionNote,
)
from housing_rag.ingest.versioning import initial_versions
from housing_rag.store import repository as repo
from housing_rag.store import schema
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.retrieval import (
    SECTION_FILTER_SQL,
    HybridNoticeSearch,
    build_keyword_query,
    build_vector_query,
)

DIM = 16
EMBEDDER = HashingEmbedder(DIM)
NOTICE = "2026000323"
DOC = "applyhome-2026000323-1929369-3"
NOTE = CorrectionNote(
    date(2026, 8, 6),
    "친환경주택의 성능 수준이 오표기되어 2026.08.06. 다음과 같이 정정합니다.",
    (CorrectionEntry(71, "친환경주택의 성능 수준", "적용여부: 적용", "적용여부: 미적용"),),
)


# --- 단위 ----------------------------------------------------------------------


def test_section_filter_excludes_before_and_mixed_only() -> None:
    assert (
        f"COALESCE(c.metadata->>'{META_SECTION}', '') NOT IN "
        f"('{SECTION_BEFORE}', '{SECTION_MIXED}')"
    ) == SECTION_FILTER_SQL


@pytest.mark.parametrize("filter_mode", ["pre", "post"])
@pytest.mark.parametrize("current_only", [True, False])
def test_every_query_applies_section_filter(filter_mode: str, current_only: bool) -> None:
    common = dict(k=3, filter_mode=filter_mode, current_only=current_only)
    vector_sql, _ = build_vector_query([1.0], **common)  # type: ignore[arg-type]
    keyword_sql, _ = build_keyword_query("보일러", **common)  # type: ignore[arg-type]
    for sql in (vector_sql, keyword_sql):
        assert SECTION_FILTER_SQL in sql


def test_correction_notes_table_is_created_before_column_migrations() -> None:
    statements = schema.migration_statements(DIM)
    create = next(i for i, s in enumerate(statements) if "correction_notes (" in s)
    first_alter = min(i for i, s in enumerate(statements) if "ADD COLUMN IF NOT EXISTS" in s)
    assert create < first_alter
    assert "IF NOT EXISTS" in statements[create]


# --- 통합 ----------------------------------------------------------------------


def _doc(document_id: str = DOC) -> SourceDocument:
    return SourceDocument(
        notice_id=NOTICE,
        document_id=document_id,
        kind=DocumentKind.CORRECTION,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=date(2026, 7, 31),
        collected_at=datetime(2026, 12, 4, 9, 0),
        checksum=f"sha-{document_id}",
        path=f"/snapshots/{document_id}.pdf",
    )


def _chunk(key: str, text: str, section: str | None, page: int = 1) -> Chunk:
    metadata = {META_REGION: "세종특별자치시"}
    if section:
        metadata[META_SECTION] = section
    return Chunk(
        chunk_key=f"{DOC}:{key}:0",
        notice_id=NOTICE,
        document_id=DOC,
        page=page,
        item_no=key,
        kind=BlockKind.TABLE,
        heading="",
        text=text,
        content_hash=f"hash-{key}",
        metadata=metadata,
    )


def _load(conn, batch_id: str, chunks: list[Chunk], note: CorrectionNote | None = NOTE) -> None:  # noqa: ANN001
    repo.upsert_documents(conn, [_doc()])
    repo.begin_batch(conn, batch_id)
    versions = initial_versions(chunks)
    repo.upsert_chunk_versions(
        conn, batch_id, versions, EMBEDDER.embed([v.chunk.text for v in versions])
    )
    if note is not None:
        assert repo.upsert_correction_note(conn, batch_id, NOTICE, DOC, note)
    repo.mark_batch_validated(conn, batch_id, {})


@pytest.mark.integration
def test_migration_is_idempotent_and_creates_correction_notes(pg_conn) -> None:  # noqa: ANN001
    repo.apply_migrations(pg_conn, DIM)
    repo.apply_migrations(pg_conn, DIM)
    columns = {
        r[0]
        for r in pg_conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'correction_notes' AND table_schema = current_schema()"
        ).fetchall()
    }
    assert columns == {
        "document_id",
        "notice_id",
        "batch_id",
        "correction_date",
        "reason",
        "entries",
        "updated_at",
    }


@pytest.mark.integration
def test_note_is_visible_only_after_publish_and_published_note_is_immutable(pg_conn) -> None:  # noqa: ANN001
    repo.apply_migrations(pg_conn, DIM)
    _load(pg_conn, "b1", [_chunk("■2", "적용여부: 미적용", SECTION_AFTER)])

    assert repo.published_correction_notes(pg_conn, [NOTICE]) == {}
    assert repo.publish_batch(pg_conn, "b1").published
    expected = DocumentCorrectionNote(NOTICE, DOC, NOTE)
    assert repo.published_correction_notes(pg_conn, [NOTICE, "other"]) == {NOTICE: [expected]}

    # 같은 문서의 박스를 다른 배치에서 다시 써도 게시본은 바뀌지 않는다
    repo.begin_batch(pg_conn, "b2")
    changed = CorrectionNote(None, "바뀐 사유", ())
    assert not repo.upsert_correction_note(pg_conn, "b2", NOTICE, DOC, changed)
    assert repo.published_correction_notes(pg_conn, [NOTICE]) == {NOTICE: [expected]}
    assert repo.published_correction_notes(pg_conn, []) == {}


@pytest.mark.integration
def test_rerun_of_failed_batch_clears_its_note(pg_conn) -> None:  # noqa: ANN001
    repo.apply_migrations(pg_conn, DIM)
    _load(pg_conn, "b1", [_chunk("■2", "적용여부: 미적용", SECTION_AFTER)])
    repo.mark_batch_failed(pg_conn, "b1", "검증 실패")
    assert pg_conn.execute("SELECT count(*) FROM correction_notes").fetchone()[0] == 1

    repo.begin_batch(pg_conn, "b1")  # 재실행: 이전 실행이 남긴 박스를 지운다
    assert pg_conn.execute("SELECT count(*) FROM correction_notes").fetchone()[0] == 0


@pytest.mark.integration
def test_search_never_returns_before_or_mixed_box_chunks(pg_conn) -> None:  # noqa: ANN001
    from contextlib import nullcontext

    repo.apply_migrations(pg_conn, DIM)
    text = "고효율 가정용보일러 (다목) | 적용여부: {}"
    chunks = [
        _chunk("■0", "입주자모집공고(정정) 다음과 같이 정정합니다", SECTION_NOTICE),
        _chunk("■1", text.format("적용"), SECTION_BEFORE),
        _chunk("■2", text.format("미적용"), SECTION_AFTER),
        _chunk("■9", "고효율 가정용보일러 기존 적용 / 정정 미적용", SECTION_MIXED),
        _chunk("12-■3", text.format("미적용") + " | 비 고: 지역난방", None, page=71),
    ]
    _load(pg_conn, "b1", chunks)
    assert repo.publish_batch(pg_conn, "b1").published

    for mode in ("hybrid", "vector", "keyword"):
        search = HybridNoticeSearch(lambda: nullcontext(pg_conn), EMBEDDER, mode=mode)
        cited = search.search("고효율 가정용보일러 적용여부", QueryConditions(region="세종"), k=10)
        assert {c.item_no for c in cited} <= {"■0", "■2", "12-■3"}, mode
        assert all(isinstance(c, CorrectionAwareCitation) for c in cited)
        assert not any(c.quote.endswith("적용여부: 적용") for c in cited)
        by_item = {c.item_no: c for c in cited}
        if "■2" in by_item:
            assert by_item["■2"].section == SECTION_AFTER
            assert by_item["■2"].document_note == NOTE
        assert all(c.notice_history == (DocumentCorrectionNote(NOTICE, DOC, NOTE),) for c in cited)

    # 실험용 current_only=False에서도 뺀다
    search = HybridNoticeSearch(lambda: nullcontext(pg_conn), EMBEDDER, current_only=False)
    cited = search.search("고효율 가정용보일러 적용여부", QueryConditions(), k=10)
    assert {c.item_no for c in cited}.isdisjoint({"■1", "■9"})
