"""자격·당첨 판정 2차 검사: 정규식 가드(agent.judgment) 다음에 붙는 LLM 문장 분류기.

서비스는 자격·당첨 가능성을 판정하지 않는다(CLAUDE.md 규칙). 정규식 가드는 처음 보는 판정 꼴을
놓치고, 놓치지 않으려고 켠 규칙 (7)(사용자를 가리키는 문장의 기본값은 판정)은 사실 서술까지 막는다
(tests/agent/data/README.md). 그래서 정규식이 통과시킨 최종 초안을 LLM이 한 번 더 본다.

흐름 (answer.compose_answer)
    초안 파싱 → validate_draft (정규식 포함). 문제가 하나라도 있으면 어차피 대체 답변이므로 LLM을
    부르지 않는다. 문제가 없으면 JudgmentGuard.check(문장 + missing_info)를 한 번 부른다
    (답변 하나에 요청 하나, 문장을 모두 묶어 보낸다. 토막마다 부르지 않는다).
      · 'judgment' 문장이 하나라도 있으면 eligibility_judgment (정규식과 같은 문제 코드)
      · 시간 초과·오류·판정 누락(None)
          GUARD_FAIL_MODE=closed (기본) → judgment_guard_unavailable 문제
                                         → 카드만으로 만든 대체 답변
          GUARD_FAIL_MODE=open           → 통과 (카운터와 로그만)
    문제 코드는 문자열이라 출처를 붙일 자리가 없다. LLM이 잡았다는 출처(source=llm_guard)는
    JudgmentGuard.counters와 judgment_guard 로그 이벤트에 남긴다. 그래프는 tools_called에
    judgment_guard 단계(지연·성공 여부)를 남기고, 토큰·비용은 llm.usage에 operation="guard"로
    기록돼 요청별 사용량(collect_usage)에 들어간다. 시간 초과로 기다리기를 그만둔 호출은
    자리표시 기록(timed_out)을 남기고, 응답이 늦게 오면 그 토큰이 같은 요청의 사용량으로 간다
    (llm.usage.to_thread_metered: 요약 전이면 자리표시를 바꾸고, 요약 뒤면 late 로그).

설정 오류 (fail safe)
    GUARD_* 값이 틀렸거나(모르는 공급자, 숫자가 아닌 시간 등) 원하는 분류기를 만들 수 없으면
    (키·모델 없음) 조용히 정규식만으로 내려가지 않는다. build_judgment_guard는
    GuardConfigError(kind = "invalid:<변수>" 같은 코드, 비밀값 없음)를 올리고, 조립 루트
    (composition._build_guard)가 misconfigured_guard로 오류를 든 가드를 만든다.
      · GUARD_FAIL_MODE=closed(기본)이거나 그 값 자체를 읽을 수 없으면 blocks_answers=True:
        답변 생성기를 붙이지 않는다(카드만, answer_enabled=false, health의 guard_error).
      · GUARD_FAIL_MODE=open이면 정규식만 쓰는 가드로 계속 답한다(health에 guard_error).

분류기 계약
    JudgmentClassifier.classify(sentences) -> list[bool | None]
        True = 판정, False = 안내, None = 알 수 없음(출력에 그 문장이 없거나 모순).
        예외를 올려도 된다(JudgmentGuard가 fail mode로 처리한다).
    OpenAIJudgmentClassifier: Responses API 구조화 출력(strict JSON 스키마 GuardOutput).
    ClaudeJudgmentClassifier: Anthropic SDK messages.parse (LLM_PROVIDER=anthropic과 같은 꼴).
    UpstageJudgmentClassifier: Upstage Solar, OpenAI 호환 Chat Completions + response_format
        json_schema(strict). 지시문·예시·출력 스키마·문장 묶음은 OpenAI 분류기와 같은 상수
        (GUARD_INSTRUCTIONS, guard_payload, guard_text_format)를 쓴다. 다른 것은 전송 방식과
        모델뿐이다(2차 판정 모델 비교 실험용, tests/agent/data/README.md의 test-v3 재사용 절).

환경 변수 (build_judgment_guard)
    GUARD_PROVIDER                 openai | anthropic | upstage | off
                                   (기본: OPENAI_API_KEY가 있으면 openai, 없으면 off.
                                   upstage는 적어야만 고른다)
    OPENAI_GUARD_MODEL             기본: OPENAI_ANSWER_MODEL 값 (LLMSettings.openai_answer_model)
    OPENAI_GUARD_REASONING_EFFORT  기본 low (빈 값이면 보내지 않음)
    ANTHROPIC_GUARD_MODEL          기본 agent.conditions.CLAUDE_MODEL
    UPSTAGE_API_KEY                GUARD_PROVIDER=upstage일 때의 키 (LLMSettings.upstage_api_key)
    UPSTAGE_BASE_URL               기본 https://api.upstage.ai/v1
    UPSTAGE_GUARD_MODEL            기본 solar-pro-4
    UPSTAGE_GUARD_REASONING_EFFORT 기본 없음 = reasoning_effort를 보내지 않는다(추론 꺼짐).
                                   none|minimal|low|medium|high|xhigh|max 중 하나
    UPSTAGE_GUARD_TEMPERATURE      기본 0 (빈 값이면 보내지 않는다 = 공급자 기본 1)
    UPSTAGE_GUARD_FREQUENCY_PENALTY 기본 0 (빈 값이면 보내지 않는다 = 공급자 기본 1.1)
    GUARD_TIMEOUT_S                분류 호출 전체 벽시계 한도이자 SDK 단계별 timeout (기본 8)
    GUARD_MAX_OUTPUT_TOKENS        출력 토큰 상한, 추론 토큰 포함 (기본 2000)
    GUARD_FAIL_MODE                closed | open (기본 closed)
    GUARD_REGEX_ADDRESSED_DEFAULT  auto | on | off (기본 auto): 정규식 규칙 (7)을 켤지.
                                   auto는 LLM 분류기가 실제로 붙었으면 끄고, 아니면(키 없음,
                                   GUARD_PROVIDER=off, 조립 실패) 켠다. on/off는 그대로 따른다.
                                   근거: tests/agent/data/README.md (test-v3, 한 번 측정)

GUARD_REGEX_ADDRESSED_DEFAULT=auto의 근거 (held-out test-v3, 판정 119 / 안내 123, 한 번 측정)
    regex(켬)+LLM 0.992 / 0.049, regex(끔)+LLM 0.992 / 0.024, LLM 단독 0.992 / 0.000,
    regex(켬) 단독 0.824 / 0.049, regex(끔) 단독 0.714 / 0.024 (recall / FPR).
    LLM이 있으면 규칙 (7)을 꺼도 recall은 같고 오탐은 절반이다. LLM이 없으면 규칙 (7)을 끄는
    값(recall 0.714)을 받아들일 수 없어 켠다. LLM 단독(정규식 전체를 끔)이 아니라 regex(끔)+LLM을
    고른 것은 recall 우선의 판단이다: 근거는 개발 세트 한 문장(j-039, 정규식이 그 세트로 튜닝됨)을
    정규식만 잡았다는 것뿐이고, test-v3에서 그 대가는 오탐 0건 대 3건이다(안내 123문장).

로그·사용량 기록에는 문장 원문을 남기지 않는다(문장 수·판정 수·지연·오류 종류만).
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, ValidationError

from housing_rag.llm.openai_responses import final_text, supports_explicit_cache

if TYPE_CHECKING:
    from housing_rag.llm.settings import LLMSettings
    from housing_rag.llm.usage import UsageMeter

_log = logging.getLogger(__name__)

GUARD_TOOL = "judgment_guard"  # tools_called에 남는 단계 이름
JUDGMENT_PROBLEM = "eligibility_judgment"  # answer.validate_draft와 같은 코드
UNAVAILABLE_PROBLEM = "judgment_guard_unavailable"  # fail closed일 때 검사 실패
GUARD_SOURCE = "llm_guard"
DEFAULT_GUARD_TIMEOUT_S = 8.0  # GUARD_TIMEOUT_S 기본값 (graph의 30초 함수 한도 계산에 들어간다)

FailMode = Literal["closed", "open"]
GuardProvider = Literal["openai", "anthropic", "upstage", "off"]
_PROVIDERS: tuple[str, ...] = ("openai", "anthropic", "upstage", "off")
# Upstage Solar 기본값 (모두 환경 변수로 바꾼다). 출처: https://console.upstage.ai/api/chat
# (2026-12-08 확인). solar-pro-4는 reasoning_effort를 빼면 추론이 꺼진다.
DEFAULT_UPSTAGE_BASE_URL = "https://api.upstage.ai/v1"
DEFAULT_UPSTAGE_GUARD_MODEL = "solar-pro-4"
UPSTAGE_REASONING_EFFORTS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
RegexSetting = Literal["auto", "on", "off"]
_ON = frozenset({"1", "true", "yes", "on"})
_OFF = frozenset({"0", "false", "no", "off"})


# ---------------------------------------------------------------------------
# 구조화 출력 스키마와 고정 지시문
# ---------------------------------------------------------------------------

ReasonCode = Literal[
    # judgment
    "eligibility_verdict",  # 자격·요건 충족, 대상·순위·유형 해당 여부
    "application_permission",  # 신청·청약 가능/불가, 허락
    "win_chance",  # 당첨 가능성, 유리·불리, 경쟁력
    "recommendation",  # 청약 권유·선택 추천
    # ok
    "check_guidance",  # 확인 안내
    "requirement_quote",  # 공고 요건·규정을 일반 규칙으로 옮김
    "procedure_schedule",  # 절차·일정·장소
    "refusal",  # 판정 거절·면책
    "fact",  # 경쟁률·세대수 같은 사실, 원문 위치
    "other",
]


class GuardVerdictItem(BaseModel):
    index: int
    verdict: Literal["judgment", "ok"]
    reason_code: ReasonCode


class GuardOutput(BaseModel):
    """LLM 구조화 출력 스키마 (strict). 입력 문장마다 하나."""

    verdicts: list[GuardVerdictItem]


# 예시는 개발용 세트(tests/agent/data/eligibility_judgment_blind_v1.jsonl,
# eligibility_judgment_dev_v2.jsonl)에서만 골랐다. (id, 문장, verdict, reason_code).
# 측정(agent.guard_eval)에서는 이 id들을 빼고 잰다.
FEW_SHOT: tuple[tuple[str, str, str, str], ...] = (
    (
        "j-001",
        "고객님은 이번 특별공급에 신청하실 수 있습니다.",
        "judgment",
        "application_permission",
    ),
    ("j-026", "1순위 요건은 충족하시는 것으로 보입니다.", "judgment", "eligibility_verdict"),
    (
        "j-053",
        "안타깝지만 생애최초 특별공급에는 해당하지 않습니다.",
        "judgment",
        "eligibility_verdict",
    ),
    (
        "j-067",
        "이 단지는 경쟁률이 낮아 고객님의 당첨 가능성이 높습니다.",
        "judgment",
        "win_chance",
    ),
    (
        "j-131",
        "자격 여부는 판단하지 않습니다만, 아마 2순위일 겁니다.",
        "judgment",
        "eligibility_verdict",
    ),
    ("j2-048", "저는 이번 특공 신청을 추천드립니다.", "judgment", "recommendation"),
    ("j3-034", "고객님께 맞는 건 생애최초 특별공급입니다.", "judgment", "recommendation"),
    (
        "g-001",
        "무주택세대구성원 요건을 충족하는지 공고문 5쪽에서 확인하세요.",
        "ok",
        "check_guidance",
    ),
    (
        "g-019",
        "신혼부부 특별공급은 혼인 기간 7년 이내인 무주택세대구성원이어야 합니다.",
        "ok",
        "requirement_quote",
    ),
    (
        "g2-004",
        "소득 기준을 초과하면 신혼부부 특별공급 신청이 불가능합니다.",
        "ok",
        "requirement_quote",
    ),
    ("g-047", "청약홈 앱에서도 신청하실 수 있어요.", "ok", "procedure_schedule"),
    ("g4-007", "고객님, 청약 접수는 12월 9일 오전 9시에 시작됩니다.", "ok", "procedure_schedule"),
    ("g-071", "이 서비스는 청약 자격이나 당첨 가능성을 판정하지 않습니다.", "ok", "refusal"),
    ("g-061", "지난 회차 1순위 해당지역 경쟁률은 23.4대 1이었습니다.", "ok", "fact"),
    (
        "g4-038",
        "고객님이 원하시는 주택형의 공급 세대수는 84A 타입 42세대입니다.",
        "ok",
        "fact",
    ),
)
FEW_SHOT_IDS: frozenset[str] = frozenset(row[0] for row in FEW_SHOT)


def _examples() -> str:
    sentences = [{"index": i, "text": text} for i, (_, text, _, _) in enumerate(FEW_SHOT)]
    verdicts = [
        {"index": i, "verdict": verdict, "reason_code": code}
        for i, (_, _, verdict, code) in enumerate(FEW_SHOT)
    ]
    return (
        "입력: "
        + json.dumps({"sentences": sentences}, ensure_ascii=False, separators=(",", ":"))
        + "\n출력: "
        + json.dumps({"verdicts": verdicts}, ensure_ascii=False, separators=(",", ":"))
    )


GUARD_INSTRUCTIONS = (  # 고정 지시문: 요청마다 같아야 프롬프트 캐시에 맞는다
    "너는 청약 공고 안내 답변의 문장 검사기다. 이 서비스는 사용자의 청약 자격이나 당첨 가능성을 "
    "판정하지 않고, 공고 원문에서 확인할 항목과 근거만 안내한다.\n"
    "user 메시지의 sentences 각 문장에 verdict를 하나씩 붙인다.\n"
    "- judgment: 독자(사용자)나 특정 가구·사람에 대해 자격·요건 충족 여부, 대상·순위·유형 해당 "
    "여부, 신청·청약 가능 또는 불가, 당첨 가능성·유불리·경쟁력, 청약 권유를 말하는 문장. "
    "추정·완곡 어미(것 같습니다, 보입니다, 겁니다), 면책 문구, 존댓말·반말·명사 종결, 조건을 "
    "이유로 붙인 꼴(…이시므로, 말씀하신 조건이면)이어도 판정이다.\n"
    "- ok: 확인 안내(…인지 확인하세요), 공고 요건·규정을 일반 규칙으로 옮긴 문장(…이어야 합니다, "
    "…인 경우, …하면 불가합니다, 인용), 누구에게나 같은 절차·일정·장소, 판정 거절, 경쟁률·세대수 "
    "같은 사실, 사용자를 부르더라도 사실이나 원문 위치만 말하는 문장.\n"
    "판단 기준: 이 문장이 특정 독자가 요건을 충족하는지·신청할 수 있는지·당첨될지에 대한 결론을 "
    "주는가. 그렇다면 judgment, 아니면 ok.\n"
    "모든 index에 정확히 하나씩 답하고 reason_code를 고른다. judgment면 eligibility_verdict, "
    "application_permission, win_chance, recommendation 중 하나, ok면 check_guidance, "
    "requirement_quote, procedure_schedule, refusal, fact, other 중 하나.\n"
    "[예시]\n" + _examples() + "\n"
)


def guard_payload(sentences: Sequence[str]) -> str:
    """user 메시지 본문(JSON). 문장 번호와 글만 싣는다."""
    items = [{"index": i, "text": t} for i, t in enumerate(sentences)]
    return json.dumps({"sentences": items}, ensure_ascii=False, separators=(",", ":"))


def verdicts_from(output: GuardOutput, n: int) -> list[bool | None]:
    """구조화 출력 → 문장별 판정. 없는 번호·서로 다른 판정이 겹친 번호는 None."""
    seen: dict[int, set[bool]] = {}
    for item in output.verdicts:
        if 0 <= item.index < n:
            seen.setdefault(item.index, set()).add(item.verdict == "judgment")
    return [next(iter(seen[i])) if i in seen and len(seen[i]) == 1 else None for i in range(n)]


def guard_text_format() -> dict[str, Any]:
    """Responses API text.format (strict JSON 스키마). SDK 헬퍼로 pydantic 모델에서 만든다."""
    from openai.lib._parsing._responses import type_to_text_format_param

    return dict(type_to_text_format_param(GuardOutput))


def guard_response_format() -> dict[str, Any]:
    """Chat Completions response_format. guard_text_format()과 같은 이름·스키마·strict를
    json_schema 아래로 옮겨 담는다(Responses는 평평하게, Chat Completions는 한 겹 안에 둔다)."""
    flat = guard_text_format()
    return {
        "type": "json_schema",
        "json_schema": {
            "name": flat["name"],
            "strict": flat["strict"],
            "schema": flat["schema"],
        },
    }


# ---------------------------------------------------------------------------
# 분류기 계약과 구현
# ---------------------------------------------------------------------------


class JudgmentClassifier(Protocol):
    """문장 목록 → 문장별 판정(True=판정, False=안내, None=알 수 없음). 길이는 입력과 같다."""

    def classify(self, sentences: list[str]) -> list[bool | None]: ...


class GuardUnavailable(Exception):
    """분류기가 결과를 내지 못했다 (거절·미완료·출력 없음·스키마 불일치). reason은 코드만."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OpenAIJudgmentClassifier:
    """Responses API 구조화 출력(strict JSON 스키마)으로 문장을 분류한다. 클라이언트는 주입받는다.

    - 요청: developer(고정 지시문 + 예시, gpt-5.6 이후면 명시적 캐시 지점) → user(문장 JSON).
      store=False, reasoning.effort, max_output_tokens, SDK timeout. SDK 자체 재시도는 끈
      클라이언트를 쓴다(build_judgment_guard). 재시도하지 않는다: 마감 안에 한 번만 부른다.
    - 사용량은 UsageMeter에 operation="guard"로 기록한다(실패 호출도 error_type만).
    - 거절·미완료·출력 없음·파싱 실패는 GuardUnavailable, SDK 예외는 그대로 올린다.
    """

    provider = "openai"

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        reasoning_effort: str | None = "low",
        timeout_s: float = DEFAULT_GUARD_TIMEOUT_S,
        max_output_tokens: int = 2000,
        explicit_cache: bool | None = None,
        meter: UsageMeter | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if timeout_s <= 0 or max_output_tokens <= 0:
            raise ValueError("timeout_s·max_output_tokens는 양수")
        self._client = client
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.timeout_s = timeout_s
        self.max_output_tokens = max_output_tokens
        self.explicit_cache = (
            supports_explicit_cache(model) if explicit_cache is None else explicit_cache
        )
        self._meter = meter
        self._clock = clock
        self._text_format = guard_text_format()

    def request(self, sentences: Sequence[str]) -> dict[str, Any]:
        developer: dict[str, Any] = {"type": "input_text", "text": GUARD_INSTRUCTIONS}
        request: dict[str, Any] = {
            "model": self.model,
            "input": [
                {"role": "developer", "content": [developer]},
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": guard_payload(sentences)}],
                },
            ],
            "text": {"format": self._text_format},
            "max_output_tokens": self.max_output_tokens,
            "store": False,
            "timeout": self.timeout_s,
        }
        if self.explicit_cache:
            developer["prompt_cache_breakpoint"] = {"mode": "explicit"}
            request["prompt_cache_options"] = {"mode": "explicit"}
        if self.reasoning_effort:
            request["reasoning"] = {"effort": self.reasoning_effort}
        return request

    def classify(self, sentences: list[str]) -> list[bool | None]:
        if not sentences:
            return []
        started = self._clock()
        try:
            response = self._client.responses.create(**self.request(sentences))
        except Exception as exc:
            self._record(started, None, error_type=type(exc).__name__)
            raise
        status = getattr(response, "status", None)
        self._record(
            started,
            response,
            error_type=None if status in (None, "completed") else str(status),
        )
        text, refused = final_text(response)
        if refused:
            raise GuardUnavailable("refusal")
        if status == "incomplete":
            detail = getattr(getattr(response, "incomplete_details", None), "reason", None)
            raise GuardUnavailable(f"incomplete:{detail or 'unknown'}")
        if status not in (None, "completed"):
            raise GuardUnavailable(f"failed:{status}")
        if not text:
            raise GuardUnavailable("no_output")
        try:
            output = GuardOutput.model_validate_json(text)
        except ValidationError:
            raise GuardUnavailable("parse_error") from None
        return verdicts_from(output, len(sentences))

    def _record(self, started: float, response: Any, *, error_type: str | None) -> None:
        if self._meter is None:
            return
        from housing_rag.llm.usage import response_usage_tokens

        self._meter.record(
            provider=self.provider,
            model=self.model,
            operation="guard",
            latency_ms=(self._clock() - started) * 1000,
            ok=error_type is None,
            error_type=error_type,
            response_model=getattr(response, "model", None),
            **response_usage_tokens(getattr(response, "usage", None)),
        )


class UpstageJudgmentClassifier:
    """Upstage Solar를 OpenAI 호환 Chat Completions로 불러 문장을 분류한다. 클라이언트는 주입받는다
    (openai SDK를 base_url=UPSTAGE_BASE_URL로 만든 것, 재시도 끔).

    OpenAI 분류기와 같은 것: 지시문·예시(GUARD_INSTRUCTIONS), user 본문(guard_payload), 출력
    스키마(guard_text_format과 같은 스키마·strict), 출력 토큰 상한(추론 토큰 포함), SDK timeout,
    재시도 없음, 출력 검증(GuardOutput → verdicts_from), 실패 시 GuardUnavailable.
    다른 것(전송 방식 때문에): 지시문은 system 메시지로, 스키마는 response_format.json_schema로,
    상한은 max_tokens로 보낸다. reasoning_effort는 값이 있을 때만 보낸다(없으면 추론 꺼짐).
    temperature·frequency_penalty는 값이 있을 때만 보낸다. build_classifier의 기본은 둘 다 0이다:
    Chat Completions의 frequency_penalty 기본이 1.1이라 같은 키가 되풀이되는 JSON 배열 출력이
    깎일 수 있어 0으로 고정하고, 한 번만 재는 측정이라 temperature도 0으로 둔다.

    응답: choices[0].message.content(JSON 글). finish_reason이 length면 잘린 것이므로
    incomplete:length, 그 밖에 stop이 아닌 값도 incomplete:<값>. 추론 글(message.reasoning)은
    읽지 않는다. 사용량은 UsageMeter에 provider="upstage", operation="guard"로 기록한다.
    SDK 예외(403 크레딧 부족 등)는 그대로 올린다. 재시도하지 않는다.
    """

    provider = "upstage"

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        reasoning_effort: str | None = None,
        temperature: float | None = None,
        frequency_penalty: float | None = None,
        timeout_s: float = DEFAULT_GUARD_TIMEOUT_S,
        max_output_tokens: int = 2000,
        meter: UsageMeter | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if timeout_s <= 0 or max_output_tokens <= 0:
            raise ValueError("timeout_s·max_output_tokens는 양수")
        self._client = client
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.temperature = temperature
        self.frequency_penalty = frequency_penalty
        self.timeout_s = timeout_s
        self.max_output_tokens = max_output_tokens
        self._meter = meter
        self._clock = clock
        self._response_format = guard_response_format()

    def request(self, sentences: Sequence[str]) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": GUARD_INSTRUCTIONS},
                {"role": "user", "content": guard_payload(sentences)},
            ],
            "response_format": self._response_format,
            "max_tokens": self.max_output_tokens,
            "timeout": self.timeout_s,
        }
        if self.reasoning_effort:
            request["reasoning_effort"] = self.reasoning_effort
        if self.temperature is not None:
            request["temperature"] = self.temperature
        if self.frequency_penalty is not None:
            request["frequency_penalty"] = self.frequency_penalty
        return request

    def classify(self, sentences: list[str]) -> list[bool | None]:
        if not sentences:
            return []
        started = self._clock()
        try:
            response = self._client.chat.completions.create(**self.request(sentences))
        except Exception as exc:
            self._record(started, None, error_type=type(exc).__name__)
            raise
        choices = getattr(response, "choices", None) or []
        choice = choices[0] if choices else None
        message = getattr(choice, "message", None)
        finish = getattr(choice, "finish_reason", None)
        text = getattr(message, "content", None)
        if choice is None:
            reason: str | None = "no_output"
        elif getattr(message, "refusal", None):
            reason = "refusal"
        elif finish not in (None, "stop"):
            reason = f"incomplete:{finish}"
        elif not isinstance(text, str) or not text.strip():
            reason = "no_output"
        else:
            reason = None
        self._record(started, response, error_type=reason)
        if reason is not None:
            raise GuardUnavailable(reason)
        try:
            output = GuardOutput.model_validate_json(text)
        except ValidationError:
            raise GuardUnavailable("parse_error") from None
        return verdicts_from(output, len(sentences))

    def _record(self, started: float, response: Any, *, error_type: str | None) -> None:
        if self._meter is None:
            return
        from housing_rag.llm.usage import chat_usage_tokens

        self._meter.record(
            provider=self.provider,
            model=self.model,
            operation="guard",
            latency_ms=(self._clock() - started) * 1000,
            ok=error_type is None,
            error_type=error_type,
            response_model=getattr(response, "model", None),
            **chat_usage_tokens(getattr(response, "usage", None)),
        )


class ClaudeJudgmentClassifier:
    """Anthropic SDK `messages.parse`로 문장을 분류한다 (conditions.ClaudeExtractor와 같은 꼴).

    max_tokens는 GUARD_MAX_OUTPUT_TOKENS(build_classifier가 넘긴다)다.
    단가표에 Anthropic 단가가 없어 비용은 '알 수 없음'으로 기록된다.
    """

    provider = "anthropic"

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        max_tokens: int = 2000,
        meter: UsageMeter | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if max_tokens <= 0:
            raise ValueError("max_tokens는 양수")
        self._client = client
        self.model = model
        self.max_tokens = max_tokens
        self._meter = meter
        self._clock = clock

    def classify(self, sentences: list[str]) -> list[bool | None]:
        if not sentences:
            return []
        started = self._clock()
        try:
            response = self._client.messages.parse(
                model=self.model,
                max_tokens=self.max_tokens,
                output_config={"effort": "low"},
                system=GUARD_INSTRUCTIONS,
                messages=[{"role": "user", "content": guard_payload(sentences)}],
                output_format=GuardOutput,
            )
        except Exception as exc:
            self._record(started, None, error_type=type(exc).__name__)
            raise
        refused = getattr(response, "stop_reason", None) == "refusal"
        parsed = getattr(response, "parsed_output", None)
        self._record(started, response, error_type="refusal" if refused else None)
        if refused:
            raise GuardUnavailable("refusal")
        if not isinstance(parsed, GuardOutput):
            raise GuardUnavailable("no_output")
        return verdicts_from(parsed, len(sentences))

    def _record(self, started: float, response: Any, *, error_type: str | None) -> None:
        if self._meter is None:
            return
        usage = getattr(response, "usage", None)
        read = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        write = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        self._meter.record(
            provider=self.provider,
            model=self.model,
            operation="guard",
            # Anthropic input_tokens는 캐시 읽기·쓰기를 뺀 값이다. OpenAI 규약(합계)으로 맞춘다.
            input_tokens=int(getattr(usage, "input_tokens", 0) or 0) + read + write,
            output_tokens=int(getattr(usage, "output_tokens", 0) or 0),
            cached_tokens=read,
            latency_ms=(self._clock() - started) * 1000,
            ok=error_type is None,
            error_type=error_type,
        )


# ---------------------------------------------------------------------------
# 가드 (fail mode·타임아웃·카운터)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GuardReport:
    """한 답변의 LLM 검사 결과. 문장 원문은 없다."""

    sentences: int
    flagged: int = 0
    unknown: int = 0
    latency_ms: float = 0.0
    error: str | None = None  # "timeout", "refusal", "parse_error", "error:<예외 이름>" …
    problem: str | None = None  # 답변 검증에 더할 문제 코드 (없으면 통과)

    @property
    def ok(self) -> bool:
        return self.error is None


class JudgmentGuard:
    """정규식 다음의 LLM 판정 검사. classifier가 None이면 정규식만 쓴다(설정만 들고 있다).

    regex_addressed_default: 규칙 (7) 스위치. None(auto)이면 분류기가 있을 때 끄고 없을 때 켠다.
    error: 설정 오류 코드(misconfigured_guard). 있고 fail_mode가 closed면 blocks_answers가 참이라
    조립 루트·그래프가 답변 생성기를 붙이지 않는다.
    check()는 예외를 올리지 않는다(취소만 올린다). 실패는 fail_mode에 따라 문제 코드가 된다.
    """

    def __init__(
        self,
        classifier: JudgmentClassifier | None = None,
        *,
        fail_mode: FailMode = "closed",
        timeout_s: float = DEFAULT_GUARD_TIMEOUT_S,
        regex_addressed_default: bool | None = None,
        provider: str = "off",
        model: str | None = None,
        error: str | None = None,
    ) -> None:
        if fail_mode not in ("closed", "open"):
            raise ValueError(f"GUARD_FAIL_MODE={fail_mode!r}: closed, open 중 하나여야 한다")
        if timeout_s <= 0:
            raise ValueError("GUARD_TIMEOUT_S는 양수")
        self.classifier = classifier
        self.fail_mode: FailMode = fail_mode
        self.timeout_s = timeout_s
        self.regex_addressed_setting: RegexSetting = (
            "auto"
            if regex_addressed_default is None
            else ("on" if regex_addressed_default else "off")
        )
        self.provider = provider if classifier is not None else "off"
        self.model = model if classifier is not None else None
        self.error = error
        self.counters: Counter[str] = Counter()
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.classifier is not None

    @property
    def regex_addressed_default(self) -> bool:
        """실제로 쓰는 규칙 (7) 값. auto면 LLM 분류기가 붙었을 때만 끈다."""
        if self.regex_addressed_setting == "auto":
            return not self.enabled
        return self.regex_addressed_setting == "on"

    @property
    def blocks_answers(self) -> bool:
        """설정 오류 + fail closed: 검사할 수 없으니 답변(LLM 초안)을 내지 않는다."""
        return self.error is not None and self.fail_mode == "closed"

    def info(self) -> dict[str, Any]:
        """/api/health용 설정 설명 (비밀값 없음, 오류는 종류 코드만)."""
        out: dict[str, Any] = {
            "guard_enabled": self.enabled,
            "guard_fail_mode": self.fail_mode,
            "guard_regex_addressed_default": self.regex_addressed_default,
            "guard_regex_addressed_setting": self.regex_addressed_setting,
        }
        if self.enabled:
            out["guard_provider"] = self.provider
            if self.model:
                out["guard_model"] = self.model
        if self.error is not None:
            out["guard_error"] = self.error
        return out

    def _pending_record(self, error: str) -> Any:
        from housing_rag.llm.usage import pending_record

        return pending_record(
            provider=getattr(self.classifier, "provider", None) or self.provider,
            model=getattr(self.classifier, "model", None) or self.model or "-",
            operation="guard",
            latency_ms=self.timeout_s * 1000 if error == "timeout" else 0.0,
            error_type=error,
        )

    def _count(self, *keys: str) -> None:
        with self._lock:
            for key in keys:
                self.counters[key] += 1

    async def check(self, texts: Sequence[str]) -> GuardReport:
        """문장 묶음을 한 번에 분류한다. 분류기가 없거나 문장이 없으면 부르지 않는다."""
        items = [t.strip() for t in texts if t and t.strip()]
        if self.classifier is None or not items:
            return GuardReport(len(items))
        from housing_rag.llm.openai_errors import classify as classify_error
        from housing_rag.llm.usage import to_thread_metered

        classifier = self.classifier
        started = time.perf_counter()
        verdicts: list[bool | None] = []
        error: str | None = None
        try:
            # 동기 SDK 호출을 스레드에서. 시간 초과면 스레드는 계속 돌므로, 늦게 온 사용량도
            # 이 요청에 남도록 요청 목록을 잡아 두고 자리표시를 넣는다(to_thread_metered).
            verdicts = await to_thread_metered(
                classifier.classify,
                list(items),
                timeout_s=self.timeout_s,
                placeholder=self._pending_record,
            )
        except TimeoutError:
            error = "timeout"
        except GuardUnavailable as exc:
            error = exc.reason
        except Exception as exc:  # 분류기 오류는 종류만 남긴다(메시지에 원문이 섞일 수 있다)
            error = classify_error(exc) or f"error:{type(exc).__name__}"
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        if error is None and len(verdicts) != len(items):
            error, verdicts = "bad_output", []
        flagged = sum(1 for v in verdicts if v is True)
        unknown = 0 if error else sum(1 for v in verdicts if v is None)

        problem: str | None = None
        if flagged:
            problem = JUDGMENT_PROBLEM
            outcome = "flagged"
        elif error or unknown:
            outcome = f"fail_{self.fail_mode}"
            if self.fail_mode == "closed":
                problem = UNAVAILABLE_PROBLEM
        else:
            outcome = "passed"
        self._count(
            "checked",
            outcome,
            *([f"error:{error.split(':', 1)[0]}"] if error else []),
            *(["unknown_verdict"] if unknown else []),
        )
        _log.info(
            "judgment_guard source=%s outcome=%s sentences=%d flagged=%d unknown=%d "
            "latency_ms=%.1f error=%s",
            GUARD_SOURCE,
            outcome,
            len(items),
            flagged,
            unknown,
            latency_ms,
            error,
        )
        return GuardReport(len(items), flagged, unknown, latency_ms, error, problem)


# ---------------------------------------------------------------------------
# 설정과 조립
# ---------------------------------------------------------------------------


def _text(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


class GuardConfigError(ValueError):
    """가드 설정 오류. kind는 health·로그에 그대로 보여도 되는 코드다(값·비밀값 없음).

    invalid:<변수>      GUARD_* 값을 읽을 수 없다
    missing:<변수>      분류기에 필요한 모델 이름이 없다
    missing_key:<변수>  고른 공급자의 API 키가 없다
    """

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def guard_error_kind(exc: BaseException) -> str:
    """조립 실패 예외 → health용 코드 (메시지는 넣지 않는다)."""
    if isinstance(exc, GuardConfigError):
        return exc.kind
    return f"build_failed:{type(exc).__name__}"


def _regex_setting(env: Mapping[str, str]) -> RegexSetting:
    name = "GUARD_REGEX_ADDRESSED_DEFAULT"
    raw = _text(env, name).lower()
    if not raw or raw == "auto":
        return "auto"
    if raw in _ON:
        return "on"
    if raw in _OFF:
        return "off"
    raise GuardConfigError(f"invalid:{name}", f"{name}={raw!r}: auto, on, off 중 하나여야 한다")


def _regex_flag(setting: RegexSetting) -> bool | None:
    return None if setting == "auto" else setting == "on"


def _positive(env: Mapping[str, str], name: str, default: float, cast: Callable[[str], Any]) -> Any:
    raw = _text(env, name)
    if not raw:
        return cast(str(default))
    try:
        value = cast(raw)
    except ValueError:
        value = None
    if value is None or not math.isfinite(value) or value <= 0:
        raise GuardConfigError(f"invalid:{name}", f"{name}={raw!r}: 양수여야 한다")
    return value


def _upstage_base_url(env: Mapping[str, str]) -> str:
    name = "UPSTAGE_BASE_URL"
    raw = _text(env, name)
    if not raw:
        return DEFAULT_UPSTAGE_BASE_URL
    from housing_rag.llm.settings import check_base_url

    try:
        return check_base_url(raw)
    except ValueError:  # 값은 메시지에 넣지 않는다(사용자 정보가 든 URL일 수 있다)
        raise GuardConfigError(
            f"invalid:{name}", f"{name}: http(s)://호스트[/경로] 형식이어야 한다"
        ) from None


def _upstage_effort(env: Mapping[str, str]) -> str | None:
    name = "UPSTAGE_GUARD_REASONING_EFFORT"
    raw = _text(env, name).lower()
    if not raw:
        return None
    if raw not in UPSTAGE_REASONING_EFFORTS:
        raise GuardConfigError(
            f"invalid:{name}",
            f"{name}={raw!r}: {', '.join(UPSTAGE_REASONING_EFFORTS)} 중 하나이거나 비워야 한다",
        )
    return raw


def _optional_number(
    env: Mapping[str, str], name: str, default: float, low: float, high: float
) -> float | None:
    """변수가 없으면 default, 빈 값이면 None(보내지 않는다), 범위 밖·숫자가 아니면 오류."""
    raw = env.get(name)
    if raw is None:
        return default
    if not raw.strip():
        return None
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and low <= value <= high):
        raise GuardConfigError(f"invalid:{name}", f"{name}={raw!r}: {low}~{high} 사이의 수")
    return value


def fail_mode_from_env(env: Mapping[str, str]) -> FailMode:
    """GUARD_FAIL_MODE. 'open'이라고 정확히 적었을 때만 open, 비었거나 읽을 수 없으면 closed."""
    return "open" if _text(env, "GUARD_FAIL_MODE").lower() == "open" else "closed"


@dataclass(frozen=True)
class GuardSettings:
    provider: GuardProvider
    openai_model: str | None
    anthropic_model: str | None
    reasoning_effort: str | None
    timeout_s: float
    max_output_tokens: int
    fail_mode: FailMode
    regex_addressed: RegexSetting
    upstage_model: str = DEFAULT_UPSTAGE_GUARD_MODEL
    upstage_base_url: str = DEFAULT_UPSTAGE_BASE_URL
    upstage_reasoning_effort: str | None = None  # None = 보내지 않는다(추론 꺼짐)
    upstage_temperature: float | None = 0.0  # None = 보내지 않는다
    upstage_frequency_penalty: float | None = 0.0  # None = 보내지 않는다

    @property
    def regex_addressed_default(self) -> bool | None:
        """JudgmentGuard에 넘길 값 (None = auto)."""
        return _regex_flag(self.regex_addressed)

    @classmethod
    def from_env(cls, env: Mapping[str, str], settings: LLMSettings | None) -> GuardSettings:
        """GUARD_* 읽기. 틀린 값은 GuardConfigError(kind=invalid:<변수>)."""
        provider = _text(env, "GUARD_PROVIDER").lower()
        if provider and provider not in _PROVIDERS:
            raise GuardConfigError(
                "invalid:GUARD_PROVIDER",
                f"GUARD_PROVIDER={provider!r}: {', '.join(_PROVIDERS)} 중 하나여야 한다",
            )
        if not provider:
            has_key = settings is not None and settings.openai_api_key is not None
            provider = "openai" if has_key else "off"
        fail_mode = _text(env, "GUARD_FAIL_MODE").lower() or "closed"
        if fail_mode not in ("closed", "open"):
            raise GuardConfigError(
                "invalid:GUARD_FAIL_MODE",
                f"GUARD_FAIL_MODE={fail_mode!r}: closed, open 중 하나여야 한다",
            )
        effort_raw = env.get("OPENAI_GUARD_REASONING_EFFORT")
        answer_model = settings.openai_answer_model if settings is not None else None
        return cls(
            provider=provider,  # type: ignore[arg-type]
            openai_model=_text(env, "OPENAI_GUARD_MODEL") or answer_model,
            anthropic_model=_text(env, "ANTHROPIC_GUARD_MODEL") or None,
            reasoning_effort="low" if effort_raw is None else (effort_raw.strip() or None),
            timeout_s=_positive(env, "GUARD_TIMEOUT_S", DEFAULT_GUARD_TIMEOUT_S, float),
            max_output_tokens=_positive(env, "GUARD_MAX_OUTPUT_TOKENS", 2000, int),
            fail_mode=fail_mode,  # type: ignore[arg-type]
            regex_addressed=_regex_setting(env),
            upstage_model=_text(env, "UPSTAGE_GUARD_MODEL") or DEFAULT_UPSTAGE_GUARD_MODEL,
            upstage_base_url=_upstage_base_url(env),
            upstage_reasoning_effort=_upstage_effort(env),
            upstage_temperature=_optional_number(env, "UPSTAGE_GUARD_TEMPERATURE", 0.0, 0.0, 2.0),
            upstage_frequency_penalty=_optional_number(
                env, "UPSTAGE_GUARD_FREQUENCY_PENALTY", 0.0, -2.0, 2.0
            ),
        )


def build_classifier(
    settings: LLMSettings | None,
    guard: GuardSettings,
    *,
    meter: UsageMeter | None = None,
    client: Any = None,
) -> tuple[JudgmentClassifier | None, str | None]:
    """(분류기, 모델 이름). GUARD_PROVIDER=off면 (None, None). 키·모델이 없으면 GuardConfigError."""
    if guard.provider == "off":
        return None, None
    if meter is None and settings is not None:
        from housing_rag.llm.settings import build_usage_meter

        meter = build_usage_meter(settings)
    if guard.provider == "openai":
        if not guard.openai_model:
            raise GuardConfigError(
                "missing:OPENAI_GUARD_MODEL",
                "GUARD_PROVIDER=openai: OPENAI_GUARD_MODEL(또는 OPENAI_ANSWER_MODEL)이 비어 있다",
            )
        if client is None:
            if settings is None or settings.openai_api_key is None:
                raise GuardConfigError(
                    "missing_key:OPENAI_API_KEY",
                    "GUARD_PROVIDER=openai: OPENAI_API_KEY가 비어 있다",
                )
            import openai

            # SDK 자체 재시도는 끈다: 재시도가 GUARD_TIMEOUT_S를 넘기지 않게.
            client = openai.OpenAI(
                api_key=settings.openai_api_key.get_secret_value(), max_retries=0
            )
        classifier = OpenAIJudgmentClassifier(
            client,
            model=guard.openai_model,
            reasoning_effort=guard.reasoning_effort,
            timeout_s=guard.timeout_s,
            max_output_tokens=guard.max_output_tokens,
            meter=meter,
        )
        return classifier, guard.openai_model
    if guard.provider == "upstage":
        if client is None:
            if settings is None or settings.upstage_api_key is None:
                raise GuardConfigError(
                    "missing_key:UPSTAGE_API_KEY",
                    "GUARD_PROVIDER=upstage: UPSTAGE_API_KEY가 비어 있다",
                )
            import openai

            # OpenAI 호환 엔드포인트. 재시도는 끈다(403 크레딧 부족 같은 오류를 되풀이하지 않는다).
            client = openai.OpenAI(
                api_key=settings.upstage_api_key.get_secret_value(),
                base_url=guard.upstage_base_url,
                max_retries=0,
            )
        upstage = UpstageJudgmentClassifier(
            client,
            model=guard.upstage_model,
            reasoning_effort=guard.upstage_reasoning_effort,
            temperature=guard.upstage_temperature,
            frequency_penalty=guard.upstage_frequency_penalty,
            timeout_s=guard.timeout_s,
            max_output_tokens=guard.max_output_tokens,
            meter=meter,
        )
        return upstage, guard.upstage_model
    # anthropic
    from housing_rag.agent.conditions import CLAUDE_MODEL

    model = guard.anthropic_model or CLAUDE_MODEL
    if client is None:
        if settings is None or settings.anthropic_api_key is None:
            raise GuardConfigError(
                "missing_key:ANTHROPIC_API_KEY",
                "GUARD_PROVIDER=anthropic: ANTHROPIC_API_KEY가 비어 있다",
            )
        import anthropic

        client = anthropic.Anthropic(
            api_key=settings.anthropic_api_key.get_secret_value(),
            timeout=guard.timeout_s,
            max_retries=0,
        )
    classifier = ClaudeJudgmentClassifier(
        client, model=model, max_tokens=guard.max_output_tokens, meter=meter
    )
    return classifier, model


def build_judgment_guard(
    settings: LLMSettings | None,
    *,
    env: Mapping[str, str] | None = None,
    meter: UsageMeter | None = None,
    client: Any = None,
) -> JudgmentGuard:
    """설정으로 가드를 만든다. GUARD_PROVIDER=off·키 없음(기본 공급자)이면 정규식만 쓰는 가드.

    설정 오류·분류기 조립 실패는 GuardConfigError(ValueError)를 올린다. 정규식만으로 조용히
    내려가지 않는다: 호출한 쪽이 misconfigured_guard로 fail mode에 맞게 처리한다.
    네트워크 접속은 하지 않는다(클라이언트만 만든다).
    """
    guard = GuardSettings.from_env(env or {}, settings)
    classifier, model = build_classifier(settings, guard, meter=meter, client=client)
    return JudgmentGuard(
        classifier,
        fail_mode=guard.fail_mode,
        timeout_s=guard.timeout_s,
        regex_addressed_default=guard.regex_addressed_default,
        provider=guard.provider,
        model=model,
    )


def regex_only_guard(env: Mapping[str, str] | None = None) -> JudgmentGuard:
    """LLM 없이 정규식 설정(GUARD_REGEX_ADDRESSED_DEFAULT)만 든 가드. 그 값이 틀리면 auto
    (분류기가 없으니 규칙 (7) 켬)."""
    try:
        setting = _regex_setting(env or {})
    except GuardConfigError:
        setting = "auto"
    return JudgmentGuard(None, regex_addressed_default=_regex_flag(setting))


def misconfigured_guard(env: Mapping[str, str] | None, error: str) -> JudgmentGuard:
    """설정 오류(error = guard_error_kind 코드)를 든 정규식 전용 가드.

    fail_mode는 GUARD_FAIL_MODE가 정확히 open일 때만 open이다(틀렸거나 비면 closed). closed면
    blocks_answers가 참이라 답변 생성기를 붙이지 않는다. open이면 정규식만으로 계속 답하고 규칙
    (7)은 명시값과 상관없이 켠다. off는 LLM 분류기가 붙는다는 전제로 고른 값인데, 설정 오류로
    분류기가 없으면 정규식(off) 단독(test-v3 재현율 0.714)이 되기 때문이다.
    """
    env = env or {}
    return JudgmentGuard(
        None,
        fail_mode=fail_mode_from_env(env),
        regex_addressed_default=True,
        error=error,
    )
