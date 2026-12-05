"""원격 PostgreSQL(Neon) 짧은 점검: 임시 스키마에 합성 청크를 넣고 검색해 본 뒤 지운다.

    python -m housing_rag.deploy.neon_smoke --target-env NEON_DIRECT_URL \
        [--dim 512] [--storage halfvec] [--rows 200]

순서 (단계마다 걸린 시간을 잰다)
1. 연결, pgvector 확장 보장(CREATE EXTENSION IF NOT EXISTS vector SCHEMA public)
2. 스키마 smoke_<hex> 생성, store 마이그레이션 (HNSW 없이)
3. 합성 청크 N개 적재 -> 검증 -> 게시 (실제 적재 경로 store.repository)
4. HNSW 생성, ANALYZE
5. 하이브리드 검색 (store.retrieval.HybridNoticeSearch, 저장 형식 자동 감지): 첫 호출 + 반복 중앙값
6. 스키마 DROP (실패해도 finally에서 지운다)

실제 데이터는 넣지 않는다. 임베딩은 HashingEmbedder(외부 API 없음)다.
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime

import psycopg
from psycopg import sql as pgsql

from housing_rag.deploy.connection import (
    DeployError,
    check_identifier,
    connect,
    redact,
    resolve_env_url,
)
from housing_rag.domain import (
    META_REGION,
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
from housing_rag.store.retrieval import HybridNoticeSearch

TOPICS = (
    "특별공급 신혼부부 소득 기준은 도시근로자 월평균소득 140% 이하",
    "일반공급 1순위 청약통장 가입기간 24개월 이상 예치금 충족",
    "다자녀 가구 특별공급 미성년 자녀 3명 이상 무주택 세대구성원",
    "생애최초 특별공급 소득세 납부 5년 이상 무주택",
    "노부모 부양 특별공급 만 65세 이상 직계존속 3년 이상 부양",
    "전매제한 기간과 거주의무 기간 안내",
    "청약 접수 일정 당첨자 발표 계약 체결 일정",
    "부적격 당첨자 처리와 재당첨 제한 기간",
)
REGIONS = ("세종특별자치시", "서울특별시", "경기도 화성시", "부산광역시")
QUERY = "신혼부부 특별공급 소득 기준"


@dataclass
class SmokeReport:
    schema: str
    storage: str
    dim: int
    rows: int
    server_version: str = ""
    pgvector_version: str = ""
    database_bytes_before: int | None = None
    schema_bytes: int | None = None
    timings_ms: dict[str, float] = field(default_factory=dict)
    search_cold_ms: float | None = None
    search_warm_median_ms: float | None = None
    top_items: list[str] = field(default_factory=list)
    detected_storage: str | None = None
    dropped: bool = False


def synthetic_chunks(rows: int) -> tuple[list[SourceDocument], list[ChunkVersion]]:
    """공고 4건(문서 4개)에 나눠 담은 합성 청크."""
    documents = []
    for i in range(len(REGIONS)):
        documents.append(
            SourceDocument(
                notice_id=f"SMOKE{i}",
                document_id=f"smoke-doc-{i}",
                kind=DocumentKind.ORIGINAL,
                source_url=f"https://example.invalid/smoke-{i}.pdf",
                source_name="smoke",
                base_date=date(2026, 12, 1),
                collected_at=datetime(2026, 12, 1, tzinfo=UTC),
                checksum=f"smoke-{i}",
                path=f"smoke-{i}.pdf",
            )
        )
    versions = []
    for n in range(rows):
        doc = documents[n % len(documents)]
        topic = TOPICS[n % len(TOPICS)]
        text = f"{topic}. 항목 {n}: {REGIONS[n % len(REGIONS)]} 공고 세부 내용 {n * 7 % 97}"
        versions.append(
            ChunkVersion(
                Chunk(
                    chunk_key=f"{doc.document_id}:{n}:0",
                    notice_id=doc.notice_id,
                    document_id=doc.document_id,
                    page=1 + n // 10,
                    item_no=str(n),
                    kind=BlockKind.TEXT,
                    heading=topic.split()[0],
                    text=text,
                    content_hash=f"smoke-{n}",
                    metadata={META_REGION: REGIONS[n % len(REGIONS)]},
                ),
                1,
            )
        )
    return documents, versions


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 1)


def run_smoke(
    conn: psycopg.Connection,
    *,
    dim: int = 512,
    storage: str = "halfvec",
    rows: int = 200,
    schema_name: str | None = None,
    warm_runs: int = 5,
    log: Callable[[str], None] = print,
) -> SmokeReport:
    """autocommit 연결에서 점검을 돌린다. 만든 스키마는 항상 지운다."""
    schema.check_storage(storage)
    if rows < 1:
        raise ValueError("rows는 1 이상")
    name = check_identifier(schema_name or f"smoke_{uuid.uuid4().hex[:10]}")
    if not name.startswith("smoke_"):
        raise DeployError(
            "점검 스키마 이름은 smoke_로 시작해야 한다 (실수로 다른 스키마를 지우지 않게)"
        )
    report = SmokeReport(schema=name, storage=storage, dim=dim, rows=rows)
    t = report.timings_ms

    started = time.perf_counter()
    row = conn.execute("SELECT current_setting('server_version')").fetchone()
    report.server_version = str(row[0]) if row else ""
    t["roundtrip"] = _ms(started)

    started = time.perf_counter()
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector SCHEMA public")
    t["create_extension"] = _ms(started)
    row = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
    report.pgvector_version = str(row[0]) if row else ""
    row = conn.execute("SELECT pg_database_size(current_database())").fetchone()
    report.database_bytes_before = int(row[0]) if row else None

    ident = pgsql.Identifier(name)
    previous = conn.execute("SHOW search_path").fetchone()
    conn.execute(pgsql.SQL("CREATE SCHEMA {}").format(ident))
    try:
        conn.execute(pgsql.SQL("SET search_path TO {}, public").format(ident))
        started = time.perf_counter()
        repo.apply_migrations(conn, dim, storage=storage, create_vector_index=False)  # type: ignore[arg-type]
        t["migrate"] = _ms(started)

        embedder = HashingEmbedder(dim)
        repo.set_embedding_identity(conn, *repo.embedding_identity_of(embedder), dim=dim)
        documents, versions = synthetic_chunks(rows)
        embeddings = embedder.embed([v.chunk.text for v in versions])
        started = time.perf_counter()
        repo.upsert_documents(conn, documents)
        repo.begin_batch(conn, "smoke-batch")
        repo.upsert_chunk_versions(conn, "smoke-batch", versions, embeddings)
        repo.mark_batch_validated(conn, "smoke-batch")
        result = repo.publish_batch(conn, "smoke-batch")
        if not result.published:
            raise DeployError(f"점검 배치 게시 실패: {result.reason}")
        t["load_and_publish"] = _ms(started)

        started = time.perf_counter()
        repo.rebuild_vector_index(
            conn,
            m=schema.DEFAULT_HNSW_M,
            ef_construction=schema.DEFAULT_HNSW_EF_CONSTRUCTION,
        )
        t["hnsw_build"] = _ms(started)
        started = time.perf_counter()
        conn.execute("ANALYZE chunks")
        t["analyze"] = _ms(started)

        search = HybridNoticeSearch(lambda: nullcontext(conn), embedder)
        started = time.perf_counter()
        citations = search.search(QUERY, QueryConditions(region="세종"), k=5)
        report.search_cold_ms = _ms(started)
        report.detected_storage = search.embedding_storage
        report.top_items = [c.item_no for c in citations]
        warm = []
        for _ in range(warm_runs):
            started = time.perf_counter()
            search.search(QUERY, QueryConditions(region="세종"), k=5)
            warm.append((time.perf_counter() - started) * 1000)
        report.search_warm_median_ms = round(statistics.median(warm), 1) if warm else None

        row = conn.execute(
            "SELECT coalesce(sum(pg_total_relation_size(c.oid)), 0) FROM pg_class c "
            "WHERE c.relnamespace = to_regnamespace(%s) AND c.relkind IN ('r', 'm')",
            (name,),
        ).fetchone()
        report.schema_bytes = int(row[0]) if row else None
    finally:
        started = time.perf_counter()
        conn.execute(pgsql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(ident))
        t["drop_schema"] = _ms(started)
        if previous:
            conn.execute(f"SET search_path TO {previous[0]}")
        row = conn.execute("SELECT to_regnamespace(%s) IS NULL", (name,)).fetchone()
        report.dropped = bool(row and row[0])
    log(format_report(report))
    return report


def format_report(report: SmokeReport) -> str:
    lines = [
        f"서버 PostgreSQL {report.server_version}, pgvector {report.pgvector_version}",
        f"스키마 {report.schema}: {report.storage}({report.dim}) 합성 청크 {report.rows}개",
        "",
        "| 단계 | ms |",
        "|---|---:|",
    ]
    lines += [f"| {k} | {v:,.1f} |" for k, v in report.timings_ms.items()]
    lines += [
        f"| search (첫 호출, 형식 감지 포함) | {report.search_cold_ms} |",
        f"| search (반복 중앙값) | {report.search_warm_median_ms} |",
        "",
        f"감지한 저장 형식: {report.detected_storage}, 상위 항목: {report.top_items}",
        f"점검 스키마 크기: {(report.schema_bytes or 0) / 1_000_000:.2f} MB, "
        f"DB 크기(점검 전): {(report.database_bytes_before or 0) / 1_000_000:.1f} MB",
        f"스키마 삭제: {'완료' if report.dropped else '실패 - 수동 확인 필요'}",
    ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m housing_rag.deploy.neon_smoke")
    p.add_argument("--target-env", default="NEON_DIRECT_URL")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--dim", type=int, default=512)
    p.add_argument("--storage", choices=schema.EMBEDDING_STORAGES, default="halfvec")
    p.add_argument("--rows", type=int, default=200)
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        url = resolve_env_url(args.target_env, args.env_file)
        started = time.perf_counter()
        conn = connect(url, autocommit=True)
        connect_ms = _ms(started)
        try:
            report = run_smoke(conn, dim=args.dim, storage=args.storage, rows=args.rows)
        finally:
            conn.close()
    except (DeployError, repo.SchemaMismatchError, psycopg.Error, ValueError) as exc:
        print(f"smoke 실패: {redact(exc)}", file=sys.stderr)
        return 1
    print(f"연결: {connect_ms} ms")
    if args.json:
        import json

        print(json.dumps(asdict(report) | {"connect_ms": connect_ms}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
