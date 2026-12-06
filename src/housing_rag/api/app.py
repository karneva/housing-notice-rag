"""FastAPI 앱 (계획서 9장).

- `POST /api/ask`: 입력 검증 → (그래프 팩토리가 만든) 실행기 호출 → 카드별 상태를 공통 응답으로
  반환한다. 답변 생성기가 붙어 있으면 검증된 답변(또는 카드만으로 만든 대체 답변)과
  요청별 사용량 요약(토큰·추정 비용·단계별 지연)을 함께 싣는다.
- `POST /api/ask/stream`: 같은 입력, Server-Sent Events 응답. 이벤트 순서:
      (notice: 비용 상한으로 LLM을 건너뛸 때만) → conditions → card(카드마다, 준비되는 즉시)
      → cards_done(상태·데이터 기준일)
      → answer_delta(답변 글 토막, 검증 전 초안) … → answer_final(검증본 또는 대체 답변+사유)
      → usage → done
  오류는 `error` 이벤트 하나로 알리고 끝낸다. 10초 넘게 보낼 것이 없으면 SSE 주석(`: keep-alive`)을
  보낸다. 클라이언트 연결이 끊기면 그래프·답변 생성(LLM 스트림)을 취소한다(EventStreamResponse).
  Vercel Python 함수는 StreamingResponse 스트리밍을 지원한다
  (https://vercel.com/docs/functions/streaming-functions, 2026-12-05 확인).
- `GET /`: 질문·스트리밍 답변·카드를 보여 주는 정적 페이지(api/static, 빌드 단계 없음).
- 요청 ID: `X-Request-ID` 헤더 값(형식 검사 통과 시) 또는 uuid4. 응답 본문과 헤더에 모두 싣는다.
- 공개 API 보호: 질문 길이 1~1000자, 클라이언트별 호출 횟수 제한(429: 인스턴스 메모리 1차 +
  DB 고정 창 2차, 해시한 IP), 하루 LLM 비용 상한(넘으면 LLM 없이 카드만). api.ops 참고.
- `POST /api/feedback`: 답변 하나에 대한 👍/👎와 정해진 사유 코드. 질문·자유 입력·IP는 받지 않는다.
- `GET /api/coverage`: 화면 안내용 데이터 범위(게시 공고 수·공고일 범위, 경쟁률 기간). 캐시.
- 구조화 로그: _LOG_FIELDS 화이트리스트의 코드·숫자 필드만 남긴다(request_id, tool, duration_ms,
  ok, error_type 등).
  도구 호출은 끝나는 즉시 기록한다 → 요청 전체가 504로 끝나도 도구별 소요 시간이 남는다.
  가구 조건이 든 질문 원문과 비밀값은 남기지 않는다.

LangGraph 실행은 `graph_factory` 뒤에 둔다.
테스트는 가짜 도구를 넣은 그래프나 가짜 실행기를 주입한다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import suppress
from dataclasses import asdict
from datetime import date
from importlib import resources
from typing import Annotated, Any, Literal, Protocol

import anyio
from fastapi import Body, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from starlette.types import Message, Receive, Scope, Send

from housing_rag.agent.answer import ComposedAnswer
from housing_rag.agent.cards import Card, NoticeChecklistCard
from housing_rag.agent.graph import (
    AnswerDeltaEvent,
    AnswerFinalEvent,
    AskEvent,
    AskResult,
    AskTimings,
    CardEvent,
    CardsDoneEvent,
    ConditionsEvent,
    DoneEvent,
    RequestBudgetExceeded,
    ToolCallRecord,
    llm_skipped,
    tool_call_listener,
)
from housing_rag.api.ops import (
    LLM_SKIP_MESSAGES,
    DailyBudget,
    LlmSkipReason,
    OpsServices,
    client_ip,
)
from housing_rag.llm.usage import UsageRecord, UsageSink, collect_usage
from housing_rag.store.ops import (
    ANSWER_SOURCES,
    CARD_KINDS,
    CARD_STATUSES,
    FEEDBACK_REASONS,
    FeedbackRecord,
    MemoryOpsStore,
    latency_bucket,
)

logger = logging.getLogger("housing_rag.api")

REQUEST_ID_HEADER = "X-Request-ID"
ASK_PATH = "/api/ask"
ASK_STREAM_PATH = "/api/ask/stream"
FEEDBACK_PATH = "/api/feedback"
COVERAGE_PATH = "/api/coverage"
# 호출 횟수 제한 범위: 경로 → 범위 이름 (DB 창 키에 들어간다)
RATE_LIMIT_SCOPES = {ASK_PATH: "ask", ASK_STREAM_PATH: "ask", FEEDBACK_PATH: "feedback"}
HEARTBEAT_S = 10.0  # 보낼 이벤트가 없을 때 SSE 주석을 보내는 간격 (프록시 유휴 연결 끊김 방지)
# SSE 프레임 하나를 보내는 데 이보다 오래 걸리면 끊긴 연결로 본다 (프레임은 수 KB, 쓰기 버퍼가
# 찬 채로 이만큼 비지 않으면 클라이언트가 읽지 않는 것이다).
SEND_STALL_S = 15.0
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


# ---------------------------------------------------------------------------
# 실행기 계약
# ---------------------------------------------------------------------------


class AskRunner(Protocol):
    """그래프 실행기. housing_rag.agent.graph.AskGraph가 이 형태를 따른다.

    stream(question, overrides) -> AsyncIterator[AskEvent]도 있으면 /api/ask/stream이 그것을
    쓴다. 없으면(가짜 실행기 등) run() 결과를 이벤트로 풀어 보낸다(카드가 한꺼번에 나간다).
    """

    async def run(self, question: str, overrides: dict[str, Any] | None = None) -> AskResult: ...


GraphFactory = Callable[[], AskRunner]


# ---------------------------------------------------------------------------
# 요청·응답 모델
# ---------------------------------------------------------------------------

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]


class ConditionOverrides(BaseModel):
    """추출된 조건을 화면에서 고칠 때 쓰는 선택 입력. None이면 추출값을 유지한다."""

    model_config = ConfigDict(extra="forbid")

    region: ShortText | None = None
    # 지역끼리 나란히 비교할 지역들 (경쟁률 비교일 때만 쓰인다). 빈 목록이면 지역 비교를 끈다.
    compare_regions: list[ShortText] | None = Field(None, max_length=10)
    supply_types: list[ShortText] | None = Field(None, max_length=10)
    household_situations: list[ShortText] | None = Field(None, max_length=10)
    commute_destination: ShortText | None = None
    wants_childcare: bool | None = None
    wants_competition: bool | None = None
    wants_commute: bool | None = None
    wants_similar_regions: bool | None = None


class AskRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ]
    overrides: ConditionOverrides | None = None


class ToolCallOut(BaseModel):
    tool: str
    duration_ms: float
    ok: bool
    error_type: str | None = None


class LlmCallOut(BaseModel):
    """LLM·임베딩 호출 하나의 사용량 (llm.usage.UsageRecord). 텍스트 필드는 없다."""

    provider: str
    model: str
    operation: str
    ok: bool
    error_type: str | None = None
    input_tokens: int
    cached_tokens: int
    cache_write_tokens: int
    output_tokens: int
    reasoning_tokens: int
    latency_ms: float
    cost_usd: float | None  # None = 단가를 몰라 계산하지 않음
    # 마감(시간 초과·취소)으로 기다리기를 그만둔 호출. 토큰이 0이면 응답 전에 도착하지 않았다
    # (cost_is_lower_bound). 응답 뒤에 도착한 사용량은 llm_usage_late 로그로 남는다.
    timed_out: bool = False


class StepOut(BaseModel):
    step: str
    duration_ms: float
    ok: bool


class TimingsOut(BaseModel):
    """요청 시작부터의 경과 시간(ms). 단계가 없으면 null."""

    first_card_ms: float | None = None
    cards_ms: float | None = None
    first_token_ms: float | None = None
    answer_ms: float | None = None
    total_ms: float | None = None


class UsageSummary(BaseModel):
    """요청 하나의 사용량: 토큰·추정 비용(USD)·단계별 지연."""

    llm_calls: list[LlmCallOut] = Field(default_factory=list)
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    # 합계. 단가를 모르는 호출이 있으면 null. 취소·연결 실패로 토큰 수를 못 받은 호출은 0으로
    # 더해지므로 그때는 cost_is_lower_bound가 참이다(실제 과금은 이보다 클 수 있음).
    cost_usd: float | None = 0.0
    cost_is_lower_bound: bool = False
    steps: list[StepOut] = Field(default_factory=list)
    timings: TimingsOut = Field(default_factory=TimingsOut)


class AskResponse(BaseModel):
    request_id: str
    # 마지막으로 게시된 데이터 배치의 기준일 (DataVersionTool). 조회 실패·게시본 없음이면 null
    data_as_of: date | None
    status: Literal["ok", "partial", "failed"]
    cards: list[Card]
    tools_called: list[ToolCallOut]
    # 답변 생성기가 없으면 null. source="fallback"이면 reason에 대체 사유 코드가 있다.
    answer: ComposedAnswer | None = None
    usage: UsageSummary | None = None
    # 이 요청에서 LLM을 부르지 않은 사유 (daily_budget: 하루 비용 상한 도달, budget_unavailable:
    # 비용 확인 실패). null이면 평소대로. notice는 화면에 그대로 보일 안내 문장이다.
    llm_skipped: LlmSkipReason | None = None
    notice: str | None = None


_RequestIdText = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,128}$")]
_ModelName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:/-]{1,64}$")]


class FeedbackRequest(BaseModel):
    """답변 의견. 자유 입력 칸은 없다(extra=forbid): 질문·의견 글·IP를 받지 않는다.

    cards·answer_source·models·latency_ms는 화면이 그 답변 응답에서 그대로 옮긴 값이다(자기 보고).
    정해진 값만 받으므로 집계에 쓸 수 있고, 지연은 구간으로만 저장한다.
    """

    model_config = ConfigDict(extra="forbid")

    request_id: _RequestIdText
    rating: Literal["up", "down"]
    reason: Literal[FEEDBACK_REASONS] | None = None  # type: ignore[valid-type]
    cards: dict[Literal[CARD_KINDS], Literal[CARD_STATUSES]] = Field(  # type: ignore[valid-type]
        default_factory=dict, max_length=len(CARD_KINDS)
    )
    answer_source: Literal[ANSWER_SOURCES] | None = None  # type: ignore[valid-type]
    models: list[_ModelName] = Field(default_factory=list, max_length=4)
    latency_ms: float | None = Field(None, ge=0, le=3_600_000)


class FeedbackResponse(BaseModel):
    request_id: str  # 이 의견 요청의 ID (의견을 단 답변의 ID가 아님)
    stored: bool


class CoverageResponse(BaseModel):
    """화면의 데이터 범위 안내. 모르는 값은 null."""

    notices: dict[str, Any] | None = None  # {"count", "from", "to"} (원공고 기준일)
    competition: dict[str, Any] | None = None  # {"from", "to"} (경쟁률 공고일)


def build_usage_summary(
    records: Sequence[UsageRecord],
    tools_called: Sequence[ToolCallRecord],
    timings: AskTimings | None,
) -> UsageSummary:
    calls = [
        LlmCallOut(
            provider=r.provider,
            model=r.model,
            operation=r.operation,
            ok=r.ok,
            error_type=r.error_type,
            input_tokens=r.input_tokens,
            cached_tokens=r.cached_tokens,
            cache_write_tokens=r.cache_write_tokens,
            output_tokens=r.output_tokens,
            reasoning_tokens=r.reasoning_tokens,
            latency_ms=r.latency_ms,
            cost_usd=r.cost_usd,
            timed_out=r.timed_out,
        )
        for r in records
    ]
    cost: float | None = 0.0
    for r in records:
        if r.cost_usd is None:
            if r.input_tokens or r.output_tokens or r.cache_write_tokens:
                cost = None
        elif cost is not None:
            cost += r.cost_usd
    return UsageSummary(
        llm_calls=calls,
        input_tokens=sum(r.input_tokens for r in records),
        cached_tokens=sum(r.cached_tokens for r in records),
        output_tokens=sum(r.output_tokens for r in records),
        reasoning_tokens=sum(r.reasoning_tokens for r in records),
        cost_usd=None if cost is None else round(cost, 6),
        cost_is_lower_bound=any(
            not r.ok and not (r.input_tokens or r.output_tokens) for r in records
        ),
        steps=[StepOut(step=c.tool, duration_ms=c.duration_ms, ok=c.ok) for c in tools_called],
        timings=TimingsOut(**asdict(timings)) if timings is not None else TimingsOut(),
    )


class ErrorResponse(BaseModel):
    request_id: str
    error: str
    detail: list[dict[str, Any]] | str | None = None


# ---------------------------------------------------------------------------
# 호출 횟수 제한
# ---------------------------------------------------------------------------


class RateLimiter:
    """클라이언트 키별 슬라이딩 윈도 제한. 인스턴스 메모리 기반 1차 제한이다.

    서버리스 인스턴스 사이에 나누는 2차 제한은 api.ops.SharedRateLimiter(DB 고정 창)가 맡는다.

    창이 한 번 지날 때마다 기록이 빈 키를 지운다 → 키 수가 최근 창의 클라이언트 수로 묶인다.
    """

    def __init__(
        self,
        max_requests: int = 10,
        window_s: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_requests = max_requests
        self.window_s = window_s
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._last_sweep = clock()

    @property
    def tracked_keys(self) -> int:
        with self._lock:
            return len(self._hits)

    def _prune(self, hits: deque[float], now: float) -> None:
        while hits and now - hits[0] >= self.window_s:
            hits.popleft()

    def _sweep(self, now: float) -> None:
        """창이 지난 기록만 남은 키를 지운다. 창마다 한 번 → 호출당 분할 상환 O(1)."""
        if now - self._last_sweep < self.window_s:
            return
        self._last_sweep = now
        for key in list(self._hits):
            hits = self._hits[key]
            self._prune(hits, now)
            if not hits:
                del self._hits[key]

    def check(self, key: str) -> float | None:
        """허용이면 None, 거절이면 다시 시도할 때까지 남은 초를 돌려준다."""
        now = self._clock()
        with self._lock:
            self._sweep(now)
            hits = self._hits.setdefault(key, deque())
            self._prune(hits, now)
            if len(hits) >= self.max_requests:
                return max(0.0, self.window_s - (now - hits[0]))
            hits.append(now)
            return None


# ---------------------------------------------------------------------------
# 로그·오류
# ---------------------------------------------------------------------------

# 로그에 실어도 되는 필드만 화이트리스트로 둔다 (질문 원문·조건·비밀값 차단).
_LOG_FIELDS = frozenset(
    {
        "event",
        "request_id",
        "tool",
        "duration_ms",
        "ok",
        "error_type",
        "status",
        "cards",
        "path",
        # 답변·사용량 (코드·숫자만: 질문·답변 원문은 싣지 않는다)
        "stream",
        "answer_source",
        "answer_reason",
        "input_tokens",
        "cached_tokens",
        "output_tokens",
        "cost_usd",
        "first_card_ms",
        "first_token_ms",
        # 응답 뒤에 도착한 호출 사용량 (llm_usage_late)
        "provider",
        "model",
        "operation",
        "reasoning_tokens",
        "timed_out",
        # 운영 장치 (코드만)
        "llm_skipped",
        "scope",
        "rating",
        "reason",
    }
)


def log_event(event: str, **fields: Any) -> None:
    payload = {"event": event, **fields}
    safe = {k: v for k, v in payload.items() if k in _LOG_FIELDS}
    logger.info(json.dumps(safe, ensure_ascii=False, default=str))


def seal_usage(
    sink: list[UsageRecord] | None, rid: str, budget: DailyBudget | None = None
) -> list[UsageRecord]:
    """요청 사용량 목록을 닫고 지금까지의 기록을 돌려준다(응답 요약용).

    닫은 뒤에 도착한 기록(마감으로 기다리기를 그만둔 호출이 늦게 끝남)은 같은 request_id로
    llm_usage_late 이벤트를 남긴다: 그 요청의 사용량 = 응답 usage + llm_usage_late 로그.
    budget이 있으면 늦게 온 기록의 비용도 그 자리(호출이 끝난 스레드)에서 하루 합계에 더한다.
    """
    if sink is None:
        return []
    if not isinstance(sink, UsageSink):
        return list(sink)
    if sink.sealed:
        return list(sink)

    def on_late(rec: UsageRecord) -> None:
        log_event(
            "llm_usage_late",
            request_id=rid,
            provider=rec.provider,
            model=rec.model,
            operation=rec.operation,
            ok=rec.ok,
            error_type=rec.error_type,
            timed_out=rec.timed_out,
            input_tokens=rec.input_tokens,
            cached_tokens=rec.cached_tokens,
            output_tokens=rec.output_tokens,
            reasoning_tokens=rec.reasoning_tokens,
            cost_usd=rec.cost_usd,
            duration_ms=rec.latency_ms,
        )
        if budget is not None:
            budget.record_blocking([rec])

    return sink.seal(on_late)


class ApiError(Exception):
    def __init__(
        self, status_code: int, error: str, detail: str | None = None, headers: dict | None = None
    ) -> None:
        self.status_code = status_code
        self.error = error
        self.detail = detail
        self.headers = headers or {}


def resolve_request_id(header_value: str | None) -> str:
    if header_value and _REQUEST_ID_RE.match(header_value):
        return header_value
    return str(uuid.uuid4())


def _request_id(request: Request) -> str:
    return getattr(request.state, "request_id", None) or str(uuid.uuid4())


# ---------------------------------------------------------------------------
# OpenAPI 예시 (/docs에 정상·부분 실패 응답 표시)
# ---------------------------------------------------------------------------

REPRESENTATIVE_QUESTION = (
    "세종에서 신혼부부 특별공급을 알아보고 있어. 배우자가 육아휴직 중인데 무엇을 확인해야 해? "
    "세종의 경쟁률 자료가 적으면 비슷한 지역도 비교해줘. 직장은 정부세종청사 근처야."
)

_CHECKLIST_EXAMPLE = {
    "kind": "notice_checklist",
    "title": "신청 전 확인 항목",
    "status": "ok",
    "error_type": None,
    "message": None,
    "applied_versions": [{"notice_id": "2025000123", "notice_version": 2}],
    "evidence": [
        {
            "topic": "공고 근거",
            "notice_id": "2025000123",
            "document_id": "2025000123-correction-1",
            "notice_version": 2,
            "page": 7,
            "end_page": None,
            "page_label": "7쪽",
            "item_no": "Ⅲ-2",
            "quote": "신혼부부 특별공급 신청자격 ...",
            "valid_from_version": 2,
            "document_kind": "correction",
            "applied_version_label": "정정공고 v2 문구, 현재 게시 버전 v2 기준",
            "section": None,
            "section_label": None,
            "notice_name": None,
            "correction_change": None,
        }
    ],
    "income_proof_evidence": [
        {
            "topic": "소득·증빙",
            "notice_id": "2025000123",
            "document_id": "2025000123-original",
            "notice_version": 2,
            "page": 12,
            "end_page": 13,
            "page_label": "12~13쪽",
            "item_no": "Ⅳ-1",
            "quote": "휴직자는 휴직 전 소득 ... 증빙서류를 제출",
            "valid_from_version": 1,
            "document_kind": "original",
            "applied_version_label": "원공고 문구, 현재 게시 버전 v2 기준",
            "section": None,
            "section_label": None,
            "notice_name": None,
            "correction_change": None,
        }
    ],
    "to_confirm": [
        "배우자 육아휴직: 소득 산정 기간과 제출할 증빙 서류를 공고 원문의 소득·증빙 항목에서 "
        "확인하세요.",
        "정정공고가 반영된 공고입니다. 표시된 공고 버전의 문구인지 확인하세요.",
    ],
    "disclaimer": NoticeChecklistCard.model_fields["disclaimer"].default,
    # 정정공고 1쪽 정정 안내 박스 (정정일·사유·정정된 원공고 쪽). 모르는 값은 null
    "correction_history_title": "정정 이력",
    "correction_history": [
        {
            "notice_id": "2025000123",
            "document_id": "2025000123-correction-1",
            "correction_date": "2025-06-10",
            "reason": "최초 입주자모집공고 내용 중 신청자격이 오표기되어 2025.06.10. "
            "다음과 같이 정정합니다.",
            "original_pages": [7],
            "titles": ["신혼부부 특별공급 신청자격"],
            "label": "2025.06.10 정정: 원공고 7쪽 (신혼부부 특별공급 신청자격)",
        }
    ],
}

_COMPETITION_EXAMPLE = {
    "kind": "competition",
    "title": "경쟁률 비교",
    "status": "ok",
    "error_type": None,
    "message": None,
    # 최상위 수치는 대표 범위(groups[0]) 값. 일반공급과 특별공급은 한 분모로 합치지 않는다.
    "basis": "기준: 일반공급 1순위",
    "regions": ["세종", "대전"],
    "compare_regions": [],  # 지역끼리 나란히 비교한 질문('세종이랑 대전')만 채운다
    "expansion_reason": "세종 비교 가능 공고가 2건뿐이라 유사 지역 대전으로 넓힘",
    # 공고별: 200 ÷ 40 = 5.0, 180 ÷ 60 = 3.0 / 종합: (200 + 180) ÷ (40 + 60) = 3.8
    "compared_notices": [
        {"notice_id": "2025000123", "supply_count": 40, "applicant_count": 200, "ratio": 5.0},
        {"notice_id": "2024000456", "supply_count": 60, "applicant_count": 180, "ratio": 3.0},
    ],
    "total_supply": 100,
    "total_applicants": 380,
    "aggregate_ratio": 3.8,
    "sample_size": 2,
    "exclusions": [{"notice_id": "2023000789", "reason": "집계 단위가 달라 제외"}],
    "as_of": "2026-12-01",
    "notes": [
        "일반공급과 특별공급은 한 분모로 합치지 않고 계열마다 따로 계산했습니다. "
        "위 경쟁률은 '일반공급 1순위' 값입니다.",
        "일반공급 1순위 공급 세대수는 청약홈 집계 값이라 특별공급에서 남아 넘어온 잔여 세대"
        " 전환분이 포함될 수 있습니다(잔여 세대 전환분 포함). 그래서 공고문의 최초 일반공급"
        " 세대수보다 클 수 있고, 특별공급과 한 분모로 합치지 않습니다.",
    ],
    "groups": [
        {
            "label": "일반공급 1순위",
            "family": "일반공급",
            "family_total": False,
            "supply_types": ["일반공급 1순위"],
            "regions": ["세종", "대전"],
            "compare_region": None,
            "small_sample": False,
            "expansion_reason": "세종 비교 가능 공고가 2건뿐이라 유사 지역 대전으로 넓힘",
            "compared_notices": [
                {
                    "notice_id": "2025000123",
                    "supply_count": 40,
                    "applicant_count": 200,
                    "ratio": 5.0,
                },
                {
                    "notice_id": "2024000456",
                    "supply_count": 60,
                    "applicant_count": 180,
                    "ratio": 3.0,
                },
            ],
            "total_supply": 100,
            "total_applicants": 380,
            "aggregate_ratio": 3.8,
            "sample_size": 2,
            "exclusions": [{"notice_id": "2023000789", "reason": "집계 단위가 달라 제외"}],
            "notes": [],
            "period_start": "2024-05-20",
            "period_end": "2025-03-14",
            "period_label": "비교 기간: 2024.05 ~ 2025.03 (공고 2건)",
        },
        {
            "label": "신혼부부 특별공급",
            "family": "특별공급",
            "family_total": False,
            "supply_types": ["신혼부부 특별공급"],
            "regions": ["세종"],
            "compare_region": None,
            "small_sample": False,
            "expansion_reason": None,
            # 30 ÷ 10 = 3.0, 90 ÷ 20 = 4.5, 80 ÷ 10 = 8.0 / 종합: 200 ÷ 40 = 5.0
            "compared_notices": [
                {
                    "notice_id": "2025000123",
                    "supply_count": 10,
                    "applicant_count": 30,
                    "ratio": 3.0,
                },
                {
                    "notice_id": "2024000456",
                    "supply_count": 20,
                    "applicant_count": 90,
                    "ratio": 4.5,
                },
                {
                    "notice_id": "2024000999",
                    "supply_count": 10,
                    "applicant_count": 80,
                    "ratio": 8.0,
                },
            ],
            "total_supply": 40,
            "total_applicants": 200,
            "aggregate_ratio": 5.0,
            "sample_size": 3,
            "exclusions": [],
            "notes": [],
            "period_start": "2024-05-20",
            "period_end": "2025-03-14",
            "period_label": "비교 기간: 2024.05 ~ 2025.03 (공고 3건)",
        },
    ],
    # 대표 범위의 비교 기간과, 질문에 기간이 없어 쓴 기본 조회 기간(최근 3년)
    "period_start": "2024-05-20",
    "period_end": "2025-03-14",
    "period_label": "비교 기간: 2024.05 ~ 2025.03 (공고 2건)",
    "window_label": "조회 기간: 최근 3년(2023.12.01 이후 공고, 기본값). "
    "'최근 1년'·'2024년 이후'·'전체 기간'처럼 물으면 기간을 바꿀 수 있습니다.",
    "window_from": "2023-12-01",
    "window_to": None,
}

_COMMUTE_OK_EXAMPLE = {
    "kind": "commute",
    "title": "함께 볼 단지",
    "status": "ok",
    "error_type": None,
    "message": "정류소 순서 자료가 없는 후보는 직선거리 기준이며 직행 여부는 확인되지 않았습니다.",
    "destination": "정부세종청사",
    "candidates": [
        {
            "complex_id": "C-101",
            "complex_name": "예시마을 1단지",
            "distance_kind": "route",
            "distance_label": "노선 경로",
            "route_id": "B1",
            "direction": "상행",
            "board_stop_id": "S-12",
            "alight_stop_id": "S-20",
            "board_seq": 3,
            "alight_seq": 9,
            "distance_m": None,
            "route_no": "B1",
            "direction_label": "상행",
            "board_stop_name": "한솔동",
            "alight_stop_name": "정부세종청사남측",
            "stop_count": 6,
            "summary": "B1번(상행) 한솔동 승차 → 정부세종청사남측 하차, 6정류장",
        },
        {
            "complex_id": "C-205",
            "complex_name": None,
            "distance_kind": "straight_line",
            "distance_label": "직선거리",
            "route_id": None,
            "direction": None,
            "board_stop_id": None,
            "alight_stop_id": None,
            "board_seq": None,
            "alight_seq": None,
            "distance_m": 1850.0,
            "route_no": None,
            "direction_label": None,
            "board_stop_name": None,
            "alight_stop_name": None,
            "stop_count": None,
            "summary": "직선거리 1,850m (직행 여부 미확인)",
        },
    ],
    "dropped_invalid": 0,
    "childcare_facilities": None,
    "complexes_checked": None,
}

_COMMUTE_TIMEOUT_EXAMPLE = {
    "kind": "commute",
    "title": "함께 볼 단지",
    "status": "temporary_failure",
    "error_type": "timeout",
    "message": "통근 경로를 일시적으로 조회하지 못했습니다. 다른 카드는 정상입니다.",
    "destination": "정부세종청사",
    "candidates": [],
    "dropped_invalid": 0,
    "childcare_facilities": None,
    "complexes_checked": None,
}

_TOOLS_OK = [
    {"tool": "condition_extractor", "duration_ms": 2.1, "ok": True, "error_type": None},
    {"tool": "notice_evidence", "duration_ms": 180.4, "ok": True, "error_type": None},
    {"tool": "notice_evidence_income_proof", "duration_ms": 175.0, "ok": True, "error_type": None},
    {"tool": "competition", "duration_ms": 95.2, "ok": True, "error_type": None},
]
_TOOL_DATA_AS_OF = {"tool": "data_as_of", "duration_ms": 12.3, "ok": True, "error_type": None}
_TOOL_ANSWER = {"tool": "answer_composer", "duration_ms": 6120.4, "ok": True, "error_type": None}

_ANSWER_SENTENCES = [
    {
        "section": "요약",
        "text": "공고 2025000123의 신혼부부 특별공급 신청자격 항목을 정정공고 v2 문구 기준으로 "
        "확인하시면 됩니다.",
        "citations": ["notice|항목 Ⅲ-2"],
    },
    {
        "section": "확인 항목",
        "text": "7쪽 Ⅲ-2 항목에서 신혼부부 특별공급 신청자격 요건을 확인하세요.",
        "citations": ["notice|항목 Ⅲ-2"],
    },
    {
        "section": "소득·증빙",
        "text": "휴직자의 소득 산정과 증빙서류 제출은 원공고 문구 기준 12~13쪽 Ⅳ-1 항목에 "
        "있습니다.",
        "citations": ["notice|항목 Ⅳ-1"],
    },
    {
        "section": "정정",
        "text": "이 공고는 2025.06.10 정정으로 원공고 7쪽의 신혼부부 특별공급 신청자격이 "
        "바뀌었습니다.",
        "citations": ["correction|2025.06.10 정정"],
    },
    {
        "section": "경쟁률",
        "text": "세종·대전 비교 공고 2건(비교 기간 2024.05 ~ 2025.03) 기준 총공급 100세대, "
        "총접수 380건으로 종합 경쟁률은 3.80대 1입니다.",
        "citations": ["competition|총공급 100세대"],
    },
]
_COMMUTE_SENTENCE = {
    "section": "통근",
    "text": "예시마을 1단지는 B1번 버스를 한솔동에서 타서 정부세종청사남측에서 내리면 "
    "갈아타지 않고 갈 수 있는 후보입니다.",
    "citations": ["commute|예시마을 1단지"],
}


def _example_answer(
    cards: list[dict[str, Any]], sentences: list[dict[str, Any]], missing: list[str]
) -> dict[str, Any]:
    """예시 카드에서 근거 번호를 실제 규칙(build_answer_input)으로 만든 예시 답변 JSON.

    예시 문장의 citations는 "종류|근거 글에 든 문구"로 적고 여기서 번호로 바꾼다(카드 예시가
    바뀌어 번호가 밀려도 예시 답변이 맞는 근거를 가리키게).
    """
    from pydantic import TypeAdapter

    from housing_rag.agent.answer import AnswerSentence, build_answer_input, render_draft

    parsed = TypeAdapter(list[Card]).validate_python(cards)
    answer_input = build_answer_input(parsed, date(2026, 12, 1))

    def resolve(key: str) -> int:
        kind, needle = key.split("|", 1)
        return next(s.id for s in answer_input.sources if s.kind == kind and needle in s.text)

    resolved = [{**s, "citations": [resolve(k) for k in s["citations"]]} for s in sentences]
    answer = ComposedAnswer(
        source="llm",
        text=render_draft({"sentences": resolved, "missing_info": missing}),
        sentences=[AnswerSentence(**s) for s in resolved],
        missing_info=missing,
        citations=list(answer_input.sources),
        data_as_of=answer_input.data_as_of,
        model="gpt-6.2-sol",
    )
    return answer.model_dump(mode="json")


def _usage_example(tools: list[dict[str, Any]]) -> dict[str, Any]:
    """비용 = (4210 - 2304) × 2.00 + 2304 × 0.10 + 820 × 10.00 (USD / 100만 토큰, prices.toml)."""
    return {
        "llm_calls": [
            {
                "provider": "openai",
                "model": "gpt-6.2-sol",
                "operation": "answer",
                "ok": True,
                "error_type": None,
                "input_tokens": 4210,
                "cached_tokens": 2304,
                "cache_write_tokens": 0,
                "output_tokens": 820,
                "reasoning_tokens": 310,
                "latency_ms": 6120.4,
                "cost_usd": 0.012242,
                "timed_out": False,
            }
        ],
        "input_tokens": 4210,
        "cached_tokens": 2304,
        "output_tokens": 820,
        "reasoning_tokens": 310,
        "cost_usd": 0.012242,
        "cost_is_lower_bound": False,
        "steps": [
            {"step": t["tool"], "duration_ms": t["duration_ms"], "ok": t["ok"]} for t in tools
        ],
        "timings": {
            "first_card_ms": 190.2,
            "cards_ms": 260.8,
            "first_token_ms": 3410.5,
            "answer_ms": 6120.4,
            "total_ms": 6381.9,
        },
    }


_TOOLS_NORMAL = [
    *_TOOLS_OK,
    {"tool": "commute", "duration_ms": 240.7, "ok": True, "error_type": None},
    _TOOL_DATA_AS_OF,
    _TOOL_ANSWER,
]
_TOOLS_PARTIAL = [
    *_TOOLS_OK,
    {"tool": "commute", "duration_ms": 3001.2, "ok": False, "error_type": "timeout"},
    _TOOL_DATA_AS_OF,
    _TOOL_ANSWER,
]

RESPONSE_EXAMPLES = {
    "normal": {
        "summary": "정상: 세 카드 모두 결과 있음",
        "value": {
            "request_id": "3f1c2b9e-1d1a-4f7e-9a51-6f0e1c2d3b4a",
            "data_as_of": "2026-12-01",
            "status": "ok",
            "cards": [_CHECKLIST_EXAMPLE, _COMPETITION_EXAMPLE, _COMMUTE_OK_EXAMPLE],
            "tools_called": _TOOLS_NORMAL,
            "answer": _example_answer(
                [_CHECKLIST_EXAMPLE, _COMPETITION_EXAMPLE, _COMMUTE_OK_EXAMPLE],
                [*_ANSWER_SENTENCES, _COMMUTE_SENTENCE],
                ["배우자 육아휴직 중 소득 산정 기간과 증빙 서류는 공고 원문에서 확인하세요."],
            ),
            "usage": _usage_example(_TOOLS_NORMAL),
            "llm_skipped": None,
            "notice": None,
        },
    },
    "partial_failure": {
        "summary": "부분 실패: Neo4j 타임아웃으로 통근 카드만 실패",
        "value": {
            "request_id": "8a7b6c5d-4e3f-4a2b-9c1d-0e9f8a7b6c5d",
            "data_as_of": "2026-12-01",
            "status": "partial",
            "cards": [_CHECKLIST_EXAMPLE, _COMPETITION_EXAMPLE, _COMMUTE_TIMEOUT_EXAMPLE],
            "tools_called": _TOOLS_PARTIAL,
            "answer": _example_answer(
                [_CHECKLIST_EXAMPLE, _COMPETITION_EXAMPLE, _COMMUTE_TIMEOUT_EXAMPLE],
                _ANSWER_SENTENCES,
                [
                    "통근 경로는 일시적으로 조회하지 못했습니다. 잠시 후 다시 물어봐 주세요.",
                    "배우자 육아휴직 중 소득 산정 기간과 증빙 서류는 공고 원문에서 확인하세요.",
                ],
            ),
            "usage": _usage_example(_TOOLS_PARTIAL),
            "llm_skipped": None,
            "notice": None,
        },
    },
}

REQUEST_EXAMPLES = {
    "representative": {
        "summary": "대표 질문 (계획서 1장)",
        "value": {"question": REPRESENTATIVE_QUESTION},
    },
    "with_overrides": {
        "summary": "통근지를 화면에서 보정",
        "value": {
            "question": "세종 신혼부부 특별공급 확인 항목 알려줘. 통근도 봐줘.",
            "overrides": {"commute_destination": "정부세종청사"},
        },
    },
}


# ---------------------------------------------------------------------------
# 스트리밍 (Server-Sent Events)
# ---------------------------------------------------------------------------


class EventStreamResponse(StreamingResponse):
    """연결 끊김을 항상 감시하는 SSE 응답.

    Starlette StreamingResponse는 ASGI spec 2.4 이상 서버에서는 연결 끊김을 다음 send 실패로만
    안다. 이벤트 사이가 길면(LLM 추론 중) 그동안 작업이 계속 돈다. 그래서 서버 버전과 관계없이
    receive()의 http.disconnect를 기다리는 태스크를 함께 돌리고, 끊기면 본문 생성기를 취소한다
    → 생성기의 finally가 그래프·LLM 스트림 작업을 취소한다.

    두 가지를 더 지킨다 (끊김 감지에 기대지 않는 서버 쪽 안전장치):
    - 취소가 send() 대기 중에 걸리면 생성기는 yield에 멈춘 채 남아 finally가 돌지 않는다(답변
      생성이 끝까지 돌고 과금된다). 그래서 끝날 때 항상 생성기를 aclose()로 닫는다.
    - send()가 send_stall_s 넘게 끝나지 않으면(클라이언트가 읽지 않거나 끊김 통지가 오지 않는
      연결) 끊긴 것으로 보고 멈춘다.
    """

    media_type = "text/event-stream"
    send_stall_s: float = SEND_STALL_S

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        stall_s = self.send_stall_s

        async def guarded_send(message: Message) -> None:
            with anyio.fail_after(stall_s):
                await send(message)

        try:
            async with anyio.create_task_group() as tg:

                async def stream_then_stop() -> None:
                    with suppress(OSError):  # 보내는 중 끊김, 보내기 멈춤(TimeoutError)
                        await self.stream_response(guarded_send)
                    tg.cancel_scope.cancel()

                tg.start_soon(stream_then_stop)
                await self.listen_for_disconnect(receive)
                tg.cancel_scope.cancel()
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                with anyio.CancelScope(shield=True):
                    await aclose()
        if self.background is not None:
            await self.background()


def sse(event: str, data: Any) -> str:
    """SSE 프레임 하나. data는 JSON 한 줄(줄바꿈은 JSON 이스케이프로만 나온다)."""
    body = json.dumps(data, ensure_ascii=False, default=str, separators=(",", ":"))
    return f"event: {event}\ndata: {body}\n\n"


async def _events_of(
    runner: AskRunner, question: str, overrides: dict[str, Any] | None
) -> AsyncIterator[AskEvent]:
    stream = getattr(runner, "stream", None)
    if stream is not None:
        async for event in stream(question, overrides):
            yield event
        return
    # stream이 없는 실행기: 결과를 이벤트로 풀어 보낸다.
    result = await runner.run(question, overrides)
    yield ConditionsEvent(result.conditions)
    for card in result.cards:
        yield CardEvent(card)
    yield CardsDoneEvent(result.status, result.data_as_of, result.cards, result.tools_called)
    if result.answer is not None:
        yield AnswerFinalEvent(result.answer)
    yield DoneEvent(result)


def _conditions_payload(conditions: Any) -> dict[str, Any]:
    try:
        return json.loads(json.dumps(asdict(conditions), default=str))
    except TypeError:
        return {}


def log_completed(
    rid: str,
    result: AskResult,
    usage: UsageSummary,
    started: float,
    *,
    stream: bool,
    skipped: str | None = None,
) -> None:
    answer = result.answer
    log_event(
        "ask_completed",
        request_id=rid,
        stream=stream,
        llm_skipped=skipped,
        status=result.status,
        duration_ms=round((time.perf_counter() - started) * 1000, 1),
        cards={card.kind: card.status.value for card in result.cards},
        answer_source=answer.source if answer is not None else None,
        answer_reason=answer.reason if answer is not None else None,
        input_tokens=usage.input_tokens,
        cached_tokens=usage.cached_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=usage.cost_usd,
        first_card_ms=usage.timings.first_card_ms,
        first_token_ms=usage.timings.first_token_ms,
    )


async def _charge(budget: DailyBudget | None, records: Sequence[UsageRecord]) -> None:
    """요청 하나의 사용량을 하루 합계에 더한다. 클라이언트가 끊어 취소되는 중에도 끝까지 쓴다."""
    if budget is not None:
        await asyncio.shield(budget.record(list(records)))


async def _event_stream(
    runner: AskRunner,
    question: str,
    overrides: dict[str, Any] | None,
    rid: str,
    budget: DailyBudget | None = None,
) -> AsyncIterator[str]:
    """실행기 이벤트 → SSE 프레임.

    실행은 별도 태스크(pump)가 하고 여기서는 큐를 기다린다: 기다리다 HEARTBEAT_S가 지나면
    keep-alive 주석을 보내고, 이 생성기가 취소·종료되면(연결 끊김) pump를 취소한다.
    요청별 로그 콜백·사용량 집계 컨텍스트는 pump 안에서만 켠다(생성기가 yield를 건너
    ContextVar를 들고 있지 않게).
    """
    started = time.perf_counter()
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    logged: set[int] = set()

    def log_tool_call(call: ToolCallRecord) -> None:
        logged.add(id(call))
        log_event(
            "tool_call",
            request_id=rid,
            tool=call.tool,
            duration_ms=call.duration_ms,
            ok=call.ok,
            error_type=call.error_type,
        )

    gate: dict[str, str | None] = {"skip": None}

    async def pump() -> None:
        records: UsageSink | None = None
        try:
            # LLM을 부르기 전에 하루 비용 상한을 본다 (넘었거나 확인 실패면 카드만).
            skip = await budget.check() if budget is not None else None
            gate["skip"] = skip
            if skip is not None:
                queue.put_nowait(("notice", skip))
            with tool_call_listener(log_tool_call), collect_usage() as records, llm_skipped(skip):
                async for event in _events_of(runner, question, overrides):
                    if isinstance(event, DoneEvent):
                        queue.put_nowait(("done", (event.result, seal_usage(records, rid, budget))))
                    else:
                        queue.put_nowait(("event", event))
        except RequestBudgetExceeded:
            queue.put_nowait(("error", ("request_timeout", 504, "요청 처리 한도를 넘었습니다.")))
        except Exception as exc:  # 유형만 남긴다 (메시지에 질문 조건이 섞일 수 있음)
            queue.put_nowait(("error", (type(exc).__name__, 500, "일시적인 오류입니다.")))
        finally:
            try:
                # 실패·취소여도 늦게 온 사용량은 로그로 남기고, 쓴 비용은 하루 합계에 더한다.
                await _charge(budget, seal_usage(records, rid, budget))
            finally:
                queue.put_nowait(("end", None))

    task = asyncio.create_task(pump())
    finished = False
    try:
        while True:
            try:
                kind, value = await asyncio.wait_for(queue.get(), HEARTBEAT_S)
            except TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if kind == "end":
                finished = True
                break
            if kind == "notice":
                yield sse("notice", {"code": value, "message": LLM_SKIP_MESSAGES[value]})
                continue
            if kind == "error":
                error_type, status, detail = value
                error = "request_timeout" if status == 504 else "internal_error"
                log_event(
                    "ask_failed", request_id=rid, stream=True, status=status, error_type=error_type
                )
                yield sse("error", {"request_id": rid, "error": error, "detail": detail})
                continue
            if kind == "done":
                result, records = value
                for call in result.tools_called:
                    if id(call) not in logged:
                        log_tool_call(call)
                usage = build_usage_summary(records, result.tools_called, result.timings)
                log_completed(rid, result, usage, started, stream=True, skipped=gate["skip"])
                yield sse("usage", usage.model_dump(mode="json"))
                yield sse(
                    "done",
                    {
                        "request_id": rid,
                        "status": result.status,
                        "data_as_of": result.data_as_of,
                        "tools_called": [asdict(c) for c in result.tools_called],
                        "llm_skipped": gate["skip"],
                    },
                )
                continue
            event: AskEvent = value
            if isinstance(event, ConditionsEvent):
                yield sse("conditions", _conditions_payload(event.conditions))
            elif isinstance(event, CardEvent):
                yield sse("card", event.card.model_dump(mode="json"))
            elif isinstance(event, CardsDoneEvent):
                yield sse("cards_done", {"status": event.status, "data_as_of": event.data_as_of})
            elif isinstance(event, AnswerDeltaEvent):
                yield sse("answer_delta", {"text": event.text})
            elif isinstance(event, AnswerFinalEvent):
                yield sse("answer_final", event.answer.model_dump(mode="json"))
    finally:
        if not task.done():
            # 클라이언트가 끊었다(또는 서버가 응답을 멈췄다) → 그래프·답변 생성을 취소한다.
            task.cancel()
            log_event("ask_cancelled", request_id=rid, stream=True, error_type="client_disconnect")
            with suppress(BaseException):
                await task
        elif not finished:
            with suppress(BaseException):
                await task


# ---------------------------------------------------------------------------
# 정적 화면 (빌드 단계 없음)
# ---------------------------------------------------------------------------

_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
}
_STATIC_NAME = re.compile(r"^[a-z0-9_-]+\.(?:html|js|css)$")
# 외부 CDN 없음: 같은 출처의 스크립트·스타일과 API만 쓴다.
_PAGE_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


def _static_response(name: str) -> Response:
    if not _STATIC_NAME.match(name):
        raise ApiError(404, "not_found", "없는 파일입니다.")
    try:
        body = resources.files("housing_rag.api").joinpath("static", name).read_bytes()
    except OSError:
        raise ApiError(404, "not_found", "없는 파일입니다.") from None
    suffix = name[name.rfind(".") :]
    headers = {"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"}
    if suffix == ".html":
        headers["Content-Security-Policy"] = _PAGE_CSP
        headers["Referrer-Policy"] = "no-referrer"
    return Response(body, media_type=_STATIC_TYPES[suffix], headers=headers)


# ---------------------------------------------------------------------------
# 앱
# ---------------------------------------------------------------------------


def create_app(
    graph_factory: GraphFactory,
    *,
    rate_limiter: RateLimiter | None = None,
    trust_forwarded_for: bool = False,
    ops: OpsServices | None = None,
) -> FastAPI:
    """앱을 만든다. 실행기는 첫 요청 때 한 번 만든다(콜드 스타트 시 DB 연결 지연 방지).

    trust_forwarded_for: Vercel 안에서만 켠다. 그때만 Vercel이 넣는 클라이언트 IP 헤더
        (x-vercel-forwarded-for → x-real-ip → x-forwarded-for)를 믿는다 (api.ops.client_ip).
    ops: 하루 비용 상한·DB 공유 호출 제한·의견 저장소·데이터 범위 (api.ops.OpsServices).
        주지 않으면 상한·DB 제한 없이, 의견은 이 프로세스 메모리에 둔다.
    """
    app = FastAPI(
        title="청약 공고 RAG 에이전트 API",
        version="0.1.0",
        description="정정공고 버전 단위로 인용하는 청약 공고 질의 API. 자격 판정은 하지 않습니다.",
    )
    limiter = rate_limiter or RateLimiter()
    ops = ops or OpsServices()
    feedback_store = ops.store if ops.store is not None else MemoryOpsStore()
    memory_limiters = {
        "ask": limiter,
        "feedback": RateLimiter(max_requests=ops.feedback_per_minute, window_s=60.0),
    }
    runner_lock = threading.Lock()
    runner_holder: list[AskRunner] = []

    def get_runner() -> AskRunner:
        with runner_lock:
            if not runner_holder:
                runner_holder.append(graph_factory())
            return runner_holder[0]

    def client_key(request: Request) -> str:
        return client_ip(
            request.headers,
            request.client.host if request.client else None,
            trust_proxy_headers=trust_forwarded_for,
        )

    async def rate_limited(scope: str, request: Request) -> float | None:
        """1차 인스턴스 메모리, 2차 DB 고정 창(있으면). 거절이면 남은 초."""
        key = client_key(request)
        retry_after = memory_limiters[scope].check(key)
        if retry_after is None and ops.shared_limiter is not None:
            retry_after = await ops.shared_limiter.check(scope, key)
        return retry_after

    @app.middleware("http")
    async def request_id_and_rate_limit(request: Request, call_next):
        rid = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
        request.state.request_id = rid
        # 본문 검증보다 먼저 제한한다 → 잘못된 요청을 반복해 보내는 것도 횟수에 포함.
        scope = RATE_LIMIT_SCOPES.get(request.url.path)
        if request.method == "POST" and scope is not None:
            retry_after = await rate_limited(scope, request)
            if retry_after is not None:
                event = f"{scope}_rejected"
                log_event(event, request_id=rid, status=429, error_type="rate_limited")
                body = ErrorResponse(
                    request_id=rid,
                    error="rate_limited",
                    detail="요청이 너무 많습니다. 잠시 후 다시 시도하세요.",
                )
                headers = {
                    REQUEST_ID_HEADER: rid,
                    "Retry-After": str(max(1, math.ceil(retry_after))),
                }
                return JSONResponse(body.model_dump(), status_code=429, headers=headers)
        response = await call_next(request)
        response.headers[REQUEST_ID_HEADER] = rid
        return response

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        rid = _request_id(request)
        body = ErrorResponse(request_id=rid, error=exc.error, detail=exc.detail)
        headers = {**exc.headers, REQUEST_ID_HEADER: rid}
        return JSONResponse(body.model_dump(), status_code=exc.status_code, headers=headers)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        # 기본 422 본문은 입력값(질문 원문)을 되돌려 주므로 위치·유형만 남긴다.
        rid = _request_id(request)
        detail = [
            {"loc": list(e.get("loc", ())), "type": e.get("type"), "msg": e.get("msg")}
            for e in exc.errors()
        ]
        # 레이트 리밋 거절(429)과 같은 이벤트 이름: /api/feedback → feedback_rejected.
        # 범위 밖 경로는 예전처럼 ask_rejected로 남긴다.
        event = f"{RATE_LIMIT_SCOPES.get(request.url.path, 'ask')}_rejected"
        log_event(event, request_id=rid, status=422, error_type="validation_error")
        body = ErrorResponse(request_id=rid, error="validation_error", detail=detail)
        return JSONResponse(body.model_dump(), status_code=422, headers={REQUEST_ID_HEADER: rid})

    @app.post(
        ASK_PATH,
        response_model=AskResponse,
        summary="복합 질문을 카드별 결과로 답한다",
        responses={
            200: {
                "description": "카드별 상태(ok/empty/needs_info/temporary_failure)를 담은 응답",
                "content": {"application/json": {"examples": RESPONSE_EXAMPLES}},
            },
            422: {"model": ErrorResponse, "description": "입력 검증 실패"},
            429: {"model": ErrorResponse, "description": "호출 횟수 제한 초과"},
            504: {"model": ErrorResponse, "description": "전체 요청 한도 초과"},
        },
    )
    async def ask(
        payload: Annotated[AskRequest, Body(openapi_examples=REQUEST_EXAMPLES)],
        request: Request,
    ) -> AskResponse:
        rid = _request_id(request)
        overrides = payload.overrides.model_dump(exclude_none=True) if payload.overrides else None
        started = time.perf_counter()
        logged: set[int] = set()

        def log_tool_call(call: ToolCallRecord) -> None:
            logged.add(id(call))
            log_event(
                "tool_call",
                request_id=rid,
                tool=call.tool,
                duration_ms=call.duration_ms,
                ok=call.ok,
                error_type=call.error_type,
            )

        sink: UsageSink | None = None
        # LLM을 부르기 전에 하루 비용 상한을 본다 (넘었거나 확인 실패면 카드만).
        skip = await ops.budget.check() if ops.budget is not None else None
        try:
            # 도구 호출이 끝날 때마다 바로 로그를 남긴다 (504·500이어도 남는다).
            with tool_call_listener(log_tool_call), collect_usage() as sink, llm_skipped(skip):
                result = await get_runner().run(payload.question, overrides)
        except RequestBudgetExceeded:
            await _charge(ops.budget, seal_usage(sink, rid, ops.budget))
            log_event("ask_failed", request_id=rid, status=504, error_type="request_timeout")
            raise ApiError(504, "request_timeout", "요청 처리 한도를 넘었습니다.") from None
        except Exception as exc:
            await _charge(ops.budget, seal_usage(sink, rid, ops.budget))
            # 예외 메시지에는 질문 조건이 섞일 수 있어 유형만 남긴다.
            log_event("ask_failed", request_id=rid, status=500, error_type=type(exc).__name__)
            raise ApiError(500, "internal_error", "일시적인 오류입니다.") from None
        records = seal_usage(sink, rid, ops.budget)
        await _charge(ops.budget, records)

        # call_tool을 거치지 않은 실행기(가짜 등)의 기록도 빠짐없이 남긴다.
        for call in result.tools_called:
            if id(call) not in logged:
                log_tool_call(call)
        usage = build_usage_summary(records, result.tools_called, result.timings)
        log_completed(rid, result, usage, started, stream=False, skipped=skip)
        return AskResponse(
            request_id=rid,
            data_as_of=result.data_as_of,
            status=result.status,
            cards=result.cards,
            tools_called=[
                ToolCallOut(
                    tool=c.tool, duration_ms=c.duration_ms, ok=c.ok, error_type=c.error_type
                )
                for c in result.tools_called
            ],
            answer=result.answer,
            usage=usage,
            llm_skipped=skip,
            notice=LLM_SKIP_MESSAGES.get(skip) if skip else None,
        )

    @app.post(
        ASK_STREAM_PATH,
        summary="복합 질문을 Server-Sent Events로 답한다 (카드는 준비되는 즉시, 답변은 토막으로)",
        response_class=EventStreamResponse,
        responses={
            200: {
                "description": (
                    "text/event-stream. 이벤트: notice(하루 비용 상한 등으로 LLM 생략 시 맨 앞), "
                    "conditions, card, cards_done, answer_delta, answer_final, usage, done, error"
                ),
                "content": {"text/event-stream": {}},
            },
            422: {"model": ErrorResponse, "description": "입력 검증 실패"},
            429: {"model": ErrorResponse, "description": "호출 횟수 제한 초과"},
        },
    )
    async def ask_stream(
        payload: Annotated[AskRequest, Body(openapi_examples=REQUEST_EXAMPLES)],
        request: Request,
    ) -> EventStreamResponse:
        rid = _request_id(request)
        overrides = payload.overrides.model_dump(exclude_none=True) if payload.overrides else None
        question = payload.question
        try:
            runner = get_runner()
        except Exception as exc:
            log_event("ask_failed", request_id=rid, status=500, error_type=type(exc).__name__)
            raise ApiError(500, "internal_error", "일시적인 오류입니다.") from None
        return EventStreamResponse(
            _event_stream(runner, question, overrides, rid, ops.budget),
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    @app.post(
        FEEDBACK_PATH,
        response_model=FeedbackResponse,
        summary="답변 하나에 대한 의견(👍/👎, 정해진 사유 코드)을 남긴다",
        responses={
            422: {"model": ErrorResponse, "description": "입력 검증 실패 (자유 입력 칸 없음)"},
            429: {"model": ErrorResponse, "description": "호출 횟수 제한 초과"},
            503: {"model": ErrorResponse, "description": "의견 저장소에 쓸 수 없음"},
        },
    )
    async def feedback(payload: FeedbackRequest, request: Request) -> FeedbackResponse:
        rid = _request_id(request)
        record = FeedbackRecord(
            request_id=payload.request_id,
            rating=payload.rating,
            reason=payload.reason,
            cards=dict(payload.cards),
            answer_source=payload.answer_source,
            models=tuple(dict.fromkeys(payload.models)),
            latency_bucket=latency_bucket(payload.latency_ms),
        )
        try:
            await asyncio.wait_for(
                asyncio.to_thread(feedback_store.save_feedback, record), ops.timeout_s
            )
        except Exception as exc:
            log_event("feedback_failed", request_id=rid, error_type=type(exc).__name__)
            detail = "지금은 의견을 저장할 수 없습니다."
            raise ApiError(503, "feedback_unavailable", detail) from None
        log_event("feedback_saved", request_id=rid, rating=record.rating, reason=record.reason)
        return FeedbackResponse(request_id=rid, stored=True)

    @app.get(COVERAGE_PATH, response_model=CoverageResponse, summary="데이터 범위 (화면 안내)")
    async def coverage() -> CoverageResponse:
        # 페이지를 연 사람이 있을 때만 부른다. 결과는 인스턴스마다 캐시한다(api.ops.CoverageCache).
        value = await ops.coverage.get() if ops.coverage is not None else None
        return CoverageResponse(**(value or {}))

    @app.get("/", include_in_schema=False)
    async def index() -> Response:
        return _static_response("index.html")

    @app.get("/static/{name}", include_in_schema=False)
    async def static_file(name: str) -> Response:
        return _static_response(name)

    return app
