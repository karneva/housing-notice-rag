"""통근 직행 경로의 Neo4j 모델과 Cypher (면접 핵심 코드: 경로 검색 Cypher).

그래프 모델
    (:Complex {complex_id, region})-[:NEAR]->(:Stop {stop_id})
    (:RouteDirection {route_id, direction})-[:STOPS_AT {seq}]->(:Stop)
    (:Destination {name})-[:NEAR]->(:Stop)

직행 경로 패턴
    (:Complex)-[:NEAR]->(board:Stop)<-[b:STOPS_AT]-(rd:RouteDirection)-[a:STOPS_AT]->(alight:Stop)<-[:NEAR]-(:Destination)

- 노선을 "방향별" 노드(RouteDirection)로 둬서, 같은 rd에 속한 두 STOPS_AT만 짝지으면
  반대 방향이 섞이지 않는다.
- 순환 노선의 중복 정류장은 같은 (rd, stop) 사이에 seq가 다른 STOPS_AT 관계가 여러 개
  있는 것으로 표현한다. 정류장 노드가 아니라 **관계의 seq**로 방문 순서를 구분한다.
- b.seq < a.seq 조건으로 승차가 하차보다 노선 순서상 앞서는지 확인한다.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from neo4j import READ_ACCESS, GraphDatabase
from neo4j.exceptions import ServiceUnavailable, SessionExpired

from housing_rag.analytics.commute import StopOrderUnavailable
from housing_rag.domain import CommuteOption, RouteStop

# 승차 지점(b)마다 그 뒤 가장 가까운 하차 지점(min(a.seq))을 구하고,
# 단지마다 거치는 정류장 수가 가장 적은 후보 하나를 고른다.
# 정렬 기준은 commute.find_direct_options(best_per_complex=True)와 같다.
DIRECT_ROUTE_QUERY = """
MATCH (dest:Destination {name: $destination})-[:NEAR]->(alight:Stop)
      <-[a:STOPS_AT]-(rd:RouteDirection)-[b:STOPS_AT]->(board:Stop)<-[:NEAR]-(c:Complex)
WHERE b.seq < a.seq
  AND board <> alight
  AND ($region IS NULL OR c.region = $region)
  AND ($complex_ids IS NULL OR c.complex_id IN $complex_ids)
WITH c, rd, board, b.seq AS board_seq, min(a.seq) AS alight_seq
MATCH (rd)-[:STOPS_AT {seq: alight_seq}]->(alight:Stop)
WITH c, rd, board, board_seq, alight, alight_seq
ORDER BY alight_seq - board_seq, rd.route_id, rd.direction, board_seq
WITH c, collect({
    route_id: rd.route_id,
    direction: rd.direction,
    board_stop_id: board.stop_id,
    alight_stop_id: alight.stop_id,
    board_seq: board_seq,
    alight_seq: alight_seq
})[0] AS best
RETURN c.complex_id AS complex_id,
       best.route_id AS route_id,
       best.direction AS direction,
       best.board_stop_id AS board_stop_id,
       best.alight_stop_id AS alight_stop_id,
       best.board_seq AS board_seq,
       best.alight_seq AS alight_seq
ORDER BY alight_seq - board_seq, complex_id
"""

# 직행 후보가 없을 때, "노선이 없어서"인지 "정류장 순서 데이터가 없어서"인지 가른다.
# 범위(지역) 안 단지 근처 정류장에 STOPS_AT이 하나도 없으면 순서 데이터가 없는 것으로 본다.
STOP_ORDER_AVAILABLE_QUERY = """
MATCH (c:Complex)-[:NEAR]->(:Stop)<-[:STOPS_AT]-(:RouteDirection)
WHERE ($region IS NULL OR c.region = $region)
  AND ($complex_ids IS NULL OR c.complex_id IN $complex_ids)
RETURN 1 AS available
LIMIT 1
"""

SCHEMA_QUERIES: tuple[str, ...] = (
    "CREATE CONSTRAINT complex_id IF NOT EXISTS FOR (n:Complex) REQUIRE n.complex_id IS UNIQUE",
    "CREATE CONSTRAINT stop_id IF NOT EXISTS FOR (n:Stop) REQUIRE n.stop_id IS UNIQUE",
    "CREATE CONSTRAINT destination_name IF NOT EXISTS FOR (n:Destination) REQUIRE n.name IS UNIQUE",
    "CREATE CONSTRAINT route_direction IF NOT EXISTS "
    "FOR (n:RouteDirection) REQUIRE (n.route_id, n.direction) IS UNIQUE",
)

# 적재 쿼리: 모두 MERGE라 같은 데이터를 다시 넣어도 중복되지 않는다.
# 노선 정류장 순서는 (노선, 방향) 단위로 통째로 바꾼다: 같은 트랜잭션에서 기존 STOPS_AT을
# 지우고(CLEAR_ROUTE_STOPS) 다시 만든다. 지우지 않으면 순서가 바뀐 노선에 옛 seq가 남는다.
LOAD_COMPLEX_STOPS = """
UNWIND $rows AS row
MERGE (c:Complex {complex_id: row.complex_id})
SET c.region = row.region
MERGE (s:Stop {stop_id: row.stop_id})
MERGE (c)-[:NEAR]->(s)
"""

LOAD_DESTINATION_STOPS = """
UNWIND $rows AS row
MERGE (d:Destination {name: row.name})
MERGE (s:Stop {stop_id: row.stop_id})
MERGE (d)-[:NEAR]->(s)
"""

CLEAR_ROUTE_STOPS = """
UNWIND $keys AS key
MATCH (:RouteDirection {route_id: key.route_id, direction: key.direction})-[r:STOPS_AT]->()
DELETE r
"""

LOAD_ROUTE_STOPS = """
UNWIND $rows AS row
MERGE (rd:RouteDirection {route_id: row.route_id, direction: row.direction})
MERGE (s:Stop {stop_id: row.stop_id})
MERGE (rd)-[:STOPS_AT {seq: row.seq}]->(s)
"""


class CommuteTimeout(TimeoutError):
    """그래프 조회가 제한 시간 안에 끝나지 않았다. 에이전트는 통근 카드만 일시적 실패로 표시한다."""


class CommuteUnavailable(CommuteTimeout):
    """Neo4j에 제한 시간 안에 연결하지 못했다(서버 다운·네트워크 단절).

    CommuteTimeout의 하위 클래스라, 타임아웃을 잡는 쪽은 연결 실패도 같이 통근 카드만의
    일시적 실패로 처리한다.
    """


def driver_options(timeout_s: float) -> dict[str, Any]:
    """통근 조회용 드라이버 설정. 연결·커넥션 풀 대기를 timeout_s로 묶고 자동 재시도를 끈다.

    기본값(연결 30초, 관리형 트랜잭션 재시도 30초)으로 두면 Neo4j가 죽었을 때 한 요청이
    수십 초 묶인다(계획서 5장: 도구 타임아웃은 전체 요청 한도보다 짧아야 한다).
    """
    return {
        "connection_timeout": timeout_s,
        "connection_acquisition_timeout": timeout_s,
        "max_transaction_retry_time": 0.0,
    }


def connect_commute_driver(uri: str, auth: tuple[str, str], timeout_s: float = 2.0) -> Any:
    """Neo4jCommuteRepository에 넣을 드라이버. 같은 timeout_s를 저장소에도 넘긴다."""
    return GraphDatabase.driver(uri, auth=auth, **driver_options(timeout_s))


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    code = getattr(exc, "code", None) or ""
    # Neo.ClientError.Transaction.TransactionTimedOut(ClientConfiguration)
    return "TransactionTimedOut" in code


def _record_to_option(record: Mapping[str, Any]) -> CommuteOption:
    return CommuteOption(
        complex_id=record["complex_id"],
        route_id=record["route_id"],
        direction=record["direction"],
        board_stop_id=record["board_stop_id"],
        alight_stop_id=record["alight_stop_id"],
        board_seq=int(record["board_seq"]),
        alight_seq=int(record["alight_seq"]),
        distance_kind="route",
    )


class Neo4jCommuteRepository:
    """Neo4j 직행 경로 조회.

    제한 시간을 세 군데에 건다.
    - 서버: 트랜잭션 타임아웃(begin_transaction(timeout=)) → 느린 쿼리를 서버가 끊는다.
    - 드라이버: connect_commute_driver의 연결·풀 대기 타임아웃 → 죽은 서버에 오래 매달리지 않는다.
    - 재시도 없음: 관리형 트랜잭션(execute_read)은 연결 실패를 최대 30초 재시도하므로 쓰지 않고
      명시적 트랜잭션 한 번만 실행한다. 재시도는 사용자가 다시 묻는 것으로 충분하다.
    """

    def __init__(self, driver: Any, timeout_s: float = 2.0, *, database: str | None = None):
        if timeout_s <= 0:
            raise ValueError("timeout_s는 0보다 커야 한다")
        self._driver = driver
        self._timeout_s = timeout_s
        self._database = database

    def find_direct_options(
        self,
        destination: str,
        *,
        region: str | None = None,
        complex_ids: Sequence[str] | None = None,
    ) -> list[CommuteOption]:
        """직행 후보. 범위 안에 정류장 순서 데이터가 아예 없으면 StopOrderUnavailable."""
        params = {
            "destination": destination,
            "region": region,
            "complex_ids": list(complex_ids) if complex_ids is not None else None,
        }
        try:
            with (
                self._driver.session(
                    database=self._database, default_access_mode=READ_ACCESS
                ) as session,
                session.begin_transaction(timeout=self._timeout_s) as tx,
            ):
                options = [_record_to_option(r) for r in tx.run(DIRECT_ROUTE_QUERY, params)]
                has_order = bool(options) or any(
                    True for _ in tx.run(STOP_ORDER_AVAILABLE_QUERY, params)
                )
        except (ServiceUnavailable, SessionExpired) as exc:
            raise CommuteUnavailable(
                f"Neo4j에 {self._timeout_s}초 안에 연결하지 못함 ({type(exc).__name__})"
            ) from exc
        except Exception as exc:
            if _is_timeout(exc):
                raise CommuteTimeout(
                    f"Neo4j 직행 경로 조회가 {self._timeout_s}초 안에 끝나지 않음"
                ) from exc
            raise
        if not has_order:
            raise StopOrderUnavailable("범위 안 단지 정류장에 노선 순서(STOPS_AT) 데이터 없음")
        return options


def load_commute_graph(
    driver: Any,
    *,
    complex_regions: Mapping[str, str],
    complex_stops: Mapping[str, Iterable[str]],
    destination_stops: Mapping[str, Iterable[str]],
    route_stops: Iterable[RouteStop],
    database: str | None = None,
) -> None:
    """메모리 데이터를 그래프로 적재한다 (통합 테스트·데모용. 운영 적재는 Spark 산출물 사용)."""
    complex_rows = [
        {"complex_id": cid, "region": complex_regions.get(cid), "stop_id": sid}
        for cid, stops in complex_stops.items()
        for sid in stops
    ]
    dest_rows = [
        {"name": name, "stop_id": sid} for name, stops in destination_stops.items() for sid in stops
    ]
    route_rows = [
        {"route_id": r.route_id, "direction": r.direction, "stop_id": r.stop_id, "seq": r.seq}
        for r in route_stops
    ]
    route_keys = [
        {"route_id": rid, "direction": d}
        for rid, d in sorted({(r["route_id"], r["direction"]) for r in route_rows})
    ]

    def _write(tx: Any) -> None:
        tx.run(LOAD_COMPLEX_STOPS, {"rows": complex_rows})
        tx.run(LOAD_DESTINATION_STOPS, {"rows": dest_rows})
        tx.run(CLEAR_ROUTE_STOPS, {"keys": route_keys})  # 순서 통째 교체 (옛 seq 제거)
        tx.run(LOAD_ROUTE_STOPS, {"rows": route_rows})

    with driver.session(database=database) as session:
        for q in SCHEMA_QUERIES:
            session.run(q).consume()
        session.execute_write(_write)
