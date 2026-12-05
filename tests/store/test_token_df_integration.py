"""검색 토큰 문서 빈도(search_token_df)와 고르는 키워드 질의 통합 테스트.

docker compose up -d postgres
python -m pytest tests/store/test_token_df_integration.py -m integration -q

- 증분으로 고친 문서 빈도가 처음부터 다시 센 값과 같은가: 첫 게시, 정정공고 교체(옛 버전을 닫고
  새 버전을 더함), 삭제 닫기, 게시 전 배치, 실패한 배치 재실행, 같은 배치 재게시(멱등).
- 옛 모양(표 없음)·다른 토큰 함수로 센 통계에서 마이그레이션이 다시 세는가.
- 고르는 질의가 식 GIN 인덱스를 쓰고, 후보 상한을 지키고, 흔한 토큰만 있으면 키워드 갈래를
  건너뛰는가. statement_timeout 상한을 건 뒤 되돌리는가.
"""

from contextlib import nullcontext
from datetime import UTC, date, datetime

import pytest
from psycopg.rows import dict_row

from housing_rag.domain import BlockKind, Chunk, ChunkVersion, DocumentKind, QueryConditions
from housing_rag.domain import SourceDocument as Doc
from housing_rag.ingest.correction_notice import META_SECTION, SECTION_BEFORE
from housing_rag.store import repository as repo
from housing_rag.store import retrieval as r
from housing_rag.store import schema
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.tokenize import tokenize

pytestmark = pytest.mark.integration

DIM = 8
EMBEDDER = HashingEmbedder(DIM)


def _doc(document_id: str, *, correction_of: str | None = None) -> Doc:
    return Doc(
        notice_id="N1",
        document_id=document_id,
        kind=DocumentKind.CORRECTION if correction_of else DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=date(2026, 3, 2),
        collected_at=datetime(2026, 3, 3, tzinfo=UTC),
        checksum=f"sha-{document_id}",
        path=f"/snapshots/{document_id}.pdf",
        corrects_document_id=correction_of,
    )


def _chunk(document_id: str, item_no: str, text: str, **metadata: str) -> Chunk:
    return Chunk(
        chunk_key=f"N1:{item_no}:0",
        notice_id="N1",
        document_id=document_id,
        page=1,
        item_no=item_no,
        kind=BlockKind.TEXT,
        heading=f"{item_no}항",
        text=text,
        content_hash=f"h-{document_id}-{item_no}-{text}",
        metadata=dict(metadata),
    )


ORIGINAL = {
    "1": "신혼부부 특별공급 소득 기준은 140퍼센트 이하",
    "2": "전매제한 기간은 당첨자 발표일로부터 1년",
    "3": "발코니 확장 비용은 주택형별로 다르다",
    "4": "계약금은 분양가의 10퍼센트",
}


def _load(conn, batch_id: str, versions, *, closures=(), deleted=(), publish=True) -> None:
    repo.begin_batch(conn, batch_id)
    repo.upsert_chunk_versions(
        conn, batch_id, versions, EMBEDDER.embed([v.chunk.text for v in versions])
    )
    if closures:
        repo.close_chunk_versions(conn, batch_id, closures)
    if deleted:
        repo.close_chunk_versions(conn, batch_id, deleted, kind="delete")
    repo.mark_batch_validated(conn, batch_id)
    if publish:
        assert repo.publish_batch(conn, batch_id).published


def _original(conn) -> list[ChunkVersion]:
    repo.apply_migrations(conn, DIM)
    repo.upsert_documents(conn, [_doc("D1"), _doc("D1C", correction_of="D1")])
    versions = [ChunkVersion(_chunk("D1", k, v), 1) for k, v in ORIGINAL.items()]
    # 인용할 수 없는 정정 박스 변경전 구역은 검색에 안 나오므로 세지 않는다
    versions.append(
        ChunkVersion(_chunk("D1", "9", "변경전 오피스텔 문구", **{META_SECTION: SECTION_BEFORE}), 1)
    )
    _load(conn, "b1", versions)
    return versions


def _python_df(texts: list[str]) -> dict[str, int]:
    """파이썬 토크나이저로 센 기대값 (heading + ' ' + text, 청크마다 한 번)."""
    df: dict[str, int] = {}
    for text in texts:
        for token in set(tokenize(text)):
            df[token] = df.get(token, 0) + 1
    return df


def _assert_consistent(conn) -> dict[str, int]:
    """저장된 값 == 지금 청크에서 센 값 (통계 행의 n_docs 포함)."""
    expected, n_docs = repo.expected_search_token_df(conn)
    stored = repo.stored_search_token_df(conn)
    assert stored == expected
    stats = repo.search_token_stats(conn)
    assert stats is not None and stats.current and stats.n_docs == n_docs
    return stored


def test_publish_counts_only_searchable_current_chunks(pg_conn):
    _original(pg_conn)
    stored = _assert_consistent(pg_conn)
    texts = [f"{k}항 {v}" for k, v in ORIGINAL.items()]
    assert stored == _python_df(texts)  # SQL 함수 토큰 == 파이썬 토큰, 변경전 구역은 빠짐
    assert repo.search_token_stats(pg_conn).n_docs == 4
    assert "오피" not in stored


def test_correction_replace_and_delete_keep_df_exact(pg_conn):
    versions = _original(pg_conn)
    old1, old3 = versions[0], versions[2]
    new1 = ChunkVersion(_chunk("D1C", "1", "신혼부부 특별공급 소득 기준은 160퍼센트로 정정"), 2)
    closures = [
        ChunkVersion(old1.chunk, 1, valid_to_version=2, closed_by_document_id="D1C"),
    ]
    deleted = [ChunkVersion(old3.chunk, 1, valid_to_version=2, closed_by_document_id="D1C")]
    _load(pg_conn, "b2", [new1], closures=closures, deleted=deleted)
    stored = _assert_consistent(pg_conn)
    assert repo.search_token_stats(pg_conn).n_docs == 3  # 4 - 교체 1 - 삭제 1 + 새 버전 1
    assert "정정" in stored and "발코" not in stored  # 삭제된 3항의 토큰은 사라진다
    assert stored["특별"] == 1  # 옛 1항은 닫혀 새 1항만 센다

    # 같은 배치를 다시 게시해도(이미 published) 두 번 세지 않는다
    assert not repo.publish_batch(pg_conn, "b2").published
    assert repo.stored_search_token_df(pg_conn) == stored


def test_unpublished_and_rerun_batches_do_not_change_df(pg_conn):
    _original(pg_conn)
    before = _assert_consistent(pg_conn)
    extra = ChunkVersion(_chunk("D1", "5", "오피스텔 추가 안내"), 1)
    _load(pg_conn, "b3", [extra], publish=False)  # validated, 게시 전
    assert repo.stored_search_token_df(pg_conn) == before
    repo.mark_batch_failed(pg_conn, "b3", "test")
    _load(pg_conn, "b3", [extra], publish=False)  # 실패 배치 재실행: 지우고 다시 적재
    assert repo.stored_search_token_df(pg_conn) == before
    assert repo.publish_batch(pg_conn, "b3").published
    after = _assert_consistent(pg_conn)
    assert after["오피"] == 1


def test_migration_counts_old_shape_and_stale_function(pg_conn):
    _original(pg_conn)
    expected = _assert_consistent(pg_conn)
    # 옛 모양: 문서 빈도 표가 없던 DB
    pg_conn.execute(f"DROP TABLE {schema.SEARCH_TOKEN_DF_TABLE}, {schema.SEARCH_TOKEN_STATS_TABLE}")
    assert repo.search_token_stats(pg_conn) is None
    repo.apply_migrations(pg_conn, DIM)
    assert _assert_consistent(pg_conn) == expected

    # 다른 판의 토큰 함수로 센 통계는 버리고 다시 센다
    pg_conn.execute(f"UPDATE {schema.SEARCH_TOKEN_STATS_TABLE} SET tokens_function = 'old_v0'")
    pg_conn.execute(f"UPDATE {schema.SEARCH_TOKEN_DF_TABLE} SET df = df + 5")
    repo.apply_migrations(pg_conn, DIM)
    assert _assert_consistent(pg_conn) == expected

    # 통계 행이 맞으면 마이그레이션은 다시 세지 않는다 (멱등, 값도 그대로)
    repo.apply_migrations(pg_conn, DIM)
    assert repo.stored_search_token_df(pg_conn) == expected


def test_publish_heals_missing_stats_row(pg_conn):
    _original(pg_conn)
    pg_conn.execute(f"DELETE FROM {schema.SEARCH_TOKEN_STATS_TABLE}")
    extra = ChunkVersion(_chunk("D1", "5", "오피스텔 추가 안내"), 1)
    _load(pg_conn, "b4", [extra])
    _assert_consistent(pg_conn)


# ---------------------------------------------------------------------------
# 고르는 키워드 질의
# ---------------------------------------------------------------------------

FILLER = [
    "청약 신청 일정은 인터넷 접수로만 진행합니다",
    "무주택 세대구성원 요건을 확인해야 합니다",
]


def _many(conn, n: int) -> None:
    repo.apply_migrations(conn, DIM)
    repo.upsert_documents(conn, [_doc("D1")])
    versions = []
    for i in range(n):
        text = f"{FILLER[i % 2]} 항목 {i}"
        if i in (7, 8, 9):
            text = f"신혼부부특별공급은 소득 기준 {130 + i}퍼센트 이하 {i}"
        versions.append(ChunkVersion(_chunk("D1", str(i), text), 1))
    _load(conn, "b1", versions)
    conn.execute("ANALYZE chunks")


def _search(conn, mode="keyword", reports=None, **options):
    return r.HybridNoticeSearch(
        lambda: nullcontext(conn),
        EMBEDDER,
        mode=mode,
        keyword_options=r.KeywordOptions(**options),
        on_keyword=None if reports is None else reports.append,
    )


def test_selective_query_uses_gin_index_and_finds_rare_rows(pg_conn):
    _many(pg_conn, 400)
    reports: list = []
    search = _search(pg_conn, reports=reports)
    hits = search.search_scored("신혼부부 특별공급 소득 기준", QueryConditions(), k=5)
    assert {h.chunk.item_no for h in hits} == {"7", "8", "9"}
    (report,) = reports
    assert report.outcome == "searched" and report.plan.strategy == "selective"
    assert report.plan.dropped_common == 0 and report.plan.match_tokens

    with pg_conn.cursor() as cur:
        plan = search.plan_keyword(cur, "신혼부부 특별공급 소득 기준")
    sql, params = r.build_keyword_query("q", k=5, plan=plan)
    explain = "\n".join(x[0] for x in pg_conn.execute("EXPLAIN " + sql, params).fetchall())
    assert schema.KEYWORD_INDEX_NAME in explain, explain


def test_common_tokens_are_dropped_and_all_common_question_skips_keyword(pg_conn):
    _many(pg_conn, 400)
    reports: list = []
    # 비율 상한만 보게 바닥을 0으로: '청약'(절반의 청크)은 흔한 토큰이다
    search = _search(pg_conn, reports=reports, max_df_ratio=0.1, common_df_floor=0)
    assert search.search_scored("청약 신청 일정", QueryConditions(), k=5) == []
    assert reports[-1].outcome == "skipped"
    assert reports[-1].plan.skip_reason == r.SKIP_NO_RARE_TOKENS

    # hybrid는 키워드를 건너뛰고 벡터로 답한다
    hybrid = _search(pg_conn, mode="hybrid", reports=reports, max_df_ratio=0.1, common_df_floor=0)
    assert hybrid.search_scored("청약 신청 일정", QueryConditions(), k=5)
    assert reports[-1].outcome == "skipped"

    # 흔한 토큰과 드문 토큰이 섞이면 드문 토큰으로만 거른다
    search.search_scored("청약 신혼부부", QueryConditions(), k=5)
    plan = reports[-1].plan
    assert plan.dropped_common > 0 and "청약" not in plan.match_tokens
    assert "청약" in plan.rank_tokens  # 순위는 질문의 모든 토큰으로 (rank_with='all')


def test_candidate_cap_bounds_ranked_rows(pg_conn):
    _many(pg_conn, 400)
    capped = _search(pg_conn, candidate_cap=2, max_df_ratio=1.0)
    hits = capped.search_scored("무주택 세대구성원 요건", QueryConditions(), k=10)
    assert len(hits) == 2  # 걸린 행은 200개지만 순위는 2개에만 매긴다
    uncapped = _search(pg_conn, candidate_cap=1000, max_df_ratio=1.0)
    assert len(uncapped.search_scored("무주택 세대구성원 요건", QueryConditions(), k=10)) == 10


def test_selective_and_all_agree_when_nothing_is_dropped(pg_conn):
    """토큰을 하나도 빼지 않고 상한도 넉넉하면 옛 질의와 결과(키·점수)가 같다."""
    _many(pg_conn, 120)
    question = "신혼부부 특별공급 소득 기준 140퍼센트"
    old = _search(pg_conn, strategy="all").search_scored(question, QueryConditions(), k=10)
    new = _search(
        pg_conn, max_df_ratio=1.0, max_tokens=64, min_match=1, candidate_cap=10_000
    ).search_scored(question, QueryConditions(), k=10)
    assert [(h.chunk.chunk_key, h.score) for h in new] == [
        (h.chunk.chunk_key, h.score) for h in old
    ]


def test_missing_df_tables_fall_back_to_all_tokens_query(pg_conn):
    _many(pg_conn, 60)
    pg_conn.execute(f"DROP TABLE {schema.SEARCH_TOKEN_DF_TABLE}, {schema.SEARCH_TOKEN_STATS_TABLE}")
    reports: list = []
    search = _search(pg_conn, reports=reports)
    assert search.search_scored("신혼부부 특별공급", QueryConditions(), k=5)
    assert reports[-1].plan.strategy == "all"
    assert reports[-1].plan.fallback_reason == "no_df"
    repo.apply_migrations(pg_conn, DIM)  # 표가 생기면 다음 검색부터 고른다
    search.search_scored("신혼부부 특별공급", QueryConditions(), k=5)
    assert reports[-1].plan.strategy == "selective"


def test_keyword_timeout_is_lowered_then_restored(pg_conn):
    _many(pg_conn, 60)
    pg_conn.execute("SET statement_timeout = 5000")
    seen: list = []

    search = _search(pg_conn, timeout_ms=1234)
    original = search.run_keyword

    def run_keyword(conn, cur, sql, params, *, plan):
        rows = original(conn, cur, sql, params, plan=plan)
        cur.execute("SHOW statement_timeout")
        seen.append(next(iter(cur.fetchall()))["statement_timeout"])
        return rows

    search.run_keyword = run_keyword  # type: ignore[method-assign]
    assert search.search_scored("신혼부부 특별공급", QueryConditions(), k=5)
    assert seen == ["5s"]  # 질의 뒤에는 연결 값으로 되돌린다
    assert pg_conn.execute("SHOW statement_timeout").fetchone()[0] == "5s"

    # 연결 값이 더 짧으면 그 값을 쓴다 (늘리지 않는다)
    with pg_conn.transaction(), pg_conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SET LOCAL statement_timeout = 700")
        cur.execute(r.KEYWORD_TIMEOUT_SQL, {"ms": 1234})
        cur.execute("SHOW statement_timeout")
        assert cur.fetchone()["statement_timeout"] == "700ms"
        cur.execute(r.KEYWORD_TIMEOUT_SQL, {"ms": 300})
        cur.execute("SHOW statement_timeout")
        assert cur.fetchone()["statement_timeout"] == "300ms"
    pg_conn.execute("RESET statement_timeout")


def test_keyword_timeout_falls_back_to_vector(pg_conn):
    """키워드 질의가 시간을 넘기면 savepoint만 되돌리고 벡터 결과로 답한다."""
    _many(pg_conn, 60)
    reports: list = []
    search = _search(pg_conn, mode="hybrid", reports=reports, timeout_ms=1)
    slow = "SELECT pg_sleep(0.2), 1 AS id, 0.0 AS score"
    hits = []
    with pg_conn.transaction(), pg_conn.cursor(row_factory=dict_row) as cur:
        plan = search.plan_keyword(cur, "신혼부부")
        rows = search.run_keyword(pg_conn, cur, slow, {}, plan=plan)
        assert rows is None
        cur.execute("SELECT 1 AS ok")  # 바깥 트랜잭션은 살아 있다
        hits = cur.fetchall()
    assert hits == [{"ok": 1}]
    assert reports[-1].outcome == "timeout"


def test_df_tables_in_another_search_path_schema_are_ignored(pg_conn):
    """작업 스키마에 표가 없을 때 search_path 뒤쪽 스키마(운영 public 등)의 문서 빈도를 읽거나
    고치지 않는다: 검색은 옛 질의, 증분은 건너뜀."""
    _many(pg_conn, 60)
    work = pg_conn.execute("SELECT current_schema()").fetchone()[0]
    pg_conn.execute(f"DROP TABLE {schema.SEARCH_TOKEN_DF_TABLE}, {schema.SEARCH_TOKEN_STATS_TABLE}")
    other = f"{work}_df"
    pg_conn.execute(f"CREATE SCHEMA {other}")
    try:
        pg_conn.execute(f"SET search_path TO {other}")
        for statement in schema.search_token_df_statements():
            pg_conn.execute(statement)
        pg_conn.execute(
            f"INSERT INTO {schema.SEARCH_TOKEN_STATS_TABLE} (id, tokens_function, n_docs) "
            "VALUES (1, %s, 999999)",
            (schema.SEARCH_TOKENS_FUNCTION,),
        )
        pg_conn.execute(f"INSERT INTO {schema.SEARCH_TOKEN_DF_TABLE} VALUES ('신혼', 5)")
        pg_conn.execute(f"SET search_path TO {work}, {other}, public")

        assert not repo.search_token_df_present(pg_conn)
        assert repo.search_token_stats(pg_conn) is None
        reports: list = []
        search = _search(pg_conn, reports=reports)
        assert search.search_scored("신혼부부 특별공급", QueryConditions(), k=5)
        assert reports[-1].plan.fallback_reason == "no_df"
        assert repo.apply_search_token_df_delta(pg_conn, 1, "true", {}) == 0
        row = pg_conn.execute(f"SELECT n_docs FROM {other}.{schema.SEARCH_TOKEN_STATS_TABLE}")
        assert row.fetchone()[0] == 999999
        df = pg_conn.execute(f"SELECT df FROM {other}.{schema.SEARCH_TOKEN_DF_TABLE}").fetchall()
        assert df == [(5,)]
    finally:
        pg_conn.execute(f"SET search_path TO {work}, public")
        pg_conn.execute(f"DROP SCHEMA {other} CASCADE")
