"""LangGraph 실행 흐름과 부분 실패 처리 (계획서 5장).

    START → extract_conditions ─┬─ evidence ────┐
                                ├─ competition ─┼─→ validate → compose → END
                                └─ commute ─────┘
                                (필요한 분기만 같은 superstep에서 병렬 실행)

핵심 규칙
- 공고 근거 분기는 항상 실행한다. 경쟁률·통근 분기는 조건이 요청한 경우에만 실행한다.
- 가구 상황(육아휴직 등)이 있으면 소득·증빙 근거 검색을 한 번 더 한다.
- 통근을 요청했는데 통근지가 없으면 통근 카드만 NEEDS_INFO로 두고 나머지는 답한다.
- 도구마다 전체 요청 한도보다 짧은 타임아웃을 둔다. 타임아웃·예외는 그 카드만
  TEMPORARY_FAILURE가 되고, 실패 상태도 검증 단계로 그대로 넘어간다.
- 도구마다 전용 스레드 풀(격벽, Bulkhead)을 둔다. 멈춘 Neo4j 호출이 스레드를 붙잡아도
  공고 근거·경쟁률 도구의 스레드는 줄지 않는다.
- 검증은 코드로 한다: 인용 버전·페이지, 경쟁률 분자·분모 일관성, 경로 방향(승차 < 하차).
- 응답의 데이터 기준일은 DataVersionTool에서 그래프와 동시에 읽는다(자기 격벽·타임아웃).
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import math
import operator
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph

from housing_rag.agent.cards import (
    AppliedNoticeVersion,
    Card,
    CommuteCandidate,
    CommuteCard,
    ComparedNotice,
    CompetitionCard,
    EvidenceItem,
    ExcludedNotice,
    NoticeChecklistCard,
)
from housing_rag.agent.conditions import ConditionExtractor, RuleBasedExtractor, apply_overrides
from housing_rag.domain import (
    CardStatus,
    Citation,
    CommuteOption,
    CommuteResult,
    CommuteTool,
    CompetitionResult,
    CompetitionTool,
    DataVersionTool,
    DocumentKind,
    NoticeCounts,
    NoticeEvidenceTool,
    QueryConditions,
    ToolNeedsInfo,
)

EVIDENCE = "evidence"
COMPETITION = "competition"
COMMUTE = "commute"

# tools_called에 남는 도구 이름
TOOL_EXTRACTOR = "condition_extractor"
TOOL_EVIDENCE = "notice_evidence"
TOOL_EVIDENCE_INCOME = "notice_evidence_income_proof"
TOOL_COMPETITION = "competition"
TOOL_COMMUTE = "commute"
TOOL_DATA_AS_OF = "data_as_of"

# 격벽이 가득 차서(이전 호출이 아직 스레드에서 도는 중) 즉시 거절한 호출의 error_type
OVERLOADED = "overloaded"
# 도구가 ToolNeedsInfo로 되물은 호출의 error_type (카드는 NEEDS_INFO)
NEEDS_INFO_ERROR = "needs_info"
ROUTE = "route"
STRAIGHT_LINE = "straight_line"
DISTANCE_LABELS = {ROUTE: "노선 경로", STRAIGHT_LINE: "직선거리"}

INCOME_PROOF_TOPIC = "소득·증빙"
GENERAL_TOPIC = "공고 근거"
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
    """

    tool_timeout_s: float = 3.0
    extractor_timeout_s: float = 4.0
    request_budget_s: float = 9.0
    budget_margin_s: float = 1.0
    tool_max_concurrency: int = 8  # 도구별 전용 스레드 수 (격벽 크기)
    evidence_k: int = 5

    def __post_init__(self) -> None:
        for name in ("tool_timeout_s", "extractor_timeout_s", "request_budget_s"):
            if getattr(self, name) <= 0:
                raise ValueError(f"{name}는 0보다 커야 합니다")
        if self.budget_margin_s < 0:
            raise ValueError("budget_margin_s는 음수일 수 없습니다")
        if self.tool_max_concurrency < 1:
            raise ValueError("tool_max_concurrency는 1 이상이어야 합니다")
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


@dataclass
class AskResult:
    conditions: QueryConditions
    cards: list[Card]
    tools_called: list[ToolCallRecord]
    status: ResponseStatus
    data_as_of: date | None = None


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
    conditions: QueryConditions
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
        try:
            future = self._executor.submit(fn, *args)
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


# ---------------------------------------------------------------------------
# 검증 (순수 함수: 면접 설명용으로 그래프와 분리)
# ---------------------------------------------------------------------------


def is_valid_citation(c: Citation) -> bool:
    """인용은 공고 버전과 원문 페이지가 있어야 쓸 수 있다.

    선택 필드(end_page, valid_from_version, document_kind)는 비어 있으면 넘어가고, 있으면
    서로 맞아야 한다. 맞지 않으면 화면의 "적용 공고 버전"이 틀리므로 그 인용을 뺀다.
    - end_page는 page 이상
    - valid_from_version은 1 이상, 확인한 공고 버전(notice_version) 이하
    - 원공고 문서의 문구는 버전 1부터, 정정공고 문서의 문구는 버전 2부터 유효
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
    return not (since is not None and c.document_kind is DocumentKind.CORRECTION and since < 2)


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

    expanded = conditions.region and any(r != conditions.region for r in result.regions)
    if expanded and not result.expansion_reason:
        problems.append("타 지역으로 넓혔지만 확장 이유가 없음")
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
    ) -> None:
        self._extractor = extractor
        self._evidence = evidence
        self._competition = competition
        self._commute = commute
        self._settings = settings or AgentSettings()
        self._data_version = data_version
        self._fallback_extractor = RuleBasedExtractor()
        workers = self._settings.tool_max_concurrency
        # 도구별 격벽. 공고 근거는 요청당 최대 2번(일반 + 소득·증빙) 호출하므로 두 배로 둔다.
        self.bulkheads: dict[str, Bulkhead] = {
            TOOL_EXTRACTOR: Bulkhead(TOOL_EXTRACTOR, workers),
            EVIDENCE: Bulkhead(EVIDENCE, workers * 2),
            COMPETITION: Bulkhead(COMPETITION, workers),
            COMMUTE: Bulkhead(COMMUTE, workers),
            TOOL_DATA_AS_OF: Bulkhead(TOOL_DATA_AS_OF, workers),
        }
        self.graph = self._build()

    @property
    def settings(self) -> AgentSettings:
        return self._settings

    def close(self) -> None:
        """앱 종료 시 스레드 풀을 정리한다 (멈춘 호출은 기다리지 않는다)."""
        for bulkhead in self.bulkheads.values():
            bulkhead.shutdown()

    def _build(self):  # noqa: ANN202 - CompiledStateGraph 제네릭 타입이 길어 생략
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
        try:
            async with asyncio.timeout(self._settings.request_budget_s):
                # 데이터 기준일은 그래프와 동시에 읽는다 → 임계 경로(추출 → 도구)에 더하지 않는다.
                async with asyncio.TaskGroup() as tg:
                    graph_task = tg.create_task(
                        self.graph.ainvoke({"question": question, "overrides": overrides})
                    )
                    as_of_task = tg.create_task(self._load_data_as_of())
        except TimeoutError as exc:
            raise RequestBudgetExceeded from exc
        state = graph_task.result()
        cards: list[Card] = state["cards"]
        data_as_of, as_of_record = as_of_task.result()
        tools_called = list(state.get("tools_called", []))
        if as_of_record is not None:  # 응답의 도구 목록과 로그가 같은 호출을 보이게 한다
            tools_called.append(as_of_record)
        return AskResult(
            conditions=state["conditions"],
            cards=cards,
            tools_called=tools_called,
            status=overall_status([c.status for c in cards]),
            data_as_of=data_as_of,
        )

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
        conditions, record = await call_tool(
            TOOL_EXTRACTOR,
            self.bulkheads[TOOL_EXTRACTOR],
            self._extractor.extract,
            question,
            timeout_s=self._settings.extractor_timeout_s,
        )
        if not record.ok or conditions is None:  # LLM 타임아웃·오류 → 규칙 기반으로 계속 진행
            conditions = self._fallback_extractor.extract(question)
        conditions = apply_overrides(conditions, state.get("overrides"))
        return {"conditions": conditions, "tools_called": [record]}

    # --- 2. 병렬 분기 -------------------------------------------------------

    async def _evidence_branch(self, state: AskState) -> dict[str, Any]:
        conditions = state["conditions"]
        k = self._settings.evidence_k
        timeout = self._settings.tool_timeout_s
        bulkhead = self.bulkheads[EVIDENCE]

        calls = [
            call_tool(
                TOOL_EVIDENCE,
                bulkhead,
                self._evidence.search,
                general_query(conditions),
                conditions,
                k,
                timeout_s=timeout,
            )
        ]
        if conditions.household_situations:
            calls.append(
                call_tool(
                    TOOL_EVIDENCE_INCOME,
                    bulkhead,
                    self._evidence.search,
                    income_proof_query(conditions),
                    conditions,
                    k,
                    timeout_s=timeout,
                )
            )
        results = await asyncio.gather(*calls)
        records = [r for _, r in results]

        # 실패한 호출의 값(None 또는 ToolNeedsInfo)은 근거로 쓰지 않는다.
        general = results[0][0] if results[0][1].ok else None
        income = results[1][0] if len(results) > 1 and results[1][1].ok else None
        payload = {"general": list(general or []), "income_proof": list(income or [])}
        failed = [r for r in records if not r.ok]

        if payload["general"] or payload["income_proof"]:
            message = None
            if failed:
                message = "일부 근거 검색이 실패해 확인된 근거만 표시합니다."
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
            outcome = BranchOutcome(
                CardStatus.EMPTY, payload, message="조건에 맞는 공고 근거가 없습니다."
            )
        return {"branches": {EVIDENCE: outcome}, "tools_called": records}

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
        elif result is None or not result.included_notice_ids:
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
        validated: dict[str, BranchOutcome] = {}
        for name, outcome in state.get("branches", {}).items():
            if outcome.status is not CardStatus.OK:
                validated[name] = outcome  # 실패·빈 결과·추가 정보 필요는 그대로 통과
            elif name == EVIDENCE:
                validated[name] = _validate_evidence(outcome)
            elif name == COMPETITION:
                validated[name] = _validate_competition(outcome, conditions)
            elif name == COMMUTE:
                validated[name] = _validate_commute(outcome)
        return {"validated": validated}

    # --- 4. 카드 작성 --------------------------------------------------------

    async def _compose(self, state: AskState) -> dict[str, Any]:
        conditions = state["conditions"]
        validated = state.get("validated", {})
        cards: list[Card] = [
            _safe_card(
                NoticeChecklistCard, lambda: build_checklist_card(validated[EVIDENCE], conditions)
            )
        ]
        if COMPETITION in validated:
            cards.append(
                _safe_card(CompetitionCard, lambda: build_competition_card(validated[COMPETITION]))
            )
        if COMMUTE in validated:
            cards.append(
                _safe_card(CommuteCard, lambda: build_commute_card(validated[COMMUTE], conditions))
            )
        return {"cards": cards}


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


def income_proof_query(conditions: QueryConditions) -> str:
    situations = " ".join(conditions.household_situations)
    return f"{_scope(conditions)} {situations} 소득 산정 증빙 서류".strip()


# ---------------------------------------------------------------------------
# 분기별 검증
# ---------------------------------------------------------------------------


def _validate_evidence(outcome: BranchOutcome) -> BranchOutcome:
    general = [c for c in outcome.payload["general"] if is_valid_citation(c)]
    income = [c for c in outcome.payload["income_proof"] if is_valid_citation(c)]
    total = len(outcome.payload["general"]) + len(outcome.payload["income_proof"])
    dropped = total - len(general) - len(income)
    payload = {"general": general, "income_proof": income}
    if not general and not income:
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
    cleaned = CommuteResult(result.destination, valid, result.childcare_facilities)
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

    is_valid_citation을 통과한 인용에만 쓴다 (원공고 ⇔ 버전 1, 정정공고 ⇔ 버전 2 이상).
    """
    current = f"현재 게시 버전 v{c.notice_version} 기준"
    since, kind = c.valid_from_version, c.document_kind
    if kind is DocumentKind.ORIGINAL or (kind is None and since == 1):
        source = "원공고 문구"
    elif since is not None:  # 정정공고 문서이거나, 버전 2 이상부터 유효한 문구
        source = f"정정공고 v{since} 문구"
    elif kind is DocumentKind.CORRECTION:
        source = "정정공고 문구"
    else:
        return current
    return f"{source}, {current}"


def _evidence_items(citations: Sequence[Citation], topic: str) -> list[EvidenceItem]:
    """인용을 카드 항목으로 바꾼다. 완전히 같은 근거(검색 경로만 다른 같은 청크)만 합친다.

    키에 페이지 범위와 인용문을 넣는다. 긴 조항이 여러 청크로 나뉘면 모든 청크가 같은
    page·item_no를 가지므로, 그 둘만으로 합치면 관련 문구가 든 뒤쪽 청크가 사라진다.
    """
    seen: set[tuple[str, int, int, int | None, str, str]] = set()
    items: list[EvidenceItem] = []
    for c in citations:
        end_page = c.end_page if c.end_page != c.page else None
        key = (c.document_id, c.notice_version, c.page, end_page, c.item_no, c.quote)
        if key in seen:
            continue
        seen.add(key)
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
                applied_version_label=applied_version_label(c),
            )
        )
    return items


def checklist_to_confirm(conditions: QueryConditions, citations: Sequence[Citation]) -> list[str]:
    """추가로 확인할 정보. 판정이 아니라 '원문에서 확인할 것'과 '알려 주면 좋은 것'만 적는다."""
    items: list[str] = []
    for situation in conditions.household_situations:
        items.append(
            f"{situation}: 소득 산정 기간과 제출할 증빙 서류를 "
            "공고 원문의 소득·증빙 항목에서 확인하세요."
        )
    if not conditions.region:
        items.append("관심 지역을 알려 주시면 해당 지역 공고 근거로 좁혀 드립니다.")
    if not conditions.supply_types:
        items.append(
            "관심 공급 유형(예: 신혼부부 특별공급)을 알려 주시면 해당 조항을 찾아 드립니다."
        )
    if any(c.notice_version > 1 for c in citations):
        items.append("정정공고가 반영된 공고입니다. 표시된 공고 버전의 문구인지 확인하세요.")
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
    general = _evidence_items(payload["general"], GENERAL_TOPIC)
    income = _evidence_items(payload["income_proof"], INCOME_PROOF_TOPIC)
    all_citations = [*payload["general"], *payload["income_proof"]]
    versions = sorted({(c.notice_id, c.notice_version) for c in all_citations})
    return NoticeChecklistCard(
        status=outcome.status,
        error_type=outcome.error_type,
        message=outcome.message,
        applied_versions=[AppliedNoticeVersion(notice_id=n, notice_version=v) for n, v in versions],
        evidence=general,
        income_proof_evidence=income,
        to_confirm=checklist_to_confirm(conditions, all_citations),
    )


def build_competition_card(outcome: BranchOutcome) -> CompetitionCard:
    result: CompetitionResult | None = outcome.payload
    if result is None:
        return CompetitionCard(
            status=outcome.status, error_type=outcome.error_type, message=outcome.message
        )
    if outcome.status is not CardStatus.OK:
        # 검증은 OK 결과에만 한다. 검증하지 않은 숫자(총계·경쟁률·건수)는 싣지 않고,
        # 왜 비교할 공고가 없는지(지역·제외 사유·기준일·참고)만 보여 준다.
        return CompetitionCard(
            status=outcome.status,
            error_type=outcome.error_type,
            message=outcome.message,
            regions=list(result.regions),
            expansion_reason=result.expansion_reason,
            exclusions=[
                ExcludedNotice(notice_id=e.notice_id, reason=e.reason) for e in result.exclusions
            ],
            as_of=result.as_of,
            notes=list(result.notes),
        )
    # validate_competition을 통과했으므로 비교 공고마다 건수와 경쟁률이 있다.
    compared = [
        ComparedNotice(
            notice_id=nid,
            supply_count=result.per_notice_counts[nid].supply,
            applicant_count=result.per_notice_counts[nid].applicants,
            ratio=result.per_notice_ratios[nid],
        )
        for nid in result.included_notice_ids
    ]
    return CompetitionCard(
        status=outcome.status,
        error_type=outcome.error_type,
        message=outcome.message,
        regions=list(result.regions),
        expansion_reason=result.expansion_reason,
        compared_notices=compared,
        total_supply=result.total_supply,
        total_applicants=result.total_applicants,
        aggregate_ratio=result.aggregate_ratio,
        sample_size=result.sample_size,
        exclusions=[
            ExcludedNotice(notice_id=e.notice_id, reason=e.reason) for e in result.exclusions
        ],
        as_of=result.as_of,
        notes=list(result.notes),
    )


def commute_candidate(option: CommuteOption) -> CommuteCandidate:
    """검증을 통과한 후보를 카드 항목으로 바꾼다.

    직선거리 후보는 노선·정류장·순서가 없으므로 비워 두고 거리만 싣는다
    (계획서 4장: 좌표 거리만 쓴 경우 화면에 직선거리로 표시).
    """
    if option.distance_kind == STRAIGHT_LINE:
        return CommuteCandidate(
            complex_id=option.complex_id,
            distance_kind=STRAIGHT_LINE,
            distance_label=DISTANCE_LABELS[STRAIGHT_LINE],
            distance_m=option.distance_m,
        )
    return CommuteCandidate(
        complex_id=option.complex_id,
        distance_kind=ROUTE,
        distance_label=DISTANCE_LABELS[ROUTE],
        route_id=option.route_id,
        direction=option.direction,
        board_stop_id=option.board_stop_id,
        alight_stop_id=option.alight_stop_id,
        board_seq=option.board_seq,
        alight_seq=option.alight_seq,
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
    )
