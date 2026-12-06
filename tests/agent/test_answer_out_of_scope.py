"""청약 공고가 다루지 않는 주제(관리비 금액·시세·전월세 시세·집값 전망·학군)와 데이터 기간 안내.

- 범위 밖 주제만 물으면(scope_only) LLM 없이 '<주제>은 청약 공고가 다루지 않는 정보라 이
  서비스에서는 제공하지 않습니다'로 답하고 '서비스 범위' 근거를 인용한다. 공고가 데이터에 없으면
  그 사실은 둘째 줄이다.
- 섞인 질문이면 범위 안 답이 먼저, 범위 밖 문장은 요약 둘째 문장이다(missing_scope_lead).
- 질문한 공고가 데이터에 없으면 게시 공고의 공고일 범위(해석기의 indexed_window)로 왜 없는지
  밝힌다.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    ANSWER_INSTRUCTIONS,
    CATALOG_CHECK_TITLE,
    FALLBACK_MESSAGES,
    GAP_CHECK_TITLE,
    NOT_INDEXED_NEXT_STEP,
    NOT_INDEXED_POLICY,
    NOTICE_NOT_INDEXED,
    SCOPE_CHECK_TITLE,
    SCOPE_NEXT_STEP,
    SCOPE_ONLY_REASON,
    AnswerDraft,
    AnswerFocus,
    AnswerInput,
    DraftDone,
    build_answer_input,
    compose_answer,
    fallback_answer,
    is_judgment,
    not_indexed_fact,
    not_indexed_message,
    repair_scope_lead,
    scope_lead_sentence,
    validate_draft,
    window_span,
    with_asked,
)
from housing_rag.agent.cards import EvidenceItem, NoticeChecklistCard
from housing_rag.agent.conditions import (
    OUT_OF_SCOPE_TOPICS,
    RuleBasedExtractor,
    asked_gap_topics,
    asked_out_of_scope,
    in_scope_topics,
)
from housing_rag.agent.fakes import FakeCommuteTool, FakeCompetitionTool, FakeDataVersionTool
from housing_rag.agent.graph import (
    TOOL_ANSWER,
    AgentSettings,
    AskGraph,
    answer_focus,
    llm_skipped,
)
from housing_rag.agent.graph import not_indexed_message as graph_not_indexed_message
from housing_rag.domain import (
    CardStatus,
    Citation,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    NoticeCandidate,
    NoticeReference,
    NoticeReferenceStatus,
    QueryConditions,
)
from housing_rag.notice_names import NoticeCatalog
from housing_rag.store.notice_catalog import (
    PUBLISHED_NOTICES_SQL,
    CatalogRow,
    PostgresNoticeResolver,
)

AS_OF = date(2026, 12, 4)
NOTICE = "2026000323"
WINDOW = (date(2025, 12, 5), date(2026, 12, 4))
OLD = NoticeCandidate("2022000696", "한신더휴 조치원", "세종", date(2022, 12, 9))
UNPUBLISHED = NoticeCandidate("2026000999", "엘리프세종6-3", "세종", date(2026, 5, 1))
NEWER = NoticeCandidate("2026001000", "새 단지", "세종", date(2026, 12, 5))
Q069 = "엘리프세종6-3 입주하면 월 관리비 대략 얼마 나와요?"


def _plain(quote: str, *, topic: str = "공고 근거") -> EvidenceItem:
    return EvidenceItem(
        topic=topic,
        notice_id=NOTICE,
        document_id=f"applyhome-{NOTICE}-1",
        notice_version=1,
        page=5,
        page_label="5쪽",
        item_no="2-■2",
        quote=quote,
        valid_from_version=1,
        document_kind=DocumentKind.ORIGINAL,
        applied_version_label="원공고 v1 문구, 현재 게시 버전 v1 기준",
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


def _as_draft(answer: Any) -> AnswerDraft:
    return AnswerDraft.model_validate(
        {
            "sentences": [s.model_dump() for s in answer.sentences],
            "missing_info": answer.missing_info,
        }
    )


def _scope_id(ai: AnswerInput) -> int:
    return next(s.id for s in ai.sources if s.title == SCOPE_CHECK_TITLE)


# --- 범위 밖 주제 고르기 (질문 패턴) -------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "topic"),
    [
        ("입주하면 월 관리비 얼마 나와요?", "관리비 금액"),
        ("이 단지 주변 시세는 어때요?", "시세·실거래가"),
        ("근처 아파트 실거래가 알려 주세요", "시세·실거래가"),
        ("주변 매매가는 얼마예요?", "시세·실거래가"),
        ("이 동네 전세가 얼마 정도예요?", "전월세 시세"),
        ("월세 얼마 받을 수 있어요?", "전월세 시세"),
        ("나중에 집값 오를까요?", "집값 전망·투자 가치"),
        ("투자 가치 있는 단지예요?", "집값 전망·투자 가치"),
        ("프리미엄 얼마나 붙을까요?", "집값 전망·투자 가치"),
        ("학군 괜찮아요?", "학군"),
        # '가'가 값(價)으로 쓰인 말: 뒤에 '율'·조사·값을 묻는 말이 온다
        ("전세가율 어때요?", "전월세 시세"),
        ("이 단지 매매가는?", "시세·실거래가"),
        ("매매가 궁금해요", "시세·실거래가"),
        ("월세가 얼마예요?", "전월세 시세"),
        ("전월세 시세 알려줘", "전월세 시세"),
        # 앞으로 오를지·떨어질지를 묻는 꼴
        ("집값이 떨어질지 궁금해요", "집값 전망·투자 가치"),
        ("가격이 오르나요?", "집값 전망·투자 가치"),
        ("집값 오를 것 같아요?", "집값 전망·투자 가치"),
    ],
)
def test_out_of_scope_topics_are_picked(question: str, topic: str) -> None:
    assert topic in asked_out_of_scope(question)
    assert set(asked_out_of_scope(question)) <= OUT_OF_SCOPE_TOPICS


@pytest.mark.parametrize(
    "question",
    [
        "관리비 예치금 얼마예요?",
        "전세 살고 있는데 1순위 되나요?",
        "전세금도 자산에 들어가요?",
        "전세 가구도 신청할 수 있어요?",
        "L6 분양가 얼마예요?",
        "분양 가격 알려 주세요",
        "L7 분양 예정 세대수는?",
        "세종이 대전보다 집값이 높아서 고민인데 세종 신혼부부 특공 경쟁률 알려주세요",
        "경쟁률이 오를까요?",
        "초등학교 배정은 어떻게 돼요?",
        "몇 호가 남았나요?",
        "디딤돌 대출 금리 알려 주세요",
        # '전세가·월세가·매매가'의 '가'가 주격 조사로 쓰인 가구 사정 (리뷰에서 오탐 재현)
        "전세가 만료되는데 신혼부부 특별공급 신청할 수 있나요?",
        "월세가 부담돼서 청약하려는데 세종 공고 있나요?",
        "주택 매매가 있으면 무주택 아닌가요?",
        "전세가 끝나면 이사해야 하는데 입주일이 언제예요?",
        "전월세 살면 무주택인가요?",
        # 집값을 사정으로 말한 과거·현재형과 걱정('오를까 봐')
        "집값이 올라서 걱정인데 세종 신혼부부 특공 자격 알려줘",
        "집값이 올라서 고민인데 세종 신혼부부 특공 경쟁률 알려줘",
        "집값이 떨어져서 갈아타려는데 1순위 조건이 뭐예요?",
        "집값 오를까 봐 걱정인데 이번 공고 분양가 알려줘",
        # 양보 어미·지나가는 말·바로 뒤에서 부정·배제한 주제 (재검토에서 오탐 재현)
        "급매 말고 세종 분양 일정은?",
        "집값 떨어지겠지만 세종 공고 있나요?",
        "시세보다 싼 세종 공고 있어요?",
        "투자 목적 아니고 실거주예요. 세종 공고 있나요?",
        "시세 차익 노리는 거 아니고 실거주용인데 대전 공고 알려줘",
        "전세가는 상관없고 세종 접수 일정만 알려줘",
        "월세가 확인되면 무주택인가요?",
        "시세가 아니라 분양가 알려줘",
        "시세 대비 싼 세종 공고 알려줘",
        "시세에 비해 싼 세종 공고 있어요?",
        "실거래 신고 기한이 언제예요?",
    ],
)
def test_in_scope_questions_are_not_out_of_scope(question: str) -> None:
    assert asked_out_of_scope(question) == ()


def test_in_scope_topics_drop_the_out_of_scope_and_loan_names() -> None:
    assert in_scope_topics("관리비 얼마예요?") == ()
    assert in_scope_topics("디딤돌 대출 금리랑 관리비 알려줘") == ()
    assert in_scope_topics("분양가랑 관리비 알려줘") == ("분양가(공급금액)",)


@pytest.mark.parametrize(
    ("question", "conditions", "scope_only"),
    [
        (Q069, QueryConditions(), True),
        ("집값 오를까요?", QueryConditions(), True),
        ("학군이랑 전세 시세 알려줘", QueryConditions(), True),
        # 섞인 질문: 공고 사실·근거에 없는 주제·경쟁률·통근을 함께 물음
        ("분양가랑 관리비 알려줘", QueryConditions(), False),
        ("디딤돌 대출 금리랑 관리비 알려줘", QueryConditions(), False),
        ("세종 경쟁률이랑 학군 알려줘", QueryConditions(wants_competition=True), False),
        ("정부세종청사 출퇴근이랑 학군", QueryConditions(wants_commute=True), False),
        # 공급 유형·공고를 말했으면 공고 사실도 물었을 수 있다 → 결정적 거절로 끝내지 않는다
        (
            "신혼부부 특별공급 단지 학군 어때요?",
            QueryConditions(supply_types=("신혼부부 특별공급",)),
            False,
        ),
        ("이 단지 시세 어때요?", QueryConditions(notice_ids=(NOTICE,)), False),
        # 범위 밖 주제가 없으면 거짓
        ("L6 분양가 얼마예요?", QueryConditions(), False),
    ],
)
def test_answer_focus_marks_scope_only(
    question: str, conditions: QueryConditions, scope_only: bool
) -> None:
    assert answer_focus(question, conditions).scope_only is scope_only


def test_q069_focus_from_the_rule_based_extractor_is_scope_only() -> None:
    focus = answer_focus(Q069, RuleBasedExtractor().extract(Q069))
    assert focus.scope_only and focus.asked_gap_topics == ("관리비 금액",)


# --- 범위 밖 문장 ------------------------------------------------------------------------


@pytest.mark.parametrize("topic", sorted(OUT_OF_SCOPE_TOPICS))
def test_scope_sentences_are_not_judgments(topic: str) -> None:
    sentence = scope_lead_sentence((topic,))
    assert sentence.startswith(topic)
    assert "청약 공고가 다루지 않는 정보라 이 서비스에서는 제공하지 않습니다." in sentence
    assert not is_judgment(sentence) and not is_judgment(sentence, addressed_default=False)
    assert not is_judgment(SCOPE_NEXT_STEP)


def test_scope_subject_particle_follows_the_last_letter() -> None:
    assert scope_lead_sentence(("학군",)).startswith("학군은 ")
    assert scope_lead_sentence(("시세·실거래가",)).startswith("시세·실거래가는 ")
    assert scope_lead_sentence(("관리비 금액", "학군")).startswith("관리비 금액, 학군은 ")


def test_with_asked_adds_a_scope_source_instead_of_a_gap_check() -> None:
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[_plain("공급금액 표")])
    focus = AnswerFocus(asked_gap_topics=asked_gap_topics("디딤돌 대출 금리랑 학군 알려줘"))
    ai = with_asked(build_answer_input([card], AS_OF), focus)
    assert ai.asked_uncovered == ("정책 대출(디딤돌·보금자리 등)", "대출 금리")
    assert ai.asked_out_of_scope == ("학군",) and not ai.scope_only
    gap = next(s for s in ai.sources if s.title == GAP_CHECK_TITLE)
    scope = next(s for s in ai.sources if s.title == SCOPE_CHECK_TITLE)
    assert "학군" not in gap.text  # 범위 밖 주제는 '찾지 못함' 대조에 넣지 않는다
    assert scope.kind == "data" and "학군은 청약 공고가 다루지 않는 정보입니다" in scope.text
    asked = json.loads(ai.prompt_payload())["asked"]
    assert asked["out_of_scope_topics"] == ["학군"]
    assert asked["uncovered_topics"] == list(ai.asked_uncovered)


def test_monthly_fee_written_in_the_notice_is_not_out_of_scope() -> None:
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[_plain("입주 후 월 관리비 안내")])
    base = build_answer_input([card], AS_OF)
    ai = with_asked(base, AnswerFocus(asked_gap_topics=("관리비 금액",), scope_only=True))
    assert ai is base and not ai.scope_only


def test_scope_only_needs_every_out_of_scope_topic_missing_from_the_notice() -> None:
    # 관리비 금액은 공고 원문에 있고 시세만 범위 밖: 원문의 관리비 답을 써야 하므로 LLM을 건너뛰지
    # 않는다(범위 밖 문장은 섞인 질문처럼 둘째 자리).
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[_plain("입주 후 월 관리비 안내")])
    focus = AnswerFocus(asked_gap_topics=("관리비 금액", "시세·실거래가"), scope_only=True)
    ai = with_asked(build_answer_input([card], AS_OF), focus)
    assert ai.asked_out_of_scope == ("시세·실거래가",)
    assert not ai.scope_only
    # 둘 다 원문에 없으면 그대로 범위 밖만 물은 질문
    empty = NoticeChecklistCard(status=CardStatus.OK, evidence=[_plain("공급금액 표")])
    both = with_asked(build_answer_input([empty], AS_OF), focus)
    assert both.scope_only and both.asked_out_of_scope == ("관리비 금액", "시세·실거래가")


def _q069_input(window: tuple[date, date] | None = WINDOW) -> AnswerInput:
    card = NoticeChecklistCard(
        status=CardStatus.EMPTY,
        error_type=NOTICE_NOT_INDEXED,
        message=graph_not_indexed_message((UNPUBLISHED,), window),
        to_confirm=["관심 지역을 알려 주시면 해당 지역 공고 근거로 좁혀 드립니다."],
    )
    focus = answer_focus(Q069, RuleBasedExtractor().extract(Q069))
    return with_asked(build_answer_input([card], AS_OF), focus)


def test_q069_fallback_leads_with_scope_then_the_catalog_fact() -> None:
    ai = _q069_input()
    assert ai.scope_only and ai.asked_out_of_scope == ("관리비 금액",)
    assert ai.asked_uncovered == ()
    fb = fallback_answer(ai, SCOPE_ONLY_REASON)
    first, second = fb.sentences[:2]
    assert (
        first.text
        == "관리비 금액은 청약 공고가 다루지 않는 정보라 이 서비스에서는 제공하지 않습니다."
    )
    assert first.citations == [_scope_id(ai)]
    catalog = next(s for s in ai.sources if s.title == CATALOG_CHECK_TITLE)
    assert second.citations == [catalog.id] and "데이터에 없습니다" in second.text
    assert len(fb.sentences) == 2
    # 다음 할 일은 범위 안 질문 안내 한 줄: 원문 직접 확인·대체 사유·공고 좁히기 요청은 없다
    assert fb.missing_info == [SCOPE_NEXT_STEP]
    assert NOT_INDEXED_NEXT_STEP not in fb.missing_info and NOT_INDEXED_POLICY not in fb.text
    assert "카드 내용만 안내" not in fb.text and "물은 내용 대조" not in fb.text
    assert SCOPE_CHECK_TITLE not in fb.text  # 근거 원문 줄을 그대로 찍지 않는다
    assert validate_draft(_as_draft(fb), ai) == []


def test_scope_only_without_a_missing_notice_is_one_line() -> None:
    focus = answer_focus("집값 오를까요?", QueryConditions())
    card = NoticeChecklistCard(status=CardStatus.EMPTY, message="조건에 맞는 공고 근거가 없습니다.")
    ai = with_asked(build_answer_input([card], AS_OF), focus)
    fb = fallback_answer(ai, SCOPE_ONLY_REASON)
    assert [s.citations for s in fb.sentences] == [[_scope_id(ai)]]
    assert validate_draft(_as_draft(fb), ai) == []


class _NeverComposer:
    def __init__(self) -> None:
        self.calls = 0

    async def stream(self, answer_input: Any):  # noqa: ANN201
        self.calls += 1
        yield DraftDone(status="failed", reason="must not be called")


async def test_scope_only_answer_does_not_call_the_llm() -> None:
    composer = _NeverComposer()
    answer = await compose_answer(composer, _q069_input(), timeout_s=1.0)
    assert composer.calls == 0
    assert answer.source == "fallback" and answer.reason == SCOPE_ONLY_REASON
    assert SCOPE_ONLY_REASON in FALLBACK_MESSAGES
    assert answer.sentences[0].text.startswith("관리비 금액은 청약 공고가 다루지 않는")


# --- LLM 초안 검증: missing_scope_lead -------------------------------------------------


def test_scope_only_draft_must_lead_with_the_scope_sentence() -> None:
    ai = _q069_input()
    scope = _scope_id(ai)
    catalog = next(s.id for s in ai.sources if s.title == CATALOG_CHECK_TITLE)
    not_found = _draft(("관리비 금액은 제공된 공고 근거에서 찾지 못했습니다.", [scope]))
    assert "missing_scope_lead" in validate_draft(not_found, ai)
    catalog_first = _draft(
        ("엘리프세종6-3 공고 원문은 이 서비스 데이터에 없습니다.", [catalog]),
        ("관리비는 청약 공고가 다루지 않는 정보라 이 서비스에서는 제공하지 않습니다.", [scope]),
    )
    assert "missing_scope_lead" in validate_draft(catalog_first, ai)
    good = _draft(
        ("관리비는 청약 공고가 다루지 않는 정보라 이 서비스에서는 제공하지 않습니다.", [scope])
    )
    assert "missing_scope_lead" not in validate_draft(good, ai)
    # '서비스 범위' 근거를 인용하지 않았거나 주제 낱말이 없으면 밝힌 것으로 보지 않는다
    uncited = _draft(("관리비는 청약 공고가 다루지 않는 정보입니다.", [catalog]))
    assert "missing_scope_lead" in validate_draft(uncited, ai)
    no_topic = _draft(("그 내용은 청약 공고가 다루지 않는 정보입니다.", [scope]))
    assert "missing_scope_lead" in validate_draft(no_topic, ai)


def _mixed_input() -> tuple[AnswerInput, int, int]:
    card = NoticeChecklistCard(
        status=CardStatus.OK,
        evidence=[_plain("공급금액 84A 520,000,000원", topic="공고 근거")],
    )
    focus = answer_focus("L6 분양가랑 관리비 알려줘", QueryConditions(notice_ids=(NOTICE,)))
    assert not focus.scope_only
    ai = with_asked(build_answer_input([card], AS_OF), focus)
    notice = next(s.id for s in ai.sources if s.kind == "notice")
    return ai, notice, _scope_id(ai)


def test_mixed_question_puts_the_scope_sentence_second() -> None:
    ai, notice, scope = _mixed_input()
    assert ai.asked_out_of_scope == ("관리비 금액",) and not ai.scope_only
    answer_first = ("84A 공급금액은 520,000,000원입니다.", [notice])
    scope_line = (
        "관리비 금액은 청약 공고가 다루지 않는 정보라 이 서비스에서는 제공하지 않습니다.",
        [scope],
    )
    assert validate_draft(_draft(answer_first, scope_line), ai) == []
    late = _draft(answer_first, ("5쪽 공급금액 표에서 확인하세요.", [notice]), scope_line)
    assert "missing_scope_lead" in validate_draft(late, ai)
    # 결정적 재작성: 뒤에 있던 범위 밖 문장을 둘째 자리로 옮긴다
    repaired = repair_scope_lead(late, ai)
    assert [s.text for s in repaired.sentences][1] == scope_line[0]
    assert validate_draft(repaired, ai) == []
    # 범위 밖 문장이 아예 없으면 결정적 문장을 둘째 자리에 넣는다
    missing = _draft(answer_first)
    inserted = repair_scope_lead(missing, ai)
    assert inserted.sentences[1].citations == [scope]
    assert validate_draft(inserted, ai) == []


class _DraftComposer:
    def __init__(self, draft: AnswerDraft) -> None:
        self.raw = draft.model_dump_json()

    async def stream(self, answer_input: Any):  # noqa: ANN201
        yield DraftDone(status="completed", text=self.raw, model="fake")


async def test_compose_answer_repairs_a_missing_scope_sentence() -> None:
    ai, notice, scope = _mixed_input()
    draft = _draft(("84A 공급금액은 520,000,000원입니다.", [notice]))
    answer = await compose_answer(_DraftComposer(draft), ai, timeout_s=1.0)
    assert answer.source == "llm"
    assert answer.sentences[1].citations == [scope]
    assert "제공하지 않습니다" in answer.sentences[1].text


def test_mixed_fallback_answers_first_and_states_scope_second() -> None:
    ai, _, scope = _mixed_input()
    fb = fallback_answer(ai, "timeout")
    assert fb.sentences[1].citations == [scope]
    assert validate_draft(_as_draft(fb), ai) == []


def test_instructions_describe_the_scope_rule() -> None:
    assert "12-1. 서비스 범위 밖." in ANSWER_INSTRUCTIONS
    assert "out_of_scope_topics" in ANSWER_INSTRUCTIONS
    rule = ANSWER_INSTRUCTIONS.split("12-1. 서비스 범위 밖.", 1)[1].split("\n", 1)[0]
    assert "청약 공고가 다루지 않는 정보라 이 서비스에서는 제공하지" in rule
    assert SCOPE_CHECK_TITLE in rule and "둘째 문장" in rule
    assert ANSWER_INSTRUCTIONS.index("12. 근거에 없는 것") < ANSWER_INSTRUCTIONS.index("12-1.")
    assert ANSWER_INSTRUCTIONS.index("12-1.") < ANSWER_INSTRUCTIONS.index("13. 자격")


# --- 데이터 기간 안내 (B2) ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("start", "end", "label"),
    [
        (date(2025, 12, 5), date(2026, 12, 4), "최근 1년(2025.12.05 ~ 2026.12.04)"),
        (date(2024, 12, 5), date(2026, 12, 4), "최근 2년(2024.12.05 ~ 2026.12.04)"),
        (date(2026, 6, 5), date(2026, 12, 4), "최근 6개월(2026.06.05 ~ 2026.12.04)"),
        (date(2026, 11, 20), date(2026, 12, 4), "2026.11.20 ~ 2026.12.04"),
    ],
)
def test_window_span_counts_months_from_the_window(start: date, end: date, label: str) -> None:
    assert window_span(start, end) == label


_NESTED = re.compile(r"\([^()]*\(")


def test_not_indexed_fact_before_the_window_says_why() -> None:
    fact = graph_not_indexed_message((OLD,), WINDOW).removesuffix(NOT_INDEXED_POLICY).strip()
    assert fact == (
        "질문하신 한신더휴 조치원 (공고 2022000696, 2022.12.09 공고) 원문은 이 서비스 데이터에 "
        "없습니다. 이 서비스는 최근 1년(2025.12.05 ~ 2026.12.04) 모집공고 원문만 담고 있어 그보다 "
        "앞선 공고는 원문 근거로 답할 수 없습니다."
    )
    assert not _NESTED.search(fact)  # 괄호가 겹치지 않는다
    assert not is_judgment(fact) and not is_judgment(fact, addressed_default=False)


def test_not_indexed_fact_inside_the_window_says_not_collected() -> None:
    fact = not_indexed_fact(
        "엘리프세종6-3 (공고 2026000999, 2026.05.01 공고)", WINDOW, [UNPUBLISHED.notice_date]
    )
    assert "데이터에 없습니다" in fact and "수집·검증하지 못했습니다" in fact
    assert "2025.12.05 ~ 2026.12.04" in fact and "앞선 공고" not in fact
    assert not is_judgment(fact)


def test_not_indexed_fact_after_the_window_and_mixed_dates() -> None:
    after = not_indexed_fact("새 단지", WINDOW, [NEWER.notice_date])
    assert "그 뒤에 나온 공고는 아직 담지 못했습니다" in after
    mixed = not_indexed_fact("두 단지", WINDOW, [OLD.notice_date, UNPUBLISHED.notice_date])
    assert mixed.endswith(
        "이 서비스는 최근 1년(2025.12.05 ~ 2026.12.04) 모집공고 원문을 담고 있습니다."
    )
    unknown_date = not_indexed_fact("날짜 모름", WINDOW, [None])
    assert "모집공고 원문을 담고 있습니다." in unknown_date
    for fact in (after, mixed, unknown_date):
        assert "데이터에 없습니다" in fact and not is_judgment(fact)


def test_not_indexed_fact_without_a_window_keeps_the_catalog_wording() -> None:
    fact = not_indexed_fact("세종 번암리 리치빌 1차 (공고 2024000731, 2024.12.20 공고)")
    assert fact == (
        "질문하신 세종 번암리 리치빌 1차 (공고 2024000731, 2024.12.20 공고) 원문은 청약홈 "
        "모집공고 목록에는 있지만 이 서비스 데이터에 없습니다."
    )
    assert not _NESTED.search(fact)
    assert not_indexed_message("x").endswith(NOT_INDEXED_POLICY)


def test_window_fallback_passes_validation_with_the_dates_as_numbers() -> None:
    card = NoticeChecklistCard(
        status=CardStatus.EMPTY,
        error_type=NOTICE_NOT_INDEXED,
        message=graph_not_indexed_message((OLD,), WINDOW),
    )
    ai = build_answer_input([card], AS_OF)
    fb = fallback_answer(ai, "no_sources")
    assert "최근 1년(2025.12.05 ~ 2026.12.04)" in fb.sentences[0].text
    assert validate_draft(_as_draft(fb), ai) == []


def test_catalog_window_comes_from_published_notice_dates() -> None:
    catalog = NoticeCatalog(
        [
            NoticeCandidate("1", "가나 아파트", "세종", date(2025, 12, 5), True),
            NoticeCandidate("2", "다라 아파트", "세종", date(2026, 12, 4), True),
            NoticeCandidate("3", "마바 아파트", "세종", date(2022, 12, 9), False),  # 목록에만
            NoticeCandidate("4", "사아 아파트", "세종", None, True),  # 공고일 모름
        ]
    )
    assert catalog.indexed_window == WINDOW
    assert NoticeCatalog([OLD]).indexed_window is None  # 게시 공고 없음
    assert NoticeCatalog(()).indexed_window is None


class _Conn:
    def __init__(self, published: set[str]) -> None:
        self.published = published

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def cursor(self) -> _Conn:
        return self

    def execute(self, sql: str, params: Any = None) -> None:
        assert sql == PUBLISHED_NOTICES_SQL

    def fetchall(self) -> list[Any]:
        return [{"notice_id": n} for n in self.published]


def test_postgres_resolver_exposes_the_window_of_published_notices() -> None:
    rows = (
        CatalogRow("570", "세종스마트시티 엘 수자인(L6블록)", "세종", date(2026, 11, 27)),
        CatalogRow("323", "세종 우미 린 센터파크", "세종", date(2026, 7, 31)),
        CatalogRow("731", "세종 번암리 리치빌 1차", "세종", date(2024, 12, 20)),
    )
    resolver = PostgresNoticeResolver(lambda: _Conn({"570", "323"}), rows=rows)
    assert resolver.indexed_window() == (date(2026, 7, 31), date(2026, 11, 27))


# --- 그래프: 해석기의 indexed_window·llm_skip 경로·범위 밖만 물은 질문 -----------------------

FAST = AgentSettings(tool_timeout_s=0.3, extractor_timeout_s=0.3, request_budget_s=3.0)
UNUSED_COMPETITION = CompetitionResult(
    regions=("세종",),
    expansion_reason=None,
    included_notice_ids=(),
    total_supply=0,
    total_applicants=0,
    aggregate_ratio=None,
    per_notice_ratios={},
    exclusions=(),
    sample_size=0,
)


class _Resolver:
    def __init__(self, ref: NoticeReference, window: Any = None, *, fail: bool = False) -> None:
        self.ref = ref
        self.window = window
        self.fail = fail

    def resolve(self, question: str) -> NoticeReference:
        return self.ref


class _WindowResolver(_Resolver):
    def indexed_window(self) -> Any:
        if self.fail:
            raise RuntimeError("catalog down")
        return self.window


class _Evidence:
    def __init__(self, quote: str = "공급금액 표") -> None:
        self.quote = quote
        self.calls = 0

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        self.calls += 1
        return [
            Citation(
                NOTICE,
                f"applyhome-{NOTICE}-1",
                1,
                5,
                "2-■2",
                self.quote,
                valid_from_version=1,
                document_kind=DocumentKind.ORIGINAL,
            )
        ]


class _RecordingComposer:
    def __init__(self) -> None:
        self.inputs: list[Any] = []

    async def stream(self, answer_input: Any):  # noqa: ANN201
        self.inputs.append(answer_input)
        yield DraftDone(status="failed", reason="test")


def _graph(resolver: Any, composer: Any, evidence: Any = None) -> AskGraph:
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=evidence or _Evidence(),
        competition=FakeCompetitionTool(UNUSED_COMPETITION),
        commute=FakeCommuteTool(CommuteResult("정부세종청사", ())),
        settings=FAST,
        data_version=FakeDataVersionTool(AS_OF),
        composer=composer,
        resolver=resolver,
    )


def _not_indexed(candidate: NoticeCandidate) -> NoticeReference:
    return NoticeReference(NoticeReferenceStatus.NOT_INDEXED, (candidate,), search_text="분양권")


def _checklist(result: Any) -> NoticeChecklistCard:
    return next(c for c in result.cards if isinstance(c, NoticeChecklistCard))


async def test_graph_uses_the_resolver_window_for_the_not_indexed_message() -> None:
    result = await _graph(_WindowResolver(_not_indexed(OLD), WINDOW), _RecordingComposer()).run(
        "한신더휴 조치원 분양권 있으면 집 있는 걸로 쳐요?"
    )
    message = _checklist(result).message or ""
    assert "최근 1년(2025.12.05 ~ 2026.12.04)" in message and "앞선 공고" in message
    assert result.answer is not None and "데이터에 없습니다" in result.answer.sentences[0].text


@pytest.mark.parametrize(
    "resolver",
    [
        _Resolver(_not_indexed(OLD)),  # 선택 메서드 없음
        _WindowResolver(_not_indexed(OLD), fail=True),  # 실패
        _WindowResolver(_not_indexed(OLD), window=("2025-12-05", "2026-12-04")),  # 날짜 아님
        _WindowResolver(_not_indexed(OLD), window=(WINDOW[1], WINDOW[0])),  # 순서가 거꾸로
    ],
)
async def test_graph_without_a_usable_window_keeps_the_catalog_wording(resolver: Any) -> None:
    result = await _graph(resolver, _RecordingComposer()).run("한신더휴 조치원 분양권 있으면?")
    message = _checklist(result).message or ""
    assert "청약홈 모집공고 목록에는 있지만 이 서비스 데이터에 없습니다" in message
    assert "최근" not in message


async def test_graph_answers_scope_only_questions_without_the_llm() -> None:
    composer = _RecordingComposer()
    result = await _graph(_WindowResolver(_not_indexed(UNPUBLISHED), WINDOW), composer).run(Q069)
    assert composer.inputs == []
    answer = result.answer
    assert answer is not None and answer.reason == SCOPE_ONLY_REASON
    assert answer.sentences[0].text.startswith("관리비 금액은 청약 공고가 다루지 않는 정보라")
    assert "수집·검증하지 못했습니다" in answer.sentences[1].text
    assert not [c for c in result.tools_called if c.tool == TOOL_ANSWER]


async def test_llm_skip_path_keeps_the_asked_leads() -> None:
    resolver = _Resolver(NoticeReference())
    with llm_skipped("daily_budget"):
        scope = await _graph(resolver, _RecordingComposer()).run("집값 오를까요?")
        gap = await _graph(resolver, _RecordingComposer()).run("디딤돌 대출 금리 알려 주세요")
    assert scope.answer is not None and scope.answer.reason == "daily_budget"
    assert scope.answer.sentences[0].text.startswith("집값 전망·투자 가치는 청약 공고가 다루지")
    assert gap.answer is not None and gap.answer.reason == "daily_budget"
    first = gap.answer.sentences[0]
    assert "찾지 못했습니다" in first.text
    cited = next(s for s in gap.answer.citations if s.id == first.citations[0])
    assert cited.title == GAP_CHECK_TITLE


@pytest.mark.parametrize(
    "question",
    [
        "전세가 만료되는데 신혼부부 특별공급 신청할 수 있나요?",
        "월세가 부담돼서 청약하려는데 세종 공고 있나요?",
        "집값이 올라서 걱정인데 세종 신혼부부 특공 자격 알려줘",
    ],
)
async def test_in_scope_questions_with_rent_or_price_words_reach_the_llm(question: str) -> None:
    # 리뷰 재현: 예전에는 범위 밖 패턴이 조사 '가'·과거형을 잡아 LLM 없이 '제공하지 않습니다'만 냈다
    composer = _RecordingComposer()
    result = await _graph(_Resolver(NoticeReference()), composer).run(question)
    assert len(composer.inputs) == 1
    assert composer.inputs[0].asked_out_of_scope == ()
    answer = result.answer
    assert answer is not None and answer.reason != SCOPE_ONLY_REASON
    assert "제공하지 않습니다" not in answer.text


async def test_out_of_scope_topic_with_a_supply_type_still_reaches_the_llm() -> None:
    # 공급 유형을 함께 말한 질문은 범위 밖 문장을 덧붙이되 LLM과 근거 검색을 건너뛰지 않는다
    composer = _RecordingComposer()
    result = await _graph(_Resolver(NoticeReference()), composer).run(
        "세종 신혼부부 특별공급 단지 학군 어때요?"
    )
    assert len(composer.inputs) == 1
    sent = composer.inputs[0]
    assert sent.asked_out_of_scope == ("학군",) and not sent.scope_only
    assert result.answer is not None and result.answer.reason != SCOPE_ONLY_REASON


@pytest.mark.parametrize(
    ("question", "topic"),
    [
        ("관리비 얼마인지 궁금한데 아니라면 예치금이라도 알려줘", "관리비 금액"),  # 조건 '아니라면'
        ("급매 시세 얼마예요?", "시세·실거래가"),
        ("세종 집값 떨어지겠죠?", "집값 전망·투자 가치"),
        ("집값 오르겠네요?", "집값 전망·투자 가치"),
        # 부정어가 다른 명사에 붙었거나 문장 경계 너머에 있다 (재검토 재현)
        ("관리비 얼마 나와요? 예치금 말고요", "관리비 금액"),
        ("실거래가 얼마인지 알려주세요, 분양가 말고요", "시세·실거래가"),
        ("월세 얼마 받을 수 있어요? 전세 말고", "전월세 시세"),
        ("주변 시세 알려줘 분양가 말고", "시세·실거래가"),
        ("관리비가 얼마인지 궁금한데 공고 말고 어디서 보나요?", "관리비 금액"),
        ("학군 정보는 공고 말고 어디서 알 수 있나요?", "학군"),
        ("학군 어떤지 궁금해요, 통근은 상관없어요", "학군"),
        ("투자 가치 있나요? 실거주 목적 아니고요", "집값 전망·투자 가치"),
        ("학군 좋은 곳 아니에요?", "학군"),
    ],
)
def test_asking_forms_near_the_dismissal_words_are_still_picked(question: str, topic: str) -> None:
    assert topic in asked_out_of_scope(question)


def test_rent_price_is_one_topic() -> None:
    assert asked_out_of_scope("전세 시세 궁금해요 매매 말고") == ("전월세 시세",)
    assert asked_out_of_scope("월세시세 알려 주세요") == ("전월세 시세",)
    assert asked_out_of_scope("주변 매매 시세 알려 주세요") == ("시세·실거래가",)


@pytest.mark.parametrize(
    "question",
    [
        # 범위 밖 낱말을 범위 안 요청과 함께 쓴 질문 (재검토 재현). 범위 밖 판정은 정규식이라
        # 범위 안 질문을 잘못 잡을 수 있다: 답할 근거가 있으면 늘 LLM이 나머지에 답한다.
        "학군 좋은 세종 아파트 공고 있나요?",
        "집값 전망 궁금하고 세종 공고도 알려줘",
        "집값 오를까요? 세종 공고 있나요?",
    ],
)
async def test_scope_only_with_evidence_still_calls_the_llm(question: str) -> None:
    composer = _RecordingComposer()
    result = await _graph(_Resolver(NoticeReference()), composer).run(question)
    assert len(composer.inputs) == 1
    sent = composer.inputs[0]
    assert sent.asked_out_of_scope and sent.has_evidence
    asked = json.loads(sent.prompt_payload())["asked"]
    assert asked["out_of_scope_first"] is sent.scope_only
    answer = result.answer
    assert answer is not None and answer.reason == "test"  # LLM 실패 → 일반 대체 답변
    _assert_fallback_keeps_the_evidence(answer, sent)


def _assert_fallback_keeps_the_evidence(answer: Any, answer_input: Any) -> None:
    """근거가 있는 대체 답변은 공고 근거 줄을 싣고, 범위 밖 줄은 제자리에 있으며 자기 검사를
    통과한다(거절 한 줄로 끝나지 않는다)."""
    notice_ids = {s.id for s in answer_input.sources if s.kind == "notice"}
    assert any(set(x.citations) & notice_ids for x in answer.sentences)
    assert "제공하지 않습니다" in answer.text
    assert validate_draft(_as_draft(answer), answer_input) == []


@pytest.mark.parametrize(
    "question",
    [
        "학군 좋은 세종 아파트 공고 있나요?",
        "집값 전망은 모르겠고 세종 공고 일정 알려줘",
        "관리비 아깝지 않은 세종 신축 공고",
    ],
)
async def test_notice_requests_are_not_scope_only(question: str) -> None:
    # 공고 자체를 찾는 요청이 있으면 범위 안 답이 먼저고 범위 밖 문장은 그 뒤다
    composer = _RecordingComposer()
    await _graph(_Resolver(NoticeReference()), composer).run(question)
    sent = composer.inputs[0]
    assert sent.asked_out_of_scope and not sent.scope_only


@pytest.mark.parametrize("question", ["학군 어때요?", "집값 오를까요?"])
async def test_llm_skip_with_evidence_keeps_the_evidence_lines(question: str) -> None:
    # 하루 한도 등으로 LLM을 건너뛰어도 근거가 있으면 거절 한 줄로 끝내지 않는다
    with llm_skipped("daily_budget"):
        result = await _graph(_Resolver(NoticeReference()), _RecordingComposer()).run(question)
    answer = result.answer
    assert answer is not None and answer.reason == "daily_budget"
    assert answer.sentences[0].text.endswith("제공하지 않습니다.")
    notice_cited = {c.id for c in answer.citations if c.kind == "notice"}
    assert any(set(x.citations) & notice_cited for x in answer.sentences)


async def test_compose_answer_calls_the_llm_for_scope_only_input_with_notice_evidence() -> None:
    focus = AnswerFocus(asked_gap_topics=("학군",), scope_only=True)
    card = NoticeChecklistCard(
        status=CardStatus.OK,
        evidence=[_plain("세종 공고 신청 일정은 2026.12.10입니다.")],
    )
    ai = with_asked(build_answer_input([card], AS_OF), focus)
    assert ai.scope_only and ai.has_evidence
    composer = _RecordingComposer()
    answer = await compose_answer(composer, ai, timeout_s=1.0)
    assert len(composer.inputs) == 1
    # LLM이 실패하면 대체 답변은 범위 밖 문장으로 시작하고, 공고 근거 줄도 싣는다
    assert answer.sentences[0].text.startswith("학군은 청약 공고가 다루지 않는 정보라")
    _assert_fallback_keeps_the_evidence(answer, ai)
