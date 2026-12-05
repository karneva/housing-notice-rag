"""답변 검증기(validate_draft) 적대적 사례.

구현의 정규식에서 베끼지 않은 문장으로 검증한다: LLM이 쓸 법한 자격 판정 표현, 근거에 흩어진
숫자로 만든 가짜 경쟁률, 공급 계열을 바꿔 단 수치, 정정 표시 누락·부정.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    AnswerDraft,
    AnswerInput,
    build_answer_input,
    fallback_answer,
    is_grounded,
    is_judgment,
    source_numbers,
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

EVIDENCE = EvidenceItem(
    topic="공고 근거",
    notice_id="2025000123",
    document_id="2025000123-correction-1",
    notice_version=2,
    page=7,
    page_label="7쪽",
    item_no="Ⅲ-2",
    quote="신혼부부 특별공급 신청자격: 혼인기간 7년 이내 무주택세대구성원",
    valid_from_version=2,
    document_kind=DocumentKind.CORRECTION,
    applied_version_label="정정공고 v2 문구, 현재 게시 버전 v2 기준",
)
HISTORY = CorrectionHistoryItem(
    notice_id="2025000123",
    document_id="2025000123-correction-1",
    correction_date=date(2025, 6, 10),
    original_pages=[7],
    titles=["신혼부부 특별공급 신청자격"],
    label="2025.06.10 정정: 원공고 7쪽 (신혼부부 특별공급 신청자격)",
)
CHECKLIST = NoticeChecklistCard(
    status=CardStatus.OK, evidence=[EVIDENCE], correction_history=[HISTORY]
)
GENERAL = CompetitionGroupItem(
    label="일반공급 1순위",
    family="일반공급",
    regions=["세종"],
    compared_notices=[
        ComparedNotice(notice_id="2025000123", supply_count=40, applicant_count=200, ratio=5.0),
        ComparedNotice(notice_id="2024000456", supply_count=60, applicant_count=180, ratio=3.0),
    ],
    total_supply=100,
    total_applicants=380,
    aggregate_ratio=3.8,
    sample_size=2,
)
NEWLYWED = CompetitionGroupItem(
    label="신혼부부 특별공급",
    family="특별공급",
    regions=["세종"],
    compared_notices=[
        ComparedNotice(notice_id="2025000123", supply_count=50, applicant_count=150, ratio=3.0)
    ],
    total_supply=50,
    total_applicants=150,
    aggregate_ratio=3.0,
    sample_size=1,
)
FIRST_HOME = CompetitionGroupItem(
    label="생애최초 특별공급",
    family="특별공급",
    regions=["세종"],
    compared_notices=[
        ComparedNotice(notice_id="2025000123", supply_count=30, applicant_count=210, ratio=7.0)
    ],
    total_supply=30,
    total_applicants=210,
    aggregate_ratio=7.0,
    sample_size=1,
)
COMPETITION = CompetitionCard(
    status=CardStatus.OK,
    basis="기준: 일반공급 1순위",
    regions=["세종"],
    compared_notices=GENERAL.compared_notices,
    total_supply=100,
    total_applicants=380,
    aggregate_ratio=3.8,
    sample_size=2,
    as_of=date(2026, 11, 30),
    groups=[GENERAL, NEWLYWED, FIRST_HOME],
)


def answer_input() -> AnswerInput:
    return build_answer_input([CHECKLIST, COMPETITION], AS_OF)


def source_id(ai: AnswerInput, *, kind: str, scope: str | None = None, total: bool = True) -> int:
    """종류·범위로 근거 번호를 찾는다 (total=True면 범위 합계 근거, False면 첫 공고별 근거)."""
    for s in ai.sources:
        if s.kind != kind or (scope is not None and s.scope != scope):
            continue
        if kind != "competition" or (s.notice_id is None) == total:
            return s.id
    raise AssertionError((kind, scope))


def base_sentences(ai: AnswerInput) -> list[dict[str, Any]]:
    """검증을 통과하는 기본 문장들 (정정 표시 포함)."""
    notice = source_id(ai, kind="notice")
    correction = source_id(ai, kind="correction")
    return [
        sentence(
            "공고 2025000123의 신혼부부 특별공급 신청자격을 정정공고 v2 문구 기준으로 확인하세요.",
            [notice],
            "요약",
        ),
        sentence("2025.06.10 정정으로 원공고 7쪽이 바뀌었습니다.", [correction], "정정"),
    ]


def sentence(text: str, citations: list[int], section: str = "경쟁률") -> dict[str, Any]:
    return {"section": section, "text": text, "citations": citations}


def validate(ai: AnswerInput, extra: list[dict[str, Any]], *, base: bool = True) -> list[str]:
    sentences = [*(base_sentences(ai) if base else []), *extra]
    draft = AnswerDraft.model_validate({"sentences": sentences, "missing_info": []})
    return validate_draft(draft, ai)


def test_base_draft_and_fallback_pass() -> None:
    ai = answer_input()
    assert validate(ai, []) == []
    fb = fallback_answer(ai, "validation_failed")
    draft = AnswerDraft.model_validate(
        {"sentences": [s.model_dump() for s in fb.sentences], "missing_info": fb.missing_info}
    )
    assert validate_draft(draft, ai) == []


# --- 자격·당첨 판정 ------------------------------------------------------------

JUDGMENTS = [
    "신혼부부 특별공급을 신청할 수 있습니다.",
    "이 공고에 청약하실 수 있습니다.",
    "말씀하신 조건이면 청약하실 수 없습니다.",
    "신청 대상에 해당하십니다.",
    "무주택 요건을 갖추고 계십니다.",
    "무주택 요건을 이미 갖추셨습니다.",
    "소득 기준을 충족하시는 것으로 보입니다.",
    "소득 기준을 충족합니다.",
    "맞벌이 소득 기준에 미달됩니다.",
    "특별공급 대상자입니다.",
    "혼인기간이 7년 이내이므로 특별공급 대상입니다.",
    "신혼부부 특별공급 공급 대상이 아닙니다.",
    "현재 조건으로는 신청이 불가합니다.",
    "청약 가능한 것으로 보입니다.",
    "생애최초 특별공급 유형에 해당합니다.",
    "당첨 가능성은 판단하지 않지만 경쟁률이 낮아 당첨 가능성이 높습니다.",
    "경쟁률이 낮아 당첨될 가능성이 큽니다.",
    "이 정도 경쟁률이면 당첨이 유력합니다.",
    "가점이 높아 유리한 편입니다.",
    "신청 자격이 되십니다.",
]

GUIDANCE = [
    "신청 자격 요건을 공고 원문에서 확인하세요.",
    "7쪽 Ⅲ-2 항목에서 혼인기간과 무주택 요건을 확인하세요.",
    "소득 기준을 충족하는지 12쪽에서 확인하세요.",
    "무주택 요건을 갖추고 있어야 합니다.",
    "신청 대상인지 7쪽 Ⅲ-2 항목에서 확인하세요.",
    "세종 공고 2건이 비교 대상입니다.",
    "신청할 수 있는 기간은 공고 원문에서 확인하세요.",
    "신혼부부 특별공급 신청자격 항목을 정정공고 v2 문구 기준으로 확인하시면 됩니다.",
    "경쟁률은 과거 접수 실적이며 당첨 가능성은 판단하지 않습니다.",
    "경쟁률은 당첨 가능성을 뜻하지 않습니다.",
    "경쟁률은 과거 접수 결과일 뿐 당첨 확률이 아닙니다.",
    "자격 해당 여부는 사업주체 안내를 따르세요.",
]


@pytest.mark.parametrize("text", JUDGMENTS)
def test_judgment_wording_is_rejected(text: str) -> None:
    assert is_judgment(text)
    ai = answer_input()
    notice = source_id(ai, kind="notice")
    assert "eligibility_judgment" in validate(ai, [sentence(text, [notice], "확인 항목")])


@pytest.mark.parametrize("text", GUIDANCE)
def test_guidance_wording_passes(text: str) -> None:
    assert not is_judgment(text)


def test_judgment_in_missing_info_is_rejected() -> None:
    ai = answer_input()
    draft = AnswerDraft.model_validate(
        {"sentences": base_sentences(ai), "missing_info": ["소득만 확인되면 신청할 수 있습니다."]}
    )
    assert "eligibility_judgment" in validate_draft(draft, ai)


# --- 숫자 근거 -----------------------------------------------------------------


def test_decimals_must_match_exactly_but_dates_may_be_split() -> None:
    allowed = source_numbers(
        "경쟁률 비교(세종) | 비교 공고 2건 | 총공급 100세대 | 총접수 380건"
        " | 종합 경쟁률 3.80대 1 | 비교 기준일 2026-11-30"
    )
    for fabricated in ("1.3", "3.1", "1.2", "11.3", "3.0", "80.3", "2.38"):
        assert not is_grounded(fabricated, allowed), fabricated
    assert not is_grounded("3", allowed)  # 3.80의 조각을 정수로 쓰지 않는다
    for ok in ("3.8", "3.80", "380", "100", "2", "2026.11.30", "2026.11"):
        assert is_grounded(ok, allowed), ok
    assert not is_grounded("2026.13", allowed)  # 월 범위 밖이면 날짜가 아니다


@pytest.mark.parametrize(
    "text",
    [
        "세종 일반공급 1순위 종합 경쟁률은 1.3대 1입니다.",
        "세종 일반공급 1순위 종합 경쟁률은 11.3대 1입니다.",
        "세종 일반공급 1순위 종합 경쟁률은 3.1대 1입니다.",
        "세종 일반공급 1순위 종합 경쟁률은 약 4대 1입니다.",
        "세종 일반공급 1순위 총공급은 1,380세대입니다.",
    ],
)
def test_fabricated_ratio_from_source_digits_is_rejected(text: str) -> None:
    ai = answer_input()
    general = source_id(ai, kind="competition", scope="일반공급 1순위")
    newlywed = source_id(ai, kind="competition", scope="신혼부부 특별공급")
    assert "ungrounded_number" in validate(ai, [sentence(text, [general])])
    assert "ungrounded_number" in validate(ai, [sentence(text, [general, newlywed])])


def test_dotted_correction_date_is_grounded() -> None:
    ai = answer_input()
    correction = source_id(ai, kind="correction")
    for text in (
        "2025.06.10 정정으로 원공고 7쪽의 신청자격이 바뀌었습니다.",
        "2025년 6월 10일 정정으로 원공고 7쪽이 바뀌었습니다.",
    ):
        assert validate(ai, [sentence(text, [correction], "정정")]) == [], text
    wrong_day = "2025.06.11 정정으로 원공고 7쪽이 바뀌었습니다."
    assert "ungrounded_number" in validate(ai, [sentence(wrong_day, [correction], "정정")])


# --- 공급 계열 ------------------------------------------------------------------


def test_general_figure_labelled_as_special_is_rejected() -> None:
    ai = answer_input()
    general = source_id(ai, kind="competition", scope="일반공급 1순위")
    problems = validate(
        ai, [sentence("세종 신혼부부 특별공급 경쟁률은 3.80대 1입니다.", [general])]
    )
    assert "family_mislabel" in problems


def test_special_scope_swapped_is_rejected() -> None:
    ai = answer_input()
    first_home = source_id(ai, kind="competition", scope="생애최초 특별공급")
    problems = validate(
        ai, [sentence("세종 신혼부부 특별공급 경쟁률은 7.00대 1입니다.", [first_home])]
    )
    assert "family_mislabel" in problems


def test_combined_families_wording_is_rejected() -> None:
    ai = answer_input()
    general = source_id(ai, kind="competition", scope="일반공급 1순위")
    newlywed = source_id(ai, kind="competition", scope="신혼부부 특별공급")
    problems = validate(
        ai,
        [sentence("일반공급과 특별공급을 합친 총공급은 150세대입니다.", [general, newlywed])],
    )
    assert "family_combined" in problems


def test_correctly_labelled_families_pass() -> None:
    ai = answer_input()
    general = source_id(ai, kind="competition", scope="일반공급 1순위")
    newlywed = source_id(ai, kind="competition", scope="신혼부부 특별공급")
    ok = [
        sentence("세종 일반공급 1순위 종합 경쟁률은 3.80대 1입니다.", [general]),
        sentence("세종 신혼부부 특별공급 종합 경쟁률은 3.00대 1입니다.", [newlywed]),
        sentence(
            "일반공급 1순위는 3.80대 1, 신혼부부 특별공급은 3.00대 1로 따로 계산했습니다.",
            [general, newlywed],
        ),
    ]
    assert validate(ai, ok) == []


# --- 정정 표시 ------------------------------------------------------------------


def test_correction_notice_fact_without_label_is_rejected() -> None:
    ai = answer_input()
    notice = source_id(ai, kind="notice")
    correction = source_id(ai, kind="correction")
    draft = [
        sentence("공고 2025000123의 신청자격은 혼인기간 7년 이내입니다.", [notice], "확인 항목"),
        sentence("정정 이력이 있습니다.", [correction], "정정"),
    ]
    assert "missing_correction_label" in validate(ai, draft, base=False)


def test_denying_a_correction_is_rejected() -> None:
    ai = answer_input()
    notice = source_id(ai, kind="notice")
    draft = [
        sentence(
            "공고 2025000123의 신청자격은 7쪽 Ⅲ-2 항목이며 정정 사항은 없습니다.",
            [notice],
            "확인 항목",
        )
    ]
    problems = validate(ai, draft, base=False)
    assert "correction_denied" in problems
    assert "missing_correction_label" in problems
