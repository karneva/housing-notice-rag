"""경쟁률 집계의 PostgreSQL 경로 (계획서 4장: 경쟁률은 SQL로 집계한다).

competition.summarize_notices 와 **같은 결과**를 SQL GROUP BY로 만든다. 무거운 집계(전국
5년치 접수 실적 행)는 DB가 하고, 비교 대상 선정·유사 지역 확장은 파이썬
(compare_notice_summaries)이 같은 코드로 처리한다.

공급 유형 매핑은 SQL에 별칭 배열로 넘긴다. 원문 이름 정규화(공백 문자 묶음 → 한 칸, 앞뒤 공백
제거)는 supply_types.normalize_name 과 같은 식을, 같은 공백 문자 정의(WHITESPACE_RUN_PATTERN)로
SQL에서 쓴다. (더 나은 방법은 적재 시 정규화한 열을 저장하는 것 — store 트랙 스키마 변경 필요)

테이블 스키마의 소유자는 store 트랙이다. 아래 DDL은 이 모듈이 기대하는 열을 문서화하고
통합 테스트에서 임시 테이블을 만들 때 쓴다.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from typing import Any, Protocol

from housing_rag.analytics.competition import (
    DEFAULT_AGGREGATION_UNIT,
    NoticeSummary,
    require_single_family,
)
from housing_rag.domain import QueryConditions
from housing_rag.supply_types import WHITESPACE_RUN_PATTERN, SupplyTypeMapper

COMPETITION_RECORDS_COLUMNS = """
    notice_id        text    NOT NULL,
    region           text    NOT NULL,
    notice_date      date    NOT NULL,
    supply_type      text    NOT NULL,
    housing_type     text    NOT NULL,
    supply_count     integer,
    applicant_count  integer,
    aggregation_unit text    NOT NULL DEFAULT 'housing_type'
"""


def competition_records_ddl(*, temporary: bool = False) -> str:
    kind = "TEMPORARY TABLE" if temporary else "TABLE IF NOT EXISTS"
    return f"CREATE {kind} competition_records ({COMPETITION_RECORDS_COLUMNS})"


# 공고별 합계 + 비교 불가 사유 집계. 결과 열 순서는 SUMMARY_COLUMNS와 같다.
# - notices: 공고 단위 공고일(가장 이른 notice_date)과 서로 다른 공고일 수. 기간 필터는
#   행이 아니라 이 공고일로 건다(파이썬 summarize_notices와 같은 규칙).
# - supply_type_norm: supply_types.normalize_name과 같은 식. 공백 문자 집합은
#   %(whitespace_run)s 파라미터(WHITESPACE_RUN_PATTERN)로 넘긴다. btrim 기본값이나 \s에
#   맡기면 탭·개행·NBSP 처리가 파이썬과 달라진다.
# - is_target: 비교 대상 공급 유형(별칭 배열에 포함)인 행
# - is_known: 별칭 또는 비대상 표기('일반공급' 등). 아니면 매핑 불가 → 공고 제외 사유.
# - 경쟁률은 여기서 나누지 않는다. 분모·분자 합만 돌려주고 나눗셈은 파이썬에서 한 번만.
NOTICE_SUMMARY_QUERY = r"""
WITH notices AS (
    SELECT
        notice_id,
        min(notice_date) AS notice_date,
        count(DISTINCT notice_date) AS notice_date_count
    FROM competition_records
    WHERE (%(regions)s::text[] IS NULL OR region = ANY(%(regions)s::text[]))
    GROUP BY notice_id
),
scoped AS (
    SELECT
        r.notice_id,
        r.region,
        n.notice_date,
        n.notice_date_count,
        r.supply_count,
        r.applicant_count,
        r.aggregation_unit,
        btrim(regexp_replace(r.supply_type, %(whitespace_run)s, ' ', 'g'), ' ')
            AS supply_type_norm
    FROM competition_records AS r
    JOIN notices AS n ON n.notice_id = r.notice_id
    WHERE n.notice_date < %(as_of)s
      AND (%(period_from)s::date IS NULL OR n.notice_date >= %(period_from)s::date)
      AND (%(period_to)s::date IS NULL OR n.notice_date <= %(period_to)s::date)
      AND (%(regions)s::text[] IS NULL OR r.region = ANY(%(regions)s::text[]))
),
flagged AS (
    SELECT
        scoped.*,
        supply_type_norm = ANY(%(known_labels)s::text[]) AS is_known,
        supply_type_norm = ANY(%(target_aliases)s::text[]) AS is_target
    FROM scoped
)
SELECT
    notice_id,
    min(region) AS region,
    min(notice_date) AS notice_date,
    COALESCE(sum(supply_count) FILTER (WHERE is_target), 0) AS total_supply,
    COALESCE(sum(applicant_count) FILTER (WHERE is_target), 0) AS total_applicants,
    count(*) FILTER (WHERE is_target) AS target_rows,
    count(*) FILTER (
        WHERE is_target AND aggregation_unit <> %(aggregation_unit)s
    ) AS unit_mismatch_rows,
    count(*) FILTER (
        WHERE is_target AND COALESCE(supply_count, 0) = 0
    ) AS missing_supply_rows,
    count(*) FILTER (
        WHERE is_target AND applicant_count IS NULL
    ) AS missing_applicant_rows,
    COALESCE(
        array_agg(DISTINCT supply_type_norm) FILTER (WHERE NOT is_known),
        ARRAY[]::text[]
    ) AS unmapped_types,
    max(notice_date_count) AS notice_date_count
FROM flagged
GROUP BY notice_id
HAVING count(*) FILTER (WHERE is_target OR NOT is_known) > 0
ORDER BY notice_id
"""

SUMMARY_COLUMNS: tuple[str, ...] = (
    "notice_id",
    "region",
    "notice_date",
    "total_supply",
    "total_applicants",
    "target_rows",
    "unit_mismatch_rows",
    "missing_supply_rows",
    "missing_applicant_rows",
    "unmapped_types",
    "notice_date_count",
)


def build_query_params(
    supply_types: frozenset[str],
    conditions: QueryConditions,
    *,
    as_of: date,
    mapper: SupplyTypeMapper,
    aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    regions: Sequence[str] | None = None,
) -> dict[str, Any]:
    """NOTICE_SUMMARY_QUERY 파라미터. supply_types는 한 공급 계열의 표준명 집합.

    빈 집합이나 계열이 섞인 집합은 ValueError (competition.require_single_family와 같은 규칙).
    """
    targets = require_single_family(supply_types, mapper)
    return {
        "as_of": as_of,
        "period_from": conditions.period_from,
        "period_to": conditions.period_to,
        "regions": list(regions) if regions is not None else None,
        "whitespace_run": WHITESPACE_RUN_PATTERN,
        "known_labels": list(mapper.known_labels()),
        "target_aliases": list(mapper.aliases_for(targets)),
        "aggregation_unit": aggregation_unit,
    }


def rows_to_summaries(rows: Iterable[Sequence[Any] | Mapping[str, Any]]) -> list[NoticeSummary]:
    """쿼리 결과 행(튜플 또는 dict_row) → compare_notice_summaries의 입력."""
    summaries: list[NoticeSummary] = []
    for row in rows:
        values = (
            {k: row[k] for k in SUMMARY_COLUMNS}
            if isinstance(row, Mapping)
            else dict(zip(SUMMARY_COLUMNS, row, strict=True))
        )
        summaries.append(
            NoticeSummary(
                notice_id=values["notice_id"],
                region=values["region"],
                notice_date=values["notice_date"],
                total_supply=int(values["total_supply"]),
                total_applicants=int(values["total_applicants"]),
                target_rows=int(values["target_rows"]),
                unit_mismatch_rows=int(values["unit_mismatch_rows"]),
                missing_supply_rows=int(values["missing_supply_rows"]),
                missing_applicant_rows=int(values["missing_applicant_rows"]),
                # DB 정렬 규칙(collation)과 무관하게 파이썬 경로와 같은 순서로 맞춘다.
                unmapped_types=tuple(sorted(values["unmapped_types"] or ())),
                notice_date_count=int(values["notice_date_count"]),
            )
        )
    return summaries


class _Cursor(Protocol):
    def execute(self, query: Any, params: Any = ...) -> Any: ...
    def fetchall(self) -> list[Any]: ...
    def __enter__(self) -> _Cursor: ...
    def __exit__(self, *exc: object) -> Any: ...


class _Connection(Protocol):
    def cursor(self) -> _Cursor: ...


class PostgresNoticeSummarySource:
    """psycopg 연결 위의 공고 요약 소스. tools.CompetitionService에 주입한다."""

    def __init__(
        self,
        conn: _Connection,
        *,
        mapper: SupplyTypeMapper | None = None,
        regions: Sequence[str] | None = None,
    ) -> None:
        self._conn = conn
        self._mapper = mapper or SupplyTypeMapper()
        self._regions = regions  # None = 전국 (유사 지역 후보가 필요하므로 기본값)

    def notice_summaries(
        self,
        supply_types: frozenset[str],
        conditions: QueryConditions,
        *,
        as_of: date,
        aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    ) -> list[NoticeSummary]:
        params = build_query_params(
            supply_types,
            conditions,
            as_of=as_of,
            mapper=self._mapper,
            aggregation_unit=aggregation_unit,
            regions=self._regions,
        )
        with self._conn.cursor() as cur:
            cur.execute(NOTICE_SUMMARY_QUERY, params)
            return rows_to_summaries(cur.fetchall())
