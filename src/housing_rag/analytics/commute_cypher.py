"""통근 직행 경로의 Neo4j 모델과 Cypher (면접 핵심 코드: 경로 검색 Cypher).

그래프 모델
    (:Complex {complex_id, region})-[:NEAR]->(:Stop {stop_id})
    (:RouteDirection {route_id, direction})-[:STOPS_AT {seq}]->(:Stop)
    (:Destination {name})-[:NEAR]->(:Stop)
    (:Stop)-[:NEAR {distance_m}]->(:Stop)   걸어갈 반경 안 정류장 쌍 (한 쌍에 관계 하나)

TAGO 적재(sources/commute_load.py)는 위 모델에 속성만 더한다.
    Stop: name, lat, lon, node_no, cities(TAGO 도시 코드 목록), source='tago'
    RouteDirection: route_no, route_type, city_code, shape, start_name, end_name,
                    lap_extension(순환 노선에 이어 붙인 정류장 수), source='tago'
    Complex/Destination의 NEAR: distance_m(기준 정류장에서의 거리, 기준 정류장 자신은 0)

식별자 유일성 (MERGE 키에 출처가 없다)
    Stop은 stop_id 하나, RouteDirection은 (route_id, direction)으로 MERGE하고 같은 키에 유일성
    제약(SCHEMA_QUERIES)이 걸려 있다. 출처(source)는 키가 아니라 속성이다. 그래서
    - stop_id·route_id는 출처 안에서 유일해야 하고(입력에 중복이 있으면 ValueError), 출처끼리도
      겹치면 안 된다. TAGO nodeid·routeid는 운영 기관 접두어(SJB·DJB·CJB…)가 붙은 전국 유일
      값이라 이 조건을 만족한다. 다른 출처를 더할 때는 접두어로 이름 공간을 나눈다.
    - load_transit_network는 다른 출처가 이미 가진 키를 만나면 쓰기 전에 ValueError로 거부한다
      (트랜잭션 취소). 그대로 MERGE하면 남의 노드의 source를 덮어 다음 정리 때 지워 버린다.
      출처가 없는 노드(load_commute_graph의 데모 그래프)는 넘겨받는다.
직행 쿼리는 Complex·Destination 레이블로 NEAR를 묶으므로 정류장 사이 NEAR는 결과에 섞이지
않는다. 같은 자리의 정류장이 도시(운영 기관)마다 다른 nodeid를 갖기 때문에(예: 정부세종청사
남측은 SJB·DJB·CJB 세 개) 정류장 사이 NEAR로 기준 정류장을 넓힌다.

직행 경로 패턴
    (:Complex)-[:NEAR]->(board:Stop)<-[b:STOPS_AT]-(rd:RouteDirection)-[a:STOPS_AT]->(alight:Stop)<-[:NEAR]-(:Destination)

- 노선을 "방향별" 노드(RouteDirection)로 둬서, 같은 rd에 속한 두 STOPS_AT만 짝지으면
  반대 방향이 섞이지 않는다.
- 순환 노선의 중복 정류장은 같은 (rd, stop) 사이에 seq가 다른 STOPS_AT 관계가 여러 개
  있는 것으로 표현한다. 정류장 노드가 아니라 **관계의 seq**로 방문 순서를 구분한다.
- b.seq < a.seq 조건으로 승차가 하차보다 노선 순서상 앞서는지 확인한다.
- 노선 번호(rd.route_no)와 승·하차 정류장 이름(name)은 화면 표시용으로 같은 쿼리에서 함께
  돌려준다(CommuteOption.route_no·board_stop_name·alight_stop_name). 카드는 TAGO ID 대신 이 이름을
  보여 준다. 이름이 없는 그래프(데모)면 None이다.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from neo4j import READ_ACCESS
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
    alight_seq: alight_seq,
    route_no: rd.route_no,
    board_stop_name: board.name,
    alight_stop_name: alight.name
})[0] AS best
RETURN c.complex_id AS complex_id,
       c.name AS complex_name,
       best.route_id AS route_id,
       best.direction AS direction,
       best.board_stop_id AS board_stop_id,
       best.alight_stop_id AS alight_stop_id,
       best.board_seq AS board_seq,
       best.alight_seq AS alight_seq,
       best.route_no AS route_no,
       best.board_stop_name AS board_stop_name,
       best.alight_stop_name AS alight_stop_name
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

# 직행 후보를 찾아본 단지 수 (범위 안에서 근처 정류장(NEAR)이 있는 Complex). 후보가 없을 때
# "통근 노선 자료가 있는 단지 몇 곳 중에서" 찾지 못했는지 밝히는 데 쓴다
# (CommuteResult.complexes_checked). 정류장이 없는 단지는 직행 쿼리가 볼 수 없어 세지 않는다.
COMPLEX_COUNT_QUERY = """
MATCH (c:Complex)-[:NEAR]->(:Stop)
WHERE ($region IS NULL OR c.region = $region)
  AND ($complex_ids IS NULL OR c.complex_id IN $complex_ids)
RETURN count(DISTINCT c) AS complexes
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


# 경로 후보 여러 개 (데모·검증용). 단지마다 노선·방향·승차 지점별 가장 가까운 하차 하나씩,
# 거치는 정류장 수 순으로 $limit개. DIRECT_ROUTE_QUERY의 best 하나는 이 목록의 첫 항목과 같다.
DIRECT_ROUTE_OPTIONS_QUERY = """
MATCH (dest:Destination {name: $destination})-[:NEAR]->(alight:Stop)
      <-[a:STOPS_AT]-(rd:RouteDirection)-[b:STOPS_AT]->(board:Stop)<-[:NEAR]-(c:Complex)
WHERE b.seq < a.seq
  AND board <> alight
  AND c.complex_id IN $complex_ids
WITH c, rd, board, b.seq AS board_seq, min(a.seq) AS alight_seq
MATCH (rd)-[:STOPS_AT {seq: alight_seq}]->(alight:Stop)
RETURN c.complex_id AS complex_id,
       c.name AS complex_name,
       rd.route_id AS route_id,
       rd.direction AS direction,
       board.stop_id AS board_stop_id,
       alight.stop_id AS alight_stop_id,
       board_seq,
       alight_seq,
       rd.route_no AS route_no,
       board.name AS board_stop_name,
       alight.name AS alight_stop_name
ORDER BY alight_seq - board_seq, complex_id, route_id, direction, board_seq
LIMIT $limit
"""

# 데모 출력용 이름 조회 (노선 유형 포함). 직행 쿼리(DIRECT_ROUTE_QUERY·DIRECT_ROUTE_OPTIONS_QUERY)는
# 노선 번호·정류장 이름을 같은 쿼리에서 CommuteOption.route_no 등으로 바로 돌려준다.
ROUTE_LABELS_QUERY = """
UNWIND $route_ids AS rid
MATCH (rd:RouteDirection {route_id: rid})
RETURN DISTINCT rd.route_id AS route_id, rd.route_no AS route_no, rd.route_type AS route_type
"""
STOP_LABELS_QUERY = """
UNWIND $stop_ids AS sid
MATCH (s:Stop {stop_id: sid})
RETURN s.stop_id AS stop_id, s.name AS name
"""

# --- TAGO 노선망 적재 (sources/commute_load.py). 모두 한 쓰기 트랜잭션에서 실행한다. ---
TAGO_SOURCE = "tago"

LOAD_STOP_NODES = """
UNWIND $rows AS row
MERGE (s:Stop {stop_id: row.stop_id})
SET s.name = row.name, s.lat = row.lat, s.lon = row.lon, s.node_no = row.node_no,
    s.cities = row.cities, s.source = $source
"""

LOAD_ROUTE_DIRECTION_NODES = """
UNWIND $rows AS row
MERGE (rd:RouteDirection {route_id: row.route_id, direction: row.direction})
SET rd.route_no = row.route_no, rd.route_type = row.route_type, rd.city_code = row.city_code,
    rd.shape = row.shape, rd.start_name = row.start_name, rd.end_name = row.end_name,
    rd.lap_extension = row.lap_extension, rd.source = $source
"""

# 적재는 출처($source)의 노선망 전체를 통째로 바꾼다. 일부 도시만 지우고 다시 만들면 다른
# 도시 정류장과 이어진 NEAR(정류장 사이·장소)가 복구되지 않고, 정류장마다 가까운 k개를 고르는
# 규칙상 남은 도시 쪽 NEAR도 전체 적재 결과와 달라진다. 그래서 정리 범위는 도시가 아니라 출처다.
# 스냅샷에서 사라진 노선 방향·정류장 (다른 출처 노드는 건드리지 않음)
DELETE_STALE_ROUTE_DIRECTIONS = """
MATCH (rd:RouteDirection {source: $source})
WHERE NOT (rd.route_id + '|' + rd.direction) IN $keys
DETACH DELETE rd
"""
DELETE_STALE_STOPS = """
MATCH (s:Stop {source: $source})
WHERE NOT s.stop_id IN $stop_ids
DETACH DELETE s
"""

# 출처 정류장 사이 NEAR는 모두 지우고 다시 만든다
CLEAR_STOP_NEAR = """
MATCH (:Stop {source: $source})-[r:NEAR]->(:Stop {source: $source})
DELETE r
"""
LOAD_STOP_NEAR = """
UNWIND $rows AS row
MATCH (a:Stop {stop_id: row.a}), (b:Stop {stop_id: row.b})
MERGE (a)-[r:NEAR]->(b)
SET r.distance_m = row.distance_m
"""

# 다른 출처가 이미 가진 키 (MERGE 키에 출처가 없으므로 쓰기 전에 거부한다)
FOREIGN_STOPS_QUERY = """
UNWIND $stop_ids AS sid
MATCH (s:Stop {stop_id: sid})
WHERE s.source IS NOT NULL AND s.source <> $source
RETURN s.stop_id AS id, s.source AS source
ORDER BY id
LIMIT 5
"""
FOREIGN_ROUTE_DIRECTIONS_QUERY = """
UNWIND $keys AS key
MATCH (rd:RouteDirection {route_id: key.route_id, direction: key.direction})
WHERE rd.source IS NOT NULL AND rd.source <> $source
RETURN rd.route_id + '|' + rd.direction AS id, rd.source AS source
ORDER BY id
LIMIT 5
"""

LOAD_PLACE_COMPLEXES = """
UNWIND $rows AS row
MERGE (c:Complex {complex_id: row.complex_id})
SET c.region = row.region, c.name = row.name, c.anchor_note = row.note
"""
LOAD_PLACE_DESTINATIONS = """
UNWIND $rows AS row
MERGE (d:Destination {name: row.name})
SET d.anchor_note = row.note
"""
# 장소(단지·통근지)에서 출처 정류장으로 가는 NEAR는 모두 지우고 다시 만든다. 이번에 기준
# 정류장을 못 찾은 장소의 옛 NEAR도 남지 않는다. 다른 출처 정류장으로 가는 NEAR는 그대로 둔다.
CLEAR_PLACE_NEAR = """
MATCH (p)-[r:NEAR]->(:Stop {source: $source})
WHERE p:Complex OR p:Destination
DELETE r
"""
LOAD_COMPLEX_NEAR = """
UNWIND $rows AS row
MATCH (c:Complex {complex_id: row.key}), (s:Stop {stop_id: row.stop_id})
MERGE (c)-[r:NEAR]->(s)
SET r.distance_m = row.distance_m
"""
LOAD_DESTINATION_NEAR = """
UNWIND $rows AS row
MATCH (d:Destination {name: row.key}), (s:Stop {stop_id: row.stop_id})
MERGE (d)-[r:NEAR]->(s)
SET r.distance_m = row.distance_m
"""

# 대조: 도시별 노드·관계 수 (적재 후 스냅샷에서 계산한 기대값과 비교)
RECONCILE_STOPS_QUERY = """
MATCH (s:Stop {source: $source}) WHERE $city IN s.cities RETURN count(s) AS stops
"""
RECONCILE_ROUTES_QUERY = """
MATCH (rd:RouteDirection {source: $source, city_code: $city})
RETURN count(rd) AS route_directions, count(DISTINCT rd.route_id) AS routes,
       coalesce(sum(rd.lap_extension), 0) AS lap_extension
"""
RECONCILE_STOPS_AT_QUERY = """
MATCH (:RouteDirection {source: $source, city_code: $city})-[r:STOPS_AT]->()
RETURN count(r) AS stops_at
"""
RECONCILE_NEAR_QUERY = """
MATCH (:Stop {source: $source})-[r:NEAR]->(:Stop {source: $source})
RETURN count(r) AS stop_near
"""
RECONCILE_TOTALS_QUERY = """
MATCH (s:Stop {source: $source})
WITH count(s) AS stops
OPTIONAL MATCH (rd:RouteDirection {source: $source})
RETURN stops, count(rd) AS route_directions
"""
# 장소별 출처 정류장 NEAR 수. 키는 'complex:<complex_id>' / 'destination:<name>'
RECONCILE_PLACE_NEAR_QUERY = """
MATCH (p)-[r:NEAR]->(:Stop {source: $source})
WHERE p:Complex OR p:Destination
RETURN CASE WHEN p:Complex THEN 'complex:' + p.complex_id
            ELSE 'destination:' + p.name END AS place,
       count(r) AS near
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
    """Neo4jCommuteRepository에 넣을 드라이버. 같은 timeout_s를 저장소에도 넘긴다.

    Aura(neo4j+s://)도 받는다: neo4j_conn.build_driver가 certifi CA로 검증하는 연결로 바꾼다.
    """
    from housing_rag.analytics.neo4j_conn import build_driver

    user, password = auth
    return build_driver(uri, user, password, **driver_options(timeout_s))


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    code = getattr(exc, "code", None) or ""
    # Neo.ClientError.Transaction.TransactionTimedOut(ClientConfiguration)
    return "TransactionTimedOut" in code


def _label(record: Mapping[str, Any], key: str) -> str | None:
    """표시용 이름 (노선 번호·정류장 이름). 없거나 빈 값이면 None. 숫자 노선 번호도 문자열로."""
    value = record.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _record_to_option(record: Mapping[str, Any]) -> CommuteOption:
    """쿼리 한 줄 → CommuteOption. 이름(route_no·정류장 이름·단지 이름)은 같은 쿼리에서 함께
    읽는다 (데모 그래프처럼 이름 속성이 없는 노드면 None)."""
    return CommuteOption(
        complex_id=record["complex_id"],
        route_id=record["route_id"],
        direction=record["direction"],
        board_stop_id=record["board_stop_id"],
        alight_stop_id=record["alight_stop_id"],
        board_seq=int(record["board_seq"]),
        alight_seq=int(record["alight_seq"]),
        distance_kind="route",
        route_no=_label(record, "route_no"),
        board_stop_name=_label(record, "board_stop_name"),
        alight_stop_name=_label(record, "alight_stop_name"),
        complex_name=_label(record, "complex_name"),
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
        options, _ = self.find_direct_options_counted(
            destination, region=region, complex_ids=complex_ids
        )
        return options

    def find_direct_options_counted(
        self,
        destination: str,
        *,
        region: str | None = None,
        complex_ids: Sequence[str] | None = None,
    ) -> tuple[list[CommuteOption], int | None]:
        """직행 후보와, 후보가 없을 때 찾아본 단지 수 (CommuteService가 getattr로 고르는 선택
        메서드).

        단지 수는 같은 트랜잭션(같은 서버 제한 시간)에서 센다: 따로 왕복하면 통근 도구의 시간
        예산을 넘겨 '결과 없음' 카드가 일시 실패 카드로 바뀔 수 있다. 세는 쿼리만 실패하면 단지
        수 없이(None) 후보 없음을 돌려준다. 후보가 있으면 단지 수는 None.
        """
        params = {
            "destination": destination,
            "region": region,
            "complex_ids": list(complex_ids) if complex_ids is not None else None,
        }
        checked: int | None = None
        # 후보·순서 데이터 확인까지 끝났는가: 그 뒤(단지 수 세기, 커밋)에서 난 오류는 안내용 보조
        # 조회의 실패라 후보 없음 결과를 그대로 돌려준다(단지 수만 None).
        resolved = False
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
                resolved = True
                if not options and has_order:
                    checked = _count_in(tx, params)
        except (ServiceUnavailable, SessionExpired) as exc:
            if not resolved:
                raise CommuteUnavailable(
                    f"Neo4j에 {self._timeout_s}초 안에 연결하지 못함 ({type(exc).__name__})"
                ) from exc
            checked = None
        except Exception as exc:
            if not resolved:
                if _is_timeout(exc):
                    raise CommuteTimeout(
                        f"Neo4j 직행 경로 조회가 {self._timeout_s}초 안에 끝나지 않음"
                    ) from exc
                raise
            checked = None
        if not has_order:
            raise StopOrderUnavailable("범위 안 단지 정류장에 노선 순서(STOPS_AT) 데이터 없음")
        return options, checked

    def count_complexes(self, *, region: str | None = None) -> int | None:
        """범위(지역) 안 정류장이 있는 단지 수 (따로 한 번 왕복한다). 실패하면 None (안내 문구에서
        단지 수를 빼면 그만이라 오류를 올리지 않는다). 통근 서비스는 같은 트랜잭션에서 세는
        find_direct_options_counted를 먼저 쓴다."""
        try:
            with (
                self._driver.session(
                    database=self._database, default_access_mode=READ_ACCESS
                ) as session,
                session.begin_transaction(timeout=self._timeout_s) as tx,
            ):
                return _count_in(tx, {"region": region, "complex_ids": None})
        except Exception:  # 안내용 보조 조회: 실패해도 통근 카드는 그대로
            return None


def _count_in(tx: Any, params: Mapping[str, Any]) -> int | None:
    """열린 트랜잭션에서 범위 안 단지 수 (COMPLEX_COUNT_QUERY). 오류는 부른 쪽이 처리한다."""
    query_params = {"region": params.get("region"), "complex_ids": params.get("complex_ids")}
    record = next(iter(tx.run(COMPLEX_COUNT_QUERY, query_params)), None)
    if record is None or record["complexes"] is None:
        return None
    return int(record["complexes"])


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


# ---------------------------------------------------------------------------
# TAGO 노선망 적재·대조 (sources/commute_load.py가 행을 만들어 넘긴다)
# ---------------------------------------------------------------------------


def _chunks(rows: Sequence[Mapping[str, Any]], size: int) -> Iterable[list[Mapping[str, Any]]]:
    for i in range(0, len(rows), size):
        yield list(rows[i : i + size])


def _city_code(value: Any) -> str | None:
    """도시 코드는 비어 있지 않은 문자열이어야 한다. 아니면 None."""
    return value.strip() if isinstance(value, str) and value.strip() else None


def validate_transit_rows(
    cities: Sequence[str],
    stops: Sequence[Mapping[str, Any]],
    route_directions: Sequence[Mapping[str, Any]],
) -> None:
    """load_transit_network 입력 검사. 문제가 있으면 ValueError (드라이버를 쓰기 전에).

    - cities: 비어 있지 않은 문자열 목록
    - 정류장: stop_id가 문자열, cities가 도시 코드 목록(없거나 None이면 오류), 중복 stop_id 없음
    - 노선 방향: route_id·direction이 문자열, city_code가 있음(없거나 None이면 오류),
      중복 (route_id, direction) 없음
    - 모든 도시 코드가 cities 안에 있다
    """
    if isinstance(cities, str) or any(_city_code(c) is None for c in cities):
        raise ValueError(f"cities는 비어 있지 않은 도시 코드 문자열 목록이어야 한다: {cities!r}")
    wanted = set(cities)
    stray: set[str] = set()
    seen_stops: set[str] = set()
    for row in stops:
        stop_id = row.get("stop_id")
        if not isinstance(stop_id, str) or not stop_id:
            raise ValueError(f"정류장 stop_id가 없음: {stop_id!r}")
        if stop_id in seen_stops:
            raise ValueError(f"정류장 stop_id 중복 (출처 안에서 유일해야 함): {stop_id}")
        seen_stops.add(stop_id)
        codes = row.get("cities")
        if isinstance(codes, str) or not isinstance(codes, Sequence) or not codes:
            raise ValueError(f"정류장 {stop_id}: cities(도시 코드 목록)가 없음: {codes!r}")
        for code in codes:
            if _city_code(code) is None:
                raise ValueError(f"정류장 {stop_id}: 도시 코드가 비었거나 문자열이 아님: {code!r}")
            if code not in wanted:
                stray.add(code)
    seen_routes: set[tuple[str, str]] = set()
    for row in route_directions:
        key = (row.get("route_id"), row.get("direction"))
        if not all(isinstance(k, str) and k for k in key):
            raise ValueError(f"노선 방향 route_id·direction이 없음: {key!r}")
        if key in seen_routes:
            raise ValueError(f"노선 방향 중복 (출처 안에서 유일해야 함): {key[0]}|{key[1]}")
        seen_routes.add(key)  # type: ignore[arg-type]
        code = _city_code(row.get("city_code"))
        if code is None:
            raise ValueError(
                f"노선 방향 {key[0]}|{key[1]}: city_code가 없음: {row.get('city_code')!r}"
            )
        if code not in wanted:
            stray.add(row["city_code"])
    if stray:
        raise ValueError(f"cities {sorted(wanted)} 밖의 도시 코드가 행에 있음: {sorted(stray)}")


def _refuse_foreign_keys(tx: Any, source: str, stop_ids: list[str], route_keys: list) -> None:
    """다른 출처가 가진 stop_id·(route_id, direction)이 있으면 ValueError (트랜잭션 취소)."""
    for query, params in (
        (FOREIGN_STOPS_QUERY, {"stop_ids": stop_ids, "source": source}),
        (FOREIGN_ROUTE_DIRECTIONS_QUERY, {"keys": route_keys, "source": source}),
    ):
        clashes = [(r["id"], r["source"]) for r in tx.run(query, params)]
        if clashes:
            shown = ", ".join(f"{i} (출처 {s})" for i, s in clashes)
            raise ValueError(
                f"출처 {source!r}의 키가 다른 출처 노드와 겹친다: {shown}. stop_id·route_id는 "
                "출처끼리도 유일해야 한다 (모듈 설명: 식별자 유일성)"
            )


def load_transit_network(
    driver: Any,
    *,
    cities: Sequence[str],
    stops: Sequence[Mapping[str, Any]],
    route_directions: Sequence[Mapping[str, Any]],
    route_stops: Sequence[RouteStop],
    stop_near: Sequence[Mapping[str, Any]],
    complexes: Sequence[Mapping[str, Any]] = (),
    destinations: Sequence[Mapping[str, Any]] = (),
    place_near: Sequence[Mapping[str, Any]] = (),
    database: str | None = None,
    batch_size: int = 5000,
    source: str = TAGO_SOURCE,
) -> None:
    """출처(source)의 노선망 전체를 한 쓰기 트랜잭션으로 바꾼다. 같은 입력이면 결과가 같다.

    계약: 넘긴 행이 그 출처의 노선망 전부다. 일부 도시만 넘기면 나머지 도시의 정류장·노선·
    NEAR는 지워진다(도시 단위 부분 갱신은 도시 사이 NEAR를 정확히 복구할 수 없어 지원하지
    않는다. CLI는 기본 도시 일부만 주는 적재를 거부한다).

    - 정류장·노선 방향: MERGE + SET. 입력에 없는 출처 노드는 지운다.
    - STOPS_AT: (노선, 방향) 단위로 지우고 다시 만든다(옛 seq 제거).
    - 정류장 사이 NEAR, 장소(단지·통근지)→정류장 NEAR: 출처 정류장에 닿는 것을 모두 지우고
      다시 만든다. 기준 정류장을 못 찾은 장소의 옛 NEAR도 남지 않는다.

    cities는 이번 노선망의 도시 목록이다. 입력은 쓰기 전에 validate_transit_rows로 검사한다:
    정류장·노선 방향의 도시 코드가 없거나(None·빈 값) 그 밖의 도시를 가리키거나, 출처 안에서
    stop_id·(route_id, direction)이 중복되면 ValueError. 다른 출처가 이미 가진 키를 만나도
    ValueError(모듈 설명: 식별자 유일성). 실패하면 트랜잭션 전체가 취소돼 반쯤 적재된 그래프가
    남지 않는다.
    """
    validate_transit_rows(cities, stops, route_directions)
    route_rows = [
        {"route_id": r.route_id, "direction": r.direction, "stop_id": r.stop_id, "seq": r.seq}
        for r in route_stops
    ]
    keys = sorted({(r["route_id"], r["direction"]) for r in route_rows})
    route_keys = [{"route_id": rid, "direction": d} for rid, d in keys]
    known_keys = sorted({f"{r['route_id']}|{r['direction']}" for r in route_directions})
    stop_ids = sorted({s["stop_id"] for s in stops})
    direction_keys = [
        {"route_id": r["route_id"], "direction": r["direction"]} for r in route_directions
    ]
    complex_near = [r for r in place_near if r["kind"] == "complex"]
    dest_near = [r for r in place_near if r["kind"] == "destination"]
    src = source

    def _write(tx: Any) -> None:
        _refuse_foreign_keys(tx, src, stop_ids, direction_keys)
        for chunk in _chunks(stops, batch_size):
            tx.run(LOAD_STOP_NODES, {"rows": chunk, "source": src})
        for chunk in _chunks(route_directions, batch_size):
            tx.run(LOAD_ROUTE_DIRECTION_NODES, {"rows": chunk, "source": src})
        tx.run(DELETE_STALE_ROUTE_DIRECTIONS, {"source": src, "keys": known_keys})
        tx.run(DELETE_STALE_STOPS, {"source": src, "stop_ids": stop_ids})
        for chunk in _chunks(route_keys, batch_size):
            tx.run(CLEAR_ROUTE_STOPS, {"keys": chunk})
        for chunk in _chunks(route_rows, batch_size):
            tx.run(LOAD_ROUTE_STOPS, {"rows": chunk})
        tx.run(CLEAR_STOP_NEAR, {"source": src})
        for chunk in _chunks(stop_near, batch_size):
            tx.run(LOAD_STOP_NEAR, {"rows": chunk})
        if complexes:
            tx.run(LOAD_PLACE_COMPLEXES, {"rows": list(complexes)})
        if destinations:
            tx.run(LOAD_PLACE_DESTINATIONS, {"rows": list(destinations)})
        tx.run(CLEAR_PLACE_NEAR, {"source": src})
        for chunk in _chunks(complex_near, batch_size):
            tx.run(LOAD_COMPLEX_NEAR, {"rows": chunk})
        for chunk in _chunks(dest_near, batch_size):
            tx.run(LOAD_DESTINATION_NEAR, {"rows": chunk})

    with driver.session(database=database) as session:
        for q in SCHEMA_QUERIES:
            session.run(q).consume()
        session.execute_write(_write)


def transit_counts(
    driver: Any,
    cities: Sequence[str],
    *,
    database: str | None = None,
    source: str = TAGO_SOURCE,
) -> dict[str, dict[str, int]]:
    """그래프의 노선망 수.

    도시별 {stops, route_directions, routes, lap_extension, stops_at},
    '*'에 출처 전체 {stops, route_directions, stop_near},
    'places'에 장소별 출처 정류장 NEAR 수 {'complex:<id>' | 'destination:<name>': n}.
    """
    out: dict[str, dict[str, int]] = {}
    with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
        for city in cities:
            params = {"source": source, "city": city}
            counts: dict[str, int] = {}
            for query in (RECONCILE_STOPS_QUERY, RECONCILE_ROUTES_QUERY, RECONCILE_STOPS_AT_QUERY):
                rec = session.run(query, params).single()
                if rec is not None:
                    counts.update({k: int(v or 0) for k, v in rec.items()})
            out[city] = counts
        totals: dict[str, int] = {}
        for query in (RECONCILE_TOTALS_QUERY, RECONCILE_NEAR_QUERY):
            rec = session.run(query, {"source": source}).single()
            if rec is not None:
                totals.update({k: int(v or 0) for k, v in rec.items()})
        out["*"] = totals
        out["places"] = {
            str(r["place"]): int(r["near"])
            for r in session.run(RECONCILE_PLACE_NEAR_QUERY, {"source": source})
        }
    return out


def list_direct_options(
    driver: Any,
    destination: str,
    complex_ids: Sequence[str],
    *,
    limit: int = 10,
    database: str | None = None,
) -> list[CommuteOption]:
    """단지들의 직행 후보 여러 개 (노선·방향·승차 지점별 하나). 데모·검증용."""
    with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
        result = session.run(
            DIRECT_ROUTE_OPTIONS_QUERY,
            {"destination": destination, "complex_ids": list(complex_ids), "limit": limit},
        )
        return [_record_to_option(r) for r in result]


def option_labels(
    driver: Any,
    options: Iterable[CommuteOption],
    *,
    database: str | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """후보의 노선 번호·유형({route_id: {...}})과 정류장 이름({stop_id: name})."""
    opts = list(options)
    route_ids = sorted({o.route_id for o in opts if o.route_id})
    stop_ids = sorted({s for o in opts for s in (o.board_stop_id, o.alight_stop_id) if s})
    with driver.session(database=database, default_access_mode=READ_ACCESS) as session:
        routes = {
            r["route_id"]: {"route_no": r["route_no"], "route_type": r["route_type"]}
            for r in session.run(ROUTE_LABELS_QUERY, {"route_ids": route_ids})
        }
        stops = {
            r["stop_id"]: r["name"] for r in session.run(STOP_LABELS_QUERY, {"stop_ids": stop_ids})
        }
    return routes, stops
