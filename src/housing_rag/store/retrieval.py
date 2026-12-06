"""하이브리드 검색: 유효 버전 필터 + 키워드(BM25 스타일) + 벡터(HNSW)를 RRF로 결합.

검색 범위 (항상 적용)
- 게시된 배치만: 배치의 publish_seq <= serving_pointer.publish_seq
- 현재 유효한 청크 버전만: valid_to_version IS NULL (실험용으로 current_only=False 가능)
- 정정 안내 박스의 변경전·섞인 내용은 뺀다: metadata['section']이 'correction_before' 또는
  'correction_mixed'인 청크 (ingest.correction_notice.NON_CITABLE_SECTIONS). 박스의 변경전 표는
  지금은 틀린 문구라 현재 근거로 인용하면 안 된다. current_only=False 실험에서도 뺀다.
  변경후·안내 문구('correction_after'/'correction_notice')는 인용하되, 인용에 section을 실어
  화면이 '정정 안내 박스 문구'로 표시하게 한다.

메타데이터 필터 위치 (filter_mode, 계획서 4장 튜닝 항목)
- 'pre' : 필터를 ANN 질의의 WHERE에 함께 건다. 플래너가 HNSW 인덱스를 고르면 인덱스가
          내놓는 ef_search개 후보 안에서만 거르므로, 필터가 좁으면 k개를 못 채우고 recall이
          떨어질 수 있다. 작은 테이블에서 필터가 좁으면 플래너가 정확한 순차 스캔을 고르기도
          한다. 실험할 때는 EXPLAIN으로 실제 계획을 함께 기록한다.
- 'post': 먼저 필터 없이 k * overfetch개 후보를 뽑고 바깥 질의에서 거른다.
          인덱스를 순수하게 쓰지만 걸러진 뒤 k개가 안 될 수 있다.

임베딩 저장 형식 (store.schema.EmbeddingStorage)
- chunks.embedding은 vector(float4) 또는 halfvec(float2)이다. HNSW 인덱스는 열 형식의 연산자
  클래스로 만들어지므로 질의 벡터도 같은 형식으로 캐스팅해야 인덱스를 탄다
  (`%(qvec)s::halfvec`). 다른 형식이면 암묵 캐스트로 계산은 되더라도 인덱스를 못 쓴다.
- HybridNoticeSearch는 embedding_storage를 주지 않으면 첫 검색 때 카탈로그에서 열 형식을 읽어
  인스턴스에 기억한다 (repository.EMBEDDING_COLUMN_SQL, 같은 트랜잭션).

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
- 정정 반영본(원공고 없이 처음 적재한 정정공고)의 문구는 document_kind=correction,
  valid_from_version=1로 나온다. search는 domain.Citation의 하위 타입
  CorrectionAwareCitation을 돌려주고, 여기에 청크 구역(section), 인용 문서의 정정 안내 박스,
  같은 공고의 게시된 정정 이력(correction_notes)을 싣는다.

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

import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from typing import Any, Literal

from psycopg import errors as pg_errors
from psycopg.rows import dict_row

from housing_rag.domain import (
    META_REGION,
    META_SUPPLY_TYPES,
    BlockKind,
    Chunk,
    Citation,
    DocumentKind,
    Embedder,
    EvidenceQuery,
    QueryConditions,
    ScoredChunk,
)
from housing_rag.ingest.correction_notice import (
    META_SECTION,
    SECTION_AFTER,
    SECTION_BEFORE,
    SECTION_MIXED,
    CorrectionAwareCitation,
    DocumentCorrectionNote,
)
from housing_rag.store.repository import (
    EMBEDDING_COLUMN_SQL,
    LEGACY_SEARCH_TOKENS_COLUMN_SQL,
    PUBLISHED_CORRECTION_NOTES_SQL,
    TOKEN_DF_PRESENT_SQL,
    citable_section_sql,
    correction_note_from_row,
    embedding_spec_from_rows,
    vector_literal,
)
from housing_rag.store.schema import (
    DEFAULT_EMBEDDING_STORAGE,
    LEGACY_SEARCH_TOKENS_COLUMN,
    SEARCH_TOKEN_DF_TABLE,
    SEARCH_TOKEN_STATS_TABLE,
    SEARCH_TOKENS_FUNCTION,
    TS_CONFIG,
    EmbeddingStorage,
    check_storage,
    keyword_tsvector_sql,
)
from housing_rag.store.tokenize import (
    MAX_TSQUERY_TERMS,
    query_tokens,
    to_tsquery_text,
    tsquery_at_least,
)
from housing_rag.supply_types import (
    WHITESPACE_RUN_PATTERN,
    SupplyTypeMapper,
    match_evidence_labels,
)

FilterMode = Literal["pre", "post"]
RetrievalMode = Literal["hybrid", "vector", "keyword"]
IterativeScan = Literal["off", "relaxed_order", "strict_order"]
# 키워드 tsvector를 어디서 읽나. 'expression' = 본문에서 만드는 함수(식 GIN 인덱스, 현재 스키마),
# 'column' = 옛 스키마의 저장 열 search_tokens (마이그레이션 전 DB를 새 코드로 서빙할 때만).
KeywordSource = Literal["expression", "column"]
KEYWORD_SOURCES: tuple[KeywordSource, ...] = ("expression", "column")

# pgvector가 허용하는 hnsw.ef_search 상한
MAX_EF_SEARCH = 1000

# META_SUPPLY_TYPES 값의 구분자 (domain.META_SUPPLY_TYPES 설명). 이름의 앞뒤 공백은 정규화로 지운다.
SUPPLY_TYPES_SEPARATOR = "|"

_log = logging.getLogger(__name__)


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
    # 이 공고들 안에서만 찾는다 (질문이 가리킨 공고, domain.QueryConditions.notice_ids).
    # 공고를 정했으면 지역·공급 유형 조건은 쓰지 않는다: 공고가 둘보다 좁고, 추출한 지역이
    # 틀리거나 공급 유형 이름을 별칭표에서 못 찾아도(되묻기) 그 공고의 근거가 빠지지 않게 한다.
    # 공급 유형 낱말은 질의 글에 남아 있어 순위에는 그대로 반영된다.
    notice_ids: tuple[str, ...] = ()

    @property
    def scoped(self) -> bool:
        return bool(self.notice_ids)

    @classmethod
    def from_conditions(cls, conditions: QueryConditions) -> MetadataFilters:
        notice_ids = tuple(dict.fromkeys(conditions.notice_ids))
        if notice_ids:
            return cls(notice_ids=notice_ids)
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


# 정정 안내 박스의 변경전·섞인 내용 청크를 빼는 조건 (NON_CITABLE_SECTIONS).
# 키가 없는 청크(박스 밖)는 COALESCE로 ''가 되어 포함된다. 검색 토큰 문서 빈도도 같은 식을 쓴다.
SECTION_FILTER_SQL = citable_section_sql("c")

# 정정 내용 자체를 물은 질문의 박스 청크 (EvidenceQuery.correction_box): 변경전·변경후·섞인 내용.
# 안내 문구(SECTION_NOTICE)는 정정 이력 근거가 이미 싣는다. 순위가 아니라 공고·쪽·순서대로.
CORRECTION_BOX_SECTIONS = (SECTION_BEFORE, SECTION_AFTER, SECTION_MIXED)


def build_correction_box_query(
    notice_ids: Sequence[str], k: int, *, current_only: bool
) -> tuple[str, dict[str, Any]]:
    """공고들의 정정 안내 박스 청크 (게시 범위 안, 공고·쪽·id 순, 공고마다 k개까지).

    공고마다 자른다: 공고 여러 개를 한 번에 물어도 앞 공고의 박스가 k개를 다 차지하지 않는다.
    """
    if k < 1:
        raise ValueError("k는 1 이상")
    current = "AND c.valid_to_version IS NULL" if current_only else ""
    sql = f"""
SELECT ranked.*
FROM (
    SELECT {_RESULT_COLUMNS},
        row_number() OVER (PARTITION BY c.notice_id ORDER BY c.page, c.id) AS box_rank
    FROM chunks c
    {_SCOPE_JOINS}
    WHERE b.publish_seq <= sp.publish_seq
      AND c.notice_id = ANY(%(notice_ids)s::text[])
      AND c.metadata->>'{META_SECTION}' = ANY(%(sections)s::text[])
      {current}
) ranked
WHERE ranked.box_rank <= %(limit)s
ORDER BY ranked.notice_id, ranked.page, ranked.id"""
    params = {
        "notice_ids": list(dict.fromkeys(notice_ids)),
        "sections": list(CORRECTION_BOX_SECTIONS),
        "limit": k,
    }
    return sql, params


# 가구원수별 소득 금액표 청크 (EvidenceQuery.income_table). 순위 검색이 아니라 조건으로 읽는다:
# 숫자뿐인 표 청크는 낱말 많은 비고 글('※ 9인 이상 가구 소득기준')에 순위가 밀린다. 조건은 로컬
# 말뭉치 328개 공고 중 288개 공고의 금액표를 잡는 탐지식이다(표 청크, 제목의 '소득' 또는 본문의
# '월평균', 'N인' 열, 'N,NNN,NNN' 금액 3개 이상). 본문에 '도시근로자'가 없는 표도 있어 그 낱말은
# 조건에 넣지 않는다.
INCOME_TABLE_AMOUNT = r"[0-9]{1,2},[0-9]{3},[0-9]{3}"
INCOME_TABLE_HOUSEHOLD = r"[1-8]\s*인"
INCOME_TABLE_MIN_AMOUNTS = 3


def build_income_table_query(
    notice_ids: Sequence[str], k: int, *, current_only: bool
) -> tuple[str, dict[str, Any]]:
    """공고들의 가구원수별 소득 금액표 청크 (게시 범위 안, 공고·쪽·id 순, 공고마다 k개까지).

    정정 안내 박스의 변경전·섞인 내용 청크는 뺀다(SECTION_FILTER_SQL, 평소 검색과 같은 조건).
    """
    if k < 1:
        raise ValueError("k는 1 이상")
    current = "AND c.valid_to_version IS NULL" if current_only else ""
    sql = f"""
SELECT ranked.*
FROM (
    SELECT {_RESULT_COLUMNS},
        row_number() OVER (PARTITION BY c.notice_id ORDER BY c.page, c.id) AS table_rank
    FROM chunks c
    {_SCOPE_JOINS}
    WHERE b.publish_seq <= sp.publish_seq
      AND c.notice_id = ANY(%(notice_ids)s::text[])
      AND {SECTION_FILTER_SQL}
      AND c.kind = 'table'
      AND (c.heading ~ '소득' OR c.text ~ '월평균')
      AND c.text ~ %(household)s
      AND (SELECT count(*) FROM regexp_matches(c.text, %(amount)s, 'g')) >= %(min_amounts)s
      {current}
) ranked
WHERE ranked.table_rank <= %(limit)s
ORDER BY ranked.notice_id, ranked.page, ranked.id"""
    params = {
        "notice_ids": list(dict.fromkeys(notice_ids)),
        "household": INCOME_TABLE_HOUSEHOLD,
        "amount": INCOME_TABLE_AMOUNT,
        "min_amounts": INCOME_TABLE_MIN_AMOUNTS,
        "limit": k,
    }
    return sql, params


# 청약 일정 표 청크 (EvidenceQuery.schedule). 지역 공고 목록 질문에서 공고마다 주요 일정(특별공급·
# 1순위 접수일, 당첨자 발표일)을 임베딩 없이 결정적으로 고른다. 조건: 표 청크, '접수'가 있고
# '당첨자 발표' 바로 뒤(같은 칸, 40자 안)에 날짜(YYYY.MM.DD)가 있다. 공고마다 가장 앞쪽(쪽·id) 청크:
# 보통 1쪽 요약 일정 표, 없으면 본문의 '청약 및 계약 등 주요일정' 표. 로컬 말뭉치 328개 공고 중
# 256개 공고에서 찾는다(나머지는 표가 아닌 글이거나 발표일이 다른 칸에 있다: 목록 줄만 쓴다).
SCHEDULE_DATE = r"20[0-9]{2}\s*[.\-]\s*[0-9]{1,2}\s*[.\-]\s*[0-9]{1,2}"
SCHEDULE_ANNOUNCE = r"당첨자\s*발표[^|\n]{0,40}?" + SCHEDULE_DATE


def build_schedule_query(
    notice_ids: Sequence[str], k: int, *, current_only: bool
) -> tuple[str, dict[str, Any]]:
    """공고들의 청약 일정 표 청크 (게시 범위 안, 공고·쪽·id 순, 공고마다 앞쪽 k개까지).

    정정 안내 박스의 변경전·섞인 내용 청크는 뺀다(SECTION_FILTER_SQL, 소득 금액표 읽기와 같은 조건).
    """
    if k < 1:
        raise ValueError("k는 1 이상")
    current = "AND c.valid_to_version IS NULL" if current_only else ""
    sql = f"""
SELECT ranked.*
FROM (
    SELECT {_RESULT_COLUMNS},
        row_number() OVER (PARTITION BY c.notice_id ORDER BY c.page, c.id) AS schedule_rank
    FROM chunks c
    {_SCOPE_JOINS}
    WHERE b.publish_seq <= sp.publish_seq
      AND c.notice_id = ANY(%(notice_ids)s::text[])
      AND {SECTION_FILTER_SQL}
      AND c.kind = 'table'
      AND c.text ~ '접수'
      AND c.text ~ %(announce)s
      {current}
) ranked
WHERE ranked.schedule_rank <= %(limit)s
ORDER BY ranked.notice_id, ranked.page, ranked.id"""
    params = {
        "notice_ids": list(dict.fromkeys(notice_ids)),
        "announce": SCHEDULE_ANNOUNCE,
        "limit": k,
    }
    return sql, params


# 순위 검색이 아닌 읽기 (EvidenceQuery.read_kind) → 질의 만들기
READ_QUERY_BUILDERS = {
    "correction_box": build_correction_box_query,
    "income_table": build_income_table_query,
    "schedule": build_schedule_query,
}


def _filter_clauses(
    filters: MetadataFilters,
    *,
    current_only: bool,
    supply_type_mapper: SupplyTypeMapper | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """WHERE 조건 목록과 파라미터. 게시 범위 조건은 항상 들어간다."""
    clauses = ["b.publish_seq <= sp.publish_seq", SECTION_FILTER_SQL]
    params: dict[str, Any] = {}
    if current_only:
        clauses.append("c.valid_to_version IS NULL")
    if filters.notice_ids:
        clauses.append("c.notice_id = ANY(%(notice_ids)s::text[])")
        params["notice_ids"] = list(filters.notice_ids)
    if filters.region:
        clauses.append(f"c.metadata->>'{META_REGION}' LIKE %(region_prefix)s")
        params["region_prefix"] = _escape_like(filters.region) + "%"
    if filters.supply_types:
        clauses.append(SUPPLY_TYPE_FILTER_SQL)
        params.update(supply_type_filter_params(filters.supply_types, supply_type_mapper))
    return clauses, params


def per_notice_ranked_sql(rows_sql: str, order_by: str) -> str:
    """공고마다 따로 순위를 매겨 공고당 %(limit)s개까지 (공고 안 검색을 공고 여럿에 한 번에).

    rows_sql의 행을 notice_id로 나눠 order_by 순으로 번호를 매긴다(ROW_NUMBER). order_by는 id로
    끝나 동점이 없으므로, 공고 하나로 거른 질의의 'ORDER BY order_by LIMIT k'와 같은 행·같은
    순서다. 결과는 notice_id, 공고 안 순위 순 (notice_rank 열이 붙는다).
    """
    return f"""
SELECT * FROM (
    SELECT ranked_rows.*,
        row_number() OVER (PARTITION BY notice_id ORDER BY {order_by}) AS notice_rank
    FROM ({rows_sql}) ranked_rows
) per_notice
WHERE notice_rank <= %(limit)s
ORDER BY notice_id, notice_rank"""


def _check_per_notice(per_notice: bool, filters: MetadataFilters | None) -> None:
    if per_notice and (filters is None or not filters.scoped):
        raise ValueError("per_notice는 공고 안 검색(notice_ids)에서만 쓴다")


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
    storage: EmbeddingStorage = DEFAULT_EMBEDDING_STORAGE,
    per_notice: bool = False,
) -> tuple[str, dict[str, Any]]:
    """코사인 거리 ANN 질의. score = 1 - cosine_distance.

    공급 유형 필터는 supply_type_mapper(기본: 기본 별칭표)로 넓힌다. 모르는 이름은 ToolNeedsInfo.
    storage: chunks.embedding 저장 형식. 질의 벡터를 이 형식으로 캐스팅해 HNSW 인덱스를 탄다.
    per_notice: 공고 안 검색(filters.scoped)에서 공고마다 따로 k개씩 (per_notice_ranked_sql).
        공고 하나만 걸러 찾은 질의를 공고마다 돌린 것과 같은 행·같은 순서다.
    """
    _check_common(k, filter_mode, overfetch)
    _check_per_notice(per_notice, filters)
    qvec = f"%(qvec)s::{check_storage(storage)}"
    clauses, params = _filter_clauses(
        filters or MetadataFilters(),
        current_only=current_only,
        supply_type_mapper=supply_type_mapper,
    )
    params.update(qvec=vector_literal(query_embedding), limit=k)
    where = "\n      AND ".join(clauses)

    if filters is not None and filters.scoped:
        # 공고 안 검색: 공고 하나의 청크는 수백 개라 정확한 거리 계산이 싸다. HNSW 인덱스는
        # ef_search개 후보 안에서만 거르므로 좁은 필터에서는 k개를 못 채운다. MATERIALIZED로
        # 인덱스 순서 스캔을 막고(공고 ID로 거른 뒤) 거리 순으로 정렬한다. filter_mode와 무관하다.
        scan = f"""
WITH scoped AS MATERIALIZED (
    SELECT {_RESULT_COLUMNS},
        c.embedding <=> {qvec} AS distance
    FROM chunks c{_SCOPE_JOINS}
    WHERE {where}
)"""
        if per_notice:
            sql = scan + per_notice_ranked_sql(
                "SELECT *, 1 - distance AS score FROM scoped", "distance, id"
            )
        else:
            sql = f"""{scan}
SELECT *, 1 - distance AS score
FROM scoped
ORDER BY distance, id
LIMIT %(limit)s"""
    elif filter_mode == "pre":
        sql = f"""
SELECT {_RESULT_COLUMNS},
    1 - (c.embedding <=> {qvec}) AS score
FROM chunks c{_SCOPE_JOINS}
WHERE {where}
ORDER BY c.embedding <=> {qvec}
LIMIT %(limit)s"""
    else:
        params["candidate_limit"] = k * overfetch
        sql = f"""
SELECT {_RESULT_COLUMNS},
    1 - cand.distance AS score
FROM (
    SELECT id, embedding <=> {qvec} AS distance
    FROM chunks
    ORDER BY embedding <=> {qvec}
    LIMIT %(candidate_limit)s
) cand
JOIN chunks c ON c.id = cand.id{_SCOPE_JOINS}
WHERE {where}
ORDER BY cand.distance
LIMIT %(limit)s"""
    return sql, params


# ---------------------------------------------------------------------------
# 키워드 질의 고르기 (모듈 설명 '키워드 질의')
# ---------------------------------------------------------------------------

# 'scoped' = 공고 안 검색(MetadataFilters.scoped): 흔한 토큰도 버리지 않고 idf 합으로 순위
KeywordStrategy = Literal["selective", "all", "scoped"]
KEYWORD_STRATEGIES: tuple[KeywordStrategy, ...] = ("selective", "all")
RankWith = Literal["all", "selected"]


@dataclass(frozen=True)
class KeywordOptions:
    """키워드 질의 손잡이. 기본값은 세종 평가로 고른 값(eval/README.md '선택적 키워드 질의').

    strategy: 'selective' = 문서 빈도로 토큰을 고른다, 'all' = 옛 질의(모든 토큰 OR, 상한 없음).
    max_df_ratio: df / n_docs가 이 값보다 큰 토큰은 흔한 토큰이라 거르기에서 뺀다.
    common_df_floor: df가 이 값 이하인 토큰은 비율과 상관없이 흔하지 않다고 본다. 작은 색인
        (청크 수천 개 미만)에서 비율만으로 모든 토큰이 빠지는 것을 막는다. 걸리는 행이 적어 비용은
        문제가 되지 않는다.
    max_tokens: 거르기에 쓰는 토큰 수 상한 (df가 작은 순).
    min_match: 고른 토큰 중 몇 개 이상이 든 청크를 후보로 하나 (고른 토큰 수보다 크면 그 수).
    candidate_cap: ts_rank_cd를 계산할 후보 수 상한. 넘으면 고른 토큰의 idf 합(본문 부분 문자열
        일치, 싼 근사)이 큰 순으로 자른다.
    rank_with: 'all'이면 후보의 순위를 질문의 모든 토큰으로 매긴다(옛 순위 함수 그대로).
        'selected'면 고른 토큰으로만 매긴다.
    timeout_ms: 키워드 질의 한 번의 statement_timeout 상한(ms). 넘으면 키워드 갈래만 버리고
        벡터 결과로 답한다. 연결에 더 짧은 제한이 있으면 그 값을 쓴다. 0이면 걸지 않는다.
    """

    strategy: KeywordStrategy = "selective"
    max_df_ratio: float = 0.05
    common_df_floor: int = 100
    max_tokens: int = 16
    min_match: int = 2
    candidate_cap: int = 200
    rank_with: RankWith = "all"
    timeout_ms: int = 3000

    def __post_init__(self) -> None:
        if self.strategy not in KEYWORD_STRATEGIES:
            raise ValueError(f"strategy: {self.strategy!r}")
        if not 0.0 < self.max_df_ratio <= 1.0:
            raise ValueError(f"max_df_ratio는 (0, 1]: {self.max_df_ratio!r}")
        if isinstance(self.common_df_floor, bool) or not isinstance(self.common_df_floor, int):
            raise ValueError(f"common_df_floor는 정수: {self.common_df_floor!r}")
        if self.common_df_floor < 0:
            raise ValueError("common_df_floor는 0 이상")
        for name in ("max_tokens", "min_match", "candidate_cap"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name}는 1 이상 정수: {value!r}")
        if self.min_match > self.max_tokens:
            raise ValueError("min_match는 max_tokens 이하")
        if self.min_match > 1 and math.comb(self.max_tokens, self.min_match) > MAX_TSQUERY_TERMS:
            raise ValueError(
                f"max_tokens={self.max_tokens}, min_match={self.min_match}: 조합 수가 "
                f"tsquery 항 상한 {MAX_TSQUERY_TERMS}를 넘는다"
            )
        if self.rank_with not in ("all", "selected"):
            raise ValueError(f"rank_with: {self.rank_with!r}")
        if isinstance(self.timeout_ms, bool) or not isinstance(self.timeout_ms, int):
            raise ValueError(f"timeout_ms는 정수: {self.timeout_ms!r}")
        if self.timeout_ms < 0:
            raise ValueError("timeout_ms는 0 이상")


# 키워드 갈래를 건너뛴 이유
SKIP_NO_TOKENS = "no_tokens"  # 질문에서 토큰을 못 뽑음
SKIP_NO_RARE_TOKENS = "no_rare_tokens"  # 모든 토큰이 색인에 없거나 흔함
SKIP_EMPTY_INDEX = "empty_index"  # 문서 빈도를 센 청크가 0개


@dataclass(frozen=True)
class KeywordPlan:
    """키워드 질의 계획. 질문 토큰은 로그에 남기지 않는다(describe는 개수만).

    strategy: 'selective' 또는 'all'(옛 질의: 문서 빈도 표가 없거나 strategy='all').
    match_tokens: GIN으로 거를 토큰, weights: 그 idf (후보 상한 근사 순위용).
    rank_tokens: ts_rank_cd에 쓸 토큰.
    """

    strategy: KeywordStrategy
    query_tokens: tuple[str, ...]
    match_tokens: tuple[str, ...] = ()
    rank_tokens: tuple[str, ...] = ()
    weights: tuple[float, ...] = ()
    min_match: int = 1
    candidate_cap: int | None = None
    n_docs: int | None = None
    dropped_absent: int = 0
    dropped_common: int = 0
    dropped_over_limit: int = 0
    skip_reason: str | None = None
    # 'all' 질의로 돈 이유 ('strategy' = 설정, 'no_df' = 문서 빈도 표·통계 없음)
    fallback_reason: str | None = None

    @property
    def skipped(self) -> bool:
        return self.skip_reason is not None

    def describe(self) -> dict[str, Any]:
        """로그·평가 기록용 (토큰 문자열은 담지 않는다)."""
        return {
            "strategy": self.strategy,
            "query_tokens": len(self.query_tokens),
            "match_tokens": len(self.match_tokens),
            "rank_tokens": len(self.rank_tokens),
            "min_match": self.min_match,
            "candidate_cap": self.candidate_cap,
            "n_docs": self.n_docs,
            "dropped_absent": self.dropped_absent,
            "dropped_common": self.dropped_common,
            "dropped_over_limit": self.dropped_over_limit,
            "skip_reason": self.skip_reason,
            "fallback_reason": self.fallback_reason,
        }


KeywordOutcome = Literal["searched", "skipped", "timeout"]


@dataclass(frozen=True)
class KeywordReport:
    """키워드 갈래 한 번의 결과 (HybridNoticeSearch on_keyword).

    outcome: 'searched' = 실행함, 'skipped' = 고를 토큰이 없어 건너뜀(벡터만),
    'timeout' = statement_timeout 상한을 넘겨 버림(벡터만).
    """

    plan: KeywordPlan
    outcome: KeywordOutcome
    rows: int = 0
    elapsed_ms: float = 0.0


def _idf(df: int, n_docs: int) -> float:
    return math.log(1.0 + n_docs / df)


# 공고 안 키워드 순위에 쓰는 토큰 수 상한 (df가 작은 순). 질문 글 + 주제 낱말이면 보통 40개 안팎.
SCOPED_KEYWORD_MAX_TOKENS = 48


def plan_scoped_keyword_query(query_text: str, df: Mapping[str, int], n_docs: int) -> KeywordPlan:
    """공고 안 검색의 키워드 계획 (순수 함수): 색인에 있는 질문 토큰 전부를 idf 가중치로.

    전체 색인 검색('selective')은 흔한 토큰을 버리고 2개 이상 겹친 청크만 후보로 삼는다.
    공고 하나(청크 수백 개)에서는 그 거르기가 '발코니'·'분양가'처럼 질문의 핵심인 흔한 낱말을
    버려 후보가 몇 개 남지 않는다. 여기서는 토큰을 하나라도 담은 그 공고의 청크 전부에 든 토큰의
    idf 합(_proxy_sql)으로 순위를 매긴다.
    """
    tokens = tuple(query_tokens(query_text))
    if not tokens:
        return KeywordPlan("scoped", tokens, skip_reason=SKIP_NO_TOKENS)
    if n_docs <= 0:
        return KeywordPlan("scoped", tokens, n_docs=n_docs, skip_reason=SKIP_EMPTY_INDEX)
    present = sorted(
        (int(df[t]), i, t) for i, t in enumerate(dict.fromkeys(tokens)) if df.get(t, 0) > 0
    )
    kept = present[:SCOPED_KEYWORD_MAX_TOKENS]
    common = dict(
        n_docs=n_docs,
        dropped_absent=len(tokens) - len(present),
        dropped_over_limit=len(present) - len(kept),
    )
    if not kept:
        return KeywordPlan("scoped", tokens, skip_reason=SKIP_NO_RARE_TOKENS, **common)
    match = tuple(t for _, _, t in kept)
    return KeywordPlan(
        "scoped",
        tokens,
        match_tokens=match,
        rank_tokens=match,
        weights=tuple(round(_idf(d, n_docs), 6) for d, _, _ in kept),
        min_match=1,
        **common,
    )


def plan_keyword_query(
    query_text: str,
    df: Mapping[str, int] | None,
    n_docs: int | None,
    options: KeywordOptions | None = None,
) -> KeywordPlan:
    """질문 토큰과 문서 빈도로 키워드 질의를 고른다 (순수 함수).

    df가 None이면(문서 빈도 표가 없는 DB) 옛 질의('all')로 돈다. 'selective'는
    1. 색인에 없는 토큰(df 0)을 빼고, 2. 흔한 토큰(df / n_docs > max_df_ratio이고
    df > common_df_floor)을 빼고,
    3. 남은 토큰을 df가 작은 순(같으면 질문 순서)으로 max_tokens개까지 쓴다.
    남는 토큰이 없으면 skip_reason을 채운다(호출자는 키워드 갈래를 건너뛴다).
    """
    options = options or KeywordOptions()
    tokens = tuple(query_tokens(query_text))
    if not tokens:
        return KeywordPlan("all", tokens, skip_reason=SKIP_NO_TOKENS)
    if options.strategy == "all" or df is None or n_docs is None:
        return KeywordPlan(
            "all",
            tokens,
            match_tokens=tokens,
            rank_tokens=tokens,
            n_docs=n_docs,
            fallback_reason="strategy" if options.strategy == "all" else "no_df",
        )
    if n_docs <= 0:
        return KeywordPlan("selective", tokens, n_docs=n_docs, skip_reason=SKIP_EMPTY_INDEX)
    present = [(int(df[t]), i, t) for i, t in enumerate(tokens) if df.get(t, 0) > 0]
    limit = max(options.max_df_ratio * n_docs, options.common_df_floor)
    rare = sorted(item for item in present if item[0] <= limit)
    kept = rare[: options.max_tokens]
    common = dict(
        n_docs=n_docs,
        dropped_absent=len(tokens) - len(present),
        dropped_common=len(present) - len(rare),
        dropped_over_limit=len(rare) - len(kept),
    )
    if not kept:
        return KeywordPlan("selective", tokens, skip_reason=SKIP_NO_RARE_TOKENS, **common)
    match = tuple(t for _, _, t in kept)
    return KeywordPlan(
        "selective",
        tokens,
        match_tokens=match,
        rank_tokens=tokens if options.rank_with == "all" else match,
        weights=tuple(round(_idf(d, n_docs), 6) for d, _, _ in kept),
        min_match=min(options.min_match, len(match)),
        candidate_cap=options.candidate_cap,
        **common,
    )


# 문서 빈도 표가 있는지는 repository.TOKEN_DF_PRESENT_SQL (질의와 같은 search_path 해석으로,
# chunks와 같은 스키마에 있을 때만; 작업 스키마에서 public의 문서 빈도를 쓰지 않는다).
# 통계 행과 질문 토큰의 문서 빈도 (통계 행이 없으면 0행)
TOKEN_DF_LOOKUP_SQL = f"""
SELECT s.tokens_function, s.n_docs, d.token, d.df
  FROM {SEARCH_TOKEN_STATS_TABLE} s
  LEFT JOIN {SEARCH_TOKEN_DF_TABLE} d ON d.token = ANY(%(tokens)s::text[])
 WHERE s.id = 1"""


def token_df_from_rows(rows: Sequence[Any]) -> tuple[dict[str, int], int] | None:
    """TOKEN_DF_LOOKUP_SQL 결과 -> (문서 빈도, n_docs). 통계가 없거나 다른 토큰 함수로 센
    값이면 None (옛 질의로 돈다)."""
    if not rows:
        return None
    first = rows[0]
    function, n_docs = (
        (first["tokens_function"], first["n_docs"]) if isinstance(first, dict) else first[:2]
    )
    if function != SEARCH_TOKENS_FUNCTION:
        return None
    df: dict[str, int] = {}
    for row in rows:
        token, value = (row["token"], row["df"]) if isinstance(row, dict) else row[2:4]
        if token is not None:
            df[str(token)] = int(value)
    return df, int(n_docs)


# 키워드 질의 한 번에 거는 statement_timeout: 연결에 더 짧은 값(0이 아닌)이 있으면 그 값.
# 바꾸기 전 값을 돌려받아 질의 뒤에 되돌린다 (set_config(..., true)는 트랜잭션 끝까지 유지).
KEYWORD_TIMEOUT_SQL = """
SELECT prev, set_config('statement_timeout', next_ms::text, true) AS applied
  FROM (SELECT current_setting('statement_timeout') AS prev,
               CASE WHEN setting::bigint = 0 THEN %(ms)s::bigint
                    ELSE least(setting::bigint, %(ms)s::bigint) END AS next_ms
          FROM pg_settings WHERE name = 'statement_timeout') s"""
RESTORE_TIMEOUT_SQL = "SELECT set_config('statement_timeout', %(prev)s, true)"


def _tsv(alias: str | None, keyword_source: KeywordSource) -> str:
    if keyword_source == "column":
        return f"{alias}.{LEGACY_SEARCH_TOKENS_COLUMN}" if alias else LEGACY_SEARCH_TOKENS_COLUMN
    return keyword_tsvector_sql(alias)


def _proxy_doc_sql(alias: str | None) -> str:
    prefix = f"{alias}." if alias else ""
    return f"lower({prefix}heading || ' ' || {prefix}text)"


def _proxy_sql(alias: str | None, count: int, doc: str | None = None) -> str:
    """후보 상한 근사 순위: 고른 토큰이 본문(소문자)에 부분 문자열로 들어 있으면 그 idf를 더한다.

    토큰 함수보다 훨씬 싸다(정규화·tsvector 없이 strpos). 바이그램은 단어 경계를 보지 않으므로
    근사다. 파라미터: kw_tok_i, kw_w_i. doc: 소문자 본문 식(기본 _proxy_doc_sql(alias), 토큰마다
    다시 계산된다).
    """
    doc = doc or _proxy_doc_sql(alias)
    terms = [
        f"CASE WHEN strpos({doc}, %(kw_tok_{i})s) > 0 THEN %(kw_w_{i})s::float8 ELSE 0 END"
        for i in range(count)
    ]
    return "(" + " + ".join(terms) + ")"


# 후보 거르기에 필요한 게시 범위 조인 (결과 열용 문서·공고 조인은 바깥에서)
_PUBLISH_JOINS = """
    JOIN ingest_batches b ON b.batch_id = c.batch_id
    JOIN serving_pointer sp ON sp.id = 1"""


def build_keyword_query(
    query_text: str,
    *,
    k: int,
    filters: MetadataFilters | None = None,
    filter_mode: FilterMode = "pre",
    overfetch: int = 4,
    current_only: bool = True,
    supply_type_mapper: SupplyTypeMapper | None = None,
    keyword_source: KeywordSource = "expression",
    plan: KeywordPlan | None = None,
    per_notice: bool = False,
) -> tuple[str, dict[str, Any]]:
    """tsvector 키워드 질의 (ts_rank_cd 순위). 토큰이 없으면 ValueError.

    공급 유형 필터는 build_vector_query와 같다.
    keyword_source: 'expression'(기본)이면 거르기와 순위 모두 인덱스 식
    (schema.keyword_tsvector_sql)을 쓴다. 'column'은 옛 저장 열을 읽는다(마이그레이션 전 DB).
    두 경우 tsvector 값이 같으므로 결과도 같다.
    plan: plan_keyword_query의 계획. None이거나 strategy='all'이면 옛 질의(질문의 모든 토큰
    OR, 상한 없음). 'selective'면 고른 토큰으로 GIN을 거르고 후보를 candidate_cap개로 자른 뒤
    rank_tokens로 순위를 매긴다(모듈 설명 '키워드 질의'). 건너뛴 계획은 ValueError.
    per_notice: 공고마다 따로 k개씩 (build_vector_query와 같다). 'scoped' 계획에서만 쓴다.
    """
    _check_common(k, filter_mode, overfetch)
    _check_per_notice(per_notice, filters)
    if per_notice and (plan is None or plan.strategy != "scoped"):
        raise ValueError("per_notice 키워드 질의는 scoped 계획에서만 쓴다")
    if keyword_source not in KEYWORD_SOURCES:
        raise ValueError(f"keyword_source: {keyword_source!r}")
    if filters is not None and filters.scoped:
        # 공고 안 검색은 필터를 후보 고르기에 함께 건다: 'post'처럼 전체에서 후보를 먼저 자르면
        # 그 공고의 청크가 후보에 거의 남지 않는다.
        filter_mode = "pre"
    if plan is not None and plan.skipped:
        raise ValueError(f"키워드 갈래를 건너뛴 계획이다: {plan.skip_reason}")
    if plan is not None and plan.strategy == "scoped":
        if filters is None or not filters.scoped:
            raise ValueError("scoped 계획은 공고 필터(notice_ids)가 있을 때만 쓴다")
        return _scoped_keyword_query(
            plan,
            k=k,
            filters=filters,
            current_only=current_only,
            supply_type_mapper=supply_type_mapper,
            per_notice=per_notice,
        )
    if plan is None or plan.strategy == "all":
        tsquery = to_tsquery_text(query_text) if plan is None else " | ".join(plan.match_tokens)
        if not tsquery:
            raise ValueError("검색어에서 키워드 토큰을 뽑지 못했다")
        return _all_tokens_query(
            tsquery,
            k=k,
            filters=filters,
            filter_mode=filter_mode,
            overfetch=overfetch,
            current_only=current_only,
            supply_type_mapper=supply_type_mapper,
            keyword_source=keyword_source,
        )
    if not plan.match_tokens or plan.candidate_cap is None:
        raise ValueError("selective 계획에 거를 토큰·후보 상한이 없다")

    clauses, params = _filter_clauses(
        filters or MetadataFilters(),
        current_only=current_only,
        supply_type_mapper=supply_type_mapper,
    )
    params.update(
        tsquery=tsquery_at_least(plan.match_tokens, plan.min_match),
        rank_tsquery=tsquery_at_least(plan.rank_tokens or plan.match_tokens, 1),
        candidate_cap=plan.candidate_cap,
        limit=k,
    )
    for i, (token, weight) in enumerate(zip(plan.match_tokens, plan.weights, strict=True)):
        params[f"kw_tok_{i}"] = token
        params[f"kw_w_{i}"] = float(weight)
    where = "\n      AND ".join(clauses)
    match_q = f"to_tsquery('{TS_CONFIG}', %(tsquery)s)"
    rank_q = f"to_tsquery('{TS_CONFIG}', %(rank_tsquery)s)"
    count = len(plan.match_tokens)

    if filter_mode == "pre":
        sql = f"""
SELECT {_RESULT_COLUMNS},
    ts_rank_cd({_tsv("c", keyword_source)}, {rank_q}) AS score
FROM (
    SELECT c.id
    FROM chunks c{_PUBLISH_JOINS}
    WHERE {_tsv("c", keyword_source)} @@ {match_q}
      AND {where}
    ORDER BY {_proxy_sql("c", count)} DESC, c.id
    LIMIT %(candidate_cap)s
) cand
JOIN chunks c ON c.id = cand.id{_SCOPE_JOINS}
ORDER BY score DESC, c.id
LIMIT %(limit)s"""
    else:
        params["candidate_limit"] = k * overfetch
        sql = f"""
SELECT {_RESULT_COLUMNS},
    cand.rank AS score
FROM (
    SELECT r.id, ts_rank_cd({_tsv("r", keyword_source)}, {rank_q}) AS rank
    FROM (
        SELECT id, heading, text{
            f", {LEGACY_SEARCH_TOKENS_COLUMN}" if keyword_source == "column" else ""
        }
        FROM chunks
        WHERE {_tsv(None, keyword_source)} @@ {match_q}
        ORDER BY {_proxy_sql(None, count)} DESC, id
        LIMIT %(candidate_cap)s
    ) r
    ORDER BY rank DESC, r.id
    LIMIT %(candidate_limit)s
) cand
JOIN chunks c ON c.id = cand.id{_SCOPE_JOINS}
WHERE {where}
ORDER BY cand.rank DESC, c.id
LIMIT %(limit)s"""
    return sql, params


def _scoped_keyword_query(
    plan: KeywordPlan,
    *,
    k: int,
    filters: MetadataFilters,
    current_only: bool,
    supply_type_mapper: SupplyTypeMapper | None,
    per_notice: bool = False,
) -> tuple[str, dict[str, Any]]:
    """공고 안 키워드 질의: 그 공고의 현재 청크마다 든 토큰의 idf 합(부분 문자열 일치)으로 순위.

    tsvector·GIN을 쓰지 않는다. 공고 ID 필터가 청크를 수백 개로 줄이므로 strpos 몇십 번이면
    된다(공고 ID 인덱스). 점수 0(토큰이 하나도 없는 청크)은 뺀다. per_notice면 공고마다 k개씩.

    비용: 소문자 본문(lower(heading || ' ' || text))은 청크마다 한 번만 만든다(OFFSET 0 하위
    질의). 식 그대로 토큰마다 쓰면 압축 저장(TOAST)된 본문을 토큰 수만큼 풀고, 플래너가 'score > 0'
    을 안쪽으로 내려 점수를 두 번 계산했다(공고 4개·토큰 8개 로컬 160 ms). 점수는 좁은 행(id,
    공고, 점수)으로 MATERIALIZED에 한 번 매기고, 결과 열은 고른 행만 다시 읽는다. 점수 식과 더하는
    순서는 같으므로 점수·순위는 바뀌지 않는다.
    """
    if not plan.match_tokens:
        raise ValueError("scoped 계획에 토큰이 없다")
    clauses, params = _filter_clauses(
        filters, current_only=current_only, supply_type_mapper=supply_type_mapper
    )
    params["limit"] = k
    for i, (token, weight) in enumerate(zip(plan.match_tokens, plan.weights, strict=True)):
        params[f"kw_tok_{i}"] = token
        params[f"kw_w_{i}"] = float(weight)
    where = "\n      AND ".join(clauses)
    score = _proxy_sql(None, len(plan.match_tokens), doc="kw.doc")
    scored = f"""
WITH scored AS MATERIALIZED (
    SELECT c.id, c.notice_id,
        (SELECT {score}
           FROM (SELECT {_proxy_doc_sql("c")} AS doc OFFSET 0) kw) AS score
    FROM chunks c{_PUBLISH_JOINS}
    WHERE {where}
)"""
    if per_notice:
        top = per_notice_ranked_sql("SELECT * FROM scored WHERE score > 0", "score DESC, id")
        extra, order = ", top.notice_rank", "c.notice_id, top.notice_rank"
    else:
        top = "SELECT * FROM scored WHERE score > 0 ORDER BY score DESC, id LIMIT %(limit)s"
        extra, order = "", "top.score DESC, c.id"
    sql = f"""{scored}, top AS ({top})
SELECT {_RESULT_COLUMNS},
    top.score{extra}
FROM top
JOIN chunks c ON c.id = top.id{_SCOPE_JOINS}
ORDER BY {order}"""
    return sql, params


def _all_tokens_query(
    tsquery: str,
    *,
    k: int,
    filters: MetadataFilters | None,
    filter_mode: FilterMode,
    overfetch: int,
    current_only: bool,
    supply_type_mapper: SupplyTypeMapper | None,
    keyword_source: KeywordSource,
) -> tuple[str, dict[str, Any]]:
    """옛 질의: 모든 토큰 OR로 걸린 행 전부에 순위를 매긴다 (걸린 행 수에 비례하는 지연)."""
    clauses, params = _filter_clauses(
        filters or MetadataFilters(),
        current_only=current_only,
        supply_type_mapper=supply_type_mapper,
    )
    params.update(tsquery=tsquery, limit=k)
    where = "\n      AND ".join(clauses)
    ts = f"to_tsquery('{TS_CONFIG}', %(tsquery)s)"
    tsv, inner_tsv = _tsv("c", keyword_source), _tsv(None, keyword_source)

    if filter_mode == "pre":
        sql = f"""
SELECT {_RESULT_COLUMNS},
    ts_rank_cd({tsv}, {ts}) AS score
FROM chunks c{_SCOPE_JOINS}
WHERE {tsv} @@ {ts}
      AND {where}
ORDER BY score DESC, c.id
LIMIT %(limit)s"""
    else:
        params["candidate_limit"] = k * overfetch
        sql = f"""
SELECT {_RESULT_COLUMNS},
    cand.rank AS score
FROM (
    SELECT id, ts_rank_cd({inner_tsv}, {ts}) AS rank
    FROM chunks
    WHERE {inner_tsv} @@ {ts}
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


def _fuse(
    arms: Sequence[Sequence[dict[str, Any]]], k: int, rrf_k: int
) -> list[tuple[dict[str, Any], float]]:
    """갈래(벡터·키워드)마다의 행 순위를 합쳐 상위 k개 (행, 점수).

    갈래가 하나면 그 순위와 원래 점수 그대로, 둘이면 RRF(rrf_k). 같은 청크가 두 갈래에 있으면
    먼저 온 갈래(벡터)의 행을 쓴다.
    """
    rankings: list[list[str]] = []
    rows_by_id: dict[str, dict[str, Any]] = {}
    raw_scores: dict[str, float] = {}
    for rows in arms:
        ranking = []
        for row in rows:
            row_id = str(row["id"])
            ranking.append(row_id)
            rows_by_id.setdefault(row_id, row)
            raw_scores.setdefault(row_id, float(row["score"]))
        rankings.append(ranking)
    if not rankings:
        return []
    if len(rankings) == 1:
        ordered = [(row_id, raw_scores[row_id]) for row_id in rankings[0]]
    else:
        ordered = rrf_fuse(rankings, k=rrf_k)
    return [(rows_by_id[row_id], score) for row_id, score in ordered[:k]]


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
    embedding_storage: chunks.embedding 저장 형식('vector' | 'halfvec'). None이면 첫 벡터 검색
        때 카탈로그에서 읽어 기억한다(열을 못 찾으면 'vector'). 실행 중에 DB의 형식을 바꾸면
        (deploy.publish --replace --storage ...) 프로세스를 다시 띄워야 한다.
    keyword_source: 키워드 tsvector 출처('expression' | 'column', build_keyword_query). None이면
        키워드 검색 때 카탈로그를 본다: 옛 저장 열(search_tokens)이 남아 있으면(마이그레이션 전
        DB) 'column'으로 검색하고 기억하지 않는다. 열이 없으면 'expression'을 기억한다. 그래서
        새 코드를 먼저 배포하고 DB를 나중에 올려도(deploy.publish가 마이그레이션) 검색이 끊기지
        않는다.
    keyword_options: 키워드 질의 고르기 손잡이(KeywordOptions, 기본 'selective'). 문서 빈도 표가
        없는 DB(마이그레이션 전)에서는 옛 질의로 돌고, 표가 보이면 그 뒤로는 기억한다.
    공고 안 검색(conditions.notice_ids): 키워드 갈래는 plan_scoped_keyword_query(흔한 토큰도
        쓰는 idf 합), 합치기는 scoped_rrf_k(작은 값 = 각 갈래의 상위를 앞에), 인용 문구는
        scoped_quote_chars까지. 공고 하나의 청크 수백 개에서는 벡터 거리 차이가 작아(표·숫자
        청크) 키워드 상위가 RRF k=60에서 밀리는 것을 막는다 (eval: DEV 19문항 공고 안 recall@5
        8 -> 15).
    on_keyword: 키워드 갈래마다 KeywordReport를 받는 함수(평가·관측용). None이면 건너뜀·시간
        초과만 로그에 개수로 남긴다(질문 문구·토큰은 남기지 않는다).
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
        scoped_rrf_k: int = 5,
        max_quote_chars: int = 400,
        scoped_quote_chars: int = 1000,
        current_only: bool = True,
        iterative_scan: IterativeScan = "off",
        supply_type_mapper: SupplyTypeMapper | None = None,
        embedding_storage: EmbeddingStorage | None = None,
        keyword_source: KeywordSource | None = None,
        keyword_options: KeywordOptions | None = None,
        on_keyword: Callable[[KeywordReport], None] | None = None,
    ) -> None:
        if mode not in ("hybrid", "vector", "keyword"):
            raise ValueError(f"mode: {mode!r}")
        if embedding_storage is not None:
            check_storage(embedding_storage)
        if keyword_source is not None and keyword_source not in KEYWORD_SOURCES:
            raise ValueError(f"keyword_source: {keyword_source!r}")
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
        self.scoped_rrf_k = scoped_rrf_k
        self.max_quote_chars = max_quote_chars
        self.scoped_quote_chars = scoped_quote_chars
        self.current_only = current_only
        self.iterative_scan = iterative_scan
        self._supply_type_mapper = supply_type_mapper or SupplyTypeMapper()
        self.embedding_storage: EmbeddingStorage | None = embedding_storage
        self.keyword_source: KeywordSource | None = keyword_source
        self.keyword_options = keyword_options or KeywordOptions()
        self._on_keyword = on_keyword
        self._token_df_present = False  # 문서 빈도 표를 본 뒤로는 다시 확인하지 않는다

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        """인용 목록. 각 인용은 CorrectionAwareCitation(구역·정정 안내 박스·정정 이력 포함)."""
        return self.search_batch([EvidenceQuery(query, conditions, k)])[0]

    def search_batch(self, queries: Sequence[EvidenceQuery]) -> list[list[Citation]]:
        """여러 검색을 한 번에 (domain.BatchNoticeEvidenceTool): 질의 임베딩 요청 한 번(서로
        다른 질의 글을 한 요청에), DB 연결 하나·트랜잭션 하나. 결과는 queries 순서이고 각각
        search와 같다.

        per_notice 질의(공고 여럿)는 공고마다 따로 순위를 매기는 질의 한 벌(벡터·키워드 각 한 번,
        per_notice_ranked_sql)로 찾는다. 공고마다 search를 부른 것과 같은 인용·같은 순서다.
        """
        history: dict[str, tuple[DocumentCorrectionNote, ...]] = {}
        ranked = self._search_many(queries, history=history)
        # 공고 안 검색은 답할 문구가 표 뒷부분에 있는 경우가 많아(표 직렬화는 열 제목이 앞에 온다)
        # 청크 전체에 가깝게 싣는다. 청크는 최대 약 800자다.
        return [
            [
                self._to_citation(
                    row,
                    history,
                    self.scoped_quote_chars if q.conditions.notice_ids else self.max_quote_chars,
                )
                for row, _ in rows
            ]
            for q, rows in zip(queries, ranked, strict=True)
        ]

    def correction_box(self, notice_ids: Sequence[str], k: int = 12) -> list[Citation]:
        """공고들의 정정 안내 박스 청크 (EvidenceQuery.correction_box 한 건과 같다)."""
        query = EvidenceQuery("", QueryConditions(notice_ids=tuple(notice_ids)), k)
        return self.search_batch([replace(query, correction_box=True)])[0]

    def income_table(self, notice_ids: Sequence[str], k: int = 40) -> list[Citation]:
        """공고들의 가구원수별 소득 금액표 청크 (EvidenceQuery.income_table 한 건과 같다)."""
        query = EvidenceQuery("", QueryConditions(notice_ids=tuple(notice_ids)), k)
        return self.search_batch([replace(query, income_table=True)])[0]

    def schedule(self, notice_ids: Sequence[str], k: int = 1) -> list[Citation]:
        """공고들의 청약 일정 표 청크 (EvidenceQuery.schedule 한 건과 같다)."""
        query = EvidenceQuery("", QueryConditions(notice_ids=tuple(notice_ids)), k)
        return self.search_batch([replace(query, schedule=True)])[0]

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
        return self._search_many([EvidenceQuery(query, conditions, k)])[0]

    def _search_many(
        self,
        queries: Sequence[EvidenceQuery],
        *,
        history: dict[str, tuple[DocumentCorrectionNote, ...]] | None = None,
    ) -> list[list[tuple[dict[str, Any], float]]]:
        """질의마다 (행, 점수) 목록. history를 주면 결과에 든 공고의 게시된 정정 이력을 같은
        트랜잭션에서 한 번에 채운다."""
        filters = [MetadataFilters.from_conditions(q.conditions) for q in queries]
        # 모르는 공급 유형이면 임베딩·DB 호출 전에 되묻는다 (ToolNeedsInfo).
        for f in filters:
            match_evidence_labels(f.supply_types, self._supply_type_mapper)
        use_vector = self.mode in ("hybrid", "vector")
        use_keyword = self.mode in ("hybrid", "keyword")
        results: list[list[tuple[dict[str, Any], float]]] = [[] for _ in queries]

        todo = []
        # 순위 검색이 아닌 읽기 (아래 트랜잭션에서 정정 박스·소득 금액표·일정 표 청크를 읽는다)
        reads = [
            i for i, q in enumerate(queries) if q.read_kind is not None and q.conditions.notice_ids
        ]
        for i, q in enumerate(queries):
            if q.read_kind is not None:
                continue
            if not use_vector and not query_tokens(q.query):  # 키워드만인데 토큰이 없다
                self.report_keyword(
                    KeywordReport(plan_keyword_query(q.query, None, None), "skipped")
                )
            else:
                todo.append(i)
        if not todo and not reads:
            return results
        vectors: dict[str, list[float]] = {}
        if use_vector and todo:
            texts = list(dict.fromkeys(queries[i].query for i in todo))
            vectors = dict(zip(texts, self._embedder.embed(texts), strict=True))

        with (
            self._conn_factory() as conn,
            conn.transaction(),
            conn.cursor(row_factory=dict_row) as cur,
        ):
            for i in reads:
                q = queries[i]
                build = READ_QUERY_BUILDERS[q.read_kind or ""]
                cur.execute(*build(q.conditions.notice_ids, q.k, current_only=self.current_only))
                results[i] = [(row, 0.0) for row in cur.fetchall()]
            storage = self._resolve_storage(cur) if use_vector and todo else None
            plans: list[KeywordPlan | None] = [None] * len(queries)
            if use_keyword and todo:
                planned = self.plan_keywords(
                    cur, [(queries[i].query, filters[i].scoped) for i in todo]
                )
                for i, plan in zip(todo, planned, strict=True):
                    plans[i] = plan
            for i in todo:
                q = queries[i]
                plan = plans[i]
                if plan is not None and plan.skipped:
                    self.report_keyword(KeywordReport(plan, "skipped"))
                    plan = None
                results[i] = self._ranked_rows(
                    conn,
                    cur,
                    q.query,
                    filters[i],
                    q.k,
                    per_notice=q.per_notice,
                    embedding=vectors.get(q.query) if use_vector else None,
                    storage=storage,
                    plan=plan,
                )
            notice_ids = sorted({str(row["notice_id"]) for rows in results for row, _ in rows})
            if history is not None and notice_ids:
                cur.execute(PUBLISHED_CORRECTION_NOTES_SQL, {"notice_ids": notice_ids})
                grouped: dict[str, list[DocumentCorrectionNote]] = {}
                for note_row in cur.fetchall():
                    note = correction_note_from_row(note_row)
                    grouped.setdefault(note.notice_id, []).append(note)
                history.update({nid: tuple(notes) for nid, notes in grouped.items()})
        return results

    def _ranked_rows(
        self,
        conn: Any,
        cur: Any,
        query: str,
        filters: MetadataFilters,
        k: int,
        *,
        per_notice: bool,
        embedding: Sequence[float] | None,
        storage: EmbeddingStorage | None,
        plan: KeywordPlan | None,
    ) -> list[tuple[dict[str, Any], float]]:
        """검색 하나의 벡터·키워드 갈래를 돌려 RRF로 합친다 (plan=None이면 키워드 갈래 없음).

        per_notice이고 공고가 여럿이면 갈래마다 공고별 순위 질의 한 번(per_notice_ranked_sql)을
        돌리고, 공고마다 따로 합쳐 공고당 k개를 notice_ids 순서로 잇는다. 키워드 계획이
        'scoped'가 아니면(문서 빈도 표가 없는 옛 DB) 공고마다 차례로 찾는다(같은 연결·같은 벡터).
        """
        notices = filters.notice_ids
        partition = per_notice and len(notices) > 1
        if partition and plan is not None and plan.strategy != "scoped":
            return [
                hit
                for nid in notices
                for hit in self._ranked_rows(
                    conn,
                    cur,
                    query,
                    MetadataFilters(notice_ids=(nid,)),
                    k,
                    per_notice=False,
                    embedding=embedding,
                    storage=storage,
                    plan=plan,
                )
            ]
        candidate_k = max(k, self.candidate_k)
        common = dict(
            k=candidate_k,
            filters=filters,
            filter_mode=self.filter_mode,
            overfetch=self.overfetch,
            current_only=self.current_only,
            supply_type_mapper=self._supply_type_mapper,
            per_notice=partition,
        )
        arms: list[list[dict[str, Any]]] = []
        if embedding is not None:
            vector_query = build_vector_query(
                embedding, storage=storage or DEFAULT_EMBEDDING_STORAGE, **common
            )
            # SET LOCAL은 이 트랜잭션 안에서만 유효하다. 공고 안 검색은 인덱스를 쓰지 않는 정확한
            # 거리 계산(build_vector_query)이라 HNSW 설정이 필요 없다(왕복 한 번 덜).
            if not filters.scoped:
                limit = vector_candidate_limit(candidate_k, self.filter_mode, self.overfetch)
                cur.execute(ef_search_statement(effective_ef_search(self.ef_search, limit)))
                if self.iterative_scan != "off":
                    cur.execute(iterative_scan_statement(self.iterative_scan))
            cur.execute(*vector_query)
            arms.append(list(cur.fetchall()))
        if plan is not None:
            source = self.resolve_keyword_source(cur)
            keyword_query = build_keyword_query(query, keyword_source=source, plan=plan, **common)
            keyword_rows = self.run_keyword(conn, cur, *keyword_query, plan=plan)
            if keyword_rows is not None:
                arms.append(keyword_rows)
        rrf_k = self.scoped_rrf_k if filters.scoped else self.rrf_k
        if not partition:
            return _fuse(arms, k, rrf_k)
        return [
            hit
            for nid in notices
            for hit in _fuse(
                [[row for row in arm if str(row["notice_id"]) == nid] for arm in arms], k, rrf_k
            )
        ]

    def plan_keyword(self, cur: Any, query: str, *, scoped: bool = False) -> KeywordPlan:
        """키워드 질의 계획 (같은 트랜잭션의 커서로 문서 빈도를 읽는다).

        문서 빈도 표가 없거나(마이그레이션 전 DB) 통계 행이 없으면 옛 질의('all')로 돈다.
        표가 보이면 기억한다. scoped(공고 안 검색)면 plan_scoped_keyword_query.
        """
        return self.plan_keywords(cur, [(query, scoped)])[0]

    def plan_keywords(self, cur: Any, items: Sequence[tuple[str, bool]]) -> list[KeywordPlan]:
        """(질의, scoped) 여럿의 계획을 문서 빈도 조회 한 번으로 (plan_keyword 설명)."""
        options = self.keyword_options
        tokens = list(dict.fromkeys(t for query, _ in items for t in query_tokens(query)))

        def fallback() -> list[KeywordPlan]:
            return [plan_keyword_query(query, None, None, options) for query, _ in items]

        if not tokens or options.strategy == "all":
            return fallback()
        if not self._token_df_present:
            cur.execute(TOKEN_DF_PRESENT_SQL)
            row = next(iter(cur.fetchall()), None)
            present = bool(row and (row["present"] if isinstance(row, dict) else row[0]))
            if not present:
                return fallback()
            self._token_df_present = True
        cur.execute(TOKEN_DF_LOOKUP_SQL, {"tokens": tokens})
        looked_up = token_df_from_rows(cur.fetchall())
        if looked_up is None:
            return fallback()
        df, n_docs = looked_up
        plans = []
        for query, scoped in items:
            if not query_tokens(query):
                plans.append(plan_keyword_query(query, None, None, options))
            elif scoped:
                plans.append(plan_scoped_keyword_query(query, df, n_docs))
            else:
                plans.append(plan_keyword_query(query, df, n_docs, options))
        return plans

    def run_keyword(
        self, conn: Any, cur: Any, sql: str, params: dict[str, Any], *, plan: KeywordPlan
    ) -> list[dict[str, Any]] | None:
        """키워드 질의를 savepoint 안에서 statement_timeout 상한을 걸고 실행한다.

        시간을 넘기면 savepoint만 되돌리고 None (호출자는 벡터 결과로 답한다). 바깥 트랜잭션과
        앞서 실행한 벡터 결과는 그대로다. timeout_ms가 0이면 savepoint 없이 실행한다.
        결과는 on_keyword로 알린다.

        질의는 서버 prepared statement로 만들지 않는다(prepare=False). 토큰 수가 같은 질문은 SQL
        문이 같아서, psycopg가 5번째 실행부터 prepare하면 PostgreSQL이 tsquery 값을 모르는 일반
        계획(generic plan)을 고를 수 있다. 1년치에서 그 계획은 게시 배치마다 GIN을 다시 훑는
        중첩 루프(328배치 x 27 ms = 9 s)라 시간 상한에 걸린다
        (eval/results/serving-latency-1y.md). 이름 없는 문은 매번 값을 보고 계획한다.
        """
        timeout_ms = self.keyword_options.timeout_ms
        started = time.perf_counter()
        if not timeout_ms:
            cur.execute(sql, params, prepare=False)
            rows = list(cur.fetchall())
        else:
            try:
                with conn.transaction():
                    cur.execute(KEYWORD_TIMEOUT_SQL, {"ms": timeout_ms})
                    row = next(iter(cur.fetchall()), None)
                    previous = None
                    if row is not None:
                        previous = row["prev"] if isinstance(row, dict) else row[0]
                    cur.execute(sql, params, prepare=False)
                    rows = list(cur.fetchall())
                    if previous is not None:
                        cur.execute(RESTORE_TIMEOUT_SQL, {"prev": previous})
            except pg_errors.QueryCanceled:
                elapsed = (time.perf_counter() - started) * 1000
                self.report_keyword(KeywordReport(plan, "timeout", elapsed_ms=elapsed))
                return None
        elapsed = (time.perf_counter() - started) * 1000
        self.report_keyword(KeywordReport(plan, "searched", rows=len(rows), elapsed_ms=elapsed))
        return rows

    def report_keyword(self, report: KeywordReport) -> None:
        if self._on_keyword is not None:
            self._on_keyword(report)
        elif report.outcome != "searched":
            _log.info("keyword arm %s: %s", report.outcome, report.plan.describe())

    def _resolve_storage(self, cur: Any) -> EmbeddingStorage:
        """저장 형식. 카탈로그에서 찾으면 그 뒤로는 캐시한다.

        열을 못 찾으면(테이블이 아직 없는 첫 적재 전 등) 이번 회차만 기본값 'vector'를 쓰고
        캐시하지 않는다. 나중에 생긴 halfvec 테이블을 계속 vector로 캐스팅하지 않게 한다.
        """
        if self.embedding_storage is not None:
            return self.embedding_storage
        cur.execute(EMBEDDING_COLUMN_SQL)
        rows = [
            (row["typname"], row["atttypmod"]) if isinstance(row, dict) else row
            for row in cur.fetchall()
        ]
        spec = embedding_spec_from_rows(rows)
        if spec is None:
            return DEFAULT_EMBEDDING_STORAGE
        self.embedding_storage = spec.storage
        return spec.storage

    def resolve_keyword_source(self, cur: Any) -> KeywordSource:
        """키워드 tsvector 출처. 'expression'은 기억하고, 옛 열('column')은 매번 다시 본다.

        옛 DB가 검색 중에 마이그레이션되어 열이 사라져도 다음 검색부터 식으로 넘어간다.
        """
        if self.keyword_source is not None:
            return self.keyword_source
        cur.execute(LEGACY_SEARCH_TOKENS_COLUMN_SQL)
        if cur.fetchall():
            return "column"
        self.keyword_source = "expression"
        return "expression"

    def _to_citation(
        self,
        row: dict[str, Any],
        history: dict[str, tuple[DocumentCorrectionNote, ...]] | None = None,
        quote_chars: int | None = None,
    ) -> CorrectionAwareCitation:
        text = row["text"]
        limit = self.max_quote_chars if quote_chars is None else quote_chars
        if len(text) > limit:
            text = text[:limit].rstrip() + "…"
        notes = (history or {}).get(str(row["notice_id"]), ())
        document_note = next((n.note for n in notes if n.document_id == row["document_id"]), None)
        section = (row.get("metadata") or {}).get(META_SECTION)
        return CorrectionAwareCitation(
            notice_id=row["notice_id"],
            document_id=row["document_id"],
            notice_version=int(row["notice_version"]),
            page=int(row["page"]),
            item_no=row["item_no"],
            quote=text,
            end_page=_optional_int(row["end_page"]),
            valid_from_version=int(row["valid_from_version"]),
            document_kind=DocumentKind(row["document_kind"]),
            section=None if section is None else str(section),
            document_note=document_note,
            notice_history=notes,
        )
