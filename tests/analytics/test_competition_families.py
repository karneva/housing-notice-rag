"""공급 계열별 경쟁률 (사용자 결정 a안: 일반공급과 특별공급을 한 분모로 합치지 않는다).

기대값은 모두 손계산이다. 2022000696 픽스처는 청약홈 API 원값(competition_stage 적재본)을
주택형 단위로 옮긴 것이고, 공고문 8쪽 공급표와 맞춰 본 값은 아래와 같다.

    공고문: 일반공급 65/14/10 (계 89), 특별공급 36/31/34 (계 101), 총 190세대
    API   : 일반공급 1순위 65/33/39 (계 137) — 065 두 주택형에 특별공급 미달 전환분 19·29세대
            특별공급 유형별 배정 합 101 (= SPSPLY_HSHLDCO = 공고문 특별공급 계)
"""

from __future__ import annotations

import math
from datetime import date

import pytest

from housing_rag.analytics.competition import (
    TRANSFER_NOTE,
    CompetitionScope,
    GroupedCompetitionResult,
    combine_groups,
    compare_competition,
    plan_scopes,
)
from housing_rag.analytics.reconcile import ReconcileError, reconcile
from housing_rag.analytics.tools import (
    CompetitionService,
    CompetitionSettings,
    InMemoryCompetitionData,
)
from housing_rag.domain import (
    CompetitionRecord,
    CompetitionResult,
    CompetitionTool,
    NoticeCounts,
    QueryConditions,
    RegionStats,
)
from housing_rag.supply_types import SupplyTypeMapper, UnknownSupplyTypeError

AS_OF = date(2026, 1, 1)
# 2022000696(2022-12-09 공고)은 기본 조회 기간(최근 3년 = 2023-01-01 이후) 밖이다. 이 파일은
# 계열 분리 규칙을 보므로 기간 제한 없이 비교한다 (기본 조회 기간은 test_competition_window.py).
ALL_HISTORY = CompetitionSettings(lookback_years=None)
NID = "2022000696"
GENERAL = "일반공급 1순위"
SPECIAL_TOTAL = "특별공급 합계"


def rec(notice_id, supply_type, housing_type, supply, applicants, *, region="세종"):
    return CompetitionRecord(
        notice_id, region, date(2022, 12, 9), supply_type, housing_type, supply, applicants
    )


# (유형, 주택형, 공급, 접수) — competition_stage의 2022000696 행 그대로
ROWS_2022000696 = [
    ("노부모부양 특별공급", "065.9706B", 3, 0),
    ("노부모부양 특별공급", "065.9990A", 3, 1),
    ("다자녀가구 특별공급", "065.9706B", 10, 0),
    ("다자녀가구 특별공급", "065.9990A", 9, 0),
    ("기관추천 특별공급", "059.8517", 7, 1),
    ("기관추천 특별공급", "065.9706B", 7, 2),
    ("기관추천 특별공급", "065.9990A", 5, 0),
    ("생애최초 특별공급", "059.8517", 11, 38),
    ("생애최초 특별공급", "065.9706B", 4, 2),
    ("생애최초 특별공급", "065.9990A", 4, 5),
    ("신혼부부 특별공급", "059.8517", 18, 2),
    ("신혼부부 특별공급", "065.9706B", 10, 1),
    ("신혼부부 특별공급", "065.9990A", 10, 6),
    ("일반공급 1순위", "059.8517", 65, 47),
    ("일반공급 1순위", "065.9706B", 39, 28),
    ("일반공급 1순위", "065.9990A", 33, 54),
    ("일반공급 2순위", "059.8517", None, 22),
    ("일반공급 2순위", "065.9706B", None, 10),
    ("일반공급 2순위", "065.9990A", None, 24),
]
RECORDS_2022000696 = [rec(NID, *row) for row in ROWS_2022000696]


def compare(records, supply_types=(), region="세종", **kw):
    kw.setdefault("min_samples", 1)
    kw.setdefault("lookback_years", None)
    conditions = QueryConditions(region=region, supply_types=supply_types, wants_competition=True)
    return compare_competition(conditions, records, (), as_of=AS_OF, **kw)


def by_label(result: GroupedCompetitionResult) -> dict[str, CompetitionResult]:
    return {g.label: g.result for g in result.groups}


def counts(result: CompetitionResult) -> tuple[int, int]:
    return result.total_supply, result.total_applicants


# ---------------------------------------------------------------------------
# 범위 계획
# ---------------------------------------------------------------------------


def test_default_scopes_never_mix_families():
    scopes = plan_scopes((), SupplyTypeMapper())
    assert [s.label for s in scopes] == [
        GENERAL,
        SPECIAL_TOTAL,
        "신혼부부 특별공급",
        "생애최초 특별공급",
        "다자녀가구 특별공급",
        "노부모부양 특별공급",
        "기관추천 특별공급",
        "이전기관 특별공급",
        "신생아 특별공급",
        "청년 특별공급",
    ]
    mapper = SupplyTypeMapper()
    for scope in scopes:
        assert len({mapper.family(t) for t in scope.supply_types}) == 1
    assert "일반공급 2순위" not in {t for s in scopes for t in s.supply_types}
    total = scopes[1]
    assert total.family_total and total.family == "특별공급"
    assert len(total.supply_types) == 8


def test_requested_types_spanning_families_are_split():
    scopes = plan_scopes(("신혼부부", "1순위"), SupplyTypeMapper())
    # 계열 순서(일반공급 → 특별공급), 요청 순서와 무관
    assert [(s.label, s.family) for s in scopes] == [
        (GENERAL, "일반공급"),
        ("신혼부부 특별공급", "특별공급"),
    ]


def test_requested_ranks_are_not_summed_into_a_general_total():
    scopes = plan_scopes(("1순위", "2순위"), SupplyTypeMapper())
    assert [s.label for s in scopes] == [GENERAL, "일반공급 2순위"]
    assert not any(s.family_total for s in scopes)


def test_two_requested_special_types_get_a_labelled_total():
    scopes = plan_scopes(("생애최초", "신혼부부"), SupplyTypeMapper())
    assert [s.label for s in scopes] == [
        "특별공급 합계(요청 유형)",
        "신혼부부 특별공급",
        "생애최초 특별공급",
    ]


# ---------------------------------------------------------------------------
# 2022000696 회귀: 섞어 더하면 238세대 (공고문 190) → 계열별로만 계산
# ---------------------------------------------------------------------------


def test_2022000696_default_is_split_per_family():
    r = compare(RECORDS_2022000696)
    groups = by_label(r)
    assert list(groups) == [
        GENERAL,
        SPECIAL_TOTAL,
        "신혼부부 특별공급",
        "생애최초 특별공급",
        "다자녀가구 특별공급",
        "노부모부양 특별공급",
        "기관추천 특별공급",
    ]
    # 일반공급 1순위: 65+39+33 = 137세대, 47+28+54 = 129건 → 0.94
    assert counts(groups[GENERAL]) == (137, 129)
    assert math.isclose(groups[GENERAL].aggregate_ratio, 129 / 137)
    # 특별공급 합계: 6+19+19+19+38 = 101세대(공고문 특별공급 계), 1+0+3+45+9 = 58건 → 0.57
    assert counts(groups[SPECIAL_TOTAL]) == (101, 58)
    assert math.isclose(groups[SPECIAL_TOTAL].aggregate_ratio, 58 / 101)
    # 유형별
    assert counts(groups["신혼부부 특별공급"]) == (38, 9)
    assert counts(groups["생애최초 특별공급"]) == (19, 45)
    assert counts(groups["다자녀가구 특별공급"]) == (19, 0)
    assert counts(groups["노부모부양 특별공급"]) == (6, 1)
    assert counts(groups["기관추천 특별공급"]) == (19, 3)
    assert groups["다자녀가구 특별공급"].aggregate_ratio == 0.0  # 접수 0은 계산한다(None 아님)

    # 회귀: 일반 1순위 + 특별 합산(137 + 101 = 238, 187/238 = 0.79)인 범위는 어디에도 없다
    assert all(g.total_supply != 238 for g in groups.values())
    assert r.total_supply != 238

    # 최상위 값 = 대표 범위(일반공급 1순위)
    assert r.groups[0].label == GENERAL
    assert counts(r) == (137, 129)
    assert r.per_notice_counts == {NID: NoticeCounts(137, 129)}
    assert r.included_notice_ids == (NID,)


def test_2022000696_notes_explain_split_and_transfer():
    r = compare(RECORDS_2022000696)
    notes = "\n".join(r.notes)
    assert "한 분모로 합치지 않고" in notes
    assert TRANSFER_NOTE in r.notes
    assert "잔여 세대 전환분 포함" in notes
    assert "특별공급 합계: 공고 1건, 공급 101세대, 접수 58건, 경쟁률 0.57" in notes
    assert "신혼부부 특별공급: 공고 1건, 공급 38세대, 접수 9건, 경쟁률 0.24" in notes


def test_requested_types_spanning_families_are_computed_separately():
    r = compare(RECORDS_2022000696, supply_types=("신혼부부", "일반공급 1순위"))
    groups = by_label(r)
    assert list(groups) == [GENERAL, "신혼부부 특별공급"]
    assert counts(groups[GENERAL]) == (137, 129)
    assert counts(groups["신혼부부 특별공급"]) == (38, 9)
    assert counts(r) == (137, 129)  # 175/138 같은 합산 값이 아님
    assert any("계열마다 따로" in n for n in r.notes)


def test_special_types_only_sum_within_family_without_transfer_note():
    r = compare(RECORDS_2022000696, supply_types=("신혼부부", "생애최초"))
    groups = by_label(r)
    # 38 + 19 = 57세대, 9 + 45 = 54건
    assert counts(groups["특별공급 합계(요청 유형)"]) == (57, 54)
    assert counts(r) == (57, 54)
    assert TRANSFER_NOTE not in r.notes
    assert any("유형별 값은 아래와 같습니다" in n for n in r.notes)


def test_single_type_request_has_one_group_and_no_extra_notes():
    r = compare(RECORDS_2022000696, supply_types=("신혼부부",))
    assert [g.label for g in r.groups] == ["신혼부부 특별공급"]
    assert r.notes == ()


def test_general_only_request_keeps_transfer_note():
    r = compare(RECORDS_2022000696, supply_types=("1순위",))
    assert [g.label for g in r.groups] == [GENERAL]
    assert r.notes == (TRANSFER_NOTE,)


# ---------------------------------------------------------------------------
# 여러 공고: 계열 안에서만 총접수 ÷ 총공급
# ---------------------------------------------------------------------------


def test_multi_notice_family_ratios_hand_computed():
    records = [
        # A: 일반 1순위 100/300, 신혼부부 20/40, 생애최초 10/50
        rec("A", GENERAL, "084A", 100, 300),
        rec("A", "신혼부부", "084A", 20, 40),
        rec("A", "생애최초", "084A", 10, 50),
        # B: 일반 1순위 50/50, 신혼부부 30/30 (생애최초 없음)
        rec("B", "1순위", "059A", 50, 50),
        rec("B", "신혼부부 특별공급", "059A", 30, 30),
    ]
    r = compare(records)
    groups = by_label(r)
    assert list(groups) == [GENERAL, SPECIAL_TOTAL, "신혼부부 특별공급", "생애최초 특별공급"]
    # 일반 1순위: (300 + 50) / (100 + 50) = 350 / 150
    assert counts(groups[GENERAL]) == (150, 350)
    assert groups[GENERAL].per_notice_ratios == {"A": 3.0, "B": 1.0}
    # 특별 합계: A 30/90, B 30/30 → 120 / 60 = 2.0
    assert counts(groups[SPECIAL_TOTAL]) == (60, 120)
    assert groups[SPECIAL_TOTAL].aggregate_ratio == 2.0
    # 신혼부부: (40 + 30) / (20 + 30) = 1.4, 생애최초: A만 50/10 = 5.0
    assert groups["신혼부부 특별공급"].aggregate_ratio == pytest.approx(1.4)
    assert groups["생애최초 특별공급"].included_notice_ids == ("A",)
    assert groups["생애최초 특별공급"].aggregate_ratio == 5.0


def test_exclusion_is_per_scope():
    # 신혼부부 접수가 없으면 신혼부부 범위와 특별공급 합계에서만 그 공고가 빠진다.
    records = [
        rec("A", GENERAL, "084A", 100, 300),
        rec("A", "신혼부부", "084A", 20, None),
        rec("A", "생애최초", "084A", 10, 50),
    ]
    groups = by_label(compare(records))
    assert groups[GENERAL].included_notice_ids == ("A",)
    assert groups["생애최초 특별공급"].included_notice_ids == ("A",)
    assert groups["신혼부부 특별공급"].included_notice_ids == ()
    assert [e.notice_id for e in groups[SPECIAL_TOTAL].exclusions] == ["A"]


def test_special_total_dropped_when_only_one_special_type_has_data():
    records = [rec("A", GENERAL, "084A", 100, 300), rec("A", "신혼부부", "084A", 20, 40)]
    r = compare(records)
    assert [g.label for g in r.groups] == [GENERAL, "신혼부부 특별공급"]


def test_primary_falls_back_to_first_non_empty_scope():
    records = [rec("A", "신혼부부", "084A", 20, 40), rec("A", "생애최초", "084A", 10, 50)]
    r = compare(records)
    assert r.groups[0].label == SPECIAL_TOTAL
    assert counts(r) == (30, 90)
    assert TRANSFER_NOTE not in r.notes  # 일반공급 범위가 없음


def test_no_data_keeps_first_scope_as_empty_primary():
    r = compare([])
    assert [g.label for g in r.groups] == [GENERAL]
    assert r.aggregate_ratio is None and r.sample_size == 0
    # 대표 범위 자신의 참고(유사 지역 확장 불가)만 있고 계열 안내·전환분 안내는 없다
    assert r.notes == r.groups[0].result.notes


def test_combine_groups_requires_scopes():
    with pytest.raises(ValueError):
        combine_groups([])


def test_grouped_result_is_a_competition_result():
    r = compare(RECORDS_2022000696)
    assert isinstance(r, CompetitionResult)
    primary = r.groups[0].result
    for name in (
        "regions",
        "expansion_reason",
        "included_notice_ids",
        "total_supply",
        "total_applicants",
        "aggregate_ratio",
        "per_notice_ratios",
        "exclusions",
        "sample_size",
        "per_notice_counts",
        "as_of",
    ):
        assert getattr(r, name) == getattr(primary, name), name


def test_two_special_types_without_data_give_one_empty_group():
    # 예전 회귀: 빈 범위 대체로 남긴 합계 범위를 합계 규칙이 다시 빼서 IndexError가 났다
    r = compare([], supply_types=("신혼부부", "생애최초"))
    assert [g.label for g in r.groups] == ["특별공급 합계(요청 유형)"]
    assert r.aggregate_ratio is None and r.sample_size == 0
    # 다른 지역(데이터 없음)도 같다
    other = compare(RECORDS_2022000696, supply_types=("신혼부부", "생애최초"), region="부산")
    assert len(other.groups) == 1 and other.aggregate_ratio is None


def test_service_two_special_types_with_only_general_rows_is_empty_not_error():
    data = InMemoryCompetitionData([rec("A", GENERAL, "084A", 100, 300)])
    svc = CompetitionService(
        data, data, raw_source=data, today=lambda: AS_OF, min_samples=1, settings=ALL_HISTORY
    )
    r = svc.compare(QueryConditions(region="세종", supply_types=("신혼부부", "생애최초")))
    assert len(r.groups) == 1 and r.aggregate_ratio is None


def test_combine_groups_keeps_total_when_total_rule_would_empty_the_list():
    full = compare(RECORDS_2022000696, supply_types=("신혼부부",)).groups[0].result
    empty = compare([], supply_types=("신혼부부",)).groups[0].result
    total = CompetitionScope(
        "특별공급 합계(요청 유형)",
        "특별공급",
        ("신혼부부 특별공급", "생애최초 특별공급"),
        family_total=True,
    )
    r = combine_groups(
        [
            (total, full),
            (CompetitionScope("신혼부부 특별공급", "특별공급", ("신혼부부 특별공급",)), empty),
            (CompetitionScope("생애최초 특별공급", "특별공급", ("생애최초 특별공급",)), empty),
        ]
    )
    assert [g.label for g in r.groups] == ["특별공급 합계(요청 유형)"]
    assert counts(r) == counts(full)


# ---------------------------------------------------------------------------
# 계열 이름으로 묻기 ('일반공급', '특별공급')
# ---------------------------------------------------------------------------

SPECIAL_TYPES = [
    "신혼부부 특별공급",
    "생애최초 특별공급",
    "다자녀가구 특별공급",
    "노부모부양 특별공급",
    "기관추천 특별공급",
    "이전기관 특별공급",
    "신생아 특별공급",
    "청년 특별공급",
]


def test_general_family_name_means_rank1_only():
    scopes = plan_scopes(("일반공급",), SupplyTypeMapper())
    assert [s.label for s in scopes] == [GENERAL]
    assert counts(compare(RECORDS_2022000696, supply_types=("일반공급",))) == (137, 129)


@pytest.mark.parametrize("name", ["특별공급", "특별공급 계", "특별공급 합계", " 특별공급  합계 "])
def test_special_family_name_means_special_total_and_each_type(name):
    scopes = plan_scopes((name,), SupplyTypeMapper())
    assert [s.label for s in scopes] == [SPECIAL_TOTAL, *SPECIAL_TYPES]
    assert scopes[0].family_total
    r = compare(RECORDS_2022000696, supply_types=(name,))
    assert r.groups[0].label == SPECIAL_TOTAL
    assert counts(r) == (101, 58)


def test_both_family_names_are_split_and_rank2_stays_out():
    scopes = plan_scopes(("특별공급", "일반공급"), SupplyTypeMapper())
    assert [s.label for s in scopes] == [GENERAL, SPECIAL_TOTAL, *SPECIAL_TYPES]
    assert "일반공급 2순위" not in {t for s in scopes for t in s.supply_types}


def test_family_name_plus_member_type_is_not_duplicated():
    scopes = plan_scopes(("신혼부부", "특별공급"), SupplyTypeMapper())
    assert [s.label for s in scopes] == [SPECIAL_TOTAL, *SPECIAL_TYPES]


def test_explicit_rank2_with_general_family_name_keeps_own_scope():
    scopes = plan_scopes(("일반공급", "2순위"), SupplyTypeMapper())
    assert [s.label for s in scopes] == [GENERAL, "일반공급 2순위"]
    assert not any(s.family_total for s in scopes)


@pytest.mark.parametrize("name", ["합계", "계", "소계"])
def test_total_labels_still_ask_back(name):
    with pytest.raises(UnknownSupplyTypeError):
        plan_scopes((name,), SupplyTypeMapper())


# ---------------------------------------------------------------------------
# 대표가 아닌 범위의 지역 확장 사유
# ---------------------------------------------------------------------------


def test_group_line_shows_its_own_expansion_reason():
    def r(nid, supply_type, region, notice_date):
        return CompetitionRecord(nid, region, notice_date, supply_type, "084A", 10, 30)

    records = [
        r("G1", GENERAL, "세종", date(2025, 1, 1)),
        r("G2", GENERAL, "세종", date(2025, 2, 1)),
        r("G3", GENERAL, "세종", date(2025, 3, 1)),
        r("G1", "신혼부부 특별공급", "세종", date(2025, 1, 1)),
        r("A1", "신혼부부 특별공급", "A", date(2025, 4, 1)),
    ]
    stats = [
        RegionStats("세종", date(2024, 1, 1), population=100),
        RegionStats("A", date(2024, 1, 1), population=110),
        RegionStats("B", date(2024, 1, 1), population=500),
    ]
    result = compare_competition(
        QueryConditions(region="세종", supply_types=("1순위", "신혼부부")),
        records,
        stats,
        as_of=AS_OF,
        min_samples=3,
    )
    assert result.expansion_reason is None  # 대표(일반공급 1순위)는 세종 3건으로 충분
    special = by_label(result)["신혼부부 특별공급"]
    assert special.regions == ("세종", "A") and special.expansion_reason
    line = next(n for n in result.notes if n.startswith("신혼부부 특별공급"))
    assert "(지역: 세종, A)" in line
    assert f"지역 확장 이유: {special.expansion_reason}" in line


def test_notes_are_printable_on_a_cp949_console():
    for r in (compare(RECORDS_2022000696), compare([], supply_types=("신혼부부", "생애최초"))):
        "\n".join(r.notes).encode("cp949")


# ---------------------------------------------------------------------------
# 교차 검증
# ---------------------------------------------------------------------------


def test_reconcile_passes_for_every_family_scope():
    r = compare(RECORDS_2022000696)
    for g in r.groups:
        report = reconcile(
            g.result, RECORDS_2022000696, as_of=AS_OF, supply_types=g.scope.supply_types
        )
        assert report.passed, (g.label, report.mismatches)


def test_reconcile_flags_a_scope_that_mixes_families():
    # 옛 기본 대상(일반+특별 한 분모)으로 만든 결과는 숫자가 원값과 맞아도 실패해야 한다.
    mixed = CompetitionScope("섞임", "?", (GENERAL, "신혼부부 특별공급"))
    single = compare(RECORDS_2022000696, supply_types=("신혼부부",)).groups[0].result
    report = reconcile(single, RECORDS_2022000696, as_of=AS_OF, supply_types=mixed.supply_types)
    assert any("공급 계열이 섞인 범위" in m for m in report.mismatches)
    # 조건 없음(= 기본 대상, 두 계열) 대조도 같은 이유로 실패
    empty = reconcile(single, RECORDS_2022000696, as_of=AS_OF, supply_types=())
    assert any("공급 계열이 섞인 범위" in m for m in empty.mismatches)


def test_reconcile_label_prefixes_mismatches():
    single = compare(RECORDS_2022000696, supply_types=("신혼부부",)).groups[0].result
    report = reconcile(
        single, RECORDS_2022000696, as_of=AS_OF, supply_types=("생애최초",), label="생애최초"
    )
    assert report.mismatches and all(m.startswith("[생애최초] ") for m in report.mismatches)


def test_service_returns_family_groups_and_reconciles_each():
    data = InMemoryCompetitionData(RECORDS_2022000696)
    svc: CompetitionTool = CompetitionService(
        data, data, raw_source=data, today=lambda: AS_OF, min_samples=1, settings=ALL_HISTORY
    )
    r = svc.compare(QueryConditions(region="세종", wants_competition=True))
    assert isinstance(r, GroupedCompetitionResult)
    groups = by_label(r)
    assert counts(groups[GENERAL]) == (137, 129)
    assert counts(groups[SPECIAL_TOTAL]) == (101, 58)
    assert counts(r) == (137, 129)


class _DropScopeSource:
    """SQL 경로 버그 흉내: 특정 유형 범위의 요약을 통째로 비운다(빈 범위는 화면에서 빠짐)."""

    def __init__(self, inner, drop_type):
        self.inner = inner
        self.drop_type = drop_type

    def notice_summaries(self, supply_types, conditions, *, as_of, aggregation_unit="housing_type"):
        if supply_types == frozenset({self.drop_type}):
            return []
        return self.inner.notice_summaries(
            supply_types, conditions, as_of=as_of, aggregation_unit=aggregation_unit
        )


def test_service_reconciles_scopes_that_are_hidden_from_display():
    data = InMemoryCompetitionData(RECORDS_2022000696)
    svc = CompetitionService(
        _DropScopeSource(data, "노부모부양 특별공급"),
        data,
        raw_source=data,
        today=lambda: AS_OF,
        min_samples=1,
        settings=ALL_HISTORY,
    )
    with pytest.raises(ReconcileError) as exc:
        svc.compare(QueryConditions(region="세종"))
    assert any(
        m.startswith("[노부모부양 특별공급]") and NID in m and "빠짐" in m
        for m in exc.value.report.mismatches
    )
