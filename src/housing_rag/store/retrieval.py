"""하이브리드 검색: 유효 버전 필터 + 키워드(BM25 스타일) + 벡터(HNSW)를 RRF로 결합.

검색 범위 (항상 적용)
- 게시된 배치만: 배치의 publish_seq <= serving_pointer.publish_seq
- 현재 유효한 청크 버전만: valid_to_version IS NULL (실험용으로 current_only=False 가능)

메타데이터 필터 위치 (filter_mode, 계획서 4장 튜닝 항목)
- 'pre' : 필터를 ANN 질의의 WHERE에 함께 건다. 플래너가 HNSW 인덱스를 고르면 인덱스가
          내놓는 ef_search개 후보 안에서만 거르므로, 필터가 좁으면 k개를 못 채우고 recall이
          떨어질 수 있다. 작은 테이블에서 필터가 좁으면 플래너가 정확한 순차 스캔을 고르기도
          한다. 실험할 때는 EXPLAIN으로 실제 계획을 함께 기록한다.
- 'post': 먼저 필터 없이 k * overfetch개 후보를 뽑고 바깥 질의에서 거른다.
          인덱스를 순수하게 쓰지만 걸러진 뒤 k개가 안 될 수 있다.

HNSW 스캔은 (iterative_scan을 켜지 않으면) 최대 ef_search개만 돌려준다. 그래서 검색 시
ef_search를 후보 수(pre: k, post: k * overfetch) 이상으로 올려, LIMIT이 조용히 잘리지
않게 한다. iterative_scan('relaxed_order' 등, pgvector 0.8+)은 필터 때문에 모자라면 인덱스를
더 훑게 하는 세 번째 실험 손잡이다.

인용 버전 (notice_version)
- 현재 유효한 청크: 공고의 게시 버전 (원공고 청크도 정정 후엔 v2 기준으로 인용)
- 닫힌 청크(current_only=False 실험에서만 나옴): 그 청크가 유효했던 마지막 버전
  (valid_to_version - 1). 잘못된 버전 인용률을 잴 수 있도록 search_versioned가 유효 범위를
  함께 돌려준다.
- 인용에는 그 문구가 유효해진 버전(청크 행의 valid_from_version)과 문구가 실린 문서의 종류
  (documents.kind: 원공고/정정공고)도 붙는다. 화면이 "v2 정정공고로 바뀐 문구"와 "원공고
  문구(v2에서도 유효)"를 구분해 보여 주는 근거다.

메타데이터 필터 (키는 domain.META_REGION / META_SUPPLY_TYPES)
- 지역: 앞부분 일치 ("세종" -> "세종특별자치시"). 지역 키가 없는 청크는 빠진다.
- 공급 유형: 경쟁률 집계와 **같은 별칭표**(housing_rag.supply_types)로 맞춘다.
  1. 요청한 이름마다 표준명을 찾고(supply_types.match_evidence_labels), 그 표준명으로 매핑되는
     모든 별칭(정규화)으로 넓힌다. '신혼부부 특공' -> {'신혼부부', '신혼부부 특공',
     '신혼부부 특별공급', '신혼부부특별공급', '신혼특공'}
  2. 청크의 META_SUPPLY_TYPES를 "|"로 나누고 이름마다 normalize_name과 같은 식(공백 문자 묶음 ->
     한 칸, 앞뒤 공백 제거; 같은 WHITESPACE_RUN_PATTERN)으로 정규화해, 1의 목록과 하나라도
     겹치면(&&) 포함한다. 거르기는 SQL WHERE에서 하므로 pre/post 모두 LIMIT k가 그대로다.
  3. 상위 구분 표기('일반공급', '특별공급' 등)를 요청하면 그 표기가 묶는 표준 유형들로 펼치고
     그 표기 자체도 목록에 넣는다. '일반공급' -> 1·2순위의 모든 별칭 + '일반공급'. 질문 조건
     추출기는 '일반공급 1순위'가 든 질문도 '일반공급'으로 옮기므로, 되묻으면 근거 카드 전체가
     빈다. (경쟁률 집계는 1·2순위를 합치면 분모가 겹치므로 여전히 되묻는다.)
  4. 합계 표기('합계', '계', '소계')나 별칭표에 없는 이름이 하나라도 있으면
     supply_types.UnknownSupplyTypeError(= domain.ToolNeedsInfo)로 되묻는다. 조건을 조용히
     버리지 않는다.
  5. 공급 유형 표시가 없는 청크(키 없음, 빈 값, 정규화 뒤 이름이 하나도 없음)는 **포함**한다.
     소득 기준·유의사항 같은 공통 조항은 모든 유형에 적용되므로, 빼면 인용해야 할 근거가
     사라진다. 표시된 유형이 요청과 다른 청크만 뺀다. 순위는 관련도(벡터 거리·키워드 점수·RRF)
     그대로 두고 '표시 일치'로 끌어올리지 않는다: 관련도가 낮은 유형 일치 청크가 질문에 맞는
     공통 조항을 밀어내지 않게 하고, pre 모드의 ORDER BY가 HNSW 인덱스 순서와 같게 남게 한다.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any, Literal

from psycopg.rows import dict_row

from housing_rag.domain import (
    META_REGION,
    META_SUPPLY_TYPES,
    BlockKind,
    Chunk,
    Citation,
    DocumentKind,
    Embedder,
    QueryConditions,
    ScoredChunk,
)
from housing_rag.store.repository import vector_literal
from housing_rag.store.schema import TS_CONFIG
from housing_rag.store.tokenize import to_tsquery_text
from housing_rag.supply_types import (
    WHITESPACE_RUN_PATTERN,
    SupplyTypeMapper,
    match_evidence_labels,
)

FilterMode = Literal["pre", "post"]
RetrievalMode = Literal["hybrid", "vector", "keyword"]
IterativeScan = Literal["off", "relaxed_order", "strict_order"]

# pgvector가 허용하는 hnsw.ef_search 상한
MAX_EF_SEARCH = 1000

# META_SUPPLY_TYPES 값의 구분자 (domain.META_SUPPLY_TYPES 설명). 이름의 앞뒤 공백은 정규화로 지운다.
SUPPLY_TYPES_SEPARATOR = "|"


# ---------------------------------------------------------------------------
# RRF
# ---------------------------------------------------------------------------


def rrf_fuse(rankings: list[list[str]], k: int = 60) -> list[tuple[str, float]]:
    """Reciprocal Rank Fusion. score(d) = Σ 1 / (k + rank_i(d)), rank는 1부터.

    - 한 순위 목록 안에서 같은 ID가 또 나오면 무시하고, 순위는 중복을 뺀 순서로 매긴다.
    - 점수 내림차순, 동점이면 먼저 등장한 ID(목록 순서, 목록 안 순위 순) 우선.
    """
    if k < 0:
        raise ValueError("k는 0 이상이어야 한다")
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, doc_id in enumerate(dict.fromkeys(ranking), start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    # dict는 삽입 순서를 유지하고 sorted는 안정 정렬이므로 동점은 첫 등장 순서가 된다.
    return sorted(scores.items(), key=lambda item: item[1], reverse=True)


# ---------------------------------------------------------------------------
# 질의 생성
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class MetadataFilters:
    region: str | None = None  # 앞부분 일치: "세종" -> "세종특별자치시"도 포함
    # 요청한 공급 유형명(별칭 가능). 질의를 만들 때 별칭표로 표준명의 모든 별칭까지 넓힌다.
    # 공급 유형 표시가 없는 공통 조항은 항상 포함.
    supply_types: tuple[str, ...] = ()

    @classmethod
    def from_conditions(cls, conditions: QueryConditions) -> MetadataFilters:
        return cls(region=conditions.region, supply_types=tuple(conditions.supply_types))


# 두 질의가 같은 행 모양을 돌려주도록 공통 컬럼을 둔다.
_RESULT_COLUMNS = """
    c.id, c.chunk_key, c.notice_id, c.document_id, c.page, c.end_page, c.item_no, c.kind,
    c.heading, c.text, c.content_hash, c.metadata, c.valid_from_version, c.valid_to_version,
    d.kind AS document_kind,
    CASE WHEN c.valid_to_version IS NOT NULL THEN c.valid_to_version - 1
         ELSE COALESCE(n.published_version, c.valid_from_version)
    END AS notice_version"""

# 게시 범위 조인: serving_pointer 이하 순번의 배치만 보인다.
# documents는 인용 문서 종류용. chunks.document_id가 외래키라 내부 조인이 행을 잃지 않는다.
_SCOPE_JOINS = """
    JOIN ingest_batches b ON b.batch_id = c.batch_id
    JOIN serving_pointer sp ON sp.id = 1
    JOIN documents d ON d.document_id = c.document_id
    LEFT JOIN notices n ON n.notice_id = c.notice_id"""


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# 청크의 공급 유형 이름 배열: "|"로 나눈 뒤 이름마다 normalize_name과 같은 식으로 정규화하고
# 빈 이름은 버린다. 키가 없으면 string_to_array가 NULL -> unnest 0행 -> 빈 배열.
_CHUNK_SUPPLY_TYPES_VALUE = f"c.metadata->>'{META_SUPPLY_TYPES}'"
CHUNK_SUPPLY_TYPE_NAMES_SQL = f"""ARRAY(
            SELECT supply_name
              FROM unnest(string_to_array({_CHUNK_SUPPLY_TYPES_VALUE}, '{SUPPLY_TYPES_SEPARATOR}'))
                       AS raw_name,
                   btrim(regexp_replace(raw_name, %(whitespace_run)s, ' ', 'g'), ' ') AS supply_name
             WHERE supply_name <> '')"""

# 공통 조항(이름 0개)은 포함, 아니면 요청 별칭 목록과 겹칠 때 포함.
# OFFSET 0: 플래너가 안쪽 서브쿼리를 끌어올리면 names를 쓰는 두 곳(cardinality, &&)에 ARRAY(...)가
# 그대로 복사되어 행마다 두 번 계산된다(EXPLAIN의 InitPlan 2개). OFFSET 0이 끌어올리기를 막아
# 행마다 한 번만 계산한다 (200k행 순차 스캔 0.51s -> 0.26s).
SUPPLY_TYPE_FILTER_SQL = f"""(SELECT cardinality(names) = 0 OR names && %(supply_types)s::text[]
         FROM (SELECT {CHUNK_SUPPLY_TYPE_NAMES_SQL} AS names OFFSET 0) AS chunk_supply_types)"""


def supply_type_filter_params(
    supply_types: Sequence[str], mapper: SupplyTypeMapper | None = None
) -> dict[str, Any]:
    """SUPPLY_TYPE_FILTER_SQL 파라미터. 모르는 이름이 있으면 UnknownSupplyTypeError(ToolNeedsInfo).

    supply_types: 요청한 이름들 -> 표준명(상위 구분 표기는 펼침) -> 청크 표기와 맞출 이름
    (supply_types.match_evidence_labels, 정렬).
    """
    return {
        "supply_types": list(match_evidence_labels(supply_types, mapper or SupplyTypeMapper())),
        "whitespace_run": WHITESPACE_RUN_PATTERN,
    }


def _filter_clauses(
    filters: MetadataFilters,
    *,
    current_only: bool,
    supply_type_mapper: SupplyTypeMapper | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """WHERE 조건 목록과 파라미터. 게시 범위 조건은 항상 들어간다."""
    clauses = ["b.publish_seq <= sp.publish_seq"]
    params: dict[str, Any] = {}
    if current_only:
        clauses.append("c.valid_to_version IS NULL")
    if filters.region:
        clauses.append(f"c.metadata->>'{META_REGION}' LIKE %(region_prefix)s")
        params["region_prefix"] = _escape_like(filters.region) + "%"
    if filters.supply_types:
        clauses.append(SUPPLY_TYPE_FILTER_SQL)
        params.update(supply_type_filter_params(filters.supply_types, supply_type_mapper))
    return clauses, params


def _check_common(k: int, filter_mode: str, overfetch: int) -> None:
    if k <= 0:
        raise ValueError("k는 양수여야 한다")
    if filter_mode not in ("pre", "post"):
        raise ValueError(f"filter_mode는 'pre' 또는 'post': {filter_mode!r}")
    if overfetch < 1:
        raise ValueError("overfetch는 1 이상이어야 한다")


def build_vector_query(
    query_embedding: Sequence[float],
    *,
    k: int,
    filters: MetadataFilters | None = None,
    filter_mode: FilterMode = "pre",
    overfetch: int = 4,
    current_only: bool = True,
    supply_type_mapper: SupplyTypeMapper | None = None,
) -> tuple[str, dict[str, Any]]:
    """코사인 거리 ANN 질의. score = 1 - cosine_distance.

    공급 유형 필터는 supply_type_mapper(기본: 기본 별칭표)로 넓힌다. 모르는 이름은 ToolNeedsInfo.
    """
    _check_common(k, filter_mode, overfetch)
    clauses, params = _filter_clauses(
        filters or MetadataFilters(),
        current_only=current_only,
        supply_type_mapper=supply_type_mapper,
    )
    params.update(qvec=vector_literal(query_embedding), limit=k)
    where = "\n      AND ".join(clauses)

    if filter_mode == "pre":
        sql = f"""
SELECT {_RESULT_COLUMNS},
    1 - (c.embedding <=> %(qvec)s::vector) AS score
FROM chunks c{_SCOPE_JOINS}
WHERE {where}
ORDER BY c.embedding <=> %(qvec)s::vector
LIMIT %(limit)s"""
    else:
        params["candidate_limit"] = k * overfetch
        sql = f"""
SELECT {_RESULT_COLUMNS},
    1 - cand.distance AS score
FROM (
    SELECT id, embedding <=> %(qvec)s::vector AS distance
    FROM chunks
    ORDER BY embedding <=> %(qvec)s::vector
    LIMIT %(candidate_limit)s
) cand
JOIN chunks c ON c.id = cand.id{_SCOPE_JOINS}
WHERE {where}
ORDER BY cand.distance
LIMIT %(limit)s"""
    return sql, params


def build_keyword_query(
    query_text: str,
    *,
    k: int,
    filters: MetadataFilters | None = None,
    filter_mode: FilterMode = "pre",
    overfetch: int = 4,
    current_only: bool = True,
    supply_type_mapper: SupplyTypeMapper | None = None,
) -> tuple[str, dict[str, Any]]:
    """tsvector 키워드 질의 (ts_rank_cd 순위). 토큰이 없으면 ValueError.

    공급 유형 필터는 build_vector_query와 같다.
    """
    _check_common(k, filter_mode, overfetch)
    tsquery = to_tsquery_text(query_text)
    if not tsquery:
        raise ValueError("검색어에서 키워드 토큰을 뽑지 못했다")
    clauses, params = _filter_clauses(
        filters or MetadataFilters(),
        current_only=current_only,
        supply_type_mapper=supply_type_mapper,
    )
    params.update(tsquery=tsquery, limit=k)
    where = "\n      AND ".join(clauses)
    ts = f"to_tsquery('{TS_CONFIG}', %(tsquery)s)"

    if filter_mode == "pre":
        sql = f"""
SELECT {_RESULT_COLUMNS},
    ts_rank_cd(c.search_tokens, {ts}) AS score
FROM chunks c{_SCOPE_JOINS}
WHERE c.search_tokens @@ {ts}
      AND {where}
ORDER BY score DESC, c.id
LIMIT %(limit)s"""
    else:
        params["candidate_limit"] = k * overfetch
        sql = f"""
SELECT {_RESULT_COLUMNS},
    cand.rank AS score
FROM (
    SELECT id, ts_rank_cd(search_tokens, {ts}) AS rank
    FROM chunks
    WHERE search_tokens @@ {ts}
    ORDER BY rank DESC, id
    LIMIT %(candidate_limit)s
) cand
JOIN chunks c ON c.id = cand.id{_SCOPE_JOINS}
WHERE {where}
ORDER BY cand.rank DESC, c.id
LIMIT %(limit)s"""
    return sql, params


def ef_search_statement(ef_search: int) -> str:
    """트랜잭션 안에서만 유효한 HNSW 탐색 폭 설정. 정수만 받아 직접 넣는다."""
    if (
        isinstance(ef_search, bool)
        or not isinstance(ef_search, int)
        or not 1 <= ef_search <= MAX_EF_SEARCH
    ):
        raise ValueError(f"ef_search는 1~{MAX_EF_SEARCH} 정수: {ef_search!r}")
    return f"SET LOCAL hnsw.ef_search = {ef_search}"


def iterative_scan_statement(mode: IterativeScan) -> str:
    """pgvector 0.8+ 반복 인덱스 스캔 설정 (트랜잭션 한정). 허용 값만 받는다."""
    if mode not in ("off", "relaxed_order", "strict_order"):
        raise ValueError(f"iterative_scan: {mode!r}")
    return f"SET LOCAL hnsw.iterative_scan = {mode}"


def vector_candidate_limit(k: int, filter_mode: FilterMode, overfetch: int) -> int:
    """벡터 질의가 HNSW 인덱스에서 받아야 하는 후보 수 (pre: k, post: k * overfetch)."""
    return k * overfetch if filter_mode == "post" else k


def effective_ef_search(ef_search: int, candidate_limit: int) -> int:
    """후보 수보다 작은 ef_search는 LIMIT을 조용히 자르므로 후보 수까지 올린다(상한 1000).

    후보 수가 1000을 넘으면 ValueError: 결과가 잘린다는 사실을 숨기지 않는다.
    """
    if candidate_limit > MAX_EF_SEARCH:
        raise ValueError(
            f"벡터 후보 {candidate_limit}개는 hnsw.ef_search 상한 {MAX_EF_SEARCH}를 넘는다"
        )
    return max(ef_search, candidate_limit)


# ---------------------------------------------------------------------------
# 공고 근거 검색 도구 (domain.NoticeEvidenceTool 구현)
# ---------------------------------------------------------------------------


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _row_to_scored(row: dict[str, Any], score: float, source: str) -> ScoredChunk:
    metadata = row.get("metadata") or {}
    chunk = Chunk(
        chunk_key=row["chunk_key"],
        notice_id=row["notice_id"],
        document_id=row["document_id"],
        page=int(row["page"]),
        item_no=row["item_no"],
        kind=BlockKind(row["kind"]),
        heading=row["heading"],
        text=row["text"],
        content_hash=row["content_hash"],
        metadata={str(key): str(value) for key, value in metadata.items()},
        end_page=_optional_int(row["end_page"]),
    )
    return ScoredChunk(
        chunk=chunk,
        valid_from_version=int(row["valid_from_version"]),
        score=float(score),
        source=source,
    )


@dataclass(frozen=True)
class VersionedHit:
    """검색 결과 한 건과 그 버전 정보.

    current: 현재 유효한 청크인지 (valid_to_version이 없으면 현재 유효).
    """

    scored: ScoredChunk
    notice_version: int  # 인용에 쓰는 공고 버전
    valid_to_version: int | None

    @property
    def current(self) -> bool:
        return self.valid_to_version is None


class HybridNoticeSearch:
    """유효 버전 범위 안에서 벡터·키워드 결과를 RRF로 합쳐 인용을 돌려준다.

    conn_factory: 호출마다 psycopg 연결(또는 풀의 pool.connection())을 주는 컨텍스트 매니저.
    supply_type_mapper: 공급 유형 별칭표 (기본: 경쟁률 집계와 같은 기본 표).
        조건의 공급 유형을 표로 찾지 못하면 search*가 ToolNeedsInfo를 올린다.
    """

    def __init__(
        self,
        conn_factory: Callable[[], AbstractContextManager[Any]],
        embedder: Embedder,
        *,
        mode: RetrievalMode = "hybrid",
        filter_mode: FilterMode = "pre",
        candidate_k: int = 20,
        overfetch: int = 4,
        ef_search: int = 100,
        rrf_k: int = 60,
        max_quote_chars: int = 400,
        current_only: bool = True,
        iterative_scan: IterativeScan = "off",
        supply_type_mapper: SupplyTypeMapper | None = None,
    ) -> None:
        if mode not in ("hybrid", "vector", "keyword"):
            raise ValueError(f"mode: {mode!r}")
        ef_search_statement(ef_search)  # 값 검증
        iterative_scan_statement(iterative_scan)  # 값 검증
        self._conn_factory = conn_factory
        self._embedder = embedder
        self.mode = mode
        self.filter_mode = filter_mode
        self.candidate_k = candidate_k
        self.overfetch = overfetch
        self.ef_search = ef_search
        self.rrf_k = rrf_k
        self.max_quote_chars = max_quote_chars
        self.current_only = current_only
        self.iterative_scan = iterative_scan
        self._supply_type_mapper = supply_type_mapper or SupplyTypeMapper()

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        return [self._to_citation(row) for row, _ in self._search_rows(query, conditions, k)]

    def search_scored(
        self, query: str, conditions: QueryConditions, k: int = 5
    ) -> list[ScoredChunk]:
        """평가(Hit@5 등)용: 인용 대신 점수가 붙은 청크를 돌려준다."""
        source = "rrf" if self.mode == "hybrid" else self.mode
        return [
            _row_to_scored(row, score, source)
            for row, score in self._search_rows(query, conditions, k)
        ]

    def search_versioned(
        self, query: str, conditions: QueryConditions, k: int = 5
    ) -> list[VersionedHit]:
        """평가(잘못된 버전 인용률)용: 점수 청크 + 인용 버전 + 유효 범위."""
        source = "rrf" if self.mode == "hybrid" else self.mode
        return [
            VersionedHit(
                scored=_row_to_scored(row, score, source),
                notice_version=int(row["notice_version"]),
                valid_to_version=_optional_int(row["valid_to_version"]),
            )
            for row, score in self._search_rows(query, conditions, k)
        ]

    # -- 내부 ---------------------------------------------------------------

    def _search_rows(
        self, query: str, conditions: QueryConditions, k: int
    ) -> list[tuple[dict[str, Any], float]]:
        filters = MetadataFilters.from_conditions(conditions)
        # 모르는 공급 유형이면 임베딩·DB 호출 전에 되묻는다 (ToolNeedsInfo).
        match_evidence_labels(filters.supply_types, self._supply_type_mapper)
        candidate_k = max(k, self.candidate_k)
        common = dict(
            k=candidate_k,
            filters=filters,
            filter_mode=self.filter_mode,
            overfetch=self.overfetch,
            current_only=self.current_only,
            supply_type_mapper=self._supply_type_mapper,
        )
        use_vector = self.mode in ("hybrid", "vector")
        use_keyword = self.mode in ("hybrid", "keyword") and bool(to_tsquery_text(query))

        queries: list[tuple[str, dict[str, Any]]] = []
        if use_vector:
            embedding = self._embedder.embed([query])[0]
            queries.append(build_vector_query(embedding, **common))
        if use_keyword:
            queries.append(build_keyword_query(query, **common))
        if not queries:
            return []

        rankings: list[list[str]] = []
        rows_by_id: dict[str, dict[str, Any]] = {}
        raw_scores: dict[str, float] = {}
        with (
            self._conn_factory() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            # SET LOCAL은 이 트랜잭션 안에서만 유효하다.
            if use_vector:
                limit = vector_candidate_limit(candidate_k, self.filter_mode, self.overfetch)
                cur.execute(ef_search_statement(effective_ef_search(self.ef_search, limit)))
                if self.iterative_scan != "off":
                    cur.execute(iterative_scan_statement(self.iterative_scan))
            for sql, params in queries:
                cur.execute(sql, params)
                ranking = []
                for row in cur.fetchall():
                    row_id = str(row["id"])
                    ranking.append(row_id)
                    rows_by_id.setdefault(row_id, row)
                    raw_scores.setdefault(row_id, float(row["score"]))
                rankings.append(ranking)

        if len(rankings) == 1:
            ordered = [(row_id, raw_scores[row_id]) for row_id in rankings[0]]
        else:
            ordered = rrf_fuse(rankings, k=self.rrf_k)
        return [(rows_by_id[row_id], score) for row_id, score in ordered[:k]]

    def _to_citation(self, row: dict[str, Any]) -> Citation:
        text = row["text"]
        if len(text) > self.max_quote_chars:
            text = text[: self.max_quote_chars].rstrip() + "…"
        return Citation(
            notice_id=row["notice_id"],
            document_id=row["document_id"],
            notice_version=int(row["notice_version"]),
            page=int(row["page"]),
            item_no=row["item_no"],
            quote=text,
            end_page=_optional_int(row["end_page"]),
            valid_from_version=int(row["valid_from_version"]),
            document_kind=DocumentKind(row["document_kind"]),
        )
