"""경쟁률을 물은 답변은 첫 문장에서 범위별 경쟁률을 직접 말한다 (경쟁률 비교 요약).

사용자 사례: "세종 신혼부부 특별공급이랑 신생아 특별공급 경쟁률 비교"에 답변이 신청 자격 확인
안내·정정 이력으로 시작하고 경쟁률은 뒤쪽 목록으로만 나왔다. 원하는 답은 "신혼부부는 1.88대 1,
신생아는 4.00대 1"처럼 바로 비교한 문장이다. LLM 답변이 없을 때(시간 초과·예산·가드)의 대체
답변도 같은 문장으로 시작해야 한다.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    ANSWER_INSTRUCTIONS,
    FALLBACK_MESSAGES,
    LEAD_TITLE,
    AnswerDraft,
    AnswerInput,
    DraftDelta,
    DraftDone,
    build_answer_input,
    compose_answer,
    fallback_answer,
    is_judgment,
    validate_draft,
)
from housing_rag.agent.cards import (
    ComparedNotice,
    CompetitionCard,
    CompetitionGroupItem,
    CorrectionHistoryItem,
    EvidenceItem,
    NoticeChecklistCard,
)
from housing_rag.domain import CardStatus, DocumentKind

AS_OF = date(2026, 12, 1)
NEWLYWED = "신혼부부 특별공급"
NEWBORN = "신생아 특별공급"
NEWBORN_ALONE = "신생아 특별공급 · 세종만"


def notice(nid: str, supply: int, applicants: int) -> ComparedNotice:
    return ComparedNotice(
        notice_id=nid, supply_count=supply, applicant_count=applicants, ratio=applicants / supply
    )


def group(
    label: str,
    regions: list[str],
    notices: list[ComparedNotice],
    start: date,
    end: date,
    *,
    family_total: bool = False,
    family: str = "특별공급",
    expansion_reason: str | None = None,
    notes: list[str] | None = None,
) -> CompetitionGroupItem:
    supply = sum(n.supply_count for n in notices)
    applicants = sum(n.applicant_count for n in notices)
    span = (
        f"{start:%Y.%m}"
        if (start.year, start.month) == (end.year, end.month)
        else f"{start:%Y.%m} ~ {end:%Y.%m}"
    )
    return CompetitionGroupItem(
        label=label,
        family=family,
        family_total=family_total,
        regions=regions,
        expansion_reason=expansion_reason,
        compared_notices=notices,
        total_supply=supply,
        total_applicants=applicants,
        aggregate_ratio=applicants / supply,
        sample_size=len(notices),
        notes=notes or [],
        period_start=start,
        period_end=end,
        period_label=f"비교 기간: {span} (공고 {len(notices)}건)",
    )


# 세종: 신혼부부 3건 319/601 = 1.88, 신생아는 세종 1건 68/272 = 4.00 → 유사 지역 포함 10건
SEJONG_TOTAL = group(
    "특별공급 합계(요청 유형)",
    ["세종"],
    [notice("2024000725", 126, 182), notice("2025000563", 91, 232), notice("2026000323", 170, 459)],
    date(2025, 1, 10),
    date(2026, 7, 31),
    family_total=True,
)
SEJONG_NEWLYWED = group(
    NEWLYWED,
    ["세종"],
    [notice("2024000725", 126, 182), notice("2025000563", 91, 232), notice("2026000323", 102, 187)],
    date(2025, 1, 10),
    date(2026, 7, 31),
)
NEWBORN_EXPANDED = group(
    NEWBORN,
    ["세종", "제주", "울산", "대전"],
    [
        notice("2026000323", 68, 272),
        *(notice(f"X{i}", 34, 17) for i in range(8)),
        notice("X8", 30, 22),
    ],  # 370세대 / 430건 = 1.16
    date(2026, 7, 3),
    date(2026, 11, 13),
    expansion_reason="세종의 비교 가능 공고가 1건으로 기준 3건보다 적어 유사 지역 추가",
)
NEWBORN_SEJONG = group(
    NEWBORN_ALONE,
    ["세종"],
    [notice("2026000323", 68, 272)],
    date(2026, 7, 31),
    date(2026, 7, 31),
    notes=["세종만 계산한 값입니다. 비교 가능 공고가 1건으로 기준 3건보다 적어 표본이 적습니다."],
)


def comparison_card() -> CompetitionCard:
    total = SEJONG_TOTAL
    return CompetitionCard(
        status=CardStatus.OK,
        basis=f"기준: {total.label}",
        regions=["세종"],
        compared_notices=total.compared_notices,
        total_supply=total.total_supply,
        total_applicants=total.total_applicants,
        aggregate_ratio=total.aggregate_ratio,
        sample_size=total.sample_size,
        as_of=date(2026, 12, 5),
        groups=[SEJONG_TOTAL, SEJONG_NEWLYWED, NEWBORN_EXPANDED, NEWBORN_SEJONG],
        period_start=total.period_start,
        period_end=total.period_end,
        period_label=total.period_label,
    )


EVIDENCE = EvidenceItem(
    topic="공고 근거",
    notice_id="2026000323",
    document_id="2026000323-correction-1",
    notice_version=2,
    page=7,
    page_label="7쪽",
    item_no="Ⅲ-2",
    quote="신생아 특별공급 신청자격: 입주자모집공고일 현재 2세 미만 자녀",
    valid_from_version=2,
    document_kind=DocumentKind.CORRECTION,
    applied_version_label="정정공고 v2 문구, 현재 게시 버전 v2 기준",
)
HISTORY = CorrectionHistoryItem(
    notice_id="2026000323",
    document_id="2026000323-correction-1",
    correction_date=date(2026, 7, 20),
    original_pages=[7],
    titles=["신생아 특별공급 신청자격"],
    label="2026.07.20 정정: 원공고 7쪽 (신생아 특별공급 신청자격)",
)
CHECKLIST = NoticeChecklistCard(
    status=CardStatus.OK, evidence=[EVIDENCE], correction_history=[HISTORY]
)


def answer_input() -> AnswerInput:
    return build_answer_input([CHECKLIST, comparison_card()], AS_OF)


def total_id(ai: AnswerInput, scope: str) -> int:
    return next(
        s.id for s in ai.sources if s.kind == "competition" and s.scope == scope and not s.notice_id
    )


def kind_id(ai: AnswerInput, kind: str) -> int:
    return next(s.id for s in ai.sources if s.kind == kind)


def sentence(text: str, citations: list[int], section: str = "요약") -> dict[str, Any]:
    return {"section": section, "text": text, "citations": citations}


def draft(*sentences: dict[str, Any]) -> AnswerDraft:
    return AnswerDraft.model_validate({"sentences": list(sentences), "missing_info": []})


def tail(ai: AnswerInput) -> list[dict[str, Any]]:
    """경쟁률 뒤에 오는 확인 항목·정정 문장 (정정 표시 포함, 검증 통과)."""
    return [
        sentence(
            "공고 2026000323의 7쪽 Ⅲ-2 항목을 정정공고 v2 문구 기준으로 확인하세요.",
            [kind_id(ai, "notice")],
            "확인 항목",
        ),
        sentence(
            "2026.07.20 정정으로 원공고 7쪽이 바뀌었습니다.", [kind_id(ai, "correction")], "정정"
        ),
    ]


# --- 경쟁률 비교 요약 근거 -------------------------------------------------------


def test_lead_states_both_ratios_then_expanded_value_then_which_is_higher() -> None:
    ai = answer_input()
    assert ai.competition_lead_lines == (
        "세종 기준 경쟁률은 신혼부부 특별공급 1.88대 1(공고 3건, 2025.01 ~ 2026.07), "
        "신생아 특별공급 4.00대 1(공고 1건, 2026.07, 표본 적음)입니다.",
        "신생아 특별공급은 유사 지역(제주·울산·대전)까지 넣으면 "
        "1.16대 1(공고 10건, 2026.07 ~ 2026.11)입니다.",
        # 표본이 적은 값(세종만 1건)으로 순위를 말하면 그 공고 수를 같은 문장에 밝힌다
        "세종 기준으로는 신생아 특별공급 경쟁률이 신혼부부 특별공급보다 높지만, "
        "신생아 특별공급 공고 1건 기준이라 표본이 적어 참고용입니다.",
    )
    lead = next(s for s in ai.sources if s.id == ai.competition_lead)
    assert lead.kind == "competition" and lead.title == LEAD_TITLE
    assert lead.text == f"{LEAD_TITLE} | " + " ".join(ai.competition_lead_lines)
    # 카드 근거 번호를 바꾸지 않게 맨 끝 번호
    assert lead.id == max(s.id for s in ai.sources)
    # 특별공급 합계(요청 유형)는 비교 대상이 아니다 (사용자는 두 유형을 물었다)
    assert "합계" not in lead.text
    # 경쟁률은 과거 접수 실적: 판정·당첨 가능성 표현이 없다
    assert not any(is_judgment(line) for line in ai.competition_lead_lines)
    assert [r.label for r in ai.lead_requirements] == [NEWLYWED, NEWBORN]
    # 요약 근거는 숫자 근거가 아니다: 첫머리 요구 근거는 범위 합계 근거뿐이다
    assert all(ai.competition_lead not in r.ids for r in ai.lead_requirements)
    newborn = ai.lead_requirements[1]
    assert newborn.ids == {total_id(ai, NEWBORN), total_id(ai, NEWBORN_ALONE)}
    assert {str(v) for v in newborn.values} == {"4.00", "1.16"}
    # 대체 답변 문장마다 요약 근거와 그 문장 수치의 범위 합계 근거를 함께 단다
    assert ai.competition_lead_citations == (
        (ai.competition_lead, total_id(ai, NEWLYWED), total_id(ai, NEWBORN_ALONE)),
        (ai.competition_lead, total_id(ai, NEWBORN)),
        (ai.competition_lead, total_id(ai, NEWBORN_ALONE), total_id(ai, NEWLYWED)),
    )


def test_no_lead_when_competition_card_is_not_ok() -> None:
    card = comparison_card().model_copy(update={"status": CardStatus.TEMPORARY_FAILURE})
    ai = build_answer_input([CHECKLIST, card], AS_OF)
    assert ai.competition_lead is None and not ai.competition_lead_lines
    assert not any(s.title == LEAD_TITLE for s in ai.sources)


def test_single_scope_has_lead_but_no_strict_check() -> None:
    card = comparison_card().model_copy(update={"groups": [SEJONG_NEWLYWED]})
    ai = build_answer_input([card], AS_OF)
    assert ai.competition_lead_lines == (
        "세종 기준 경쟁률은 신혼부부 특별공급 1.88대 1(공고 3건, 2025.01 ~ 2026.07)입니다.",
    )
    assert ai.lead_requirements == ()


def test_default_scopes_without_requested_types_are_led_but_not_checked() -> None:
    general = group(
        "일반공급 1순위",
        ["세종"],
        [notice("G1", 40, 200)],
        date(2025, 1, 10),
        date(2025, 1, 10),
        family="일반공급",
    )
    whole = SEJONG_TOTAL.model_copy(update={"label": "특별공급 합계"})
    card = comparison_card().model_copy(
        update={"groups": [general, whole, SEJONG_NEWLYWED, NEWBORN_EXPANDED, NEWBORN_SEJONG]}
    )
    ai = build_answer_input([card], AS_OF)
    # 계열마다 대표(일반공급 1순위, 특별공급 합계)만 첫머리에. 계열이 달라 '높다' 비교는 없다
    assert ai.competition_lead_lines == (
        "세종 기준 경쟁률은 일반공급 1순위 5.00대 1(공고 1건, 2025.01), "
        "특별공급 합계 2.26대 1(공고 3건, 2025.01 ~ 2026.07)입니다.",
    )
    assert ai.lead_requirements == ()


def test_expanded_scope_without_requested_region_figure() -> None:
    card = comparison_card().model_copy(
        update={"groups": [SEJONG_TOTAL, SEJONG_NEWLYWED, NEWBORN_EXPANDED]}
    )
    ai = build_answer_input([card], AS_OF)
    assert ai.competition_lead_lines == (
        "세종 기준 경쟁률은 신혼부부 특별공급 1.88대 1(공고 3건, 2025.01 ~ 2026.07)입니다.",
        "신생아 특별공급은 세종만으로는 비교 가능한 공고가 없어 유사 지역(제주·울산·대전)까지 "
        "넣은 값이 1.16대 1(공고 10건, 2026.07 ~ 2026.11)입니다.",
    )


# --- 대체 답변 ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "reason", ["timeout", "daily_budget", "guard_unavailable", "validation_failed", "overloaded"]
)
def test_fallback_answer_leads_with_the_comparison(reason: str) -> None:
    ai = answer_input()
    fb = fallback_answer(ai, reason)
    texts = [s.text for s in fb.sentences]
    assert texts[:3] == list(ai.competition_lead_lines)
    assert [tuple(s.citations) for s in fb.sentences[:3]] == list(ai.competition_lead_citations)
    assert fb.text.startswith("■ 요약\n세종 기준 경쟁률은 신혼부부 특별공급 1.88대 1")
    # 대체 사유 안내는 비교 뒤에 한 번, 요약 근거 문장은 경쟁률 section에 되풀이하지 않는다
    assert not any(t.startswith(LEAD_TITLE) for t in texts)
    if reason in FALLBACK_MESSAGES:
        assert FALLBACK_MESSAGES[reason] in texts[3]
    # 대체 답변은 그대로 검증을 통과한다
    redrafted = AnswerDraft.model_validate(
        {"sentences": [s.model_dump() for s in fb.sentences], "missing_info": fb.missing_info}
    )
    assert validate_draft(redrafted, ai) == []


# --- 검증: 첫머리에 비교 수치가 없으면 missing_competition_lead ------------------------


def test_direct_comparison_lead_passes() -> None:
    ai = answer_input()
    lead = ai.competition_lead
    assert lead is not None
    d = draft(
        sentence(
            "세종 기준 신혼부부 특별공급은 1.88대 1(2025.01 ~ 2026.07, 공고 3건), "
            "신생아 특별공급은 4.00대 1(2026.07, 공고 1건, 표본 적음)입니다.",
            [lead, total_id(ai, NEWLYWED), total_id(ai, NEWBORN_ALONE)],
        ),
        sentence(
            "유사 지역까지 넣으면 신생아 특별공급은 2026.07 ~ 2026.11 공고 10건 기준 "
            "1.16대 1입니다.",
            [lead, total_id(ai, NEWBORN)],
        ),
        sentence(
            "세종 기준으로는 신생아 특별공급 경쟁률이 신혼부부 특별공급보다 높습니다.", [lead]
        ),
        *tail(ai),
    )
    assert validate_draft(d, ai) == []


def test_region_only_scope_may_be_called_by_its_type_name() -> None:
    # '신생아 특별공급 · 세종만' 근거를 인용하고 '신생아 특별공급'이라고 써도
    # 계열·범위 오표기(family_mislabel)가 아니다
    ai = answer_input()
    d = draft(
        sentence(
            "세종만 보면 신생아 특별공급은 2026.07 공고 1건 기준 4.00대 1입니다.",
            [total_id(ai, NEWBORN_ALONE)],
        ),
        sentence(
            "신혼부부 특별공급은 2025.01 ~ 2026.07 공고 3건 기준 1.88대 1입니다.",
            [total_id(ai, NEWLYWED)],
        ),
        sentence(
            "신생아 특별공급은 유사 지역까지 넣으면 2026.07 ~ 2026.11 공고 10건 기준 "
            "1.16대 1입니다.",
            [total_id(ai, NEWBORN)],
        ),
        *tail(ai),
    )
    assert validate_draft(d, ai) == []


def test_checklist_first_answer_is_caught() -> None:
    ai = answer_input()
    d = draft(
        *tail(ai),
        sentence(
            "세종 신혼부부 특별공급은 2025.01 ~ 2026.07 공고 3건 기준 1.88대 1입니다.",
            [total_id(ai, NEWLYWED)],
            "경쟁률",
        ),
        sentence(
            "세종 신생아 특별공급은 2026.07 공고 1건 기준 4.00대 1입니다.",
            [total_id(ai, NEWBORN_ALONE)],
            "경쟁률",
        ),
    )
    assert validate_draft(d, ai) == ["missing_competition_lead"]


def test_lead_with_only_one_of_the_compared_types_is_caught() -> None:
    ai = answer_input()
    d = draft(
        sentence(
            "세종 신혼부부 특별공급은 2025.01 ~ 2026.07 공고 3건 기준 1.88대 1입니다.",
            [total_id(ai, NEWLYWED)],
        ),
        *tail(ai),
        sentence("신생아 특별공급 자료도 카드에 있습니다.", [total_id(ai, NEWBORN)], "경쟁률"),
    )
    assert validate_draft(d, ai) == ["missing_competition_lead"]


def test_lead_must_cite_the_figure_it_states() -> None:
    # 숫자는 맞아도 근거 없이(공고 근거만 인용) 말하면 첫머리로 보지 않는다
    ai = answer_input()
    d = draft(
        sentence("세종 경쟁률을 정리했습니다.", [kind_id(ai, "notice")]),
        *tail(ai),
    )
    assert "missing_competition_lead" in validate_draft(d, ai)


async def test_llm_answer_without_comparison_lead_falls_back_to_card_comparison() -> None:
    ai = answer_input()
    bad = draft(
        *tail(ai),
        sentence(
            "세종 신혼부부 특별공급은 2025.01 ~ 2026.07 공고 3건 기준 1.88대 1입니다.",
            [total_id(ai, NEWLYWED)],
            "경쟁률",
        ),
    ).model_dump_json()

    class Composer:
        async def stream(self, _input: AnswerInput):  # noqa: ANN202
            yield DraftDelta(bad)
            yield DraftDone("completed", text=bad, model="fake")

    answer = await compose_answer(Composer(), ai, timeout_s=1.0)
    assert answer.source == "fallback" and answer.problems == ["missing_competition_lead"]
    assert answer.sentences[0].text == ai.competition_lead_lines[0]


def test_instructions_ask_for_the_comparison_first() -> None:
    assert "경쟁률 먼저" in ANSWER_INSTRUCTIONS and LEAD_TITLE in ANSWER_INSTRUCTIONS
    assert "표본 적음" in ANSWER_INSTRUCTIONS


# --- 검증: 요약 근거로 범위·기간 검사를 피해 갈 수 없다 -------------------------------

SWAPPED = "세종 신혼부부 특별공급 경쟁률은 4.00대 1, 신생아 특별공급 경쟁률은 1.88대 1입니다."


def test_summary_source_is_not_a_number_source() -> None:
    # 요약 근거 글에는 모든 범위 수치가 있지만, 요약만 인용한 수치 문장은 숫자 근거가 없다
    ai = answer_input()
    lead = ai.competition_lead
    assert lead is not None
    d = draft(sentence(SWAPPED, [lead]), *tail(ai))
    assert "ungrounded_number" in validate_draft(d, ai)
    right = (
        "세종 신혼부부 특별공급은 2025.01 ~ 2026.07 공고 3건 기준 1.88대 1이고 "
        "신생아 특별공급은 2026.07 공고 1건 기준 4.00대 1입니다."
    )
    assert "ungrounded_number" in validate_draft(draft(sentence(right, [lead]), *tail(ai)), ai)


def test_swapped_ratios_are_caught_even_when_both_scopes_are_cited() -> None:
    ai = answer_input()
    lead = ai.competition_lead
    assert lead is not None
    cited = [lead, total_id(ai, NEWLYWED), total_id(ai, NEWBORN_ALONE)]
    problems = validate_draft(draft(sentence(SWAPPED, cited), *tail(ai)), ai)
    assert "ratio_mislabel" in problems
    assert "missing_competition_lead" in problems
    # 요약 근거 없이 두 범위만 인용해도 같다
    problems = validate_draft(draft(sentence(SWAPPED, cited[1:]), *tail(ai)), ai)
    assert "ratio_mislabel" in problems


def test_ratio_after_its_name_or_before_the_next_name_is_paired_correctly() -> None:
    ai = answer_input()
    lead = ai.competition_lead
    assert lead is not None
    cited = [lead, total_id(ai, NEWLYWED), total_id(ai, NEWBORN_ALONE)]
    d = draft(
        sentence(
            "세종만 보면 신생아 특별공급은 2026.07 공고 1건 기준 4.00대 1로, 2025.01 ~ 2026.07 "
            "공고 3건 기준 1.88대 1인 신혼부부 특별공급보다 높습니다.",
            cited,
        ),
        sentence(
            "신생아 특별공급은 유사 지역까지 넣으면 2026.07 ~ 2026.11 공고 10건 기준 "
            "1.16대 1입니다.",
            [lead, total_id(ai, NEWBORN)],
        ),
        *tail(ai),
    )
    assert validate_draft(d, ai) == []


def test_mislabel_with_short_type_name_is_caught() -> None:
    # '신혼부부'처럼 줄인 유형 이름도 범위 이름으로 본다
    ai = answer_input()
    d = draft(
        sentence(
            "세종 신혼부부는 2026.07 공고 1건 기준 4.00대 1입니다.",
            [total_id(ai, NEWBORN_ALONE), total_id(ai, NEWLYWED)],
        ),
        *tail(ai),
    )
    assert "ratio_mislabel" in validate_draft(d, ai)


def test_period_is_still_required_when_summary_is_cited() -> None:
    ai = answer_input()
    lead = ai.competition_lead
    assert lead is not None
    d = draft(
        sentence(
            "세종 신혼부부 특별공급은 1.88대 1이고 신생아 특별공급은 4.00대 1입니다.",
            [lead, total_id(ai, NEWLYWED), total_id(ai, NEWBORN_ALONE)],
        ),
        sentence(
            "신생아 특별공급은 유사 지역까지 넣으면 2026.07 ~ 2026.11 공고 10건 기준 "
            "1.16대 1입니다.",
            [lead, total_id(ai, NEWBORN)],
        ),
        *tail(ai),
    )
    assert validate_draft(d, ai) == ["missing_period"]


def test_lead_must_state_both_requested_region_and_expanded_values() -> None:
    # 세종만 값(4.00)을 빼고 유사 지역까지 넓힌 값(1.16)만 말하면 첫머리 요구를 채우지 못한다
    ai = answer_input()
    lead = ai.competition_lead
    assert lead is not None
    d = draft(
        sentence(
            "세종 신혼부부 특별공급은 2025.01 ~ 2026.07 공고 3건 기준 1.88대 1입니다.",
            [lead, total_id(ai, NEWLYWED)],
        ),
        sentence(
            "신생아 특별공급은 유사 지역까지 넣으면 2026.07 ~ 2026.11 공고 10건 기준 "
            "1.16대 1입니다.",
            [lead, total_id(ai, NEWBORN)],
        ),
        *tail(ai),
    )
    assert validate_draft(d, ai) == ["missing_competition_lead"]


def test_lead_does_not_rank_ratios_that_print_the_same() -> None:
    """1.876과 1.879는 둘 다 '1.88대 1'로 적힌다. 같아 보이는 두 값에 '더 높다'를 쓰지 않는다."""
    a = group(NEWLYWED, ["세종"], [notice("A1", 1000, 1876)], date(2026, 1, 5), date(2026, 1, 5))
    b = group(NEWBORN, ["세종"], [notice("B1", 1000, 1879)], date(2026, 1, 5), date(2026, 1, 5))
    total = group(
        "특별공급 합계(요청 유형)",
        ["세종"],
        [notice("A1", 1000, 1876), notice("B1", 1000, 1879)],
        date(2026, 1, 5),
        date(2026, 1, 5),
        family_total=True,
    )
    card = CompetitionCard(
        status=CardStatus.OK,
        basis=f"기준: {total.label}",
        regions=["세종"],
        compared_notices=total.compared_notices,
        total_supply=total.total_supply,
        total_applicants=total.total_applicants,
        aggregate_ratio=total.aggregate_ratio,
        sample_size=total.sample_size,
        as_of=date(2026, 12, 5),
        groups=[total, a, b],
        period_start=total.period_start,
        period_end=total.period_end,
        period_label=total.period_label,
    )
    lines = build_answer_input([card], AS_OF).competition_lead_lines
    assert lines and "1.88대 1" in lines[0]
    assert not any("높" in line for line in lines)
