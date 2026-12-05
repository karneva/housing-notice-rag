"""composition.check_stored_embedding: 적재 쪽이 기록한 임베딩 출처와 다르면 거절한다."""

from __future__ import annotations

import logging
from contextlib import contextmanager

import pytest

import housing_rag.composition as comp
from housing_rag.llm.settings import LLMSettings


def compatible_bge() -> LLMSettings:
    return LLMSettings(
        embedding_provider="openai_compatible",
        embedding_dim=1024,
        embedding_base_url="https://api.deepinfra.com/v1/openai",
        compatible_embedding_model="BAAI/bge-m3",
    )


def meta(provider: str | None, model: str | None, dim: int) -> dict[str, str]:
    out = {"embedding_dim": str(dim), "embedding_storage": "vector"}
    if provider is not None:
        out["embedding_provider"] = provider
    if model is not None:
        out["embedding_model"] = model
    return out


def test_provider_mismatch_with_same_model_name_is_refused() -> None:
    # 같은 이름·차원이어도 OpenAI 공식 모델 공간과 로컬 공간은 다르다
    serving = LLMSettings(embedding_provider="openai", embedding_dim=1536)
    with pytest.raises(comp.EmbeddingModelMismatch, match="local:text-embedding-3-small"):
        comp.check_stored_embedding(meta("local", "text-embedding-3-small", 1536), serving)


def test_model_mismatch_is_refused_not_just_warned(caplog: pytest.LogCaptureFixture) -> None:
    serving = LLMSettings(embedding_provider="local", embedding_dim=1024)
    caplog.set_level(logging.WARNING, logger="housing_rag")
    with pytest.raises(comp.EmbeddingModelMismatch):
        comp.check_stored_embedding(meta("openai", "text-embedding-3-large", 1024), serving)
    with pytest.raises(comp.EmbeddingModelMismatch):
        comp.check_stored_embedding(meta("openai_compatible", "intfloat/e5", 1024), serving)


def test_same_open_model_local_and_hosted_are_accepted() -> None:
    comp.check_stored_embedding(meta("local", "BAAI/bge-m3", 1024), compatible_bge())
    cloudflare = LLMSettings(
        embedding_provider="openai_compatible",
        embedding_dim=1024,
        embedding_base_url="https://api.cloudflare.com/client/v4/accounts/a/ai/v1",
        compatible_embedding_model="@cf/baai/bge-m3",
    )
    comp.check_stored_embedding(meta("local", "BAAI/bge-m3", 1024), cloudflare)
    local = LLMSettings(embedding_provider="local", embedding_dim=1024)
    comp.check_stored_embedding(meta("openai_compatible", "@cf/baai/bge-m3", 1024), local)
    assert comp.embedding_identity(compatible_bge()) == "openai_compatible:BAAI/bge-m3"


def test_dim_is_still_checked_first() -> None:
    with pytest.raises(comp.EmbeddingDimMismatch):
        comp.check_stored_embedding(meta("local", "BAAI/bge-m3", 512), compatible_bge())


def test_missing_identity_only_warns(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="housing_rag")
    comp.check_stored_embedding(meta(None, None, 1024), compatible_bge())
    assert any("no embedding_model" in r.getMessage() for r in caplog.records)


def test_hashing_db_refused_for_real_embedder() -> None:
    stored = meta("hashing", "hashing", 1024)
    with pytest.raises(comp.EmbeddingModelMismatch):
        comp.check_stored_embedding(stored, compatible_bge())
    hashing = LLMSettings(embedding_provider="hashing", embedding_dim=1024)
    comp.check_stored_embedding(stored, hashing)


class _Conn:
    def __init__(self, rows):
        self.rows = rows
        self.sql = ""

    def execute(self, sql, *_args):
        self.sql = sql
        return self

    def fetchall(self):
        return self.rows


def test_stored_meta_reads_provider_key() -> None:
    conn = _Conn(
        [
            ("embedding_dim", "1024"),
            ("embedding_provider", "local"),
            ("embedding_model", "BAAI/bge-m3"),
        ]
    )

    @contextmanager
    def factory():
        yield conn

    got = comp.stored_embedding_meta(factory)
    assert got["embedding_provider"] == "local"
    assert "'embedding_provider'" in conn.sql
    comp.check_stored_embedding(got, compatible_bge())
