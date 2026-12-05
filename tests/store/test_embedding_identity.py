"""임베딩 출처(schema_meta embedding_provider·model·dim·storage) 기록과 같은 공간 판정."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from housing_rag.domain import BlockKind, Chunk, ChunkVersion, DocumentKind, SourceDocument
from housing_rag.store import repository as repo
from housing_rag.store import schema
from housing_rag.store.embedding import HashingEmbedder

DIM = 8

# ---------------------------------------------------------------------------
# 단위: 같은 공간 판정 규칙
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored", "serving", "same"),
    [
        (("openai", "text-embedding-3-small"), ("openai", "text-embedding-3-small"), True),
        (("openai", "text-embedding-3-small"), ("openai", "text-embedding-3-large"), False),
        # 같은 공개 모델을 로컬·호스팅으로: 같은 공간 (Cloudflare 접두어·대소문자 무시)
        (("local", "BAAI/bge-m3"), ("openai_compatible", "BAAI/bge-m3"), True),
        (("local", "BAAI/bge-m3"), ("openai_compatible", "@cf/baai/bge-m3"), True),
        # 그 밖의 공급자 차이는 다른 공간
        (("local", "BAAI/bge-m3"), ("openai", "BAAI/bge-m3"), False),
        (
            ("openai", "text-embedding-3-small"),
            ("openai_compatible", "text-embedding-3-small"),
            False,
        ),
        (("hashing", "hashing"), ("openai", "hashing"), False),
        # 공급자를 모르는 옛 기록: 모델만 비교
        ((None, "BAAI/bge-m3"), ("local", "baai/bge-m3"), True),
        ((None, "BAAI/bge-m3"), ("openai", "text-embedding-3-small"), False),
    ],
)
def test_same_embedding_space(stored, serving, same) -> None:
    assert schema.same_embedding_space(*stored, *serving) is same


def test_identity_of_embedders_matches_settings_rule() -> None:
    from housing_rag.llm.settings import LLMSettings

    assert repo.embedding_identity_of(HashingEmbedder(DIM)) == ("hashing", "hashing")
    hashing = LLMSettings(embedding_provider="hashing", embedding_dim=DIM)
    assert hashing.embedding_identity == repo.embedding_identity_of(HashingEmbedder(DIM))

    class Fake:
        provider = "openai_compatible"
        model = "BAAI/bge-m3"
        dimension = 1024

    assert repo.embedding_identity_of(Fake()) == ("openai_compatible", "BAAI/bge-m3")


def test_identity_dataclass_same_space_needs_both_recorded_and_same_dim() -> None:
    a = repo.EmbeddingIdentity("local", "BAAI/bge-m3", 1024, "vector")
    b = repo.EmbeddingIdentity("openai_compatible", "baai/bge-m3", 1024, "halfvec")
    assert a.same_space(b)
    assert not a.same_space(repo.EmbeddingIdentity("local", "BAAI/bge-m3", 512))
    assert not a.same_space(repo.EmbeddingIdentity(None, None, 1024))
    assert not repo.EmbeddingIdentity(None, "x").recorded


# ---------------------------------------------------------------------------
# 통합: 실제 schema_meta
# ---------------------------------------------------------------------------


def _doc() -> SourceDocument:
    return SourceDocument(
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


def _put_chunk(conn) -> None:
    chunk = Chunk(
        chunk_key="N1:1:0",
        notice_id="N1",
        document_id="D1",
        page=1,
        item_no="1",
        kind=BlockKind.TEXT,
        heading="1항",
        text="신혼부부 특별공급",
        content_hash="h1",
        metadata={},
    )
    repo.upsert_documents(conn, [_doc()])
    repo.begin_batch(conn, "b1")
    repo.upsert_chunk_versions(conn, "b1", [ChunkVersion(chunk, 1)], [[0.1] * DIM])


def _meta(conn) -> dict[str, str]:
    return dict(conn.execute("SELECT key, value FROM schema_meta").fetchall())


@pytest.mark.integration
def test_set_and_get_identity_records_all_four_keys(pg_conn) -> None:
    assert repo.get_embedding_identity(pg_conn) == repo.EmbeddingIdentity()  # 테이블 없음
    repo.apply_migrations(pg_conn, DIM, storage="halfvec")
    assert not repo.get_embedding_identity(pg_conn).recorded  # 차원·형식만 있음

    written = repo.set_embedding_identity(pg_conn, " openai ", "text-embedding-3-small", dim=DIM)

    assert written == repo.EmbeddingIdentity("openai", "text-embedding-3-small", DIM, "halfvec")
    assert repo.get_embedding_identity(pg_conn) == written
    meta = _meta(pg_conn)
    for key in schema.EMBEDDING_IDENTITY_KEYS:
        assert key in meta
    assert meta["embedding_provider"] == "openai" and meta["embedding_dim"] == str(DIM)


@pytest.mark.integration
def test_identity_refuses_dim_mismatch_and_missing_table(pg_conn) -> None:
    with pytest.raises(repo.SchemaMismatchError, match="apply_migrations"):
        repo.set_embedding_identity(pg_conn, "openai", "m")
    repo.apply_migrations(pg_conn, DIM)
    with pytest.raises(repo.SchemaMismatchError, match="차원"):
        repo.set_embedding_identity(pg_conn, "openai", "m", dim=DIM * 2)
    with pytest.raises(ValueError):
        repo.set_embedding_identity(pg_conn, "openai", "  ")


@pytest.mark.integration
def test_identity_change_refused_when_chunks_exist(pg_conn) -> None:
    repo.apply_migrations(pg_conn, DIM)
    repo.set_embedding_identity(pg_conn, "openai", "text-embedding-3-small", dim=DIM)
    # 빈 테이블이면 다른 모델로 바꿀 수 있다
    repo.set_embedding_identity(pg_conn, "local", "BAAI/bge-m3", dim=DIM)
    _put_chunk(pg_conn)

    with pytest.raises(repo.SchemaMismatchError, match="local:BAAI/bge-m3"):
        repo.set_embedding_identity(pg_conn, "openai", "text-embedding-3-small", dim=DIM)
    assert repo.get_embedding_identity(pg_conn).provider == "local"  # 그대로

    # 같은 공개 모델을 호스팅으로 계속 적재하는 것은 허용 (같은 공간)
    repo.set_embedding_identity(pg_conn, "openai_compatible", "@cf/baai/bge-m3", dim=DIM)
    assert repo.get_embedding_identity(pg_conn).provider == "openai_compatible"


@pytest.mark.integration
def test_legacy_db_without_identity_accepts_first_writer(pg_conn) -> None:
    repo.apply_migrations(pg_conn, DIM)
    _put_chunk(pg_conn)  # 출처 기록 없이 실린 옛 청크
    repo.set_embedding_identity(pg_conn, *repo.embedding_identity_of(HashingEmbedder(DIM)))
    assert repo.get_embedding_identity(pg_conn).recorded
