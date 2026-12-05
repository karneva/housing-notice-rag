"""commute_cypher.load_transit_network 입력 검사와 식별자 유일성 (단위 + Neo4j 통합)."""

from __future__ import annotations

import os
import uuid

import pytest

from housing_rag.analytics import commute_cypher as cq
from housing_rag.domain import RouteStop


def _stop(stop_id: str = "S1", cities=("12",)) -> dict:
    return {
        "stop_id": stop_id,
        "name": stop_id,
        "lat": 36.5,
        "lon": 127.2,
        "node_no": "1",
        "cities": list(cities) if isinstance(cities, tuple) else cities,
    }


def _route(route_id: str = "R1", direction: str = "상행", **extra) -> dict:
    row = {
        "route_id": route_id,
        "direction": direction,
        "route_no": "1",
        "route_type": "간선",
        "city_code": "12",
        "shape": "line",
        "start_name": "a",
        "end_name": "b",
        "lap_extension": 0,
    }
    row.update(extra)
    return row


def _load(driver, *, cities=("12",), stops=None, routes=None, route_stops=(), source="t"):
    cq.load_transit_network(
        driver,
        cities=list(cities) if isinstance(cities, tuple) else cities,
        stops=[_stop()] if stops is None else stops,
        route_directions=[_route()] if routes is None else routes,
        route_stops=list(route_stops),
        stop_near=[],
        source=source,
    )


class _Untouchable:
    """검증이 먼저라 드라이버를 쓰면 안 된다."""

    def session(self, **_kwargs):  # pragma: no cover - 불리면 실패
        raise AssertionError("검증 전에 드라이버를 썼다")


@pytest.mark.parametrize(
    ("routes", "match"),
    [
        ([_route(city_code=None)], "city_code가 없음"),
        ([{k: v for k, v in _route().items() if k != "city_code"}], "city_code가 없음"),
        ([_route(city_code="")], "city_code가 없음"),
        ([_route(city_code=12)], "city_code가 없음"),  # 숫자 코드는 문자열이 아니다
        ([_route(), _route()], "중복"),
        ([_route(route_id=None)], "route_id"),
        ([_route(city_code="25")], "25"),
    ],
    ids=["none", "missing", "empty", "int", "dup", "no-route-id", "stray"],
)
def test_route_direction_city_code_problems_are_value_errors(routes, match) -> None:
    with pytest.raises(ValueError, match=match):
        _load(_Untouchable(), routes=routes)


@pytest.mark.parametrize(
    ("stops", "match"),
    [
        ([_stop(cities=None)], "cities"),
        ([{k: v for k, v in _stop().items() if k != "cities"}], "cities"),
        ([_stop(cities=[])], "cities"),
        ([_stop(cities="12")], "cities"),  # 문자열은 목록이 아니다 ('1','2'로 쪼개지 않는다)
        ([_stop(cities=["12", None])], "도시 코드"),
        ([_stop(), _stop()], "중복"),
        ([_stop(stop_id=None)], "stop_id"),
        ([_stop(cities=["12", "25"])], "25"),
    ],
    ids=["none", "missing", "empty", "str", "none-item", "dup", "no-stop-id", "stray"],
)
def test_stop_city_problems_are_value_errors(stops, match) -> None:
    with pytest.raises(ValueError, match=match):
        _load(_Untouchable(), stops=stops)


@pytest.mark.parametrize("cities", [[None], ["12", None], [""], "12"])
def test_declared_cities_must_be_code_strings(cities) -> None:
    with pytest.raises(ValueError, match="cities"):
        _load(_Untouchable(), cities=cities)


class _Tx:
    def __init__(self, clashes: dict[str, list[dict]]):
        self.clashes = clashes
        self.queries: list[str] = []

    def run(self, query, params=None):
        self.queries.append(query)
        return iter(self.clashes.get(query, []))


class _Session:
    def __init__(self, tx):
        self.tx = tx

    def run(self, _query):
        class _R:
            def consume(self):
                return None

        return _R()

    def execute_write(self, fn):
        return fn(self.tx)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None


class _Driver:
    def __init__(self, tx):
        self.tx = tx

    def session(self, **_kwargs):
        return _Session(self.tx)


@pytest.mark.parametrize("query", [cq.FOREIGN_STOPS_QUERY, cq.FOREIGN_ROUTE_DIRECTIONS_QUERY])
def test_keys_owned_by_another_source_are_refused_before_any_write(query) -> None:
    tx = _Tx({query: [{"id": "S1", "source": "other"}]})
    with pytest.raises(ValueError, match="다른 출처"):
        _load(_Driver(tx))
    # 겹침 검사 뒤에는 어떤 MERGE도 돌지 않았다
    assert not any("MERGE" in q for q in tx.queries)


def test_valid_rows_reach_the_write_transaction() -> None:
    tx = _Tx({})
    _load(_Driver(tx), route_stops=[RouteStop("R1", "상행", "S1", 1)])
    assert tx.queries[:2] == [cq.FOREIGN_STOPS_QUERY, cq.FOREIGN_ROUTE_DIRECTIONS_QUERY]
    assert cq.LOAD_STOP_NODES in tx.queries and cq.LOAD_ROUTE_STOPS in tx.queries


def test_uniqueness_contract_is_documented_and_backed_by_constraints() -> None:
    doc = cq.__doc__ or ""
    assert "식별자 유일성" in doc and "출처끼리도" in doc
    schema = " ".join(cq.SCHEMA_QUERIES)
    assert "REQUIRE n.stop_id IS UNIQUE" in schema
    assert "REQUIRE (n.route_id, n.direction) IS UNIQUE" in schema


# ---------------------------------------------------------------------------
# 통합: 실제 Neo4j에서 다른 출처의 키를 만나면 트랜잭션 전체가 취소된다
# ---------------------------------------------------------------------------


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


@pytest.mark.integration
def test_cross_source_key_clash_rolls_back_whole_load(driver) -> None:
    p = f"itv{uuid.uuid4().hex[:8]}"
    src_a, src_b = f"{p}-a", f"{p}-b"
    try:
        _load(
            driver,
            stops=[_stop(p + "S1")],
            routes=[_route(p + "R1")],
            route_stops=[RouteStop(p + "R1", "상행", p + "S1", 1)],
            source=src_a,
        )
        with pytest.raises(ValueError, match=src_a):
            _load(
                driver,
                stops=[_stop(p + "S1"), _stop(p + "S2")],
                routes=[_route(p + "R2")],
                source=src_b,
            )
        with driver.session() as session:
            owner = session.run(
                "MATCH (s:Stop {stop_id: $id}) RETURN s.source AS src", id=p + "S1"
            ).single()["src"]
            leaked = session.run(
                "MATCH (n) WHERE n.source = $s RETURN count(n) AS n", s=src_b
            ).single()["n"]
        assert owner == src_a  # 남의 노드를 넘겨받지 않았다
        assert leaked == 0  # 취소된 적재의 노드가 남지 않았다
    finally:
        with driver.session() as session:
            session.run(
                "MATCH (n) WHERE coalesce(n.stop_id, n.route_id, '') STARTS WITH $p "
                "DETACH DELETE n",
                p=p,
            ).consume()
