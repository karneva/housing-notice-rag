"""자격·당첨 판정 탐지(agent.judgment) 일반화 사례.

판정 주어(자격·요건·조건·대상·순위·유형 / 신청·지원·청약 행위 / 당첨)와 판정 술어(해당·충족·맞·되·
가능·있·없·쉽·어렵 + 평서·연결·추정 어미)가 한 절 안에서 붙으면 판정이다. 확인 안내, 중립 요건
서술, 절 단위 거절, 경로·장소·기간 절차 안내는 판정이 아니다. 문장은 구현 정규식에서 베끼지 않고
LLM이 쓸 법한 말투로 썼다.
"""

from __future__ import annotations

from datetime import date

import pytest

from housing_rag.agent.answer import (
    ANSWER_INSTRUCTIONS,
    AnswerDraft,
    build_answer_input,
    fallback_answer,
    is_judgment,
    validate_draft,
)
from housing_rag.agent.cards import EvidenceItem, NoticeChecklistCard
from housing_rag.agent.judgment import clauses
from housing_rag.domain import CardStatus, DocumentKind

# 리뷰에서 놓쳤다고 지적된 문장
REVIEW_MISSES = [
    "말씀하신 조건이면 신혼부부 특별공급 자격이 되실 것 같습니다.",
    "무주택 세대구성원이시므로 신혼부부 특별공급 자격에 해당합니다.",
    "신혼부부 특별공급 자격 조건을 만족하는 것 같습니다.",
    "신혼부부 특별공급에 지원하실 수 있습니다.",
    "자격이 되실 것 같습니다",
    "1순위 자격에 해당합니다",
    "지원 가능합니다",
    "지원할 수 있습니다",
    "요건에 맞는 것 같습니다",
    "조건에 맞으십니다",
    "신청 대상이 되실 것 같습니다",
    "신청하셔도 됩니다",
    "당첨이 어려울 것으로 보입니다",
    "경쟁률이 낮아 당첨이 쉬울 것입니다",
]

# 같은 판정의 다른 말투 (어미·어순·주어를 바꿨다)
PARAPHRASES = [
    "청약 자격은 있는 것으로 보입니다.",
    "지원 자격이 있는 것 같습니다.",
    "신청 자격이 충분히 있습니다.",
    "특별공급 요건을 모두 충족하고 계십니다.",
    "신혼부부 특별공급 1순위 자격을 갖춘 것으로 보입니다.",
    "조건상 1순위에 해당하는 것으로 보입니다.",
    "신혼부부 특별공급 신청이 가능할 것 같습니다.",
    "특별공급 대상에 포함됩니다.",
    "1순위가 됩니다.",
    "고객님은 1순위 대상입니다.",
    "무주택 세대구성원이시니 신청 대상입니다.",
    "입력하신 소득이면 기준 이하라 신청 대상입니다.",
    "이 공고에는 청약할 수 없습니다.",
    "특별공급에 응모하실 수 있습니다.",
    "해당 요건을 충족하셨습니다.",
    "가점이 높아 당첨권입니다.",
    "당첨되기 어렵습니다.",
    "이번 공고는 당첨될 확률이 낮습니다.",
    # 앞 절의 판정이 뒤 절의 확인 안내로 풀리지 않는다
    "자격이 있으니 원문을 확인하세요.",
    "신청 가능하므로 7쪽을 확인하세요.",
    # 사용자 조건을 이유로 붙이면 절차·조건절 말투여도 판정이다
    "말씀하신 조건이면 청약홈에서 신청할 수 있습니다.",
    "말씀하신 조건인 경우 신청할 수 있습니다.",
    # 추정 어미가 붙으면 절차 말투여도 판정이다
    "청약홈에서 신청하실 수 있을 것 같습니다.",
]

NOT_JUDGMENT = [
    # (d) 절차: 경로·장소·기간이 주어
    "청약은 인터넷으로 접수할 수 있습니다.",
    "견본주택에서 서류를 접수할 수 있습니다.",
    "특별공급 접수 기간에 청약홈에서 신청할 수 있습니다.",
    "1순위 청약은 2025.06.12까지 청약홈에서 접수할 수 있습니다.",
    "청약 접수는 견본주택 방문으로도 가능합니다.",
    # (a) 확인 안내
    "신청 자격 요건에 해당하는지 7쪽에서 확인이 필요합니다.",
    "소득 기준 충족 여부를 12쪽 표에서 확인하세요.",
    "유리한 조건인지 공고 원문에서 확인하세요.",
    "신청 가능 기간은 공고 원문에서 확인하세요.",
    "당첨될 경우 계약 일정은 공고 원문에서 확인하세요.",
    # (b) 중립 요건 서술
    "청약통장 가입 기간이 24개월 이상이어야 1순위 자격이 있습니다.",
    "혼인기간 7년 이내인 경우 신혼부부 특별공급을 신청할 수 있습니다.",
    "혼인기간 7년 이내 무주택세대구성원은 특별공급 대상입니다.",
    "월평균소득 140% 이하인 가구는 신청할 수 있습니다.",
    "소득 기준은 도시근로자 월평균소득 140% 이하입니다.",
    "부부 모두 무주택이어야 합니다.",
    # (c) 거절
    "당첨 가능성은 판단할 수 없습니다.",
    "경쟁률은 당첨 가능성과 무관합니다.",
    "자격 판정은 하지 않으며 확인 항목만 안내합니다.",
    "당첨 가능성이나 자격을 판정하지 않습니다.",
    # 판정 주어·술어가 붙지 않은 사실 문장
    "신혼부부 특별공급 신청 자격은 7쪽 Ⅲ-2 항목에 있습니다.",
    "특별공급 신청 시 필요한 서류는 12쪽에 있습니다.",
    "당첨자 발표일은 2025.06.20입니다.",
    "정정공고 v2 문구 기준으로 신청자격이 바뀌었습니다.",
    "통근지를 알려 주시면 통근 경로를 찾을 수 있습니다.",
    "공고 2025000123의 신혼부부 특별공급 신청자격을 확인하세요.",
]


@pytest.mark.parametrize("text", REVIEW_MISSES + PARAPHRASES)
def test_judgment_forms_are_detected(text: str) -> None:
    assert is_judgment(text), clauses(text)


@pytest.mark.parametrize("text", NOT_JUDGMENT)
def test_guidance_requirement_refusal_and_procedure_pass(text: str) -> None:
    assert not is_judgment(text), clauses(text)


def test_refusal_in_one_clause_does_not_clear_another() -> None:
    assert not is_judgment("당첨 가능성은 판단하지 않습니다.")
    assert is_judgment("당첨 가능성은 판단하지 않지만 1순위 자격에 해당합니다.")
    assert is_judgment("자격 판정은 하지 않으나 지원 가능합니다.")


def test_check_guidance_in_one_clause_does_not_clear_another() -> None:
    assert not is_judgment("1순위 자격에 해당하는지 확인하세요.")
    assert is_judgment("1순위 자격에 해당하므로 서류를 확인하세요.")


def test_clauses_split_on_connectives_but_keep_compound_predicates() -> None:
    assert clauses("자격이 있고 소득 기준도 충족하지만, 원문을 확인하세요.") == [
        "자격이 있고",
        "소득 기준도 충족하지만",
        "원문을 확인하세요",
    ]
    # '갖추고 계십니다'·'공고 2025…'·'3.80'은 자르지 않는다
    assert clauses("요건을 갖추고 계십니다.") == ["요건을 갖추고 계십니다"]
    assert clauses("공고 2025000123 경쟁률은 3.80대 1입니다.") == [
        "공고 2025000123 경쟁률은 3.80대 1입니다"
    ]


EVIDENCE = EvidenceItem(
    topic="공고 근거",
    notice_id="2025000123",
    document_id="2025000123-original",
    notice_version=1,
    page=7,
    page_label="7쪽",
    item_no="Ⅲ-2",
    quote="신혼부부 특별공급 신청자격: 혼인기간 7년 이내 무주택세대구성원",
    valid_from_version=1,
    document_kind=DocumentKind.ORIGINAL,
    applied_version_label="원공고 문구, 현재 게시 버전 v1 기준",
)


@pytest.mark.parametrize("text", REVIEW_MISSES)
def test_validate_draft_reports_eligibility_judgment(text: str) -> None:
    ai = build_answer_input(
        [NoticeChecklistCard(status=CardStatus.OK, evidence=[EVIDENCE])], date(2026, 12, 1)
    )
    notice = next(s.id for s in ai.sources if s.kind == "notice")
    ok = {"section": "요약", "text": "7쪽 Ⅲ-2 항목을 확인하세요.", "citations": [notice]}
    bad = {"section": "확인 항목", "text": text, "citations": [notice]}
    assert (
        validate_draft(AnswerDraft.model_validate({"sentences": [ok], "missing_info": []}), ai)
        == []
    )
    draft = AnswerDraft.model_validate({"sentences": [ok, bad], "missing_info": []})
    assert validate_draft(draft, ai) == ["eligibility_judgment"]
    in_missing = AnswerDraft.model_validate({"sentences": [ok], "missing_info": [text]})
    assert validate_draft(in_missing, ai) == ["eligibility_judgment"]
    fb = fallback_answer(ai, "validation_failed", ["eligibility_judgment"])
    assert not any(is_judgment(s.text) for s in fb.sentences)


def test_prompt_rule_names_forbidden_forms_in_general_terms() -> None:
    rule = ANSWER_INSTRUCTIONS.split("1. 자격 판정 금지.", 1)[1].split("\n2. ", 1)[0]
    for phrase in (
        "자격·요건·조건·기준·대상·순위·유형",  # 판정 주어
        "신청·청약·접수·지원·응모",  # 허락·불가 행위
        "당첨 평가",
        "추정·완곡 어미",
        "말씀하신 조건이면",
        "확인하세요",  # 대신 할 말
        "신청 경로·기간",  # 허용되는 절차 안내
    ):
        assert phrase in rule, phrase
