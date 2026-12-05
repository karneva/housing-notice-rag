"""deploy 통합 테스트용 픽스처: 같은 로컬 DB에 원본·원격 두 임시 스키마를 만든다."""

import os
import uuid

import pytest

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"


def _database_url() -> str:
    return os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)


class SchemaPair:
    """원본·원격 스키마와 연결들.

    source_admin: 원본 쓰기용 (autocommit). source: publish가 읽는 연결 (autocommit=False).
    target: 원격 연결 (autocommit).
    """

    def __init__(self, psycopg, url: str) -> None:
        self.url = url
        self._psycopg = psycopg
        suffix = uuid.uuid4().hex[:10]
        self.source_schema = f"test_pub_src_{suffix}"
        self.target_schema = f"test_pub_tgt_{suffix}"
        self.source_admin = self.connect(self.source_schema, autocommit=True)
        self.target = self.connect(self.target_schema, autocommit=True)
        self.source = self.connect(self.source_schema, autocommit=False)

    def connect(self, schema: str, *, autocommit: bool):
        conn = self._psycopg.connect(self.url, autocommit=True, connect_timeout=5)
        conn.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        conn.execute(f"SET search_path TO {schema}, public")
        conn.autocommit = autocommit
        return conn

    def reset_source(self) -> None:
        """원본 DB를 새로 만든 상황 (배치 ID·순번이 처음부터 다시 시작)."""
        self.source.close()
        self.source_admin.execute(f"DROP SCHEMA {self.source_schema} CASCADE")
        self.source_admin.execute(f"CREATE SCHEMA {self.source_schema}")
        self.source = self.connect(self.source_schema, autocommit=False)

    def close(self) -> None:
        for conn in (self.source, self.target):
            conn.close()
        for schema in (self.source_schema, self.target_schema):
            self.source_admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        self.source_admin.close()


@pytest.fixture
def schema_pair():
    psycopg = pytest.importorskip("psycopg")
    url = _database_url()
    try:
        probe = psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.skip(
            f"PostgreSQL 연결 실패 ({exc.__class__.__name__}): docker compose up -d postgres"
        )
    probe.execute("CREATE EXTENSION IF NOT EXISTS vector")
    probe.close()
    pair = SchemaPair(psycopg, url)
    try:
        yield pair
    finally:
        pair.close()
