"""교차 검증 테스트. 원값에서 손계산한 값과 집계 결과를 맞춰 본다."""

from dataclasses import replace
from datetime import date

import pytest

from housing_rag.analytics.competition import compare_competition
from housing_rag.analytics.reconcile import ReconcileError, reconcile, reconcile_strict
from housing_rag.domain import (
    CompetitionRecord,
    CompetitionResult,
    Exclusion,
    NoticeCounts,
    QueryConditions,
    RegionStats,
)

NEWLYWED = "신혼부부 특별공급"
AS_OF = date(2026, 1, 1)


def rec(
    notice_id,
    supply,
    applicants,
    supply_type=NEWLYWED,
    housing_type="084A",
    *,
    region="세종",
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


RAW = [
    rec("N1", 10, 50),
    rec("N2", 20, 10, housing_type="084A"),
    rec("N2", 10, 20, housing_type="059B"),
    rec("N2", 100, 900, supply_type="일반공급 1순위"),  # 다른 유형 — 대조 대상 아님
    rec("X1", 10, 10, region="대전"),  # 범위(세종) 밖 지역
]


def good_result(**changes) -> CompetitionResult:
    # N1 50/10 = 5.0, N2 30/30 = 1.0, 집계 80/40 = 2.0
    result = CompetitionResult(
        regions=("세종",),
        expansion_reason=None,
        included_notice_ids=("N1", "N2"),
        total_supply=40,
        total_applicants=80,
        aggregate_ratio=2.0,
        per_notice_ratios={"N1": 5.0, "N2": 1.0},
        exclusions=(),
        sample_size=2,
        per_notice_counts={"N1": NoticeCounts(10, 50), "N2": NoticeCounts(30, 30)},
        as_of=AS_OF,
    )
    return replace(result, **changes)


def check(result, raw=RAW, **kw):
    kw.setdefault("supply_types", [NEWLYWED])
    return reconcile(result, raw, as_of=AS_OF, **kw)


def test_matching_aggregate_passes():
    report = reconcile_strict(good_result(), RAW, as_of=AS_OF, supply_types=[NEWLYWED])
    assert report.passed
    assert (report.expected_total_supply, report.expected_total_applicants) == (40, 80)
    assert report.expected_included == ("N1", "N2")


def test_python_pipeline_output_reconciles_with_raw_values():
    result = compare_competition(
        QueryConditions(region="세종", supply_types=("신혼부부",)),
        RAW,
        [],
        as_of=AS_OF,
        min_samples=1,
    )
    assert check(result, supply_types=["신혼부부"]).passed


def test_total_mismatch_fails_and_strict_raises():
    bad = good_result(total_supply=41)
    report = check(bad)
    assert report.failed
    assert any("총공급 41" in m and "40" in m for m in report.mismatches)
    with pytest.raises(ReconcileError) as exc:
        reconcile_strict(bad, RAW, as_of=AS_OF, supply_types=[NEWLYWED])
    assert exc.value.report.failed


def test_mean_of_ratios_is_caught():
    # 개별 경쟁률 평균 (5.0 + 1.0) / 2 = 3.0 을 집계값으로 낸 잘못된 집계
    report = check(good_result(aggregate_ratio=3.0))
    assert report.failed
    assert any("집계 경쟁률" in m for m in report.mismatches)


def test_per_notice_ratio_mismatch_is_caught():
    bad = good_result(per_notice_ratios={"N1": 5.0, "N2": 1.5})
    assert any(m.startswith("N2") for m in check(bad).mismatches)


def test_notice_missing_from_raw_fails():
    report = check(good_result(), [r for r in RAW if r.notice_id != "N2"])
    assert report.failed
    assert any("N2" in m and "집계에 포함됨" in m for m in report.mismatches)


def test_reconciling_against_other_supply_types_reports_numeric_mismatch():
    # 신혼부부 결과를 같은 계열의 더 넓은 유형(신혼부부 + 생애최초)으로 대조하면 N2에
    # 생애최초 5/7이 더해진다. 계열 검사가 아니라 숫자 대조로 걸려야 한다.
    raw = [*RAW, rec("N2", 5, 7, supply_type="생애최초 특별공급")]
    report = reconcile(good_result(), raw, as_of=AS_OF, supply_types=[NEWLYWED, "생애최초"])
    assert not any("공급 계열이 섞인" in m for m in report.mismatches)
    assert "N2: 공급 30 ≠ 원값 35" in report.mismatches
    assert "N2: 접수 30 ≠ 원값 37" in report.mismatches


def test_reconciling_against_another_family_reports_numeric_mismatch():
    # 일반공급 1순위로 대조하면 N2만 원값 100/900, N1은 대상 행이 없어 범위 밖
    report = reconcile(good_result(), RAW, as_of=AS_OF, supply_types=["일반공급 1순위"])
    assert not any("공급 계열이 섞인" in m for m in report.mismatches)
    assert "N2: 공급 30 ≠ 원값 100" in report.mismatches
    assert any(m.startswith("N1:") and "집계에 포함됨" in m for m in report.mismatches)


def test_reconcile_without_supply_types_is_a_mixed_family_scope():
    # 유형 조건 없음 = 기본 대상(일반 + 특별)이라 숫자와 무관하게 계열 혼합으로 실패
    report = reconcile(good_result(), RAW, as_of=AS_OF)
    assert any("공급 계열이 섞인 범위" in m for m in report.mismatches)


def test_raw_missing_applicants_fails():
    raw = [rec("N1", 10, 50), rec("N2", 30, None)]
    report = check(good_result(), raw)
    assert report.failed
    assert any("N2" in m and "비교 불가" in m for m in report.mismatches)


# ---------------------------------------------------------------------------
# 집계 경로가 공고를 잘못 빼거나 넣은 경우 (원값에서 독립적으로 다시 판정)
# ---------------------------------------------------------------------------


def test_comparable_notice_dropped_by_aggregation_is_caught():
    # 원값: N1 10/50, N2 30/30 모두 비교 가능. 집계가 N1만 넣고 자기 일관되게 10/50 = 5.0을 냄.
    # 예전 구현은 포함 공고만 다시 더해 통과시켰다.
    dropped = good_result(
        included_notice_ids=("N1",),
        total_supply=10,
        total_applicants=50,
        aggregate_ratio=5.0,
        per_notice_ratios={"N1": 5.0},
        per_notice_counts={"N1": NoticeCounts(10, 50)},
        sample_size=1,
    )
    report = check(dropped)
    assert report.failed
    assert any("N2" in m and "집계에서 빠짐" in m for m in report.mismatches)
    assert any("총공급 10" in m and "40" in m for m in report.mismatches)


def test_comparable_notice_wrongly_listed_as_exclusion_is_caught():
    dropped = good_result(
        included_notice_ids=("N1",),
        total_supply=10,
        total_applicants=50,
        aggregate_ratio=5.0,
        per_notice_ratios={"N1": 5.0},
        per_notice_counts={"N1": NoticeCounts(10, 50)},
        exclusions=(Exclusion("N2", "원문 공급 유형 매핑 불가: 신혼부부\xa0특별공급"),),
        sample_size=1,
    )
    report = check(dropped)
    assert any("N2" in m and "집계에서 빠짐" in m for m in report.mismatches)


def test_incomparable_notice_wrongly_included_is_caught():
    # N3은 집계 단위가 달라 비교 불가. 집계가 넣고 총합도 맞춰 놓으면(10/10 추가 → 90/50)
    # 포함 공고만 다시 더하던 예전 구현은 통과시켰다.
    raw = [*RAW, rec("N3", 10, 10, unit="supply_type")]
    bad = good_result(
        included_notice_ids=("N1", "N2", "N3"),
        total_supply=50,
        total_applicants=90,
        aggregate_ratio=90 / 50,
        per_notice_ratios={"N1": 5.0, "N2": 1.0, "N3": 1.0},
        per_notice_counts={
            "N1": NoticeCounts(10, 50),
            "N2": NoticeCounts(30, 30),
            "N3": NoticeCounts(10, 10),
        },
        sample_size=3,
    )
    report = check(bad, raw)
    assert report.failed
    assert any("N3" in m and "비교 불가" in m and "집계에 포함됨" in m for m in report.mismatches)
    assert report.expected_excluded == ("N3",)


def test_incomparable_notice_must_be_reported_as_exclusion():
    raw = [*RAW, rec("N3", 10, None)]
    report = check(good_result(), raw)
    assert any("N3" in m and "제외 사유 목록에 없음" in m for m in report.mismatches)
    ok = good_result(exclusions=(Exclusion("N3", "접수 건수 없음"),))
    assert check(ok, raw).passed


def test_regions_outside_result_are_ignored_unless_nationwide():
    # X1(대전)은 결과 지역(세종) 밖이라 대조하지 않는다. 전국이면 빠졌다고 보고한다.
    assert check(good_result()).passed
    report = check(good_result(), nationwide=True)
    assert any("X1" in m and "집계에서 빠짐" in m for m in report.mismatches)


def test_time_scope_is_decided_per_notice():
    # N9 행이 기준일 양쪽(2025-12-31, 2026-01-02)에 걸침 → 공고일은 2025-12-31(범위 안),
    # 행마다 공고일이 달라 비교 불가. 일부 행(10/50)만 더해 포함하면 실패해야 한다.
    raw = [
        rec("N9", 10, 50, notice_date=date(2025, 12, 31)),
        rec("N9", 10, 0, housing_type="059B", notice_date=date(2026, 1, 2)),
    ]
    partial = good_result(
        included_notice_ids=("N9",),
        total_supply=10,
        total_applicants=50,
        aggregate_ratio=5.0,
        per_notice_ratios={"N9": 5.0},
        per_notice_counts={"N9": NoticeCounts(10, 50)},
        sample_size=1,
    )
    assert check(partial, raw).failed
    excluded = good_result(
        included_notice_ids=(),
        total_supply=0,
        total_applicants=0,
        aggregate_ratio=None,
        per_notice_ratios={},
        per_notice_counts={},
        exclusions=(Exclusion("N9", "행마다 공고일이 다름"),),
        sample_size=0,
    )
    assert check(excluded, raw).passed


def test_python_pipeline_with_exclusions_and_expansion_reconciles():
    raw = [
        rec("S1", 10, 50),
        rec("S2", 10, None),  # 비교 불가
        rec("S3", 5, 5, supply_type="신혼희망"),  # 매핑 불가
        rec("S4", 10, 30, notice_date=AS_OF),  # 기준일 당일 → 범위 밖
        rec("A1", 20, 40, region="A"),
        rec("A2", 20, 20, region="A", unit="supply_type"),
        rec("A2", 0, 0, region="A", supply_type="일반공급"),  # 비대상 표기 → 무시
        rec("Z1", 1, 100, region="Z"),  # 확장되지 않은 지역
    ]
    stats = [
        RegionStats("세종", date(2025, 1, 1), population=100),
        RegionStats("A", date(2025, 1, 1), population=110),
        RegionStats("Z", date(2025, 1, 1), population=900),
    ]
    result = compare_competition(
        QueryConditions(region="세종", supply_types=(NEWLYWED,)),
        raw,
        stats,
        as_of=AS_OF,
        min_samples=2,
        max_expansion_regions=1,
    )
    # 세종 S1 + A A1 → (50 + 40) / (10 + 20) = 3.0
    assert result.regions == ("세종", "A")
    assert (result.total_applicants, result.total_supply) == (90, 30)
    assert {e.notice_id for e in result.exclusions} == {"S2", "S3", "A2"}
    assert check(result, raw).passed


# ---------------------------------------------------------------------------
# 공고별 공급·접수(per_notice_counts) 대조
# ---------------------------------------------------------------------------


def test_python_pipeline_per_notice_counts_match_raw():
    result = compare_competition(
        QueryConditions(region="세종", supply_types=(NEWLYWED,)),
        RAW,
        [],
        as_of=AS_OF,
        min_samples=1,
    )
    # N2 = 084A 20/10 + 059B 10/20 → 공급 30, 접수 30 (일반공급 1순위 행은 대상 아님)
    assert result.per_notice_counts == {"N1": NoticeCounts(10, 50), "N2": NoticeCounts(30, 30)}
    assert check(result).passed


def test_offsetting_per_notice_errors_are_caught_even_when_totals_match():
    # N1 공급 10→15, N2 공급 30→25: 총공급 40, 총접수 80, 집계 경쟁률 2.0은 그대로라
    # 총합만 보면 통과한다. 공고별로 대조하면 두 공고 모두 어긋난다.
    bad = good_result(per_notice_counts={"N1": NoticeCounts(15, 50), "N2": NoticeCounts(25, 30)})
    report = check(bad)
    assert report.failed
    assert "N1: 공급 15 ≠ 원값 10" in report.mismatches
    assert "N2: 공급 25 ≠ 원값 30" in report.mismatches
    assert not any(m.startswith("총공급") for m in report.mismatches)


def test_per_notice_applicant_mismatch_is_reported_per_notice():
    bad = good_result(per_notice_counts={"N1": NoticeCounts(10, 50), "N2": NoticeCounts(30, 31)})
    report = check(bad)
    # 공고별 원값 대조: N2 접수 31 ≠ 30. 총접수 80 ≠ 공고별 합 81 도 함께 보고한다.
    assert "N2: 접수 31 ≠ 원값 30" in report.mismatches
    assert "총접수 80 ≠ 공고별 접수 합 81" in report.mismatches
    assert not any(m.startswith("N1") for m in report.mismatches)


def test_totals_must_equal_sum_of_per_notice_counts():
    # 공고별 값은 원값과 맞지만 총합이 그 합(40/80)과 다르다
    bad = good_result(total_supply=41, aggregate_ratio=80 / 41)
    report = check(bad)
    assert "총공급 41 ≠ 공고별 공급 합 40" in report.mismatches
    assert "총공급 41 ≠ 원값 40" in report.mismatches


def test_missing_per_notice_counts_is_reported():
    report = check(good_result(per_notice_counts={"N1": NoticeCounts(10, 50)}))
    assert "N2: 포함 공고 목록과 공고별 공급·접수 목록이 다름" in report.mismatches
    extra = good_result(
        per_notice_counts={
            "N1": NoticeCounts(10, 50),
            "N2": NoticeCounts(30, 30),
            "X1": NoticeCounts(0, 0),
        }
    )
    assert "X1: 포함 공고 목록과 공고별 공급·접수 목록이 다름" in check(extra).mismatches


def test_as_of_mismatch_is_reported():
    report = check(good_result(as_of=date(2026, 2, 1)))
    assert report.mismatches == ("집계 기준일 2026-02-01 ≠ 대조 기준일 2026-01-01",)
    assert check(good_result(as_of=None)).passed  # 기준일을 모르는 결과는 대조하지 않는다
