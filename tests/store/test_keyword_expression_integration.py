"""키워드 검색 식 인덱스 통합 테스트 (저장 tsvector 열 없이 본문에서 만드는 함수 + GIN).

docker compose up -d postgres
python -m pytest tests/store/test_keyword_expression_integration.py -m integration -q

- 함수(store.schema.SEARCH_TOKENS_FUNCTION)가 파이썬 토크나이저(store.tokenize)와 같은 tsvector를
  내는가: 기본 다국어 평면의 모든 글자와 까다로운 경우(İ, 켈빈 기호, 전각, ㎡, 첫가끝 자모, 30/31자
  단어, 글자 종류 경계)를 비교한다.
- 키워드 검색이 식 GIN 인덱스를 쓰는가 (EXPLAIN).
- 옛 스키마(저장 열 search_tokens + 열 GIN)에서 마이그레이션해도 검색 결과(키·점수)가 같고,
  마이그레이션 전에도 새 코드가 옛 열로 검색하는가.
- 본문이 다른 같은 이름 함수는 덮어쓰지 않고 거부하는가.
"""

from contextlib import nullcontext
from datetime import UTC, date, datetime

import pytest

from housing_rag.domain import BlockKind, Chunk, ChunkVersion, DocumentKind, QueryConditions
from housing_rag.domain import SourceDocument as Doc
from housing_rag.store import repository as repo
from housing_rag.store import schema
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.retrieval import HybridNoticeSearch, build_keyword_query
from housing_rag.store.tokenize import to_document_text

pytestmark = pytest.mark.integration

DIM = 8
EMBEDDER = HashingEmbedder(DIM)


def _python_vs_sql_mismatches(conn, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """(heading, body)마다 함수 결과와 to_tsvector('simple', 파이썬 토큰 문자열)를 비교한다."""
    docs = [to_document_text(f"{h} {b}") for h, b in pairs]
    rows = conn.execute(
        f"""
        SELECT i
          FROM unnest(%s::text[], %s::text[], %s::text[]) WITH ORDINALITY AS u(h, b, d, i)
         WHERE {schema.SEARCH_TOKENS_FUNCTION}(h, b)::text
               IS DISTINCT FROM to_tsvector('simple', d)::text
        """,
        ([h for h, _ in pairs], [b for _, b in pairs], docs),
    ).fetchall()
    return [pairs[int(r[0]) - 1] for r in rows]


TRICKY = [
    ("", ""),
    ("", "신혼부부특별공급은 소득 기준"),
    ("1 공급 > ■ 유의사항", "청약 신청은 인터넷으로만"),
    ("İSTANBUL İ", "KELVIN K K"),  # 파이썬 lower: İ -> i + U+0307, 켈빈 기호는 NFKC에서 K
    ("ＡＢＣ１２３", "전용면적 84㎡, 59㎥, ㈜시행사, ①②③"),  # 전각·호환 글자 (NFKC)
    ("각 한글", "ᄀ ㄱ ㅏ"),  # 첫가끝 → 음절
    ("a1가b2나", "abc123가나다def"),  # 글자 종류가 바뀌는 곳에서 끊는다
    ("가" * 30, "나" * 31),  # 30자 단어는 남고 31자는 bigram만
    ("a" * 30 + " " + "b" * 31, "1" * 30 + " " + "2" * 31),  # 31자 이상 영문·숫자는 버린다
    ("가나", "가나다 가 나 다"),  # 2글자 이하는 bigram 없음
    ("\t줄바꿈\n있는\r\n제목", "  공백   여러　칸  nbsp"),
    ("Ǆ ǅ ǆ ß ẞ ﬁ", "Ⅻ ⅻ ½ ² ₂ ℡ ™"),
    ("한글English혼합", "2026.12.15(화) 10:00~17:00, 674,800,000원"),
    ("이모지 😀 확장 𠀀𪚥 한자 漢字", "가́나 é é"),
]


def test_function_matches_python_tokenizer_on_tricky_inputs(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    assert _python_vs_sql_mismatches(pg_conn, TRICKY) == []


def test_function_matches_python_tokenizer_on_every_bmp_character(pg_conn):
    """기본 다국어 평면의 모든 글자(대리 영역·NUL 제외)를 256자씩 묶어 비교한다."""
    repo.apply_migrations(pg_conn, DIM)
    chars = [chr(cp) for cp in range(1, 0x10000) if not 0xD800 <= cp <= 0xDFFF]
    pairs = []
    for start in range(0, len(chars), 256):
        block = chars[start : start + 256]
        # 글자를 붙여서도(앞뒤 글자와 상호작용), 공백으로 떼어서도 본다
        pairs.append(("".join(block[:16]), "".join(block)))
        pairs.append(("", " ".join(block)))
    assert _python_vs_sql_mismatches(pg_conn, pairs) == []


# ---------------------------------------------------------------------------


def _doc(document_id: str) -> Doc:
    return Doc(
        notice_id="N1",
        document_id=document_id,
        kind=DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=date(2026, 3, 2),
        collected_at=datetime(2026, 3, 3, tzinfo=UTC),
        checksum=f"sha-{document_id}",
        path=f"/snapshots/{document_id}.pdf",
    )


FILLER = [
    "청약 신청 일정은 인터넷 접수로만 진행합니다",
    "계약금은 분양가의 10퍼센트이며 중도금 대출이 가능합니다",
    "전매제한 기간은 당첨자 발표일로부터 1년입니다",
    "무주택 세대구성원 요건을 확인해야 합니다",
    "발코니 확장 비용은 주택형별로 다릅니다",
]


def _chunks(n: int) -> list[ChunkVersion]:
    out = []
    for i in range(n):
        text = f"{FILLER[i % len(FILLER)]} 항목 {i}"
        if i == 7:
            text = "신혼부부특별공급은 소득 기준 140퍼센트 이하인 경우에 신청할 수 있습니다"
        out.append(
            ChunkVersion(
                Chunk(
                    chunk_key=f"D1:{i}:0",
                    notice_id="N1",
                    document_id="D1",
                    page=1 + i // 20,
                    item_no=str(i),
                    kind=BlockKind.TEXT,
                    heading=f"{i}항 안내",
                    text=text,
                    content_hash=f"h{i}",
                ),
                1,
            )
        )
    return out


def _load(conn, versions: list[ChunkVersion]) -> None:
    repo.upsert_documents(conn, [_doc("D1")])
    repo.begin_batch(conn, "b1")
    repo.upsert_chunk_versions(
        conn, "b1", versions, EMBEDDER.embed([v.chunk.text for v in versions])
    )
    repo.mark_batch_validated(conn, "b1")
    assert repo.publish_batch(conn, "b1").published


def _keyword_hits(search: HybridNoticeSearch, query: str) -> list[tuple[str, float]]:
    return [
        (h.chunk.chunk_key, h.score) for h in search.search_scored(query, QueryConditions(), k=10)
    ]


def test_keyword_search_uses_expression_gin_index(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    _load(pg_conn, _chunks(400))
    pg_conn.execute("ANALYZE chunks")
    columns = {
        r[0]
        for r in pg_conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = 'chunks'::regclass "
            "AND attnum > 0 AND NOT attisdropped"
        ).fetchall()
    }
    assert schema.LEGACY_SEARCH_TOKENS_COLUMN not in columns  # tsvector를 저장하지 않는다
    assert not repo.has_legacy_search_tokens(pg_conn)

    # 드문 단어("혼부" bigram) 질의는 식 GIN 인덱스로 찾는다
    sql, params = build_keyword_query("신혼부부 특별공급", k=5)
    plan = "\n".join(r[0] for r in pg_conn.execute("EXPLAIN " + sql, params).fetchall())
    assert schema.KEYWORD_INDEX_NAME in plan, plan

    search = HybridNoticeSearch(lambda: nullcontext(pg_conn), EMBEDDER, mode="keyword")
    hits = _keyword_hits(search, "신혼부부 특별공급 소득")
    assert hits[0][0] == "D1:7:0"
    assert search.keyword_source == "expression"


def _make_legacy_shape(conn) -> None:
    """마이그레이션 전 모양: 저장 열(옛 적재 경로와 같은 값)과 열 GIN, 식 인덱스·함수 없음."""
    conn.execute(f"DROP INDEX {schema.KEYWORD_INDEX_NAME}")
    conn.execute(f"DROP FUNCTION {schema.SEARCH_TOKENS_FUNCTION}(text, text)")
    conn.execute("ALTER TABLE chunks ADD COLUMN search_tokens tsvector")
    rows = conn.execute("SELECT id, heading, text FROM chunks").fetchall()
    with conn.cursor() as cur:
        cur.executemany(
            "UPDATE chunks SET search_tokens = to_tsvector('simple', %s) WHERE id = %s",
            [(to_document_text(f"{h} {t}"), i) for i, h, t in rows],
        )
    conn.execute("ALTER TABLE chunks ALTER COLUMN search_tokens SET NOT NULL")
    conn.execute(
        f"CREATE INDEX {schema.LEGACY_KEYWORD_INDEX_NAME} ON chunks USING gin (search_tokens)"
    )


def test_legacy_stored_column_migrates_with_identical_results(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    _load(pg_conn, _chunks(60))
    _make_legacy_shape(pg_conn)
    assert repo.has_legacy_search_tokens(pg_conn)
    assert repo.has_legacy_search_tokens(pg_conn, current_schema_only=True)

    queries = ["신혼부부 특별공급 소득", "전매제한 기간", "계약금 중도금 대출", "발코니"]
    # 새 코드가 마이그레이션 전 DB를 서빙: 옛 열로 검색하고 출처를 기억하지 않는다
    search = HybridNoticeSearch(lambda: nullcontext(pg_conn), EMBEDDER, mode="keyword")
    before = {q: _keyword_hits(search, q) for q in queries}
    assert search.keyword_source is None
    assert all(before.values())

    repo.apply_migrations(pg_conn, DIM)  # 옛 열·열 인덱스를 지우고 함수·식 인덱스를 만든다
    assert not repo.has_legacy_search_tokens(pg_conn)
    index_names = {
        r[0]
        for r in pg_conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
            "AND tablename = 'chunks'"
        ).fetchall()
    }
    assert schema.KEYWORD_INDEX_NAME in index_names
    assert schema.LEGACY_KEYWORD_INDEX_NAME not in index_names

    # 같은 인스턴스가 이제 식으로 검색하고, 결과(키·점수)는 옛 열과 같다
    after = {q: _keyword_hits(search, q) for q in queries}
    assert search.keyword_source == "expression"
    assert after == before

    # 마이그레이션 뒤에도 적재가 된다 (새 행도 식 인덱스로 찾는다)
    repo.begin_batch(pg_conn, "b2")
    extra = ChunkVersion(
        Chunk("D1:x:0", "N1", "D1", 9, "x", BlockKind.TEXT, "부록", "오피스텔 추가 안내", "hx"), 1
    )
    repo.upsert_chunk_versions(pg_conn, "b2", [extra], EMBEDDER.embed([extra.chunk.text]))
    repo.mark_batch_validated(pg_conn, "b2")
    assert repo.publish_batch(pg_conn, "b2").published
    assert _keyword_hits(search, "오피스텔")[0][0] == "D1:x:0"
    repo.apply_migrations(pg_conn, DIM)  # 멱등


def test_changed_function_body_is_rejected(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    body = schema.search_tokens_function_body().replace("doc text :=", "doc text :=  ")
    pg_conn.execute(
        f"CREATE OR REPLACE FUNCTION {schema.SEARCH_TOKENS_FUNCTION}(heading text, body text) "
        f"RETURNS tsvector LANGUAGE plpgsql IMMUTABLE AS $f${body}$f$"
    )
    with pytest.raises(repo.SchemaMismatchError, match="본문"):
        repo.apply_migrations(pg_conn, DIM)
