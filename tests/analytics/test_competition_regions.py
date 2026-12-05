"""경쟁률의 시도 단위 비교(시 → 시도), 지표별 최신 값 병합, 확장 안내를 카드에 한 번만."""

from __future__ import annotations

from datetime import date, timedelta

from housing_rag.agent.graph import (
    BranchOutcome,
    build_competition_card,
    validate_competition,
    validate_competition_groups,
)
from housing_rag.analytics.competition import latest_stats_before, rank_similar_regions
from housing_rag.analytics.tools import CompetitionService, InMemoryCompetitionData
from housing_rag.domain import CardStatus, CompetitionRecord, QueryConditions, RegionStats
from housing_rag.mcp.models import competition_fields

TODAY = date(2026, 12, 5)
GENERAL = "일반공급 1순위"
NEWLYWED = "신혼부부 특별공급"
PROVINCE_NOTE = "경쟁률은 시도 단위로만 제공되어 충북 전체로 비교했습니다"


def rec(nid, region, supply_type=GENERAL, supply=10, applicants=30, d=date(2026, 3, 1)):
    return CompetitionRecord(nid, region, d, supply_type, "084A", supply, applicants)


def service(records, stats=(), **kw) -> CompetitionService:
    data = InMemoryCompetitionData(records, stats)
    return CompetitionService(data, data, raw_source=data, today=lambda: TODAY, **kw)


CHUNGBUK = [rec("C1", "충북"), rec("C2", "충북", applicants=50), rec("C3", "충북", applicants=10)]


# ---------------------------------------------------------------------------
# 시 → 시도
# ---------------------------------------------------------------------------


def test_city_question_compares_whole_province_with_one_note() -> None:
    svc = service([*CHUNGBUK, rec("S1", "서울")])
    result = svc.compare(QueryConditions(region="청주", wants_competition=True))
    assert result.regions == ("충북",)
    assert result.included_notice_ids == ("C1", "C2", "C3")
    assert result.expansion_reason is None  # 시도로 바꾼 것은 확장이 아니다
    assert sum(PROVINCE_NOTE in n for n in result.notes) == 1
    assert "(요청 지역: 청주)" in result.notes[0]


def test_long_province_name_compares_without_city_note() -> None:
    svc = service([*CHUNGBUK, rec("S1", "서울")])
    for name in ("충청북도", "충북"):
        result = svc.compare(QueryConditions(region=name, wants_competition=True))
        assert result.regions == ("충북",)
        assert not any("시도 단위로만" in n for n in result.notes)


def test_gyeonggi_gwangju_is_gyeonggi_not_gwangju_metropolitan() -> None:
    svc = service([rec("G1", "경기"), rec("G2", "경기"), rec("G3", "경기"), rec("K1", "광주")])
    result = svc.compare(QueryConditions(region="경기 광주", wants_competition=True))
    assert result.regions == ("경기",) and "K1" not in result.included_notice_ids
    metro = svc.compare(QueryConditions(region="광주", wants_competition=True))
    assert metro.regions[0] == "광주" and not any("시도 단위로만" in n for n in metro.notes)


def test_city_card_passes_validation_and_shows_note() -> None:
    conditions = QueryConditions(region="청주", wants_competition=True)
    result = service(CHUNGBUK).compare(conditions)
    assert validate_competition(result, conditions) == []
    assert validate_competition_groups(result, conditions) == []
    card = build_competition_card(BranchOutcome(CardStatus.OK, result))
    assert card.regions == ["충북"]
    assert sum(PROVINCE_NOTE in n for n in card.notes) == 1
    # MCP 출력도 같은 참고
    assert competition_fields(result)["notes"] == card.notes


def test_city_expanded_beyond_province_still_needs_reason() -> None:
    conditions = QueryConditions(region="청주", wants_competition=True)
    result = service(CHUNGBUK).compare(conditions)
    from dataclasses import replace

    forged = replace(result, regions=("충북", "충남"))
    assert any("확장 이유" in p for p in validate_competition(forged, conditions))


# ---------------------------------------------------------------------------
# 지표별 최신 값 병합
# ---------------------------------------------------------------------------


def _migration_months(region, end, value, months=12):
    """end(월말)까지 months개월 순이동 행 (달마다 value)."""
    rows = []
    y, m = end.year, end.month
    for _ in range(months):
        last = date(y + m // 12, m % 12 + 1, 1) - timedelta(days=1)
        rows.append(RegionStats(region, last, net_migration=value))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return rows


def test_latest_stats_merges_each_indicator_latest_published_value() -> None:
    # 기준일 2026-12-05, 공표 지연 45일 → 2026-10-21 이전 기준일(9월 말까지)만 쓴다.
    stats = [
        *_migration_months("세종", date(2026, 8, 31), 40),  # 순이동은 8월까지
        RegionStats("세종", date(2026, 8, 31), population=389_000),
        RegionStats("세종", date(2026, 9, 30), population=390_000, households=170_000),
        RegionStats("세종", date(2026, 10, 31), population=391_000),  # 아직 공표 전
        RegionStats("세종", date(2026, 12, 31), population=999_999),  # 기준일 이후
    ]
    merged = latest_stats_before(stats, TODAY)["세종"]
    assert merged.population == 390_000  # 9월 (10월 값은 12-15에야 쓸 수 있음)
    assert merged.households == 170_000
    assert merged.net_migration == 40 * 12  # 2025-09 ~ 2026-08 12개월 합
    assert merged.ref_date == date(2026, 9, 30)


def test_mismatched_dates_no_longer_drop_indicators_from_distance() -> None:
    def rows(region, pop, mig):
        return [
            RegionStats(region, date(2026, 9, 30), population=pop),
            *_migration_months(region, date(2026, 8, 31), mig / 12),
        ]

    stats = [*rows("세종", 100, 50), *rows("A", 110, -50), *rows("B", 105, 60)]
    ranked = rank_similar_regions("세종", stats, as_of=TODAY, candidates=["A", "B"])
    assert ranked[0].indicators == ("population", "net_migration")
    assert [s.region for s in ranked] == ["B", "A"]


# ---------------------------------------------------------------------------
# 확장 이유·확장 못 한 이유는 카드에 한 번만
# ---------------------------------------------------------------------------


def _expanded_records() -> list[CompetitionRecord]:
    out = [rec("S1", "세종"), rec("S1", "세종", NEWLYWED, 5, 20)]
    for region in ("A", "B", "C"):
        for i in range(2):
            nid = f"{region}{i}"
            out += [rec(nid, region), rec(nid, region, NEWLYWED, 5, 10)]
    return out


# 9월 말 지표: 기준일 2026-12-05에 공표된 값 (9-30 + 45일 = 11-14 < 12-05)
STATS = [
    RegionStats("세종", date(2026, 9, 30), population=100, households=40),
    RegionStats("A", date(2026, 9, 30), population=110, households=45),
    RegionStats("B", date(2026, 9, 30), population=300, households=120),
    RegionStats("C", date(2026, 9, 30), population=900, households=400),
]


def test_shared_expansion_reason_appears_once_on_card_and_mcp() -> None:
    conditions = QueryConditions(region="세종", wants_competition=True)
    result = service(_expanded_records(), STATS, max_expansion_regions=2).compare(conditions)
    reason = result.expansion_reason
    main = [g for g in result.groups if g.scope.region_only is None]
    assert reason and all(g.result.expansion_reason == reason for g in main)
    assert len(main) >= 2
    # 요청 지역만의 범위(넓히기 전 세종 값)는 확장 이유가 없다
    assert all(g.result.expansion_reason is None for g in result.groups if g not in main)
    # 범위 줄(참고)에 같은 확장 이유를 되풀이하지 않는다
    assert not any("지역 확장 이유" in n for n in result.notes)

    card = build_competition_card(BranchOutcome(CardStatus.OK, result))
    assert card.expansion_reason == reason
    assert all(g.expansion_reason is None for g in card.groups)
    mcp = competition_fields(result)
    assert mcp["expansion_reason"] == reason
    assert all(g.expansion_reason is None for g in mcp["groups"])
    assert [g.notes for g in mcp["groups"]] == [g.notes for g in card.groups]
    assert mcp["notes"] == card.notes


def test_shared_not_expanded_note_appears_once() -> None:
    # 지역 지표가 없어 확장하지 못함: 모든 범위에 같은 참고가 생긴다
    conditions = QueryConditions(region="세종", wants_competition=True)
    result = service(_expanded_records()).compare(conditions)
    assert result.expansion_reason is None
    assert sum("넓히지 못했습니다" in n for n in result.notes) == 1
    card = build_competition_card(BranchOutcome(CardStatus.OK, result))
    assert sum("넓히지 못했습니다" in n for n in card.notes) == 1
    assert not any("넓히지 못했습니다" in n for g in card.groups for n in g.notes)
    assert not any(
        "넓히지 못했습니다" in n for g in competition_fields(result)["groups"] for n in g.notes
    )


def test_group_specific_reason_is_kept_on_that_group() -> None:
    # 일반공급은 세종 3건으로 충분, 신혼부부만 확장 → 그 범위에만 이유
    records = [rec(f"S{i}", "세종") for i in range(3)]
    records += [rec("S0", "세종", NEWLYWED, 5, 20), rec("A0", "A", NEWLYWED, 5, 10)]
    conditions = QueryConditions(region="세종", supply_types=("1순위", "신혼부부"))
    result = service(records, STATS).compare(conditions)
    assert result.expansion_reason is None
    card = build_competition_card(BranchOutcome(CardStatus.OK, result))
    special = next(g for g in card.groups if g.label == NEWLYWED)
    assert special.expansion_reason and special.regions == ["세종", "A"]
    line = next(n for n in result.notes if n.startswith(NEWLYWED))
    assert f"지역 확장 이유: {special.expansion_reason}" in line
