"""통근을 물은 답변은 첫머리에서 통근 후보(또는 찾지 못했다는 말)를 말한다.

사용자 사례(평가 n015·n017): "정부세종청사로 출퇴근하기 좋은 세종 단지"에 답변이 공고의 신청 자격
안내로 시작하고 통근 후보는 둘째 문장에야 나왔다. 후보가 없을 때(대전역)는 "찾지 못했다"가
missing_info에만 들어갔다. 또 근거 글이 TAGO ID(SJB293000188)로만 되어 있어 답변에도 ID가 나왔다.

- 근거 글: 단지 이름·노선 번호·정류장 이름 (ID는 이름이 없을 때만)
- '통근 후보 요약'(후보 있음)·'통근 후보 조회 결과'(없음·실패) 근거를 결정적으로 만든다
- commute_first면 첫 문장, 섞인 질문이면 다른 첫머리 바로 뒤 (missing_commute_lead)
- 검사에 걸리면 결정적으로 고친다(repair_commute_lead). 대체 답변도 같은 순서
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    ANSWER_INSTRUCTIONS,
    COMMUTE_LEAD_TITLE,
    COMMUTE_RESULT_TITLE,
    ELIGIBILITY_FORM,
    REPAIRABLE,
    TAGO_ID,
    AnswerDraft,
    AnswerFocus,
    AnswerInput,
    DraftDelta,
    DraftDone,
    _merge_names,
    build_answer_input,
    compose_answer,
    fallback_answer,
    repair_commute_lead,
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
from housing_rag.agent.graph import BranchOutcome, build_commute_card, commute_candidate
from housing_rag.domain import (
    CardStatus,
    CommuteOption,
    CommuteResult,
    DocumentKind,
    QueryConditions,
)

AS_OF = date(2026, 12, 1)
DEST = "정부세종청사"


def option(
    cid: str,
    name: str | None,
    route_id: str,
    route_no: str | None,
    board: tuple[str, str | None],
    alight: tuple[str, str | None],
    seqs: tuple[int, int] = (3, 6),
    direction: str = "순환",
) -> CommuteOption:
    return CommuteOption(
        cid,
        route_id,
        direction,
        board[0],
        alight[0],
        seqs[0],
        seqs[1],
        "route",
        route_no=route_no,
        board_stop_name=board[1],
        alight_stop_name=alight[1],
        complex_name=name,
    )


# 로컬 그래프에서 본 실제 꼴: 가락마을 6·7단지는 52번, 리치빌 1~3차는 같은 정류장의 801번
GARAK6 = option(
    "2022000120",
    "가락마을6단지 중흥S-클래스 프라디움",
    "SJB293000188",
    "52",
    ("SJB293064030", "종촌초등학교(가재마을1,2단지)"),
    ("SJB293900110", "어진동행정복지센터"),
)
GARAK7 = option(
    "2022000121",
    "가락마을7단지 중흥S-클래스 프라디움",
    "SJB293000188",
    "52",
    ("SJB293064031", "가락마을7,8단지"),
    ("SJB293900110", "어진동행정복지센터"),
)
RICHVILLE = [
    option(
        f"202400073{n}",
        f"세종 번암리 리치빌 {n}차",
        "SJB293000057",
        "801",
        ("SJB293001066", "번암삼거리"),
        ("SJB293062027", "공정거래위원회"),
        (4, 20),
        "전구간",
    )
    for n in (1, 2, 3)
]
NAMELESS = option("C-9", None, "SJB293000999", None, ("SJB293011111", None), ("SJB293022222", None))


def commute_card(*options: CommuteOption, status: CardStatus = CardStatus.OK, **kw: Any):
    result = CommuteResult(DEST, tuple(options), complexes_checked=kw.pop("checked", None))
    outcome = BranchOutcome(status, result, **kw)
    return build_commute_card(outcome, QueryConditions(commute_destination=DEST))


def failed_card():
    return build_commute_card(
        BranchOutcome(
            CardStatus.TEMPORARY_FAILURE,
            error_type="timeout",
            message="통근 경로를 일시적으로 조회하지 못했습니다. 다른 카드는 정상입니다.",
        ),
        QueryConditions(commute_destination=DEST),
    )


EVIDENCE = EvidenceItem(
    topic="공고 근거",
    notice_id="2026000573",
    document_id="2026000573-original",
    notice_version=1,
    page=5,
    page_label="5쪽",
    item_no="Ⅱ-1",
    quote="신청자격: 입주자모집공고일 현재 세종특별자치시 거주 무주택세대구성원",
    valid_from_version=1,
    document_kind=DocumentKind.ORIGINAL,
    applied_version_label="원공고 문구, 현재 게시 버전 v1 기준",
)
CHECKLIST = NoticeChecklistCard(status=CardStatus.OK, evidence=[EVIDENCE])
COMMUTE_ONLY = AnswerFocus(wants_commute=True, commute_first=True)
MIXED = AnswerFocus(wants_commute=True, commute_first=False, wants_competition=True)


def found_input(focus: AnswerFocus = COMMUTE_ONLY) -> AnswerInput:
    card = commute_card(GARAK6, GARAK7, *RICHVILLE)
    return with_asked(build_answer_input([CHECKLIST, card], AS_OF), focus)


def empty_input(focus: AnswerFocus = COMMUTE_ONLY, checked: int | None = 5) -> AnswerInput:
    card = commute_card(
        status=CardStatus.EMPTY, message="직행 가능한 후보가 없습니다.", checked=checked
    )
    return with_asked(build_answer_input([CHECKLIST, card], AS_OF), focus)


def sid(ai: AnswerInput, *, kind: str | None = None, title: str | None = None) -> int:
    return next(
        s.id
        for s in ai.sources
        if (kind is None or s.kind == kind) and (title is None or s.title == title)
    )


def sentence(text: str, citations: list[int], section: str = "요약") -> dict[str, Any]:
    return {"section": section, "text": text, "citations": citations}


def draft(*sentences: dict[str, Any], missing: tuple[str, ...] = ()) -> AnswerDraft:
    return AnswerDraft.model_validate({"sentences": list(sentences), "missing_info": list(missing)})


# 결과 없음·되묻기 카드가 있으면 missing_info가 필요하다(missing_info_absent)
NOTE = ("통근지를 바꿔 다시 물으시면 다른 후보를 찾아 드립니다.",)


def notice_line(ai: AnswerInput, section: str = "확인 항목") -> dict[str, Any]:
    return sentence(
        "공고 2026000573의 5쪽 Ⅱ-1 신청자격 항목을 확인하세요.", [sid(ai, kind="notice")], section
    )


def commute_line(ai: AnswerInput, section: str = "통근") -> dict[str, Any]:
    first = sid(ai, kind="commute")
    return sentence(
        "가락마을6단지 중흥S-클래스 프라디움은 52번 버스로 정부세종청사까지 갈아타지 않고 갑니다.",
        [first],
        section,
    )


# --- 근거 글: 이름 기반 --------------------------------------------------------------


def test_commute_sources_use_names_not_tago_ids() -> None:
    ai = found_input()
    commute = [s for s in ai.sources if s.kind == "commute"]
    assert len(commute) == 6  # 후보 5 + 요약 1
    for s in commute:
        assert not TAGO_ID.search(s.text), s.text
        assert not TAGO_ID.search(s.title)
    first = commute[0]
    assert first.title == "통근 · 가락마을6단지 중흥S-클래스 프라디움"
    assert "가락마을6단지 중흥S-클래스 프라디움(공고 2022000120)" in first.text
    assert "52번(순환) 종촌초등학교(가재마을1,2단지) 승차 → 어진동행정복지센터 하차" in first.text
    assert f"통근지 {DEST}" in first.text


def test_commute_source_falls_back_to_ids_without_names() -> None:
    ai = build_answer_input([commute_card(NAMELESS)], AS_OF)
    first = next(s for s in ai.sources if s.kind == "commute")
    assert first.title == "통근 · 단지 C-9"
    assert "단지 C-9" in first.text
    assert "노선 SJB293000999" in first.text and "SJB293011111 승차" in first.text


def test_card_candidate_carries_complex_name() -> None:
    assert commute_candidate(GARAK6).complex_name == "가락마을6단지 중흥S-클래스 프라디움"
    assert commute_candidate(NAMELESS).complex_name is None


# --- 통근 후보 요약·조회 결과 근거 ---------------------------------------------------


@pytest.mark.parametrize(
    ("names", "merged"),
    [
        (["세종 번암리 리치빌 1차", "세종 번암리 리치빌 2차"], "세종 번암리 리치빌 1·2차"),
        (["리치빌 1차", "리치빌 10차"], "리치빌 1·10차"),
        (["가락마을6단지 A", "가락마을7단지 A"], "가락마을6·7단지 A"),
        (["가락마을1단지", "가락마을11단지"], "가락마을1·11단지"),
        # 낱말 중간에서 갈리는 다른 이름은 자르지 않고 쉼표로 잇는다 (리뷰 재현)
        (["세종 리첸시아", "세종 리더스"], "세종 리첸시아, 세종 리더스"),
        (["세종 푸르지오", "세종 푸른마을"], "세종 푸르지오, 세종 푸른마을"),
        (["세종 자이", "세종 더샵"], "세종 자이, 세종 더샵"),
        # 같은 이름은 한 번만
        (["힐스테이트 세종", "힐스테이트 세종"], "힐스테이트 세종"),
        (["A단지"], "A단지"),
    ],
)
def test_merge_names_only_joins_numbered_siblings(names: list[str], merged: str) -> None:
    assert _merge_names(names) == merged


def test_lead_groups_candidates_on_the_same_route() -> None:
    ai = found_input()
    lead = next(s for s in ai.sources if s.id == ai.commute_lead)
    assert lead.kind == "commute" and lead.title == COMMUTE_LEAD_TITLE
    assert lead.id == max(s.id for s in ai.sources)  # 맨 끝 번호 (카드 근거 번호는 그대로)
    assert ai.commute_lead_lines == (
        f"{DEST}까지 갈아타지 않고 가는 버스가 있는 후보 단지는 "
        "가락마을6·7단지 중흥S-클래스 프라디움(52번), 세종 번암리 리치빌 1·2·3차(801번)입니다.",
    )
    assert lead.text == f"{COMMUTE_LEAD_TITLE} | {ai.commute_lead_lines[0]}"
    # 문장이 인용할 번호: 요약 + 후보 다섯
    cites = ai.commute_lead_citations[0]
    assert cites[0] == lead.id and len(cites) == 6
    assert ai.commute_state == "found"


def test_empty_card_becomes_a_result_source_with_the_checked_scope() -> None:
    ai = empty_input()
    result = next(s for s in ai.sources if s.id == ai.commute_lead)
    assert result.kind == "data" and result.title == COMMUTE_RESULT_TITLE
    assert ai.commute_state == "empty"
    assert "통근 노선 자료가 있는 단지 5곳 중에서" in result.text
    assert "찾지 못했습니다" in result.text
    # 단지 수를 모르면 범위 문구만
    unknown = empty_input(checked=None)
    assert "통근 노선 자료가 있는 단지 중에서" in unknown.commute_lead_lines[0]


def test_failed_card_becomes_a_result_source() -> None:
    ai = with_asked(build_answer_input([CHECKLIST, failed_card()], AS_OF), COMMUTE_ONLY)
    assert ai.commute_state == "failed"
    assert "일시적으로 조회하지 못해" in ai.commute_lead_lines[0]


def test_needs_info_card_has_no_commute_lead() -> None:
    card = build_commute_card(
        BranchOutcome(CardStatus.NEEDS_INFO, message="통근지를 알려 주세요."), QueryConditions()
    )
    ai = with_asked(build_answer_input([CHECKLIST, card], AS_OF), COMMUTE_ONLY)
    assert ai.commute_lead is None and ai.commute_state is None
    assert validate_draft(draft(notice_line(ai, "요약"), missing=NOTE), ai) == []


def test_prompt_payload_says_commute_was_asked() -> None:
    payload = json.loads(found_input().prompt_payload())
    assert payload["asked"]["commute"] == "found"
    assert payload["asked"]["commute_first"] is True
    # 초점을 모르면 싣지 않는다
    bare = build_answer_input([CHECKLIST, commute_card(GARAK6)], AS_OF)
    assert "asked" not in json.loads(bare.prompt_payload())


# --- 검증: missing_commute_lead -------------------------------------------------------


def test_notice_first_answer_is_caught_and_repaired() -> None:
    ai = found_input()
    bad = draft(notice_line(ai, "요약"), commute_line(ai))
    assert validate_draft(bad, ai) == ["missing_commute_lead"]
    assert "missing_commute_lead" in REPAIRABLE

    fixed = repair_commute_lead(bad, ai)
    assert validate_draft(fixed, ai) == []
    assert fixed.sentences[0].section == "요약"
    assert fixed.sentences[0].citations == [sid(ai, kind="commute")]  # 통근 문장을 앞으로 옮김
    assert len(fixed.sentences) == 2


def test_answer_without_any_commute_sentence_gets_the_lead_lines() -> None:
    ai = found_input()
    bad = draft(notice_line(ai, "요약"))
    fixed = repair_commute_lead(bad, ai)
    assert validate_draft(fixed, ai) == []
    assert fixed.sentences[0].text == ai.commute_lead_lines[0]
    assert fixed.sentences[0].citations == list(ai.commute_lead_citations[0])


def test_commute_first_answer_passes() -> None:
    ai = found_input()
    good = draft(commute_line(ai, "요약"), notice_line(ai))
    assert validate_draft(good, ai) == []


def test_no_check_without_focus() -> None:
    ai = build_answer_input([CHECKLIST, commute_card(GARAK6)], AS_OF)
    assert validate_draft(draft(notice_line(ai, "요약")), ai) == []


def test_empty_result_first_sentence_must_say_not_found() -> None:
    ai = empty_input()
    result_id = ai.commute_lead
    assert result_id is not None
    vague = draft(sentence("통근 후보 조회 결과를 안내합니다.", [result_id]), notice_line(ai))
    assert "missing_commute_lead" in validate_draft(vague, ai)
    good = draft(
        sentence(
            "통근 노선 자료가 있는 단지 5곳 중에서 정부세종청사까지 갈아타지 않고 가는 버스가 "
            "있는 후보 단지를 찾지 못했습니다.",
            [result_id],
        ),
        notice_line(ai),
        missing=NOTE,
    )
    assert validate_draft(good, ai) == []
    fixed = repair_commute_lead(draft(notice_line(ai, "요약"), missing=NOTE), ai)
    assert validate_draft(fixed, ai) == []
    assert "찾지 못했습니다" in fixed.sentences[0].text


# --- 섞인 질문: 다른 첫머리가 먼저, 통근은 창 안 ------------------------------------

GROUP = CompetitionGroupItem(
    label="일반공급 1순위",
    family="일반공급",
    regions=["세종"],
    compared_notices=[
        ComparedNotice(notice_id="2025000563", supply_count=100, applicant_count=380, ratio=3.8)
    ],
    total_supply=100,
    total_applicants=380,
    aggregate_ratio=3.8,
    sample_size=1,
    period_start=date(2025, 3, 1),
    period_end=date(2025, 3, 1),
    period_label="비교 기간: 2025.03 (공고 1건)",
)
COMPETITION = CompetitionCard(
    status=CardStatus.OK,
    basis="기준: 일반공급 1순위",
    regions=["세종"],
    compared_notices=GROUP.compared_notices,
    total_supply=100,
    total_applicants=380,
    aggregate_ratio=3.8,
    sample_size=1,
    groups=[GROUP],
    period_label=GROUP.period_label,
)


def mixed_input() -> AnswerInput:
    cards = [CHECKLIST, COMPETITION, commute_card(GARAK6, GARAK7, *RICHVILLE)]
    return with_asked(build_answer_input(cards, AS_OF), MIXED)


def competition_line(ai: AnswerInput) -> dict[str, Any]:
    total = next(
        s.id for s in ai.sources if s.kind == "competition" and s.scope == "일반공급 1순위"
    )
    return sentence(
        "세종 일반공급 1순위 경쟁률은 3.80대 1(비교 기간 2025.03, 공고 1건)입니다.",
        [ai.competition_lead or 0, total],
    )


def test_mixed_question_keeps_competition_first_and_commute_in_window() -> None:
    ai = mixed_input()
    assert len(ai.competition_lead_lines) == 1  # 창 = 1 + 1문장
    good = draft(competition_line(ai), commute_line(ai, "요약"), notice_line(ai))
    assert validate_draft(good, ai) == []
    late = draft(competition_line(ai), notice_line(ai), commute_line(ai))
    assert validate_draft(late, ai) == ["missing_commute_lead"]
    fixed = repair_commute_lead(late, ai)
    assert validate_draft(fixed, ai) == []
    assert fixed.sentences[0].citations[0] == ai.competition_lead  # 경쟁률은 그대로 첫 문장
    assert fixed.sentences[1].citations == [sid(ai, kind="commute")]


GAP_MIXED = AnswerFocus(
    wants_commute=True,
    commute_first=False,
    wants_competition=True,
    asked_gap_topics=("정책 대출(디딤돌·보금자리 등)", "대출 금리"),
)


def gap_mixed_input(focus: AnswerFocus = GAP_MIXED) -> AnswerInput:
    cards = [CHECKLIST, COMPETITION, commute_card(GARAK6, GARAK7, *RICHVILLE)]
    return with_asked(build_answer_input(cards, AS_OF), focus)


def gap_line(ai: AnswerInput) -> dict[str, Any]:
    return sentence(
        "정책 대출(디딤돌·보금자리 등)과 대출 금리는 제공된 공고 근거에서 찾지 못했습니다.",
        [sid(ai, title="물은 내용 대조")],
    )


def test_gap_competition_and_commute_window_counts_the_gap_line() -> None:
    # 리뷰 재현: 근거에 없는 주제(12) + 경쟁률(8) + 통근이면 [찾지 못함, 경쟁률, 통근] 순서가
    # 규칙대로다. 예전 창은 경쟁률 줄 수 + 1이라 이 초안이 missing_commute_lead에 걸렸다.
    ai = gap_mixed_input()
    assert ai.asked_uncovered and ai.competition_lead is not None
    good = draft(gap_line(ai), competition_line(ai), commute_line(ai, "요약"), notice_line(ai))
    assert validate_draft(good, ai) == []
    late = draft(gap_line(ai), competition_line(ai), notice_line(ai), commute_line(ai))
    assert validate_draft(late, ai) == ["missing_commute_lead"]
    fixed = repair_commute_lead(late, ai)
    assert validate_draft(fixed, ai) == []
    # 고친 자리는 경쟁률 요약 뒤(규칙 8이 통근보다 먼저)
    assert fixed.sentences[1].citations[0] == ai.competition_lead
    assert fixed.sentences[2].citations == [sid(ai, kind="commute")]


def test_gap_competition_commute_fallback_passes_its_own_checks() -> None:
    ai = gap_mixed_input()
    answer = fallback_answer(ai, "timeout")
    assert "찾지 못했습니다" in answer.sentences[0].text
    assert answer.sentences[1].text == ai.competition_lead_lines[0]
    assert answer.sentences[2].text == ai.commute_lead_lines[0]
    assert validate_draft(as_draft(answer), ai) == []


def test_gap_competition_commute_and_out_of_scope_fallback_passes_its_own_checks() -> None:
    focus = replace(GAP_MIXED, asked_gap_topics=(*GAP_MIXED.asked_gap_topics, "학군"))
    ai = gap_mixed_input(focus)
    assert ai.asked_out_of_scope == ("학군",)
    answer = fallback_answer(ai, "timeout")
    assert "학군은 청약 공고가 다루지 않는" in answer.sentences[3].text
    assert validate_draft(as_draft(answer), ai) == []


def as_draft(answer: Any) -> AnswerDraft:
    return AnswerDraft.model_validate(
        {
            "sentences": [s.model_dump() for s in answer.sentences],
            "missing_info": answer.missing_info,
        }
    )


def test_eligibility_question_does_not_conflict_with_checklist_lead() -> None:
    focus = AnswerFocus(
        wants_commute=True,
        commute_first=False,
        asked_form=ELIGIBILITY_FORM,
        asked_supply_types=("신혼부부 특별공급",),
    )
    ai = with_asked(
        build_answer_input([CHECKLIST, commute_card(GARAK6, GARAK7)], AS_OF),
        focus,
    )
    checklist = sentence(
        "신혼부부 특별공급은 공고 2026000573 5쪽 Ⅱ-1의 거주 요건과 무주택세대구성원 여부를 "
        "확인해야 합니다.",
        [sid(ai, kind="notice")],
    )
    good = draft(checklist, commute_line(ai, "요약"))
    assert validate_draft(good, ai) == []
    # 통근을 앞세우면 자격 질문의 확인 항목 첫머리 검사에 걸린다(통근 검사는 통과)
    swapped = draft(commute_line(ai, "요약"), checklist)
    assert validate_draft(swapped, ai) == ["missing_checklist_lead"]
    # 통근이 뒤로 밀리면 고칠 수 있고, 고친 답은 자격 첫머리를 지킨다
    late = draft(checklist, notice_line(ai), commute_line(ai))
    assert validate_draft(late, ai) == ["missing_commute_lead"]
    fixed = repair_commute_lead(late, ai)
    assert validate_draft(fixed, ai) == []
    assert fixed.sentences[0].text == checklist["text"]


# --- ID 누출: commute_id_leak --------------------------------------------------------


def test_tago_id_in_answer_is_caught() -> None:
    ai = found_input()
    leaked = draft(
        sentence(
            "가락마을6단지 중흥S-클래스 프라디움은 노선 SJB293000188로 갈아타지 않고 갑니다.",
            [sid(ai, kind="commute")],
        )
    )
    assert "commute_id_leak" in validate_draft(leaked, ai)
    in_missing = AnswerDraft(
        sentences=draft(commute_line(ai, "요약")).sentences,
        missing_info=["정류장 SJB293064030 위치를 확인하세요."],
    )
    assert "commute_id_leak" in validate_draft(in_missing, ai)


def test_ids_from_nameless_sources_are_not_leaks() -> None:
    ai = with_asked(build_answer_input([commute_card(NAMELESS)], AS_OF), COMMUTE_ONLY)
    ok = draft(
        sentence(
            "단지 C-9는 노선 SJB293000999로 정부세종청사까지 갈아타지 않고 갑니다.",
            [sid(ai, kind="commute")],
        )
    )
    assert "commute_id_leak" not in validate_draft(ok, ai)


# --- 대체 답변 ---------------------------------------------------------------------


@pytest.mark.parametrize("reason", ["timeout", "validation_failed", "no_sources"])
def test_fallback_answer_leads_with_commute_summary(reason: str) -> None:
    ai = found_input()
    answer = fallback_answer(ai, reason)
    assert answer.sentences[0].text == ai.commute_lead_lines[0]
    assert answer.sentences[0].citations == list(ai.commute_lead_citations[0])
    # 요약 근거 글이 통근 section에 한 번 더 나오지 않는다
    assert sum(1 for s in answer.sentences if s.citations == [ai.commute_lead]) == 0


def test_fallback_answer_leads_with_not_found_for_empty_card() -> None:
    ai = empty_input()
    answer = fallback_answer(ai, "timeout")
    assert "찾지 못했습니다" in answer.sentences[0].text
    assert "5곳" in answer.sentences[0].text
    assert answer.sentences[0].citations == [ai.commute_lead]


def test_fallback_answer_puts_commute_after_competition_lead_in_mixed_question() -> None:
    ai = mixed_input()
    answer = fallback_answer(ai, "timeout")
    assert answer.sentences[0].text == ai.competition_lead_lines[0]
    assert answer.sentences[1].text == ai.commute_lead_lines[0]


def test_fallback_without_focus_keeps_commute_in_its_section() -> None:
    ai = build_answer_input([CHECKLIST, commute_card(GARAK6, GARAK7)], AS_OF)
    answer = fallback_answer(ai, "timeout")
    sections = [s.section for s in answer.sentences]
    at = next(i for i, s in enumerate(answer.sentences) if s.text == ai.commute_lead_lines[0])
    assert sections[at] == "통근" and sections[0] == "요약"


# --- compose_answer: 고친 초안이 LLM 답변으로 남는다 --------------------------------


class Composer:
    def __init__(self, body: AnswerDraft) -> None:
        self.raw = body.model_dump_json()

    async def stream(self, _input: AnswerInput):  # noqa: ANN201
        yield DraftDelta(self.raw)
        yield DraftDone("completed", text=self.raw, model="fake")


async def test_compose_answer_repairs_commute_lead_instead_of_falling_back() -> None:
    ai = found_input()
    answer = await compose_answer(
        Composer(draft(notice_line(ai, "요약"), commute_line(ai))), ai, timeout_s=1.0
    )
    assert answer.source == "llm"
    assert answer.sentences[0].citations == [sid(ai, kind="commute")]


# --- 지시문 ------------------------------------------------------------------------


def test_instructions_put_commute_first_and_names_over_ids() -> None:
    rule = ANSWER_INSTRUCTIONS.split("8-2. 통근.", 1)[1].split("\n", 1)[0]
    for phrase in ("commute_first", COMMUTE_LEAD_TITLE, COMMUTE_RESULT_TITLE, "단지 이름"):
        assert phrase in rule
    assert "ID" in rule and "쓰지 않는다" in rule
    assert ANSWER_INSTRUCTIONS.index("8-1. 지역 비교") < ANSWER_INSTRUCTIONS.index("8-2. 통근")
    assert ANSWER_INSTRUCTIONS.index("8-2. 통근") < ANSWER_INSTRUCTIONS.index("9. 짧게")
    # 규칙 9는 첫 문장 순서를 규칙 번호로 넘기고 '요약에서 먼저'를 여러 개 요구하지 않는다
    rule9 = ANSWER_INSTRUCTIONS.split("9. 짧게, 물은 것만.", 1)[1].split("\n", 1)[0]
    assert "요약에서 먼저 말한다" not in rule9
    assert "8-2" in rule9


def test_replace_keeps_lead_fields() -> None:
    ai = found_input()
    copied = replace(ai, prompt_excluded=frozenset({sid(ai, kind="notice")})).for_prompt()
    assert copied.commute_lead == ai.commute_lead and copied.commute_first
