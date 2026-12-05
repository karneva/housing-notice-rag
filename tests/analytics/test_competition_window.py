"""경쟁률 조회 기간·비교 기간 표시·유사 지역 거리 상한·지표 공표 지연 (사용자 결정 2026-12-05).

- 질문에 기간이 없으면 최근 3년(COMPETITION_LOOKBACK_YEARS)만 비교한다.
- 질문의 기간('최근 1년', '2022년부터', '전체 기간')이 기본값보다 우선한다.
- 표본이 모자라면 유사 지역 확장이 먼저이고, 그래도 모자라면 기간을 넓히지 않고 그렇게 적는다.
- 범위마다 비교 기간(공고일 최소·최대)을 싣고 카드·MCP에 "비교 기간: ..."으로 보인다.
- 유사 지역은 지표 거리 1.5(SIMILAR_REGION_MAX_DISTANCE) 이내만 쓴다.
- 지표는 기준일 + 45일(PUBLICATION_LAG_DAYS) < 비교 기준일인 값만, 순이동은 12개월 합.

기대값은 모두 손계산이다.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta

import pytest

from housing_rag.agent.cards import WINDOW_CHANGE_HINT
from housing_rag.agent.conditions import (
    ExtractedConditions,
    RuleBasedExtractor,
    find_period,
    to_conditions,
)
from housing_rag.agent.graph import (
    BranchOutcome,
    build_competition_card,
    validate_competition,
    validate_competition_groups,
)
from housing_rag.analytics.competition import (
    ERA_NOTE,
    PERIOD_CHANGE_HINT,
    PERIOD_CHANGE_HINT_MCP,
    PERIOD_EXAMPLES,
    PERIOD_NOT_WIDENED_HINT,
    WHOLE_HISTORY,
    ComparisonWindow,
    compare_competition,
    compared_period_label,
    latest_stats_before,
    resolve_window,
)
from housing_rag.analytics.tools import (
    CompetitionService,
    CompetitionSettings,
    InMemoryCompetitionData,
)
from housing_rag.composition import (
    ServingConfig,
    ServingConfigError,
    competition_settings_from_env,
)
from housing_rag.domain import CardStatus, CompetitionRecord, QueryConditions, RegionStats
from housing_rag.mcp.models import competition_fields

TODAY = date(2026, 12, 5)
NEWLYWED = "신혼부부 특별공급"
GENERAL = "일반공급 1순위"


def rec(nid, region, d, supply, applicants, supply_type=NEWLYWED):
    return CompetitionRecord(nid, region, d, supply_type, "084A", supply, applicants)


# 세종: 2022년 공고 하나(접수 폭주)와 최근 3년 안의 공고 셋
SEJONG = [
    rec("S22", "세종", date(2022, 6, 1), 20, 7_000),
    rec("S24", "세종", date(2024, 1, 15), 10, 50),
    rec("S25", "세종", date(2025, 6, 10), 10, 30),
    rec("S26", "세종", date(2026, 10, 20), 10, 20),
]
OTHERS = [
    rec("A26", "A", date(2026, 3, 1), 10, 10),
    rec("B26", "B", date(2026, 5, 1), 10, 90),
]
# 9월 말 지표: 9-30 + 45일 = 11-14 < 12-05 → 기준일에 공표된 값.
# 인구 100, 105, 1000, 1100 → 평균 576.25, 모표준편차 sqrt(225,692.1875) ≈ 475.07
#   A 거리 5 / 475.07 ≈ 0.01, B 거리 900 / 475.07 ≈ 1.89 (> 1.5), C 1000 / 475.07 ≈ 2.10
STATS = [
    RegionStats("세종", date(2026, 9, 30), population=100),
    RegionStats("A", date(2026, 9, 30), population=105),
    RegionStats("B", date(2026, 9, 30), population=1_000),
    RegionStats("C", date(2026, 9, 30), population=1_100),
]


def service(records=(*SEJONG, *OTHERS), stats=STATS, **settings) -> CompetitionService:
    data = InMemoryCompetitionData(records, stats)
    return CompetitionService(
        data, data, raw_source=data, today=lambda: TODAY, settings=CompetitionSettings(**settings)
    )


def ask(svc: CompetitionService, **kw):
    return svc.compare(
        QueryConditions(region="세종", supply_types=("신혼부부",), wants_competition=True, **kw)
    )


# ---------------------------------------------------------------------------
# 1. 기본 조회 기간과 질문의 기간
# ---------------------------------------------------------------------------


def test_default_window_is_last_three_years_and_drops_2022_notice() -> None:
    r = ask(service())
    assert r.window == ComparisonWindow(date(2023, 12, 1), None, "default", lookback_years=3)
    # S24 10/50, S25 10/30, S26 10/20 → 100 / 30
    assert r.included_notice_ids == ("S24", "S25", "S26")
    assert r.aggregate_ratio == pytest.approx(100 / 30)
    assert r.regions == ("세종",) and r.expansion_reason is None


def test_whole_history_includes_2022_and_changes_the_ratio() -> None:
    r = ask(service(), period_from=WHOLE_HISTORY)
    assert r.window.source == "all" and r.window.label() == "전체 기간"
    # (7000 + 50 + 30 + 20) / (20 + 10 + 10 + 10) = 7100 / 50
    assert r.included_notice_ids == ("S22", "S24", "S25", "S26")
    assert r.aggregate_ratio == pytest.approx(142.0)
    # 기간 제한이 없으면 '기간을 넓히지 않았다'는 안내도 없다
    assert not any(PERIOD_NOT_WIDENED_HINT in n for n in r.notes)


def test_year_from_question_overrides_default() -> None:
    r = ask(service(), period_from=date(2022, 1, 1))  # '2022년부터'
    assert r.window.source == "question"
    assert r.window.label() == "2022.01.01 이후 공고"
    assert "S22" in r.included_notice_ids


def test_only_period_end_does_not_mix_in_default_lookback() -> None:
    r = ask(service(), period_to=date(2023, 12, 31))  # '2023년까지'
    assert r.window == ComparisonWindow(None, date(2023, 12, 31), "question")
    assert r.included_notice_ids[:1] == ("S22",)


def test_lookback_zero_means_no_window() -> None:
    r = ask(service(lookback_years=0))
    assert r.window.source == "all" and "S22" in r.included_notice_ids


def test_resolve_window_rules() -> None:
    assert resolve_window(None, None, as_of=TODAY, lookback_years=1).start == date(2025, 12, 1)
    assert resolve_window(None, None, as_of=TODAY, lookback_years=None).source == "all"
    whole = resolve_window(WHOLE_HISTORY, date(2024, 12, 31), as_of=TODAY, lookback_years=3)
    assert (whole.start, whole.end, whole.source) == (None, date(2024, 12, 31), "all")
    assert whole.label() == "2024.12.31까지 공고"
    default = resolve_window(None, None, as_of=TODAY, lookback_years=3)
    assert default.label() == "최근 3년(2023.12.01 이후 공고, 기본값)"


# ---------------------------------------------------------------------------
# 표본 부족: 유사 지역이 먼저, 기간은 넓히지 않는다
# ---------------------------------------------------------------------------


def test_short_window_expands_regions_first_then_says_so_without_widening() -> None:
    r = ask(service(), period_from=date(2025, 12, 1))  # '최근 1년'
    # 세종 S26 1건 < 3건 → 거리 1.5 이내의 A만 추가(B 1.89는 상한 밖). 그래도 2건 < 3건.
    assert r.regions == ("세종", "A")
    assert r.included_notice_ids == ("A26", "S26")
    assert "S22" not in r.included_notice_ids and "S24" not in r.included_notice_ids
    assert r.window.start == date(2025, 12, 1)
    assert "1.50 이내로" in r.expansion_reason and "A(거리 0.01)" in r.expansion_reason
    hint = [n for n in r.notes if PERIOD_NOT_WIDENED_HINT in n]
    assert hint == [
        "조회 기간 2025.12.01 이후 공고 안에서는 유사 지역 확장을 거쳐도 '신혼부부 특별공급' "
        "비교 가능 공고가 2건으로 기준 3건보다 적습니다. 기간은 자동으로 넓히지 않았습니다. "
        f"{WINDOW_CHANGE_HINT}"
    ]
    assert any("1곳뿐입니다 (다음 후보 B 거리 1.89)" in n for n in r.notes)
    # MCP 출력은 같은 참고에서 자연어 예시 대신 도구 인자를 안내한다
    mcp_notes = [n for n in competition_fields(r)["notes"] if PERIOD_NOT_WIDENED_HINT in n]
    assert len(mcp_notes) == 1
    assert PERIOD_CHANGE_HINT_MCP in mcp_notes[0] and WINDOW_CHANGE_HINT not in mcp_notes[0]


def _general_and_newlywed(general_dates: list[date], newlywed_dates: list[date]):
    records = [
        *(rec(f"G{i}", "세종", d, 10, 40, GENERAL) for i, d in enumerate(general_dates)),
        *(rec(f"N{i}", "세종", d, 10, 30) for i, d in enumerate(newlywed_dates)),
    ]
    # 유사 지역 후보가 없게 지표를 세종만 둔다 (확장 없이 표본 그대로)
    return service(records, [STATS[0]]).compare(
        QueryConditions(region="세종", supply_types=("1순위", "신혼부부"), wants_competition=True)
    )


def test_period_note_names_only_the_short_secondary_scope_in_one_line() -> None:
    days = [date(2024, 3, 1), date(2025, 3, 1), date(2026, 3, 1)]
    r = _general_and_newlywed(days, days[:1])  # 일반공급 1순위 3건, 신혼부부 1건
    assert r.groups[0].label == GENERAL and r.groups[0].result.sample_size == 3
    hint = [n for n in r.notes if PERIOD_NOT_WIDENED_HINT in n]
    assert hint == [
        "'신혼부부 특별공급'은(는) 조회 기간 안의 비교 공고가 기준 3건보다 적습니다. "
        "기간은 자동으로 넓히지 않았습니다."
    ]


def test_period_note_is_written_for_the_short_primary_and_lists_other_short_scopes() -> None:
    r = _general_and_newlywed([date(2025, 3, 1)], [date(2025, 4, 1)])  # 둘 다 1건
    hint = [n for n in r.notes if PERIOD_NOT_WIDENED_HINT in n]
    assert len(hint) == 1
    assert hint[0].startswith(
        "조회 기간 최근 3년(2023.12.01 이후 공고, 기본값) 안에서는 유사 지역 확장을 거쳐도 "
        "'일반공급 1순위' 비교 가능 공고가 1건으로 기준 3건보다 적습니다. "
        "'신혼부부 특별공급'도 기준보다 적습니다."
    )
    assert hint[0].endswith(WINDOW_CHANGE_HINT)


def test_card_window_hint_and_period_note_use_the_same_examples() -> None:
    assert WINDOW_CHANGE_HINT == PERIOD_CHANGE_HINT
    assert PERIOD_EXAMPLES in WINDOW_CHANGE_HINT
    # 예시는 모두 질문 추출기가 알아듣는 기간 표현이다
    for phrase in ("최근 1년", "2024년 이후", "전체 기간"):
        assert f"'{phrase}'" in PERIOD_EXAMPLES
        assert find_period(f"세종 {phrase} 경쟁률", TODAY) != (None, None)


def test_no_period_hint_when_samples_are_enough() -> None:
    r = ask(service())
    assert not any(PERIOD_NOT_WIDENED_HINT in n for n in r.notes)


# ---------------------------------------------------------------------------
# 2. 비교 기간 표시와 제도 변화 안내
# ---------------------------------------------------------------------------


def test_groups_carry_compared_period_and_card_shows_it() -> None:
    r = ask(service())
    group = r.groups[0]
    assert (group.period_start, group.period_end) == (date(2024, 1, 15), date(2026, 10, 20))
    assert (r.period_start, r.period_end) == (date(2024, 1, 15), date(2026, 10, 20))

    card = build_competition_card(BranchOutcome(CardStatus.OK, r))
    label = "비교 기간: 2024.01 ~ 2026.10 (공고 3건)"
    assert card.period_label == label and card.groups[0].period_label == label
    assert card.window_from == date(2023, 12, 1) and card.window_to is None
    assert card.window_label == (
        f"조회 기간: 최근 3년(2023.12.01 이후 공고, 기본값). {WINDOW_CHANGE_HINT}"
    )
    mcp = competition_fields(r)
    assert mcp["period_label"] == label and mcp["groups"][0].period_label == label
    # MCP는 같은 조회 기간에 질문 예시 대신 도구 인자(period_from·whole_period)를 안내한다
    assert mcp["window_label"] == (
        f"조회 기간: 최근 3년(2023.12.01 이후 공고, 기본값). {PERIOD_CHANGE_HINT_MCP}"
    )
    assert "whole_period" in mcp["window_label"] and mcp["window_from"] == date(2023, 12, 1)


def test_single_month_period_label() -> None:
    assert compared_period_label(date(2026, 10, 1), date(2026, 10, 20), 2) == (
        "비교 기간: 2026.10 (공고 2건)"
    )
    assert compared_period_label(None, None, 0) is None


def test_period_per_group_differs_by_scope() -> None:
    records = [
        *SEJONG,
        rec("S23G", "세종", date(2023, 12, 20), 10, 40, GENERAL),
        rec("S24G", "세종", date(2024, 2, 1), 10, 40, GENERAL),
        rec("S25G", "세종", date(2025, 1, 1), 10, 40, GENERAL),
    ]
    r = service(records).compare(
        QueryConditions(region="세종", supply_types=("1순위", "신혼부부"), wants_competition=True)
    )
    periods = {g.label: (g.period_start, g.period_end) for g in r.groups}
    assert periods[GENERAL] == (date(2023, 12, 20), date(2025, 1, 1))
    assert periods[NEWLYWED] == (date(2024, 1, 15), date(2026, 10, 20))
    card = build_competition_card(BranchOutcome(CardStatus.OK, r))
    assert card.period_label == "비교 기간: 2023.12 ~ 2025.01 (공고 3건)"  # 대표 = 일반공급 1순위
    # 범위들을 합친 비교 공고가 2023 ~ 2026 → 제도 변화 안내 한 번
    assert card.notes.count(ERA_NOTE) == 1
    assert all(ERA_NOTE not in g.notes for g in card.groups)


def test_era_note_only_when_compared_notices_span_more_than_two_calendar_years() -> None:
    assert ERA_NOTE in ask(service()).notes  # 2024 ~ 2026
    recent = ask(service(), period_from=date(2025, 1, 1))  # S25 2025-06, S26 2026-10, A26
    assert recent.period_start.year == 2025 and recent.period_end.year == 2026
    assert ERA_NOTE not in recent.notes


def test_unverified_card_has_window_but_no_period_numbers() -> None:
    r = ask(service())
    card = build_competition_card(BranchOutcome(CardStatus.TEMPORARY_FAILURE, r))
    assert card.window_label is not None
    assert card.period_label is None and card.groups[0].period_label is None


def test_validation_rejects_inconsistent_period() -> None:
    conditions = QueryConditions(region="세종", supply_types=("신혼부부",))
    scope = ask(service()).groups[0].result
    assert validate_competition(scope, conditions) == []
    swapped = replace(scope, period_start=scope.period_end, period_end=scope.period_start)
    assert any("비교 기간" in p for p in validate_competition(swapped, conditions))
    future = replace(scope, period_end=TODAY)
    assert any("비교 기간" in p for p in validate_competition(future, conditions))
    half = replace(scope, period_end=None)
    assert any("한쪽 끝" in p for p in validate_competition(half, conditions))


class _PeriodIgnoringSource(InMemoryCompetitionData):
    """기간 조건을 놓치는 요약 소스 (SQL 회귀를 흉내 낸다). 교차 검증 원값은 주지 않는다."""

    def notice_summaries(self, supply_types, conditions, **kw):
        return super().notice_summaries(
            supply_types, replace(conditions, period_from=None, period_to=None), **kw
        )


def test_validation_rejects_notices_outside_the_window() -> None:
    """요약 소스가 기간을 놓쳐 2022년 공고가 섞이면(몰래 넓힌 결과) 카드 검증이 거절한다."""
    data = _PeriodIgnoringSource([*SEJONG, *OTHERS], STATS)
    svc = CompetitionService(data, data, today=lambda: TODAY)
    conditions = QueryConditions(region="세종", supply_types=("신혼부부",), wants_competition=True)
    leaked = svc.compare(conditions)
    assert "S22" in leaked.included_notice_ids  # 전제: 기간 밖 공고가 섞였다
    problems = validate_competition(leaked, conditions) + validate_competition_groups(
        leaked, conditions
    )
    assert any("조회 기간 밖" in p for p in problems)
    ok = ask(service())
    assert validate_competition(ok, conditions) == []
    assert validate_competition_groups(ok, conditions) == []


def test_pure_compare_competition_uses_same_window() -> None:
    r = compare_competition(
        QueryConditions(region="세종", supply_types=("신혼부부",)),
        [*SEJONG, *OTHERS],
        STATS,
        as_of=TODAY,
    )
    assert r.window.source == "default" and r.included_notice_ids == ("S24", "S25", "S26")


# ---------------------------------------------------------------------------
# 3. 유사 지역 거리 상한
# ---------------------------------------------------------------------------


def test_regions_beyond_distance_cap_are_not_used_and_nearest_is_reported() -> None:
    records = [rec("S26", "세종", date(2026, 10, 20), 10, 20), *OTHERS[1:]]  # B만 후보
    r = ask(service(records))
    assert r.regions == ("세종",) and r.expansion_reason is None
    assert any(
        "가장 가까운 후보 B도 지표 거리 1.89로 기준 1.50보다 멀어 유사 지역으로 넓히지 못했습니다"
        in n
        for n in r.notes
    )
    # 상한을 끄면(실험용) B로 넓힌다
    uncapped = ask(service(records, similar_region_max_distance=None))
    assert uncapped.regions == ("세종", "B")


def test_distance_cap_is_configurable() -> None:
    records = [rec("S26", "세종", date(2026, 10, 20), 10, 20), *OTHERS[1:]]
    r = ask(service(records, similar_region_max_distance=2.0))
    assert r.regions == ("세종", "B") and "2.00 이내로" in r.expansion_reason


# ---------------------------------------------------------------------------
# 4. 지표 공표 지연과 순이동 12개월 합
# ---------------------------------------------------------------------------


def _months(region, end, values):
    rows = []
    y, m = end.year, end.month
    for v in reversed(values):
        last = date(y + m // 12, m % 12 + 1, 1) - timedelta(days=1)
        rows.append(RegionStats(region, last, net_migration=v))
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    return rows


def test_publication_lag_hides_recent_indicators() -> None:
    stats = [
        RegionStats("세종", date(2026, 10, 31), population=100),  # 10-31 + 45 = 12-15
        *STATS[1:],
    ]
    records = [rec("S26", "세종", date(2026, 10, 20), 10, 20), *OTHERS]
    r = ask(service(records, stats))
    assert r.regions == ("세종",)
    assert any("2026-12-05 이전에 공표된 세종 지역 지표가 없어" in n for n in r.notes)
    # 공표 지연을 0으로 두면(설정) 10월 값을 쓴다
    assert ask(service(records, stats, publication_lag_days=0)).regions == ("세종", "A")
    # 12-16이면 45일 지연으로도 공표된 값
    later = latest_stats_before(stats, date(2026, 12, 16))
    assert later["세종"].population == 100


def test_net_migration_is_trailing_twelve_month_sum_of_published_months() -> None:
    values = list(range(1, 14))  # 2025-10 ~ 2026-10 (13개월)
    stats = _months("세종", date(2026, 10, 31), values)
    latest = latest_stats_before(stats, TODAY)["세종"]
    # 10월 값(13)은 공표 전 → 2025-10 ~ 2026-09 12개월 = 1 + ... + 12
    assert latest.net_migration == sum(range(1, 13))
    assert latest.ref_date == date(2026, 9, 30)


def test_net_migration_with_a_missing_month_is_not_used() -> None:
    stats = [
        r for r in _months("세종", date(2026, 9, 30), [10] * 12) if r.ref_date != date(2026, 3, 31)
    ]
    stats.append(RegionStats("세종", date(2026, 9, 30), population=100))
    latest = latest_stats_before(stats, TODAY)["세종"]
    assert latest.net_migration is None and latest.population == 100


def test_single_month_net_migration_is_not_an_indicator() -> None:
    # 한 달 값만으로는 지역을 견주지 않는다 → 인구만으로 거리 계산
    stats = [replace(s, net_migration=1_000.0) for s in STATS]
    records = [rec("S26", "세종", date(2026, 10, 20), 10, 20), *OTHERS]
    r = ask(service(records, stats))
    assert "순이동" not in (r.expansion_reason or "")


# ---------------------------------------------------------------------------
# 환경 변수
# ---------------------------------------------------------------------------


def test_settings_from_env_defaults_and_overrides() -> None:
    default = competition_settings_from_env({})
    assert (
        default.lookback_years,
        default.similar_region_max_distance,
        default.publication_lag_days,
    ) == (3, 1.5, 45)
    env = {
        "COMPETITION_LOOKBACK_YEARS": "5",
        "SIMILAR_REGION_MAX_DISTANCE": "0.8",
        "PUBLICATION_LAG_DAYS": "30",
    }
    custom = competition_settings_from_env(env)
    assert (
        custom.lookback_years,
        custom.similar_region_max_distance,
        custom.publication_lag_days,
    ) == (5, 0.8, 30)
    assert (
        competition_settings_from_env(
            {"SIMILAR_REGION_MAX_DISTANCE": "off"}
        ).similar_region_max_distance
        is None
    )
    assert competition_settings_from_env({"COMPETITION_LOOKBACK_YEARS": "0"}).lookback_years == 0
    assert ServingConfig.from_env(env).competition == custom


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("COMPETITION_LOOKBACK_YEARS", "-1"),
        ("COMPETITION_LOOKBACK_YEARS", "three"),
        ("SIMILAR_REGION_MAX_DISTANCE", "0"),
        ("SIMILAR_REGION_MAX_DISTANCE", "nan"),
        ("PUBLICATION_LAG_DAYS", "-5"),
    ],
)
def test_bad_env_values_are_config_errors(name: str, value: str) -> None:
    with pytest.raises(ServingConfigError) as exc:
        competition_settings_from_env({name: value})
    assert name in str(exc.value)  # 변수 이름만 알린다 (값은 되풀이하지 않음, _parse_number)


# ---------------------------------------------------------------------------
# 질문의 기간 표현
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("세종 경쟁률", (None, None)),
        ("최근 1년 세종 경쟁률", (date(2025, 12, 1), None)),
        ("세종 최근 3년 경쟁률", (date(2023, 12, 1), None)),
        ("세종 최근 6개월 경쟁률", (date(2026, 6, 1), None)),
        ("세종 2022년부터 경쟁률", (date(2022, 1, 1), None)),
        ("세종 2024년 이후 경쟁률", (date(2024, 1, 1), None)),
        ("세종 2024년 이후 2025년까지 공고 경쟁률", (date(2024, 1, 1), date(2025, 12, 31))),
        ("세종 2023~2025 경쟁률", (date(2023, 1, 1), date(2025, 12, 31))),
        ("세종 2023년부터 2025년까지 경쟁률", (date(2023, 1, 1), date(2025, 12, 31))),
        ("작년 세종 경쟁률", (date(2025, 1, 1), date(2025, 12, 31))),
        ("지난해 세종 경쟁률", (date(2025, 1, 1), date(2025, 12, 31))),
        ("재작년 세종 경쟁률", (date(2024, 1, 1), date(2024, 12, 31))),
        ("올해 세종 경쟁률", (date(2026, 1, 1), None)),
        ("2024년 세종 경쟁률", (date(2024, 1, 1), date(2024, 12, 31))),
        ("세종 전체 기간 경쟁률", (WHOLE_HISTORY, None)),
        ("세종 모든 기간 경쟁률 보여줘", (WHOLE_HISTORY, None)),
        ("2024년 이전 기간 세종 경쟁률", (None, date(2024, 12, 31))),  # '이전 기간' ≠ '전 기간'
        ("지난 1년 세종 경쟁률", (date(2025, 12, 1), None)),
        ("지난 6개월 세종 경쟁률", (date(2026, 6, 1), None)),
        ("작년부터 세종 경쟁률", (date(2025, 1, 1), None)),
        ("재작년 이후 세종 경쟁률", (date(2024, 1, 1), None)),
        ("작년과 올해 세종 경쟁률", (date(2025, 1, 1), None)),
        ("세종 2023년~현재 경쟁률", (date(2023, 1, 1), None)),
        ("세종 2024년 3월부터 2025년 2월까지 경쟁률", (date(2024, 3, 1), date(2025, 2, 28))),
        ("세종 2025년 3월~6월 경쟁률", (date(2025, 3, 1), date(2025, 6, 30))),
        ("세종 2024년부터 2025년 6월까지 경쟁률", (date(2024, 1, 1), date(2025, 6, 30))),
        ("세종 2025년 12월 공고 경쟁률", (date(2025, 12, 1), date(2025, 12, 31))),
        # 가구 사정의 연도는 기간이 아니다 (기본 조회 기간을 쓴다)
        ("2025년에 결혼한 신혼부부 세종 경쟁률", (None, None)),
        ("2024년 3월 출산 신생아 특별공급 세종 경쟁률", (None, None)),
        ("2001년생 청년 세종 경쟁률", (None, None)),
    ],
)
def test_period_phrases(question: str, expected: tuple[date | None, date | None]) -> None:
    assert find_period(question, TODAY) == expected
    conditions = RuleBasedExtractor(today=lambda: TODAY).extract(question)
    assert (conditions.period_from, conditions.period_to) == expected


def test_llm_whole_period_flag_maps_to_whole_history() -> None:
    parsed = ExtractedConditions(region="세종", whole_period=True, wants_competition=True)
    assert to_conditions(parsed).period_from == WHOLE_HISTORY
    plain = ExtractedConditions(region="세종", period_from="2025-12-01")
    assert to_conditions(plain).period_from == date(2025, 12, 1)
