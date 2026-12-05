"""임베딩 저장 형식(vector / halfvec) 통합 테스트: 마이그레이션·인덱스·검색 캐스팅.

테스트마다 임시 스키마(conftest.pg_conn)를 쓴다.
"""

from contextlib import nullcontext
from datetime import date, datetime

import pytest

from housing_rag.domain import (
    BlockKind,
    Chunk,
    ChunkVersion,
    DocumentKind,
    QueryConditions,
    SourceDocument,
)
from housing_rag.store import repository as repo
from housing_rag.store import schema
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.retrieval import HybridNoticeSearch, build_vector_query

pytestmark = pytest.mark.integration

DIM = 16
EMBEDDER = HashingEmbedder(DIM)
STORAGES = ["vector", "halfvec"]


def _doc(notice_id: str, document_id: str) -> SourceDocument:
    return SourceDocument(
        notice_id=notice_id,
        document_id=document_id,
        kind=DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=date(2026, 3, 2),
        collected_at=datetime(2026, 3, 3, 9, 0),
        checksum=f"sha-{document_id}",
        path=f"/snapshots/{document_id}.pdf",
    )


def _version(notice_id: str, document_id: str, item_no: str, text: str) -> ChunkVersion:
    chunk = Chunk(
        chunk_key=f"{document_id}:{item_no}:0",
        notice_id=notice_id,
        document_id=document_id,
        page=1,
        item_no=item_no,
        kind=BlockKind.TEXT,
        heading=f"{item_no}항",
        text=text,
        content_hash=f"hash-{document_id}-{item_no}",
        metadata={"region": "세종특별자치시"},
    )
    return ChunkVersion(chunk, 1)


TEXTS = {
    "1": "특별공급 신혼부부 소득 기준은 도시근로자 월평균소득 140% 이하",
    "2": "일반공급 1순위 청약통장 가입기간 24개월 이상",
    "3": "다자녀 가구 특별공급 미성년 자녀 3명 이상",
}


def _publish_sample(conn, batch_id: str = "b1") -> None:
    repo.upsert_documents(conn, [_doc("N1", "D1")])
    repo.begin_batch(conn, batch_id)
    versions = [_version("N1", "D1", item, text) for item, text in TEXTS.items()]
    repo.upsert_chunk_versions(
        conn, batch_id, versions, EMBEDDER.embed([v.chunk.text for v in versions])
    )
    repo.mark_batch_validated(conn, batch_id)
    assert repo.publish_batch(conn, batch_id).published


def _meta(conn) -> dict[str, str]:
    return dict(conn.execute("SELECT key, value FROM schema_meta").fetchall())


def _indexdef(conn) -> str:
    row = conn.execute(
        "SELECT indexdef FROM pg_indexes WHERE indexname = %s AND schemaname = current_schema()",
        (schema.VECTOR_INDEX_NAME,),
    ).fetchone()
    return "" if row is None else row[0]


@pytest.mark.parametrize("storage", STORAGES)
def test_migrations_create_storage_type_and_matching_opclass(pg_conn, storage):
    spec = repo.apply_migrations(pg_conn, DIM, storage=storage)
    assert spec == repo.EmbeddingSpec(storage, DIM)
    assert repo.apply_migrations(pg_conn, DIM, storage=storage) == spec  # 멱등
    assert repo.apply_migrations(pg_conn, DIM) == spec  # 형식 생략 = 기존 형식 유지

    assert repo.embedding_spec(pg_conn) == spec
    assert _meta(pg_conn) == {"embedding_dim": str(DIM), "embedding_storage": storage}
    assert f"{storage}_cosine_ops" in _indexdef(pg_conn)
    assert repo.vector_index_opclass(pg_conn) == f"{storage}_cosine_ops"


@pytest.mark.parametrize("storage", STORAGES)
def test_search_casts_query_to_stored_type_and_uses_hnsw(pg_conn, storage):
    repo.apply_migrations(pg_conn, DIM, storage=storage)
    _publish_sample(pg_conn)

    # 자동 감지 (embedding_storage=None)
    search = HybridNoticeSearch(lambda: nullcontext(pg_conn), EMBEDDER, mode="vector")
    citations = search.search(TEXTS["2"], QueryConditions(), k=2)
    assert search.embedding_storage == storage
    assert citations[0].item_no == "2"

    hybrid = HybridNoticeSearch(lambda: nullcontext(pg_conn), EMBEDDER)
    top = hybrid.search("신혼부부 소득 기준", QueryConditions(region="세종"), k=1)[0]
    assert top.item_no == "1"

    # 저장 형식으로 캐스팅한 후보 질의(post 모드의 안쪽 ANN)는 HNSW 인덱스를 탄다.
    # vector 열에 halfvec 질의를 주면 열 쪽이 암묵 캐스트되어 인덱스를 못 쓴다.
    # (halfvec 열에 vector 질의는 플래너가 질의 쪽을 캐스팅해 인덱스를 쓴다. 그래도 명시한다.)
    query = EMBEDDER.embed(["청약통장"])[0]

    def plan(cast_as: str) -> str:
        sql, params = build_vector_query(query, k=2, filter_mode="post", storage=cast_as)
        with pg_conn.transaction():
            pg_conn.execute("SET LOCAL enable_seqscan = off")
            rows = pg_conn.execute("EXPLAIN " + sql, params).fetchall()
        return "\n".join(r[0] for r in rows)

    assert schema.VECTOR_INDEX_NAME in plan(storage)
    if storage == "vector":
        assert schema.VECTOR_INDEX_NAME not in plan("halfvec")


def test_empty_table_can_change_type_and_dim(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    spec = repo.apply_migrations(pg_conn, 32, storage="halfvec")
    assert spec == repo.EmbeddingSpec("halfvec", 32)
    assert repo.embedding_spec(pg_conn) == spec
    assert "halfvec_cosine_ops" in _indexdef(pg_conn)  # 인덱스도 새 연산자 클래스로
    assert _meta(pg_conn) == {"embedding_dim": "32", "embedding_storage": "halfvec"}


@pytest.mark.parametrize(("dim", "storage"), [(DIM, "halfvec"), (32, "vector"), (32, "halfvec")])
def test_non_empty_table_refuses_type_or_dim_change(pg_conn, dim, storage):
    repo.apply_migrations(pg_conn, DIM, storage="vector")
    _publish_sample(pg_conn)
    with pytest.raises(repo.SchemaMismatchError) as info:
        repo.apply_migrations(pg_conn, dim, storage=storage)
    message = str(info.value)
    assert "3행" in message and f"vector({DIM})" in message and f"{storage}({dim})" in message
    # 거부해도 아무것도 바뀌지 않는다
    assert repo.embedding_spec(pg_conn) == repo.EmbeddingSpec("vector", DIM)
    assert "vector_cosine_ops" in _indexdef(pg_conn)


def test_migrations_without_vector_index_then_rebuild(pg_conn):
    repo.apply_migrations(pg_conn, DIM, storage="halfvec", create_vector_index=False)
    assert _indexdef(pg_conn) == ""
    _publish_sample(pg_conn)
    seconds = repo.rebuild_vector_index(
        pg_conn, m=8, ef_construction=32, maintenance_work_mem="64MB"
    )
    assert seconds >= 0
    assert "halfvec_cosine_ops" in _indexdef(pg_conn)
    assert repo.vector_index_params(pg_conn) == {"m": 8, "ef_construction": 32}
    # 인덱스를 만들지 않는 마이그레이션은 있는 인덱스를 지우지 않는다
    repo.apply_migrations(pg_conn, DIM, create_vector_index=False)
    assert "halfvec_cosine_ops" in _indexdef(pg_conn)


def test_maintenance_work_mem_value_is_validated():
    expected = "SET LOCAL maintenance_work_mem = '256MB'"
    assert repo.maintenance_work_mem_statement("256MB") == expected
    for bad in ("256", "1TB", "0MB", "64MB'; DROP TABLE chunks; --"):
        with pytest.raises(ValueError):
            repo.maintenance_work_mem_statement(bad)


def test_migration_only_looks_at_current_schema(pg_conn):
    """search_path 뒤쪽 스키마에 같은 이름 테이블이 있어도 건드리지 않는다."""
    current = pg_conn.execute("SELECT current_schema()").fetchone()[0]
    repo.apply_migrations(pg_conn, DIM, storage="halfvec")
    _publish_sample(pg_conn)
    other = f"{current}_x"
    pg_conn.execute(f"CREATE SCHEMA {other}")
    try:
        pg_conn.execute(f"SET search_path TO {other}, {current}, public")
        spec = repo.apply_migrations(pg_conn, 32, storage="vector")  # 새 스키마에 만든다
        assert spec == repo.EmbeddingSpec("vector", 32)
        pg_conn.execute(f"SET search_path TO {current}, public")
        assert repo.embedding_spec(pg_conn) == repo.EmbeddingSpec("halfvec", DIM)
    finally:
        pg_conn.execute(f"DROP SCHEMA {other} CASCADE")
        pg_conn.execute(f"SET search_path TO {current}, public")
