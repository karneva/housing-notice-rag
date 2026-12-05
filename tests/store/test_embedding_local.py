"""SentenceTransformerEmbedder.

기본 실행: 가짜 모델(torch 없음). 실제 BAAI/bge-m3를 읽는 테스트는 slow 표시
(`pytest -m slow tests/store/test_embedding_local.py`, 로컬 HF 캐시 필요).
"""

from __future__ import annotations

import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from housing_rag.llm.settings import LLMSettings, build_embedder
from housing_rag.store.embedding import SentenceTransformerEmbedder
from housing_rag.store.embedding_cache import CachedEmbedder


class FakeTokenizer:
    def __call__(self, texts: list[str], **kwargs: Any) -> dict[str, list[list[int]]]:
        assert kwargs.get("add_special_tokens") is True
        return {"input_ids": [[0] * (len(t) + 2) for t in texts]}  # 글자당 1토큰 + CLS/SEP


class FakeModel:
    def __init__(self, dim: int = 4) -> None:
        self.dim = dim
        self.max_seq_length = 8
        self.tokenizer = FakeTokenizer()
        self.encode_kwargs: list[dict[str, Any]] = []

    def get_embedding_dimension(self) -> int:
        return self.dim

    def encode(self, texts: list[str], **kwargs: Any) -> list[list[float]]:
        self.encode_kwargs.append(kwargs)
        out = []
        for t in texts:
            v = [float(len(t)), 1.0] + [0.0] * (self.dim - 2)
            n = math.sqrt(sum(x * x for x in v))
            out.append([x / n for x in v])
        return out


def factory(model: FakeModel, calls: list[tuple[str, str, bool]]):
    def make(name: str, device: str, local_only: bool) -> FakeModel:
        calls.append((name, device, local_only))
        return model

    return make


def test_lazy_load_options_and_truncation_counts() -> None:
    model, calls = FakeModel(), []
    emb = SentenceTransformerEmbedder(
        dimension=4, batch_size=7, max_seq_length=6, model_factory=factory(model, calls)
    )
    assert calls == []  # 생성만으로는 로드하지 않는다
    vectors = emb.embed(["가나", "가나다라마"])  # 토큰 4, 7 → 7 > 6 이면 잘림
    assert calls == [("BAAI/bge-m3", "cpu", False)]
    assert model.max_seq_length == 6  # 설정값 적용
    kw = model.encode_kwargs[0]
    assert kw["normalize_embeddings"] is True and kw["batch_size"] == 7
    assert emb.stats.truncated == 1 and emb.stats.max_tokens_seen == 7 and emb.stats.texts == 2
    assert all(abs(math.sqrt(sum(x * x for x in v)) - 1) < 1e-9 for v in vectors)
    emb.embed(["가"])
    assert len(calls) == 1  # 한 번만 로드


def test_model_default_max_seq_length_when_unset() -> None:
    model = FakeModel()
    emb = SentenceTransformerEmbedder(dimension=4, model_factory=factory(model, []))
    emb.embed(["가" * 10])  # 12 > 모델 기본 8
    assert emb.max_seq_length == 8 and emb.stats.truncated == 1


def test_dimension_mismatch_is_an_error() -> None:
    emb = SentenceTransformerEmbedder(dimension=1024, model_factory=factory(FakeModel(4), []))
    with pytest.raises(ValueError, match="EMBEDDING_DIM"):
        emb.embed(["가"])


def test_cache_namespace_includes_seq_length() -> None:
    a = SentenceTransformerEmbedder(dimension=4, max_seq_length=512)
    b = SentenceTransformerEmbedder(dimension=4)
    assert a.cache_namespace == "local|BAAI/bge-m3|4|seq=512"
    assert a.cache_namespace != b.cache_namespace


def test_settings_local_provider(tmp_path: Path) -> None:
    s = LLMSettings.from_env(
        {"EMBEDDING_PROVIDER": "local", "LOCAL_EMBEDDING_BATCH_SIZE": "8"}, env_file=None
    )
    assert s.embedding_provider == "local" and s.embedding_dim == 1024
    assert s.local_embedding_model == "BAAI/bge-m3" and s.local_embedding_batch_size == 8
    model = FakeModel(1024)
    emb = build_embedder(s, client=factory(model, []))
    assert isinstance(emb, SentenceTransformerEmbedder)  # 주입 → 기본 캐시 없음
    assert emb.batch_size == 8

    s = LLMSettings.from_env(
        {
            "EMBEDDING_PROVIDER": "local",
            "EMBEDDING_CACHE_PATH": str(tmp_path / "e.sqlite"),
            "LOCAL_EMBEDDING_MAX_SEQ_LENGTH": "512",
        },
        env_file=None,
    )
    emb = build_embedder(s, client=factory(model, []))
    assert isinstance(emb, CachedEmbedder)
    assert emb.namespace == "local|BAAI/bge-m3|1024|seq=512"


def test_importing_modules_does_not_import_torch() -> None:
    code = (
        "import sys, housing_rag.store.embedding, housing_rag.store.embedding_cache, "
        "housing_rag.llm.settings;"
        "assert 'torch' not in sys.modules and 'sentence_transformers' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


# --- 실제 모델 (slow) ---------------------------------------------------------------


@pytest.fixture(scope="module")
def bge() -> SentenceTransformerEmbedder:
    pytest.importorskip("sentence_transformers")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    emb = SentenceTransformerEmbedder("BAAI/bge-m3", batch_size=4, local_files_only=True)
    try:
        emb.embed(["warm up"])
    except OSError as exc:  # 로컬 HF 캐시에 없음
        pytest.skip(f"bge-m3 로컬 가중치 없음: {type(exc).__name__}")
    return emb


@pytest.mark.slow
def test_real_bge_m3_normalised_deterministic_and_semantic(
    bge: SentenceTransformerEmbedder,
) -> None:
    texts = ["신혼부부 특별공급 소득 기준", "신혼부부 특공 소득 요건", "버스 노선 정류장 위치"]
    a = bge.embed(texts)
    b = bge.embed(list(reversed(texts)))[::-1]  # 다른 배치 구성
    assert all(len(v) == 1024 for v in a)
    assert all(abs(math.sqrt(sum(x * x for x in v)) - 1) < 1e-4 for v in a)
    assert bge.embed(texts) == a  # 같은 입력·같은 배치 → 같은 값
    for u, v in zip(a, b, strict=True):
        assert max(abs(x - y) for x, y in zip(u, v, strict=True)) < 1e-4

    def cos(u: list[float], v: list[float]) -> float:
        return sum(x * y for x, y in zip(u, v, strict=True))

    assert cos(a[0], a[1]) > cos(a[0], a[2])


@pytest.mark.slow
def test_real_bge_m3_reports_truncation() -> None:
    pytest.importorskip("sentence_transformers")
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    emb = SentenceTransformerEmbedder("BAAI/bge-m3", max_seq_length=16, local_files_only=True)
    try:
        emb.embed(["짧은 문장", "청약 공고 " * 40])
    except OSError as exc:
        pytest.skip(f"bge-m3 로컬 가중치 없음: {type(exc).__name__}")
    assert emb.max_seq_length == 16
    assert emb.stats.truncated == 1 and emb.stats.max_tokens_seen > 16
