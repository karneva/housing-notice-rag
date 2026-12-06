"""TAGO 스냅샷 → Neo4j 적재 통합 테스트 (작은 고정 그래프, docker compose의 Neo4j 필요).

실제 적재분과 섞이지 않게 도시 코드·ID·출처(source)에 임의 접두사를 붙이고, 끝나면 지운다.
적재는 출처의 노선망 전체 교체라, 실제 TAGO 출처의 정류장 사이 NEAR 수가 테스트 전후로 같은지도
확인한다(정리 범위가 출처로 묶여 있는지).
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from housing_rag.analytics.commute import (
    DIRECTION_DOWN,
    DIRECTION_UP,
    DIRECTION_WHOLE,
    Place,
    PlaceGazetteer,
    find_direct_options,
)
from housing_rag.analytics.commute_cypher import (
    TAGO_SOURCE,
    Neo4jCommuteRepository,
    list_direct_options,
    load_transit_network,
    option_labels,
    transit_counts,
)
from housing_rag.analytics.tools import CommuteService, UnknownDestinationError
from housing_rag.domain import QueryConditions
from housing_rag.sources.commute_load import (
    ComplexPlace,
    anchor_places,
    build_network,
    network_rows,
    reconcile,
)
from housing_rag.sources.tago import (
    OP_ROUTE_STOPS,
    OP_ROUTES,
    ROUTE_SERVICE,
    Snapshot,
    write_snapshot,
)

pytestmark = pytest.mark.integration


def at(north_m: float, east_m: float = 0.0) -> tuple[float, float]:
    return 36.50 + north_m / 111_320.0, 127.26 + east_m / 89_500.0


def stop_row(nodeid, order, name, coord, updown=None):
    r = {
        "nodeid": nodeid,
        "nodeord": order,
        "nodenm": name,
        "gpslati": coord[0],
        "gpslong": coord[1],
    }
    if updown is not None:
        r["updowncd"] = updown
    return r


def write_city(raw: Path, city: str, routes: dict[str, list[dict]], when: datetime) -> None:
    items = [
        {"routeid": rid, "routeno": f"{i}", "routetp": "일반버스"}
        for i, rid in enumerate(routes, 1)
    ]
    write_snapshot(
        Snapshot(ROUTE_SERVICE, OP_ROUTES, city, {"cityCode": city}, len(items), items, when), raw
    )
    for rid, rows in routes.items():
        write_snapshot(
            Snapshot(ROUTE_SERVICE, OP_ROUTE_STOPS, city, {"routeId": rid}, len(rows), rows, when),
            raw,
            rid,
        )


@pytest.fixture
def driver():
    neo4j = pytest.importorskip("neo4j")
    uri = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
    auth = (
        os.environ.get("NEO4J_USER", "neo4j"),
        os.environ.get("NEO4J_PASSWORD", "housing-dev-pw"),
    )
    drv = neo4j.GraphDatabase.driver(uri, auth=auth)
    try:
        drv.verify_connectivity()
    except Exception as exc:  # noqa: BLE001 - 연결 불가면 건너뛴다
        drv.close()
        pytest.skip(f"Neo4j에 연결할 수 없음: {exc}")
    yield drv
    drv.close()


def real_near_count(drv) -> int:
    with drv.session() as session:
        return session.run(
            "MATCH (a:Stop {source: $s})-[r:NEAR]->(:Stop) WHERE NOT a.stop_id STARTS WITH 'it' "
            "RETURN count(r) AS n",
            s=TAGO_SOURCE,
        ).single()["n"]


def test_tago_network_load_is_idempotent_reconciles_and_answers(driver, tmp_path: Path) -> None:
    p = f"it{uuid.uuid4().hex[:8]}"
    ca, cb = f"{p}a", f"{p}b"  # 가짜 도시 코드 두 개
    s = lambda name: f"{p}-{name}"  # noqa: E731
    t1 = datetime(2026, 12, 5, tzinfo=UTC)
    sejong_routes = {
        # 단방향 H → M → W
        s("R1"): [
            stop_row(s("H"), 1, "집앞", at(0)),
            stop_row(s("M"), 2, "중간", at(1500)),
            stop_row(s("W"), 3, "청사남측", at(3000)),
        ],
        # 순환 W → X → H → Y → W (집앞에서 청사로는 H(3) → W(5))
        s("R9"): [
            stop_row(s("W"), 1, "청사남측", at(3000)),
            stop_row(s("X"), 2, "x", at(2000, 2000)),
            stop_row(s("H"), 3, "집앞", at(0)),
            stop_row(s("Y"), 4, "y", at(1000, -2000)),
            stop_row(s("W"), 5, "청사남측", at(3000)),
        ],
    }
    write_city(tmp_path, ca, sejong_routes, t1)
    write_city(
        tmp_path,
        cb,
        {
            s("D1"): [
                stop_row(s("DH"), 1, "집앞 맞은편", at(0, 40), updown=0),
                stop_row(s("DW"), 2, "청사남측", at(3000, 30), updown=0),
                stop_row(s("DW2"), 3, "청사남측", at(3000, 60), updown=1),
                stop_row(s("DH2"), 4, "집앞 맞은편", at(0, 60), updown=1),
            ]
        },
        t1,
    )
    home = ComplexPlace(s("C1"), "집앞 단지", f"{p}세종", (r"^집앞$",), city_codes=(ca,))
    dest = Place(f"{p}청사", (f"{p}청사",), (r"청사남측",))
    far = Place(f"{p}맞은편", (f"{p}맞은편",), (r"^집앞 맞은편$",))  # cb 정류장만 기준
    gaz = PlaceGazetteer([dest])
    src = p  # 실제 'tago' 출처와 분리된 출처

    def load(cities):
        net = build_network(tmp_path, cities)
        places = anchor_places(net, complexes=[home], destinations=[dest, far])
        rows = network_rows(net, places, complexes=[home], destinations=[dest, far])
        load_transit_network(driver, **rows, source=src)
        return net, rows, places

    def counts(net, rows, places):
        actual = transit_counts(driver, net.cities, source=src)
        assert (
            reconcile(net, actual, expected_stop_near=len(rows["stop_near"]), places=places) == []
        )
        return actual

    def cross_city_near() -> int:
        with driver.session() as session:
            return session.run(
                "MATCH (a:Stop {source: $s})-[r:NEAR]-(b:Stop {source: $s}) "
                "WHERE a.stop_id < b.stop_id AND a.cities <> b.cities RETURN count(r) AS n",
                s=src,
            ).single()["n"]

    before_real = real_near_count(driver)
    try:
        net, rows, places = load([ca, cb])
        first = counts(net, rows, places)
        net, rows, places = load([ca, cb])  # 두 번 적재해도 같은 그래프
        actual = counts(net, rows, places)
        assert actual == first
        assert actual["places"] == {
            f"complex:{home.complex_id}": 3,  # H + 반경 안 cb 정류장 DH, DH2
            f"destination:{dest.name}": 3,
            f"destination:{far.name}": 3,  # DH, DH2 + 반경 안 ca 정류장 H
        }
        full_cross = cross_city_near()
        assert full_cross > 0
        assert actual[ca] == {
            "stops": 5,
            "route_directions": 2,
            "routes": 2,
            "lap_extension": 0,
            "stops_at": 8,
        }
        assert actual[cb]["route_directions"] == 2  # updowncd 0/1

        repo = Neo4jCommuteRepository(driver, timeout_s=5)
        svc = CommuteService(repo, destinations=gaz)
        result = svc.recommend(
            QueryConditions(region=f"{p}세종", commute_destination=f"{p}청사", wants_commute=True)
        )
        near = {pl.key: list(pl.near) for pl in places}
        expected_all = find_direct_options(
            {home.complex_id: near[home.complex_id]},
            near[dest.name],
            net.route_stops(),
            best_per_complex=False,
        )
        # 메모리 기준 구현과 같은 최선 후보 (정류장 수 최소: R1 H(1)→W(3), D1 상행 DH(1)→DW(2))
        assert list(result.options) == find_direct_options(
            {home.complex_id: near[home.complex_id]}, near[dest.name], net.route_stops()
        )
        assert (result.options[0].route_id, result.options[0].direction) == (s("D1"), DIRECTION_UP)

        listed = list_direct_options(driver, dest.name, [home.complex_id], limit=10)
        assert sorted(listed, key=repr) == sorted(expected_all, key=repr)
        assert {(o.route_id, o.direction) for o in listed} == {
            (s("D1"), DIRECTION_UP),
            (s("R1"), DIRECTION_WHOLE),
            (s("R9"), "순환"),
        }
        assert all(o.direction != DIRECTION_DOWN for o in listed)  # 하행은 청사 → 집 방향
        routes, stop_names = option_labels(driver, listed)
        assert routes[s("R1")]["route_no"] == "1"
        assert stop_names[s("H")] == "집앞"
        # 카드 요약용 이름은 경로 쿼리(DIRECT_ROUTE_QUERY·DIRECT_ROUTE_OPTIONS_QUERY)가 함께
        # 돌려준다. 별칭(AS ...)이 틀리면 None이 되어 카드가 TAGO ID로 돌아간다.
        for o in [*result.options, *listed]:
            assert o.route_no == routes[o.route_id]["route_no"]
            assert o.board_stop_name == stop_names[o.board_stop_id]
            assert o.alight_stop_name == stop_names[o.alight_stop_id]
        r1 = next(o for o in listed if o.route_id == s("R1"))
        assert (r1.route_no, r1.board_stop_name) == ("1", "집앞")
        best = result.options[0]  # DIRECT_ROUTE_QUERY 경로 (CommuteService.recommend)
        assert best.route_no is not None and best.board_stop_name is not None
        assert best.alight_stop_name is not None
        # 단지 이름도 두 경로 쿼리가 함께 돌려준다(답변 근거 글이 ID 대신 이름을 쓴다)
        assert {o.complex_name for o in [*result.options, *listed]} == {"집앞 단지"}
        # 후보가 없을 때 밝히는 '찾아본 단지 수' (이 지역 단지는 하나)
        assert repo.count_complexes(region=f"{p}세종") == 1
        assert repo.count_complexes(region=f"{p}없는지역") == 0

        with pytest.raises(UnknownDestinationError):
            svc.recommend(QueryConditions(region=f"{p}세종", commute_destination="판교"))

        # 다음 날 스냅샷에서 R1이 사라짐 → 그 노선 방향은 지우고, 대조는 여전히 맞는다
        t2 = datetime(2026, 12, 6, tzinfo=UTC)
        write_city(tmp_path, ca, {s("R9"): sejong_routes[s("R9")]}, t2)
        net, rows, places = load([ca, cb])
        actual = counts(net, rows, places)
        assert actual[ca]["routes"] == 1
        with driver.session() as session:
            gone = session.run(
                "MATCH (rd:RouteDirection {route_id: $r}) RETURN count(rd) AS n", r=s("R1")
            ).single()["n"]
            m_left = session.run(
                "MATCH (n:Stop {stop_id: $m}) RETURN count(n) AS n", m=s("M")
            ).single()["n"]
        assert gone == 0
        assert m_left == 0  # 어느 노선에도 없는 정류장도 지운다
        assert cross_city_near() == full_cross

        # 한 도시만 넘기면 노선망이 그 도시로 통째 바뀐다: 빠진 도시의 정류장, 그 정류장에 닿던
        # 도시 간 NEAR·장소 NEAR, 기준 정류장을 잃은 장소의 NEAR가 하나도 남지 않고, 대조가
        # 장소별 NEAR까지 계산값과 맞는다(일부만 지우고 일부가 남는 상태가 없다).
        net, rows, places = load([ca])
        actual = counts(net, rows, places)
        assert actual["*"]["stops"] == len(net.stops)
        assert cross_city_near() == 0
        assert actual["places"] == {
            f"complex:{home.complex_id}": 1,
            f"destination:{dest.name}": 1,
        }
        # 전체를 다시 적재하면 도시 간 NEAR·장소 NEAR가 처음과 같이 돌아온다
        net, rows, places = load([ca, cb])
        actual = counts(net, rows, places)
        assert cross_city_near() == full_cross
        assert actual["places"] == first["places"]

        assert real_near_count(driver) == before_real  # 실제 도시 적재분은 건드리지 않음
    finally:
        with driver.session() as session:
            session.run(
                "MATCH (n) WHERE coalesce(n.complex_id, n.stop_id, n.name, n.route_id, '') "
                "STARTS WITH $p DETACH DELETE n",
                p=p,
            ).consume()
