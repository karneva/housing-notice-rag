"""적재된 로컬 말뭉치에서 공고별 일정 표 읽기 (읽기 전용, 실제 PostgreSQL).

docker compose up -d postgres  (말뭉치를 적재한 로컬 DB)
.venv\\Scripts\\python.exe -m pytest -m integration tests/store -k schedule

연결은 read_only 트랜잭션이다(아무것도 쓰지 않는다). 공고가 적재되어 있지 않으면 건너뛴다.
- 세종 게시 공고 5건(엘 수자인 L6·L7·L8·L11, 우미 린 센터파크)은 모두 1쪽 일정 표가 있다.
- 게시 공고 전체로는 약 4/5에 일정 표 청크가 있다(나머지는 목록 줄만 싣는다).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from housing_rag.agent.answer import schedule_cells
from housing_rag.store.notice_catalog import PostgresNoticeResolver
from housing_rag.store.retrieval import HybridNoticeSearch

pytestmark = pytest.mark.integration

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"
L8 = "2026000572"
SEJONG = {"2026000570", "2026000571", L8, "2026000573", "2026000323"}


class _NoEmbedding:
    dimension = 16

    def embed(self, texts: Any) -> list[list[float]]:
        raise AssertionError("일정 표 읽기는 임베딩하지 않는다")


@pytest.fixture(scope="module")
def read_only() -> Iterator[Any]:
    psycopg = pytest.importorskip("psycopg")
    url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    try:
        probe = psycopg.connect(url, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL 연결 실패 ({exc.__class__.__name__}): docker compose up -d")
    with probe:
        probe.read_only = True
        try:
            row = probe.execute(
                "SELECT count(DISTINCT notice_id) FROM chunks WHERE notice_id = ANY(%s)",
                (sorted(SEJONG),),
            ).fetchone()
        except psycopg.Error:
            pytest.skip("로컬 데이터 없음: 말뭉치 테이블이 없다 (적재 전 DB)")
    if not row or row[0] < len(SEJONG):
        pytest.skip("로컬 데이터 없음: 로컬 말뭉치에 세종 공고 5건이 없다")

    @contextmanager
    def connect() -> Iterator[Any]:
        with psycopg.connect(url, connect_timeout=5) as conn:
            conn.read_only = True
            yield conn

    yield connect


def test_sejong_list_has_a_schedule_table_for_every_notice(read_only) -> None:
    shown, total = PostgresNoticeResolver(read_only).list_published("세종")
    if {c.notice_id for c in shown} != SEJONG:
        pytest.skip("로컬 데이터 없음: 세종 게시 공고가 이 테스트를 쓸 때와 다르다")
    assert total == len(SEJONG)

    tables = HybridNoticeSearch(read_only, _NoEmbedding()).schedule(sorted(SEJONG), 1)
    assert {c.notice_id for c in tables} == SEJONG
    assert all(c.page == 1 for c in tables)
    l8 = next(c for c in tables if c.notice_id == L8)
    assert schedule_cells(l8.quote) == [
        "특별공급 접수일 2026.12.07.(월)",
        "일반공급 1순위 접수일 2026.12.08.(화)",
        "당첨자발표일 2026.12.17.(목)",
    ]


def test_most_published_notices_have_a_schedule_table(read_only) -> None:
    resolver = PostgresNoticeResolver(read_only)
    shown, total = resolver.list_published(None, 10_000)
    if total < 100:
        pytest.skip("로컬 데이터 없음: 게시 공고가 100건 미만이다")
    tables = HybridNoticeSearch(read_only, _NoEmbedding()).schedule([c.notice_id for c in shown], 1)
    covered = {c.notice_id for c in tables}
    assert len(tables) == len(covered)  # 공고마다 하나
    assert len(covered) >= 0.75 * total  # 이 테스트를 쓸 때 256/328
    # 옮길 칸이 있는 표가 거의 전부다 (칸 구분 없이 편 표는 목록 줄만)
    assert sum(1 for c in tables if schedule_cells(c.quote)) >= 0.98 * len(tables)
