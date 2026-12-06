import re

import pytest

from housing_rag.domain import META_REGION, META_SUPPLY_TYPES, QueryConditions
from housing_rag.store import schema
from housing_rag.store.retrieval import (
    SECTION_FILTER_SQL,
    MetadataFilters,
    build_income_table_query,
    build_keyword_query,
    build_schedule_query,
    build_vector_query,
    ef_search_statement,
    effective_ef_search,
    iterative_scan_statement,
    vector_candidate_limit,
)
from housing_rag.supply_types import WHITESPACE_RUN_PATTERN

# '신혼부부 특별공급'으로 매핑되는 모든 정규화 별칭 (별칭표 DEFAULT_ALIASES, 정렬)
NEWLYWED_ALIASES = [
    "신혼부부",
    "신혼부부 특공",
    "신혼부부 특별공급",
    "신혼부부특별공급",
    "신혼특공",
]

FILTERS = MetadataFilters(region="세종", supply_types=("신혼부부 특별공급",))


def _split_post(sql: str) -> tuple[str, str]:
    """post 질의를 (안쪽 후보 서브쿼리, 바깥 질의)로 나눈다."""
    match = re.search(r"FROM \((.*?)\) cand", sql, re.S)
    assert match, sql
    inner = match.group(1)
    outer = sql.replace(match.group(0), "FROM <cand>")
    return inner, outer


# --- 벡터 질의 -------------------------------------------------------------


def test_vector_pre_puts_all_filters_in_ann_query():
    sql, params = build_vector_query([1.0, 0.0], k=5, filters=FILTERS, filter_mode="pre")

    assert "cand" not in sql and "candidate_limit" not in params
    where_part, order_part = sql.split("ORDER BY")
    assert "WHERE" in where_part
    for clause in (
        "b.publish_seq <= sp.publish_seq",
        "c.valid_to_version IS NULL",
        f"c.metadata->>'{META_REGION}' LIKE %(region_prefix)s",
        "&& %(supply_types)s::text[]",
    ):
        assert clause in where_part
    assert "c.embedding <=> %(qvec)s::vector" in order_part
    assert params == {
        "region_prefix": "세종%",
        "supply_types": NEWLYWED_ALIASES,
        "whitespace_run": WHITESPACE_RUN_PATTERN,
        "qvec": "[1.0,0.0]",
        "limit": 5,
    }


def test_vector_post_overfetches_then_filters_outside():
    sql, params = build_vector_query(
        [0.5, 0.5], k=5, filters=FILTERS, filter_mode="post", overfetch=4
    )
    inner, outer = _split_post(sql)

    # 안쪽: 필터 없는 순수 ANN, k * overfetch = 20개
    assert "WHERE" not in inner
    assert "metadata" not in inner and "valid_to_version" not in inner
    assert "LIMIT %(candidate_limit)s" in inner
    assert params["candidate_limit"] == 20
    # 바깥: 게시 범위·유효 버전·메타데이터 필터 후 k개
    for clause in (
        "b.publish_seq <= sp.publish_seq",
        "c.valid_to_version IS NULL",
        "LIKE %(region_prefix)s",
        "&& %(supply_types)s::text[]",
    ):
        assert clause in outer
    assert outer.rstrip().endswith("LIMIT %(limit)s")
    assert params["limit"] == 5


def test_vector_without_filters_keeps_scope_filters_only():
    sql, params = build_vector_query([1.0], k=3)
    assert "region_prefix" not in params and "supply_types" not in params
    # 메타데이터 조건은 정정 안내 박스 구역 필터(항상 적용)뿐이다
    assert sql.count("metadata->>") == 1 and SECTION_FILTER_SQL in sql
    assert "c.valid_to_version IS NULL" in sql
    assert "b.publish_seq <= sp.publish_seq" in sql


def test_supply_type_filter_keeps_common_clauses_and_splits_list():
    sql, params = build_vector_query([1.0], k=3, filters=FILTERS)
    # 키가 없거나 이름이 없는 청크(공통 조항)는 포함, 아니면 "|" 목록과 요청 별칭이 겹칠 때 포함
    # (자세한 SQL 검증은 test_supply_type_filter.py)
    assert f"string_to_array(c.metadata->>'{META_SUPPLY_TYPES}', '|')" in sql
    assert "cardinality(names) = 0 OR names && %(supply_types)s::text[]" in sql
    assert params["whitespace_run"] == WHITESPACE_RUN_PATTERN


def test_metadata_filters_use_domain_keys():
    assert (META_REGION, META_SUPPLY_TYPES) == ("region", "supply_types")
    sql, _ = build_vector_query([1.0], k=3, filters=FILTERS)
    assert "'supply_type'" not in sql  # 예전 단수 키를 쓰지 않는다


def test_current_only_false_drops_version_filter_but_not_publish_scope():
    sql, _ = build_vector_query([1.0], k=3, current_only=False)
    where_part = sql.split("WHERE", 1)[1]
    assert "valid_to_version IS NULL" not in where_part
    assert "b.publish_seq <= sp.publish_seq" in where_part


def test_region_like_pattern_is_escaped():
    _, params = build_vector_query([1.0], k=1, filters=MetadataFilters(region="a_b%"))
    assert params["region_prefix"] == "a\\_b\\%%"


def test_filters_from_conditions():
    conditions = QueryConditions(region="세종", supply_types=("일반공급", "생애최초"))
    assert MetadataFilters.from_conditions(conditions) == MetadataFilters(
        region="세종", supply_types=("일반공급", "생애최초")
    )


@pytest.mark.parametrize(
    "kwargs", [{"k": 0}, {"k": 1, "filter_mode": "middle"}, {"k": 1, "overfetch": 0}]
)
def test_vector_query_rejects_bad_arguments(kwargs):
    with pytest.raises(ValueError):
        build_vector_query([1.0], **kwargs)


def test_vector_literal_rejects_nan():
    with pytest.raises(ValueError):
        build_vector_query([float("nan")], k=1)


# --- 키워드 질의 -----------------------------------------------------------


def test_keyword_pre_query():
    sql, params = build_keyword_query("특별공급", k=4, filters=FILTERS, filter_mode="pre")
    assert params["tsquery"] == "특별공급 | 특별 | 별공 | 공급"
    assert params["limit"] == 4
    where_part = sql.split("ORDER BY")[0]
    expr = schema.keyword_tsvector_sql("c")
    assert expr == "chunk_search_tokens_v1(c.heading, c.text)"
    assert f"{expr} @@ to_tsquery('simple', %(tsquery)s)" in where_part
    assert "LIKE %(region_prefix)s" in where_part
    assert f"ts_rank_cd({expr}" in sql
    assert "search_tokens @@" not in sql.replace("chunk_search_tokens_v1", "")


def test_keyword_legacy_column_source_matches_old_sql():
    """마이그레이션 전 DB용 'column' 출처는 예전 SQL과 같은 열 참조를 쓴다."""
    sql, _ = build_keyword_query("특별공급", k=4, keyword_source="column")
    assert "c.search_tokens @@ to_tsquery('simple', %(tsquery)s)" in sql
    assert "ts_rank_cd(c.search_tokens," in sql
    assert "chunk_search_tokens_v1" not in sql
    sql, _ = build_keyword_query("공급", k=2, filter_mode="post", keyword_source="column")
    inner, _ = _split_post(sql)
    assert "WHERE search_tokens @@" in inner
    with pytest.raises(ValueError):
        build_keyword_query("공급", k=2, keyword_source="stored")  # type: ignore[arg-type]


def test_keyword_post_query_filters_outside():
    sql, params = build_keyword_query("공급", k=2, filters=FILTERS, filter_mode="post", overfetch=3)
    inner, outer = _split_post(sql)
    # 안쪽 질의는 별칭 없는 열 이름으로 같은 식을 쓴다 (인덱스 식과 같은 모양)
    assert f"WHERE {schema.keyword_tsvector_sql(None)} @@" in inner
    assert "ts_rank_cd(chunk_search_tokens_v1(heading, text)," in inner
    assert "metadata" not in inner and "valid_to_version" not in inner
    assert params["candidate_limit"] == 6
    assert "LIKE %(region_prefix)s" in outer and "c.valid_to_version IS NULL" in outer


def test_keyword_query_without_tokens_rejected():
    with pytest.raises(ValueError):
        build_keyword_query("?!", k=3)


# --- ef_search / 스키마 ----------------------------------------------------


def test_ef_search_statement():
    assert ef_search_statement(64) == "SET LOCAL hnsw.ef_search = 64"
    for bad in (0, 1001, "40; DROP TABLE chunks", True):
        with pytest.raises(ValueError):
            ef_search_statement(bad)  # type: ignore[arg-type]


def test_candidate_limit_and_effective_ef_search():
    assert vector_candidate_limit(30, "post", 4) == 120
    assert vector_candidate_limit(30, "pre", 4) == 30
    # ef_search(100)보다 많은 후보를 원하면 ef_search를 후보 수까지 올린다
    assert effective_ef_search(100, 120) == 120
    assert effective_ef_search(100, 20) == 100
    with pytest.raises(ValueError):
        effective_ef_search(100, 1001)


def test_iterative_scan_statement_whitelist():
    expected = "SET LOCAL hnsw.iterative_scan = relaxed_order"
    assert iterative_scan_statement("relaxed_order") == expected
    with pytest.raises(ValueError):
        iterative_scan_statement("off; DROP TABLE chunks")  # type: ignore[arg-type]


def test_result_columns_carry_citation_fields():
    for builder in (
        lambda: build_vector_query([1.0], k=3),
        lambda: build_keyword_query("공급", k=3),
        lambda: build_vector_query([1.0], k=3, filter_mode="post"),
    ):
        sql, _ = builder()
        assert "c.end_page" in sql
        assert "d.kind AS document_kind" in sql
        assert "JOIN documents d ON d.document_id = c.document_id" in sql


def test_closed_chunk_is_cited_at_its_last_valid_version():
    sql, _ = build_vector_query([1.0, 0.0], k=5, current_only=False)
    # 닫힌 청크(valid_to_version=2)는 v1로, 현재 청크는 공고 게시 버전으로 인용
    assert "WHEN c.valid_to_version IS NOT NULL THEN c.valid_to_version - 1" in sql
    assert "COALESCE(n.published_version, c.valid_from_version)" in sql
    assert "c.valid_to_version," in sql


def test_migration_uses_dimension_and_hnsw_params():
    statements = "\n".join(schema.migration_statements(8, hnsw_m=12, hnsw_ef_construction=40))
    assert re.search(r"embedding\s+vector\(8\) NOT NULL", statements)
    assert "USING hnsw (embedding vector_cosine_ops)" in statements
    assert "WITH (m = 12, ef_construction = 40)" in statements
    assert "UNIQUE (chunk_key, valid_from_version)" in statements
    assert "USING gin (chunk_search_tokens_v1(heading, text))" in statements
    # tsvector는 저장하지 않는다: 새 표에 열이 없고, 옛 표의 열은 지운다
    assert "search_tokens      tsvector" not in statements
    assert "ALTER TABLE chunks DROP COLUMN IF EXISTS search_tokens" in statements
    assert "CHECK (status IN ('validating', 'published', 'failed'))" in statements


@pytest.mark.parametrize("filter_mode", ["pre", "post"])
def test_vector_query_casts_to_storage_type(filter_mode):
    sql, _ = build_vector_query([1.0], k=3, filter_mode=filter_mode, storage="halfvec")
    assert sql.count("%(qvec)s::halfvec") == 2 and "::vector" not in sql
    sql, _ = build_vector_query([1.0], k=3, filter_mode=filter_mode)
    assert sql.count("%(qvec)s::vector") == 2  # 기본값은 vector


def test_vector_query_rejects_unknown_storage():
    with pytest.raises(ValueError):
        build_vector_query([1.0], k=3, storage="vector; DROP TABLE chunks")  # type: ignore[arg-type]


def test_halfvec_migration_uses_matching_column_and_opclass():
    statements = " ".join(schema.migration_statements(512, storage="halfvec"))
    assert re.search(r"embedding\s+halfvec\(512\) NOT NULL", statements)
    assert "USING hnsw (embedding halfvec_cosine_ops)" in statements
    assert "vector_cosine_ops" not in statements


def test_migration_can_skip_vector_index():
    statements = " ".join(schema.migration_statements(8, include_vector_index=False))
    assert "USING hnsw" not in statements
    assert "USING gin (chunk_search_tokens_v1(heading, text))" in statements  # 다른 인덱스는 그대로


def test_hnsw_dimension_limit_depends_on_storage():
    # vector HNSW는 2000차원, halfvec은 4000차원까지
    with pytest.raises(ValueError, match="halfvec"):
        schema.migration_statements(3072)
    assert schema.migration_statements(3072, storage="halfvec")
    assert schema.migration_statements(3072, include_vector_index=False)  # 열만은 가능


@pytest.mark.parametrize("storage", ["float8", "", "VECTOR", "halfvec(2)"])
def test_schema_rejects_unknown_storage(storage):
    with pytest.raises(ValueError):
        schema.migration_statements(8, storage=storage)
    with pytest.raises(ValueError):
        schema.hnsw_index_statement(storage=storage)


def test_migration_adds_new_columns_in_place():
    statements = schema.migration_statements(8)
    joined = "\n".join(statements)
    # 옛 DB에도 적용되도록 ALTER ... IF NOT EXISTS로만 정의한다
    for ddl in (
        "ALTER TABLE chunks ADD COLUMN IF NOT EXISTS end_page integer",
        "ALTER TABLE chunks ADD COLUMN IF NOT EXISTS closed_by_document_id text",
        "ALTER TABLE chunk_closures ADD COLUMN IF NOT EXISTS closed_by_document_id text",
        "ALTER TABLE ingest_batches ADD COLUMN IF NOT EXISTS data_as_of date",
        "ALTER TABLE competition_records DROP COLUMN IF EXISTS id",
    ):
        assert ddl in joined
    create_chunks = next(s for s in statements if "CREATE TABLE IF NOT EXISTS chunks" in s)
    assert "end_page" not in create_chunks and "closed_by_document_id" not in create_chunks
    # ALTER는 대상 테이블을 만든 뒤에 온다
    last_create = max(i for i, s in enumerate(statements) if "CREATE TABLE" in s)
    first_alter = min(i for i, s in enumerate(statements) if "ADD COLUMN IF NOT EXISTS" in s)
    assert first_alter > last_create


@pytest.mark.parametrize("dim", [0, -3, 1.5, "8", True])
def test_migration_rejects_bad_dimension(dim):
    with pytest.raises(ValueError):
        schema.migration_statements(dim)  # type: ignore[arg-type]


def test_hnsw_requires_ef_construction_at_least_twice_m():
    with pytest.raises(ValueError):
        schema.hnsw_index_statement(m=16, ef_construction=31)
    assert "ef_construction = 32" in schema.hnsw_index_statement(m=16, ef_construction=32)


# --- 지역 지표 -------------------------------------------------------------


def test_region_indicators_follow_domain_region_stats():
    from datetime import date

    from housing_rag.store.repository import REGION_INDICATORS, RegionIndicator

    assert REGION_INDICATORS == (
        "population",
        "households",
        "net_migration",
        "commute_accessibility",
    )
    RegionIndicator("세종", "population", 1.0, date(2025, 12, 31))
    with pytest.raises(ValueError, match="모르는 지역 지표"):
        RegionIndicator("세종", "gdp", 1.0, date(2025, 12, 31))
    with pytest.raises(ValueError):
        RegionIndicator("세종", "population", float("nan"), date(2025, 12, 31))


# --- 키워드 tsvector 함수 (식 인덱스) ----------------------------------------


def test_search_tokens_function_is_created_before_its_index():
    statements = schema.migration_statements(8)
    function_at = next(i for i, s in enumerate(statements) if "CREATE OR REPLACE FUNCTION" in s)
    index_at = statements.index(schema.keyword_index_statement())
    chunks_at = next(
        i for i, s in enumerate(statements) if "CREATE TABLE IF NOT EXISTS chunks" in s
    )
    drop_at = next(
        i for i, s in enumerate(statements) if "DROP COLUMN IF EXISTS search_tokens" in s
    )
    assert chunks_at < function_at < index_at < drop_at


def test_search_tokens_function_is_immutable_and_catalog_only():
    """인덱스 식 함수: IMMUTABLE, 비용 표시, pg_catalog 객체만 (유지보수 search_path 제한)."""
    ddl = schema.search_tokens_function_statement()
    assert ddl.startswith(
        "CREATE OR REPLACE FUNCTION chunk_search_tokens_v1(heading text, body text)"
    )
    assert "IMMUTABLE STRICT PARALLEL SAFE" in ddl
    assert f"COST {schema.SEARCH_TOKENS_FUNCTION_COST}" in ddl
    body = schema.search_tokens_function_body()
    assert body in ddl and body == body.strip()
    # 호출하는 함수는 모두 pg_catalog로 한정한다
    called = set(re.findall(r"([a-z_][a-z_0-9.]*)\(", body))
    assert called <= {
        "pg_catalog.normalize",
        "pg_catalog.strpos",
        "pg_catalog.chr",
        "pg_catalog.replace",
        "pg_catalog.lower",
        "pg_catalog.regexp_replace",
        "pg_catalog.string_to_array",
        "pg_catalog.length",
        "pg_catalog.substr",
        "pg_catalog.to_tsvector",
        "pg_catalog.array_to_string",
    }, called
    assert "'pg_catalog.simple'::pg_catalog.regconfig" in body


def test_keyword_tsvector_sql_rejects_bad_alias():
    assert schema.keyword_tsvector_sql(None) == "chunk_search_tokens_v1(heading, text)"
    with pytest.raises(ValueError):
        schema.keyword_tsvector_sql("c; DROP TABLE chunks")


def test_income_table_query_reads_table_chunks_per_notice_without_ranking():
    sql, params = build_income_table_query(["N1", "N2", "N1"], 40, current_only=True)
    assert params["notice_ids"] == ["N1", "N2"] and params["limit"] == 40
    assert params["min_amounts"] == 3
    assert re.search(params["amount"], "소득금액 3인 이하: ~9,040,516원")
    assert re.search(params["household"], "3인 이하")
    assert "c.kind = 'table'" in sql and "PARTITION BY c.notice_id" in sql
    assert "c.valid_to_version IS NULL" in sql and SECTION_FILTER_SQL in sql
    assert "embedding" not in sql  # 임베딩 없는 조건 읽기
    sql_all, _ = build_income_table_query(["N1"], 1, current_only=False)
    assert "valid_to_version IS NULL" not in sql_all
    with pytest.raises(ValueError):
        build_income_table_query(["N1"], 0, current_only=True)


def test_schedule_query_reads_the_earliest_schedule_table_per_notice():
    sql, params = build_schedule_query(["N1", "N2", "N1"], 1, current_only=True)
    assert params["notice_ids"] == ["N1", "N2"] and params["limit"] == 1
    assert re.search(params["announce"], "당첨자발표일: 2026.12.17.(목)")
    assert re.search(params["announce"], "당첨자 발표 | 2026.12.17") is None  # 다른 칸의 날짜
    assert "c.kind = 'table'" in sql and "PARTITION BY c.notice_id ORDER BY c.page, c.id" in sql
    assert "c.valid_to_version IS NULL" in sql and SECTION_FILTER_SQL in sql
    assert "embedding" not in sql
    sql_all, _ = build_schedule_query(["N1"], 1, current_only=False)
    assert "valid_to_version IS NULL" not in sql_all
    with pytest.raises(ValueError):
        build_schedule_query(["N1"], 0, current_only=True)
