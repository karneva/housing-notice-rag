"""CachedEmbedder + SqliteEmbeddingCache: 디스크 캐시(tmp_path), 네트워크 없음."""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx2
import openai
import pytest

from housing_rag.store.embedding import EmbeddingRequestError, HashingEmbedder, OpenAIEmbedder
from housing_rag.store.embedding_cache import (
    CachedEmbedder,
    SqliteEmbeddingCache,
    as_float32,
    cache_key,
    namespace_of,
    normalise_text,
)

REQ = httpx2.Request("POST", "https://api.openai.com/v1/embeddings")


class CountingEmbedder:
    """HashingEmbedder를 감싸 호출을 센다. fail_on_call번째 호출에서 실패한다."""

    provider = "fake"
    model = "count-1"

    def __init__(
        self, dimension: int = 16, fail_on_call: int | None = None, delay: float = 0.0
    ) -> None:
        self.dimension = dimension
        self.delay = delay
        self._inner = HashingEmbedder(dimension)
        self.calls: list[list[str]] = []
        self.fail_on_call = fail_on_call
        self._lock = threading.Lock()

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        with self._lock:
            self.calls.append(list(texts))
            n = len(self.calls)
        if self.fail_on_call is not None and n == self.fail_on_call:
            raise RuntimeError("boom")
        time.sleep(self.delay)
        return self._inner.embed(texts)


@pytest.fixture
def cache(tmp_path: Path) -> SqliteEmbeddingCache:
    with SqliteEmbeddingCache(tmp_path / "c" / "emb.sqlite") as c:
        yield c


def test_hits_and_misses_and_order(cache: SqliteEmbeddingCache) -> None:
    inner = CountingEmbedder()
    emb = CachedEmbedder(inner, cache)
    texts = ["가", "나", "가", "다"]

    first = emb.embed(texts)
    assert emb.stats.misses == 3 and emb.stats.hits == 0  # 같은 텍스트는 한 번만 계산
    assert inner.calls == [["가", "나", "다"]]
    assert first[0] == first[2]

    second = emb.embed(["다", "가", "라"])
    assert emb.stats.hits == 2 and emb.stats.misses == 4
    assert inner.calls[-1] == ["라"]
    assert second[0] == first[3] and second[1] == first[0]
    assert len(cache) == 4


def test_miss_and_hit_return_identical_float32_values(cache: SqliteEmbeddingCache) -> None:
    emb = CachedEmbedder(CountingEmbedder(), cache)
    miss = emb.embed(["신혼부부 특별공급"])[0]
    hit = emb.embed(["신혼부부 특별공급"])[0]
    assert miss == hit
    raw = HashingEmbedder(16).embed(["신혼부부 특별공급"])[0]
    assert miss == as_float32(raw)
    assert miss == pytest.approx(raw, abs=1e-7)


def test_key_includes_provider_model_dims_and_normalises_text() -> None:
    assert normalise_text("  신혼부부\n\t특별공급 ") == "신혼부부 특별공급"
    k = cache_key("openai|text-embedding-3-small|1536", "가 나")
    assert k == cache_key("openai|text-embedding-3-small|1536", " 가\n나 ")
    assert k != cache_key("openai|text-embedding-3-small|512", "가 나")
    assert k != cache_key("openai|text-embedding-3-large|1536", "가 나")
    assert k != cache_key("local|text-embedding-3-small|1536", "가 나")
    assert len(k) == 32


def test_namespace_of_known_embedders() -> None:
    oe = OpenAIEmbedder(object(), model="text-embedding-3-small", dimension=512)
    assert namespace_of(oe) == "openai|text-embedding-3-small|512"
    assert namespace_of(CountingEmbedder(8)) == "fake|count-1|8"


def test_late_batch_failure_keeps_earlier_batches(cache: SqliteEmbeddingCache) -> None:
    inner = CountingEmbedder(fail_on_call=3)
    emb = CachedEmbedder(inner, cache, batch_size=2)
    texts = [f"청크 {i}" for i in range(6)]

    with pytest.raises(RuntimeError, match="boom"):
        emb.embed(texts)
    assert len(cache) == 4  # 앞 두 배치는 이미 디스크에
    assert emb.stats.failed_batches == 1

    inner.fail_on_call = None
    emb.embed(texts)
    assert inner.calls[-1] == ["청크 4", "청크 5"]  # 실패한 곳부터 이어서
    assert emb.stats.hits == 4


def test_concurrent_batches_cancel_pending_after_failure(cache: SqliteEmbeddingCache) -> None:
    inner = CountingEmbedder(fail_on_call=1, delay=0.01)
    emb = CachedEmbedder(inner, cache, batch_size=1, max_concurrency=2)
    with pytest.raises(RuntimeError):
        emb.embed([f"t{i}" for i in range(50)])
    assert len(inner.calls) < 50  # 남은 배치는 취소
    assert len(cache) == len(inner.calls) - 1  # 성공한 것은 모두 저장


def test_concurrent_success_preserves_order(cache: SqliteEmbeddingCache) -> None:
    emb = CachedEmbedder(CountingEmbedder(), cache, batch_size=3, max_concurrency=4)
    texts = [f"문장 {i}" for i in range(20)]
    assert emb.embed(texts) == [as_float32(v) for v in HashingEmbedder(16).embed(texts)]


def test_no_raw_text_on_disk(tmp_path: Path) -> None:
    path = tmp_path / "emb.sqlite"
    with SqliteEmbeddingCache(path) as c:
        CachedEmbedder(CountingEmbedder(), c).embed(["배우자 육아휴직 소득 증빙"])
    conn = sqlite3.connect(path)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(embeddings)")]
    assert cols == ["key", "dim", "vec"]
    conn.close()
    for f in tmp_path.iterdir():
        data = f.read_bytes()
        assert "육아휴직".encode() not in data and "배우자".encode() not in data


def test_concurrent_reader_while_writing(tmp_path: Path) -> None:
    path = tmp_path / "emb.sqlite"
    writer = SqliteEmbeddingCache(path)
    reader = SqliteEmbeddingCache(path)  # 다른 연결(다른 프로세스와 같은 조건)
    try:
        emb = CachedEmbedder(CountingEmbedder(), writer)
        stop = threading.Event()
        seen: list[int] = []

        def read() -> None:
            while not stop.is_set():
                seen.append(len(reader))

        t = threading.Thread(target=read)
        t.start()
        for i in range(20):
            emb.embed([f"x{i}-{j}" for j in range(10)])
        stop.set()
        t.join()
        assert len(reader) == 200 and seen
        assert reader.get_many([cache_key(emb.namespace, "x0-0")])
    finally:
        writer.close()
        reader.close()


# --- OpenAIEmbedder와 함께: 입력당 토큰 한도 400의 위치 ---------------------------


class Fake400ForLong:
    """입력 하나라도 limit 바이트를 넘으면 400(입력당 한도)으로 거절한다."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.calls: list[list[str]] = []

    def create(self, **kwargs: Any) -> Any:
        from openai.types import CreateEmbeddingResponse

        texts = kwargs["input"]
        self.calls.append(texts)
        if any(len(t.encode()) > self.limit for t in texts):
            raise openai.BadRequestError(
                "maximum context length", response=httpx2.Response(400, request=REQ), body=None
            )
        dim = kwargs["dimensions"]
        return CreateEmbeddingResponse.model_validate(
            {
                "object": "list",
                "model": kwargs["model"],
                "data": [
                    {"object": "embedding", "index": i, "embedding": [1.0] + [0.0] * (dim - 1)}
                    for i in range(len(texts))
                ],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            }
        )


def test_cached_openai_reports_offending_index_and_keeps_others(
    cache: SqliteEmbeddingCache,
) -> None:
    fake = Fake400ForLong(limit=60)
    client = type("C", (), {"embeddings": fake})()
    inner = OpenAIEmbedder(client, model="text-embedding-3-small", dimension=4, max_input_tokens=50)
    emb = CachedEmbedder(inner, cache)
    long_text = "가" * 30  # 90바이트 > 상한 50 → 혼자 요청, API 한도 60도 넘음
    texts = ["a", "b", "c", long_text, "d"]

    with pytest.raises(EmbeddingRequestError) as info:
        emb.embed(texts)

    assert info.value.input_index == 3
    assert "#3" in str(info.value) and long_text not in str(info.value)
    assert fake.calls[0] == ["a", "b", "c"] and fake.calls[1] == [long_text]
    assert len(cache) == 3  # 앞 배치는 저장, 실패 뒤 배치는 아직


def test_index_is_remapped_to_callers_positions(cache: SqliteEmbeddingCache) -> None:
    fake = Fake400ForLong(limit=60)
    client = type("C", (), {"embeddings": fake})()
    inner = OpenAIEmbedder(client, model="text-embedding-3-small", dimension=4, max_input_tokens=50)
    emb = CachedEmbedder(inner, cache)
    emb.embed(["a", "b"])  # 캐시에 미리
    long_text = "나" * 30
    with pytest.raises(EmbeddingRequestError) as info:
        emb.embed(["a", "b", "z", long_text])
    assert info.value.input_index == 3  # inner가 본 위치(1)가 아니라 호출자 위치
