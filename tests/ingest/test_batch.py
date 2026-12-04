import hashlib
from datetime import date, datetime

import pytest

from housing_rag.domain import BlockKind, Chunk, DocumentKind, SourceDocument
from housing_rag.ingest.batch import EmbeddingCache, compute_batch_id, plan_batch


def doc(document_id: str, checksum: str) -> SourceDocument:
    return SourceDocument(
        notice_id="N1",
        document_id=document_id,
        kind=DocumentKind.ORIGINAL,
        source_url="https://example.invalid",
        source_name="청약홈",
        base_date=date(2026, 1, 1),
        collected_at=datetime(2026, 1, 2, 9, 0),
        checksum=checksum,
        path=f"/snap/{document_id}.pdf",
    )


def chunk(key: str, text: str, content_hash: str) -> Chunk:
    return Chunk(
        chunk_key=key,
        notice_id="N1",
        document_id="D1",
        page=1,
        item_no="1",
        kind=BlockKind.TEXT,
        heading="",
        text=text,
        content_hash=content_hash,
    )


# --- batch id -------------------------------------------------------------


def test_batch_id_is_order_independent_and_ignores_duplicates():
    a = compute_batch_id([("d1", "x"), ("d2", "y")])
    b = compute_batch_id([("d2", "y"), ("d1", "x"), ("d1", "x")])
    assert a == b


def test_batch_id_changes_when_any_checksum_changes():
    assert compute_batch_id([("d1", "x")]) != compute_batch_id([("d1", "x2")])
    assert compute_batch_id([("d1", "x")]) != compute_batch_id([("d1", "x"), ("d2", "y")])


def test_batch_id_matches_documented_formula():
    # 정의: "b_" + sha256("문서ID\t체크섬" 을 정렬해 줄바꿈으로 이은 것)의 앞 16자
    expected = "b_" + hashlib.sha256(b"d1\tx\nd2\ty").hexdigest()[:16]
    assert compute_batch_id([("d2", "y"), ("d1", "x")]) == expected


# --- plan -----------------------------------------------------------------


def test_plan_skips_unchanged_and_counts():
    known = {"d1": "same", "d2": "old"}
    incoming = [doc("d3", "new"), doc("d1", "same"), doc("d2", "changed")]
    plan = plan_batch(incoming, known)

    assert [d.document_id for d in plan.to_process] == ["d2", "d3"]
    assert (plan.new_count, plan.changed_count, plan.skipped_count) == (1, 1, 1)
    assert plan.batch_id == compute_batch_id([("d2", "changed"), ("d3", "new")])
    assert not plan.is_empty


def test_plan_rerun_gives_same_batch_id_regardless_of_order():
    known = {"d1": "same"}
    first = plan_batch([doc("d1", "same"), doc("d2", "a"), doc("d3", "b")], known)
    again = plan_batch([doc("d3", "b"), doc("d2", "a"), doc("d1", "same")], known)
    assert first.batch_id == again.batch_id
    assert first.to_process == again.to_process


def test_plan_after_publish_is_empty():
    incoming = [doc("d1", "a"), doc("d2", "b")]
    plan = plan_batch(incoming, {})
    published = {d.document_id: d.checksum for d in plan.to_process}

    rerun = plan_batch(incoming, published)
    assert rerun.is_empty
    assert rerun.skipped_count == 2


# --- embedding cache ------------------------------------------------------


class FakeEmbedder:
    dimension = 2

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def embed(self, texts):
        self.calls.append(list(texts))
        return [[float(len(t)), 1.0] for t in texts]


def test_embedding_cache_embeds_unique_texts_in_batches():
    chunks = [
        chunk("k0", "aa", "h1"),
        chunk("k1", "bbb", "h2"),
        chunk("k2", "aa", "h1"),  # 같은 내용 해시 → 한 번만 임베딩
        chunk("k3", "cccc", "h3"),
    ]
    embedder = FakeEmbedder()
    cache = EmbeddingCache()

    out = cache.embed_chunks(chunks, embedder, "model-a", batch_size=2)

    assert embedder.calls == [["aa", "bbb"], ["cccc"]]
    assert out.stats.unique_texts == 3
    assert out.stats.embedded == 3
    assert out.stats.reused == 0
    assert out.stats.requests == 2
    assert out.stats.chars_sent == 2 + 3 + 4
    assert out.vectors == {"h1": [2.0, 1.0], "h2": [3.0, 1.0], "h3": [4.0, 1.0]}
    assert len(cache) == 3


def test_rerun_reuses_cached_embeddings():
    chunks = [chunk("k0", "aa", "h1"), chunk("k1", "bbb", "h2")]
    embedder = FakeEmbedder()
    cache = EmbeddingCache()
    cache.embed_chunks(chunks, embedder, "model-a")

    out = cache.embed_chunks([*chunks, chunk("k2", "dd", "h4")], embedder, "model-a")

    assert out.stats.reused == 2
    assert out.stats.embedded == 1
    assert embedder.calls[-1] == ["dd"]
    assert len(embedder.calls) == 2


def test_cache_is_keyed_by_model_name():
    chunks = [chunk("k0", "aa", "h1")]
    embedder = FakeEmbedder()
    cache = EmbeddingCache()
    cache.embed_chunks(chunks, embedder, "model-a")
    out = cache.embed_chunks(chunks, embedder, "model-b")
    assert out.stats.embedded == 1
    assert len(cache) == 2


def test_embedder_returning_wrong_count_raises():
    class Broken(FakeEmbedder):
        def embed(self, texts):
            return []

    with pytest.raises(ValueError):
        EmbeddingCache().embed_chunks([chunk("k", "a", "h")], Broken(), "m")


def test_invalid_batch_size():
    with pytest.raises(ValueError):
        EmbeddingCache().embed_chunks([], FakeEmbedder(), "m", batch_size=0)
