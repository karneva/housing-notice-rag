"""고르는 키워드 질의 단위 테스트 (store.retrieval '키워드 질의', DB 없음)."""

from contextlib import contextmanager

import pytest
from psycopg import errors as pg_errors

from housing_rag.domain import QueryConditions
from housing_rag.eval.retrievers import with_notice_filter
from housing_rag.store import retrieval as r
from housing_rag.store.schema import SEARCH_TOKENS_FUNCTION, keyword_tsvector_sql
from housing_rag.store.tokenize import query_tokens, tsquery_at_least

QUESTION = "신혼부부 특별공급 소득 기준"
# 질문 토큰: 신혼부부 신혼 혼부 부부 특별공급 특별 별공 공급 소득 기준
DF = {"신혼": 40, "혼부": 35, "부부": 300, "특별": 2500, "공급": 6000, "소득": 900, "기준": 3000}
N_DOCS = 6000


# ---------------------------------------------------------------------------
# tsquery
# ---------------------------------------------------------------------------


def test_tsquery_at_least_one_is_or_and_two_is_pairs():
    assert tsquery_at_least(["가나", "다라", "12"], 1) == "가나 | 다라 | 12"
    pairs = "(가나 & 다라) | (가나 & 12) | (다라 & 12)"
    assert tsquery_at_least(["가나", "다라", "12"], 2) == pairs
    assert tsquery_at_least(["가나", "가나"], 1) == "가나"


@pytest.mark.parametrize(
    "tokens,m",
    [([], 1), (["가나"], 2), (["가나"], 0), (["a|b"], 1), (["가나 다라"], 1), (["x:*"], 1)],
)
def test_tsquery_at_least_rejects_bad_input(tokens, m):
    with pytest.raises(ValueError):
        tsquery_at_least(tokens, m)


def test_tsquery_at_least_caps_combinations():
    tokens = ["a" * (i + 1) for i in range(20)]
    with pytest.raises(ValueError, match="상한"):
        tsquery_at_least(tokens, 3)  # C(20, 3) = 1140 > 256


# ---------------------------------------------------------------------------
# 계획
# ---------------------------------------------------------------------------


def test_plan_drops_absent_and_common_tokens_and_keeps_k_rarest():
    opts = r.KeywordOptions(max_df_ratio=0.1, max_tokens=3, common_df_floor=0)
    plan = r.plan_keyword_query(QUESTION, DF, N_DOCS, opts)
    assert plan.strategy == "selective" and not plan.skipped
    # 색인에 없는 토큰(신혼부부·특별공급·별공) 3개, 흔한 토큰(600 초과: 특별·공급·소득·기준) 4개
    assert plan.dropped_absent == 3 and plan.dropped_common == 4
    assert plan.match_tokens == ("혼부", "신혼", "부부")  # df 작은 순
    assert plan.dropped_over_limit == 0
    assert plan.rank_tokens == tuple(query_tokens(QUESTION))  # rank_with='all'
    assert plan.weights[0] > plan.weights[1] > plan.weights[2]  # idf
    assert plan.candidate_cap == opts.candidate_cap and plan.min_match == 2  # 기본값


def test_plan_limits_tokens_and_ties_keep_question_order():
    df = {t: 5 for t in query_tokens(QUESTION)}
    plan = r.plan_keyword_query(QUESTION, df, N_DOCS, r.KeywordOptions(max_tokens=2))
    assert plan.match_tokens == ("신혼부부", "신혼")
    assert plan.dropped_over_limit == len(df) - 2


def test_plan_floor_keeps_tokens_in_small_index():
    # 청크 60개: 비율로는 모두 흔하지만 df <= common_df_floor면 흔하지 않다고 본다
    df = {"신혼": 20, "소득": 30, "기준": 50}
    plan = r.plan_keyword_query(QUESTION, df, 60, r.KeywordOptions(max_df_ratio=0.05))
    assert set(plan.match_tokens) == {"신혼", "소득", "기준"}
    skipped = r.plan_keyword_query(
        QUESTION, df, 60, r.KeywordOptions(max_df_ratio=0.05, common_df_floor=0)
    )
    assert skipped.skip_reason == r.SKIP_NO_RARE_TOKENS


def test_plan_rank_with_selected_and_min_match_capped_by_kept_tokens():
    opts = r.KeywordOptions(rank_with="selected", min_match=2, common_df_floor=0)
    plan = r.plan_keyword_query("신혼 공급", {"신혼": 3, "공급": 5000}, N_DOCS, opts)
    assert plan.match_tokens == ("신혼",) and plan.rank_tokens == ("신혼",)
    assert plan.min_match == 1  # 고른 토큰이 하나뿐


@pytest.mark.parametrize(
    "question,df,n_docs,options,reason",
    [
        ("???", DF, N_DOCS, None, r.SKIP_NO_TOKENS),
        (QUESTION, {}, N_DOCS, None, r.SKIP_NO_RARE_TOKENS),  # 모두 색인에 없음
        (QUESTION, DF, 0, None, r.SKIP_EMPTY_INDEX),
    ],
)
def test_plan_skip_reasons(question, df, n_docs, options, reason):
    plan = r.plan_keyword_query(question, df, n_docs, options)
    assert plan.skipped and plan.skip_reason == reason
    with pytest.raises(ValueError, match="건너뛴"):
        r.build_keyword_query(question, k=5, plan=plan)


def test_plan_without_df_or_with_all_strategy_is_old_query():
    no_df = r.plan_keyword_query(QUESTION, None, None)
    assert no_df.strategy == "all" and no_df.fallback_reason == "no_df"
    forced = r.plan_keyword_query(QUESTION, DF, N_DOCS, r.KeywordOptions(strategy="all"))
    assert forced.strategy == "all" and forced.fallback_reason == "strategy"
    sql, params = r.build_keyword_query(QUESTION, k=5, plan=forced)
    assert (sql, params) == r.build_keyword_query(QUESTION, k=5)  # 옛 질의 그대로


def test_plan_describe_has_counts_but_no_tokens():
    plan = r.plan_keyword_query(QUESTION, DF, N_DOCS)
    text = repr(plan.describe())
    assert "신혼" not in text and "소득" not in text
    assert plan.describe()["match_tokens"] == len(plan.match_tokens)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"strategy": "some"},
        {"max_df_ratio": 0},
        {"max_df_ratio": 1.5},
        {"max_tokens": 0},
        {"min_match": 3, "max_tokens": 2},
        {"candidate_cap": 0},
        {"rank_with": "best"},
        {"timeout_ms": -1},
        {"timeout_ms": 1.5},
        {"common_df_floor": -1},
        {"max_tokens": True},
        {"max_tokens": 24, "min_match": 2},  # 조합 276개 > tsquery 항 상한
    ],
)
def test_keyword_options_are_validated(kwargs):
    with pytest.raises(ValueError):
        r.KeywordOptions(**kwargs)


def test_token_df_rows_require_current_function():
    rows = [
        {"tokens_function": SEARCH_TOKENS_FUNCTION, "n_docs": 10, "token": "신혼", "df": 2},
        {"tokens_function": SEARCH_TOKENS_FUNCTION, "n_docs": 10, "token": "소득", "df": 4},
    ]
    assert r.token_df_from_rows(rows) == ({"신혼": 2, "소득": 4}, 10)
    # 질문 토큰이 하나도 색인에 없으면 LEFT JOIN이라 token이 NULL인 한 행
    empty = [(SEARCH_TOKENS_FUNCTION, 10, None, None)]
    assert r.token_df_from_rows(empty) == ({}, 10)
    assert r.token_df_from_rows([]) is None  # 통계 행 없음
    assert r.token_df_from_rows([("chunk_search_tokens_v0", 10, None, None)]) is None


# ---------------------------------------------------------------------------
# 질의 생성
# ---------------------------------------------------------------------------


def _selective(**options):
    return r.plan_keyword_query(QUESTION, DF, N_DOCS, r.KeywordOptions(**options))


def test_selective_pre_query_caps_candidates_before_ranking():
    plan = _selective(max_df_ratio=0.1, common_df_floor=0, min_match=1, candidate_cap=1000)
    sql, params = r.build_keyword_query(
        QUESTION, k=20, plan=plan, filters=r.MetadataFilters(region="세종")
    )
    expr = keyword_tsvector_sql("c")
    # 안쪽: 고른 토큰으로 GIN 거르기 + 게시 범위·메타 필터 + 근사 순위로 상한
    assert f"WHERE {expr} @@ to_tsquery('simple', %(tsquery)s)" in sql
    assert "LIMIT %(candidate_cap)s" in sql
    assert "strpos(lower(c.heading || ' ' || c.text), %(kw_tok_0)s)" in sql
    # 바깥: 상한 안의 후보만 모든 토큰으로 순위
    assert f"ts_rank_cd({expr}, to_tsquery('simple', %(rank_tsquery)s))" in sql
    assert sql.count("ts_rank_cd(") == 1
    assert params["tsquery"] == "혼부 | 신혼 | 부부"
    assert params["rank_tsquery"] == " | ".join(query_tokens(QUESTION))
    assert params["candidate_cap"] == 1000 and params["limit"] == 20
    assert params["region_prefix"] == "세종%"
    assert [params[f"kw_tok_{i}"] for i in range(3)] == ["혼부", "신혼", "부부"]
    assert all(isinstance(params[f"kw_w_{i}"], float) for i in range(3))
    # 평가 전용 공고 범위 필터는 안쪽 게시 범위 조건 뒤에 붙는다
    scoped, scoped_params = with_notice_filter(sql, params, ["N1"])
    assert "b.publish_seq <= sp.publish_seq AND c.notice_id = ANY" in scoped
    assert scoped.index("c.notice_id = ANY") < scoped.index("LIMIT %(candidate_cap)s")


def test_selective_min_match_two_uses_pairs():
    plan = _selective(max_df_ratio=0.1, common_df_floor=0, min_match=2)
    _, params = r.build_keyword_query(QUESTION, k=5, plan=plan)
    assert params["tsquery"] == "(혼부 & 신혼) | (혼부 & 부부) | (신혼 & 부부)"


def test_selective_post_query_caps_inside_and_filters_outside():
    plan = _selective()
    sql, params = r.build_keyword_query(QUESTION, k=5, plan=plan, filter_mode="post", overfetch=3)
    assert params["candidate_limit"] == 15
    inner = sql[: sql.index(") cand")]
    assert "LIMIT %(candidate_cap)s" in inner and "b.publish_seq" not in inner
    assert f"{keyword_tsvector_sql(None)} @@" in inner
    assert f"ts_rank_cd({keyword_tsvector_sql('r')}," in inner
    assert "b.publish_seq <= sp.publish_seq" in sql[sql.index(") cand") :]


def test_selective_query_on_legacy_column():
    plan = _selective()
    pre, _ = r.build_keyword_query(QUESTION, k=5, plan=plan, keyword_source="column")
    assert "c.search_tokens @@" in pre and "ts_rank_cd(c.search_tokens," in pre
    post, _ = r.build_keyword_query(
        QUESTION, k=5, plan=plan, keyword_source="column", filter_mode="post"
    )
    assert "SELECT id, heading, text, search_tokens" in post
    assert "ts_rank_cd(r.search_tokens," in post


# ---------------------------------------------------------------------------
# HybridNoticeSearch: 문서 빈도 조회, 건너뛰기, 시간 상한
# ---------------------------------------------------------------------------


def _row(row_id: int, score: float) -> dict:
    return {
        "id": row_id,
        "chunk_key": f"doc-1:{row_id}:0",
        "notice_id": "N1",
        "document_id": "doc-1",
        "page": 1,
        "end_page": None,
        "item_no": f"{row_id}.1",
        "kind": "text",
        "heading": "제목",
        "text": "본문",
        "content_hash": "h",
        "metadata": {},
        "valid_from_version": 1,
        "valid_to_version": None,
        "document_kind": "original",
        "notice_version": 1,
        "score": score,
    }


class Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.rows: list = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None, *, prepare=None):
        conn = self.conn
        conn.executed.append((sql, params))
        conn.prepare_flags.append(prepare)
        if "to_regclass" in sql:
            self.rows = [{"present": conn.df_present}]
        elif "search_token_stats s" in sql:
            self.rows = [
                {"tokens_function": SEARCH_TOKENS_FUNCTION, "n_docs": N_DOCS, "token": t, "df": d}
                for t, d in DF.items()
                if t in params["tokens"]
            ]
        elif "set_config('statement_timeout', next_ms" in sql:
            self.rows = [{"prev": "4s", "applied": "3000"}]
        elif "ts_rank_cd" in sql:
            if conn.keyword_error is not None:
                raise conn.keyword_error
            self.rows = conn.keyword_rows
        elif "<=>" in sql:
            self.rows = conn.vector_rows
        else:
            self.rows = []

    def fetchall(self):
        return list(self.rows)


class Conn:
    def __init__(self, *, df_present=True, keyword_error=None):
        self.df_present = df_present
        self.keyword_error = keyword_error
        self.vector_rows = [_row(1, 0.9)]
        self.keyword_rows = [_row(2, 3.0)]
        self.executed: list = []
        self.prepare_flags: list = []
        self.depth = 0
        self.savepoints = 0
        self.rolled_back = 0

    @contextmanager
    def transaction(self):
        self.depth += 1
        if self.depth > 1:
            self.savepoints += 1
        try:
            yield
        except Exception:
            if self.depth > 1:
                self.rolled_back += 1
            raise
        finally:
            self.depth -= 1

    def cursor(self, row_factory=None):
        return Cursor(self)


class Embedder:
    dimension = 2

    def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


def _search(conn, **kwargs):
    @contextmanager
    def factory():
        yield conn

    reports: list = []
    kwargs.setdefault("embedding_storage", "vector")
    kwargs.setdefault("keyword_source", "expression")
    search = r.HybridNoticeSearch(factory, Embedder(), on_keyword=reports.append, **kwargs)
    return search, reports


def _sql_index(conn, needle: str) -> int:
    return next(i for i, (sql, _) in enumerate(conn.executed) if needle in sql)


def test_hybrid_looks_up_df_then_runs_capped_keyword_query_under_timeout():
    conn = Conn()
    search, reports = _search(conn, keyword_options=r.KeywordOptions(common_df_floor=0))
    scored = search.search_scored(QUESTION, QueryConditions(), k=5)
    assert [s.chunk.item_no for s in scored] == ["1.1", "2.1"]
    lookup = _sql_index(conn, "search_token_stats s")
    assert conn.executed[lookup][1] == {"tokens": query_tokens(QUESTION)}
    keyword = _sql_index(conn, "ts_rank_cd")
    assert "LIMIT %(candidate_cap)s" in conn.executed[keyword][0]
    # 상한 설정 -> 키워드 -> 되돌리기 (savepoint 하나 안에서)
    assert "next_ms" in conn.executed[keyword - 1][0]
    assert conn.executed[keyword - 1][1] == {"ms": 3000}
    assert conn.executed[keyword + 1][1] == {"prev": "4s"}
    assert conn.savepoints == 1 and conn.rolled_back == 0
    (report,) = reports
    assert report.outcome == "searched" and report.rows == 1
    assert report.plan.strategy == "selective"

    # 문서 빈도 표가 있다는 사실은 기억한다
    conn.executed.clear()
    search.search_scored(QUESTION, QueryConditions(), k=5)
    assert not any("to_regclass" in sql for sql, _ in conn.executed)


def test_missing_df_table_uses_old_query_and_checks_again_next_time():
    conn = Conn(df_present=False)
    search, reports = _search(conn)
    search.search_scored(QUESTION, QueryConditions(), k=5)
    keyword_sql = conn.executed[_sql_index(conn, "ts_rank_cd")][0]
    assert "candidate_cap" not in keyword_sql  # 옛 질의
    assert reports[-1].plan.fallback_reason == "no_df"
    conn.executed.clear()
    search.search_scored(QUESTION, QueryConditions(), k=5)
    assert any("to_regclass" in sql for sql, _ in conn.executed)


def test_no_rare_tokens_skips_keyword_arm_and_answers_from_vector():
    conn = Conn()
    opts = r.KeywordOptions(max_df_ratio=0.001, common_df_floor=0)
    search, reports = _search(conn, keyword_options=opts)
    scored = search.search_scored("특별공급 기준", QueryConditions(), k=5)
    assert [s.chunk.item_no for s in scored] == ["1.1"]
    assert not any("ts_rank_cd" in sql for sql, _ in conn.executed)
    assert reports[-1].outcome == "skipped"
    assert reports[-1].plan.skip_reason == r.SKIP_NO_RARE_TOKENS

    keyword_only, reports = _search(conn, mode="keyword", keyword_options=opts)
    assert keyword_only.search_scored("특별공급 기준", QueryConditions(), k=5) == []
    assert reports[-1].outcome == "skipped"


def test_question_without_tokens_is_reported_as_skipped():
    conn = Conn()
    search, reports = _search(conn, mode="keyword")
    assert search.search_scored("???", QueryConditions(), k=5) == []
    assert reports[-1].plan.skip_reason == r.SKIP_NO_TOKENS
    assert conn.executed == []  # DB에 가지도 않는다


def test_keyword_timeout_rolls_back_savepoint_and_keeps_vector_results():
    conn = Conn(keyword_error=pg_errors.QueryCanceled("canceling statement"))
    search, reports = _search(conn)
    scored = search.search_scored(QUESTION, QueryConditions(), k=5)
    assert [s.chunk.item_no for s in scored] == ["1.1"]
    assert scored[0].source == "rrf"
    assert conn.rolled_back == 1
    assert reports[-1].outcome == "timeout"

    keyword_only, _ = _search(conn, mode="keyword")
    assert keyword_only.search_scored(QUESTION, QueryConditions(), k=5) == []


@pytest.mark.parametrize("timeout_ms", [3000, 0])
def test_keyword_query_is_never_server_prepared(timeout_ms):
    """토큰 수가 같은 질문은 SQL 문이 같다: prepare되면 tsquery 값을 모르는 일반 계획이 붙을 수
    있어(1년치에서 9 s) 키워드 질의만은 이름 없는 문으로 보낸다."""
    conn = Conn()
    search, _ = _search(conn, keyword_options=r.KeywordOptions(timeout_ms=timeout_ms))
    for _ in range(7):  # psycopg 기본 prepare_threshold(5)를 넘겨도
        search.search_scored(QUESTION, QueryConditions(), k=5)
    keyword_flags = [
        flag
        for (sql, _), flag in zip(conn.executed, conn.prepare_flags, strict=True)
        if "ts_rank_cd" in sql
    ]
    assert len(keyword_flags) == 7 and set(keyword_flags) == {False}


def test_other_keyword_errors_are_not_swallowed():
    conn = Conn(keyword_error=pg_errors.UndefinedTable("boom"))
    search, _ = _search(conn)
    with pytest.raises(pg_errors.UndefinedTable):
        search.search_scored(QUESTION, QueryConditions(), k=5)


def test_zero_timeout_runs_without_savepoint():
    conn = Conn()
    search, _ = _search(conn, keyword_options=r.KeywordOptions(timeout_ms=0))
    search.search_scored(QUESTION, QueryConditions(), k=5)
    assert conn.savepoints == 0
    assert not any("statement_timeout" in sql for sql, _ in conn.executed)


def test_default_report_logs_counts_only(caplog):
    conn = Conn()
    search = r.HybridNoticeSearch(
        lambda: _ctx(conn),
        Embedder(),
        embedding_storage="vector",
        keyword_source="expression",
        keyword_options=r.KeywordOptions(max_df_ratio=0.001, common_df_floor=0),
    )
    with caplog.at_level("INFO", logger="housing_rag.store.retrieval"):
        search.search_scored("특별공급 기준", QueryConditions(), k=5)
    assert "keyword arm skipped" in caplog.text
    assert "특별" not in caplog.text and "기준" not in caplog.text


@contextmanager
def _ctx(conn):
    yield conn
