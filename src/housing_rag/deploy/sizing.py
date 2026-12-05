"""청크당 저장 바이트 실측과 원격(Neon) 용량 예측.

    python -m housing_rag.deploy.sizing [--rows 6000] [--dims 512 1024 1536]
        [--storages vector halfvec] [--limit-mb 1024] [--headroom 0.3]

- 로컬 PostgreSQL(DATABASE_URL)의 임시 스키마(sizing_<hex>)마다 (저장 형식, 차원) 한 조합씩
  실제 적재 경로(store.repository)로 청크를 넣고, HNSW를 만든 뒤 크기를 잰다. 끝나면 스키마를
  지운다. Neon 저장 용량은 쓰지 않는다.
- 청크 본문은 평가 말뭉치(eval/.cache/blocks, data/raw/applyhome*/manifest.jsonl)의 실제
  청크를 쓴다 (텍스트 길이·키워드 토큰·TOAST 압축이 실제와 같게). 임베딩은 임의 단위 벡터다.
  HNSW 크기는 벡터 값에 거의 영향을 받지 않는다 (원소 크기 + 이웃 목록).
- 청크당 바이트 = heap(본 테이블) + TOAST + HNSW + GIN + B-tree 인덱스 합 / 행 수.
- 검색 토큰 문서 빈도 표(search_token_df)는 청크 수가 아니라 고유 토큰 수에 비례하므로 따로 잰다
  (token_df_bytes)·따로 더한다(estimated_token_df_bytes).
- 예측 = 청크당 바이트 x 공고당 청크 수 x 공고 수 + 고정분(빈 DB·작은 테이블).
  공고당 청크 수는 말뭉치 파싱 결과의 문서당 평균을 쓴다.
- 롤링 창(deploy.retention): 공고 기준일 월별 청크 수로 '최근 N개월' 창의 크기를 낸다
  (project_window: 지금 창과, 지금까지 있던 어느 연속 N개월 중 가장 큰 창).
  largest_fitting_window는 예산 안에 드는 가장 긴 창을 고른다.

Neon 용량 메모: 요금제 한도는 논리 데이터 크기 기준이지만, 대량 적재 직후에는 WAL(히스토리)이
복구 보존 기간 동안 더 잡힐 수 있다. 그래서 여유분(headroom)을 둔다.
"""

from __future__ import annotations

import argparse
import math
import pickle
import random
import statistics
import sys
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import psycopg

from housing_rag.deploy.connection import DeployError, connect, redact, resolve_env_url
from housing_rag.domain import Chunk, ChunkVersion, SourceDocument
from housing_rag.store import repository as repo
from housing_rag.store import schema
from housing_rag.store.ops import ops_size_estimate

DEFAULT_MANIFESTS = (
    ("data/raw/applyhome-national/manifest.jsonl", "data/raw/applyhome-national"),
    ("data/raw/applyhome/manifest.jsonl", "data/raw/applyhome"),
)
DEFAULT_CACHE_DIR = Path("eval/.cache/blocks")
NOTICES_1Y = 329
NOTICES_5Y = 1637
# 빈 DB(시스템 카탈로그·확장) + 작은 테이블(공고·문서·버전·경쟁률·지역 지표) 몫 고정분
DEFAULT_FIXED_MB = 16.0
GIB = 1024 * 1024 * 1024
MIB = 1024 * 1024

# 실측 계수: 청크당 바이트 = A + B x dim (256/512/1024/1536 최소제곱, m=16, ef=64, GIN·HNSW는
# 적재 뒤 생성). 실제 값은 페이지 채움 때문에 계단형이라 차원 사이 값은 근사다. publish
# --dry-run의 예상 크기에 쓴다. 다시 재면(python -m housing_rag.deploy.sizing) 출력의
# '맞춤 계수'로 갱신한다.
# 현재 모양(키워드 tsvector를 저장하지 않고 식 GIN 인덱스, store.schema '키워드 검색 토큰'):
# 2026-12-05, 로컬 PG 17 + pgvector, 말뭉치 170,271청크 중 임의 8,000개(seed 7). 전체로 잰
# vector 256·512는 4,334·7,455 B로 이 표본(4,774·7,904 B)보다 약 6~9% 작다(행이 많을수록 GIN·
# B-tree 행당 몫이 준다). 그래서 이 계수는 조금 넉넉하게 잡힌다.
BYTES_PER_CHUNK_FIT: dict[str, tuple[float, float]] = {
    "vector": (2362.1, 11.485),
    "halfvec": (2116.3, 5.559),
}
# 실규모 실측 (저장 형식, 차원) -> 청크당 바이트. 있으면 맞춤 계수보다 먼저 쓴다.
# halfvec 512: 2026-12-05, 로컬 public 1년 창 166,952청크(OpenAI text-embedding-3-small 512,
# deploy.load_corpus 적재, VACUUM ANALYZE 뒤). heap 1,668 + TOAST 675 + HNSW(m=16, ef=64) 901 +
# 식 GIN 588(적재 경로로 자란 크기; 새로 만들면 522) + B-tree 145 = 3,977 B
# (eval/results/neon-plan-1y.md). 같은 조합의 맞춤 계수(4,962 B)는 8천 개 표본이라 약 25% 크게
# 잡혀, 1년 창(실측 653 MiB)을 publish 상한(717 MiB)이 802 MiB로 보고 거부했다.
BYTES_PER_CHUNK_MEASURED: dict[tuple[str, int], float] = {
    ("halfvec", 512): 3977.0,
}
# 옛 모양(search_tokens tsvector 열 저장, 2026-12-05, 실제 청크 6,159개). 비교용.
BYTES_PER_CHUNK_FIT_STORED_TSVECTOR: dict[str, tuple[float, float]] = {
    "vector": (5149.8, 11.105),
    "halfvec": (5219.7, 4.878),
}


# 검색 토큰 문서 빈도 표(store.schema '키워드 질의 고르기'). 청크 수에 비례하지 않고 고유 토큰
# 수에 비례한다. 고유 토큰 수 ≈ K x 청크^beta (Heaps 법칙): 1년 창 전국 공고 청크 166,952개를 공고
# 단위로 임의 순서로 쌓으며 7점(5천~16.7만)에서 맞췄다(2026-12-05, 16.7만 청크에 115,265개).
# 토큰당 바이트는 그 표를 로컬 PG 17에 COPY + VACUUM한 크기(힙 + 기본키, 10,289,152 B).
TOKEN_DF_VOCAB_FIT = (1349.6, 0.3712)
TOKEN_DF_BYTES_PER_TOKEN = 89.3


def estimated_token_df_bytes(chunk_rows: int) -> int:
    """청크 chunk_rows개를 실은 DB의 문서 빈도 표 예상 크기 (바이트)."""
    if chunk_rows <= 0:
        return 0
    k, beta = TOKEN_DF_VOCAB_FIT
    return int(k * chunk_rows**beta * TOKEN_DF_BYTES_PER_TOKEN)


# ---------------------------------------------------------------------------
# 롤링 창 예측 (deploy.retention, deploy.refresh)
# ---------------------------------------------------------------------------


def _month_key(value: str) -> tuple[int, int]:
    year, month = value.split("-")[:2]
    return int(year), int(month)


def _month_label(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def contiguous_months(chunks_by_month: Mapping[str, int]) -> list[tuple[str, int]]:
    """'YYYY-MM' → 청크 수를 첫 달부터 마지막 달까지 빈 달(0)을 채워 순서대로."""
    if not chunks_by_month:
        return []
    keys = sorted(_month_key(k) for k in chunks_by_month)
    (year, month), last = keys[0], keys[-1]
    out: list[tuple[str, int]] = []
    while (year, month) <= last:
        label = _month_label(year, month)
        out.append((label, int(chunks_by_month.get(label, 0))))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return out


@dataclass(frozen=True)
class WindowProjection:
    """최근 months개월 창의 예상 크기. latest = 마지막 months개월(지금 창), worst = 지금까지
    있던 어느 연속 months개월 중 가장 큰 창(계절 변동의 상한 근사)."""

    months: int
    latest_chunks: int
    worst_chunks: int
    latest_bytes: int
    worst_bytes: int
    budget_bytes: int | None

    @property
    def fits(self) -> bool:
        return self.budget_bytes is None or self.latest_bytes <= self.budget_bytes

    @property
    def worst_fits(self) -> bool:
        return self.budget_bytes is None or self.worst_bytes <= self.budget_bytes


def window_bytes(
    chunk_rows: int,
    storage: str,
    dim: int,
    *,
    other_bytes: int = int(DEFAULT_FIXED_MB * MIB),
) -> int:
    """청크 chunk_rows개를 실은 원격의 예상 크기: 청크(모든 인덱스 포함) + 검색 토큰 문서 빈도
    + 운영 테이블 + 그 밖의 고정분(빈 DB·작은 테이블, 기본 DEFAULT_FIXED_MB)."""
    return int(
        chunk_rows * estimated_bytes_per_chunk(storage, dim)
        + estimated_token_df_bytes(chunk_rows)
        + ops_size_estimate()
        + other_bytes
    )


def project_window(
    chunks_by_month: Mapping[str, int],
    months: int,
    storage: str,
    dim: int,
    *,
    budget_bytes: int | None = None,
    other_bytes: int = int(DEFAULT_FIXED_MB * MIB),
) -> WindowProjection:
    """공고 기준일 월별 청크 수로 최근 months개월 창의 크기를 예측한다."""
    if months < 1:
        raise ValueError("months는 1 이상")
    series = [n for _, n in contiguous_months(chunks_by_month)]
    latest = sum(series[-months:])
    sums = [sum(series[i : i + months]) for i in range(max(1, len(series) - months + 1))]
    worst = max(sums, default=0)
    return WindowProjection(
        months=months,
        latest_chunks=latest,
        worst_chunks=worst,
        latest_bytes=window_bytes(latest, storage, dim, other_bytes=other_bytes),
        worst_bytes=window_bytes(worst, storage, dim, other_bytes=other_bytes),
        budget_bytes=budget_bytes,
    )


def largest_fitting_window(
    chunks_by_month: Mapping[str, int],
    storage: str,
    dim: int,
    *,
    budget_bytes: int,
    max_months: int,
    min_months: int = 1,
    other_bytes: int = int(DEFAULT_FIXED_MB * MIB),
) -> int | None:
    """최근 창이 예산 안에 드는 가장 긴 개월 수 (min_months..max_months). 없으면 None."""
    for months in range(max_months, min_months - 1, -1):
        p = project_window(
            chunks_by_month,
            months,
            storage,
            dim,
            budget_bytes=budget_bytes,
            other_bytes=other_bytes,
        )
        if p.fits:
            return months
    return None


def estimated_bytes_per_chunk(storage: str, dim: int, *, stored_tsvector: bool = False) -> float:
    """실측으로 본 청크당 바이트 (모든 인덱스 포함). stored_tsvector면 옛 저장 열 모양.

    현재 모양은 실규모 실측(BYTES_PER_CHUNK_MEASURED)이 있으면 그 값, 없으면 맞춤 계수.
    """
    schema.check_storage(storage)
    if not stored_tsvector and (storage, dim) in BYTES_PER_CHUNK_MEASURED:
        return BYTES_PER_CHUNK_MEASURED[(storage, dim)]
    fits = BYTES_PER_CHUNK_FIT_STORED_TSVECTOR if stored_tsvector else BYTES_PER_CHUNK_FIT
    a, b = fits[storage]
    return a + b * dim


# ---------------------------------------------------------------------------
# 말뭉치 통계
# ---------------------------------------------------------------------------


@dataclass
class CorpusStats:
    documents: int
    chunks: int
    chunks_per_document: float
    median_chunks_per_document: float
    mean_text_chars: float


def load_corpus_chunks(
    manifests: Sequence[tuple[str, str]] = DEFAULT_MANIFESTS,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> tuple[list[SourceDocument], list[Chunk], CorpusStats]:
    """캐시된 파싱 결과(문서마다 가장 최근 캐시 파일)를 적재 경로와 같은 방식으로 청킹한다.

    캐시 파일은 이 저장소의 eval.corpus가 만든 pickle이다 (외부 입력이 아니다).
    """
    from housing_rag.eval.corpus import chunk_document, read_manifest_documents

    docs = {}
    for manifest, root in manifests:
        if Path(manifest).exists():
            for doc in read_manifest_documents(manifest, root):
                docs.setdefault(doc.document.document_id, doc)
    latest: dict[str, Path] = {}
    for path in Path(cache_dir).glob("*.pkl"):
        document_id = path.name.rsplit("-", 2)[0]
        if document_id in docs and (
            document_id not in latest or path.stat().st_mtime > latest[document_id].stat().st_mtime
        ):
            latest[document_id] = path
    if not latest:
        raise DeployError(f"파싱 캐시가 없다: {cache_dir} (eval 말뭉치를 먼저 만들 것)")
    sources: list[SourceDocument] = []
    chunks: list[Chunk] = []
    per_doc: list[int] = []
    for document_id in sorted(latest):
        doc = docs[document_id]
        doc_chunks = chunk_document(doc, pickle.loads(latest[document_id].read_bytes()))
        sources.append(doc.document)
        chunks.extend(doc_chunks)
        per_doc.append(len(doc_chunks))
    stats = CorpusStats(
        documents=len(per_doc),
        chunks=len(chunks),
        chunks_per_document=statistics.mean(per_doc),
        median_chunks_per_document=statistics.median(per_doc),
        mean_text_chars=statistics.mean(len(c.text) for c in chunks),
    )
    return sources, chunks, stats


# ---------------------------------------------------------------------------
# 측정
# ---------------------------------------------------------------------------


@dataclass
class SizeMeasurement:
    storage: str
    dim: int
    rows: int
    heap_bytes: int
    toast_bytes: int
    hnsw_bytes: int
    gin_bytes: int
    btree_bytes: int
    hnsw_build_seconds: float
    load_seconds: float
    # 열별 평균 저장 바이트 (pg_column_size: 압축·TOAST 뒤 값 크기). MEASURED_COLUMNS 중 스키마에
    # 있는 열만 담는다 (search_tokens가 있으면 저장 tsvector 모양, 없으면 식 인덱스 모양).
    column_bytes: dict[str, float] = field(default_factory=dict)
    # 검색 토큰 문서 빈도 표(힙 + 기본키). 청크 수에 비례하지 않아 청크당 바이트에 넣지 않는다.
    token_df_bytes: int = 0

    @property
    def total_bytes(self) -> int:
        return (
            self.heap_bytes + self.toast_bytes + self.hnsw_bytes + self.gin_bytes + self.btree_bytes
        )

    def per_chunk(self, part: str) -> float:
        return getattr(self, f"{part}_bytes") / self.rows

    @property
    def bytes_per_chunk(self) -> float:
        return self.total_bytes / self.rows


# 열별 평균 크기를 재는 chunks 열 (measure_storage의 column_bytes)
MEASURED_COLUMNS = ("embedding", "search_tokens", "text", "heading", "metadata")


def _random_unit_vectors(count: int, dim: int, seed: int) -> list[list[float]]:
    """크기 측정용 무작위 단위 벡터. 값은 크기에 영향이 없어 표준 라이브러리로 만든다
    (numpy는 선언된 의존성이 아니다)."""
    rng = random.Random(seed)
    out = []
    for _ in range(count):
        v = [rng.gauss(0.0, 1.0) for _ in range(dim)]
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        out.append([x / norm for x in v])
    return out


def _size_of(conn: psycopg.Connection, sql: str) -> int:
    row = conn.execute(sql).fetchone()
    return int(row[0] or 0) if row else 0


def measure_storage(
    conn: psycopg.Connection,
    storage: str,
    dim: int,
    documents: Sequence[SourceDocument],
    chunks: Sequence[Chunk],
    *,
    hnsw_m: int = schema.DEFAULT_HNSW_M,
    hnsw_ef_construction: int = schema.DEFAULT_HNSW_EF_CONSTRUCTION,
    maintenance_work_mem: str = "256MB",
    seed: int = 7,
) -> SizeMeasurement:
    """임시 스키마 하나에 청크를 실제 적재 경로로 넣고 크기를 잰다 (autocommit 연결)."""
    schema.check_storage(storage)
    name = f"sizing_{uuid.uuid4().hex[:10]}"
    previous_path = conn.execute("SHOW search_path").fetchone()
    conn.execute(f"CREATE SCHEMA {name}")
    try:
        conn.execute(f"SET search_path TO {name}, public")
        repo.apply_migrations(
            conn,
            dim,
            storage=storage,
            create_vector_index=False,  # type: ignore[arg-type]
        )
        # 임의 단위 벡터: 실제 모델 공간이 아님을 기록한다 (임시 스키마라 끝나면 지워진다)
        repo.set_embedding_identity(conn, "synthetic", f"random-unit-{dim}", dim=dim)
        used_docs = {c.document_id for c in chunks}
        repo.upsert_documents(conn, [d for d in documents if d.document_id in used_docs])
        started = time.perf_counter()
        batch_id = "sizing"
        repo.begin_batch(conn, batch_id)
        vectors = _random_unit_vectors(len(chunks), dim, seed)
        versions = [ChunkVersion(chunk, 1) for chunk in chunks]
        step = 2000
        for start in range(0, len(versions), step):
            repo.upsert_chunk_versions(
                conn, batch_id, versions[start : start + step], vectors[start : start + step]
            )
        repo.mark_batch_validated(conn, batch_id)
        repo.publish_batch(conn, batch_id)
        load_seconds = time.perf_counter() - started
        build_seconds = repo.rebuild_vector_index(
            conn,
            m=hnsw_m,
            ef_construction=hnsw_ef_construction,
            maintenance_work_mem=maintenance_work_mem,
        )
        # GIN은 deploy.publish처럼 적재 뒤 한 번에 만든 크기로 잰다 (행마다 넣은 인덱스는
        # 빠른 갱신 대기 목록을 거쳐 2배 가까이 크다).
        conn.execute(f"REINDEX INDEX {name}.{schema.KEYWORD_INDEX_NAME}")  # 이 스키마만
        conn.execute("VACUUM ANALYZE chunks")
        rows = _size_of(conn, "SELECT count(*) FROM chunks")
        heap = _size_of(
            conn,
            "SELECT pg_relation_size('chunks') + pg_relation_size('chunks', 'fsm') "
            "+ pg_relation_size('chunks', 'vm')",
        )
        toast = _size_of(
            conn,
            "SELECT coalesce(pg_total_relation_size(reltoastrelid), 0) FROM pg_class "
            "WHERE oid = 'chunks'::regclass",
        )
        index_sizes = dict(
            conn.execute(
                "SELECT c.relname, pg_relation_size(i.indexrelid) FROM pg_index i "
                "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = 'chunks'::regclass"
            ).fetchall()
        )
        hnsw = int(index_sizes.pop(schema.VECTOR_INDEX_NAME, 0))
        gin = int(index_sizes.pop(schema.KEYWORD_INDEX_NAME, 0))
        btree = int(sum(index_sizes.values()))
        conn.execute(f"VACUUM ANALYZE {schema.SEARCH_TOKEN_DF_TABLE}")
        token_df = _size_of(
            conn,
            f"SELECT pg_total_relation_size('{schema.SEARCH_TOKEN_DF_TABLE}')"
            f" + pg_total_relation_size('{schema.SEARCH_TOKEN_STATS_TABLE}')",
        )
        # 스키마에 있는 열만 잰다 (저장 tsvector 열은 식 인덱스 스키마에는 없다)
        present = {
            row[0]
            for row in conn.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'chunks'"
            ).fetchall()
        }
        columns = [c for c in MEASURED_COLUMNS if c in present]
        averages = conn.execute(
            "SELECT "
            + ", ".join(f"coalesce(avg(pg_column_size({c})), 0)" for c in columns)
            + " FROM chunks"
        ).fetchone()
        column_bytes = {c: round(float(v), 1) for c, v in zip(columns, averages or (), strict=True)}
        return SizeMeasurement(
            storage=storage,
            dim=dim,
            rows=rows,
            heap_bytes=heap,
            toast_bytes=toast,
            hnsw_bytes=hnsw,
            gin_bytes=gin,
            btree_bytes=btree,
            hnsw_build_seconds=round(build_seconds, 3),
            load_seconds=round(load_seconds, 3),
            token_df_bytes=token_df,
            column_bytes=column_bytes,
        )
    finally:
        conn.execute(f"DROP SCHEMA {name} CASCADE")
        if previous_path:
            conn.execute(f"SET search_path TO {previous_path[0]}")


def fit_linear(measurements: Sequence[SizeMeasurement]) -> dict[str, tuple[float, float]]:
    """형식별로 청크당 바이트 = A + B x dim 최소제곱 맞춤."""
    fits: dict[str, tuple[float, float]] = {}
    for storage in sorted({m.storage for m in measurements}):
        points = [(m.dim, m.bytes_per_chunk) for m in measurements if m.storage == storage]
        if len(points) == 1:
            dim, value = points[0]
            fits[storage] = (0.0, value / dim)
            continue
        xs, ys = zip(*points, strict=True)
        slope, intercept = statistics.linear_regression(xs, ys)
        fits[storage] = (round(intercept, 1), round(slope, 3))
    return fits


# ---------------------------------------------------------------------------
# 예측 표
# ---------------------------------------------------------------------------


@dataclass
class Projection:
    storage: str
    dim: int
    bytes_per_chunk: float
    mb_1y: float
    mb_5y: float
    fits_1y: bool
    fits_5y: bool


def project(
    measurements: Sequence[SizeMeasurement],
    chunks_per_notice: float,
    *,
    notices_1y: int = NOTICES_1Y,
    notices_5y: int = NOTICES_5Y,
    fixed_mb: float = DEFAULT_FIXED_MB,
    limit_mb: float = 1024.0,
    headroom: float = 0.3,
) -> list[Projection]:
    budget = limit_mb * (1.0 - headroom)
    chunks_1y = chunks_per_notice * notices_1y
    chunks_5y = chunks_per_notice * notices_5y
    # 검색 토큰 문서 빈도 표는 청크당 바이트와 따로 더한다 (estimated_token_df_bytes)
    df_1y = estimated_token_df_bytes(int(chunks_1y)) / MIB
    df_5y = estimated_token_df_bytes(int(chunks_5y)) / MIB
    # 운영 테이블(store.ops: 사용량·IP 제한·의견)은 작지만 원격에만 있으므로 더한다
    ops_mb = ops_size_estimate() / MIB
    out = []
    for m in measurements:
        mb_1y = m.bytes_per_chunk * chunks_1y / MIB + fixed_mb + df_1y + ops_mb
        mb_5y = m.bytes_per_chunk * chunks_5y / MIB + fixed_mb + df_5y + ops_mb
        out.append(
            Projection(
                storage=m.storage,
                dim=m.dim,
                bytes_per_chunk=m.bytes_per_chunk,
                mb_1y=mb_1y,
                mb_5y=mb_5y,
                fits_1y=mb_1y <= budget,
                fits_5y=mb_5y <= budget,
            )
        )
    return out


def recommend(projections: Sequence[Projection]) -> Projection | None:
    """1년치가 여유분 안에 드는 조합 중 차원이 가장 큰 것 (같으면 vector 우선 = 정밀도)."""
    fitting = [p for p in projections if p.fits_1y]
    if not fitting:
        return None
    return max(fitting, key=lambda p: (p.dim, p.storage == "vector"))


def format_tables(
    measurements: Sequence[SizeMeasurement],
    projections: Sequence[Projection],
    stats: CorpusStats,
    *,
    limit_mb: float,
    headroom: float,
    fixed_mb: float,
    chunks_per_notice: float | None = None,
) -> str:
    budget = limit_mb * (1 - headroom)
    lines = [
        f"말뭉치: 문서 {stats.documents}건, 청크 {stats.chunks:,}개, "
        f"문서당 평균 {stats.chunks_per_document:.1f}개 (중앙값 "
        f"{stats.median_chunks_per_document:.0f}), 평균 본문 {stats.mean_text_chars:.0f}자",
        "",
        "청크당 바이트 (실측)",
        "",
        "| 형식 | 차원 | heap | TOAST | HNSW | GIN | B-tree | 합계 | HNSW 빌드(1천 행당) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for m in measurements:
        lines.append(
            f"| {m.storage} | {m.dim} | {m.per_chunk('heap'):,.0f} | {m.per_chunk('toast'):,.0f} "
            f"| {m.per_chunk('hnsw'):,.0f} | {m.per_chunk('gin'):,.0f} "
            f"| {m.per_chunk('btree'):,.0f} | **{m.bytes_per_chunk:,.0f}** "
            f"| {m.hnsw_build_seconds / m.rows * 1000:.2f}s |"
        )
    per_notice = chunks_per_notice or stats.chunks_per_document
    chunks_1y = per_notice * NOTICES_1Y
    chunks_5y = per_notice * NOTICES_5Y
    lines += [
        "",
        f"예측 (공고당 청크 {per_notice:.0f}개; 1년 {NOTICES_1Y}건 = "
        f"{chunks_1y:,.0f}청크, 5년 {NOTICES_5Y}건 = {chunks_5y:,.0f}청크; "
        f"고정분 {fixed_mb:.0f}MB; 검색 토큰 문서 빈도 표 1년 "
        f"{estimated_token_df_bytes(int(chunks_1y)) / MIB:.1f}MB·5년 "
        f"{estimated_token_df_bytes(int(chunks_5y)) / MIB:.1f}MB; "
        f"한도 {limit_mb:.0f}MB의 {1 - headroom:.0%} = {budget:.0f}MB 이내면 O)",
        "",
        "| 형식 | 차원 | 1년 (MB) | 1년 여유 30% | 5년 (MB) | 5년 여유 30% |",
        "|---|---:|---:|:---:|---:|:---:|",
    ]
    for p in projections:
        lines.append(
            f"| {p.storage} | {p.dim} | {p.mb_1y:,.0f} | {'O' if p.fits_1y else 'X'} "
            f"| {p.mb_5y:,.0f} | {'O' if p.fits_5y else 'X'} |"
        )
    best = recommend(projections)
    lines.append("")
    if best is None:
        lines.append("권고: 1년치도 여유분 안에 드는 조합이 없다 (차원 축소나 유료 요금제 필요)")
    else:
        lines.append(
            f"권고: {best.storage}({best.dim}) — 1년 {best.mb_1y:,.0f}MB "
            f"(한도의 {best.mb_1y / limit_mb:.0%})"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m housing_rag.deploy.sizing")
    p.add_argument("--env", default="DATABASE_URL", help="로컬 DB 주소 환경 변수 (Neon 금지)")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--rows", type=int, default=0, help="잴 청크 수 (0 = 말뭉치 전부)")
    p.add_argument("--dims", type=int, nargs="+", default=[512, 1024, 1536])
    p.add_argument("--storages", nargs="+", default=list(schema.EMBEDDING_STORAGES))
    p.add_argument("--limit-mb", type=float, default=1024.0)
    p.add_argument("--headroom", type=float, default=0.3)
    p.add_argument("--fixed-mb", type=float, default=DEFAULT_FIXED_MB)
    p.add_argument(
        "--chunks-per-notice",
        type=float,
        default=None,
        help="예측에 쓸 공고당 청크 수 (기본: 말뭉치 캐시의 문서당 평균)",
    )
    p.add_argument("--json-out", default=None, help="결과 JSON 경로")
    args = p.parse_args(argv)
    if "NEON" in args.env.upper():
        print("sizing은 로컬 DB에서만 돌린다 (Neon 용량을 쓰지 않는다)", file=sys.stderr)
        return 2
    try:
        documents, chunks, stats = load_corpus_chunks()
        if args.rows and args.rows < len(chunks):
            chunks = random.Random(7).sample(chunks, args.rows)
        conn = connect(resolve_env_url(args.env, args.env_file), autocommit=True)
        measurements = []
        try:
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            # 도커 기본 /dev/shm(64MB)에서는 병렬 HNSW 빌드가 공유 메모리를 못 잡는다.
            # 크기 측정에는 병렬 빌드가 필요 없다.
            conn.execute("SET max_parallel_maintenance_workers = 0")
            for storage in args.storages:
                for dim in args.dims:
                    m = measure_storage(conn, storage, dim, documents, chunks)
                    print(
                        f"{storage}({dim}): {m.bytes_per_chunk:,.0f} B/청크, "
                        f"HNSW 빌드 {m.hnsw_build_seconds}s",
                        flush=True,
                    )
                    measurements.append(m)
        finally:
            conn.close()
    except (DeployError, psycopg.Error, ValueError) as exc:
        print(f"sizing 실패: {redact(exc)}", file=sys.stderr)
        return 1
    projections = project(
        measurements,
        args.chunks_per_notice or stats.chunks_per_document,
        fixed_mb=args.fixed_mb,
        limit_mb=args.limit_mb,
        headroom=args.headroom,
    )
    print()
    print(
        format_tables(
            measurements,
            projections,
            stats,
            limit_mb=args.limit_mb,
            headroom=args.headroom,
            fixed_mb=args.fixed_mb,
            chunks_per_notice=args.chunks_per_notice,
        )
    )
    print()
    print("맞춤 계수 (BYTES_PER_CHUNK_FIT 갱신용):", fit_linear(measurements))
    if args.json_out:
        import json

        Path(args.json_out).write_text(
            json.dumps(
                {
                    "measured_at": datetime.now(UTC).isoformat(),
                    "corpus": asdict(stats),
                    "measurements": [
                        asdict(m) | {"bytes_per_chunk": m.bytes_per_chunk} for m in measurements
                    ],
                    "projections": [asdict(x) for x in projections],
                    "fit": fit_linear(measurements),
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
