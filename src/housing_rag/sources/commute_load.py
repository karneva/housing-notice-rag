"""TAGO 스냅샷 → 통근 그래프(Neo4j) 적재와 대조 (analytics/commute_cypher.py의 모델을 따른다).

입력: sources/tago.py가 저장한 노선 목록(getRouteNoList)과 노선별 경유 정류소
(getRouteAcctoThrghSttnList) 최신 스냅샷. API는 부르지 않는다.

방향 규칙 (면접 핵심: 노선 방향)
- updowncd가 두 값 이상 있으면(대전·청주) 그 값으로 나눈다: 0 → 상행, 1 → 하행. 순번은
  nodeord 그대로 쓴다(방향 안에서 순서가 유지된다). 회차지를 넘어 타고 가는 경로는 만들지 않는다.
- updowncd가 없거나 한 값뿐이면(세종) nodeord 전체를 **한 방향 순서**로 본다. 왕복 노선이면
  이 순서가 이미 '가는 길 → 회차 → 오는 길'을 담고 있다. 모양을 판별한다.
  - 끝 정류장이 첫 정류장과 같은 곳(같은 nodeid, 같은 이름, 또는 CLOSE_LOOP_M 이내)이 아니면
    단방향(one_way): 세종은 노선 번호 하나가 방향별 routeid 두 개로 나뉜 경우가 많다.
  - 같은 곳으로 돌아오고, 뒤쪽 절반의 정류장 이름이 앞쪽 절반에 MIRROR_RATIO 이상 다시 나오면
    왕복(out_and_back): 방향 이름 '전구간'.
  - 같은 곳으로 돌아오지만 되짚지 않으면 순환(circular): 방향 이름 '순환'. 순환 안에서 같은
    정류장을 두 번 지나는 경우는 seq로 구분된다(commute.find_direct_options 규칙).
  - 기점을 지나 계속 타고 가는 경로(기점 직전 승차 → 기점 직후 하차)는 기본으로 만들지 않는다.
    기점에서 하차해야 하는지는 운행 규정에 달려 있고 TAGO 원값으로 알 수 없기 때문이다.
    wrap_circular=True(--wrap-circular)면 순환 노선에 한 바퀴를 더 이어 붙인다(첫·끝 정류장을
    뺀 정류장을 seq를 이어서 다시 넣음). 이어 붙인 수는 RouteDirection.lap_extension에 남겨
    대조할 때 원값 행 수와 맞춘다.
  판별은 이름·좌표 휴리스틱이다. 결과는 RouteDirection.shape에 남는다. 2026-12-05 스냅샷에서
  세종 순환으로 판별된 노선: B0·B5(순환버스), 201·202·204(청사 일대 순환), 조치원·전의 마을버스 등.

걷기 반경 (NEAR)
- 정류장 사이: WALK_RADIUS_M(300 m) 안의 쌍을 격자 + 하버사인으로 찾는다. 정류장마다 가까운
  MAX_NEAR_PER_STOP개까지만 남긴다(밀집 지역에서 관계 수가 폭증하지 않게). 쌍마다 관계 하나.
- 장소(단지·통근지): 좌표 출처가 없으므로 정류장 이름 패턴(commute.Place.stop_patterns)으로
  기준 정류장을 정하고, 기준 정류장과 그 반경 안 정류장을 NEAR로 잇는다. 같은 자리라도 도시마다
  nodeid가 달라(SJB/DJB/CJB) 반경으로 넓혀야 다른 도시 노선이 이어진다.

단지 위치의 한계 (정직하게)
- 공고 manifest에는 주소가 없고, 공고문에서도 동·리 단위 이상 주소를 안정적으로 뽑지 못했다.
  그래서 **단지 이름에 정류장 이름과 같은 마을·단지 번호가 있는 공고만** 위치를 정한다
  (COMPLEX_PLACES). 5-1·5-2생활권 신규 단지(꽃나루·글미마을 등)는 2026-12-05 TAGO에 그
  이름의 정류장이 없어 그래프에 넣지 않는다. 번암리 리치빌은 '번암' 정류장 기준(리 단위 근사).

적재 범위: 적재는 TAGO 노선망 전체를 한 트랜잭션으로 바꾼다(commute_cypher.load_transit_network).
도시 일부만 다시 적재하면 다른 도시 정류장과 이어진 NEAR를 정확히 복구할 수 없어서 CLI는
기본 도시(DEFAULT_CITIES) 일부만 주는 적재를 거부한다(--dry-run은 허용).

대조: 적재 후 도시별·전체 정류장, 노선 방향, STOPS_AT 수가 스냅샷에서 계산한 값과 같아야 하고,
STOPS_AT - lap_extension은 스냅샷의 경유 정류소 행 수와 같아야 한다. 정류장 사이 NEAR 수와
장소(단지·통근지)별 NEAR 수도 계산값과 같아야 한다.

CLI
    python -m housing_rag.sources.commute_load --dry-run      # 스냅샷 요약만 (Neo4j 안 씀)
    python -m housing_rag.sources.commute_load                # 적재 + 대조 (로컬 docker)
    python -m housing_rag.sources.commute_load --target aura  # 같은 스냅샷을 Aura에 (AURA_NEO4J_*)
    python -m housing_rag.sources.commute_load --demo 2022000121 --to 정부세종청사
    종료 코드: 0 성공, 1 대조 불일치, 2 스냅샷 없음·적재 실패·부분 도시 적재 거부
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from housing_rag.analytics.commute import (
    DEFAULT_GAZETTEER,
    DIRECTION_CIRCULAR,
    DIRECTION_DOWN,
    DIRECTION_UP,
    DIRECTION_WHOLE,
    EARTH_RADIUS_M,
    STRAIGHT_LINE,
    Place,
    haversine_m,
    stops_between,
)
from housing_rag.domain import CommuteOption, QueryConditions, RouteStop
from housing_rag.sources.tago import (
    DEFAULT_CITIES,
    DEFAULT_RAW_DIR,
    OP_ROUTE_STOPS,
    OP_ROUTES,
    ROUTE_SERVICE,
    latest_snapshot,
    snapshot_dir,
)

WALK_RADIUS_M = 300.0
MAX_NEAR_PER_STOP = 20
CLOSE_LOOP_M = 200.0
MIRROR_RATIO = 0.5

SHAPE_UPDOWN = "updown"  # updowncd로 나눔
SHAPE_ONE_WAY = "one_way"
SHAPE_OUT_AND_BACK = "out_and_back"
SHAPE_CIRCULAR = "circular"

UPDOWN_DIRECTIONS: Mapping[str, str] = {"0": DIRECTION_UP, "1": DIRECTION_DOWN}

DEFAULT_MANIFEST = Path("data/raw/applyhome/manifest.jsonl")


# ---------------------------------------------------------------------------
# 단지 위치 (정류장 이름 기준, 근거가 있는 공고만)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ComplexPlace:
    complex_id: str  # 청약홈 공고번호 (manifest notice_id)
    name: str
    region: str
    stop_patterns: tuple[str, ...]
    city_codes: tuple[str, ...] = ("12",)
    note: str = ""


def danji_pattern(village: str, number: int) -> str:
    """마을·단지 번호 패턴. ('가락마을', 7)은 '가락마을7,8단지'·'종촌초등학교(가락마을6,7단지)'에

    맞고 '가락마을17,18단지'에는 맞지 않는다.
    """
    return rf"{re.escape(village)}(?:\d+[,.])*{number}(?:[,.]\d+)*단지"


COMPLEX_PLACES: tuple[ComplexPlace, ...] = (
    ComplexPlace(
        "2022000121",
        "가락마을7단지 중흥S-클래스 프라디움",
        "세종",
        (danji_pattern("가락마을", 7),),
        note="단지 이름의 마을·단지 번호와 같은 정류장",
    ),
    ComplexPlace(
        "2022000120",
        "가락마을6단지 중흥S-클래스 프라디움",
        "세종",
        (danji_pattern("가락마을", 6),),
        note="단지 이름의 마을·단지 번호와 같은 정류장",
    ),
    *(
        ComplexPlace(
            nid,
            f"세종 번암리 리치빌 {n}차",
            "세종",
            (r"^번암(?:아파트|삼거리|안동네)",),
            note="번암리(리 단위) 정류장 기준 근사. 단지 정확한 위치는 아님",
        )
        for nid, n in (("2024000731", 1), ("2024000732", 2), ("2024000733", 3))
    ),
)


# ---------------------------------------------------------------------------
# 스냅샷 행 → 정류장·노선 방향
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StopRecord:
    stop_id: str
    name: str
    lat: float | None
    lon: float | None
    node_no: str | None
    cities: tuple[str, ...]

    @property
    def coord(self) -> tuple[float, float] | None:
        return None if self.lat is None or self.lon is None else (self.lat, self.lon)


@dataclass(frozen=True)
class RouteMeta:
    route_id: str
    route_no: str
    route_type: str
    start_name: str
    end_name: str


@dataclass(frozen=True)
class RouteLine:
    route_id: str
    direction: str
    shape: str
    city_code: str
    stops: tuple[RouteStop, ...]
    lap_extension: int = 0

    @property
    def base_count(self) -> int:
        return len(self.stops) - self.lap_extension


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _coord(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f != 0.0 else None


def _updown(value: Any) -> str | None:
    text = _text(value)
    return text if text in UPDOWN_DIRECTIONS else None


def ordered_rows(rows: Iterable[Mapping[str, Any]], route_id: str) -> list[dict[str, Any]]:
    """nodeord 순 정렬. nodeord가 정수가 아니거나 겹치면 ValueError (순서를 지어내지 않는다)."""
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            order = int(row["nodeord"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"{route_id}: nodeord 값 오류 {row.get('nodeord')!r}") from None
        if not _text(row.get("nodeid")):
            raise ValueError(f"{route_id}: nodeord {order}에 nodeid 없음")
        out.append({**row, "nodeord": order})
    out.sort(key=lambda r: r["nodeord"])
    orders = [r["nodeord"] for r in out]
    if len(orders) != len(set(orders)):
        raise ValueError(f"{route_id}: nodeord 중복")
    return out


def _same_place(a: Mapping[str, Any], b: Mapping[str, Any], close_m: float) -> bool:
    if _text(a.get("nodeid")) == _text(b.get("nodeid")):
        return True
    if _text(a.get("nodenm")) and _text(a.get("nodenm")) == _text(b.get("nodenm")):
        return True
    ca = (_coord(a.get("gpslati")), _coord(a.get("gpslong")))
    cb = (_coord(b.get("gpslati")), _coord(b.get("gpslong")))
    if None in ca or None in cb:
        return False
    return haversine_m(ca, cb) <= close_m  # type: ignore[arg-type]


def classify_shape(
    rows: Sequence[Mapping[str, Any]],
    *,
    close_m: float = CLOSE_LOOP_M,
    mirror_ratio: float = MIRROR_RATIO,
) -> str:
    """방향 구분 없는 순서의 모양: one_way / out_and_back / circular (모듈 설명)."""
    if len(rows) < 3 or not _same_place(rows[0], rows[-1], close_m):
        return SHAPE_ONE_WAY
    names = [_text(r.get("nodenm")) for r in rows[:-1]]
    half = len(names) // 2
    first, second = set(names[:half]), names[half:]
    revisited = sum(1 for n in second if n in first)
    if second and revisited / len(second) >= mirror_ratio:
        return SHAPE_OUT_AND_BACK
    return SHAPE_CIRCULAR


def route_lines(
    route_id: str,
    rows: Iterable[Mapping[str, Any]],
    *,
    city_code: str,
    close_m: float = CLOSE_LOOP_M,
    mirror_ratio: float = MIRROR_RATIO,
    wrap_circular: bool = False,
) -> tuple[list[RouteLine], list[str]]:
    """한 노선의 경유 정류소 행 → 방향별 RouteLine과 참고 메모."""
    ordered = ordered_rows(rows, route_id)
    notes: list[str] = []
    if not ordered:
        return [], [f"{route_id}: 경유 정류소 없음"]

    codes = [_updown(r.get("updowncd")) for r in ordered]
    present = {c for c in codes if c is not None}
    if None in codes and present:
        notes.append(f"{route_id}: 일부 행에만 updowncd가 있어 방향 구분 없이 처리")
    if None not in codes and len(present) > 1:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for code, row in zip(codes, ordered, strict=True):
            groups[code].append(row)  # type: ignore[index]
        switches = sum(1 for a, b in zip(codes, codes[1:], strict=False) if a != b)
        if switches != len(groups) - 1:
            notes.append(f"{route_id}: updowncd가 번갈아 나옴 (방향 구간 {switches + 1}개)")
        lines = [
            RouteLine(
                route_id=route_id,
                direction=UPDOWN_DIRECTIONS[code],
                shape=SHAPE_UPDOWN,
                city_code=city_code,
                stops=tuple(
                    RouteStop(route_id, UPDOWN_DIRECTIONS[code], _text(r["nodeid"]), r["nodeord"])
                    for r in group
                ),
            )
            for code, group in sorted(groups.items())
        ]
        return lines, notes

    shape = classify_shape(ordered, close_m=close_m, mirror_ratio=mirror_ratio)
    direction = DIRECTION_CIRCULAR if shape == SHAPE_CIRCULAR else DIRECTION_WHOLE
    stops = [RouteStop(route_id, direction, _text(r["nodeid"]), r["nodeord"]) for r in ordered]
    extension: list[RouteStop] = []
    if shape == SHAPE_CIRCULAR and wrap_circular:
        last_seq = stops[-1].seq
        extension = [
            RouteStop(route_id, direction, s.stop_id, last_seq + i)
            for i, s in enumerate(stops[1:-1], 1)
        ]
    line = RouteLine(
        route_id=route_id,
        direction=direction,
        shape=shape,
        city_code=city_code,
        stops=tuple(stops + extension),
        lap_extension=len(extension),
    )
    return [line], notes


# ---------------------------------------------------------------------------
# 걷기 반경: 격자 + 하버사인
# ---------------------------------------------------------------------------

# 칸 크기는 haversine_m과 같은 지구 반지름으로 계산하고 1% 여유를 둔다. 미터/도 값이 더 크면
# 칸이 반경보다 작아져, 남북으로 반경 바로 안쪽인 쌍이 두 칸 건너에 놓여 3×3 탐색에서 빠진다.
_M_PER_DEG_LAT = EARTH_RADIUS_M * math.pi / 180.0
_GRID_SLACK = 1.01


class StopGrid:
    """좌표가 있는 정류장을 반경 크기 격자에 넣어 반경 검색을 3×3 칸으로 줄인다."""

    def __init__(self, stops: Iterable[StopRecord], radius_m: float) -> None:
        if radius_m <= 0:
            raise ValueError("radius_m은 0보다 커야 한다")
        self.radius_m = radius_m
        self._stops = [s for s in stops if s.coord is not None]
        max_lat = max((abs(s.lat) for s in self._stops if s.lat is not None), default=0.0)
        cell_m = radius_m * _GRID_SLACK
        self._dlat = cell_m / _M_PER_DEG_LAT
        # 경도 칸은 가장 높은 위도 기준(칸이 반경보다 작아지지 않게)
        self._dlon = cell_m / (_M_PER_DEG_LAT * max(math.cos(math.radians(max_lat)), 1e-6))
        self._cells: dict[tuple[int, int], list[StopRecord]] = defaultdict(list)
        for s in self._stops:
            self._cells[self._cell(s.lat, s.lon)].append(s)  # type: ignore[arg-type]

    def _cell(self, lat: float, lon: float) -> tuple[int, int]:
        return (math.floor(lat / self._dlat), math.floor(lon / self._dlon))

    def within(self, coord: tuple[float, float]) -> list[tuple[float, StopRecord]]:
        """coord에서 반경 안 정류장 (거리, 정류장), 가까운 순."""
        ci, cj = self._cell(*coord)
        found = []
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for s in self._cells.get((ci + di, cj + dj), ()):
                    d = haversine_m(coord, s.coord)  # type: ignore[arg-type]
                    if d <= self.radius_m:
                        found.append((d, s))
        found.sort(key=lambda x: (x[0], x[1].stop_id))
        return found

    @property
    def stops(self) -> list[StopRecord]:
        return list(self._stops)


def near_pairs(
    stops: Iterable[StopRecord],
    *,
    radius_m: float = WALK_RADIUS_M,
    max_per_stop: int = MAX_NEAR_PER_STOP,
) -> list[dict[str, Any]]:
    """반경 안 정류장 쌍 [{a, b, distance_m}] (a < b, 쌍마다 하나).

    정류장마다 가까운 max_per_stop개 안에 드는 쌍만 남긴다(어느 한쪽 기준이면 남김). 그래서
    관계 수는 정류장 수 × max_per_stop을 넘지 않는다.
    """
    grid = StopGrid(stops, radius_m)
    pairs: dict[tuple[str, str], float] = {}
    for s in grid.stops:
        neighbours = [(d, o) for d, o in grid.within(s.coord) if o.stop_id != s.stop_id]  # type: ignore[arg-type]
        for d, o in neighbours[:max_per_stop]:
            key = (s.stop_id, o.stop_id) if s.stop_id < o.stop_id else (o.stop_id, s.stop_id)
            pairs[key] = round(d, 1)
    return [{"a": a, "b": b, "distance_m": d} for (a, b), d in sorted(pairs.items())]


def anchor_stops(
    stops: Iterable[StopRecord],
    patterns: Sequence[str],
    city_codes: Sequence[str] = (),
) -> list[StopRecord]:
    """이름이 패턴 중 하나와 맞는 정류장 (city_codes가 있으면 그 도시 노선의 정류장만)."""
    compiled = [re.compile(p) for p in patterns]
    wanted = set(city_codes)
    return sorted(
        (
            s
            for s in stops
            if any(c.search(s.name) for c in compiled)
            and (not wanted or wanted.intersection(s.cities))
        ),
        key=lambda s: s.stop_id,
    )


def place_stops(anchors: Sequence[StopRecord], grid: StopGrid) -> dict[str, float]:
    """기준 정류장(거리 0)과 그 반경 안 정류장 → {stop_id: 가장 가까운 기준 정류장까지 거리}."""
    out: dict[str, float] = {a.stop_id: 0.0 for a in anchors}
    for a in anchors:
        if a.coord is None:
            continue
        for d, s in grid.within(a.coord):
            if d < out.get(s.stop_id, math.inf):
                out[s.stop_id] = round(d, 1)
    return out


# ---------------------------------------------------------------------------
# 스냅샷 → 노선망
# ---------------------------------------------------------------------------


@dataclass
class Network:
    cities: list[str]
    stops: dict[str, StopRecord]
    lines: list[RouteLine]
    meta: dict[str, RouteMeta]
    raw_rows: dict[str, int]  # 도시별 경유 정류소 원값 행 수
    listed_routes: dict[str, int]  # 도시별 노선 목록 수
    missing_routes: dict[str, list[str]] = field(default_factory=dict)  # 스냅샷 없음
    empty_routes: dict[str, list[str]] = field(default_factory=dict)  # 경유 정류소 0건
    notes: list[str] = field(default_factory=list)

    def route_stops(self) -> list[RouteStop]:
        return [rs for line in self.lines for rs in line.stops]

    def expected_counts(self) -> dict[str, dict[str, int]]:
        out: dict[str, dict[str, int]] = {}
        for city in self.cities:
            lines = [ln for ln in self.lines if ln.city_code == city]
            out[city] = {
                "stops": sum(1 for s in self.stops.values() if city in s.cities),
                "route_directions": len(lines),
                "routes": len({ln.route_id for ln in lines}),
                "lap_extension": sum(ln.lap_extension for ln in lines),
                "stops_at": sum(len(ln.stops) for ln in lines),
            }
        return out


def build_network(
    raw_dir: Path = DEFAULT_RAW_DIR,
    cities: Sequence[str] | None = None,
    *,
    wrap_circular: bool = False,
) -> Network:
    """최신 스냅샷으로 노선망을 만든다. 노선 목록 스냅샷이 없는 도시는 FileNotFoundError."""
    cities = list(cities or DEFAULT_CITIES)
    stops: dict[str, dict[str, Any]] = {}
    stop_cities: dict[str, set[str]] = defaultdict(set)
    lines: list[RouteLine] = []
    meta: dict[str, RouteMeta] = {}
    raw_rows: dict[str, int] = {}
    listed: dict[str, int] = {}
    missing: dict[str, list[str]] = {}
    empty: dict[str, list[str]] = {}
    notes: list[str] = []

    for city in cities:
        routes = latest_snapshot(raw_dir, ROUTE_SERVICE, city, OP_ROUTES)
        if routes is None:
            raise FileNotFoundError(
                f"{snapshot_dir(raw_dir, ROUTE_SERVICE, city, OP_ROUTES)}에 노선 목록 스냅샷이 "
                "없습니다. 먼저 python -m housing_rag.sources.tago 를 실행하세요."
            )
        route_ids = list(dict.fromkeys(_text(r.get("routeid")) for r in routes.items))
        listed[city] = len(route_ids)
        raw_rows[city] = 0
        for r in routes.items:
            rid = _text(r.get("routeid"))
            meta[rid] = RouteMeta(
                route_id=rid,
                route_no=_text(r.get("routeno")),
                route_type=_text(r.get("routetp")),
                start_name=_text(r.get("startnodenm")),
                end_name=_text(r.get("endnodenm")),
            )
        for rid in route_ids:
            snap = latest_snapshot(raw_dir, ROUTE_SERVICE, city, OP_ROUTE_STOPS, rid)
            if snap is None:
                missing.setdefault(city, []).append(rid)
                continue
            if not snap.items:
                empty.setdefault(city, []).append(rid)
                continue
            raw_rows[city] += len(snap.items)
            route_line_list, line_notes = route_lines(
                rid, snap.items, city_code=city, wrap_circular=wrap_circular
            )
            lines.extend(route_line_list)
            notes.extend(line_notes)
            for row in snap.items:
                sid = _text(row["nodeid"])
                stop_cities[sid].add(city)
                rec = {
                    "name": _text(row.get("nodenm")),
                    "lat": _coord(row.get("gpslati")),
                    "lon": _coord(row.get("gpslong")),
                    "node_no": _text(row.get("nodeno")) or None,
                }
                prev = stops.setdefault(sid, rec)
                if prev != rec:
                    notes.append(f"정류장 {sid}: 노선마다 이름·좌표가 다름 (처음 값 사용)")

    records = {
        sid: StopRecord(
            stop_id=sid,
            name=v["name"],
            lat=v["lat"],
            lon=v["lon"],
            node_no=v["node_no"],
            cities=tuple(sorted(stop_cities[sid])),
        )
        for sid, v in stops.items()
    }
    no_coord = sum(1 for s in records.values() if s.coord is None)
    if no_coord:
        notes.append(f"좌표 없는 정류장 {no_coord}개: 노선 순서에는 쓰고 NEAR에서는 뺌")
    return Network(
        cities=cities,
        stops=records,
        lines=lines,
        meta=meta,
        raw_rows=raw_rows,
        listed_routes=listed,
        missing_routes=missing,
        empty_routes=empty,
        notes=list(dict.fromkeys(notes)),
    )


@dataclass(frozen=True)
class PlaceAnchor:
    kind: str  # 'complex' | 'destination'
    key: str  # complex_id 또는 통근지 이름
    anchors: tuple[str, ...]  # 기준 정류장 ID
    near: Mapping[str, float]  # NEAR로 이을 정류장 → 거리(m)


def anchor_places(
    network: Network,
    *,
    complexes: Sequence[ComplexPlace] = COMPLEX_PLACES,
    destinations: Sequence[Place] = DEFAULT_GAZETTEER.places,
    radius_m: float = WALK_RADIUS_M,
) -> list[PlaceAnchor]:
    grid = StopGrid(network.stops.values(), radius_m)
    all_stops = list(network.stops.values())
    out: list[PlaceAnchor] = []
    for kind, key, patterns, cities in [
        *(("complex", c.complex_id, c.stop_patterns, c.city_codes) for c in complexes),
        *(("destination", d.name, d.stop_patterns, d.city_codes) for d in destinations),
    ]:
        anchors = anchor_stops(all_stops, patterns, cities)
        out.append(
            PlaceAnchor(
                kind=kind,
                key=key,
                anchors=tuple(a.stop_id for a in anchors),
                near=place_stops(anchors, grid),
            )
        )
    return out


# ---------------------------------------------------------------------------
# 적재·대조
# ---------------------------------------------------------------------------


def network_rows(
    network: Network,
    places: Sequence[PlaceAnchor],
    *,
    complexes: Sequence[ComplexPlace] = COMPLEX_PLACES,
    destinations: Sequence[Place] = DEFAULT_GAZETTEER.places,
    radius_m: float = WALK_RADIUS_M,
    max_per_stop: int = MAX_NEAR_PER_STOP,
) -> dict[str, Any]:
    """load_transit_network에 넘길 행. 기준 정류장을 못 찾은 장소는 노드를 만들지 않는다."""
    stops = [
        {
            "stop_id": s.stop_id,
            "name": s.name,
            "lat": s.lat,
            "lon": s.lon,
            "node_no": s.node_no,
            "cities": list(s.cities),
        }
        for s in sorted(network.stops.values(), key=lambda s: s.stop_id)
    ]
    rds = []
    for ln in network.lines:
        m = network.meta.get(ln.route_id) or RouteMeta(ln.route_id, "", "", "", "")
        rds.append(
            {
                "route_id": ln.route_id,
                "direction": ln.direction,
                "route_no": m.route_no,
                "route_type": m.route_type,
                "city_code": ln.city_code,
                "shape": ln.shape,
                "start_name": m.start_name,
                "end_name": m.end_name,
                "lap_extension": ln.lap_extension,
            }
        )
    anchored = {p.key: p for p in places if p.anchors}
    complex_rows = [
        {"complex_id": c.complex_id, "region": c.region, "name": c.name, "note": c.note}
        for c in complexes
        if c.complex_id in anchored
    ]
    dest_rows = [{"name": d.name, "note": d.note} for d in destinations if d.name in anchored]
    place_near = [
        {"kind": p.kind, "key": p.key, "stop_id": sid, "distance_m": d}
        for p in places
        if p.anchors
        for sid, d in sorted(p.near.items())
    ]
    return {
        "cities": list(network.cities),
        "stops": stops,
        "route_directions": rds,
        "route_stops": network.route_stops(),
        "stop_near": near_pairs(
            network.stops.values(), radius_m=radius_m, max_per_stop=max_per_stop
        ),
        "complexes": complex_rows,
        "destinations": dest_rows,
        "place_near": place_near,
    }


def expected_place_near(places: Sequence[PlaceAnchor]) -> dict[str, int]:
    """장소별 NEAR 기대 수 (transit_counts의 'places'와 같은 키). 기준 정류장 없는 장소는 뺀다."""
    return {f"{p.kind}:{p.key}": len(p.near) for p in places if p.anchors}


def reconcile(
    network: Network,
    actual: Mapping[str, Mapping[str, int]],
    *,
    expected_stop_near: int | None = None,
    places: Sequence[PlaceAnchor] | None = None,
) -> list[str]:
    """그래프 수(actual, commute_cypher.transit_counts) ↔ 스냅샷 기대값. 불일치 목록.

    actual에 '*'(출처 전체 수)가 있으면 이번 노선망 밖의 정류장·노선 방향이 남았는지도 본다.
    places를 주면 장소별 NEAR 수를 비교한다(그래프에만 있는 장소 NEAR도 불일치).
    """
    problems: list[str] = []
    totals = actual.get("*", {})
    for key, value in (("stops", len(network.stops)), ("route_directions", len(network.lines))):
        if key in totals and totals[key] != value:
            problems.append(f"전체 {key}: 그래프 {totals[key]} ≠ 스냅샷 {value}")
    for city, expected in network.expected_counts().items():
        got = actual.get(city, {})
        for key, value in expected.items():
            if got.get(key) != value:
                problems.append(f"{city} {key}: 그래프 {got.get(key)} ≠ 스냅샷 {value}")
        base = expected["stops_at"] - expected["lap_extension"]
        if base != network.raw_rows.get(city):
            problems.append(
                f"{city}: STOPS_AT-이어붙임 {base} ≠ 경유 정류소 원값 행 "
                f"{network.raw_rows.get(city)}"
            )
        accounted = (
            expected["routes"]
            + len(network.empty_routes.get(city, []))
            + len(network.missing_routes.get(city, []))
        )
        if accounted != network.listed_routes.get(city):
            problems.append(
                f"{city}: 노선 목록 {network.listed_routes.get(city)}개 중 {accounted}개만 설명됨"
            )
    if expected_stop_near is not None:
        got_near = actual.get("*", {}).get("stop_near")
        if got_near != expected_stop_near:
            problems.append(f"정류장 NEAR: 그래프 {got_near} ≠ 계산 {expected_stop_near}")
    if places is not None:
        want = expected_place_near(places)
        got_places = actual.get("places", {})
        for key in sorted(set(want) | set(got_places)):
            if want.get(key, 0) != got_places.get(key, 0):
                problems.append(
                    f"장소 NEAR {key}: 그래프 {got_places.get(key, 0)} ≠ 계산 {want.get(key, 0)}"
                )
    return problems


TARGET_LOCAL = "local"
TARGET_AURA = "aura"
TARGETS = (TARGET_LOCAL, TARGET_AURA)


def neo4j_settings(
    env_file: str | Path = ".env", *, target: str = TARGET_LOCAL
) -> tuple[str, tuple[str, str]]:
    """적재 대상 Neo4j 접속 정보: 환경 변수 → .env → 기본값.

    local: NEO4J_URI·USER·PASSWORD, 없으면 docker compose 기본값(.env.example).
    aura: AURA_NEO4J_URI·USERNAME·PASSWORD (Aura 콘솔이 내려 주는 접속 정보 파일 이름 그대로).
    기본값이 없다: URI나 비밀번호가 비면 ValueError(로컬 기본 비밀번호로 Aura에 붙지 않는다).
    """
    file_values: dict[str, str | None] = {}
    if Path(env_file).exists():
        from dotenv import dotenv_values

        file_values = dotenv_values(env_file)

    def get(name: str, default: str = "") -> str:
        return (os.environ.get(name) or file_values.get(name) or default).strip()

    if target == TARGET_LOCAL:
        return get("NEO4J_URI", "bolt://localhost:7687"), (
            get("NEO4J_USER", "neo4j"),
            get("NEO4J_PASSWORD", "housing-dev-pw"),
        )
    if target == TARGET_AURA:
        uri, password = get("AURA_NEO4J_URI"), get("AURA_NEO4J_PASSWORD")
        missing = [
            n for n, v in (("AURA_NEO4J_URI", uri), ("AURA_NEO4J_PASSWORD", password)) if not v
        ]
        if missing:
            raise ValueError(f"Aura 접속 정보가 없습니다: {', '.join(missing)} (.env)")
        return uri, (get("AURA_NEO4J_USERNAME", "neo4j"), password)
    raise ValueError(f"알 수 없는 적재 대상: {target} ({'|'.join(TARGETS)})")


def mask_uri(uri: str) -> str:
    """로그용: 호스트 앞 3글자만 남긴다 (neo4j+s://abc***). 사용자·포트·경로는 지운다."""
    from urllib.parse import urlsplit

    parts = urlsplit(uri)
    host = parts.hostname or ""
    return f"{parts.scheme}://{host[:3]}***"


def redact_host(text: str, uri: str) -> str:
    """오류 문구에서 호스트를 가린다 (abc***). 드라이버 오류(ServiceUnavailable 등)는
    'Failed to DNS resolve address <host>:7687'처럼 호스트 전체를 싣는다."""
    from urllib.parse import urlsplit

    host = urlsplit(uri.strip()).hostname or ""
    if len(host) <= 3:
        return text
    return re.sub(re.escape(host), f"{host[:3]}***", text, flags=re.IGNORECASE)


def manifest_names(path: Path = DEFAULT_MANIFEST) -> dict[str, str]:
    if not path.exists():
        return {}
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            out[str(row["notice_id"])] = str(row.get("name") or "")
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print(*parts: object) -> None:
    print(*parts, flush=True)


def describe_option(
    option: CommuteOption,
    routes: Mapping[str, Mapping[str, Any]],
    stops: Mapping[str, str],
) -> str:
    if option.distance_kind == STRAIGHT_LINE:
        return f"직선거리 {option.distance_m:.0f} m (노선 확인 안 됨, straight_line=True)"
    r = routes.get(option.route_id, {})
    route = f"{r.get('route_no') or option.route_id}번({r.get('route_type') or '?'})"
    board = stops.get(option.board_stop_id, option.board_stop_id)
    alight = stops.get(option.alight_stop_id, option.alight_stop_id)
    return (
        f"{route} {option.direction} | 승차 {board}[{option.board_stop_id} #{option.board_seq}]"
        f" → 하차 {alight}[{option.alight_stop_id} #{option.alight_seq}]"
        f" | {stops_between(option)}정거장 | straight_line=False"
    )


def run_demo(
    driver: Any, complex_id: str, destination: str, *, region: str = "세종", top: int = 5
) -> int:
    from housing_rag.analytics.commute_cypher import (
        Neo4jCommuteRepository,
        list_direct_options,
        option_labels,
    )
    from housing_rag.analytics.tools import CommuteService
    from housing_rag.domain import ToolNeedsInfo

    service = CommuteService(
        Neo4jCommuteRepository(driver, timeout_s=10), destinations=DEFAULT_GAZETTEER
    )
    conditions = QueryConditions(region=region, commute_destination=destination, wants_commute=True)
    try:
        result = service.recommend(conditions)
    except ToolNeedsInfo as exc:
        _print(f"되묻기: {exc.user_message}")
        return 1
    names = manifest_names()
    routes, stop_names = option_labels(driver, result.options)
    _print(f"[{region} 단지 → {result.destination}] 단지별 최선 직행 {len(result.options)}개")
    for o in result.options:
        _print(
            f"  {o.complex_id} {names.get(o.complex_id, '')}: "
            f"{describe_option(o, routes, stop_names)}"
        )

    options = list_direct_options(driver, result.destination, [complex_id], limit=top)
    routes, stop_names = option_labels(driver, options)
    _print(
        f"\n[{complex_id} {names.get(complex_id, '')} → {result.destination}] 직행 후보 상위 {top}"
    )
    if not options:
        _print("  직행 노선 없음 (갈아타기는 범위 밖)")
    for i, o in enumerate(options, 1):
        _print(f"  {i}. {describe_option(o, routes, stop_names)}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TAGO 스냅샷 → Neo4j 통근 그래프 적재·대조")
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--cities", nargs="*", default=list(DEFAULT_CITIES))
    parser.add_argument("--dry-run", action="store_true", help="스냅샷 요약만 (Neo4j 안 씀)")
    parser.add_argument("--demo", metavar="COMPLEX_ID", help="적재 없이 이 단지의 통근 후보 출력")
    parser.add_argument("--to", default="정부세종청사", help="--demo 통근지")
    parser.add_argument("--top", type=int, default=5)
    parser.add_argument(
        "--wrap-circular", action="store_true", help="순환 노선에 한 바퀴 더 이어 붙여 적재"
    )
    parser.add_argument(
        "--target",
        choices=TARGETS,
        default=TARGET_LOCAL,
        help="적재·조회할 Neo4j: local(NEO4J_*, docker) | aura(AURA_NEO4J_*)",
    )
    args = parser.parse_args(argv)
    if not args.demo and not args.dry_run:
        partial = sorted(set(DEFAULT_CITIES) - set(args.cities))
        if partial:
            # 적재는 노선망 전체 교체다. 일부 도시만 넣으면 빠진 도시와 그 도시 정류장에 닿는
            # NEAR(도시 간 환승·장소 NEAR)가 지워진다.
            _print(
                f"오류: --cities에 기본 도시 {partial}이(가) 빠졌습니다. 적재는 노선망 전체를 "
                "한 번에 바꾸므로 일부 도시만 적재할 수 없습니다(--dry-run은 가능)."
            )
            return 2

    try:
        uri, auth = neo4j_settings(target=args.target)
    except ValueError as exc:
        _print(f"오류: {exc}")
        return 2
    if args.demo:
        from housing_rag.analytics.commute_cypher import connect_commute_driver

        try:
            driver = connect_commute_driver(uri, auth, timeout_s=10)
        except ValueError as exc:  # +ssc 등 검증을 끄는 URI
            _print(f"오류: {exc}")
            return 2
        try:
            return run_demo(driver, args.demo, args.to, top=args.top)
        except Exception as exc:  # noqa: BLE001 - 연결 실패 문구의 호스트를 가리고 종료 코드 2
            _print(f"조회 실패: {type(exc).__name__}: {redact_host(str(exc), uri)}")
            return 2
        finally:
            driver.close()

    try:
        network = build_network(args.raw_dir, args.cities, wrap_circular=args.wrap_circular)
    except (FileNotFoundError, ValueError) as exc:
        _print(f"오류: {exc}")
        return 2
    places = anchor_places(network)
    rows = network_rows(network, places)
    expected = network.expected_counts()
    for city, counts in expected.items():
        shapes: dict[str, int] = defaultdict(int)
        for ln in network.lines:
            if ln.city_code == city:
                shapes[ln.shape] += 1
        _print(
            f"[{city} {DEFAULT_CITIES.get(city, '')}] 노선 {network.listed_routes[city]} "
            f"(경유 정류소 없음 {len(network.empty_routes.get(city, []))}, "
            f"스냅샷 없음 {len(network.missing_routes.get(city, []))}) "
            f"정류장 {counts['stops']} 노선방향 {counts['route_directions']} "
            f"STOPS_AT {counts['stops_at']} (순환 이어붙임 {counts['lap_extension']}) "
            f"모양 {dict(shapes)}"
        )
    _print(f"정류장 NEAR {len(rows['stop_near'])}쌍 (반경 {WALK_RADIUS_M:.0f} m)")
    names = manifest_names()
    for p in places:
        label = names.get(p.key, "") if p.kind == "complex" else ""
        status = (
            f"기준 {len(p.anchors)}개, NEAR {len(p.near)}개"
            if p.anchors
            else "기준 정류장 없음(적재 안 함)"
        )
        _print(f"  {p.kind} {p.key} {label}: {status}")
    for note in network.notes[:20]:
        _print(f"  참고: {note}")
    if len(network.notes) > 20:
        _print(f"  참고 {len(network.notes) - 20}건 더")
    if args.dry_run:
        return 0

    from housing_rag.analytics.commute_cypher import load_transit_network, transit_counts
    from housing_rag.analytics.neo4j_conn import build_driver

    _print(f"적재 대상: {args.target} ({mask_uri(uri)})")
    try:
        # 서버 알림(빈 DB 첫 적재의 '속성 없음' 경고 등)은 끈다: 알림 본문에 DB 이름이 실리는데
        # Aura는 DB 이름이 인스턴스 호스트 ID다. 적재 결과는 아래 대조로 확인한다.
        driver = build_driver(uri, *auth, notifications_min_severity="OFF")
    except ValueError as exc:  # +ssc 등 검증을 끄는 URI
        _print(f"오류: {exc}")
        return 2
    try:
        load_transit_network(driver, **rows)
        actual = transit_counts(driver, network.cities)
    except Exception as exc:  # noqa: BLE001 - 적재 실패는 원인만 보여 주고 종료 코드 2
        _print(f"적재 실패: {type(exc).__name__}: {redact_host(str(exc), uri)}")
        return 2
    finally:
        driver.close()
    problems = reconcile(network, actual, expected_stop_near=len(rows["stop_near"]), places=places)
    if problems:
        for p in problems:
            _print(f"대조 불일치: {p}")
        return 1
    _print(
        "대조 통과: 도시별·전체 정류장, 노선 방향, STOPS_AT, 정류장 NEAR, 장소별 NEAR 수가 "
        "스냅샷과 같음"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
