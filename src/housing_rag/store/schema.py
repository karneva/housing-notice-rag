"""PostgreSQL + pgvector 스키마 (마이그레이션 SQL).

설계 요점
- 공고(notices)와 PDF 문서(documents)는 별개 엔터티다. 정정공고 문서는 corrects_document_id로
  원 문서를 가리킨다.
- 청크는 (chunk_key, valid_from_version)이 한 행이다. 정정공고는 바뀐 항목만 새 행을 만들고
  이전 행의 valid_to_version을 닫는다. UNIQUE 제약 덕분에 같은 배치를 다시 돌려도 중복이 없다.
- 서비스가 보는 범위는 serving_pointer 한 행이 정한다. 배치마다 게시 순번(publish_seq)을
  받고, 포인터의 publish_seq 이하 배치의 청크만 검색 대상이다. 게시는 이 포인터를 한
  트랜잭션 안에서 바꾸는 일이다.
- 임베딩 차원과 HNSW 파라미터(m, ef_construction)는 실험 대상이라 인자로 받는다.

기존 DB 올리기
- 이미 만들어진 테이블에는 CREATE TABLE IF NOT EXISTS가 아무것도 하지 않는다. 그래서 처음
  스키마 이후에 더한 열은 CREATE TABLE에 넣지 않고 목록 끝의 ALTER TABLE ... IF [NOT] EXISTS
  문으로만 정의한다. 새 DB와 옛 DB가 같은 문장을 거치므로 두 경로의 스키마가 갈라지지 않는다.
"""

from __future__ import annotations

VECTOR_INDEX_NAME = "chunks_embedding_hnsw"
DEFAULT_HNSW_M = 16
DEFAULT_HNSW_EF_CONSTRUCTION = 64

# 검색 키워드 토큰을 tsvector로 만들 때 쓰는 텍스트 검색 설정.
# 'simple'은 형태소 분석 없이 소문자화만 한다. 한글 처리는 store.tokenize가 맡는다.
TS_CONFIG = "simple"


def _positive_int(name: str, value: int, *, upper: int | None = None) -> int:
    """DDL에 직접 들어가는 숫자는 SQL 인젝션을 막으려고 정수인지 검사한다."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name}는 양의 정수여야 한다: {value!r}")
    if upper is not None and value > upper:
        raise ValueError(f"{name}는 {upper} 이하여야 한다: {value}")
    return value


def hnsw_index_statement(
    m: int = DEFAULT_HNSW_M, ef_construction: int = DEFAULT_HNSW_EF_CONSTRUCTION
) -> str:
    """청크 임베딩 HNSW 인덱스 생성문. 코사인 거리(<=>)를 쓴다."""
    m = _positive_int("m", m, upper=100)
    ef_construction = _positive_int("ef_construction", ef_construction, upper=1000)
    if ef_construction < 2 * m:
        # pgvector 제약: ef_construction >= 2 * m
        raise ValueError(f"ef_construction({ef_construction})은 2*m({2 * m}) 이상이어야 한다")
    return (
        f"CREATE INDEX IF NOT EXISTS {VECTOR_INDEX_NAME} ON chunks "
        f"USING hnsw (embedding vector_cosine_ops) "
        f"WITH (m = {m}, ef_construction = {ef_construction})"
    )


def migration_statements(
    dim: int,
    *,
    hnsw_m: int = DEFAULT_HNSW_M,
    hnsw_ef_construction: int = DEFAULT_HNSW_EF_CONSTRUCTION,
) -> list[str]:
    """순서대로 실행할 DDL 목록. 모두 IF NOT EXISTS 등으로 여러 번 실행해도 안전하다."""
    dim = _positive_int("dim", dim, upper=16000)

    return [
        "CREATE EXTENSION IF NOT EXISTS vector",
        # 스키마 메타: 임베딩 차원이 바뀌었는데 같은 테이블에 적재하는 실수를 막는다.
        """
        CREATE TABLE IF NOT EXISTS schema_meta (
            key   text PRIMARY KEY,
            value text NOT NULL
        )
        """,
        # 공고. published_version = 게시가 끝난 최신 공고 버전 (1 = 원공고)
        """
        CREATE TABLE IF NOT EXISTS notices (
            notice_id         text PRIMARY KEY,
            region            text,
            title             text,
            published_version integer,
            created_at        timestamptz NOT NULL DEFAULT now()
        )
        """,
        # 공고에 딸린 PDF 문서 (원공고·정정공고 각각 한 행)
        """
        CREATE TABLE IF NOT EXISTS documents (
            document_id          text PRIMARY KEY,
            notice_id            text NOT NULL REFERENCES notices (notice_id),
            kind                 text NOT NULL CHECK (kind IN ('original', 'correction')),
            -- 외래키를 걸지 않는다: 정정 대상 누락은 검증 단계가 보고할 일이지
            -- 적재를 실패시킬 일이 아니다.
            corrects_document_id text,
            checksum             text NOT NULL,
            base_date            date NOT NULL,
            collected_at         timestamptz NOT NULL,
            source_url           text NOT NULL,
            source_name          text NOT NULL DEFAULT '',
            path                 text NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS documents_notice_idx ON documents (notice_id)",
        # 적재 배치. loading -> validated -> published, 실패하면 failed.
        # publish_seq는 게시될 때만 부여되는 단조 증가 순번이다.
        """
        CREATE TABLE IF NOT EXISTS ingest_batches (
            batch_id     text PRIMARY KEY,
            status       text NOT NULL DEFAULT 'loading'
                         CHECK (status IN ('loading', 'validated', 'published', 'failed')),
            stats        jsonb NOT NULL DEFAULT '{}'::jsonb,
            publish_seq  bigint UNIQUE,
            created_at   timestamptz NOT NULL DEFAULT now(),
            updated_at   timestamptz NOT NULL DEFAULT now()
        )
        """,
        # 공고 버전별 상태. 'validating'이면 화면에 "새 정정공고 검증 중"을 띄운다.
        # 'failed'는 그 버전을 가져온 배치가 검증에 실패한 상태 (재실행하면 다시 validating).
        """
        CREATE TABLE IF NOT EXISTS notice_versions (
            notice_id   text NOT NULL REFERENCES notices (notice_id),
            version     integer NOT NULL CHECK (version >= 1),
            document_id text REFERENCES documents (document_id),
            batch_id    text REFERENCES ingest_batches (batch_id),
            status      text NOT NULL,
            updated_at  timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (notice_id, version)
        )
        """,
        # 상태 제약은 따로 둔다: 값 목록이 바뀌어도 기존 DB에 다시 적용되도록.
        "ALTER TABLE notice_versions DROP CONSTRAINT IF EXISTS notice_versions_status_check",
        "ALTER TABLE notice_versions ADD CONSTRAINT notice_versions_status_check "
        "CHECK (status IN ('validating', 'published', 'failed'))",
        # 청크 버전. 유효 범위: valid_from_version <= v < valid_to_version (NULL = 현재 유효)
        f"""
        CREATE TABLE IF NOT EXISTS chunks (
            id                 bigserial PRIMARY KEY,
            chunk_key          text NOT NULL,
            notice_id          text NOT NULL REFERENCES notices (notice_id),
            document_id        text NOT NULL REFERENCES documents (document_id),
            page               integer NOT NULL,
            item_no            text NOT NULL DEFAULT '',
            kind               text NOT NULL CHECK (kind IN ('text', 'table')),
            heading            text NOT NULL DEFAULT '',
            text               text NOT NULL,
            content_hash       text NOT NULL,
            metadata           jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            valid_from_version integer NOT NULL CHECK (valid_from_version >= 1),
            valid_to_version   integer CHECK (valid_to_version > valid_from_version),
            batch_id           text NOT NULL REFERENCES ingest_batches (batch_id),
            embedding          vector({dim}) NOT NULL,
            search_tokens      tsvector NOT NULL,
            CONSTRAINT chunks_key_version_uniq UNIQUE (chunk_key, valid_from_version)
        )
        """,
        "CREATE INDEX IF NOT EXISTS chunks_notice_current_idx ON chunks (notice_id) "
        "WHERE valid_to_version IS NULL",
        "CREATE INDEX IF NOT EXISTS chunks_batch_idx ON chunks (batch_id)",
        "CREATE INDEX IF NOT EXISTS chunks_search_tokens_gin ON chunks USING gin (search_tokens)",
        hnsw_index_statement(hnsw_m, hnsw_ef_construction),
        # 정정공고로 닫을 청크 버전을 배치 단위로 모아 두었다가 게시할 때 한꺼번에 반영한다.
        # 검증 전에 이전 버전을 닫아 버리면 검색에서 사라지기 때문이다.
        """
        CREATE TABLE IF NOT EXISTS chunk_closures (
            batch_id           text NOT NULL REFERENCES ingest_batches (batch_id),
            chunk_key          text NOT NULL,
            valid_from_version integer NOT NULL,
            valid_to_version   integer NOT NULL,
            PRIMARY KEY (batch_id, chunk_key, valid_from_version)
        )
        """,
        # 서비스가 보는 게시본을 가리키는 단일 행 포인터
        """
        CREATE TABLE IF NOT EXISTS serving_pointer (
            id           smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            batch_id     text REFERENCES ingest_batches (batch_id),
            publish_seq  bigint,
            published_at timestamptz
        )
        """,
        "INSERT INTO serving_pointer (id) VALUES (1) ON CONFLICT (id) DO NOTHING",
        # 경쟁률: domain.CompetitionRecord 한 줄 = 한 행 (API 원값 그대로).
        # 열은 analytics.competition_sql.COMPETITION_RECORDS_COLUMNS와 정확히 같아야 한다
        # (통합 테스트가 확인). 키는 UNIQUE 제약이 맡는다: 네 열 모두 NOT NULL이다.
        """
        CREATE TABLE IF NOT EXISTS competition_records (
            notice_id        text NOT NULL,
            region           text NOT NULL,
            notice_date      date NOT NULL,
            supply_type      text NOT NULL,
            housing_type     text NOT NULL,
            supply_count     integer,
            applicant_count  integer,
            aggregation_unit text NOT NULL DEFAULT 'housing_type',
            CONSTRAINT competition_records_uniq
                UNIQUE (notice_id, supply_type, housing_type, aggregation_unit)
        )
        """,
        "CREATE INDEX IF NOT EXISTS competition_records_region_idx "
        "ON competition_records (region, supply_type, notice_date)",
        # 지역 지표: 인구·가구 규모, 인구 이동, 통근 접근성 등 (유사 지역 선정용).
        # 세로형(지표 한 개 = 한 행). indicator는 domain.RegionStats의 지표 필드 이름이다.
        """
        CREATE TABLE IF NOT EXISTS region_stats (
            region    text NOT NULL,
            indicator text NOT NULL,
            value     double precision NOT NULL,
            ref_date  date NOT NULL,
            PRIMARY KEY (region, indicator, ref_date)
        )
        """,
        # ---- 이후에 더한 열 (옛 DB도 같은 문장으로 올라온다) -------------------------
        # 여러 페이지에 걸친 청크의 마지막 페이지 (domain.Chunk.end_page). NULL = 한 페이지
        "ALTER TABLE chunks ADD COLUMN IF NOT EXISTS end_page integer CHECK (end_page >= page)",
        # 이 버전을 닫은 정정공고 문서 (domain.ChunkVersion.closed_by_document_id).
        # 닫히지 않은 버전에는 값이 있을 수 없다. 외래키는 corrects_document_id와 같은
        # 이유로 걸지 않는다.
        "ALTER TABLE chunks ADD COLUMN IF NOT EXISTS closed_by_document_id text "
        "CHECK (closed_by_document_id IS NULL OR valid_to_version IS NOT NULL)",
        "ALTER TABLE chunk_closures ADD COLUMN IF NOT EXISTS closed_by_document_id text",
        # 닫기 예약의 종류. 'replace' = 정정본(새 버전 청크)으로 교체, 'delete' = 항목 삭제.
        # 게시할 때 'replace'는 같은 공고의 새 버전 청크가 있어야 하고, 'delete'는 같은 항목의
        # 새 버전 청크가 없어야 한다 (repository.publish_batch). 옛 DB의 예약 행은 기본값
        # 'replace'로 채워져 예전과 같은 엄격한 검사를 받는다.
        "ALTER TABLE chunk_closures ADD COLUMN IF NOT EXISTS closure_kind text "
        "NOT NULL DEFAULT 'replace'",
        # 값 제약은 따로 둔다: 값 목록이 바뀌어도 기존 DB에 다시 적용되도록.
        "ALTER TABLE chunk_closures DROP CONSTRAINT IF EXISTS chunk_closures_closure_kind_check",
        "ALTER TABLE chunk_closures ADD CONSTRAINT chunk_closures_closure_kind_check "
        "CHECK (closure_kind IN ('replace', 'delete'))",
        # 배치의 데이터 기준일. 정의는 repository.published_data_as_of 참고
        "ALTER TABLE ingest_batches ADD COLUMN IF NOT EXISTS data_as_of date",
        # 예전 스키마의 대리키. analytics가 기대하는 열 목록에 없고 참조하는 곳도 없다.
        "ALTER TABLE competition_records DROP COLUMN IF EXISTS id",
    ]
