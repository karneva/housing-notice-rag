"""운영 조립 루트(create_serving_app) + 실제 PostgreSQL(pgvector) 통합 테스트.

docker compose up -d postgres
.venv\\Scripts\\python.exe -m pytest tests/api -m integration -q

임시 스키마에 공고 v1(원공고) → v2(정정공고, 항목 하나 교체)를 게시하고 경쟁률 원값을 넣은 뒤,
운영과 같은 조립(psycopg_pool 풀, HybridNoticeSearch, CompetitionService, PublishedDataVersion)으로
POST /api/ask를 부른다. 연결은 DATABASE_URL의 options(search_path)로 임시 스키마를 본다.
임베딩은 HashingEmbedder(ALLOW_HASHING_EMBEDDER=1로 허용), 조건 추출은 규칙 기반(키 불필요).
"""

from __future__ import annotations

import logging
import os
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("psycopg_pool")

from housing_rag.composition import create_serving_app  # noqa: E402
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
from housing_rag.store import repository as repo  # noqa: E402
from housing_rag.store.embedding import HashingEmbedder  # noqa: E402

pytestmark = pytest.mark.integration

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"
DIM = 32
EMBEDDER = HashingEmbedder(DIM)
QUESTION = (
    "세종 신혼부부 특별공급 소득 기준 확인할 것 알려줘. 경쟁률도 비교해줘. "
    "직장은 정부세종청사 근처야. 통근도 봐줘."
)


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
    closed: list[ChunkVersion] | None = None,
) -> None:
    repo.upsert_documents(conn, [document])
    repo.begin_batch(conn, batch_id, data_as_of=date(2026, 3, 3))
    repo.mark_notice_validating(
        conn, "N1", version, batch_id=batch_id, document_id=document.document_id
    )
    embeddings = EMBEDDER.embed([v.chunk.text for v in opened])
    repo.upsert_chunk_versions(conn, batch_id, opened, embeddings)
    repo.close_chunk_versions(conn, batch_id, list(closed or []))
    assert repo.mark_batch_validated(conn, batch_id)
    assert repo.publish_batch(conn, batch_id).published


@pytest.fixture
def seeded_url() -> Iterator[str]:
    base = os.environ.get("DATABASE_URL") or DEFAULT_DATABASE_URL
    try:
        conn = psycopg.connect(base, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL 연결 실패 ({type(exc).__name__}): docker compose up -d postgres")
    schema = f"test_serving_{uuid.uuid4().hex[:10]}"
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


def _env(url: str, **extra: str) -> dict[str, str]:
    return {
        "DATABASE_URL": url,
        "HOUSING_RAG_DATABASE": "local",
        "EMBEDDING_PROVIDER": "hashing",
        "ALLOW_HASHING_EMBEDDER": "1",  # 시드도 HashingEmbedder로 넣었다 (운영은 거절)
        "EMBEDDING_DIM": str(DIM),
        "LLM_PROVIDER": "rule",
        **extra,
    }


def _cards(body: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {c["kind"]: c for c in body["cards"]}


def test_serving_app_answers_from_published_postgres(
    seeded_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    app = create_serving_app(_env(seeded_url))
    try:
        with TestClient(app) as client:
            response = client.post("/api/ask", json={"question": QUESTION})
            second = client.post("/api/ask", json={"question": QUESTION})  # 풀 재사용
    finally:
        for built in app.state.serving_components:
            built.close()

    assert response.status_code == 200 and second.status_code == 200
    body = response.json()
    cards = _cards(body)
    assert body["status"] == "partial"  # 통근 카드만 실패 (NEO4J_URI 없음)
    assert body["data_as_of"] == "2026-03-03"

    checklist = cards["notice_checklist"]
    assert checklist["status"] == "ok"
    quotes = {e["quote"]: e for e in checklist["evidence"] + checklist["income_proof_evidence"]}
    assert "신혼부부 특별공급 소득 기준 130% 이하" not in quotes  # v2에서 닫힌 문구
    corrected = quotes["신혼부부 특별공급 소득 기준 140% 이하로 정정"]
    assert corrected["notice_version"] == 2 and corrected["document_kind"] == "correction"

    competition = cards["competition"]
    assert competition["status"] == "ok"
    assert [n["notice_id"] for n in competition["compared_notices"]] == ["C1", "C2", "C3"]
    assert competition["total_supply"] == 150 and competition["total_applicants"] == 530

    commute = cards["commute"]
    assert commute["status"] == "temporary_failure"
    assert commute["error_type"] == "CommuteNotConfigured"
    assert _cards(second.json())["notice_checklist"]["status"] == "ok"

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "정부세종청사" not in logged and "신혼부부" not in logged
    assert "housing:housing" not in logged  # 로컬 기본 주소의 자격 증명도 남기지 않는다


def test_unreachable_neo4j_fails_only_commute_and_cools_down(seeded_url: str) -> None:
    env = _env(
        seeded_url,
        NEO4J_URI="bolt://127.0.0.1:1",
        NEO4J_PASSWORD="neo-Secret-pw",
        NEO4J_TIMEOUT_S="1",
    )
    app = create_serving_app(env)
    try:
        with TestClient(app) as client:
            first = client.post("/api/ask", json={"question": QUESTION})
            started = time.perf_counter()
            second = client.post("/api/ask", json={"question": QUESTION})
            second_ms = (time.perf_counter() - started) * 1000
    finally:
        for built in app.state.serving_components:
            built.close()

    for response in (first, second):
        cards = _cards(response.json())
        assert cards["notice_checklist"]["status"] == "ok"
        assert cards["competition"]["status"] == "ok"
        assert cards["commute"]["status"] == "temporary_failure"
    assert _cards(second.json())["commute"]["error_type"] == "CommuteCoolingDown"
    assert "neo-Secret-pw" not in first.text + second.text
    assert second_ms < 3000
