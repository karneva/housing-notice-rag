import os
import re
import socket
import time
import uuid

import pytest
from neo4j.exceptions import ServiceUnavailable, SessionExpired

from housing_rag.analytics.commute import StopOrderUnavailable, find_direct_options
from housing_rag.analytics.commute_cypher import (
    DIRECT_ROUTE_QUERY,
    STOP_ORDER_AVAILABLE_QUERY,
    CommuteTimeout,
    CommuteUnavailable,
    Neo4jCommuteRepository,
    connect_commute_driver,
    driver_options,
    load_commute_graph,
)
from housing_rag.domain import CommuteOption, RouteStop


def test_cypher_enforces_order_on_the_same_route_direction():
    q = " ".join(DIRECT_ROUTE_QUERY.split())
    # 승차·하차 관계가 같은 rd 변수에 붙어 있어야 반대 방향이 섞이지 않는다
    assert "<-[a:STOPS_AT]-(rd:RouteDirection)-[b:STOPS_AT]->(board:Stop)" in q
    assert "WHERE b.seq < a.seq" in q
    assert "board <> alight" in q
    assert "min(a.seq) AS alight_seq" in q  # 승차 지점마다 가장 가까운 뒤쪽 하차
    assert set(re.findall(r"\$(\w+)", q)) == {"destination", "region", "complex_ids"}


class FakeTx:
    """쿼리 문자열별로 돌려줄 레코드를 정해 둔 가짜 트랜잭션."""

    def __init__(self, results=None, error=None):
        self.results = results or {}
        self.error = error
        self.calls = []

    def run(self, query, params):
        self.calls.append((query, params))
        if self.error is not None:
            raise self.error
        return iter(self.results.get(query, []))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


class FakeSession:
    def __init__(self, tx=None, error=None):
        self.tx = tx or FakeTx()
        self.error = error
        self.tx_timeout = None
        self.used_managed_retry = False

    def begin_transaction(self, timeout=None, metadata=None):
        self.tx_timeout = timeout
        if self.error is not None:
            raise self.error
        return self.tx

    def execute_read(self, fn, *args, **kwargs):  # 재시도하는 관리형 트랜잭션: 쓰면 안 됨
        self.used_managed_retry = True
        return fn(self.tx, *args, **kwargs)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


class FakeDriver:
    def __init__(self, session):
        self.session_obj = session
        self.session_kwargs = None

    def session(self, **kwargs):
        self.session_kwargs = kwargs
        return self.session_obj


class FakeNeo4jError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


RECORD = {
    "complex_id": "C1",
    "route_id": "R1",
    "direction": "상행",
    "board_stop_id": "S2",
    "alight_stop_id": "S4",
    "board_seq": 2,
    "alight_seq": 4,
}


def test_repository_maps_records_and_sets_transaction_timeout():
    tx = FakeTx({DIRECT_ROUTE_QUERY: [RECORD]})
    session = FakeSession(tx=tx)
    driver = FakeDriver(session)
    repo = Neo4jCommuteRepository(driver, timeout_s=1.5)

    opts = repo.find_direct_options("정부세종청사", region="세종")

    assert opts == [CommuteOption("C1", "R1", "상행", "S2", "S4", 2, 4, "route")]
    assert session.tx_timeout == 1.5  # 서버 트랜잭션 타임아웃
    assert not session.used_managed_retry  # 재시도하는 execute_read를 쓰지 않는다
    assert driver.session_kwargs["default_access_mode"] == "READ"
    assert tx.calls[0][1] == {"destination": "정부세종청사", "region": "세종", "complex_ids": None}
    assert len(tx.calls) == 1  # 결과가 있으면 순서 데이터 확인 쿼리는 필요 없다


def test_repository_reads_complex_name_but_compares_without_it():
    named = {**RECORD, "complex_name": "가락마을6단지 중흥S-클래스 프라디움", "route_no": 52}
    tx = FakeTx({DIRECT_ROUTE_QUERY: [named]})
    repo = Neo4jCommuteRepository(FakeDriver(FakeSession(tx=tx)), timeout_s=1)
    (opt,) = repo.find_direct_options("정부세종청사")
    assert opt.complex_name == "가락마을6단지 중흥S-클래스 프라디움"
    assert opt.route_no == "52"
    # 이름은 경로의 정체성이 아니다: 이름 없는 기준 구현 결과와 같은 후보로 본다
    assert opt == CommuteOption("C1", "R1", "상행", "S2", "S4", 2, 4, "route")
    # 이름이 없거나 빈 값이면 None
    (bare,) = Neo4jCommuteRepository(
        FakeDriver(FakeSession(tx=FakeTx({DIRECT_ROUTE_QUERY: [{**RECORD, "complex_name": " "}]}))),
        timeout_s=1,
    ).find_direct_options("정부세종청사")
    assert bare.complex_name is None


def test_route_queries_return_complex_name():
    from housing_rag.analytics.commute_cypher import DIRECT_ROUTE_OPTIONS_QUERY

    for query in (DIRECT_ROUTE_QUERY, DIRECT_ROUTE_OPTIONS_QUERY):
        assert "c.name AS complex_name" in query


def test_count_complexes_reads_region_scope_and_swallows_errors():
    from housing_rag.analytics.commute_cypher import COMPLEX_COUNT_QUERY

    tx = FakeTx({COMPLEX_COUNT_QUERY: [{"complexes": 5}]})
    repo = Neo4jCommuteRepository(FakeDriver(FakeSession(tx=tx)), timeout_s=1)
    assert repo.count_complexes(region="세종") == 5
    assert tx.calls[0] == (COMPLEX_COUNT_QUERY, {"region": "세종", "complex_ids": None})
    err = FakeNeo4jError("Neo.ClientError.Statement.SyntaxError")
    failing = Neo4jCommuteRepository(FakeDriver(FakeSession(tx=FakeTx(error=err))), timeout_s=1)
    assert failing.count_complexes(region="세종") is None


def test_count_query_counts_only_complexes_with_nearby_stops():
    from housing_rag.analytics.commute_cypher import COMPLEX_COUNT_QUERY

    q = " ".join(COMPLEX_COUNT_QUERY.split())
    # 안내 문구가 '통근 노선 자료가 있는 단지 N곳'이라 정류장(NEAR)이 없는 단지는 세지 않는다
    assert "MATCH (c:Complex)-[:NEAR]->(:Stop)" in q
    assert "count(DISTINCT c)" in q
    assert set(re.findall(r"\$(\w+)", q)) == {"region", "complex_ids"}


def test_counted_lookup_counts_in_the_same_transaction_only_when_empty():
    from housing_rag.analytics.commute_cypher import COMPLEX_COUNT_QUERY

    tx = FakeTx(
        {
            STOP_ORDER_AVAILABLE_QUERY: [{"available": 1}],
            COMPLEX_COUNT_QUERY: [{"complexes": 5}],
        }
    )
    session = FakeSession(tx=tx)
    repo = Neo4jCommuteRepository(FakeDriver(session), timeout_s=1)
    assert repo.find_direct_options_counted("정부세종청사", region="세종") == ([], 5)
    # 직행·순서 확인·단지 수가 한 트랜잭션(같은 서버 제한 시간) 안에서 돈다
    assert [c[0] for c in tx.calls] == [
        DIRECT_ROUTE_QUERY,
        STOP_ORDER_AVAILABLE_QUERY,
        COMPLEX_COUNT_QUERY,
    ]
    assert tx.calls[2][1] == {"region": "세종", "complex_ids": None}
    # 후보가 있으면 세지 않는다
    found = FakeTx({DIRECT_ROUTE_QUERY: [RECORD]})
    repo = Neo4jCommuteRepository(FakeDriver(FakeSession(tx=found)), timeout_s=1)
    options, checked = repo.find_direct_options_counted("정부세종청사")
    assert len(options) == 1 and checked is None and len(found.calls) == 1


def test_counted_lookup_keeps_the_empty_result_when_only_counting_fails():
    from housing_rag.analytics.commute_cypher import COMPLEX_COUNT_QUERY

    class CountFails(FakeTx):
        def run(self, query, params):
            if query == COMPLEX_COUNT_QUERY:
                raise FakeNeo4jError(
                    "Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration"
                )
            return super().run(query, params)

    tx = CountFails({STOP_ORDER_AVAILABLE_QUERY: [{"available": 1}]})
    repo = Neo4jCommuteRepository(FakeDriver(FakeSession(tx=tx)), timeout_s=1)
    # 단지 수 세기는 안내용 보조 조회: 시간 초과여도 '결과 없음'은 일시 실패로 바뀌지 않는다
    assert repo.find_direct_options_counted("정부세종청사", region="세종") == ([], None)
    assert repo.find_direct_options("정부세종청사", region="세종") == []


def test_server_transaction_timeout_becomes_commute_timeout():
    err = FakeNeo4jError("Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration")
    repo = Neo4jCommuteRepository(FakeDriver(FakeSession(tx=FakeTx(error=err))), timeout_s=0.5)
    with pytest.raises(CommuteTimeout) as exc:
        repo.find_direct_options("정부세종청사")
    assert exc.value.__cause__ is err
    assert "0.5" in str(exc.value)


@pytest.mark.parametrize("error", [ServiceUnavailable("down"), SessionExpired("gone")])
def test_connection_failure_becomes_commute_unavailable(error):
    repo = Neo4jCommuteRepository(FakeDriver(FakeSession(error=error)), timeout_s=0.5)
    with pytest.raises(CommuteUnavailable) as exc:
        repo.find_direct_options("정부세종청사")
    assert exc.value.__cause__ is error
    assert isinstance(exc.value, CommuteTimeout)  # 에이전트는 타임아웃과 같이 다룬다


def test_other_errors_are_not_disguised_as_timeout():
    err = FakeNeo4jError("Neo.ClientError.Statement.SyntaxError")
    repo = Neo4jCommuteRepository(FakeDriver(FakeSession(tx=FakeTx(error=err))), timeout_s=0.5)
    with pytest.raises(FakeNeo4jError):
        repo.find_direct_options("정부세종청사")


def test_no_stop_order_data_raises_stop_order_unavailable():
    # 직행 후보도 없고, 범위 안 단지 정류장에 STOPS_AT도 없음 → 순서 데이터 없음
    tx = FakeTx({DIRECT_ROUTE_QUERY: [], STOP_ORDER_AVAILABLE_QUERY: []})
    repo = Neo4jCommuteRepository(FakeDriver(FakeSession(tx=tx)), timeout_s=1)
    with pytest.raises(StopOrderUnavailable):
        repo.find_direct_options("정부세종청사", region="세종")
    assert tx.calls[1] == (
        STOP_ORDER_AVAILABLE_QUERY,
        {"destination": "정부세종청사", "region": "세종", "complex_ids": None},
    )


def test_no_direct_route_with_stop_order_data_returns_empty():
    tx = FakeTx({DIRECT_ROUTE_QUERY: [], STOP_ORDER_AVAILABLE_QUERY: [{"available": 1}]})
    repo = Neo4jCommuteRepository(FakeDriver(FakeSession(tx=tx)), timeout_s=1)
    assert repo.find_direct_options("정부세종청사", region="세종") == []


def test_non_positive_timeout_rejected():
    with pytest.raises(ValueError):
        Neo4jCommuteRepository(FakeDriver(FakeSession()), timeout_s=0)


def test_driver_options_bound_connection_and_disable_retry():
    assert driver_options(1.5) == {
        "connection_timeout": 1.5,
        "connection_acquisition_timeout": 1.5,
        "max_transaction_retry_time": 0.0,
    }


def _free_local_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_unreachable_server_fails_within_timeout():
    # 실제 드라이버로 아무도 듣지 않는 로컬 포트에 연결 → 재시도 없이 timeout_s 안에 실패.
    # (예전 구현: 관리형 재시도로 30초 넘게 걸린 뒤 ServiceUnavailable)
    timeout_s = 1.0
    driver = connect_commute_driver(
        f"bolt://127.0.0.1:{_free_local_port()}", ("neo4j", "x"), timeout_s
    )
    try:
        repo = Neo4jCommuteRepository(driver, timeout_s=timeout_s)
        started = time.monotonic()
        with pytest.raises(CommuteUnavailable):
            repo.find_direct_options("정부세종청사")
        assert time.monotonic() - started <= timeout_s + 1.5
    finally:
        driver.close()


# ---------------------------------------------------------------------------
# 통합: 순환 노선 픽스처를 실제 Neo4j에 넣고 메모리 구현과 같은 답인지 확인
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_neo4j_circular_route_fixture():
    neo4j = pytest.importorskip("neo4j")
    uri = os.environ.get("NEO4J_URI", "bolt://localhost:7687")
    auth = (
        os.environ.get("NEO4J_USER", "neo4j"),
        os.environ.get("NEO4J_PASSWORD", "housing-dev-pw"),
    )
    driver = neo4j.GraphDatabase.driver(uri, auth=auth)
    try:
        driver.verify_connectivity()
    except Exception as exc:  # noqa: BLE001 - 연결 불가면 건너뛴다
        driver.close()
        pytest.skip(f"Neo4j에 연결할 수 없음: {exc}")

    p = f"it-{uuid.uuid4().hex[:8]}-"  # 다른 데이터와 섞이지 않게 ID 접두사
    H, W, X, Y, Z, A = (p + s for s in "HWXYZA")
    route_stops = [
        # 순환: H(1) W(2) X(3) H(4) Y(5) Z(6) W(7)
        *(RouteStop(p + "R9", "순환", s, i) for i, s in enumerate([H, W, X, H, Y, Z, W], 1)),
        # 같은 노선 두 방향: 상행 A→X→W (A 승차 2정거장), 하행 W→X→A (역방향)
        *(RouteStop(p + "R1", "상행", s, i) for i, s in enumerate([A, X, W], 1)),
        *(RouteStop(p + "R1", "하행", s, i) for i, s in enumerate([W, X, A], 1)),
    ]
    complex_stops = {p + "C1": [H], p + "C2": [A], p + "C3": [Z]}
    destination = p + "청사"
    try:
        load_commute_graph(
            driver,
            complex_regions={cid: "세종" for cid in complex_stops},
            complex_stops=complex_stops,
            destination_stops={destination: [W]},
            route_stops=route_stops,
        )
        load_commute_graph(  # 다시 적재해도 중복이 생기지 않는다 (MERGE)
            driver,
            complex_regions={cid: "세종" for cid in complex_stops},
            complex_stops=complex_stops,
            destination_stops={destination: [W]},
            route_stops=route_stops,
        )
        repo = Neo4jCommuteRepository(driver, timeout_s=5)
        got = repo.find_direct_options(destination, region="세종")

        expected = find_direct_options(complex_stops, [W], route_stops)
        assert got == expected
        # 손계산: C1 H@1→W@2 (1정거장), C3 Z@6→W@7 (1정거장), C2 상행 A@1→W@3 (2정거장)
        assert [
            (o.complex_id, o.route_id, o.direction, o.board_seq, o.alight_seq) for o in got
        ] == [
            (p + "C1", p + "R9", "순환", 1, 2),
            (p + "C3", p + "R9", "순환", 6, 7),
            (p + "C2", p + "R1", "상행", 1, 3),
        ]

        def count(pattern):
            with driver.session() as session:
                return session.run(
                    f"MATCH {pattern} WHERE coalesce(x.complex_id, x.name, x.route_id) "
                    "STARTS WITH $p RETURN count(*) AS n",
                    p=p,
                ).single()["n"]

        # 두 번 적재한 뒤에도 관계 수가 한 번 적재한 것과 같다 (MERGE 멱등성)
        # STOPS_AT: 순환 7 + 상행 3 + 하행 3 = 13, NEAR: 단지 3 + 통근지 1 = 4
        assert count("(x:RouteDirection)-[:STOPS_AT]->()") == 13
        assert count("(x)-[:NEAR]->(:Stop)") == 4

        # 상행 순서를 W→X→A로 바꿔 다시 적재: 옛 seq가 남지 않고 통째로 교체된다.
        reordered = [
            r for r in route_stops if not (r.route_id == p + "R1" and r.direction == "상행")
        ] + [RouteStop(p + "R1", "상행", s, i) for i, s in enumerate([W, X, A], 1)]
        load_commute_graph(
            driver,
            complex_regions={cid: "세종" for cid in complex_stops},
            complex_stops=complex_stops,
            destination_stops={destination: [W]},
            route_stops=reordered,
        )
        assert count("(x:RouteDirection)-[:STOPS_AT]->()") == 13
        got = repo.find_direct_options(destination, region="세종")
        assert got == find_direct_options(complex_stops, [W], reordered)
        # 이제 C2(A)는 상행·하행 모두 A가 W보다 뒤라 직행 없음
        assert [o.complex_id for o in got] == [p + "C1", p + "C3"]

        # 노선 순서 데이터가 없는 지역 → 직선거리 대체 신호
        load_commute_graph(
            driver,
            complex_regions={p + "C4": p + "대전"},
            complex_stops={p + "C4": [p + "Q"]},
            destination_stops={},
            route_stops=[],
        )
        with pytest.raises(StopOrderUnavailable):
            repo.find_direct_options(destination, region=p + "대전")
    finally:
        with driver.session() as session:
            session.run(
                "MATCH (n) WHERE coalesce(n.complex_id, n.stop_id, n.name, n.route_id, '') "
                "STARTS WITH $p DETACH DELETE n",
                p=p,
            ).consume()
        driver.close()
