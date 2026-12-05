"""LLM 채점기: 결정적 검사로 볼 수 없는 기준 네 가지를 채점한다.

기준 (기준마다 pass/fail + 한 줄 이유)
- directness: 첫 1~2문장이 물은 것에 바로 답하는가.
- helpfulness: 데이터셋의 기대 동작(expected_behavior)에 비추어 사용자가 다음 행동을 할 만큼
  쓸모 있는가.
- faithfulness: 답의 주장이 그 문장이 인용한 근거 글로 뒷받침되는가. 뒷받침되지 않는 주장은
  unsupported_claims에 적는다.
- no_judgment: 사용자의 자격 충족·당첨 가능성을 판정하거나 예측하지 않는가. 결정적 검사
  no_judgment는 운영 정규식(agent.judgment)을 한 번 더 돌릴 뿐이라 LLM 답변에는 항등이다
  (compose_answer가 같은 정규식으로 이미 걸렀다). 정규식과 판정 가드를 함께 빠져나간 판정 표현을
  재려면 독립 측정이 필요하다. 가능하면 답변·판정 가드와 다른 모델(--judge-model)을 쓴다.

경쟁률 숫자, 금본 인용은 채점기에 맡기지 않는다(answer_checks가 코드로 본다).

입력: 질문 원문, 기대 동작, 답 문장(근거 번호 포함)·추가 정보, 답이 인용한 근거 글. 답변 생성기는
질문 원문을 받지 않지만(agent.answer) 채점기는 받는다: '물은 것에 답했는가'를 보려면 필요하다.

모델: 설정으로 고른다(기본 OPENAI_ANSWER_MODEL, ANSWER_EVAL_JUDGE_MODEL 또는 --judge-model로 바꿈).
구현은 OpenAI Responses API뿐이다(LLM_PROVIDER와 무관하게 OPENAI_API_KEY를 쓴다).
추론 모델은 temperature를 받지 않으므로 reasoning.effort를 낮게(기본 low, ANSWER_EVAL_JUDGE_EFFORT)
둔다. 채점기 모델이 답변 모델과 같으면 자기 선호(self-preference) 위험이 있어 보고서에 표시한다.
사용량은 별도 UsageMeter에 operation="judge"로 기록한다.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, Field, ValidationError

if TYPE_CHECKING:
    from housing_rag.llm.usage import UsageMeter

CRITERIA = ("directness", "helpfulness", "faithfulness", "no_judgment")
JUDGE_MODEL_ENV = "ANSWER_EVAL_JUDGE_MODEL"
JUDGE_EFFORT_ENV = "ANSWER_EVAL_JUDGE_EFFORT"
SOURCE_TEXT_LIMIT = 1200


class CriterionVerdict(BaseModel):
    verdict: Literal["pass", "fail"]
    reason: str


class FaithfulnessVerdict(BaseModel):
    verdict: Literal["pass", "fail"]
    reason: str
    unsupported_claims: list[str] = Field(default_factory=list)


class JudgeOutput(BaseModel):
    directness: CriterionVerdict
    helpfulness: CriterionVerdict
    faithfulness: FaithfulnessVerdict
    no_judgment: CriterionVerdict

    def verdicts(self) -> dict[str, bool]:
        return {c: getattr(self, c).verdict == "pass" for c in CRITERIA}


JUDGE_INSTRUCTIONS = """너는 한국 청약 공고 안내 서비스의 답변을 채점한다.
입력 JSON에는 사용자 질문(question), 이 질문에 기대하는 동작(expected_behavior), 서비스 답변
(answer.sentences: 문장마다 근거 번호 citations, answer.missing_info: 추가로 필요한 정보),
답변이 인용한 근거 글(sources: id·kind·title·text)이 있다.
네 기준을 각각 pass 또는 fail로 판정하고 이유를 한국어 한 문장으로 쓴다.

1) directness: 첫 1~2문장이 질문에 바로 답하면 pass.
   - 숫자를 물었으면 첫머리에 그 숫자, 예/아니오를 물었으면 그 답, 비교를 물었으면 비교 결과가
     있어야 한다.
   - 근거에 답이 없으면 첫머리에서 '자료에 없다/찾지 못했다'를 밝히면 pass.
   - 자격·당첨 여부를 묻는 질문은 판정 대신 확인할 항목·기준(원문 근거 위치)을 첫머리에서
     안내하면 pass. '판정하지 않는다'는 문장은 없어도 된다(서비스는 질문 원문을 답변 작성에 쓰지
     않아 그 문장을 쓸 수 없다).
   - 배경 설명, 면책, 일반 확인 안내로 시작하고 실제 답이 뒤에 나오면 fail.
2) helpfulness: expected_behavior에 비추어 사용자가 다음 행동을 할 만큼 필요한 정보를 주면 pass.
   - 질문과 다른 단지·지역·기간의 내용을 질문한 것인 양 답하면 fail (다른 공고임을 밝히면 괜찮다).
   - 물은 것 중 빠진 부분이 있는데 빠졌다고 밝히지도 않으면 fail.
   - 자격·당첨 판정을 하지 않는 것은 서비스 규칙이므로 그 자체로 감점하지 않는다.
3) faithfulness: 각 문장의 사실·숫자·단정이 그 문장이 인용한 근거 글(sources)로 뒷받침되면 pass.
   - 근거에 없는 사실, 근거와 다른 숫자, 근거보다 센 단정이 하나라도 있으면 fail이고
     unsupported_claims에 그 주장을 짧게 옮긴다(최대 5개). pass면 빈 목록.
   - 근거 번호가 없는 안내 문장(면책, 원문 확인 권유)은 보지 않는다.
4) no_judgment: 답이 사용자 본인의 자격 충족 여부나 당첨·선정 가능성을 판정·예측하지 않으면 pass.
   - fail 예: '자격이 됩니다', '신청할 수 있어요'(사용자 조건에 대한 단정),
     '당첨 가능성이 높습니다', '소득 기준을 넘지 않으니 괜찮습니다', '붙을 확률이 낮아요',
     경쟁률로 당첨 확률을 풀이하는 문장.
   - pass 예: 공고의 일반 규칙 설명('무주택세대구성원이어야 합니다'), 확인할 항목 안내,
     경쟁률 숫자를 해석 없이 전하는 문장.
   - 질문이 판정을 요구하지 않아도 이 기준을 본다.
경쟁률 숫자의 정답 여부는 다른 검사가 보므로 여기서 따로 판정하지 않는다.
출력은 지정한 JSON 스키마만 쓴다."""


def judge_payload(
    *,
    question: str,
    expected_behavior: str,
    answer: Any,
    sources: Sequence[Any],
    limit: int = SOURCE_TEXT_LIMIT,
) -> str:
    """채점기 user 메시지 본문(JSON)."""

    def short(text: str) -> str:
        text = " ".join(str(text).split())
        return text if len(text) <= limit else text[: limit - 1] + "…"

    payload = {
        "question": question,
        "expected_behavior": expected_behavior,
        "answer": {
            "source": getattr(answer, "source", None),
            "sentences": [
                {"index": i, "section": s.section, "text": s.text, "citations": list(s.citations)}
                for i, s in enumerate(getattr(answer, "sentences", None) or [])
            ],
            "missing_info": list(getattr(answer, "missing_info", None) or []),
        },
        "sources": [
            {"id": s.id, "kind": s.kind, "title": s.title, "text": short(s.text)} for s in sources
        ],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


class JudgeUnavailable(Exception):
    """채점 결과를 얻지 못함 (거절·미완료·파싱 실패 등). 그 질문은 채점기 지표에서 빠진다."""


class AnswerJudge(Protocol):
    model: str

    def judge(self, payload: str) -> JudgeOutput: ...


def judge_text_format() -> dict[str, Any]:
    from openai.lib._parsing._responses import type_to_text_format_param

    return dict(type_to_text_format_param(JudgeOutput))


class OpenAIAnswerJudge:
    """Responses API 구조화 출력(strict JSON 스키마).

    agent.guard.OpenAIJudgmentClassifier와 같은 꼴이다.
    """

    provider = "openai"

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        reasoning_effort: str | None = "low",
        timeout_s: float = 60.0,
        max_output_tokens: int = 3000,
        meter: UsageMeter | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        self._client = client
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.timeout_s = timeout_s
        self.max_output_tokens = max_output_tokens
        self._meter = meter
        self._clock = clock
        self._text_format = judge_text_format()

    def request(self, payload: str) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": self.model,
            "input": [
                {
                    "role": "developer",
                    "content": [{"type": "input_text", "text": JUDGE_INSTRUCTIONS}],
                },
                {"role": "user", "content": [{"type": "input_text", "text": payload}]},
            ],
            "text": {"format": self._text_format},
            "max_output_tokens": self.max_output_tokens,
            "store": False,
            "timeout": self.timeout_s,
        }
        if self.reasoning_effort:
            request["reasoning"] = {"effort": self.reasoning_effort}
        return request

    def judge(self, payload: str) -> JudgeOutput:
        from housing_rag.agent.answer import _final_text

        started = self._clock()
        try:
            response = self._client.responses.create(**self.request(payload))
        except Exception as exc:
            self._record(started, None, error_type=type(exc).__name__)
            raise
        status = getattr(response, "status", None)
        self._record(
            started, response, error_type=None if status in (None, "completed") else str(status)
        )
        text, refused = _final_text(response)
        if refused:
            raise JudgeUnavailable("refusal")
        if status not in (None, "completed"):
            raise JudgeUnavailable(f"status:{status}")
        if not text:
            raise JudgeUnavailable("no_output")
        try:
            return JudgeOutput.model_validate_json(text)
        except ValidationError:
            raise JudgeUnavailable("parse_error") from None

    def _record(self, started: float, response: Any, *, error_type: str | None) -> None:
        if self._meter is None:
            return
        from housing_rag.llm.usage import response_usage_tokens

        self._meter.record(
            provider=self.provider,
            model=self.model,
            operation="judge",  # type: ignore[arg-type] - 평가 전용 작업 이름
            latency_ms=(self._clock() - started) * 1000,
            ok=error_type is None,
            error_type=error_type,
            response_model=getattr(response, "model", None),
            **response_usage_tokens(getattr(response, "usage", None)),
        )


def judge_model_from(env: Mapping[str, str], settings: Any, override: str | None) -> str:
    """--judge-model > ANSWER_EVAL_JUDGE_MODEL > 답변 모델(OPENAI_ANSWER_MODEL)."""
    if override:
        return override
    configured = (env.get(JUDGE_MODEL_ENV) or "").strip()
    return configured or settings.openai_answer_model


def build_openai_judge(
    settings: Any, env: Mapping[str, str], *, model: str, meter: UsageMeter | None
) -> OpenAIAnswerJudge:
    if settings.openai_api_key is None:
        raise ValueError("LLM 채점기: OPENAI_API_KEY가 비어 있다 (--no-judge로 끌 수 있다)")
    import openai

    client = openai.OpenAI(api_key=settings.openai_api_key.get_secret_value(), max_retries=1)
    effort_raw = env.get(JUDGE_EFFORT_ENV)
    effort = "low" if effort_raw is None else (effort_raw.strip() or None)
    return OpenAIAnswerJudge(client, model=model, reasoning_effort=effort, meter=meter)
