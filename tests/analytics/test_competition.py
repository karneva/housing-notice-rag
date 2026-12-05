"""경쟁률 비교 테스트. 기대값은 모두 계획서 규칙으로 손계산한 값이다."""

import math
from datetime import date, timedelta

import pytest

from housing_rag.analytics.competition import (
    UnknownSupplyTypeError,
    compare_competition,
    latest_stats_before,
    rank_similar_regions,
)
from housing_rag.domain import (
    CompetitionRecord,
    NoticeCounts,
    QueryConditions,
    RegionStats,
    ToolNeedsInfo,
)

AS_OF = date(2026, 1, 1)
NEWLYWED = "신혼부부 특별공급"


def rec(
    notice_id,
    supply,
    applicants,
    *,
    region="세종",
    supply_type=NEWLYWED,
    housing_type="084A",
    notice_date=date(2025, 6, 1),
    unit="housing_type",
):
    return CompetitionRecord(
        notice_id=notice_id,
        region=region,
        notice_date=notice_date,
        supply_type=supply_type,
        housing_type=housing_type,
        supply_count=supply,
        applicant_count=applicants,
        aggregation_unit=unit,
    )


def cond(region="세종", supply_types=(NEWLYWED,), **kw):
    return QueryConditions(region=region, supply_types=supply_types, wants_competition=True, **kw)


def compare(records, stats=(), **kw):
    # 이 파일은 확장 순서·표준화 거리 계산을 본다. 거리 상한·공표 지연·기본 조회 기간은
    # test_competition_window.py에서 따로 본다.
    kw.setdefault("min_samples", 1)
    kw.setdefault("max_distance", None)
    kw.setdefault("lookback_years", None)
    return compare_competition(kw.pop("conditions", cond()), records, stats, as_of=AS_OF, **kw)


# ---------------------------------------------------------------------------
# 집계 규칙
# ---------------------------------------------------------------------------


def test_aggregate_is_total_applicants_over_total_supply_not_mean_of_ratios():
    # 공급 10/접수 50 (5.0배), 공급 30/접수 30 (1.0배)
    # 집계 = 80 / 40 = 2.0, 평균이었다면 (5.0 + 1.0) / 2 = 3.0
    r = compare([rec("N1", 10, 50), rec("N2", 30, 30)])
    assert r.total_supply == 40
    assert r.total_applicants == 80
    assert r.aggregate_ratio == 2.0
    assert r.per_notice_ratios == {"N1": 5.0, "N2": 1.0}
    assert r.sample_size == 2
    assert r.included_notice_ids == ("N1", "N2")
    assert r.exclusions == ()
    assert r.regions == ("세종",)
    assert r.expansion_reason is None


def test_rows_of_one_notice_are_summed_before_dividing():
    # N1: 084A 5/20, 059B 5/30 → 50/10 = 5.0
    r = compare([rec("N1", 5, 20, housing_type="084A"), rec("N1", 5, 30, housing_type="059B")])
    assert r.per_notice_ratios == {"N1": 5.0}
    assert (r.total_supply, r.total_applicants) == (10, 50)


def test_aliases_of_the_same_supply_type_are_combined():
    r = compare(
        [
            rec("N1", 4, 8, supply_type="신혼부부", housing_type="084A"),
            rec("N1", 6, 12, supply_type="신혼부부특별공급", housing_type="059B"),
        ]
    )
    # (8 + 12) / (4 + 6) = 2.0
    assert r.per_notice_ratios == {"N1": 2.0}


def test_other_supply_types_are_ignored_not_excluded():
    r = compare([rec("N1", 10, 50), rec("N1", 100, 1000, supply_type="일반공급 1순위")])
    assert (r.total_supply, r.total_applicants) == (10, 50)
    assert r.exclusions == ()


def test_empty_supply_type_condition_means_all_mapped_types():
    r = compare(
        [rec("N1", 10, 50), rec("N1", 30, 30, supply_type="생애최초")],
        conditions=cond(supply_types=()),
    )
    # (50 + 30) / (10 + 30) = 2.0
    assert r.per_notice_ratios == {"N1": 2.0}


# ---------------------------------------------------------------------------
# 제외 사유
# ---------------------------------------------------------------------------


def test_incomparable_notices_are_excluded_with_reasons():
    records = [
        rec("N1", 10, 50),
        rec("N2", 30, 30),
        rec("N3", 10, 10, unit="supply_type"),  # 집계 단위 다름
        rec("N4", 10, None),  # 접수 건수 없음
        rec("N5", 0, 0),  # 공급 0
        rec("N6", None, 5),  # 공급 없음
        rec("N7", 5, 5, supply_type="특별공급(기타)"),  # 매핑 불가
    ]
    r = compare(records)

    assert r.included_notice_ids == ("N1", "N2")
    assert (r.total_supply, r.total_applicants, r.aggregate_ratio) == (40, 80, 2.0)
    reasons = {e.notice_id: e.reason for e in r.exclusions}
    assert set(reasons) == {"N3", "N4", "N5", "N6", "N7"}
    assert "집계 단위" in reasons["N3"]
    assert "접수 건수" in reasons["N4"] and "경쟁률 계산 안 함" in reasons["N4"]
    assert "공급 세대수" in reasons["N5"]
    assert "공급 세대수" in reasons["N6"]
    assert "매핑 불가" in reasons["N7"] and "특별공급(기타)" in reasons["N7"]
    assert "N4" not in r.per_notice_ratios


def test_one_bad_row_excludes_the_whole_notice():
    # 주택형 하나라도 접수 건수가 없으면 그 공고의 분모·분자가 어긋나므로 공고 전체 제외
    r = compare([rec("N1", 10, 50, housing_type="084A"), rec("N1", 10, None, housing_type="059B")])
    assert r.included_notice_ids == ()
    assert r.aggregate_ratio is None
    assert r.total_supply == 0
    assert [e.notice_id for e in r.exclusions] == ["N1"]


def test_unmapped_row_in_notice_excludes_notice_even_when_target_rows_exist():
    # 매핑 불가 행이 대상 유형의 다른 표기일 수 있으므로 추측하지 않고 제외
    r = compare([rec("N1", 10, 50), rec("N1", 3, 3, supply_type="신혼희망", housing_type="059B")])
    assert r.included_notice_ids == ()
    assert "신혼희망" in r.exclusions[0].reason


def test_multiple_reasons_are_all_reported():
    r = compare([rec("N1", None, None, unit="supply_type")])
    reason = r.exclusions[0].reason
    assert "집계 단위" in reason and "공급 세대수" in reason and "접수 건수" in reason


def test_unknown_requested_supply_type_raises():
    with pytest.raises(UnknownSupplyTypeError):
        compare([rec("N1", 10, 50)], conditions=cond(supply_types=("신혼희망타운",)))


def test_unknown_supply_type_is_needs_info_with_user_facing_message():
    with pytest.raises(ToolNeedsInfo) as exc:
        compare([rec("N1", 10, 50)], conditions=cond(supply_types=("신혼희망타운",)))
    err = exc.value
    assert isinstance(err, UnknownSupplyTypeError)
    assert err.user_message == str(err)
    assert "신혼희망타운" in err.user_message
    lowered = err.user_message.lower()
    for internal in ("error", "mapper", "canonical", "alias", "frozenset", "none", "_"):
        assert internal not in lowered


# ---------------------------------------------------------------------------
# 기간과 미래 정보 누설
# ---------------------------------------------------------------------------


def test_notices_on_or_after_as_of_are_not_used():
    r = compare(
        [
            rec("N1", 10, 50, notice_date=date(2025, 12, 31)),
            rec("N2", 30, 30, notice_date=AS_OF),  # 기준일 당일 = 미래 정보
            rec("N3", 30, 30, notice_date=date(2026, 3, 1)),
        ]
    )
    assert r.included_notice_ids == ("N1",)
    assert r.exclusions == ()  # 비교 불가가 아니라 관심 범위 밖


def test_period_filter_is_inclusive():
    r = compare(
        [
            rec("N1", 10, 10, notice_date=date(2025, 1, 1)),
            rec("N2", 10, 20, notice_date=date(2025, 6, 30)),
            rec("N3", 10, 30, notice_date=date(2025, 7, 1)),
        ],
        conditions=cond(period_from=date(2025, 1, 1), period_to=date(2025, 6, 30)),
    )
    assert r.included_notice_ids == ("N1", "N2")


def test_no_region_condition_compares_nationwide():
    r = compare(
        [rec("N1", 10, 50, region="세종"), rec("N2", 30, 30, region="대전")],
        conditions=cond(region=None),
    )
    assert r.regions == ("대전", "세종")
    assert r.aggregate_ratio == 2.0


# ---------------------------------------------------------------------------
# 유사 지역 확장
# ---------------------------------------------------------------------------

STAT_DATE = date(2025, 6, 30)


def stat(region, ref_date=STAT_DATE, **kw):
    return RegionStats(region=region, ref_date=ref_date, **kw)


def migration(region, total, end=STAT_DATE):
    """순이동 12개월(월말 기준일, 달마다 total/12). 지표는 12개월 합 = total."""
    rows = []
    year, month = end.year, end.month
    for _ in range(12):
        last = date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)
        rows.append(RegionStats(region=region, ref_date=last, net_migration=total / 12))
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return rows


def test_rank_distance_is_standardized_hand_computed():
    # 인구 10, 20, 30, 40 → 평균 25, 모표준편차 sqrt(125)
    # 대상(10)과 X(20)의 z 차이 = 10 / sqrt(125) ≈ 0.8944
    stats = [
        stat("T", population=10),
        stat("X", population=20),
        stat("Y", population=30),
        stat("Z", population=40),
    ]
    ranked = rank_similar_regions("T", stats, as_of=AS_OF, candidates=["X", "Y", "Z"])
    assert [s.region for s in ranked] == ["X", "Y", "Z"]
    assert ranked[0].distance == pytest.approx(10 / math.sqrt(125))
    assert ranked[2].distance == pytest.approx(30 / math.sqrt(125))
    assert ranked[0].indicators == ("population",)


def _expansion_fixture():
    # 원 단위 유클리드 거리면 A가 가깝다: A sqrt(10000²+9000²)≈13454, B 20000.
    # 표준화하면 순이동(분산 작음)의 차이가 커서 B가 가깝다.
    #  인구 300k,310k,320k,500k → 평균 357.5k, 분산 6,818,750,000
    #  순이동 0,9000,0,0 → 평균 2250, 분산 15,187,500
    #  B: 인구 z차 20000/sqrt(6.81875e9), 순이동 z차 0 → RMS = 그 값 / sqrt(2) ≈ 0.1713
    #  A: 인구 z차 10000/sqrt(6.81875e9) ≈ 0.1211, 순이동 9000/sqrt(15187500) ≈ 2.3094
    #     → sqrt((0.1211² + 2.3094²)/2) ≈ 1.6352
    #  C: 인구 z차 200000/sqrt(6.81875e9) ≈ 2.4220 → /sqrt(2) ≈ 1.7127
    stats = [
        stat("세종", population=300_000),
        stat("A", population=310_000),
        stat("B", population=320_000),
        stat("C", population=500_000),
        *migration("세종", 0),
        *migration("A", 9_000),
        *migration("B", 0),
        *migration("C", 0),
    ]
    records = [
        rec("S1", 10, 50),  # 세종 1건 < 기준 3건
        rec("A1", 10, 10, region="A"),
        rec("B1", 20, 40, region="B"),
        rec("B2", 20, 0, region="B", unit="supply_type"),  # 확장 지역의 제외 공고
        rec("C1", 10, 100, region="C"),
        rec("C2", 10, None, region="C"),  # 선택 안 된 지역의 제외는 보고하지 않는다
    ]
    return stats, records


def test_expansion_picks_nearest_standardized_region():
    stats, records = _expansion_fixture()
    r = compare(records, stats, min_samples=3, max_expansion_regions=1)

    assert r.regions == ("세종", "B")
    # S1 10/50, B1 20/40 → 90 / 30 = 3.0
    assert r.included_notice_ids == ("B1", "S1")  # (공고일, ID) 순
    assert (r.total_supply, r.total_applicants, r.aggregate_ratio) == (30, 90, 3.0)
    assert [e.notice_id for e in r.exclusions] == ["B2"]
    assert r.sample_size == 2

    reason = r.expansion_reason
    assert reason is not None
    assert "1건" in reason and "3건" in reason
    assert "인구" in reason and "순이동" in reason
    assert "가구 수" not in reason and "통근 접근성" not in reason  # 값이 없는 지표
    assert "2026-01-01 이전" in reason
    assert "B(거리 0.17)" in reason


def test_expansion_order_and_limit():
    stats, records = _expansion_fixture()
    r = compare(records, stats, min_samples=3, max_expansion_regions=2)
    assert r.regions == ("세종", "B", "A")
    ranked = rank_similar_regions("세종", stats, as_of=AS_OF, candidates=["A", "B", "C"])
    assert [s.region for s in ranked] == ["B", "A", "C"]
    assert ranked[0].distance == pytest.approx(20_000 / math.sqrt(6_818_750_000) / math.sqrt(2))
    assert ranked[1].distance == pytest.approx(
        math.sqrt(
            ((10_000 / math.sqrt(6_818_750_000)) ** 2 + (9_000 / math.sqrt(15_187_500)) ** 2) / 2
        )
    )


def test_no_expansion_when_target_has_enough_samples():
    stats, records = _expansion_fixture()
    r = compare(records, stats, min_samples=1)
    assert r.regions == ("세종",)
    assert r.expansion_reason is None
    assert r.included_notice_ids == ("S1",)


def test_regions_without_comparable_notices_are_not_expansion_candidates():
    stats = [stat("세종", population=100), stat("A", population=101), stat("B", population=200)]
    records = [rec("S1", 10, 10), rec("A1", 10, None, region="A"), rec("B1", 10, 20, region="B")]
    r = compare(records, stats, min_samples=3, max_expansion_regions=1)
    # A가 지표상 더 가깝지만 비교 가능 공고가 없다
    assert r.regions == ("세종", "B")


def test_future_region_stats_are_not_used_for_similarity():
    # 기준일 이후 지표만 보면 B가 세종과 똑같지만, 기준일 이전 지표로는 A가 가깝다.
    stats = [
        stat("세종", population=300_000),
        stat("A", population=330_000),
        stat("B", ref_date=date(2025, 6, 30), population=900_000),
        stat("B", ref_date=date(2026, 6, 30), population=300_000),  # 미래
        stat("D", ref_date=date(2026, 2, 1), population=300_000),  # 미래 지표만 있음
    ]
    records = [
        rec("S1", 10, 10),
        rec("A1", 10, 20, region="A"),
        rec("B1", 10, 30, region="B"),
        rec("D1", 10, 40, region="D"),
        rec("B9", 10, 99, region="B", notice_date=date(2026, 5, 1)),  # 미래 공고
    ]
    r = compare(records, stats, min_samples=3, max_expansion_regions=1)
    assert r.regions == ("세종", "A")

    r2 = compare(records, stats, min_samples=3, max_expansion_regions=5)
    assert r2.regions == ("세종", "A", "B")  # D는 기준일 이전 지표가 없어 후보가 아님
    assert "B9" not in r2.included_notice_ids
    assert latest_stats_before(stats, AS_OF)["B"].population == 900_000


def test_no_expansion_when_target_has_no_stats():
    records = [rec("S1", 10, 10), rec("A1", 10, 20, region="A")]
    r = compare(records, [stat("A", population=1)], min_samples=3)
    assert r.regions == ("세종",)
    assert r.expansion_reason is None


def test_target_region_with_zero_notices_still_reported():
    stats, records = _expansion_fixture()
    r = compare(
        [x for x in records if x.region != "세종"], stats, min_samples=1, max_expansion_regions=1
    )
    # 세종 0건 < 1건 → B로 확장
    assert r.regions == ("세종", "B")
    assert "0건" in r.expansion_reason


# ---------------------------------------------------------------------------
# 리뷰 지적 회귀 테스트
# ---------------------------------------------------------------------------


def test_non_target_label_row_does_not_exclude_notice():
    # '일반공급'은 특정 유형이 아닌 상위 구분 행 → 행 단위로 무시, 신혼부부 행은 그대로 비교
    r = compare(
        [
            rec("N1", 10, 50),
            rec("N1", 100, 900, supply_type="일반공급"),
            rec("N1", 40, 60, supply_type="특별공급", housing_type="합계"),
        ]
    )
    assert r.included_notice_ids == ("N1",)
    assert (r.total_supply, r.total_applicants, r.aggregate_ratio) == (10, 50, 5.0)
    assert r.exclusions == ()


def test_notice_with_only_non_target_rows_is_out_of_scope():
    r = compare([rec("N1", 100, 900, supply_type="일반공급")])
    assert r.included_notice_ids == () and r.exclusions == ()


def test_notice_rows_on_both_sides_of_as_of_are_not_partially_counted():
    # N1 행이 2025-12-31(10/50)과 2026-01-02(10/0)에 걸침. 공고일 = 2025-12-31 → 범위 안,
    # 행마다 공고일이 달라 공고 전체 제외. 예전 구현은 앞 행만 더해 10/50으로 포함했다.
    r = compare(
        [
            rec("N1", 10, 50, notice_date=date(2025, 12, 31)),
            rec("N1", 10, 0, housing_type="059B", notice_date=date(2026, 1, 2)),
            rec("N2", 30, 30),
        ]
    )
    assert r.included_notice_ids == ("N2",)
    assert [e.notice_id for e in r.exclusions] == ["N1"]
    assert "공고일이 다름" in r.exclusions[0].reason


def test_notice_scope_uses_earliest_notice_date():
    # 공고일(가장 이른 행)이 기준일 당일 이후면, 기준일 이전 행이 없어 범위 밖
    r = compare(
        [
            rec("N1", 10, 50, notice_date=AS_OF),
            rec("N1", 10, 50, housing_type="059B", notice_date=date(2026, 2, 1)),
        ]
    )
    assert r.included_notice_ids == () and r.exclusions == ()


def test_empty_supply_type_condition_does_not_sum_ranks():
    # 1순위 공급 100/접수 80, 2순위(1순위 잔여) 공급 20/접수 40.
    # 둘 다 더하면 120/120 = 1.0(분모 이중 계산). 2순위는 기본 대상이 아니므로 80/100 = 0.8
    r = compare(
        [
            rec("N1", 100, 80, supply_type="일반공급 1순위"),
            rec("N1", 20, 40, supply_type="일반공급 2순위"),
        ],
        conditions=cond(supply_types=()),
    )
    assert (r.total_supply, r.total_applicants) == (100, 80)
    assert r.aggregate_ratio == 0.8


def test_rank_two_can_still_be_requested_explicitly():
    r = compare(
        [rec("N1", 100, 80, supply_type="1순위"), rec("N1", 20, 40, supply_type="2순위")],
        conditions=cond(supply_types=("일반공급 2순위",)),
    )
    assert r.per_notice_ratios == {"N1": 2.0}  # 40 / 20


def test_standardization_uses_all_regions_not_only_candidates():
    # 인구 10, 20, 30, 40 (모집단 4개: 평균 25, 모표준편차 sqrt(125)).
    # 후보가 X 하나여도 z 차이는 10 / sqrt(125) ≈ 0.894.
    # 후보만으로 표준화하면(T, X 두 값) z = ∓1 → 거리 2.0이 된다.
    stats = [
        stat("T", population=10),
        stat("X", population=20),
        stat("Y", population=30),
        stat("Z", population=40),
    ]
    ranked = rank_similar_regions("T", stats, as_of=AS_OF, candidates=["X"])
    assert [s.region for s in ranked] == ["X"]
    assert ranked[0].distance == pytest.approx(10 / math.sqrt(125))


def test_region_missing_indicators_is_not_favored():
    # B는 인구만 있고 세종과 같다. A는 네 지표 모두 세종과 가깝다.
    # 예전 구현은 B를 인구 하나로 거리 0으로 골랐다. 이제 세종이 가진 지표를 모두
    # 갖춘 지역만 후보다.
    full = dict(population=300_000, households=120_000)
    stats = [
        stat("세종", commute_accessibility=0.8, **full),
        *migration("세종", 1_200),
        stat("A", population=310_000, households=124_000, commute_accessibility=0.78),
        *migration("A", 1_320),
        stat("B", population=300_000),
        stat("C", population=900_000, households=400_000, commute_accessibility=0.3),
        *migration("C", -6_000),
    ]
    records = [
        rec("S1", 10, 10),
        rec("A1", 10, 20, region="A"),
        rec("B1", 10, 30, region="B"),
        rec("C1", 10, 40, region="C"),
    ]
    r = compare(records, stats, min_samples=3, max_expansion_regions=1)
    assert r.regions == ("세종", "A")
    ranked = rank_similar_regions("세종", stats, as_of=AS_OF, candidates=["A", "B", "C"])
    assert [s.region for s in ranked] == ["A", "C"]
    assert ranked[0].indicators == (
        "population",
        "households",
        "net_migration",
        "commute_accessibility",
    )


# ---------------------------------------------------------------------------
# 결과의 공고별 공급·접수, 기준일, 참고 (domain 계약 필드)
# ---------------------------------------------------------------------------


def test_result_carries_per_notice_counts_and_as_of():
    # N1 10/50, N2 30/30 포함, N3은 접수 없음으로 제외 → 공고별 값에 없다
    r = compare([rec("N1", 10, 50), rec("N2", 30, 30), rec("N3", 10, None)])
    assert r.per_notice_counts == {"N1": NoticeCounts(10, 50), "N2": NoticeCounts(30, 30)}
    assert sum(c.supply for c in r.per_notice_counts.values()) == r.total_supply == 40
    assert sum(c.applicants for c in r.per_notice_counts.values()) == r.total_applicants == 80
    assert r.as_of == AS_OF
    assert r.notes == ()


def test_per_notice_counts_sum_rows_of_a_notice():
    # N1: 084A 5/20, 059B 5/30 → 공급 10, 접수 50
    r = compare([rec("N1", 5, 20, housing_type="084A"), rec("N1", 5, 30, housing_type="059B")])
    assert r.per_notice_counts == {"N1": NoticeCounts(10, 50)}


def test_full_expansion_has_counts_for_all_regions_and_no_note():
    stats, records = _expansion_fixture()
    r = compare(records, stats, min_samples=3, max_expansion_regions=1)
    # 세종 S1 10/50 + B B1 20/40. B2는 집계 단위가 달라 제외
    assert r.per_notice_counts == {"S1": NoticeCounts(10, 50), "B1": NoticeCounts(20, 40)}
    assert r.notes == ()


def test_note_when_fewer_similar_regions_than_requested():
    # 비교 가능 공고가 있는 다른 지역은 B 하나 (A는 접수 없음으로 비교 불가)
    stats = [stat("세종", population=100), stat("A", population=101), stat("B", population=200)]
    records = [rec("S1", 10, 10), rec("A1", 10, None, region="A"), rec("B1", 10, 20, region="B")]
    r = compare(records, stats, min_samples=3, max_expansion_regions=3)
    assert r.regions == ("세종", "B")
    assert r.expansion_reason is not None
    assert len(r.notes) == 1
    assert "최대 3곳" in r.notes[0] and "1곳뿐" in r.notes[0]


def test_note_when_target_has_no_stats_before_as_of():
    # 세종 지표는 기준일(2026-01-01) 이후 것뿐 → 확장 불가
    stats = [stat("세종", ref_date=date(2026, 3, 31), population=100), stat("A", population=101)]
    records = [rec("S1", 10, 10), rec("A1", 10, 20, region="A")]
    r = compare(records, stats, min_samples=3, max_expansion_regions=2)
    assert r.regions == ("세종",)
    assert r.expansion_reason is None
    assert r.notes == (
        "세종의 비교 가능 공고가 1건으로 기준 3건보다 적지만, 2026-01-01 이전에 공표된 세종 "
        "지역 지표가 없어 유사 지역으로 넓히지 못했습니다.",
    )
    assert r.per_notice_counts == {"S1": NoticeCounts(10, 10)}


def test_note_when_no_other_region_has_comparable_notices():
    stats = [stat("세종", population=100), stat("A", population=101)]
    records = [rec("S1", 10, 10), rec("A1", 10, None, region="A")]
    r = compare(records, stats, min_samples=2, max_expansion_regions=1)
    assert r.regions == ("세종",)
    assert len(r.notes) == 1
    assert "1건으로 기준 2건" in r.notes[0]
    assert "비교 가능한 공고가 있는 다른 지역이 없어" in r.notes[0]


def test_note_when_candidates_share_no_indicator_with_target():
    # 세종은 인구만, A는 가구 수만 있다 → 공통 지표가 없어 거리 계산 불가
    stats = [stat("세종", population=100), stat("A", households=50), stat("B", population=300)]
    records = [rec("S1", 10, 10), rec("A1", 10, 20, region="A")]
    r = compare(records, stats, min_samples=2, max_expansion_regions=1)
    assert r.regions == ("세종",)
    assert len(r.notes) == 1
    assert "견줄 수 있는 지역이 없어" in r.notes[0]


def test_no_note_when_expansion_disabled_or_nationwide():
    stats, records = _expansion_fixture()
    assert compare(records, stats, min_samples=3, max_expansion_regions=0).notes == ()
    nationwide = compare(records, stats, conditions=cond(region=None), min_samples=99)
    assert nationwide.notes == ()
    # A1 10/10, B1 20/40, C1 10/100, S1 10/50 (B2·C2는 제외)
    assert nationwide.per_notice_counts == {
        "A1": NoticeCounts(10, 10),
        "B1": NoticeCounts(20, 40),
        "C1": NoticeCounts(10, 100),
        "S1": NoticeCounts(10, 50),
    }
