"""LangGraph 흐름·부분 실패·검증 테스트. 도구는 모두 메모리 가짜 구현이다.

테스트 데이터(손으로 계산한 기대값)
- 경쟁률: N-SJ-1 공급 40·접수 200(200 ÷ 40 = 5.0), N-DJ-1 공급 60·접수 180(180 ÷ 60 = 3.0)
  → 총공급 40 + 60 = 100, 총접수 200 + 180 = 380, 종합 380 ÷ 100 = 3.8, 표본 2
- 통근: C-101 승차 3 < 하차 9 → 유효, C-102 승차 9 > 하차 4 → 역방향이라 제외
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
from dataclasses import replace
from datetime import date, datetime

import pytest

from housing_rag.agent.cards import CommuteCard, CompetitionCard, NoticeChecklistCard
from housing_rag.agent.conditions import (
    ExtractionOutcome,
    ExtractorTimeout,
    RuleBasedExtractor,
)
from housing_rag.agent.fakes import (
    FakeCommuteTool,
    FakeCompetitionTool,
    FakeDataVersionTool,
    FakeEvidenceTool,
)
from housing_rag.agent.graph import (
    COMMUTE as COMMUTE_BRANCH,
)
from housing_rag.agent.graph import (
    AgentSettings,
    AskGraph,
    RequestBudgetExceeded,
    is_valid_citation,
    is_valid_commute_option,
    overall_status,
    validate_competition,
)
from housing_rag.domain import (
    CardStatus,
    Citation,
    CommuteOption,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    Exclusion,
    NoticeCounts,
    QueryConditions,
    ToolNeedsInfo,
)

REPRESENTATIVE = (
    "세종에서 신혼부부 특별공급을 알아보고 있어. 배우자가 육아휴직 중인데 무엇을 확인해야 해? "
    "세종의 경쟁률 자료가 적으면 비슷한 지역도 비교해줘. 직장은 정부세종청사 근처야."
)

# 정정공고(버전 2)에서 바뀐 조항과, 원공고(버전 1) 문구가 그대로 유효한 두 쪽짜리 조항
GENERAL = Citation(
    "N-SJ-1",
    "N-SJ-1-corr1",
    2,
    7,
    "Ⅲ-2",
    "신혼부부 특별공급 신청자격",
    valid_from_version=2,
    document_kind=DocumentKind.CORRECTION,
)
INCOME = Citation(
    "N-SJ-1",
    "N-SJ-1-orig",
    2,
    12,
    "Ⅳ-1",
    "휴직자는 휴직 전 소득 증빙",
    end_page=13,
    valid_from_version=1,
    document_kind=DocumentKind.ORIGINAL,
)
NO_VERSION = Citation("N-SJ-1", "N-SJ-1-orig", 0, 3, "Ⅰ-1", "버전 없는 인용")

COMPETITION = CompetitionResult(
    regions=("세종", "대전"),
    expansion_reason="세종 비교 가능 공고가 1건이라 유사 지역 대전 포함",
    included_notice_ids=("N-SJ-1", "N-DJ-1"),
    total_supply=100,
    total_applicants=380,
    aggregate_ratio=3.8,
    per_notice_ratios={"N-SJ-1": 5.0, "N-DJ-1": 3.0},
    exclusions=(Exclusion("N-CJ-1", "집계 단위가 달라 제외"),),
    sample_size=2,
    per_notice_counts={"N-SJ-1": NoticeCounts(40, 200), "N-DJ-1": NoticeCounts(60, 180)},
    as_of=date(2026, 12, 1),
    notes=("부산은 지표 거리가 멀어 확장에서 뺐습니다.",),
)

VALID_OPTION = CommuteOption("C-101", "B1", "상행", "S-12", "S-20", 3, 9, "route")
REVERSED_OPTION = CommuteOption("C-102", "B1", "상행", "S-20", "S-08", 9, 4, "route")
# 정류소 순서 자료가 없어 좌표 거리만 쓴 후보 (분석 트랙: 노선·정류장 비우고 순번 0/0)
STRAIGHT_OPTION = CommuteOption("C-201", "", "", "", "", 0, 0, "straight_line", distance_m=1850.0)
COMMUTE = CommuteResult("정부세종청사", (VALID_OPTION,))

FAST = AgentSettings(tool_timeout_s=0.3, extractor_timeout_s=0.3, request_budget_s=3.0)


def make_graph(
    *,
    evidence: FakeEvidenceTool | None = None,
    competition: FakeCompetitionTool | None = None,
    commute: FakeCommuteTool | None = None,
    settings: AgentSettings = FAST,
    extractor=None,  # noqa: ANN001
) -> AskGraph:
    return AskGraph(
        extractor=extractor or RuleBasedExtractor(),
        evidence=evidence
        or FakeEvidenceTool(by_keyword={"소득 산정": [INCOME]}, default=[GENERAL]),
        competition=competition or FakeCompetitionTool(COMPETITION),
        commute=commute or FakeCommuteTool(COMMUTE),
        settings=settings,
    )


def by_kind(result) -> dict:  # noqa: ANN001
    return {card.kind: card for card in result.cards}


# --- 정상 흐름 ---------------------------------------------------------------


async def test_representative_question_produces_three_ok_cards() -> None:
    evidence = FakeEvidenceTool(by_keyword={"소득 산정": [INCOME]}, default=[GENERAL])
    result = await make_graph(evidence=evidence).run(REPRESENTATIVE)

    assert [c.kind for c in result.cards] == ["notice_checklist", "competition", "commute"]
    assert all(c.status is CardStatus.OK for c in result.cards)
    assert result.status == "ok"

    checklist: NoticeChecklistCard = by_kind(result)["notice_checklist"]
    assert [(e.notice_version, e.page) for e in checklist.evidence] == [(2, 7)]
    assert [(e.notice_version, e.page) for e in checklist.income_proof_evidence] == [(2, 12)]
    assert [(v.notice_id, v.notice_version) for v in checklist.applied_versions] == [("N-SJ-1", 2)]
    assert any(item.startswith("배우자 육아휴직:") for item in checklist.to_confirm)

    # 가구 상황 → 소득·증빙 검색이 한 번 더 나간다.
    assert len(evidence.queries) == 2
    assert any("배우자 육아휴직" in q and "소득" in q for q in evidence.queries)

    competition: CompetitionCard = by_kind(result)["competition"]
    assert (competition.total_supply, competition.total_applicants) == (100, 380)
    assert competition.aggregate_ratio == 3.8
    assert competition.sample_size == 2
    assert competition.expansion_reason
    assert [e.reason for e in competition.exclusions] == ["집계 단위가 달라 제외"]
    assert [
        (n.notice_id, n.supply_count, n.applicant_count, n.ratio)
        for n in competition.compared_notices
    ] == [("N-SJ-1", 40, 200, 5.0), ("N-DJ-1", 60, 180, 3.0)]
    assert competition.as_of == date(2026, 12, 1)
    assert competition.notes == ["부산은 지표 거리가 멀어 확장에서 뺐습니다."]
    # 범위(groups)가 없는 결과는 기존 모양 그대로 (범위별 카드는 test_cards_contracts.py)
    assert competition.groups == [] and competition.basis is None

    commute: CommuteCard = by_kind(result)["commute"]
    assert commute.destination == "정부세종청사"
    assert [(c.board_stop_id, c.alight_stop_id) for c in commute.candidates] == [("S-12", "S-20")]
    # 이름이 없는 후보(가짜 도구)는 ID로 요약한다 (이름이 있으면 이름: test_cards_contracts.py)
    assert [c.summary for c in commute.candidates] == [
        "노선 B1(상행) S-12 승차 → S-20 하차, 6정류장"
    ]
    assert commute.childcare_facilities is None  # 돌봄 시설은 요청하지 않음

    tools = [(t.tool, t.ok) for t in result.tools_called]
    assert sorted(tools) == sorted(
        [
            ("condition_extractor", True),
            ("notice_evidence", True),
            ("notice_evidence_income_proof", True),
            ("competition", True),
            ("commute", True),
        ]
    )
    assert all(t.duration_ms >= 0 for t in result.tools_called)


async def test_only_needed_branches_run() -> None:
    competition = FakeCompetitionTool(COMPETITION)
    commute = FakeCommuteTool(COMMUTE)
    evidence = FakeEvidenceTool(default=[GENERAL])
    graph = make_graph(evidence=evidence, competition=competition, commute=commute)

    result = await graph.run("세종 신혼부부 특별공급 신청 전에 뭘 확인해야 해?")

    assert [c.kind for c in result.cards] == ["notice_checklist"]
    assert competition.calls == 0 and commute.calls == 0
    assert len(evidence.queries) == 1  # 가구 상황이 없으면 소득·증빙 추가 검색도 없다


# --- 부분 실패 ---------------------------------------------------------------


async def test_commute_timeout_fails_only_commute_card() -> None:
    """계획서 9장 시연 기준: Neo4j만 타임아웃이면 통근 카드만 실패, 요청은 반환된다."""
    release = threading.Event()
    commute = FakeCommuteTool(COMMUTE, block=release, max_block_s=5.0)
    try:
        started = time.perf_counter()
        result = await make_graph(commute=commute).run(REPRESENTATIVE)
        elapsed = time.perf_counter() - started
    finally:
        release.set()

    assert elapsed < 2.0  # 통근 도구는 5초까지 멈추지만 0.3초 타임아웃으로 끊긴다
    cards = by_kind(result)
    assert cards["notice_checklist"].status is CardStatus.OK
    assert cards["competition"].status is CardStatus.OK
    assert cards["commute"].status is CardStatus.TEMPORARY_FAILURE
    assert cards["commute"].error_type == "timeout"
    assert result.status == "partial"

    commute_calls = [t for t in result.tools_called if t.tool == "commute"]
    assert len(commute_calls) == 1
    assert not commute_calls[0].ok and commute_calls[0].error_type == "timeout"


async def test_tool_exception_marks_card_temporary_failure() -> None:
    competition = FakeCompetitionTool(COMPETITION, error=ConnectionError("db down"))
    result = await make_graph(competition=competition).run(REPRESENTATIVE)

    cards = by_kind(result)
    assert cards["competition"].status is CardStatus.TEMPORARY_FAILURE
    assert cards["competition"].error_type == "ConnectionError"
    assert cards["notice_checklist"].status is CardStatus.OK
    assert cards["commute"].status is CardStatus.OK


async def test_tool_needs_info_marks_card_needs_info_not_failure() -> None:
    # 통합 단계 미해결 항목: 매핑할 수 없는 공급 유형은 일시적 실패가 아니라 되묻기다.
    message = "공급 유형을 공고에 적힌 이름으로 알려 주세요."
    competition = FakeCompetitionTool(COMPETITION, error=ToolNeedsInfo(message))
    result = await make_graph(competition=competition).run(REPRESENTATIVE)

    cards = by_kind(result)
    assert cards["competition"].status is CardStatus.NEEDS_INFO
    assert cards["competition"].message == message
    assert cards["notice_checklist"].status is CardStatus.OK
    assert cards["commute"].status is CardStatus.OK
    record = next(r for r in result.tools_called if r.tool == "competition")
    assert not record.ok and record.error_type == "needs_info"


async def test_needs_info_from_evidence_tool_is_not_used_as_citations() -> None:
    evidence = FakeEvidenceTool(default=[], error=ToolNeedsInfo("지역을 알려 주세요."))
    result = await make_graph(evidence=evidence).run(REPRESENTATIVE)

    checklist = by_kind(result)["notice_checklist"]
    assert checklist.status is CardStatus.NEEDS_INFO
    assert checklist.message == "지역을 알려 주세요."
    assert by_kind(result)["competition"].status is CardStatus.OK


async def test_missing_destination_asks_for_it_and_answers_the_rest() -> None:
    commute = FakeCommuteTool(COMMUTE)
    result = await make_graph(commute=commute).run(
        "세종 신혼부부 특별공급 확인할 것 알려줘. 출퇴근 버스 노선도 봐줘."
    )

    cards = by_kind(result)
    assert cards["commute"].status is CardStatus.NEEDS_INFO
    assert "통근지" in cards["commute"].message
    assert cards["notice_checklist"].status is CardStatus.OK
    assert commute.calls == 0  # 통근지가 없으면 도구를 부르지 않는다
    assert result.status == "partial"


async def test_override_supplies_missing_destination() -> None:
    result = await make_graph().run(
        "세종 신혼부부 특별공급 확인할 것 알려줘. 출퇴근 버스 노선도 봐줘.",
        {"commute_destination": "정부세종청사"},
    )
    assert by_kind(result)["commute"].status is CardStatus.OK


async def test_extractor_failure_falls_back_to_rules() -> None:
    class BrokenExtractor:
        def extract(self, question: str) -> QueryConditions:
            raise RuntimeError("llm unavailable")

    result = await make_graph(extractor=BrokenExtractor()).run(REPRESENTATIVE)

    assert len(result.cards) == 3
    extractor_call = next(t for t in result.tools_called if t.tool == "condition_extractor")
    assert not extractor_call.ok and extractor_call.error_type == "RuntimeError"
    assert result.conditions.region == "세종"


async def test_graph_prefers_extract_or_raise_to_record_llm_fallback() -> None:
    """extract_or_raise가 있는 추출기(LLM)는 그것을 부른다: 대체가 tools_called에 ok=False로 남고
    답은 규칙 기반 조건으로 계속 만든다. extract는 부르지 않는다."""

    class FallingBackExtractor:
        def __init__(self) -> None:
            self.extract_calls = 0

        def extract(self, question: str) -> QueryConditions:
            self.extract_calls += 1
            return RuleBasedExtractor().extract(question)

        def extract_or_raise(self, question: str) -> QueryConditions:
            fallback = RuleBasedExtractor().extract(question)
            raise ExtractorTimeout(fallback, ExtractionOutcome("fallback", "timeout"))

    extractor = FallingBackExtractor()
    result = await make_graph(extractor=extractor).run(REPRESENTATIVE)

    record = next(t for t in result.tools_called if t.tool == "condition_extractor")
    assert (record.ok, record.error_type) == (False, "ExtractorTimeout")
    assert extractor.extract_calls == 0
    assert result.conditions.region == "세종"
    assert len(result.cards) == 3


async def test_empty_results_are_empty_not_failure() -> None:
    evidence = FakeEvidenceTool(default=[])
    commute = FakeCommuteTool(CommuteResult("정부세종청사", ()))
    result = await make_graph(evidence=evidence, commute=commute).run(REPRESENTATIVE)

    cards = by_kind(result)
    assert cards["notice_checklist"].status is CardStatus.EMPTY
    assert cards["commute"].status is CardStatus.EMPTY
    assert result.status == "ok"


async def test_slow_extractor_and_hung_tools_still_return_partial_answer() -> None:
    """임계 경로 = 추출 0.6 + 도구 1.0 + 여유 0.4 = 2.0초 = 한도.

    추출이 0.5초 걸리고 통근 도구와 데이터 기준일 조회가 모두 멈춰도
    0.5 + 1.0 ≈ 1.5초에 부분 응답이 나와야 한다. (기준일 조회를 그래프 뒤에 순서대로 하면
    0.5 + 1.0 + 1.0 = 2.5초 > 2.0초라 504가 된다.)
    시간은 계획서 값(1.0초 한도)의 2배로 늘려 잡았다: 여유가 0.25초면 다른 작업이 CPU를 쓰는
    동안(PDF 파싱 등) 스레드 시작이 늦어져 가끔 한도를 넘었다. 비율은 같다.
    """
    release = threading.Event()
    settings = AgentSettings(
        tool_timeout_s=1.0, extractor_timeout_s=0.6, budget_margin_s=0.4, request_budget_s=2.0
    )

    class SlowExtractor:
        def extract(self, question: str) -> QueryConditions:
            time.sleep(0.5)
            return RuleBasedExtractor().extract(question)

    graph = AskGraph(
        extractor=SlowExtractor(),
        evidence=FakeEvidenceTool(by_keyword={"소득 산정": [INCOME]}, default=[GENERAL]),
        competition=FakeCompetitionTool(COMPETITION),
        commute=FakeCommuteTool(COMMUTE, block=release, max_block_s=5.0),
        settings=settings,
        data_version=FakeDataVersionTool(date(2026, 12, 1), block=release, max_block_s=5.0),
    )
    try:
        result = await graph.run(REPRESENTATIVE)
    finally:
        release.set()

    cards = by_kind(result)
    assert cards["notice_checklist"].status is CardStatus.OK
    assert cards["competition"].status is CardStatus.OK
    assert cards["commute"].status is CardStatus.TEMPORARY_FAILURE
    assert result.status == "partial"
    assert result.data_as_of is None  # 기준일 조회만 타임아웃


async def test_request_budget_is_a_safety_net_for_unbudgeted_delays() -> None:
    """도구 타임아웃 밖의 지연(여기서는 검증 단계가 멈춤)은 전체 한도에서 끊는다."""

    class StuckValidateGraph(AskGraph):
        async def _validate(self, state):  # noqa: ANN001, ANN202
            await asyncio.sleep(5)

    settings = AgentSettings(
        tool_timeout_s=0.1, extractor_timeout_s=0.1, budget_margin_s=0.1, request_budget_s=0.5
    )
    graph = StuckValidateGraph(
        extractor=RuleBasedExtractor(),
        evidence=FakeEvidenceTool(default=[GENERAL]),
        competition=FakeCompetitionTool(COMPETITION),
        commute=FakeCommuteTool(COMMUTE),
        settings=settings,
    )
    started = time.perf_counter()
    with pytest.raises(RequestBudgetExceeded):
        await graph.run("세종 신혼부부 특별공급")
    assert time.perf_counter() - started < 2.0


def test_settings_require_tool_timeout_below_budget() -> None:
    with pytest.raises(ValueError):
        AgentSettings(tool_timeout_s=10.0, request_budget_s=9.0)


def test_settings_require_sequential_stages_to_fit_budget() -> None:
    # 추출 0.5 + 도구 0.5 = 1.0 > 0.9 → 각각은 한도보다 짧아도 합이 넘으면 거절
    with pytest.raises(ValueError):
        AgentSettings(
            tool_timeout_s=0.5, extractor_timeout_s=0.5, budget_margin_s=0.0, request_budget_s=0.9
        )
    # 기본값: 4 + 3 + 여유 1 = 8 ≤ 9
    default = AgentSettings()
    assert (
        default.extractor_timeout_s + default.tool_timeout_s + default.budget_margin_s
        <= default.request_budget_s
    )


async def test_hung_commute_tool_cannot_starve_other_tools_across_requests() -> None:
    """계획서 9장 시연 기준을 요청이 쌓여도 지킨다.

    통근 도구가 계속 멈춰 있고 같은 이벤트 루프(운영 서버와 같음)에서 요청 6건을 연달아
    보낸다. 이벤트 루프의 기본 스레드 풀은 다른 작업으로 꽉 채워 둔다. 격벽이 있으면:
    - 1·2번째: 통근만 timeout (통근 격벽 2칸이 멈춘 스레드로 찬다)
    - 3~6번째: 통근만 overloaded로 즉시 실패, 통근 도구는 더 호출되지 않는다
    - 공고 근거·경쟁률은 6건 모두 OK
    """
    loop = asyncio.get_running_loop()
    tiny_default = concurrent.futures.ThreadPoolExecutor(max_workers=2)
    loop.set_default_executor(tiny_default)
    release = threading.Event()
    # 기본 풀을 아예 막아 둔다 → 도구나 동기 라우터가 기본 풀을 쓰면 이 테스트는 멈춰 실패한다.
    blockers = [loop.run_in_executor(None, release.wait, 10.0) for _ in range(2)]

    commute = FakeCommuteTool(COMMUTE, block=release, max_block_s=10.0)
    settings = AgentSettings(
        tool_timeout_s=0.2, extractor_timeout_s=0.2, request_budget_s=3.0, tool_max_concurrency=2
    )
    graph = make_graph(commute=commute, settings=settings)
    statuses = []
    try:
        for _ in range(6):
            result = await graph.run(REPRESENTATIVE)
            cards = by_kind(result)
            statuses.append(
                (
                    cards["notice_checklist"].status,
                    cards["competition"].status,
                    cards["commute"].status,
                    cards["commute"].error_type,
                )
            )
        assert graph.bulkheads[COMMUTE_BRANCH].in_flight == 2
    finally:
        release.set()
        graph.close()
        await asyncio.gather(*blockers)

    ok, fail = CardStatus.OK, CardStatus.TEMPORARY_FAILURE
    assert statuses == [(ok, ok, fail, "timeout")] * 2 + [(ok, ok, fail, "overloaded")] * 4
    assert commute.calls == 2  # 격벽이 찬 뒤로는 멈춘 도구를 더 부르지 않는다


async def test_bulkhead_slots_return_after_hung_call_finishes() -> None:
    release = threading.Event()
    commute = FakeCommuteTool(COMMUTE, block=release, max_block_s=10.0)
    settings = AgentSettings(
        tool_timeout_s=0.2, extractor_timeout_s=0.2, request_budget_s=3.0, tool_max_concurrency=1
    )
    graph = make_graph(commute=commute, settings=settings)
    try:
        first = await graph.run(REPRESENTATIVE)
        assert by_kind(first)["commute"].error_type == "timeout"
        release.set()  # 멈췄던 Neo4j 호출이 끝나면 자리가 돌아온다
        for _ in range(50):
            if graph.bulkheads[COMMUTE_BRANCH].in_flight == 0:
                break
            await asyncio.sleep(0.02)
        second = await graph.run(REPRESENTATIVE)
    finally:
        release.set()
        graph.close()
    assert by_kind(second)["commute"].status is CardStatus.OK


# --- 검증 단계 -----------------------------------------------------------------


async def test_validation_drops_reversed_commute_option() -> None:
    commute = FakeCommuteTool(CommuteResult("정부세종청사", (VALID_OPTION, REVERSED_OPTION)))
    result = await make_graph(commute=commute).run(REPRESENTATIVE)

    card: CommuteCard = by_kind(result)["commute"]
    assert card.status is CardStatus.OK
    assert [c.complex_id for c in card.candidates] == ["C-101"]
    assert card.dropped_invalid == 1


async def test_all_reversed_options_make_commute_empty() -> None:
    commute = FakeCommuteTool(CommuteResult("정부세종청사", (REVERSED_OPTION,)))
    result = await make_graph(commute=commute).run(REPRESENTATIVE)
    card: CommuteCard = by_kind(result)["commute"]
    assert card.status is CardStatus.EMPTY
    assert card.candidates == []


async def test_validation_rejects_inconsistent_competition_aggregate() -> None:
    # 380 ÷ 100 = 3.8인데 4.5라고 온 결과 → 카드 실패, 다른 카드는 정상
    bad = replace(COMPETITION, aggregate_ratio=4.5)
    result = await make_graph(competition=FakeCompetitionTool(bad)).run(REPRESENTATIVE)

    cards = by_kind(result)
    assert cards["competition"].status is CardStatus.TEMPORARY_FAILURE
    assert cards["competition"].error_type == "validation_error"
    assert cards["competition"].aggregate_ratio is None  # 틀린 숫자는 보여 주지 않는다
    # 안내 문구에도 거절한 숫자(4.5, 3.8)를 싣지 않는다.
    assert cards["competition"].message == "경쟁률 집계 검증에 실패해 표시하지 않습니다."
    assert "4.5" not in cards["competition"].model_dump_json()
    assert cards["notice_checklist"].status is CardStatus.OK
    assert cards["commute"].status is CardStatus.OK


async def test_validation_drops_citation_without_version() -> None:
    evidence = FakeEvidenceTool(default=[GENERAL, NO_VERSION])
    result = await make_graph(evidence=evidence).run("세종 신혼부부 특별공급 확인 항목")
    checklist: NoticeChecklistCard = by_kind(result)["notice_checklist"]
    assert [(e.page, e.item_no) for e in checklist.evidence] == [(7, "Ⅲ-2")]


SEJONG = QueryConditions(region="세종")


def test_validate_competition_accepts_consistent_totals() -> None:
    assert validate_competition(COMPETITION, SEJONG) == []


def test_validate_competition_rejects_missing_per_notice_counts() -> None:
    # 건수가 아예 없으면 합계를 맞춰 볼 수 없다 → 조용히 통과시키지 않는다.
    bad = replace(COMPETITION, per_notice_counts={})
    assert validate_competition(bad, SEJONG) == [
        "공고별 모집·접수 건수의 공고 목록이 비교 공고 목록과 다름",
        "총공급이 공고별 공급 세대수 합과 다름",  # 0 ≠ 100
        "총접수가 공고별 접수 건수 합과 다름",  # 0 ≠ 380
    ]


def test_validate_competition_rejects_missing_notice_in_counts() -> None:
    # N-DJ-1이 빠짐: 공급 합 40 ≠ 100, 접수 합 200 ≠ 380
    bad = replace(COMPETITION, per_notice_counts={"N-SJ-1": NoticeCounts(40, 200)})
    assert validate_competition(bad, SEJONG) == [
        "공고별 모집·접수 건수의 공고 목록이 비교 공고 목록과 다름",
        "총공급이 공고별 공급 세대수 합과 다름",
        "총접수가 공고별 접수 건수 합과 다름",
    ]


def test_validate_competition_rejects_extra_notice_in_counts() -> None:
    # 비교 공고 두 건의 합은 맞지만(40 + 60 = 100, 200 + 180 = 380) 비교 대상이 아닌
    # N-X(공급 0·접수 0)가 끼어 있다. 0건이라 합계는 그대로 맞고, 공급 0이라 별도로 걸린다.
    bad = replace(
        COMPETITION,
        per_notice_counts={**COMPETITION.per_notice_counts, "N-X": NoticeCounts(0, 0)},
    )
    assert validate_competition(bad, SEJONG) == [
        "공고별 모집·접수 건수의 공고 목록이 비교 공고 목록과 다름",
        "공고 N-X: 공급은 0보다 크고 접수는 음수가 아니어야 함",
    ]


def test_validate_competition_rejects_counts_for_other_notices() -> None:
    # 합은 40 + 60 = 100, 200 + 180 = 380으로 맞지만 N-DJ-1 대신 비교 대상이 아닌 N-X가 있다.
    bad = replace(
        COMPETITION,
        per_notice_counts={"N-SJ-1": NoticeCounts(40, 200), "N-X": NoticeCounts(60, 180)},
    )
    assert validate_competition(bad, SEJONG) == [
        "공고별 모집·접수 건수의 공고 목록이 비교 공고 목록과 다름"
    ]


def test_validate_competition_rejects_totals_not_equal_to_sums() -> None:
    # 공고별 공급 40 + 50 = 90 ≠ 총공급 100. 공고별 경쟁률은 180 ÷ 50 = 3.6으로 맞춰
    # 합계 검사만 걸리게 한다.
    bad = replace(
        COMPETITION,
        per_notice_ratios={"N-SJ-1": 5.0, "N-DJ-1": 3.6},
        per_notice_counts={"N-SJ-1": NoticeCounts(40, 200), "N-DJ-1": NoticeCounts(50, 180)},
    )
    assert validate_competition(bad, SEJONG) == ["총공급이 공고별 공급 세대수 합과 다름"]


def test_validate_competition_rejects_applicant_sum_mismatch() -> None:
    # 접수 200 + 150 = 350 ≠ 총접수 380. N-DJ-1 경쟁률은 150 ÷ 60 = 2.5로 맞춘다.
    bad = replace(
        COMPETITION,
        per_notice_ratios={"N-SJ-1": 5.0, "N-DJ-1": 2.5},
        per_notice_counts={"N-SJ-1": NoticeCounts(40, 200), "N-DJ-1": NoticeCounts(60, 150)},
    )
    assert validate_competition(bad, SEJONG) == ["총접수가 공고별 접수 건수 합과 다름"]


def test_validate_competition_rejects_per_notice_ratio_mismatch() -> None:
    # N-DJ-1: 180 ÷ 60 = 3.0인데 10.0이라고 온 결과
    bad = replace(COMPETITION, per_notice_ratios={"N-SJ-1": 5.0, "N-DJ-1": 10.0})
    assert validate_competition(bad, SEJONG) == ["공고 N-DJ-1: 경쟁률이 접수÷공급과 다름"]


def test_validate_competition_rejects_missing_per_notice_ratio() -> None:
    # 비교 공고인데 경쟁률이 빠지면 카드에 접수÷공급을 보여 줄 수 없다.
    bad = replace(COMPETITION, per_notice_ratios={"N-SJ-1": 5.0})
    assert validate_competition(bad, SEJONG) == [
        "공고별 경쟁률의 공고 목록이 비교 공고 목록과 다름"
    ]


def test_validate_competition_rejects_average_instead_of_total_ratio() -> None:
    # 공고별 경쟁률 평균 (5.0 + 3.0) ÷ 2 = 4.0은 총접수 ÷ 총공급 380 ÷ 100 = 3.8과 다르다.
    bad = replace(COMPETITION, aggregate_ratio=4.0)
    assert validate_competition(bad, SEJONG) == ["종합 경쟁률이 총접수÷총공급과 다름"]


def test_validate_competition_rejects_missing_aggregate_ratio() -> None:
    bad = replace(COMPETITION, aggregate_ratio=None)
    assert validate_competition(bad, SEJONG) == ["총공급이 있는데 종합 경쟁률이 없음"]


def test_validate_competition_rejects_non_notice_counts_values() -> None:
    # 예전 임시 형식 (공급, 접수) 튜플은 계약 위반 → 예외 없이 거절
    bad = replace(COMPETITION, per_notice_counts={"N-SJ-1": (40, 200), "N-DJ-1": (60, 180)})
    expected = ["공고별 모집·접수 건수 형식이 NoticeCounts가 아님"]
    assert validate_competition(bad, SEJONG) == expected


async def test_competition_card_rejected_when_counts_do_not_match() -> None:
    # 그래프 전체 흐름: 건수 키가 하나 빠진 결과 → 경쟁률 카드만 검증 실패, 숫자는 숨긴다.
    bad = replace(COMPETITION, per_notice_counts={"N-SJ-1": NoticeCounts(40, 200)})
    result = await make_graph(competition=FakeCompetitionTool(bad)).run(REPRESENTATIVE)

    cards = by_kind(result)
    card: CompetitionCard = cards["competition"]
    assert card.status is CardStatus.TEMPORARY_FAILURE
    assert card.error_type == "validation_error"
    assert card.compared_notices == [] and card.total_supply is None
    assert cards["notice_checklist"].status is CardStatus.OK
    assert cards["commute"].status is CardStatus.OK


async def test_malformed_competition_result_does_not_break_request() -> None:
    bad = replace(COMPETITION, per_notice_ratios=None)  # type: ignore[arg-type]
    result = await make_graph(competition=FakeCompetitionTool(bad)).run(REPRESENTATIVE)
    card = by_kind(result)["competition"]
    assert card.status is CardStatus.TEMPORARY_FAILURE
    assert card.error_type == "validation_error"
    assert result.status == "partial"


def test_validate_competition_requires_expansion_reason() -> None:
    bad = replace(COMPETITION, expansion_reason=None)
    assert validate_competition(bad, SEJONG) == ["타 지역으로 넓혔지만 확장 이유가 없음"]


def test_validate_competition_ratio_without_supply() -> None:
    bad = CompetitionResult(
        regions=("세종",),
        expansion_reason=None,
        included_notice_ids=(),
        total_supply=0,
        total_applicants=0,
        aggregate_ratio=1.0,
        per_notice_ratios={},
        exclusions=(),
        sample_size=0,
    )
    assert validate_competition(bad, SEJONG) == ["총공급이 0인데 경쟁률이 있음"]


def test_overall_status() -> None:
    ok, empty = CardStatus.OK, CardStatus.EMPTY
    fail, need = CardStatus.TEMPORARY_FAILURE, CardStatus.NEEDS_INFO
    assert overall_status([ok, empty]) == "ok"
    assert overall_status([ok, need]) == "partial"
    assert overall_status([ok, fail]) == "partial"
    assert overall_status([fail, fail]) == "failed"


async def test_branches_fan_in_to_a_single_validate_step() -> None:
    """세 분기가 같은 superstep에서 실행되고, validate·compose는 한 번씩만 실행된다."""
    graph = make_graph()
    steps: list[set[str]] = []
    async for update in graph.graph.astream({"question": REPRESENTATIVE}, stream_mode="updates"):
        steps.append(set(update))

    nodes = [n for step in steps for n in step]
    assert nodes.count("validate") == 1
    assert nodes.count("compose") == 1
    assert nodes.index("validate") > max(
        nodes.index(b) for b in ("evidence", "competition", "commute")
    )


def _graph_with_data_version(tool: object) -> AskGraph:
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=FakeEvidenceTool(default=[GENERAL]),
        competition=FakeCompetitionTool(COMPETITION),
        commute=FakeCommuteTool(COMMUTE),
        settings=FAST,
        data_version=tool,  # type: ignore[arg-type]
    )


async def test_data_as_of_comes_from_data_version_tool() -> None:
    tool = FakeDataVersionTool(date(2026, 12, 1))
    result = await _graph_with_data_version(tool).run("세종 신혼부부 특별공급")
    assert result.data_as_of == date(2026, 12, 1)
    assert tool.calls == 1
    # 기준일 조회도 호출된 도구 목록에 남는다 (로그와 같은 기록)
    assert [(t.tool, t.ok) for t in result.tools_called if t.tool == "data_as_of"] == [
        ("data_as_of", True)
    ]


async def test_data_as_of_is_none_without_tool_or_published_batch() -> None:
    without_tool = await _graph_with_data_version(None).run("세종")
    assert without_tool.data_as_of is None
    assert all(t.tool != "data_as_of" for t in without_tool.tools_called)
    no_batch = FakeDataVersionTool(None)
    assert (await _graph_with_data_version(no_batch).run("세종")).data_as_of is None


async def test_data_as_of_failure_only_hides_the_date() -> None:
    broken = FakeDataVersionTool(date(2026, 12, 1), error=ConnectionError("pg down"))
    result = await _graph_with_data_version(broken).run(REPRESENTATIVE)
    assert result.data_as_of is None
    assert result.status == "ok"  # 카드는 모두 정상
    record = next(t for t in result.tools_called if t.tool == "data_as_of")
    assert not record.ok and record.error_type == "ConnectionError"


async def test_data_as_of_datetime_is_reduced_to_date() -> None:
    class DateTimeVersion:
        def data_as_of(self) -> datetime:
            return datetime(2026, 12, 1, 6, 30)

    result = await _graph_with_data_version(DateTimeVersion()).run("세종")
    assert result.data_as_of == date(2026, 12, 1)


# --- 리뷰 지적 회귀 테스트 -----------------------------------------------------


class _SplitEvidence:
    """일반 검색은 0건, 소득·증빙 검색은 실패하는 가짜."""

    def __init__(self, income_error: Exception) -> None:
        self.income_error = income_error

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        if "소득 산정" in query:
            raise self.income_error
        return []


async def test_partial_evidence_failure_with_no_results_is_not_empty() -> None:
    """0건 + 실패 한 건은 '결과 없음'이 아니라 '일시적 조회 실패'다."""
    graph = make_graph(evidence=_SplitEvidence(ConnectionError("pg down")))
    result = await graph.run(REPRESENTATIVE)

    checklist = by_kind(result)["notice_checklist"]
    assert checklist.status is CardStatus.TEMPORARY_FAILURE
    assert checklist.error_type == "ConnectionError"
    assert checklist.message != "조건에 맞는 공고 근거가 없습니다."
    assert result.status == "partial"


async def test_empty_competition_card_hides_unvalidated_numbers() -> None:
    empty = CompetitionResult(
        regions=("세종",),
        expansion_reason=None,
        included_notice_ids=(),
        total_supply=100,
        total_applicants=380,
        aggregate_ratio=4.5,
        per_notice_ratios={},
        exclusions=(Exclusion("N-CJ-1", "집계 단위가 달라 제외"),),
        sample_size=0,
    )
    result = await make_graph(competition=FakeCompetitionTool(empty)).run(REPRESENTATIVE)
    card: CompetitionCard = by_kind(result)["competition"]
    assert card.status is CardStatus.EMPTY
    assert (card.total_supply, card.total_applicants, card.aggregate_ratio) == (None, None, None)
    assert card.compared_notices == []
    assert [e.reason for e in card.exclusions] == ["집계 단위가 달라 제외"]


async def test_empty_competition_card_keeps_as_of_and_notes() -> None:
    # 비교할 공고가 없을 때도 '언제 기준으로, 왜 넓히지 못했는지'는 보여 준다.
    empty = CompetitionResult(
        regions=("세종",),
        expansion_reason=None,
        included_notice_ids=(),
        total_supply=0,
        total_applicants=0,
        aggregate_ratio=None,
        per_notice_ratios={},
        exclusions=(),
        sample_size=0,
        as_of=date(2026, 12, 1),
        notes=("기준일 이전 지역 지표가 없어 유사 지역으로 넓히지 못했습니다.",),
    )
    result = await make_graph(competition=FakeCompetitionTool(empty)).run(REPRESENTATIVE)
    card: CompetitionCard = by_kind(result)["competition"]
    assert card.status is CardStatus.EMPTY
    assert card.as_of == date(2026, 12, 1)
    assert card.notes == ["기준일 이전 지역 지표가 없어 유사 지역으로 넓히지 못했습니다."]


def test_straight_line_option_is_kept_and_same_stop_route_is_dropped() -> None:
    same_stop = CommuteOption("C-202", "B9", "순환", "S-01", "S-01", 1, 30, "route")
    assert is_valid_commute_option(STRAIGHT_OPTION)
    assert not is_valid_commute_option(same_stop)
    assert is_valid_commute_option(VALID_OPTION)
    assert not is_valid_commute_option(REVERSED_OPTION)


def test_straight_line_option_needs_a_displayable_distance() -> None:
    # 화면에 "직선거리 n m"로 보여 줄 수 없는 후보는 뺀다.
    assert is_valid_commute_option(replace(STRAIGHT_OPTION, distance_m=0.0))
    assert not is_valid_commute_option(replace(STRAIGHT_OPTION, distance_m=None))
    assert not is_valid_commute_option(replace(STRAIGHT_OPTION, distance_m=-1.0))
    assert not is_valid_commute_option(replace(STRAIGHT_OPTION, distance_m=float("nan")))
    # 표시 방법을 모르는 거리 종류도 뺀다.
    assert not is_valid_commute_option(replace(VALID_OPTION, distance_kind="walking"))


async def test_straight_line_candidates_are_labeled_with_distance() -> None:
    commute = FakeCommuteTool(CommuteResult("정부세종청사", (VALID_OPTION, STRAIGHT_OPTION)))
    result = await make_graph(commute=commute).run(REPRESENTATIVE)
    card: CommuteCard = by_kind(result)["commute"]
    assert card.status is CardStatus.OK
    route, straight = card.candidates
    assert (route.distance_label, route.distance_m) == ("노선 경로", None)
    assert (route.route_id, route.board_stop_id, route.board_seq, route.alight_seq) == (
        "B1",
        "S-12",
        3,
        9,
    )
    # 직선거리 후보: 거리만 싣고 빈 노선·순번(0/0)은 노선 정보처럼 보이지 않게 비운다.
    assert (straight.distance_kind, straight.distance_label, straight.distance_m) == (
        "straight_line",
        "직선거리",
        1850.0,
    )
    assert (straight.route_id, straight.board_stop_id, straight.board_seq) == (None, None, None)
    assert "직선거리" in card.message


async def test_straight_line_without_distance_is_dropped_from_card() -> None:
    no_distance = replace(STRAIGHT_OPTION, complex_id="C-202", distance_m=None)
    commute = FakeCommuteTool(CommuteResult("정부세종청사", (STRAIGHT_OPTION, no_distance)))
    result = await make_graph(commute=commute).run(REPRESENTATIVE)
    card: CommuteCard = by_kind(result)["commute"]
    assert [c.complex_id for c in card.candidates] == ["C-201"]
    assert card.dropped_invalid == 1


# --- 신청 전 확인 항목: 적용 공고 버전·페이지 범위 -----------------------------


async def test_checklist_shows_page_range_and_applied_version() -> None:
    result = await make_graph().run(REPRESENTATIVE)
    checklist: NoticeChecklistCard = by_kind(result)["notice_checklist"]

    (general,) = checklist.evidence
    assert (general.page, general.end_page, general.page_label) == (7, None, "7쪽")
    assert (general.valid_from_version, general.document_kind) == (2, DocumentKind.CORRECTION)
    assert general.applied_version_label == "정정공고 v2 문구, 현재 게시 버전 v2 기준"

    (income,) = checklist.income_proof_evidence
    assert (income.page, income.end_page, income.page_label) == (12, 13, "12~13쪽")
    assert (income.valid_from_version, income.document_kind) == (1, DocumentKind.ORIGINAL)
    assert income.applied_version_label == "원공고 문구, 현재 게시 버전 v2 기준"


@pytest.mark.parametrize(
    ("changes", "label"),
    [
        # 두 번째 정정(버전 3)에서 바뀐 문구를 버전 3 게시본에서 확인
        (
            {"notice_version": 3, "valid_from_version": 3},
            "정정공고 v3 문구, 현재 게시 버전 v3 기준",
        ),
        # 첫 정정(버전 2) 문구가 버전 3 게시본에서도 그대로 유효
        (
            {"notice_version": 3, "valid_from_version": 2},
            "정정공고 v2 문구, 현재 게시 버전 v3 기준",
        ),
        # 문서 종류를 모르면 유효 시작 버전으로 판단 (1 = 원공고)
        ({"valid_from_version": 1, "document_kind": None}, "원공고 문구, 현재 게시 버전 v2 기준"),
        # 유효 시작 버전을 모르면 문서 종류만
        ({"valid_from_version": None}, "정정공고 문구, 현재 게시 버전 v2 기준"),
        # 둘 다 모르면 게시 버전만
        ({"valid_from_version": None, "document_kind": None}, "현재 게시 버전 v2 기준"),
    ],
)
async def test_applied_version_label_variants(changes: dict, label: str) -> None:
    citation = replace(GENERAL, **changes)
    evidence = FakeEvidenceTool(default=[citation])
    result = await make_graph(evidence=evidence).run("세종 신혼부부 특별공급 확인 항목")
    (item,) = by_kind(result)["notice_checklist"].evidence
    assert item.applied_version_label == label


def test_end_page_equal_to_page_is_shown_as_single_page() -> None:
    from housing_rag.agent.graph import page_label

    assert page_label(replace(GENERAL, end_page=7)) == "7쪽"
    assert page_label(replace(GENERAL, end_page=9)) == "7~9쪽"


@pytest.mark.parametrize(
    "changes",
    [
        {"end_page": 6},  # 끝 페이지가 시작 페이지보다 앞
        {"valid_from_version": 3},  # 게시 버전 2보다 나중에 유효해진 문구
        {"valid_from_version": 0},
        {"document_kind": DocumentKind.ORIGINAL},  # 원공고 문서인데 버전 2부터 유효
        # 정정공고 문서가 버전 1부터 유효: 정정 반영본 표시가 없으면 틀린 기록
        # (표시가 있는 경우는 tests/agent/test_correction_reissue_card.py)
        {"valid_from_version": 1, "document_kind": DocumentKind.CORRECTION},
    ],
)
def test_inconsistent_version_fields_reject_citation(changes: dict) -> None:
    assert is_valid_citation(GENERAL)
    assert not is_valid_citation(replace(GENERAL, **changes))


async def test_checklist_drops_citation_with_inconsistent_version() -> None:
    wrong = replace(GENERAL, item_no="Ⅲ-3", document_kind=DocumentKind.ORIGINAL)
    evidence = FakeEvidenceTool(default=[GENERAL, wrong])
    result = await make_graph(evidence=evidence).run("세종 신혼부부 특별공급 확인 항목")
    checklist: NoticeChecklistCard = by_kind(result)["notice_checklist"]
    assert [e.item_no for e in checklist.evidence] == ["Ⅲ-2"]


async def test_income_question_mentioning_workplace_has_no_commute_card() -> None:
    q = "배우자가 육아휴직 중이라 직장 소득이 없는데 세종 신혼부부 특별공급 소득 증빙은 뭘 내야 해?"
    commute = FakeCommuteTool(COMMUTE)
    result = await make_graph(commute=commute).run(q)
    assert [c.kind for c in result.cards] == ["notice_checklist"]
    assert result.status == "ok"
    assert commute.calls == 0


async def test_childcare_without_commute_request_adds_note() -> None:
    result = await make_graph().run("세종 신혼부부 특별공급, 어린이집 가까운 곳이면 좋겠어")
    assert [c.kind for c in result.cards] == ["notice_checklist"]
    checklist: NoticeChecklistCard = by_kind(result)["notice_checklist"]
    assert any("돌봄 시설" in item and "통근지" in item for item in checklist.to_confirm)
    assert result.status == "ok"


async def test_similar_regions_override_runs_competition_branch() -> None:
    competition = FakeCompetitionTool(COMPETITION)
    result = await make_graph(competition=competition).run(
        "세종 신혼부부 특별공급", {"wants_similar_regions": True}
    )
    assert "competition" in by_kind(result)
    assert competition.calls == 1


# --- 경쟁률 검증: 값의 타입 (리뷰 지적: None 경쟁률·소수 건수가 500으로 번지던 문제) ------


def test_validate_competition_rejects_none_ratio_for_included_notice() -> None:
    # 키는 있지만 값이 None → 키 목록 검사는 통과하므로 값 검사에서 걸려야 한다.
    bad = replace(COMPETITION, per_notice_ratios={"N-SJ-1": 5.0, "N-DJ-1": None})
    assert validate_competition(bad, SEJONG) == ["공고 N-DJ-1: 경쟁률이 유한한 실수가 아님"]


@pytest.mark.parametrize("ratio", [float("nan"), float("inf"), True, "3.0"])
def test_validate_competition_rejects_non_finite_or_non_numeric_ratio(ratio: object) -> None:
    bad = replace(COMPETITION, per_notice_ratios={"N-SJ-1": 5.0, "N-DJ-1": ratio})
    assert validate_competition(bad, SEJONG) == ["공고 N-DJ-1: 경쟁률이 유한한 실수가 아님"]


def test_validate_competition_accepts_integer_ratio() -> None:
    # 200 ÷ 40 = 5 → 정수 5도 유한한 실수로 받는다.
    ok = replace(COMPETITION, per_notice_ratios={"N-SJ-1": 5, "N-DJ-1": 3.0})
    assert validate_competition(ok, SEJONG) == []


def test_validate_competition_rejects_fractional_counts_even_if_sums_match() -> None:
    # 39.5 + 60.5 = 100 = 총공급, 200 + 180 = 380 = 총접수, 200 ÷ 39.5 ≈ 5.063
    # → 합과 경쟁률이 다 맞아도 세대수가 정수가 아니면 거절한다.
    bad = replace(
        COMPETITION,
        per_notice_ratios={"N-SJ-1": 200 / 39.5, "N-DJ-1": 180 / 60.5},
        per_notice_counts={"N-SJ-1": NoticeCounts(39.5, 200), "N-DJ-1": NoticeCounts(60.5, 180)},
    )
    assert validate_competition(bad, SEJONG) == ["공고별 모집·접수 건수가 정수가 아님"]


def test_validate_competition_rejects_bool_counts() -> None:
    bad = replace(
        COMPETITION,
        per_notice_counts={"N-SJ-1": NoticeCounts(40, 200), "N-DJ-1": NoticeCounts(60, True)},
    )
    assert validate_competition(bad, SEJONG) == ["공고별 모집·접수 건수가 정수가 아님"]


@pytest.mark.parametrize(
    "changes",
    [
        {"total_supply": 100.0},
        {"total_applicants": 380.0},
        {"sample_size": 2.0},
        {"sample_size": None},
    ],
)
def test_validate_competition_rejects_non_integer_totals(changes: dict) -> None:
    bad = replace(COMPETITION, **changes)
    assert validate_competition(bad, SEJONG) == ["총공급·총접수·표본 규모가 정수가 아님"]


def test_validate_competition_rejects_non_finite_aggregate_ratio() -> None:
    bad = replace(COMPETITION, aggregate_ratio=float("nan"))
    assert validate_competition(bad, SEJONG) == ["종합 경쟁률이 유한한 실수가 아님"]


@pytest.mark.parametrize(
    "changes",
    [
        {"per_notice_ratios": {"N-SJ-1": 5.0, "N-DJ-1": None}},
        {
            "per_notice_ratios": {"N-SJ-1": 200 / 39.5, "N-DJ-1": 180 / 60.5},
            "per_notice_counts": {
                "N-SJ-1": NoticeCounts(39.5, 200),
                "N-DJ-1": NoticeCounts(60.5, 180),
            },
        },
    ],
    ids=["none_ratio", "fractional_counts"],
)
async def test_badly_typed_competition_fails_only_competition_card(changes: dict) -> None:
    bad = replace(COMPETITION, **changes)
    result = await make_graph(competition=FakeCompetitionTool(bad)).run(REPRESENTATIVE)
    cards = by_kind(result)
    card: CompetitionCard = cards["competition"]
    assert card.status is CardStatus.TEMPORARY_FAILURE
    assert card.error_type == "validation_error"
    assert card.compared_notices == [] and card.total_supply is None
    assert cards["notice_checklist"].status is CardStatus.OK
    assert cards["commute"].status is CardStatus.OK
    assert result.status == "partial"


async def test_competition_that_passes_checks_but_not_card_model_is_rejected() -> None:
    # 숫자는 모두 맞지만 공고 ID가 문자열이 아니다(ComparedNotice.notice_id: str).
    # 검증 단계에서 카드까지 만들어 보므로 이 카드만 validation_error가 된다.
    odd = replace(
        COMPETITION,
        regions=("세종",),
        expansion_reason=None,
        included_notice_ids=(1,),
        total_supply=40,
        total_applicants=200,
        aggregate_ratio=5.0,
        per_notice_ratios={1: 5.0},
        per_notice_counts={1: NoticeCounts(40, 200)},
        exclusions=(),
        sample_size=1,
    )
    assert validate_competition(odd, SEJONG) == []
    result = await make_graph(competition=FakeCompetitionTool(odd)).run(REPRESENTATIVE)
    cards = by_kind(result)
    assert cards["competition"].status is CardStatus.TEMPORARY_FAILURE
    assert cards["competition"].error_type == "validation_error"
    assert cards["competition"].message == "경쟁률 집계 검증에 실패해 표시하지 않습니다."
    assert cards["notice_checklist"].status is CardStatus.OK
    assert cards["commute"].status is CardStatus.OK


async def test_empty_competition_with_unbuildable_fields_fails_only_that_card() -> None:
    # 비교 공고가 없는 결과(EMPTY)는 검증하지 않고 기준일만 싣는다. 그 기준일이 날짜가 아니면
    # 카드 모델 생성이 실패한다 → 요청 전체가 아니라 이 카드만 실패로 바꾼다.
    empty = replace(
        COMPETITION,
        included_notice_ids=(),
        per_notice_ratios={},
        per_notice_counts={},
        as_of="어제",
    )
    result = await make_graph(competition=FakeCompetitionTool(empty)).run(REPRESENTATIVE)
    cards = by_kind(result)
    assert cards["competition"].status is CardStatus.TEMPORARY_FAILURE
    assert cards["competition"].error_type == "validation_error"
    assert cards["competition"].as_of is None
    assert cards["notice_checklist"].status is CardStatus.OK
    assert cards["commute"].status is CardStatus.OK


async def test_commute_option_not_fitting_card_model_fails_only_commute_card() -> None:
    # 승차 3.5 < 하차 9.0이라 방향 검증은 통과하지만 순번이 정수가 아니어서 카드가 안 만들어진다.
    odd = replace(VALID_OPTION, board_seq=3.5, alight_seq=9.0)
    commute = FakeCommuteTool(CommuteResult("정부세종청사", (odd,)))
    result = await make_graph(commute=commute).run(REPRESENTATIVE)
    cards = by_kind(result)
    assert cards["commute"].status is CardStatus.TEMPORARY_FAILURE
    assert cards["commute"].error_type == "validation_error"
    assert cards["commute"].candidates == []
    assert cards["notice_checklist"].status is CardStatus.OK
    assert cards["competition"].status is CardStatus.OK
    assert result.status == "partial"


# --- 통근: 모든 후보를 뺐을 때의 안내 문구 -------------------------------------


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ((REVERSED_OPTION,), "방향·순서가 확인된 직행 후보가 없습니다."),
        (
            (replace(STRAIGHT_OPTION, distance_m=None),),
            "직선거리 후보에 표시할 거리 자료가 없어 보여 드릴 후보가 없습니다.",
        ),
        (
            (REVERSED_OPTION, replace(STRAIGHT_OPTION, distance_m=None)),
            "표시 가능한 후보가 없습니다.",
        ),
        ((replace(VALID_OPTION, distance_kind="walking"),), "표시 가능한 후보가 없습니다."),
    ],
    ids=["route_only", "straight_line_only", "mixed", "unknown_kind"],
)
async def test_empty_commute_message_matches_drop_reason(options: tuple, message: str) -> None:
    commute = FakeCommuteTool(CommuteResult("정부세종청사", options))
    result = await make_graph(commute=commute).run(REPRESENTATIVE)
    card: CommuteCard = by_kind(result)["commute"]
    assert card.status is CardStatus.EMPTY
    assert card.message == message
    assert card.dropped_invalid == len(options)


# --- 신청 전 확인 항목: 같은 조항의 여러 청크 -----------------------------------


async def test_checklist_keeps_split_chunks_of_one_clause_and_drops_exact_duplicates() -> None:
    # 긴 조항 Ⅲ-2가 두 청크로 나뉘었다(같은 page·item_no, 다른 인용문).
    # 같은 청크가 키워드·벡터 검색에서 두 번 왔다(완전히 같은 인용) → 한 번만.
    second_half = replace(GENERAL, quote="혼인 기간 7년 이내")
    evidence = FakeEvidenceTool(default=[GENERAL, second_half, GENERAL])
    result = await make_graph(evidence=evidence).run("세종 신혼부부 특별공급 확인 항목")
    checklist: NoticeChecklistCard = by_kind(result)["notice_checklist"]
    assert [(e.page_label, e.quote) for e in checklist.evidence] == [
        ("7쪽", "신혼부부 특별공급 신청자격"),
        ("7쪽", "혼인 기간 7년 이내"),
    ]


async def test_checklist_keeps_same_start_page_with_different_range() -> None:
    # 7쪽 인용과 7~8쪽 인용은 다른 근거다.
    spanning = replace(GENERAL, end_page=8)
    evidence = FakeEvidenceTool(default=[GENERAL, spanning])
    result = await make_graph(evidence=evidence).run("세종 신혼부부 특별공급 확인 항목")
    checklist: NoticeChecklistCard = by_kind(result)["notice_checklist"]
    assert [e.page_label for e in checklist.evidence] == ["7쪽", "7~8쪽"]


async def test_checklist_treats_end_page_equal_to_page_as_single_page_duplicate() -> None:
    # end_page=7은 7쪽 한 페이지와 같은 근거 → 하나만 보여 준다.
    same = replace(GENERAL, end_page=7)
    evidence = FakeEvidenceTool(default=[GENERAL, same])
    result = await make_graph(evidence=evidence).run("세종 신혼부부 특별공급 확인 항목")
    checklist: NoticeChecklistCard = by_kind(result)["notice_checklist"]
    assert [e.page_label for e in checklist.evidence] == ["7쪽"]
