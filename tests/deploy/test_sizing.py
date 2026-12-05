"""deploy.sizing: 예측·권고 계산 단위 테스트와 로컬 DB 측정 통합 테스트."""

from datetime import UTC, date, datetime

import pytest

from housing_rag.deploy import sizing
from housing_rag.domain import BlockKind, Chunk, DocumentKind, SourceDocument

# search_path 둘째인 public의 인덱스(운영 HNSW 등)를 측정이 건드리지 않았는지 본다.
# 세션이 임시 테이블을 처음 쓸 때 생기는 pg_temp_N·pg_toast_temp_N은 지워지지 않고 남는다.
# 빈 DB(CI)에서는 테스트 도중에 새로 생길 수 있으니 빼고 비교한다.
SCHEMAS_SQL = (
    "SELECT nspname FROM pg_namespace "
    r"WHERE nspname NOT LIKE 'pg\_temp\_%' AND nspname NOT LIKE 'pg\_toast\_temp\_%' "
    "ORDER BY 1"
)
PUBLIC_INDEXES_SQL = (
    "SELECT c.relname, c.oid::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND c.relkind = 'i' ORDER BY 1"
)


def _m(storage, dim, per_chunk, rows=1000):
    return sizing.SizeMeasurement(
        storage=storage,
        dim=dim,
        rows=rows,
        heap_bytes=per_chunk * rows,
        toast_bytes=0,
        hnsw_bytes=0,
        gin_bytes=0,
        btree_bytes=0,
        hnsw_build_seconds=1.0,
        load_seconds=1.0,
    )


def test_projection_and_recommendation():
    measurements = [_m("vector", 512, 9000), _m("halfvec", 512, 6000), _m("halfvec", 256, 5000)]
    projections = sizing.project(
        measurements, 400, notices_1y=300, notices_5y=1500, fixed_mb=0, limit_mb=1024
    )
    by_key = {(p.storage, p.dim): p for p in projections}
    # 6000 B x 400 x 300 = 720,000,000 B = 686.6 MiB <= 716.8 MiB (70%)
    assert by_key[("halfvec", 512)].fits_1y
    assert not by_key[("vector", 512)].fits_1y
    assert not by_key[("halfvec", 512)].fits_5y
    best = sizing.recommend(projections)
    assert best is not None and (best.storage, best.dim) == (
        "halfvec",
        512,
    )  # 들어가는 것 중 최대 차원
    assert sizing.recommend([p for p in projections if p.storage == "vector"]) is None


def test_linear_fit_recovers_coefficients():
    measurements = [_m("halfvec", d, int(1000 + 2 * d)) for d in (256, 512, 1024)]
    a, b = sizing.fit_linear(measurements)["halfvec"]
    assert a == pytest.approx(1000, abs=1) and b == pytest.approx(2, abs=0.01)


def test_estimated_bytes_grow_with_dim_and_precision():
    assert sizing.estimated_bytes_per_chunk("halfvec", 512) < sizing.estimated_bytes_per_chunk(
        "vector", 512
    )
    assert sizing.estimated_bytes_per_chunk("halfvec", 256) < sizing.estimated_bytes_per_chunk(
        "halfvec", 1024
    )
    with pytest.raises(ValueError):
        sizing.estimated_bytes_per_chunk("float8", 512)


def test_measured_bytes_override_fit_only_for_that_shape():
    assert (
        sizing.estimated_bytes_per_chunk("halfvec", 512)
        == sizing.BYTES_PER_CHUNK_MEASURED[("halfvec", 512)]
    )
    a, b = sizing.BYTES_PER_CHUNK_FIT["halfvec"]
    assert sizing.estimated_bytes_per_chunk("halfvec", 1024) == pytest.approx(a + b * 1024)
    a, b = sizing.BYTES_PER_CHUNK_FIT_STORED_TSVECTOR["halfvec"]
    assert sizing.estimated_bytes_per_chunk("halfvec", 512, stored_tsvector=True) == pytest.approx(
        a + b * 512
    )


def test_cli_refuses_neon_env():
    assert sizing.main(["--env", "NEON_DIRECT_URL"]) == 2


@pytest.mark.integration
@pytest.mark.parametrize("storage", ["vector", "halfvec"])
def test_measure_storage_on_local_db(storage):
    psycopg = pytest.importorskip("psycopg")
    import os

    url = os.environ.get("DATABASE_URL", "postgresql://housing:housing@localhost:5432/housing")
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError:
        pytest.skip("PostgreSQL 연결 실패: docker compose up -d postgres")
    doc = SourceDocument(
        notice_id="S1",
        document_id="S1-doc",
        kind=DocumentKind.ORIGINAL,
        source_url="https://example.invalid/s1.pdf",
        source_name="t",
        base_date=date(2026, 1, 1),
        collected_at=datetime(2026, 1, 1, tzinfo=UTC),
        checksum="c",
        path="p",
    )
    chunks = [
        Chunk(
            chunk_key=f"S1-doc:{i}:0",
            notice_id="S1",
            document_id="S1-doc",
            page=1,
            item_no=str(i),
            kind=BlockKind.TEXT,
            heading="제목",
            text=f"특별공급 소득 기준 안내 문단 {i} " * 10,
            content_hash=f"h{i}",
        )
        for i in range(120)
    ]
    try:
        conn.execute("SET max_parallel_maintenance_workers = 0")
        before = conn.execute(SCHEMAS_SQL).fetchall()
        public_before = conn.execute(PUBLIC_INDEXES_SQL).fetchall()
        m = sizing.measure_storage(conn, storage, 64, [doc], chunks, maintenance_work_mem="64MB")
        after = conn.execute(SCHEMAS_SQL).fetchall()
        public_after = conn.execute(PUBLIC_INDEXES_SQL).fetchall()
    finally:
        conn.close()
    assert m.rows == 120 and m.hnsw_bytes > 0 and m.gin_bytes > 0 and m.heap_bytes > 0
    assert m.bytes_per_chunk > 0
    assert {"embedding", "text"} <= set(m.column_bytes) <= set(sizing.MEASURED_COLUMNS)
    assert m.column_bytes["embedding"] > 0
    assert m.column_bytes.get("search_tokens", 1) > 0  # 저장 tsvector 스키마일 때만 있다
    assert before == after  # 측정용 스키마를 지웠다
    assert public_before == public_after
