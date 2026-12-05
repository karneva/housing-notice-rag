"""평가 대상 검색기: 주입 가능한 Protocol과 두 가지 구현.

Retriever.search(question, k, filters) -> 순위 순 RetrievedChunk 목록

- KeywordBM25Retriever: 메모리 BM25. 토큰은 store.tokenize.tokenize(단어 + 한글 bigram)로
  PostgreSQL 키워드 검색과 같고, 색인 텍스트도 같은 'heading + text'다. 외부 서비스가 없어
  어디서나 돌고, 순위 함수만 ts_rank_cd 대신 BM25(k1=1.2, b=0.75)다.
- PostgresRetriever: store.retrieval.HybridNoticeSearch(실서비스 경로)를 그대로 부른다.
  mode = hybrid | vector | keyword (HybridNoticeSearch의 mode 손잡이).

공고 범위 필터(filters.notice_ids)
- 서비스 검색 도구에는 공고 ID 필터가 없다. 그래서 PostgresRetriever는 후보를 넉넉히
  (scoped_fetch_k, 기본 100) 받아 공고 ID로 거른 뒤 상위 k개를 쓴다(사후 필터).
  hybrid는 후보 목록 길이가 RRF 점수에 영향을 주므로 범위 질문의 순위는 서비스와 조금 다를
  수 있다. 범위를 끄려면 러너에서 scope=False.
- KeywordBM25Retriever는 해당 공고 청크만 놓고 점수를 매긴다(사전 필터).

임베딩 저장 형식(vector | halfvec)
- PostgresRetriever는 chunks.embedding 열 형식(store.repository.embedding_spec)을 읽어
  build_vector_query(storage=...)와 HybridNoticeSearch(embedding_storage=...)에 같은 값을 준다.
  질의 벡터를 열 형식으로 캐스팅해야 HNSW 인덱스를 탄다(store.retrieval 모듈 설명).

질의 임베딩 시간
- TimedEmbedder로 질의 임베더를 감싸면 search 한 번에 든 임베딩 시간을 last_embed_ms로
  남긴다. 러너가 이것을 ItemOutcome.embed_ms로 옮겨 '임베딩 제외/포함' 지연을 따로 낸다.
"""

from __future__ import annotations

import dataclasses
import math
import re
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from housing_rag.domain import META_REGION, Chunk
from housing_rag.eval.matcher import RetrievedChunk
from housing_rag.ingest.correction_notice import META_SECTION as SECTION_KEY
from housing_rag.ingest.correction_notice import NON_CITABLE_SECTIONS
from housing_rag.store.tokenize import tokenize

# 박스 구역 키·인용 불가 구역은 적재(ingest.correction_notice)와 같은 상수를 쓴다.
# SECTION_KEY / NON_CITABLE_SECTIONS 이름은 이 모듈에서도 그대로 가져갈 수 있다.


@dataclass(frozen=True)
class SearchFilters:
    notice_ids: tuple[str, ...] | None = None


@runtime_checkable
class Retriever(Protocol):
    name: str

    def search(self, question: str, k: int, filters: SearchFilters) -> list[RetrievedChunk]: ...


@runtime_checkable
class CorpusAware(Protocol):
    """색인 범위를 알려 주는 검색기 (막힌 질문 판정·도달 가능성 진단용)."""

    def indexed_document_ids(self) -> set[str]: ...

    def corpus_chunks(self) -> Iterable[RetrievedChunk]: ...


class TimedEmbedder:
    """질의 임베더를 감싸 embed() 시간을 잰다. reset()부터 쌓인 시간이 elapsed_ms다.

    차원·공급자·모델 속성은 inner 것을 그대로 보인다(HybridNoticeSearch가 그대로 쓴다).
    """

    def __init__(self, inner: Any, clock: Callable[[], float] | None = None) -> None:
        import time

        self.inner = inner
        self._clock = clock or time.perf_counter
        self.elapsed_ms = 0.0
        self.calls = 0

    @property
    def dimension(self) -> int:
        return self.inner.dimension

    @property
    def provider(self) -> str:
        return getattr(self.inner, "provider", type(self.inner).__name__)

    @property
    def model(self) -> str:
        return getattr(self.inner, "model", "")

    def reset(self) -> None:
        self.elapsed_ms = 0.0

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        started = self._clock()
        try:
            return self.inner.embed(texts)
        finally:
            self.elapsed_ms += (self._clock() - started) * 1000
            self.calls += 1


def to_retrieved(chunk: Chunk, score: float = 0.0) -> RetrievedChunk:
    return RetrievedChunk(
        document_id=chunk.document_id,
        page=chunk.page,
        end_page=chunk.end_page,
        text=chunk.text,
        score=score,
        notice_id=chunk.notice_id,
        chunk_id=chunk.chunk_key,
        heading=chunk.heading,
    )


def _citable(chunk: Chunk) -> bool:
    return chunk.metadata.get(SECTION_KEY, "") not in NON_CITABLE_SECTIONS


class KeywordBM25Retriever:
    """메모리 BM25 키워드 검색 (기준선)."""

    def __init__(
        self,
        chunks: Sequence[Chunk],
        *,
        k1: float = 1.2,
        b: float = 0.75,
        exclude_noncitable: bool = True,
        name: str = "keyword-bm25-mem",
    ) -> None:
        self.name = name
        self.k1 = k1
        self.b = b
        self.exclude_noncitable = exclude_noncitable
        kept = [c for c in chunks if not exclude_noncitable or _citable(c)]
        self.excluded_noncitable = len(chunks) - len(kept)
        self._chunks = kept
        self._tfs: list[Counter[str]] = []
        self._lengths: list[int] = []
        df: Counter[str] = Counter()
        for chunk in kept:
            tf = Counter(tokenize(f"{chunk.heading} {chunk.text}"))
            self._tfs.append(tf)
            self._lengths.append(sum(tf.values()))
            df.update(tf.keys())
        n = len(kept)
        self._avg_len = (sum(self._lengths) / n) if n else 0.0
        # BM25+ 형태의 양수 idf (흔한 토큰도 음수가 되지 않게)
        self._idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def describe(self) -> dict[str, Any]:
        return {
            "retriever": "keyword-bm25-mem",
            "k1": self.k1,
            "b": self.b,
            "tokenizer": "store.tokenize.tokenize (word + hangul bigram)",
            "indexed_text": "heading + text",
            "exclude_noncitable": self.exclude_noncitable,
            "excluded_noncitable_chunks": self.excluded_noncitable,
            "chunks": len(self._chunks),
        }

    def indexed_document_ids(self) -> set[str]:
        return {c.document_id for c in self._chunks}

    def corpus_chunks(self) -> Iterable[RetrievedChunk]:
        return [to_retrieved(c) for c in self._chunks]

    def search(self, question: str, k: int, filters: SearchFilters) -> list[RetrievedChunk]:
        terms = list(dict.fromkeys(tokenize(question)))
        if not terms:
            return []
        allowed = set(filters.notice_ids) if filters.notice_ids is not None else None
        scored: list[tuple[float, int]] = []
        for i, chunk in enumerate(self._chunks):
            if allowed is not None and chunk.notice_id not in allowed:
                continue
            tf = self._tfs[i]
            norm = self.k1 * (1 - self.b + self.b * self._lengths[i] / (self._avg_len or 1.0))
            score = 0.0
            for term in terms:
                f = tf.get(term)
                if f:
                    score += self._idf[term] * f * (self.k1 + 1) / (f + norm)
            if score > 0:
                scored.append((score, i))
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [to_retrieved(self._chunks[i], s) for s, i in scored[:k]]


# ---------------------------------------------------------------------------
# PostgreSQL (서비스 경로)
# ---------------------------------------------------------------------------


@contextmanager
def _borrow(conn: Any) -> Iterator[Any]:
    """HybridNoticeSearch의 conn_factory: 같은 연결을 닫지 않고 빌려준다."""
    yield conn


class PostgresRetriever:
    """HybridNoticeSearch를 감싼다. conn은 autocommit 연결(검색 경로 설정 완료).

    - 범위 없는 질문: 서비스 경로 HybridNoticeSearch.search_scored를 그대로 부른다.
    - 범위 있는 질문(scope_strategy):
      'prefilter' (기본) 공개 질의 생성기(build_vector_query / build_keyword_query)가 만든
          SQL의 게시 범위 조건 뒤에 'c.notice_id = ANY(...)'를 덧붙여 공고 안에서만 후보를
          뽑고, 서비스와 같은 방식(ef_search 보정, rrf_fuse)으로 합친다. 서비스에는 아직 공고
          필터가 없으므로 '공고 필터가 있다면'을 재는 평가 전용 경로다.
      'postfilter' 서비스 경로로 scoped_fetch_k개를 받아 공고로 거른다. 비슷한 공고가 많으면
          대상 공고 청크가 상위 후보에 못 들어 결과가 k개보다 적어진다(세종 15건에서 범위
          질문 63개 중 42~44개). 그래서 기본값이 아니다.
    """

    def __init__(
        self,
        conn: Any,
        embedder: Any,
        *,
        mode: str = "hybrid",
        scope_strategy: str = "prefilter",
        scoped_fetch_k: int = 100,
        search_options: dict[str, Any] | None = None,
        conn_factory: Callable[[], Any] | None = None,
        storage: str | None = None,
    ) -> None:
        from housing_rag.store.retrieval import HybridNoticeSearch
        from housing_rag.store.schema import check_storage

        if scope_strategy not in ("prefilter", "postfilter"):
            raise ValueError(f"scope_strategy: {scope_strategy!r}")
        self.name = f"pg-{mode}"
        self.mode = mode
        self.scope_strategy = scope_strategy
        self.scoped_fetch_k = scoped_fetch_k
        self._conn = conn
        # 열 형식: 주지 않으면 적재된 chunks.embedding 열에서 읽는다(없으면 기본 'vector').
        self.storage = check_storage(storage) if storage else embedding_storage_of(conn)
        # 키워드 갈래 결과(KeywordReport)를 모아 describe()에 개수로 남긴다
        self.keyword_reports: list[Any] = []
        self._options = {
            "embedding_storage": self.storage,
            "on_keyword": self.keyword_reports.append,
            **(search_options or {}),
        }
        self._embedder = (
            embedder if isinstance(embedder, TimedEmbedder) else TimedEmbedder(embedder)
        )
        self.last_embed_ms = 0.0
        self._search = HybridNoticeSearch(
            conn_factory or (lambda: _borrow(conn)), self._embedder, mode=mode, **self._options
        )

    def describe(self) -> dict[str, Any]:
        s = self._search
        return {
            "retriever": "pg-hybrid-notice-search",
            "mode": self.mode,
            "filter_mode": getattr(s, "filter_mode", None),
            "candidate_k": getattr(s, "candidate_k", None),
            "rrf_k": getattr(s, "rrf_k", None),
            "ef_search": getattr(s, "ef_search", None),
            "scope_strategy": self.scope_strategy,
            "scoped_fetch_k": self.scoped_fetch_k,
            "embedder": type(self._embedder.inner).__name__,
            "embedding_provider": self._embedder.provider,
            "embedding_model": self._embedder.model,
            "embedding_dim": getattr(self._embedder, "dimension", None),
            "embedding_storage": self.storage,
            "keyword_options": dataclasses.asdict(s.keyword_options),
            "keyword_outcomes": keyword_outcome_summary(self.keyword_reports),
        }

    def search(self, question: str, k: int, filters: SearchFilters) -> list[RetrievedChunk]:
        """검색. 이 호출에서 질의 임베딩에 든 시간은 last_embed_ms에 남는다."""
        self._embedder.reset()
        try:
            return self._search_inner(question, k, filters)
        finally:
            self.last_embed_ms = self._embedder.elapsed_ms

    def _search_inner(self, question: str, k: int, filters: SearchFilters) -> list[RetrievedChunk]:
        from housing_rag.domain import QueryConditions

        if filters.notice_ids is None:
            hits = self._search.search_scored(question, QueryConditions(), k=k)
            return [to_retrieved(h.chunk, h.score) for h in hits]
        if self.scope_strategy == "prefilter":
            return self._prefiltered(question, k, filters.notice_ids)
        hits = self._search.search_scored(
            question, QueryConditions(), k=max(k, self.scoped_fetch_k)
        )
        allowed = set(filters.notice_ids)
        return [to_retrieved(h.chunk, h.score) for h in hits if h.chunk.notice_id in allowed][:k]

    def _prefiltered(
        self, question: str, k: int, notice_ids: Sequence[str]
    ) -> list[RetrievedChunk]:
        from psycopg.rows import dict_row

        from housing_rag.store import retrieval as r

        s = self._search
        candidate_k = max(k, s.candidate_k)
        common: dict[str, Any] = {
            "k": candidate_k,
            "filters": r.MetadataFilters(),
            "filter_mode": s.filter_mode,
            "overfetch": s.overfetch,
            "current_only": s.current_only,
        }
        use_vector = self.mode in ("hybrid", "vector")
        use_keyword = self.mode in ("hybrid", "keyword")
        embedding = self._embedder.embed([question])[0] if use_vector else None

        rankings: list[list[str]] = []
        rows_by_id: dict[str, dict[str, Any]] = {}
        scores: dict[str, float] = {}

        def add_ranking(rows: Iterable[dict[str, Any]]) -> None:
            ranking = []
            for row in rows:
                row_id = str(row["id"])
                ranking.append(row_id)
                rows_by_id.setdefault(row_id, row)
                scores.setdefault(row_id, float(row["score"]))
            rankings.append(ranking)

        # 서비스(HybridNoticeSearch._search_rows)와 같은 순서·같은 키워드 계획과 시간 상한
        with self._conn.transaction(), self._conn.cursor(row_factory=dict_row) as cur:
            if embedding is not None:
                sql, params = with_notice_filter(
                    *r.build_vector_query(embedding, storage=self.storage, **common), notice_ids
                )
                limit = r.vector_candidate_limit(candidate_k, s.filter_mode, s.overfetch)
                cur.execute(r.ef_search_statement(r.effective_ef_search(s.ef_search, limit)))
                if s.iterative_scan != "off":
                    cur.execute(r.iterative_scan_statement(s.iterative_scan))
                cur.execute(sql, params)
                add_ranking(cur.fetchall())
            if use_keyword:
                plan = s.plan_keyword(cur, question)
                if plan.skipped:
                    s.report_keyword(r.KeywordReport(plan, "skipped"))
                else:
                    sql, params = with_notice_filter(
                        *r.build_keyword_query(
                            question,
                            keyword_source=s.resolve_keyword_source(cur),
                            plan=plan,
                            **common,
                        ),
                        notice_ids,
                    )
                    rows = s.run_keyword(self._conn, cur, sql, params, plan=plan)
                    if rows is not None:
                        add_ranking(rows)
        if not rankings:
            return []
        if len(rankings) == 1:
            ordered = [(row_id, scores[row_id]) for row_id in rankings[0]]
        else:
            ordered = r.rrf_fuse(rankings, k=s.rrf_k)
        return [_row_to_retrieved(rows_by_id[row_id], score) for row_id, score in ordered[:k]]

    def indexed_document_ids(self) -> set[str]:
        rows = self._conn.execute(_PUBLISHED_DOCS_SQL).fetchall()
        return {r[0] for r in rows}

    def corpus_chunks(self) -> Iterable[RetrievedChunk]:
        rows = self._conn.execute(_PUBLISHED_CHUNKS_SQL).fetchall()
        return [
            RetrievedChunk(
                document_id=r[0],
                page=int(r[1]),
                end_page=None if r[2] is None else int(r[2]),
                text=r[3],
                notice_id=r[4],
                chunk_id=r[5],
            )
            for r in rows
        ]


def keyword_outcome_summary(reports: Sequence[Any]) -> dict[str, Any]:
    """키워드 갈래 결과(store.retrieval.KeywordReport) 개수 요약. 질문 토큰은 담지 않는다."""
    outcomes = Counter(r.outcome for r in reports)
    skips = Counter(r.plan.skip_reason for r in reports if r.plan.skip_reason)
    strategies = Counter(r.plan.strategy for r in reports if not r.plan.skipped)
    match = sorted(len(r.plan.match_tokens) for r in reports if not r.plan.skipped)
    return {
        "calls": len(reports),
        "outcomes": dict(sorted(outcomes.items())),
        "skip_reasons": dict(sorted(skips.items())),
        "strategies": dict(sorted(strategies.items())),
        "match_tokens_p50": match[len(match) // 2] if match else None,
        "dropped_common_total": sum(r.plan.dropped_common for r in reports),
    }


def embedding_storage_of(conn: Any) -> str:
    """search_path로 보이는 chunks.embedding 열 형식. 테이블이 없으면 기본값('vector')."""
    from housing_rag.store.repository import embedding_spec
    from housing_rag.store.schema import DEFAULT_EMBEDDING_STORAGE

    spec = embedding_spec(conn)
    return DEFAULT_EMBEDDING_STORAGE if spec is None else spec.storage


def vector_storage_stats(conn: Any) -> dict[str, Any]:
    """현재 스키마 chunks 테이블·HNSW 인덱스 크기 (Neon 용량 추정용).

    table_total_bytes는 pg_total_relation_size(힙 + TOAST + 모든 인덱스), indexes_bytes는
    pg_indexes_size(모든 인덱스), keyword_index_bytes는 키워드 식 GIN 인덱스.
    """
    from housing_rag.store.schema import KEYWORD_INDEX_NAME, VECTOR_INDEX_NAME

    row = conn.execute(
        """
        SELECT count(*),
               pg_total_relation_size('chunks'),
               pg_relation_size('chunks'),
               COALESCE(pg_relation_size(to_regclass(%s)), 0),
               COALESCE(avg(pg_column_size(embedding)), 0),
               pg_indexes_size('chunks'),
               COALESCE(pg_relation_size(to_regclass(%s)), 0)
          FROM chunks
        """,
        (VECTOR_INDEX_NAME, KEYWORD_INDEX_NAME),
    ).fetchone()
    rows, total, heap, index, avg_vec = (row[0], row[1], row[2], row[3], row[4])
    indexes, keyword_index = int(row[5]), int(row[6])
    mib = 1024 * 1024
    return {
        "chunks": int(rows),
        "table_total_bytes": int(total),
        "table_heap_bytes": int(heap),
        "vector_index_bytes": int(index),
        "indexes_bytes": indexes,
        "keyword_index_bytes": keyword_index,
        "table_total_mb": round(total / mib, 2),
        "vector_index_mb": round(index / mib, 2),
        "bytes_per_chunk_total": round(total / rows, 1) if rows else None,
        "avg_embedding_column_bytes": round(float(avg_vec), 1),
    }


# 질의 생성기의 게시 범위 조건 (store.retrieval._filter_clauses의 첫 조건).
# 공고 필터를 이 뒤에 붙인다.
_PUBLISH_CLAUSE = "b.publish_seq <= sp.publish_seq"
_NOTICE_PARAM = "eval_notice_ids"


def with_notice_filter(
    sql: str, params: dict[str, Any], notice_ids: Sequence[str]
) -> tuple[str, dict[str, Any]]:
    """질의 생성기 SQL의 게시 범위 조건마다 공고 ID 조건을 덧붙인다 (평가 전용).

    조건 문구가 없으면(생성기 구조가 바뀌면) 조용히 범위 없이 돌지 않도록 ValueError.
    """
    if _PUBLISH_CLAUSE not in sql:
        raise ValueError("질의 생성기 SQL에서 게시 범위 조건을 찾지 못했다: 공고 필터를 고칠 것")
    scoped = sql.replace(
        _PUBLISH_CLAUSE, f"{_PUBLISH_CLAUSE} AND c.notice_id = ANY(%({_NOTICE_PARAM})s)"
    )
    return scoped, {**params, _NOTICE_PARAM: list(notice_ids)}


def _row_to_retrieved(row: dict[str, Any], score: float) -> RetrievedChunk:
    return RetrievedChunk(
        document_id=row["document_id"],
        page=int(row["page"]),
        end_page=None if row["end_page"] is None else int(row["end_page"]),
        text=row["text"],
        score=float(score),
        notice_id=row["notice_id"],
        chunk_id=row["chunk_key"],
        heading=row.get("heading") or "",
    )


def _citable_section_sql() -> str:
    """인용 불가 박스 구역(ingest.correction_notice.NON_CITABLE_SECTIONS)을 빼는 SQL 조건.

    값은 코드 상수라 SQL에 직접 넣는다. 이름이 소문자·밑줄이 아니면 넣지 않고 멈춘다.
    """
    values = sorted(NON_CITABLE_SECTIONS)
    if not all(re.fullmatch(r"[a-z_]+", v) for v in [SECTION_KEY, *values]):
        raise ValueError(f"구역 키·이름은 소문자와 밑줄만: {SECTION_KEY!r}, {values}")
    listed = ", ".join(f"'{v}'" for v in values)
    return f"COALESCE(c.metadata->>'{SECTION_KEY}', '') NOT IN ({listed})"


_PUBLISHED_SCOPE = f"""
    FROM chunks c
    JOIN ingest_batches b ON b.batch_id = c.batch_id
    JOIN serving_pointer sp ON sp.id = 1
   WHERE b.publish_seq <= sp.publish_seq AND c.valid_to_version IS NULL
     AND {_citable_section_sql()}"""
_PUBLISHED_DOCS_SQL = f"SELECT DISTINCT c.document_id {_PUBLISHED_SCOPE}"
_PUBLISHED_CHUNKS_SQL = (
    f"SELECT c.document_id, c.page, c.end_page, c.text, c.notice_id, c.chunk_key {_PUBLISHED_SCOPE}"
)


@dataclass
class PgLoadReport:
    schema: str
    loaded: dict[str, dict[str, Any]]  # document_id -> {chunks, notice_version, ...}
    skipped: dict[str, str]  # document_id -> 이유
    seconds: float
    validation_bypassed: dict[str, str] = field(default_factory=dict)  # 진단 모드에서 넘긴 실패


@contextmanager
def _validation_bypass(wiring: Any, record: dict[str, str]) -> Iterator[None]:
    """진단용: wiring의 게시 전 검증만 통과시키고, 원래 실패 이유는 record에 남긴다.

    적재 경로의 나머지(청킹·정정 박스·버전·게시)는 그대로다. wiring에 검증 함수가 없으면
    (구조가 바뀌면) 조용히 넘어가지 않고 오류를 낸다.
    """
    original = getattr(wiring, "_validation_failure", None)
    if original is None:
        raise RuntimeError("wiring._validation_failure가 없다: --bypass-validation을 고칠 것")

    def bypass(conn: Any, document: Any, *args: Any, **kwargs: Any) -> None:
        reason = original(conn, document, *args, **kwargs)
        if reason:
            record[document.document_id] = reason
        return None

    wiring._validation_failure = bypass
    try:
        yield
    finally:
        wiring._validation_failure = original


@contextmanager
def _short_text_merge(wiring: Any) -> Iterator[None]:
    """실험용: wiring의 청킹(정정 박스 표시 뒤)에 ingest.chunking.merge_short_text_chunks를 더한다.

    서비스 적재 경로는 아직 이 옵션을 부르지 않는다(기본 꺼짐). 평가에서 켠 결과와 비교하려고
    wiring._chunk만 감싼다. 구조가 바뀌어 _chunk가 없으면 조용히 넘어가지 않고 오류를 낸다.
    """
    from housing_rag.ingest.chunking import merge_short_text_chunks

    original = getattr(wiring, "_chunk", None)
    if original is None:
        raise RuntimeError("wiring._chunk가 없다: --merge-short-chunks를 고칠 것")

    def merged(*args: Any, **kwargs: Any) -> Any:
        chunks, box = original(*args, **kwargs)
        return merge_short_text_chunks(chunks), box

    wiring._chunk = merged
    try:
        yield
    finally:
        wiring._chunk = original


def connect(url: str) -> Any:
    import psycopg

    return psycopg.connect(url, autocommit=True, connect_timeout=5)


def create_temp_schema(conn: Any, prefix: str = "eval") -> str:
    """임시 스키마를 만들고 search_path를 옮긴다 (확장은 public에 한 번)."""
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    schema = f"{prefix}_{uuid.uuid4().hex[:10]}"
    conn.execute(f"CREATE SCHEMA {schema}")
    conn.execute(f"SET search_path TO {schema}, public")
    return schema


def drop_schema(conn: Any, schema: str) -> None:
    if not schema.replace("_", "").isalnum():
        raise ValueError(f"스키마 이름: {schema!r}")
    conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")


def load_corpus_into_postgres(
    conn: Any,
    documents: Sequence[Any],
    blocks: dict[str, list[Any]],
    embedder: Any,
    parse_errors: dict[str, str] | None = None,
    *,
    bypass_validation: bool = False,
    storage: str | None = None,
    merge_short_text: bool = False,
) -> PgLoadReport:
    """현재 적재 경로(wiring.load_original)로 문서를 게시한다. 실패한 문서는 skipped에 남긴다.

    documents: corpus.ManifestDocument 목록. 정정공고(kind=correction)도 load_original에
    넘긴다: 정정 대상이 없는 정정 반영본을 v1로 받는지는 wiring이 정한다(받지 않으면 skipped).
    bypass_validation: 진단 모드. 게시 전 검증 실패를 무시하고 게시하되 이유를 기록한다.
    서비스 경로의 숫자가 아니므로 결과 이름·설정에 표시해야 한다.
    storage: chunks.embedding 저장 형식('vector' | 'halfvec'). None이면 기존 열 형식(새 스키마면
    'vector'). store.repository.apply_migrations에 그대로 넘긴다.
    merge_short_text: 실험 옵션. 정정 박스 표시 뒤 이웃한 짧은 글 청크를 합친다
    (ingest.chunking.merge_short_text_chunks, _short_text_merge).
    """
    import time
    from contextlib import nullcontext

    from housing_rag import wiring
    from housing_rag.store import repository as repo

    started = time.perf_counter()
    repo.apply_migrations(conn, embedder.dimension, storage=storage)  # type: ignore[arg-type]
    loaded: dict[str, dict[str, Any]] = {}
    skipped: dict[str, str] = dict(parse_errors or {})
    bypassed: dict[str, str] = {}
    guard = _validation_bypass(wiring, bypassed) if bypass_validation else nullcontext()
    merge = _short_text_merge(wiring) if merge_short_text else nullcontext()
    with guard, merge:
        _load_each(conn, wiring, documents, blocks, embedder, loaded, skipped)
    return PgLoadReport(
        schema="",
        loaded=loaded,
        skipped=skipped,
        seconds=time.perf_counter() - started,
        validation_bypassed=bypassed,
    )


def _load_each(
    conn: Any,
    wiring: Any,
    documents: Sequence[Any],
    blocks: dict[str, list[Any]],
    embedder: Any,
    loaded: dict[str, dict[str, Any]],
    skipped: dict[str, str],
) -> None:
    for doc in documents:
        document = doc.document
        document_id = document.document_id
        if document_id not in blocks:
            skipped.setdefault(document_id, "파싱 결과 없음")
            continue
        try:
            outcome = wiring.load_original(
                conn,
                document,
                blocks[document_id],
                embedder,
                notice_metadata={META_REGION: doc.region} if doc.region else None,
                data_as_of=document.base_date,
                # 박스에 정정일이 없을 때 쓸 수집 기록의 정정일과 출처. 말뭉치
                # (corpus.ManifestDocument)가 아직 싣지 않으면 None이라 채우지 않는다
                # (wiring.recorded_correction_date_from_manifest).
                recorded_correction_date=getattr(doc, "correction_date", None),
                recorded_correction_date_source=getattr(doc, "correction_date_source", None),
            )
        except Exception as exc:  # noqa: BLE001 - 문서 하나의 실패를 기록하고 계속한다
            skipped[document_id] = f"{type(exc).__name__}: {exc}"
            continue
        if outcome.published:
            loaded[document_id] = {
                "chunks": outcome.chunks_written,
                "notice_version": outcome.notice_version,
                "kind": str(document.kind),
            }
        else:
            skipped[document_id] = outcome.reason or "not published"
