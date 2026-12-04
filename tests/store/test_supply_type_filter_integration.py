"""공급 유형 별칭 필터 통합 테스트 (실제 PostgreSQL + pgvector).

docker compose up -d postgres
.venv\\Scripts\\python.exe -m pytest tests/store -m integration -q
"""

from contextlib import nullcontext
from datetime import date, datetime

import pytest
from psycopg.types.json import Jsonb

from housing_rag.domain import (
    META_REGION,
    META_SUPPLY_TYPES,
    BlockKind,
    Chunk,
    ChunkVersion,
    DocumentKind,
    QueryConditions,
    SourceDocument,
    ToolNeedsInfo,
)
from housing_rag.store import repository as repo
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.retrieval import CHUNK_SUPPLY_TYPE_NAMES_SQL, HybridNoticeSearch
from housing_rag.supply_types import WHITESPACE_RUN_PATTERN, normalize_name

pytestmark = pytest.mark.integration

DIM = 16
EMBEDDER = HashingEmbedder(DIM)
QUERY = "특별공급 소득 기준"


def _doc(notice_id: str, document_id: str) -> SourceDocument:
    return SourceDocument(
        notice_id=notice_id,
        document_id=document_id,
        kind=DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=date(2026, 3, 2),
        collected_at=datetime(2026, 3, 3, 9, 0),
        checksum=f"sha-{document_id}",
        path=f"/snapshots/{document_id}.pdf",
    )


def _version(item_no: str, text: str, supply_types: str | None) -> ChunkVersion:
    metadata = {META_REGION: "세종특별자치시"}
    if supply_types is not None:
        metadata[META_SUPPLY_TYPES] = supply_types
    chunk = Chunk(
        chunk_key=f"D1:{item_no}:0",
        notice_id="N1",
        document_id="D1",
        page=1,
        item_no=item_no,
        kind=BlockKind.TEXT,
        heading=f"{item_no}항",
        text=text,
        content_hash=f"hash-{item_no}",
        metadata=metadata,
    )
    return ChunkVersion(chunk, 1)


# 모든 청크가 검색어 토큰을 담아 벡터·키워드 양쪽 후보에 든다 (k=10 > 청크 수).
ROWS = [
    ("a", "신혼부부특별공급 소득 기준 (띄어쓰기 없는 표기)", "신혼부부특별공급"),
    ("b", "생애최초 특별공급 소득 기준", "생애최초 특별공급"),  # 다른 유형만
    ("c", "특별공급 공통 소득 기준", None),  # 키 없음 = 공통 조항
    ("d", "생애최초·신혼부부 특별공급 소득 기준", " 생애최초 | 신혼부부\u00a0특별공급 "),
    ("e", "특별공급 소득 기준 유의사항", " | "),  # 이름이 하나도 없음 = 공통 조항
    ("f", "신혼희망 특별공급 소득 기준", "신혼희망"),  # 별칭표에 없는 다른 유형
    ("g", "다자녀 특별공급 소득 기준", "다자녀가구\t\t특별공급"),
]


def test_fixture_rows_keep_their_unicode_whitespace():
    # 특수 공백은 이스케이프로 적었다. 편집기가 일반 공백으로 바꾸면 정규화 범위 확인이 사라진다.
    tags = {item: supply for item, _, supply in ROWS}
    assert " " in tags["d"] and " " not in tags["d"].split("|")[1].strip()
    assert "\t" in tags["g"]


@pytest.fixture
def loaded(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc("N1", "D1")])
    versions = [_version(item, text, st) for item, text, st in ROWS]
    repo.begin_batch(pg_conn, "b1")
    repo.upsert_chunk_versions(
        pg_conn, "b1", versions, EMBEDDER.embed([v.chunk.text for v in versions])
    )
    repo.mark_batch_validated(pg_conn, "b1")
    assert repo.publish_batch(pg_conn, "b1").published
    return pg_conn


def _search(conn, **kwargs) -> HybridNoticeSearch:
    return HybridNoticeSearch(lambda: nullcontext(conn), EMBEDDER, **kwargs)


@pytest.mark.parametrize("filter_mode", ["pre", "post"])
@pytest.mark.parametrize("mode", ["hybrid", "vector", "keyword"])
def test_short_alias_finds_chunk_tagged_without_space(loaded, filter_mode, mode):
    conditions = QueryConditions(region="세종", supply_types=("신혼부부 특공",))
    results = _search(loaded, filter_mode=filter_mode, mode=mode).search(QUERY, conditions, k=10)
    # a: '신혼부부특별공급' (별칭), d: NBSP가 든 '신혼부부 특별공급' (정규화 후 일치)
    # c, e: 공급 유형 표시 없는 공통 조항은 포함
    # b(생애최초만), f(신혼희망), g(다자녀가구)는 다른 유형이라 제외
    assert {c.item_no for c in results} == {"a", "c", "d", "e"}


@pytest.mark.parametrize("filter_mode", ["pre", "post"])
def test_other_type_only_chunk_is_excluded_and_its_own_type_finds_it(loaded, filter_mode):
    search = _search(loaded, filter_mode=filter_mode)
    first_home = search.search(QUERY, QueryConditions(supply_types=("생애최초 특공",)), k=10)
    assert {c.item_no for c in first_home} == {"b", "c", "d", "e"}
    multi_child = search.search(QUERY, QueryConditions(supply_types=("다자녀",)), k=10)
    assert {c.item_no for c in multi_child} == {"c", "e", "g"}


@pytest.mark.parametrize("filter_mode", ["pre", "post"])
def test_filter_in_sql_keeps_k(loaded, filter_mode):
    conditions = QueryConditions(supply_types=("신혼특공",))
    results = _search(loaded, filter_mode=filter_mode).search(QUERY, conditions, k=3)
    assert len(results) == 3
    assert {c.item_no for c in results} <= {"a", "c", "d", "e"}


@pytest.mark.parametrize("filter_mode", ["pre", "post"])
@pytest.mark.parametrize("names", [("신혼희망",), ("신혼부부", "합계")])
def test_unknown_type_raises_needs_info(loaded, filter_mode, names):
    with pytest.raises(ToolNeedsInfo) as info:
        _search(loaded, filter_mode=filter_mode).search(
            QUERY, QueryConditions(supply_types=names), k=5
        )
    assert "공고 원문 기준 유형으로 찾지 못했습니다" in info.value.user_message


@pytest.mark.parametrize(
    "value",
    [
        "신혼부부특별공급",
        " 생애최초 | 신혼부부\u00a0특별공급 ",
        "\u3000신혼부부\t\t특별공급\u3000|다자녀",
        "a||b|",
        " | ",
        "",
        "신혼부부 특별공급\r\n|\u205f청년",
        None,
    ],
)
def test_sql_name_split_matches_python_normalize_name(pg_conn, value):
    metadata = {} if value is None else {META_SUPPLY_TYPES: value}
    row = pg_conn.execute(
        f"SELECT {CHUNK_SUPPLY_TYPE_NAMES_SQL} FROM (SELECT %(m)s::jsonb AS metadata) AS c",
        {"m": Jsonb(metadata), "whitespace_run": WHITESPACE_RUN_PATTERN},
    ).fetchone()
    names = [normalize_name(part) for part in (value or "").split("|")]
    assert row[0] == [n for n in names if n]
