"""질문이 말한 연도·기간이 데이터 기간 밖일 때의 첫 문장 (n013·n014, 규칙 14).

- 질문이 조회 기간으로 연도·기간을 말했고(조건 추출과 규칙 재해석이 같다) 그 기간이 데이터 기간과
  겹치지 않으면 '데이터 기간 안내' 근거를 싣고 첫 문장이 그것을 밝힌다(missing_period_lead).
- 빠졌으면 대체 답변으로 버리지 않고 근거 글의 문장을 맨 앞에 넣는다(repair_period_lead).
- 기간 안 연도, 가구 사정·입주 같은 다른 일의 연도, 공고를 정한 질문, 지난 기간의 경쟁률
  질문에는 걸지 않는다(음성 표).
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    ANSWER_INSTRUCTIONS,
    FALLBACK_DATA_WINDOW_MONTHS,
    GAP_CHECK_TITLE,
    PERIOD_CHECK_TITLE,
    AnswerDraft,
    AnswerFocus,
    AnswerInput,
    DraftDone,
    build_answer_input,
    commute_window,
    compose_answer,
    fallback_answer,
    fallback_data_window,
    is_judgment,
    lead_offset,
    period_gap,
    period_label,
    repair_period_lead,
    scope_window,
    validate_draft,
    with_asked,
)
from housing_rag.agent.cards import EvidenceItem, NoticeChecklistCard
from housing_rag.agent.conditions import RuleBasedExtractor, asked_query_period
from housing_rag.agent.fakes import FakeCommuteTool, FakeCompetitionTool, FakeDataVersionTool
from housing_rag.agent.graph import AgentSettings, AskGraph, answer_focus
from housing_rag.deploy.retention import DEFAULT_WINDOW_MONTHS
from housing_rag.domain import (
    CardStatus,
    Citation,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    NoticeReference,
    QueryConditions,
)

AS_OF = date(2026, 12, 4)
WINDOW = (date(2025, 12, 5), date(2026, 12, 4))
EXTRACTOR = RuleBasedExtractor(today=lambda: AS_OF)
PAST_LINE = (
    "2019년 공고는 이 서비스의 데이터 기간인 최근 1년(2025.12.05 ~ 2026.12.04) 밖이라 데이터에 "
    "없고, 원문 근거로 답할 수 없습니다."
)
FUTURE_COMPETITION_LINE = "2027년 경쟁률 기록은 아직 데이터에 없습니다(데이터는 2026.12.04까지)."

NOTICE = EvidenceItem(
    topic="공고 근거",
    notice_id="2026000573",
    document_id="applyhome-2026000573-1",
    notice_version=1,
    page=1,
    page_label="1쪽",
    item_no="1-■4",
    quote="신청자격은 당첨자를 대상으로 전산조회, 제출서류 등을 통해 사업주체에서 확인합니다.",
    valid_from_version=1,
    document_kind=DocumentKind.ORIGINAL,
    applied_version_label="원공고 문구, 현재 게시 버전 v1 기준",
)


def _focus(question: str, **kw: Any) -> AnswerFocus:
    conditions = EXTRACTOR.extract(question)
    if kw:
        conditions = replace(conditions, **kw)
    return answer_focus(question, conditions, today=AS_OF)


def _input(question: str, *, window: tuple[date, date] | None = None, **kw: Any) -> AnswerInput:

    focus = replace(_focus(question, **kw), data_window=window)
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[NOTICE])
    return with_asked(build_answer_input([card], AS_OF), focus)


def _draft(*sentences: tuple[str, list[int]]) -> AnswerDraft:
    return AnswerDraft.model_validate(
        {
            "sentences": [
                {"section": "요약", "text": text, "citations": cites} for text, cites in sentences
            ],
            "missing_info": [],
        }
    )


def _period_id(ai: AnswerInput) -> int:
    return next(s.id for s in ai.sources if s.title == PERIOD_CHECK_TITLE)


def _notice_id(ai: AnswerInput) -> int:
    return next(s.id for s in ai.sources if s.kind == "notice")


# --- 언제 거는가 --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "kind", "line_part"),
    [
        ("2019년에 나온 세종 아파트 분양공고 청약 자격 알려줘", "past", PAST_LINE),
        ("2027년 세종 생애최초 특별공급 경쟁률은?", "future", FUTURE_COMPETITION_LINE),
        ("2027년부터 나오는 세종 공고 알려줘", "future", "2027.01.01 이후 공고는"),
        ("재작년 세종 분양공고 알려줘", "past", "2024년 공고는"),
        ("2024년 3월 세종 공고 일정", "past", "2024년 3월 공고는"),
        ("2019~2020년 세종 분양공고 알려줘", "past", "2019~2020년 공고는"),
    ],
)
def test_out_of_period_questions_get_a_period_source(
    question: str, kind: str, line_part: str
) -> None:
    ai = _input(question)
    assert ai.period_gap == kind
    assert line_part in ai.period_line
    source = next(s for s in ai.sources if s.title == PERIOD_CHECK_TITLE)
    assert source.kind == "data" and ai.period_line in source.text
    payload = json.loads(ai.prompt_payload())
    assert payload["asked"]["out_of_period"] == kind
    assert question not in ai.prompt_payload()


@pytest.mark.parametrize(
    ("question", "kw"),
    [
        # 기간 안 연도·상대 표현
        ("2026년 세종 공고 자격 알려줘", {}),
        ("올해 세종 분양공고 알려줘", {}),
        ("작년 세종 분양공고 알려줘", {}),  # 2025년은 2025.12.05부터 데이터 기간과 겹친다
        ("2025년 12월 세종 공고 알려줘", {}),
        ("2026년 하반기 세종 공고 알려줘", {}),
        # 지난 기간의 경쟁률: 경쟁률 기록은 공고 원문보다 오래전부터 있다(카드가 따로 밝힌다)
        ("2021년 세종 신혼부부 특별공급 경쟁률 알려줘", {}),
        ("2024년 세종 신혼부부 경쟁률", {}),
        # 연도가 다른 일(입주·가구 사정·전매)의 날짜
        ("입주가 2029년인 세종 공고 알려줘", {}),
        ("2019년에 집을 팔았는데 무주택 기준 알려줘", {}),
        ("2020년 통장 가입했는데 1순위 조건 알려줘", {}),
        ("2025년에 결혼했는데 신혼부부 특별공급 자격 알려줘", {}),
        ("2030년까지 전매제한이야?", {}),
        # 연도가 공고 안의 기준 연도·제도가 바뀐 해·연식이다 (조회 기간이 아니다)
        ("2024년 기준 도시근로자 월평균소득 금액표 보여줘", {}),
        ("2024년도 기준 소득표 보여줘", {}),
        ("2024년 도시근로자 월평균소득 금액이 얼마예요?", {}),
        ("2024년 개정된 특별공급 제도 알려줘", {}),
        ("2024년에 바뀐 특별공급 규칙 알려줘", {}),
        ("2019년식 차가 있는데 자산 기준에 들어가요?", {}),
        ("2023년형 자동차 가액도 자산에 넣나요?", {}),
        ("소득 기준 2024년 금액 알려줘", {}),
        # 생활 사건 연도: 같은 절에 공고 맥락의 말(공고·경쟁률·분양 일정)이 없다
        ("2019년에 이혼했는데 신혼부부 특공 돼요?", {}),
        ("2021년 부모님 집 상속받았는데 무주택인가요?", {}),
        ("2020년에 아버지가 돌아가셨는데 노부모 부양 특공 가능해요?", {}),
        ("2017년에 분양받은 집 처분했는데 재당첨 제한 있나요?", {}),
        ("2018년 증여받은 땅이 있는데 무주택인가요?", {}),
        ("2019년 재혼했는데 신혼부부 기간은 어떻게 세요?", {}),
        ("2019년에 이혼했는데 세종 신혼부부 공고 있어요?", {}),
        # 연도를 말하지 않았다
        ("세종 신혼부부 특별공급 자격 알려줘", {}),
        # 조건의 기간이 질문 글과 다르다(덮어쓴 조건): 확신이 없으면 걸지 않는다
        (
            "세종 분양공고 알려줘",
            {"period_from": date(2019, 1, 1), "period_to": date(2019, 12, 31)},
        ),
        # 공고를 정한 질문: 그 공고는 데이터에 있다
        ("2019년 세종 엘 수자인 L6 공고 자격", {"notice_ids": ("2026000570",)}),
        # 가구 조건을 말한 질문: 연도가 가구 사정의 날짜일 수 있다
        ("2019년 세종 공고 신혼부부 자격", {"household_situations": ("신혼부부",)}),
    ],
)
def test_no_period_source_for_in_range_or_unrelated_years(
    question: str, kw: dict[str, Any]
) -> None:
    ai = _input(question, **kw)
    assert ai.period_gap is None
    assert all(s.title != PERIOD_CHECK_TITLE for s in ai.sources)


def test_basis_years_do_not_hide_a_period_question_next_to_them() -> None:
    """기준 연도 말이 다른 연도 곁에만 있으면 조회 기간 연도는 그대로 읽는다."""
    assert _input("2019년에 나온 세종 아파트 분양공고 알려줘").period_gap == "past"
    assert _input("2019년 세종 분양공고 일정 알려줘").period_gap == "past"


def test_period_sentence_does_not_count_as_the_not_found_lead() -> None:
    """기간 밖 문장('… 데이터에 없고')은 GAP_LEAD에 걸려도, 물은 주제를 찾지 못했다는 문장을
    대신하지 않는다(missing_gap_lead)."""
    ai = _input("2019년 세종 공고 디딤돌 대출 금리 알려줘")
    assert ai.period_gap == "past" and ai.asked_uncovered
    period, notice = _period_id(ai), _notice_id(ai)
    gap = next(s.id for s in ai.sources if s.title == GAP_CHECK_TITLE)
    no_gap = _draft((PAST_LINE, [period]), ("참고로 1쪽 1-■4 항목을 확인하세요.", [notice]))
    assert "missing_gap_lead" in validate_draft(no_gap, ai)
    with_gap = _draft(
        (PAST_LINE, [period]),
        ("질문하신 대출 금리는 제공된 근거에서 찾지 못했습니다.", [gap]),
    )
    assert validate_draft(with_gap, ai) == []
    fb = fallback_answer(ai, "timeout")
    assert fb.sentences[0].text == PAST_LINE
    draft = AnswerDraft.model_validate(
        {"sentences": [s.model_dump() for s in fb.sentences], "missing_info": fb.missing_info}
    )
    assert validate_draft(draft, ai) == []


def test_fallback_window_matches_the_retention_window() -> None:
    """대체 데이터 기간(answer)과 공고 보관 기간(deploy.retention)은 같은 달 수다."""
    assert FALLBACK_DATA_WINDOW_MONTHS == DEFAULT_WINDOW_MONTHS


def test_indexed_window_from_the_resolver_decides_the_notice_period() -> None:
    question = "2025년 9월 세종 분양공고 알려줘"
    # 해석기 범위를 모르면 데이터 기준일 기준 최근 1년(2025.12.05부터) → 기간 밖
    assert _input(question).period_gap == "past"
    # 게시 공고가 2025.06부터 있으면 겹친다
    assert _input(question, window=(date(2025, 6, 1), AS_OF)).period_gap is None


def test_period_helpers() -> None:
    assert fallback_data_window(AS_OF) == WINDOW
    assert fallback_data_window(date(2024, 2, 29)) == (date(2023, 3, 1), date(2024, 2, 29))
    assert fallback_data_window(None) is None
    assert period_label(date(2019, 1, 1), date(2019, 12, 31)) == "2019년"
    assert period_label(date(2024, 2, 1), date(2024, 2, 29)) == "2024년 2월"
    assert period_label(date(2024, 3, 1), date(2024, 5, 31)) == "2024.03.01 ~ 2024.05.31"
    assert period_label(None, date(2024, 12, 31)) == "2024.12.31 이전"
    # 데이터 기간을 모르면 걸지 않는다
    assert period_gap((date(2019, 1, 1), date(2019, 12, 31)), None, None, competition=False) is None
    # 한쪽만 열린 기간은 닫힌 쪽으로만 본다
    assert period_gap((None, date(2026, 1, 31)), WINDOW, AS_OF, competition=False) is None
    assert period_gap((None, date(2025, 1, 31)), WINDOW, AS_OF, competition=False) is not None


def test_query_period_needs_the_extractor_and_the_rule_to_agree() -> None:
    q = "2019년에 나온 세종 아파트 분양공고"
    span = (date(2019, 1, 1), date(2019, 12, 31))
    assert asked_query_period(q, *span, AS_OF) == span
    assert asked_query_period(q, date(2019, 1, 1), None, AS_OF) is None
    assert asked_query_period(q, None, None, AS_OF) is None


@pytest.mark.parametrize("line", [PAST_LINE, FUTURE_COMPETITION_LINE])
def test_period_lines_are_not_eligibility_judgments(line: str) -> None:
    assert not is_judgment(line)


# --- 검증과 결정적 재작성 -------------------------------------------------------------------


def test_n014_draft_without_the_period_lead_is_repaired_not_discarded() -> None:
    ai = _input("2019년에 나온 세종 아파트 분양공고 청약 자격 알려줘")
    notice = _notice_id(ai)
    draft = _draft(
        ("공고 2026000573의 1쪽 1-■4 항목에서 신청 자격 확인 방법을 확인하세요.", [notice])
    )
    assert validate_draft(draft, ai) == ["missing_period_lead"]

    repaired = repair_period_lead(draft, ai)
    assert repaired.sentences[0].text == PAST_LINE
    assert repaired.sentences[0].citations == [_period_id(ai)]
    assert repaired.sentences[1:] == draft.sentences
    assert validate_draft(repaired, ai) == []


def test_period_sentence_written_later_is_moved_to_the_front() -> None:
    ai = _input("2019년에 나온 세종 아파트 분양공고 청약 자격 알려줘")
    notice, period = _notice_id(ai), _period_id(ai)
    draft = _draft(
        ("참고로 최근 공고 기준으로는 1쪽 1-■4 항목에서 신청 자격을 확인합니다.", [notice]),
        ("2019년 공고는 이 서비스의 데이터 기간 밖이라 원문 근거로 답할 수 없습니다.", [period]),
    )
    assert validate_draft(draft, ai) == ["missing_period_lead"]
    repaired = repair_period_lead(draft, ai)
    assert [s.text for s in repaired.sentences] == [
        draft.sentences[1].text,
        draft.sentences[0].text,
    ]
    assert validate_draft(repaired, ai) == []


def test_period_lead_must_cite_the_period_source() -> None:
    ai = _input("2019년에 나온 세종 아파트 분양공고 청약 자격 알려줘")
    uncited = _draft(("2019년 공고는 데이터 기간 밖입니다.", [_notice_id(ai)]))
    assert "missing_period_lead" in validate_draft(uncited, ai)


class _DraftComposer:
    def __init__(self, draft: AnswerDraft) -> None:
        self.raw = draft.model_dump_json()

    async def stream(self, answer_input: Any):  # noqa: ANN201
        yield DraftDone(status="completed", text=self.raw, model="fake")


async def test_compose_answer_keeps_the_llm_answer_after_adding_the_period_lead() -> None:
    ai = _input("2019년에 나온 세종 아파트 분양공고 청약 자격 알려줘")
    draft = _draft(
        ("참고로 최근 공고 기준으로는 1쪽 1-■4 항목에서 신청 자격을 확인합니다.", [_notice_id(ai)])
    )
    answer = await compose_answer(_DraftComposer(draft), ai, timeout_s=1.0)
    assert answer.source == "llm"
    assert answer.sentences[0].text == PAST_LINE


def test_fallback_answer_leads_with_the_period_line() -> None:
    ai = _input("2019년에 나온 세종 아파트 분양공고 청약 자격 알려줘")
    fb = fallback_answer(ai, "timeout")
    assert fb.sentences[0].text == PAST_LINE
    # 근거 글을 '기타'에 한 번 더 싣지 않는다
    assert sum(PAST_LINE in s.text for s in fb.sentences) == 1
    draft = AnswerDraft.model_validate(
        {"sentences": [s.model_dump() for s in fb.sentences], "missing_info": fb.missing_info}
    )
    assert validate_draft(draft, ai) == []


def test_other_first_sentence_rules_move_one_sentence_back() -> None:
    question = "2019년 세종 신혼부부 특별공급 공고 자격 될까요?"
    ai = _input(question)
    assert ai.asked_form == "eligibility" and ai.period_gap == "past"
    assert lead_offset(ai) == 1
    notice, period = _notice_id(ai), _period_id(ai)
    checklist = (
        "신혼부부 특별공급은 1쪽 1-■4 항목의 신청자격 확인 방법을 확인해야 합니다.",
        [notice],
    )
    ok = _draft((PAST_LINE, [period]), checklist)
    assert validate_draft(ok, ai) == []
    # 기간 문장만 빠졌다: 확인 항목 첫 문장 검사는 걸리지 않고, 재작성하면 통과한다
    only_checklist = _draft(checklist)
    assert validate_draft(only_checklist, ai) == ["missing_period_lead"]
    assert validate_draft(repair_period_lead(only_checklist, ai), ai) == []
    # 통근·범위 밖 문장 자리도 한 문장 뒤다
    plain = with_asked(build_answer_input([], AS_OF), AnswerFocus())
    assert commute_window(ai) == commute_window(plain) + 1
    assert scope_window(ai) == scope_window(plain) + 1


def test_commute_is_not_first_when_the_period_leads() -> None:

    focus = replace(_focus("2019년 세종 분양공고 알려줘"), wants_commute=True, commute_first=True)
    ai = with_asked(build_answer_input([], AS_OF), focus)
    assert ai.period_gap == "past" and ai.commute_asked and not ai.commute_first


def test_instructions_describe_the_period_rule() -> None:
    assert "14. 데이터 기간 밖." in ANSWER_INSTRUCTIONS
    rule = ANSWER_INSTRUCTIONS.split("14. 데이터 기간 밖.", 1)[1].split("\n", 1)[0]
    assert PERIOD_CHECK_TITLE in rule and "참고로 최근 공고 기준" in rule
    assert "규칙 14 > 13 > 12" in ANSWER_INSTRUCTIONS


# --- 그래프 (가짜 도구) ---------------------------------------------------------------------

FAST = AgentSettings(tool_timeout_s=0.3, extractor_timeout_s=0.3, request_budget_s=3.0)
EMPTY_COMPETITION = CompetitionResult(("세종",), None, (), 0, 0, None, {}, (), 0)


class _Evidence:
    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        return [
            Citation(
                "2026000573",
                "applyhome-2026000573-1",
                1,
                1,
                "1-■4",
                "신청자격은 당첨자를 대상으로 전산조회, 제출서류 등을 통해 확인합니다.",
                valid_from_version=1,
                document_kind=DocumentKind.ORIGINAL,
            )
        ]


class _Resolver:
    def __init__(self, window: tuple[date, date] | None) -> None:
        self.window = window
        self.window_calls = 0

    def resolve(self, question: str) -> NoticeReference:
        return NoticeReference()

    def indexed_window(self) -> tuple[date, date] | None:
        self.window_calls += 1
        return self.window


class _Recording:
    def __init__(self) -> None:
        self.inputs: list[AnswerInput] = []

    async def stream(self, answer_input: AnswerInput):  # noqa: ANN201
        self.inputs.append(answer_input)
        yield DraftDone(status="failed", reason="test")


def _graph(composer: _Recording, resolver: _Resolver) -> AskGraph:
    return AskGraph(
        extractor=EXTRACTOR,
        evidence=_Evidence(),
        competition=FakeCompetitionTool(EMPTY_COMPETITION),
        commute=FakeCommuteTool(CommuteResult("정부세종청사", ())),
        settings=FAST,
        data_version=FakeDataVersionTool(AS_OF),
        composer=composer,
        resolver=resolver,
    )


async def test_graph_n013_future_competition_leads_with_no_record_yet() -> None:
    composer, resolver = _Recording(), _Resolver(WINDOW)
    result = await _graph(composer, resolver).run("2027년 세종 생애최초 특별공급 경쟁률은?")
    sent = composer.inputs[0]
    assert sent.period_gap == "future" and sent.period_line == FUTURE_COMPETITION_LINE
    assert result.answer is not None and result.answer.sentences[0].text == FUTURE_COMPETITION_LINE


async def test_graph_n014_uses_the_resolver_window() -> None:
    composer, resolver = _Recording(), _Resolver(WINDOW)
    result = await _graph(composer, resolver).run(
        "2019년에 나온 세종 아파트 분양공고 청약 자격 알려줘"
    )
    assert resolver.window_calls == 1
    assert composer.inputs[0].period_line == PAST_LINE
    assert result.answer is not None and result.answer.sentences[0].text == PAST_LINE


async def test_graph_does_not_read_the_window_without_a_period() -> None:
    composer, resolver = _Recording(), _Resolver(WINDOW)
    await _graph(composer, resolver).run("세종 신혼부부 특별공급 자격 알려줘")
    assert resolver.window_calls == 0
    assert composer.inputs[0].period_gap is None
