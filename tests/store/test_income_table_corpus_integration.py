"""적재된 로컬 말뭉치에서 소득 금액표 읽기 (읽기 전용, 실제 PostgreSQL).

docker compose up -d postgres  (말뭉치를 적재한 로컬 DB)
.venv\\Scripts\\python.exe -m pytest -m integration tests/store -k income_table

연결은 read_only 트랜잭션이다(아무것도 쓰지 않는다). 공고가 적재되어 있지 않으면 건너뛴다.
- 2026000573 (L11): 15쪽 4-■14 표 (제목에 공급 유형이 없다: '4 특별공급 > ■ 소득기준')
- 2026000527: 16~17쪽 Ⅱ-■22 표 (제목에 여러 공급 유형, 본문 행에 '신혼 부부'·'생애 최초')
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from housing_rag.agent.graph import select_income_table_chunks
from housing_rag.store.retrieval import HybridNoticeSearch

pytestmark = pytest.mark.integration

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"
L11 = "2026000573"
GWANGGYO = "2026000527"
DUAL_ROW = "부부 모두 소득이 있는 경우"


class _NoEmbedding:
    dimension = 16

    def embed(self, texts: Any) -> list[list[float]]:
        raise AssertionError("소득 금액표 읽기는 임베딩하지 않는다")


@pytest.fixture(scope="module")
def search() -> Iterator[HybridNoticeSearch]:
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
                ([L11, GWANGGYO],),
            ).fetchone()
        except psycopg.Error:
            pytest.skip("로컬 데이터 없음: 말뭉치 테이블이 없다 (적재 전 DB)")
    if not row or row[0] < 2:
        pytest.skip("로컬 데이터 없음: 로컬 말뭉치에 2026000573·2026000527 공고가 없다")

    @contextmanager
    def read_only() -> Iterator[Any]:
        with psycopg.connect(url, connect_timeout=5) as conn:
            conn.read_only = True
            yield conn

    yield HybridNoticeSearch(read_only, _NoEmbedding())


def test_l11_returns_the_15p_income_table_with_dual_income_rows(search) -> None:
    tables = search.income_table([L11])
    assert {(c.page, c.item_no) for c in tables} >= {(15, "4-■14")}
    first = [c for c in tables if (c.page, c.item_no) == (15, "4-■14")]
    assert any(DUAL_ROW in c.quote and "~9,040,516원" in c.quote for c in first)
    assert all(c.notice_id == L11 for c in tables)

    picked = select_income_table_chunks(tables, (), dual_income=True)
    assert [(c.page, c.item_no) for c in picked] == [(15, "4-■14"), (15, "4-■14")]
    assert all(DUAL_ROW in c.quote for c in picked)


def test_2026000527_returns_the_16_17p_income_table(search) -> None:
    tables = search.income_table([GWANGGYO])
    main = [c for c in tables if c.item_no == "Ⅱ-■22"]
    assert {c.page for c in main} == {16, 17}
    assert any("15,067,526" in c.quote and "본인 및 배우자가 모두 소득" in c.quote for c in main)
    # 청크 전체를 싣는다 (공고 안 인용 길이 1000자, 표 청크는 약 800자)
    assert all(not c.quote.endswith("…") for c in main)

    picked = select_income_table_chunks(tables, ("신혼부부 특별공급",), dual_income=True)
    assert len(picked) == 2
    assert all("신혼" in c.quote.split("\n", 1)[1] for c in picked)  # 제목 줄 말고 본문에
