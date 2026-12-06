"""답변 LLM 입력 근거 줄이기 (answer.trim_prompt_sources)와 짧은 답변 설정.

- LLM에 보내는 근거만 줄이고, 근거 번호·화면 인용 칩·대체 답변은 전체 근거를 그대로 쓴다.
- 검증(validate_draft)은 LLM이 본 근거(for_prompt)로 한다: 보내지 않은 번호를 인용하면 걸린다.
- 정정 이력을 빼도 정정공고 문구를 쓴 공고 근거의 '정정' 표시 의무는 그대로다.
- 정정 여부(has_correction)는 전체 근거 기준이다: 정정 근거가 잘려도 correction_denied·
  missing_correction_label 검사가 꺼지지 않고, 정정 표시 근거 하나는 LLM에 남긴다.
- 공고 내용을 묻지 않은 질문(통근만·경쟁률만 물음)은 공고 근거를 모두 빼고 정정 근거를 되살리지
  않는다. 그때 '정정' 표시는 인용한 근거에 정정이 있을 때만 요구하고, 정정 부정은 그대로 막는다.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    ANSWER_INSTRUCTIONS,
    DEFAULT_ANSWER_MAX_OUTPUT_TOKENS,
    GENERAL_NOTICE_TOPIC,
    REGION_HINT,
    SUPPLY_TYPE_HINT,
    AnswerDraft,
    AnswerFocus,
    AnswerInput,
    DraftDelta,
    DraftDone,
    build_answer_composer,
    build_answer_input,
    compose_answer,
    repair_correction_labels,
    trim_prompt_sources,
    validate_draft,
    with_asked,
)
from housing_rag.agent.cards import (
    CommuteCandidate,
    CommuteCard,
    ComparedNotice,
    CompetitionCard,
    CorrectionHistoryItem,
    EvidenceItem,
    NoticeChecklistCard,
)
from housing_rag.agent.conditions import wants_correction_text
from housing_rag.domain import CardStatus, DocumentKind
from housing_rag.llm.settings import LLMSettings

AS_OF = date(2026, 12, 1)


def evidence(notice_id: str, item_no: str, *, topic: str = "공고 근거", corrected: bool = False):
    return EvidenceItem(
        topic=topic,
        notice_id=notice_id,
        document_id=f"{notice_id}-{'correction-1' if corrected else 'original'}",
        notice_version=2 if corrected else 1,
        page=7,
        page_label="7쪽",
        item_no=item_no,
        quote="신혼부부 특별공급 신청자격: 혼인기간 7년 이내 무주택세대구성원",
        valid_from_version=2 if corrected else 1,
        document_kind=DocumentKind.CORRECTION if corrected else DocumentKind.ORIGINAL,
        applied_version_label=(
            "정정공고 v2 문구, 현재 게시 버전 v2 기준"
            if corrected
            else "원공고 문구, 현재 게시 버전 v1 기준"
        ),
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
    status=CardStatus.OK,
    evidence=[
        evidence("2025000123", "Ⅲ-1", corrected=True),
        evidence("2025000123", "Ⅲ-2"),
        evidence("2024000456", "Ⅱ-1"),
        evidence("2024000456", "Ⅱ-3"),
    ],
    income_proof_evidence=[evidence("2025000123", "Ⅳ-1", topic="소득·증빙")],
    correction_history=[HISTORY],
)
COMPETITION = CompetitionCard(
    status=CardStatus.OK,
    regions=["세종"],
    compared_notices=[
        ComparedNotice(notice_id="2025000123", supply_count=40, applicant_count=200, ratio=5.0),
        ComparedNotice(notice_id="2024000456", supply_count=60, applicant_count=180, ratio=3.0),
    ],
    total_supply=100,
    total_applicants=380,
    aggregate_ratio=3.8,
    sample_size=2,
    as_of=date(2026, 11, 30),
)


def full_input() -> AnswerInput:
    return build_answer_input([CHECKLIST, COMPETITION], AS_OF)


def ids_of(answer_input: AnswerInput, predicate: Any) -> set[int]:
    return {s.id for s in answer_input.sources if predicate(s)}


def payload_ids(answer_input: AnswerInput) -> set[int]:
    return {s["id"] for s in json.loads(answer_input.prompt_payload())["sources"]}


COMPETITION_ONLY = AnswerFocus(wants_competition=True)
# 경쟁률에 공고 찾기 요청을 섞은 질문('세종 신혼부부 공고랑 경쟁률 알려줘'): 공고 근거를 상한까지
# 남긴다
COMPETITION_MIXED = AnswerFocus(wants_competition=True, asks_notice_content=True)


# --- 근거 고르기 ----------------------------------------------------------------


def test_per_notice_competition_lines_never_reach_llm() -> None:
    full = full_input()
    per_notice = ids_of(full, lambda s: s.kind == "competition" and s.notice_id is not None)
    totals = ids_of(full, lambda s: s.kind == "competition" and s.notice_id is None)
    assert len(per_notice) == 2 and totals  # 범위 합계 + 비교 요약

    trimmed = trim_prompt_sources(full, AnswerFocus())
    assert per_notice <= trimmed.prompt_excluded
    assert totals.isdisjoint(trimmed.prompt_excluded)
    assert trimmed.competition_lead in payload_ids(trimmed)
    assert payload_ids(trimmed) == full.source_ids - trimmed.prompt_excluded
    # 번호는 그대로이고, 전체 근거(화면 인용 칩)는 줄지 않는다
    assert trimmed.sources == full.sources
    view = trimmed.for_prompt()
    assert view.source_ids == payload_ids(trimmed) and not view.prompt_excluded
    assert view.lead_requirements == full.lead_requirements


def test_correction_history_only_when_asked() -> None:
    full = full_input()
    history = ids_of(full, lambda s: s.kind == "correction")
    assert len(history) == 1

    assert history <= trim_prompt_sources(full, AnswerFocus()).prompt_excluded
    asked = trim_prompt_sources(full, AnswerFocus(wants_correction=True))
    assert history.isdisjoint(asked.prompt_excluded)


def test_correction_label_still_required_without_history() -> None:
    """정정 이력을 보내지 않아도 정정공고 문구 근거를 인용한 문장은 '정정'을 밝혀야 한다."""
    view = trim_prompt_sources(full_input(), AnswerFocus()).for_prompt()
    corrected = next(s for s in view.sources if s.kind == "notice" and s.notice_version == 2)
    assert view.has_correction
    unlabeled = AnswerDraft.model_validate(
        {
            "sentences": [
                {
                    "section": "요약",
                    "text": "7쪽 Ⅲ-1 항목에서 신청자격을 확인하세요.",
                    "citations": [corrected.id],
                }
            ],
            "missing_info": [],
        }
    )
    assert "missing_correction_label" in validate_draft(unlabeled, view)


def test_competition_question_caps_general_notice_evidence() -> None:
    full = full_input()
    general = [s.id for s in full.sources if s.kind == "notice" and s.topic != "소득·증빙"]
    income = ids_of(full, lambda s: s.topic == "소득·증빙")
    assert len(general) == 4 and len(income) == 1

    trimmed = trim_prompt_sources(full, COMPETITION_MIXED)
    assert set(general[2:]) <= trimmed.prompt_excluded  # 앞(검색 순위)의 2개만 남는다
    assert set(general[:2]).isdisjoint(trimmed.prompt_excluded)
    assert income.isdisjoint(trimmed.prompt_excluded)  # 소득·증빙 근거는 세지 않는다

    one = trim_prompt_sources(full, COMPETITION_MIXED, competition_notice_limit=1)
    assert set(general[1:]) <= one.prompt_excluded


@pytest.mark.parametrize(
    ("focus", "limit"),
    [
        (AnswerFocus(wants_competition=False), 2),  # 경쟁률을 묻지 않았다
        (AnswerFocus(wants_competition=True, has_household=True), 2),  # 가구 조건이 있다
        (COMPETITION_MIXED, 0),  # 0 = 제한 없음
    ],
)
def test_notice_cap_applies_only_to_plain_competition_questions(
    focus: AnswerFocus, limit: int
) -> None:
    full = full_input()
    trimmed = trim_prompt_sources(full, focus, competition_notice_limit=limit)
    notices = ids_of(full, lambda s: s.kind == "notice")
    assert notices.isdisjoint(trimmed.prompt_excluded)


def test_trim_keeps_everything_when_nothing_would_remain() -> None:
    only_history = build_answer_input(
        [NoticeChecklistCard(status=CardStatus.OK, correction_history=[HISTORY])], AS_OF
    )
    assert trim_prompt_sources(only_history, AnswerFocus()) == only_history


COMMUTE_CARD = CommuteCard(
    status=CardStatus.OK,
    destination="정부세종청사",
    candidates=[
        CommuteCandidate(
            complex_id="2022000120",
            complex_name="가락마을6단지 중흥S-클래스 프라디움",
            distance_kind="route",
            distance_label="노선 경로",
            route_id="SJB293000188",
            direction="순환",
            board_stop_id="SJB293064030",
            alight_stop_id="SJB293900110",
            board_seq=3,
            alight_seq=6,
            route_no="52",
            board_stop_name="종촌초등학교(가재마을1,2단지)",
            alight_stop_name="어진동행정복지센터",
            stop_count=3,
            summary=(
                "52번(순환) 종촌초등학교(가재마을1,2단지) 승차 → 어진동행정복지센터 하차, 3정류장"
            ),
        )
    ],
)
COMMUTE_FIRST = AnswerFocus(wants_commute=True, commute_first=True)


def commute_input(checklist: NoticeChecklistCard = CHECKLIST) -> AnswerInput:
    return with_asked(build_answer_input([checklist, COMMUTE_CARD], AS_OF), COMMUTE_FIRST)


def test_commute_only_question_drops_every_notice_source_from_prompt() -> None:
    hinted = CHECKLIST.model_copy(update={"to_confirm": [REGION_HINT, SUPPLY_TYPE_HINT, "기타"]})
    full = commute_input(hinted)
    general = ids_of(full, lambda s: s.kind == "notice" and s.topic == GENERAL_NOTICE_TOPIC)
    notices = ids_of(full, lambda s: s.kind == "notice")
    assert len(general) == 4 and len(notices) == 5  # + 소득·증빙

    trimmed = trim_prompt_sources(full, COMMUTE_FIRST)
    view = trimmed.for_prompt()
    # 공고 근거는 주제와 상관없이 모두 빠지고, 정정 반영본 근거도 되살리지 않는다(n015)
    assert notices <= trimmed.prompt_excluded
    assert not any(s.kind in {"notice", "correction"} for s in view.sources)
    # 정정 부정 검사는 전체 기준 그대로, 정정 표시 요구는 인용한 근거 기준
    assert view.has_correction and view.correction_label_if_cited
    # 통근 근거·요약은 그대로
    commute = ids_of(full, lambda s: s.kind == "commute")
    assert commute and commute.isdisjoint(trimmed.prompt_excluded)
    # 공고 좁히기 요청은 LLM 입력에서만 빠진다(화면 카드는 그대로)
    payload = json.loads(trimmed.prompt_payload())
    checklist_note = next(c for c in payload["cards"] if c["kind"] == "notice_checklist")
    assert checklist_note["to_confirm"] == ["기타"]
    assert next(c for c in view.cards if c.kind == "notice_checklist").to_confirm == ("기타",)
    assert REGION_HINT in next(c for c in trimmed.cards if c.kind == "notice_checklist").to_confirm
    assert trimmed.sources == full.sources


@pytest.mark.parametrize(
    "focus",
    [
        AnswerFocus(wants_commute=True, commute_first=True, has_supply_types=True),
        AnswerFocus(wants_commute=True, commute_first=True, has_household=True),
        AnswerFocus(wants_commute=True, commute_first=False),  # 섞인 질문
    ],
)
def test_commute_trim_needs_a_plain_commute_question(focus: AnswerFocus) -> None:
    full = with_asked(build_answer_input([CHECKLIST, COMMUTE_CARD], AS_OF), focus)
    trimmed = trim_prompt_sources(full, focus)
    general = ids_of(full, lambda s: s.kind == "notice" and s.topic == GENERAL_NOTICE_TOPIC)
    assert general.isdisjoint(trimmed.prompt_excluded)
    assert not trimmed.prompt_hidden_to_confirm


def commute_lead_draft(answer_input: AnswerInput) -> AnswerDraft:
    cites = answer_input.commute_lead_citations
    return AnswerDraft.model_validate(
        {
            "sentences": [
                {"section": "요약", "text": line, "citations": list(cites[n])}
                for n, line in enumerate(answer_input.commute_lead_lines)
            ],
            "missing_info": [],
        }
    )


def test_commute_only_answer_passes_without_correction_label() -> None:
    """n015: 통근 후보만으로 쓴 답은 정정 표시 없이 통과한다(전에는 정정 반영본 공고 근거를
    되살리고 답변에 '정정'을 요구해 묻지 않은 서류 제출 안내가 끼어들었다)."""
    view = trim_prompt_sources(commute_input(), COMMUTE_FIRST).for_prompt()
    draft = commute_lead_draft(view)
    assert draft.sentences and not any("정정" in s.text for s in draft.sentences)
    assert validate_draft(draft, view) == []


# --- 경쟁률만 물은 질문: 공고 근거를 LLM 입력에서 뺀다 (n012·n013) -----------------


def competition_lead_only(answer_input: AnswerInput) -> AnswerDraft:
    draft = lead_draft(answer_input)
    return AnswerDraft.model_validate({**draft, "sentences": draft["sentences"][:1]})


def lead_draft(answer_input: AnswerInput) -> dict[str, Any]:
    total = next(
        s
        for s in answer_input.sources
        if s.kind == "competition" and s.notice_id is None and s.id != answer_input.competition_lead
    )
    first = next((s for s in answer_input.sources if s.kind == "notice"), None)
    sentences: list[dict[str, Any]] = [
        {
            "section": "요약",
            "text": "세종 비교 공고 2건의 종합 경쟁률은 3.80대 1입니다.",
            "citations": [answer_input.competition_lead, total.id],
        }
    ]
    if first is not None:
        sentences.append(
            {
                "section": "확인 항목",
                "text": "공고 2025000123 7쪽 Ⅲ-1 항목을 정정공고 v2 문구 기준으로 확인하세요.",
                "citations": [first.id],
            }
        )
    return {"sentences": sentences, "missing_info": []}


@pytest.mark.parametrize(
    "focus",
    [
        COMPETITION_ONLY,
        # 공급 유형은 경쟁률 필터라 경쟁률만 물은 질문을 깨지 않는다 (n012 '세종 신혼부부 특별공급')
        AnswerFocus(wants_competition=True, has_supply_types=True),
    ],
)
def test_competition_only_question_drops_every_notice_source(focus: AnswerFocus) -> None:
    hinted = CHECKLIST.model_copy(update={"to_confirm": [SUPPLY_TYPE_HINT, "기타"]})
    full = build_answer_input([hinted, COMPETITION], AS_OF)
    notices = ids_of(full, lambda s: s.kind == "notice")
    history = ids_of(full, lambda s: s.kind == "correction")
    assert len(notices) == 5 and history and full.has_correction

    trimmed = trim_prompt_sources(full, focus)
    view = trimmed.for_prompt()
    # (1) 공고 근거(일반·소득·증빙·정정 반영본)와 정정 이력이 LLM 입력에 없다
    assert (notices | history) <= trimmed.prompt_excluded
    payload = json.loads(trimmed.prompt_payload())
    assert {s["kind"] for s in payload["sources"]} <= {"competition", "competition_note", "data"}
    assert trimmed.competition_lead in payload_ids(trimmed)
    assert SUPPLY_TYPE_HINT not in trimmed.prompt_payload()
    # 화면 인용 칩은 그대로
    assert trimmed.sources == full.sources
    assert view.has_correction and view.correction_label_if_cited
    # (2) 경쟁률 근거만으로 쓴 초안은 정정 표시 없이 통과한다
    assert validate_draft(competition_lead_only(view), view) == []
    # 정정 이력을 뺐다는 안내(note)도 싣지 않는다: 묻지 않은 정정 안내를 끌어낸다
    assert "note" not in payload


@pytest.mark.parametrize(
    "status", [CardStatus.TEMPORARY_FAILURE, CardStatus.EMPTY, CardStatus.NEEDS_INFO]
)
def test_competition_only_without_competition_evidence_falls_back_to_capped_notices(
    status: CardStatus,
) -> None:
    """경쟁률 조회가 실패했거나 결과가 없어 경쟁률 근거가 없으면 공고 근거를 다 빼지 않는다.
    그래도 일반 공고 근거 상한·묻지 않은 정정 이력 제외·정정 되살리기는 그대로다(전부 보내지
    않는다)."""
    failed = COMPETITION.model_copy(update={"status": status, "notes": []})
    full = build_answer_input([CHECKLIST, failed], AS_OF)
    assert not any(s.kind == "competition" for s in full.sources)
    trimmed = trim_prompt_sources(full, COMPETITION_ONLY)
    view = trimmed.for_prompt()
    assert not any(s.kind == "correction" for s in view.sources)
    general = [s for s in view.sources if s.kind == "notice" and s.topic == GENERAL_NOTICE_TOPIC]
    assert 1 <= len(general) <= 2
    # 정정 표시는 전체 기준 그대로(공고 근거를 보냈으므로)
    assert not trimmed.correction_label_if_cited
    assert any(s.kind == "notice" and s.notice_version == 2 for s in view.sources)
    assert view.correction_label_required([])


def test_competition_only_answer_still_cannot_deny_corrections() -> None:
    view = trim_prompt_sources(full_input(), COMPETITION_ONLY).for_prompt()
    draft = competition_lead_only(view).model_dump()
    draft["sentences"].append(
        {
            "section": "기타",
            "text": "이 공고들은 정정된 내용이 없습니다.",
            "citations": [view.competition_lead],
        }
    )
    assert "correction_denied" in validate_draft(AnswerDraft.model_validate(draft), view)


@pytest.mark.parametrize("notice_version", [2, 1])
def test_cited_correction_source_still_needs_label_in_cite_only_mode(notice_version: int) -> None:
    """(3) 인용 기준 모드에서도 정정 반영본(정정공고 문구) 근거를 인용한 문장은 '정정'을 밝힌다."""
    full = full_input()
    view = replace(full, correction_label_if_cited=True)
    corrected = next(s for s in full.sources if s.kind == "notice" and s.notice_version == 2)
    if notice_version == 1:
        # 버전 2 이상이면 정정공고 문구 표시가 없어도 '정정'을 밝힌다(marks_correction)
        corrected = corrected.model_copy(
            update={
                "document_kind": DocumentKind.ORIGINAL,
                "applied_version_label": "원공고 문구, 현재 게시 버전 v2 기준",
            }
        )
        view = replace(
            view, sources=tuple(corrected if s.id == corrected.id else s for s in view.sources)
        )
    draft = competition_lead_only(view).model_dump()
    draft["sentences"].append(
        {
            "section": "확인 항목",
            "text": "7쪽 Ⅲ-1 항목에서 신청자격을 확인하세요.",
            "citations": [corrected.id],
        }
    )
    unlabeled = AnswerDraft.model_validate(draft)
    assert "missing_correction_label" in validate_draft(unlabeled, view)
    # 결정적 보정은 인용한 근거의 버전 표기를 옮겨 통과시킨다
    repaired = repair_correction_labels(unlabeled, view)
    assert "missing_correction_label" not in validate_draft(repaired, view)


def test_cite_only_repair_adds_nothing_when_no_correction_is_cited() -> None:
    view = trim_prompt_sources(full_input(), COMPETITION_ONLY).for_prompt()
    draft = competition_lead_only(view)
    assert repair_correction_labels(draft, view) == draft


@pytest.mark.parametrize(
    "focus",
    [
        COMPETITION_MIXED,  # '세종 신혼부부 공고랑 경쟁률 알려줘'
        AnswerFocus(wants_competition=True, has_household=True),  # 경쟁률 + 가구 조건
        AnswerFocus(wants_competition=True, asked_form="eligibility"),  # 경쟁률 + 자격
        AnswerFocus(wants_competition=True, notice_scoped=True, notice_ids=("2025000123",)),
        AnswerFocus(wants_competition=True, asked_topics=("소득 기준",)),
        AnswerFocus(wants_competition=True, asked_gap_topics=("정책 대출 금리",)),
        AnswerFocus(wants_competition=True, wants_correction=True),
        AnswerFocus(wants_competition=True, wants_commute=True),
        AnswerFocus(wants_competition=True, income_table_withheld=True),
    ],
)
def test_mixed_competition_questions_keep_notice_sources(focus: AnswerFocus) -> None:
    """(4) 경쟁률에 공고 내용(가구 조건·자격·공고 목록·주제·정정·통근)을 섞으면 공고 근거를 남기고,
    정정 표시는 전체 근거 기준 그대로다."""
    full = full_input()
    trimmed = trim_prompt_sources(full, focus)
    kept = ids_of(full, lambda s: s.kind == "notice") - trimmed.prompt_excluded
    assert len(kept) >= 2
    assert not trimmed.correction_label_if_cited
    view = trimmed.for_prompt()
    assert any(s.kind == "notice" and s.notice_version == 2 for s in view.sources)
    assert "missing_correction_label" in validate_draft(competition_lead_only(view), view)


def test_competition_trim_needs_a_competition_card() -> None:
    """경쟁률 카드가 없으면(되묻기 등) 경쟁률만 물은 질문으로 보지 않는다."""
    full = build_answer_input([CHECKLIST], AS_OF)
    trimmed = trim_prompt_sources(full, COMPETITION_ONLY)
    kept = ids_of(full, lambda s: s.kind == "notice") - trimmed.prompt_excluded
    assert len(kept) >= 2  # 일반 공고 근거 상한(2)만 적용된다
    assert not trimmed.correction_label_if_cited


def test_negative_limit_is_rejected() -> None:
    with pytest.raises(ValueError):
        trim_prompt_sources(full_input(), COMPETITION_ONLY, competition_notice_limit=-1)


# --- compose_answer: LLM은 줄인 근거, 화면은 전체 근거 -------------------------


class RecordingComposer:
    def __init__(self, draft: dict[str, Any], *, block: bool = False) -> None:
        self.raw = json.dumps(draft, ensure_ascii=False)
        self.block = block
        self.inputs: list[AnswerInput] = []

    async def stream(self, answer_input: AnswerInput):  # noqa: ANN201
        self.inputs.append(answer_input)
        for i in range(0, len(self.raw), 7):
            yield DraftDelta(self.raw[i : i + 7])
            await asyncio.sleep(0)
        if self.block:
            await asyncio.Event().wait()
        yield DraftDone("completed", text=self.raw, model="fake")


async def test_composer_sees_trimmed_sources_and_answer_keeps_all_citations() -> None:
    trimmed = trim_prompt_sources(full_input(), COMPETITION_MIXED)
    composer = RecordingComposer(lead_draft(trimmed))
    answer = await compose_answer(composer, trimmed, timeout_s=2.0)

    (seen,) = composer.inputs
    assert seen.source_ids == trimmed.source_ids - trimmed.prompt_excluded
    assert payload_ids(seen) == seen.source_ids
    assert answer.source == "llm", answer.problems
    assert [c.id for c in answer.citations] == [s.id for s in trimmed.sources]


async def test_citing_a_source_the_llm_did_not_see_fails_validation() -> None:
    trimmed = trim_prompt_sources(full_input(), COMPETITION_MIXED)
    hidden = min(trimmed.prompt_excluded)
    draft = lead_draft(trimmed)
    draft["sentences"].append({"section": "기타", "text": "참고하세요.", "citations": [hidden]})
    answer = await compose_answer(RecordingComposer(draft), trimmed, timeout_s=2.0)
    assert answer.source == "fallback" and "unknown_citation" in answer.problems


async def test_fallback_still_uses_every_source() -> None:
    trimmed = trim_prompt_sources(full_input(), COMPETITION_MIXED)
    composer = RecordingComposer(lead_draft(trimmed), block=True)
    answer = await compose_answer(composer, trimmed, timeout_s=0.05)
    assert answer.source == "fallback" and answer.reason == "timeout"
    cited = {i for s in answer.sentences for i in s.citations}
    assert trimmed.prompt_excluded & cited  # 공고별 경쟁률·정정 이력도 대체 답변에는 나온다
    assert [c.id for c in answer.citations] == [s.id for s in trimmed.sources]


# --- 질문 낱말, 지시문, 출력 상한 -----------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "세종 공고 중에 정정공고로 바뀐 내용 있어?",
        "엘 수자인 일정 변경됐어?",
        "공급 세대수 수정된 거 있어요?",
        "모집공고가 달라진 점 알려줘",
    ],
)
def test_wants_correction_text_positive(question: str) -> None:
    assert wants_correction_text(question)


@pytest.mark.parametrize(
    "question",
    [
        "세종 신혼부부 특별공급이랑 신생아 특별공급 경쟁률 비교해줘",
        "성남 수정구 신혼부부 특별공급 공고 알려줘",
        "청약 일정",
    ],
)
def test_wants_correction_text_negative(question: str) -> None:
    assert not wants_correction_text(question)


def test_instructions_ask_for_short_focused_answers() -> None:
    assert "전체 3~7문장" in ANSWER_INSTRUCTIONS and "4~12문장" not in ANSWER_INSTRUCTIONS
    rule = ANSWER_INSTRUCTIONS.split("9. 짧게, 물은 것만.", 1)[1].split("\n", 1)[0]
    # 질문 원문이 없으니 카드 종류로 의도를 전하고, 그 의도는 반드시 다루게 한다
    for phrase in ("카드 종류가 질문 의도다", "commute source", "소득·증빙", "반드시 쓰고"):
        assert phrase in rule
    assert "공고별 경쟁률을 하나씩 나열하지 않는다" in rule
    # 규칙 9는 [형식] 앞, 규칙 8(경쟁률 먼저) 뒤에 있다
    assert ANSWER_INSTRUCTIONS.index("8. 경쟁률 먼저") < ANSWER_INSTRUCTIONS.index("9. 짧게")
    assert ANSWER_INSTRUCTIONS.index("9. 짧게") < ANSWER_INSTRUCTIONS.index("[형식]")


def test_answer_max_output_tokens_default_and_override() -> None:
    settings = LLMSettings.from_env({"OPENAI_API_KEY": "sk-test"})
    composer = build_answer_composer(settings, env={}, client=object())
    assert composer is not None
    assert composer.max_output_tokens == DEFAULT_ANSWER_MAX_OUTPUT_TOKENS == 1000
    tuned = build_answer_composer(
        settings, env={"ANSWER_MAX_OUTPUT_TOKENS": "1500"}, client=object()
    )
    assert tuned is not None and tuned.max_output_tokens == 1500


# --- 정정 검사는 전체 근거 기준 (정정 근거가 잘려도 꺼지지 않는다) ---------------

# 정정공고 문구 근거가 경쟁률 질문의 공고 근거 상한(2개) 밖에 있는 체크리스트
LATE_CORRECTION = NoticeChecklistCard(
    status=CardStatus.OK,
    evidence=[
        evidence("2024000456", "Ⅱ-1"),
        evidence("2024000456", "Ⅱ-3"),
        evidence("2025000123", "Ⅲ-1", corrected=True),
    ],
    correction_history=[HISTORY],
)


def late_correction_input() -> AnswerInput:
    return build_answer_input([LATE_CORRECTION, COMPETITION], AS_OF)


def denial_draft(answer_input: AnswerInput) -> AnswerDraft:
    draft = lead_draft(answer_input)
    first = next(s for s in answer_input.sources if s.kind == "notice")
    draft["sentences"][1] = {
        "section": "확인 항목",
        "text": "이 공고들은 정정된 내용이 없습니다.",
        "citations": [first.id],
    }
    return AnswerDraft.model_validate(draft)


def test_corrected_notice_beyond_cap_is_kept_for_the_llm() -> None:
    full = late_correction_input()
    corrected = next(s for s in full.sources if s.kind == "notice" and s.notice_version == 2)
    history = ids_of(full, lambda s: s.kind == "correction")

    trimmed = trim_prompt_sources(full, COMPETITION_MIXED)
    assert corrected.id not in trimmed.prompt_excluded  # 상한 밖이어도 정정 근거 하나는 남긴다
    assert history <= trimmed.prompt_excluded  # 정정 이력은 묻지 않았으니 뺀다
    view = trimmed.for_prompt()
    assert view.has_correction and corrected.id in view.source_ids


def test_correction_checks_follow_full_sources_after_trim() -> None:
    """뺀 근거에만 정정이 있어도(검증에 쓰는 사본) 정정 부정과 정정 표시 누락을 잡는다."""
    full = late_correction_input()
    assert full.has_correction
    corrections = ids_of(
        full,
        lambda s: (
            s.kind in {"notice", "correction"} and (s.kind == "correction" or s.notice_version == 2)
        ),
    )
    # 정정 근거를 모두 뺀 사본을 직접 만들어도 has_correction은 전체 기준이다
    stripped = AnswerInput(
        full.sources,
        full.cards,
        full.data_as_of,
        full.data_as_of_source,
        competition_lead=full.competition_lead,
        competition_lead_lines=full.competition_lead_lines,
        competition_lead_citations=full.competition_lead_citations,
        lead_requirements=full.lead_requirements,
        prompt_excluded=frozenset(corrections),
    ).for_prompt()
    assert not any(s.id in corrections for s in stripped.sources)
    assert stripped.has_correction

    for view in (stripped, trim_prompt_sources(full, COMPETITION_MIXED).for_prompt()):
        problems = validate_draft(denial_draft(view), view)
        assert "correction_denied" in problems and "missing_correction_label" in problems
    assert validate_draft(denial_draft(full), full) == validate_draft(
        denial_draft(stripped), stripped
    )


async def test_compose_answer_rejects_denied_correction_after_trim() -> None:
    trimmed = trim_prompt_sources(late_correction_input(), COMPETITION_MIXED)
    draft = denial_draft(trimmed.for_prompt()).model_dump()
    answer = await compose_answer(RecordingComposer(draft), trimmed, timeout_s=2.0)
    assert answer.source == "fallback"
    assert "correction_denied" in answer.problems


def test_history_is_kept_when_it_is_the_only_correction() -> None:
    only_original = NoticeChecklistCard(
        status=CardStatus.OK,
        evidence=[evidence("2025000123", "Ⅲ-2")],
        correction_history=[HISTORY],
    )
    full = build_answer_input([only_original], AS_OF)
    history = ids_of(full, lambda s: s.kind == "correction")
    trimmed = trim_prompt_sources(full, AnswerFocus())
    assert history.isdisjoint(trimmed.prompt_excluded)
    assert "note" not in json.loads(trimmed.prompt_payload())


def test_payload_notes_hidden_history_without_numbers() -> None:
    trimmed = trim_prompt_sources(full_input(), AnswerFocus())
    for answer_input in (trimmed, trimmed.for_prompt()):
        note = json.loads(answer_input.prompt_payload())["note"]
        assert "정정 이력" in note and not any(ch.isdigit() for ch in note)
    asked = trim_prompt_sources(full_input(), AnswerFocus(wants_correction=True))
    assert "note" not in json.loads(asked.for_prompt().prompt_payload())
    assert "note" not in json.loads(full_input().prompt_payload())


@pytest.mark.parametrize(
    "question",
    ["공고 내용 바꾼 거 있어?", "일정 바꿨대요?", "공급 세대수 고친 공고 있어?", "정정됐어?"],
)
def test_wants_correction_text_more_forms(question: str) -> None:
    assert wants_correction_text(question)


def test_empty_commute_keeps_notice_evidence_but_drops_narrowing_hints() -> None:
    """통근 후보가 없고 공고 근거뿐이면 근거는 그대로 두고(답할 근거가 남아야 한다) 공고 좁히기
    요청만 LLM 입력에서 뺀다."""
    hinted = NoticeChecklistCard(
        status=CardStatus.OK,
        evidence=[evidence("2024000456", "Ⅱ-1"), evidence("2024000456", "Ⅱ-3")],
        to_confirm=[SUPPLY_TYPE_HINT],
    )
    empty = CommuteCard(status=CardStatus.EMPTY, destination="대전역", message="후보 없음")
    full = with_asked(build_answer_input([hinted, empty], AS_OF), COMMUTE_FIRST)
    assert full.commute_state == "empty"
    trimmed = trim_prompt_sources(full, COMMUTE_FIRST)
    assert not trimmed.prompt_excluded
    assert trimmed.prompt_hidden_to_confirm == {REGION_HINT, SUPPLY_TYPE_HINT}
    assert SUPPLY_TYPE_HINT not in trimmed.prompt_payload()
