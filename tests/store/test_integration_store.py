"""실제 PostgreSQL + pgvector 통합 테스트.

docker compose up -d postgres
.venv\\Scripts\\python.exe -m pytest tests/store -m integration -q
"""

from contextlib import nullcontext
from datetime import UTC, date, datetime

import pytest

from housing_rag.domain import (
    META_REGION,
    META_SUPPLY_TYPES,
    BlockKind,
    Chunk,
    ChunkVersion,
    CompetitionRecord,
    DocumentKind,
    QueryConditions,
    RegionStats,
    SourceDocument,
)
from housing_rag.store import repository as repo
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.retrieval import HybridNoticeSearch

pytestmark = pytest.mark.integration

DIM = 16
EMBEDDER = HashingEmbedder(DIM)


def _doc(
    notice_id: str,
    document_id: str,
    *,
    correction_of: str | None = None,
    collected_at: datetime = datetime(2026, 3, 3, 9, 0),
) -> SourceDocument:
    return SourceDocument(
        notice_id=notice_id,
        document_id=document_id,
        kind=DocumentKind.CORRECTION if correction_of else DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=date(2026, 3, 2),
        collected_at=collected_at,
        checksum=f"sha-{document_id}",
        path=f"/snapshots/{document_id}.pdf",
        corrects_document_id=correction_of,
    )


def _chunk(
    notice_id: str,
    document_id: str,
    item_no: str,
    text: str,
    *,
    page: int = 1,
    end_page: int | None = None,
    **metadata: str,
) -> Chunk:
    return Chunk(
        chunk_key=f"{document_id}:{item_no}:0",
        notice_id=notice_id,
        document_id=document_id,
        page=page,
        item_no=item_no,
        kind=BlockKind.TEXT,
        heading=f"{item_no}항",
        text=text,
        content_hash=f"hash-{document_id}-{item_no}-{len(text)}",
        metadata=dict(metadata),
        end_page=end_page,
    )


def _upsert(conn, batch_id: str, versions: list[ChunkVersion]) -> repo.UpsertResult:
    embeddings = EMBEDDER.embed([v.chunk.text for v in versions])
    return repo.upsert_chunk_versions(conn, batch_id, versions, embeddings)


def _load(conn, batch_id: str, versions: list[ChunkVersion]) -> repo.UpsertResult:
    repo.begin_batch(conn, batch_id)
    return _upsert(conn, batch_id, versions)


def _rows(conn) -> list[tuple]:
    return conn.execute(
        "SELECT chunk_key, valid_from_version, valid_to_version, batch_id, text "
        "FROM chunks ORDER BY chunk_key, valid_from_version"
    ).fetchall()


def _search(conn, **kwargs) -> HybridNoticeSearch:
    return HybridNoticeSearch(lambda: nullcontext(conn), EMBEDDER, **kwargs)


def _count(conn, sql: str, params=()) -> int:
    return conn.execute(sql, params).fetchone()[0]


# ---------------------------------------------------------------------------


def test_migrations_create_schema_and_are_idempotent(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    repo.apply_migrations(pg_conn, DIM)  # 두 번째도 오류 없이 통과

    tables = {
        r[0]
        for r in pg_conn.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
        ).fetchall()
    }
    assert {
        "notices",
        "documents",
        "notice_versions",
        "ingest_batches",
        "chunks",
        "chunk_closures",
        "serving_pointer",
        "competition_records",
        "region_stats",
    } <= tables
    assert _count(pg_conn, "SELECT count(*) FROM serving_pointer") == 1
    assert repo.current_serving_batch(pg_conn) is None

    indexdef = pg_conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'chunks_embedding_hnsw' "
        "AND schemaname = current_schema()"
    ).fetchone()[0]
    assert "hnsw" in indexdef and "vector_cosine_ops" in indexdef
    assert "m='16'" in indexdef and "ef_construction='64'" in indexdef

    # 행이 있으면 차원 변경을 거부한다 (빈 테이블 변경은 test_embedding_storage_integration)
    repo.upsert_documents(pg_conn, [_doc("N1", "D1")])
    _load(pg_conn, "b1", [ChunkVersion(_chunk("N1", "D1", "1", "본문"), 1)])
    with pytest.raises(repo.SchemaMismatchError, match="1행"):
        repo.apply_migrations(pg_conn, 32)


def test_migrations_refuse_silently_keeping_old_hnsw_params(pg_conn):
    repo.apply_migrations(pg_conn, DIM, hnsw_m=16)
    assert repo.vector_index_params(pg_conn) == {"m": 16, "ef_construction": 64}
    # 다른 값을 명시하면 IF NOT EXISTS가 옛 인덱스를 남기므로 예외
    with pytest.raises(repo.SchemaMismatchError):
        repo.apply_migrations(pg_conn, DIM, hnsw_m=8, hnsw_ef_construction=32)
    # 파라미터를 생략하면 기존 인덱스를 그대로 받아들인다
    repo.rebuild_vector_index(pg_conn, m=8, ef_construction=32)
    repo.apply_migrations(pg_conn, DIM)
    repo.apply_migrations(pg_conn, DIM, hnsw_m=8, hnsw_ef_construction=32)
    assert repo.vector_index_params(pg_conn) == {"m": 8, "ef_construction": 32}


def test_rebuild_vector_index_changes_params(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    repo.rebuild_vector_index(pg_conn, m=8, ef_construction=32)
    indexdef = pg_conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'chunks_embedding_hnsw' "
        "AND schemaname = current_schema()"
    ).fetchone()[0]
    assert "m='8'" in indexdef and "ef_construction='32'" in indexdef


def test_double_upsert_inserts_nothing_the_second_time(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc("N1", "D1")])
    versions = [
        ChunkVersion(_chunk("N1", "D1", "1", "신혼부부 특별공급은 혼인 7년 이내"), 1),
        ChunkVersion(_chunk("N1", "D1", "2", "소득 기준은 월평균 소득 140% 이하"), 1),
        ChunkVersion(_chunk("N1", "D1", "3", "청약 접수 일정"), 1),
    ]

    assert _load(pg_conn, "b1", versions) == repo.UpsertResult(inserted=3, reowned=0, skipped=0)
    # begin 없이 같은 배치에 다시 넣기: 같은 행을 덮어쓸 뿐 중복 없음
    assert _upsert(pg_conn, "b1", versions) == repo.UpsertResult(0, 3, 0)
    # 배치 재시작: 이전 실행 행을 지우고 다시 넣는다. 역시 중복 없음
    assert _load(pg_conn, "b1", versions) == repo.UpsertResult(3, 0, 0)
    assert _count(pg_conn, "SELECT count(*) FROM chunks") == 3
    with pytest.raises(ValueError):  # 한 호출 안의 중복 키는 청커 버그로 본다
        _upsert(pg_conn, "b1", [versions[0], versions[0]])

    # 임베딩 전에 이미 있는 버전을 걸러낼 수 있다 (증분 적재 비용 절감)
    extra = ChunkVersion(_chunk("N1", "D1", "4", "무주택 세대구성원"), 1)
    assert repo.filter_new_chunk_versions(pg_conn, [*versions, extra]) == [extra]

    # 키워드 토큰이 조사 붙은 단어에서도 bigram으로 맞는다 ("특별공급은" ~ "공급")
    # (저장 열이 아니라 본문에서 만드는 식: store.schema.keyword_tsvector_sql)
    matched = pg_conn.execute(
        "SELECT item_no FROM chunks WHERE chunk_search_tokens_v1(heading, text) "
        "@@ to_tsquery('simple', '공급')"
    ).fetchall()
    assert [r[0] for r in matched] == ["1"]


def test_publish_swaps_pointer_only_for_validated_batches(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc("N1", "D1"), _doc("N2", "D2"), _doc("N3", "D3")])

    _load(pg_conn, "b1", [ChunkVersion(_chunk("N1", "D1", "1", "세종 신혼부부 공급"), 1)])
    assert repo.mark_batch_validated(pg_conn, "b1", {"chunks": 1})
    result = repo.publish_batch(pg_conn, "b1")
    assert result.published and result.serving_batch_id == "b1"
    assert repo.current_serving_batch(pg_conn) == "b1"

    # 검증 실패한 배치: 게시 거부, 마지막 게시본 유지
    _load(pg_conn, "b2", [ChunkVersion(_chunk("N2", "D2", "1", "대전 생애최초 공급"), 1)])
    assert repo.mark_batch_failed(pg_conn, "b2", "청크 수 이상치")
    failed = repo.publish_batch(pg_conn, "b2")
    assert not failed.published
    assert failed.reason == "status=failed"
    assert failed.serving_batch_id == "b1"

    # 검증하지 않은 배치: 게시 거부
    _load(pg_conn, "b3", [ChunkVersion(_chunk("N3", "D3", "1", "청주 다자녀 공급"), 1)])
    assert repo.publish_batch(pg_conn, "b3").reason == "status=loading"
    assert repo.publish_batch(pg_conn, "nope").reason == "unknown batch"
    assert repo.publish_batch(pg_conn, "b1").reason == "status=published"
    assert repo.current_serving_batch(pg_conn) == "b1"

    # 검색에는 게시된 b1 청크만 보인다
    notices = {c.notice_id for c in _search(pg_conn).search("공급", QueryConditions(), k=10)}
    assert notices == {"N1"}

    # 실패한 배치를 같은 ID로 재실행: 이전 실행 행을 지우고 새로 적재해 게시한다
    assert repo.begin_batch(pg_conn, "b2") == "loading"
    assert _count(pg_conn, "SELECT count(*) FROM chunks WHERE batch_id = 'b2'") == 0
    assert (
        _load(
            pg_conn, "b2", [ChunkVersion(_chunk("N2", "D2", "1", "대전 생애최초 공급"), 1)]
        ).inserted
        == 1
    )
    assert repo.mark_batch_validated(pg_conn, "b2")
    assert repo.publish_batch(pg_conn, "b2").published
    assert repo.current_serving_batch(pg_conn) == "b2"
    notices = {c.notice_id for c in _search(pg_conn).search("공급", QueryConditions(), k=10)}
    assert notices == {"N1", "N2"}
    # 게시된 배치는 다시 시작해도 상태가 바뀌지 않는다
    assert repo.begin_batch(pg_conn, "b1") == "published"


def test_correction_replaces_only_changed_item_and_retrieval_follows_versions(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc("N1", "D1")])
    item1 = _chunk("N1", "D1", "1", "신청 자격: 무주택 세대구성원 신혼부부", page=3)
    item2_v1 = _chunk("N1", "D1", "2", "소득 기준: 월평균 소득 120% 이하", page=5)
    item3 = _chunk("N1", "D1", "3", "공급 일정: 3월 접수", page=7, end_page=8)

    # v1 원공고 게시
    _load(pg_conn, "b1", [ChunkVersion(c, 1) for c in (item1, item2_v1, item3)])
    repo.mark_notice_validating(pg_conn, "N1", 1, batch_id="b1", document_id="D1")
    repo.mark_batch_validated(pg_conn, "b1")
    assert repo.publish_batch(pg_conn, "b1").published

    # v2 정정공고: 2항(소득 기준)만 바뀜
    repo.upsert_documents(pg_conn, [_doc("N1", "D2", correction_of="D1")])
    item2_v2 = _chunk("N1", "D2", "2", "소득 기준: 월평균 소득 140% 이하", page=1)
    repo.begin_batch(pg_conn, "b2")
    repo.mark_notice_validating(pg_conn, "N1", 2, batch_id="b2", document_id="D2")
    assert repo.validating_versions(pg_conn, "N1") == [2]  # 화면: "새 정정공고 검증 중"
    assert _load(pg_conn, "b2", [ChunkVersion(item2_v2, 2)]).inserted == 1
    closure = ChunkVersion(item2_v1, 1, 2, closed_by_document_id="D2")
    assert repo.close_chunk_versions(pg_conn, "b2", [closure]) == 1
    assert pg_conn.execute(
        "SELECT chunk_key, valid_to_version, closed_by_document_id FROM chunk_closures"
    ).fetchall() == [("D1:2:0", 2, "D2")]

    # 검증 전: 서비스는 여전히 v1 (120%)을 인용
    search = _search(pg_conn)
    before = search.search("월평균 소득 기준", QueryConditions(), k=5)
    quotes = [c.quote for c in before]
    assert any("120%" in q for q in quotes)
    assert not any("140%" in q for q in quotes)
    assert {c.notice_version for c in before} == {1}

    repo.mark_batch_validated(pg_conn, "b2")
    published = repo.publish_batch(pg_conn, "b2")
    assert published.published and published.closed_chunks == 1
    assert repo.validating_versions(pg_conn, "N1") == []

    # 게시 후: 2항은 정정본(D2, 140%), 나머지 항목은 원공고 청크를 v2 기준으로 인용
    after = {c.item_no: c for c in search.search("월평균 소득 기준", QueryConditions(), k=5)}
    assert set(after) == {"1", "2", "3"}
    assert "140%" in after["2"].quote and after["2"].document_id == "D2"
    assert after["2"].page == 1
    assert after["1"].document_id == "D1" and after["1"].page == 3
    assert {c.notice_version for c in after.values()} == {2}
    # 인용 문구가 언제부터 유효했는지, 어느 문서(원공고/정정공고)에 실렸는지
    assert (after["2"].valid_from_version, after["2"].document_kind) == (
        2,
        DocumentKind.CORRECTION,
    )
    assert (after["1"].valid_from_version, after["1"].document_kind) == (
        1,
        DocumentKind.ORIGINAL,
    )
    assert (after["3"].page, after["3"].end_page) == (7, 8)
    assert after["1"].end_page is None

    # DB: 이전 버전은 valid_to_version=2로 닫혔고, 닫은 정정공고(D2)가 기록됐다
    rows = pg_conn.execute(
        "SELECT chunk_key, valid_from_version, valid_to_version, closed_by_document_id "
        "FROM chunks WHERE item_no = '2' ORDER BY valid_from_version"
    ).fetchall()
    assert rows == [("D1:2:0", 1, 2, "D2"), ("D2:2:0", 2, None, None)]

    # 실험용: 유효 버전 필터를 끄면 잘못된(이전) 버전도 섞인다
    unfiltered = _search(pg_conn, current_only=False).search("월평균 소득", QueryConditions(), k=5)
    assert any("120%" in c.quote for c in unfiltered)
    # 닫힌 청크는 유효했던 마지막 버전(v1)으로 인용되고, 평가용으로 유효 범위가 드러난다
    by_quote = {c.quote: c.notice_version for c in unfiltered}
    assert by_quote[item2_v1.text] == 1
    assert by_quote[item2_v2.text] == 2
    hits = _search(pg_conn, current_only=False).search_versioned(
        "월평균 소득", QueryConditions(), k=5
    )
    stale = [h for h in hits if not h.current]
    assert [(h.scored.chunk.chunk_key, h.notice_version, h.valid_to_version) for h in stale] == [
        ("D1:2:0", 1, 2)
    ]


@pytest.mark.parametrize("filter_mode", ["pre", "post"])
def test_region_and_supply_type_filters(pg_conn, filter_mode):
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc("SJ", "SJ-D"), _doc("DJ", "DJ-D")])
    sejong = "세종특별자치시"
    newlywed = "신혼부부 특별공급"

    def meta(region: str | None, supply_types: str | None = None) -> dict[str, str]:
        values = {META_REGION: region, META_SUPPLY_TYPES: supply_types}
        return {k: v for k, v in values.items() if v is not None}

    rows = [
        ("SJ", "a", "신혼부부 특별공급 소득 기준", meta(sejong, newlywed)),
        ("SJ", "b", "공통 소득 기준 안내", meta(sejong)),  # 공급 유형 키 없음 = 공통
        ("SJ", "c", "생애최초 특별공급 소득 기준", meta(sejong, "생애최초 특별공급")),
        # 여러 유형을 "|"로 묶은 청크 (구분자 앞뒤 공백 무시)
        ("SJ", "d", "생애최초·신혼부부 소득 기준", meta(sejong, f"생애최초 특별공급 | {newlywed}")),
        ("SJ", "e", "특별공급 공통 소득 기준", meta(sejong, "")),  # 빈 값 = 공통
        # 부분 문자열만 같은 유형은 포함하지 않는다
        ("SJ", "f", "신혼부부 특별공급 소득 기준 2", meta(sejong, f"{newlywed} 추가")),
        ("SJ", "g", "지역 표시 없는 소득 기준", meta(None, newlywed)),
        ("DJ", "a", "신혼부부 특별공급 소득 기준", meta("대전광역시", newlywed)),
    ]
    versions = [
        ChunkVersion(_chunk(nid, f"{nid}-D", item, text, **metadata), 1)
        for nid, item, text, metadata in rows
    ]
    _load(pg_conn, "b1", versions)
    repo.mark_batch_validated(pg_conn, "b1")
    repo.publish_batch(pg_conn, "b1")

    conditions = QueryConditions(region="세종", supply_types=(newlywed, "다자녀가구 특별공급"))
    results = _search(pg_conn, filter_mode=filter_mode).search(
        "특별공급 소득 기준", conditions, k=10
    )
    found = {(c.notice_id, c.item_no) for c in results}
    # 세종 + (신혼부부·다자녀를 포함하는 목록 또는 공급 유형 표시 없는 공통 조항)
    assert found == {("SJ", "a"), ("SJ", "b"), ("SJ", "d"), ("SJ", "e")}

    # 공급 유형 조건이 없으면 지역만 거른다
    only_region = _search(pg_conn, filter_mode=filter_mode).search(
        "특별공급 소득 기준", QueryConditions(region="세종"), k=10
    )
    assert {c.item_no for c in only_region} == {"a", "b", "c", "d", "e", "f"}


def test_competition_and_region_stats_upsert(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    record = CompetitionRecord(
        notice_id="N1",
        region="세종",
        notice_date=date(2025, 5, 1),
        supply_type="신혼부부 특별공급",
        housing_type="084.9800A",
        supply_count=50,
        applicant_count=None,
    )
    assert repo.upsert_competition_records(pg_conn, [record, record]) == 2
    assert _count(pg_conn, "SELECT count(*) FROM competition_records") == 1
    assert pg_conn.execute("SELECT applicant_count FROM competition_records").fetchone()[0] is None

    stat = repo.RegionIndicator("세종", "population", 390000.0, date(2025, 12, 31))
    repo.upsert_region_stats(pg_conn, [stat])
    repo.upsert_region_stats(
        pg_conn, [repo.RegionIndicator("세종", "population", 391000.0, date(2025, 12, 31))]
    )
    assert pg_conn.execute("SELECT value FROM region_stats").fetchall() == [(391000.0,)]


# ---------------------------------------------------------------------------
# 배치 재실행·버전 경계 회귀 테스트
# ---------------------------------------------------------------------------


def _publish_original(conn) -> tuple[Chunk, Chunk]:
    """N1 원공고(D1) 1항·2항을 b1로 게시한다."""
    repo.apply_migrations(conn, DIM)
    repo.upsert_documents(conn, [_doc("N1", "D1")])
    item1 = _chunk("N1", "D1", "1", "신청 자격 무주택")
    item2 = _chunk("N1", "D1", "2", "소득 기준 120%")
    _load(conn, "b1", [ChunkVersion(item1, 1), ChunkVersion(item2, 1)])
    repo.mark_batch_validated(conn, "b1")
    assert repo.publish_batch(conn, "b1").published
    return item1, item2


def _citations(conn, query: str = "소득 기준 신청 자격 일정") -> list[tuple]:
    return sorted(
        (c.document_id, c.item_no, c.notice_version, c.quote)
        for c in _search(conn).search(query, QueryConditions(), k=10)
    )


def test_correction_from_failed_batch_is_reowned_by_next_batch(pg_conn):
    """실패한 배치가 먼저 넣은 정정 청크를 다른 ID의 다음 배치가 넘겨받아 게시한다."""
    _, item2 = _publish_original(pg_conn)
    repo.upsert_documents(pg_conn, [_doc("N1", "D2", correction_of="D1")])
    item2_v2 = _chunk("N1", "D2", "2", "소득 기준 140%")

    failed = repo.make_batch_id(["sha-D2"])
    _load(pg_conn, failed, [ChunkVersion(item2_v2, 2)])
    repo.close_chunk_versions(pg_conn, failed, [ChunkVersion(item2, 1, 2)])
    assert repo.mark_batch_failed(pg_conn, failed, "검증 실패")

    # 다음 날: 같은 정정공고 + 새 공고 N3 -> 체크섬 집합이 달라 배치 ID도 다르다
    repo.upsert_documents(pg_conn, [_doc("N3", "D3")])
    nxt = repo.make_batch_id(["sha-D2", "sha-D3"])
    assert nxt != failed
    result = _load(
        pg_conn,
        nxt,
        [ChunkVersion(item2_v2, 2), ChunkVersion(_chunk("N3", "D3", "1", "공급 일정 안내"), 1)],
    )
    assert result == repo.UpsertResult(inserted=1, reowned=1, skipped=0)
    repo.close_chunk_versions(pg_conn, nxt, [ChunkVersion(item2, 1, 2)])
    repo.mark_batch_validated(pg_conn, nxt)
    published = repo.publish_batch(pg_conn, nxt)
    assert published.published and published.closed_chunks == 1

    assert [r[:4] for r in _rows(pg_conn)] == [
        ("D1:1:0", 1, None, "b1"),
        ("D1:2:0", 1, 2, "b1"),
        ("D2:2:0", 2, None, nxt),
        ("D3:1:0", 1, None, nxt),
    ]
    # 소득 기준 조항은 사라지지 않고 정정본(v2)으로, 1항도 v2 기준으로 인용된다
    assert _citations(pg_conn) == [
        ("D1", "1", 2, "신청 자격 무주택"),
        ("D2", "2", 2, "소득 기준 140%"),
        ("D3", "1", 1, "공급 일정 안내"),
    ]


def test_publish_refuses_closure_without_visible_successor(pg_conn):
    """새 버전 청크가 게시되지 않은 다른 배치에만 있으면 닫기를 반영하지 않고 게시를 거부한다."""
    _, item2 = _publish_original(pg_conn)
    repo.upsert_documents(pg_conn, [_doc("N1", "D2", correction_of="D1"), _doc("N3", "D3")])
    _load(pg_conn, "bx", [ChunkVersion(_chunk("N1", "D2", "2", "소득 기준 140%"), 2)])
    repo.mark_batch_failed(pg_conn, "bx", "검증 실패")

    _load(pg_conn, "by", [ChunkVersion(_chunk("N3", "D3", "1", "공급 일정 안내"), 1)])
    repo.close_chunk_versions(pg_conn, "by", [ChunkVersion(item2, 1, 2)])
    repo.mark_batch_validated(pg_conn, "by")
    refused = repo.publish_batch(pg_conn, "by")

    assert not refused.published
    assert refused.reason == "closure without successor: D1:2:0 v1->v2"
    assert refused.serving_batch_id == "b1"
    assert repo.batch_status(pg_conn, "by") == "validated"
    assert ("D1:2:0", 1, None, "b1") in [r[:4] for r in _rows(pg_conn)]
    assert ("D1", "2", 1, "소득 기준 120%") in _citations(pg_conn)


def test_rerun_of_failed_batch_replaces_its_previous_output(pg_conn):
    """검증 실패한 내용(깨진 텍스트·불필요한 청크)이 재실행 후 게시되지 않는다."""
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc("N1", "D1")])
    good = ChunkVersion(_chunk("N1", "D1", "1", "신청 자격 무주택"), 1)
    broken = ChunkVersion(_chunk("N1", "D1", "2", "소득 기준 깨진파싱"), 1)
    spurious = ChunkVersion(_chunk("N1", "D1", "9", "소득 기준 쓰레기 청크"), 1)
    _load(pg_conn, "b1", [good, broken, spurious])
    repo.close_chunk_versions(pg_conn, "b1", [ChunkVersion(good.chunk, 1, 2)])
    repo.mark_batch_failed(pg_conn, "b1", "청크 수 이상치")

    fixed = ChunkVersion(_chunk("N1", "D1", "2", "소득 기준 120%"), 1)
    assert _load(pg_conn, "b1", [good, fixed]) == repo.UpsertResult(2, 0, 0)
    assert _count(pg_conn, "SELECT count(*) FROM chunk_closures WHERE batch_id = 'b1'") == 0
    stats = pg_conn.execute("SELECT stats FROM ingest_batches WHERE batch_id = 'b1'").fetchone()[0]
    assert stats == {
        "reruns": 1,
        "previous_status": "failed",
        "previous_failure_reason": "청크 수 이상치",
    }

    repo.mark_batch_validated(pg_conn, "b1")
    assert repo.publish_batch(pg_conn, "b1").published
    assert [(r[0], r[4]) for r in _rows(pg_conn)] == [
        ("D1:1:0", "신청 자격 무주택"),
        ("D1:2:0", "소득 기준 120%"),
    ]
    assert _citations(pg_conn) == [
        ("D1", "1", 1, "신청 자격 무주택"),
        ("D1", "2", 1, "소득 기준 120%"),
    ]


def test_writes_require_loading_batch(pg_conn):
    """게시된(또는 실패한) 배치 ID로 쓰면 검증 없이 서비스에 새어 나가므로 거부한다."""
    _, item2 = _publish_original(pg_conn)
    assert repo.begin_batch(pg_conn, "b1") == "published"
    unvalidated = ChunkVersion(_chunk("N1", "D1", "3", "소득 기준 미검증"), 1)
    with pytest.raises(repo.BatchStateError):
        _upsert(pg_conn, "b1", [unvalidated])
    with pytest.raises(repo.BatchStateError):
        repo.close_chunk_versions(pg_conn, "b1", [ChunkVersion(item2, 1, 2)])
    with pytest.raises(repo.BatchStateError):
        _upsert(pg_conn, "never-begun", [unvalidated])

    _load(pg_conn, "b2", [unvalidated])
    repo.mark_batch_failed(pg_conn, "b2", "x")
    with pytest.raises(repo.BatchStateError):
        _upsert(pg_conn, "b2", [unvalidated])

    assert _count(pg_conn, "SELECT count(*) FROM chunk_closures") == 0
    assert not any("미검증" in c[3] for c in _citations(pg_conn))


def test_published_rows_are_never_overwritten(pg_conn):
    """이미 게시된 (chunk_key, 버전)이 다른 배치에 다시 오면 건드리지 않는다."""
    item1, _ = _publish_original(pg_conn)
    changed = Chunk(**{**item1.__dict__, "text": "신청 자격 바뀜"})
    assert _load(pg_conn, "b2", [ChunkVersion(changed, 1)]) == repo.UpsertResult(0, 0, 1)
    assert ("D1:1:0", 1, None, "b1", "신청 자격 무주택") in _rows(pg_conn)


def test_notice_version_status_without_batch_id_is_published(pg_conn):
    """batch_id 없이 표시한 '검증 중'도 해당 버전이 게시되면 풀린다."""
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc("N1", "D1")])
    repo.begin_batch(pg_conn, "b1")
    repo.mark_notice_validating(pg_conn, "N1", 1)
    _upsert(pg_conn, "b1", [ChunkVersion(_chunk("N1", "D1", "1", "신청 자격"), 1)])
    repo.mark_notice_validating(pg_conn, "N1", 2)  # 아직 아무 배치도 v2를 안 가져옴
    repo.mark_batch_validated(pg_conn, "b1")
    assert repo.publish_batch(pg_conn, "b1").published
    assert repo.validating_versions(pg_conn, "N1") == [2]
    assert repo.notice_version_statuses(pg_conn, "N1") == {1: "published", 2: "validating"}


def test_notice_version_status_follows_failed_batch_and_rerun(pg_conn):
    _, item2 = _publish_original(pg_conn)
    repo.upsert_documents(pg_conn, [_doc("N1", "D2", correction_of="D1")])
    item2_v2 = ChunkVersion(_chunk("N1", "D2", "2", "소득 기준 140%"), 2)

    repo.begin_batch(pg_conn, "b2")
    repo.mark_notice_validating(pg_conn, "N1", 2, batch_id="b2", document_id="D2")
    _upsert(pg_conn, "b2", [item2_v2])
    repo.mark_batch_failed(pg_conn, "b2", "표 비어 있음")
    # 실패: 더 이상 "검증 중"으로 띄우지 않는다
    assert repo.validating_versions(pg_conn, "N1") == []
    assert repo.notice_version_statuses(pg_conn, "N1")[2] == "failed"

    # 재실행: 다시 "검증 중" -> 게시되면 published
    assert repo.begin_batch(pg_conn, "b2") == "loading"
    assert repo.validating_versions(pg_conn, "N1") == [2]
    _upsert(pg_conn, "b2", [item2_v2])
    repo.close_chunk_versions(pg_conn, "b2", [ChunkVersion(item2, 1, 2)])
    repo.mark_batch_validated(pg_conn, "b2")
    assert repo.publish_batch(pg_conn, "b2").published
    assert repo.notice_version_statuses(pg_conn, "N1") == {2: "published"}


# ---------------------------------------------------------------------------
# 공용 형식 필드: 옛 스키마 올리기, 닫은 문서, 데이터 기준일, 지역 지표, 경쟁률 SQL
# ---------------------------------------------------------------------------


def _columns(conn, table: str) -> list[str]:
    return [
        r[0]
        for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s ORDER BY ordinal_position",
            (table,),
        ).fetchall()
    ]


def test_migrations_upgrade_old_schema_in_place(pg_conn):
    """새 열이 없던 옛 스키마(데이터 있음)에 마이그레이션을 다시 돌리면 그 자리에서 올라간다."""
    _, item2 = _publish_original(pg_conn)
    repo.upsert_competition_records(
        pg_conn,
        [CompetitionRecord("N1", "세종", date(2025, 5, 1), "신혼부부", "084A", 50, 400)],
    )
    # 옛 모양으로 되돌린다: 새 열 없음, competition_records에 대리키 id
    for ddl in (
        "ALTER TABLE chunks DROP COLUMN end_page",
        "ALTER TABLE chunks DROP COLUMN closed_by_document_id",
        "ALTER TABLE chunk_closures DROP COLUMN closed_by_document_id",
        "ALTER TABLE chunk_closures DROP COLUMN closure_kind",
        "ALTER TABLE ingest_batches DROP COLUMN data_as_of",
        "ALTER TABLE competition_records ADD COLUMN id bigserial PRIMARY KEY",
    ):
        pg_conn.execute(ddl)
    assert "end_page" not in _columns(pg_conn, "chunks")

    repo.apply_migrations(pg_conn, DIM)
    repo.apply_migrations(pg_conn, DIM)  # 올린 뒤에도 멱등

    assert {"end_page", "closed_by_document_id"} <= set(_columns(pg_conn, "chunks"))
    assert {"closed_by_document_id", "closure_kind"} <= set(_columns(pg_conn, "chunk_closures"))
    assert "data_as_of" in _columns(pg_conn, "ingest_batches")
    assert "id" not in _columns(pg_conn, "competition_records")
    # 기존 데이터는 그대로, 새 열은 NULL
    assert _count(pg_conn, "SELECT count(*) FROM competition_records") == 1
    assert pg_conn.execute(
        "SELECT chunk_key, end_page, closed_by_document_id FROM chunks ORDER BY chunk_key"
    ).fetchall() == [("D1:1:0", None, None), ("D1:2:0", None, None)]
    # 올라간 스키마에서 정정 게시·인용이 새 필드까지 동작한다
    repo.upsert_documents(pg_conn, [_doc("N1", "D2", correction_of="D1")])
    _load(pg_conn, "b2", [ChunkVersion(_chunk("N1", "D2", "2", "소득 기준 140%", end_page=2), 2)])
    repo.close_chunk_versions(
        pg_conn, "b2", [ChunkVersion(item2, 1, 2, closed_by_document_id="D2")]
    )
    repo.mark_batch_validated(pg_conn, "b2")
    assert repo.publish_batch(pg_conn, "b2").published
    [cited] = [
        c for c in _search(pg_conn).search("소득 기준", QueryConditions(), k=5) if c.item_no == "2"
    ]
    assert (cited.document_id, cited.end_page, cited.valid_from_version) == ("D2", 2, 2)
    assert (
        pg_conn.execute(
            "SELECT closed_by_document_id FROM chunks WHERE chunk_key = 'D1:2:0'"
        ).fetchone()[0]
        == "D2"
    )


def test_end_page_must_not_precede_page(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc("N1", "D1")])
    repo.begin_batch(pg_conn, "b1")
    psycopg = pytest.importorskip("psycopg")
    with pytest.raises(psycopg.errors.CheckViolation):
        _upsert(
            pg_conn, "b1", [ChunkVersion(_chunk("N1", "D1", "1", "본문", page=5, end_page=4), 1)]
        )


def test_closed_by_document_is_kept_for_backfilled_history(pg_conn):
    """이미 닫힌 버전을 그대로 적재(이력 백필)하면 닫은 문서도 함께 남는다."""
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc("N1", "D1"), _doc("N1", "D2", correction_of="D1")])
    old = ChunkVersion(_chunk("N1", "D1", "3", "삭제된 조항"), 1, 2, closed_by_document_id="D2")
    _load(pg_conn, "b1", [old])
    assert pg_conn.execute(
        "SELECT valid_to_version, closed_by_document_id FROM chunks"
    ).fetchall() == [(2, "D2")]
    # 닫히지 않은 버전에 닫은 문서가 붙어 있으면 버전 관리 버그로 보고 거부한다
    dangling = ChunkVersion(_chunk("N1", "D1", "4", "본문"), 1, closed_by_document_id="D2")
    with pytest.raises(ValueError, match="closed_by_document_id"):
        _upsert(pg_conn, "b1", [dangling])


def _published_as_of(conn) -> date | None:
    return repo.PublishedDataVersion(lambda: nullcontext(conn)).data_as_of()


def _publish(conn, batch_id: str, versions: list[ChunkVersion], **begin) -> None:
    repo.begin_batch(conn, batch_id, **begin)
    _upsert(conn, batch_id, versions)
    assert repo.mark_batch_validated(conn, batch_id)
    assert repo.publish_batch(conn, batch_id).published


def _batch_as_of(conn, batch_id: str) -> date | None:
    return conn.execute(
        "SELECT data_as_of FROM ingest_batches WHERE batch_id = %s", (batch_id,)
    ).fetchone()[0]


def test_data_as_of_follows_published_snapshot(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    assert _published_as_of(pg_conn) is None  # 게시본 없음

    # 수집 시각(UTC) -> 한국 날짜: 3/3 20:00Z = 3/4 05:00 KST, 3/2 01:00Z = 3/2 10:00 KST
    repo.upsert_documents(
        pg_conn,
        [
            _doc("N1", "D1", collected_at=datetime(2026, 3, 3, 20, 0, tzinfo=UTC)),
            _doc("N2", "D2", collected_at=datetime(2026, 3, 2, 1, 0, tzinfo=UTC)),
            _doc("N3", "D3", collected_at=datetime(2026, 3, 20, 0, 0, tzinfo=UTC)),
        ],
    )
    # 기준일을 주지 않은 배치: 다룬 문서(D1, D2)의 마지막 수집일 (UTC 날짜 3/3이 아니라 3/4)
    repo.begin_batch(pg_conn, "b1")
    _upsert(
        pg_conn,
        "b1",
        [
            ChunkVersion(_chunk("N1", "D1", "1", "신청 자격"), 1),
            ChunkVersion(_chunk("N2", "D2", "1", "소득 기준"), 1),
        ],
    )
    repo.mark_batch_validated(pg_conn, "b1")
    assert _published_as_of(pg_conn) is None  # 검증만 하고 게시 전
    assert repo.publish_batch(pg_conn, "b1").published
    assert _batch_as_of(pg_conn, "b1") == date(2026, 3, 4)
    assert _published_as_of(pg_conn) == date(2026, 3, 4)

    # 실패한 배치의 기준일은 게시본에 들어가지 않는다
    item = ChunkVersion(_chunk("N3", "D3", "1", "공급 일정"), 1)
    repo.begin_batch(pg_conn, "b2", data_as_of=date(2026, 3, 10))
    _upsert(pg_conn, "b2", [item])
    repo.mark_batch_failed(pg_conn, "b2", "검증 실패")
    assert _published_as_of(pg_conn) == date(2026, 3, 4)

    # 재실행은 이번 실행의 기준일로 바꾼다. 명시한 값이 문서 수집일(3/20)보다 우선한다
    _publish(pg_conn, "b2", [item], data_as_of=date(2026, 3, 12))
    assert _batch_as_of(pg_conn, "b2") == date(2026, 3, 12)
    assert _published_as_of(pg_conn) == date(2026, 3, 12)

    # 기준일이 더 이른 배치가 나중에 게시되어도 게시본 기준일은 뒤로 가지 않는다
    repo.upsert_documents(pg_conn, [_doc("N4", "D4")])
    _publish(
        pg_conn,
        "b3",
        [ChunkVersion(_chunk("N4", "D4", "1", "늦게 온 공고"), 1)],
        data_as_of=date(2026, 3, 5),
    )
    assert repo.current_serving_batch(pg_conn) == "b3"
    assert _published_as_of(pg_conn) == date(2026, 3, 12)
    # 게시된 배치는 다시 시작해도 기준일이 바뀌지 않는다
    assert repo.begin_batch(pg_conn, "b1", data_as_of=date(2030, 1, 1)) == "published"
    assert _batch_as_of(pg_conn, "b1") == date(2026, 3, 4)


def test_load_region_stats_pivots_long_table(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    end_2024, end_2025 = date(2024, 12, 31), date(2025, 12, 31)
    repo.upsert_region_stats(
        pg_conn,
        [
            repo.RegionIndicator("세종", "population", 390000.0, end_2024),
            repo.RegionIndicator("세종", "households", 160000.0, end_2024),
            repo.RegionIndicator("세종", "population", 391000.0, end_2025),
            repo.RegionIndicator("대전", "net_migration", -1200.0, end_2025),
            repo.RegionIndicator("대전", "commute_accessibility", 0.7, end_2025),
        ],
    )
    # 다른 경로로 들어온 모르는 지표는 읽지 않는다 (그 지표만 있는 지역은 결과에 없음)
    pg_conn.execute(
        "INSERT INTO region_stats VALUES ('청주', 'gdp', 1.0, '2025-12-31'), "
        "('세종', 'gdp', 2.0, '2025-12-31')"
    )

    assert repo.load_region_stats(pg_conn) == [
        RegionStats("대전", end_2025, net_migration=-1200.0, commute_accessibility=0.7),
        RegionStats("세종", end_2024, population=390000.0, households=160000.0),
        RegionStats("세종", end_2025, population=391000.0),
    ]
    assert repo.load_region_stats(pg_conn, ["세종"]) == [
        RegionStats("세종", end_2024, population=390000.0, households=160000.0),
        RegionStats("세종", end_2025, population=391000.0),
    ]
    assert repo.load_region_stats(pg_conn, ["세종특별자치시"]) == []  # 정확히 일치
    assert repo.load_region_stats(pg_conn, []) == []
    source = repo.PostgresRegionStats(lambda: nullcontext(pg_conn), regions=["대전"])
    assert source.region_stats() == [
        RegionStats("대전", end_2025, net_migration=-1200.0, commute_accessibility=0.7)
    ]


def test_competition_records_match_analytics_columns(pg_conn):
    """store가 만든 테이블의 열(이름·형·NULL 허용·기본값)이 analytics가 기대하는 DDL과 같다."""
    from housing_rag.analytics.competition_sql import competition_records_ddl

    repo.apply_migrations(pg_conn, DIM)
    query = (
        "SELECT column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns "
        "WHERE table_name = 'competition_records' AND table_schema {} "
        "ORDER BY ordinal_position"
    )
    store_columns = pg_conn.execute(query.format("= current_schema()")).fetchall()
    pg_conn.execute(competition_records_ddl(temporary=True))
    try:
        analytics_columns = pg_conn.execute(query.format("LIKE 'pg\\_temp\\_%%'")).fetchall()
    finally:
        pg_conn.execute("DROP TABLE pg_temp.competition_records")
    assert len(store_columns) == 8
    assert store_columns == analytics_columns


def test_analytics_notice_summary_sql_runs_on_store_schema(pg_conn):
    from housing_rag.analytics.competition import NoticeSummary
    from housing_rag.analytics.competition_sql import PostgresNoticeSummarySource

    repo.apply_migrations(pg_conn, DIM)

    def rec(nid, region, day, supply_type, housing, supply, applicants):
        return CompetitionRecord(nid, region, day, supply_type, housing, supply, applicants)

    repo.upsert_competition_records(
        pg_conn,
        [
            # N1: 표준명 + 별칭 두 행이 대상, '일반공급'은 비대상 표기
            rec("N1", "세종", date(2025, 5, 1), "신혼부부 특별공급", "084A", 50, 400),
            rec("N1", "세종", date(2025, 5, 1), "신혼부부", "059B", 30, 90),
            rec("N1", "세종", date(2025, 5, 1), "일반공급", "084A", 100, 1000),
            # N2: 공백이 두 칸이어도 같은 이름으로 정규화
            rec("N2", "세종", date(2025, 8, 1), "신혼부부  특별공급", "084A", 20, 60),
            # N3: 다른 지역, N4: 기준일 이후 공고 -> 둘 다 빠진다
            rec("N3", "대전", date(2025, 6, 1), "신혼부부 특별공급", "084A", 40, 200),
            rec("N4", "세종", date(2026, 12, 10), "신혼부부 특별공급", "084A", 10, 30),
            # N5: 접수 건수 없음 + 매핑 불가 유형
            rec("N5", "세종", date(2025, 9, 1), "신혼부부 특별공급", "084A", 10, None),
            rec("N5", "세종", date(2025, 9, 1), "알수없는유형", "084A", 10, 10),
        ],
    )
    source = PostgresNoticeSummarySource(pg_conn, regions=["세종"])
    summaries = source.notice_summaries(
        frozenset({"신혼부부 특별공급"}), QueryConditions(), as_of=date(2026, 12, 4)
    )
    assert summaries == [
        NoticeSummary("N1", "세종", date(2025, 5, 1), 80, 490, target_rows=2),
        NoticeSummary("N2", "세종", date(2025, 8, 1), 20, 60, target_rows=1),
        NoticeSummary(
            "N5",
            "세종",
            date(2025, 9, 1),
            10,
            0,
            target_rows=1,
            missing_applicant_rows=1,
            unmapped_types=("알수없는유형",),
        ),
    ]
