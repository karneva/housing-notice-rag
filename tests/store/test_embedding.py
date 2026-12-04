import math
import threading
import time

import pytest

from housing_rag.store.embedding import (
    BatchingEmbedder,
    HashingEmbedder,
    RateLimited,
    estimate_tokens,
)

# --- HashingEmbedder ---------------------------------------------------------


def _cos(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_hashing_embedder_deterministic_and_unit_norm():
    embedder = HashingEmbedder(dimension=32)
    first = embedder.embed(["신혼부부 특별공급 소득 기준", ""])
    second = HashingEmbedder(dimension=32).embed(["신혼부부 특별공급 소득 기준", ""])

    assert first == second
    for vector in first:
        assert len(vector) == 32
        assert math.sqrt(sum(v * v for v in vector)) == pytest.approx(1.0)


def test_hashing_embedder_lexical_overlap_is_closer():
    embedder = HashingEmbedder(dimension=256)
    query, near, far = embedder.embed(
        ["신혼부부 특별공급 소득", "신혼부부 특별공급 소득 기준표", "버스 노선 정류장 순서"]
    )
    assert _cos(query, near) > _cos(query, far)


def test_estimate_tokens():
    assert estimate_tokens("") == 1
    assert estimate_tokens("abc") == 2  # ceil(3/2)
    assert estimate_tokens("가나다라") == 2


# --- BatchingEmbedder --------------------------------------------------------


class RecordingInner:
    """텍스트 "t<i>"를 [i]로 임베딩하고 받은 배치를 기록한다."""

    dimension = 1

    def __init__(self, failures: list[Exception] | None = None):
        self.batches: list[list[str]] = []
        self._failures = list(failures or [])
        self._lock = threading.Lock()

    def embed(self, texts):
        with self._lock:
            self.batches.append(list(texts))
            if self._failures:
                raise self._failures.pop(0)
        return [[float(t[1:])] for t in texts]


def test_batches_preserve_order_and_record_stats():
    inner = RecordingInner()
    clock_values = iter([10.0, 12.5])
    embedder = BatchingEmbedder(
        inner,
        batch_size=4,
        max_concurrency=2,
        price_per_1k_tokens=0.5,
        token_counter=len,
        clock=lambda: next(clock_values),
    )
    texts = [f"t{i}" for i in range(10)]  # 글자 수: t0~t9 각 2 -> 20 토큰

    vectors = embedder.embed(texts)

    assert vectors == [[float(i)] for i in range(10)]
    assert sorted(len(b) for b in inner.batches) == [2, 4, 4]
    assert embedder.dimension == 1
    stats = embedder.stats
    assert stats.calls == 3
    assert stats.texts == 10
    assert stats.tokens == 20
    assert stats.estimated_cost == pytest.approx(20 / 1000 * 0.5)  # 0.01
    assert stats.seconds == pytest.approx(2.5)
    assert stats.rate_limited == 0


def test_retries_with_exponential_backoff():
    inner = RecordingInner(failures=[RateLimited(), RateLimited()])
    sleeps: list[float] = []
    embedder = BatchingEmbedder(
        inner, batch_size=8, max_concurrency=1, base_delay=0.5, sleep=sleeps.append
    )

    assert embedder.embed(["t1", "t2"]) == [[1.0], [2.0]]
    assert sleeps == [0.5, 1.0]  # 0.5 * 2**0, 0.5 * 2**1
    assert embedder.stats.calls == 3
    assert embedder.stats.rate_limited == 2
    assert embedder.stats.texts == 2


def test_retry_after_overrides_shorter_backoff():
    inner = RecordingInner(failures=[RateLimited(retry_after=5.0)])
    sleeps: list[float] = []
    embedder = BatchingEmbedder(inner, base_delay=0.5, sleep=sleeps.append)
    embedder.embed(["t1"])
    assert sleeps == [5.0]


def test_retry_after_is_capped_by_max_retry_after():
    embedder = BatchingEmbedder(RecordingInner(), max_delay=30.0, max_retry_after=60.0)
    # 1시간 대기 요구도 60초를 넘지 않는다
    assert embedder.backoff_delay(0, retry_after=3600.0) == 60.0
    # 상한 이하의 요구는 그대로 따른다
    assert embedder.backoff_delay(0, retry_after=45.0) == 45.0


def test_too_long_retry_after_raises_without_sleeping():
    inner = RecordingInner(failures=[RateLimited(retry_after=3600.0)])
    sleeps: list[float] = []
    embedder = BatchingEmbedder(inner, max_retry_after=120.0, sleep=sleeps.append)
    with pytest.raises(RateLimited):
        embedder.embed(["t1"])
    assert sleeps == []
    assert embedder.stats.calls == 1


def test_gives_up_after_max_retries():
    inner = RecordingInner(failures=[RateLimited()] * 10)
    sleeps: list[float] = []
    embedder = BatchingEmbedder(inner, max_retries=2, base_delay=1.0, sleep=sleeps.append)

    with pytest.raises(RateLimited):
        embedder.embed(["t1"])
    assert sleeps == [1.0, 2.0]
    assert embedder.stats.calls == 3  # 최초 1회 + 재시도 2회
    assert embedder.stats.texts == 0
    assert embedder.stats.estimated_cost == 0.0


def test_other_errors_are_not_retried():
    inner = RecordingInner(failures=[RuntimeError("boom")])
    sleeps: list[float] = []
    embedder = BatchingEmbedder(inner, sleep=sleeps.append)
    with pytest.raises(RuntimeError):
        embedder.embed(["t1"])
    assert sleeps == []
    assert embedder.stats.calls == 1


def test_backoff_delay_is_capped():
    embedder = BatchingEmbedder(RecordingInner(), base_delay=0.5, max_delay=30.0)
    assert embedder.backoff_delay(0) == 0.5
    assert embedder.backoff_delay(3) == 4.0
    assert embedder.backoff_delay(10) == 30.0  # 0.5 * 1024 = 512 -> 상한 30


def test_jitter_stays_within_bounds():
    embedder = BatchingEmbedder(RecordingInner(), base_delay=1.0, jitter=True)
    for _ in range(20):
        assert 0.0 <= embedder.backoff_delay(2) <= 4.0


def test_concurrency_is_limited():
    """Barrier(3): 정확히 3개가 동시에 들어와야 통과 -> 3개까지 병렬로 돈다는 증거.
    active 카운터: 3개를 넘은 적이 없다는 증거."""
    barrier = threading.Barrier(3, timeout=5)
    lock = threading.Lock()
    active = 0
    max_active = 0

    class SlowInner:
        dimension = 1

        def embed(self, texts):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            barrier.wait()
            time.sleep(0.01)
            with lock:
                active -= 1
            return [[float(t[1:])] for t in texts]

    embedder = BatchingEmbedder(SlowInner(), batch_size=1, max_concurrency=3)
    vectors = embedder.embed([f"t{i}" for i in range(6)])

    assert vectors == [[float(i)] for i in range(6)]
    assert max_active == 3


def test_wrong_vector_count_is_an_error():
    class BadInner:
        dimension = 1

        def embed(self, texts):
            return [[0.0]]

    with pytest.raises(ValueError):
        BatchingEmbedder(BadInner()).embed(["a", "b"])


def test_empty_input():
    embedder = BatchingEmbedder(RecordingInner())
    assert embedder.embed([]) == []
    assert embedder.stats.calls == 0
