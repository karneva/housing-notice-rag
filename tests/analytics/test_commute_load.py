"""TAGO → 통근 그래프 변환: 방향·순환 판별, 걷기 반경(NEAR), 장소 기준 정류장, 대조, 통근지 사전."""

from __future__ import annotations

import itertools
import math
import random
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from housing_rag.analytics.commute import (
    DEFAULT_GAZETTEER,
    DIRECTION_CIRCULAR,
    DIRECTION_DOWN,
    DIRECTION_UP,
    DIRECTION_WHOLE,
    Place,
    PlaceGazetteer,
    find_direct_options,
    haversine_m,
)
from housing_rag.analytics.tools import (
    CommuteService,
    InMemoryCommuteGraph,
    MissingDestinationError,
    UnknownDestinationError,
)
from housing_rag.domain import QueryConditions, RouteStop, ToolNeedsInfo
from housing_rag.sources.commute_load import (
    SHAPE_CIRCULAR,
    SHAPE_ONE_WAY,
    SHAPE_OUT_AND_BACK,
    SHAPE_UPDOWN,
    ComplexPlace,
    StopRecord,
    anchor_places,
    build_network,
    classify_shape,
    danji_pattern,
    expected_place_near,
    near_pairs,
    network_rows,
    ordered_rows,
    reconcile,
    route_lines,
)
from housing_rag.sources.tago import (
    OP_ROUTE_STOPS,
    OP_ROUTES,
    ROUTE_SERVICE,
    Snapshot,
    write_snapshot,
)

BASE_LAT, BASE_LON = 36.50, 127.26
M_PER_DEG_LAT = 111_320.0


def at(north_m: float, east_m: float = 0.0) -> tuple[float, float]:
    """기준점에서 북쪽·동쪽으로 몇 m 떨어진 좌표 (근사)."""
    lat = BASE_LAT + north_m / M_PER_DEG_LAT
    lon = BASE_LON + east_m / (M_PER_DEG_LAT * math.cos(math.radians(BASE_LAT)))
    return lat, lon


def row(nodeid, order, name=None, coord=None, updown=None, route="R"):
    lat, lon = coord or at(int(order) * 1000)
    r = {
        "nodeid": nodeid,
        "nodeord": order,
        "nodenm": name or nodeid,
        "gpslati": lat,
        "gpslong": lon,
        "routeid": route,
    }
    if updown is not None:
        r["updowncd"] = updown
    return r


def seq(line):
    return [(s.stop_id, s.seq) for s in line.stops]


# --- 순서·방향 ------------------------------------------------------------------


def test_ordered_rows_sorts_and_rejects_duplicate_order() -> None:
    rows = [row("B", "2"), row("A", 1)]
    assert [r["nodeid"] for r in ordered_rows(rows, "R")] == ["A", "B"]
    with pytest.raises(ValueError, match="중복"):
        ordered_rows([row("A", 1), row("B", 1)], "R")
    with pytest.raises(ValueError, match="nodeord"):
        ordered_rows([{"nodeid": "A", "nodeord": "x"}], "R")


def test_updowncd_is_honoured_and_turnaround_not_crossed() -> None:
    # 대전·청주식: 0(상행) A→B→T, 1(하행) T'→B'→A'
    rows = [
        row("A", 1, updown=0),
        row("B", 2, updown=0),
        row("T", 3, updown=0),
        row("T2", 4, "T", updown=1),
        row("B2", 5, "B", updown=1),
        row("A2", 6, "A", updown=1),
    ]
    lines, notes = route_lines("R", rows, city_code="25")
    assert notes == []
    assert [(ln.direction, ln.shape) for ln in lines] == [
        (DIRECTION_UP, SHAPE_UPDOWN),
        (DIRECTION_DOWN, SHAPE_UPDOWN),
    ]
    assert seq(lines[0]) == [("A", 1), ("B", 2), ("T", 3)]
    assert seq(lines[1]) == [("T2", 4), ("B2", 5), ("A2", 6)]
    route_stops = [s for ln in lines for s in ln.stops]
    # 상행 정류장 B에서 하행 정류장 A2로: 회차지를 넘어가므로 직행 아님
    assert find_direct_options({"C": ["B"]}, ["A2"], route_stops) == []
    # 같은 방향 안에서는 직행
    assert len(find_direct_options({"C": ["B2"]}, ["A2"], route_stops)) == 1


def test_updowncd_as_strings_and_single_value_means_whole_sequence() -> None:
    rows = [row("A", 1, updown="0"), row("B", 2, updown="0"), row("C", 3, updown="0")]
    lines, _ = route_lines("R", rows, city_code="33010")
    assert [(ln.direction, ln.shape) for ln in lines] == [(DIRECTION_WHOLE, SHAPE_ONE_WAY)]


def test_partial_updowncd_falls_back_to_whole_sequence_with_note() -> None:
    rows = [row("A", 1, updown=0), row("B", 2), row("C", 3, updown=1)]
    lines, notes = route_lines("R", rows, city_code="25")
    assert [ln.direction for ln in lines] == [DIRECTION_WHOLE]
    assert any("일부 행에만 updowncd" in n for n in notes)


def test_interleaved_updowncd_is_reported() -> None:
    rows = [row("A", 1, updown=0), row("B", 2, updown=1), row("C", 3, updown=0)]
    _, notes = route_lines("R", rows, city_code="25")
    assert any("번갈아" in n for n in notes)


def test_sejong_out_and_back_is_one_directed_sequence() -> None:
    # 세종식(updowncd 없음): 가는 길 A B C, 회차 T, 오는 길 C' B' A' (반대편 정류장 nodeid가 다름)
    rows = [
        row("A", 1, "A"),
        row("B", 2, "B"),
        row("C", 3, "C"),
        row("T", 4, "T"),
        row("C2", 5, "C"),
        row("B2", 6, "B"),
        row("A2", 7, "A"),
    ]
    assert classify_shape(rows) == SHAPE_OUT_AND_BACK
    (line,), _ = route_lines("R", rows, city_code="12")
    assert (line.direction, line.shape, line.lap_extension) == (
        DIRECTION_WHOLE,
        SHAPE_OUT_AND_BACK,
        0,
    )
    assert [s.seq for s in line.stops] == list(range(1, 8))
    # 가는 길에서 타서 오는 길 정류장에 내리는 것도 같은 버스 (회차 포함 순서)
    opts = find_direct_options({"C": ["B"]}, ["C2"], list(line.stops))
    assert [(o.board_seq, o.alight_seq) for o in opts] == [(2, 5)]
    # 오는 길에서 탄 뒤 가는 길 정류장으로 되돌아가는 경로는 없다
    assert find_direct_options({"C": ["B2"]}, ["C"], list(line.stops)) == []


def test_one_way_route_does_not_return() -> None:
    rows = [row("A", 1), row("B", 2), row("C", 3)]
    assert classify_shape(rows) == SHAPE_ONE_WAY


def circular_rows():
    # A→B→C→D→A (되짚지 않음)
    return [row("A", 1, "A"), row("B", 2), row("C", 3), row("D", 4), row("A", 5, "A")]


def test_circular_detected_and_not_wrapped_by_default() -> None:
    rows = circular_rows()
    assert classify_shape(rows) == SHAPE_CIRCULAR
    (line,), _ = route_lines("R", rows, city_code="12")
    assert (line.direction, line.lap_extension) == (DIRECTION_CIRCULAR, 0)
    # 기점을 지나는 경로(D → B)는 기본으로 만들지 않는다
    assert find_direct_options({"C": ["D"]}, ["B"], list(line.stops)) == []
    # 같은 정류장 A가 seq 1과 5로 두 번: A(5)에서 타면 뒤에 정류장이 없다
    opts = find_direct_options({"C": ["A"]}, ["C"], list(line.stops))
    assert [(o.board_seq, o.alight_seq) for o in opts] == [(1, 3)]


def test_circular_wrap_is_opt_in() -> None:
    (line,), _ = route_lines("R", circular_rows(), city_code="12", wrap_circular=True)
    assert line.lap_extension == 3
    assert line.base_count == 5
    assert seq(line)[5:] == [("B", 6), ("C", 7), ("D", 8)]
    opts = find_direct_options({"C": ["D"]}, ["B"], list(line.stops))
    assert [(o.board_seq, o.alight_seq) for o in opts] == [(4, 6)]


def test_loop_closed_by_proximity_with_different_ids() -> None:
    # 끝 정류장이 첫 정류장 길 건너편(다른 nodeid·이름, 50 m)
    rows = [
        row("A", 1, "기점", at(0)),
        row("B", 2, "b", at(1000)),
        row("C", 3, "c", at(1000, 1000)),
        row("D", 4, "d", at(0, 1000)),
        row("A2", 5, "기점 건너편", at(0, 50)),
    ]
    assert classify_shape(rows) == SHAPE_CIRCULAR
    far = [*rows[:-1], row("Z", 5, "z", at(0, 900))]
    assert classify_shape(far) == SHAPE_ONE_WAY


# --- 걷기 반경 -----------------------------------------------------------------


def stop(sid, coord, name=None, cities=("12",)):
    lat, lon = coord if coord is not None else (None, None)
    return StopRecord(sid, name or sid, lat, lon, None, cities)


def test_near_pairs_radius_and_single_edge_per_pair() -> None:
    stops = [
        stop("A", at(0)),
        stop("B", at(250)),  # A와 250 m
        stop("C", at(560)),  # B와 310 m, A와 560 m
        stop("D", None),  # 좌표 없음
    ]
    pairs = near_pairs(stops, radius_m=300)
    assert [(p["a"], p["b"]) for p in pairs] == [("A", "B")]
    assert pairs[0]["distance_m"] == pytest.approx(250, abs=1)


def test_near_pairs_matches_brute_force_and_is_bounded() -> None:
    rng = random.Random(7)
    stops = [stop(f"S{i:03d}", at(rng.uniform(0, 3000), rng.uniform(0, 3000))) for i in range(300)]
    got = {(p["a"], p["b"]) for p in near_pairs(stops, radius_m=300, max_per_stop=1000)}
    brute = {
        (a.stop_id, b.stop_id)
        for a, b in itertools.combinations(stops, 2)
        if haversine_m(a.coord, b.coord) <= 300
    }
    assert got == brute

    dense = [stop(f"D{i:02d}", at(i, 0)) for i in range(40)]  # 1 m 간격 40개
    bounded = near_pairs(dense, radius_m=300, max_per_stop=5)
    assert len(bounded) <= 40 * 5
    assert all(p["a"] < p["b"] for p in bounded)
    # 선택 규칙: 정류장마다 (거리, ID) 순으로 가장 가까운 5개, 어느 한쪽이 고르면 남김
    chosen = set()
    for s in dense:
        others = sorted(
            ((haversine_m(s.coord, o.coord), o.stop_id) for o in dense if o is not s),
        )[:5]
        chosen |= {tuple(sorted((s.stop_id, oid))) for _, oid in others}
    assert {(p["a"], p["b"]) for p in bounded} == chosen
    # 1 m 직선이라 각 정류장은 가장 먼 쪽 이웃이 5칸 안: 모든 쌍의 간격이 5 m 이하
    assert max(p["distance_m"] for p in bounded) <= 5.1


def test_near_pairs_keeps_nearest_per_stop_hand_computed() -> None:
    # 북쪽으로 0, 10, 30, 70, 150 m
    line = [stop(n, at(m)) for n, m in zip("ABCDE", (0, 10, 30, 70, 150), strict=True)]
    one = {(p["a"], p["b"]) for p in near_pairs(line, radius_m=300, max_per_stop=1)}
    assert one == {("A", "B"), ("B", "C"), ("C", "D"), ("D", "E")}
    two = {(p["a"], p["b"]) for p in near_pairs(line, radius_m=300, max_per_stop=2)}
    # A:B,C  B:A,C  C:B,A  D:C,B  E:D,C  (먼 쌍 A-D, A-E, B-E는 빠짐)
    assert two == {
        ("A", "B"),
        ("A", "C"),
        ("B", "C"),
        ("B", "D"),
        ("C", "D"),
        ("C", "E"),
        ("D", "E"),
    }


@pytest.mark.parametrize("axis", ["north", "east"])
def test_near_pairs_finds_pairs_just_inside_radius_at_cell_edges(axis: str) -> None:
    # haversine 기준 299.9 m 떨어진 쌍을 칸 경계를 가로질러 촘촘히 옮겨 가며 확인한다.
    # 칸 높이가 반경보다 작으면 경계 바로 아래에 놓인 쌍이 두 칸 건너가 되어 빠진다.
    r_earth = 6_371_000.0
    deg = 299.9 / (r_earth * math.pi / 180)
    for i in range(4000):
        lat0 = BASE_LAT + i * 1e-6
        a = stop("A", (lat0, BASE_LON))
        if axis == "north":
            b = stop("B", (lat0 + deg, BASE_LON))
        else:
            b = stop("B", (lat0, BASE_LON + deg / math.cos(math.radians(lat0)) + i * 1e-6))
            a = stop("A", (lat0, BASE_LON + i * 1e-6))
        d = haversine_m(a.coord, b.coord)
        assert d <= 300
        pairs = near_pairs([a, b], radius_m=300)
        assert [(p["a"], p["b"]) for p in pairs] == [("A", "B")], (i, d)


def test_danji_pattern() -> None:
    pat = re.compile(danji_pattern("가락마을", 7))
    assert pat.search("가락마을7,8단지")
    assert pat.search("종촌초등학교(가락마을6,7단지)")
    assert pat.search("가락마을7단지")
    assert not pat.search("가락마을17,18단지")
    assert not pat.search("가락마을8단지,가재마을4단지")
    assert not re.search(danji_pattern("가락마을", 1), "가락마을10,13단지")


# --- 스냅샷 → 노선망 → 대조 -------------------------------------------------------


def write_city(tmp_path: Path, city: str, routes: dict[str, list[dict]], meta=None) -> None:
    t = datetime(2026, 12, 5, tzinfo=UTC)
    route_items = [
        {"routeid": rid, "routeno": n, "routetp": "일반버스"} for n, rid in enumerate(routes, 1)
    ]
    write_snapshot(
        Snapshot(
            ROUTE_SERVICE, OP_ROUTES, city, {"cityCode": city}, len(route_items), route_items, t
        ),
        tmp_path,
    )
    for rid, items in routes.items():
        snap = Snapshot(ROUTE_SERVICE, OP_ROUTE_STOPS, city, {"routeId": rid}, len(items), items, t)
        write_snapshot(snap, tmp_path, rid)


def fixture_network(tmp_path: Path):
    write_city(
        tmp_path,
        "12",
        {
            "R1": [
                row("H", 1, "집앞", at(0)),
                row("M", 2, "중간", at(1500)),
                row("W", 3, "청사남측", at(3000)),
            ],
            "R2": [
                row("W", 1, "청사남측", at(3000)),
                row("M", 2, "중간", at(1500)),
                row("H", 3, "집앞", at(0)),
            ],
            "R0": [],  # 경유 정류소 0건
        },
    )
    write_city(
        tmp_path,
        "25",
        {
            "D1": [
                row("DH", 1, "집앞 맞은편", at(0, 40), updown=0),
                row("DW", 2, "청사남측", at(3000, 30), updown=0),
                row("DW2", 3, "청사남측", at(3000, 60), updown=1),
                row("DH2", 4, "집앞 맞은편", at(0, 60), updown=1),
            ]
        },
    )
    return build_network(tmp_path, ["12", "25"])


def test_build_network_counts_and_reconcile(tmp_path: Path) -> None:
    net = fixture_network(tmp_path)
    expected = net.expected_counts()
    assert expected["12"] == {
        "stops": 3,
        "route_directions": 2,
        "routes": 2,
        "lap_extension": 0,
        "stops_at": 6,
    }
    assert expected["25"]["route_directions"] == 2
    assert net.empty_routes == {"12": ["R0"]}
    assert net.raw_rows == {"12": 6, "25": 4}

    assert reconcile(net, expected) == []
    broken = {**expected, "12": {**expected["12"], "stops_at": 5}}
    problems = reconcile(net, broken)
    assert problems and "12 stops_at" in problems[0]


def test_build_network_missing_route_list(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        build_network(tmp_path, ["12"])


def test_places_anchor_by_name_and_widen_by_radius(tmp_path: Path) -> None:
    net = fixture_network(tmp_path)
    home = ComplexPlace("C1", "집앞 단지", "세종", (r"^집앞$",), city_codes=("12",))
    dest = Place("테스트청사", ("청사",), (r"청사남측",))
    places = {p.key: p for p in anchor_places(net, complexes=[home], destinations=[dest])}
    # 단지: 기준은 세종 'H' 하나, 반경 300 m 안의 대전 DH(40 m)·DH2(60 m)까지 NEAR
    assert places["C1"].anchors == ("H",)
    assert places["C1"].near == {
        "H": 0.0,
        "DH": pytest.approx(40, abs=2),
        "DH2": pytest.approx(60, abs=2),
    }
    assert set(places["테스트청사"].anchors) == {"W", "DW", "DW2"}

    rows = network_rows(net, list(places.values()), complexes=[home], destinations=[dest])
    assert [c["complex_id"] for c in rows["complexes"]] == ["C1"]
    assert {r["key"] for r in rows["place_near"]} == {"C1", "테스트청사"}
    assert {(p["a"], p["b"]) for p in rows["stop_near"]} == {
        ("DH", "DH2"),
        ("DH", "H"),
        ("DH2", "H"),
        ("DW", "DW2"),
        ("DW", "W"),
        ("DW2", "W"),
    }

    # 메모리 그래프로 같은 규칙 확인: 세종 R1(상행 순서)과 대전 상행 D1이 직행
    graph = InMemoryCommuteGraph(
        complex_stops={"C1": list(places["C1"].near)},
        destination_stops={"테스트청사": list(places["테스트청사"].near)},
        route_stops=net.route_stops(),
        complex_regions={"C1": "세종"},
    )
    opts = find_direct_options(
        {"C1": list(places["C1"].near)},
        list(places["테스트청사"].near),
        net.route_stops(),
        best_per_complex=False,
    )
    assert {(o.route_id, o.direction) for o in opts} == {
        ("R1", DIRECTION_WHOLE),
        ("D1", DIRECTION_UP),
    }
    gaz = PlaceGazetteer([dest])
    result = CommuteService(graph, destinations=gaz).recommend(
        QueryConditions(region="세종", commute_destination="청사 근처", wants_commute=True)
    )
    assert result.destination == "테스트청사"
    assert len(result.options) == 1


def test_unanchored_place_creates_no_node(tmp_path: Path) -> None:
    net = fixture_network(tmp_path)
    nowhere = ComplexPlace("C9", "없는 단지", "세종", (r"^없는정류장$",))
    places = anchor_places(net, complexes=[nowhere], destinations=[])
    rows = network_rows(net, places, complexes=[nowhere], destinations=[])
    assert rows["complexes"] == [] and rows["place_near"] == []


# --- 통근지 사전·서비스 ----------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("정부세종청사", "정부세종청사"),
        ("세종청사", "정부세종청사"),
        ("정부 세종 청사 근처", "정부세종청사"),
        ("KTX 오송역", "오송역"),
        ("대전역", "대전역"),
        ("서대전역", None),  # 다른 역
        ("정부대전청사", None),
        ("", None),
        ("판교", None),
    ],
)
def test_gazetteer_resolve(text: str, expected: str | None) -> None:
    assert DEFAULT_GAZETTEER.resolve(text) == expected


def test_gazetteer_rejects_duplicate_names() -> None:
    p = Place("A", (), ("x",))
    with pytest.raises(ValueError):
        PlaceGazetteer([p, p])


def small_graph() -> InMemoryCommuteGraph:
    return InMemoryCommuteGraph(
        complex_stops={"C1": ["S1"]},
        destination_stops={"정부세종청사": ["S3"]},
        route_stops=[
            RouteStop("R", DIRECTION_WHOLE, s, i) for i, s in enumerate(["S1", "S2", "S3"], 1)
        ],
        complex_regions={"C1": "세종"},
    )


def test_service_resolves_alias_to_graph_name() -> None:
    svc = CommuteService(small_graph(), destinations=DEFAULT_GAZETTEER)
    result = svc.recommend(QueryConditions(region="세종", commute_destination="세종청사"))
    assert result.destination == "정부세종청사"
    assert [(o.complex_id, o.board_seq, o.alight_seq) for o in result.options] == [("C1", 1, 3)]


def test_unknown_destination_is_needs_info_listing_known_places() -> None:
    svc = CommuteService(small_graph(), destinations=DEFAULT_GAZETTEER)
    with pytest.raises(UnknownDestinationError) as info:
        svc.recommend(QueryConditions(region="세종", commute_destination="판교 테크노밸리"))
    assert isinstance(info.value, ToolNeedsInfo)
    assert "정부세종청사" in info.value.user_message
    with pytest.raises(MissingDestinationError):
        svc.recommend(QueryConditions(region="세종", commute_destination=None))


def test_service_without_resolver_keeps_previous_behaviour() -> None:
    result = CommuteService(small_graph()).recommend(
        QueryConditions(region="세종", commute_destination="세종청사")
    )
    assert result.destination == "세종청사"
    assert result.options == ()


def test_tago_cypher_keeps_direction_and_city_scope() -> None:
    from housing_rag.analytics import commute_cypher as cq

    q = " ".join(cq.DIRECT_ROUTE_OPTIONS_QUERY.split())
    assert "<-[a:STOPS_AT]-(rd:RouteDirection)-[b:STOPS_AT]->(board:Stop)" in q
    assert "WHERE b.seq < a.seq" in q and "min(a.seq) AS alight_seq" in q
    # 정리 쿼리는 출처로 묶여 다른 출처 적재분을 지우지 않는다. 도시로 묶지 않는다: 도시 일부만
    # 지우면 도시 간 NEAR가 복구되지 않는다(노선망 전체 교체가 계약).
    for query in (
        cq.CLEAR_STOP_NEAR,
        cq.DELETE_STALE_STOPS,
        cq.DELETE_STALE_ROUTE_DIRECTIONS,
        cq.CLEAR_PLACE_NEAR,
    ):
        assert "$source" in query and "$cities" not in query


def test_loader_rejects_rows_outside_declared_cities() -> None:
    from housing_rag.analytics.commute_cypher import load_transit_network

    with pytest.raises(ValueError, match="25"):
        load_transit_network(
            None,  # 검증이 먼저라 드라이버를 쓰지 않는다
            cities=["12"],
            stops=[{"stop_id": "S", "cities": ["12", "25"]}],
            route_directions=[],
            route_stops=[],
            stop_near=[],
        )


@pytest.mark.parametrize("cities", [["12"], ["12", "25"], ["25", "33"]])
def test_cli_refuses_partial_city_load_before_touching_neo4j(
    cities: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import housing_rag.sources.commute_load as cl

    def boom(*a, **k):
        raise AssertionError("부분 적재 거부 전에 Neo4j 설정을 읽으면 안 됨")

    monkeypatch.setattr(cl, "neo4j_settings", boom)
    assert cl.main(["--cities", *cities]) == 2
    assert "일부 도시만 적재할 수 없습니다" in capsys.readouterr().out


def test_reconcile_checks_place_near_and_totals(tmp_path: Path) -> None:
    net = fixture_network(tmp_path)
    home = ComplexPlace("C1", "집앞 단지", "세종", (r"^집앞$",), city_codes=("12",))
    dest = Place("테스트청사", ("청사",), (r"청사남측",))
    gone = Place("대전쪽", (), (r"^없는정류장$",))  # 이번엔 기준 정류장 없음
    places = anchor_places(net, complexes=[home], destinations=[dest, gone])
    want = expected_place_near(places)
    assert want == {"complex:C1": 3, "destination:테스트청사": 3}
    good = {
        **net.expected_counts(),
        "*": {"stops": len(net.stops), "route_directions": len(net.lines), "stop_near": 6},
        "places": dict(want),
    }
    assert reconcile(net, good, expected_stop_near=6, places=places) == []

    # 다른 도시 쪽 NEAR를 잃은 단지 (리뷰 재현: 오송역 57 → 18)
    lost = {**good, "places": {**want, "complex:C1": 1}}
    assert any("complex:C1" in p for p in reconcile(net, lost, places=places))
    # 기준 정류장이 없어졌는데 옛 NEAR가 남은 장소 (리뷰 재현: 대전역)
    stale = {**good, "places": {**want, "destination:대전쪽": 4}}
    assert any("destination:대전쪽" in p for p in reconcile(net, stale, places=places))
    # 이번 노선망 밖 도시의 정류장·노선 방향이 남음
    extra = {**good, "*": {**good["*"], "stops": len(net.stops) + 2}}
    assert any("전체 stops" in p for p in reconcile(net, extra, places=places))
