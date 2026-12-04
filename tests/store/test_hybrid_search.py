"""HybridNoticeSearch 단위 테스트: DB 대신 실행한 SQL을 기록하는 가짜 연결을 쓴다."""

from contextlib import contextmanager

import pytest

from housing_rag.domain import Citation, DocumentKind, QueryConditions
from housing_rag.store.retrieval import HybridNoticeSearch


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
        "metadata": {"region": "세종"},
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

    def execute(self, sql, params=None):
        self._conn.executed.append((sql, params))
        if "ts_rank_cd" in sql:
            self._rows = self._conn.keyword_rows
        elif "<=>" in sql:
            self._rows = self._conn.vector_rows
        else:
            self._rows = []

    def fetchall(self):
        return list(self._rows)


class FakeConn:
    def __init__(self, vector_rows, keyword_rows):
        self.vector_rows = vector_rows
        self.keyword_rows = keyword_rows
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
    return HybridNoticeSearch(factory, embedder, **kwargs), embedder


def test_hybrid_fuses_with_rrf_and_returns_versioned_citations():
    # 벡터 [1, 2, 3], 키워드 [3, 4]. RRF(k=60):
    # 3 = 1/63 + 1/61, 1 = 1/61, 2 = 1/62, 4 = 1/62 (2가 먼저 등장)
    conn = FakeConn([_row(1, 0.9), _row(2, 0.8), _row(3, 0.7)], [_row(3, 2.0), _row(4, 1.0)])
    search, embedder = _make(conn)

    citations = search.search("특별공급 소득 기준", QueryConditions(region="세종"), k=3)

    assert [c.item_no for c in citations] == ["3.1", "1.1", "2.1"]
    assert citations[0] == Citation(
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
    assert len(conn.executed) == 3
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
