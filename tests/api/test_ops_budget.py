"""하루 LLM 비용 상한 (api.ops.DailyBudget)과 그래프의 LLM 차단 (agent.graph.llm_skipped).

- 날짜는 Asia/Seoul 기준. 상한 이상이면 그날은 DB를 다시 읽지 않고 막는다.
- 비용 확인 실패·시간 초과는 fail-closed (LLM 없이 카드만), 요청은 실패시키지 않는다.
- 막힌 요청: 조건 추출 LLM·답변 생성·판정 검사를 부르지 않고, 카드로 만든 대체 답변
  (reason=daily_budget)과 화면 안내 문구를 싣는다.
- 요청이 끝나면 그 요청의 추정 비용을 하루 합계에 더한다.
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import UTC, date, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from housing_rag.agent.answer import AnswerInput, DraftDelta, DraftDone
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import (
    FakeCommuteTool,
    FakeCompetitionTool,
    FakeDataVersionTool,
    FakeEvidenceTool,
)
from housing_rag.agent.graph import AgentSettings, AskGraph
from housing_rag.api.app import create_app
from housing_rag.api.ops import (
    BUDGET_UNAVAILABLE,
    DAILY_BUDGET,
    LLM_SKIP_MESSAGES,
    DailyBudget,
    OpsServices,
    usage_cost,
)
from housing_rag.domain import (
    Citation,
    CommuteOption,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    NoticeCounts,
    QueryConditions,
)
from housing_rag.llm.usage import PriceTable, UsageMeter, UsageRecord
from housing_rag.store.ops import MemoryOpsStore

PRICES = PriceTable.from_dict({"openai": {"m": {"input": 1.0, "cached_input": 0.1, "output": 2.0}}})
# 조건 추출 1000 입력 + 100 출력 = 0.0012, 답변 2000 + 500 = 0.003 (USD)
EXTRACT_COST = 0.0012
ANSWER_COST = 0.003

CITATION = Citation(
    "N-SJ-1",
    "N-SJ-1-corr1",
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
    included_notice_ids=("N-SJ-1",),
    total_supply=40,
    total_applicants=200,
    aggregate_ratio=5.0,
    per_notice_ratios={"N-SJ-1": 5.0},
    exclusions=(),
    sample_size=1,
    per_notice_counts={"N-SJ-1": NoticeCounts(40, 200)},
    as_of=date(2026, 11, 30),
)
COMMUTE = CommuteResult(
    "정부세종청사", (CommuteOption("C-101", "B1", "상행", "S-12", "S-20", 3, 9, "route"),)
)
FAST = AgentSettings(
    tool_timeout_s=0.5, extractor_timeout_s=0.5, request_budget_s=3.0, answer_timeout_s=1.0
)
QUESTION = "세종 신혼부부 특별공급 확인 항목 알려줘. 경쟁률도 비교해줘."


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class SpyStore(MemoryOpsStore):
    def __init__(self, *, fail: bool = False, delay_s: float = 0.0) -> None:
        super().__init__()
        self.reads = 0
        self.fail = fail
        self.delay_s = delay_s

    def spent_usd(self, day: date) -> float:
        self.reads += 1
        if self.delay_s:
            threading.Event().wait(self.delay_s)
        if self.fail:
            raise ConnectionError("db down")
        return super().spent_usd(day)

    def add_usage(self, day: date, cost_usd: float, llm_calls: int) -> float:
        if self.fail:
            raise ConnectionError("db down")
        return super().add_usage(day, cost_usd, llm_calls)


def _rec(operation: str, cost: float | None) -> UsageRecord:
    return UsageRecord("openai", "m", operation, 10, 5, 0, 0, 0, 1.0, cost)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# DailyBudget
# ---------------------------------------------------------------------------


def test_budget_blocks_once_today_total_reaches_limit_and_resets_at_seoul_midnight() -> None:
    store = SpyStore()
    clock = Clock(datetime(2026, 12, 5, 14, 59, tzinfo=UTC))  # 서울 12/5 23:59
    budget = DailyBudget(store, 1.0, clock=clock)
    assert budget.today() == date(2026, 12, 5)
    assert run(budget.check()) is None
    assert budget.state() == "under"

    store.add_usage(date(2026, 12, 5), 1.0, 2)  # 다른 인스턴스가 쓴 비용
    assert run(budget.check()) == DAILY_BUDGET
    assert budget.state() == "over"
    reads = store.reads
    assert run(budget.check()) == DAILY_BUDGET  # 넘친 뒤에는 DB를 다시 읽지 않는다
    assert store.reads == reads

    clock.now = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)  # 서울 12/6 00:00
    assert budget.state() == "unknown"  # 새 날은 아직 보지 않았다
    assert run(budget.check()) is None
    assert budget.today() == date(2026, 12, 6)


def test_budget_fails_closed_on_db_error_and_timeout() -> None:
    budget = DailyBudget(SpyStore(fail=True), 3.0)
    assert run(budget.check()) == BUDGET_UNAVAILABLE
    assert budget.state() == "unknown"
    slow = DailyBudget(SpyStore(delay_s=0.5), 3.0, timeout_s=0.05)
    assert run(slow.check()) == BUDGET_UNAVAILABLE


def test_budget_disabled_never_reads_or_writes() -> None:
    store = SpyStore()
    budget = DailyBudget(store, 0)
    assert not budget.enabled and budget.state() == "disabled"
    assert run(budget.check()) is None
    run(budget.record([_rec("answer", 0.5)]))
    assert store.reads == 0 and store.usage == {}


def test_usage_cost_counts_known_costs_and_non_embedding_calls() -> None:
    records = [_rec("extract", 0.001), _rec("embed", 0.0001), _rec("answer", None)]
    assert usage_cost(records) == (0.0011, 2)


def test_record_adds_cost_and_flips_to_over_without_extra_read() -> None:
    store = SpyStore()
    clock = Clock(datetime(2026, 12, 5, 3, 0, tzinfo=UTC))
    budget = DailyBudget(store, 0.01, clock=clock)
    run(budget.record([_rec("extract", 0.004), _rec("answer", 0.007)]))
    assert store.usage[date(2026, 12, 5)] == {"cost_usd": 0.011, "requests": 1, "llm_calls": 2}
    assert budget.state() == "over"
    assert run(budget.check()) == DAILY_BUDGET and store.reads == 0

    run(budget.record([]))  # LLM을 부르지 않은 요청은 쓰지 않는다
    assert store.usage[date(2026, 12, 5)]["requests"] == 1


def test_record_failure_is_logged_not_raised() -> None:
    budget = DailyBudget(SpyStore(fail=True), 1.0)
    run(budget.record([_rec("answer", 0.1)]))  # 예외 없음


def test_late_usage_adds_cost_only() -> None:
    store = SpyStore()
    budget = DailyBudget(store, 1.0, clock=Clock(datetime(2026, 12, 5, 3, 0, tzinfo=UTC)))
    budget.record_blocking([_rec("answer", 0.2)])
    assert store.usage[date(2026, 12, 5)] == {"cost_usd": 0.2, "requests": 1, "llm_calls": 0}


# ---------------------------------------------------------------------------
# 그래프·API: 막힌 요청은 LLM을 부르지 않는다
# ---------------------------------------------------------------------------


class LlmExtractor(RuleBasedExtractor):
    """LLM 추출기 흉내: 부를 때마다 사용량을 남긴다."""

    def __init__(self, meter: UsageMeter) -> None:
        super().__init__()
        self.meter = meter
        self.calls = 0

    def extract(self, question: str) -> QueryConditions:
        self.calls += 1
        self.meter.record(
            provider="openai", model="m", operation="extract", input_tokens=1000, output_tokens=100
        )
        return super().extract(question)


class CountingComposer:
    model = "m"

    def __init__(self, meter: UsageMeter) -> None:
        self.meter = meter
        self.calls = 0

    async def stream(self, answer_input: AnswerInput):  # noqa: ANN201
        self.calls += 1
        draft = {
            "sentences": [
                {
                    "section": "요약",
                    "text": "공고 N-SJ-1의 7쪽 Ⅲ-2 항목을 확인하세요.",
                    "citations": [1],
                }
            ],
            "missing_info": [],
        }
        raw = json.dumps(draft, ensure_ascii=False)
        yield DraftDelta(raw)
        self.meter.record(
            provider="openai", model="m", operation="answer", input_tokens=2000, output_tokens=500
        )
        yield DraftDone("completed", text=raw, model="m")


def _app(store: MemoryOpsStore, limit: float = 1.0) -> tuple[TestClient, LlmExtractor, Any]:
    meter = UsageMeter(PRICES)
    extractor = LlmExtractor(meter)
    composer = CountingComposer(meter)
    graph = AskGraph(
        extractor=extractor,
        evidence=FakeEvidenceTool(default=[CITATION]),
        competition=FakeCompetitionTool(COMPETITION),
        commute=FakeCommuteTool(COMMUTE),
        settings=FAST,
        data_version=FakeDataVersionTool(date(2026, 12, 1)),
        composer=composer,
    )
    ops = OpsServices(store=store, budget=DailyBudget(store, limit))
    return TestClient(create_app(lambda: graph, ops=ops)), extractor, composer


def _today_usage(store: MemoryOpsStore) -> dict[str, float]:
    return next(iter(store.usage.values()), {})


def test_ask_under_budget_calls_llm_and_charges_the_request() -> None:
    store = MemoryOpsStore()
    client, extractor, composer = _app(store)
    body = client.post("/api/ask", json={"question": QUESTION}).json()
    assert extractor.calls == 1 and composer.calls == 1
    assert body["llm_skipped"] is None and body["notice"] is None
    usage = _today_usage(store)
    assert usage["cost_usd"] == pytest.approx(EXTRACT_COST + ANSWER_COST)
    assert usage["llm_calls"] == 2 and usage["requests"] == 1


def test_ask_over_budget_skips_llm_but_returns_cards_and_fallback_answer() -> None:
    store = MemoryOpsStore()
    client, extractor, composer = _app(store, limit=0.5)
    store.add_usage(DailyBudget(store, 1).today(), 0.5, 10)
    resp = client.post("/api/ask", json={"question": QUESTION})
    assert resp.status_code == 200
    body = resp.json()
    assert extractor.calls == 0 and composer.calls == 0
    assert body["llm_skipped"] == DAILY_BUDGET
    assert body["notice"] == "오늘 사용량 한도에 도달해 근거 카드만 보여 드립니다"
    assert {c["kind"]: c["status"] for c in body["cards"]}["notice_checklist"] == "ok"
    assert body["answer"]["source"] == "fallback" and body["answer"]["reason"] == DAILY_BUDGET
    tools = {t["tool"]: t for t in body["tools_called"]}
    assert tools["answer_composer"]["error_type"] == DAILY_BUDGET
    assert "judgment_guard" not in tools
    assert body["usage"]["llm_calls"] == []
    assert _today_usage(store)["requests"] == 1  # 막힌 요청은 합계에 쓰지 않는다


def test_ask_when_budget_store_is_down_is_cards_only_not_an_error() -> None:
    store = SpyStore(fail=True)
    client, extractor, composer = _app(store)
    resp = client.post("/api/ask", json={"question": QUESTION})
    assert resp.status_code == 200
    body = resp.json()
    assert body["llm_skipped"] == BUDGET_UNAVAILABLE
    assert body["notice"] == LLM_SKIP_MESSAGES[BUDGET_UNAVAILABLE]
    assert extractor.calls == 0 and composer.calls == 0
    assert body["answer"]["reason"] == BUDGET_UNAVAILABLE


def _events(text: str) -> list[tuple[str, Any]]:
    out = []
    for frame in text.split("\n\n"):
        lines = [x for x in frame.splitlines() if not x.startswith(":")]
        event = next((x[7:] for x in lines if x.startswith("event: ")), None)
        data = next((x[6:] for x in lines if x.startswith("data: ")), None)
        if event and data:
            out.append((event, json.loads(data)))
    return out


def test_stream_over_budget_sends_notice_first_and_no_llm_delta() -> None:
    store = MemoryOpsStore()
    client, extractor, composer = _app(store, limit=0.01)
    store.add_usage(DailyBudget(store, 1).today(), 0.02, 1)
    events = _events(client.post("/api/ask/stream", json={"question": QUESTION}).text)
    names = [e for e, _ in events]
    assert names[0] == "notice"
    assert events[0][1] == {
        "code": DAILY_BUDGET,
        "message": "오늘 사용량 한도에 도달해 근거 카드만 보여 드립니다",
    }
    assert "answer_delta" not in names
    final = dict(events)["answer_final"]
    assert final["source"] == "fallback" and final["reason"] == DAILY_BUDGET
    assert dict(events)["done"]["llm_skipped"] == DAILY_BUDGET
    assert extractor.calls == 0 and composer.calls == 0


def test_stream_under_budget_charges_after_the_stream() -> None:
    store = MemoryOpsStore()
    client, extractor, composer = _app(store)
    events = _events(client.post("/api/ask/stream", json={"question": QUESTION}).text)
    assert "notice" not in [e for e, _ in events]
    assert dict(events)["done"]["llm_skipped"] is None
    assert extractor.calls == 1 and composer.calls == 1
    assert _today_usage(store)["cost_usd"] == pytest.approx(EXTRACT_COST + ANSWER_COST)


def test_log_lines_carry_skip_code_only(caplog: pytest.LogCaptureFixture) -> None:
    import logging

    caplog.set_level(logging.INFO)
    store = MemoryOpsStore()
    client, *_ = _app(store, limit=0.01)
    store.add_usage(DailyBudget(store, 1).today(), 0.02, 1)
    client.post("/api/ask", json={"question": QUESTION})
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert '"llm_skipped": "daily_budget"' in logged
    assert "신혼부부" not in logged and "0.02" not in logged
