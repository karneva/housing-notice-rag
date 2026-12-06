"""에이전트가 쓰는 분석 도구 구현 (domain.CompetitionTool / domain.CommuteTool).

데이터 소스는 Protocol로 주입한다. 운영에서는 PostgreSQL(competition_sql)과 Neo4j
(commute_cypher)를, 테스트·데모에서는 이 파일의 InMemory* 구현을 넣는다.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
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
    DEFAULT_LOOKBACK_YEARS,
    DEFAULT_MAX_COMPARE_REGIONS,
    DEFAULT_PUBLICATION_LAG_DAYS,
    DEFAULT_SIMILAR_REGION_MAX_DISTANCE,
    ComparisonWindow,
    CompetitionScope,
    GroupedCompetitionResult,
    NoticeSummary,
    combine_groups,
    combine_region_groups,
    compare_region_note,
    compute_region_scopes,
    compute_scopes,
    plan_compare_regions,
    plan_scopes,
    resolve_window,
    summarize_notices,
    with_window,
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
from housing_rag.regions import competition_region, is_city, province_scope_note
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


@dataclass(frozen=True)
class CompetitionSettings:
    """경쟁률 비교 정책 (환경 변수: composition.competition_settings_from_env).

    - lookback_years (COMPETITION_LOOKBACK_YEARS, 기본 3): 질문에 기간이 없을 때 최근 N년
      공고만 비교. 0이면 기간 제한 없음. 질문의 기간('최근 1년', '2024년 이후', '전체 기간')이
      있으면 그것을 쓴다 (competition.resolve_window).
    - similar_region_max_distance (SIMILAR_REGION_MAX_DISTANCE, 기본 1.5): 유사 지역 지표 거리
      (z-점수 RMS) 상한. None이면 상한 없음 (테스트·실험용).
    - publication_lag_days (PUBLICATION_LAG_DAYS, 기본 45): ref_date + 지연 < 기준일인 지표만 쓴다.
    - min_samples·max_expansion_regions: 표본 기준과 유사 지역 최대 수.
    - max_compare_regions: 이름으로 비교하는 지역(QueryConditions.compare_regions) 수 상한.
    """

    lookback_years: int | None = DEFAULT_LOOKBACK_YEARS
    similar_region_max_distance: float | None = DEFAULT_SIMILAR_REGION_MAX_DISTANCE
    publication_lag_days: int = DEFAULT_PUBLICATION_LAG_DAYS
    min_samples: int = 3
    max_expansion_regions: int = 3
    max_compare_regions: int = DEFAULT_MAX_COMPARE_REGIONS

    def __post_init__(self) -> None:
        if self.lookback_years is not None and self.lookback_years < 0:
            raise ValueError("lookback_years는 0 이상")
        if self.publication_lag_days < 0:
            raise ValueError("publication_lag_days는 0 이상")
        if self.similar_region_max_distance is not None and not (
            self.similar_region_max_distance > 0
        ):
            raise ValueError("similar_region_max_distance는 0보다 커야 함")
        if self.min_samples < 1 or self.max_expansion_regions < 0:
            raise ValueError("min_samples는 1 이상, max_expansion_regions는 0 이상")
        if self.max_compare_regions < 2:
            raise ValueError("max_compare_regions는 2 이상")


class CompetitionService:
    """domain.CompetitionTool 구현.

    공급 계열(일반공급·특별공급)마다 따로 비교한다(competition.plan_scopes). 일반공급과
    특별공급을 한 분모로 더하지 않는다. 결과는 GroupedCompetitionResult(CompetitionResult의
    하위 클래스): 최상위 값은 대표 범위, groups에 범위별 결과.

    raw_source를 주면 범위마다 결과를 API 원값과 대조하고, 하나라도 다르면 ReconcileError를
    던진다 (계획서 6장: 총합 불일치 시 실패). 기준일(as_of)은 today()로 정하며, 그 이전 공고와
    그때 공표된 지표만 쓴다.

    조회 기간: 질문에 기간이 없으면 최근 settings.lookback_years년 (competition.resolve_window).
    결과의 window에 실제 조회 기간을, 범위마다 비교 기간(period_start·period_end)을 싣는다.
    표본이 모자라면 유사 지역(거리 상한 이내)으로 먼저 넓히고, 그래도 모자라면 기간은 넓히지
    않고 참고에 적는다 (competition.with_window).

    지역 비교: conditions.compare_regions에 서로 다른 지역(시도)이 2곳 이상이면 지역마다 같은
    범위를 따로 계산한다(competition.compute_region_scopes). 유사 지역으로 넓히지 않고, 표본이
    적으면 참고에 밝힌다. 교차 검증도 지역 × 범위마다 한다. 상한(max_compare_regions)을 넘는
    지역은 빼고 참고에 밝힌다.

    min_samples·max_expansion_regions를 직접 주면 settings의 값보다 우선한다(기존 호출 호환).
    """

    def __init__(
        self,
        summaries: NoticeSummarySource,
        stats: RegionStatsSource,
        *,
        raw_source: RawRecordSource | None = None,
        today: Callable[[], date] = date.today,
        mapper: SupplyTypeMapper | None = None,
        min_samples: int | None = None,
        max_expansion_regions: int | None = None,
        aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
        settings: CompetitionSettings | None = None,
    ) -> None:
        settings = settings or CompetitionSettings()
        overrides: dict[str, int] = {}
        if min_samples is not None:
            overrides["min_samples"] = min_samples
        if max_expansion_regions is not None:
            overrides["max_expansion_regions"] = max_expansion_regions
        self._settings = replace(settings, **overrides) if overrides else settings
        self._summaries = summaries
        self._stats = stats
        self._raw = raw_source
        self._today = today
        self._mapper = mapper or SupplyTypeMapper()
        self._unit = aggregation_unit

    @property
    def settings(self) -> CompetitionSettings:
        return self._settings

    def compare(self, conditions: QueryConditions) -> GroupedCompetitionResult:
        as_of = self._today()
        scopes = plan_scopes(conditions.supply_types, self._mapper)
        pairs, skipped = plan_compare_regions(
            conditions.compare_regions, self._settings.max_compare_regions
        )
        if len(pairs) >= 2:
            return self._compare_regions(conditions, scopes, pairs, skipped, as_of)
        if pairs and competition_region(conditions.region) != pairs[0][1]:
            # 비교 지역이 시도로 겹쳐 한 곳만 남았다('청주랑 충북') → 그 지역 하나로 비교한다.
            conditions = replace(conditions, region=pairs[0][0])
        # 경쟁률은 시도 단위로만 있다: '충청북도'·'청주' → '충북' (regions.competition_region).
        # 시를 물었으면 시도 전체로 비교했다는 참고를 카드에 한 번 싣는다.
        requested = conditions.region
        province = competition_region(requested)
        scope_note = (
            province_scope_note(requested, province)
            if requested is not None and province is not None and is_city(requested)
            else None
        )
        cfg = self._settings
        window = self._window(conditions, as_of)
        # 요약 소스·교차 검증에는 실제 조회 기간을 건다 ('전체 기간' 표시는 제한 없음 None).
        conditions = replace(
            conditions, region=province, period_from=window.start, period_to=window.end
        )

        def summaries_for(scope: CompetitionScope) -> Sequence[NoticeSummary]:
            return self._summaries.notice_summaries(
                scope.supply_type_set, conditions, as_of=as_of, aggregation_unit=self._unit
            )

        computed = compute_scopes(
            scopes,
            summaries_for,
            self._stats.region_stats(),
            target_region=conditions.region,
            as_of=as_of,
            aggregation_unit=self._unit,
            min_samples=cfg.min_samples,
            max_expansion_regions=cfg.max_expansion_regions,
            max_distance=cfg.similar_region_max_distance,
            publication_lag_days=cfg.publication_lag_days,
        )
        if self._raw is not None:
            # 범위마다 비교한 지역(유사 지역 포함)의 원값과 대조한다. 지역 조건이 없으면 전국.
            self._reconcile(computed, window, as_of, nationwide=conditions.region is None)
        result = with_window(
            combine_groups(computed),
            window,
            min_samples=cfg.min_samples,
            target_region=conditions.region,
        )
        if scope_note is not None:
            result = replace(result, notes=(scope_note, *result.notes))
        return result

    def _window(self, conditions: QueryConditions, as_of: date) -> ComparisonWindow:
        return resolve_window(
            conditions.period_from,
            conditions.period_to,
            as_of=as_of,
            lookback_years=self._settings.lookback_years,
        )

    def _compare_regions(
        self,
        conditions: QueryConditions,
        scopes: Sequence[CompetitionScope],
        pairs: Sequence[tuple[str, str]],
        skipped: Sequence[str],
        as_of: date,
    ) -> GroupedCompetitionResult:
        """이름으로 고른 지역들을 지역마다 따로 비교한다 (유사 지역 확장 없음)."""
        cfg = self._settings
        window = self._window(conditions, as_of)
        keys = [key for _, key in pairs]
        # 공고 요약은 지역과 무관하다(전국 요약을 지역마다 고른다). 실제 조회 기간만 건다.
        scoped_conditions = replace(
            conditions,
            region=None,
            compare_regions=tuple(keys),
            period_from=window.start,
            period_to=window.end,
        )

        def summaries_for(scope: CompetitionScope) -> Sequence[NoticeSummary]:
            return self._summaries.notice_summaries(
                scope.supply_type_set, scoped_conditions, as_of=as_of, aggregation_unit=self._unit
            )

        per_region = compute_region_scopes(
            scopes,
            summaries_for,
            keys,
            as_of=as_of,
            aggregation_unit=self._unit,
            min_samples=cfg.min_samples,
        )
        if self._raw is not None:
            for _, computed in per_region:
                self._reconcile(computed, window, as_of, nationwide=False)
        result = with_window(
            combine_region_groups(per_region),
            window,
            min_samples=cfg.min_samples,
            target_region=keys[0],
        )
        notes = [province_scope_note(name, key) for name, key in pairs if is_city(name)]
        if skipped:
            notes.append(compare_region_note(skipped, cfg.max_compare_regions))
        if notes:
            result = replace(result, notes=(*notes, *result.notes))
        return result

    def _reconcile(
        self,
        computed: Sequence[tuple[CompetitionScope, CompetitionResult]],
        window: ComparisonWindow,
        as_of: date,
        *,
        nationwide: bool,
    ) -> None:
        """범위마다 결과를 그 범위가 비교한 지역(유사 지역 포함, nationwide면 전국)의 API 원값과
        대조한다(다르면 ReconcileError). 화면에서 빠질 빈 범위까지 모두 대조한다 (요약 소스가
        공고를 통째로 놓친 경우)."""
        assert self._raw is not None
        raw_cache: dict[tuple[str, ...] | None, Sequence[CompetitionRecord]] = {}
        for scope, scoped in computed:
            key = None if nationwide else tuple(scoped.regions)
            if key not in raw_cache:
                raw_cache[key] = self._raw.raw_records(key)
            label = f"{scope.region} {scope.label}" if scope.region else scope.label
            reconcile_strict(
                scoped,
                raw_cache[key],
                as_of=as_of,
                supply_types=scope.supply_types,
                period_from=window.start,
                period_to=window.end,
                aggregation_unit=self._unit,
                nationwide=nationwide,
                mapper=self._mapper,
                label=label,
            )


# ---------------------------------------------------------------------------
# 통근
# ---------------------------------------------------------------------------


class MissingDestinationError(ToolNeedsInfo, ValueError):
    """통근지가 없어 경로를 찾을 수 없음 (에이전트는 '추가 정보 필요'로 다룬다)."""


class UnknownDestinationError(ToolNeedsInfo, LookupError):
    """통근지 사전에 없는 곳이라 근처 정류장을 정할 수 없음 (되물어 아는 곳으로 고르게 한다)."""


class DestinationResolver(Protocol):
    """질문의 통근지 표현 → 그래프 Destination 이름. 구현: commute.PlaceGazetteer."""

    def resolve(self, text: str) -> str | None: ...

    def known_names(self) -> tuple[str, ...]: ...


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

    def count_complexes(self, *, region: str | None = None) -> int:
        """범위(지역) 안 정류장이 있는 단지 수 (CommuteResult.complexes_checked).

        정류장이 없는 단지는 직행 후보를 찾을 수 없어 세지 않는다(Neo4j COMPLEX_COUNT_QUERY와 같다).
        """
        return sum(
            1
            for cid, stops in self._complex_stops.items()
            if stops and (region is None or self._regions.get(cid) == region)
        )


class CommuteService:
    """domain.CommuteTool 구현.

    - 통근지가 없으면 MissingDestinationError (경로 추천을 요청한 경우에만 되묻는다).
    - destinations(통근지 사전)를 주면 질문 표현을 표준 이름으로 바꿔 그래프에 묻고, 사전에 없는
      곳이면 UnknownDestinationError(아는 통근지 목록을 담은 되묻기)로 멈춘다. 주지 않으면
      표현을 그대로 그래프 이름으로 쓴다(이전 동작).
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
        destinations: DestinationResolver | None = None,
    ) -> None:
        self._graph = graph
        self._destinations = destinations
        self._coords = coordinates
        self._childcare = childcare
        self._max_m = max_straight_line_m
        self._limit = straight_line_limit

    def recommend(self, conditions: QueryConditions) -> CommuteResult:
        destination = conditions.commute_destination
        if not destination:
            raise MissingDestinationError("통근 경로를 찾으려면 직장 등 통근지를 알려 주세요.")
        if self._destinations is not None:
            resolved = self._destinations.resolve(destination)
            if resolved is None:
                known = ", ".join(self._destinations.known_names())
                raise UnknownDestinationError(
                    "통근지 위치를 찾지 못했습니다. 지금은 다음 통근지만 경로를 찾을 수 있어요: "
                    f"{known}."
                )
            destination = resolved

        checked: int | None = None
        try:
            options, checked = self._find_direct(destination, conditions.region)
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
            destination=destination,
            options=tuple(options),
            childcare_facilities=childcare,
            complexes_checked=checked,
        )

    def _find_direct(
        self, destination: str, region: str | None
    ) -> tuple[list[CommuteOption], int | None]:
        """직행 후보와, 후보가 없을 때 찾아본 단지 수.

        그래프가 같은 트랜잭션에서 함께 세는 선택 메서드(find_direct_options_counted)를 가지면
        그것을 쓴다: 따로 한 번 더 왕복하면 통근 도구의 시간 예산을 넘길 수 있다. 없으면 후보가
        없을 때만 count_complexes로 센다.
        """
        counted = getattr(self._graph, "find_direct_options_counted", None)
        if counted is not None:
            options, checked = counted(destination, region=region)
            options = list(options)
            return options, (checked if not options and isinstance(checked, int) else None)
        options = list(self._graph.find_direct_options(destination, region=region))
        return options, (None if options else self._count_complexes(region))

    def _count_complexes(self, region: str | None) -> int | None:
        """직행 후보가 없을 때 찾아본 단지 수. 그래프가 세는 기능이 없거나 실패하면 None."""
        counter = getattr(self._graph, "count_complexes", None)
        if counter is None:
            return None
        try:
            count = counter(region=region)
        except Exception:  # 안내용 보조 조회: 실패해도 '후보 없음' 결과는 그대로
            return None
        return count if isinstance(count, int) else None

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
