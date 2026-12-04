"""통근 직행 경로 찾기 (계획서 4장 통근 추천, 8장 그래프 추천 평가).

직행 조건: 단지 근처 정류장에서 타서, 갈아타지 않고 통근지 근처 정류장에서 내린다.
- 같은 노선 **그리고 같은 방향**이어야 한다. 반대 방향 노선은 순서가 거꾸로라 제외된다.
- 승차 순번 < 하차 순번 (board_seq < alight_seq).
- 순환 노선은 같은 정류장이 여러 순번으로 나타난다. 승차 지점(순번)마다 **그 뒤에서 가장
  가까운** 하차 지점을 고른다. 나중 승차를 앞선 하차와 짝짓는 일은 없다.

Neo4j 경로(commute_cypher.py)도 같은 규칙을 Cypher로 표현한다. 이 모듈은 메모리 데이터용
기준 구현이자 그래프 쿼리 결과를 검증할 때 쓰는 기준값이다.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence

from housing_rag.domain import CommuteOption, QueryConditions, RouteStop

Coord = tuple[float, float]  # (위도, 경도)

ROUTE = "route"
STRAIGHT_LINE = "straight_line"
EARTH_RADIUS_M = 6_371_000.0


class StopOrderUnavailable(LookupError):
    """정류장 방문 순서 데이터가 없음. 직선거리 후보로 대체한다 (계획서 7장 범위 조정)."""


def _group_lines(route_stops: Sequence[RouteStop]) -> dict[tuple[str, str], list[RouteStop]]:
    """(노선, 방향)별로 순번 순 정렬. 같은 노선·방향에 같은 순번이 두 번 나오면 데이터 오류."""
    lines: dict[tuple[str, str], list[RouteStop]] = defaultdict(list)
    for rs in route_stops:
        lines[(rs.route_id, rs.direction)].append(rs)
    for key, line in lines.items():
        line.sort(key=lambda s: s.seq)
        seqs = [s.seq for s in line]
        if len(seqs) != len(set(seqs)):
            raise ValueError(f"노선 {key[0]}({key[1]})에 중복 순번이 있음: {seqs}")
    return dict(lines)


def stops_between(option: CommuteOption) -> int:
    return option.alight_seq - option.board_seq


def _rank_key(o: CommuteOption) -> tuple[int, str, str, str, int]:
    return (stops_between(o), o.complex_id, o.route_id, o.direction, o.board_seq)


def find_direct_options(
    complex_stops: Mapping[str, Iterable[str]],
    destination_stops: Iterable[str],
    route_stops: Sequence[RouteStop],
    *,
    best_per_complex: bool = True,
) -> list[CommuteOption]:
    """단지별 직행 후보. best_per_complex면 단지마다 정류장 수가 가장 적은 하나만 남긴다.

    결과는 (거치는 정류장 수, 단지 ID, 노선, 방향, 승차 순번) 순으로 정렬한다.
    """
    destination = set(destination_stops)
    lines = _group_lines(route_stops)

    options: list[CommuteOption] = []
    for complex_id, stops in complex_stops.items():
        near = set(stops)
        for (route_id, direction), line in lines.items():
            for i, board in enumerate(line):
                if board.stop_id not in near:
                    continue
                # 이 승차 지점 "뒤"에서 가장 가까운 하차 지점. 같은 정류장 승·하차는 제외.
                alight = next(
                    (
                        s
                        for s in line[i + 1 :]
                        if s.stop_id in destination and s.stop_id != board.stop_id
                    ),
                    None,
                )
                if alight is None:
                    continue
                options.append(
                    CommuteOption(
                        complex_id=complex_id,
                        route_id=route_id,
                        direction=direction,
                        board_stop_id=board.stop_id,
                        alight_stop_id=alight.stop_id,
                        board_seq=board.seq,
                        alight_seq=alight.seq,
                        distance_kind=ROUTE,
                    )
                )

    if best_per_complex:
        best: dict[str, CommuteOption] = {}
        for o in options:
            cur = best.get(o.complex_id)
            if cur is None or _rank_key(o) < _rank_key(cur):
                best[o.complex_id] = o
        options = list(best.values())
    return sorted(options, key=_rank_key)


# ---------------------------------------------------------------------------
# 정류장 순서가 없을 때의 대체: 직선거리
# ---------------------------------------------------------------------------


def haversine_m(a: Coord, b: Coord) -> float:
    """두 좌표 사이 대권 거리(미터)."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))


def straight_line_candidates(
    complex_coords: Mapping[str, Coord],
    destination_coord: Coord,
    *,
    max_distance_m: float | None = None,
    limit: int | None = None,
) -> list[CommuteOption]:
    """노선 순서를 알 수 없을 때 단지–통근지 직선거리로 후보를 고른다.

    화면에는 반드시 "직선거리"로 표시해야 하므로 distance_kind='straight_line'을 붙이고,
    거리는 CommuteOption.distance_m에 미터 단위 정수값(반올림)으로 담는다. 노선·정류장 필드는
    비어 있다. 직행 여부는 확인되지 않은 후보다. 거리 상한과 정렬은 반올림 전 값으로 한다.
    """
    measured = [
        (haversine_m(coord, destination_coord), complex_id)
        for complex_id, coord in complex_coords.items()
    ]
    if max_distance_m is not None:
        measured = [(d, cid) for d, cid in measured if d <= max_distance_m]
    measured.sort()
    if limit is not None:
        measured = measured[:limit]
    return [
        CommuteOption(
            complex_id=complex_id,
            route_id="",
            direction="",
            board_stop_id="",
            alight_stop_id="",
            board_seq=0,
            alight_seq=0,
            distance_kind=STRAIGHT_LINE,
            distance_m=float(round(distance)),
        )
        for distance, complex_id in measured
    ]


# ---------------------------------------------------------------------------
# 돌봄 시설: 요청했을 때만 평가
# ---------------------------------------------------------------------------


def childcare_for(
    conditions: QueryConditions,
    complex_ids: Iterable[str],
    lookup: Callable[[str], Sequence[str]],
) -> dict[str, tuple[str, ...]]:
    """conditions.wants_childcare가 False면 lookup을 아예 호출하지 않는다."""
    if not conditions.wants_childcare:
        return {}
    return {cid: tuple(lookup(cid)) for cid in dict.fromkeys(complex_ids)}
