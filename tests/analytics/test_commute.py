import math

import pytest

from housing_rag.analytics.commute import (
    childcare_for,
    find_direct_options,
    haversine_m,
    straight_line_candidates,
)
from housing_rag.domain import CommuteOption, QueryConditions, RouteStop


def line(route_id, direction, stop_ids, start=1):
    return [RouteStop(route_id, direction, sid, start + i) for i, sid in enumerate(stop_ids)]


def pairs(options):
    return [(o.complex_id, o.route_id, o.direction, o.board_seq, o.alight_seq) for o in options]


def test_simple_direct_route():
    stops = line("R1", "상행", ["S1", "S2", "S3", "S4"])
    opts = find_direct_options({"C1": ["S2"]}, ["S4"], stops)
    assert opts == [CommuteOption("C1", "R1", "상행", "S2", "S4", 2, 4, "route")]


def test_reverse_direction_is_excluded():
    # 상행: S1→S2→S3→S4, 하행: S4→S3→S2→S1
    stops = line("R1", "상행", ["S1", "S2", "S3", "S4"]) + line(
        "R1", "하행", ["S4", "S3", "S2", "S1"]
    )
    # 단지는 S3 근처, 통근지는 S1 근처 → 하행만 직행 (S3 seq2 → S1 seq4)
    opts = find_direct_options({"C1": ["S3"]}, ["S1"], stops, best_per_complex=False)
    assert pairs(opts) == [("C1", "R1", "하행", 2, 4)]


def test_only_reverse_order_available_gives_nothing():
    stops = line("R1", "상행", ["S1", "S2", "S3", "S4"])
    assert find_direct_options({"C1": ["S3"]}, ["S1"], stops) == []


def test_same_route_different_direction_not_mixed():
    # 상행에서 S3 승차, 하행에서 S1 하차 하는 조합은 직행이 아니다
    stops = line("R1", "상행", ["S0", "S3"]) + line("R1", "하행", ["S9", "S1"])
    assert find_direct_options({"C1": ["S3"]}, ["S1"], stops) == []


def test_circular_route_pairs_each_boarding_with_nearest_later_alight():
    # 순환: H(1) W(2) X(3) H(4) Y(5) Z(6) W(7)
    stops = line("R9", "순환", ["H", "W", "X", "H", "Y", "Z", "W"])
    opts = find_direct_options({"C1": ["H"]}, ["W"], stops, best_per_complex=False)
    # H@1 → W@2 (W@7 아님), H@4 → W@7. 나중 승차 H@4 를 앞선 하차 W@2 와 짝짓지 않는다.
    assert pairs(opts) == [("C1", "R9", "순환", 1, 2), ("C1", "R9", "순환", 4, 7)]

    best = find_direct_options({"C1": ["H"]}, ["W"], stops)
    assert pairs(best) == [("C1", "R9", "순환", 1, 2)]


def test_circular_route_later_boarding_without_later_alight_is_dropped():
    # A(1) H(2) X(3) W(4) Y(5) H(6) Z(7): H@6 뒤에는 W가 없다
    stops = line("R9", "순환", ["A", "H", "X", "W", "Y", "H", "Z"])
    opts = find_direct_options({"C1": ["H"]}, ["W"], stops, best_per_complex=False)
    assert pairs(opts) == [("C1", "R9", "순환", 2, 4)]


def test_seq_order_not_input_order_decides():
    stops = [RouteStop("R1", "상행", "W", 5), RouteStop("R1", "상행", "H", 2)]
    assert pairs(find_direct_options({"C1": ["H"]}, ["W"], stops)) == [("C1", "R1", "상행", 2, 5)]


def test_dedupe_per_complex_keeps_fewest_stops():
    stops = line("R1", "상행", ["H", "a", "b", "W"]) + line("R2", "상행", ["H", "W"])
    opts = find_direct_options({"C1": ["H"], "C2": ["a"]}, ["W"], stops)
    # C1: R1 3정거장 vs R2 1정거장 → R2. C2: R1 a(2)→W(4) 2정거장
    assert pairs(opts) == [("C1", "R2", "상행", 1, 2), ("C2", "R1", "상행", 2, 4)]


def test_stop_near_both_ends_is_not_a_trip():
    stops = line("R1", "상행", ["S", "T", "S"])
    assert find_direct_options({"C1": ["S"]}, ["S"], stops) == []


def test_duplicate_seq_on_a_line_is_rejected():
    stops = [RouteStop("R1", "상행", "A", 1), RouteStop("R1", "상행", "B", 1)]
    with pytest.raises(ValueError):
        find_direct_options({"C1": ["A"]}, ["B"], stops)


def test_haversine_one_degree_on_equator():
    # 적도에서 경도 1도 = 2πR/360 = 6,371,000 × π / 180 ≈ 111,194.93 m
    assert haversine_m((0.0, 0.0), (0.0, 1.0)) == pytest.approx(6_371_000 * math.pi / 180)
    assert haversine_m((36.5, 127.0), (36.5, 127.0)) == 0.0


def test_straight_line_candidates_are_marked_and_sorted():
    dest = (0.0, 0.0)
    coords = {"FAR": (0.0, 1.0), "NEAR": (0.0, 0.5), "OUT": (0.0, 2.0)}
    cands = straight_line_candidates(coords, dest, max_distance_m=120_000)
    assert [c.complex_id for c in cands] == ["NEAR", "FAR"]
    assert all(c.distance_kind == "straight_line" for c in cands)
    assert all(c.route_id == "" for c in cands)
    assert len(straight_line_candidates(coords, dest, limit=1)) == 1


def test_straight_line_candidates_carry_distance_in_whole_metres():
    # 적도에서 경도 0.5도 = 6,371,000 × π / 360 = 55,597.46… → 55,597 m
    #            경도 1도 = 6,371,000 × π / 180 = 111,194.93… → 111,195 m
    cands = straight_line_candidates({"FAR": (0.0, 1.0), "NEAR": (0.0, 0.5)}, (0.0, 0.0))
    assert [(c.complex_id, c.distance_m) for c in cands] == [
        ("NEAR", 55_597.0),
        ("FAR", 111_195.0),
    ]
    assert isinstance(cands[0].distance_m, float)


def test_straight_line_limit_uses_unrounded_distance():
    # 상한 55,597.3 m: NEAR 실제 거리 55,597.46 m는 반올림하면 55,597이지만 상한을 넘는다
    cands = straight_line_candidates({"NEAR": (0.0, 0.5)}, (0.0, 0.0), max_distance_m=55_597.3)
    assert cands == []


def test_route_options_have_no_distance():
    stops = line("R1", "상행", ["S1", "S2"])
    assert find_direct_options({"C1": ["S1"]}, ["S2"], stops)[0].distance_m is None


def test_childcare_lookup_only_when_requested():
    calls = []

    def lookup(cid):
        calls.append(cid)
        return [f"{cid}-어린이집"]

    assert childcare_for(QueryConditions(wants_childcare=False), ["C1"], lookup) == {}
    assert calls == []
    got = childcare_for(QueryConditions(wants_childcare=True), ["C1", "C1", "C2"], lookup)
    assert got == {"C1": ("C1-어린이집",), "C2": ("C2-어린이집",)}
    assert calls == ["C1", "C2"]
