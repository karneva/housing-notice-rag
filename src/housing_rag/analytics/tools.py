"""에이전트가 쓰는 분석 도구 구현 (domain.CompetitionTool / domain.CommuteTool).

데이터 소스는 Protocol로 주입한다. 운영에서는 PostgreSQL(competition_sql)과 Neo4j
(commute_cypher)를, 테스트·데모에서는 이 파일의 InMemory* 구현을 넣는다.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from typing import Protocol

from housing_rag.analytics.commute import (
    Coord,
    StopOrderUnavailable,
    childcare_for,
    find_direct_options,
    straight_line_candidates,
)
from housing_rag.analytics.competition import (
    DEFAULT_AGGREGATION_UNIT,
    NoticeSummary,
    compare_notice_summaries,
    resolve_supply_types,
    summarize_notices,
)
from housing_rag.analytics.reconcile import reconcile_strict
from housing_rag.domain import (
    CommuteOption,
    CommuteResult,
    CompetitionRecord,
    CompetitionResult,
    QueryConditions,
    RegionStats,
    RouteStop,
    ToolNeedsInfo,
)
from housing_rag.supply_types import SupplyTypeMapper

# ---------------------------------------------------------------------------
# 경쟁률
# ---------------------------------------------------------------------------


class NoticeSummarySource(Protocol):
    """공고 단위 합계. 구현: PostgresNoticeSummarySource(SQL), InMemoryCompetitionData."""

    def notice_summaries(
        self,
        supply_types: frozenset[str],
        conditions: QueryConditions,
        *,
        as_of: date,
        aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    ) -> Sequence[NoticeSummary]: ...


class RegionStatsSource(Protocol):
    def region_stats(self) -> Sequence[RegionStats]: ...


class RawRecordSource(Protocol):
    """교차 검증용 API 원값.

    regions에 속한 **모든** 행을 돌려준다(None이면 전국). 포함된 공고만 주면 잘못 빠진
    공고를 교차 검증이 찾을 수 없다. 기간 필터도 하지 않는다(공고 단위 기간 판단은
    reconcile이 한다).
    """

    def raw_records(self, regions: Sequence[str] | None) -> Sequence[CompetitionRecord]: ...


class InMemoryCompetitionData:
    """메모리의 접수 실적·지역 지표. 세 소스 Protocol을 모두 만족한다."""

    def __init__(
        self,
        records: Iterable[CompetitionRecord],
        stats: Iterable[RegionStats] = (),
        *,
        mapper: SupplyTypeMapper | None = None,
    ) -> None:
        self._records = list(records)
        self._stats = list(stats)
        self._mapper = mapper or SupplyTypeMapper()

    def notice_summaries(
        self,
        supply_types: frozenset[str],
        conditions: QueryConditions,
        *,
        as_of: date,
        aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    ) -> list[NoticeSummary]:
        return summarize_notices(
            self._records,
            supply_types=supply_types,
            mapper=self._mapper,
            as_of=as_of,
            aggregation_unit=aggregation_unit,
            period_from=conditions.period_from,
            period_to=conditions.period_to,
        )

    def region_stats(self) -> list[RegionStats]:
        return list(self._stats)

    def raw_records(self, regions: Sequence[str] | None) -> list[CompetitionRecord]:
        if regions is None:
            return list(self._records)
        wanted = set(regions)
        return [r for r in self._records if r.region in wanted]


class CompetitionService:
    """domain.CompetitionTool 구현.

    raw_source를 주면 결과를 API 원값과 대조하고, 총합이 다르면 ReconcileError를 던진다
    (계획서 6장: 총합 불일치 시 실패). 기준일(as_of)은 today()로 정하며, 그 이전 공고와
    지표만 쓴다.
    """

    def __init__(
        self,
        summaries: NoticeSummarySource,
        stats: RegionStatsSource,
        *,
        raw_source: RawRecordSource | None = None,
        today: Callable[[], date] = date.today,
        mapper: SupplyTypeMapper | None = None,
        min_samples: int = 3,
        max_expansion_regions: int = 3,
        aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    ) -> None:
        self._summaries = summaries
        self._stats = stats
        self._raw = raw_source
        self._today = today
        self._mapper = mapper or SupplyTypeMapper()
        self._min_samples = min_samples
        self._max_expansion = max_expansion_regions
        self._unit = aggregation_unit

    def compare(self, conditions: QueryConditions) -> CompetitionResult:
        as_of = self._today()
        supply_types = resolve_supply_types(conditions.supply_types, self._mapper)
        summaries = self._summaries.notice_summaries(
            supply_types, conditions, as_of=as_of, aggregation_unit=self._unit
        )
        result = compare_notice_summaries(
            summaries,
            self._stats.region_stats(),
            target_region=conditions.region,
            as_of=as_of,
            aggregation_unit=self._unit,
            min_samples=self._min_samples,
            max_expansion_regions=self._max_expansion,
        )
        if self._raw is not None:
            nationwide = conditions.region is None
            raw = self._raw.raw_records(None if nationwide else result.regions)
            reconcile_strict(
                result,
                raw,
                as_of=as_of,
                supply_types=supply_types,
                period_from=conditions.period_from,
                period_to=conditions.period_to,
                aggregation_unit=self._unit,
                nationwide=nationwide,
                mapper=self._mapper,
            )
        return result


# ---------------------------------------------------------------------------
# 통근
# ---------------------------------------------------------------------------


class MissingDestinationError(ToolNeedsInfo, ValueError):
    """통근지가 없어 경로를 찾을 수 없음 (에이전트는 '추가 정보 필요'로 다룬다)."""


class CommuteGraph(Protocol):
    """직행 경로 조회. 구현: Neo4jCommuteRepository, InMemoryCommuteGraph."""

    def find_direct_options(
        self,
        destination: str,
        *,
        region: str | None = None,
        complex_ids: Sequence[str] | None = None,
    ) -> list[CommuteOption]: ...


class CoordinateSource(Protocol):
    def complex_coords(self, region: str | None) -> Mapping[str, Coord]: ...

    def destination_coord(self, destination: str) -> Coord | None: ...


class ChildcareSource(Protocol):
    def facilities_near(self, complex_id: str) -> Sequence[str]: ...


class InMemoryCommuteGraph:
    """메모리 노선 데이터 위의 CommuteGraph. route_stops가 비면 StopOrderUnavailable."""

    def __init__(
        self,
        *,
        complex_stops: Mapping[str, Iterable[str]],
        destination_stops: Mapping[str, Iterable[str]],
        route_stops: Sequence[RouteStop],
        complex_regions: Mapping[str, str] | None = None,
    ) -> None:
        self._complex_stops = {k: tuple(v) for k, v in complex_stops.items()}
        self._destination_stops = {k: tuple(v) for k, v in destination_stops.items()}
        self._route_stops = list(route_stops)
        self._regions = dict(complex_regions or {})

    def find_direct_options(
        self,
        destination: str,
        *,
        region: str | None = None,
        complex_ids: Sequence[str] | None = None,
    ) -> list[CommuteOption]:
        if not self._route_stops:
            raise StopOrderUnavailable("노선별 정류장 순서 데이터 없음")
        dest_stops = self._destination_stops.get(destination, ())
        scope = {
            cid: stops
            for cid, stops in self._complex_stops.items()
            if (region is None or self._regions.get(cid) == region)
            and (complex_ids is None or cid in complex_ids)
        }
        return find_direct_options(scope, dest_stops, self._route_stops)


class CommuteService:
    """domain.CommuteTool 구현.

    - 통근지가 없으면 MissingDestinationError (경로 추천을 요청한 경우에만 되묻는다).
    - 그래프 타임아웃·연결 실패(CommuteTimeout, CommuteUnavailable)는 그대로 올려 에이전트가
      통근 카드만 실패 처리하게 한다.
    - 정류장 순서가 없으면 좌표 소스로 직선거리 후보를 만든다 (distance_kind='straight_line',
      distance_m에 직선거리). 노선 후보의 distance_m은 None이다.
    - 돌봄 시설은 conditions.wants_childcare일 때만 조회한다.
    """

    def __init__(
        self,
        graph: CommuteGraph,
        *,
        coordinates: CoordinateSource | None = None,
        childcare: ChildcareSource | None = None,
        max_straight_line_m: float | None = None,
        straight_line_limit: int | None = 10,
    ) -> None:
        self._graph = graph
        self._coords = coordinates
        self._childcare = childcare
        self._max_m = max_straight_line_m
        self._limit = straight_line_limit

    def recommend(self, conditions: QueryConditions) -> CommuteResult:
        destination = conditions.commute_destination
        if not destination:
            raise MissingDestinationError("통근 경로를 찾으려면 직장 등 통근지를 알려 주세요.")

        try:
            options = self._graph.find_direct_options(destination, region=conditions.region)
        except StopOrderUnavailable:
            if self._coords is None:
                raise
            options = self._straight_line(destination, conditions.region)

        childcare = (
            childcare_for(
                conditions,
                [o.complex_id for o in options],
                self._childcare.facilities_near,
            )
            if self._childcare is not None
            else {}
        )
        return CommuteResult(
            destination=destination, options=tuple(options), childcare_facilities=childcare
        )

    def _straight_line(self, destination: str, region: str | None) -> list[CommuteOption]:
        assert self._coords is not None
        dest = self._coords.destination_coord(destination)
        if dest is None:
            return []
        return straight_line_candidates(
            self._coords.complex_coords(region),
            dest,
            max_distance_m=self._max_m,
            limit=self._limit,
        )
