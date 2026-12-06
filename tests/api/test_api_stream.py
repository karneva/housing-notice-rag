"""/api/ask/stream(SSE)·/api/ask 답변·사용량·정적 화면 테스트. 답변 생성기는 가짜다.

- 이벤트 순서와 내용 (conditions → card… → cards_done → answer_delta… → answer_final → usage → done)
- 검증 실패 시 대체 답변과 사유
- 연결이 끊기면 그래프·답변 생성 취소
- 로그에 질문 원문·가구 조건이 남지 않음
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from housing_rag.agent.answer import (
    AnswerDraft,
    AnswerInput,
    DraftDelta,
    DraftDone,
    build_answer_input,
    validate_draft,
)
from housing_rag.agent.cards import Card
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import (
    FakeCommuteTool,
    FakeCompetitionTool,
    FakeDataVersionTool,
    FakeEvidenceTool,
)
from housing_rag.agent.graph import AgentSettings, AskGraph, AskResult, RequestBudgetExceeded
from housing_rag.api.app import (
    RESPONSE_EXAMPLES,
    EventStreamResponse,
    RateLimiter,
    _event_stream,
    create_app,
)
from housing_rag.domain import (
    Citation,
    CommuteOption,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    NoticeCounts,
)
from housing_rag.llm.usage import PriceTable, UsageMeter

# 가구 조건이 든 질문. 이 문자열(과 가구 상황 표현)은 어떤 로그에도 나오면 안 된다.
SECRET_MARK = "배우자가 육아휴직 중이고 연봉 4321만원"
QUESTION = (
    f"세종 신혼부부 특별공급 확인 항목 알려줘. {SECRET_MARK}. 경쟁률도 비교해줘. "
    "직장은 정부세종청사 근처야."
)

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
    tool_timeout_s=0.3, extractor_timeout_s=0.3, request_budget_s=3.0, answer_timeout_s=1.0
)

GOOD = {
    "sentences": [
        {
            "section": "요약",
            "text": "공고 N-SJ-1의 7쪽 Ⅲ-2 항목을 정정공고 v2 문구 기준으로 확인하세요.",
            "citations": [1],
        },
        # 통근도 물었다 → 다른 첫머리 바로 다음 문장에 통근 결과 (missing_commute_lead)
        {
            "section": "요약",
            "text": "단지 C-101에서 노선 B1로 정부세종청사까지 갈아타지 않고 갈 수 있습니다.",
            "citations": [5],
        },
        {"section": "경쟁률", "text": "세종 종합 경쟁률은 5.00대 1입니다.", "citations": [3]},
    ],
    "missing_info": ["육아휴직 중 소득 증빙은 공고 원문에서 확인하세요."],
}
BAD = {  # 근거에 없는 숫자(합산) → 검증 실패 → 대체 답변
    "sentences": [
        {"section": "경쟁률", "text": "모두 합친 경쟁률은 7.25대 1입니다.", "citations": [3]}
    ],
    "missing_info": [],
}


class FakeComposer:
    def __init__(
        self,
        draft: dict[str, Any] = GOOD,
        *,
        block: bool = False,
        meter: UsageMeter | None = None,
    ) -> None:
        self.raw = json.dumps(draft, ensure_ascii=False)
        self.block = block
        self.meter = meter
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def stream(self, _input: AnswerInput):  # noqa: ANN201
        self.started.set()
        try:
            for i in range(0, len(self.raw), 10):
                yield DraftDelta(self.raw[i : i + 10])
                await asyncio.sleep(0)
                if self.block and i >= len(self.raw) // 2:  # 보이는 글이 나간 뒤 멈춘다
                    await asyncio.Event().wait()
            if self.meter is not None:
                self.meter.record(
                    provider="openai",
                    model="gpt-6.2-sol",
                    operation="answer",
                    input_tokens=3000,
                    cached_tokens=2048,
                    output_tokens=700,
                    latency_ms=1234.5,
                )
            yield DraftDone("completed", text=self.raw, model="fake")
        except asyncio.CancelledError:
            self.cancelled.set()
            raise


def make_graph(composer: Any = None) -> AskGraph:
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=FakeEvidenceTool(default=[CITATION]),
        competition=FakeCompetitionTool(COMPETITION),
        commute=FakeCommuteTool(COMMUTE),
        settings=FAST,
        data_version=FakeDataVersionTool(date(2026, 12, 1)),
        composer=composer,
    )


def client_for(composer: Any = None, **kwargs: Any) -> TestClient:
    return TestClient(create_app(lambda: make_graph(composer), **kwargs))


def parse_sse(text: str) -> list[tuple[str, Any]]:
    events = []
    for frame in text.split("\n\n"):
        lines = [line for line in frame.split("\n") if line and not line.startswith(":")]
        if not lines:
            continue
        name = next(line[7:] for line in lines if line.startswith("event: "))
        data = "\n".join(line[6:] for line in lines if line.startswith("data: "))
        events.append((name, json.loads(data)))
    return events


# --- SSE ----------------------------------------------------------------------


def test_stream_event_order_and_payloads() -> None:
    resp = client_for(FakeComposer()).post(
        "/api/ask/stream", json={"question": QUESTION}, headers={"X-Request-ID": "sse-1"}
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["cache-control"].startswith("no-cache")
    assert resp.headers["X-Request-ID"] == "sse-1"
    events = parse_sse(resp.text)
    names = [n for n, _ in events]

    assert names[0] == "conditions"
    assert names[1:4] == ["card", "card", "card"]
    assert names[4] == "cards_done"
    assert names[-3:] == ["answer_final", "usage", "done"]
    assert set(names[5:-3]) == {"answer_delta"}

    data = dict(events)
    assert data["conditions"]["region"] == "세종"
    assert {d["kind"] for n, d in events if n == "card"} == {
        "notice_checklist",
        "competition",
        "commute",
    }
    assert data["cards_done"] == {"status": "ok", "data_as_of": "2026-12-01"}
    final = data["answer_final"]
    assert final["source"] == "llm" and final["reason"] is None
    draft = "".join(d["text"] for n, d in events if n == "answer_delta")
    assert final["text"].startswith(draft)
    chip = final["citations"][0]
    assert (chip["notice_id"], chip["notice_version"], chip["page_label"], chip["item_no"]) == (
        "N-SJ-1",
        2,
        "7쪽",
        "Ⅲ-2",
    )
    assert "자격 판정" in final["disclaimer"]
    assert data["usage"]["timings"]["first_token_ms"] is not None
    assert data["done"]["request_id"] == "sse-1" and data["done"]["status"] == "ok"
    assert any(c["tool"] == "answer_composer" for c in data["done"]["tools_called"])


def test_stream_validation_failure_sends_fallback_with_reason() -> None:
    events = parse_sse(
        client_for(FakeComposer(BAD)).post("/api/ask/stream", json={"question": QUESTION}).text
    )
    final = dict(events)["answer_final"]
    assert final["source"] == "fallback"
    assert final["reason"] == "validation_failed"
    assert "ungrounded_number" in final["problems"]
    assert "7.25" not in final["text"]
    assert final["sentences"]  # 카드 근거로 만든 문장


def test_stream_without_composer_has_no_answer_events() -> None:
    names = [
        n
        for n, _ in parse_sse(
            client_for().post("/api/ask/stream", json={"question": QUESTION}).text
        )
    ]
    assert "answer_delta" not in names and "answer_final" not in names
    assert names[-2:] == ["usage", "done"]


def test_stream_budget_exceeded_is_error_event() -> None:
    class Slow:
        async def run(self, question: str, overrides: Any = None) -> AskResult:
            raise RequestBudgetExceeded

    resp = TestClient(create_app(lambda: Slow())).post("/api/ask/stream", json={"question": "세종"})
    assert resp.status_code == 200
    events = parse_sse(resp.text)
    assert [n for n, _ in events] == ["error"]
    assert events[0][1]["error"] == "request_timeout"


def test_stream_with_run_only_runner_emits_cards() -> None:
    graph = make_graph()

    class RunOnly:
        async def run(self, question: str, overrides: Any = None) -> AskResult:
            return await graph.run(question, overrides)

    names = [
        n
        for n, _ in parse_sse(
            TestClient(create_app(lambda: RunOnly()))
            .post("/api/ask/stream", json={"question": QUESTION})
            .text
        )
    ]
    assert names == ["conditions", "card", "card", "card", "cards_done", "usage", "done"]


def test_stream_input_validation_and_rate_limit() -> None:
    client = client_for(FakeComposer(), rate_limiter=RateLimiter(max_requests=1, window_s=60))
    assert client.post("/api/ask/stream", json={"question": ""}).status_code == 422
    resp = client.post("/api/ask/stream", json={"question": QUESTION})
    assert resp.status_code == 429  # 잘못된 요청도 횟수에 들어간다


# --- 연결 끊김 → 취소 ------------------------------------------------------------


async def test_generator_close_cancels_graph_and_llm() -> None:
    composer = FakeComposer(block=True)
    frames = _event_stream(make_graph(composer), QUESTION, None, "rid-1")
    seen = []
    async for frame in frames:
        seen.append(frame.splitlines()[0])
        if frame.startswith("event: answer_delta"):
            break
    await frames.aclose()
    # 답변 한도(1초)보다 훨씬 빨리 취소된다
    await asyncio.wait_for(composer.cancelled.wait(), 0.5)
    assert seen[-1] == "event: answer_delta" and "event: answer_final" not in seen


async def test_client_disconnect_cancels_upstream() -> None:
    composer = FakeComposer(block=True)
    response = EventStreamResponse(_event_stream(make_graph(composer), QUESTION, None, "rid-2"))
    sent: list[dict[str, Any]] = []
    disconnect = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if b"answer_delta" in message.get("body", b""):
            disconnect.set()  # 첫 답변 토막을 받은 뒤 클라이언트가 끊는다

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    await asyncio.wait_for(response(scope, receive, send), 0.5)  # 답변 한도(1초) 전에 끝난다
    assert composer.cancelled.is_set()
    bodies = b"".join(m.get("body", b"") for m in sent)
    assert b"answer_final" not in bodies


async def test_disconnect_while_send_is_pending_still_cancels_upstream(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """끊김 통지가 send() 대기 중에 오면 생성기는 yield에 멈춰 있다 → 그래도 닫혀서 취소돼야 한다.

    (리뷰: 실제 uvicorn에서 9번 중 1번 끊김 뒤에도 답변 생성이 끝까지 돌고 ask_cancelled도
    ask_completed도 남지 않았다. 미들웨어를 거친 send가 막힌 사이 취소가 걸린 경우와 같다.)
    """
    caplog.set_level(logging.INFO, logger="housing_rag.api")
    composer = FakeComposer(block=True)
    response = EventStreamResponse(_event_stream(make_graph(composer), QUESTION, None, "rid-3"))
    disconnect = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if b"answer_delta" in message.get("body", b""):
            disconnect.set()
            await asyncio.Event().wait()  # 이 프레임을 보내는 중에 끊긴다

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    await asyncio.wait_for(response(scope, receive, send), 0.5)
    await asyncio.wait_for(composer.cancelled.wait(), 0.5)
    assert any("ask_cancelled" in r.getMessage() for r in caplog.records)


async def test_stalled_send_without_disconnect_notice_cancels_upstream() -> None:
    """끊김 통지가 오지 않고 send()가 멈추면 send_stall_s 뒤 끊긴 것으로 보고 멈춘다."""
    composer = FakeComposer(block=True)
    response = EventStreamResponse(_event_stream(make_graph(composer), QUESTION, None, "rid-4"))
    response.send_stall_s = 0.2

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()  # 끊김 통지가 오지 않는다
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if b"answer_delta" in message.get("body", b""):
            await asyncio.Event().wait()  # 클라이언트가 더 읽지 않는다

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    await asyncio.wait_for(response(scope, receive, send), 0.8)  # 답변 한도(1초) 전에 끝난다
    assert composer.cancelled.is_set()


# --- JSON 응답의 답변·사용량 ---------------------------------------------------


def test_json_ask_includes_answer_and_usage() -> None:
    meter = UsageMeter(PriceTable.load())
    body = (
        client_for(FakeComposer(meter=meter)).post("/api/ask", json={"question": QUESTION}).json()
    )
    assert body["answer"]["source"] == "llm"
    usage = body["usage"]
    (call,) = usage["llm_calls"]
    assert (call["operation"], call["input_tokens"], call["cached_tokens"]) == (
        "answer",
        3000,
        2048,
    )
    # (3000 - 2048) × 2.00 + 2048 × 0.10 + 700 × 10.00 (USD / 100만 토큰, prices.toml)
    expected = (952 * 2.0 + 2048 * 0.1 + 700 * 10.0) / 1e6
    assert usage["cost_usd"] == pytest.approx(expected, abs=1e-6)
    assert usage["cost_is_lower_bound"] is False
    steps = {s["step"] for s in usage["steps"]}
    assert {"condition_extractor", "notice_evidence", "answer_composer"} <= steps
    t = usage["timings"]
    assert t["first_card_ms"] <= t["cards_ms"] <= t["total_ms"]


def test_json_ask_without_composer_keeps_contract() -> None:
    body = client_for().post("/api/ask", json={"question": QUESTION}).json()
    assert body["answer"] is None
    assert body["usage"]["llm_calls"] == [] and body["usage"]["cost_usd"] == 0.0
    assert len(body["cards"]) == 3


# --- 로그 ----------------------------------------------------------------------


def test_no_question_text_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    for draft in (GOOD, BAD):
        client = client_for(FakeComposer(draft))
        assert client.post("/api/ask", json={"question": QUESTION}).status_code == 200
        assert client.post("/api/ask/stream", json={"question": QUESTION}).status_code == 200
    logged = "\n".join(
        r.getMessage() + " " + json.dumps(r.__dict__, default=str, ensure_ascii=False)
        for r in caplog.records
    )
    assert "ask_completed" in logged and "answer_composer" in logged
    for fragment in (SECRET_MARK, "육아휴직", "4321", "신혼부부", QUESTION[:20]):
        assert fragment not in logged
    completed = [
        json.loads(r.getMessage()) for r in caplog.records if "ask_completed" in r.getMessage()
    ]
    assert {c["answer_source"] for c in completed} == {"llm", "fallback"}
    assert {c.get("stream") for c in completed} == {True, False}


# --- 화면 ----------------------------------------------------------------------


def test_index_page_served_with_disclaimer_and_csp() -> None:
    client = client_for()
    resp = client.get("/")
    assert resp.status_code == 200 and resp.headers["content-type"].startswith("text/html")
    assert "자격 판정이 아니라 확인 항목 안내입니다" in resp.text
    assert '<html lang="ko">' in resp.text
    csp = resp.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "connect-src 'self'" in csp
    # 외부 CDN 없음: 외부 주소는 안내 링크(청약홈) 하나뿐이고 스크립트·스타일은 같은 출처다.
    assert "http://" not in resp.text
    assert re.findall(r"https://[^\s\"<]+", resp.text) == ["https://www.applyhome.co.kr"]
    assert not re.search(r"<(?:script|link)\s[^>]*(?:src|href)=\"https?:", resp.text)
    js = client.get("/static/app.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert "/api/ask/stream" in js.text and "innerHTML" not in js.text
    assert client.get("/static/app.css").status_code == 200
    for bad in ("../app.py", "app.py", "%2e%2e%2fapp.py", "x.html"):
        assert client.get(f"/static/{bad}").status_code == 404


# --- OpenAPI 예시 ---------------------------------------------------------------


@pytest.mark.parametrize("name", ["normal", "partial_failure"])
def test_openapi_answer_example_passes_validation(name: str) -> None:
    value = RESPONSE_EXAMPLES[name]["value"]
    cards = TypeAdapter(list[Card]).validate_python(value["cards"])
    answer_input = build_answer_input(cards, date.fromisoformat(value["data_as_of"]))
    answer = value["answer"]
    draft = AnswerDraft.model_validate(
        {"sentences": answer["sentences"], "missing_info": answer["missing_info"]}
    )
    assert validate_draft(draft, answer_input) == []
    assert [c["id"] for c in answer["citations"]] == [s.id for s in answer_input.sources]


def test_openapi_lists_stream_endpoint() -> None:
    spec = client_for().get("/openapi.json").json()
    op = spec["paths"]["/api/ask/stream"]["post"]
    assert "text/event-stream" in op["responses"]["200"]["content"]
