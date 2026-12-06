"""운영 조립이 판정 검사(agent.guard)를 답변 생성기 옆에 붙이고 /api/health에 알리는지.

- OPENAI_API_KEY가 있으면 OpenAI 분류기가 붙는다(네트워크 접속 없이 클라이언트만).
  모델은 OPENAI_GUARD_MODEL, 없으면 OPENAI_ANSWER_MODEL 값.
- 답변 생성기가 없으면 LLM 검사도 돌지 않는다(guard_enabled=false).
- GUARD_REGEX_ADDRESSED_DEFAULT 기본 auto: LLM 검사가 붙으면 규칙 (7) 끔, 아니면 켬.
  health는 실제 값(guard_regex_addressed_default)과 설정(guard_regex_addressed_setting)을 보인다.
- 설정 오류는 조용히 정규식만으로 내려가지 않는다(fail safe). GUARD_FAIL_MODE가 closed(기본)거나
  읽을 수 없으면 답변 생성기를 붙이지 않고(카드만, answer_enabled=false), health에
  guard_error(종류 코드)를 보인다. open이면 정규식만으로 답한다. 비밀값은 health·로그에 없다.
- 요청 응답의 usage에 guard 호출(토큰·비용)과 judgment_guard 단계가 실린다.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from housing_rag import composition as comp
from housing_rag.agent import answer as answer_mod
from housing_rag.agent import guard as guard_mod
from housing_rag.agent.answer import AnswerInput, DraftDone, fallback_answer
from housing_rag.agent.guard import JudgmentGuard, OpenAIJudgmentClassifier
from housing_rag.llm.usage import PriceTable, UsageMeter

FAKE_KEY = "sk-test-guard-compose-0000"
QUESTION = "세종 신혼부부 특별공급 확인 항목 알려줘. 배우자 육아휴직 중이야."
BASE = {"OPENAI_API_KEY": FAKE_KEY, "LLM_PROVIDER": "rule", "OPENAI_ANSWER_MODEL": "answer-m"}


def info(env: dict[str, str]) -> dict[str, Any]:
    return comp.describe(comp.ServingConfig.from_env(env), env)


def test_health_reports_guard_model_without_secret() -> None:
    body = info(BASE)
    assert body["guard_enabled"] is True and body["guard_model"] == "answer-m"
    assert body["guard_fail_mode"] == "closed"
    # auto: LLM 검사가 실제로 붙었으니 규칙 (7) 끔
    assert body["guard_regex_addressed_default"] is False
    assert body["guard_regex_addressed_setting"] == "auto"
    assert "guard_error" not in body and body["answer_enabled"] is True
    assert FAKE_KEY not in json.dumps(body, ensure_ascii=False)
    assert info({**BASE, "OPENAI_GUARD_MODEL": "guard-m"})["guard_model"] == "guard-m"


@pytest.mark.parametrize(
    "extra",
    [
        {"GUARD_PROVIDER": "off"},
        {"ANSWER_PROVIDER": "off"},  # 답변이 없으면 검사할 초안도 없다
        {"GUARD_FAIL_MODE": "maybe"},  # 설정 오류 → 답변 차단 (아래)
    ],
)
def test_health_guard_disabled(extra: dict[str, str]) -> None:
    body = info({**BASE, **extra})
    assert body["guard_enabled"] is False and "guard_model" not in body
    assert FAKE_KEY not in json.dumps(body, ensure_ascii=False)


def test_health_rule7_on_without_llm_guard() -> None:
    body = info({**BASE, "GUARD_PROVIDER": "off"})
    assert body["guard_regex_addressed_default"] is True  # auto + LLM 없음 → 켬
    assert body["answer_enabled"] is True and "guard_error" not in body
    explicit = info({**BASE, "GUARD_REGEX_ADDRESSED_DEFAULT": "on"})
    assert explicit["guard_enabled"] is True and explicit["guard_regex_addressed_default"] is True
    assert info({"LLM_PROVIDER": "rule"})["guard_regex_addressed_default"] is True  # 키 없음


@pytest.mark.parametrize(
    ("extra", "kind"),
    [
        ({"GUARD_PROVIDER": "gemini"}, "invalid:GUARD_PROVIDER"),
        ({"GUARD_TIMEOUT_S": "fast"}, "invalid:GUARD_TIMEOUT_S"),
        ({"GUARD_MAX_OUTPUT_TOKENS": "0"}, "invalid:GUARD_MAX_OUTPUT_TOKENS"),
        ({"GUARD_REGEX_ADDRESSED_DEFAULT": "maybe"}, "invalid:GUARD_REGEX_ADDRESSED_DEFAULT"),
        ({"GUARD_FAIL_MODE": "maybe"}, "invalid:GUARD_FAIL_MODE"),  # 읽을 수 없으면 closed
        ({"GUARD_PROVIDER": "anthropic"}, "missing_key:ANTHROPIC_API_KEY"),
        ({"GUARD_PROVIDER": "gemini", "GUARD_FAIL_MODE": "closed"}, "invalid:GUARD_PROVIDER"),
    ],
)
def test_misconfigured_guard_fail_closed_blocks_answers(
    extra: dict[str, str], kind: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="housing_rag.composition")
    env = {**BASE, **extra}
    body = info(env)
    assert body["answer_enabled"] is False and "answer_model" not in body
    assert body["guard_error"] == kind and body["answer_disabled_reason"] == "guard_error"
    assert body["guard_enabled"] is False and body["guard_fail_mode"] == "closed"
    built = comp.build_components(env, warm=False)
    try:
        assert built.graph.composer is None  # 카드만
        assert built.graph.guard.blocks_answers
    finally:
        built.close()
    errors = [r.getMessage() for r in caplog.records if "misconfigured" in r.getMessage()]
    assert errors and all(kind in m and "NOT attached" in m for m in errors)
    assert FAKE_KEY not in caplog.text and FAKE_KEY not in json.dumps(body, ensure_ascii=False)


def test_misconfigured_guard_fail_open_keeps_answers_with_regex_only() -> None:
    env = {**BASE, "GUARD_PROVIDER": "gemini", "GUARD_FAIL_MODE": "open"}
    body = info(env)
    assert body["answer_enabled"] is True and body["guard_error"] == "invalid:GUARD_PROVIDER"
    assert body["guard_enabled"] is False and body["guard_regex_addressed_default"] is True
    assert "answer_disabled_reason" not in body


def test_graph_refuses_composer_when_guard_blocks() -> None:
    from housing_rag.agent.guard import misconfigured_guard

    built = comp.build_components(
        {"LLM_PROVIDER": "rule"},
        warm=False,
        composer=CopyComposer(),
        guard=misconfigured_guard({}, "invalid:GUARD_TIMEOUT_S"),
    )
    try:
        assert built.graph.composer is None
    finally:
        built.close()


def test_no_key_means_regex_only_guard_attached() -> None:
    built = comp.build_components({"LLM_PROVIDER": "rule"}, warm=False)
    try:
        assert built.graph.guard is not None and not built.graph.guard.enabled
    finally:
        built.close()
    assert info({"LLM_PROVIDER": "rule"})["guard_enabled"] is False


def test_key_attaches_openai_guard_without_network() -> None:
    built = comp.build_components({**BASE, "GUARD_REGEX_ADDRESSED_DEFAULT": "off"}, warm=False)
    try:
        guard = built.graph.guard
        assert isinstance(guard.classifier, OpenAIJudgmentClassifier)
        assert guard.regex_addressed_default is False
    finally:
        built.close()


def test_serving_app_logs_guard_error_once_and_health_shows_kind(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO", logger="housing_rag.composition")
    app = comp.create_serving_app({**BASE, "GUARD_TIMEOUT_S": FAKE_KEY}, warm=False)
    with TestClient(app) as http:
        before = http.get("/api/health").json()
        body = http.post("/api/ask", json={"question": QUESTION}).json()
        after = http.get("/api/health").json()
    for health in (before, after):
        assert health["answer_enabled"] is False
        assert health["guard_error"] == "invalid:GUARD_TIMEOUT_S"
    assert body["answer"] is None and body["cards"]  # 카드만
    errors = [r for r in caplog.records if "misconfigured" in r.getMessage()]
    assert len(errors) == 1  # 시작할 때 한 번
    assert FAKE_KEY not in caplog.text
    assert FAKE_KEY not in json.dumps([before, body, after], ensure_ascii=False)


class CopyComposer:
    """카드 근거를 옮긴 초안(검증 통과)을 내는 가짜 답변 생성기."""

    model = "fake-answer"

    async def stream(self, answer_input: AnswerInput):
        fb = fallback_answer(answer_input, "x")
        draft = {"sentences": [s.model_dump() for s in fb.sentences], "missing_info": []}
        yield DraftDone("completed", text=json.dumps(draft, ensure_ascii=False), model="fake")


class OkClient:
    """모든 문장을 안내로 분류하는 가짜 OpenAI 클라이언트."""

    def __init__(self) -> None:
        self.responses = self
        self.calls = 0

    def create(self, **request: Any) -> Any:
        from types import SimpleNamespace

        self.calls += 1
        n = len(json.loads(request["input"][1]["content"][0]["text"])["sentences"])
        verdicts = [{"index": i, "verdict": "ok", "reason_code": "fact"} for i in range(n)]
        text = json.dumps({"verdicts": verdicts})
        return SimpleNamespace(
            status="completed",
            model="guard-m",
            output=[
                SimpleNamespace(
                    type="message",
                    phase=None,
                    content=[SimpleNamespace(type="output_text", text=text)],
                )
            ],
            usage={"input_tokens": 2000, "output_tokens": 50},
        )


def test_request_usage_includes_guard_call_and_step(monkeypatch: pytest.MonkeyPatch) -> None:
    client = OkClient()
    prices = PriceTable.from_dict({"openai": {"guard-m": {"input": 1.0, "output": 4.0}}})
    clf = OpenAIJudgmentClassifier(client, model="guard-m", meter=UsageMeter(prices))
    monkeypatch.setattr(answer_mod, "build_answer_composer", lambda *a, **k: CopyComposer())
    monkeypatch.setattr(
        guard_mod, "build_judgment_guard", lambda *a, **k: JudgmentGuard(clf, model="guard-m")
    )
    app = comp.create_serving_app({"LLM_PROVIDER": "rule"}, warm=False)
    with TestClient(app) as http:
        before = http.get("/api/health").json()
        body = http.post("/api/ask", json={"question": QUESTION}).json()
        after = http.get("/api/health").json()
    assert before["guard_enabled"] is True and before["guard_model"] == "guard-m"
    assert after["guard_enabled"] is True and after["graph_built"] is True
    assert body["answer"]["source"] == "llm" and client.calls == 1
    guard_calls = [c for c in body["usage"]["llm_calls"] if c["operation"] == "guard"]
    assert len(guard_calls) == 1
    assert guard_calls[0]["cost_usd"] == pytest.approx(2000 / 1e6 + 50 * 4 / 1e6)
    steps = [s["step"] for s in body["usage"]["steps"]]
    assert "judgment_guard" in steps and steps.index("judgment_guard") < steps.index(
        "answer_composer"
    )


def test_serving_extractor_records_usage_for_the_daily_budget() -> None:
    # 운영 추출기도 계측기를 가져야 조건 추출 호출이 요청 usage와 하루 비용 상한에 들어간다
    from housing_rag.agent.conditions import OpenAIExtractor
    from housing_rag.llm.settings import LLMSettings

    settings = LLMSettings.from_env({"OPENAI_API_KEY": FAKE_KEY}, env_file=None)
    extractor = comp._build_extractor(settings)
    assert isinstance(extractor, OpenAIExtractor)
    assert isinstance(extractor._meter, UsageMeter)
