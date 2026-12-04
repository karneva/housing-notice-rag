"""임베딩: 테스트용 결정적 가짜 구현과, API 한도 안에서 돌리는 배치·동시성·재시도 래퍼.

임베딩 공급자는 아직 정하지 않았다(계획서 사전 준비 항목). 실제 공급자는 아래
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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass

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
