"""deploy.publish가 임베딩 출처(schema_meta)를 원격으로 복사하고, 다른 공간이면 거부한다."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from housing_rag.deploy import publish as pub
from housing_rag.domain import (
    META_REGION,
    BlockKind,
    Chunk,
    ChunkVersion,
    DocumentKind,
    SourceDocument,
)
from housing_rag.store import repository as repo
from housing_rag.store.embedding import HashingEmbedder

pytestmark = pytest.mark.integration

DIM = 16
EMBEDDER = HashingEmbedder(DIM)
SINCE = date(2026, 1, 1)
QUIET = {"log": lambda _message: None}


def _seed(conn, *, identity: tuple[str, str] | None, text: str = "신혼부부 특별공급") -> None:
    repo.apply_migrations(conn, DIM)
    if identity is not None:
        repo.set_embedding_identity(conn, *identity, dim=DIM)
    doc = SourceDocument(
        notice_id="N1",
        document_id="D1",
        kind=DocumentKind.ORIGINAL,
        source_url="https://example.invalid/D1.pdf",
        source_name="청약홈",
        base_date=date(2026, 3, 2),
        collected_at=datetime(2026, 3, 2, 9, tzinfo=UTC),
        checksum="sha-D1",
        path="/snapshots/D1.pdf",
    )
    chunk = Chunk(
        chunk_key="N1:1:0",
        notice_id="N1",
        document_id="D1",
        page=1,
        item_no="1",
        kind=BlockKind.TEXT,
        heading="1항",
        text=text,
        content_hash=f"h-{len(text)}",
        metadata={META_REGION: "세종특별자치시"},
    )
    repo.upsert_documents(conn, [doc])
    repo.begin_batch(conn, "b1")
    repo.upsert_chunk_versions(conn, "b1", [ChunkVersion(chunk, 1)], EMBEDDER.embed([text]))
    repo.mark_batch_validated(conn, "b1")
    assert repo.publish_batch(conn, "b1").published


def _publish(pair, **kwargs) -> pub.PublishReport:
    return pub.publish_subset(pair.source, pair.target, SINCE, **QUIET, **kwargs)


def test_identity_is_copied_to_target(schema_pair) -> None:
    _seed(schema_pair.source_admin, identity=("openai", "text-embedding-3-small"))

    report = _publish(schema_pair, storage="halfvec")

    got = repo.get_embedding_identity(schema_pair.target)
    assert got == repo.EmbeddingIdentity("openai", "text-embedding-3-small", DIM, "halfvec")
    assert report.source_embedding_model == "openai:text-embedding-3-small"
    assert report.target_embedding_model is None  # 게시 전 원격에는 없었다
    assert "openai:text-embedding-3-small" in pub.format_report(report)


def test_identity_only_change_is_not_a_noop(schema_pair) -> None:
    """원격에 출처만 없던 경우(옛 게시본): 다른 행이 같아도 출처는 써야 한다."""
    _seed(schema_pair.source_admin, identity=None)
    _publish(schema_pair)
    assert not repo.get_embedding_identity(schema_pair.target).recorded

    repo.set_embedding_identity(schema_pair.source_admin, "local", "BAAI/bge-m3", dim=DIM)
    again = _publish(schema_pair)

    assert not again.noop
    assert repo.get_embedding_identity(schema_pair.target).model == "BAAI/bge-m3"
    assert _publish(schema_pair).noop  # 이제 같은 상태


def test_different_space_on_non_empty_target_is_refused_without_replace(schema_pair) -> None:
    _seed(schema_pair.source_admin, identity=("openai", "text-embedding-3-small"))
    _publish(schema_pair)
    # 원본을 다른 모델로 다시 만든다 (같은 차원)
    schema_pair.reset_source()
    schema_pair.source_admin.execute(f"SET search_path TO {schema_pair.source_schema}, public")
    _seed(schema_pair.source_admin, identity=("local", "BAAI/bge-m3"), text="다시 만든 원본")

    dry = _publish(schema_pair, dry_run=True)
    assert any("임베딩 출처" in d for d in dry.divergence)
    with pytest.raises(pub.PublishDivergedError, match="임베딩 출처"):
        _publish(schema_pair)
    assert repo.get_embedding_identity(schema_pair.target).provider == "openai"  # 그대로

    report = _publish(schema_pair, replace=True)
    assert report.replaced
    assert repo.get_embedding_identity(schema_pair.target).provider == "local"


def test_replace_from_source_without_identity_clears_stale_target_identity(schema_pair) -> None:
    _seed(schema_pair.source_admin, identity=("openai", "text-embedding-3-small"))
    _publish(schema_pair)
    schema_pair.reset_source()
    schema_pair.source_admin.execute(f"SET search_path TO {schema_pair.source_schema}, public")
    _seed(schema_pair.source_admin, identity=None, text="출처 기록 없는 원본")

    _publish(schema_pair, replace=True)

    # 비운 원격에 옛 모델 이름이 남으면 서빙이 새 벡터를 옛 모델로 잘못 판단한다
    assert not repo.get_embedding_identity(schema_pair.target).recorded
