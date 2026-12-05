"""카드 계약: 경쟁률 계열별 범위(groups)와 통근 후보의 노선 번호·정류장 이름.

경쟁률 (사용자 결정 a안: 일반공급과 특별공급을 한 분모로 합치지 않는다)
- 카드는 CompetitionService가 돌려준 범위를 모두 싣고, 범위마다 검증한다. 하나라도 검증에
  실패하면 카드 전체를 거절한다.
- 최상위 수치는 대표 범위 값이고 basis에 "기준: 일반공급 1순위"처럼 밝힌다.
- 참고에는 계열 분리 안내와 일반공급 전환분 안내(TRANSFER_NOTE)를 남기고, 범위별 수치 문장은
  groups가 대신하므로 뺀다.

손으로 계산한 기대값 (세종, 공고 N1·N2)
    일반공급 1순위  N1 50/100, N2 30/90           → 80/190 = 2.375
    특별공급 합계   N1 (10+10)/(30+50)=20/80, N2 20/40 → 40/120 = 3.0
    신혼부부 특별공급 N1 10/30, N2 20/40          → 30/70
    생애최초 특별공급 N1 10/50                     → 10/50 = 5.0
    (일반+특별을 더하면 120/310 ≈ 2.583 — 이 값은 어디에도 나오면 안 된다)

통근
- TAGO ID('SJB293000204') 대신 노선 번호와 승·하차 정류장 이름으로 요약한다.
- 방향은 상행·하행·전구간·순환만 보인다.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date

import pytest

from housing_rag.agent.cards import (
    CommuteCard,
    CompetitionCard,
    direction_label,
    is_group_line,
    route_summary,
)
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import FakeCommuteTool, FakeCompetitionTool, FakeEvidenceTool
from housing_rag.agent.graph import AgentSettings, AskGraph
from housing_rag.analytics.commute_cypher import _record_to_option
from housing_rag.analytics.competition import (
    TRANSFER_NOTE,
    CompetitionGroup,
    CompetitionScope,
    GroupedCompetitionResult,
    combine_groups,
)
from housing_rag.analytics.tools import CompetitionService, InMemoryCompetitionData
from housing_rag.domain import (
    CardStatus,
    CommuteOption,
    CommuteResult,
    CompetitionRecord,
    CompetitionResult,
    Exclusion,
    NoticeCounts,
)

AS_OF = date(2026, 1, 1)
GENERAL = "일반공급 1순위"
NEWLYWED = "신혼부부 특별공급"
FIRST_HOME = "생애최초 특별공급"


def _rec(notice_id: str, supply_type: str, supply: int, applicants: int) -> CompetitionRecord:
    return CompetitionRecord(
        notice_id, "세종", date(2024, 3, 4), supply_type, "084.0000A", supply, applicants
    )


RECORDS = [
    _rec("N1", GENERAL, 50, 100),
    _rec("N1", NEWLYWED, 10, 30),
    _rec("N1", FIRST_HOME, 10, 50),
    _rec("N2", GENERAL, 30, 90),
    _rec("N2", NEWLYWED, 20, 40),
]


def _graph(competition: object, commute: object | None = None) -> AskGraph:
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=FakeEvidenceTool(),
        competition=competition,  # type: ignore[arg-type]
        commute=commute or FakeCommuteTool(CommuteResult("정부세종청사", ())),  # type: ignore[arg-type]
        settings=AgentSettings(),
    )


async def _competition_card(competition: object) -> CompetitionCard:
    graph = _graph(competition)
    try:
        result = await graph.run("세종 경쟁률 알려줘", overrides={"region": "세종"})
    finally:
        graph.close()
    return next(c for c in result.cards if isinstance(c, CompetitionCard))


def _service() -> CompetitionService:
    data = InMemoryCompetitionData(RECORDS)
    return CompetitionService(data, data, today=lambda: AS_OF, min_samples=1)


# ---------------------------------------------------------------------------
# 경쟁률: 계열별 범위
# ---------------------------------------------------------------------------


async def test_card_shows_every_scope_separately_with_basis() -> None:
    card = await _competition_card(_service())

    assert card.status is CardStatus.OK
    assert card.basis == f"기준: {GENERAL}"
    labels = [g.label for g in card.groups]
    assert labels == [GENERAL, "특별공급 합계", NEWLYWED, FIRST_HOME]
    by_label = {g.label: g for g in card.groups}
    expected = {
        GENERAL: (80, 190, 2.375, ["N1", "N2"]),
        "특별공급 합계": (40, 120, 3.0, ["N1", "N2"]),
        NEWLYWED: (30, 70, 70 / 30, ["N1", "N2"]),
        FIRST_HOME: (10, 50, 5.0, ["N1"]),
    }
    for label, (supply, applicants, ratio, notices) in expected.items():
        g = by_label[label]
        assert (g.total_supply, g.total_applicants) == (supply, applicants)
        assert g.aggregate_ratio == pytest.approx(ratio)
        assert [n.notice_id for n in g.compared_notices] == notices
        assert g.sample_size == len(notices)
        for n in g.compared_notices:
            assert n.ratio == pytest.approx(n.applicant_count / n.supply_count)

    assert by_label[GENERAL].family == "일반공급" and not by_label[GENERAL].family_total
    total = by_label["특별공급 합계"]
    assert total.family == "특별공급" and total.family_total
    assert GENERAL not in total.supply_types
    assert all("특별공급" in t for t in total.supply_types)

    # 최상위 수치 = 대표 범위(일반공급 1순위)
    primary = card.groups[0]
    assert (card.total_supply, card.total_applicants) == (80, 190)
    assert card.aggregate_ratio == primary.aggregate_ratio
    assert card.compared_notices == primary.compared_notices


async def test_card_never_shows_general_plus_special_ratio() -> None:
    card = await _competition_card(_service())
    combined_supply, combined_applicants = 80 + 40, 190 + 120
    combined_ratio = combined_applicants / combined_supply
    shown = [card, *card.groups]
    assert all(x.total_supply != combined_supply for x in shown)
    assert all(
        x.aggregate_ratio is None or not math.isclose(x.aggregate_ratio, combined_ratio)
        for x in shown
    )
    families = {g.family for g in card.groups}
    assert families == {"일반공급", "특별공급"}
    for g in card.groups:  # 한 범위 = 한 계열
        assert all(("특별공급" in t) == (g.family == "특별공급") for t in g.supply_types)


async def test_card_notes_keep_separation_and_transfer_notes_but_not_group_lines() -> None:
    card = await _competition_card(_service())
    assert TRANSFER_NOTE in card.notes
    assert any("한 분모로 합치지 않고" in n for n in card.notes)
    other_labels = [g.label for g in card.groups[1:]]
    assert not any(is_group_line(n, other_labels) for n in card.notes)


def test_is_group_line_does_not_match_transfer_note() -> None:
    assert TRANSFER_NOTE.startswith(GENERAL)
    assert not is_group_line(TRANSFER_NOTE, [GENERAL])
    assert is_group_line(f"{GENERAL}: 공고 2건, 경쟁률 2.38", [GENERAL])
    assert is_group_line(f"{GENERAL} (지역: 세종, 대전): 비교 가능한 공고 없음", [GENERAL])


def _result(
    ids: tuple[str, ...],
    counts: dict[str, NoticeCounts],
    *,
    exclusions: tuple[Exclusion, ...] = (),
) -> CompetitionResult:
    supply = sum(c.supply for c in counts.values())
    applicants = sum(c.applicants for c in counts.values())
    return CompetitionResult(
        regions=("세종",),
        expansion_reason=None,
        included_notice_ids=ids,
        total_supply=supply,
        total_applicants=applicants,
        aggregate_ratio=applicants / supply if supply else None,
        per_notice_ratios={n: c.applicants / c.supply for n, c in counts.items()},
        exclusions=exclusions,
        sample_size=len(ids),
        per_notice_counts=counts,
        as_of=AS_OF,
    )


GENERAL_SCOPE = CompetitionScope(GENERAL, "일반공급", (GENERAL,))
NEWLYWED_SCOPE = CompetitionScope(NEWLYWED, "특별공급", (NEWLYWED,))
GENERAL_RESULT = _result(("N1",), {"N1": NoticeCounts(50, 100)})
NEWLYWED_RESULT = _result(("N1",), {"N1": NoticeCounts(10, 30)})


async def test_any_invalid_group_rejects_whole_card() -> None:
    broken = replace(NEWLYWED_RESULT, aggregate_ratio=9.9)  # 30 ÷ 10 = 3.0이어야 한다
    grouped = combine_groups([(GENERAL_SCOPE, GENERAL_RESULT), (NEWLYWED_SCOPE, broken)])
    card = await _competition_card(FakeCompetitionTool(grouped))
    assert card.status is CardStatus.TEMPORARY_FAILURE
    assert card.error_type == "validation_error"
    assert card.groups == [] and card.aggregate_ratio is None


async def test_mixed_family_scope_is_rejected() -> None:
    mixed = CompetitionScope("섞인 범위", "일반공급", (GENERAL, NEWLYWED), family_total=True)
    counts = {"N1": NoticeCounts(60, 130)}
    grouped = combine_groups([(mixed, _result(("N1",), counts))])
    card = await _competition_card(FakeCompetitionTool(grouped))
    assert card.status is CardStatus.TEMPORARY_FAILURE
    assert card.error_type == "validation_error"


@pytest.mark.parametrize(
    "scope",
    [
        # 계열 이름이 실제 유형의 계열과 다름 (특별공급 유형을 '일반공급' 범위로)
        CompetitionScope(GENERAL, "일반공급", (NEWLYWED,)),
        # 별칭표 밖 이름: 계열을 알 수 없다
        CompetitionScope(GENERAL, "일반공급", (GENERAL, "X 특별공급(별칭표 밖)")),
        # 유형이 비어 있음
        CompetitionScope(GENERAL, "일반공급", ()),
    ],
)
async def test_scope_family_must_match_known_member_types(scope: CompetitionScope) -> None:
    grouped = combine_groups([(scope, GENERAL_RESULT)])
    card = await _competition_card(FakeCompetitionTool(grouped))
    assert card.status is CardStatus.TEMPORARY_FAILURE
    assert card.error_type == "validation_error"
    assert card.groups == [] and card.total_supply is None


async def test_primary_must_match_top_level_values() -> None:
    grouped = combine_groups([(GENERAL_SCOPE, GENERAL_RESULT), (NEWLYWED_SCOPE, NEWLYWED_RESULT)])
    # 최상위 값을 특별공급 범위 값으로 바꿔치기: basis("기준: 일반공급 1순위")와 맞지 않는다
    swapped = replace(
        grouped,
        total_supply=10,
        total_applicants=30,
        aggregate_ratio=3.0,
        per_notice_ratios={"N1": 3.0},
        per_notice_counts={"N1": NoticeCounts(10, 30)},
    )
    card = await _competition_card(FakeCompetitionTool(swapped))
    assert card.status is CardStatus.TEMPORARY_FAILURE


async def test_special_scope_is_shown_even_when_primary_has_no_comparable_notice() -> None:
    excluded = _result((), {}, exclusions=(Exclusion("N9", "집계 단위가 달라 제외"),))
    grouped = combine_groups([(GENERAL_SCOPE, excluded), (NEWLYWED_SCOPE, NEWLYWED_RESULT)])
    assert not grouped.included_notice_ids  # 대표 범위는 비교 공고 없음
    card = await _competition_card(FakeCompetitionTool(grouped))
    assert card.status is CardStatus.OK
    assert card.basis == f"기준: {GENERAL}"
    assert card.aggregate_ratio is None and card.compared_notices == []
    # 대표 범위 총계(0세대·0건)를 실제 값처럼 싣지 않는다
    assert (card.total_supply, card.total_applicants, card.sample_size) == (None, None, 0)
    primary = card.groups[0]
    assert (primary.total_supply, primary.total_applicants, primary.sample_size) == (None, None, 0)
    special = card.groups[1]
    assert special.label == NEWLYWED and special.aggregate_ratio == pytest.approx(3.0)
    assert [e.notice_id for e in card.groups[0].exclusions] == ["N9"]


async def test_empty_card_lists_groups_without_unverified_numbers() -> None:
    excluded = _result((), {}, exclusions=(Exclusion("N9", "접수 건수 없음"),))
    grouped = combine_groups([(GENERAL_SCOPE, excluded), (NEWLYWED_SCOPE, excluded)])
    card = await _competition_card(FakeCompetitionTool(grouped))
    assert card.status is CardStatus.EMPTY
    assert [g.label for g in card.groups] == [GENERAL, NEWLYWED]
    for g in card.groups:
        assert g.total_supply is None and g.aggregate_ratio is None
        assert g.compared_notices == [] and [e.notice_id for e in g.exclusions] == ["N9"]


async def test_plain_result_without_groups_keeps_old_card_shape() -> None:
    card = await _competition_card(FakeCompetitionTool(GENERAL_RESULT))
    assert card.status is CardStatus.OK
    assert card.basis is None and card.groups == []
    assert card.total_supply == 50


def test_grouped_result_is_a_competition_result() -> None:
    grouped = combine_groups([(GENERAL_SCOPE, GENERAL_RESULT)])
    assert isinstance(grouped, GroupedCompetitionResult)
    assert isinstance(grouped.groups[0], CompetitionGroup)


# ---------------------------------------------------------------------------
# 통근: 노선 번호·정류장 이름
# ---------------------------------------------------------------------------

NAMED = CommuteOption(
    "C-101",
    "SJB293000204",
    "전구간",
    "SJB293011111",
    "SJB293022222",
    3,
    9,
    "route",
    route_no="661",
    board_stop_name="한솔동",
    alight_stop_name="정부세종청사남측",
)


async def _commute_card(option: CommuteOption) -> CommuteCard:
    graph = _graph(
        FakeCompetitionTool(GENERAL_RESULT),
        FakeCommuteTool(CommuteResult("정부세종청사", (option,))),
    )
    try:
        result = await graph.run(
            "세종 통근 단지", overrides={"commute_destination": "정부세종청사"}
        )
    finally:
        graph.close()
    return next(c for c in result.cards if isinstance(c, CommuteCard))


async def test_commute_card_shows_route_number_and_stop_names() -> None:
    card = await _commute_card(NAMED)
    assert card.status is CardStatus.OK
    (c,) = card.candidates
    assert c.route_no == "661" and c.direction_label == "전구간"
    assert (c.board_stop_name, c.alight_stop_name) == ("한솔동", "정부세종청사남측")
    assert c.stop_count == 6
    assert c.summary == "661번(전구간) 한솔동 승차 → 정부세종청사남측 하차, 6정류장"
    assert "SJB" not in c.summary
    assert c.route_id == "SJB293000204"  # 원값 대조용 ID는 남는다


async def test_commute_card_falls_back_to_ids_without_names() -> None:
    plain = CommuteOption("C-1", "B1", "상행", "S-12", "S-20", 3, 9, "route")
    (c,) = (await _commute_card(plain)).candidates
    assert c.route_no is None and c.board_stop_name is None
    assert c.summary == "노선 B1(상행) S-12 승차 → S-20 하차, 6정류장"


async def test_straight_line_candidate_summary() -> None:
    straight = CommuteOption("C-2", "", "", "", "", 0, 0, "straight_line", distance_m=1850.0)
    (c,) = (await _commute_card(straight)).candidates
    assert c.summary == "직선거리 1,850m (직행 여부 미확인)"
    assert c.route_no is None and c.direction_label is None


@pytest.mark.parametrize(
    ("direction", "label"),
    [("상행", "상행"), ("하행", "하행"), ("전구간", "전구간"), ("순환", "순환"), ("0", None)],
)
def test_direction_labels(direction: str, label: str | None) -> None:
    assert direction_label(direction) == label
    summary = route_summary(
        route_no="B2", route_id="R", direction=direction, board="가", alight="나", stop_count=2
    )
    assert summary.startswith(f"B2번({label}) " if label else "B2번 가")


def test_neo4j_record_maps_labels_and_labels_do_not_change_identity() -> None:
    record = {
        "complex_id": "C-101",
        "route_id": "SJB293000204",
        "direction": "전구간",
        "board_stop_id": "SJB293011111",
        "alight_stop_id": "SJB293022222",
        "board_seq": 3,
        "alight_seq": 9,
        "route_no": 661,  # 숫자로 적재된 노선 번호도 문자열로
        "board_stop_name": " 한솔동 ",
        "alight_stop_name": "",
    }
    option = _record_to_option(record)
    assert option.route_no == "661"
    assert option.board_stop_name == "한솔동"
    assert option.alight_stop_name is None  # 빈 이름은 모름
    # 이름 없는 기록(데모 그래프·옛 쿼리)도 읽는다
    bare = _record_to_option(
        {k: v for k, v in record.items() if "name" not in k and k != "route_no"}
    )
    assert bare.route_no is None and bare.board_stop_name is None
    # 이름은 표시용이라 기준 구현(이름 없음)과의 대조에 영향이 없다
    assert option == bare and hash(option) == hash(bare)
