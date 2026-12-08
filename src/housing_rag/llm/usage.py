"""LLM·임베딩 호출별 토큰 사용량과 추정 비용 기록.

- 단가는 prices.toml(설정)에서 읽는다. 코드에 단가 상수를 두지 않는다.
- 단가를 모르는 항목에 토큰이 쓰였으면 비용은 None("알 수 없음")이다. 추정하지 않는다.
- 프롬프트 캐시(https://developers.openai.com/api/docs/guides/prompt-caching, 2026-12-04 확인):
  input_tokens는 일반 입력 + 캐시 읽기(cached_tokens) + 캐시 쓰기(cache_write_tokens)의 합이고
  세 범주는 겹치지 않는다. 쓰기는 가산 요금이 아니라 그 토큰의 입력 단가 자체를 바꾼다:
      일반 입력 = input_tokens - cached_tokens - cache_write_tokens  → input 단가
      캐시 읽기 = cached_tokens                                      → cached_input 단가
      캐시 쓰기 = ttl_30m_tokens + ttl_12h_tokens (= cache_write_tokens) → cache_write_30m/12h 단가
  TTL 분할은 usage.input_tokens_details.cache_write_tokens_details에 온다. 쓰기가 있는데 분할이
  없거나 합이 맞지 않으면 어느 단가인지 알 수 없으므로 비용은 None이다.
- 질문·프롬프트·응답 원문은 기록하지 않는다(CLAUDE.md: 가구 조건이 든 질문을 로그에 남기지 않음).
  UsageRecord에는 텍스트 필드가 아예 없다.
"""

from __future__ import annotations

import asyncio
import contextvars
import re
import threading
import tomllib
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

Operation = Literal["extract", "embed", "answer", "guard"]

DEFAULT_PRICES_PATH = Path(__file__).with_name("prices.toml")
_SNAPSHOT_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")  # gpt-5.4-mini-2026-03-17 → gpt-5.4-mini
_PER = 1_000_000


@dataclass(frozen=True)
class ModelPrice:
    """100만 토큰당 USD. None은 공식 단가를 확인하지 못했다는 뜻."""

    input: float | None = None
    cached_input: float | None = None
    output: float | None = None
    long_context_threshold: int | None = None
    long_context_input: float | None = None
    long_context_cached_input: float | None = None
    long_context_output: float | None = None
    # 캐시 쓰기 총단가(가산 요금이 아님). 쓰기 토큰은 input 대신 이 단가로 청구된다.
    cache_write_30m: float | None = None
    cache_write_12h: float | None = None
    long_context_cache_write_30m: float | None = None
    long_context_cache_write_12h: float | None = None


@dataclass(frozen=True)
class PriceTable:
    prices: Mapping[tuple[str, str], ModelPrice] = field(default_factory=dict)
    source: str | None = None
    retrieved: str | None = None

    @classmethod
    def load(cls, path: str | Path | None = None) -> PriceTable:
        with open(path or DEFAULT_PRICES_PATH, "rb") as f:
            return cls.from_dict(tomllib.load(f))

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PriceTable:
        meta = data.get("meta", {})
        known = set(ModelPrice.__dataclass_fields__)
        prices: dict[tuple[str, str], ModelPrice] = {}
        for provider, models in data.items():
            if provider == "meta" or not isinstance(models, Mapping):
                continue
            for model, values in models.items():
                unknown = set(values) - known
                if unknown:
                    raise ValueError(f"단가표 {provider}.{model}: 모르는 키 {sorted(unknown)}")
                prices[(provider, model)] = ModelPrice(**values)
        return cls(prices=prices, source=meta.get("source"), retrieved=meta.get("retrieved"))

    def lookup(self, provider: str, model: str) -> ModelPrice | None:
        """정확한 이름 → 날짜 스냅샷 접미사를 뗀 이름 순으로 찾는다."""
        found = self.prices.get((provider, model))
        if found is None:
            found = self.prices.get((provider, _SNAPSHOT_SUFFIX.sub("", model)))
        return found


def estimate_cost(
    price: ModelPrice | None,
    input_tokens: int,
    cached_tokens: int,
    output_tokens: int,
    cache_write_tokens: int = 0,
    *,
    cache_write_30m_tokens: int | None = None,
    cache_write_12h_tokens: int | None = None,
) -> float | None:
    """USD 비용. 쓰인 토큰 범주에 단가가 없거나 토큰 수가 서로 맞지 않으면 None.

    input_tokens는 캐시 읽기·쓰기를 포함한 전체 입력(OpenAI usage 규약). 모듈 docstring의 식대로
    일반 입력·캐시 읽기·캐시 쓰기(TTL별)를 각자 단가로 계산한다. 장문 구간 판정은 전체
    input_tokens 기준이다.
    """
    if price is None:
        return None
    if cache_write_tokens > 0:
        if cache_write_30m_tokens is None or cache_write_12h_tokens is None:
            return None  # TTL 분할이 없으면 쓰기 단가를 고를 수 없다
        if cache_write_30m_tokens + cache_write_12h_tokens != cache_write_tokens:
            return None
    else:
        cache_write_30m_tokens = cache_write_12h_tokens = 0
    regular = input_tokens - cached_tokens - cache_write_tokens
    if regular < 0 or min(cached_tokens, output_tokens) < 0:
        return None  # 범주 합이 전체 입력보다 크다: usage가 규약과 다르다

    long_ctx = price.long_context_threshold is not None and input_tokens > (
        price.long_context_threshold
    )
    if long_ctx:
        units = (
            price.long_context_input,
            price.long_context_cached_input,
            price.long_context_cache_write_30m,
            price.long_context_cache_write_12h,
            price.long_context_output,
        )
    else:
        units = (
            price.input,
            price.cached_input,
            price.cache_write_30m,
            price.cache_write_12h,
            price.output,
        )
    counts = (regular, cached_tokens, cache_write_30m_tokens, cache_write_12h_tokens, output_tokens)

    total = 0.0
    for tokens, unit in zip(counts, units, strict=True):
        if tokens == 0:
            continue
        if unit is None:
            return None
        total += tokens * unit / _PER
    return total


@dataclass(frozen=True)
class UsageRecord:
    provider: str
    model: str  # 요청한 모델 이름(설정값)
    operation: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int  # 캐시 읽기(input_tokens에 포함)
    cache_write_tokens: int  # 캐시 쓰기(input_tokens에 포함) = 30m + 12h
    reasoning_tokens: int  # output_tokens에 포함된 추론 토큰(참고용, 별도 과금 아님)
    latency_ms: float
    cost_usd: float | None  # None = 단가를 몰라 계산하지 않음
    ok: bool = True
    error_type: str | None = None  # 실패 호출: 예외 클래스 이름만 (메시지는 기록하지 않는다)
    response_model: str | None = None  # API가 돌려준 실제 모델(스냅샷) 이름
    cache_write_30m_tokens: int | None = None  # None = 응답에 TTL 분할이 없었다
    cache_write_12h_tokens: int | None = None
    # 호출한 쪽이 마감(시간 초과·취소)으로 기다리기를 그만둔 호출. 토큰이 0이면 아직 응답이
    # 오지 않은 자리표시 기록이고, 토큰이 있으면 마감 뒤에 도착한 실제 사용량이다.
    timed_out: bool = False


class UsageMeter:
    """호출마다 UsageRecord를 쌓는다. 스레드 안전."""

    def __init__(self, prices: PriceTable | None = None) -> None:
        self.prices = prices if prices is not None else PriceTable()
        self._records: list[UsageRecord] = []
        self._lock = threading.Lock()

    def record(
        self,
        *,
        provider: str,
        model: str,
        operation: Operation,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cached_tokens: int = 0,
        cache_write_tokens: int = 0,
        cache_write_30m_tokens: int | None = None,
        cache_write_12h_tokens: int | None = None,
        reasoning_tokens: int = 0,
        latency_ms: float = 0.0,
        ok: bool = True,
        error_type: str | None = None,
        response_model: str | None = None,
    ) -> UsageRecord:
        price = self.prices.lookup(provider, model)
        if price is None and response_model:
            price = self.prices.lookup(provider, response_model)
        rec = UsageRecord(
            provider=provider,
            model=model,
            operation=operation,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            reasoning_tokens=reasoning_tokens,
            latency_ms=round(latency_ms, 1),
            cost_usd=estimate_cost(
                price,
                input_tokens,
                cached_tokens,
                output_tokens,
                cache_write_tokens,
                cache_write_30m_tokens=cache_write_30m_tokens,
                cache_write_12h_tokens=cache_write_12h_tokens,
            ),
            ok=ok,
            error_type=error_type,
            response_model=response_model,
            cache_write_30m_tokens=cache_write_30m_tokens,
            cache_write_12h_tokens=cache_write_12h_tokens,
        )
        with self._lock:
            self._records.append(rec)
        _deliver(_request_sink.get(), rec)  # 요청 단위 집계(collect_usage) 중이면 거기에도
        return rec

    @property
    def records(self) -> list[UsageRecord]:
        with self._lock:
            return list(self._records)

    def summary(self) -> list[dict[str, Any]]:
        """(provider, model, operation)별 합계. 한 건이라도 비용을 모르면 cost_usd는 None."""
        groups: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in self.records:
            g = groups.setdefault(
                (r.provider, r.model, r.operation),
                {
                    "provider": r.provider,
                    "model": r.model,
                    "operation": r.operation,
                    "calls": 0,
                    "failed": 0,
                    "input_tokens": 0,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "cache_write_30m_tokens": 0,
                    "cache_write_12h_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                    "latency_ms_total": 0.0,
                    "cost_usd": 0.0,
                },
            )
            g["calls"] += 1
            g["failed"] += 0 if r.ok else 1
            g["input_tokens"] += r.input_tokens
            g["cached_tokens"] += r.cached_tokens
            g["cache_write_tokens"] += r.cache_write_tokens
            g["cache_write_30m_tokens"] += r.cache_write_30m_tokens or 0
            g["cache_write_12h_tokens"] += r.cache_write_12h_tokens or 0
            g["output_tokens"] += r.output_tokens
            g["reasoning_tokens"] += r.reasoning_tokens
            g["latency_ms_total"] += r.latency_ms
            if r.cost_usd is None and (r.input_tokens or r.output_tokens or r.cache_write_tokens):
                g["cost_usd"] = None
            elif g["cost_usd"] is not None and r.cost_usd is not None:
                g["cost_usd"] += r.cost_usd
        return list(groups.values())

    def total_cost(self) -> float | None:
        groups = self.summary()
        if any(g["cost_usd"] is None for g in groups):
            return None
        return sum(g["cost_usd"] for g in groups)

    def as_dicts(self) -> list[dict[str, Any]]:
        return [asdict(r) for r in self.records]


# 요청 하나의 LLM·임베딩 호출 기록을 모으는 목록 (API가 요청마다 사용량 요약을 내려고 쓴다).
# UsageMeter.record가 이 목록에도 덧붙인다. 비동기 태스크·contextvars.copy_context()로 넘긴
# 스레드(agent.graph.call_tool)에는 그대로 전달된다. 목록에는 UsageRecord만 있다(텍스트 없음).


class UsageSink(list[UsageRecord]):
    """요청 하나의 사용량 목록 (collect_usage가 내준다). 스레드 안전하게 덧붙인다.

    API는 응답의 사용량 요약을 만들 때 seal()로 목록을 닫는다. 그 뒤에 도착한 기록(마감 뒤에
    끝난 호출, to_thread_metered)은 late에 쌓이고 on_late 콜백(요청 ID로 로그를 남긴다)을
    부른다. 응답은 이미 나갔으므로 그 요청의 사용량은 응답 + late 로그를 합쳐야 맞다.
    """

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self.sealed = False
        self.late: list[UsageRecord] = []
        self._on_late: Callable[[UsageRecord], None] | None = None

    def add(self, rec: UsageRecord) -> None:
        self.settle(None, [rec])

    def settle(self, placeholder: UsageRecord | None, records: Sequence[UsageRecord]) -> None:
        """records를 싣는다. placeholder(마감 때 넣은 자리표시)가 있으면 그 자리를 바꾼다.

        이미 seal()됐으면 late로 보내고 on_late를 부른다. records가 비면 자리표시를 그대로 둔다.
        """
        if not records:
            return
        with self._lock:
            if not self.sealed:
                at = next((i for i, r in enumerate(self) if r is placeholder), None)
                if placeholder is None or at is None:
                    self.extend(records)
                else:
                    self[at : at + 1] = list(records)
                return
            self.late.extend(records)
            callback = self._on_late
        if callback is not None:
            for rec in records:
                with suppress(Exception):  # 로그 콜백 오류가 호출 스레드를 깨지 않게
                    callback(rec)

    def seal(self, on_late: Callable[[UsageRecord], None] | None = None) -> list[UsageRecord]:
        """목록을 닫고 지금까지의 기록을 돌려준다. 뒤에 오는 기록은 late와 on_late로 간다."""
        with self._lock:
            self.sealed = True
            self._on_late = on_late
            return list(self)


_request_sink: ContextVar[list[UsageRecord] | None] = ContextVar("usage_request_sink", default=None)


def _deliver(sink: list[UsageRecord] | None, rec: UsageRecord) -> None:
    if sink is None:
        return
    if isinstance(sink, UsageSink):
        sink.add(rec)
    else:
        sink.append(rec)


@contextmanager
def collect_usage() -> Iterator[UsageSink]:
    """with 블록 안(같은 컨텍스트)에서 기록된 UsageRecord를 모은 목록을 돌려준다."""
    sink = UsageSink()
    token = _request_sink.set(sink)
    try:
        yield sink
    finally:
        _request_sink.reset(token)


def pending_record(
    *, provider: str, model: str, operation: Operation, latency_ms: float, error_type: str
) -> UsageRecord:
    """마감으로 기다리기를 그만둔 호출의 자리표시 기록 (토큰 0, 비용 알 수 없음).

    요약에서는 실패·토큰 0이라 cost_is_lower_bound가 참이 된다. 응답이 늦게 오면
    to_thread_metered가 이 자리를 실제 기록(timed_out=True)으로 바꾼다.
    """
    return UsageRecord(
        provider=provider,
        model=model,
        operation=operation,
        input_tokens=0,
        output_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        reasoning_tokens=0,
        latency_ms=round(latency_ms, 1),
        cost_usd=None,
        ok=False,
        error_type=error_type,
        timed_out=True,
    )


async def to_thread_metered[T](
    func: Callable[..., T],
    /,
    *args: Any,
    timeout_s: float,
    placeholder: Callable[[str], UsageRecord | None] | None = None,
) -> T:
    """asyncio.to_thread + asyncio.timeout. 마감 뒤에 끝난 호출의 사용량도 그 요청에 남긴다.

    스레드는 시간 초과·취소로 멈추지 않는다(동기 SDK 호출). 그대로 두면 늦게 온 기록이 이미
    요약을 낸 요청 목록에 조용히 붙거나 사라진다. 그래서:
    - 호출 전에 요청 목록(sink)을 잡아 두고, 스레드에는 호출 전용 목록을 준다.
    - 제때 끝나면 호출 전용 목록을 그대로 요청 목록에 옮긴다.
    - 마감(TimeoutError·CancelledError)이면 placeholder(error_type)로 만든 자리표시를 요청
      목록에 넣고, 스레드가 끝나면 그 기록을 timed_out=True로 표시해 자리표시와 바꾼다.
      요청 목록이 이미 seal()됐으면 UsageSink.late로 간다(on_late 로그).
    시간 초과면 TimeoutError, 함수 예외는 그대로 올린다.
    """
    sink = _request_sink.get()
    local: list[UsageRecord] = []
    ctx = contextvars.copy_context()
    ctx.run(_request_sink.set, local)
    lock = threading.Lock()
    state: dict[str, Any] = {"done": False, "abandoned": False, "placeholder": None}

    def deliver(marker: UsageRecord | None, *, late: bool) -> None:
        records = [replace(r, timed_out=True) for r in local] if late else list(local)
        if isinstance(sink, UsageSink):
            sink.settle(marker, records)
        elif sink is not None:
            sink.extend(records)

    def run() -> T:
        try:
            return ctx.run(func, *args)
        finally:
            with lock:
                state["done"] = True
                abandoned = state["abandoned"]
            if abandoned:  # 호출한 쪽은 이미 떠났다: 늦게 온 기록을 요청에 돌려준다
                deliver(state["placeholder"], late=True)

    future = asyncio.get_running_loop().run_in_executor(None, run)
    try:
        async with asyncio.timeout(timeout_s):
            result = await future
    except BaseException as exc:
        if future.done() and not future.cancelled():  # 함수는 이미 끝났다(실패 또는 마감과 겹침)
            deliver(None, late=False)
            raise
        error = "timeout" if isinstance(exc, TimeoutError) else type(exc).__name__
        marker = placeholder(error) if placeholder is not None else None
        if marker is not None:
            _deliver(sink, marker)
        with lock:
            state["placeholder"] = marker
            state["abandoned"] = True
            finished = state["done"]
        if finished:  # 마감과 거의 같은 때 끝났다: 스레드는 넘겨주지 않았으니 여기서
            deliver(marker, late=True)
        raise
    deliver(None, late=False)
    return result


def _get(obj: Any, *path: str) -> Any:
    for name in path:
        if obj is None:
            return None
        obj = obj.get(name) if isinstance(obj, Mapping) else getattr(obj, name, None)
    return obj


def response_usage_tokens(usage: Any) -> dict[str, Any]:
    """Responses API `ResponseUsage` → 토큰 수. 필드가 없으면 0.

    cache_write_30m/12h_tokens는 응답에 `cache_write_tokens_details`가 없으면 None이다
    (쓰기가 있으면 비용을 알 수 없음으로 보고하게 한다. 0으로 메우지 않는다).
    """
    details = _get(usage, "input_tokens_details", "cache_write_tokens_details")
    ttl_30m = _get(details, "ttl_30m_tokens") if details is not None else None
    ttl_12h = _get(details, "ttl_12h_tokens") if details is not None else None
    return {
        "input_tokens": int(_get(usage, "input_tokens") or 0),
        "output_tokens": int(_get(usage, "output_tokens") or 0),
        "cached_tokens": int(_get(usage, "input_tokens_details", "cached_tokens") or 0),
        "cache_write_tokens": int(_get(usage, "input_tokens_details", "cache_write_tokens") or 0),
        "cache_write_30m_tokens": None if ttl_30m is None else int(ttl_30m),
        "cache_write_12h_tokens": None if ttl_12h is None else int(ttl_12h),
        "reasoning_tokens": int(_get(usage, "output_tokens_details", "reasoning_tokens") or 0),
    }


def chat_usage_tokens(usage: Any) -> dict[str, int]:
    """Chat Completions `CompletionUsage` → 토큰 수. 필드가 없으면 0.

    prompt_tokens는 캐시 읽기를 포함한 전체 입력, completion_tokens는 추론 토큰을 포함한 전체
    출력이다(Upstage 문서도 같은 규약). 그래서 Responses 규약(response_usage_tokens)과 같은
    키로 옮기기만 한다. 추론 토큰을 출력에 다시 더하지 않는다.
    """
    return {
        "input_tokens": int(_get(usage, "prompt_tokens") or 0),
        "output_tokens": int(_get(usage, "completion_tokens") or 0),
        "cached_tokens": int(_get(usage, "prompt_tokens_details", "cached_tokens") or 0),
        "reasoning_tokens": int(_get(usage, "completion_tokens_details", "reasoning_tokens") or 0),
    }


def embedding_usage_tokens(usage: Any) -> dict[str, int]:
    """Embeddings API `Usage`(prompt_tokens, total_tokens) → 토큰 수."""
    return {"input_tokens": int(_get(usage, "prompt_tokens") or 0)}
