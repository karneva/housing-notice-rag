"""FastAPI 앱 (계획서 9장).

- `POST /api/ask`: 입력 검증 → (그래프 팩토리가 만든) 실행기 호출 → 카드별 상태를 공통 응답으로 반환
- 요청 ID: `X-Request-ID` 헤더 값(형식 검사 통과 시) 또는 uuid4. 응답 본문과 헤더에 모두 싣는다.
- 공개 API 보호: 질문 길이 1~1000자, 클라이언트별 메모리 기반 호출 횟수 제한(429)
- 구조화 로그: request_id, tool, duration_ms, ok, error_type만 남긴다.
  도구 호출은 끝나는 즉시 기록한다 → 요청 전체가 504로 끝나도 도구별 소요 시간이 남는다.
  가구 조건이 든 질문 원문과 비밀값은 남기지 않는다.

LangGraph 실행은 `graph_factory` 뒤에 둔다.
테스트는 가짜 도구를 넣은 그래프나 가짜 실행기를 주입한다.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from datetime import date
from typing import Annotated, Any, Literal, Protocol

from fastapi import Body, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from housing_rag.agent.cards import Card, NoticeChecklistCard
from housing_rag.agent.graph import (
    AskResult,
    RequestBudgetExceeded,
    ToolCallRecord,
    tool_call_listener,
)

logger = logging.getLogger("housing_rag.api")

REQUEST_ID_HEADER = "X-Request-ID"
ASK_PATH = "/api/ask"
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


# ---------------------------------------------------------------------------
# 실행기 계약
# ---------------------------------------------------------------------------


class AskRunner(Protocol):
    """그래프 실행기. housing_rag.agent.graph.AskGraph가 이 형태를 따른다."""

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


class AskResponse(BaseModel):
    request_id: str
    # 마지막으로 게시된 데이터 배치의 기준일 (DataVersionTool). 조회 실패·게시본 없음이면 null
    data_as_of: date | None
    status: Literal["ok", "partial", "failed"]
    cards: list[Card]
    tools_called: list[ToolCallOut]


class ErrorResponse(BaseModel):
    request_id: str
    error: str
    detail: list[dict[str, Any]] | str | None = None


# ---------------------------------------------------------------------------
# 호출 횟수 제한
# ---------------------------------------------------------------------------


class RateLimiter:
    """클라이언트 키별 슬라이딩 윈도 제한. 단일 인스턴스 메모리 기반(데모용).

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
    {"event", "request_id", "tool", "duration_ms", "ok", "error_type", "status", "cards", "path"}
)


def log_event(event: str, **fields: Any) -> None:
    payload = {"event": event, **fields}
    safe = {k: v for k, v in payload.items() if k in _LOG_FIELDS}
    logger.info(json.dumps(safe, ensure_ascii=False, default=str))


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
        }
    ],
    "to_confirm": [
        "배우자 육아휴직: 소득 산정 기간과 제출할 증빙 서류를 공고 원문의 소득·증빙 항목에서 "
        "확인하세요.",
        "정정공고가 반영된 공고입니다. 표시된 공고 버전의 문구인지 확인하세요.",
    ],
    "disclaimer": NoticeChecklistCard.model_fields["disclaimer"].default,
}

_COMPETITION_EXAMPLE = {
    "kind": "competition",
    "title": "경쟁률 비교",
    "status": "ok",
    "error_type": None,
    "message": None,
    "regions": ["세종", "대전"],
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
    "notes": [],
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
            "distance_kind": "route",
            "distance_label": "노선 경로",
            "route_id": "B1",
            "direction": "상행",
            "board_stop_id": "S-12",
            "alight_stop_id": "S-20",
            "board_seq": 3,
            "alight_seq": 9,
            "distance_m": None,
        },
        {
            "complex_id": "C-205",
            "distance_kind": "straight_line",
            "distance_label": "직선거리",
            "route_id": None,
            "direction": None,
            "board_stop_id": None,
            "alight_stop_id": None,
            "board_seq": None,
            "alight_seq": None,
            "distance_m": 1850.0,
        },
    ],
    "dropped_invalid": 0,
    "childcare_facilities": None,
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
}

_TOOLS_OK = [
    {"tool": "condition_extractor", "duration_ms": 2.1, "ok": True, "error_type": None},
    {"tool": "notice_evidence", "duration_ms": 180.4, "ok": True, "error_type": None},
    {"tool": "notice_evidence_income_proof", "duration_ms": 175.0, "ok": True, "error_type": None},
    {"tool": "competition", "duration_ms": 95.2, "ok": True, "error_type": None},
]
_TOOL_DATA_AS_OF = {"tool": "data_as_of", "duration_ms": 12.3, "ok": True, "error_type": None}

RESPONSE_EXAMPLES = {
    "normal": {
        "summary": "정상: 세 카드 모두 결과 있음",
        "value": {
            "request_id": "3f1c2b9e-1d1a-4f7e-9a51-6f0e1c2d3b4a",
            "data_as_of": "2026-12-01",
            "status": "ok",
            "cards": [_CHECKLIST_EXAMPLE, _COMPETITION_EXAMPLE, _COMMUTE_OK_EXAMPLE],
            "tools_called": [
                *_TOOLS_OK,
                {"tool": "commute", "duration_ms": 240.7, "ok": True, "error_type": None},
                _TOOL_DATA_AS_OF,
            ],
        },
    },
    "partial_failure": {
        "summary": "부분 실패: Neo4j 타임아웃으로 통근 카드만 실패",
        "value": {
            "request_id": "8a7b6c5d-4e3f-4a2b-9c1d-0e9f8a7b6c5d",
            "data_as_of": "2026-12-01",
            "status": "partial",
            "cards": [_CHECKLIST_EXAMPLE, _COMPETITION_EXAMPLE, _COMMUTE_TIMEOUT_EXAMPLE],
            "tools_called": [
                *_TOOLS_OK,
                {"tool": "commute", "duration_ms": 3001.2, "ok": False, "error_type": "timeout"},
                _TOOL_DATA_AS_OF,
            ],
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
# 앱
# ---------------------------------------------------------------------------


def create_app(
    graph_factory: GraphFactory,
    *,
    rate_limiter: RateLimiter | None = None,
    trust_forwarded_for: bool = False,
) -> FastAPI:
    """앱을 만든다. 실행기는 첫 요청 때 한 번 만든다(콜드 스타트 시 DB 연결 지연 방지).

    trust_forwarded_for: 플랫폼 프록시(Vercel 등)가 X-Forwarded-For를 덮어쓰는 환경에서만 켠다.
    """
    app = FastAPI(
        title="청약 공고 RAG 에이전트 API",
        version="0.1.0",
        description="정정공고 버전 단위로 인용하는 청약 공고 질의 API. 자격 판정은 하지 않습니다.",
    )
    limiter = rate_limiter or RateLimiter()
    runner_lock = threading.Lock()
    runner_holder: list[AskRunner] = []

    def get_runner() -> AskRunner:
        with runner_lock:
            if not runner_holder:
                runner_holder.append(graph_factory())
            return runner_holder[0]

    def client_key(request: Request) -> str:
        if trust_forwarded_for:
            forwarded = request.headers.get("x-forwarded-for")
            if forwarded:
                return forwarded.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    @app.middleware("http")
    async def request_id_and_rate_limit(request: Request, call_next):  # noqa: ANN001, ANN202
        rid = resolve_request_id(request.headers.get(REQUEST_ID_HEADER))
        request.state.request_id = rid
        # 본문 검증보다 먼저 제한한다 → 잘못된 요청을 반복해 보내는 것도 횟수에 포함.
        if request.method == "POST" and request.url.path == ASK_PATH:
            retry_after = limiter.check(client_key(request))
            if retry_after is not None:
                log_event("ask_rejected", request_id=rid, status=429, error_type="rate_limited")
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
        log_event("ask_rejected", request_id=rid, status=422, error_type="validation_error")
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

        try:
            # 도구 호출이 끝날 때마다 바로 로그를 남긴다 (504·500이어도 남는다).
            with tool_call_listener(log_tool_call):
                result = await get_runner().run(payload.question, overrides)
        except RequestBudgetExceeded:
            log_event("ask_failed", request_id=rid, status=504, error_type="request_timeout")
            raise ApiError(504, "request_timeout", "요청 처리 한도를 넘었습니다.") from None
        except Exception as exc:
            # 예외 메시지에는 질문 조건이 섞일 수 있어 유형만 남긴다.
            log_event("ask_failed", request_id=rid, status=500, error_type=type(exc).__name__)
            raise ApiError(500, "internal_error", "일시적인 오류입니다.") from None

        # call_tool을 거치지 않은 실행기(가짜 등)의 기록도 빠짐없이 남긴다.
        for call in result.tools_called:
            if id(call) not in logged:
                log_tool_call(call)
        log_event(
            "ask_completed",
            request_id=rid,
            status=result.status,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
            cards={card.kind: card.status.value for card in result.cards},
        )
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
        )

    return app
