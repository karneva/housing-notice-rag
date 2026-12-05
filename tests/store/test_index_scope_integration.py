"""인덱스 조회·삭제가 current_schema()에만 걸리는지 (search_path 뒤쪽 스키마 보호).

smoke·sizing·publish는 search_path를 '<작업 스키마>, public'으로 둔다. 인덱스를 스키마 없이
지우거나 to_regclass('이름')로 찾으면, 작업 스키마에 인덱스가 없을 때 public의 운영 인덱스를
잡는다. 여기서는 public 대신 decoy 스키마를 search_path 둘째에 두고 확인한다.
"""

import uuid

import pytest

from housing_rag.store import repository as repo
from housing_rag.store import schema

pytestmark = pytest.mark.integration

DIM = 8


def _index_oids(conn, nspname: str) -> dict[str, int]:
    rows = conn.execute(
        """
        SELECT c.relname, c.oid::bigint FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE n.nspname = %s AND c.relkind = 'i' AND c.relname = ANY(%s)
        """,
        (nspname, [schema.VECTOR_INDEX_NAME, schema.KEYWORD_INDEX_NAME]),
    ).fetchall()
    return {r[0]: int(r[1]) for r in rows}


@pytest.fixture
def decoy(pg_conn):
    """search_path 둘째에 놓을, HNSW·GIN 인덱스가 있는 halfvec 스키마."""
    current = pg_conn.execute("SELECT current_schema()").fetchone()[0]
    name = f"decoy_{uuid.uuid4().hex[:10]}"
    pg_conn.execute(f"CREATE SCHEMA {name}")
    try:
        pg_conn.execute(f"SET search_path TO {name}, public")
        repo.apply_migrations(pg_conn, DIM, storage="halfvec", hnsw_m=8, hnsw_ef_construction=32)
        before = _index_oids(pg_conn, name)
        assert set(before) == {schema.VECTOR_INDEX_NAME, schema.KEYWORD_INDEX_NAME}
        pg_conn.execute(f"SET search_path TO {current}, {name}, public")
        yield name, before
    finally:
        pg_conn.execute(f"SET search_path TO {current}, public")
        pg_conn.execute(f"DROP SCHEMA IF EXISTS {name} CASCADE")


def test_lookups_ignore_index_in_later_schema(pg_conn, decoy):
    name, _ = decoy
    # 현재 스키마에는 아직 아무것도 없다
    assert repo.vector_index_params(pg_conn) is None
    assert repo.vector_index_opclass(pg_conn) is None
    assert not repo.index_exists(pg_conn, schema.VECTOR_INDEX_NAME)

    # 형식이 다른(vector) 테이블을 인덱스 없이 만들어도 decoy의 halfvec 연산자 클래스와
    # 비교하지 않는다 (예전: 'halfvec_cosine_ops가 열 형식 vector와 다르다' 오류)
    spec = repo.apply_migrations(pg_conn, DIM, storage="vector", create_vector_index=False)
    assert spec == repo.EmbeddingSpec("vector", DIM)
    assert repo.vector_index_params(pg_conn) is None
    assert _index_oids(pg_conn, name)[schema.VECTOR_INDEX_NAME]  # decoy는 그대로


def test_rebuild_and_drop_leave_later_schema_untouched(pg_conn, decoy):
    name, before = decoy
    current = pg_conn.execute("SELECT current_schema()").fetchone()[0]
    repo.apply_migrations(pg_conn, DIM, storage="vector", create_vector_index=False)

    repo.rebuild_vector_index(pg_conn, m=16, ef_construction=64)
    repo.drop_index(pg_conn, schema.KEYWORD_INDEX_NAME)
    repo.rebuild_vector_index(pg_conn, m=12, ef_construction=48)  # 현재 스키마 것을 다시

    assert _index_oids(pg_conn, name) == before  # decoy 인덱스 그대로 (같은 oid)
    mine = _index_oids(pg_conn, current)
    assert set(mine) == {schema.VECTOR_INDEX_NAME}  # GIN은 현재 스키마에서만 지워졌다
    assert repo.vector_index_params(pg_conn) == {"m": 12, "ef_construction": 48}
    assert repo.vector_index_opclass(pg_conn) == "vector_cosine_ops"


def test_rebuild_refuses_when_current_schema_has_no_chunks(pg_conn, decoy):
    """현재 스키마에 chunks가 없으면 decoy.chunks에 인덱스를 다시 만들지 않고 거부한다."""
    name, before = decoy
    with pytest.raises(repo.SchemaMismatchError, match="현재 스키마"):
        repo.rebuild_vector_index(pg_conn, m=16, ef_construction=64)
    assert _index_oids(pg_conn, name) == before


def test_drop_index_needs_an_existing_schema(pg_conn):
    current = pg_conn.execute("SELECT current_schema()").fetchone()[0]
    pg_conn.execute("SET search_path TO no_such_schema_zz")
    try:
        with pytest.raises(repo.SchemaMismatchError, match="search_path"):
            repo.drop_index(pg_conn, schema.VECTOR_INDEX_NAME)
    finally:
        pg_conn.execute(f"SET search_path TO {current}, public")
