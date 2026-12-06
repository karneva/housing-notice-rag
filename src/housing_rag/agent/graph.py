"""LangGraph 실행 흐름과 부분 실패 처리 (계획서 5장).

    START → extract_conditions ─┬─ evidence ────┐
                                ├─ competition ─┼─→ validate → compose → END
                                └─ commute ─────┘
                                (필요한 분기만 같은 superstep에서 병렬 실행)
    → (선택) 답변 생성 answer.compose_answer: 카드만 입력, 자기 격벽·타임아웃, 실패해도 카드 유지

스트리밍(AskGraph.stream): 조건 → 카드(분기가 끝나는 즉시, 검증까지 마친 것) → 카드 완료 →
답변 토막 → 최종 답변(검증 통과본 또는 카드만으로 만든 대체 답변) → 완료. run()은 같은 흐름을
끝까지 소비한 결과다.

핵심 규칙
- 공고 근거 분기는 항상 실행한다. 경쟁률·통근 분기는 조건이 요청한 경우에만 실행한다.
- 가구 상황(육아휴직 등)이 있으면 소득·증빙 근거 검색을 한 번 더 한다.
- 통근을 요청했는데 통근지가 없으면 통근 카드만 NEEDS_INFO로 두고 나머지는 답한다.
- 도구마다 전체 요청 한도보다 짧은 타임아웃을 둔다. 타임아웃·예외는 그 카드만
  TEMPORARY_FAILURE가 되고, 실패 상태도 검증 단계로 그대로 넘어간다.
- 공고 근거 도구가 차가우면(선택 속성 cold) 그 분기만 남은 요청 예산 안에서 제한 시간을 늘리고
  (AgentSettings.evidence_cold_timeout_s), 요청 시작 때 도구의 선택 메서드 prewarm()을 불러
  조건 추출과 겹쳐 데운다(composition.LazyEvidenceTool).
- 도구마다 전용 스레드 풀(격벽, Bulkhead)을 둔다. 멈춘 Neo4j 호출이 스레드를 붙잡아도
  공고 근거·경쟁률 도구의 스레드는 줄지 않는다.
- 검증은 코드로 한다: 인용 버전·페이지, 경쟁률 분자·분모 일관성, 경로 방향(승차 < 하차).
- 응답의 데이터 기준일은 DataVersionTool에서 그래프와 동시에 읽는다(자기 격벽·타임아웃).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import math
import operator
import re
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import aclosing, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Annotated, Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from housing_rag.agent.answer import (
    DEFAULT_COMPETITION_NOTICE_LIMIT,
    ELIGIBILITY_FORM,
    INCOME_TABLE_NEXT_STEP,
    INCOME_TABLE_TOPIC,
    NOTICE_NOT_INDEXED,
    REGION_HINT,
    SCHEDULE_TOPIC,
    SUPPLY_TYPE_HINT,
    AnswerBulkhead,
    AnswerComposer,
    AnswerFocus,
    ComposedAnswer,
    build_answer_input,
    compose_answer,
    fallback_answer,
    notice_list_summary,
    trim_prompt_sources,
    with_asked,
)
from housing_rag.agent.answer import (
    not_indexed_message as answer_not_indexed_message,
)
from housing_rag.agent.cards import (
    AppliedNoticeVersion,
    Card,
    CommuteCandidate,
    CommuteCard,
    ComparedNotice,
    CompetitionCard,
    CompetitionGroupItem,
    CorrectionHistoryItem,
    EvidenceItem,
    ExcludedNotice,
    ListedNotice,
    NoticeChecklistCard,
    competition_basis,
    competition_period_fields,
    competition_window_label,
    direction_label,
    group_only_extras,
    route_summary,
    straight_line_summary,
    without_group_lines,
)
from housing_rag.agent.conditions import (
    OUT_OF_SCOPE_TOPICS,
    ConditionExtractor,
    RuleBasedExtractor,
    apply_overrides,
    asked_form,
    asked_gap_topics,
    asked_housing_types,
    asked_query_period,
    asked_term_search_terms,
    asked_terms,
    asked_topics,
    asks_eligibility,
    asks_for_notices,
    asks_notice_details,
    asks_notice_list,
    asks_self_application,
    asks_unlisted_filter,
    find_period,
    in_scope_topics,
    is_income_situation,
    mentioned_provinces,
    mentions_commute,
    qualification_query_terms,
    reporting_extract,
    situation_label,
    situation_labels,
    situation_topic,
    topic_search_terms,
    wants_correction_text,
)
from housing_rag.agent.guard import GUARD_TOOL, GuardReport, JudgmentGuard
from housing_rag.domain import (
    MATCHED_BY_BLOCK,
    CardStatus,
    Citation,
    CommuteOption,
    CommuteResult,
    CommuteTool,
    CompetitionResult,
    CompetitionTool,
    DataVersionTool,
    DocumentKind,
    EvidenceQuery,
    NoticeCandidate,
    NoticeCounts,
    NoticeEvidenceTool,
    NoticeReference,
    NoticeReferenceStatus,
    NoticeResolver,
    QueryConditions,
    ToolNeedsInfo,
    search_evidence_batch,
)
from housing_rag.ingest.correction_notice import (
    SECTION_AFTER,
    SECTION_BEFORE,
    SECTION_LABELS,
    SECTION_MIXED,
    CorrectionAwareCitation,
    CorrectionEntry,
    CorrectionNote,
    DocumentCorrectionNote,
    correction_date_label,
    is_citable_section,
)
from housing_rag.notice_names import MAX_LIST, candidate_label
from housing_rag.regions import PROVINCE_KEYS, competition_region, is_city
from housing_rag.supply_types import SupplyTypeMapper

EVIDENCE = "evidence"
COMPETITION = "competition"
COMMUTE = "commute"

# tools_called에 남는 도구 이름
TOOL_EXTRACTOR = "condition_extractor"
TOOL_RESOLVER = "notice_resolver"  # 질문의 단지·공고 이름 → 공고 ID (domain.NoticeResolver)
TOOL_EVIDENCE = "notice_evidence"
# 지역 공고 목록 조회 (이름 해석기의 선택 메서드 list_published). 실패·시간 초과·형식이 틀린
# 값만 기록한다(로그 tool_call, 질문 원문·예외 메시지 없음)
TOOL_NOTICE_LIST = "notice_list"
INVALID_LIST_RESULT = "invalid_result"
TOOL_EVIDENCE_INCOME = "notice_evidence_income_proof"
TOOL_COMPETITION = "competition"
TOOL_COMMUTE = "commute"
TOOL_DATA_AS_OF = "data_as_of"
TOOL_ANSWER = "answer_composer"
TOOL_GUARD = GUARD_TOOL  # 답변 초안의 LLM 판정 검사 (agent.guard)

# 격벽이 가득 차서(이전 호출이 아직 스레드에서 도는 중) 즉시 거절한 호출의 error_type
OVERLOADED = "overloaded"
# 도구가 ToolNeedsInfo로 되물은 호출의 error_type (카드는 NEEDS_INFO)
NEEDS_INFO_ERROR = "needs_info"
ROUTE = "route"
STRAIGHT_LINE = "straight_line"
DISTANCE_LABELS = {ROUTE: "노선 경로", STRAIGHT_LINE: "직선거리"}

INCOME_PROOF_TOPIC = "소득·증빙"
GENERAL_TOPIC = "공고 근거"
# 자격·당첨 여부를 물은 질문(conditions.asks_eligibility)에서 그 공급 유형의 신청 자격 조항을
# 따로 찾은 근거. 답변은 판정 대신 이 근거의 확인 항목으로 시작한다.
QUALIFICATION_TOPIC = "신청 자격"
# 정정 내용 자체를 물은 질문에서 읽은 정정 안내 박스(변경전·변경후). 변경전은 현재 값이 아니다.
CORRECTION_BOX_TOPIC = "정정 전후 대조"
CORRECTION_BOX_K = 12
# 공고를 정한 소득 질문에서 읽는 가구원수별 소득 금액표 (EvidenceQuery.income_table, 주제
# INCOME_TABLE_TOPIC). 공고마다 후보 청크를 INCOME_TABLE_CANDIDATES개까지 읽고(로컬 말뭉치 최대
# 29개) 공급 유형·맞벌이 행으로 INCOME_TABLE_PER_NOTICE개를 고른다(select_income_table_chunks).
INCOME_TABLE_CANDIDATES = 40
INCOME_TABLE_PER_NOTICE = 2
# 소득 기준 주제 (conditions.ASKED_TOPIC_PATTERNS의 이름)
INCOME_TOPIC = "소득 기준"
# 지역 공고 목록 질문(notice_list_mode)에서 공고마다 읽는 일정 표 청크 수 (EvidenceQuery.schedule)
SCHEDULE_PER_NOTICE = 1
# 목록 질문이 함께 물어도 되는 공고 사실 주제 (conditions.ASKED_TOPIC_PATTERNS의 이름): 일정뿐이다.
# 다른 주제(분양가·세대수 …)를 함께 물으면 목록이 그 값을 답하지 못하므로 목록으로 답하지 않는다.
LIST_TOPICS = frozenset({"청약 접수 일정", "당첨자 발표일"})
# 목록 질문의 일정 읽기가 실패했을 때 카드 안내
LIST_SCHEDULE_FAILED = "공고별 일정 근거를 일시적으로 조회하지 못해 공고 목록만 표시합니다."
BOX_SECTION_LABELS = {
    SECTION_BEFORE: "정정 안내 박스의 변경전 문구(정정 전 값, 현재 값 아님)",
    SECTION_MIXED: "정정 안내 박스의 변경 전·후 대조 문구(정정 전 값 포함)",
    SECTION_AFTER: SECTION_LABELS[SECTION_AFTER],
}
# 공고 근거 카드의 error_type: 질문한 단지 공고가 서비스 데이터에 없다(NOTICE_NOT_INDEXED,
# agent.answer) / 하나로 정하지 못했다
NOTICE_AMBIGUOUS = "notice_ambiguous"
# 질문한 공고 안 검색의 근거 수: 공고 하나면 SCOPED_SINGLE_K(evidence_k가 더 크면 그 값),
# 여럿이면 공고마다 나눠 찾는 근거 수의 합. 공고 안 검색은 표·숫자 청크가 많아 금본이 5위
# 밖에 있는 일이 잦다(DEV recall@5 15/19, @6 16/19).
SCOPED_SINGLE_K = 6
SCOPED_TOTAL_K = 8
SCOPED_MESSAGE_PREFIX = "질문한 공고:"
COMPETITION_VALIDATION_MESSAGE = "경쟁률 집계 검증에 실패해 표시하지 않습니다."

ResponseStatus = Literal["ok", "partial", "failed"]


# ---------------------------------------------------------------------------
# 설정·기록 타입
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentSettings:
    """타임아웃 예산 (Vercel 함수 실행 한도 대비).

    단계는 순서대로 실행된다: 조건 추출 → 분기 도구(서로 병렬) → 검증·카드 작성(CPU만).
    data_as_of 조회는 그래프와 동시에 돌므로 임계 경로에 들어가지 않는다. 따라서 최악의 경우는
        extractor_timeout_s + tool_timeout_s (+ 검증·직렬화 여유 budget_margin_s)
    이고, 이 합이 request_budget_s 이하여야 도구 하나가 멈춰도 504가 아니라 부분 응답이 된다.
    기본값: 4 + 3 + 1 = 8초 ≤ 9초.

    답변 생성(선택)은 카드가 모두 나온 뒤 따로 answer_timeout_s 안에서 돈다. 카드 예산과 별개라
    답변이 늦어도 카드는 이미 나가 있다. 생성이 끝나면 LLM 판정 검사(guard)가 자기 한도
    (GUARD_TIMEOUT_S, 기본 8초) 안에서 한 번 돈다. 따라서 JSON 응답(/api/ask)의 최악 지연은
        request_budget_s + answer_timeout_s + GUARD_TIMEOUT_S (기본 9 + 12 + 8 = 29초)
    로 Vercel maxDuration(30초) 안이다. 짧은 지시문(규칙 9)에서 로컬 실측 생성 시간은 중앙값 약
    4초, 최대 약 6초라 12초는 2배 넘는 여유다.

    answer_prompt_trim: LLM에 보낼 근거를 질문의 초점에 맞춰 줄인다(answer.trim_prompt_sources).
    answer_competition_notice_limit: 그때 경쟁률만 물은 질문(가구 조건 없음)에 남길 일반 공고
    근거 수 (0 = 제한 없음).

    evidence_cold_timeout_s: 공고 근거 도구가 '차가울' 때(도구의 cold 속성이 참: 인스턴스의 첫
    검색이거나 오래 쉰 뒤) 그 분기만 tool_timeout_s 대신
        max(tool_timeout_s, min(evidence_cold_timeout_s, 남은 요청 예산 - budget_margin_s))
    를 쓴다. 남은 예산 안이므로 요청 전체 한도는 그대로고, 줄어드는 일은 없다. 기본 4.5초 근거:
    질의 임베딩 마감 2.0초(EMBEDDING_DEADLINE_S, composition) + Neon이 막 깨어난 뒤의 빈 캐시 검색
    (Vercel 실측 0.85초, 로컬 콜드 compute 첫 검색은 왕복 지연을 빼고 약 0.85~1.3초) + 연결 여유.
    웜 상태의 검색(임베딩 0.3초 + DB 0.15초)은 tool_timeout_s를 그대로 쓴다.
    """

    tool_timeout_s: float = 3.0
    extractor_timeout_s: float = 4.0
    request_budget_s: float = 9.0
    budget_margin_s: float = 1.0
    evidence_cold_timeout_s: float = 4.5
    tool_max_concurrency: int = 8  # 도구별 전용 스레드 수 (격벽 크기)
    evidence_k: int = 5
    answer_timeout_s: float = 12.0  # 답변 생성 전체(첫 토막부터 끝까지) 한도, 판정 검사 제외
    answer_max_concurrency: int = 8  # 동시에 생성 중인 답변 수 상한 (격벽)
    answer_prompt_trim: bool = True
    answer_competition_notice_limit: int = DEFAULT_COMPETITION_NOTICE_LIMIT

    def __post_init__(self) -> None:
        for name in (
            "tool_timeout_s",
            "extractor_timeout_s",
            "request_budget_s",
            "answer_timeout_s",
            "evidence_cold_timeout_s",
        ):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name}는 0보다 커야 합니다")
        if self.budget_margin_s < 0:
            raise ValueError("budget_margin_s는 음수일 수 없습니다")
        if self.tool_max_concurrency < 1:
            raise ValueError("tool_max_concurrency는 1 이상이어야 합니다")
        if self.answer_max_concurrency < 1:
            raise ValueError("answer_max_concurrency는 1 이상이어야 합니다")
        if self.answer_competition_notice_limit < 0:
            raise ValueError("answer_competition_notice_limit는 0 이상이어야 합니다")
        critical_path = self.extractor_timeout_s + self.tool_timeout_s + self.budget_margin_s
        if critical_path > self.request_budget_s:
            raise ValueError(
                f"extractor_timeout_s + tool_timeout_s + budget_margin_s({critical_path:g})가 "
                f"request_budget_s({self.request_budget_s:g})를 넘습니다"
            )


@dataclass(frozen=True)
class ToolCallRecord:
    tool: str
    duration_ms: float
    ok: bool
    error_type: str | None = None


@dataclass
class BranchOutcome:
    """분기 하나의 결과. 실패해도 이 형태로 검증 단계에 넘어간다."""

    status: CardStatus
    payload: Any = None
    error_type: str | None = None
    message: str | None = None
    dropped: int = 0  # 검증에서 뺀 항목 수


@dataclass(frozen=True)
class AskTimings:
    """요청 시작부터의 경과 시간(ms). 해당 단계가 없으면 None."""

    first_card_ms: float | None = None  # 첫 카드가 나온 시점
    cards_ms: float | None = None  # 모든 카드와 데이터 기준일이 나온 시점
    first_token_ms: float | None = None  # 답변 첫 토막(화면용 글)이 나온 시점
    answer_ms: float | None = None  # 답변 생성 단계 소요 시간
    total_ms: float | None = None


@dataclass
class AskResult:
    conditions: QueryConditions
    cards: list[Card]
    tools_called: list[ToolCallRecord]
    status: ResponseStatus
    data_as_of: date | None = None
    answer: ComposedAnswer | None = None  # 답변 생성기가 없으면 None
    timings: AskTimings = field(default_factory=AskTimings)


# --- 스트리밍 이벤트 (AskGraph.stream) -----------------------------------------


@dataclass(frozen=True)
class ConditionsEvent:
    conditions: QueryConditions


@dataclass(frozen=True)
class CardEvent:
    """분기 하나가 끝나 검증까지 마친 카드. 최종 cards의 같은 kind 카드와 같다."""

    card: Card


@dataclass(frozen=True)
class CardsDoneEvent:
    status: ResponseStatus
    data_as_of: date | None
    cards: list[Card]
    tools_called: list[ToolCallRecord]


@dataclass(frozen=True)
class AnswerDeltaEvent:
    """답변 화면용 글 토막(검증 전 초안). AnswerFinalEvent가 최종본으로 바꾼다."""

    text: str


@dataclass(frozen=True)
class AnswerFinalEvent:
    answer: ComposedAnswer


@dataclass(frozen=True)
class DoneEvent:
    result: AskResult


AskEvent = (
    ConditionsEvent | CardEvent | CardsDoneEvent | AnswerDeltaEvent | AnswerFinalEvent | DoneEvent
)


_END = object()  # stream() 큐의 끝 표시


class RequestBudgetExceeded(Exception):
    """전체 요청 한도를 넘겼다.

    AgentSettings가 임계 경로(추출 + 도구 + 여유)를 한도 안으로 묶으므로 도구 타임아웃만으로는
    생기지 않는다. 이벤트 루프 과부하처럼 예산 밖의 지연에 대비한 안전망이다.
    """


def _merge_branches(
    left: dict[str, BranchOutcome] | None, right: dict[str, BranchOutcome] | None
) -> dict[str, BranchOutcome]:
    """병렬 분기가 같은 superstep에 각자 키를 써도 덮어쓰지 않게 합친다."""
    return {**(left or {}), **(right or {})}


class AskState(TypedDict, total=False):
    question: str
    overrides: dict[str, Any] | None
    budget_deadline: float  # 카드 예산이 끝나는 time.monotonic() 시각 (없으면 늘리지 않는다)
    conditions: QueryConditions
    # 질문의 단지·공고 이름 해석 결과 (resolver가 없거나 실패하면 없음). search_text는 질문 원문의
    # 일부라 로그·LLM 입력에 싣지 않는다.
    notice_ref: NoticeReference
    branches: Annotated[dict[str, BranchOutcome], _merge_branches]
    validated: dict[str, BranchOutcome]
    tools_called: Annotated[list[ToolCallRecord], operator.add]
    cards: list[Card]


# ---------------------------------------------------------------------------
# 도구 호출: 도구별 전용 스레드 풀(격벽) + 타임아웃
# ---------------------------------------------------------------------------


class Bulkhead:
    """도구 하나 전용 스레드 풀.

    파이썬은 스레드를 강제로 멈출 수 없어서, 타임아웃된 호출도 스레드에서 끝까지 돈다.
    모든 도구가 이벤트 루프의 기본 풀을 같이 쓰면 멈춘 Neo4j 호출이 스레드를 하나씩 붙잡아
    결국 공고 근거·경쟁률 호출까지 큐에서 기다리다 타임아웃된다. 그래서 도구마다 풀을 나눈다.

    아직 끝나지 않은 호출(타임아웃 뒤 뒤에서 도는 호출 포함)이 max_workers개면 새 호출을
    큐에 넣지 않고 바로 거절한다(서킷 브레이커처럼 동작). 거절된 호출은 타임아웃까지 기다리지
    않으므로 그 카드만 즉시 TEMPORARY_FAILURE가 된다.
    """

    def __init__(self, name: str, max_workers: int) -> None:
        self.name = name
        self.max_workers = max_workers
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=max_workers, thread_name_prefix=f"tool-{name}"
        )
        self._in_flight = 0
        self._lock = threading.Lock()

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def try_submit(self, fn: Callable[..., Any], *args: Any) -> concurrent.futures.Future | None:
        """자리가 있으면 제출한 Future를, 가득 찼으면 None을 돌려준다."""
        with self._lock:
            if self._in_flight >= self.max_workers:
                return None
            self._in_flight += 1
        # 호출한 쪽의 컨텍스트(요청별 로그 콜백, 사용량 집계 llm.usage.collect_usage)를
        # 스레드로 넘긴다.
        context = contextvars.copy_context()
        try:
            future = self._executor.submit(context.run, fn, *args)
        except BaseException:
            self._release()
            raise
        # 끝나거나 취소될 때 자리를 돌려준다. 타임아웃만으로는 돌려주지 않는다(스레드가 아직 돈다).
        future.add_done_callback(self._release)
        return future

    def _release(self, _future: object = None) -> None:
        with self._lock:
            self._in_flight -= 1

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)


# 요청 단위로 도구 호출 기록을 바로 받아 볼 콜백 (API가 request_id를 붙여 로그로 남긴다).
# 그래프가 끝나기 전에 504가 나도 이미 끝난 도구의 소요 시간은 로그에 남는다.
_tool_call_listener: ContextVar[Callable[[ToolCallRecord], None] | None] = ContextVar(
    "tool_call_listener", default=None
)


# 요청 단위 LLM 차단 사유 (api.ops.DailyBudget: 하루 비용 상한 도달·비용 확인 실패).
# 값이 있으면 그 요청은 LLM을 부르지 않는다: 조건 추출은 규칙 기반, 답변 생성·판정 검사는 건너뛰고
# 카드만으로 만든 대체 답변(reason = 이 값)을 낸다. 근거 검색의 질문 임베딩은 그대로 쓴다
# (카드를 만들려면 필요하고 비용이 작다).
_llm_skip_reason: ContextVar[str | None] = ContextVar("llm_skip_reason", default=None)


@contextmanager
def llm_skipped(reason: str | None) -> Iterator[None]:
    """with 블록 안에서 실행한 그래프 요청은 LLM을 부르지 않는다 (reason이 None이면 그대로)."""
    token = _llm_skip_reason.set(reason)
    try:
        yield
    finally:
        _llm_skip_reason.reset(token)


def llm_skip_reason() -> str | None:
    return _llm_skip_reason.get()


@contextmanager
def tool_call_listener(callback: Callable[[ToolCallRecord], None]) -> Iterator[None]:
    token = _tool_call_listener.set(callback)
    try:
        yield
    finally:
        _tool_call_listener.reset(token)


async def call_tool(
    name: str, bulkhead: Bulkhead, fn: Callable[..., Any], *args: Any, timeout_s: float
) -> tuple[Any, ToolCallRecord]:
    """동기 도구를 그 도구 전용 풀에서 실행하고 타임아웃을 건다.

    실패는 예외로 올리지 않고 (None, ok=False 기록)으로 돌려준다. 그래야 한 분기의 실패가
    다른 분기를 멈추지 않는다. 단, 도구가 ToolNeedsInfo를 올리면 (그 예외, ok=False)를
    돌려준다. 호출하는 쪽은 record.ok가 거짓이면 값을 결과로 쓰지 않는다.
    """
    started = time.perf_counter()
    future = bulkhead.try_submit(fn, *args)
    if future is None:
        return None, _record(name, started, ok=False, error_type=OVERLOADED)
    try:
        result = await asyncio.wait_for(asyncio.wrap_future(future), timeout=timeout_s)
    except TimeoutError:
        return None, _record(name, started, ok=False, error_type="timeout")
    except ToolNeedsInfo as exc:
        # 되물어야 하는 경우: 화면용 문장은 결과로 넘기고, 로그 기록에는 유형만 남긴다.
        return exc, _record(name, started, ok=False, error_type=NEEDS_INFO_ERROR)
    except Exception as exc:  # 도구 내부 오류는 유형만 남긴다 (메시지에 질문 조건이 섞일 수 있음)
        return None, _record(name, started, ok=False, error_type=type(exc).__name__)
    return result, _record(name, started, ok=True)


def _record(
    name: str, started: float, *, ok: bool, error_type: str | None = None
) -> ToolCallRecord:
    duration_ms = round((time.perf_counter() - started) * 1000, 1)
    record = ToolCallRecord(tool=name, duration_ms=duration_ms, ok=ok, error_type=error_type)
    listener = _tool_call_listener.get()
    if listener is not None:
        with suppress(Exception):  # 로그 콜백 오류가 답변을 막지 않게 한다
            listener(record)
    return record


def _guard_record(report: GuardReport) -> ToolCallRecord:
    """LLM 판정 검사 결과 → tools_called 기록 (지연은 검사 자체의 시간)."""
    record = ToolCallRecord(
        tool=GUARD_TOOL,
        duration_ms=report.latency_ms,
        ok=report.ok,
        error_type=None if report.error is None else report.error.split(":", 1)[0],
    )
    listener = _tool_call_listener.get()
    if listener is not None:
        with suppress(Exception):
            listener(record)
    return record


def answer_focus(
    question: str, conditions: QueryConditions, *, today: date | None = None
) -> AnswerFocus:
    """질문이 무엇을 물었는가 → 답변 LLM에 보낼 근거 고르기(trim_prompt_sources)용.

    질문 원문은 여기서만 읽고 LLM에는 보내지 않는다. 정정 의도는 질문 낱말로 본다(조건 추출
    스키마를 바꾸지 않는다). 질문이 가리킨 공고 안에서 근거를 찾았으면(conditions.notice_ids)
    물은 주제를 정해 둔 이름(asked_topics)과 주택형 표기로만 넘긴다.

    '질문 원문 미전송'의 예외: 주택형 표기('84DT4', '59C')는 질문에 나온 그대로 넘긴다. 원문
    근거 행을 고르는 데 필요하고, 가구 조건(소득·자산·가족)은 이 표기 꼴에 걸리지 않는다. 물은
    표 행은 정해 둔 라벨(asked_terms)로만 넘긴다.

    today: 질문의 상대 기간('작년')을 읽는 기준일(데이터 기준일). 주면 질문이 조회 기간으로 말한
    기간(conditions.asked_query_period)을 asked_period로 넘긴다. 가구 조건을 말한 질문은 연도가
    가구 사정의 날짜일 수 있어 넘기지 않는다.
    """
    scoped = bool(conditions.notice_ids)
    household = bool(conditions.household_situations)
    # 자격·당첨 여부를 물었으면 질문 꼴 'eligibility': 판정 대신 그 공급 유형의 확인 항목으로
    # 시작한다(공고를 정하지 않은 질문도). 그 밖에 가구 조건이 있으면 질문 꼴을 정하지 않는다:
    # '되나요?'의 결론이 자격 판정이 되기 쉽다.
    eligibility = asks_eligibility(question, household=household)
    if eligibility:
        form: str | None = ELIGIBILITY_FORM
    else:
        form = asked_form(question) if scoped and not household else None
    wants_correction = wants_correction_text(question)
    gap_topics = asked_gap_topics(question, notice_scoped=scoped)
    # 통근이 첫 문장: 다른 첫 문장 규칙(자격 13 > 근거에 없는 주제 12 > 정정 전후 11 > 경쟁률 8 >
    # 공고 지정 10)이 걸리는 질문이 아닐 때만. 섞인 질문은 그 규칙이 먼저고 통근은 바로 뒤다.
    commute_first = conditions.wants_commute and not (
        conditions.wants_competition or eligibility or scoped or gap_topics or wants_correction
    )
    # 청약 공고가 다루지 않는 주제(관리비 금액·시세 …)만 물었으면 첫 문장이 '제공하지 않는다'다
    # (답할 근거가 없으면 LLM 없이 결정적 답, 있으면 LLM이 그 뒤에 근거로 답한다). 공고 사실
    # 주제·공고 찾기 요청·다른 근거에 없는 주제·경쟁률·통근·자격·정정·공급 유형·공고 지정을 함께
    # 말했으면 섞인 질문이다(범위 안 답이 먼저, 범위 밖 문장은 그 뒤).
    out_of_scope = [t for t in gap_topics if t in OUT_OF_SCOPE_TOPICS]
    scope_only = bool(out_of_scope) and not (
        len(out_of_scope) < len(gap_topics)
        or in_scope_topics(question)
        or asks_for_notices(question)
        or conditions.wants_competition
        or conditions.wants_commute
        or conditions.supply_types
        or scoped
        or eligibility
        or wants_correction
    )
    return AnswerFocus(
        wants_competition=conditions.wants_competition,
        wants_correction=wants_correction,
        has_household=household,
        notice_scoped=scoped,
        asked_topics=asked_topics(question) if scoped else (),
        asked_housing_types=asked_housing_types(question) if scoped else (),
        asked_form=form,
        asked_supply_types=tuple(conditions.supply_types) if scoped or eligibility else (),
        asked_gap_topics=gap_topics,
        notice_ids=tuple(conditions.notice_ids),
        wants_commute=conditions.wants_commute,
        commute_first=commute_first,
        has_supply_types=bool(conditions.supply_types),
        scope_only=scope_only,
        # 공고를 정하지 않은 자격·소득 질문: 소득 금액표 조각을 LLM 입력에서 뺀다(근거 분기는
        # 같은 조건에서 공고를 알려 달라는 다음 할 일을 카드에 남긴다).
        income_table_withheld=not scoped and (eligibility or asks_income(question, conditions)),
        asked_terms=asked_terms(question) if scoped else (),
        asked_period=(
            asked_query_period(question, conditions.period_from, conditions.period_to, today)
            if today is not None and not scoped and not household
            else None
        ),
        # 공고 찾기 요청·공고 사실 주제(공고를 정하지 않아도)·공고 조항(자격·서류·신청 방법·
        # 당첨자 선정): 경쟁률만·통근만 물은 질문이 아니다(trim_prompt_sources가 공고 근거를
        # 남긴다).
        asks_notice_content=(
            asks_for_notices(question)
            or bool(asked_topics(question))
            or asks_notice_details(question)
        ),
    )


# ---------------------------------------------------------------------------
# 검증 (순수 함수: 면접 설명용으로 그래프와 분리)
# ---------------------------------------------------------------------------


def is_valid_citation(c: Citation) -> bool:
    """인용은 공고 버전과 원문 페이지가 있어야 쓸 수 있다.

    선택 필드(end_page, valid_from_version, document_kind)는 비어 있으면 넘어가고, 있으면
    서로 맞아야 한다. 맞지 않으면 화면의 "적용 공고 버전"이 틀리므로 그 인용을 뺀다.
    - end_page는 page 이상
    - valid_from_version은 1 이상, 확인한 공고 버전(notice_version) 이하
    - 원공고 문서의 문구는 버전 1부터 유효
    - 정정공고 문서의 문구는 버전 2 이상부터. 버전 1부터는 정정 반영본(원공고 없이 첫 버전으로
      적재한 정정공고, wiring.load_original)의 인용일 때만 받는다 (is_reissue_citation).
      저장소가 낸 인용(CorrectionAwareCitation)이면 그렇다. 표시 없는 domain.Citation의
      '정정공고 + 버전 1'은 틀린 기록으로 보고 뺀다.
    - 정정 안내 박스의 변경전·섞인 내용(section이 NON_CITABLE_SECTIONS)은 현재 문구가 아니므로
      뺀다. 검색이 이미 거르지만 다른 도구 구현이 넘겨도 카드에 실리지 않게 한 번 더 막는다.
    """
    if not (c.notice_id and c.document_id) or c.notice_version < 1 or c.page < 1:
        return False
    if c.end_page is not None and c.end_page < c.page:
        return False
    since = c.valid_from_version
    if since is not None and not 1 <= since <= c.notice_version:
        return False
    if since is not None and c.document_kind is DocumentKind.ORIGINAL and since != 1:
        return False
    if since == 1 and c.document_kind is DocumentKind.CORRECTION and not is_reissue_citation(c):
        return False  # 정정 반영본 표시가 없는 정정공고 문구는 버전 2 이상부터 유효
    return is_citable_section(citation_section(c))


def citation_section(c: Citation) -> str | None:
    """인용 청크의 정정 안내 박스 구역 (박스 밖이거나 모르면 None)."""
    return c.section if isinstance(c, CorrectionAwareCitation) else None


def is_reissue_citation(c: Citation) -> bool:
    """정정 반영본(원공고 없이 버전 1로 적재한 정정공고)의 문구인지.

    정정공고 문서 + 버전 1부터 유효 + 저장소가 낸 인용(CorrectionAwareCitation)이어야 한다.
    저장소에서 정정공고 청크가 버전 1부터 유효할 수 있는 길은 정정 반영본 적재(load_original)
    하나뿐이다: 정정 대상이 있는 정정공고(load_correction)는 청크를 새 버전(2 이상)에서 연다
    (ingest.versioning.apply_correction). 그래서 reissue 값이나 정정 안내 박스(document_note)가
    없어도 받는다. 지금 store.retrieval은 reissue를 채우지 않고, 박스를 찾지 못한 정정 반영본도
    많다 (전국 정정공고 351건은 모두 정정 대상 없이 버전 1로 적재된다).
    표시 없는 domain.Citation(다른 도구 구현)은 이 보장이 없으므로 받지 않는다.
    """
    if c.document_kind is not DocumentKind.CORRECTION or c.valid_from_version != 1:
        return False
    return isinstance(c, CorrectionAwareCitation)


def _same_ratio(ratio: float, applicants: int, supply: int) -> bool:
    return math.isclose(ratio, applicants / supply, rel_tol=1e-6, abs_tol=1e-9)


def _is_count(value: object) -> bool:
    """건수는 정수만 받는다. bool은 int의 하위 타입이지만 건수가 아니다."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_ratio(value: object) -> bool:
    """경쟁률은 유한한 실수(int·float, bool 제외)만 받는다."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    return math.isfinite(value)


def validate_competition(result: CompetitionResult, conditions: QueryConditions) -> list[str]:
    """경쟁률 결과의 내부 일관성을 확인한다. 문제 목록이 비어 있으면 통과.

    공고별 모집·접수 건수(per_notice_counts)를 기준으로 모든 숫자를 다시 맞춰 본다.
    - 총공급·총접수·표본 규모·공고별 건수는 정수, 경쟁률은 유한한 실수
      (39.5세대처럼 합만 맞는 값이나 None 경쟁률을 통과시키지 않는다)
    - 건수의 공고 목록 = 경쟁률의 공고 목록 = 비교 공고 목록 (빠지거나 남는 공고 없음)
    - 총공급·총접수 = 공고별 합
    - 공고별 경쟁률 = 접수 ÷ 공급, 종합 경쟁률 = 총접수 ÷ 총공급 (평균이 아님)
    건수가 비어 있어도 그냥 통과시키지 않는다. 문제 문구는 로그·화면에 싣지 않는 내부용이다.
    """
    problems: list[str] = []
    included_ids = tuple(result.included_notice_ids)
    included = set(included_ids)

    totals = (result.total_supply, result.total_applicants, result.sample_size)
    if not all(_is_count(v) for v in totals):
        # 정수가 아니면 합계·비교를 믿을 수 없다 → 더 보지 않고 거절한다.
        problems.append("총공급·총접수·표본 규모가 정수가 아님")
        return problems
    if result.total_supply < 0 or result.total_applicants < 0:
        problems.append("총공급·총접수는 음수일 수 없음")
    if result.aggregate_ratio is None:
        if result.total_supply > 0:
            problems.append("총공급이 있는데 종합 경쟁률이 없음")
    elif not _is_ratio(result.aggregate_ratio):
        problems.append("종합 경쟁률이 유한한 실수가 아님")
    elif result.total_supply <= 0:
        problems.append("총공급이 0인데 경쟁률이 있음")
    elif not _same_ratio(result.aggregate_ratio, result.total_applicants, result.total_supply):
        problems.append("종합 경쟁률이 총접수÷총공급과 다름")

    if len(included) != len(included_ids):
        problems.append("비교 공고 목록에 같은 공고가 두 번 있음")
    if result.sample_size != len(included_ids):
        problems.append("표본 규모가 비교 공고 수와 다름")
    if included & {e.notice_id for e in result.exclusions}:
        problems.append("제외된 공고가 비교 대상에도 들어 있음")

    counts = result.per_notice_counts
    if not all(isinstance(c, NoticeCounts) for c in counts.values()):
        # 형식이 다르면 합계를 낼 수 없다 → 더 보지 않고 거절한다.
        problems.append("공고별 모집·접수 건수 형식이 NoticeCounts가 아님")
        return problems
    if not all(_is_count(c.supply) and _is_count(c.applicants) for c in counts.values()):
        problems.append("공고별 모집·접수 건수가 정수가 아님")
        return problems
    if set(counts) != included:
        problems.append("공고별 모집·접수 건수의 공고 목록이 비교 공고 목록과 다름")
    if sum(c.supply for c in counts.values()) != result.total_supply:
        problems.append("총공급이 공고별 공급 세대수 합과 다름")
    if sum(c.applicants for c in counts.values()) != result.total_applicants:
        problems.append("총접수가 공고별 접수 건수 합과 다름")
    if set(result.per_notice_ratios) != included:
        problems.append("공고별 경쟁률의 공고 목록이 비교 공고 목록과 다름")
    for nid, c in sorted(counts.items()):
        if c.supply <= 0 or c.applicants < 0:
            problems.append(f"공고 {nid}: 공급은 0보다 크고 접수는 음수가 아니어야 함")
            continue
        if nid not in result.per_notice_ratios:
            continue  # 공고 목록 불일치로 이미 거절됨
        ratio = result.per_notice_ratios[nid]
        if not _is_ratio(ratio):
            # 키만 있고 값이 None·NaN 등이면 카드에 경쟁률을 보여 줄 수 없다.
            problems.append(f"공고 {nid}: 경쟁률이 유한한 실수가 아님")
        elif not _same_ratio(ratio, c.applicants, c.supply):
            problems.append(f"공고 {nid}: 경쟁률이 접수÷공급과 다름")

    # 비교 기간(하위 클래스 필드, 덕 타이핑): 비교 공고가 있을 때만, 시작 ≤ 끝 < 기준일.
    start, end = getattr(result, "period_start", None), getattr(result, "period_end", None)
    if (start is None) != (end is None):
        problems.append("비교 기간의 한쪽 끝만 있음")
    elif start is not None and end is not None:
        if not included_ids:
            problems.append("비교 공고가 없는데 비교 기간이 있음")
        if start > end or (result.as_of is not None and end >= result.as_of):
            problems.append("비교 기간이 맞지 않음 (시작 > 끝 또는 기준일 이후)")
    problems.extend(window_problems(start, end, getattr(result, "window", None)))

    # 경쟁률은 시도 단위다: '청주'를 물으면 '충북'으로 비교한다(확장이 아님). 이름으로 비교한
    # 지역들(compare_regions)도 요청한 지역이지 확장이 아니다.
    requested = requested_competition_regions(conditions)
    expanded = bool(requested) and any(r not in requested for r in result.regions)
    if expanded and not result.expansion_reason:
        problems.append("타 지역으로 넓혔지만 확장 이유가 없음")
    return problems


def requested_competition_regions(conditions: QueryConditions) -> frozenset[str]:
    """질문이 요청한 경쟁률 지역 키(시도): 주 지역과 이름으로 비교한 지역들. 없으면 빈 집합."""
    names = (conditions.region, *conditions.compare_regions)
    return frozenset(key for key in (competition_region(n) for n in names) if key)


def window_problems(start: date | None, end: date | None, window: Any) -> list[str]:
    """비교 기간(start~end)이 조회 기간(analytics.competition.ComparisonWindow, 덕 타이핑) 안인가.

    요약 소스가 기간 조건을 놓쳐 조회 기간 밖 공고가 섞이면(기간을 몰래 넓힌 결과) 거절한다.
    조회 기간이나 비교 기간이 없으면 볼 것이 없다.
    """
    if window is None or start is None or end is None:
        return []
    w_start, w_end = getattr(window, "start", None), getattr(window, "end", None)
    if (w_start is not None and start < w_start) or (w_end is not None and end > w_end):
        return ["비교 기간이 조회 기간 밖임 (조회 기간보다 넓힌 결과)"]
    return []


def competition_groups(result: CompetitionResult) -> tuple[Any, ...]:
    """계열별 비교 범위 (analytics.competition.GroupedCompetitionResult.groups). 없으면 빈 튜플.

    에이전트는 domain.CompetitionResult에만 기댄다. groups는 하위 클래스의 필드라 덕 타이핑으로
    읽는다(각 항목: .scope(label, family, supply_types, family_total), .result).
    """
    return tuple(getattr(result, "groups", None) or ())


def has_comparable_notices(result: CompetitionResult) -> bool:
    """대표 범위 또는 다른 비교 범위 중 하나라도 비교 공고가 있는가."""
    if result.included_notice_ids:
        return True
    return any(g.result.included_notice_ids for g in competition_groups(result))


_SUPPLY_TYPES = SupplyTypeMapper()


def validate_competition_groups(
    result: CompetitionResult, conditions: QueryConditions
) -> list[str]:
    """비교 범위(groups)마다 validate_competition을 하고, 범위끼리의 약속을 확인한다.

    - 범위 하나라도 검증에 실패하면 카드 전체를 거절한다(일부 범위만 보여 주지 않는다).
    - 대표 범위(groups[0])의 값 = 최상위 값 (basis가 가리키는 수치가 실제 그 범위 값인지).
    - 한 범위의 공급 유형은 한 공급 계열이고, 그 계열이 범위의 family와 같다: 일반공급과
      특별공급을 한 분모로 더한 범위, 계열 이름이 실제 유형과 다른 범위는 거절한다.
    - 범위의 공급 유형은 모두 별칭표에 있어야 한다(plan_scopes는 표준명만 쓴다). 모르는
      이름은 계열을 알 수 없으므로 거절한다.
    - 지역 비교 범위(scope.region)는 그 지역 하나만 비교했고, 그 지역은 질문이 요청한 지역이다
      (다른 지역의 값을 그 지역 이름으로 보이지 않는다).
    """
    groups = competition_groups(result)
    if not groups:
        return []
    problems: list[str] = []
    requested = requested_competition_regions(conditions)
    for i, group in enumerate(groups):
        scope = group.scope
        if not isinstance(scope.label, str) or not isinstance(scope.family, str):
            problems.append(f"범위 {i}: 이름·계열이 문자열이 아님")
            continue
        region = getattr(scope, "region", None)
        if region is not None and (
            tuple(group.result.regions) != (region,) or region not in requested
        ):
            problems.append(f"범위 {scope.label}: 지역 비교 범위의 지역이 요청 지역과 다름")
        canonical = [_SUPPLY_TYPES.canonical(t) for t in scope.supply_types]
        if not canonical or any(c is None for c in canonical):
            problems.append(f"범위 {scope.label}: 공급 유형이 없거나 별칭표에 없음")
        families = {_SUPPLY_TYPES.family(c) for c in canonical if c is not None}
        if len(families) > 1:
            problems.append(f"범위 {scope.label}: 공급 계열이 섞임")
        elif families and families != {scope.family}:
            problems.append(f"범위 {scope.label}: 계열 이름이 공급 유형의 계열과 다름")
        problems.extend(
            f"범위 {scope.label}: {p}" for p in validate_competition(group.result, conditions)
        )
        problems.extend(
            f"범위 {scope.label}: {p}"
            for p in window_problems(
                getattr(group.result, "period_start", None),
                getattr(group.result, "period_end", None),
                getattr(result, "window", None),
            )
        )
    primary = groups[0].result
    same = (
        tuple(primary.included_notice_ids) == tuple(result.included_notice_ids)
        and primary.total_supply == result.total_supply
        and primary.total_applicants == result.total_applicants
        and primary.aggregate_ratio == result.aggregate_ratio
        and primary.sample_size == result.sample_size
    )
    if not same:
        problems.append("대표 범위 값이 최상위 값과 다름")
    return problems


def is_valid_commute_option(option: CommuteOption) -> bool:
    """노선 후보는 같은 노선·방향에서 승차 순서가 하차 순서보다 앞서야 직행이다.

    - 같은 정류장에서 타고 내리는 후보(순환 노선 한 바퀴)는 직행이 아니므로 뺀다.
    - 직선거리 후보(정류소 순서 자료가 없을 때의 대체 경로, 계획서 범위 조정 원칙)는
      방향 검증 대상이 아니다. 대신 화면에 "직선거리 n m"로 보여 줘야 하므로
      거리(distance_m)가 0 이상의 유한한 값이어야 한다.
    - 그 밖의 distance_kind는 화면에 어떻게 표시할지 모르므로 뺀다.
    """
    if option.distance_kind == STRAIGHT_LINE:
        d = option.distance_m
        if not isinstance(d, int | float) or isinstance(d, bool):
            return False
        return math.isfinite(d) and d >= 0
    if option.distance_kind != ROUTE:
        return False
    return option.board_stop_id != option.alight_stop_id and option.board_seq < option.alight_seq


# ---------------------------------------------------------------------------
# 그래프
# ---------------------------------------------------------------------------


class AskGraph:
    """질문 하나를 카드 목록으로 바꾸는 LangGraph 실행기. 도구는 domain Protocol로 주입한다."""

    def __init__(
        self,
        *,
        extractor: ConditionExtractor,
        evidence: NoticeEvidenceTool,
        competition: CompetitionTool,
        commute: CommuteTool,
        settings: AgentSettings | None = None,
        data_version: DataVersionTool | None = None,
        composer: AnswerComposer | None = None,
        guard: JudgmentGuard | None = None,
        resolver: NoticeResolver | None = None,
    ) -> None:
        self._extractor = extractor
        self._resolver = resolver
        self._composer = composer
        self._guard = guard
        self._evidence = evidence
        self._competition = competition
        self._commute = commute
        self._settings = settings or AgentSettings()
        self._data_version = data_version
        self._fallback_extractor = RuleBasedExtractor()
        workers = self._settings.tool_max_concurrency
        # 도구별 격벽. 공고 근거는 요청당 최대 2번 호출하므로 두 배로 둔다: 공고를 정하지 않은
        # 질문은 일반 + 소득·증빙 2번, 질문한 공고 안 검색은 공고 수·소득·증빙과 상관없이
        # search_evidence_batch 1번이다(_evidence_branch).
        # DB 연결(서빙 풀 PG_POOL_MAX_SIZE, 기본 4)은 도구 호출 하나가 하나를 빌린다. 분기가 도는
        # 동안 한 요청이 동시에 쥐는 연결은 많아야 공고 근거 2 + 경쟁률 1 + 데이터 기준일 1 = 4
        # (공고 안 검색이면 3). 공고 근거가 차가우면 뒤 스레드 데우기(prewarm)가 하나 더 쓸 수
        # 있다. 이름 해석(PostgresNoticeResolver)은 조건 추출 단계에서 끝나고 공고 목록을
        # 기억해 두므로 분기와 겹치지 않는다.
        self.bulkheads: dict[str, Bulkhead] = {
            TOOL_EXTRACTOR: Bulkhead(TOOL_EXTRACTOR, workers),
            TOOL_RESOLVER: Bulkhead(TOOL_RESOLVER, workers),
            EVIDENCE: Bulkhead(EVIDENCE, workers * 2),
            COMPETITION: Bulkhead(COMPETITION, workers),
            COMMUTE: Bulkhead(COMMUTE, workers),
            TOOL_DATA_AS_OF: Bulkhead(TOOL_DATA_AS_OF, workers),
        }
        self.answer_bulkhead = AnswerBulkhead(self._settings.answer_max_concurrency)
        self.graph = self._build()

    @property
    def settings(self) -> AgentSettings:
        return self._settings

    @property
    def composer(self) -> AnswerComposer | None:
        """실제로 쓰는 답변 생성기. 판정 검사 설정이 틀렸고 fail closed면(guard.blocks_answers)
        붙어 있어도 None이다: 검사할 수 없는 초안은 내지 않고 카드만 응답한다."""
        if self._guard is not None and self._guard.blocks_answers:
            return None
        return self._composer

    @property
    def guard(self) -> JudgmentGuard | None:
        return self._guard

    @property
    def resolver(self) -> NoticeResolver | None:
        return self._resolver

    def close(self) -> None:
        """앱 종료 시 스레드 풀을 정리한다 (멈춘 호출은 기다리지 않는다)."""
        for bulkhead in self.bulkheads.values():
            bulkhead.shutdown()

    def _build(self):  # CompiledStateGraph 제네릭 타입이 길어 생략
        g = StateGraph(AskState)
        g.add_node("extract_conditions", self._extract_conditions)
        g.add_node(EVIDENCE, self._evidence_branch)
        g.add_node(COMPETITION, self._competition_branch)
        g.add_node(COMMUTE, self._commute_branch)
        g.add_node("validate", self._validate)
        g.add_node("compose", self._compose)

        g.add_edge(START, "extract_conditions")
        # 조건에 따라 실행할 분기 목록을 돌려준다 → 목록의 노드가 같은 superstep에서 병렬 실행.
        g.add_conditional_edges(
            "extract_conditions", route_branches, [EVIDENCE, COMPETITION, COMMUTE]
        )
        # 각 분기 → validate. 같은 superstep에서 끝난 분기들이므로 validate는 한 번만 실행된다.
        for branch in (EVIDENCE, COMPETITION, COMMUTE):
            g.add_edge(branch, "validate")
        g.add_edge("validate", "compose")
        g.add_edge("compose", END)
        return g.compile()

    async def run(self, question: str, overrides: dict[str, Any] | None = None) -> AskResult:
        """stream()을 끝까지 소비한 결과. 카드 예산 초과는 RequestBudgetExceeded."""
        async with aclosing(self.stream(question, overrides)) as events:
            async for event in events:
                if isinstance(event, DoneEvent):
                    return event.result
        raise RuntimeError("stream ended without a result")  # pragma: no cover - 방어용

    async def stream(
        self, question: str, overrides: dict[str, Any] | None = None
    ) -> AsyncIterator[AskEvent]:
        """이벤트를 준비되는 대로 내보낸다.

        실제 작업은 별도 태스크(_produce)가 하고 여기서는 큐에서 꺼내 넘긴다. 그래서 소비자가
        중간에 멈추면(클라이언트 연결 끊김 → 이 제너레이터가 취소·종료) finally에서 작업 태스크를
        취소한다: 그래프 분기·답변 생성(LLM 스트림 연결)이 함께 멈춘다. 스레드에서 이미 돌고 있는
        도구 호출은 격벽 안에서 끝까지 돈다(Bulkhead 설명).
        """
        queue: asyncio.Queue[Any] = asyncio.Queue()
        producer = asyncio.create_task(self._produce(question, overrides, queue.put_nowait))
        producer.add_done_callback(lambda _t: queue.put_nowait(_END))
        try:
            while (item := await queue.get()) is not _END:
                yield item
            await producer  # 작업 중 예외(RequestBudgetExceeded 등)를 여기서 올린다
        finally:
            if not producer.done():
                producer.cancel()
                with suppress(BaseException):
                    await producer

    async def _produce(
        self,
        question: str,
        overrides: dict[str, Any] | None,
        emit: Callable[[AskEvent], None],
    ) -> None:
        started = time.perf_counter()

        def elapsed() -> float:
            return round((time.perf_counter() - started) * 1000, 1)

        marks: dict[str, float] = {}
        self._prewarm_evidence()
        # 데이터 기준일은 그래프와 동시에 읽는다 → 임계 경로(추출 → 도구)에 더하지 않는다.
        as_of_task = asyncio.create_task(self._load_data_as_of())
        budget_deadline = time.monotonic() + self._settings.request_budget_s
        try:
            async with asyncio.timeout(self._settings.request_budget_s):
                state = await self._stream_cards(
                    question, overrides, emit, marks, elapsed, budget_deadline
                )
                data_as_of, as_of_record = await as_of_task
        except TimeoutError as exc:
            raise RequestBudgetExceeded from exc
        finally:
            if not as_of_task.done():
                as_of_task.cancel()

        cards: list[Card] = state["cards"]
        tools_called = list(state["tools_called"])
        if as_of_record is not None:  # 응답의 도구 목록과 로그가 같은 호출을 보이게 한다
            tools_called.append(as_of_record)
        status = overall_status([c.status for c in cards])
        cards_ms = elapsed()
        emit(CardsDoneEvent(status, data_as_of, cards, tools_called))

        answer: ComposedAnswer | None = None
        answer_ms: float | None = None
        skip = llm_skip_reason()
        if self.composer is not None and skip is not None:
            # 하루 비용 상한 등: LLM 답변·판정 검사 없이 카드만으로 정리한다. 물은 것(근거에 없는
            # 주제·범위 밖 주제·자격 질문·통근)의 첫 줄은 LLM 경로와 같게 with_asked로 싣는다.
            answer_started = time.perf_counter()
            focus = await self._focus_with_window(
                answer_focus(question, state["conditions"], today=data_as_of)
            )
            answer = fallback_answer(with_asked(build_answer_input(cards, data_as_of), focus), skip)
            answer_ms = round((time.perf_counter() - answer_started) * 1000, 1)
            tools_called.append(_record(TOOL_ANSWER, answer_started, ok=False, error_type=skip))
            emit(AnswerFinalEvent(answer))
        elif self.composer is not None:
            answer_started = time.perf_counter()

            def on_delta(text: str) -> None:
                marks.setdefault("first_token_ms", elapsed())
                emit(AnswerDeltaEvent(text))

            focus = await self._focus_with_window(
                answer_focus(question, state["conditions"], today=data_as_of)
            )
            answer, answer_records = await self._compose_answer(cards, data_as_of, on_delta, focus)
            answer_ms = round((time.perf_counter() - answer_started) * 1000, 1)
            tools_called.extend(answer_records)
            emit(AnswerFinalEvent(answer))

        result = AskResult(
            conditions=state["conditions"],
            cards=cards,
            tools_called=tools_called,
            status=status,
            data_as_of=data_as_of,
            answer=answer,
            timings=AskTimings(
                first_card_ms=marks.get("first_card_ms"),
                cards_ms=cards_ms,
                first_token_ms=marks.get("first_token_ms"),
                answer_ms=answer_ms,
                total_ms=elapsed(),
            ),
        )
        emit(DoneEvent(result))

    async def _stream_cards(
        self,
        question: str,
        overrides: dict[str, Any] | None,
        emit: Callable[[AskEvent], None],
        marks: dict[str, float],
        elapsed: Callable[[], float],
        budget_deadline: float,
    ) -> dict[str, Any]:
        """그래프를 updates 모드로 돌리며 조건·카드를 바로 내보낸다.

        LangGraph는 같은 superstep의 병렬 분기라도 끝나는 대로 업데이트를 낸다(실측). 분기가 끝나면
        그 분기만 검증·카드 작성(validate_branch → build_branch_card, compose 노드와 같은 순수
        함수)을 해서 바로 내보낸다. 최종 카드 목록은 compose 노드의 결과를 쓴다.
        """
        conditions: QueryConditions | None = None
        tools_called: list[ToolCallRecord] = []
        cards: list[Card] | None = None
        async for update in self.graph.astream(
            {"question": question, "overrides": overrides, "budget_deadline": budget_deadline},
            stream_mode="updates",
        ):
            for node, delta in update.items():
                if not delta:
                    continue
                tools_called.extend(delta.get("tools_called", []))
                if node == "extract_conditions":
                    conditions = delta["conditions"]
                    emit(ConditionsEvent(conditions))
                elif node in (EVIDENCE, COMPETITION, COMMUTE) and conditions is not None:
                    outcome = validate_branch(node, delta["branches"][node], conditions)
                    marks.setdefault("first_card_ms", elapsed())
                    emit(CardEvent(build_branch_card(node, outcome, conditions)))
                elif node == "compose":
                    cards = delta["cards"]
        if conditions is None or cards is None:  # pragma: no cover - 그래프 구조상 항상 있다
            raise RuntimeError("graph finished without conditions or cards")
        return {"conditions": conditions, "cards": cards, "tools_called": tools_called}

    async def _compose_answer(
        self,
        cards: Sequence[Card],
        data_as_of: date | None,
        on_delta: Callable[[str], None],
        focus: AnswerFocus | None = None,
    ) -> tuple[ComposedAnswer, list[ToolCallRecord]]:
        """답변 생성 단계. 예외를 올리지 않는다(취소만 올린다): 실패는 대체 답변이 되고 카드는
        그대로다. 격벽이 가득 차면 기다리지 않고 대체 답변(overloaded)을 낸다.

        기록: tools_called에 answer_composer(ok = 검증 통과한 LLM 답변인가, error_type = 대체
        사유 코드의 앞부분). 근거가 하나도 없어 LLM을 부르지 않은 경우는 기록하지 않는다.
        LLM 판정 검사를 했으면 그 앞에 judgment_guard(지연, ok = 검사가 결과를 냈는가,
        error_type = 실패 종류)를 남긴다.

        focus가 있고 answer_prompt_trim이 켜져 있으면 LLM에 보낼 근거를 줄인다
        (answer.trim_prompt_sources). 화면 인용 칩과 대체 답변은 전체 근거를 그대로 쓴다.
        """
        composer = self.composer
        assert composer is not None
        answer_input = build_answer_input(cards, data_as_of)
        if focus is not None:
            answer_input = with_asked(answer_input, focus)
        if focus is not None and self._settings.answer_prompt_trim:
            answer_input = trim_prompt_sources(
                answer_input,
                focus,
                competition_notice_limit=self._settings.answer_competition_notice_limit,
            )
        started = time.perf_counter()
        if not answer_input.has_evidence:
            # LLM을 부르지 않는 결정적 답(근거 없음, 범위 밖 주제만 물었으면 서비스 범위 안내):
            # 격벽·기록 없이.
            answer = await compose_answer(
                composer, answer_input, timeout_s=self._settings.answer_timeout_s
            )
            return answer, []
        if not self.answer_bulkhead.try_acquire():
            answer = fallback_answer(answer_input, OVERLOADED)
            return answer, [_record(TOOL_ANSWER, started, ok=False, error_type=OVERLOADED)]
        records: list[ToolCallRecord] = []

        def on_guard(report: GuardReport) -> None:
            records.append(_guard_record(report))

        try:
            answer = await compose_answer(
                composer,
                answer_input,
                timeout_s=self._settings.answer_timeout_s,
                on_delta=on_delta,
                guard=self._guard,
                on_guard=on_guard,
            )
        finally:
            self.answer_bulkhead.release()
        ok = answer.source == "llm"
        error_type = None if ok else (answer.reason or "fallback").split(":", 1)[0]
        records.append(_record(TOOL_ANSWER, started, ok=ok, error_type=error_type))
        return answer, records

    async def _load_data_as_of(self) -> tuple[date | None, ToolCallRecord | None]:
        """DataVersionTool.data_as_of()를 전용 격벽·타임아웃으로 부른다.

        실패·타임아웃·게시본 없음은 모두 None(기준일 미표시)이다. 답변 카드는 막지 않는다.
        datetime이 오면 날짜만 쓰고, 날짜가 아닌 값은 버린다. 도구가 없으면 기록도 없다.
        """
        if self._data_version is None:
            return None, None
        value, record = await call_tool(
            TOOL_DATA_AS_OF,
            self.bulkheads[TOOL_DATA_AS_OF],
            self._data_version.data_as_of,
            timeout_s=self._settings.tool_timeout_s,
        )
        if not record.ok:
            return None, record
        if isinstance(value, datetime):
            return value.date(), record
        return (value if isinstance(value, date) else None), record

    # --- 1. 조건 추출 -------------------------------------------------------

    async def _extract_conditions(self, state: AskState) -> dict[str, Any]:
        question = state["question"]
        # extract_or_raise가 있는 추출기(LLM)는 규칙 기반 대체를 예외로 드러낸다: tools_called에
        # ok=False로 남고, 아래에서 규칙 기반으로 계속 진행한다 (conditions.reporting_extract).
        # LLM 차단(llm_skipped) 중이면 처음부터 규칙 기반 추출기를 쓴다.
        extract = (
            self._fallback_extractor.extract
            if llm_skip_reason() is not None
            else reporting_extract(self._extractor)
        )
        # 단지·공고 이름 해석은 결정적 규칙(LLM 없음)이라 추출과 동시에 돌린다: 추출이 늦거나
        # 규칙 기반으로 떨어져도 이름 해석은 그대로다. 실패·타임아웃이면 이름 해석 없이 진행한다.
        extracting = call_tool(
            TOOL_EXTRACTOR,
            self.bulkheads[TOOL_EXTRACTOR],
            extract,
            question,
            timeout_s=self._settings.extractor_timeout_s,
        )
        if self._resolver is None:
            (conditions, record), resolved = await extracting, None
        else:
            (conditions, record), resolved = await asyncio.gather(
                extracting,
                call_tool(
                    TOOL_RESOLVER,
                    self.bulkheads[TOOL_RESOLVER],
                    self._resolver.resolve,
                    question,
                    timeout_s=self._settings.tool_timeout_s,
                ),
            )
        if not record.ok or conditions is None:  # LLM 타임아웃·오류 → 규칙 기반으로 계속 진행
            conditions = self._fallback_extractor.extract(question)
        records = [record]
        update: dict[str, Any] = {}
        if resolved is not None:
            ref, resolver_record = resolved
            records.append(resolver_record)
            if resolver_record.ok and isinstance(ref, NoticeReference):
                if region_conflicts(ref, conditions):
                    ref = NoticeReference()  # 블록 표기만 맞고 지역이 다르다 → 범위 없이 진행
                update["notice_ref"] = ref
                conditions = replace(conditions, notice_ids=ref.notice_ids)
        conditions = apply_overrides(conditions, state.get("overrides"))
        return {"conditions": conditions, "tools_called": records, **update}

    # --- 2. 병렬 분기 -------------------------------------------------------

    def _prewarm_evidence(self) -> None:
        """요청 시작 알림. 공고 근거 도구에 prewarm()이 있으면 부른다(뒤 스레드로 돌고 바로
        돌아와야 한다). 조건 추출(LLM, 2~4초) 동안 DB를 깨우고 임베딩 연결·인덱스 상위 페이지를
        데운다. 실패해도 요청은 계속한다.

        조건 추출 결과를 기다리지 않고 요청 시작에 부른다: 공고 근거 분기는 route_branches가 모든
        질문에서 고르므로(경쟁률만 묻는 질문 포함) 데운 것이 헛되지 않고, 결과를 기다리면 추출과
        겹치는 시간을 잃는다. 언제 실제로 데울지(차가울 때만, 성공한 데우기 뒤 다시 하지 않음)는
        도구가 정한다(composition.LazyEvidenceTool.prewarm)."""
        prewarm = getattr(self._evidence, "prewarm", None)
        if callable(prewarm):
            with suppress(Exception):
                prewarm()

    def evidence_timeout(self, state: AskState) -> float:
        """공고 근거 분기의 제한 시간. 도구가 차가우면(cold) 남은 요청 예산 안에서 늘린다.

        도구의 선택 속성 cold(bool)를 읽는다. 없거나 거짓이면 tool_timeout_s 그대로다.
        AgentSettings.evidence_cold_timeout_s 설명 참고.
        """
        base = self._settings.tool_timeout_s
        deadline = state.get("budget_deadline")
        if deadline is None or not getattr(self._evidence, "cold", False):
            return base
        remaining = deadline - time.monotonic() - self._settings.budget_margin_s
        return max(base, min(self._settings.evidence_cold_timeout_s, remaining))

    async def _focus_with_window(self, focus: AnswerFocus) -> AnswerFocus:
        """질문이 조회 기간을 말했으면(asked_period) 게시 공고의 공고일 범위를 붙인다. 기간을 묻지
        않은 질문은 해석기를 부르지 않는다. 범위를 모르면 데이터 기준일 기준으로 본다
        (answer.period_gap)."""
        if focus.asked_period is None:
            return focus
        return replace(focus, data_window=await self._indexed_window())

    async def _indexed_window(self) -> tuple[date, date] | None:
        """게시 공고의 공고일 범위 (이름 해석기의 선택 메서드 indexed_window(), prewarm처럼).

        domain.NoticeResolver 계약은 바꾸지 않는다: 메서드가 없거나, 실패·시간 초과이거나, 날짜 두
        개(앞 ≤ 뒤)가 아니면 None이고 안내는 기간 없이 쓴다. 해석기 목록 캐시를 읽으므로 보통 바로
        돌아온다(캐시가 만료됐으면 게시 여부를 다시 읽는다).
        """
        get = getattr(self._resolver, "indexed_window", None)
        if not callable(get):
            return None
        try:
            window = await asyncio.wait_for(
                asyncio.to_thread(get), timeout=self._settings.tool_timeout_s
            )
        except Exception:  # 기간을 모르면 기간 없이 안내한다
            return None
        if (
            isinstance(window, tuple)
            and len(window) == 2
            and all(isinstance(d, date) for d in window)
            and window[0] <= window[1]
        ):
            return window[0], window[1]
        return None

    async def _evidence_branch(self, state: AskState) -> dict[str, Any]:
        conditions = state["conditions"]
        ref = state.get("notice_ref")
        if ref is not None and ref.status is NoticeReferenceStatus.NOT_INDEXED:
            # 질문한 단지 공고가 서비스 데이터에 없다 → 다른 공고 문구로 대신 답하지 않는다.
            # 게시 공고의 공고일 범위를 알면 왜 없는지(수집 기간 밖·미게시)를 함께 밝힌다.
            outcome = BranchOutcome(
                CardStatus.EMPTY,
                {"general": [], "income_proof": []},
                error_type=NOTICE_NOT_INDEXED,
                message=not_indexed_message(ref.candidates, await self._indexed_window()),
            )
            return {"branches": {EVIDENCE: outcome}}
        if ref is not None and ref.status is NoticeReferenceStatus.AMBIGUOUS:
            outcome = BranchOutcome(
                CardStatus.NEEDS_INFO,
                {"general": [], "income_proof": []},
                error_type=NOTICE_AMBIGUOUS,
                message=ambiguous_message(ref.candidates),
            )
            return {"branches": {EVIDENCE: outcome}}
        question = state.get("question") or ""
        if notice_list_mode(question, conditions, ref):
            # 지역 공고 목록을 넓게 물었다: 그 지역의 게시 공고 목록 + 공고별 원문 일정 표. 목록을
            # 읽지 못하거나 0건이면 아래 예전 흐름(일반 근거 검색)으로 간다.
            listed = await self._list_notices(conditions)
            if listed is not None:
                return await self._list_branch(state, conditions, *listed)

        k = self._settings.evidence_k
        timeout = self.evidence_timeout(state)
        bulkhead = self.bulkheads[EVIDENCE]

        def search(tool: str, query: str, scoped: QueryConditions, top_k: int) -> Any:
            return call_tool(
                tool,
                bulkhead,
                self._evidence.search,
                query,
                scoped,
                top_k,
                timeout_s=timeout,
            )

        scoped_notices = conditions.notice_ids
        situations = conditions.household_situations
        # 자격·당첨 여부 질문이면 그 공급 유형의 신청 자격 조항을 따로 찾는다(판정 대신 확인 항목).
        eligibility = asks_eligibility(question, household=bool(situations))
        qualification = qualification_query_terms(tuple(conditions.supply_types), situations)
        # 소득 산정·증빙은 소득과 관련된 가구 사정(육아휴직·맞벌이·월 소득 등)이 있을 때만 찾는다.
        # 나이·거주·혼인 같은 사정은 그 사정이 가리키는 공고 항목(자격 근거)에서 확인한다.
        income_needed = any(is_income_situation(x) for x in situations) or (
            bool(situations) and not eligibility
        )
        income_asked = asks_income(question, conditions)
        # 소득 금액표: 공고를 정했으면 그 공고의 표를 읽는다. 정하지 않았으면 예시 공고의 표를 싣지
        # 않고(공고마다 비율·금액·기준 연도가 다르다) 공고를 알려 달라는 다음 할 일만 남긴다.
        # 소득과 상관없는 가구 사정(자녀 수·거주 등)만 있는 질문에는 읽지 않는다(물은 것만 답한다).
        income_table = bool(scoped_notices) and income_asked
        extra_to_confirm: list[str] = []
        if not scoped_notices and (income_asked or eligibility):
            extra_to_confirm.append(INCOME_TABLE_NEXT_STEP)
        kinds: list[str] = []
        if scoped_notices:
            # 질문한 공고 안에서 질문 글(단지 이름을 뺀 것)로 찾는다. 공고가 여럿이면 공고마다
            # 따로 순위를 매겨(per_notice) 한 공고가 근거를 독차지하지 않게 한다. 자격 조항·소득·
            # 증빙·정정 안내 박스까지 도구 호출 한 번(search_evidence_batch): 임베딩 요청 한 번,
            # DB 연결 하나. 공고마다 따로 부르면 공고 4개 + 소득·증빙이면 연결 5개·임베딩 5번이라
            # 서빙 풀(PG_POOL_MAX_SIZE 4)을 혼자 넘겼다.
            per_notice_k = scoped_k(k, len(scoped_notices))
            queries = [
                EvidenceQuery(
                    scoped_query(ref, conditions), conditions, per_notice_k, per_notice=True
                )
            ]
            kinds.append("general")
            if eligibility:
                queries.append(
                    EvidenceQuery(qualification, conditions, per_notice_k, per_notice=True)
                )
                kinds.append("qualification")
            if income_needed:
                queries.append(EvidenceQuery(income_proof_query(conditions), conditions, k))
                kinds.append("income_proof")
            if income_table:
                # 순위 검색이 아니다(임베딩 없음): 표 청크를 조건으로 읽고 아래에서 고른다.
                queries.append(
                    EvidenceQuery("", conditions, INCOME_TABLE_CANDIDATES, income_table=True)
                )
                kinds.append("income_table")
            if wants_correction_text(question):
                # 정정 내용 자체를 물었다 → 그 공고의 정정 안내 박스(변경전·변경후)를 함께 싣는다.
                queries.append(EvidenceQuery("", conditions, CORRECTION_BOX_K, correction_box=True))
                kinds.append("correction_box")
            value, record = await call_tool(
                TOOL_EVIDENCE,
                bulkhead,
                search_evidence_batch,
                self._evidence,
                queries,
                timeout_s=timeout,
            )
            if record.ok:
                results = [(hits, record) for hits in value]
            else:  # 값은 None 또는 ToolNeedsInfo (되묻기는 한 번만 센다)
                results = [(value, record)] + [(None, record)] * (len(queries) - 1)
            records = [record]
        else:
            query = general_query(conditions)
            if eligibility:
                query = f"{query} {qualification}"
            calls = [search(TOOL_EVIDENCE, query, conditions, k)]
            kinds.append("general")
            if income_needed:
                calls.append(
                    search(TOOL_EVIDENCE_INCOME, income_proof_query(conditions), conditions, k)
                )
                kinds.append("income_proof")
            results = list(await asyncio.gather(*calls))
            records = [r for _, r in results]

        # 실패한 호출의 값(None 또는 ToolNeedsInfo)은 근거로 쓰지 않는다.
        found: dict[str, list[Citation]] = {
            "general": [],
            "income_proof": [],
            "qualification": [],
            "correction_box": [],
            "income_table": [],
        }
        for kind, (value, r) in zip(kinds, results, strict=True):
            if r.ok:
                found[kind].extend(value or [])
        if found["income_table"]:
            candidates = found["income_table"]
            dual_income = any(
                situation_label(x) == DUAL_INCOME_LABEL or _DUAL_INCOME_ROW.search(x) is not None
                for x in situations
            )
            found["income_table"] = select_income_table_chunks(
                candidates, tuple(conditions.supply_types), dual_income=dual_income
            )
            extra_to_confirm.extend(
                income_table_notes(
                    candidates, found["income_table"], tuple(conditions.supply_types)
                )
            )
        names = (
            {c.notice_id: c.name for c in ref.candidates}
            if ref is not None and scoped_notices
            else {}
        )
        payload: dict[str, Any] = {**found, "names": names, "to_confirm": extra_to_confirm}
        failed = [r for r in records if not r.ok]
        scope_note = scoped_message(ref.candidates) if ref is not None and scoped_notices else None

        if any(found.values()):
            message = scope_note
            if failed:
                partial = "일부 근거 검색이 실패해 확인된 근거만 표시합니다."
                message = f"{message} {partial}" if message else partial
            outcome = BranchOutcome(CardStatus.OK, payload, message=message)
        elif needs_info := [v for v, _ in results if isinstance(v, ToolNeedsInfo)]:
            outcome = BranchOutcome(
                CardStatus.NEEDS_INFO,
                payload,
                error_type=NEEDS_INFO_ERROR,
                message=needs_info[0].user_message,
            )
        elif failed:
            # 근거가 하나도 없는데 실패한 호출이 있으면 '결과 없음'이라고 단정할 수 없다.
            # (예: 일반 검색은 0건, 소득·증빙 검색은 타임아웃) → 일시적 실패로 둔다.
            outcome = BranchOutcome(
                CardStatus.TEMPORARY_FAILURE,
                payload,
                error_type=failed[0].error_type,
                message="공고 근거를 일시적으로 조회하지 못했습니다.",
            )
        else:  # 모든 호출이 성공했고 모두 0건일 때만 결과 없음
            message = "조건에 맞는 공고 근거가 없습니다."
            if scope_note:
                message = f"{scope_note} 원문에서 관련 문구를 찾지 못했습니다."
            outcome = BranchOutcome(CardStatus.EMPTY, payload, message=message)
        return {"branches": {EVIDENCE: outcome}, "tools_called": records}

    async def _list_notices(
        self, conditions: QueryConditions
    ) -> tuple[tuple[NoticeCandidate, ...], int, tuple[date, date] | None] | None:
        """지역 공고 목록 (이름 해석기의 선택 메서드 list_published(region, limit)).

        domain.NoticeResolver 계약은 바꾸지 않는다. 지역은 시도 키(competition_region)이고 지역이
        없으면 전국이다. 시도 표에 없는 지역('조치원' 같은 모르는 지역), 메서드 없음, 실패·시간
        초과, 0건, 형식이 틀린 값이면 None(예전 흐름). 돌려주는 값: (최근 공고 먼저 상한개, 총 건수,
        게시 공고의 공고일 범위).
        """
        get = getattr(self._resolver, "list_published", None)
        if not callable(get):
            return None
        region = competition_region(conditions.region) if conditions.region else None
        if region is not None and region not in PROVINCE_KEYS:
            return None
        started = time.perf_counter()
        # 목록을 모르면 예전처럼 답한다. 실패는 종류만 기록한다(질문 원문·예외 메시지 없음):
        # 운영 DB가 느려 목록 모드가 꺼지는 일을 로그로 알 수 있게.
        try:
            value = await asyncio.wait_for(
                asyncio.to_thread(get, region, MAX_LIST), timeout=self._settings.tool_timeout_s
            )
        except TimeoutError:
            _record(TOOL_NOTICE_LIST, started, ok=False, error_type="timeout")
            return None
        except Exception as exc:
            _record(TOOL_NOTICE_LIST, started, ok=False, error_type=type(exc).__name__)
            return None
        shown, total = value if isinstance(value, tuple) and len(value) == 2 else (None, None)
        if (
            not isinstance(shown, tuple)
            or not all(isinstance(c, NoticeCandidate) for c in shown)
            or not isinstance(total, int)
            or total < len(shown)
        ):
            _record(TOOL_NOTICE_LIST, started, ok=False, error_type=INVALID_LIST_RESULT)
            return None
        if not shown:  # 0건: 예전 흐름 (실패가 아니다)
            return None
        return shown, total, await self._indexed_window()

    async def _list_branch(
        self,
        state: AskState,
        conditions: QueryConditions,
        shown: tuple[NoticeCandidate, ...],
        total: int,
        window: tuple[date, date] | None,
    ) -> dict[str, Any]:
        """목록 질문의 공고 근거 분기: 목록 공고마다 가장 앞쪽 일정 표 청크 하나를 읽는다
        (EvidenceQuery.schedule, 임베딩 없음, 도구 호출 한 번). 일정 읽기가 실패해도 목록은 싣는다
        (카드 OK, 실패 안내). 일반 근거 검색(신청 자격 조항)은 하지 않는다."""
        ids = tuple(c.notice_id for c in shown)
        query = EvidenceQuery(
            "", replace(conditions, notice_ids=ids), SCHEDULE_PER_NOTICE, schedule=True
        )
        value, record = await call_tool(
            TOOL_EVIDENCE,
            self.bulkheads[EVIDENCE],
            search_evidence_batch,
            self._evidence,
            [query],
            timeout_s=self.evidence_timeout(state),
        )
        schedule = list(value[0]) if record.ok and value else []
        region = competition_region(conditions.region) if conditions.region else None
        requested = conditions.region if region is not None and is_city(conditions.region) else None
        payload: dict[str, Any] = {
            **{kind: [] for kind in _EVIDENCE_KINDS},
            "schedule": schedule,
            "names": {c.notice_id: c.name for c in shown},
            "to_confirm": [],
            "listed": list(shown),
            "listed_total": total,
            "listed_summary": notice_list_summary(
                region or "전국", total, len(shown), window, requested
            ),
        }
        message = None if record.ok else LIST_SCHEDULE_FAILED
        outcome = BranchOutcome(CardStatus.OK, payload, message=message)
        return {"branches": {EVIDENCE: outcome}, "tools_called": [record]}

    async def _competition_branch(self, state: AskState) -> dict[str, Any]:
        conditions = state["conditions"]
        result, record = await call_tool(
            TOOL_COMPETITION,
            self.bulkheads[COMPETITION],
            self._competition.compare,
            conditions,
            timeout_s=self._settings.tool_timeout_s,
        )
        if isinstance(result, ToolNeedsInfo):
            outcome = BranchOutcome(
                CardStatus.NEEDS_INFO,
                error_type=record.error_type,
                message=result.user_message,
            )
        elif not record.ok:
            outcome = BranchOutcome(
                CardStatus.TEMPORARY_FAILURE,
                error_type=record.error_type,
                message="경쟁률 자료를 일시적으로 조회하지 못했습니다.",
            )
        elif result is None or not has_comparable_notices(result):
            outcome = BranchOutcome(
                CardStatus.EMPTY, result, message="비교 가능한 공고가 없습니다."
            )
        else:
            outcome = BranchOutcome(CardStatus.OK, result)
        return {"branches": {COMPETITION: outcome}, "tools_called": [record]}

    async def _commute_branch(self, state: AskState) -> dict[str, Any]:
        conditions = state["conditions"]
        if not conditions.commute_destination:
            # 통근을 요청했을 때만 이 분기에 온다 → 통근지만 되묻고 도구는 부르지 않는다.
            outcome = BranchOutcome(
                CardStatus.NEEDS_INFO,
                message="통근 경로를 찾으려면 직장 등 통근지를 알려 주세요.",
            )
            return {"branches": {COMMUTE: outcome}}

        result, record = await call_tool(
            TOOL_COMMUTE,
            self.bulkheads[COMMUTE],
            self._commute.recommend,
            conditions,
            timeout_s=self._settings.tool_timeout_s,
        )
        if isinstance(result, ToolNeedsInfo):
            outcome = BranchOutcome(
                CardStatus.NEEDS_INFO,
                error_type=record.error_type,
                message=result.user_message,
            )
        elif not record.ok:
            outcome = BranchOutcome(
                CardStatus.TEMPORARY_FAILURE,
                error_type=record.error_type,
                message="통근 경로를 일시적으로 조회하지 못했습니다. 다른 카드는 정상입니다.",
            )
        elif result is None or not result.options:
            outcome = BranchOutcome(
                CardStatus.EMPTY, result, message="직행 가능한 후보가 없습니다."
            )
        else:
            outcome = BranchOutcome(CardStatus.OK, result)
        return {"branches": {COMMUTE: outcome}, "tools_called": [record]}

    # --- 3. 검증 -----------------------------------------------------------

    async def _validate(self, state: AskState) -> dict[str, Any]:
        conditions = state["conditions"]
        validated = {
            name: validate_branch(name, outcome, conditions)
            for name, outcome in state.get("branches", {}).items()
        }
        return {"validated": validated}

    # --- 4. 카드 작성 --------------------------------------------------------

    async def _compose(self, state: AskState) -> dict[str, Any]:
        conditions = state["conditions"]
        validated = state.get("validated", {})
        # 공고 근거 카드는 항상 첫째. 나머지는 요청한 분기만 이 순서로.
        cards: list[Card] = [build_branch_card(EVIDENCE, validated[EVIDENCE], conditions)]
        for name in (COMPETITION, COMMUTE):
            if name in validated:
                cards.append(build_branch_card(name, validated[name], conditions))
        return {"cards": cards}


def validate_branch(
    name: str, outcome: BranchOutcome, conditions: QueryConditions
) -> BranchOutcome:
    """분기 하나의 결과를 검증한다. 실패·빈 결과·추가 정보 필요는 그대로 통과."""
    if outcome.status is not CardStatus.OK:
        return outcome
    if name == EVIDENCE:
        return _validate_evidence(outcome)
    if name == COMPETITION:
        return _validate_competition(outcome, conditions)
    if name == COMMUTE:
        return _validate_commute(outcome)
    return outcome


def build_branch_card(name: str, outcome: BranchOutcome, conditions: QueryConditions) -> Card:
    """검증된 분기 결과 → 카드 (만들다 실패하면 그 카드만 검증 실패 카드)."""
    if name == EVIDENCE:
        return _safe_card(NoticeChecklistCard, lambda: build_checklist_card(outcome, conditions))
    if name == COMPETITION:
        return _safe_card(CompetitionCard, lambda: build_competition_card(outcome))
    if name == COMMUTE:
        return _safe_card(CommuteCard, lambda: build_commute_card(outcome, conditions))
    raise ValueError(f"unknown branch: {name}")


CARD_BUILD_ERROR_MESSAGE = "결과 형식을 확인할 수 없어 표시하지 않습니다."


def _safe_card[C: (NoticeChecklistCard, CompetitionCard, CommuteCard)](
    card_type: type[C], build: Callable[[], C]
) -> C:
    """카드 하나를 만들다 실패하면(도구가 카드 모델 형식에 맞지 않는 값을 준 경우)
    그 카드만 검증 실패로 바꾼다. 부분 실패 원칙: 한 카드 때문에 요청 전체가 500이 되지 않는다.
    값은 싣지 않는다(검증하지 못한 숫자를 보여 주지 않음).
    """
    try:
        return build()
    except Exception:
        return card_type(
            status=CardStatus.TEMPORARY_FAILURE,
            error_type="validation_error",
            message=CARD_BUILD_ERROR_MESSAGE,
        )


async def route_branches(state: AskState) -> list[str]:
    """필요한 분기만 고른다. 공고 근거는 항상 실행.

    async로 둔다: 동기 함수면 LangGraph가 이벤트 루프의 기본 스레드 풀에서 돌리는데,
    그 풀이 다른 이유로 막히면 라우팅조차 못 해 요청 전체가 멈춘다.
    """
    conditions = state["conditions"]
    branches = [EVIDENCE]
    if conditions.wants_competition:
        branches.append(COMPETITION)
    if conditions.wants_commute:
        branches.append(COMMUTE)
    return branches


def overall_status(statuses: Sequence[CardStatus]) -> ResponseStatus:
    if statuses and all(s is CardStatus.TEMPORARY_FAILURE for s in statuses):
        return "failed"
    if any(s in (CardStatus.TEMPORARY_FAILURE, CardStatus.NEEDS_INFO) for s in statuses):
        return "partial"
    return "ok"


# ---------------------------------------------------------------------------
# 검색 질의 문자열
# ---------------------------------------------------------------------------


def _scope(conditions: QueryConditions) -> str:
    parts = [conditions.region or "", " ".join(conditions.supply_types)]
    return " ".join(p for p in parts if p).strip()


def general_query(conditions: QueryConditions) -> str:
    return f"{_scope(conditions)} 신청 자격 확인 사항".strip()


def notice_list_mode(
    question: str, conditions: QueryConditions, ref: NoticeReference | None
) -> bool:
    """지역의 공고(단지) 목록·일정을 넓게 물은 질문인가 ('세종 청약 일정 알려줘', '요즘 세종에서
    분양하는 아파트 뭐 있어?'). 참이면 공고 근거 분기가 신청 자격 조항 대신 지역 공고 목록과
    공고별 원문 일정 표를 싣는다.

    질문 꼴(conditions.asks_notice_list)이고 다음이 모두 아닐 때만이다(목록이 답하지 못하는 것을
    함께 물었으면 예전 흐름):
    - 공고를 정했거나(이름 해석 RESOLVED·NOT_INDEXED·AMBIGUOUS, notice_ids) 이름 조각·블록 표기가
      맞은 질문(name_hint: '부산 에코델타시티 청약 일정')
    - 공급 유형('신혼부부 특공 있는 세종 아파트': 목록이 유형을 걸러 주지 못한다), 가구 사정
    - 경쟁률·통근(통근지·통근·경로 낱말·'30분 안에')·유사 지역·지역 비교, 자격·당첨 여부, 정정
      내용, 공고 조항(서류·신청 방법·당첨자 선정: asks_notice_details), 본인이 신청할 수 있는
      공고('내가 신청할 수 있는 세종 아파트', asks_self_application)
    - 공고가 흔히 다루지 않는 주제(향후 분양 계획·범위 밖 주제)
    - 일정 말고 다른 공고 사실 주제(분양가·세대수 …), 질문 글의 기간('2027년', '작년', '이번 달')
    - 목록이 걸러 주지 못하는 조건: 주택형·주택 크기('84타입'), 주택 유형('임대'·'행복주택'·
      '공공분양'·'민간'), 둘 이상의 시도('세종이랑 대전')
    질문 원문은 이 판단에만 쓰고 어디에도 싣지 않는다.
    """
    if not asks_notice_list(question):
        return False
    if ref is not None and (ref.status is not NoticeReferenceStatus.NONE or ref.name_hint):
        return False
    if (
        conditions.notice_ids
        or conditions.supply_types
        or conditions.household_situations
        or conditions.wants_competition
        or conditions.wants_commute
        or conditions.wants_similar_regions
        or conditions.compare_regions
    ):
        return False
    if conditions.commute_destination or mentions_commute(question):
        return False
    if (
        asks_eligibility(question)
        or asks_self_application(question)
        or wants_correction_text(question)
        or asks_notice_details(question)
    ):
        return False
    if asked_gap_topics(question) or set(asked_topics(question)) - LIST_TOPICS:
        return False
    # 목록은 시도·게시 여부로만 고른다: 주택형·주택 크기, 임대·공공/민간 같은 주택 유형, 상대
    # 기간('이번 달'), 둘 이상의 시도('세종이랑 대전')를 말했으면 목록이 그 조건을 지키지 못한다.
    if (
        asked_housing_types(question)
        or asks_unlisted_filter(question)
        or len(mentioned_provinces(question)) > 1
    ):
        return False
    # 기간을 말했으면(연도·상대 기간) 목록이 그 기간으로 걸러 주지 못한다: 기간 안내(규칙 14) 등
    # 예전 흐름. 기준일은 기간이 있는지만 보므로 오늘 날짜로 충분하다.
    return find_period(question, date.today()) == (None, None)


def asks_income(question: str, conditions: QueryConditions) -> bool:
    """소득을 물었거나 말했는가: 소득 사정(맞벌이·월 소득·육아휴직 …)이나 소득 기준 주제."""
    return any(is_income_situation(x) for x in conditions.household_situations) or (
        INCOME_TOPIC in asked_topics(question)
    )


# 맞벌이 사정의 라벨 (conditions.HOUSEHOLD_PATTERNS)과 표의 맞벌이 행 표기
DUAL_INCOME_LABEL = "맞벌이"
_DUAL_INCOME_ROW = re.compile(
    r"본인\s*및\s*배우자가?\s*모두\s*소득|부부\s*모두\s*소득|맞벌이|배우자[^|/\n]{0,6}소득이\s*있는"
)
_NAME_GAPS = re.compile(r"[\sㆍ·]+")


def _compact(text: str) -> str:
    return _NAME_GAPS.sub("", text)


def supply_type_stem(name: str) -> str:
    """공급 유형 표준명에서 표 본문에 적히는 줄기 ('신혼부부 특별공급' → '신혼부부').

    공백·가운뎃점을 없앤 꼴이다. 표는 '신혼 부부', '생애 최초', '노부모 부양'처럼 띄어 쓴다.
    """
    stem = _compact(name).replace("특별공급", "")
    stem = re.sub(r"[12]순위$", "", stem)
    return stem or _compact(name)


def income_table_body(quote: str) -> str:
    """표 청크 인용에서 제목 줄을 뺀 본문 ('열:' 줄부터). 제목('■ 다자녀ㆍ신혼부부ㆍ생애최초 …
    소득기준')은 여러 공급 유형 이름을 함께 적어 공급 유형 고르기를 흐린다."""
    lines = quote.split("\n")
    for n, line in enumerate(lines):
        if line.lstrip().startswith("열:"):
            return "\n".join(lines[n:])
    return "\n".join(lines[1:])


def names_supply_type(c: Citation, stems: Sequence[str]) -> bool:
    """표 청크 본문(제목 줄 빼고)에 물은 공급 유형 이름(줄기)이 있는가."""
    body = _compact(income_table_body(c.quote))
    return any(stem in body for stem in stems)


def select_income_table_chunks(
    citations: Sequence[Citation],
    supply_types: Sequence[str],
    *,
    dual_income: bool,
    limit: int = INCOME_TABLE_PER_NOTICE,
) -> list[Citation]:
    """소득 금액표 후보 청크(EvidenceQuery.income_table)에서 공고마다 limit개를 고른다 (결정적).

    순서: ① 물은 공급 유형 이름이 표 본문에 있는 청크 → ② 맞벌이 사정이면 맞벌이 행('본인 및
    배우자가 모두 소득이 있는 경우', '부부 모두 소득')이 있는 청크 → ③ 쪽·원래 순서. 공급 유형
    이름이 같은 급이면 그 순서의 1순위 청크와 같은 표(item_no)의 청크를 맞벌이 행보다 먼저 채운다
    (1순위는 A표, 2순위는 B표의 맞벌이 행처럼 이름 없는 다른 표 조각을 섞지 않는다). 청크 전체를
    원문 그대로 싣는다(행 단위로 자르지 않는다: 병합 셀 때문에 떨어진 행 조각이 있다).
    결과는 공고 순서(처음 나온 순서), 공고 안에서는 고른 순서다.
    """
    stems = [supply_type_stem(name) for name in supply_types]
    by_notice: dict[str, list[tuple[int, Citation]]] = {}
    for n, c in enumerate(citations):
        by_notice.setdefault(c.notice_id, []).append((n, c))

    def rank(entry: tuple[int, Citation]) -> tuple[bool, bool, int, int]:
        n, c = entry
        named = names_supply_type(c, stems)
        dual = dual_income and _DUAL_INCOME_ROW.search(c.quote) is not None
        return (not named, not dual, c.page, n)

    picked: list[Citation] = []
    for entries in by_notice.values():
        first_table = min(entries, key=rank)[1].item_no
        keyed = []
        for entry in entries:
            unnamed, not_dual, page, n = rank(entry)
            keyed.append(((unnamed, entry[1].item_no != first_table, not_dual, page, n), entry[1]))
        picked.extend(c for _, c in sorted(keyed, key=lambda k: k[0])[:limit])
    return picked


MAX_LISTED_TABLES = 4


def income_table_notes(
    candidates: Sequence[Citation], selected: Sequence[Citation], supply_types: Sequence[str]
) -> list[str]:
    """공고에 소득 금액표가 여러 곳 있는데 고른 청크가 물은 공급 유형의 표라고 본문으로 확인되지
    않으면, 표 위치를 알려 공급 유형에 맞는 표인지 원문에서 확인하라는 줄 (카드 to_confirm).

    표 제목에 공급 유형이 없는 공고(예: '4 특별공급 > ■ 소득기준')는 어느 표가 어느 공급 유형의
    것인지 데이터로 정할 수 없다. 그때 고른 표를 그 공급 유형의 표라고 단정하지 않게 한다.
    """
    stems = [supply_type_stem(name) for name in supply_types]
    notes: list[str] = []
    for notice_id in dict.fromkeys(c.notice_id for c in candidates):
        tables: dict[str, int] = {}
        for c in candidates:
            if c.notice_id == notice_id:
                tables.setdefault(c.item_no, c.page)
        if len(tables) < 2:
            continue
        chosen = [c for c in selected if c.notice_id == notice_id]
        if stems and chosen and all(names_supply_type(c, stems) for c in chosen):
            continue
        listed = [f"{page}쪽 {item}" for item, page in list(tables.items())[:MAX_LISTED_TABLES]]
        more = len(tables) - len(listed)
        where = ", ".join(listed) + (f" 외 {more}곳" if more else "")
        notes.append(
            f"공고 {notice_id}에는 가구원수별 소득 기준표가 여러 곳({where}) 있습니다. "
            "신청할 공급 유형의 표인지 원문에서 확인하세요."
        )
    return notes


def income_proof_query(conditions: QueryConditions) -> str:
    """소득 산정·증빙 검색 질의. 가구 사정은 라벨로만 쓴다('맞벌이 월 600만원' → '맞벌이'):
    사용자 금액을 외부 임베딩 API·키워드 검색에 보내지 않는다(금액은 검색에도 도움이 안 된다)."""
    situations = " ".join(situation_labels(conditions.household_situations))
    return f"{_scope(conditions)} {situations} 소득 산정 증빙 서류".strip()


# 질문 글의 금액('월 600만원', '5억 2천만원', '1,200원'). 공고 안 검색 질의에서 뺀다(scoped_query).
_USER_AMOUNT = re.compile(
    r"(?<![\dA-Za-z.,])\d[\d,]*(?:\.\d+)?\s*"
    r"(?:(?:억|천\s*만|백\s*만|만)\s*(?:\d[\d,]*\s*(?:천\s*)?만?\s*)?원?|원)"
)


# 단위 없이 말한 소득('월 600 벌어요', '연봉 7000')과 한글 숫자 금액('월 오백만원', '연봉 칠천').
# '6월 15일'의 '월 15'는 앞에 숫자가 붙어 있어 지우지 않는다. 한글 숫자는 단위(십·백·천·만·억)로
# 끝나야 해서 '월 이상'은 남는다.
_BARE_INCOME = re.compile(
    r"(?<![\d.])(?:월|연봉|연\s*소득)\s*(?:소득\s*)?(?:은|이|약)?\s*"
    r"(?:\d[\d,]*(?![\d,]*\s*(?:일|%|년|월|명|인|쪽|㎡|평|세|개|살|시|분|번))"
    r"|[일이삼사오육칠팔구]*[십백천만억][십백천만억일이삼사오육칠팔구]*\s*원?)"
)


def without_amounts(text: str) -> str:
    """금액을 지운 글 (공백 정리). 사용자 소득·자산 금액을 검색 질의로 내보내지 않는다."""
    return " ".join(_BARE_INCOME.sub(" ", _USER_AMOUNT.sub(" ", text)).split())


# ---------------------------------------------------------------------------
# 질문한 공고 (이름 해석 결과) 안내 문구
# ---------------------------------------------------------------------------


def scoped_k(k: int, notices: int) -> int:
    """질문한 공고 안 검색에서 공고 하나당 찾을 근거 수. 공고 하나면 max(k, SCOPED_SINGLE_K),
    여럿이면 합이 SCOPED_TOTAL_K 안팎이 되게 나눈다(공고당 최소 2)."""
    if notices <= 1:
        return max(k, SCOPED_SINGLE_K)
    return max(2, -(-SCOPED_TOTAL_K // notices))


def scoped_query(ref: NoticeReference | None, conditions: QueryConditions) -> str:
    """질문한 공고 안 검색 질의: 질문 글에서 단지 이름을 뺀 것 + 물은 주제의 원문 낱말.

    이름은 공고 ID 필터가 이미 맡으므로 질의에서 빼 순위를 흐리지 않게 한다. 주제 낱말
    (conditions.TOPIC_SEARCH_TERMS)은 질문 말투와 원문 표기가 다른 것을 메운다. 질문 글이
    비면(이름만 물음) 조건으로 만든 일반 질의를 쓴다. 질문 글의 금액('월 600만원')은 지운다.
    """
    # 금액은 지운다: 사용자 소득·자산 금액을 외부 임베딩 API·키워드 검색에 보내지 않는다.
    text = without_amounts(ref.search_text if ref is not None else "")
    if not text:
        return general_query(conditions)
    # 물은 표 행의 라벨 낱말(asked_term_search_terms)도 더한다. 주제 낱말과 겹치면 한 번만.
    words = f"{topic_search_terms(asked_topics(text))} {asked_term_search_terms(text)}".split()
    terms = " ".join(dict.fromkeys(words))
    return f"{text} {terms}" if terms else text


def region_conflicts(ref: NoticeReference, conditions: QueryConditions) -> bool:
    """이름 없이 블록 표기('L6')만으로 정한 공고가 조건 추출의 지역(시도)과 어긋나는가.

    이름 해석은 질문에 지역 표기가 있으면 이미 그 지역 공고만 남기지만, 표에 없는 지역 표기
    ('해운대')는 조건 추출(LLM)만 알아본다. 이름으로 정한 공고는 검사하지 않는다: 이름이
    강한 근거이고, 질문의 지역은 거주지('대전 사는데 …')일 때가 많다.
    """
    if ref.status is not NoticeReferenceStatus.RESOLVED or ref.matched_by != MATCHED_BY_BLOCK:
        return False
    province = competition_region(conditions.region)
    if province not in PROVINCE_KEYS:
        return False
    return all(c.region != province for c in ref.candidates)


def _labels(candidates: Sequence[NoticeCandidate]) -> str:
    return ", ".join(candidate_label(c) for c in candidates)


def scoped_message(candidates: Sequence[NoticeCandidate]) -> str:
    """질문한 공고 안에서 찾은 근거라는 안내 (카드 message, 답변 LLM이 직접 답할 신호)."""
    return f"{SCOPED_MESSAGE_PREFIX} {_labels(candidates)}."


def not_indexed_message(
    candidates: Sequence[NoticeCandidate], window: tuple[date, date] | None = None
) -> str:
    """질문한 단지 공고가 게시본에 없을 때. 다른 공고 문구로 대신 답하지 않는다고 밝힌다.

    window: 게시 공고의 공고일 범위(이름 해석기의 indexed_window). 있으면 후보 공고일과 견주어
    왜 없는지(기간 앞·기간 안 미게시·기간 뒤)를 밝힌다(answer.not_indexed_fact).
    """
    dates = [c.notice_date for c in candidates]
    return answer_not_indexed_message(_labels(candidates), window, dates)


def ambiguous_message(candidates: Sequence[NoticeCandidate]) -> str:
    """이름에 맞는 공고가 여럿일 때 (또는 없는 블록을 물었을 때) 되묻는 문구."""
    if not candidates:
        return (
            "질문하신 단지·블록의 공고를 이 서비스 데이터에서 찾지 못했습니다. "
            "단지 이름과 블록을 확인해 다시 알려 주세요."
        )
    if len(candidates) == 1:
        return (
            "질문하신 이름(또는 블록)과 정확히 맞는 공고를 하나로 정하지 못했습니다. 이 서비스 "
            f"데이터에서 비슷한 이름의 공고는 {_labels(candidates)}입니다. 이 공고를 물으신 거면 "
            "단지 이름(블록·단지 번호 포함)을 그대로 알려 주세요."
        )
    return (
        "질문하신 이름에 맞는 공고가 여러 개라 하나로 정할 수 없습니다. 이 서비스 데이터에 "
        f"있는 공고: {_labels(candidates)}. 어느 단지인지 이름(블록·단지 번호 포함)을 알려 주세요."
    )


# ---------------------------------------------------------------------------
# 분기별 검증
# ---------------------------------------------------------------------------


def is_valid_box_citation(c: Citation) -> bool:
    """정정 안내 박스 청크(EvidenceQuery.correction_box)의 인용 검사.

    박스 구역(변경전·변경후·섞인 내용)이어야 하고, 구역 말고는 is_valid_citation과 같다. 변경전·
    섞인 내용은 현재 문구가 아니므로 카드·답변에서 '변경전(정정 전)'으로 표시한다
    (BOX_SECTION_LABELS, answer.validate_draft의 before_value_unmarked).
    """
    if citation_section(c) not in BOX_SECTION_LABELS or not isinstance(c, CorrectionAwareCitation):
        return False
    return is_valid_citation(replace(c, section=None))


_EVIDENCE_KINDS = (
    "general",
    "income_proof",
    "qualification",
    "correction_box",
    "income_table",
    "schedule",
)
# 지역 공고 목록 질문의 목록 칸 (근거가 아니라 공고 목록 원문 값, 검증 없이 그대로 넘긴다)
_LISTING_KEYS = ("listed", "listed_total", "listed_summary")


def _validate_evidence(outcome: BranchOutcome) -> BranchOutcome:
    lists = {kind: list(outcome.payload.get(kind) or []) for kind in _EVIDENCE_KINDS}
    valid = {
        kind: [
            c
            for c in items
            if (is_valid_box_citation(c) if kind == "correction_box" else is_valid_citation(c))
        ]
        for kind, items in lists.items()
    }
    dropped = sum(len(items) for items in lists.values()) - sum(len(v) for v in valid.values())
    payload: dict[str, Any] = {
        **valid,
        "names": dict(outcome.payload.get("names") or {}),
        "to_confirm": list(outcome.payload.get("to_confirm") or []),
    }
    if outcome.payload.get("listed"):
        # 목록 자체가 답이다: 일정 근거가 모두 빠져도 결과 없음이 아니다.
        payload.update({key: outcome.payload.get(key) for key in _LISTING_KEYS})
        return BranchOutcome(CardStatus.OK, payload, message=outcome.message, dropped=dropped)
    if not any(valid.values()):
        return BranchOutcome(
            CardStatus.EMPTY,
            payload,
            message="버전·페이지가 확인된 근거가 없습니다.",
            dropped=dropped,
        )
    return BranchOutcome(CardStatus.OK, payload, message=outcome.message, dropped=dropped)


def _validate_competition(outcome: BranchOutcome, conditions: QueryConditions) -> BranchOutcome:
    try:
        problems = validate_competition(outcome.payload, conditions)
        problems += validate_competition_groups(outcome.payload, conditions)
        if not problems:
            # 카드 모델(pydantic)까지 만들어 본다. 검증을 통과했는데도 카드 형식에 맞지 않는
            # 값(문자열이 아닌 공고 ID 등)이 있으면 여기서 이 카드만 거절한다.
            build_competition_card(outcome)
    except Exception:  # 형식이 깨진 결과(None 필드 등)도 요청 전체를 500으로 만들지 않는다
        problems = ["경쟁률 결과 형식을 검증할 수 없음"]
    if problems:
        # 계획서 5·6장: 코드로 검증한 결과만 답에 쓴다. 문제 목록에는 거절한 숫자가 들어 있어
        # 사용자 문구에 싣지 않는다(카드 필드도 비운다). 원인은 error_type으로만 알린다.
        return BranchOutcome(
            CardStatus.TEMPORARY_FAILURE,
            None,
            error_type="validation_error",
            message=COMPETITION_VALIDATION_MESSAGE,
        )
    return outcome


def commute_empty_message(rejected: Sequence[CommuteOption]) -> str:
    """모든 후보를 뺐을 때의 안내. 뺀 이유에 맞는 문구를 고른다.

    - 노선 후보만 뺐다 → 방향·순서(승차 < 하차) 문제
    - 직선거리 후보만 뺐다 → 표시할 거리 값이 없는 자료 문제 (방향 문제가 아님)
    - 섞였거나 표시 방법을 모르는 거리 종류 → 중립 문구
    """
    kinds = {o.distance_kind for o in rejected}
    if kinds == {ROUTE}:
        return "방향·순서가 확인된 직행 후보가 없습니다."
    if kinds == {STRAIGHT_LINE}:
        return "직선거리 후보에 표시할 거리 자료가 없어 보여 드릴 후보가 없습니다."
    return "표시 가능한 후보가 없습니다."


def _validate_commute(outcome: BranchOutcome) -> BranchOutcome:
    result: CommuteResult = outcome.payload
    valid = tuple(o for o in result.options if is_valid_commute_option(o))
    rejected = [o for o in result.options if not is_valid_commute_option(o)]
    dropped = len(rejected)
    cleaned = replace(result, options=valid)  # 찾아본 단지 수(complexes_checked)도 그대로 둔다
    if not valid:
        return BranchOutcome(
            CardStatus.EMPTY, cleaned, message=commute_empty_message(rejected), dropped=dropped
        )
    message = None
    if any(o.distance_kind == STRAIGHT_LINE for o in valid):
        message = (
            "정류소 순서 자료가 없는 후보는 직선거리 기준이며 직행 여부는 확인되지 않았습니다."
        )
    return BranchOutcome(CardStatus.OK, cleaned, message=message, dropped=dropped)


# ---------------------------------------------------------------------------
# 카드 작성
# ---------------------------------------------------------------------------


def page_label(c: Citation) -> str:
    """원문 페이지 표시. 한 페이지면 "7쪽", 여러 페이지에 걸치면 "7~8쪽"."""
    if c.end_page is None or c.end_page == c.page:
        return f"{c.page}쪽"
    return f"{c.page}~{c.end_page}쪽"


def applied_version_label(c: Citation) -> str:
    """적용 공고 버전 표시. 예: "원공고 문구, 현재 게시 버전 v2 기준",
    "정정공고 v2 문구, 현재 게시 버전 v3 기준". 문구의 출처를 모르면 게시 버전만 적는다.

    정정 반영본(정정공고 문서인데 버전 1부터 유효)은 "정정 반영본 문구(2026.08.06 정정),
    원공고 미보관, 현재 게시 버전 v1 기준". 정정일은 인용 문서의 정정 안내 박스에서 읽는다.
    박스에 날짜가 없어 수집 기록에서 채운 날짜는 출처를 붙인다("2022.12.16 정정(파일명 기준)").
    모르면 "정정일 미상"이라 적는다.

    is_valid_citation을 통과한 인용에만 쓴다 (원공고 ⇔ 버전 1, 정정공고 ⇔ 버전 1(정정 반영본)
    또는 2 이상).
    """
    current = f"현재 게시 버전 v{c.notice_version} 기준"
    since, kind = c.valid_from_version, c.document_kind
    if is_reissue_citation(c):
        note = c.document_note if isinstance(c, CorrectionAwareCitation) else None
        corrected = correction_date_label(note) or "정정일 미상"
        return f"정정 반영본 문구({corrected}), 원공고 미보관, {current}"
    if kind is DocumentKind.ORIGINAL or (kind is None and since == 1):
        source = "원공고 문구"
    elif since is not None:  # 정정공고 문서이거나, 버전 2 이상부터 유효한 문구
        source = f"정정공고 v{since} 문구"
    elif kind is DocumentKind.CORRECTION:
        source = "정정공고 문구"
    else:
        return current
    return f"{source}, {current}"


def _norm_space(text: str) -> str:
    return " ".join(text.split())


def _entry_matches(entry: CorrectionEntry, quote: str) -> bool:
    """본문 청크(quote)가 정정 항목의 변경후 내용을 담는가.

    변경후 글의 줄 중 변경전에 없는 줄(바뀐 행)을 본다. 표 행('열: 값 | 열: 값')이면 칸이 하나만
    빠지고(최소 2칸) 모두 청크에 있어야 하고, 글 한 줄이면 12자 이상이 그대로 있어야 한다.
    같은 쪽의 다른 표·유의사항 청크가 '정정으로 바뀐 값'으로 표시되지 않게 한다.
    """
    if not entry.after_text:
        return False
    text = _norm_space(quote)
    before = {_norm_space(line) for line in (entry.before_text or "").splitlines()}
    for raw in entry.after_text.splitlines():
        line = _norm_space(raw)
        if not line or line in before or line.startswith("열:"):
            continue
        cells = [c.strip() for c in line.split(" | ") if c.strip()]
        if len(cells) >= 2:
            if sum(1 for c in cells if c in text) >= max(2, len(cells) - 1):
                return True
        elif len(line) >= 12 and line in text:
            return True
    return False


def correction_change_label(c: Citation) -> str | None:
    """이 인용이 정정으로 바뀐 값을 담으면 '2026.12.02 정정으로 바뀐 항목(발코니 확장비)'.

    인용 문서 자체의 정정 안내 박스(정정 반영본)에서 읽는다. 박스의 변경후 문구는 늘 바뀐 값이고,
    박스 밖 본문은 정정된 원공고 쪽(original_page_ref)에 있으면서 변경후 행을 담을 때만이다
    (_entry_matches). 변경전·섞인 내용은 section 표시(BOX_SECTION_LABELS)가 맡으므로 None.
    """
    if not isinstance(c, CorrectionAwareCitation) or c.document_note is None:
        return None
    note = c.document_note
    when = correction_date_label(note) or "정정(정정일 미상)"
    if c.section == SECTION_AFTER:
        titles = ", ".join(dict.fromkeys(e.title for e in note.entries if e.title))
        return f"{when}으로 바뀐 항목" + (f"({titles})" if titles else "")
    if c.section is not None:
        return None
    last = c.end_page or c.page
    for entry in note.entries:
        ref = entry.original_page_ref
        if ref is not None and c.page <= ref <= last and _entry_matches(entry, c.quote):
            title = f"({entry.title})" if entry.title else ""
            return f"{when}으로 바뀐 항목{title}"
    return None


def _evidence_items(
    citations: Sequence[Citation],
    topic: str,
    names: Mapping[str, str] | None = None,
    seen: set[tuple[str, int, int, int | None, str, str]] | None = None,
) -> list[EvidenceItem]:
    """인용을 카드 항목으로 바꾼다. 완전히 같은 근거(검색 경로만 다른 같은 청크)만 합친다.

    키에 페이지 범위와 인용문을 넣는다. 긴 조항이 여러 청크로 나뉘면 모든 청크가 같은
    page·item_no를 가지므로, 그 둘만으로 합치면 관련 문구가 든 뒤쪽 청크가 사라진다.
    names: 질문한 공고의 주택명 (공고 ID → 이름). 있으면 항목에 싣는다.
    seen: 여러 목록에 걸쳐 합칠 때 함께 쓰는 키 집합 (앞 목록에 있던 근거는 건너뛴다).
    """
    names = names or {}
    seen = set() if seen is None else seen
    items: list[EvidenceItem] = []
    for c in citations:
        end_page = c.end_page if c.end_page != c.page else None
        key = (c.document_id, c.notice_version, c.page, end_page, c.item_no, c.quote)
        if key in seen:
            continue
        seen.add(key)
        section = citation_section(c)
        items.append(
            EvidenceItem(
                topic=topic,
                notice_id=c.notice_id,
                document_id=c.document_id,
                notice_version=c.notice_version,
                page=c.page,
                end_page=end_page,
                page_label=page_label(c),
                item_no=c.item_no,
                quote=c.quote,
                valid_from_version=c.valid_from_version,
                document_kind=c.document_kind,
                applied_version_label=applied_version_label(
                    replace(c, section=None) if section in BOX_SECTION_LABELS else c
                ),
                section=section,
                section_label=BOX_SECTION_LABELS.get(section or "")
                or SECTION_LABELS.get(section or ""),
                notice_name=names.get(c.notice_id),
                correction_change=correction_change_label(c),
            )
        )
    return items


def correction_history_label(note: CorrectionNote) -> str:
    """정정 이력 한 줄. 예: "2026.08.06 정정: 원공고 71쪽 (친환경주택의 성능 수준)"."""
    head = correction_date_label(note) or "정정(정정일 미상)"
    pages = ", ".join(f"{p}쪽" for p in note.original_pages)
    titles = ", ".join(dict.fromkeys(e.title for e in note.entries if e.title))
    detail = " ".join(
        part
        for part in (f"원공고 {pages}" if pages else "", f"({titles})" if titles else "")
        if part
    )
    return f"{head}: {detail}" if detail else head


def correction_history(citations: Sequence[Citation]) -> list[CorrectionHistoryItem]:
    """인용에 실린 정정 안내 박스(같은 공고의 게시된 정정 이력)를 문서별로 한 줄씩 모은다.

    순서: 공고 ID, 정정일(모르면 뒤), 문서 ID.
    """
    notes: dict[str, DocumentCorrectionNote] = {}
    for c in citations:
        if isinstance(c, CorrectionAwareCitation):
            for stored in c.notice_history:
                notes.setdefault(stored.document_id, stored)
    ordered = sorted(
        notes.values(),
        key=lambda n: (
            n.notice_id,
            n.note.correction_date is None,
            n.note.correction_date or date.min,
            n.document_id,
        ),
    )
    return [
        CorrectionHistoryItem(
            notice_id=n.notice_id,
            document_id=n.document_id,
            correction_date=n.note.correction_date,
            correction_date_source=n.note.date_source,
            reason=n.note.reason,
            original_pages=list(n.note.original_pages),
            titles=list(dict.fromkeys(e.title for e in n.note.entries if e.title)),
            label=correction_history_label(n.note),
        )
        for n in ordered
    ]


def checklist_to_confirm(
    conditions: QueryConditions,
    citations: Sequence[Citation],
    *,
    named_notice: bool = False,
    extra: Sequence[str] = (),
    listing: bool = False,
) -> list[str]:
    """추가로 확인할 정보. 판정이 아니라 '원문에서 확인할 것'과 '알려 주면 좋은 것'만 적는다.

    named_notice: 질문이 단지·공고를 가리켰다(이름 해석 결과가 있음). 그때는 지역·공급 유형으로
    좁히라는 안내를 하지 않는다(이미 공고를 골랐거나, 그 공고가 데이터에 없다는 안내가 먼저다).
    extra: 근거 분기가 남긴 줄 (소득 금액표 위치 안내, 공고를 알려 달라는 다음 할 일). 사정 줄 뒤.
    listing: 지역 공고 목록 질문(notice_list_mode)이다. 목록은 공급 유형으로 걸러지지 않으므로 공급
    유형을 알려 달라는 줄은 넣지 않는다(지역이 없으면 지역을 알려 달라는 줄은 넣는다).
    가구 사정은 정해 둔 범주 라벨(conditions.situation_label)로만 쓴다: 사용자 금액·숫자·원문을
    화면 카드와 답변 LLM 입력(prompt_payload의 cards.to_confirm)에 되풀이하지 않는다.
    """
    items: list[str] = []
    named_notice = named_notice or bool(conditions.notice_ids)
    for situation in conditions.household_situations:
        # 사정마다 '어느 항목에서 확인할지'만 정한다(사정과 기준을 견주지 않는다).
        label = situation_label(situation)
        topic = situation_topic(situation)
        if is_income_situation(situation):
            line = (
                f"{label}: 소득 산정 기간과 제출할 증빙 서류를 "
                "공고 원문의 소득·증빙 항목에서 확인하세요."
            )
        else:
            line = (
                f"{label}: 공고 원문의 '{topic or QUALIFICATION_TOPIC}' 항목에서 기준을 확인하세요."
            )
        if line not in items:
            items.append(line)
    items.extend(line for line in extra if line not in items)
    if not conditions.region and not named_notice:
        items.append(REGION_HINT)
    if not conditions.supply_types and not named_notice and not listing:
        items.append(SUPPLY_TYPE_HINT)
    if any(c.notice_version > 1 for c in citations):
        items.append("정정공고가 반영된 공고입니다. 표시된 공고 버전의 문구인지 확인하세요.")
    if any(is_reissue_citation(c) for c in citations):
        items.append(
            "원공고 파일이 보관되어 있지 않아 정정 반영본 기준으로 안내합니다. "
            "바뀐 항목은 정정 이력에서 확인하세요."
        )
    if conditions.wants_childcare and not conditions.wants_commute:
        # 돌봄 시설은 통근 후보 단지 기준으로 보여 준다. 경로 추천을 요청하지 않았으므로
        # 통근 카드로 되묻지 않고 안내만 남긴다(계획서 5장).
        items.append(
            "어린이집 등 돌봄 시설은 통근 후보 단지와 함께 보여 드립니다. "
            "원하시면 직장 등 통근지를 알려 주세요."
        )
    return items


def build_checklist_card(
    outcome: BranchOutcome, conditions: QueryConditions
) -> NoticeChecklistCard:
    payload = outcome.payload or {"general": [], "income_proof": []}
    names = payload.get("names") or {}
    box_citations = payload.get("correction_box") or []
    qualification_citations = payload.get("qualification") or []
    table_citations = payload.get("income_table") or []
    schedule_citations = payload.get("schedule") or []
    listed: list[NoticeCandidate] = list(payload.get("listed") or [])
    # 소득 금액표가 일반·자격 검색에도 걸렸으면 '소득 기준표' 주제로 한 번만 싣는다(먼저 센다).
    seen: set[tuple[str, int, int, int | None, str, str]] = set()
    tables = _evidence_items(table_citations, INCOME_TABLE_TOPIC, names, seen)
    table_keys = set(seen)
    # 정정 안내 박스(정정 내용을 물음) → 신청 자격 조항(자격 질문) → 질문 글로 찾은 근거 순.
    # 같은 청크가 여러 목록에 있으면 앞 목록의 표시(구역·주제)로 한 번만 싣는다.
    general = [
        *_evidence_items(schedule_citations, SCHEDULE_TOPIC, names, seen),
        *_evidence_items(box_citations, CORRECTION_BOX_TOPIC, names, seen),
        *_evidence_items(qualification_citations, QUALIFICATION_TOPIC, names, seen),
        *_evidence_items(payload["general"], GENERAL_TOPIC, names, seen),
    ]
    # 소득 카드 칸: 소득 기준표 → 소득 산정·증빙 순.
    income = [
        *tables,
        *_evidence_items(payload["income_proof"], INCOME_PROOF_TOPIC, names, table_keys),
    ]
    all_citations = [
        *schedule_citations,
        *box_citations,
        *qualification_citations,
        *payload["general"],
        *table_citations,
        *payload["income_proof"],
    ]
    named_notice = outcome.error_type in (NOTICE_NOT_INDEXED, NOTICE_AMBIGUOUS)
    versions = sorted({(c.notice_id, c.notice_version) for c in all_citations})
    return NoticeChecklistCard(
        status=outcome.status,
        error_type=outcome.error_type,
        message=outcome.message,
        applied_versions=[AppliedNoticeVersion(notice_id=n, notice_version=v) for n, v in versions],
        evidence=general,
        income_proof_evidence=income,
        to_confirm=checklist_to_confirm(
            conditions,
            all_citations,
            named_notice=named_notice,
            extra=payload.get("to_confirm") or (),
            listing=bool(listed),
        ),
        correction_history=correction_history(all_citations),
        listed_notices=[
            ListedNotice(
                notice_id=c.notice_id, name=c.name, notice_date=c.notice_date, region=c.region
            )
            for c in listed
        ],
        listed_total=payload.get("listed_total") if listed else None,
        listed_summary=list(payload.get("listed_summary") or []) if listed else [],
    )


def _exclusions(result: CompetitionResult) -> list[ExcludedNotice]:
    return [ExcludedNotice(notice_id=e.notice_id, reason=e.reason) for e in result.exclusions]


def _compared_notices(result: CompetitionResult) -> list[ComparedNotice]:
    # validate_competition을 통과했으므로 비교 공고마다 건수와 경쟁률이 있다.
    return [
        ComparedNotice(
            notice_id=nid,
            supply_count=result.per_notice_counts[nid].supply,
            applicant_count=result.per_notice_counts[nid].applicants,
            ratio=result.per_notice_ratios[nid],
        )
        for nid in result.included_notice_ids
    ]


def competition_group_item(
    group: Any, *, verified: bool, card: CompetitionResult | None = None
) -> CompetitionGroupItem:
    """비교 범위 하나 → 카드 항목. verified=False(검증하지 않은 결과)이거나 비교 공고가 없는
    범위(제외만 있음)면 숫자를 싣지 않는다(0세대 합계가 실제 값처럼 보이지 않게 None).

    card(카드 최상위 결과)를 주면 카드에 이미 있는 확장 이유·참고는 범위 항목에서 뺀다
    (cards.group_only_extras: 확장 이유는 카드에 한 번만)."""
    scope, r = group.scope, group.result
    reason, notes = (
        group_only_extras(
            r.expansion_reason, r.notes, card_reason=card.expansion_reason, card_notes=card.notes
        )
        if card is not None
        else (r.expansion_reason, list(r.notes))
    )
    item = CompetitionGroupItem(
        label=scope.label,
        family=scope.family,
        family_total=scope.family_total,
        supply_types=list(scope.supply_types),
        regions=list(r.regions),
        compare_region=getattr(scope, "region", None),
        small_sample=bool(getattr(r, "below_min_samples", False)),
        expansion_reason=reason,
        exclusions=_exclusions(r),
        notes=notes,
    )
    if not verified or not r.included_notice_ids:
        return item
    return item.model_copy(
        update={
            "compared_notices": _compared_notices(r),
            "total_supply": r.total_supply,
            "total_applicants": r.total_applicants,
            "aggregate_ratio": r.aggregate_ratio,
            "sample_size": r.sample_size,
            # 비교 기간도 검증한 비교 공고에서 나온 값만 싣는다
            **competition_period_fields(r, r.sample_size),
        }
    )


def build_competition_card(outcome: BranchOutcome) -> CompetitionCard:
    """경쟁률 카드. 계열별 비교 범위(groups)를 모두 싣고, 최상위 수치는 대표 범위 값이다.

    참고(notes)에서는 범위별 수치 문장(groups가 대신 보여 준다)을 빼고, 대표 범위의 참고·계열
    분리 안내·일반공급 전환분 안내·제도 변화 안내는 남긴다. 일반공급과 특별공급을 더한 경쟁률은
    만들지 않는다. 조회 기간(window_label)은 상태와 무관하게 싣고(왜 비었는지 설명에 필요),
    비교 기간(period_label)은 검증한 비교 공고가 있을 때만 싣는다.
    """
    result: CompetitionResult | None = outcome.payload
    if result is None:
        return CompetitionCard(
            status=outcome.status, error_type=outcome.error_type, message=outcome.message
        )
    verified = outcome.status is CardStatus.OK
    groups = competition_groups(result)
    group_items = [competition_group_item(g, verified=verified, card=result) for g in groups]
    labels = [g.label for g in group_items[1:]]
    first = group_items[0] if group_items else None
    common: dict[str, Any] = {
        "status": outcome.status,
        "error_type": outcome.error_type,
        "message": outcome.message,
        "basis": competition_basis(first.label, first.compare_region) if first else None,
        "regions": list(result.regions),
        "compare_regions": list(getattr(result, "compare_regions", None) or ()),
        "expansion_reason": result.expansion_reason,
        "exclusions": _exclusions(result),
        "as_of": result.as_of,
        "notes": without_group_lines(result.notes, labels),
        "groups": group_items,
        **_window_fields(getattr(result, "window", None)),
    }
    if not verified:
        # 검증은 OK 결과에만 한다. 검증하지 않은 숫자(총계·경쟁률·건수)는 싣지 않고,
        # 왜 비교할 공고가 없는지(지역·제외 사유·기준일·참고)만 보여 준다.
        return CompetitionCard(**common)
    if not result.included_notice_ids:
        # 대표 범위는 비교 공고 없이 제외만 있고 다른 범위에 비교 공고가 있는 OK 카드.
        # 대표 범위 총계(0세대·0건)를 실제 값처럼 싣지 않는다: None, 표본 0.
        return CompetitionCard(**common)
    return CompetitionCard(
        **common,
        compared_notices=_compared_notices(result),
        total_supply=result.total_supply,
        total_applicants=result.total_applicants,
        aggregate_ratio=result.aggregate_ratio,
        sample_size=result.sample_size,
        **competition_period_fields(result, result.sample_size),
    )


def _window_fields(window: Any) -> dict[str, Any]:
    """조회 기간 (analytics.competition.ComparisonWindow, 덕 타이핑). 없으면 빈 dict."""
    if window is None:
        return {}
    return {
        "window_label": competition_window_label(window),
        "window_from": window.start,
        "window_to": window.end,
    }


def commute_candidate(option: CommuteOption) -> CommuteCandidate:
    """검증을 통과한 후보를 카드 항목으로 바꾼다.

    직선거리 후보는 노선·정류장·순서가 없으므로 비워 두고 거리만 싣는다
    (계획서 4장: 좌표 거리만 쓴 경우 화면에 직선거리로 표시).
    노선 후보는 노선 번호·승하차 정류장 이름으로 요약(summary)을 만든다. 이름이 없으면 ID로
    대신한다.
    """
    if option.distance_kind == STRAIGHT_LINE:
        return CommuteCandidate(
            complex_id=option.complex_id,
            complex_name=option.complex_name,
            distance_kind=STRAIGHT_LINE,
            distance_label=DISTANCE_LABELS[STRAIGHT_LINE],
            distance_m=option.distance_m,
            summary=straight_line_summary(option.distance_m),
        )
    stop_count = option.alight_seq - option.board_seq
    return CommuteCandidate(
        complex_id=option.complex_id,
        complex_name=option.complex_name,
        distance_kind=ROUTE,
        distance_label=DISTANCE_LABELS[ROUTE],
        route_id=option.route_id,
        direction=option.direction,
        board_stop_id=option.board_stop_id,
        alight_stop_id=option.alight_stop_id,
        board_seq=option.board_seq,
        alight_seq=option.alight_seq,
        route_no=option.route_no,
        direction_label=direction_label(option.direction),
        board_stop_name=option.board_stop_name,
        alight_stop_name=option.alight_stop_name,
        stop_count=stop_count,
        summary=route_summary(
            route_no=option.route_no,
            route_id=option.route_id,
            direction=option.direction,
            board=option.board_stop_name or option.board_stop_id,
            alight=option.alight_stop_name or option.alight_stop_id,
            stop_count=stop_count,
        ),
    )


def build_commute_card(outcome: BranchOutcome, conditions: QueryConditions) -> CommuteCard:
    result: CommuteResult | None = outcome.payload
    if result is None:
        return CommuteCard(
            status=outcome.status,
            error_type=outcome.error_type,
            message=outcome.message,
            destination=conditions.commute_destination,
        )
    candidates = [commute_candidate(o) for o in result.options]
    childcare = None
    if conditions.wants_childcare:
        shown = {o.complex_id for o in result.options}
        childcare = {
            cid: list(names) for cid, names in result.childcare_facilities.items() if cid in shown
        }
    return CommuteCard(
        status=outcome.status,
        error_type=outcome.error_type,
        message=outcome.message,
        destination=result.destination,
        candidates=candidates,
        dropped_invalid=outcome.dropped,
        childcare_facilities=childcare,
        complexes_checked=result.complexes_checked,
    )
