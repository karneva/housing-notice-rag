"""임베딩: 테스트용 결정적 가짜 구현과, API 한도 안에서 돌리는 배치·동시성·재시도 래퍼.

공급자 어댑터: OpenAIEmbedder(API), SentenceTransformerEmbedder(로컬 bge-m3, 선택 설치
`.[local-embed]`, torch는 처음 embed할 때만 import). 선택은 환경 변수
(EMBEDDING_PROVIDER, llm.settings.build_embedder)로 한다. 유료·느린 공급자는
store.embedding_cache.CachedEmbedder로 감싸 성공한 배치를 바로 디스크에 남긴다. 다른 공급자는 아래
"확장 지점"처럼 domain.Embedder를 구현하고, 레이트 리밋 응답을 RateLimited로 바꿔 던지면
BatchingEmbedder가 배치 분할·동시성 제한·지수 백오프 재시도·비용 기록을 맡는다.

# ---------------------------------------------------------------------------
# 확장 지점 (공급자 어댑터 예시 — SDK를 정한 뒤 별도 모듈에 구현한다)
# ---------------------------------------------------------------------------
#
#   class ProviderEmbedder:
#       dimension = 1024
#
#       def __init__(self, client, model: str) -> None:
#           self._client, self._model = client, model
#
#       def embed(self, texts: Sequence[str]) -> list[list[float]]:
#           try:
#               response = self._client.embed(model=self._model, input=list(texts))
#           except ProviderRateLimitError as exc:          # 공급자별 예외
#               raise RateLimited(retry_after=exc.retry_after) from exc
#           return [item.embedding for item in response.data]
#
#   embedder = BatchingEmbedder(ProviderEmbedder(client, "model"), batch_size=96,
#                               max_concurrency=4, price_per_1k_tokens=0.00002)
"""

from __future__ import annotations

import hashlib
import math
import random
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from typing import Any

from housing_rag.domain import Embedder
from housing_rag.store.tokenize import normalize, tokenize


class RateLimited(Exception):
    """공급자가 요청 한도 초과(HTTP 429 등)를 알렸다. 재시도 대상."""

    def __init__(self, message: str = "rate limited", retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


# ---------------------------------------------------------------------------
# 결정적 가짜 임베더 (단위·통합 테스트용)
# ---------------------------------------------------------------------------


class HashingEmbedder:
    """토큰 해시 트릭으로 만든 단위 길이 벡터. 같은 입력이면 항상 같은 벡터.

    토큰이 겹치는 문장끼리 코사인 유사도가 높아지므로 검색 테스트에도 쓸 수 있다.
    """

    def __init__(self, dimension: int = 64) -> None:
        if dimension <= 0:
            raise ValueError("dimension은 양수")
        self.dimension = dimension

    def _embed_one(self, text: str) -> list[float]:
        vector = [0.0] * self.dimension
        # 토큰이 하나도 없으면(빈 문자열·기호뿐) 정규화한 원문 전체를 한 특징으로 쓴다.
        features = tokenize(text) or [normalize(text)]
        for feature in features:
            digest = hashlib.blake2b(feature.encode(), digest_size=8).digest()
            index = int.from_bytes(digest[:4], "big") % self.dimension
            sign = 1.0 if digest[4] & 1 else -1.0
            vector[index] += sign
        norm = math.sqrt(sum(v * v for v in vector))
        if norm == 0.0:  # 부호가 상쇄된 드문 경우
            vector[0], norm = 1.0, 1.0
        return [v / norm for v in vector]

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._embed_one(t) for t in texts]


# ---------------------------------------------------------------------------
# 배치·동시성·재시도 래퍼
# ---------------------------------------------------------------------------


def estimate_tokens(text: str) -> int:
    """대략적인 토큰 수 추정 (한국어는 글자당 토큰이 많다). 공급자 토크나이저로 교체 가능."""
    return max(1, math.ceil(len(text) / 2))


@dataclass
class EmbeddingStats:
    calls: int = 0  # 공급자 호출 수 (재시도 포함, 비용·한도 관점)
    rate_limited: int = 0  # RateLimited를 받은 횟수
    texts: int = 0  # 임베딩에 성공한 텍스트 수
    tokens: int = 0  # 성공한 텍스트의 추정 토큰 수
    seconds: float = 0.0  # embed() 벽시계 시간 합
    estimated_cost: float = 0.0  # tokens / 1000 * price_per_1k_tokens

    def as_dict(self) -> dict[str, float]:
        return asdict(self)


class BatchingEmbedder:
    """inner 임베더를 감싸 batch_size로 나누고, 동시에 max_concurrency개까지만 호출한다.

    RateLimited를 받으면 base_delay * 2**attempt (max_delay 상한, retry_after가 있으면 그 값
    이상) 만큼 기다렸다 재시도한다. max_retries번 재시도해도 실패하면 마지막 예외를 던진다.
    공급자가 max_retry_after보다 긴 Retry-After를 요구하면 워커를 오래 붙잡지 않도록
    기다리지 않고 곧바로 예외를 던진다(배치 재실행은 스케줄러가 맡는다).
    결과 순서는 입력 순서와 같다.
    """

    def __init__(
        self,
        inner: Embedder,
        *,
        batch_size: int = 64,
        max_concurrency: int = 4,
        max_retries: int = 5,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        max_retry_after: float = 120.0,
        price_per_1k_tokens: float = 0.0,
        jitter: bool = False,
        token_counter: Callable[[str], int] = estimate_tokens,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if batch_size <= 0 or max_concurrency <= 0 or max_retries < 0:
            raise ValueError("batch_size·max_concurrency는 양수, max_retries는 0 이상")
        self._inner = inner
        self.batch_size = batch_size
        self.max_concurrency = max_concurrency
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.max_retry_after = max_retry_after
        self.price_per_1k_tokens = price_per_1k_tokens
        self.jitter = jitter
        self._token_counter = token_counter
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self.stats = EmbeddingStats()

    @property
    def dimension(self) -> int:
        return self._inner.dimension

    @property
    def provider(self) -> str:
        return getattr(self._inner, "provider", type(self._inner).__name__)

    @property
    def model(self) -> str:
        return getattr(self._inner, "model", "")

    @property
    def cache_namespace(self) -> str | None:
        return getattr(self._inner, "cache_namespace", None)

    def backoff_delay(self, attempt: int, retry_after: float | None = None) -> float:
        """attempt번째(0부터) 재시도 전 대기 시간. 최대 max(max_delay, max_retry_after)."""
        delay = min(self.max_delay, self.base_delay * (2**attempt))
        if self.jitter:
            delay = random.uniform(0, delay)  # full jitter: 동시 재시도가 몰리는 것을 막는다
        if retry_after is not None:
            delay = max(delay, min(retry_after, self.max_retry_after))
        return delay

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        started = self._clock()
        batches = [
            list(texts[i : i + self.batch_size]) for i in range(0, len(texts), self.batch_size)
        ]
        try:
            if len(batches) <= 1 or self.max_concurrency == 1:
                results = [self._embed_batch(b) for b in batches]
            else:
                workers = min(self.max_concurrency, len(batches))
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    results = list(pool.map(self._embed_batch, batches))
        finally:
            with self._lock:
                self.stats.seconds += self._clock() - started
        return [vector for batch_result in results for vector in batch_result]

    def _embed_batch(self, batch: list[str]) -> list[list[float]]:
        attempt = 0
        while True:
            with self._lock:
                self.stats.calls += 1
            try:
                vectors = self._inner.embed(batch)
            except RateLimited as exc:
                with self._lock:
                    self.stats.rate_limited += 1
                if attempt >= self.max_retries:
                    raise
                if exc.retry_after is not None and exc.retry_after > self.max_retry_after:
                    raise  # 너무 긴 대기 요구: 기다리지 않고 포기

                self._sleep(self.backoff_delay(attempt, exc.retry_after))
                attempt += 1
                continue
            if len(vectors) != len(batch):
                raise ValueError(f"임베딩 {len(vectors)}건 != 입력 {len(batch)}건")
            tokens = sum(self._token_counter(t) for t in batch)
            with self._lock:
                self.stats.texts += len(batch)
                self.stats.tokens += tokens
                self.stats.estimated_cost += tokens / 1000 * self.price_per_1k_tokens
            return vectors


# ---------------------------------------------------------------------------
# 질의 임베딩 꼬리 지연 자르기 (서빙)
# ---------------------------------------------------------------------------


class EmbeddingDeadlineExceeded(TimeoutError):
    """HedgedEmbedder: 마감 안에 어느 시도도 벡터를 돌려주지 않았다."""


def _run_attempt(future: Future[list[list[float]]], fn: Callable[[], list[list[float]]]) -> None:
    if not future.set_running_or_notify_cancel():
        return
    try:
        result = fn()
    except BaseException as exc:  # 결과로 넘긴다 (스레드 밖으로 올리지 않는다)
        future.set_exception(exc)
    else:
        future.set_result(result)


class HedgedEmbedder:
    """질의 하나를 임베딩하는 서빙 경로용. 첫 요청이 hedge_after_s 안에 답하지 않거나 재시도할 수
    있는 오류로 끝나면 같은 요청을 하나 더 보내(최대 max_attempts개) 먼저 온 답을 쓴다. 전체는
    deadline_s 안에 끝내고, 넘으면 EmbeddingDeadlineExceeded.

    왜 백오프 재시도가 아니라 겹쳐 보내기인가: 배포 사이트에서 새 인스턴스의 첫 질의 임베딩이
    3.72초 걸려 3초 도구 예산을 다 썼다(로그 시각, 2026-12-05). 이는 '첫 시도가 요청 타임아웃
    2.5초에서 끊김 → 백오프 0.5초 → 재시도 0.72초'와 맞는다. 웜 상태는 0.31~0.34초다. 멈춘
    요청을 끝까지 기다렸다 다시 보내면 예산 안에 끝날 수 없으니, 기다리는 동안 하나를 더 보낸다.
    추가 비용은 질의 한 번(수십 토큰)이다.

    시도마다 전용 데몬 스레드를 띄운다(공유 스레드 풀이 아니다). 공유 풀이면 마감을 넘겨 버려진
    시도가 요청 타임아웃까지 워커를 붙잡아, 느린 검색 몇 개가 풀을 채운 뒤 새 호출은 첫 시도조차
    보내지 못하고 마감에 실패했다(리뷰 재현: 워커 8개, 느린 동시 검색 4개). 스레드 하나는 수십
    µs라 질의당 1~2개면 비용이 없다. 버려진 시도의 수명은 요청 타임아웃이 묶는다: inner에
    embed_within(texts, timeout_s)가 있으면(OpenAIEmbedder) 시도를 보낼 때 남은 마감을 요청
    타임아웃으로 넘긴다. 그래서 버려진 시도는 늦어도 그 호출의 마감 즈음 끝난다(httpx 단계별
    타임아웃이라 조금 넘을 수는 있다).

    결과 고르기: 같은 순간에 끝난 시도 가운데 성공이 있으면 그것을 쓴다. 재시도해도 소용없는
    오류(EmbeddingRequestError: 인증·모델·입력 한도, RateLimited: 429)가 오면 새 시도는 보내지
    않지만, 이미 보낸 시도가 마감 안에 성공하면 그 답을 쓰고 아니면 그 오류를 올린다. 마감이 지난
    뒤에 시작된 시도는 보내지 않는다.
    """

    def __init__(
        self,
        inner: Embedder,
        *,
        hedge_after_s: float,
        deadline_s: float,
        max_attempts: int = 2,
    ) -> None:
        if hedge_after_s <= 0 or deadline_s <= 0 or max_attempts < 1:
            raise ValueError("hedge_after_s·deadline_s는 양수, max_attempts는 1 이상")
        self._inner = inner
        self.hedge_after_s = hedge_after_s
        self.deadline_s = deadline_s
        self.max_attempts = max_attempts
        self._lock = threading.Lock()
        self._closed = False
        self.extra_requests = 0  # 겹쳐 보낸(두 번째 이후) 요청 수 (관측용)

    @property
    def dimension(self) -> int:
        return self._inner.dimension

    @property
    def provider(self) -> str:
        return getattr(self._inner, "provider", type(self._inner).__name__)

    @property
    def model(self) -> str:
        return getattr(self._inner, "model", "")

    @property
    def cache_namespace(self) -> str | None:
        return getattr(self._inner, "cache_namespace", None)

    def _launch(self, batch: list[str], deadline: float) -> Future[list[list[float]]]:
        within = getattr(self._inner, "embed_within", None)

        def attempt() -> list[list[float]]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:  # 스레드가 늦게 돌았으면 보내지 않는다(비용만 든다)
                raise EmbeddingDeadlineExceeded("embedding attempt started after the deadline")
            if callable(within):
                return within(batch, remaining)
            return self._inner.embed(batch)

        future: Future[list[list[float]]] = Future()
        threading.Thread(
            target=_run_attempt, args=(future, attempt), name="embed-hedge", daemon=True
        ).start()
        return future

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if self._closed:
            raise RuntimeError("HedgedEmbedder is closed")
        batch = list(texts)
        started = time.monotonic()
        deadline = started + self.deadline_s

        pending: set[Future[list[list[float]]]] = set()
        attempts = 0
        next_launch = started  # 다음 시도를 보낼 시각
        last_error: BaseException | None = None
        fatal: BaseException | None = None  # 재시도해도 소용없는 오류: 새 시도를 보내지 않는다
        while True:
            now = time.monotonic()
            if now >= deadline:
                break
            can_launch = fatal is None and attempts < self.max_attempts
            if can_launch and (now >= next_launch or not pending):
                if attempts:
                    with self._lock:
                        self.extra_requests += 1
                pending.add(self._launch(batch, deadline))
                attempts += 1
                next_launch = now + self.hedge_after_s
                continue
            if not pending:  # 모든 시도가 끝났고 더 보낼 수 없다
                break
            until = deadline if not can_launch else min(deadline, next_launch)
            done, pending = wait(
                pending, timeout=max(0.0, until - now), return_when=FIRST_COMPLETED
            )
            for future in done:  # 같이 끝난 것 중 성공이 먼저다
                if future.exception() is None:
                    return future.result()
            for future in done:
                error = future.exception()
                if isinstance(error, (EmbeddingRequestError, RateLimited)):
                    fatal = fatal or error
                else:
                    last_error = error
                    next_launch = time.monotonic()  # 빨리 실패했으면 기다리지 않고 다시 보낸다
        if fatal is not None:
            raise fatal
        if not pending and last_error is not None:
            raise last_error
        raise EmbeddingDeadlineExceeded(
            f"no embedding within {self.deadline_s:g}s ({attempts} attempt(s))"
        )

    def close(self) -> None:
        """새 호출을 받지 않고 inner의 HTTP 연결을 닫는다(서빙 앱 종료 때). 진행 중인 시도는
        기다리지 않는다(데몬 스레드, 요청 타임아웃으로 끝난다)."""
        self._closed = True
        close = getattr(self._inner, "close", None)
        if callable(close):
            close()


# ---------------------------------------------------------------------------
# OpenAI 임베딩 어댑터
# ---------------------------------------------------------------------------


def utf8_token_upper_bound(text: str) -> int:
    """토큰 수 상한. OpenAI 임베딩 토크나이저(cl100k_base)는 바이트 단위 BPE라 토큰 하나가
    1바이트 이상이므로 UTF-8 바이트 수가 토큰 수의 상한이다.

    estimate_tokens(글자/2)는 한국어에서 실제보다 적게 나올 수 있어 요청 한도(넘으면 400)를
    지키는 용도로는 안전하지 않다. 비용 추정에는 API usage의 실제 토큰 수를 쓴다.
    """
    return max(1, len(text.encode("utf-8")))


class EmbeddingRequestError(RuntimeError):
    """재시도해도 소용없는 임베딩 실패(인증·모델·입력 한도 등). 입력 원문은 메시지에 넣지 않는다.

    input_index: 문제 입력을 특정할 수 있으면 embed()에 넘긴 목록에서의 위치(원문은 없음).
    """

    def __init__(self, message: str, *, input_index: int | None = None) -> None:
        super().__init__(message)
        self.input_index = input_index


class OpenAIEmbedder:
    """OpenAI `embeddings.create`로 domain.Embedder를 구현한다.

    SDK에서 확인한 제약(openai/resources/embeddings.py docstring):
      - 요청당 입력 2048개 이하, 입력당 8192 토큰 이하, 요청 전체 300,000 토큰 이하
      - 빈 문자열은 입력할 수 없다
      - dimensions는 text-embedding-3 이후 모델만 지원
    동작:
      - 입력 개수(max_inputs)와 토큰 상한 합(max_request_tokens)으로 요청을 나눈다.
        토큰 수는 token_counter(기본: UTF-8 바이트 상한)로 센다.
      - 입력당 8192 토큰 한도(max_input_tokens)는 상한만으로는 정확히 판정할 수 없어 API에
        맡기되, 상한이 한도를 넘을 수 있는 입력은 혼자 요청한다. 그래서 400이 오면 어느
        입력인지 안다: EmbeddingRequestError.input_index(embed() 입력 위치, 원문은 없음).
        상한이 한도 이하인 입력끼리 묶은 요청은 이 한도로 400이 날 수 없다.
      - 결과는 응답의 index로 정렬해 입력 순서를 지킨다.
      - 공식 문서는 API dimensions로 줄인 벡터가 단위 길이라고 보장하지 않으므로(수동 축소만
        정규화하라고 안내) 항상 L2 정규화한다. 이미 단위 길이면 값이 그대로다.
      - 빈 문자열·공백만 있는 입력은 API로 보내지 않고 모든 성분이 1/sqrt(d)인 고정 단위
        벡터를 돌려준다(코사인 거리 NaN 방지, 어떤 질의와도 특별히 가깝지 않음).
      - 429는 Retry-After(retry-after-ms/retry-after)를 따르고, 연결 오류·타임아웃·5xx는
        지수 백오프로 max_retries번까지 재시도한다. Retry-After가 max_retry_after보다 길면
        기다리지 않고 RateLimited를 던진다. 4xx(인증·모델·입력 한도)는 곧바로
        EmbeddingRequestError로 바꿔 던진다. SDK 자체 재시도는 끈 클라이언트(max_retries=0)를
        쓰는 것을 전제로 한다(llm.settings.build_embedder).
      - 동시 호출이 필요하면 BatchingEmbedder(..., max_retries=0)로 감싼다.
    """

    provider = "openai"

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        dimension: int,
        send_dimensions: bool = True,
        max_inputs: int = 2048,
        max_request_tokens: int = 300_000,
        max_input_tokens: int = 8192,
        max_retries: int = 5,
        base_delay: float = 0.5,
        max_delay: float = 30.0,
        max_retry_after: float = 120.0,
        timeout_s: float | None = 60.0,
        token_counter: Callable[[str], int] = utf8_token_upper_bound,
        meter: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if dimension <= 0 or max_inputs <= 0 or max_request_tokens <= 0 or max_retries < 0:
            raise ValueError("dimension·max_inputs·max_request_tokens는 양수, max_retries는 0 이상")
        self._client = client
        self.model = model
        self.dimension = dimension
        self.send_dimensions = send_dimensions
        self.max_inputs = max_inputs
        self.max_request_tokens = max_request_tokens
        self.max_input_tokens = max_input_tokens
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.max_retry_after = max_retry_after
        self.timeout_s = timeout_s
        self._count = token_counter
        self._meter = meter
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self.requests = 0  # 성공한 API 요청 수
        self.empty_inputs = 0  # API로 보내지 않은 빈 입력 수

    @property
    def cache_namespace(self) -> str:
        return f"{self.provider}|{self.model}|{self.dimension}"

    # --- 공개 ----------------------------------------------------------------

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return self.embed_within(texts, None)

    def embed_within(self, texts: Sequence[str], timeout_s: float | None) -> list[list[float]]:
        """embed()와 같다. timeout_s를 주면 이번 호출의 요청 타임아웃을 min(timeout_s,
        self.timeout_s)로 줄인다(HedgedEmbedder가 남은 마감을 넘긴다)."""
        if timeout_s is not None and self.timeout_s is not None:
            timeout_s = min(timeout_s, self.timeout_s)
        elif timeout_s is None:
            timeout_s = self.timeout_s
        results: list[list[float] | None] = [None] * len(texts)
        pending: list[tuple[int, str]] = []
        for i, text in enumerate(texts):
            if text.strip():
                pending.append((i, text))
            else:
                results[i] = self._empty_vector()
                with self._lock:
                    self.empty_inputs += 1
        for batch in self.plan_batches(pending):
            vectors = self._embed_request(batch, timeout_s)
            for (i, _), vector in zip(batch, vectors, strict=True):
                results[i] = vector
        return [v for v in results if v is not None]

    def plan_batches(self, items: Sequence[tuple[int, str]]) -> list[list[tuple[int, str]]]:
        """입력 개수·토큰 상한 합 한도 안에서 순서대로 묶는다.

        토큰 상한이 max_input_tokens를 넘는 입력은 혼자 한 요청이 된다(400이면 위치를 안다).
        """
        batches: list[list[tuple[int, str]]] = []
        current: list[tuple[int, str]] = []
        current_tokens = 0
        for index, text in items:
            tokens = self._count(text)
            if tokens > self.max_request_tokens:
                raise EmbeddingRequestError(
                    f"입력 #{index}의 토큰 상한 {tokens}이 "
                    f"요청 한도 {self.max_request_tokens}를 넘는다",
                    input_index=index,
                )
            if tokens > self.max_input_tokens:
                if current:
                    batches.append(current)
                    current, current_tokens = [], 0
                batches.append([(index, text)])
                continue
            if current and (
                len(current) >= self.max_inputs or current_tokens + tokens > self.max_request_tokens
            ):
                batches.append(current)
                current, current_tokens = [], 0
            current.append((index, text))
            current_tokens += tokens
        if current:
            batches.append(current)
        return batches

    # --- 내부 ----------------------------------------------------------------

    def _empty_vector(self) -> list[float]:
        value = 1.0 / math.sqrt(self.dimension)
        return [value] * self.dimension

    def close(self) -> None:
        """클라이언트의 HTTP 연결 풀을 닫는다(서빙 앱 종료 때). 클라이언트에 close가 없으면 무시."""
        close = getattr(self._client, "close", None)
        if callable(close):
            close()

    def _request_kwargs(self, batch: list[str], timeout_s: float | None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {"model": self.model, "input": batch, "encoding_format": "float"}
        if self.send_dimensions:
            kwargs["dimensions"] = self.dimension
        if timeout_s is not None:
            kwargs["timeout"] = timeout_s
        return kwargs

    def _embed_request(
        self, items: list[tuple[int, str]], timeout_s: float | None
    ) -> list[list[float]]:
        from housing_rag.llm.openai_errors import classify, retry_after_seconds

        batch = [t for _, t in items]
        attempt = 0
        while True:
            started = self._clock()
            try:
                response = self._client.embeddings.create(**self._request_kwargs(batch, timeout_s))
            except Exception as exc:
                kind = classify(exc)
                self._record(started, None, error_type=type(exc).__name__)
                if kind is None:
                    raise
                if kind == "fatal":
                    status = getattr(exc, "status_code", "?")
                    if status == 400 and len(items) == 1:
                        index, text = items[0]
                        raise EmbeddingRequestError(
                            f"입력 #{index} 거절(HTTP 400, model={self.model}): 입력당 토큰 한도 "
                            f"{self.max_input_tokens} 초과로 보인다 "
                            f"(토큰 상한 {self._count(text)}). 청크를 더 잘게 나눈다",
                            input_index=index,
                        ) from exc
                    raise EmbeddingRequestError(
                        f"임베딩 요청 실패(재시도 안 함): {type(exc).__name__} HTTP {status}, "
                        f"model={self.model}, 입력 {len(batch)}건"
                    ) from exc
                retry_after = retry_after_seconds(exc) if kind == "rate_limited" else None
                if attempt >= self.max_retries or (
                    retry_after is not None and retry_after > self.max_retry_after
                ):
                    if kind == "rate_limited":
                        raise RateLimited(
                            f"임베딩 요청 한도 초과: {attempt + 1}회 시도", retry_after
                        ) from exc
                    raise
                delay = min(self.max_delay, self.base_delay * (2**attempt))
                if retry_after is not None:
                    delay = max(delay, retry_after)
                self._sleep(delay)
                attempt += 1
                continue

            self._record(started, response)
            with self._lock:
                self.requests += 1
            return self._vectors(response, len(batch))

    def _vectors(self, response: Any, expected: int) -> list[list[float]]:
        data = sorted(response.data, key=lambda d: d.index)
        if [d.index for d in data] != list(range(expected)):
            raise EmbeddingRequestError(
                f"임베딩 응답 index가 입력과 맞지 않는다: {len(data)}건 / 입력 {expected}건"
            )
        vectors: list[list[float]] = []
        for item in data:
            vector = list(item.embedding)
            if len(vector) != self.dimension:
                raise EmbeddingRequestError(
                    f"임베딩 차원 {len(vector)} != 설정 {self.dimension} (model={self.model})"
                )
            norm = math.sqrt(sum(v * v for v in vector))
            if norm == 0.0:
                vectors.append(self._empty_vector())
            else:
                vectors.append([v / norm for v in vector])
        return vectors

    def _record(self, started: float, response: Any, error_type: str | None = None) -> None:
        if self._meter is None:
            return
        from housing_rag.llm.usage import embedding_usage_tokens

        self._meter.record(
            provider=self.provider,
            model=self.model,
            operation="embed",
            latency_ms=(self._clock() - started) * 1000,
            ok=error_type is None,
            error_type=error_type,
            response_model=getattr(response, "model", None),
            **embedding_usage_tokens(getattr(response, "usage", None)),
        )


# ---------------------------------------------------------------------------
# 로컬 임베딩 (sentence-transformers, 선택 설치 .[local-embed])
# ---------------------------------------------------------------------------


@dataclass
class LocalEmbeddingStats:
    texts: int = 0  # 임베딩한 텍스트 수
    truncated: int = 0  # max_seq_length를 넘어 잘린 텍스트 수(특수 토큰 포함 길이 기준)
    max_tokens_seen: int = 0  # 본 입력 중 가장 긴 토큰 수
    seconds: float = 0.0  # encode 벽시계 시간 합(모델 로드 제외)
    load_seconds: float = 0.0


class SentenceTransformerEmbedder:
    """sentence-transformers 모델(기본 BAAI/bge-m3, 1024차원)로 domain.Embedder를 구현한다.

    - sentence_transformers(와 torch)는 처음 embed()할 때 import·로드한다. 기본 설치와 배포
      번들은 torch 없이 이 모듈을 import할 수 있다.
    - normalize_embeddings=True: 단위 길이 벡터(코사인 = 내적).
    - device 기본 cpu. 모델은 eval 모드(드롭아웃 없음)라 같은 입력·같은 기계면 같은 벡터다.
      배치 구성(패딩 길이)이 다르면 부동소수 오차(~1e-6) 수준 차이만 날 수 있다.
    - max_seq_length: None이면 모델 기본값(bge-m3는 8192). 넘는 입력은 모델이 자르고,
      stats.truncated에 건수를 센다(원문은 기록하지 않는다).
    - HF_HUB_OFFLINE=1이면 로컬 캐시에서만 읽는다(huggingface_hub 동작). local_files_only=True로도
      같은 효과를 낼 수 있다.
    - model_factory: 테스트용. (model_name, device, local_files_only) → 모델 객체.
    """

    provider = "local"

    def __init__(
        self,
        model: str = "BAAI/bge-m3",
        *,
        dimension: int = 1024,
        batch_size: int = 16,
        max_seq_length: int | None = None,
        device: str = "cpu",
        local_files_only: bool = False,
        model_factory: Callable[[str, str, bool], Any] | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        seq_ok = max_seq_length is None or max_seq_length > 0
        if dimension <= 0 or batch_size <= 0 or not seq_ok:
            raise ValueError("dimension·batch_size·max_seq_length는 양수")
        self.model = model
        self.dimension = dimension
        self.batch_size = batch_size
        self.device = device
        self.local_files_only = local_files_only
        self._requested_max_seq_length = max_seq_length
        self._factory = model_factory or _load_sentence_transformer
        self._clock = clock
        self._model: Any = None
        self._lock = threading.Lock()
        self.stats = LocalEmbeddingStats()

    @property
    def max_seq_length(self) -> int | None:
        if self._model is not None:
            return self._model.max_seq_length
        return self._requested_max_seq_length

    @property
    def cache_namespace(self) -> str:
        # 잘림 길이가 바뀌면 벡터가 바뀐다 → 캐시 키에 넣는다(로드 전에는 요청값 또는 default).
        return (
            f"{self.provider}|{self.model}|{self.dimension}|"
            f"seq={self._requested_max_seq_length or 'default'}"
        )

    def _ensure_loaded(self) -> Any:
        with self._lock:
            if self._model is None:
                started = self._clock()
                model = self._factory(self.model, self.device, self.local_files_only)
                if self._requested_max_seq_length is not None:
                    model.max_seq_length = self._requested_max_seq_length
                dim = model.get_embedding_dimension()
                if dim != self.dimension:
                    raise ValueError(
                        f"{self.model} 임베딩 차원 {dim} != 설정 {self.dimension} (EMBEDDING_DIM)"
                    )
                self._model = model
                self.stats.load_seconds += self._clock() - started
            return self._model

    def count_truncated(self, texts: Sequence[str]) -> tuple[int, int]:
        """(max_seq_length를 넘는 텍스트 수, 가장 긴 토큰 수). 특수 토큰 포함."""
        model = self._ensure_loaded()
        limit = model.max_seq_length
        encoded = model.tokenizer(list(texts), add_special_tokens=True, verbose=False)
        lengths = [len(ids) for ids in encoded["input_ids"]]
        longest = max(lengths, default=0)
        if limit is None:
            return 0, longest
        return sum(1 for n in lengths if n > limit), longest

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        model = self._ensure_loaded()
        truncated, longest = self.count_truncated(texts)
        started = self._clock()
        with self._lock:  # 한 모델을 여러 스레드가 동시에 돌리지 않는다(CPU 스레드는 torch가 쓴다)
            vectors = model.encode(
                list(texts),
                batch_size=self.batch_size,
                normalize_embeddings=True,
                convert_to_numpy=True,
                show_progress_bar=False,
            )
            self.stats.texts += len(texts)
            self.stats.truncated += truncated
            self.stats.max_tokens_seen = max(self.stats.max_tokens_seen, longest)
            self.stats.seconds += self._clock() - started
        result = [[float(x) for x in row] for row in vectors]
        if any(len(v) != self.dimension for v in result):
            raise EmbeddingRequestError(f"{self.model} 출력 차원이 설정 {self.dimension}과 다르다")
        return result


def _load_sentence_transformer(model: str, device: str, local_files_only: bool) -> Any:
    try:
        from sentence_transformers import SentenceTransformer
    except ImportError as exc:  # 기본 설치에는 없다
        raise ImportError(
            'EMBEDDING_PROVIDER=local에는 선택 설치가 필요하다: pip install -e ".[local-embed]"'
        ) from exc
    import torch

    torch.manual_seed(0)  # 추론에는 난수가 없지만, 혹시 모를 초기화 경로까지 고정한다
    loaded = SentenceTransformer(model, device=device, local_files_only=local_files_only)
    loaded.eval()
    return loaded
