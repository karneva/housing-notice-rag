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
- 임베딩 저장 형식(storage)도 인자다. 'vector'(float4, 기본)나 'halfvec'(float2, 절반 크기).
  HNSW 연산자 클래스는 형식에 맞춰 vector_cosine_ops / halfvec_cosine_ops를 쓴다. 실제 형식은
  chunks.embedding 열의 타입이 정하고 schema_meta('embedding_storage')에 기록한다.
  검색(store.retrieval)은 질의 벡터를 저장 형식으로 캐스팅해야 HNSW 인덱스를 탄다.

기존 DB 올리기
- 이미 만들어진 테이블에는 CREATE TABLE IF NOT EXISTS가 아무것도 하지 않는다. 그래서 처음
  스키마 이후에 더한 열은 CREATE TABLE에 넣지 않고 목록 끝의 ALTER TABLE ... IF [NOT] EXISTS
  문으로만 정의한다. 새 DB와 옛 DB가 같은 문장을 거치므로 두 경로의 스키마가 갈라지지 않는다.

키워드 검색 토큰 (저장하지 않는 tsvector)
- 예전에는 chunks.search_tokens(tsvector) 열에 store.tokenize가 만든 토큰을 저장했다. 이 열이
  행 크기의 약 45%(청크당 약 2.5 KB, GIN 제외)였다. 지금은 열을 두지 않고, 같은 tsvector를
  저장된 본문(heading + ' ' + text)에서 만드는 IMMUTABLE 함수(SEARCH_TOKENS_FUNCTION) 위에 식
  GIN 인덱스를 둔다. 검색(store.retrieval)은 같은 식(keyword_tsvector_sql)으로 거르고 순위를
  매겨야 플래너가 인덱스를 쓴다.
- 함수는 store.tokenize.tokenize와 토큰·순서가 같다(NFKC → 'İ'만 'i̇'로 → ASCII 소문자 →
  [가-힣]+|[a-z]+|[0-9]+ 단어 → 30자 이하 단어 + 3글자 이상 한글 단어의 bigram →
  to_tsvector('simple')). 통합 테스트가 파이썬 토큰과 함수 결과가 같은지 확인한다.
- 함수 본문을 바꾸면 이미 만든 인덱스가 틀린 값이 된다. 그래서 이름에 판(_v1)을 붙이고,
  repository.apply_migrations는 같은 이름의 함수 본문이 다르면 거부한다. 토큰 규칙을 바꾸려면
  새 판 함수와 새 인덱스를 만든다.
- 옛 DB: 마이그레이션이 search_tokens 열을 지운다(열에 걸린 옛 GIN 인덱스도 함께 지워진다).
  DROP COLUMN은 카탈로그만 바꾸므로 디스크 공간은 VACUUM FULL chunks(또는 deploy.publish
  --replace) 뒤에 돌아온다.
- 대가는 지연이다. 인덱스는 거르기만 하고, ts_rank_cd는 걸린 행마다 함수를 다시 계산한다
  (약 0.25~0.32 ms/행, 옛 저장 열은 약 0.04 ms/행). 지연은 걸린 행 수에 비례한다.
  - 세종 6,103청크: 범위 없는 키워드 p50 145 → 1,209 ms, 공고 범위가 있으면 15 → 97 ms.
  - 공고 문구가 비슷해서 평가 질문의 OR 질의는 청크의 중앙값 62%에 걸린다(세종과 1년치
    전국 모두). 1년치(165,307청크)에서 범위 없는 키워드·hybrid 검색은 약 102,500행 ×
    0.25~0.32 ms = p50 약 26~33초로 예측한다(옛 저장 열은 약 4초).
  - 서비스 검색에는 공고 범위 필터가 없다(지역·공급 유형만). 1년치를 원격에 게시하기 전에
    저장 용량과 지연 중 무엇을 고를지 사람이 정해야 한다(CLAUDE.md 병합 규칙 4).
  - 근거·선택지: eval/README.md '저장 줄이기',
    eval/results/storage-shrink-keyword-latency-1y.json.
  - 이 지연은 아래 '키워드 질의 고르기'로 줄였다(저장 열 없이).

키워드 질의 고르기 (검색 토큰 문서 빈도, store.retrieval '키워드 질의')
- search_token_df(token, df): 검색 토큰마다 그 토큰이 든 청크 수. search_token_stats 한 행에
  전체 청크 수(n_docs)와 토큰 함수 이름(tokens_function)을 둔다. 질의는 흔한 토큰(df/n_docs가
  큰 토큰)을 빼고 드문 토큰 몇 개로만 GIN을 거른다. 걸리는 행이 줄어 ts_rank_cd 재계산이 준다.
- 무엇을 세나: 검색이 볼 수 있는 청크만. 게시된 배치(publish_seq <= 포인터)의 현재 유효한
  버전(valid_to_version IS NULL)이고, 인용 불가 정정 박스 구역(correction_before·mixed)이 아닌
  청크다. 닫힌 옛 버전과 게시 전 배치의 청크는 세지 않는다. 토큰은 청크마다 한 번(tsvector의
  고유 lexeme)만 센다.
- 언제 바뀌나: 검색 범위가 바뀌는 곳에서만. 게시(repository.publish_batch)가 같은 트랜잭션에서
  닫히는 청크를 빼고 이 배치의 현재 청크를 더한다. 적재·재적재(upsert, begin_batch의 지우기)는
  게시 전 행만 건드리므로 df를 바꾸지 않는다. 배치는 한 번만 게시되므로 증분은 멱등이다.
  원격 게시(deploy.publish)는 바뀐 공고의 청크를 병합 전에 빼고 포인터 교체 뒤 더한다.
- 마이그레이션: 통계 행이 없거나 토큰 함수 이름이 다르면(옛 DB, 토큰 규칙의 새 판)
  repository.apply_migrations가 처음부터 다시 센다(repository.rebuild_search_token_df).
- 크기: 1년치(약 16.7만 청크)의 고유 토큰은 약 11.5만 개, 표는 약 9.8 MB다(deploy.sizing의
  추정식). 세종 6,089청크에서 처음 세는 데 2.5초가 걸렸다.
- 효과(eval/README.md '선택적 키워드 질의'): 세종 75문항에서 걸리는 행 중앙값 3,796 → 76,
  1년치 토큰으로 셈한 중앙값 103,375 → 1,663. 순위는 candidate_cap(기본 200)개까지만 매긴다.
"""

from __future__ import annotations

from typing import Literal

VECTOR_INDEX_NAME = "chunks_embedding_hnsw"
# 식 GIN 인덱스 (SEARCH_TOKENS_FUNCTION(heading, text)). 옛 이름은 저장 열에 걸린 인덱스다.
KEYWORD_INDEX_NAME = "chunks_search_tokens_expr_gin"
LEGACY_KEYWORD_INDEX_NAME = "chunks_search_tokens_gin"
LEGACY_SEARCH_TOKENS_COLUMN = "search_tokens"
DEFAULT_HNSW_M = 16
DEFAULT_HNSW_EF_CONSTRUCTION = 64

# 임베딩 저장 형식. 'vector' = float4 (차원당 4바이트), 'halfvec' = float2 (차원당 2바이트).
EmbeddingStorage = Literal["vector", "halfvec"]
EMBEDDING_STORAGES: tuple[EmbeddingStorage, ...] = ("vector", "halfvec")
DEFAULT_EMBEDDING_STORAGE: EmbeddingStorage = "vector"
# pgvector 열 차원 상한과 HNSW 인덱스 차원 상한 (형식별)
MAX_COLUMN_DIM = 16000
MAX_HNSW_DIM: dict[str, int] = {"vector": 2000, "halfvec": 4000}
# schema_meta 키
META_EMBEDDING_DIM = "embedding_dim"
META_EMBEDDING_STORAGE = "embedding_storage"
# 임베딩 공간 출처: 청크를 쓰는 쪽(적재·게시)이 repository.set_embedding_identity로 기록하고,
# 서빙(composition.check_stored_embedding)이 서빙 임베더와 비교해 다르면 거절한다.
META_EMBEDDING_PROVIDER = "embedding_provider"
META_EMBEDDING_MODEL = "embedding_model"
EMBEDDING_IDENTITY_KEYS = (
    META_EMBEDDING_PROVIDER,
    META_EMBEDDING_MODEL,
    META_EMBEDDING_DIM,
    META_EMBEDDING_STORAGE,
)
# 같은 공개 가중치 모델을 로컬(sentence-transformers)로도, OpenAI 호환 호스팅(DeepInfra·
# Cloudflare Workers AI 등)으로도 돌릴 수 있다. 이 두 공급자끼리는 모델 이름이 같으면 같은
# 벡터 공간으로 본다. 그 밖의 공급자 차이(openai ↔ local 등)는 다른 공간이다.
OPEN_WEIGHT_EMBEDDING_PROVIDERS = frozenset({"local", "openai_compatible"})
# 호스팅 업체가 모델 이름 앞에 붙이는 접두어 (Cloudflare: "@cf/baai/bge-m3")
_HOSTED_MODEL_PREFIXES = ("@cf/",)


def canonical_embedding_model(model: str) -> str:
    """비교용 모델 이름: 앞뒤 공백 제거, 소문자, 호스팅 접두어 제거.

    "BAAI/bge-m3" == "baai/bge-m3" == "@cf/baai/bge-m3".
    """
    name = model.strip().lower()
    for prefix in _HOSTED_MODEL_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix) :]
    return name


def same_embedding_space(
    stored_provider: str | None,
    stored_model: str,
    provider: str | None,
    model: str,
) -> bool:
    """두 (공급자, 모델)이 같은 임베딩 공간인지. 차원은 따로 비교한다.

    모델 이름(canonical_embedding_model)이 달라야 다른 공간이 아니다: 같은 차원이라도 모델이
    다르면 벡터 순위가 무의미하다. 공급자는 같거나 둘 다 OPEN_WEIGHT_EMBEDDING_PROVIDERS여야
    한다. 공급자를 모르면(None: 공급자를 기록하기 전의 옛 DB) 모델만 비교한다.
    """
    if canonical_embedding_model(stored_model) != canonical_embedding_model(model):
        return False
    if stored_provider is None or provider is None:
        return True
    a, b = stored_provider.strip().lower(), provider.strip().lower()
    return a == b or {a, b} <= OPEN_WEIGHT_EMBEDDING_PROVIDERS


# 검색 키워드 토큰을 tsvector로 만들 때 쓰는 텍스트 검색 설정.
# 'simple'은 형태소 분석 없이 소문자화만 한다. 한글 처리는 store.tokenize가 맡는다.
TS_CONFIG = "simple"

# 본문에서 키워드 tsvector를 만드는 함수 (모듈 설명 '키워드 검색 토큰'). 본문을 바꾸면 이름의
# 판도 올린다. 인자: (heading, text) 순서. 마이그레이션이 현재 스키마에 만든다.
SEARCH_TOKENS_FUNCTION = "chunk_search_tokens_v1"
# 플래너 비용(cpu_operator_cost 단위). 실측 약 0.25~0.32 ms/행이라 기본값(100)보다 크게 잡는다.
# 그래야 조건 평가를 행마다 하는 순차·B-tree 스캔보다 GIN 비트맵 스캔을 고른다(함수는 순위
# 계산에서 한 번만 돈다).
SEARCH_TOKENS_FUNCTION_COST = 1000

# PL/pgSQL 본문. pg_catalog 객체만 쓴다: PostgreSQL 17은 유지보수 작업(VACUUM·ANALYZE·
# REINDEX)에서 인덱스 식을 search_path = pg_catalog, pg_temp로 계산한다.
# store.tokenize와 같은 규칙 (파이썬 → SQL):
#   unicodedata.normalize('NFKC') → IS NFKC NORMALIZED이면 그대로, 아니면 normalize(..., NFKC)
#   str.lower()                   → 'İ'(U+0130)만 'i'+U+0307로 바꾼 뒤 lower(COLLATE "C")
#                                   (ASCII A-Z만 바꾼다. NFKC 뒤 글자 중 파이썬 lower가 토큰
#                                   글자[가-힣a-z0-9]를 만드는 것은 A-Z와 U+0130뿐이다)
#   [가-힣]+|[a-z]+|[0-9]+        → 토큰 아닌 글자 묶음을 공백으로, 글자 종류가 바뀌는 곳에 공백
#   단어 30자 이하만, 3글자 이상 한글 단어는 bigram을 단어 뒤에 → 공백으로 이어 to_tsvector
_SEARCH_TOKENS_BODY = r"""
DECLARE
    doc text := heading || ' ' || body;
    word text;
    n integer;
    i integer;
    tokens text[] := '{}';
BEGIN
    IF NOT doc IS NFKC NORMALIZED THEN
        doc := pg_catalog.normalize(doc, 'NFKC');
    END IF;
    IF pg_catalog.strpos(doc, pg_catalog.chr(304)) > 0 THEN
        doc := pg_catalog.replace(doc, pg_catalog.chr(304), 'i' || pg_catalog.chr(775));
    END IF;
    doc := pg_catalog.lower(doc COLLATE pg_catalog."C");
    doc := pg_catalog.regexp_replace(doc, E'[^\\uAC00-\\uD7A3a-z0-9]+', ' ', 'g');
    doc := pg_catalog.regexp_replace(
        doc,
        E'(?<=[a-z])(?=[0-9\\uAC00-\\uD7A3])|(?<=[0-9])(?=[a-z\\uAC00-\\uD7A3])'
        || E'|(?<=[\\uAC00-\\uD7A3])(?=[a-z0-9])',
        ' ', 'g');
    FOREACH word IN ARRAY pg_catalog.string_to_array(doc, ' ') LOOP
        n := pg_catalog.length(word);
        CONTINUE WHEN n = 0;
        IF n <= 30 THEN
            tokens := tokens || word;
        END IF;
        IF n >= 3 AND word ~ E'^[\\uAC00-\\uD7A3]' THEN
            FOR i IN 1 .. n - 1 LOOP
                tokens := tokens || pg_catalog.substr(word, i, 2);
            END LOOP;
        END IF;
    END LOOP;
    RETURN pg_catalog.to_tsvector(
        'pg_catalog.simple'::pg_catalog.regconfig, pg_catalog.array_to_string(tokens, ' '));
END
"""


# 검색 토큰 문서 빈도 (모듈 설명 '키워드 질의 고르기')
SEARCH_TOKEN_DF_TABLE = "search_token_df"
SEARCH_TOKEN_STATS_TABLE = "search_token_stats"


def search_token_df_statements() -> list[str]:
    """문서 빈도 표 생성문. 비어 있는 통계 행은 만들지 않는다: 행이 없으면 아직 세지 않은 것이다
    (repository.apply_migrations가 센 뒤 행을 넣는다)."""
    return [
        f"""
        CREATE TABLE IF NOT EXISTS {SEARCH_TOKEN_DF_TABLE} (
            token text PRIMARY KEY,
            df    integer NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS {SEARCH_TOKEN_STATS_TABLE} (
            id              smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            tokens_function text NOT NULL,
            n_docs          bigint NOT NULL,
            updated_at      timestamptz NOT NULL DEFAULT now()
        )
        """,
    ]


def search_tokens_function_body() -> str:
    """함수 본문(pg_proc.prosrc와 비교할 값, 앞뒤 공백 제외)."""
    return _SEARCH_TOKENS_BODY.strip()


def search_tokens_function_statement() -> str:
    """키워드 tsvector 함수 생성문 (현재 스키마). 본문이 같으면 여러 번 실행해도 안전하다."""
    return (
        f"CREATE OR REPLACE FUNCTION {SEARCH_TOKENS_FUNCTION}(heading text, body text)\n"
        "RETURNS tsvector LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE "
        f"COST {SEARCH_TOKENS_FUNCTION_COST}\n"
        f"AS $search_tokens$\n{search_tokens_function_body()}\n$search_tokens$"
    )


def keyword_tsvector_sql(alias: str | None = "c") -> str:
    """키워드 검색에 쓰는 tsvector 식. 인덱스 식과 같아야 플래너가 GIN 인덱스를 쓴다.

    alias: chunks 별칭 (None이면 열 이름만). 예: 'chunk_search_tokens_v1(c.heading, c.text)'.
    """
    if alias is not None and not alias.isidentifier():
        raise ValueError(f"별칭: {alias!r}")
    prefix = f"{alias}." if alias else ""
    return f"{SEARCH_TOKENS_FUNCTION}({prefix}heading, {prefix}text)"


def _positive_int(name: str, value: int, *, upper: int | None = None) -> int:
    """DDL에 직접 들어가는 숫자는 SQL 인젝션을 막으려고 정수인지 검사한다."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name}는 양의 정수여야 한다: {value!r}")
    if upper is not None and value > upper:
        raise ValueError(f"{name}는 {upper} 이하여야 한다: {value}")
    return value


def check_storage(storage: str) -> EmbeddingStorage:
    """저장 형식 이름 검사. DDL·SQL 캐스트에 직접 들어가므로 허용 목록만 받는다."""
    if storage not in EMBEDDING_STORAGES:
        raise ValueError(f"임베딩 저장 형식은 {EMBEDDING_STORAGES} 중 하나: {storage!r}")
    return storage  # type: ignore[return-value]


def embedding_column_type(storage: str, dim: int) -> str:
    """chunks.embedding 열 타입. 예: 'vector(1536)', 'halfvec(512)'."""
    storage = check_storage(storage)
    dim = _positive_int("dim", dim, upper=MAX_COLUMN_DIM)
    return f"{storage}({dim})"


def hnsw_opclass(storage: str) -> str:
    """저장 형식에 맞는 코사인 거리 연산자 클래스."""
    return f"{check_storage(storage)}_cosine_ops"


def hnsw_index_statement(
    m: int = DEFAULT_HNSW_M,
    ef_construction: int = DEFAULT_HNSW_EF_CONSTRUCTION,
    *,
    storage: str = DEFAULT_EMBEDDING_STORAGE,
) -> str:
    """청크 임베딩 HNSW 인덱스 생성문. 코사인 거리(<=>)를 쓴다."""
    m = _positive_int("m", m, upper=100)
    ef_construction = _positive_int("ef_construction", ef_construction, upper=1000)
    if ef_construction < 2 * m:
        # pgvector 제약: ef_construction >= 2 * m
        raise ValueError(f"ef_construction({ef_construction})은 2*m({2 * m}) 이상이어야 한다")
    return (
        f"CREATE INDEX IF NOT EXISTS {VECTOR_INDEX_NAME} ON chunks "
        f"USING hnsw (embedding {hnsw_opclass(storage)}) "
        f"WITH (m = {m}, ef_construction = {ef_construction})"
    )


def keyword_index_statement() -> str:
    """키워드 검색 식 GIN 인덱스 생성문. 대량 적재 뒤 새로 만들면 행마다 넣은 인덱스보다 작다
    (빠른 갱신 대기 목록을 거친 페이지가 남지 않는다). 함수(search_tokens_function_statement)가
    먼저 있어야 한다."""
    return (
        f"CREATE INDEX IF NOT EXISTS {KEYWORD_INDEX_NAME} ON chunks "
        f"USING gin ({keyword_tsvector_sql(None)})"
    )


def migration_statements(
    dim: int,
    *,
    storage: str = DEFAULT_EMBEDDING_STORAGE,
    hnsw_m: int = DEFAULT_HNSW_M,
    hnsw_ef_construction: int = DEFAULT_HNSW_EF_CONSTRUCTION,
    include_vector_index: bool = True,
) -> list[str]:
    """순서대로 실행할 DDL 목록. 모두 IF NOT EXISTS 등으로 여러 번 실행해도 안전하다.

    include_vector_index=False면 HNSW 인덱스를 만들지 않는다. 대량 적재는 인덱스 없이 넣고
    나중에 만드는 편이 빠르다 (deploy.publish).
    """
    column_type = embedding_column_type(storage, dim)
    if include_vector_index and dim > MAX_HNSW_DIM[storage]:
        raise ValueError(
            f"{storage} HNSW 인덱스는 {MAX_HNSW_DIM[storage]}차원까지다: {dim} "
            "(halfvec을 쓰거나 차원을 줄일 것)"
        )
    vector_index = (
        [hnsw_index_statement(hnsw_m, hnsw_ef_construction, storage=storage)]
        if include_vector_index
        else []
    )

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
            embedding          {column_type} NOT NULL,
            CONSTRAINT chunks_key_version_uniq UNIQUE (chunk_key, valid_from_version)
        )
        """,
        "CREATE INDEX IF NOT EXISTS chunks_notice_current_idx ON chunks (notice_id) "
        "WHERE valid_to_version IS NULL",
        "CREATE INDEX IF NOT EXISTS chunks_batch_idx ON chunks (batch_id)",
        # 키워드 검색: 저장 열 대신 본문에서 tsvector를 만드는 함수 위의 식 인덱스
        # (모듈 설명 '키워드 검색 토큰'). 옛 DB의 search_tokens 열은 아래에서 지운다.
        search_tokens_function_statement(),
        keyword_index_statement(),
        # 키워드 질의 고르기용 토큰 문서 빈도 (모듈 설명 '키워드 질의 고르기')
        *search_token_df_statements(),
        *vector_index,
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
        # 나중에 더한 테이블이지만 새 테이블이라 CREATE TABLE IF NOT EXISTS로 옛 DB도 올라온다.
        # 정정 안내 박스 (ingest.correction_notice.CorrectionNote). 문서 하나에 한 행.
        # 검색·카드에는 batch_id의 배치가 게시된 행만 보인다 (청크와 같은 게시 규칙).
        # entries: [{original_page_ref, title, before_text, after_text}, ...] (모르는 값은 null)
        """
        CREATE TABLE IF NOT EXISTS correction_notes (
            document_id     text PRIMARY KEY REFERENCES documents (document_id),
            notice_id       text NOT NULL REFERENCES notices (notice_id),
            batch_id        text NOT NULL REFERENCES ingest_batches (batch_id),
            correction_date date,
            reason          text,
            entries         jsonb NOT NULL DEFAULT '[]'::jsonb,
            updated_at      timestamptz NOT NULL DEFAULT now()
        )
        """,
        "CREATE INDEX IF NOT EXISTS correction_notes_notice_idx ON correction_notes (notice_id)",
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
        # 저장하던 키워드 tsvector 열 (위의 식 인덱스로 바뀜). 열에 걸린 옛 GIN 인덱스
        # (LEGACY_KEYWORD_INDEX_NAME)도 함께 지워진다. 공간은 VACUUM FULL 뒤에 돌아온다.
        f"ALTER TABLE chunks DROP COLUMN IF EXISTS {LEGACY_SEARCH_TOKENS_COLUMN}",
    ]
