"""HybridNoticeSearch 단위 테스트: DB 대신 실행한 SQL을 기록하는 가짜 연결을 쓴다."""

from contextlib import contextmanager
from datetime import date

import pytest

from housing_rag.domain import DocumentKind, QueryConditions
from housing_rag.ingest.correction_notice import (
    SECTION_AFTER,
    CorrectionAwareCitation,
    CorrectionEntry,
    CorrectionNote,
    DocumentCorrectionNote,
)
from housing_rag.store.retrieval import HybridNoticeSearch, KeywordOptions
from housing_rag.store.schema import keyword_tsvector_sql


def _row(
    row_id: int,
    score: float,
    *,
    notice_version: int = 2,
    text: str = "본문",
    valid_to_version: int | None = None,
    valid_from_version: int = 1,
    end_page: int | None = None,
    document_kind: str = "original",
    metadata: dict | None = None,
) -> dict:
    return {
        "id": row_id,
        "chunk_key": f"doc-1:{row_id}:0",
        "notice_id": "N1",
        "document_id": "doc-1",
        "page": 10 + row_id,
        "end_page": end_page,
        "item_no": f"{row_id}.1",
        "kind": "text",
        "heading": "제목",
        "text": text,
        "content_hash": "h",
        "metadata": metadata or {"region": "세종"},
        "valid_from_version": valid_from_version,
        "valid_to_version": valid_to_version,
        "document_kind": document_kind,
        "notice_version": notice_version,
        "score": score,
    }


class FakeCursor:
    def __init__(self, conn):
        self._conn = conn
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None, *, prepare=None):
        self._conn.executed.append((sql, params))
        if "pg_attribute" in sql and "search_tokens" in sql:
            self._rows = self._conn.legacy_keyword_rows
        elif "pg_attribute" in sql:
            self._rows = self._conn.column_rows
        elif "ts_rank_cd" in sql:
            self._rows = self._conn.keyword_rows
        elif "<=>" in sql:
            self._rows = self._conn.vector_rows
        elif "correction_notes" in sql:
            self._rows = self._conn.note_rows
        else:
            self._rows = []

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    def __init__(self, vector_rows, keyword_rows):
        self.vector_rows = vector_rows
        self.keyword_rows = keyword_rows
        self.note_rows: list = []
        self.column_rows: list = []  # 저장 형식 자동 감지 질의 결과
        self.legacy_keyword_rows: list = []  # 옛 search_tokens 열 감지 질의 결과
        self.executed: list = []
        self.transactions = 0

    @contextmanager
    def transaction(self):
        self.transactions += 1
        yield

    def cursor(self, row_factory=None):
        return FakeCursor(self)


class FakeEmbedder:
    dimension = 2

    def __init__(self):
        self.calls: list = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return [[1.0, 0.0] for _ in texts]


def _make(conn, **kwargs):
    @contextmanager
    def factory():
        yield conn

    embedder = FakeEmbedder()
    # 저장 형식·키워드 출처를 정해 두면 감지 질의가 없어 실행 순서를 그대로 확인할 수 있다.
    kwargs.setdefault("embedding_storage", "vector")
    kwargs.setdefault("keyword_source", "expression")
    # 옛 질의(모든 토큰 OR, 시간 상한 없음): 문서 빈도 조회·savepoint가 없어 순서가 그대로다.
    # 고르는 질의는 아래 '키워드 질의 고르기' 테스트가 따로 본다.
    kwargs.setdefault("keyword_options", KeywordOptions(strategy="all", timeout_ms=0))
    return HybridNoticeSearch(factory, embedder, **kwargs), embedder


def test_hybrid_fuses_with_rrf_and_returns_versioned_citations():
    # 벡터 [1, 2, 3], 키워드 [3, 4]. RRF(k=60):
    # 3 = 1/63 + 1/61, 1 = 1/61, 2 = 1/62, 4 = 1/62 (2가 먼저 등장)
    conn = FakeConn([_row(1, 0.9), _row(2, 0.8), _row(3, 0.7)], [_row(3, 2.0), _row(4, 1.0)])
    search, embedder = _make(conn)

    citations = search.search("특별공급 소득 기준", QueryConditions(region="세종"), k=3)

    assert [c.item_no for c in citations] == ["3.1", "1.1", "2.1"]
    assert citations[0] == CorrectionAwareCitation(
        notice_id="N1",
        document_id="doc-1",
        notice_version=2,
        page=13,
        item_no="3.1",
        quote="본문",
        end_page=None,
        valid_from_version=1,
        document_kind=DocumentKind.ORIGINAL,
    )
    assert embedder.calls == [["특별공급 소득 기준"]]
    # 한 트랜잭션 안에서 ef_search를 먼저 설정하고 두 질의를 실행
    assert conn.transactions == 1
    assert conn.executed[0][0] == "SET LOCAL hnsw.ef_search = 100"
    # 벡터·키워드 질의 + 결과 공고의 정정 이력 질의 (같은 트랜잭션)
    assert len(conn.executed) == 4
    assert "correction_notes" in conn.executed[3][0]
    assert conn.executed[3][1] == {"notice_ids": ["N1"]}
    vector_params = conn.executed[1][1]
    assert vector_params["region_prefix"] == "세종%"
    assert vector_params["limit"] == 20  # candidate_k


def test_scored_results_carry_rrf_scores():
    conn = FakeConn([_row(1, 0.9)], [_row(1, 3.0)])
    search, _ = _make(conn)
    scored = search.search_scored("공급", QueryConditions(), k=5)
    assert len(scored) == 1
    assert scored[0].source == "rrf"
    assert scored[0].score == pytest.approx(2 / 61)
    assert scored[0].chunk.metadata == {"region": "세종"}


def test_vector_only_mode_skips_keyword_query():
    conn = FakeConn([_row(2, 0.8), _row(1, 0.5)], [_row(9, 9.0)])
    search, _ = _make(conn, mode="vector")
    scored = search.search_scored("공급", QueryConditions(), k=5)
    assert [s.chunk.item_no for s in scored] == ["2.1", "1.1"]
    assert [s.score for s in scored] == [0.8, 0.5]
    assert not any("ts_rank_cd" in sql for sql, _ in conn.executed)


def test_keyword_only_mode_skips_embedding_and_ef_search():
    conn = FakeConn([_row(1, 0.9)], [_row(4, 1.0)])
    search, embedder = _make(conn, mode="keyword")
    citations = search.search("공급", QueryConditions(), k=5)
    assert [c.item_no for c in citations] == ["4.1"]
    assert embedder.calls == []
    assert not any("hnsw.ef_search" in sql for sql, _ in conn.executed)


def test_query_without_keyword_tokens_falls_back_to_vector():
    conn = FakeConn([_row(1, 0.9)], [_row(4, 1.0)])
    search, _ = _make(conn)
    citations = search.search("???", QueryConditions(), k=5)
    assert [c.item_no for c in citations] == ["1.1"]


def test_long_quote_is_truncated():
    conn = FakeConn([_row(1, 0.9, text="가" * 10)], [])
    search, _ = _make(conn, mode="vector", max_quote_chars=4)
    assert search.search("공급", QueryConditions(), k=1)[0].quote == "가가가가…"


def test_post_filter_mode_passes_through():
    conn = FakeConn([_row(1, 0.9)], [])
    search, _ = _make(conn, mode="vector", filter_mode="post", overfetch=3, candidate_k=10)
    search.search("공급", QueryConditions(region="세종"), k=2)
    sql, params = conn.executed[1]
    assert ") cand" in sql
    assert params["candidate_limit"] == 30


def test_post_mode_raises_ef_search_to_candidate_limit():
    # k=30 -> candidate_k = max(30, 20) = 30, post 후보 = 30 * 4 = 120 > ef_search 100
    conn = FakeConn([_row(1, 0.9)], [])
    search, _ = _make(conn, mode="vector", filter_mode="post", ef_search=100)
    search.search("공급", QueryConditions(), k=30)
    assert conn.executed[0][0] == "SET LOCAL hnsw.ef_search = 120"
    assert conn.executed[1][1]["candidate_limit"] == 120


def test_iterative_scan_knob_is_set_in_same_transaction():
    conn = FakeConn([_row(1, 0.9)], [])
    search, _ = _make(conn, mode="vector", iterative_scan="relaxed_order")
    search.search("공급", QueryConditions(), k=5)
    assert [sql for sql, _ in conn.executed[:2]] == [
        "SET LOCAL hnsw.ef_search = 100",
        "SET LOCAL hnsw.iterative_scan = relaxed_order",
    ]
    with pytest.raises(ValueError):
        _make(conn, iterative_scan="sideways")


def test_versioned_hits_expose_validity_range():
    conn = FakeConn(
        [_row(1, 0.9, notice_version=1, valid_to_version=2), _row(2, 0.8, notice_version=2)], []
    )
    search, _ = _make(conn, mode="vector", current_only=False)
    hits = search.search_versioned("공급", QueryConditions(), k=5)
    assert [(h.scored.chunk.item_no, h.notice_version, h.valid_to_version) for h in hits] == [
        ("1.1", 1, 2),
        ("2.1", 2, None),
    ]
    assert [h.current for h in hits] == [False, True]


def test_citation_carries_page_range_validity_start_and_document_kind():
    # 정정공고(v2)에서 온 두 페이지짜리 청크: 공고 버전 3 기준으로 인용하지만
    # 문구 자체는 v2부터 유효하고 정정공고 문서에 실려 있다.
    conn = FakeConn(
        [
            _row(
                1,
                0.9,
                notice_version=3,
                valid_from_version=2,
                end_page=12,
                document_kind="correction",
            )
        ],
        [],
    )
    search, _ = _make(conn, mode="vector")
    [citation] = search.search("공급", QueryConditions(), k=1)
    assert (citation.page, citation.end_page) == (11, 12)
    assert citation.notice_version == 3
    assert citation.valid_from_version == 2
    assert citation.document_kind is DocumentKind.CORRECTION
    scored = search.search_scored("공급", QueryConditions(), k=1)[0]
    assert scored.chunk.end_page == 12
    assert scored.valid_from_version == 2


def test_citation_carries_section_and_correction_history():
    """정정 반영본 문구: 구역(section), 인용 문서의 정정 안내 박스, 공고의 정정 이력이 실린다."""
    row = _row(
        1,
        0.9,
        notice_version=1,
        document_kind="correction",
        metadata={"region": "세종", "section": SECTION_AFTER},
    )
    conn = FakeConn([row], [])
    conn.note_rows = [
        {
            "notice_id": "N1",
            "document_id": "doc-1",
            "correction_date": date(2026, 8, 6),
            "reason": "성능 수준이 오표기되어 다음과 같이 정정합니다.",
            "entries": [
                {
                    "original_page_ref": 71,
                    "title": "친환경주택의 성능 수준",
                    "before_text": "적용",
                    "after_text": "미적용",
                }
            ],
        }
    ]
    search, _ = _make(conn, mode="vector")
    (citation,) = search.search("보일러", QueryConditions(), k=1)

    note = CorrectionNote(
        date(2026, 8, 6),
        "성능 수준이 오표기되어 다음과 같이 정정합니다.",
        (CorrectionEntry(71, "친환경주택의 성능 수준", "적용", "미적용"),),
    )
    assert isinstance(citation, CorrectionAwareCitation)
    assert (citation.document_kind, citation.valid_from_version) == (DocumentKind.CORRECTION, 1)
    assert citation.section == SECTION_AFTER
    assert citation.document_note == note
    assert citation.notice_history == (DocumentCorrectionNote("N1", "doc-1", note),)


def test_scored_search_skips_correction_history_query():
    conn = FakeConn([_row(1, 0.9)], [])
    search, _ = _make(conn, mode="vector")
    search.search_scored("공급", QueryConditions(), k=1)
    assert not any("correction_notes" in sql for sql, _ in conn.executed)


# --- 임베딩 저장 형식 (vector / halfvec) -------------------------------------


def test_explicit_halfvec_storage_casts_query_vector():
    conn = FakeConn([_row(1, 0.9)], [])
    search, _ = _make(conn, mode="vector", embedding_storage="halfvec")
    search.search("공급", QueryConditions(), k=1)
    vector_sql = next(sql for sql, _ in conn.executed if "<=>" in sql)
    assert "%(qvec)s::halfvec" in vector_sql
    assert "::vector" not in vector_sql
    assert not any("pg_attribute" in sql for sql, _ in conn.executed)


def test_storage_is_detected_once_from_catalog_in_same_transaction():
    conn = FakeConn([_row(1, 0.9)], [])
    conn.column_rows = [{"typname": "halfvec", "atttypmod": 512}]
    search, _ = _make(conn, mode="vector", embedding_storage=None)

    search.search("공급", QueryConditions(), k=1)
    search.search("공급", QueryConditions(), k=1)

    detections = [sql for sql, _ in conn.executed if "pg_attribute" in sql]
    assert len(detections) == 1  # 처음 한 번만 읽고 기억한다
    assert conn.transactions == 2
    assert conn.executed[0][0] == detections[0]  # 첫 검색 트랜잭션 안에서 먼저 읽는다
    assert search.embedding_storage == "halfvec"
    vector_sqls = [sql for sql, _ in conn.executed if "<=>" in sql]
    assert len(vector_sqls) == 2 and all("::halfvec" in sql for sql in vector_sqls)


def test_storage_detection_defaults_to_vector_when_column_is_missing():
    conn = FakeConn([_row(1, 0.9)], [])
    search, _ = _make(conn, mode="vector", embedding_storage=None)
    search.search("공급", QueryConditions(), k=1)
    vector_sql = next(sql for sql, _ in conn.executed if "<=>" in sql)
    assert "%(qvec)s::vector" in vector_sql
    # 열을 못 찾은 기본값은 기억하지 않는다 (테이블이 나중에 생길 수 있다)
    assert search.embedding_storage is None


def test_missing_column_default_is_not_cached_until_table_appears():
    """첫 적재 전에 검색한 서빙 인스턴스도 나중에 생긴 halfvec 열을 감지한다."""
    conn = FakeConn([_row(1, 0.9)], [])
    search, _ = _make(conn, mode="vector", embedding_storage=None)
    search.search("공급", QueryConditions(), k=1)  # 아직 chunks 없음 -> vector, 캐시 안 함

    conn.column_rows = [{"typname": "halfvec", "atttypmod": 512}]
    conn.executed.clear()
    search.search("공급", QueryConditions(), k=1)

    assert search.embedding_storage == "halfvec"
    vector_sql = next(sql for sql, _ in conn.executed if "<=>" in sql)
    assert "%(qvec)s::halfvec" in vector_sql


def test_keyword_only_search_does_not_detect_storage():
    conn = FakeConn([], [_row(1, 1.0)])
    search, _ = _make(conn, mode="keyword", embedding_storage=None)
    search.search("특별공급 소득", QueryConditions(), k=1)
    assert not any("atttypmod" in sql for sql, _ in conn.executed)
    assert search.embedding_storage is None


def test_keyword_search_uses_index_expression():
    conn = FakeConn([], [_row(1, 1.0)])
    search, _ = _make(conn, mode="keyword")
    search.search("특별공급", QueryConditions(), k=1)
    keyword_sql = next(sql for sql, _ in conn.executed if "ts_rank_cd" in sql)
    expr = keyword_tsvector_sql("c")
    assert f"ts_rank_cd({expr}," in keyword_sql
    assert f"WHERE {expr} @@" in keyword_sql
    assert "search_tokens @@" not in keyword_sql


def test_keyword_source_detects_legacy_column_without_caching():
    """마이그레이션 전 DB(저장 열이 남음)는 열로 검색하고, 열이 사라지면 식으로 넘어간다."""
    conn = FakeConn([], [_row(1, 1.0)])
    search, _ = _make(conn, mode="keyword", keyword_source=None)
    conn.legacy_keyword_rows = [{"?column?": 1}]
    search.search("특별공급", QueryConditions(), k=1)
    keyword_sql = next(sql for sql, _ in conn.executed if "ts_rank_cd" in sql)
    assert "ts_rank_cd(c.search_tokens," in keyword_sql
    assert search.keyword_source is None  # 옛 열은 기억하지 않는다

    conn.legacy_keyword_rows = []
    conn.executed.clear()
    search.search("특별공급", QueryConditions(), k=1)
    keyword_sql = next(sql for sql, _ in conn.executed if "ts_rank_cd" in sql)
    assert f"ts_rank_cd({keyword_tsvector_sql('c')}," in keyword_sql
    assert search.keyword_source == "expression"
    conn.executed.clear()
    search.search("특별공급", QueryConditions(), k=1)
    assert not any("pg_attribute" in sql for sql, _ in conn.executed)  # 기억한 뒤로는 안 본다


def test_unknown_keyword_source_is_rejected():
    with pytest.raises(ValueError):
        _make(FakeConn([], []), keyword_source="stored")


def test_unknown_storage_is_rejected():
    with pytest.raises(ValueError):
        _make(FakeConn([], []), embedding_storage="float8")
