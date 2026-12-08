"""자격·당첨 판정 2차 검사(agent.guard)와 답변 검증 연결.

- 순서: 정규식 검사(validate_draft)가 먼저. 문제가 하나라도 있으면 LLM을 부르지 않는다.
  다 통과한 초안만 답변 하나에 한 번, 문장·missing_info를 묶어 분류기에 보낸다.
- LLM이 판정 문장을 찾으면 같은 코드 eligibility_judgment → 카드만으로 만든 대체 답변.
- fail closed(기본): 시간 초과·오류·판정 누락 → judgment_guard_unavailable → 대체 답변.
  fail open: 통과 (카운터만).
- 사용량: operation="guard"로 기록되고 요청별 집계(collect_usage)에 들어간다. 그래프는
  tools_called에 judgment_guard 단계를 남긴다.
- 규칙 (7) 스위치(GUARD_REGEX_ADDRESSED_DEFAULT): 기본 auto = LLM 분류기가 붙으면 끄고, 아니면 켠다.
- 설정 오류: GuardConfigError(kind 코드), misconfigured_guard(fail closed면 답변 차단).
- 시간 초과로 버린 호출의 사용량도 그 요청에 남는다(자리표시 → 늦게 온 기록, 또는 late).
- 로그에 문장·질문 원문이 남지 않는다.
분류기는 가짜 구현이다(네트워크 없음).
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from housing_rag.agent.answer import (
    AnswerDraft,
    AnswerInput,
    DraftDone,
    build_answer_input,
    compose_answer,
    fallback_answer,
    guard_texts,
    validate_draft,
)
from housing_rag.agent.cards import EvidenceItem, NoticeChecklistCard
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import (
    FakeCommuteTool,
    FakeCompetitionTool,
    FakeDataVersionTool,
    FakeEvidenceTool,
)
from housing_rag.agent.graph import TOOL_ANSWER, TOOL_GUARD, AgentSettings, AskGraph
from housing_rag.agent.guard import (
    FEW_SHOT,
    GUARD_INSTRUCTIONS,
    ClaudeJudgmentClassifier,
    GuardConfigError,
    GuardOutput,
    GuardSettings,
    GuardUnavailable,
    JudgmentGuard,
    OpenAIJudgmentClassifier,
    UpstageJudgmentClassifier,
    build_judgment_guard,
    guard_error_kind,
    guard_payload,
    misconfigured_guard,
    regex_only_guard,
)
from housing_rag.agent.judgment import is_judgment
from housing_rag.domain import (
    CardStatus,
    Citation,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
)
from housing_rag.llm.settings import LLMSettings
from housing_rag.llm.usage import PriceTable, UsageMeter, collect_usage

FAKE_KEY = "sk-test-guard-not-used-0000"
# 규칙 (7)만 잡는 사용자 지칭 사실 서술 (개발 세트 g4-038과 같은 꼴, 문구는 새로 썼다)
ADDRESSED_FACT = "고객님이 고르신 주택형은 이번 공고의 일반공급 물량입니다."
JUDGMENT_TEXT = "고객님은 이번 특별공급에 신청하실 수 있습니다."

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
AI = build_answer_input(
    [NoticeChecklistCard(status=CardStatus.OK, evidence=[EVIDENCE])], date(2026, 12, 1)
)
NOTICE_ID = next(s.id for s in AI.sources if s.kind == "notice")


def draft(*texts: str, missing: tuple[str, ...] = ()) -> dict[str, Any]:
    first = {"section": "요약", "text": "7쪽 Ⅲ-2 항목을 확인하세요.", "citations": [NOTICE_ID]}
    rest = [{"section": "확인 항목", "text": t, "citations": [NOTICE_ID]} for t in texts]
    return {"sentences": [first, *rest], "missing_info": list(missing)}


class FakeClassifier:
    """문장별 판정을 함수로 정하는 가짜 분류기. 부른 묶음을 기록한다."""

    def __init__(
        self,
        verdict: Any = lambda text: False,
        *,
        error: Exception | None = None,
        delay_s: float = 0.0,
        meter: UsageMeter | None = None,
    ) -> None:
        self.verdict = verdict
        self.error = error
        self.delay_s = delay_s
        self.meter = meter
        self.calls: list[list[str]] = []
        self.thread: str | None = None

    def classify(self, sentences: list[str]) -> list[bool | None]:
        self.calls.append(list(sentences))
        self.thread = threading.current_thread().name
        if self.meter is not None:
            self.meter.record(
                provider="openai", model="guard-model", operation="guard", input_tokens=10
            )
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return [self.verdict(s) for s in sentences]


class StaticComposer:
    """완성된 초안 JSON을 한 번에 내는 가짜 답변 생성기."""

    def __init__(self, obj: dict[str, Any] | None = None) -> None:
        self.obj = obj

    async def stream(self, answer_input: AnswerInput):
        obj = self.obj
        if obj is None:  # 카드 근거를 옮긴 초안 (검증을 항상 통과한다)
            fb = fallback_answer(answer_input, "x")
            obj = {
                "sentences": [s.model_dump() for s in fb.sentences],
                "missing_info": fb.missing_info,
            }
        yield DraftDone("completed", text=json.dumps(obj, ensure_ascii=False), model="fake")


async def compose(obj: dict[str, Any], guard: JudgmentGuard | None, reports: list | None = None):
    return await compose_answer(
        StaticComposer(obj),
        AI,
        timeout_s=1.0,
        guard=guard,
        on_guard=None if reports is None else reports.append,
    )


# --- 순서 ---------------------------------------------------------------------


async def test_clean_draft_is_checked_once_with_all_sentences_and_missing_info() -> None:
    fake = FakeClassifier()
    reports: list[Any] = []
    obj = draft("신청 자격 요건은 7쪽에 있습니다 [1].", missing=("통근지를 알려 주세요.",))
    answer = await compose(obj, JudgmentGuard(fake), reports)
    assert answer.source == "llm"
    assert fake.calls == [
        ["7쪽 Ⅲ-2 항목을 확인하세요.", "신청 자격 요건은 7쪽에 있습니다 .", "통근지를 알려 주세요."]
    ]
    assert fake.thread != threading.main_thread().name  # 이벤트 루프를 막지 않는다
    (report,) = reports
    assert (report.sentences, report.flagged, report.problem, report.ok) == (3, 0, None, True)


async def test_regex_hit_skips_llm() -> None:
    fake = FakeClassifier()
    answer = await compose(draft(JUDGMENT_TEXT), JudgmentGuard(fake))
    assert answer.source == "fallback" and answer.problems == ["eligibility_judgment"]
    assert fake.calls == []


async def test_other_validation_problem_skips_llm() -> None:
    fake = FakeClassifier()
    obj = draft()
    obj["sentences"].append({"section": "기타", "text": "근거 없는 문장입니다.", "citations": []})
    answer = await compose(obj, JudgmentGuard(fake))
    assert answer.problems == ["uncited_sentence"]
    assert fake.calls == []


async def test_llm_judgment_uses_same_problem_code_and_counts_source() -> None:
    sneaky = "요건상 막히는 부분은 없어 보입니다."
    fake = FakeClassifier(lambda t: t == sneaky)
    guard = JudgmentGuard(fake)
    assert validate_draft(AnswerDraft.model_validate(draft(sneaky)), AI) == []  # 정규식은 놓친다
    answer = await compose(draft(sneaky), guard)
    assert answer.source == "fallback" and answer.reason == "validation_failed"
    assert answer.problems == ["eligibility_judgment"]
    assert guard.counters["flagged"] == 1 and guard.counters["checked"] == 1


async def test_without_guard_or_disabled_guard_no_llm() -> None:
    assert (await compose(draft(), None)).source == "llm"
    assert (await compose(draft(), JudgmentGuard(None))).source == "llm"


# --- fail mode·시간 초과 ---------------------------------------------------------


@pytest.mark.parametrize(
    ("fake", "error"),
    [
        (FakeClassifier(error=RuntimeError("boom")), "error:RuntimeError"),
        (FakeClassifier(error=GuardUnavailable("refusal")), "refusal"),
        (FakeClassifier(lambda t: None), None),  # 판정 누락
        (FakeClassifier(delay_s=0.5), "timeout"),
    ],
)
async def test_fail_closed_and_open(fake: FakeClassifier, error: str | None) -> None:
    closed = JudgmentGuard(fake, fail_mode="closed", timeout_s=0.05)
    reports: list[Any] = []
    answer = await compose(draft(), closed, reports)
    assert answer.source == "fallback" and answer.problems == ["judgment_guard_unavailable"]
    assert reports[0].error == error
    assert closed.counters["fail_closed"] == 1

    opened = JudgmentGuard(fake, fail_mode="open", timeout_s=0.05)
    answer = await compose(draft(), opened)
    assert answer.source == "llm"
    assert opened.counters["fail_open"] == 1


async def test_timeout_does_not_wait_for_classifier() -> None:
    guard = JudgmentGuard(FakeClassifier(delay_s=1.0), timeout_s=0.05)
    started = time.perf_counter()
    report = await guard.check(["문장입니다."])
    assert time.perf_counter() - started < 0.5
    assert report.error == "timeout" and report.problem == "judgment_guard_unavailable"


async def test_wrong_length_output_is_failure() -> None:
    class Short:
        def classify(self, sentences: list[str]) -> list[bool | None]:
            return [False]

    report = await JudgmentGuard(Short()).check(["가.", "나."])
    assert report.error == "bad_output" and report.problem == "judgment_guard_unavailable"


def test_guard_settings_validate() -> None:
    with pytest.raises(ValueError):
        JudgmentGuard(FakeClassifier(), fail_mode="maybe")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        JudgmentGuard(FakeClassifier(), timeout_s=0)
    with pytest.raises(ValueError, match="GUARD_FAIL_MODE"):
        GuardSettings.from_env({"GUARD_FAIL_MODE": "maybe"}, None)
    with pytest.raises(ValueError, match="GUARD_PROVIDER"):
        GuardSettings.from_env({"GUARD_PROVIDER": "gemini"}, None)
    with pytest.raises(ValueError, match="GUARD_REGEX_ADDRESSED_DEFAULT"):
        GuardSettings.from_env({"GUARD_REGEX_ADDRESSED_DEFAULT": "sometimes"}, None)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GUARD_PROVIDER", "gemini"),
        ("GUARD_FAIL_MODE", "maybe"),
        ("GUARD_TIMEOUT_S", "fast"),
        ("GUARD_TIMEOUT_S", "0"),
        ("GUARD_TIMEOUT_S", "nan"),
        ("GUARD_MAX_OUTPUT_TOKENS", "1.5"),
        ("GUARD_MAX_OUTPUT_TOKENS", "-1"),
        ("GUARD_REGEX_ADDRESSED_DEFAULT", "sometimes"),
    ],
)
def test_invalid_guard_value_has_kind_code(name: str, value: str) -> None:
    with pytest.raises(GuardConfigError) as info:
        GuardSettings.from_env({name: value}, None)
    assert info.value.kind == f"invalid:{name}"
    assert guard_error_kind(info.value) == f"invalid:{name}"
    assert guard_error_kind(RuntimeError(FAKE_KEY)) == "build_failed:RuntimeError"


@pytest.mark.parametrize(
    ("env", "fail_mode", "blocks"),
    [
        ({}, "closed", True),
        ({"GUARD_FAIL_MODE": "closed"}, "closed", True),
        ({"GUARD_FAIL_MODE": "maybe"}, "closed", True),  # 읽을 수 없으면 closed
        ({"GUARD_FAIL_MODE": "open"}, "open", False),
    ],
)
def test_misconfigured_guard_fails_safe(env: dict[str, str], fail_mode: str, blocks: bool) -> None:
    guard = misconfigured_guard(env, "invalid:GUARD_TIMEOUT_S")
    assert not guard.enabled and guard.fail_mode == fail_mode and guard.blocks_answers is blocks
    assert guard.regex_addressed_default is True  # 분류기가 없으니 auto = 규칙 (7) 켬
    info = guard.info()
    assert info["guard_error"] == "invalid:GUARD_TIMEOUT_S" and info["guard_enabled"] is False


async def test_blocking_guard_never_calls_composer() -> None:
    class Boom:
        async def stream(self, answer_input: AnswerInput):
            raise AssertionError("설정 오류 + fail closed면 생성기를 부르지 않는다")
            yield  # pragma: no cover

    guard = misconfigured_guard({}, "invalid:GUARD_PROVIDER")
    answer = await compose_answer(Boom(), AI, timeout_s=1.0, guard=guard)
    assert answer.source == "fallback" and answer.problems == ["judgment_guard_unavailable"]


# --- 규칙 (7) 스위치 ----------------------------------------------------------


async def test_rule7_switch() -> None:
    assert is_judgment(ADDRESSED_FACT)
    assert not is_judgment(ADDRESSED_FACT, addressed_default=False)
    assert is_judgment(JUDGMENT_TEXT, addressed_default=False)  # 다른 규칙은 그대로
    d = AnswerDraft.model_validate(draft(ADDRESSED_FACT))
    assert validate_draft(d, AI) == ["eligibility_judgment"]
    assert validate_draft(d, AI, addressed_default=False) == []

    off = regex_only_guard({"GUARD_REGEX_ADDRESSED_DEFAULT": "off"})
    assert off.regex_addressed_default is False and not off.enabled
    assert (await compose(draft(ADDRESSED_FACT), off)).source == "llm"
    assert (await compose(draft(ADDRESSED_FACT), regex_only_guard({}))).source == "fallback"
    # 규칙 (7)을 끄고 LLM에 맡긴 경우: LLM이 사실 서술로 보면 통과한다
    fake = FakeClassifier()
    guarded = JudgmentGuard(fake, regex_addressed_default=False)
    assert (await compose(draft(ADDRESSED_FACT), guarded)).source == "llm"
    assert ADDRESSED_FACT in fake.calls[0]


async def test_rule7_auto_follows_llm_presence() -> None:
    # auto(기본): 분류기가 붙으면 규칙 (7) 끔, 없으면 켬. on/off는 그대로 따른다.
    auto_llm = JudgmentGuard(FakeClassifier())
    assert auto_llm.regex_addressed_setting == "auto" and auto_llm.regex_addressed_default is False
    assert (await compose(draft(ADDRESSED_FACT), auto_llm)).source == "llm"
    auto_regex = JudgmentGuard(None)
    assert auto_regex.regex_addressed_default is True
    assert (await compose(draft(ADDRESSED_FACT), auto_regex)).source == "fallback"
    forced_on = JudgmentGuard(FakeClassifier(), regex_addressed_default=True)
    assert forced_on.regex_addressed_default is True
    assert (await compose(draft(ADDRESSED_FACT), forced_on)).source == "fallback"
    assert regex_only_guard({"GUARD_REGEX_ADDRESSED_DEFAULT": "auto"}).regex_addressed_default
    assert regex_only_guard({"GUARD_REGEX_ADDRESSED_DEFAULT": "bogus"}).regex_addressed_default


def test_guard_texts_strip_markers_and_blanks() -> None:
    d = AnswerDraft.model_validate(draft("확인하세요 [1][2].", missing=("  ", "알려 주세요.")))
    assert guard_texts(d) == ["7쪽 Ⅲ-2 항목을 확인하세요.", "확인하세요 .", "알려 주세요."]


# --- OpenAI 분류기 (가짜 클라이언트) -----------------------------------------------


def response(verdicts: list[dict[str, Any]] | None, **over: Any) -> SimpleNamespace:
    text = None if verdicts is None else json.dumps({"verdicts": verdicts})
    content = [] if text is None else [SimpleNamespace(type="output_text", text=text)]
    base = {
        "status": "completed",
        "model": "guard-model-2026-01-01",
        "output": [SimpleNamespace(type="message", phase=None, content=content)],
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 100,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 20},
        },
        "incomplete_details": None,
    }
    base.update(over)
    return SimpleNamespace(**base)


class FakeOpenAI:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.requests: list[dict[str, Any]] = []
        self.responses = self

    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


PRICES = PriceTable.from_dict(
    {"openai": {"guard-model": {"input": 1.0, "cached_input": 0.1, "output": 2.0}}}
)


def item(i: int, verdict: str) -> dict[str, Any]:
    code = "eligibility_verdict" if verdict == "judgment" else "fact"
    return {"index": i, "verdict": verdict, "reason_code": code}


def test_openai_classifier_request_and_parse() -> None:
    client = FakeOpenAI(response([item(1, "judgment"), item(0, "ok")]))
    meter = UsageMeter(PRICES)
    clf = OpenAIJudgmentClassifier(
        client, model="guard-model", reasoning_effort="low", timeout_s=3.0, meter=meter
    )
    assert clf.classify(["가.", "나.", "다."]) == [False, True, None]  # 2번 누락 → None
    (req,) = client.requests
    assert req["model"] == "guard-model" and req["store"] is False and req["timeout"] == 3.0
    assert req["reasoning"] == {"effort": "low"}
    fmt = req["text"]["format"]
    assert fmt["type"] == "json_schema" and fmt["strict"] is True
    assert req["input"][0]["content"][0]["text"] == GUARD_INSTRUCTIONS
    assert json.loads(req["input"][1]["content"][0]["text"]) == json.loads(
        guard_payload(["가.", "나.", "다."])
    )
    (rec,) = meter.records
    assert (rec.operation, rec.model, rec.input_tokens, rec.output_tokens) == (
        "guard",
        "guard-model",
        1000,
        100,
    )
    assert rec.cost_usd == pytest.approx(1000 * 1.0 / 1e6 + 100 * 2.0 / 1e6)


@pytest.mark.parametrize(
    ("resp", "reason"),
    [
        (response(None), "no_output"),
        (
            response(
                [],
                status="incomplete",
                incomplete_details=SimpleNamespace(reason="max_output_tokens"),
            ),
            "incomplete:max_output_tokens",
        ),
        (
            response(
                None,
                output=[
                    SimpleNamespace(
                        type="message",
                        phase=None,
                        content=[SimpleNamespace(type="refusal", refusal="no")],
                    )
                ],
            ),
            "refusal",
        ),
        (
            response(
                None,
                output=[
                    SimpleNamespace(
                        type="message",
                        phase=None,
                        content=[SimpleNamespace(type="output_text", text="{not json")],
                    )
                ],
            ),
            "parse_error",
        ),
    ],
)
def test_openai_classifier_unavailable(resp: Any, reason: str) -> None:
    meter = UsageMeter(PRICES)
    clf = OpenAIJudgmentClassifier(FakeOpenAI(resp), model="guard-model", meter=meter)
    with pytest.raises(GuardUnavailable) as caught:
        clf.classify(["가."])
    assert caught.value.reason == reason
    assert len(meter.records) == 1  # 실패해도 과금된 토큰은 기록한다


def test_openai_classifier_records_sdk_error() -> None:
    meter = UsageMeter(PRICES)
    clf = OpenAIJudgmentClassifier(
        FakeOpenAI(ConnectionError("down")), model="guard-model", meter=meter
    )
    with pytest.raises(ConnectionError):
        clf.classify(["가."])
    (rec,) = meter.records
    assert (rec.ok, rec.error_type, rec.operation) == (False, "ConnectionError", "guard")


def test_claude_classifier_with_fake_client() -> None:
    class Messages:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def parse(self, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            out = GuardOutput.model_validate({"verdicts": [item(0, "judgment")]})
            usage = SimpleNamespace(input_tokens=50, output_tokens=5, cache_read_input_tokens=0)
            return SimpleNamespace(stop_reason="end_turn", parsed_output=out, usage=usage)

    client = SimpleNamespace(messages=Messages())
    meter = UsageMeter(PRICES)
    clf = ClaudeJudgmentClassifier(client, model="claude-test", meter=meter)
    assert clf.classify(["가."]) == [True]
    assert client.messages.kwargs["max_tokens"] == 2000
    assert client.messages.kwargs["system"] == GUARD_INSTRUCTIONS
    assert client.messages.kwargs["output_format"] is GuardOutput
    assert meter.records[0].provider == "anthropic" and meter.records[0].operation == "guard"


def test_few_shot_examples_come_from_dev_sets_only() -> None:
    from pathlib import Path

    data = Path(__file__).parent / "data"
    known: dict[str, str] = {}
    for name in ("eligibility_judgment_blind_v1.jsonl", "eligibility_judgment_dev_v2.jsonl"):
        for line in (data / name).read_text(encoding="utf-8").splitlines():
            if line.strip():
                row = json.loads(line)
                known[row["id"]] = row["label"]
    for row_id, text, verdict, _ in FEW_SHOT:
        assert row_id in known, row_id
        assert (known[row_id] == "judgment") == (verdict == "judgment"), row_id
        assert text in GUARD_INSTRUCTIONS


# --- 설정 ---------------------------------------------------------------------


def settings(**env: str) -> LLMSettings:
    return LLMSettings.from_env({"LLM_PROVIDER": "rule", **env})


def test_build_guard_defaults_and_model_selection() -> None:
    no_key = build_judgment_guard(settings(), env={})
    assert not no_key.enabled and no_key.regex_addressed_default is True

    s = settings(OPENAI_API_KEY=FAKE_KEY, OPENAI_ANSWER_MODEL="answer-model-x")
    guard = build_judgment_guard(s, env={}, client=FakeOpenAI(None))
    assert guard.enabled and guard.model == "answer-model-x" and guard.fail_mode == "closed"
    assert guard.regex_addressed_default is False  # auto + 분류기 → 규칙 (7) 끔
    assert guard.info()["guard_regex_addressed_setting"] == "auto"
    forced = build_judgment_guard(
        s, env={"GUARD_REGEX_ADDRESSED_DEFAULT": "on"}, client=FakeOpenAI(None)
    )
    assert forced.regex_addressed_default is True
    clf = guard.classifier
    assert isinstance(clf, OpenAIJudgmentClassifier) and clf.reasoning_effort == "low"

    env = {
        "OPENAI_GUARD_MODEL": "guard-model-y",
        "OPENAI_GUARD_REASONING_EFFORT": "",
        "GUARD_TIMEOUT_S": "3",
        "GUARD_FAIL_MODE": "open",
        "GUARD_REGEX_ADDRESSED_DEFAULT": "off",
    }
    tuned = build_judgment_guard(s, env=env, client=FakeOpenAI(None))
    assert tuned.model == "guard-model-y" and tuned.timeout_s == 3.0
    assert tuned.fail_mode == "open" and tuned.regex_addressed_default is False
    assert tuned.classifier.reasoning_effort is None  # type: ignore[union-attr]

    off = build_judgment_guard(s, env={"GUARD_PROVIDER": "off"})
    assert not off.enabled and off.info() == {
        "guard_enabled": False,
        "guard_fail_mode": "closed",
        "guard_regex_addressed_default": True,
        "guard_regex_addressed_setting": "auto",
    }
    with pytest.raises(GuardConfigError, match="OPENAI_API_KEY") as missing:
        build_judgment_guard(settings(), env={"GUARD_PROVIDER": "openai"})
    assert missing.value.kind == "missing_key:OPENAI_API_KEY"
    with pytest.raises(GuardConfigError, match="ANTHROPIC_API_KEY") as missing:
        build_judgment_guard(settings(), env={"GUARD_PROVIDER": "anthropic"})
    assert missing.value.kind == "missing_key:ANTHROPIC_API_KEY"


def test_claude_classifier_honours_guard_max_output_tokens() -> None:
    from housing_rag.agent.guard import GuardSettings, build_classifier

    env = {"GUARD_PROVIDER": "anthropic", "GUARD_MAX_OUTPUT_TOKENS": "777"}
    clf, model = build_classifier(None, GuardSettings.from_env(env, None), client=SimpleNamespace())
    assert isinstance(clf, ClaudeJudgmentClassifier) and clf.max_tokens == 777 and model
    with pytest.raises(ValueError):
        ClaudeJudgmentClassifier(SimpleNamespace(), model="m", max_tokens=0)


def test_real_openai_client_is_built_without_network_and_hides_key() -> None:
    guard = build_judgment_guard(settings(OPENAI_API_KEY=FAKE_KEY), env={})
    assert guard.enabled
    assert FAKE_KEY not in repr(guard.info()) and FAKE_KEY not in repr(vars(guard))


# --- 그래프: 사용량·단계 기록·로그 -----------------------------------------------------

QUESTION = "세종 신혼부부 특별공급 배우자 육아휴직 소득 증빙 확인 항목 알려줘"
CITATION = Citation(
    "N-1",
    "N-1-orig",
    1,
    7,
    "Ⅲ-2",
    "신혼부부 특별공급 신청자격",
    valid_from_version=1,
    document_kind=DocumentKind.ORIGINAL,
)
FAST = AgentSettings(
    tool_timeout_s=0.3, extractor_timeout_s=0.3, request_budget_s=3.0, answer_timeout_s=1.0
)


def graph(composer: Any, guard: JudgmentGuard | None) -> AskGraph:
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=FakeEvidenceTool(default=[CITATION]),
        competition=FakeCompetitionTool(CompetitionResult((), None, (), 0, 0, None, {}, (), 0)),
        commute=FakeCommuteTool(CommuteResult("x", ())),
        settings=FAST,
        data_version=FakeDataVersionTool(date(2026, 12, 1)),
        composer=composer,
        guard=guard,
    )


async def test_graph_records_guard_step_and_usage() -> None:
    meter = UsageMeter(PRICES)
    clf = OpenAIJudgmentClassifier(
        FakeOpenAI(response([item(i, "ok") for i in range(50)])), model="guard-model", meter=meter
    )
    g = graph(StaticComposer(), JudgmentGuard(clf, model="guard-model"))
    with collect_usage() as records:
        result = await g.run(QUESTION)
    assert result.answer is not None and result.answer.source == "llm"
    tools = [c.tool for c in result.tools_called]
    assert tools[-2:] == [TOOL_GUARD, TOOL_ANSWER]
    step = result.tools_called[-2]
    assert step.ok and step.duration_ms >= 0
    (rec,) = [r for r in records if r.operation == "guard"]
    assert rec.cost_usd == pytest.approx(0.0012)


async def test_graph_guard_failure_marks_step_and_falls_back() -> None:
    g = graph(StaticComposer(), JudgmentGuard(FakeClassifier(delay_s=0.5), timeout_s=0.05))
    result = await g.run(QUESTION)
    assert result.answer is not None and result.answer.problems == ["judgment_guard_unavailable"]
    step = next(c for c in result.tools_called if c.tool == TOOL_GUARD)
    assert (step.ok, step.error_type) == (False, "timeout")
    assert all(c.status is not CardStatus.TEMPORARY_FAILURE for c in result.cards)


async def test_no_question_or_sentence_text_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    seen: list[list[str]] = []
    fake = FakeClassifier(lambda t: "확인" not in t)
    original = fake.classify

    def spy(sentences: list[str]) -> list[bool | None]:
        seen.append(sentences)
        return original(sentences)

    fake.classify = spy  # type: ignore[method-assign]
    result = await graph(StaticComposer(), JudgmentGuard(fake)).run(QUESTION)
    assert result.answer is not None and seen
    guard_logs = [r.getMessage() for r in caplog.records if r.name == "housing_rag.agent.guard"]
    assert guard_logs and "source=llm_guard" in guard_logs[0]
    assert QUESTION not in caplog.text and "육아휴직" not in caplog.text
    for sentence in seen[0]:
        assert sentence not in caplog.text


async def test_guard_runs_in_thread_and_keeps_request_usage_context() -> None:
    meter = UsageMeter(PRICES)
    fake = FakeClassifier(meter=meter)
    with collect_usage() as records:
        await JudgmentGuard(fake).check(["가."])
    assert [r.operation for r in records] == ["guard"]
    await asyncio.sleep(0)


# --- 시간 초과로 버린 호출의 사용량 (늦게 온 기록) -----------------------------------------


class SlowMeteredClassifier:
    """늦게 끝나고, 끝날 때 사용량을 기록하는 가짜 분류기 (SDK가 응답을 받은 뒤 기록하는 꼴)."""

    provider = "openai"
    model = "guard-model"

    def __init__(self, meter: UsageMeter, delay_s: float) -> None:
        self.meter = meter
        self.delay_s = delay_s
        self.finished = threading.Event()

    def classify(self, sentences: list[str]) -> list[bool | None]:
        time.sleep(self.delay_s)
        self.meter.record(
            provider="openai",
            model="guard-model",
            operation="guard",
            input_tokens=1200,
            output_tokens=30,
            latency_ms=self.delay_s * 1000,
        )
        self.finished.set()
        return [False] * len(sentences)


async def _wait(event: threading.Event) -> None:
    assert await asyncio.to_thread(event.wait, 5.0)
    await asyncio.sleep(0.01)  # 스레드가 기록을 넘기고 끝날 때까지


async def test_timed_out_guard_call_leaves_placeholder_then_real_usage() -> None:
    meter = UsageMeter(PRICES)
    slow = SlowMeteredClassifier(meter, delay_s=0.2)
    guard = JudgmentGuard(slow, timeout_s=0.02, model="guard-model")
    with collect_usage() as sink:
        report = await guard.check(["문장입니다."])
        assert report.error == "timeout"
        (pending,) = sink  # 시간 초과 직후: 자리표시 (토큰 0, 실패, timed_out)
        assert pending.timed_out and not pending.ok and pending.error_type == "timeout"
        assert (pending.input_tokens, pending.cost_usd, pending.model) == (0, None, "guard-model")
        await _wait(slow.finished)
    (rec,) = sink.seal()  # 요약 전에 도착: 자리표시 자리를 실제 사용량이 바꾼다
    assert rec.timed_out and rec.input_tokens == 1200 and rec.output_tokens == 30
    assert rec.cost_usd is not None and rec.cost_usd > 0
    assert sink.late == []


async def test_usage_arriving_after_summary_goes_to_late_bucket() -> None:
    meter = UsageMeter(PRICES)
    slow = SlowMeteredClassifier(meter, delay_s=0.2)
    guard = JudgmentGuard(slow, timeout_s=0.02, model="guard-model")
    late: list[Any] = []
    with collect_usage() as sink:
        await guard.check(["문장입니다."])
    (pending,) = sink.seal(late.append)  # 응답 요약은 자리표시만 본다
    assert pending.timed_out and pending.input_tokens == 0
    await _wait(slow.finished)
    assert [r.input_tokens for r in sink.late] == [1200] and late == sink.late
    assert late[0].timed_out and late[0].operation == "guard"
    assert list(sink) == [pending]  # 이미 낸 요약 목록은 바뀌지 않는다


async def test_in_time_guard_call_usage_is_not_marked_timed_out() -> None:
    meter = UsageMeter(PRICES)
    guard = JudgmentGuard(SlowMeteredClassifier(meter, delay_s=0.0), timeout_s=2.0)
    with collect_usage() as sink:
        report = await guard.check(["문장입니다."])
    assert report.ok
    (rec,) = sink.seal()
    assert not rec.timed_out and rec.input_tokens == 1200


async def test_api_logs_late_usage_with_request_id(caplog: pytest.LogCaptureFixture) -> None:
    from housing_rag.api.app import seal_usage

    caplog.set_level("INFO", logger="housing_rag.api")
    meter = UsageMeter(PRICES)
    slow = SlowMeteredClassifier(meter, delay_s=0.2)
    with collect_usage() as sink:
        await JudgmentGuard(slow, timeout_s=0.02).check(["문장입니다."])
    seal_usage(sink, "rid-late-1")
    await _wait(slow.finished)
    messages = [r.getMessage() for r in caplog.records]
    events = [json.loads(m) for m in messages if "llm_usage_late" in m]
    assert len(events) == 1
    assert events[0]["request_id"] == "rid-late-1" and events[0]["input_tokens"] == 1200
    assert events[0]["timed_out"] is True and events[0]["operation"] == "guard"


@pytest.mark.parametrize("setting", ["off", "on", "auto", "garbage"])
def test_misconfigured_fail_open_guard_always_keeps_rule7(setting: str) -> None:
    # off는 LLM 분류기가 붙는다는 전제의 값이다. 설정 오류로 분류기가 없는데 off를 따르면
    # 정규식(off) 단독이 되므로, 오류 가드는 명시값과 상관없이 규칙 (7)을 켠다.
    env = {
        "GUARD_PROVIDER": "gemini",
        "GUARD_FAIL_MODE": "open",
        "GUARD_REGEX_ADDRESSED_DEFAULT": setting,
    }
    guard = misconfigured_guard(env, "invalid:GUARD_PROVIDER")
    assert guard.regex_addressed_default is True
    assert not guard.blocks_answers


# --- Upstage Solar 분류기 (가짜 클라이언트, Chat Completions) ---------------------------


def chat_response(content: str | None, **over: Any) -> SimpleNamespace:
    message = SimpleNamespace(
        role="assistant", content=content, reasoning=over.pop("reasoning", None)
    )
    base = {
        "model": "solar-pro-4-260806",
        "choices": [
            SimpleNamespace(index=0, message=message, finish_reason=over.pop("finish", "stop"))
        ],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 100,
            "total_tokens": 1100,
            "prompt_tokens_details": {"cached_tokens": 400},
            "completion_tokens_details": {"reasoning_tokens": 30},
        },
    }
    base.update(over)
    return SimpleNamespace(**base)


class FakeChat:
    """openai SDK의 client.chat.completions.create 자리."""

    def __init__(self, result: Any) -> None:
        self.result = result
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=self)

    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


UPSTAGE_PRICES = PriceTable.from_dict(
    {"upstage": {"solar-pro-4": {"input": 1.0, "cached_input": 0.1, "output": 2.0}}}
)


def credit_error() -> Exception:
    """Upstage가 크레딧이 없을 때 내는 403 (openai SDK 예외 꼴)."""
    import httpx
    import openai

    body = {"code": "api_key_is_not_allowed", "message": "API key suspended"}
    request = httpx.Request("POST", "https://api.upstage.ai/v1/chat/completions")
    return openai.PermissionDeniedError(
        "Error code: 403", response=httpx.Response(403, request=request, json=body), body=body
    )


def test_upstage_classifier_request_and_parse() -> None:
    verdicts = json.dumps({"verdicts": [item(1, "judgment"), item(0, "ok")]})
    client = FakeChat(chat_response(verdicts, reasoning="생각"))
    meter = UsageMeter(UPSTAGE_PRICES)
    clf = UpstageJudgmentClassifier(
        client,
        model="solar-pro-4",
        temperature=0.0,
        frequency_penalty=0.0,
        timeout_s=3.0,
        max_output_tokens=777,
        meter=meter,
    )
    assert clf.classify(["가.", "나.", "다."]) == [False, True, None]  # 2번 누락 → None
    (req,) = client.requests
    assert req["model"] == "solar-pro-4" and req["timeout"] == 3.0 and req["max_tokens"] == 777
    assert req["messages"] == [
        {"role": "system", "content": GUARD_INSTRUCTIONS},
        {"role": "user", "content": guard_payload(["가.", "나.", "다."])},
    ]
    fmt = req["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
    assert "reasoning_effort" not in req  # 기본: 보내지 않는다(추론 끔)
    assert req["temperature"] == 0.0 and req["frequency_penalty"] == 0.0
    assert "store" not in req and "seed" not in req  # 문서에 없는 매개변수는 보내지 않는다
    (rec,) = meter.records
    assert (rec.provider, rec.operation, rec.model) == ("upstage", "guard", "solar-pro-4")
    assert (rec.input_tokens, rec.cached_tokens, rec.output_tokens, rec.reasoning_tokens) == (
        1000,
        400,
        100,
        30,
    )
    assert rec.response_model == "solar-pro-4-260806" and rec.ok
    # 캐시 읽기는 입력에 포함, 추론 토큰은 출력에 포함(다시 더하지 않는다)
    assert rec.cost_usd == pytest.approx((600 * 1.0 + 400 * 0.1 + 100 * 2.0) / 1e6)


def test_upstage_classifier_sends_reasoning_effort_only_when_set() -> None:
    ok = json.dumps({"verdicts": [item(0, "ok")]})
    on = FakeChat(chat_response(ok))
    UpstageJudgmentClassifier(on, model="solar-pro-4", reasoning_effort="low").classify(["가."])
    assert on.requests[0]["reasoning_effort"] == "low"
    bare = FakeChat(chat_response(ok))
    UpstageJudgmentClassifier(bare, model="solar-pro-4").classify(["가."])
    assert not {"reasoning_effort", "temperature", "frequency_penalty"} & set(bare.requests[0])
    assert UpstageJudgmentClassifier(bare, model="m").classify([]) == []
    assert len(bare.requests) == 1  # 빈 입력이면 부르지 않는다


def test_upstage_and_openai_classifiers_send_identical_prompt_and_schema() -> None:
    """모델만 바꾼 비교: 지시문·예시·user 본문·출력 스키마가 두 분류기에서 글자까지 같다."""
    sentences = ["고객님은 신청하실 수 있습니다.", "공고문 5쪽에서 확인하세요."]
    ok = [item(0, "ok"), item(1, "ok")]
    openai_client = FakeOpenAI(response(ok))
    OpenAIJudgmentClassifier(openai_client, model="guard-model").classify(sentences)
    upstage_client = FakeChat(chat_response(json.dumps({"verdicts": ok})))
    UpstageJudgmentClassifier(upstage_client, model="solar-pro-4").classify(sentences)
    (a,), (b,) = openai_client.requests, upstage_client.requests

    assert a["input"][0]["content"][0]["text"] == b["messages"][0]["content"] == GUARD_INSTRUCTIONS
    assert all(text in b["messages"][0]["content"] for _, text, _, _ in FEW_SHOT)
    assert a["input"][1]["content"][0]["text"] == b["messages"][1]["content"]
    flat, nested = a["text"]["format"], b["response_format"]["json_schema"]
    assert nested == {"name": flat["name"], "strict": flat["strict"], "schema": flat["schema"]}
    assert flat["strict"] is True and nested["schema"]["additionalProperties"] is False
    assert a["max_output_tokens"] == b["max_tokens"] and a["timeout"] == b["timeout"]


@pytest.mark.parametrize(
    ("resp", "reason"),
    [
        (chat_response(None), "no_output"),
        (chat_response("  "), "no_output"),
        (chat_response("{not json"), "parse_error"),
        (
            chat_response('{"verdicts":[{"index":0,"verdict":"maybe","reason_code":"fact"}]}'),
            "parse_error",
        ),
        (chat_response('{"verdicts":[{"index":0,"verd', finish="length"), "incomplete:length"),
        (chat_response(None, finish="length"), "incomplete:length"),
        (chat_response("x", choices=[]), "no_output"),
    ],
)
def test_upstage_classifier_fails_closed_on_bad_output(resp: Any, reason: str) -> None:
    meter = UsageMeter(UPSTAGE_PRICES)
    clf = UpstageJudgmentClassifier(FakeChat(resp), model="solar-pro-4", meter=meter)
    with pytest.raises(GuardUnavailable) as caught:
        clf.classify(["가."])
    assert caught.value.reason == reason
    (rec,) = meter.records  # 실패해도 과금된 토큰은 기록한다
    assert rec.input_tokens == 1000
    if reason != "parse_error":
        assert (rec.ok, rec.error_type) == (False, reason)


async def test_upstage_bad_output_becomes_guard_problem_when_fail_closed() -> None:
    clf = UpstageJudgmentClassifier(FakeChat(chat_response("{not json")), model="solar-pro-4")
    report = await JudgmentGuard(clf, provider="upstage", model="solar-pro-4").check(["가."])
    assert report.error == "parse_error" and report.problem == "judgment_guard_unavailable"


async def test_upstage_credit_403_is_raised_once_and_recorded() -> None:
    from housing_rag.llm.openai_errors import classify, describe

    client = FakeChat(credit_error())
    meter = UsageMeter(UPSTAGE_PRICES)
    clf = UpstageJudgmentClassifier(client, model="solar-pro-4", meter=meter)
    with pytest.raises(Exception) as caught:
        clf.classify(["가."])
    assert len(client.requests) == 1  # 분류기는 재시도하지 않는다
    assert classify(caught.value) == "fatal"
    assert describe(caught.value) == "PermissionDeniedError:403:api_key_is_not_allowed"
    assert describe(RuntimeError("x")) is None
    (rec,) = meter.records
    assert (rec.ok, rec.error_type, rec.input_tokens) == (False, "PermissionDeniedError", 0)
    report = await JudgmentGuard(clf, provider="upstage", model="solar-pro-4").check(["가."])
    assert report.error == "fatal" and report.problem == "judgment_guard_unavailable"


def test_build_upstage_guard_from_env() -> None:
    from housing_rag.agent.guard import GuardSettings, build_classifier

    s = settings(UPSTAGE_API_KEY=FAKE_KEY, OPENAI_API_KEY="sk-other-000000000000")
    assert build_judgment_guard(s, env={}, client=FakeOpenAI(None)).provider == "openai"

    guard = build_judgment_guard(s, env={"GUARD_PROVIDER": "upstage"}, client=FakeChat(None))
    clf = guard.classifier
    assert isinstance(clf, UpstageJudgmentClassifier)
    assert (guard.provider, guard.model, clf.model) == ("upstage", "solar-pro-4", "solar-pro-4")
    assert clf.reasoning_effort is None and clf.temperature == 0.0 and clf.frequency_penalty == 0.0
    assert guard.regex_addressed_default is False  # LLM이 붙었으니 규칙 (7) 끔 (regex_off+llm)
    assert guard.info()["guard_provider"] == "upstage"

    env = {
        "GUARD_PROVIDER": "upstage",
        "UPSTAGE_GUARD_MODEL": "solar-pro-4-260806",
        "UPSTAGE_GUARD_REASONING_EFFORT": "LOW",
        "UPSTAGE_GUARD_TEMPERATURE": "",
        "UPSTAGE_GUARD_FREQUENCY_PENALTY": "0.5",
        "UPSTAGE_BASE_URL": "https://example.test/v1/",
        "GUARD_MAX_OUTPUT_TOKENS": "900",
        "GUARD_TIMEOUT_S": "4",
        "OPENAI_GUARD_REASONING_EFFORT": "high",  # 다른 공급자 값은 섞이지 않는다
    }
    gs = GuardSettings.from_env(env, s)
    assert gs.upstage_base_url == "https://example.test/v1"
    tuned, model = build_classifier(s, gs, client=FakeChat(None))
    assert isinstance(tuned, UpstageJudgmentClassifier) and model == "solar-pro-4-260806"
    assert (tuned.reasoning_effort, tuned.temperature, tuned.frequency_penalty) == (
        "low",
        None,
        0.5,
    )
    assert (tuned.max_output_tokens, tuned.timeout_s) == (900, 4.0)

    with pytest.raises(GuardConfigError, match="UPSTAGE_API_KEY") as missing:
        build_judgment_guard(settings(), env={"GUARD_PROVIDER": "upstage"})
    assert missing.value.kind == "missing_key:UPSTAGE_API_KEY"
    for name, value in (
        ("UPSTAGE_GUARD_REASONING_EFFORT", "on"),
        ("UPSTAGE_GUARD_TEMPERATURE", "hot"),
        ("UPSTAGE_GUARD_FREQUENCY_PENALTY", "3"),
        ("UPSTAGE_BASE_URL", "https://user:pw@example.test/v1"),
    ):
        with pytest.raises(GuardConfigError) as bad:
            GuardSettings.from_env({"GUARD_PROVIDER": "upstage", name: value}, s)
        assert bad.value.kind == f"invalid:{name}" and "pw@" not in str(bad.value)


def test_real_upstage_client_is_built_without_network_and_hides_key() -> None:
    s = settings(UPSTAGE_API_KEY=FAKE_KEY)
    guard = build_judgment_guard(s, env={"GUARD_PROVIDER": "upstage"})
    assert guard.enabled and "<set>" in repr(s)
    assert FAKE_KEY not in repr(s) and FAKE_KEY not in repr(guard.info())
    assert FAKE_KEY not in repr(vars(guard)) and FAKE_KEY not in repr(vars(guard.classifier))
    assert str(guard.classifier._client.base_url).rstrip("/") == "https://api.upstage.ai/v1"  # type: ignore[union-attr]
    assert guard.classifier._client.max_retries == 0  # type: ignore[union-attr]


def test_upstage_price_is_in_default_table() -> None:
    """단가는 코드가 아니라 prices.toml에 있다. 스냅샷 이름으로 요청해도 응답 모델로는 못 찾는다."""
    price = PriceTable.load().lookup("upstage", "solar-pro-4")
    assert price is not None and (price.input, price.cached_input, price.output) == (
        0.15,
        0.03,
        0.60,
    )
    meter = UsageMeter(PriceTable.load())
    rec = meter.record(
        provider="upstage",
        model="solar-pro-4",
        operation="guard",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        response_model="solar-pro-4-260806",
    )
    assert rec.cost_usd == pytest.approx(0.75)
