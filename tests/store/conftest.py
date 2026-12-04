"""store 통합 테스트용 픽스처. 테스트마다 별도 스키마를 만들고 끝나면 지운다."""

import os
import uuid

import pytest

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"


@pytest.fixture
def pg_conn():
    psycopg = pytest.importorskip("psycopg")
    url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.skip(
            f"PostgreSQL 연결 실패 ({exc.__class__.__name__}): docker compose up -d postgres"
        )

    # 확장은 public에 한 번 만들고, 테이블은 테스트 전용 스키마에 만든다.
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    schema_name = f"test_store_{uuid.uuid4().hex[:10]}"
    conn.execute(f"CREATE SCHEMA {schema_name}")
    conn.execute(f"SET search_path TO {schema_name}, public")
    try:
        yield conn
    finally:
        conn.execute(f"DROP SCHEMA {schema_name} CASCADE")
        conn.close()
