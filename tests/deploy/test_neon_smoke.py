"""deploy.neon_smoke: 로컬 DB로 점검 흐름을 돌려 본다 (원격 Neon은 수동 실행)."""

import os

import pytest

from housing_rag.deploy import neon_smoke
from housing_rag.deploy.connection import DeployError

# search_path 둘째인 public의 인덱스(운영 HNSW 등)를 점검이 건드리지 않았는지 본다.
PUBLIC_INDEXES_SQL = (
    "SELECT c.relname, c.oid::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND c.relkind = 'i' ORDER BY 1"
)


def test_synthetic_chunks_are_unique_and_spread_over_notices():
    documents, versions = neon_smoke.synthetic_chunks(50)
    keys = {(v.chunk.chunk_key, v.valid_from_version) for v in versions}
    assert len(keys) == 50
    assert {v.chunk.notice_id for v in versions} == {d.notice_id for d in documents}


def test_schema_name_must_start_with_smoke():
    with pytest.raises(DeployError):
        neon_smoke.run_smoke(object(), schema_name="public")  # type: ignore[arg-type]


@pytest.mark.integration
@pytest.mark.parametrize("storage", ["halfvec", "vector"])
def test_smoke_runs_and_drops_schema_on_local_db(storage):
    psycopg = pytest.importorskip("psycopg")
    url = os.environ.get("DATABASE_URL", "postgresql://housing:housing@localhost:5432/housing")
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError:
        pytest.skip("PostgreSQL 연결 실패: docker compose up -d postgres")
    try:
        public_before = conn.execute(PUBLIC_INDEXES_SQL).fetchall()
        report = neon_smoke.run_smoke(
            conn, dim=32, storage=storage, rows=60, warm_runs=2, log=lambda _m: None
        )
        exists = conn.execute(
            "SELECT to_regnamespace(%s) IS NOT NULL", (report.schema,)
        ).fetchone()[0]
        public_after = conn.execute(PUBLIC_INDEXES_SQL).fetchall()
    finally:
        conn.close()
    assert report.dropped and not exists
    assert public_before == public_after
    assert report.detected_storage == storage
    assert report.top_items  # 검색 결과가 있다
    assert report.search_cold_ms is not None and report.search_warm_median_ms is not None
    assert {"migrate", "load_and_publish", "hnsw_build", "drop_schema"} <= set(report.timings_ms)
