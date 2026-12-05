"""유사 지역으로 넓힌 범위에 요청 지역만의 값도 싣는다 ('<범위> · <지역>만', 표본 적음).

사용자 사례: 세종 신생아 특별공급은 세종 공고가 1건이라 유사 지역으로 넓혀 1.16대 1(10건)만
보였고, 세종만의 값(4.0대 1, 1건)은 어디에도 없었다.
"""

from __future__ import annotations

from datetime import date

from housing_rag.agent.graph import (
    BranchOutcome,
    build_competition_card,
    validate_competition_groups,
)
from housing_rag.analytics.competition import (
    region_only_label,
    split_region_only_label,
)
from housing_rag.analytics.tools import CompetitionService, InMemoryCompetitionData
from housing_rag.domain import CardStatus, CompetitionRecord, QueryConditions, RegionStats
from housing_rag.mcp.models import competition_fields

TODAY = date(2026, 12, 5)
NEWLYWED = "신혼부부 특별공급"
NEWBORN = "신생아 특별공급"


def rec(nid, region, supply_type, supply, applicants, d=date(2026, 3, 1)):
    return CompetitionRecord(nid, region, d, supply_type, "084A", supply, applicants)


def service(records, stats=(), **kw) -> CompetitionService:
    data = InMemoryCompetitionData(records, stats)
    return CompetitionService(data, data, raw_source=data, today=lambda: TODAY, **kw)


STATS = [
    RegionStats("세종", date(2026, 9, 30), population=100, households=40),
    RegionStats("A", date(2026, 9, 30), population=110, households=45),
    RegionStats("B", date(2026, 9, 30), population=300, households=120),
    RegionStats("C", date(2026, 9, 30), population=900, households=400),
]


def _records(*, sejong_newborn: bool = True, sejong_bad_newborn: bool = False):
    """세종: 신혼부부 공고 3건(충분), 신생아는 S3 한 건뿐(표본 적음). A·B: 신생아 공고 2건씩."""
    out = [
        rec("S1", "세종", NEWLYWED, 100, 200, date(2025, 1, 10)),
        rec("S2", "세종", NEWLYWED, 100, 150, date(2025, 6, 10)),
        rec("S3", "세종", NEWLYWED, 102, 187, date(2026, 7, 31)),
    ]
    if sejong_newborn:
        out.append(rec("S3", "세종", NEWBORN, 68, 272, date(2026, 7, 31)))
    if sejong_bad_newborn:  # 접수 건수가 없는 세종 신생아 공고 → 경쟁률 계산 안 함(제외)
        out += [
            rec("S4", "세종", NEWLYWED, 50, 60, date(2026, 8, 1)),
            rec("S4", "세종", NEWBORN, 20, None, date(2026, 8, 1)),
        ]
    for region in ("A", "B"):
        for i in range(2):
            out.append(rec(f"{region}{i}", region, NEWBORN, 30, 30, date(2026, 9, 1 + i)))
    return out


def _compare(records, **kw):
    conditions = QueryConditions(
        region="세종", supply_types=(NEWLYWED, NEWBORN), wants_competition=True
    )
    result = service(records, STATS, max_expansion_regions=2, **kw).compare(conditions)
    return conditions, result


def _group(result, label):
    return next(g for g in result.groups if g.label == label)


def test_label_round_trip() -> None:
    label = region_only_label(NEWBORN, "세종")
    assert label == "신생아 특별공급 · 세종만"
    assert split_region_only_label(label) == (NEWBORN, "세종")
    assert split_region_only_label(NEWBORN) is None
    assert split_region_only_label("특별공급 합계(요청 유형)") is None
    assert split_region_only_label(None) is None


def test_expanded_scope_also_carries_requested_region_figure() -> None:
    conditions, result = _compare(_records())
    labels = [g.label for g in result.groups]
    # 넓힌 범위 바로 뒤에 요청 지역만의 범위
    assert labels == [
        "특별공급 합계(요청 유형)",
        NEWLYWED,
        NEWBORN,
        "신생아 특별공급 · 세종만",
    ]
    expanded = _group(result, NEWBORN)
    assert expanded.result.regions[0] == "세종" and len(expanded.result.regions) == 3
    assert expanded.result.expansion_reason
    assert expanded.result.sample_size == 5  # 세종 1 + A 2 + B 2

    alone = _group(result, "신생아 특별공급 · 세종만")
    assert alone.scope.region_only == "세종"
    assert alone.scope.supply_types == (NEWBORN,) and alone.scope.family == "특별공급"
    r = alone.result
    assert r.regions == ("세종",) and r.expansion_reason is None
    assert r.included_notice_ids == ("S3",)
    assert (r.total_supply, r.total_applicants, r.sample_size) == (68, 272, 1)
    assert r.aggregate_ratio == 4.0
    assert (alone.period_start, alone.period_end) == (date(2026, 7, 31), date(2026, 7, 31))
    assert any("표본이 적습니다" in n and "세종만" in n for n in r.notes)
    # 같은 공고의 공급·접수는 넓힌 범위의 값과 같다 (부분 집합)
    assert r.per_notice_counts["S3"] == expanded.result.per_notice_counts["S3"]

    # 신혼부부는 세종 표본이 충분해 넓히지 않았고 세종만 범위도 없다
    assert _group(result, NEWLYWED).result.regions == ("세종",)
    assert not any(g.label == "신혼부부 특별공급 · 세종만" for g in result.groups)

    # 에이전트 검증을 통과하고 카드에 수치가 실린다
    assert validate_competition_groups(result, conditions) == []
    card = build_competition_card(BranchOutcome(CardStatus.OK, result))
    item = next(g for g in card.groups if g.label == "신생아 특별공급 · 세종만")
    assert (item.total_supply, item.total_applicants, item.aggregate_ratio) == (68, 272, 4.0)
    assert item.regions == ["세종"] and item.expansion_reason is None
    assert item.period_label == "비교 기간: 2026.07 (공고 1건)"
    assert any("표본이 적습니다" in n for n in item.notes)
    # MCP 출력도 같은 범위를 싣는다
    assert [g.label for g in competition_fields(result)["groups"]] == [g.label for g in card.groups]


def test_region_only_group_is_not_listed_as_a_type_line_or_short_period_note() -> None:
    _, result = _compare(_records())
    # '유형별 값' 범위 줄은 유형 범위만 (요청 지역만 값은 groups로 보인다)
    assert not any(n.startswith("신생아 특별공급 · 세종만") for n in result.notes)
    # 요청 지역만 값은 원래 표본이 적다 → '기간을 넓히지 않았다' 안내의 대상이 아니다
    assert not any("세종만'" in n for n in result.notes)


def test_no_region_only_group_without_requested_region_notices() -> None:
    # 세종 신생아 공고가 없으면(0건) 세종만의 값이 없다: 넓힌 값만
    _, result = _compare(_records(sejong_newborn=False))
    assert not any(g.scope.region_only for g in result.groups)
    newborn = _group(result, NEWBORN)
    assert newborn.result.expansion_reason and "세종" in newborn.result.regions


def test_no_region_only_group_when_not_expanded() -> None:
    # 지표가 없어 넓히지 못하면 그 범위 자체가 세종만의 값이다 (중복 범위 없음)
    conditions = QueryConditions(
        region="세종", supply_types=(NEWLYWED, NEWBORN), wants_competition=True
    )
    result = service(_records(), ()).compare(conditions)
    assert not any(g.scope.region_only for g in result.groups)
    assert _group(result, NEWBORN).result.regions == ("세종",)


def test_requested_region_exclusions_stay_with_region_only_group() -> None:
    # S4 신생아 행은 접수 건수가 없다 → 세종만 값에서도 제외(경쟁률 계산 안 함)
    conditions, result = _compare(_records(sejong_bad_newborn=True))
    alone = _group(result, "신생아 특별공급 · 세종만").result
    assert alone.included_notice_ids == ("S3",)
    assert [e.notice_id for e in alone.exclusions] == ["S4"]
    assert "접수 건수가 없는" in alone.exclusions[0].reason
    assert validate_competition_groups(result, conditions) == []
