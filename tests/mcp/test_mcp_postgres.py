"""MCP 서버 + 실제 PostgreSQL(pgvector) 통합 테스트.

docker compose up -d postgres
.venv\\Scripts\\python.exe -m pytest tests/mcp -m integration -q

임시 스키마에 공고 v1(원공고) → v2(정정공고, 항목 하나 교체)를 게시하고, 경쟁률 원값과 지역
지표를 넣은 뒤, postgres 도구 묶음(build_toolset)으로 띄운 MCP 서버를 부른다. 연결은
DATABASE_URL의 options(search_path)로 임시 스키마를 본다. 임베딩은 HashingEmbedder(키 불필요).
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import quote

import pytest

pytest.importorskip("mcp")
psycopg = pytest.importorskip("psycopg")

from mcp.client.client import Client  # noqa: E402

from housing_rag.domain import (  # noqa: E402
    META_REGION,
    META_SUPPLY_TYPES,
    BlockKind,
    Chunk,
    ChunkVersion,
    CompetitionRecord,
    DocumentKind,
    SourceDocument,
)
from housing_rag.mcp.server import create_server  # noqa: E402
from housing_rag.mcp.toolset import build_toolset  # noqa: E402
from housing_rag.store import repository as repo  # noqa: E402
from housing_rag.store.embedding import HashingEmbedder  # noqa: E402

pytestmark = pytest.mark.integration

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"
DIM = 32
EMBEDDER = HashingEmbedder(DIM)


def _doc(document_id: str, *, correction_of: str | None = None) -> SourceDocument:
    return SourceDocument(
        notice_id="N1",
        document_id=document_id,
        kind=DocumentKind.CORRECTION if correction_of else DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=date(2026, 3, 2),
        collected_at=datetime(2026, 3, 3, 9, 0, tzinfo=UTC),
        checksum=f"sha-{document_id}",
        path=f"/snapshots/{document_id}.pdf",
        corrects_document_id=correction_of,
    )


def _chunk(document_id: str, item_no: str, text: str, page: int) -> Chunk:
    return Chunk(
        chunk_key=f"{document_id}:{item_no}:0",
        notice_id="N1",
        document_id=document_id,
        page=page,
        item_no=item_no,
        kind=BlockKind.TEXT,
        heading=f"{item_no}항",
        text=text,
        content_hash=f"hash-{document_id}-{item_no}",
        metadata={META_REGION: "세종특별자치시", META_SUPPLY_TYPES: "신혼부부 특별공급"},
    )


def _publish(
    conn: Any,
    batch_id: str,
    document: SourceDocument,
    version: int,
    opened: list[ChunkVersion],
    closed: list[ChunkVersion] = (),  # type: ignore[assignment]
) -> None:
    repo.upsert_documents(conn, [document])
    repo.begin_batch(conn, batch_id, data_as_of=date(2026, 3, 3))
    repo.mark_notice_validating(
        conn, "N1", version, batch_id=batch_id, document_id=document.document_id
    )
    embeddings = EMBEDDER.embed([v.chunk.text for v in opened])
    repo.upsert_chunk_versions(conn, batch_id, opened, embeddings)
    repo.close_chunk_versions(conn, batch_id, list(closed))
    assert repo.mark_batch_validated(conn, batch_id)
    assert repo.publish_batch(conn, batch_id).published


@pytest.fixture
def seeded_url() -> Iterator[str]:
    base = os.environ.get("DATABASE_URL") or DEFAULT_DATABASE_URL
    try:
        conn = psycopg.connect(base, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL 연결 실패 ({type(exc).__name__}): docker compose up -d postgres")
    schema = f"test_mcp_{uuid.uuid4().hex[:10]}"
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    conn.execute(f"CREATE SCHEMA {schema}")
    conn.execute(f"SET search_path TO {schema}, public")
    try:
        repo.apply_migrations(conn, DIM)
        income_v1 = _chunk("D1", "Ⅲ-2", "신혼부부 특별공급 소득 기준 130% 이하", 7)
        proof = _chunk("D1", "Ⅳ-1", "휴직자는 휴직 전 소득 증빙 서류를 제출", 12)
        _publish(conn, "b1", _doc("D1"), 1, [ChunkVersion(income_v1, 1), ChunkVersion(proof, 1)])
        income_v2 = _chunk("D2", "Ⅲ-2", "신혼부부 특별공급 소득 기준 140% 이하로 정정", 7)
        _publish(
            conn,
            "b2",
            _doc("D2", correction_of="D1"),
            2,
            [ChunkVersion(income_v2, 2)],
            [ChunkVersion(income_v1, 1, 2)],
        )
        repo.upsert_competition_records(
            conn,
            [
                CompetitionRecord(
                    "C1", "세종", date(2024, 3, 1), "신혼부부 특별공급", "84A", 40, 200
                ),
                CompetitionRecord(
                    "C2", "세종", date(2024, 9, 1), "신혼부부 특별공급", "84A", 60, 180
                ),
                CompetitionRecord(
                    "C3", "세종", date(2025, 2, 1), "신혼부부 특별공급", "84A", 50, 150
                ),
                CompetitionRecord(
                    "C4", "세종", date(2025, 5, 1), "신혼부부 특별공급", "84A", 30, None
                ),
            ],
        )
        options = quote(f"-csearch_path={schema},public")
        separator = "&" if "?" in base else "?"
        yield f"{base}{separator}options={options}"
    finally:
        conn.execute(f"DROP SCHEMA {schema} CASCADE")
        conn.close()


def _env(url: str) -> dict[str, str]:
    return {
        "DATABASE_URL": url,
        "EMBEDDING_PROVIDER": "hashing",
        "EMBEDDING_DIM": str(DIM),
        "EMBEDDING_CACHE_PATH": "off",
    }


async def _call(session: Client, name: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await session.call_tool(name, args)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


async def test_mcp_tools_against_published_postgres(seeded_url: str) -> None:
    toolset = build_toolset(_env(seeded_url))
    assert toolset.data_source == "postgres"
    try:
        async with Client(create_server(toolset)) as session:
            version = await _call(session, "get_data_version", {})
            current = await _call(
                session,
                "search_notice_evidence",
                {"question": "신혼부부 소득 기준", "region": "세종", "max_results": 5},
            )
            v1 = await _call(
                session,
                "search_notice_evidence",
                {
                    "question": "신혼부부 소득 기준",
                    "region": "세종",
                    "notice_id": "N1",
                    "as_of_version": 1,
                },
            )
            too_new = await _call(
                session,
                "search_notice_evidence",
                {"question": "신혼부부 소득 기준", "notice_id": "N1", "as_of_version": 3},
            )
            competition = await _call(
                session,
                "get_competition_stats",
                {"region": "세종", "supply_types": ["신혼부부 특별공급"]},
            )
            commute = await _call(session, "get_commute_options", {"destination": "정부세종청사"})
    finally:
        toolset.close()

    assert version["status"] == "ok" and version["data_as_of"] == "2026-03-03"

    assert current["status"] == "ok"
    quotes = {c["quote"]: c for c in current["citations"]}
    assert "신혼부부 특별공급 소득 기준 130% 이하" not in quotes  # v2에서 닫힌 문구
    corrected = quotes["신혼부부 특별공급 소득 기준 140% 이하로 정정"]
    assert corrected["document_kind"] == "correction"
    assert corrected["notice_version"] == 2 and corrected["valid_from_version"] == 2
    assert corrected["page"] == 7 and corrected["item_no"] == "Ⅲ-2"
    assert quotes["휴직자는 휴직 전 소득 증빙 서류를 제출"]["version_label"] == (
        "원공고 문구, 공고 버전 v2 기준"
    )

    assert v1["published_version"] == 2
    v1_quotes = {c["quote"] for c in v1["citations"]}
    assert "신혼부부 특별공급 소득 기준 130% 이하" in v1_quotes
    assert "신혼부부 특별공급 소득 기준 140% 이하로 정정" not in v1_quotes

    assert competition["status"] == "ok"
    assert competition["included_notice_ids"] == ["C1", "C2", "C3"]
    assert competition["total_supply"] == 150 and competition["total_applicants"] == 530
    assert [e["notice_id"] for e in competition["exclusions"]] == ["C4"]

    assert too_new["status"] == "needs_info" and "v2까지" in too_new["message"]

    assert commute["status"] == "temporary_failure"
    assert commute["error_type"] == "not_configured"


def test_pool_connections_set_statement_timeout(seeded_url: str) -> None:
    """MCP 풀(composition.PostgresPool + configure)의 연결마다 statement_timeout이 걸린다."""
    from housing_rag.composition import ServingConfig
    from housing_rag.mcp.toolset import STATEMENT_TIMEOUT_MS, mcp_pool

    pool = mcp_pool(seeded_url, ServingConfig.from_env({"DATABASE_URL": seeded_url}))
    try:
        with pool.connection() as conn:
            value = conn.execute("SHOW statement_timeout").fetchone()[0]
    finally:
        pool.close()
    assert value in (f"{STATEMENT_TIMEOUT_MS}ms", f"{STATEMENT_TIMEOUT_MS // 1000}s")
