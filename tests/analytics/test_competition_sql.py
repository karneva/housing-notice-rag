"""SQL 경로: 단위 테스트는 쿼리 모양과 행 변환만, 실제 실행은 통합 테스트에서."""

import os
import re
from datetime import date

import pytest

from housing_rag.analytics.competition import (
    NoticeSummary,
    compare_competition,
    compare_notice_summaries,
    resolve_supply_types,
    summarize_notices,
)
from housing_rag.analytics.competition_sql import (
    NOTICE_SUMMARY_QUERY,
    SUMMARY_COLUMNS,
    PostgresNoticeSummarySource,
    build_query_params,
    competition_records_ddl,
    rows_to_summaries,
)
from housing_rag.analytics.supply_types import WHITESPACE_RUN_PATTERN, SupplyTypeMapper
from housing_rag.domain import CompetitionRecord, NoticeCounts, QueryConditions, RegionStats

AS_OF = date(2026, 1, 1)
COND = QueryConditions(region="세종", supply_types=("신혼부부 특별공급",))


def _params():
    mapper = SupplyTypeMapper()
    return build_query_params(
        resolve_supply_types(COND.supply_types, mapper), COND, as_of=AS_OF, mapper=mapper
    )


def test_query_placeholders_match_params():
    placeholders = set(re.findall(r"%\((\w+)\)s", NOTICE_SUMMARY_QUERY))
    assert placeholders == set(_params())
    # psycopg에서 리터럴 %는 %%로 써야 하므로 placeholder 외 %가 없어야 한다
    assert "%" not in re.sub(r"%\(\w+\)s", "", NOTICE_SUMMARY_QUERY)


def test_query_shape_sums_not_averages():
    q = " ".join(NOTICE_SUMMARY_QUERY.split()).lower()
    assert "group by notice_id" in q
    assert "sum(supply_count) filter (where is_target)" in q
    assert "sum(applicant_count) filter (where is_target)" in q
    assert "avg(" not in q  # 개별 경쟁률 평균 금지
    assert "/" not in q  # 나눗셈은 파이썬에서 한 번만
    # 기준일 당일 제외(미래 정보 누설 방지). 행이 아니라 공고 단위 공고일(n.)로 거른다.
    assert "n.notice_date < %(as_of)s" in q
    assert "min(notice_date) as notice_date" in q
    # 공백 정규화는 btrim 기본값이나 \s가 아니라 파이썬과 같은 문자 집합 파라미터로
    assert "btrim(regexp_replace(r.supply_type, %(whitespace_run)s, ' ', 'g'), ' ')" in q
    assert r"\s" not in q
    assert "aggregation_unit <> %(aggregation_unit)s" in q
    assert "applicant_count is null" in q
    assert "coalesce(supply_count, 0) = 0" in q


def test_query_selects_summary_columns_in_order():
    select = NOTICE_SUMMARY_QUERY.split("FROM flagged")[0].rsplit("SELECT", 1)[1]
    aliases = [m for m in re.findall(r"(?:AS\s+(\w+)|^\s*(notice_id),)", select, re.M)]
    names = [a or b for a, b in aliases]
    assert tuple(names) == SUMMARY_COLUMNS


def test_params_alias_lists():
    p = _params()
    assert set(p["target_aliases"]) == {
        "신혼부부 특별공급",
        "신혼부부",
        "신혼부부특별공급",
        "신혼부부 특공",
        "신혼특공",
    }
    assert set(p["target_aliases"]) < set(p["known_labels"])
    assert {"일반공급", "특별공급", "합계"} <= set(p["known_labels"])  # 비대상 표기도 '알려진' 이름
    assert not {"일반공급", "특별공급", "합계"} & set(p["target_aliases"])
    assert p["as_of"] == AS_OF and p["regions"] is None
    assert p["whitespace_run"] == WHITESPACE_RUN_PATTERN

    # 일반공급 1순위 범위: 2순위(잔여 물량) 별칭은 들어가지 않는다
    mapper = SupplyTypeMapper()
    general = build_query_params(
        frozenset({"일반공급 1순위"}), QueryConditions(), as_of=AS_OF, mapper=mapper
    )
    assert "1순위" in general["target_aliases"]
    assert "2순위" not in general["target_aliases"]
    assert "일반공급 2순위" not in general["target_aliases"]


@pytest.mark.parametrize(
    "supply_types",
    [frozenset(), frozenset({"일반공급 1순위", "신혼부부 특별공급"})],
    ids=["empty", "mixed-families"],
)
def test_query_params_reject_empty_or_mixed_family_sets(supply_types):
    # 빈 집합(예전의 '기본 대상')이나 섞인 집합은 일반+특별을 한 분모로 더하게 된다 (a안 위반)
    mapper = SupplyTypeMapper()
    with pytest.raises(ValueError):
        build_query_params(supply_types, QueryConditions(), as_of=AS_OF, mapper=mapper)
    with pytest.raises(ValueError):
        summarize_notices([], supply_types=supply_types, mapper=mapper, as_of=AS_OF)


def test_rows_to_summaries_from_tuples_and_dicts():
    row = ("N1", "세종", date(2025, 6, 1), 40, 80, 2, 0, 0, 0, ["나", "가"], 2)
    s1 = rows_to_summaries([row])[0]
    s2 = rows_to_summaries([dict(zip(SUMMARY_COLUMNS, row, strict=True))])[0]
    assert s1 == s2
    assert s1 == NoticeSummary(
        "N1", "세종", date(2025, 6, 1), 40, 80, 2, 0, 0, 0, ("가", "나"), notice_date_count=2
    )


class _FakeCursor:
    def __init__(self, rows):
        self.rows = rows
        self.executed = None

    def execute(self, query, params=None):
        self.executed = (query, params)

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


class _FakeConn:
    def __init__(self, rows):
        self.cur = _FakeCursor(rows)

    def cursor(self):
        return self.cur


def test_postgres_source_feeds_the_same_comparison_logic():
    # 두 공고 10/50, 30/30 → SQL이 준 합계로도 80/40 = 2.0
    rows = [
        ("N1", "세종", date(2025, 6, 1), 10, 50, 1, 0, 0, 0, [], 1),
        ("N2", "세종", date(2025, 7, 1), 30, 30, 1, 0, 0, 0, [], 1),
        ("N3", "세종", date(2025, 8, 1), 10, 0, 1, 0, 0, 1, [], 1),
    ]
    conn = _FakeConn(rows)
    src = PostgresNoticeSummarySource(conn)
    summaries = src.notice_summaries(frozenset({"신혼부부 특별공급"}), COND, as_of=AS_OF)
    assert conn.cur.executed[0] is NOTICE_SUMMARY_QUERY
    r = compare_notice_summaries(summaries, [], target_region="세종", as_of=AS_OF, min_samples=1)
    assert r.aggregate_ratio == 2.0
    assert [e.notice_id for e in r.exclusions] == ["N3"]
    assert r.per_notice_counts == {"N1": NoticeCounts(10, 50), "N2": NoticeCounts(30, 30)}
    assert r.as_of == AS_OF
    assert r.notes == ()


def test_ddl_mentions_all_record_columns():
    ddl = competition_records_ddl(temporary=True)
    assert ddl.startswith("CREATE TEMPORARY TABLE competition_records")
    for col in CompetitionRecord.__dataclass_fields__:
        assert col in ddl


# ---------------------------------------------------------------------------
# 통합: 같은 데이터로 SQL 경로와 파이썬 경로가 같은 결과를 내는지
# ---------------------------------------------------------------------------

INTEGRATION_RECORDS = [
    CompetitionRecord("S1", "세종", date(2025, 3, 1), "신혼부부", "084A", 10, 50),
    CompetitionRecord("S1", "세종", date(2025, 3, 1), " 신혼부부  특별공급", "059B", 5, 25),
    CompetitionRecord("S1", "세종", date(2025, 3, 1), "일반공급 1순위", "084A", 100, 900),
    CompetitionRecord("S1", "세종", date(2025, 3, 1), "일반공급", "084A", 120, 950),  # 비대상
    # 탭·개행·NBSP·전각 공백: btrim/\s 기본 동작이면 SQL만 매핑 불가로 빠진다
    CompetitionRecord("W1", "세종", date(2025, 3, 2), "신혼부부\n", "084A", 2, 4),
    CompetitionRecord("W1", "세종", date(2025, 3, 2), "\t신혼부부 특별공급", "059B", 2, 6),
    CompetitionRecord("W2", "세종", date(2025, 3, 3), "신혼부부\u00a0특별공급", "084A", 4, 4),
    CompetitionRecord("W2", "세종", date(2025, 3, 3), "\u3000신혼부부\u3000", "059B", 4, 8),
    # 공고 단위 기간 판단: 행이 기준일 양쪽에 걸친 공고는 행마다 공고일이 달라 제외
    CompetitionRecord("D1", "세종", date(2025, 12, 31), "신혼부부", "084A", 10, 50),
    CompetitionRecord("D1", "세종", date(2026, 1, 2), "신혼부부", "059B", 10, 0),
    CompetitionRecord("S2", "세종", date(2025, 4, 1), "신혼부부특별공급", "084A", 30, None),
    CompetitionRecord("S3", "세종", date(2025, 5, 1), "신혼희망", "084A", 3, 3),
    CompetitionRecord("S4", "세종", date(2026, 1, 1), "신혼부부", "084A", 10, 99),  # 기준일 당일
    CompetitionRecord("A1", "A", date(2025, 2, 1), "신혼부부", "084A", 20, 40),
    CompetitionRecord("A2", "A", date(2025, 2, 1), "신혼부부", "084A", 0, 0),
    CompetitionRecord("B1", "B", date(2025, 2, 1), "신혼부부", "-", 7, 7, "supply_type"),
]


@pytest.mark.integration
def test_sql_and_python_paths_agree():
    psycopg = pytest.importorskip("psycopg")
    dsn = os.environ.get("DATABASE_URL", "postgresql://housing:housing@localhost:5432/housing")
    try:
        conn = psycopg.connect(dsn, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL에 연결할 수 없음: {exc}")

    mapper = SupplyTypeMapper()
    supply_types = resolve_supply_types(COND.supply_types, mapper)
    with conn:
        with conn.cursor() as cur:
            cur.execute(competition_records_ddl(temporary=True))  # pg_temp가 먼저 검색된다
            cur.executemany(
                "INSERT INTO competition_records VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (
                        r.notice_id,
                        r.region,
                        r.notice_date,
                        r.supply_type,
                        r.housing_type,
                        r.supply_count,
                        r.applicant_count,
                        r.aggregation_unit,
                    )
                    for r in INTEGRATION_RECORDS
                ],
            )
        sql_summaries = PostgresNoticeSummarySource(conn, mapper=mapper).notice_summaries(
            supply_types, COND, as_of=AS_OF
        )
        conn.rollback()

    py_summaries = summarize_notices(
        INTEGRATION_RECORDS, supply_types=supply_types, mapper=mapper, as_of=AS_OF
    )
    assert sql_summaries == py_summaries

    stats = [
        RegionStats("세종", date(2025, 1, 1), population=100),
        RegionStats("A", date(2025, 1, 1), population=110),
        RegionStats("B", date(2025, 1, 1), population=500),
    ]
    via_sql = compare_notice_summaries(
        sql_summaries, stats, target_region="세종", as_of=AS_OF, min_samples=3
    )
    via_py = compare_competition(COND, INTEGRATION_RECORDS, stats, as_of=AS_OF, min_samples=3)
    # 신혼부부 하나만 물었으므로 범위도 하나: 최상위 값 = 그 범위의 결과
    assert len(via_py.groups) == 1
    assert via_sql == via_py.groups[0].result
    # 세종 비교 가능: S1 75/15, W1 10/4, W2 12/8 → 3건이라 확장 없음
    # 합계 (75 + 10 + 12) / (15 + 4 + 8) = 97 / 27
    assert via_py.regions == ("세종",)
    assert via_py.included_notice_ids == ("S1", "W1", "W2")
    assert (via_py.total_applicants, via_py.total_supply) == (97, 27)
    assert {e.notice_id for e in via_py.exclusions} == {"S2", "S3", "D1"}
    assert via_sql.per_notice_counts == {
        "S1": NoticeCounts(15, 75),
        "W1": NoticeCounts(4, 10),
        "W2": NoticeCounts(8, 12),
    }
    assert via_sql.as_of == AS_OF
    assert via_sql.notes == ()

    # 기준 4건 → 확장 필요. 비교 가능 공고가 있는 다른 지역은 A(A1)뿐이라
    # (A2는 공급 0, B1은 집계 단위가 달라 비교 불가) 최대 3곳 중 1곳만 넓힌다.
    expanded_sql = compare_notice_summaries(
        sql_summaries, stats, target_region="세종", as_of=AS_OF, min_samples=4
    )
    expanded_py = compare_competition(COND, INTEGRATION_RECORDS, stats, as_of=AS_OF, min_samples=4)
    assert expanded_sql == expanded_py.groups[0].result
    assert expanded_sql.regions == ("세종", "A")
    assert expanded_sql.per_notice_counts["A1"] == NoticeCounts(20, 40)
    assert len(expanded_sql.notes) == 1 and "1곳뿐" in expanded_sql.notes[0]


REGION_RECORDS = [
    *INTEGRATION_RECORDS,
    CompetitionRecord("J1", "대전", date(2025, 6, 1), "신혼부부 특별공급", "084A", 10, 30),
    CompetitionRecord("J2", "대전", date(2025, 7, 1), "신혼부부", "084A", 10, None),  # 접수 없음
]


@pytest.mark.integration
def test_region_comparison_via_sql_matches_python_path():
    # '세종이랑 대전' 지역 비교: SQL 요약 소스(지역 조건 없이 한 번)로 계산해도 파이썬 경로와 같고,
    # 지역마다 따로 계산한 결과가 원값과 대조를 통과한다
    from housing_rag.analytics.tools import CompetitionService, InMemoryCompetitionData

    psycopg = pytest.importorskip("psycopg")
    dsn = os.environ.get("DATABASE_URL", "postgresql://housing:housing@localhost:5432/housing")
    try:
        conn = psycopg.connect(dsn, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL에 연결할 수 없음: {exc}")

    cond = QueryConditions(
        region="세종",
        supply_types=("신혼부부 특별공급",),
        compare_regions=("세종", "대전"),
        wants_competition=True,
    )
    memory = InMemoryCompetitionData(REGION_RECORDS)
    with conn:
        with conn.cursor() as cur:
            cur.execute(competition_records_ddl(temporary=True))
            cur.executemany(
                "INSERT INTO competition_records VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (
                        r.notice_id,
                        r.region,
                        r.notice_date,
                        r.supply_type,
                        r.housing_type,
                        r.supply_count,
                        r.applicant_count,
                        r.aggregation_unit,
                    )
                    for r in REGION_RECORDS
                ],
            )
        via_sql = CompetitionService(
            PostgresNoticeSummarySource(conn),
            memory,
            raw_source=memory,
            today=lambda: AS_OF,
        ).compare(cond)
        conn.rollback()
    via_py = CompetitionService(memory, memory, raw_source=memory, today=lambda: AS_OF).compare(
        cond
    )

    assert via_sql == via_py
    assert via_sql.compare_regions == ("세종", "대전")
    by_region = {g.scope.region: g.result for g in via_sql.groups}
    assert by_region["세종"].included_notice_ids == ("S1", "W1", "W2")
    assert by_region["세종"].regions == ("세종",)
    # 대전: J2는 접수 건수가 없어 경쟁률을 계산하지 않고 제외, 1건이라 표본 적음(넓히지 않음)
    assert by_region["대전"].included_notice_ids == ("J1",)
    assert by_region["대전"].regions == ("대전",)
    assert "J2" in {e.notice_id for e in by_region["대전"].exclusions}
    assert by_region["대전"].aggregate_ratio == 3.0
