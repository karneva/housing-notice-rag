"""배포용 말뭉치(최근 N개월 전국 공고)를 로컬 PostgreSQL 게시본에 실제 임베딩으로 적재한다.

    python -m housing_rag.deploy.load_corpus --since 2025-12-05 --until 2026-12-05 \\
        [--manifest data/raw/applyhome-national/manifest.jsonl] [--storage halfvec] \\
        [--cost-cap-usd 2.0] [--run-name load-1y-openai3s512h] \\
        [--json-out eval/results/corpus-1y-load.json] [--md-out eval/results/corpus-1y-load.md]

임베더는 설정(llm.settings: EMBEDDING_PROVIDER, OPENAI_EMBEDDING_MODEL, EMBEDDING_DIM,
EMBEDDING_CACHE_PATH, EMBEDDING_MAX_CONCURRENCY)으로 고른다. 적재 대상은 --env(기본 DATABASE_URL)의
현재 스키마(search_path 첫 자리, 보통 public)다. 로컬 주소만 받는다(Neon 등 원격은 거부).

순서 (모두 다시 돌려도 안전하다: 멱등·이어서 하기)
1. 선택·파싱: deploy.corpus_stats와 같다 (모집공고일 [since, until), 파싱 캐시 eval/.cache/blocks).
2. 준비: corpus_stats.process_selection(적재 경로와 같은 청킹·정정 박스·검증 함수)으로 통과 문서의
   청크를 미리 만든다. 검증에 걸린 문서의 텍스트는 임베딩하지 않는다(돈을 내기 전에 격리).
3. 캐시 데우기: 통과 청크의 고유 텍스트 중 영속 캐시(store.embedding_cache)에 없는 것만 묶음으로
   임베딩한다. 묶음이 성공할 때마다 캐시에 쓰므로 중간에 멈춰도 낸 돈은 남고, 다시 돌리면 남은
   텍스트만 보낸다. 시작 전에 미적중 텍스트의 예상 비용(글자 수 / 1.056 토큰)을 보고, 비용 상한을
   넘으면 한 건도 보내지 않고 멈춘다.
4. 적재: 기준일 순으로 문서마다 wiring.load_original(정정 대상 없는 정정 반영본도 v1,
   kind=correction)을 부른다. 수집 기록의 정정일은 wiring.recorded_correction_date_from_manifest로
   넘긴다. 이미 게시된 공고는 'already published'로 건너뛴다(중복 행 없음). 정정 대상이 적힌
   정정공고는 항목 매핑이 필요해(load_correction) 이 도구가 적재하지 않고 이유를 남긴다.
   HNSW 인덱스는 적재 뒤에 만든다(apply_migrations(create_vector_index=False) → 없으면 생성).
5. 마무리: VACUUM ANALYZE, 크기 보고(행·공고·격리·힙/TOAST/GIN/HNSW 바이트, 청크당 바이트,
   공고일 월별 청크 수, 최근 몇 달이 Neon 예산에 드는지).

비용 상한 (BudgetGuard)
- 캐시 뒤의 실제 API 호출마다, 지금까지 낸 돈(UsageMeter 실측) + 진행 중 요청의 예상치 + 이번
  요청의 예상치(글자 수 = 토큰 상한으로 본 보수적 추정)가 상한을 넘으면 요청하지 않고
  BudgetExceeded를 던진다. 같은 --run-name으로 앞서 돈 실행의 비용(임베딩 장부)도 더한다.
- --max-tokens-per-minute를 주면 같은 자리에서 요청 속도도 맞춘다(지난 60초 예상 토큰). 공급자의
  분당 토큰 한도(429)를 넘겨 재시도가 바닥나면 그 문서 묶음이 실패하기 때문이다(다시 돌리면 캐시에
  쓴 곳부터 이어진다).
- 장부(eval/results/embedding-ledger.json, eval.run.update_ledger)는 실행이 끝나거나 멈출 때
  (예외 포함) 캐시에 새로 쓴 텍스트 수·실제 토큰·비용으로 갱신한다.

경쟁률·지역 지표 테이블(competition_records, region_stats)은 읽기만 한다(크기·행 수 보고).
apply_migrations의 CREATE TABLE IF NOT EXISTS는 있는 테이블을 바꾸지 않는다. 실행 전후 행 수를
보고에 남겨 바뀌지 않았음을 확인한다.

출력에는 공고 번호·문서 ID·통계만 남긴다. 접속 주소는 deploy.connection.redact로 가린다.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import threading
import time
from collections import Counter, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from housing_rag.deploy import corpus_stats as cs
from housing_rag.deploy.connection import DeployError, redact, resolve_env_url
from housing_rag.domain import META_REGION, DocumentKind

Log = Callable[[str], None]

DEFAULT_LEDGER = Path("eval/results/embedding-ledger.json")
DEFAULT_COST_CAP_USD = 2.0
DEFAULT_WARM_GROUP = 2000  # 캐시 데우기 한 번에 넘기는 텍스트 수 (진행 기록 단위)
DEFAULT_MAINTENANCE_WORK_MEM = "512MB"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", ""})
# Neon Free 1 GB의 70% (사용자 결정). MiB 단위 (0.7 x 1024 = 716.8)
NEON_BUDGET_MB = 717
MIB = 1024 * 1024
EXTERNAL_TABLES = ("competition_records", "region_stats")  # 읽기만 하는 테이블


class BudgetExceeded(DeployError):
    """임베딩 비용 상한을 넘기 전에 멈췄다."""


# ---------------------------------------------------------------------------
# 비용 상한
# ---------------------------------------------------------------------------


def estimate_cost_usd(
    texts: Sequence[str], price_per_million: float, chars_per_token: float
) -> float:
    return sum(len(t) for t in texts) / chars_per_token / 1_000_000 * price_per_million


class BudgetGuard:
    """실제 API 임베더 앞에서 비용 상한을 지킨다 (모듈 설명 '비용 상한').

    CachedEmbedder의 inner로 끼운다: 캐시 미적중 묶음만 여기를 지난다. 요청 단위 계획
    (plan_batches)·캐시 namespace·공급자 이름은 inner의 것을 그대로 보여 준다.
    tokens_per_minute를 주면 요청 전에 지난 60초 동안 보낸 예상 토큰(글자 수 / chars_per_token)이
    이 값을 넘지 않게 기다린다. 공급자의 분당 토큰 한도(429)에 걸려 재시도가 바닥나는 것을 막는다.
    """

    def __init__(
        self,
        inner: Any,
        meter: Any,
        *,
        cap_usd: float,
        price_per_million: float,
        prior_spent_usd: float = 0.0,
        chars_per_token: float = 1.0,
        tokens_per_minute: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if cap_usd <= 0 or price_per_million < 0 or chars_per_token <= 0:
            raise ValueError("cap_usd·chars_per_token은 양수, price_per_million은 0 이상")
        if tokens_per_minute is not None and tokens_per_minute <= 0:
            raise ValueError("tokens_per_minute는 양수")
        self._inner = inner
        self._meter = meter
        self.cap_usd = cap_usd
        self.price_per_million = price_per_million
        self.prior_spent_usd = prior_spent_usd
        self.chars_per_token = chars_per_token
        self._reserved = 0.0
        self._lock = threading.Lock()
        self.tokens_per_minute = tokens_per_minute
        self._sleep = sleep
        self._clock = clock
        self._sent: deque[tuple[float, float]] = deque()  # (보낸 시각, 예상 토큰)
        self._pace_lock = threading.Lock()
        self.paced_seconds = 0.0

    @property
    def dimension(self) -> int:
        return self._inner.dimension

    @property
    def provider(self) -> str:
        return getattr(self._inner, "provider", type(self._inner).__name__)

    @property
    def model(self) -> str:
        return getattr(self._inner, "model", "")

    @property
    def cache_namespace(self) -> str | None:
        return getattr(self._inner, "cache_namespace", None)

    def __getattr__(self, name: str) -> Any:
        # plan_batches 등 요청 계획 속성은 inner 것을 쓴다 (없으면 AttributeError 그대로)
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    def spent_usd(self) -> float:
        """이번 실행의 실측 비용 + 앞선 같은 이름 실행의 비용. 단가를 모르는 기록이 있으면 오류."""
        total = self._meter.total_cost() if self._meter is not None else 0.0
        if total is None:
            raise BudgetExceeded("임베딩 단가를 몰라 비용 상한을 지킬 수 없다 (llm/prices.toml)")
        return self.prior_spent_usd + total

    def _pace(self, tokens: float) -> None:
        """지난 60초 예상 토큰 + 이번 요청이 tokens_per_minute 이하가 될 때까지 기다린다."""
        if self.tokens_per_minute is None:
            return
        while True:
            with self._pace_lock:
                now = self._clock()
                while self._sent and now - self._sent[0][0] >= 60.0:
                    self._sent.popleft()
                used = sum(t for _, t in self._sent)
                if not self._sent or used + tokens <= self.tokens_per_minute:
                    self._sent.append((now, tokens))
                    return
                wait = max(60.0 - (now - self._sent[0][0]), 0.05)
            self.paced_seconds += wait
            self._sleep(wait)

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self._pace(sum(len(t) for t in texts) / self.chars_per_token)
        estimate = estimate_cost_usd(texts, self.price_per_million, self.chars_per_token)
        with self._lock:
            spent = self.spent_usd()
            if spent + self._reserved + estimate > self.cap_usd:
                raise BudgetExceeded(
                    f"임베딩 비용 상한 ${self.cap_usd:.2f}: 지금까지 ${spent:.4f} + 진행 중 "
                    f"${self._reserved:.4f} + 이번 요청 예상 ${estimate:.4f} "
                    f"(텍스트 {len(texts)}개)"
                )
            self._reserved += estimate
        try:
            return self._inner.embed(texts)
        finally:
            with self._lock:
                self._reserved -= estimate


def prior_run_spend(ledger_path: Path, namespace: str, run_name: str) -> float:
    """장부에서 같은 namespace·같은 실행 이름으로 앞서 낸 비용의 합 (이어서 돌릴 때 상한용)."""
    if not ledger_path.exists():
        return 0.0
    entry = json.loads(ledger_path.read_text(encoding="utf-8")).get(namespace) or {}
    return round(
        sum(
            float(r.get("cost_usd") or 0.0)
            for r in entry.get("runs", [])
            if r.get("run") == run_name
        ),
        6,
    )


# ---------------------------------------------------------------------------
# 임베더
# ---------------------------------------------------------------------------


@dataclass
class LoadEmbedder:
    embedder: Any  # 적재에 쓰는 것 (캐시 + 상한)
    meter: Any = None
    cached: Any = None  # CachedEmbedder (hashing이면 None)
    guard: BudgetGuard | None = None
    settings_repr: str = ""

    @property
    def namespace(self) -> str | None:
        return None if self.cached is None else self.cached.namespace

    def usage(self) -> dict[str, Any]:
        if self.meter is None:
            return {"calls": 0, "input_tokens": 0, "cost_usd": 0.0, "latency_ms_total": 0.0}
        records = self.meter.records
        costs = [r.cost_usd for r in records]
        return {
            "calls": len(records),
            "failed": sum(1 for r in records if not r.ok),
            "input_tokens": sum(r.input_tokens for r in records),
            "cost_usd": None if any(c is None for c in costs) else round(sum(costs), 6),
            "latency_ms_total": round(sum(r.latency_ms for r in records), 1),
        }


def build_load_embedder(
    *,
    cap_usd: float,
    ledger: Path,
    run_name: str,
    overrides: Mapping[str, Any] | None = None,
    tokens_per_minute: int | None = None,
) -> LoadEmbedder:
    """설정의 임베더를 캐시 + 비용 상한으로 감싼다. 유료 공급자인데 캐시가 꺼져 있으면 거부."""
    from housing_rag.llm.settings import LLMSettings, build_embedder, build_usage_meter
    from housing_rag.store.embedding_cache import CachedEmbedder

    settings = LLMSettings.from_env()
    if overrides:
        settings = dataclasses.replace(settings, **dict(overrides))
    if settings.embedding_provider == "hashing":
        embedder = build_embedder(settings)
        return LoadEmbedder(embedder, settings_repr=f"hashing({settings.embedding_dim})")
    meter = build_usage_meter(settings)
    built = build_embedder(settings, meter=meter)
    if not isinstance(built, CachedEmbedder):
        raise DeployError(
            "임베딩 캐시가 꺼져 있다 (EMBEDDING_CACHE_PATH): 다시 돌릴 때 돈을 또 내게 된다"
        )
    price = meter.prices.lookup(built.provider, built.model)
    if price is None or price.input is None:
        raise DeployError(f"단가를 모른다: {built.provider}:{built.model} (llm/prices.toml)")
    guard = BudgetGuard(
        built.inner,
        meter,
        cap_usd=cap_usd,
        price_per_million=price.input,
        prior_spent_usd=prior_run_spend(ledger, built.namespace, run_name),
        tokens_per_minute=tokens_per_minute,
    )
    cached = CachedEmbedder(
        guard,
        built.cache,
        batch_size=built.batch_size,
        max_concurrency=built.max_concurrency,
        namespace=built.namespace,
    )
    return LoadEmbedder(
        cached,
        meter,
        cached,
        guard,
        f"{built.provider}:{built.model} dim={built.dimension} "
        f"concurrency={built.max_concurrency} cache={built.cache.path}",
    )


# ---------------------------------------------------------------------------
# 캐시 데우기
# ---------------------------------------------------------------------------


def cache_misses(cached: Any, texts: Sequence[str]) -> list[str]:
    """캐시에 없는 텍스트 (캐시 키 정규화로 중복을 뺀다)."""
    from housing_rag.store.embedding_cache import cache_key

    keys: dict[bytes, str] = {}
    for text in texts:
        keys.setdefault(cache_key(cached.namespace, text), text)
    found = cached.cache.get_many(list(keys))
    return [text for key, text in keys.items() if key not in found]


def warm_cache(
    loader: LoadEmbedder,
    texts: Sequence[str],
    *,
    group: int = DEFAULT_WARM_GROUP,
    chars_per_token: float = cs.MEASURED_OPENAI_CHARS_PER_TOKEN,
    log: Log = print,
) -> dict[str, Any]:
    """캐시에 없는 텍스트만 묶음으로 임베딩한다. 시작 전에 예상 비용이 상한을 넘으면 멈춘다."""
    if loader.cached is None or loader.guard is None:
        return {"skipped": "no cache (hashing)"}
    misses = cache_misses(loader.cached, texts)
    guard = loader.guard
    estimate = estimate_cost_usd(misses, guard.price_per_million, chars_per_token)
    spent = guard.spent_usd()
    log(
        f"cache: {len(texts):,} distinct texts, {len(misses):,} missing; "
        f"estimate ${estimate:.4f} (chars/{chars_per_token}), spent so far ${spent:.4f}, "
        f"cap ${guard.cap_usd:.2f}"
    )
    if spent + estimate > guard.cap_usd:
        raise BudgetExceeded(
            f"예상 비용 ${estimate:.4f} + 앞서 낸 ${spent:.4f} > 상한 ${guard.cap_usd:.2f}: "
            "한 건도 보내지 않았다"
        )
    started = time.perf_counter()
    done = 0
    for start in range(0, len(misses), group):
        batch = misses[start : start + group]
        loader.embedder.embed(batch)
        done += len(batch)
        elapsed = time.perf_counter() - started
        rate = done / elapsed if elapsed else 0.0
        eta = (len(misses) - done) / rate if rate else 0.0
        usage = loader.usage()
        log(
            f"warm {done:,}/{len(misses):,} texts, {usage['input_tokens']:,} tokens, "
            f"${guard.spent_usd():.4f} spent, {elapsed:.0f}s elapsed "
            f"(paced {guard.paced_seconds:.0f}s), eta {eta:.0f}s"
        )
    return {
        "distinct_texts": len(texts),
        "missing_before": len(misses),
        "estimate_usd": round(estimate, 6),
        "seconds": round(time.perf_counter() - started, 1),
    }


def dry_run_estimate(
    loader: LoadEmbedder,
    texts: Sequence[str],
    chars_per_token: float = cs.MEASURED_OPENAI_CHARS_PER_TOKEN,
) -> dict[str, Any]:
    """캐시 미적중 텍스트 수와 예상 비용 (아무것도 보내지 않는다)."""
    if loader.cached is None or loader.guard is None:
        return {"distinct_texts": len(texts), "missing": None}
    misses = cache_misses(loader.cached, texts)
    guard = loader.guard
    return {
        "distinct_texts": len(texts),
        "missing": len(misses),
        "missing_chars": sum(len(t) for t in misses),
        "estimate_usd": round(
            estimate_cost_usd(misses, guard.price_per_million, chars_per_token), 6
        ),
        "prior_spent_usd": guard.prior_spent_usd,
        "cap_usd": guard.cap_usd,
    }


# ---------------------------------------------------------------------------
# 적재
# ---------------------------------------------------------------------------


@dataclass
class LoadSummary:
    loaded: dict[str, dict[str, Any]] = field(default_factory=dict)  # 이번에 게시한 문서
    already: list[str] = field(default_factory=list)  # 이미 게시돼 있던 문서
    quarantined: dict[str, str] = field(default_factory=dict)  # 문서 → 이유
    seconds: float = 0.0


def load_documents(
    conn: Any,
    docs: Sequence[Any],
    blocks: Mapping[str, Sequence[Any]],
    embedder: Any,
    *,
    manifest_rows: Mapping[str, Mapping[str, Any]] | None = None,
    quarantined: Mapping[str, str] | None = None,
    log: Log = print,
) -> LoadSummary:
    """문서마다 wiring.load_original로 게시한다 (기준일 순). 실패는 격리 이유로 남긴다.

    docs: eval.corpus.ManifestDocument. blocks: 문서 ID → 파싱 블록(없으면 격리).
    quarantined: 앞 단계(파일 없음·파싱 오류)에서 이미 격리한 문서와 이유.
    """
    from housing_rag import wiring

    rows = manifest_rows or {}
    summary = LoadSummary(quarantined=dict(quarantined or {}))
    ordered = sorted(docs, key=lambda d: (d.document.base_date, d.document.document_id))
    started = time.perf_counter()
    for index, doc in enumerate(ordered, 1):
        document = doc.document
        document_id = document.document_id
        if document_id in summary.quarantined:
            continue
        if document_id not in blocks:
            summary.quarantined[document_id] = "parse_error"
            continue
        if document.kind is DocumentKind.CORRECTION and document.corrects_document_id:
            summary.quarantined[document_id] = (
                "correction with target: needs item mappings (wiring.load_correction)"
            )
            continue
        recorded, source = wiring.recorded_correction_date_from_manifest(rows.get(document_id, {}))
        try:
            outcome = wiring.load_original(
                conn,
                document,
                blocks[document_id],
                embedder,
                notice_metadata={META_REGION: doc.region} if doc.region else None,
                data_as_of=document.base_date,
                recorded_correction_date=recorded,
                recorded_correction_date_source=source,
            )
        except BudgetExceeded:
            raise
        except Exception as exc:  # noqa: BLE001 - 문서 하나의 실패를 격리하고 계속한다
            summary.quarantined[document_id] = f"{type(exc).__name__}: {redact(exc)}"[:500]
            log(f"[{index}/{len(ordered)}] {document_id} error {type(exc).__name__}")
            continue
        if outcome.published:
            summary.loaded[document_id] = {
                "chunks": outcome.chunks_written,
                "notice_version": outcome.notice_version,
                "kind": document.kind.value,
                "reissue": outcome.reissue,
            }
            state = f"published {outcome.chunks_written} chunks"
        elif outcome.already_applied:
            summary.already.append(document_id)
            state = "already published"
        else:
            summary.quarantined[document_id] = outcome.reason or "not published"
            state = f"quarantined: {outcome.reason}"
        log(
            f"[{index}/{len(ordered)}] {document_id} {state} ({time.perf_counter() - started:.0f}s)"
        )
    summary.seconds = round(time.perf_counter() - started, 1)
    return summary


def ensure_vector_index(
    conn: Any, *, maintenance_work_mem: str = DEFAULT_MAINTENANCE_WORK_MEM, log: Log = print
) -> float | None:
    """HNSW 인덱스가 없으면 만든다 (걸린 초). 있으면 None.

    병렬 빌드는 공유 메모리(/dev/shm, Docker 기본 64MB)를 maintenance_work_mem만큼 잡아 실패할 수
    있으므로 이 세션에서는 직렬로 만든다.
    """
    from housing_rag.store import repository as repo
    from housing_rag.store import schema

    if repo.index_exists(conn, schema.VECTOR_INDEX_NAME):
        return None
    conn.execute("SET max_parallel_maintenance_workers = 0")
    log("building HNSW index ...")
    seconds = repo.rebuild_vector_index(
        conn,
        m=schema.DEFAULT_HNSW_M,
        ef_construction=schema.DEFAULT_HNSW_EF_CONSTRUCTION,
        maintenance_work_mem=maintenance_work_mem,
    )
    log(f"HNSW built in {seconds:.1f}s")
    return round(seconds, 1)


# ---------------------------------------------------------------------------
# 크기 보고
# ---------------------------------------------------------------------------


def table_sizes(conn: Any) -> dict[str, dict[str, int]]:
    """현재 스키마의 테이블별 바이트 (total = 힙 + TOAST + 인덱스)."""
    rows = conn.execute(
        """
        SELECT c.relname,
               pg_total_relation_size(c.oid),
               pg_relation_size(c.oid),
               COALESCE(pg_total_relation_size(NULLIF(c.reltoastrelid, 0)), 0),
               pg_indexes_size(c.oid),
               c.reltuples::bigint
          FROM pg_class c
         WHERE c.relkind IN ('r', 'p')
           AND c.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())
         ORDER BY c.relname
        """
    ).fetchall()
    return {
        str(r[0]): {
            "total": int(r[1]),
            "heap": int(r[2]),
            "toast": int(r[3]),
            "indexes": int(r[4]),
            "est_rows": int(r[5]),
        }
        for r in rows
    }


def index_sizes(conn: Any, table: str = "chunks") -> dict[str, int]:
    rows = conn.execute(
        """
        SELECT i.relname, pg_relation_size(i.oid)
          FROM pg_index x
          JOIN pg_class i ON i.oid = x.indexrelid
          JOIN pg_class t ON t.oid = x.indrelid
         WHERE t.relname = %s
           AND t.relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema())
         ORDER BY i.relname
        """,
        (table,),
    ).fetchall()
    return {str(r[0]): int(r[1]) for r in rows}


def chunk_counts(conn: Any) -> dict[str, Any]:
    """게시본 행·공고 수와 공고일(documents.base_date) 월별 청크 수."""
    row = conn.execute(
        """
        SELECT count(*),
               count(*) FILTER (WHERE b.publish_seq <= sp.publish_seq),
               count(*) FILTER (WHERE b.publish_seq <= sp.publish_seq
                                  AND c.valid_to_version IS NULL),
               count(DISTINCT c.notice_id) FILTER (WHERE b.publish_seq <= sp.publish_seq),
               count(DISTINCT c.document_id) FILTER (WHERE b.publish_seq <= sp.publish_seq)
          FROM chunks c
          JOIN ingest_batches b ON b.batch_id = c.batch_id
          JOIN serving_pointer sp ON sp.id = 1
        """
    ).fetchone()
    months = conn.execute(
        """
        SELECT to_char(d.base_date, 'YYYY-MM'), count(*), count(DISTINCT c.notice_id),
               COALESCE(sum(pg_column_size(c.*)), 0)
          FROM chunks c
          JOIN documents d ON d.document_id = c.document_id
         GROUP BY 1
         ORDER BY 1
        """
    ).fetchall()
    kinds = conn.execute(
        """
        SELECT d.kind, count(DISTINCT d.document_id), count(c.*)
          FROM documents d LEFT JOIN chunks c ON c.document_id = d.document_id
         GROUP BY 1 ORDER BY 1
        """
    ).fetchall()
    return {
        "rows": int(row[0]),
        "published_rows": int(row[1]),
        "current_rows": int(row[2]),
        "published_notices": int(row[3]),
        "published_documents": int(row[4]),
        "by_month": [
            {"month": str(m), "chunks": int(n), "notices": int(k), "row_bytes": int(b)}
            for m, n, k, b in months
        ],
        "documents_by_kind": {str(k): {"documents": int(d), "chunks": int(n)} for k, d, n in kinds},
    }


def empty_database_bytes(conn: Any) -> int | None:
    """빈 DB의 시스템 카탈로그 크기 추정 (template1). Neon 예산의 고정분 가정."""
    row = conn.execute("SELECT pg_database_size('template1')").fetchone()
    return None if row is None else int(row[0])


def months_fit(
    by_month: Sequence[Mapping[str, Any]],
    bytes_per_chunk: float,
    fixed_bytes: int,
    budget_mb: float = NEON_BUDGET_MB,
) -> list[dict[str, Any]]:
    """최근 달부터 거꾸로 쌓은 누적 예상 크기 (청크당 바이트 x 누적 청크 + 고정분)."""
    out: list[dict[str, Any]] = []
    chunks = 0
    for k, month in enumerate(sorted(by_month, key=lambda m: m["month"], reverse=True), 1):
        chunks += int(month["chunks"])
        total = chunks * bytes_per_chunk + fixed_bytes
        out.append(
            {
                "months": k,
                "from_month": month["month"],
                "chunks": chunks,
                "projected_mb": round(total / MIB, 1),
                "fits": total / MIB <= budget_mb,
            }
        )
    return out


def storage_report(
    conn: Any,
    *,
    competition_history_mb: float = 10.0,
    budget_mb: float = NEON_BUDGET_MB,
) -> dict[str, Any]:
    """VACUUM ANALYZE 뒤에 부른다. 말뭉치 테이블과 읽기만 하는 테이블(경쟁률·지역 지표)을 나눈다."""
    from housing_rag.store import schema

    tables = table_sizes(conn)
    corpus_tables = {k: v for k, v in tables.items() if k not in EXTERNAL_TABLES}
    external = {k: v for k, v in tables.items() if k in EXTERNAL_TABLES}
    counts = chunk_counts(conn)
    indexes = index_sizes(conn)
    chunks = tables.get("chunks", {})
    rows = counts["rows"] or 0
    corpus_total = sum(v["total"] for v in corpus_tables.values())
    hnsw = indexes.get(schema.VECTOR_INDEX_NAME, 0)
    gin = indexes.get(schema.KEYWORD_INDEX_NAME, 0)
    per_chunk = corpus_total / rows if rows else 0.0
    baseline = empty_database_bytes(conn) or 0
    external_now = sum(v["total"] for v in external.values())
    competition_now = external.get("competition_records", {}).get("total", 0)
    fixed = baseline + max(
        external_now, external_now - competition_now + int(competition_history_mb * MIB)
    )
    return {
        "tables": tables,
        "chunks_indexes": indexes,
        "corpus_tables_total_bytes": corpus_total,
        "chunks": {
            "rows": rows,
            "total_bytes": chunks.get("total", 0),
            "heap_bytes": chunks.get("heap", 0),
            "toast_bytes": chunks.get("toast", 0),
            "indexes_bytes": chunks.get("indexes", 0),
            "gin_keyword_bytes": gin,
            "hnsw_bytes": hnsw,
            "other_index_bytes": chunks.get("indexes", 0) - gin - hnsw,
        },
        "bytes_per_chunk": {
            "corpus_tables_total": round(per_chunk, 1),
            "chunks_total": round(chunks.get("total", 0) / rows, 1) if rows else None,
            "heap": round(chunks.get("heap", 0) / rows, 1) if rows else None,
            "toast": round(chunks.get("toast", 0) / rows, 1) if rows else None,
            "gin": round(gin / rows, 1) if rows else None,
            "hnsw": round(hnsw / rows, 1) if rows else None,
        },
        "counts": counts,
        "external_tables": external,
        "neon_projection": {
            "budget_mb": budget_mb,
            "bytes_per_chunk": round(per_chunk, 1),
            "fixed_bytes": fixed,
            "fixed_parts": {
                "empty_database_template1": baseline,
                "external_tables_now": external_now,
                "competition_history_assumed_mb": competition_history_mb,
            },
            "months": months_fit(counts["by_month"], per_chunk, fixed, budget_mb),
        },
    }


def external_row_counts(conn: Any) -> dict[str, int | None]:
    out: dict[str, int | None] = {}
    for table in EXTERNAL_TABLES:
        row = conn.execute("SELECT to_regclass(%s) IS NOT NULL", (table,)).fetchone()
        if not (row and row[0]):
            out[table] = None
            continue
        out[table] = int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    return out


def vacuum_analyze(conn: Any, log: Log = print) -> float:
    """현재 스키마의 말뭉치 테이블을 VACUUM (ANALYZE) 한다 (autocommit 연결). 걸린 초."""
    from psycopg import sql as pgsql

    started = time.perf_counter()
    for table in table_sizes(conn):
        if table in EXTERNAL_TABLES:
            continue
        conn.execute(pgsql.SQL("VACUUM (ANALYZE) {}").format(pgsql.Identifier(table)))
    seconds = time.perf_counter() - started
    log(f"VACUUM ANALYZE {seconds:.1f}s")
    return round(seconds, 1)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def check_local(env_name: str, url: str) -> None:
    """로컬 DB만 받는다 (Neon 등 원격 적재는 deploy.publish의 일)."""
    from psycopg.conninfo import conninfo_to_dict

    if "NEON" in env_name.upper():
        raise DeployError("load_corpus는 로컬 DB에만 적재한다 (Neon 금지)")
    host = str(conninfo_to_dict(url).get("host") or "")
    if any(h.strip() not in LOCAL_HOSTS for h in host.split(",")):
        raise DeployError(f"로컬 주소가 아니다 (host={host!r}): load_corpus는 로컬 DB에만 적재한다")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m housing_rag.deploy.load_corpus")
    p.add_argument("--manifest", type=Path, default=cs.DEFAULT_MANIFEST)
    p.add_argument("--root", type=Path, default=None, help="기본: manifest가 있는 폴더")
    p.add_argument("--since", type=date.fromisoformat, required=True, help="모집공고일 하한(포함)")
    p.add_argument("--until", type=date.fromisoformat, required=True, help="상한(제외)")
    p.add_argument("--cache-dir", type=Path, default=cs.DEFAULT_CACHE_DIR)
    p.add_argument("--jobs", type=int, default=1, help="파싱 프로세스 수 (캐시 미적중 때만)")
    p.add_argument("--storage", choices=("vector", "halfvec"), default="halfvec")
    p.add_argument("--embed-dim", type=int, default=None, help="기본: EMBEDDING_DIM")
    p.add_argument("--cost-cap-usd", type=float, default=DEFAULT_COST_CAP_USD)
    p.add_argument(
        "--max-tokens-per-minute",
        type=int,
        default=None,
        help="분당 예상 토큰 상한 (공급자 TPM 한도 아래로 요청 속도를 맞춘다)",
    )
    p.add_argument(
        "--run-name", default="load-corpus", help="장부의 실행 이름 (이어서 돌릴 때 같게)"
    )
    p.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    p.add_argument("--warm-group", type=int, default=DEFAULT_WARM_GROUP)
    p.add_argument("--maintenance-work-mem", default=DEFAULT_MAINTENANCE_WORK_MEM)
    p.add_argument("--competition-history-mb", type=float, default=10.0)
    p.add_argument("--env", default="DATABASE_URL")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--json-out", type=Path, default=None)
    p.add_argument("--md-out", type=Path, default=None)
    p.add_argument(
        "--dry-run", action="store_true", help="준비·캐시 미적중·예상 비용만 (임베딩·DB 쓰기 없음)"
    )
    return p


def run(args: argparse.Namespace, log: Log = print) -> dict[str, Any]:
    from housing_rag.deploy.connection import connect
    from housing_rag.eval.corpus import read_manifest_documents
    from housing_rag.eval.run import update_ledger
    from housing_rag.store import repository as repo

    url = resolve_env_url(args.env, args.env_file)
    check_local(args.env, url)
    overrides = {} if args.embed_dim is None else {"embedding_dim": args.embed_dim}
    loader = build_load_embedder(
        cap_usd=args.cost_cap_usd,
        ledger=args.ledger,
        run_name=args.run_name,
        overrides=overrides,
        tokens_per_minute=args.max_tokens_per_minute,
    )
    log(
        f"embedder {loader.settings_repr}; storage {args.storage}; cap ${args.cost_cap_usd:.2f}; "
        f"pace {args.max_tokens_per_minute} tokens/min"
    )

    root = args.root or args.manifest.parent
    manifest = cs.read_jsonl(args.manifest)
    selection = cs.select_records(manifest, args.since, args.until, root)
    log(f"selected {selection.counts}")
    wanted = {r["document_id"] for r in selection.records}
    rows_by_id = {r["document_id"]: r for r in selection.records}
    docs = [
        d for d in read_manifest_documents(args.manifest, root) if d.document.document_id in wanted
    ]
    missing = set(selection.missing_files)
    present = [d for d in docs if d.document.document_id not in missing]
    parsed = cs.parse_all(present, args.cache_dir, jobs=max(1, args.jobs), log=lambda _m: None)
    log(f"parsed {sum(1 for r in parsed.values() if r.blocks is not None)}/{len(present)} (cache)")

    outcomes = cs.process_selection(docs, parsed, missing)
    pre_quarantine = {o.document_id: ",".join(o.reasons) for o in outcomes if not o.passed}
    passed_chunks = [c for o in outcomes if o.passed for c in o.chunks]
    texts = sorted({c.text for c in passed_chunks})
    log(
        f"prepared {len(passed_chunks):,} chunks from {sum(o.passed for o in outcomes)} documents; "
        f"pre-load quarantine {pre_quarantine}"
    )

    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "window": {"since": args.since.isoformat(), "until": args.until.isoformat()},
        "manifest": str(args.manifest).replace("\\", "/"),
        "run_name": args.run_name,
        "embedder": loader.settings_repr,
        "storage": args.storage,
        "cost_cap_usd": args.cost_cap_usd,
        "selection": selection.counts,
        "prepared": {
            "documents_passed": sum(o.passed for o in outcomes),
            "chunks": len(passed_chunks),
            "distinct_texts": len(texts),
            "pre_load_quarantine": pre_quarantine,
        },
    }
    if args.dry_run:
        report["dry_run"] = dry_run_estimate(loader, texts)
        log(f"dry run: {report['dry_run']}")
        return report
    started = time.perf_counter()
    writes_before = 0 if loader.cached is None else loader.cached.stats.writes
    try:
        report["warm"] = warm_cache(loader, texts, group=args.warm_group, log=log)
        with connect(url, application_name="housing-rag-load-corpus") as conn:
            before = external_row_counts(conn)
            spec = repo.apply_migrations(
                conn, loader.embedder.dimension, storage=args.storage, create_vector_index=False
            )
            repo.set_embedding_identity(
                conn, *repo.embedding_identity_of(loader.embedder), dim=spec.dim
            )
            blocks = {k: r.blocks for k, r in parsed.items() if r.blocks is not None}
            parse_failed = {
                d.document.document_id: (
                    "missing_file" if d.document.document_id in missing else "parse_error"
                )
                for d in docs
                if d.document.document_id not in blocks
            }
            summary = load_documents(
                conn,
                docs,
                blocks,
                loader.embedder,
                manifest_rows=rows_by_id,
                quarantined=parse_failed,
                log=log,
            )
            report["load"] = {
                "published_now": len(summary.loaded),
                "already_published": len(summary.already),
                "quarantined": summary.quarantined,
                "quarantine_reasons": dict(
                    Counter(_reason_code(r) for r in summary.quarantined.values())
                ),
                "chunks_written_now": sum(v["chunks"] for v in summary.loaded.values()),
                "reissues_now": sum(1 for v in summary.loaded.values() if v["reissue"]),
                "seconds": summary.seconds,
            }
            report["hnsw_build_seconds"] = ensure_vector_index(
                conn, maintenance_work_mem=args.maintenance_work_mem, log=log
            )
            report["vacuum_seconds"] = vacuum_analyze(conn, log)
            report["storage_report"] = storage_report(
                conn, competition_history_mb=args.competition_history_mb
            )
            after = external_row_counts(conn)
            report["external_tables_row_counts"] = {"before": before, "after": after}
            if before != after:
                log(f"WARNING external tables changed: {before} -> {after}")
    finally:
        usage = loader.usage()
        report["embedding_usage"] = usage
        report["seconds"] = round(time.perf_counter() - started, 1)
        if loader.namespace is not None:
            written = loader.cached.stats.writes - writes_before
            report["ledger"] = update_ledger(
                args.ledger,
                loader.namespace,
                run=args.run_name,
                texts=written,
                usage=usage,
                seconds=usage.get("latency_ms_total", 0.0) / 1000,
            )
            report["cache_stats"] = loader.cached.stats.as_dict()
            log(f"embedding usage {usage}; cache writes {written:,}")
    return report


def _reason_code(reason: str) -> str:
    """격리 이유의 앞부분 (집계용). 'validation: zero_chunks' → 'validation: zero_chunks'."""
    if reason.startswith("correction box:"):
        start = reason.find("[")
        return "correction box: " + reason[start : reason.find("]") + 1] if start >= 0 else reason
    return reason.split(" (")[0][:80]


def _mb(value: float | int | None) -> str:
    return "-" if value is None else f"{value / MIB:,.1f}"


def format_markdown(report: Mapping[str, Any]) -> str:
    sr = report.get("storage_report") or {}
    ch = sr.get("chunks") or {}
    bpc = sr.get("bytes_per_chunk") or {}
    counts = sr.get("counts") or {}
    load = report.get("load") or {}
    usage = report.get("embedding_usage") or {}
    lines = [
        f"# 말뭉치 적재 ({report['window']['since']} ~ {report['window']['until']} 미만, 로컬)",
        "",
        f"생성: {report['generated_at']} · 실행 {report['run_name']} · {report['embedder']} · "
        f"저장 {report['storage']}",
        "",
        "## 적재",
        "",
        f"- 선택 {report['selection']}",
        f"- 이번에 게시 {load.get('published_now')}건 (청크 {load.get('chunks_written_now')}), "
        f"이미 게시 {load.get('already_published')}건, 정정 반영본 v1 {load.get('reissues_now')}건",
        f"- 격리 {len(load.get('quarantined') or {})}건: {load.get('quarantine_reasons')}",
    ]
    for document_id, reason in sorted((load.get("quarantined") or {}).items()):
        lines.append(f"  - {document_id}: {reason}")
    lines += [
        f"- 임베딩: {usage.get('calls')}회, 토큰 {usage.get('input_tokens') or 0:,}, "
        f"${usage.get('cost_usd')} (상한 ${report['cost_cap_usd']:.2f}); "
        f"장부 {report.get('ledger')}",
        f"- HNSW 생성 {report.get('hnsw_build_seconds')}초, VACUUM ANALYZE "
        f"{report.get('vacuum_seconds')}초, 전체 {report.get('seconds')}초",
        "",
        "## 크기 (VACUUM ANALYZE 뒤)",
        "",
        f"- 청크 {counts.get('rows', 0):,}행 (게시 {counts.get('published_rows', 0):,}, 현재 유효 "
        f"{counts.get('current_rows', 0):,}), 공고 {counts.get('published_notices')}, 문서 "
        f"{counts.get('published_documents')} {counts.get('documents_by_kind')}",
        "",
        "| 부분 | MB | B/청크 |",
        "|---|---:|---:|",
        f"| chunks 전체 | {_mb(ch.get('total_bytes'))} | {bpc.get('chunks_total')} |",
        f"| 힙 | {_mb(ch.get('heap_bytes'))} | {bpc.get('heap')} |",
        f"| TOAST | {_mb(ch.get('toast_bytes'))} | {bpc.get('toast')} |",
        f"| GIN (키워드 식 인덱스) | {_mb(ch.get('gin_keyword_bytes'))} | {bpc.get('gin')} |",
        f"| HNSW | {_mb(ch.get('hnsw_bytes'))} | {bpc.get('hnsw')} |",
        f"| 그 밖의 인덱스 | {_mb(ch.get('other_index_bytes'))} | |",
        f"| 말뭉치 테이블 전체 | {_mb(sr.get('corpus_tables_total_bytes'))} | "
        f"{bpc.get('corpus_tables_total')} |",
        "",
        "| 테이블 | 전체 MB | 힙 | TOAST | 인덱스 |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, t in (sr.get("tables") or {}).items():
        lines.append(
            f"| {name} | {_mb(t['total'])} | {_mb(t['heap'])} | {_mb(t['toast'])} | "
            f"{_mb(t['indexes'])} |"
        )
    proj = sr.get("neon_projection") or {}
    lines += [
        "",
        "## 공고일 월별 청크와 Neon 예산",
        "",
        f"청크당 {proj.get('bytes_per_chunk')} B (말뭉치 테이블 전체 / 행), 고정분 "
        f"{_mb(proj.get('fixed_bytes'))} MB {proj.get('fixed_parts')}, "
        f"예산 {proj.get('budget_mb')} MB.",
        "",
        "| 월 | 청크 | 공고 |",
        "|---|---:|---:|",
    ]
    for m in counts.get("by_month") or []:
        lines.append(f"| {m['month']} | {m['chunks']:,} | {m['notices']} |")
    lines += [
        "",
        "| 최근 개월 | 시작 월 | 누적 청크 | 예상 MB | 예산 안 |",
        "|---:|---|---:|---:|---|",
    ]
    for m in proj.get("months") or []:
        lines.append(
            f"| {m['months']} | {m['from_month']} | {m['chunks']:,} | {m['projected_mb']} | "
            f"{'예' if m['fits'] else '아니오'} |"
        )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(errors="replace")

    def log(message: str) -> None:
        print(f"{datetime.now().strftime('%H:%M:%S')} {message}", flush=True)

    try:
        report = run(args, log)
    except BudgetExceeded as exc:
        print(f"load_corpus 멈춤 (비용 상한): {exc}", file=sys.stderr, flush=True)
        return 3
    except Exception as exc:  # noqa: BLE001 - 접속 주소가 든 오류를 가려서 보고한다
        print(f"load_corpus 실패: {type(exc).__name__}: {redact(exc)}", file=sys.stderr, flush=True)
        return 1
    text = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    if args.dry_run:
        print(text)
        return 0
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(text + "\n", encoding="utf-8")
    if args.md_out:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(format_markdown(report), encoding="utf-8")
    print(format_markdown(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
