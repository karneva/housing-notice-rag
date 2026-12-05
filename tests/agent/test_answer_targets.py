"""자격 질문·정정 전후·근거에 없는 주제의 답변 (가짜 도구·결정적 입력만).

- 자격 질문(asked_form 'eligibility'): 첫 문장은 공고의 신청 자격 근거(확인 항목)를 인용한다.
  사용자의 사정은 '어느 항목에서 확인할지'로만 옮기고 판정하지 않는다.
- 정정 내용을 물으면 정정 안내 박스의 변경전·변경후를 싣는다. 변경전 근거를 인용한 문장은
  '변경전·정정 전'을 밝히고, 정정으로 바뀐 값을 인용하면 '정정으로 바뀐 값'을 밝힌다.
- 물은 주제가 근거에 없으면 첫 문장이 '찾지 못했습니다'로 먼저 밝힌다. 질문한 공고의 공고별
  경쟁률 줄은 LLM 입력에서 빼지 않는다.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    EVIDENCE_RESULT_TITLE,
    GAP_CHECK_TITLE,
    NO_EVIDENCE_LEAD,
    NOTICE_COMPETITION_GAP,
    AnswerDraft,
    AnswerFocus,
    AnswerInput,
    build_answer_input,
    fallback_answer,
    is_judgment,
    repair_correction_labels,
    trim_prompt_sources,
    validate_draft,
    with_asked,
)
from housing_rag.agent.cards import (
    ComparedNotice,
    CompetitionCard,
    CompetitionGroupItem,
    EvidenceItem,
    NoticeChecklistCard,
)
from housing_rag.agent.conditions import (
    SITUATION_TOPICS,
    TOPIC_SEARCH_TERMS,
    RuleBasedExtractor,
    asked_gap_topics,
    asks_eligibility,
    is_income_situation,
    qualification_query_terms,
    situation_topic,
    uncovered_topics,
)
from housing_rag.agent.fakes import FakeCommuteTool, FakeCompetitionTool, FakeDataVersionTool
from housing_rag.agent.graph import (
    BOX_SECTION_LABELS,
    CORRECTION_BOX_K,
    QUALIFICATION_TOPIC,
    AgentSettings,
    AskGraph,
    _entry_matches,
    answer_focus,
    checklist_to_confirm,
    correction_change_label,
    is_valid_box_citation,
)
from housing_rag.domain import (
    CardStatus,
    Citation,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    EvidenceQuery,
    NoticeCandidate,
    NoticeReference,
    NoticeReferenceStatus,
    QueryConditions,
)
from housing_rag.ingest.correction_notice import (
    SECTION_AFTER,
    SECTION_BEFORE,
    SECTION_MIXED,
    CorrectionAwareCitation,
    CorrectionEntry,
    CorrectionNote,
    DocumentCorrectionNote,
)

AS_OF = date(2026, 12, 4)
NOTICE = "2026000323"
DOC = "applyhome-2026000323-1929369-3"
REISSUE_LABEL = "정정 반영본 문구(2026.08.06 정정), 원공고 미보관, 현재 게시 버전 v1 기준"
CHANGE = "2026.08.06 정정으로 바뀐 항목(친환경주택의 성능 수준)"


def _item(**kw: Any) -> EvidenceItem:
    base: dict[str, Any] = dict(
        topic="공고 근거",
        notice_id=NOTICE,
        document_id=DOC,
        notice_version=1,
        page=71,
        page_label="71쪽",
        item_no="12-■3",
        quote="고효율 가정용보일러 (다목) | 적용여부: 미적용",
        valid_from_version=1,
        document_kind=DocumentKind.CORRECTION,
        applied_version_label=REISSUE_LABEL,
    )
    base.update(kw)
    return EvidenceItem(**base)


def _plain(quote: str) -> EvidenceItem:
    """정정과 상관없는 원공고 문구."""
    return _item(
        quote=quote,
        document_kind=DocumentKind.ORIGINAL,
        applied_version_label="원공고 v1 문구, 현재 게시 버전 v1 기준",
    )


BEFORE = _item(
    topic="정정 전후 대조",
    page=1,
    page_label="1쪽",
    item_no="■1",
    quote="고효율 가정용보일러 (다목) | 적용여부: 적용",
    section=SECTION_BEFORE,
    section_label=BOX_SECTION_LABELS[SECTION_BEFORE],
)
AFTER = _item(
    topic="정정 전후 대조",
    page=1,
    page_label="1쪽",
    item_no="■2",
    section=SECTION_AFTER,
    section_label=BOX_SECTION_LABELS[SECTION_AFTER],
    correction_change=CHANGE,
)
QUALIFICATION = _item(
    topic=QUALIFICATION_TOPIC,
    notice_id="2026000570",
    document_id="applyhome-2026000570-1",
    page=12,
    page_label="12쪽",
    item_no="3-■2",
    quote="신혼부부 특별공급 신청자격: 혼인기간 7년 이내, 무주택세대구성원, 소득·자산 기준 충족",
    document_kind=DocumentKind.ORIGINAL,
    applied_version_label="원공고 v1 문구, 현재 게시 버전 v1 기준",
)
RESIDENCE = QUALIFICATION.model_copy(
    update=dict(
        page=13,
        page_label="13쪽",
        item_no="4-■10",
        quote="해당지역 거주자(세종특별자치시 1년 이상 계속 거주자) 60% 우선공급",
    )
)


def _draft(*sentences: tuple[str, list[int]], missing: list[str] | None = None) -> AnswerDraft:
    return AnswerDraft.model_validate(
        {
            "sentences": [
                {"section": "요약", "text": text, "citations": cites} for text, cites in sentences
            ],
            "missing_info": missing or [],
        }
    )


def _sid(ai: AnswerInput, item_no: str) -> int:
    return next(s.id for s in ai.sources if s.item_no == item_no)


def _fallback_passes(ai: AnswerInput) -> Any:
    fb = fallback_answer(ai, "no_sources")
    draft = AnswerDraft.model_validate(
        {"sentences": [s.model_dump() for s in fb.sentences], "missing_info": fb.missing_info}
    )
    assert validate_draft(draft, ai) == []
    return fb


# --- 판정 표현: 사정은 확인할 항목으로만 옮긴다 ------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "말씀하신 거주 2년은 거주기간 요건 항목에서 확인하세요",
        "말씀하신 맞벌이 소득은 공고 15쪽 소득기준 표에서 확인하세요",
    ],
)
def test_mapping_a_fact_to_the_item_to_check_is_allowed(text: str) -> None:
    assert not is_judgment(text)


@pytest.mark.parametrize(
    "text",
    [
        "거주 2년이라 우선공급 대상입니다",
        "말씀하신 조건이면 신혼부부 특별공급 신청 자격에 해당합니다",
    ],
)
def test_concluding_from_the_users_facts_is_caught(text: str) -> None:
    assert is_judgment(text)
    ai = build_answer_input(
        [NoticeChecklistCard(status=CardStatus.OK, evidence=[RESIDENCE])], AS_OF
    )
    rid = _sid(ai, "4-■10")
    assert "eligibility_judgment" in validate_draft(_draft((text, [rid])), ai)


# --- 정정 전후 -------------------------------------------------------------------------


def _correction_input() -> AnswerInput:
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[BEFORE, AFTER, _item()])
    return build_answer_input([card], AS_OF)


def test_before_value_must_be_marked_as_before() -> None:
    ai = _correction_input()
    before, after = _sid(ai, "■1"), _sid(ai, "■2")
    # 근거 머리글이 변경전임을 밝힌다
    assert "현재 값 아님" in next(s.text for s in ai.sources if s.id == before)
    unmarked = _draft(
        ("정정으로 바뀐 항목은 고효율 가정용보일러 적용여부입니다.", [after]),
        ("고효율 가정용보일러 적용여부는 '적용'입니다.", [before]),
    )
    assert "before_value_unmarked" in validate_draft(unmarked, ai)

    marked = _draft(
        ("정정으로 바뀐 항목은 고효율 가정용보일러 적용여부입니다.", [after]),
        ("변경전(정정 전) 값은 '적용'이었고, 변경후 값은 '미적용'입니다.", [before, after]),
    )
    assert validate_draft(marked, ai) == []


def test_changed_value_needs_a_correction_label_beyond_the_reissue_phrase() -> None:
    ai = _correction_input()
    after = _sid(ai, "■2")
    header = next(s.text for s in ai.sources if s.id == after)
    assert f"정정으로 바뀐 값: {CHANGE}" in header
    only_reissue = _draft(("정정 반영본 문구 기준 보일러 적용여부는 '미적용'입니다.", [after]))
    assert validate_draft(only_reissue, ai) == ["missing_change_label"]

    repaired = repair_correction_labels(only_reissue, ai)
    assert len(repaired.sentences) == 2
    added = repaired.sentences[1]
    assert added.section == "정정" and added.citations == [after]
    assert CHANGE in added.text and "1쪽 ■2" in added.text
    assert validate_draft(repaired, ai) == []


def test_fallback_labels_before_and_changed_sources() -> None:
    fb = _fallback_passes(_correction_input())
    texts = [s.text for s in fb.sentences]
    assert any("변경전 문구" in t and "현재 값 아님" in t for t in texts)
    assert any(CHANGE in t for t in texts)


# --- 근거에 없는 주제·질문한 공고의 경쟁률 ---------------------------------------------


def test_uncovered_topic_leads_with_not_found_and_cites_the_gap_check() -> None:
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[_plain("입주 후 월 관리비 안내")])
    base = build_answer_input([card], AS_OF)
    focus = AnswerFocus(
        notice_scoped=True,
        notice_ids=(NOTICE,),
        asked_gap_topics=asked_gap_topics("디딤돌 대출 금리랑 관리비 금액 알려 주세요"),
    )
    ai = with_asked(base, focus)
    # 관리비는 근거 글에 있다 (월 관리비). 대출·금리는 없다.
    assert ai.asked_uncovered == ("정책 대출(디딤돌·보금자리 등)", "대출 금리")
    gap = next(s for s in ai.sources if s.title == GAP_CHECK_TITLE)
    assert gap.kind == "data" and "대출 금리" in gap.text
    assert json.loads(ai.prompt_payload())["asked"]["uncovered_topics"] == list(ai.asked_uncovered)

    notice = _sid(ai, "12-■3")
    lead_late = _draft(("공고 근거에는 월 관리비 안내가 있습니다.", [notice]))
    assert "missing_gap_lead" in validate_draft(lead_late, ai)
    lead_first = _draft(
        ("질문하신 대출 금리는 이 공고 근거에서 찾지 못했습니다.", [gap.id]),
        ("공고 근거에는 월 관리비 안내가 있습니다.", [notice]),
    )
    assert validate_draft(lead_first, ai) == []

    fb = _fallback_passes(ai)
    first = fb.sentences[0]
    assert first.citations == [gap.id] and "찾지 못했습니다" in first.text
    assert first.text.startswith("질문하신 정책 대출(디딤돌·보금자리 등), 대출 금리는")


def test_no_gap_check_when_every_asked_topic_is_covered() -> None:
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[_plain("입주 후 월 관리비 안내")])
    base = build_answer_input([card], AS_OF)
    ai = with_asked(base, AnswerFocus(asked_gap_topics=("관리비 금액",)))
    assert ai is base


def _competition_card(notice_ids: tuple[str, ...]) -> CompetitionCard:
    rows = [
        ComparedNotice(notice_id=nid, supply_count=40, applicant_count=200, ratio=5.0)
        for nid in notice_ids
    ]
    group = CompetitionGroupItem(
        label="일반공급 1순위",
        family="일반공급",
        regions=["세종"],
        compared_notices=rows,
        total_supply=40 * len(rows),
        total_applicants=200 * len(rows),
        aggregate_ratio=5.0,
        sample_size=len(rows),
    )
    return CompetitionCard(
        status=CardStatus.OK,
        basis="기준: 일반공급 1순위",
        regions=["세종"],
        compared_notices=rows,
        total_supply=group.total_supply,
        total_applicants=group.total_applicants,
        aggregate_ratio=5.0,
        sample_size=len(rows),
        as_of=date(2026, 11, 30),
        groups=[group],
    )


def test_asked_notice_competition_rows_are_kept_and_reported() -> None:
    card = _competition_card((NOTICE, "2024000456", "2024000789"))
    checklist = NoticeChecklistCard(status=CardStatus.OK, evidence=[_item(quote="공급 안내")])
    base = build_answer_input([checklist, card], AS_OF)
    focus = AnswerFocus(wants_competition=True, notice_scoped=True, notice_ids=(NOTICE,))

    trimmed = trim_prompt_sources(with_asked(base, focus), focus)
    rows = [s for s in trimmed.sources if s.kind == "competition" and s.notice_id]
    kept = {s.notice_id for s in rows if s.id not in trimmed.prompt_excluded}
    assert kept == {NOTICE}  # 질문한 공고의 줄만 남기고 다른 공고 줄은 뺀다
    assert trimmed.asked_notice_competition == "found"
    assert json.loads(trimmed.for_prompt().prompt_payload())["asked"]["notice_competition"] == (
        "found"
    )
    assert not any(s.title == GAP_CHECK_TITLE for s in trimmed.sources)

    # 질문하지 않았으면 예전처럼 공고별 줄을 모두 뺀다
    plain = trim_prompt_sources(base, AnswerFocus(wants_competition=True))
    assert all(s.id in plain.prompt_excluded for s in rows)


def test_missing_asked_notice_competition_leads_with_not_found() -> None:
    card = _competition_card(("2024000456",))
    checklist = NoticeChecklistCard(status=CardStatus.OK, evidence=[_item(quote="공급 안내")])
    base = build_answer_input([checklist, card], AS_OF)
    focus = AnswerFocus(wants_competition=True, notice_scoped=True, notice_ids=(NOTICE,))
    ai = with_asked(base, focus)
    assert ai.asked_notice_competition == "missing"
    gap = next(s for s in ai.sources if s.title == GAP_CHECK_TITLE)
    assert NOTICE_COMPETITION_GAP in gap.text
    fb = _fallback_passes(ai)
    assert fb.sentences[0].citations == [gap.id]
    # 자격 질문이면 경쟁률 줄 유무를 묻지 않는다 (경쟁률은 과거 접수 실적일 뿐)
    eligibility = with_asked(base, replace(focus, asked_form="eligibility"))
    assert eligibility.asked_notice_competition is None


def test_empty_evidence_leads_with_no_evidence_found() -> None:
    card = NoticeChecklistCard(status=CardStatus.EMPTY, message="조건에 맞는 공고 근거가 없습니다.")
    ai = build_answer_input([card], AS_OF)
    result = next(s for s in ai.sources if s.title == EVIDENCE_RESULT_TITLE)
    fb = _fallback_passes(ai)
    assert fb.sentences[0].text == NO_EVIDENCE_LEAD
    assert fb.sentences[0].citations == [result.id]


# --- 자격 질문: 확인 항목이 첫 문장 ------------------------------------------------------


def _eligibility_input(competition: bool = False) -> AnswerInput:
    checklist = NoticeChecklistCard(
        status=CardStatus.OK, evidence=[QUALIFICATION, RESIDENCE, _item(topic="공고 근거")]
    )
    cards: list[Any] = [checklist]
    if competition:
        cards.append(_competition_card(("2026000570",)))
    base = build_answer_input(cards, AS_OF)
    focus = AnswerFocus(
        notice_scoped=True,
        notice_ids=("2026000570",),
        asked_form="eligibility",
        asked_supply_types=("신혼부부 특별공급",),
        wants_competition=competition,
    )
    return with_asked(base, focus)


def test_eligibility_answer_must_lead_with_the_notice_check_items() -> None:
    ai = _eligibility_input(competition=True)
    assert json.loads(ai.prompt_payload())["asked"]["form"] == "eligibility"
    qual, res = _sid(ai, "3-■2"), _sid(ai, "4-■10")
    ratio = next(s.id for s in ai.sources if s.kind == "competition")

    ratio_first = _draft(
        ("세종 일반공급 1순위 과거 접수 실적입니다.", [ratio]),
        ("신혼부부 특별공급은 혼인기간, 무주택세대구성원, 소득·자산 기준을 확인하세요.", [qual]),
    )
    assert "missing_checklist_lead" in validate_draft(ratio_first, ai)

    items_first = _draft(
        ("신혼부부 특별공급은 혼인기간, 무주택세대구성원, 소득·자산 기준을 확인하세요.", [qual]),
        ("말씀하신 거주 기간은 해당지역 거주자 우선공급 항목에서 확인하세요.", [res]),
    )
    assert "missing_checklist_lead" not in validate_draft(items_first, ai)


def test_eligibility_fallback_leads_with_check_items_without_judging() -> None:
    ai = _eligibility_input()
    fb = _fallback_passes(ai)
    first = fb.sentences[0]
    assert first.text.startswith("신혼부부 특별공급의 신청 자격은 판정하지 않고")
    quals = {_sid(ai, "3-■2"), _sid(ai, "4-■10")}
    assert set(first.citations) == quals
    assert not any(is_judgment(s.text) for s in fb.sentences)


def test_family_combined_ignores_income_combining_wording_in_notice_sentences() -> None:
    ai = _eligibility_input()
    qual = _sid(ai, "3-■2")
    text = "일반공급과 특별공급 모두 부부 소득을 합산한 월평균소득 기준을 확인하세요."
    assert "family_combined" not in validate_draft(_draft((text, [qual])), ai)


# --- 질문·사정 도우미 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "household", "expected"),
    [
        ("당첨될까요?", False, True),
        ("L6 신혼특공 넣을 수 있나요?", True, True),  # 가구 사정 + '넣을 수 있나요'
        ("신혼특공 소득 기준이 얼마예요?", True, False),  # 값을 묻는다
        ("부적격 당첨되면 얼마 동안 당첨 못 돼요?", False, False),
    ],
)
def test_asks_eligibility(question: str, household: bool, expected: bool) -> None:
    assert asks_eligibility(question, household=household) is expected


@pytest.mark.parametrize(
    ("situation", "topic", "income"),
    [
        ("거주 2년", "거주 요건·우선공급", False),
        ("무주택 5년", "무주택·주택 소유 기준", False),
        ("자녀 2명", "자녀 요건", False),
        ("부모님 3년 부양", "부양 요건", False),
        ("맞벌이", None, True),
        ("월 700만원", None, True),
    ],
)
def test_situation_maps_only_to_the_item_to_check(
    situation: str, topic: str | None, income: bool
) -> None:
    assert situation_topic(situation) == topic
    assert is_income_situation(situation) is income
    assert all(name in TOPIC_SEARCH_TERMS for _, name in SITUATION_TOPICS)


def test_qualification_query_terms_cover_supply_type_and_situations() -> None:
    terms = qualification_query_terms(("신혼부부 특별공급",), ("거주 2년",))
    assert "신청자격" in terms and "혼인기간" in terms and "거주자" in terms
    with_income = qualification_query_terms(("생애최초 특별공급",), ("월 700만원",))
    assert "소득세" in with_income and "도시근로자" in with_income


def test_gap_topics_and_coverage() -> None:
    topics = asked_gap_topics("디딤돌 대출 금리 얼마나 돼요? 관리비는요?")
    assert topics == ("정책 대출(디딤돌·보금자리 등)", "대출 금리", "관리비 금액")
    assert uncovered_topics(topics, ["주택도시기금 디딤돌대출 금리 안내", "월 관리비"]) == ()
    # 향후 분양 계획은 공고 문구로 답할 수 없다 (늘 찾지 못한 주제)
    assert uncovered_topics(asked_gap_topics("향후 분양 계획 있나요?"), ["분양 일정"]) != ()


def test_checklist_to_confirm_points_situations_to_notice_items() -> None:
    conditions = QueryConditions(
        notice_ids=("2026000570",), household_situations=("거주 2년", "맞벌이")
    )
    items = checklist_to_confirm(conditions, [])
    assert items[0] == "거주 2년: 공고 원문의 '거주 요건·우선공급' 항목에서 기준을 확인하세요."
    assert items[1].startswith("맞벌이: 소득 산정 기간과 제출할 증빙 서류를")
    assert not any(is_judgment(i) for i in items)


def test_answer_focus_marks_eligibility_without_scope() -> None:
    focus = answer_focus(
        "이 조건이면 당첨될까요?", QueryConditions(supply_types=("생애최초 특별공급",))
    )
    assert focus.asked_form == "eligibility" and not focus.notice_scoped
    assert focus.asked_supply_types == ("생애최초 특별공급",)


# --- 정정 안내 박스 인용·정정으로 바뀐 값 표시 ---------------------------------------------

ENTRY = CorrectionEntry(
    71,
    "친환경주택의 성능 수준",
    "구분 | 적용여부\n고효율 가정용보일러 | 적용",
    "구분 | 적용여부\n고효율 가정용보일러 | 미적용",
)
NOTE = CorrectionNote(date(2026, 8, 6), "오표기 정정", (ENTRY,))
BODY = CorrectionAwareCitation(
    NOTICE,
    DOC,
    1,
    71,
    "12-■3",
    "열: 구분 | 적용여부 / 고효율 가정용보일러 | 미적용",
    valid_from_version=1,
    document_kind=DocumentKind.CORRECTION,
    document_note=NOTE,
    notice_history=(DocumentCorrectionNote(NOTICE, DOC, NOTE),),
)


def test_entry_matches_only_changed_rows() -> None:
    assert _entry_matches(ENTRY, "고효율 가정용보일러 | 미적용 | 비고")
    assert not _entry_matches(ENTRY, "고효율 가정용보일러 | 적용")  # 변경전 값
    assert not _entry_matches(ENTRY, "절수형 설비 | 미적용")  # 같은 쪽 다른 표
    assert not _entry_matches(replace(ENTRY, after_text=None), "아무 문구")


def test_correction_change_label_for_after_box_and_changed_body() -> None:
    after = replace(BODY, page=1, item_no="■2", section=SECTION_AFTER)
    assert correction_change_label(after) == CHANGE
    assert correction_change_label(BODY) == CHANGE
    # 다른 쪽이거나 바뀐 행이 없는 본문, 변경전 박스는 표시하지 않는다
    assert correction_change_label(replace(BODY, page=70)) is None
    assert correction_change_label(replace(BODY, quote="고효율 가정용보일러 | 적용")) is None
    assert correction_change_label(replace(BODY, section=SECTION_BEFORE)) is None
    plain = Citation(NOTICE, DOC, 1, 71, "12-■3", BODY.quote, valid_from_version=1)
    assert correction_change_label(plain) is None


@pytest.mark.parametrize("section", [SECTION_BEFORE, SECTION_AFTER, SECTION_MIXED])
def test_box_citations_are_valid_only_with_a_box_section(section: str) -> None:
    box = replace(BODY, page=1, item_no="■1", section=section)
    assert is_valid_box_citation(box)
    assert not is_valid_box_citation(replace(box, section=None))  # 본문은 박스 대조가 아니다
    assert not is_valid_box_citation(replace(box, notice_version=0))
    plain = Citation(NOTICE, DOC, 1, 1, "■1", "문구", valid_from_version=1)
    assert not is_valid_box_citation(plain)


# --- 그래프: 자격 조항·정정 안내 박스를 같은 도구 호출로 찾는다 ------------------------------

L6 = NoticeCandidate(
    "2026000570", "세종스마트시티 엘 수자인(L6블록)", "세종", date(2026, 11, 27), True
)
FAST = AgentSettings(tool_timeout_s=0.5, extractor_timeout_s=0.5, request_budget_s=3.0)


class _Resolver:
    def __init__(self, search_text: str) -> None:
        self.ref = NoticeReference(NoticeReferenceStatus.RESOLVED, (L6,), search_text=search_text)

    def resolve(self, question: str) -> NoticeReference:
        return self.ref


class _BatchEvidence:
    """질의 종류마다 다른 인용을 돌려주는 search_batch 도구."""

    def __init__(self) -> None:
        self.batches: list[list[EvidenceQuery]] = []

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        raise AssertionError("공고 안 검색은 search_batch 한 번이어야 한다")

    def search_batch(self, queries: Any) -> list[list[Citation]]:
        self.batches.append(list(queries))
        out: list[list[Citation]] = []
        for n, q in enumerate(queries):
            if q.correction_box:
                out.append(
                    [
                        replace(
                            BODY,
                            notice_id=L6.notice_id,
                            page=1,
                            item_no="■1",
                            quote="고효율 가정용보일러 | 적용",
                            section=SECTION_BEFORE,
                        ),
                        replace(
                            BODY,
                            notice_id=L6.notice_id,
                            page=1,
                            item_no="■2",
                            section=SECTION_AFTER,
                        ),
                    ]
                )
            else:
                out.append(
                    [
                        Citation(
                            L6.notice_id,
                            f"applyhome-{L6.notice_id}-1",
                            1,
                            10 + n,
                            f"{n}-■1",
                            f"검색 {n} 문구: 신청자격 무주택세대구성원",
                            valid_from_version=1,
                            document_kind=DocumentKind.ORIGINAL,
                        )
                    ]
                )
        return out


class _Composer:
    def __init__(self) -> None:
        self.inputs: list[AnswerInput] = []

    async def stream(self, answer_input: AnswerInput):  # noqa: ANN201
        from housing_rag.agent.answer import DraftDone

        self.inputs.append(answer_input)
        yield DraftDone(status="failed", reason="test")


def _graph(evidence: _BatchEvidence, composer: _Composer, search_text: str) -> AskGraph:
    unused = CompetitionResult(("세종",), None, (), 0, 0, None, {}, (), 0)
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=evidence,
        competition=FakeCompetitionTool(unused),
        commute=FakeCommuteTool(CommuteResult("정부세종청사", ())),
        settings=FAST,
        data_version=FakeDataVersionTool(AS_OF),
        composer=composer,
        resolver=_Resolver(search_text),
    )


async def test_eligibility_question_adds_a_qualification_query_and_leads_with_items() -> None:
    evidence, composer = _BatchEvidence(), _Composer()
    question = "맞벌이인데 엘 수자인 L6 신혼부부 특별공급 넣어도 되나요?"
    result = await _graph(evidence, composer, "맞벌이인데 신혼부부 특별공급 넣어도 되나요?").run(
        question
    )
    [batch] = evidence.batches
    qualification = [q for q in batch if "신청자격" in q.query and q.per_notice]
    assert qualification and "혼인기간" in qualification[0].query

    ai = composer.inputs[0]
    assert ai.asked_form == "eligibility"
    assert any(s.topic == QUALIFICATION_TOPIC for s in ai.sources)
    assert question not in ai.prompt_payload()
    answer = result.answer
    assert answer.source == "fallback"
    assert answer.sentences[0].text.startswith("신혼부부 특별공급의 신청 자격은 판정하지 않고")


async def test_correction_question_reads_the_box_with_before_and_after_labels() -> None:
    evidence, composer = _BatchEvidence(), _Composer()
    await _graph(evidence, composer, "정정 내용이 뭐예요? 바뀐 거").run(
        "엘 수자인 L6 정정 내용이 뭐예요? 바뀐 거"
    )
    [batch] = evidence.batches
    box = [q for q in batch if q.correction_box]
    assert len(box) == 1 and box[0].k == CORRECTION_BOX_K
    assert box[0].conditions.notice_ids == (L6.notice_id,)

    ai = composer.inputs[0]
    sections = {s.item_no: s for s in ai.sources if s.kind == "notice"}
    assert sections["■1"].section == SECTION_BEFORE
    assert "현재 값 아님" in (sections["■1"].section_label or "")
    assert sections["■2"].correction_change is not None
    assert sections["■2"].correction_change.startswith("2026.08.06 정정")


# --- 변경전 값: 값마다 변경전 표시 (리뷰 우회 사례) -------------------------------------

L7 = "2026000571"
L7_BEFORE_TABLE = (
    "■ 입주자모집공고 42P 발코니 확장비 (변경전) [단위 : 원, VAT포함]\n"
    "열: 발코니 확장금액 | 계약금 | 중도금 | 잔금 | 비 고\n"
    "약식표기 (타입): 행1 | 계약금: 계약시 | 중도금: 2027.05.20 | 잔금: 입주시\n"
    "약식표기 (타입): 84DT2 / 84DT3 | 발코니 확장금액: 5,510,000 | 계약금: 551,000 | "
    "중도금: 551,000 | 잔금: 4,408,000\n"
    "약식표기 (타입): 84DT4 | 발코니 확장금액: 5,330,000 | 계약금: 533,000 | "
    "중도금: 533,000 | 잔금: 4,264,000\n"
    "약식표기 (타입): 84DT1A | 발코니 확장금액: 5,190,000 | 계약금: 519,000 | "
    "중도금: 519,000 | 잔금: 4,152,000\n"
    "약식표기 (타입): 84DT1B | 발코니 확장금액: 4,950,000 | 계약금: 495,000 | "
    "중도금: 495,000 | 잔금: 3,960,000"
)
L7_AFTER_TABLE = (
    "■ 입주자모집공고 42P 발코니 확장비 (변경후) [단위 : 원, VAT포함]\n"
    "열: 발코니 확장금액 | 계약금 | 중도금 | 잔금 | 비 고\n"
    "약식표기 (타입): 행1 | 계약금: 계약시 | 중도금: 2027.05.20 | 잔금: 입주시\n"
    "약식표기 (타입): 84DT2 | 발코니 확장금액: 5,330,000 | 계약금: 533,000 | "
    "중도금: 533,000 | 잔금: 4,264,000\n"
    "약식표기 (타입): 84DT3 | 발코니 확장금액: 5,190,000 | 계약금: 519,000 | "
    "중도금: 519,000 | 잔금: 4,152,000\n"
    "약식표기 (타입): 84DT4 | 발코니 확장금액: 4,950,000 | 계약금: 495,000 | "
    "중도금: 495,000 | 잔금: 3,960,000\n"
    "약식표기 (타입): 84DT1A / 84DT1B | 발코니 확장금액: 5,510,000 | 계약금: 551,000 | "
    "중도금: 551,000 | 잔금: 4,408,000"
)
L7_CHANGE = "2026.12.02 정정으로 바뀐 항목(발코니 확장비)"


def _box(item_no: str, quote: str, section: str, **kw: Any) -> EvidenceItem:
    return _item(
        topic="정정 전후 대조",
        notice_id=L7,
        document_id=f"applyhome-{L7}-1",
        page=1,
        page_label="1쪽",
        item_no=item_no,
        quote=quote,
        section=section,
        section_label=BOX_SECTION_LABELS[section],
        **kw,
    )


def _l7_input() -> tuple[AnswerInput, int, int]:
    before = _box("■1", L7_BEFORE_TABLE, SECTION_BEFORE)
    after = _box("■2", L7_AFTER_TABLE, SECTION_AFTER, correction_change=L7_CHANGE)
    ai = build_answer_input(
        [NoticeChecklistCard(status=CardStatus.OK, evidence=[before, after])], AS_OF
    )
    return ai, _sid(ai, "■1"), _sid(ai, "■2")


def _problems(
    ai: AnswerInput, text: str, cites: list[int], missing: list[str] | None = None
) -> list[str]:
    return validate_draft(_draft((text, cites), missing=missing), ai)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        # (1) 값이 뒤바뀌었다: 84DT2의 변경후 값에 '변경전', 변경전 값에 '변경후'
        (
            "2026.12.02 정정으로 84DT2 발코니 확장금액은 변경전 5,330,000원에서 변경후 "
            "5,510,000원으로 바뀌었습니다.",
            "before_value_swapped",
        ),
        (
            "2026.12.02 정정으로 84DT2 발코니 확장금액은 변경전 5,330,000원에서 변경후 "
            "5,510,000원으로 바뀌었습니다.",
            "before_value_unmarked",
        ),
        # (2) 변경전 값을 현재 값처럼 쓰고 '변경전'은 다른 곳에
        (
            "2026.12.02 정정공고 기준 현재 84DT2 발코니 확장금액은 5,510,000원이며 변경전 "
            "문구와 다릅니다.",
            "before_value_unmarked",
        ),
        # (3) 다른 뜻의 '기존'
        (
            "2026.12.02 정정공고 기준 84DT2 확장금액은 5,510,000원으로 기존 안내와 같습니다.",
            "before_value_unmarked",
        ),
        # 범위 꼴: 변경후 값 ~ 변경전 값
        (
            "2026.12.02 정정으로 84DT2 발코니 확장금액은 5,330,000~5,510,000원입니다.",
            "before_value_unmarked",
        ),
        # 같은 값이 변경후 표에서는 다른 주택형 값이다 (84DT4의 변경전 5,330,000 = 84DT2의 변경후)
        (
            "2026.12.02 정정으로 84DT4 발코니 확장금액은 5,330,000원입니다.",
            "before_value_unmarked",
        ),
        # 표 행을 옮긴 꼴
        (
            "2026.12.02 정정 반영 84DT1B | 발코니 확장금액: 4,950,000 | 계약금: 495,000",
            "before_value_unmarked",
        ),
    ],
)
def test_before_value_bypasses_are_caught(text: str, code: str) -> None:
    ai, before, after = _l7_input()
    assert code in _problems(ai, text, [before, after])


def test_before_value_in_missing_info_needs_a_before_mark() -> None:
    ai, _, after = _l7_input()
    text = "2026.12.02 정정으로 84DT2 발코니 확장금액은 변경후 5,330,000원입니다."
    unmarked = _problems(
        ai, text, [after], ["84DT2 발코니 확장금액 5,510,000원은 계약 시 확인하세요."]
    )
    assert "before_value_unmarked" in unmarked
    marked = _problems(ai, text, [after], ["84DT2의 변경전 금액 5,510,000원은 현재 값이 아닙니다."])
    assert marked == []


def test_unit_changed_before_value_is_ungrounded() -> None:
    ai, before, after = _l7_input()
    problems = _problems(ai, "2026.12.02 정정으로 84DT2 확장금액은 551만원입니다.", [before, after])
    assert "ungrounded_number" in problems


@pytest.mark.parametrize(
    "text",
    [
        # 실제 LLM 답변(HELD-OUT n020)의 꼴
        "정정 반영본 문구 기준, 84DT2의 발코니 확장금액은 변경전 5,510,000원에서 2026.12.02 "
        "정정공고로 5,330,000원으로 바뀌었습니다.",
        "정정 반영본 문구 기준, 84DT1A와 84DT1B의 발코니 확장금액은 변경전 각각 5,190,000원과 "
        "4,950,000원에서 2026.12.02 정정공고로 두 주택형 모두 5,510,000원으로 바뀌었습니다.",
        # 값 뒤 괄호 표시, 쉼표 없는 표기
        "2026.12.02 정정으로 84DT4 발코니 확장금액은 5330000원(변경전)에서 4950000원(변경후)으로 "
        "바뀌었습니다.",
        # 값 바로 앞의 '기존'은 변경전 표시다
        "2026.12.02 정정으로 84DT2·84DT3 발코니 확장금액은 기존 5,510,000원에서 각각 변경후 "
        "5,330,000원과 5,190,000원으로 바뀌었습니다.",
        # 범위를 변경전 표시 뒤에 둔 꼴
        "2026.12.02 정정 전 84DT 계열 확장금액은 변경전 4,950,000~5,510,000원이었습니다.",
    ],
)
def test_correctly_marked_before_values_pass(text: str) -> None:
    ai, before, after = _l7_input()
    assert _problems(ai, text, [before, after]) == []


def test_after_value_alone_needs_no_before_mark() -> None:
    ai, _, after = _l7_input()
    text = "84DT4 발코니 확장금액은 2026.12.02 정정으로 바뀐 값 4,950,000원입니다."
    assert _problems(ai, text, [after]) == []


def test_weak_before_word_counts_only_next_to_a_value() -> None:
    ai, before, after = _l7_input()
    vague = "2026.12.02 정정으로 발코니 확장비 표가 기존 안내와 달라졌습니다."
    assert "before_value_unmarked" in _problems(ai, vague, [before, after])
    quoted = "2026.12.02 정정으로 84DT2 금액은 기존 5,510,000원이었습니다."
    assert _problems(ai, quoted, [before, after]) == []


def test_mixed_box_cells_are_split_into_before_and_after() -> None:
    mixed = _box(
        "■3",
        "중도금 대출 | 납부일 기존: 2027.05.20 | 계약금 기존: 600,000 | 계약금 정정: 650,000",
        SECTION_MIXED,
    )
    ai = build_answer_input([NoticeChecklistCard(status=CardStatus.OK, evidence=[mixed])], AS_OF)
    sid = _sid(ai, "■3")
    ok = "정정으로 계약금은 변경전 600,000원에서 변경후 650,000원으로 바뀌었습니다."
    assert _problems(ai, ok, [sid]) == []
    swapped = "정정으로 계약금은 변경전 650,000원에서 변경후 600,000원으로 바뀌었습니다."
    problems = _problems(ai, swapped, [sid])
    assert "before_value_swapped" in problems and "before_value_unmarked" in problems


# --- 근거에 없는 주제: 공고 안의 '예정' 값·관리비 예치금은 아니다 ---------------------------


@pytest.mark.parametrize(
    "question",
    [
        "엘 수자인 L6 신혼부부 특별공급 예정 세대수 몇 세대예요?",
        "L11 일반공급 예정 물량은?",
        "L7 분양 예정 가격 얼마예요?",
        "L6 공급 예정 주택형 알려줘",
        "앞으로 공급 일정 중 계약일은?",
        "특별 공급 예정 세대수는?",
        "관리비 예치금 얼마예요?",
    ],
)
def test_planned_values_inside_a_notice_are_not_gap_topics(question: str) -> None:
    assert asked_gap_topics(question) == ()
    assert asked_gap_topics(question, notice_scoped=True) == ()


def test_future_supply_is_a_gap_topic_only_without_a_notice() -> None:
    question = "2027년에 세종에서 분양 예정인 아파트 있어요?"
    assert asked_gap_topics(question) == ("향후 분양 계획",)
    # 공고를 정한 질문의 '예정'은 그 공고가 적는다
    assert asked_gap_topics(question, notice_scoped=True) == ()
    # 월 관리비는 공고를 정해도 공고 밖 주제다
    assert asked_gap_topics("L6 입주하면 월 관리비 얼마예요?", notice_scoped=True) == (
        "관리비 금액",
    )


def test_answer_focus_drops_future_supply_for_a_scoped_question() -> None:
    question = "엘 수자인 L6 공급 예정인 단지 정보 알려줘"
    scoped = answer_focus(question, QueryConditions(notice_ids=("2026000570",)))
    assert scoped.asked_gap_topics == ()
    unscoped = answer_focus(question, QueryConditions())
    assert unscoped.asked_gap_topics == ("향후 분양 계획",)


def test_gap_lead_needs_an_explicit_not_found() -> None:
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[_plain("입주 안내")])
    ai = with_asked(
        build_answer_input([card], AS_OF),
        AnswerFocus(notice_scoped=True, notice_ids=(NOTICE,), asked_gap_topics=("대출 금리",)),
    )
    gap = next(s for s in ai.sources if s.title == GAP_CHECK_TITLE)
    invented = _draft(("디딤돌 대출 금리는 별도 제한은 없습니다.", [gap.id]))
    assert "missing_gap_lead" in validate_draft(invented, ai)
    for lead in (
        "질문하신 대출 금리는 이 공고 근거에서 찾지 못했습니다.",
        "대출 금리는 공고 근거에는 나와 있지 않습니다.",
        "이 공고 근거에는 대출 금리 안내가 없습니다.",
    ):
        assert "missing_gap_lead" not in validate_draft(_draft((lead, [gap.id])), ai), lead


# --- 판정 정규식이 놓치는 문장 (리뷰 기록, 운영은 LLM 판정 검사가 막는다) ----------------


@pytest.mark.xfail(
    reason="판정 정규식이 아직 잡지 못한다. LLM guard(fail closed)가 2차로 막는다", strict=False
)
@pytest.mark.parametrize("addressed_default", [True, False])
@pytest.mark.parametrize(
    "text",
    [
        "32세 미혼 1인 가구는 생애최초 특별공급 추첨제 물량으로 신청할 수 있습니다",
        "혼인 3년차라면 혼인기간 7년 이내 요건 안에 듭니다",
        "부모님을 3년 모셨다면 노부모부양 특별공급의 부양 기간 기준을 넘습니다",
    ],
)
def test_known_judgment_regex_misses(text: str, addressed_default: bool) -> None:
    assert is_judgment(text, addressed_default=addressed_default)
