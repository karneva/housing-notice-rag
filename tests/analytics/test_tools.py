from datetime import date

import pytest

from housing_rag.analytics.commute_cypher import CommuteTimeout
from housing_rag.analytics.reconcile import ReconcileError
from housing_rag.analytics.tools import (
    CommuteService,
    CompetitionService,
    InMemoryCommuteGraph,
    InMemoryCompetitionData,
    MissingDestinationError,
    StopOrderUnavailable,
)
from housing_rag.domain import (
    CommuteOption,
    CommuteTool,
    CompetitionRecord,
    CompetitionTool,
    NoticeCounts,
    QueryConditions,
    RegionStats,
    RouteStop,
    ToolNeedsInfo,
)

TODAY = date(2026, 1, 1)


def rec(notice_id, supply, applicants, notice_date=date(2025, 6, 1), region="세종"):
    return CompetitionRecord(
        notice_id, region, notice_date, "신혼부부 특별공급", "084A", supply, applicants
    )


RECORDS = [rec("N1", 10, 50), rec("N2", 30, 30), rec("N3", 10, 10, notice_date=TODAY)]
COND = QueryConditions(region="세종", supply_types=("신혼부부",), wants_competition=True)


def test_competition_service_uses_today_as_cutoff_and_reconciles():
    data = InMemoryCompetitionData(RECORDS, [RegionStats("세종", date(2025, 1, 1), population=1)])
    svc: CompetitionTool = CompetitionService(
        data, data, raw_source=data, today=lambda: TODAY, min_samples=2
    )
    r = svc.compare(COND)
    # N3은 기준일 당일이라 제외 → 80 / 40 = 2.0
    assert r.included_notice_ids == ("N1", "N2")
    assert r.aggregate_ratio == 2.0


def test_competition_service_result_carries_counts_and_as_of():
    data = InMemoryCompetitionData(RECORDS)
    svc = CompetitionService(data, data, raw_source=data, today=lambda: TODAY, min_samples=2)
    r = svc.compare(COND)
    assert r.per_notice_counts == {"N1": NoticeCounts(10, 50), "N2": NoticeCounts(30, 30)}
    assert r.as_of == TODAY
    # 세종 비교 가능 2건 ≥ 기준 2건이라 확장할 필요가 없음 → 참고 없음
    assert r.notes == ()


def test_unknown_supply_type_is_needs_info_without_internal_details():
    data = InMemoryCompetitionData(RECORDS)
    svc = CompetitionService(data, data, today=lambda: TODAY)
    with pytest.raises(ToolNeedsInfo) as exc:
        svc.compare(QueryConditions(region="세종", supply_types=("다자녀 신혼",)))
    message = exc.value.user_message
    assert message == str(exc.value)
    assert "다자녀 신혼" in message  # 사용자가 쓴 이름은 되돌려 보여 준다
    _assert_no_internal_details(message)
    for alias in ("신혼부부특별공급", "frozenset", "canonical"):
        assert alias not in message  # 별칭표 내부 값·구현 이름은 드러내지 않는다


def test_competition_service_fails_when_raw_values_disagree():
    data = InMemoryCompetitionData(RECORDS)
    raw = InMemoryCompetitionData([rec("N1", 10, 50), rec("N2", 30, 31)])  # API 원값이 다름
    svc = CompetitionService(data, data, raw_source=raw, today=lambda: TODAY, min_samples=1)
    with pytest.raises(ReconcileError):
        svc.compare(COND)


class DroppingSummarySource:
    """SQL 경로 버그 흉내: 비교 가능한 공고 하나를 요약에서 빠뜨린다(예: 공백 정규화 차이)."""

    def __init__(self, inner, drop):
        self.inner = inner
        self.drop = drop

    def notice_summaries(self, supply_types, conditions, *, as_of, aggregation_unit="housing_type"):
        rows = self.inner.notice_summaries(
            supply_types, conditions, as_of=as_of, aggregation_unit=aggregation_unit
        )
        return [s for s in rows if s.notice_id != self.drop]


def test_competition_service_catches_notice_dropped_by_summary_source():
    # 요약 소스가 N2를 빠뜨리면 결과는 N1만으로 자기 일관적(10/50)이지만,
    # 원값은 지역 범위 전체를 다시 판정하므로 N2가 빠졌다고 실패해야 한다.
    data = InMemoryCompetitionData(RECORDS)
    svc = CompetitionService(
        DroppingSummarySource(data, "N2"),
        data,
        raw_source=data,
        today=lambda: TODAY,
        min_samples=1,
    )
    with pytest.raises(ReconcileError) as exc:
        svc.compare(COND)
    assert any("N2" in m and "빠짐" in m for m in exc.value.report.mismatches)


def test_raw_source_returns_all_rows_of_requested_regions():
    data = InMemoryCompetitionData([*RECORDS, rec("D1", 1, 1, region="대전")])
    assert {r.notice_id for r in data.raw_records(["세종"])} == {"N1", "N2", "N3"}
    assert {r.notice_id for r in data.raw_records(None)} == {"N1", "N2", "N3", "D1"}


def test_nationwide_comparison_reconciles():
    data = InMemoryCompetitionData([*RECORDS, rec("D1", 10, 20, region="대전")])
    svc = CompetitionService(data, data, raw_source=data, today=lambda: TODAY, min_samples=1)
    r = svc.compare(QueryConditions(supply_types=("신혼부부",)))
    # N1 10/50, N2 30/30, D1 10/20 → 100 / 50 = 2.0
    assert r.aggregate_ratio == 2.0


# ---------------------------------------------------------------------------
# 통근
# ---------------------------------------------------------------------------

ROUTE = [RouteStop("R1", "상행", s, i) for i, s in enumerate(["S1", "S2", "S3"], 1)]


def graph(route_stops=ROUTE):
    return InMemoryCommuteGraph(
        complex_stops={"C1": ["S1"], "C2": ["S2"], "D1": ["S1"]},
        destination_stops={"청사": ["S3"]},
        route_stops=route_stops,
        complex_regions={"C1": "세종", "C2": "세종", "D1": "대전"},
    )


class Childcare:
    def __init__(self):
        self.calls = []

    def facilities_near(self, complex_id):
        self.calls.append(complex_id)
        return [f"{complex_id}-어린이집"]


def test_commute_service_route_options_scoped_by_region():
    svc: CommuteTool = CommuteService(graph())
    r = svc.recommend(QueryConditions(region="세종", commute_destination="청사"))
    # C2 S2@2→S3@3 (1정거장), C1 S1@1→S3@3 (2정거장). D1은 대전이라 제외
    assert [(o.complex_id, o.board_seq, o.alight_seq) for o in r.options] == [
        ("C2", 2, 3),
        ("C1", 1, 3),
    ]
    assert r.destination == "청사"
    assert r.childcare_facilities == {}


def test_empty_result_says_how_many_complexes_were_checked():
    # 청사로 가는 노선을 거꾸로만 지나는 그래프 → 직행 후보 없음
    backwards = [RouteStop("R1", "상행", s, i) for i, s in enumerate(["S3", "S2", "S1"], 1)]
    r = CommuteService(graph(backwards)).recommend(
        QueryConditions(region="세종", commute_destination="청사")
    )
    assert r.options == () and r.complexes_checked == 2  # 세종 단지 C1·C2
    everywhere = CommuteService(graph(backwards)).recommend(
        QueryConditions(commute_destination="청사")
    )
    assert everywhere.complexes_checked == 3
    # 후보가 있으면 세지 않는다
    found = CommuteService(graph()).recommend(
        QueryConditions(region="세종", commute_destination="청사")
    )
    assert found.complexes_checked is None


def test_complex_count_is_optional_and_never_fails_the_result():
    class NoCount:
        def find_direct_options(self, destination, *, region=None, complex_ids=None):
            return []

    class Broken(NoCount):
        def count_complexes(self, *, region=None):
            raise RuntimeError("down")

    q = QueryConditions(region="세종", commute_destination="청사")
    assert CommuteService(NoCount()).recommend(q).complexes_checked is None
    assert CommuteService(Broken()).recommend(q).complexes_checked is None


def test_counted_lookup_is_preferred_over_a_second_round_trip():
    class Counted:
        def __init__(self, options):
            self.options = options
            self.count_calls = 0

        def find_direct_options(self, destination, *, region=None, complex_ids=None):
            raise AssertionError("함께 세는 메서드가 있으면 쓰지 않는다")

        def find_direct_options_counted(self, destination, *, region=None, complex_ids=None):
            return list(self.options), 4

        def count_complexes(self, *, region=None):
            self.count_calls += 1
            return 99

    q = QueryConditions(region="세종", commute_destination="청사")
    empty = Counted([])
    assert CommuteService(empty).recommend(q).complexes_checked == 4
    assert empty.count_calls == 0  # 따로 한 번 더 왕복하지 않는다
    option = CommuteOption("C1", "R1", "상행", "S1", "S3", 1, 3, "route")
    # 후보가 있으면 단지 수는 싣지 않는다
    assert CommuteService(Counted([option])).recommend(q).complexes_checked is None


def test_in_memory_count_skips_complexes_without_stops():
    g = InMemoryCommuteGraph(
        complex_stops={"C1": ["S1"], "C2": []},
        destination_stops={"청사": ["S3"]},
        route_stops=[RouteStop("R1", "상행", "S3", 1), RouteStop("R1", "상행", "S1", 2)],
        complex_regions={"C1": "세종", "C2": "세종"},
    )
    assert g.count_complexes(region="세종") == 1


def test_childcare_only_when_requested():
    cc = Childcare()
    svc = CommuteService(graph(), childcare=cc)
    svc.recommend(QueryConditions(region="세종", commute_destination="청사"))
    assert cc.calls == []
    r = svc.recommend(
        QueryConditions(region="세종", commute_destination="청사", wants_childcare=True)
    )
    assert r.childcare_facilities == {"C2": ("C2-어린이집",), "C1": ("C1-어린이집",)}


def test_missing_destination_raises():
    with pytest.raises(MissingDestinationError):
        CommuteService(graph()).recommend(QueryConditions(region="세종", wants_commute=True))


def test_missing_destination_is_needs_info_with_user_facing_message():
    with pytest.raises(ToolNeedsInfo) as exc:
        CommuteService(graph()).recommend(QueryConditions(region="세종", wants_commute=True))
    err = exc.value
    assert isinstance(err, MissingDestinationError)
    assert err.user_message == str(err) == "통근 경로를 찾으려면 직장 등 통근지를 알려 주세요."
    _assert_no_internal_details(err.user_message)


def _assert_no_internal_details(message: str) -> None:
    lowered = message.lower()
    for internal in ("error", "exception", "traceback", "neo4j", "cypher", "mapper", "none"):
        assert internal not in lowered
    assert "_" not in message  # 함수·변수 이름


class Coords:
    def complex_coords(self, region):
        return {"C1": (0.0, 0.5), "C2": (0.0, 0.1)}

    def destination_coord(self, destination):
        return (0.0, 0.0) if destination == "청사" else None


def test_straight_line_fallback_when_stop_order_unavailable():
    svc = CommuteService(graph(route_stops=[]), coordinates=Coords())
    r = svc.recommend(QueryConditions(region="세종", commute_destination="청사"))
    assert [o.complex_id for o in r.options] == ["C2", "C1"]
    assert {o.distance_kind for o in r.options} == {"straight_line"}
    # 적도 경도 0.1도 = 6,371,000 × π / 1800 = 11,119.49… → 11,119 m
    #        0.5도 = 6,371,000 × π / 360 = 55,597.46… → 55,597 m
    assert [o.distance_m for o in r.options] == [11_119.0, 55_597.0]


def test_straight_line_fallback_respects_limit_and_max_distance():
    svc = CommuteService(graph(route_stops=[]), coordinates=Coords(), max_straight_line_m=20_000)
    r = svc.recommend(QueryConditions(region="세종", commute_destination="청사"))
    assert [(o.complex_id, o.distance_m) for o in r.options] == [("C2", 11_119.0)]


def test_route_options_from_service_have_no_distance():
    r = CommuteService(graph()).recommend(
        QueryConditions(region="세종", commute_destination="청사")
    )
    assert r.options and all(o.distance_m is None for o in r.options)


def test_no_fallback_source_reraises():
    with pytest.raises(StopOrderUnavailable):
        CommuteService(graph(route_stops=[])).recommend(QueryConditions(commute_destination="청사"))


class SlowGraph:
    def find_direct_options(self, destination, *, region=None, complex_ids=None):
        raise CommuteTimeout("느린 그래프")


def test_graph_timeout_propagates_for_partial_failure_handling():
    with pytest.raises(CommuteTimeout):
        CommuteService(SlowGraph(), coordinates=Coords()).recommend(
            QueryConditions(commute_destination="청사")
        )
