"""질문한 공고 안 검색 (QueryConditions.notice_ids): 질의 조립·키워드 계획·합치기 (DB 없음)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

import pytest

from housing_rag.domain import EvidenceQuery, QueryConditions
from housing_rag.store.retrieval import (
    SCOPED_KEYWORD_MAX_TOKENS,
    HybridNoticeSearch,
    KeywordPlan,
    MetadataFilters,
    build_keyword_query,
    build_vector_query,
    plan_scoped_keyword_query,
)
from housing_rag.store.tokenize import query_tokens

SCOPED = MetadataFilters(notice_ids=("2026000570",))


def test_notice_scope_drops_region_and_supply_type_filters() -> None:
    conditions = QueryConditions(
        region="세종", supply_types=("모르는 유형",), notice_ids=("570", "571", "570")
    )
    filters = MetadataFilters.from_conditions(conditions)
    # 공고가 지역·공급 유형보다 좁다. 별칭표에 없는 유형 이름으로 되묻지도 않는다.
    assert filters == MetadataFilters(notice_ids=("570", "571"))
    assert filters.scoped

    unscoped = MetadataFilters.from_conditions(QueryConditions(region="세종"))
    assert unscoped.region == "세종" and not unscoped.scoped


@pytest.mark.parametrize("filter_mode", ["pre", "post"])
def test_scoped_vector_query_is_an_exact_scan_of_the_notice(filter_mode: str) -> None:
    sql, params = build_vector_query(
        [0.1, 0.2],
        k=6,
        filters=SCOPED,
        filter_mode=filter_mode,  # type: ignore[arg-type]
    )
    assert "c.notice_id = ANY(%(notice_ids)s::text[])" in sql
    assert params["notice_ids"] == ["2026000570"] or params["notice_ids"] == ("2026000570",)
    # 공고 하나의 청크는 수백 개: HNSW 후보(ef_search) 안에서 거르지 않고 거리를 모두 잰다
    assert "AS MATERIALIZED" in sql
    assert "valid_to_version IS NULL" in sql  # 현재 유효한 문구만


def test_scoped_keyword_plan_keeps_common_tokens_with_idf_weights() -> None:
    query = "분양가에 발코니 확장비 들어가 있는 거예요?"
    tokens = query_tokens(query)
    df = {t: 10 for t in tokens}
    df["발코니"] = 90_000  # 전체 색인에서는 흔한 토큰 → selective 계획은 버린다
    df.pop("거예요", None)  # 색인에 없는 토큰은 뺀다
    plan = plan_scoped_keyword_query(query, df, n_docs=100_000)

    assert plan.strategy == "scoped" and not plan.skipped
    assert "발코니" in plan.match_tokens and "거예요" not in plan.match_tokens
    assert plan.min_match == 1
    # 드문 토큰일수록 가중치가 크다
    weights = dict(zip(plan.match_tokens, plan.weights, strict=True))
    assert weights["발코니"] < weights["확장비"]


def test_scoped_keyword_plan_caps_tokens_and_skips_when_nothing_is_indexed() -> None:
    many = " ".join(f"낱말{i:03d}" for i in range(200))
    tokens = query_tokens(many)
    plan = plan_scoped_keyword_query(many, {t: 1 for t in tokens}, n_docs=10)
    assert len(plan.match_tokens) == SCOPED_KEYWORD_MAX_TOKENS

    assert plan_scoped_keyword_query("발코니", {}, n_docs=10).skipped
    assert plan_scoped_keyword_query("", {}, n_docs=10).skipped


def test_scoped_keyword_query_ranks_notice_chunks_by_idf_sum() -> None:
    plan = plan_scoped_keyword_query("발코니 확장비", {"발코니": 5, "확장비": 2}, n_docs=100)
    sql, params = build_keyword_query("발코니 확장비", k=6, filters=SCOPED, plan=plan)
    assert "c.notice_id = ANY(%(notice_ids)s::text[])" in sql
    assert "strpos(" in sql and "WHERE score > 0" in sql
    assert "@@" not in sql  # GIN 거르기(최소 일치)를 하지 않는다
    assert params["limit"] == 6
    assert {params["kw_tok_0"], params["kw_tok_1"]} == {"발코니", "확장비"}


def test_scoped_plan_requires_a_notice_filter() -> None:
    plan = plan_scoped_keyword_query("발코니", {"발코니": 5}, n_docs=100)
    with pytest.raises(ValueError, match="scoped"):
        build_keyword_query("발코니", k=5, filters=MetadataFilters(region="세종"), plan=plan)


def test_scoped_keyword_forces_pre_filter_for_other_plans() -> None:
    plan = KeywordPlan("all", ("발코니",), match_tokens=("발코니",), rank_tokens=("발코니",))
    sql, _ = build_keyword_query("발코니", k=5, filters=SCOPED, filter_mode="post", plan=plan)
    # post라면 전체 후보를 먼저 잘라 그 공고의 청크가 거의 남지 않는다 → pre로 건다
    assert "candidate_limit" not in sql


# --- HybridNoticeSearch: 공고 안이면 scoped 계획·작은 RRF 상수·긴 인용 -------------------


class _Cursor:
    def __init__(self, conn: _Conn) -> None:
        self.conn = conn
        self._rows: list[Any] = []

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None, prepare: Any = None) -> None:
        self.conn.executed.append(sql)
        if "tokens_function" in sql:  # TOKEN_DF_LOOKUP_SQL
            from housing_rag.store.schema import SEARCH_TOKENS_FUNCTION

            self._rows = [
                {"tokens_function": SEARCH_TOKENS_FUNCTION, "n_docs": 100, "token": t, "df": 3}
                for t in params["tokens"]
            ]
        elif "present" in sql.lower() and "token" in sql.lower():  # TOKEN_DF_PRESENT_SQL
            self._rows = [{"present": True}]
        elif "strpos(" in sql:  # 공고 안 키워드 질의
            self._rows = [self.conn.row("k1", 1.0), self.conn.row("both", 0.8)]
        elif "<=>" in sql:  # 벡터 질의
            self._rows = [self.conn.row("v1", 0.9), self.conn.row("both", 0.8)]
        else:
            self._rows = []

    def fetchall(self) -> list[Any]:
        return list(self._rows)


class _Conn:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def row(self, row_id: str, score: float) -> dict[str, Any]:
        return {
            "id": row_id,
            "chunk_key": row_id,
            "notice_id": "2026000570",
            "document_id": "doc",
            "page": 1,
            "end_page": None,
            "item_no": row_id,
            "kind": "text",
            "heading": "",
            "text": "가" * 1500,
            "content_hash": "h",
            "metadata": {},
            "valid_from_version": 1,
            "valid_to_version": None,
            "document_kind": "original",
            "notice_version": 1,
            "score": score,
        }

    def cursor(self, row_factory: Any = None) -> _Cursor:
        return _Cursor(self)

    @contextmanager
    def transaction(self) -> Any:
        yield

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class _Embedder:
    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2] for _ in texts]


def test_hybrid_search_inside_a_notice_uses_scoped_keyword_and_long_quotes() -> None:
    conn = _Conn()
    search = HybridNoticeSearch(
        lambda: conn,
        _Embedder(),
        embedding_storage="vector",
        keyword_source="expression",
        max_quote_chars=400,
        scoped_quote_chars=1000,
    )
    cits = search.search("발코니 확장비", QueryConditions(notice_ids=("2026000570",)), k=3)

    assert any("strpos(" in sql for sql in conn.executed)
    # 'both'는 두 갈래에 다 있어 맨 앞, 나머지는 각 갈래 1위
    assert [c.item_no for c in cits][0] == "both"
    # 공고 안 검색은 인용 문구를 scoped_quote_chars까지 싣는다 (잘리면 말줄임표 하나)
    assert all(len(c.quote) == 1001 and c.quote.endswith("…") for c in cits)

    conn.executed.clear()
    unscoped = search.search("발코니 확장비", QueryConditions(), k=3)
    assert not any("strpos(" in sql and "WHERE score > 0" in sql for sql in conn.executed)
    assert all(len(c.quote) == 401 for c in unscoped)


# --- 공고 여럿을 한 번에 (search_batch, per_notice) ----------------------------------

L6, L7 = "2026000570", "2026000571"


class _BatchConn(_Conn):
    """공고별 순위 질의(PARTITION BY)에는 두 공고의 행을, 공고 하나·전체 질의에는 L6 행을 준다."""

    def __init__(self) -> None:
        super().__init__()
        self.opened = 0

    def row_in(self, notice_id: str, row_id: str, score: float) -> dict[str, Any]:
        return {**self.row(row_id, score), "notice_id": notice_id}

    def cursor(self, row_factory: Any = None) -> _Cursor:
        return _BatchCursor(self)


class _BatchCursor(_Cursor):
    def execute(self, sql: str, params: Any = None, prepare: Any = None) -> None:
        super().execute(sql, params, prepare)
        if "PARTITION BY notice_id" not in sql:
            return
        c: _BatchConn = self.conn  # type: ignore[assignment]
        if "strpos(" in sql:  # 키워드: 공고마다 순위대로 (notice_id, 공고 안 순위 순)
            self._rows = [
                c.row_in(L6, "k6", 2.0),
                c.row_in(L6, "both6", 1.0),
                c.row_in(L7, "k7", 2.0),
            ]
        else:  # 벡터
            self._rows = [
                c.row_in(L6, "v6", 0.9),
                c.row_in(L6, "both6", 0.8),
                c.row_in(L6, "v6b", 0.7),
                c.row_in(L7, "v7", 0.9),
            ]


class _CountingEmbedder(_Embedder):
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(list(texts))
        return super().embed(texts)


def test_search_batch_uses_one_embedding_request_and_one_connection() -> None:
    conn = _BatchConn()
    embedder = _CountingEmbedder()

    def factory() -> _BatchConn:
        conn.opened += 1
        return conn

    search = HybridNoticeSearch(
        factory, embedder, embedding_storage="vector", keyword_source="expression"
    )
    scoped = QueryConditions(notice_ids=(L6, L7), household_situations=("맞벌이",))
    general, income = search.search_batch(
        [
            EvidenceQuery("중복청약 되나요", scoped, k=2, per_notice=True),
            EvidenceQuery("맞벌이 소득 산정 증빙 서류", scoped, k=5),
        ]
    )

    assert embedder.calls == [["중복청약 되나요", "맞벌이 소득 산정 증빙 서류"]]  # 요청 한 번
    assert conn.opened == 1  # 연결 하나
    partitioned = [sql for sql in conn.executed if "PARTITION BY notice_id" in sql]
    assert len(partitioned) == 2  # 공고 둘을 벡터·키워드 질의 한 번씩으로
    # 문서 빈도 조회는 두 질의를 합쳐 한 번, 정정 이력도 한 번
    assert sum("tokens_function" in sql for sql in conn.executed) == 1
    assert sum("correction_notes" in sql for sql in conn.executed) == 1
    # 공고 안 검색은 인덱스를 쓰지 않으므로 HNSW 설정을 보내지 않는다
    assert not any("hnsw.ef_search" in sql for sql in conn.executed)

    # 공고마다 따로 RRF(k=5): L6은 두 갈래에 다 있는 both6이 맨 앞, 공고당 2개, L6 → L7 순서
    assert [(c.notice_id, c.item_no) for c in general] == [
        (L6, "both6"),
        (L6, "v6"),
        (L7, "v7"),
        (L7, "k7"),
    ]
    # 소득·증빙은 공고 전체에서 한 순위 (공고별 순위 질의를 쓰지 않는다)
    assert [c.item_no for c in income][0] == "both"
    assert all(len(c.quote) == 1001 for c in general + income)  # 공고 안 검색 인용 길이


def test_single_search_is_a_batch_of_one() -> None:
    conn = _BatchConn()
    embedder = _CountingEmbedder()
    search = HybridNoticeSearch(
        lambda: conn, embedder, embedding_storage="vector", keyword_source="expression"
    )
    # 공고 하나는 per_notice여도 예전 질의(LIMIT) 그대로
    [cits] = search.search_batch(
        [EvidenceQuery("발코니", QueryConditions(notice_ids=(L6,)), 3, True)]
    )
    assert not any("PARTITION BY" in sql for sql in conn.executed)
    assert [c.item_no for c in cits][0] == "both"
    assert embedder.calls == [["발코니"]]

    conn.executed.clear()
    search.search("발코니", QueryConditions(region="세종"), k=3)  # 전체 검색은 HNSW 설정 그대로
    assert any("hnsw.ef_search" in sql for sql in conn.executed)


def test_per_notice_queries_rank_inside_each_notice() -> None:
    two = MetadataFilters(notice_ids=(L6, L7))
    sql, params = build_vector_query([0.1, 0.2], k=20, filters=two, per_notice=True)
    assert "PARTITION BY notice_id ORDER BY distance, id" in sql
    assert "notice_rank <= %(limit)s" in sql and params["limit"] == 20
    assert "valid_to_version IS NULL" in sql

    plan = plan_scoped_keyword_query("발코니 확장비", {"발코니": 5, "확장비": 2}, n_docs=100)
    sql, _ = build_keyword_query("발코니 확장비", k=20, filters=two, plan=plan, per_notice=True)
    assert "PARTITION BY notice_id ORDER BY score DESC, id" in sql and "WHERE score > 0" in sql

    with pytest.raises(ValueError, match="per_notice"):
        build_vector_query([0.1], k=5, filters=MetadataFilters(region="세종"), per_notice=True)
    legacy = KeywordPlan("all", ("발코니",), match_tokens=("발코니",), rank_tokens=("발코니",))
    with pytest.raises(ValueError, match="scoped"):
        build_keyword_query("발코니", k=5, filters=two, plan=legacy, per_notice=True)
