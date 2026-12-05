"""공고 근거 검색의 공급 유형 필터: 별칭 확장과 SQL 생성 (DB 없이).

기대 별칭 목록은 별칭표(DEFAULT_ALIASES)·상위 구분표(DEFAULT_UMBRELLA_GROUPS)를 보고 손으로 적은
정렬 순서다. 코드 포인트: '1' U+0031 < '다' U+B2E4 < '신' U+C2E0 < '일' U+C77C,
' ' U+0020 < '1' U+0031 < 한글.
"""

import re
from contextlib import contextmanager

import pytest

from housing_rag.analytics.competition_sql import NOTICE_SUMMARY_QUERY
from housing_rag.domain import QueryConditions, ToolNeedsInfo
from housing_rag.store.retrieval import (
    CHUNK_SUPPLY_TYPE_NAMES_SQL,
    SUPPLY_TYPE_FILTER_SQL,
    HybridNoticeSearch,
    MetadataFilters,
    build_keyword_query,
    build_vector_query,
    supply_type_filter_params,
)
from housing_rag.supply_types import WHITESPACE_RUN_PATTERN, SupplyTypeMapper

NEWLYWED_ALIASES = [
    "신혼부부",
    "신혼부부 특공",
    "신혼부부 특별공급",
    "신혼부부특별공급",
    "신혼특공",
]
MULTI_CHILD_ALIASES = [
    "다자녀",
    "다자녀가구",
    "다자녀가구 특별공급",
    "다자녀가구특별공급",
    "다자녀특별공급",
]


def _split_post(sql: str) -> tuple[str, str]:
    match = re.search(r"FROM \((.*?)\) cand", sql, re.S)
    assert match, sql
    return match.group(1), sql.replace(match.group(0), "FROM <cand>")


# --- 파라미터: 요청 이름 -> 표준명 -> 모든 별칭 ---------------------------------


def test_params_expand_short_name_to_all_aliases_of_its_canonical_type():
    assert supply_type_filter_params(["신혼부부 특공"]) == {
        "supply_types": NEWLYWED_ALIASES,
        "whitespace_run": WHITESPACE_RUN_PATTERN,
    }


def test_params_union_of_two_types_sorted():
    # '다'(U+B2E4) < '신'(U+C2E0)
    params = supply_type_filter_params(["다자녀", "신혼특공", "신혼부부"])
    assert params["supply_types"] == MULTI_CHILD_ALIASES + NEWLYWED_ALIASES


def test_params_expand_general_supply_umbrella_to_both_rounds_and_keep_the_label():
    # 조건 추출기는 '일반공급 1순위'가 든 질문도 '일반공급'으로 옮긴다: 되묻지 않고 펼친다.
    # 1·2순위의 모든 별칭 + '일반공급' 표시 청크 (예전 정확 일치 동작도 유지).
    # '일반 ' < '일반공급' (공백 < 한글); '일반공급' < '일반공급 1순위' (접두어) < '일반공급1순위'
    assert supply_type_filter_params(["일반공급"])["supply_types"] == [
        "1순위",
        "2순위",
        "일반 1순위",
        "일반 2순위",
        "일반공급",
        "일반공급 1순위",
        "일반공급 2순위",
        "일반공급1순위",
        "일반공급2순위",
    ]


def test_params_specific_round_is_only_its_aliases():
    assert supply_type_filter_params(["일반공급 1순위"])["supply_types"] == [
        "1순위",
        "일반 1순위",
        "일반공급 1순위",
        "일반공급1순위",
    ]


def test_params_special_supply_umbrella_expands_to_every_special_type():
    labels = supply_type_filter_params(["특별공급"])["supply_types"]
    assert set(NEWLYWED_ALIASES) <= set(labels)
    assert set(MULTI_CHILD_ALIASES) <= set(labels)
    assert "특별공급" in labels
    assert "일반공급" not in labels and "1순위" not in labels
    # 특별공급 표준명 8개 × 별칭 + 표준명: 신혼5 생애4 다자녀5 노부모4 기관3 이전기관4 신생아3 청년3
    assert len(labels) == 5 + 4 + 5 + 4 + 3 + 4 + 3 + 3 + 1


def test_params_with_custom_mapper():
    mapper = SupplyTypeMapper({"A형": ("에이",)}, non_target_labels=(), residual_types=())
    assert supply_type_filter_params(["에이"], mapper)["supply_types"] == ["A형", "에이"]


@pytest.mark.parametrize(
    "names", [["신혼희망"], ["신혼부부", "합계"], ["신혼"], ["일반공급", "신혼희망"]]
)
def test_unknown_name_is_needs_info_not_a_dropped_filter(names):
    with pytest.raises(ToolNeedsInfo) as info:
        supply_type_filter_params(names)
    assert "공고 원문 기준 유형으로 찾지 못했습니다" in info.value.user_message


# --- SQL 모양 ----------------------------------------------------------------


def test_chunk_side_normalization_is_the_same_expression_as_analytics():
    # 청크 쪽 이름 정규화식은 경쟁률 SQL의 원문 이름 정규화식과 글자까지 같다 (열 이름만 다름)
    expr = "btrim(regexp_replace(raw_name, %(whitespace_run)s, ' ', 'g'), ' ')"
    assert expr in CHUNK_SUPPLY_TYPE_NAMES_SQL
    assert expr.replace("raw_name", "r.supply_type") in NOTICE_SUMMARY_QUERY


def test_filter_sql_splits_on_pipe_drops_empty_names_and_keeps_untagged_chunks():
    assert "unnest(string_to_array(c.metadata->>'supply_types', '|'))" in SUPPLY_TYPE_FILTER_SQL
    assert "WHERE supply_name <> ''" in SUPPLY_TYPE_FILTER_SQL
    assert "cardinality(names) = 0 OR names && %(supply_types)s::text[]" in SUPPLY_TYPE_FILTER_SQL


def test_filter_sql_computes_the_names_array_once():
    # OFFSET 0이 서브쿼리 끌어올리기를 막는다: ARRAY(...)는 한 번만 나오고 names로 두 번 쓴다
    assert "AS names OFFSET 0) AS chunk_supply_types" in SUPPLY_TYPE_FILTER_SQL
    assert SUPPLY_TYPE_FILTER_SQL.count("ARRAY(") == 1
    assert SUPPLY_TYPE_FILTER_SQL.count("unnest(") == 1


def test_vector_pre_puts_supply_filter_in_ann_where():
    filters = MetadataFilters(supply_types=("신혼부부 특공",))
    sql, params = build_vector_query([1.0, 0.0], k=5, filters=filters, filter_mode="pre")
    where_part, order_part = sql.split("ORDER BY")
    assert SUPPLY_TYPE_FILTER_SQL in where_part
    # 순위는 관련도(벡터 거리)만: 공급 유형 일치로 끌어올리지 않는다
    assert order_part.strip().startswith("c.embedding <=> %(qvec)s::vector")
    assert params == {
        "supply_types": NEWLYWED_ALIASES,
        "whitespace_run": WHITESPACE_RUN_PATTERN,
        "qvec": "[1.0,0.0]",
        "limit": 5,
    }


def test_vector_post_filters_outside_the_candidate_subquery():
    filters = MetadataFilters(supply_types=("신혼특공",))
    sql, params = build_vector_query([1.0], k=3, filters=filters, filter_mode="post", overfetch=2)
    inner, outer = _split_post(sql)
    assert "metadata" not in inner
    assert SUPPLY_TYPE_FILTER_SQL in outer
    assert outer.rstrip().endswith("LIMIT %(limit)s")
    assert params["candidate_limit"] == 6 and params["limit"] == 3
    assert params["supply_types"] == NEWLYWED_ALIASES


@pytest.mark.parametrize("filter_mode", ["pre", "post"])
def test_keyword_query_uses_the_same_filter(filter_mode):
    filters = MetadataFilters(supply_types=("신혼부부특별공급",))
    sql, params = build_keyword_query("소득 기준", k=4, filters=filters, filter_mode=filter_mode)
    assert sql.count(SUPPLY_TYPE_FILTER_SQL) == 1
    if filter_mode == "post":
        assert SUPPLY_TYPE_FILTER_SQL in _split_post(sql)[1]
    assert params["supply_types"] == NEWLYWED_ALIASES
    assert params["whitespace_run"] == WHITESPACE_RUN_PATTERN


def test_no_supply_filter_without_supply_types():
    sql, params = build_vector_query([1.0], k=3, filters=MetadataFilters(region="세종"))
    assert "supply_types" not in params and "whitespace_run" not in params
    assert "string_to_array" not in sql


@pytest.mark.parametrize("builder", ["vector", "keyword"])
def test_builders_raise_needs_info_for_unknown_type(builder):
    filters = MetadataFilters(supply_types=("신혼희망타운",))
    with pytest.raises(ToolNeedsInfo):
        if builder == "vector":
            build_vector_query([1.0], k=3, filters=filters)
        else:
            build_keyword_query("소득", k=3, filters=filters)


def test_builders_use_given_mapper():
    mapper = SupplyTypeMapper({"A형": ("에이",)}, non_target_labels=(), residual_types=())
    filters = MetadataFilters(supply_types=("에이",))
    _, params = build_vector_query([1.0], k=1, filters=filters, supply_type_mapper=mapper)
    assert params["supply_types"] == ["A형", "에이"]
    with pytest.raises(ToolNeedsInfo):
        build_vector_query(
            [1.0],
            k=1,
            filters=MetadataFilters(supply_types=("신혼부부",)),
            supply_type_mapper=mapper,
        )


# --- HybridNoticeSearch ------------------------------------------------------


class _Embedder:
    dimension = 2

    def __init__(self):
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        return [[1.0, 0.0] for _ in texts]


class _Cursor:
    def __init__(self, executed):
        self._executed = executed

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None, *, prepare=None):
        self._executed.append((sql, params))

    def fetchall(self):
        return []


class _Conn:
    def __init__(self):
        self.executed: list = []

    @contextmanager
    def transaction(self):
        yield

    def cursor(self, row_factory=None):
        return _Cursor(self.executed)


def test_search_with_unknown_type_raises_before_embedding_or_db():
    opened = []

    @contextmanager
    def factory():
        opened.append(True)
        yield _Conn()

    embedder = _Embedder()
    search = HybridNoticeSearch(factory, embedder)
    with pytest.raises(ToolNeedsInfo) as info:
        search.search("소득 기준", QueryConditions(supply_types=("신혼희망",)), k=5)
    assert "신혼희망" in info.value.user_message
    assert embedder.calls == 0 and opened == []


def test_search_sends_expanded_aliases_to_both_queries():
    conn = _Conn()

    @contextmanager
    def factory():
        yield conn

    search = HybridNoticeSearch(factory, _Embedder())
    search.search("소득 기준", QueryConditions(supply_types=("신혼부부 특공",)), k=5)
    # 검색 질의만 (키워드 statement_timeout 상한 설정문은 빼고)
    queries = [(sql, p) for sql, p in conn.executed if p is not None and "FROM chunks" in sql]
    assert len(queries) == 2  # 벡터 + 키워드
    for sql, params in queries:
        assert SUPPLY_TYPE_FILTER_SQL in sql
        assert params["supply_types"] == NEWLYWED_ALIASES
