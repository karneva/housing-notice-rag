"""OpenAIEmbedder: 가짜 클라이언트(네트워크 없음). 응답은 실제 SDK 타입으로 만든다."""

from __future__ import annotations

import math
from typing import Any

import httpx2
import openai
import pytest
from openai.types import CreateEmbeddingResponse

from housing_rag.llm.usage import PriceTable, UsageMeter
from housing_rag.store.embedding import (
    EmbeddingRequestError,
    OpenAIEmbedder,
    RateLimited,
    utf8_token_upper_bound,
)

REQ = httpx2.Request("POST", "https://api.openai.com/v1/embeddings")


def _norm(v: list[float]) -> float:
    return math.sqrt(sum(x * x for x in v))


class FakeEmbeddings:
    """입력 텍스트마다 [len, 1, 0, ...] 같은 비정규화 벡터를 만든다. index는 뒤섞어 돌려준다."""

    def __init__(self, dim: int, failures: list[BaseException] | None = None) -> None:
        self.dim = dim
        self.failures = list(failures or [])
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> CreateEmbeddingResponse:
        self.calls.append(kwargs)
        if self.failures:
            raise self.failures.pop(0)
        texts = kwargs["input"]
        assert all(t for t in texts), "빈 문자열은 API로 보내면 안 된다"
        dim = kwargs.get("dimensions", self.dim)
        data = [
            {
                "object": "embedding",
                "index": i,
                "embedding": [float(len(t)), 1.0] + [0.0] * (dim - 2),
            }
            for i, t in enumerate(texts)
        ]
        data.reverse()  # 순서 보장은 index로 해야 한다
        tokens = sum(len(t) for t in texts)
        return CreateEmbeddingResponse.model_validate(
            {
                "object": "list",
                "model": kwargs["model"],
                "data": data,
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            }
        )


class FakeClient:
    def __init__(self, dim: int = 8, failures: list[BaseException] | None = None) -> None:
        self.embeddings = FakeEmbeddings(dim, failures)


def make(client: FakeClient, **kwargs: Any) -> tuple[OpenAIEmbedder, list[float]]:
    sleeps: list[float] = []
    kwargs.setdefault("dimension", 8)
    embedder = OpenAIEmbedder(client, model="text-embedding-3-small", sleep=sleeps.append, **kwargs)
    return embedder, sleeps


def rate_limited(headers: dict[str, str]) -> openai.RateLimitError:
    return openai.RateLimitError(
        "rl", response=httpx2.Response(429, headers=headers, request=REQ), body=None
    )


def test_order_dimensions_and_normalisation() -> None:
    client = FakeClient()
    embedder, _ = make(client, dimension=8)
    texts = ["가", "가나다", "가나"]

    vectors = embedder.embed(texts)

    assert [len(v) for v in vectors] == [8, 8, 8]
    assert all(_norm(v) == pytest.approx(1.0) for v in vectors)
    # 입력 순서 보존: 첫 성분은 len(t)/sqrt(len(t)^2+1)
    expected = [n / math.sqrt(n * n + 1) for n in (1, 3, 2)]
    assert [v[0] for v in vectors] == pytest.approx(expected)
    call = client.embeddings.calls[0]
    assert call["dimensions"] == 8
    assert call["encoding_format"] == "float"
    assert call["model"] == "text-embedding-3-small"


def test_send_dimensions_can_be_disabled_for_older_models() -> None:
    client = FakeClient()
    embedder, _ = make(client, send_dimensions=False)
    embedder.embed(["a"])
    assert "dimensions" not in client.embeddings.calls[0]


def test_batches_by_input_count() -> None:
    client = FakeClient()
    embedder, _ = make(client, max_inputs=2)

    vectors = embedder.embed([f"t{i}" for i in range(5)])

    assert [len(c["input"]) for c in client.embeddings.calls] == [2, 2, 1]
    assert len(vectors) == 5 and embedder.requests == 3


def test_batches_by_token_budget_using_utf8_upper_bound() -> None:
    client = FakeClient()
    # "가나다"는 UTF-8 9바이트 → 토큰 상한 9. 예산 20이면 요청당 2개.
    embedder, _ = make(client, max_request_tokens=20)
    embedder.embed(["가나다", "가나다", "가나다", "a"])
    assert [c["input"] for c in client.embeddings.calls] == [["가나다", "가나다"], ["가나다", "a"]]
    assert utf8_token_upper_bound("가나다") == 9


def test_single_input_over_request_budget_is_a_clear_error() -> None:
    embedder, _ = make(FakeClient(), max_request_tokens=5)
    with pytest.raises(EmbeddingRequestError, match="#1"):
        embedder.embed(["ok", "가나다"])


def test_empty_strings_are_not_sent_and_get_fixed_unit_vector() -> None:
    client = FakeClient()
    embedder, _ = make(client, dimension=4)

    vectors = embedder.embed(["", "가나", "   "])

    assert client.embeddings.calls[0]["input"] == ["가나"]
    assert vectors[0] == vectors[2] == pytest.approx([0.5, 0.5, 0.5, 0.5])
    assert _norm(vectors[1]) == pytest.approx(1.0)
    assert embedder.empty_inputs == 2


def test_all_empty_makes_no_request() -> None:
    client = FakeClient()
    embedder, _ = make(client)
    assert len(embedder.embed(["", ""])) == 2
    assert embedder.embed([]) == []
    assert client.embeddings.calls == []


def test_rate_limit_retry_honours_retry_after() -> None:
    client = FakeClient(failures=[rate_limited({"retry-after-ms": "2500"}), rate_limited({})])
    embedder, sleeps = make(client, base_delay=0.5)

    vectors = embedder.embed(["a", "b"])

    assert len(vectors) == 2
    assert sleeps == [2.5, 1.0]  # Retry-After 우선, 그다음 지수 백오프(0.5*2)
    assert len(client.embeddings.calls) == 3


def test_transient_errors_retry_then_surface() -> None:
    client = FakeClient(failures=[openai.APITimeoutError(request=REQ)] * 3)
    embedder, sleeps = make(client, max_retries=2, base_delay=0.1)
    with pytest.raises(openai.APITimeoutError):
        embedder.embed(["a"])
    assert sleeps == [0.1, 0.2]


def test_rate_limit_exhausted_raises_rate_limited() -> None:
    client = FakeClient(failures=[rate_limited({"retry-after": "1"})] * 2)
    embedder, _ = make(client, max_retries=1)
    with pytest.raises(RateLimited) as info:
        embedder.embed(["a"])
    assert info.value.retry_after == 1.0


def test_retry_after_too_long_raises_without_waiting() -> None:
    client = FakeClient(failures=[rate_limited({"retry-after": "600"})])
    embedder, sleeps = make(client, max_retry_after=120)
    with pytest.raises(RateLimited):
        embedder.embed(["a"])
    assert sleeps == []


def test_deterministic_failure_is_not_retried_and_hides_input() -> None:
    bad = openai.BadRequestError("too long", response=httpx2.Response(400, request=REQ), body=None)
    client = FakeClient(failures=[bad])
    embedder, sleeps = make(client)
    with pytest.raises(EmbeddingRequestError) as info:
        embedder.embed(["비밀 가구 조건 문장"])
    assert "HTTP 400" in str(info.value) and "비밀" not in str(info.value)
    assert sleeps == [] and len(client.embeddings.calls) == 1


def test_dimension_mismatch_is_detected() -> None:
    client = FakeClient()
    embedder, _ = make(client, dimension=8, send_dimensions=False)
    client.embeddings.dim = 6
    with pytest.raises(EmbeddingRequestError, match="차원"):
        embedder.embed(["a"])


def test_usage_meter_records_actual_tokens_and_cost() -> None:
    meter = UsageMeter(
        PriceTable.from_dict({"openai": {"text-embedding-3-small": {"input": 0.02}}})
    )
    embedder, _ = make(FakeClient(), meter=meter, max_inputs=2)
    embedder.embed(["abc", "de", "f"])

    recs = meter.records
    assert [r.input_tokens for r in recs] == [5, 1]
    assert all(r.operation == "embed" and r.output_tokens == 0 for r in recs)
    assert meter.total_cost() == pytest.approx(6 * 0.02 / 1_000_000)


def test_inputs_that_may_exceed_per_input_limit_are_sent_alone() -> None:
    client = FakeClient()
    embedder, _ = make(client, max_input_tokens=10)
    long_text = "가" * 4  # 12바이트 > 10
    embedder.embed(["a", "b", long_text, "c"])
    assert [c["input"] for c in client.embeddings.calls] == [["a", "b"], [long_text], ["c"]]


def test_per_input_400_identifies_index_without_text() -> None:
    bad = openai.BadRequestError(
        "maximum context length", response=httpx2.Response(400, request=REQ), body=None
    )
    client = FakeClient(failures=[bad])
    embedder, _ = make(client, max_input_tokens=10)
    long_text = "육아휴직" * 2
    with pytest.raises(EmbeddingRequestError) as info:
        embedder.embed([long_text, "a"])
    assert info.value.input_index == 0
    assert "#0" in str(info.value) and long_text not in str(info.value)


def test_multi_input_400_has_no_index() -> None:
    bad = openai.BadRequestError("bad", response=httpx2.Response(400, request=REQ), body=None)
    client = FakeClient(failures=[bad])
    embedder, _ = make(client)
    with pytest.raises(EmbeddingRequestError) as info:
        embedder.embed(["a", "b"])
    assert info.value.input_index is None
