"""그래프의 답변 단계와 스트리밍 (AskGraph.stream / run + 답변 생성기).

- 이벤트 순서: 조건 → 카드(분기마다) → 카드 완료 → 답변 토막 → 최종 답변 → 완료
- 부분 실패: 답변이 실패·시간 초과·과부하여도 카드와 응답 상태는 그대로
- 취소: 소비자가 중간에 멈추면 답변 생성(LLM 스트림)까지 취소된다
- 사용량: 도구 스레드에서 기록한 사용량도 요청 단위 집계(collect_usage)에 들어간다
"""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import aclosing
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    AnswerDraft,
    AnswerFocus,
    AnswerInput,
    DraftDelta,
    DraftDone,
    period_check_id,
    validate_draft,
)
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import (
    FakeCommuteTool,
    FakeCompetitionTool,
    FakeDataVersionTool,
    FakeEvidenceTool,
)
from housing_rag.agent.graph import (
    TOOL_ANSWER,
    AgentSettings,
    AnswerDeltaEvent,
    AnswerFinalEvent,
    AskGraph,
    CardEvent,
    CardsDoneEvent,
    ConditionsEvent,
    DoneEvent,
)
from housing_rag.domain import (
    CardStatus,
    Citation,
    CommuteOption,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    NoticeCounts,
    QueryConditions,
)
from housing_rag.llm.usage import PriceTable, UsageMeter, collect_usage

QUESTION = "세종 신혼부부 특별공급 배우자 육아휴직 소득 증빙 경쟁률 비교, 직장은 정부세종청사 근처"

CITATION = Citation(
    "N-1",
    "N-1-corr1",
    2,
    7,
    "Ⅲ-2",
    "신혼부부 특별공급 신청자격",
    valid_from_version=2,
    document_kind=DocumentKind.CORRECTION,
)
COMPETITION = CompetitionResult(
    regions=("세종",),
    expansion_reason=None,
    included_notice_ids=("N-1",),
    total_supply=40,
    total_applicants=200,
    aggregate_ratio=5.0,
    per_notice_ratios={"N-1": 5.0},
    exclusions=(),
    sample_size=1,
    per_notice_counts={"N-1": NoticeCounts(40, 200)},
    as_of=date(2026, 11, 30),
)
COMMUTE = CommuteResult(
    "정부세종청사", (CommuteOption("C-1", "B1", "상행", "S-1", "S-9", 1, 9, "route"),)
)
FAST = AgentSettings(
    tool_timeout_s=0.3, extractor_timeout_s=0.3, request_budget_s=3.0, answer_timeout_s=1.0
)

DRAFT = {
    "sentences": [
        {
            "section": "요약",
            "text": "공고 N-1의 7쪽 Ⅲ-2 항목을 정정공고 v2 문구 기준으로 확인하세요.",
            "citations": [1],
        },
        # 통근도 물었다 → 다른 첫머리 바로 다음 문장에 통근 결과 (missing_commute_lead)
        {
            "section": "요약",
            "text": "단지 C-1에서 노선 B1로 정부세종청사까지 갈아타지 않고 갈 수 있습니다.",
            "citations": [5],
        },
        {"section": "경쟁률", "text": "세종 종합 경쟁률은 5.00대 1입니다.", "citations": [3]},
    ],
    "missing_info": [],
}


class FakeComposer:
    def __init__(
        self,
        draft: dict[str, Any] = DRAFT,
        *,
        error: Exception | None = None,
        block: bool = False,
        hold: asyncio.Event | None = None,
    ) -> None:
        self.raw = json.dumps(draft, ensure_ascii=False)
        self.error = error
        self.block = block
        self.hold = hold
        self.inputs: list[AnswerInput] = []
        self.cancelled = asyncio.Event()

    async def stream(self, answer_input: AnswerInput):  # noqa: ANN201
        self.inputs.append(answer_input)
        try:
            if self.hold is not None:
                await self.hold.wait()
            if self.error is not None:
                raise self.error
            for i in range(0, len(self.raw), 8):
                yield DraftDelta(self.raw[i : i + 8])
                await asyncio.sleep(0)
                if self.block and i > 16:
                    await asyncio.Event().wait()
            yield DraftDone("completed", text=self.raw, model="fake")
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


def graph(composer: Any = None, settings: AgentSettings = FAST, **tools: Any) -> AskGraph:
    return AskGraph(
        extractor=tools.get("extractor", RuleBasedExtractor()),
        evidence=tools.get("evidence", FakeEvidenceTool(default=[CITATION])),
        competition=FakeCompetitionTool(COMPETITION),
        commute=tools.get("commute", FakeCommuteTool(COMMUTE)),
        settings=settings,
        data_version=FakeDataVersionTool(date(2026, 12, 1)),
        composer=composer,
    )


async def events_of(g: AskGraph) -> list[Any]:
    return [e async for e in g.stream(QUESTION)]


async def test_stream_event_order_and_cards_match_result() -> None:
    events = await events_of(graph(FakeComposer()))
    kinds = [type(e).__name__ for e in events]

    assert kinds[0] == "ConditionsEvent"
    done_at = kinds.index("CardsDoneEvent")
    assert set(kinds[1:done_at]) == {"CardEvent"} and done_at == 4  # 카드 3장이 먼저
    first_delta = kinds.index("AnswerDeltaEvent")
    final_at = kinds.index("AnswerFinalEvent")
    assert done_at < first_delta < final_at
    assert set(kinds[first_delta:final_at]) == {"AnswerDeltaEvent"}
    assert kinds[final_at + 1 :] == ["DoneEvent"]

    result = events[-1].result
    streamed = {e.card.kind: e.card for e in events if isinstance(e, CardEvent)}
    assert streamed == {c.kind: c for c in result.cards}  # 미리 보낸 카드 = 최종 카드
    assert result.answer is not None and result.answer.source == "llm"
    draft = "".join(e.text for e in events if isinstance(e, AnswerDeltaEvent))
    assert result.answer.text.startswith(draft)
    t = result.timings
    assert t.first_card_ms <= t.cards_ms <= t.first_token_ms <= t.total_ms
    assert t.answer_ms is not None
    answer_call = [c for c in result.tools_called if c.tool == TOOL_ANSWER]
    assert len(answer_call) == 1 and answer_call[0].ok


async def test_cards_stream_before_slow_branch_finishes() -> None:
    gate = threading.Event()
    slow_commute = FakeCommuteTool(COMMUTE, block=gate, max_block_s=2.0)
    g = graph(None, commute=slow_commute)
    seen: list[str] = []
    async with aclosing(g.stream(QUESTION)) as events:
        async for e in events:
            if isinstance(e, CardEvent):
                seen.append(e.card.kind)
                if len(seen) == 2:
                    assert "commute" not in seen  # 통근이 멈춰 있어도 다른 카드는 먼저 나온다
                    gate.set()
    assert seen[-1] == "commute"


async def test_composer_receives_validated_cards_not_question() -> None:
    composer = FakeComposer()
    await graph(composer).run(QUESTION)
    (answer_input,) = composer.inputs
    assert QUESTION not in answer_input.prompt_payload()
    assert "육아휴직" not in json.dumps([s.text for s in answer_input.sources], ensure_ascii=False)
    assert answer_input.sources[0].notice_id == "N-1"


async def test_answer_failure_keeps_cards() -> None:
    baseline = await graph(None).run(QUESTION)
    result = await graph(FakeComposer(error=RuntimeError("llm down"))).run(QUESTION)

    assert result.status == baseline.status == "ok"
    assert [c.model_dump() for c in result.cards] == [c.model_dump() for c in baseline.cards]
    assert result.answer is not None and result.answer.source == "fallback"
    assert result.answer.reason == "error:RuntimeError"
    call = next(c for c in result.tools_called if c.tool == TOOL_ANSWER)
    assert (call.ok, call.error_type) == (False, "error")


async def test_answer_timeout_falls_back_and_cancels_llm() -> None:
    composer = FakeComposer(block=True)
    settings = AgentSettings(
        tool_timeout_s=0.3, extractor_timeout_s=0.3, request_budget_s=3.0, answer_timeout_s=0.1
    )
    result = await graph(composer, settings).run(QUESTION)
    assert result.answer is not None and result.answer.reason == "timeout"
    assert composer.cancelled.is_set()
    assert all(c.status is CardStatus.OK for c in result.cards)


async def test_answer_bulkhead_rejects_when_full() -> None:
    hold = asyncio.Event()
    settings = AgentSettings(
        tool_timeout_s=0.3,
        extractor_timeout_s=0.3,
        request_budget_s=3.0,
        answer_timeout_s=2.0,
        answer_max_concurrency=1,
    )
    composer = FakeComposer(hold=hold)
    g = graph(composer, settings)
    first = asyncio.create_task(g.run(QUESTION))
    while not composer.inputs:  # 첫 요청이 격벽 자리를 잡을 때까지
        await asyncio.sleep(0.01)
    second = await g.run(QUESTION)
    hold.set()
    first_result = await first

    assert second.answer is not None and second.answer.reason == "overloaded"
    assert first_result.answer is not None and first_result.answer.source == "llm"
    assert g.answer_bulkhead.in_flight == 0


async def test_consumer_stop_cancels_answer_generation() -> None:
    composer = FakeComposer(block=True)
    g = graph(composer)
    async with aclosing(g.stream(QUESTION)) as events:
        async for e in events:
            if isinstance(e, AnswerDeltaEvent):
                break  # 클라이언트가 끊긴 것과 같다
    await asyncio.wait_for(composer.cancelled.wait(), 1.0)
    assert g.answer_bulkhead.in_flight == 0


async def test_without_composer_no_answer_events() -> None:
    events = await events_of(graph(None))
    assert not any(isinstance(e, AnswerDeltaEvent | AnswerFinalEvent) for e in events)
    assert isinstance(events[-1], DoneEvent) and events[-1].result.answer is None
    assert isinstance(events[0], ConditionsEvent)
    assert sum(isinstance(e, CardsDoneEvent) for e in events) == 1


async def test_no_sources_skips_llm_and_records_nothing() -> None:
    composer = FakeComposer()
    result = await graph(composer, evidence=FakeEvidenceTool(default=[])).run("세종 공고")
    assert composer.inputs == []
    assert result.answer is not None and result.answer.reason == "no_sources"
    assert not any(c.tool == TOOL_ANSWER for c in result.tools_called)


class MeteredExtractor:
    """도구 스레드(격벽)에서 사용량을 기록하는 추출기 (OpenAIExtractor와 같은 위치)."""

    def __init__(self, meter: UsageMeter) -> None:
        self.meter = meter
        self.thread: str | None = None

    def extract(self, question: str) -> QueryConditions:
        self.thread = threading.current_thread().name
        self.meter.record(
            provider="openai", model="gpt-6.2-sol", operation="extract", input_tokens=100
        )
        return RuleBasedExtractor().extract(question)


async def test_usage_recorded_in_tool_threads_reaches_request_collector() -> None:
    meter = UsageMeter(PriceTable.load())
    extractor = MeteredExtractor(meter)
    with collect_usage() as records:
        await graph(None, extractor=extractor).run(QUESTION)
    assert extractor.thread is not None and extractor.thread.startswith("tool-")
    assert [(r.operation, r.input_tokens) for r in records] == [("extract", 100)]
    # 다른 요청(컨텍스트 밖)의 기록은 섞이지 않는다
    with collect_usage() as other:
        pass
    assert other == []


def test_answer_settings_are_validated() -> None:
    with pytest.raises(ValueError):
        AgentSettings(answer_timeout_s=0)
    with pytest.raises(ValueError):
        AgentSettings(answer_max_concurrency=0)


async def test_extractor_or_raise_contract_is_used() -> None:
    """LLM 추출기의 대체(extract_or_raise 예외)는 tools_called에 남고 규칙 기반으로 진행한다."""
    from housing_rag.agent.conditions import ExtractionOutcome, ExtractorTimeout

    class FallingBack:
        def extract(self, question: str) -> QueryConditions:  # pragma: no cover - 안 불린다
            raise AssertionError("extract_or_raise가 있으면 그것을 불러야 한다")

        def extract_or_raise(self, question: str) -> QueryConditions:
            conditions = RuleBasedExtractor().extract(question)
            raise ExtractorTimeout(conditions, ExtractionOutcome("fallback", "timeout"))

    result = await graph(None, extractor=FallingBack()).run(QUESTION)
    call = result.tools_called[0]
    assert (call.tool, call.ok, call.error_type) == (
        "condition_extractor",
        False,
        "ExtractorTimeout",
    )
    assert result.conditions.region == "세종"


# --- LLM 입력 근거 줄이기 (answer.trim_prompt_sources) --------------------------


async def test_competition_question_sends_trimmed_sources_but_answer_keeps_all() -> None:
    composer = FakeComposer()
    result = await graph(composer).run("세종 신혼부부 특별공급 경쟁률 알려줘")
    (seen,) = composer.inputs
    assert result.answer is not None
    every = {c.id for c in result.answer.citations}
    per_notice = {c.id for c in result.answer.citations if c.kind == "competition" and c.notice_id}
    assert per_notice and per_notice <= every  # 화면 인용 칩은 그대로
    assert per_notice.isdisjoint(seen.source_ids)  # LLM에는 공고별 경쟁률 줄이 가지 않는다
    sent = {s["id"] for s in json.loads(seen.prompt_payload())["sources"]}
    assert sent == seen.source_ids


async def test_prompt_trim_can_be_turned_off() -> None:
    composer = FakeComposer()
    settings = AgentSettings(
        tool_timeout_s=0.3,
        extractor_timeout_s=0.3,
        request_budget_s=3.0,
        answer_timeout_s=1.0,
        answer_prompt_trim=False,
    )
    result = await graph(composer, settings).run("세종 신혼부부 특별공급 경쟁률 알려줘")
    (seen,) = composer.inputs
    assert result.answer is not None
    assert seen.source_ids == {c.id for c in result.answer.citations}


def test_answer_focus_reads_conditions_and_correction_words() -> None:
    from housing_rag.agent.graph import answer_focus

    plain = QueryConditions(region="세종", wants_competition=True)
    assert answer_focus("세종 경쟁률", plain) == AnswerFocus(wants_competition=True)
    household = QueryConditions(household_situations=("맞벌이",))
    focus = answer_focus("정정공고로 바뀐 소득 기준 있어?", household)
    # 공고를 정하지 않은 소득 질문: 소득 금액표 조각은 LLM 입력에서 뺀다
    assert focus == AnswerFocus(
        wants_correction=True,
        has_household=True,
        income_table_withheld=True,
        asks_notice_content=True,  # '공고'·'소득' 낱말
    )


def test_answer_focus_puts_commute_first_only_for_commute_questions() -> None:
    from housing_rag.agent.graph import answer_focus

    extractor = RuleBasedExtractor()
    # n015 꼴: 통근만 물음 → 첫 문장이 통근 후보
    question = "정부세종청사로 출퇴근하기 좋은 세종 단지 알려줘"
    conditions = extractor.extract(question)
    assert conditions.wants_commute
    focus = answer_focus(question, conditions)
    assert focus.wants_commute and focus.commute_first and not focus.has_supply_types

    # 경쟁률을 섞으면 경쟁률이 먼저(통근은 바로 뒤)
    mixed = replace(conditions, wants_competition=True)
    assert not answer_focus(question, mixed).commute_first
    assert answer_focus(question, mixed).wants_commute
    # 공고를 가리키면 그 공고 값이 먼저
    scoped = replace(conditions, notice_ids=("2026000573",))
    assert not answer_focus(question, scoped).commute_first
    # 공급 유형을 말하면 통근은 그대로 먼저지만 공고 근거는 줄이지 않는다(has_supply_types)
    typed = replace(conditions, supply_types=("신혼부부 특별공급",))
    typed_focus = answer_focus(question, typed)
    assert typed_focus.commute_first and typed_focus.has_supply_types
    # 통근을 묻지 않으면 둘 다 거짓
    assert not answer_focus("세종 경쟁률", QueryConditions(wants_competition=True)).wants_commute


async def test_commute_only_question_reaches_llm_with_commute_first_and_no_general_notices() -> (
    None
):
    composer = FakeComposer()
    await graph(composer).run("정부세종청사로 출퇴근하기 좋은 세종 단지 알려줘")
    (seen,) = composer.inputs
    payload = json.loads(seen.prompt_payload())
    assert payload["asked"]["commute"] == "found" and payload["asked"]["commute_first"] is True
    # n015: 공고 근거는 정정공고 문구 근거까지 모두 빠진다(묻지 않은 공고 안내가 끼어들지 않게)
    assert not any(s["kind"] in {"notice", "correction"} for s in payload["sources"])
    assert not any(s.kind == "notice" for s in seen.sources)
    assert any(s.kind == "commute" for s in seen.sources)
    # 카드에 정정이 있어도 통근 후보만 인용한 답은 '정정' 표시 없이 통과한다
    assert seen.has_correction and seen.correction_label_if_cited
    assert (
        validate_draft(lead_lines_draft(seen.commute_lead_lines, seen.commute_lead_citations), seen)
        == []
    )


def lead_lines_draft(lines: tuple[str, ...], cites: tuple[tuple[int, ...], ...]) -> AnswerDraft:
    return AnswerDraft.model_validate(
        {
            "sentences": [
                {"section": "요약", "text": line, "citations": list(cites[n])}
                for n, line in enumerate(lines)
            ],
            "missing_info": [],
        }
    )


@pytest.mark.parametrize(
    "question",
    ["2021년 세종 신혼부부 특별공급 경쟁률 알려줘", "2027년 세종 생애최초 특별공급 경쟁률은?"],
)
async def test_competition_only_question_reaches_llm_without_notice_sources(question: str) -> None:
    """n012·n013: 경쟁률만 물은 질문은 공고 근거(정정 반영본 포함)를 LLM에 보내지 않는다.
    화면 인용 칩에는 그대로 있다."""
    composer = FakeComposer()
    result = await graph(composer).run(question)
    (seen,) = composer.inputs
    payload = json.loads(seen.prompt_payload())
    assert not any(s["kind"] in {"notice", "correction"} for s in payload["sources"])
    assert seen.competition_lead is not None and seen.competition_lead in seen.source_ids
    assert result.answer is not None
    assert any(c.kind == "notice" for c in result.answer.citations)  # 화면 인용 칩은 그대로
    assert seen.has_correction and seen.correction_label_if_cited
    assert "note" not in payload  # 정정 이력 안내도 싣지 않는다
    lines = seen.competition_lead_lines
    cites = seen.competition_lead_citations
    period = period_check_id(seen)
    if period is not None:  # n013: 데이터 기간 밖 → 기간 안내가 첫 문장
        lines, cites = (seen.period_line, *lines), ((period,), *cites)
    # 경쟁률(과 기간 안내) 근거만으로 쓴 답은 정정 표시 없이 모든 검사를 통과한다
    assert validate_draft(lead_lines_draft(lines, cites), seen) == []


async def test_competition_with_notice_request_keeps_notice_sources() -> None:
    """경쟁률 + 공고 찾기 요청은 섞인 질문: 공고 근거(정정 반영본)를 LLM에 그대로 보낸다."""
    composer = FakeComposer()
    await graph(composer).run("세종 신혼부부 공고랑 경쟁률 알려줘")
    (seen,) = composer.inputs
    assert any(s.kind == "notice" for s in seen.sources)
    assert not seen.correction_label_if_cited


# 경쟁률·통근에 공고 조항(자격·요건·서류·신청 방법·당첨자 선정·예비입주자)을 섞은 질문. 공고를
# 정하지 않은 질문의 공고 근거 검색어가 '… 신청 자격 확인 사항'이라 그 근거가 질문 뒷부분의 답이다.
NOTICE_DETAIL_QUESTIONS = (
    "세종 생애최초 경쟁률이랑 자격 조건",
    "세종 신혼부부 경쟁률이랑 신청 자격",
    "세종 신혼부부 특공 경쟁률하고 필요 서류",
    "세종 경쟁률 알려주고 신청 방법도",
    "세종 경쟁률하고 예비입주자 비율",
    "세종 신혼부부 경쟁률 높아? 신청하려면 서류 뭐 필요해?",
    "세종 다자녀 경쟁률과 신청 요건 알려줘",
    "세종 신혼부부 경쟁률이랑 당첨자 선정 방법",
    "세종 생애최초 경쟁률이랑 추첨 방식",
)


@pytest.mark.parametrize("question", NOTICE_DETAIL_QUESTIONS)
def test_answer_focus_marks_notice_detail_questions(question: str) -> None:
    from housing_rag.agent.graph import answer_focus

    conditions = RuleBasedExtractor().extract(question)
    focus = answer_focus(question, conditions)
    assert focus.wants_competition and focus.asks_notice_content


@pytest.mark.parametrize(
    "question",
    [
        "2021년 세종 신혼부부 특별공급 경쟁률 알려줘",  # n012
        "2027년 세종 생애최초 특별공급 경쟁률은?",  # n013
        "세종 신혼부부 특공 경쟁률 어때?",  # n004
        "세종이랑 대전 신혼부부 특별공급 경쟁률 비교해줘",  # n010
        "정부세종청사로 출퇴근하기 좋은 세종 단지 알려줘",  # n015
        "대전역으로 통근하기 편한 세종 단지 있어?",  # n017
    ],
)
def test_answer_focus_plain_competition_and_commute_questions_ask_no_notice_content(
    question: str,
) -> None:
    from housing_rag.agent.graph import answer_focus

    conditions = RuleBasedExtractor().extract(question)
    assert not answer_focus(question, conditions).asks_notice_content


@pytest.mark.parametrize(
    "question",
    [
        "세종 생애최초 경쟁률이랑 자격 조건",
        "세종 신혼부부 특공 경쟁률하고 필요 서류",
        "세종 경쟁률 알려주고 신청 방법도",
        "정부세종청사로 출퇴근하기 좋은 세종 단지랑 제출 서류도 알려줘",
    ],
)
async def test_notice_detail_questions_keep_notice_sources_for_llm(question: str) -> None:
    """경쟁률·통근 + 공고 조항은 섞인 질문: 공고 근거를 LLM에 보내고 정정 표시는 전체 기준이다."""
    composer = FakeComposer()
    await graph(composer).run(question)
    (seen,) = composer.inputs
    assert any(s.kind == "notice" for s in seen.sources)
    assert not seen.correction_label_if_cited


def test_agent_settings_answer_defaults_fit_function_limit() -> None:
    from housing_rag.agent.guard import DEFAULT_GUARD_TIMEOUT_S

    s = AgentSettings()
    # 최악 경로: 요청 예산 + 답변 생성 + 판정 검사(기본 GUARD_TIMEOUT_S) ≤ vercel maxDuration
    assert s.request_budget_s + s.answer_timeout_s + DEFAULT_GUARD_TIMEOUT_S <= 30
    assert s.answer_prompt_trim and s.answer_competition_notice_limit == 2
    with pytest.raises(ValueError):
        AgentSettings(answer_competition_notice_limit=-1)
