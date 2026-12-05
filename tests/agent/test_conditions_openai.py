"""OpenAIExtractor: 가짜 클라이언트(네트워크 없음). 응답은 실제 SDK 타입으로 만든다."""

from __future__ import annotations

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from types import SimpleNamespace
from typing import Any

import httpx2
import openai
import pytest
from openai.types.responses import Response

from housing_rag.agent.conditions import (
    SYSTEM_PROMPT,
    ClaudeExtractor,
    ExtractedConditions,
    ExtractorBusy,
    ExtractorFellBack,
    ExtractorIncomplete,
    ExtractorParseError,
    ExtractorRefusal,
    ExtractorTimeout,
    OpenAIExtractor,
    RuleBasedExtractor,
    reporting_extract,
)
from housing_rag.llm.usage import PriceTable, UsageMeter

QUESTION = "세종 신혼부부 특별공급인데 배우자가 육아휴직 중이야. 최근 3년 경쟁률도 알려줘"
REQ = httpx2.Request("POST", "https://api.openai.com/v1/responses")

PARSED = {
    "region": "세종특별자치시",
    "supply_types": ["신혼부부"],
    "period_from": "2023-01-01",
    "period_to": None,
    "household_situations": ["배우자 육아휴직"],
    "commute_destination": None,
    "wants_childcare": False,
    "wants_competition": True,
    "wants_commute": False,
    "wants_similar_regions": False,
}


def make_response(
    *,
    text: str | None = None,
    refusal: str | None = None,
    status: str = "completed",
    incomplete_reason: str | None = None,
    phase: str | None = None,
    usage: dict[str, int] | None = None,
) -> Response:
    content: list[dict[str, Any]] = []
    if text is not None:
        content.append({"type": "output_text", "text": text, "annotations": []})
    if refusal is not None:
        content.append({"type": "refusal", "refusal": refusal})
    message: dict[str, Any] = {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": content,
    }
    if phase is not None:
        message["phase"] = phase
    u = usage or {"input": 120, "cached": 0, "output": 40, "reasoning": 0}
    return Response.model_validate(
        {
            "id": "resp_1",
            "created_at": 0,
            "model": "gpt-5.4-mini-2026-03-17",
            "object": "response",
            "output": [message],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "tools": [],
            "status": status,
            "incomplete_details": {"reason": incomplete_reason} if incomplete_reason else None,
            "usage": {
                "input_tokens": u["input"],
                "output_tokens": u["output"],
                "total_tokens": u["input"] + u["output"],
                "input_tokens_details": {"cached_tokens": u["cached"], "cache_write_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": u["reasoning"]},
            },
        }
    )


class FakeResponses:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def parse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeClient:
    def __init__(self, *outcomes: Any) -> None:
        self.responses = FakeResponses(list(outcomes))


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def extractor(client: FakeClient, **kwargs: Any) -> OpenAIExtractor:
    clock = kwargs.pop("clock", FakeClock())
    kwargs.setdefault("today", lambda: date(2026, 12, 4))
    return OpenAIExtractor(client, model="gpt-5.4-mini", clock=clock, sleep=clock.sleep, **kwargs)


def rate_limited(retry_after: str | None = None) -> openai.RateLimitError:
    headers = {"retry-after": retry_after} if retry_after else {}
    return openai.RateLimitError(
        "rate limited", response=httpx2.Response(429, headers=headers, request=REQ), body=None
    )


# --- 성공 경로 -------------------------------------------------------------------


def test_parse_success_uses_same_canonicalization_as_claude_path() -> None:
    client = FakeClient(make_response(text=json.dumps(PARSED, ensure_ascii=False)))
    ex = extractor(client)

    conditions, outcome = ex.extract_with_outcome(QUESTION)

    assert outcome.source == "llm" and outcome.reason is None
    assert conditions.region == "세종"  # canonical_region
    assert conditions.supply_types == ("신혼부부 특별공급",)  # 원문 표기
    assert conditions.household_situations == ("배우자 육아휴직",)
    assert conditions.wants_competition is True
    assert str(conditions.period_from) == "2023-01-01"
    assert ex.outcomes["llm"] == 1


def test_request_shape_structured_output_without_temperature() -> None:
    client = FakeClient(make_response(text=json.dumps(PARSED)))
    extractor(client, reasoning_effort="low", timeout_s=3.0).extract(QUESTION)

    call = client.responses.calls[0]
    assert call["model"] == "gpt-5.4-mini"
    assert call["instructions"].startswith(SYSTEM_PROMPT)
    assert "오늘은 2026-12-04이다" in call["instructions"]
    assert "2023-12-01" in call["instructions"]  # 최근 3년 예시가 규칙 기반과 같은 기준
    assert call["input"] == QUESTION
    assert call["text_format"] is ExtractedConditions
    assert call["parse_as"] is None  # SDK 파싱 대신 직접 검증(usage 보존)
    assert call["store"] is False
    assert call["reasoning"] == {"effort": "low"}
    assert call["timeout"] == pytest.approx(3.0)
    assert "temperature" not in call


def test_reasoning_omitted_when_effort_empty() -> None:
    client = FakeClient(make_response(text=json.dumps(PARSED)))
    extractor(client, reasoning_effort=None).extract(QUESTION)
    assert "reasoning" not in client.responses.calls[0]


def test_system_prompt_forbids_eligibility_judgement() -> None:
    assert "자격 여부는 판단하지 않는다" in SYSTEM_PROMPT


# --- 대체 경로 -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (make_response(refusal="I can't help with that."), "refusal"),
        (
            make_response(
                text='{"region": "세', status="incomplete", incomplete_reason="max_output_tokens"
            ),
            "incomplete:max_output_tokens",
        ),
        (make_response(text="not json"), "parse_error"),
        (make_response(text=json.dumps({"region": 3})), "parse_error"),
        (make_response(), "no_output"),
        (make_response(text=json.dumps(PARSED), phase="commentary"), "no_output"),
    ],
)
def test_refusal_and_parse_failures_fall_back_to_rules(response: Response, reason: str) -> None:
    ex = extractor(FakeClient(response))

    conditions, outcome = ex.extract_with_outcome(QUESTION)

    assert outcome.source == "fallback" and outcome.reason == reason
    assert conditions == RuleBasedExtractor().extract(QUESTION)
    assert ex.outcomes[f"fallback:{reason}"] == 1
    assert not hasattr(ex, "last_outcome")  # 공유 "마지막 결과"는 동시 호출에서 섞인다


def test_timeout_falls_back_after_bounded_retry() -> None:
    timeout = openai.APITimeoutError(request=REQ)
    client = FakeClient(timeout, timeout, timeout)
    ex = extractor(client, timeout_s=3.5, max_retries=1)

    conditions, outcome = ex.extract_with_outcome(QUESTION)

    assert outcome.reason == "timeout" and outcome.attempts == 2  # 최초 1 + 재시도 1
    assert len(client.responses.calls) == 2
    assert conditions == RuleBasedExtractor().extract(QUESTION)


def test_retry_only_within_deadline() -> None:
    clock = FakeClock()

    class SlowTimeout(FakeResponses):
        def parse(self, **kwargs: Any) -> Any:
            clock.now += kwargs["timeout"]  # 남은 시간을 다 쓰고 타임아웃
            return super().parse(**kwargs)

    client = FakeClient()
    client.responses = SlowTimeout([openai.APITimeoutError(request=REQ)] * 3)
    ex = extractor(client, clock=clock, timeout_s=3.5, max_retries=3)

    _, outcome = ex.extract_with_outcome(QUESTION)

    assert outcome.reason == "timeout"
    assert len(client.responses.calls) == 1  # 마감이 지나 재시도하지 않는다


def test_rate_limit_retry_honours_retry_after_then_succeeds() -> None:
    clock = FakeClock()
    client = FakeClient(rate_limited("1"), make_response(text=json.dumps(PARSED)))
    ex = extractor(client, clock=clock, timeout_s=3.5, max_retries=1)

    conditions, outcome = ex.extract_with_outcome(QUESTION)

    assert outcome.source == "llm" and outcome.attempts == 2
    assert clock.sleeps == [1.0]
    assert conditions.region == "세종"
    assert client.responses.calls[1]["timeout"] == pytest.approx(2.5)  # 남은 시간만 준다


def test_retry_after_beyond_deadline_falls_back_without_waiting() -> None:
    clock = FakeClock()
    client = FakeClient(rate_limited("30"))
    _, outcome = extractor(client, clock=clock).extract_with_outcome(QUESTION)
    assert outcome.reason == "rate_limited"
    assert clock.sleeps == []


def test_fatal_errors_are_raised_not_hidden() -> None:
    auth = openai.AuthenticationError(
        "bad key", response=httpx2.Response(401, request=REQ), body=None
    )
    with pytest.raises(openai.AuthenticationError):
        extractor(FakeClient(auth)).extract(QUESTION)


# --- 사용량 기록 -----------------------------------------------------------------


def test_usage_recorded_without_question_text(caplog: pytest.LogCaptureFixture) -> None:
    prices = PriceTable.from_dict(
        {"openai": {"gpt-5.4-mini": {"input": 1.0, "cached_input": 0.1, "output": 10.0}}}
    )
    meter = UsageMeter(prices)
    usage = {"input": 1000, "cached": 200, "output": 100, "reasoning": 30}
    client = FakeClient(make_response(refusal="no", usage=usage))
    with caplog.at_level(logging.DEBUG):
        extractor(client, meter=meter).extract(QUESTION)

    (rec,) = meter.records
    assert (rec.provider, rec.model, rec.operation) == ("openai", "gpt-5.4-mini", "extract")
    assert (rec.input_tokens, rec.cached_tokens, rec.output_tokens) == (1000, 200, 100)
    assert rec.reasoning_tokens == 30
    assert rec.response_model == "gpt-5.4-mini-2026-03-17"
    # (800*1 + 200*0.1 + 100*10) / 1e6
    assert rec.cost_usd == pytest.approx(0.00182)
    for text in (repr(meter.as_dicts()), caplog.text):
        assert "육아휴직" not in text and "세종" not in text


def test_failed_call_recorded_with_error_type_only() -> None:
    meter = UsageMeter()
    client = FakeClient(openai.APITimeoutError(request=REQ))
    extractor(client, meter=meter, max_retries=0).extract(QUESTION)
    (rec,) = meter.records
    assert rec.ok is False and rec.error_type == "APITimeoutError"
    assert rec.input_tokens == 0 and rec.cost_usd is None


# --- 호출별 출처(동시성 안전)·그래프 연결 ---------------------------------------


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (make_response(refusal="no"), ExtractorRefusal),
        (
            make_response(text="{", status="incomplete", incomplete_reason="max_output_tokens"),
            ExtractorIncomplete,
        ),
        (make_response(text="not json"), ExtractorParseError),
    ],
)
def test_extract_or_raise_surfaces_fallback_with_rule_result(
    response: Response, error: type[ExtractorFellBack]
) -> None:
    ex = extractor(FakeClient(response))
    with pytest.raises(error) as info:
        ex.extract_or_raise(QUESTION)
    assert info.value.conditions == RuleBasedExtractor().extract(QUESTION)
    assert info.value.outcome.source == "fallback"
    assert "육아휴직" not in str(info.value)  # 메시지에 질문 원문 없음


def test_extract_or_raise_returns_conditions_on_llm_success() -> None:
    ex = extractor(FakeClient(make_response(text=json.dumps(PARSED))))
    assert ex.extract_or_raise(QUESTION).region == "세종"


def test_extract_keeps_protocol_and_never_raises_on_fallback() -> None:
    ex = extractor(FakeClient(make_response(refusal="no")))
    assert ex.extract(QUESTION) == RuleBasedExtractor().extract(QUESTION)


def test_reporting_extract_picks_strict_method_when_available() -> None:
    rules = RuleBasedExtractor()
    assert reporting_extract(rules) == rules.extract
    ex = extractor(FakeClient())
    assert reporting_extract(ex) == ex.extract_or_raise


class ByQuestion(FakeResponses):
    """질문에 "거절"이 들어 있으면 거절, 아니면 성공. 응답 순서를 섞으려고 잠깐 잔다."""

    def parse(self, **kwargs: Any) -> Any:
        time.sleep(0.001 * (hash(kwargs["input"]) % 5))
        if "거절" in kwargs["input"]:
            return make_response(refusal="no")
        return make_response(text=json.dumps(PARSED))


def test_outcomes_are_per_call_under_concurrency() -> None:
    client = FakeClient()
    client.responses = ByQuestion([])
    ex = OpenAIExtractor(client, model="m", today=lambda: date(2026, 12, 4))
    questions = [f"세종 {i} {'거절' if i % 3 == 0 else ''}" for i in range(60)]

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(ex.extract_with_outcome, questions))

    for q, (_, outcome) in zip(questions, results, strict=True):
        expected = "fallback" if "거절" in q else "llm"
        assert outcome.source == expected, q
    assert ex.outcomes["fallback:refusal"] == 20 and ex.outcomes["llm"] == 40


async def test_graph_call_tool_records_fallback_as_not_ok() -> None:
    """그래프 한 줄 변경(reporting_extract)을 넣으면 tools_called가 대체를 드러낸다."""
    from housing_rag.agent.graph import Bulkhead, call_tool

    ex = extractor(FakeClient(make_response(refusal="no")))
    value, record = await call_tool(
        "condition_extractor", Bulkhead("t", 1), reporting_extract(ex), QUESTION, timeout_s=4.0
    )
    assert value is None
    assert record.ok is False and record.error_type == "ExtractorRefusal"


def test_claude_extractor_reports_refusal() -> None:
    response = SimpleNamespace(stop_reason="refusal", parsed_output=None)
    client = SimpleNamespace(messages=SimpleNamespace(parse=lambda **_: response))
    ex = ClaudeExtractor(client)
    conditions, outcome = ex.extract_with_outcome(QUESTION)
    assert outcome.reason == "refusal" and conditions == RuleBasedExtractor().extract(QUESTION)
    with pytest.raises(ExtractorRefusal):
        ex.extract_or_raise(QUESTION)


# --- 벽시계 마감 -----------------------------------------------------------------


class Hanging(FakeResponses):
    """release될 때까지 응답하지 않는다(바이트가 조금씩 와서 httpx 단계별 타임아웃이 안 걸리는
    상황). 풀리면 사용량이 있는 응답을 돌려준다."""

    def __init__(self) -> None:
        super().__init__([])
        self.release = threading.Event()

    def parse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        self.release.wait(10)
        return make_response(
            text=json.dumps(PARSED), usage={"input": 100, "cached": 0, "output": 10, "reasoning": 0}
        )


def test_wall_clock_deadline_is_enforced_even_if_sdk_hangs() -> None:
    client = FakeClient()
    client.responses = hanging = Hanging()
    meter = UsageMeter(
        PriceTable.from_dict({"openai": {"m": {"input": 1.0, "cached_input": 0.1, "output": 2.0}}})
    )
    ex = OpenAIExtractor(client, model="m", timeout_s=0.3, max_retries=3, meter=meter)

    started = time.monotonic()
    conditions, outcome = ex.extract_with_outcome(QUESTION)
    elapsed = time.monotonic() - started

    assert elapsed < 1.0  # 그래프 4초 예산 안: 마감 0.3초 + 규칙 기반
    assert outcome.source == "fallback" and outcome.reason == "timeout"
    assert outcome.attempts == 1 and len(hanging.calls) == 1  # 마감이 지나 재시도 없음
    assert conditions == RuleBasedExtractor().extract(QUESTION)
    assert meter.records == []  # 아직 끝나지 않았다
    with pytest.raises(ExtractorTimeout):
        ex.extract_or_raise(QUESTION)

    hanging.release.set()
    for _ in range(200):
        if len(meter.records) == 2 and ex.inflight == 0:
            break
        time.sleep(0.01)
    # 버려진 시도도 끝나면 과금되므로 사용량을 남긴다
    assert [r.error_type for r in meter.records] == ["DeadlineExceeded"] * 2
    assert meter.records[0].input_tokens == 100
    assert meter.records[0].cost_usd == pytest.approx((100 * 1.0 + 10 * 2.0) / 1e6)
    assert ex.inflight == 0


def test_abandoned_attempts_cap_new_calls() -> None:
    client = FakeClient()
    client.responses = hanging = Hanging()
    ex = OpenAIExtractor(client, model="m", timeout_s=0.1, max_inflight=1)
    try:
        assert ex.extract_with_outcome(QUESTION)[1].reason == "timeout"
        _, outcome = ex.extract_with_outcome(QUESTION)
        assert outcome.reason == "busy" and outcome.attempts == 0
        assert len(hanging.calls) == 1  # 새 요청을 띄우지 않았다
        with pytest.raises(ExtractorBusy):
            ex.extract_or_raise(QUESTION)
    finally:
        hanging.release.set()
