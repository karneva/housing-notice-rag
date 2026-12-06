"""질문한 공고 안 검색과 공고 이름 해석 통합 테스트 (실제 PostgreSQL + pgvector).

docker compose up -d postgres
.venv\\Scripts\\python.exe -m pytest tests/store/test_notice_scope_integration.py -m integration -q

자료
- N1 '가나 센터파크': 게시. 발코니 조항(a), 계약 조항(b), 정정 안내 박스 변경전 표(x)
- N2 '다라 리버뷰': 게시. 같은 낱말의 발코니 조항(c)
- N3 '마바 힐스': 문서는 적재했지만 배치를 게시하지 않음
- N4 '사아 타워': 공고 목록에만 있음
- 2026000901 '세종 자차 파크(L6블록)': 게시 (공고번호·블록 표기로 찾기)
- 2020000001 '세종 차카 빌': 공고 목록에만 있음 (공고번호)
"""

from __future__ import annotations

from collections import Counter
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime

import pytest

from housing_rag.domain import (
    MATCHED_BY_BLOCK,
    MATCHED_BY_ID,
    META_REGION,
    BlockKind,
    Chunk,
    ChunkVersion,
    DocumentKind,
    EvidenceQuery,
    NoticeReferenceStatus,
    QueryConditions,
    SourceDocument,
)
from housing_rag.ingest.correction_notice import META_SECTION
from housing_rag.store import repository as repo
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.notice_catalog import CatalogRow, PostgresNoticeResolver
from housing_rag.store.retrieval import HybridNoticeSearch, KeywordOptions

pytestmark = pytest.mark.integration

DIM = 16
EMBEDDER = HashingEmbedder(DIM)

L6_ID = "2026000901"
CATALOG = (
    CatalogRow("N1", "세종 가나 센터파크", "세종", date(2026, 11, 1)),
    CatalogRow("N2", "세종 다라 리버뷰", "세종", date(2026, 11, 2)),
    CatalogRow("N3", "세종 마바 힐스", "세종", date(2026, 11, 3)),
    CatalogRow("N4", "세종 사아 타워", "세종", date(2020, 1, 1)),
    CatalogRow(L6_ID, "세종 자차 파크(L6블록)", "세종", date(2026, 11, 4)),
    CatalogRow("2020000001", "세종 차카 빌", "세종", date(2020, 1, 2)),
)


def _doc(notice_id: str) -> SourceDocument:
    return SourceDocument(
        notice_id=notice_id,
        document_id=f"D-{notice_id}",
        kind=DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{notice_id}.pdf",
        source_name="청약홈",
        base_date=date(2026, 11, 1),
        collected_at=datetime(2026, 11, 2, 9, 0),
        checksum=f"sha-{notice_id}",
        path=f"/snapshots/{notice_id}.pdf",
    )


def _version(
    notice_id: str,
    item_no: str,
    text: str,
    *,
    valid_from: int = 1,
    valid_to: int | None = None,
    **metadata: str,
) -> ChunkVersion:
    chunk = Chunk(
        chunk_key=f"D-{notice_id}:{item_no}:0",
        notice_id=notice_id,
        document_id=f"D-{notice_id}",
        page=3,
        item_no=item_no,
        kind=BlockKind.TEXT,
        heading=f"{item_no}항",
        text=text,
        content_hash=f"hash-{notice_id}-{item_no}-{valid_from}",
        metadata={META_REGION: "세종특별자치시", **metadata},
    )
    closed_by = None if valid_to is None else f"D-{notice_id}-correction"
    return ChunkVersion(chunk, valid_from, valid_to, closed_by)


BALCONY = "상기 공급금액은 발코니 확장비용 및 추가선택품목이 포함되지 않은 가격이며 " * 3
# 전체 검색 인용 상한(400자)보다 긴 청크: 공고 안 검색은 1000자까지 싣는다
LONG_OPTION = "추가선택품목 시스템에어컨 설치 위치와 금액은 견본주택 안내를 따릅니다. " * 12


def _load(conn, batch_id: str, versions: list[ChunkVersion], *, publish: bool) -> None:
    repo.begin_batch(conn, batch_id)
    repo.upsert_chunk_versions(
        conn, batch_id, versions, EMBEDDER.embed([v.chunk.text for v in versions])
    )
    repo.mark_batch_validated(conn, batch_id)
    if publish:
        assert repo.publish_batch(conn, batch_id).published


@pytest.fixture
def loaded(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc("N1"), _doc("N2"), _doc("N3"), _doc(L6_ID)])
    _load(
        pg_conn,
        "b1",
        [
            _version("N1", "a", BALCONY),
            _version("N1", "b", "계약체결 일정 및 장소는 견본주택에서 안내합니다"),
            _version(
                "N1",
                "x",
                "발코니 확장비용 변경전 표 (정정 전 금액)",
                **{META_SECTION: "correction_before"},
            ),
            _version("N1", "o", LONG_OPTION),
            # 정정으로 대체된 옛 버전(1→2)과 지금 버전
            _version("N1", "v", "중도금 대출 이자 후불제 구버전 문구", valid_to=2),
            _version("N1", "v", "중도금 대출 이자 후불제 현재 문구", valid_from=2),
            _version("N2", "c", BALCONY),
            _version(L6_ID, "e", "계약체결 장소는 세종시 견본주택입니다"),
        ],
        publish=True,
    )
    _load(pg_conn, "b2", [_version("N3", "d", BALCONY)], publish=False)
    return pg_conn


def _resolver(conn) -> PostgresNoticeResolver:
    return PostgresNoticeResolver(lambda: nullcontext(conn), rows=CATALOG)


def test_resolver_marks_only_published_notices_as_indexed(loaded):
    resolver = _resolver(loaded)
    ref = resolver.resolve("가나 센터파크 분양가에 발코니 확장비 들어가요?")
    assert ref.status is NoticeReferenceStatus.RESOLVED and ref.notice_ids == ("N1",)
    assert "센터파크" not in ref.search_text and "발코니" in ref.search_text

    for question, notice_id in (("마바 힐스 계약 언제", "N3"), ("사아 타워 계약 언제", "N4")):
        ref = resolver.resolve(question)
        assert ref.status is NoticeReferenceStatus.NOT_INDEXED, question
        assert [c.notice_id for c in ref.candidates] == [notice_id]


@pytest.mark.parametrize("mode", ["hybrid", "vector", "keyword"])
def test_scoped_search_returns_only_that_notices_current_citable_chunks(loaded, mode):
    search = HybridNoticeSearch(lambda: nullcontext(loaded), EMBEDDER, mode=mode)
    conditions = QueryConditions(
        region="부산",  # 틀린 지역도 공고를 정했으면 쓰지 않는다
        supply_types=("별칭표에 없는 유형",),  # 되묻지 않는다
        notice_ids=("N1",),
    )
    results = search.search("발코니 확장비 포함", conditions, k=10)

    assert results and {c.notice_id for c in results} == {"N1"}
    # 정정 안내 박스의 변경전 문구는 공고 안 검색에서도 나오지 않는다
    assert "x" not in {c.item_no for c in results}
    if mode != "vector":
        assert results[0].item_no == "a"
    quote = next(c.quote for c in results if c.item_no == "a")
    assert quote.startswith("상기 공급금액은")


@pytest.mark.parametrize("mode", ["hybrid", "keyword"])
def test_scoped_search_quotes_up_to_1000_chars_and_skips_superseded_versions(loaded, mode):
    assert len(LONG_OPTION) > 400
    search = HybridNoticeSearch(lambda: nullcontext(loaded), EMBEDDER, mode=mode)
    scoped = QueryConditions(notice_ids=("N1",))

    option = search.search("추가선택품목 시스템에어컨", scoped, k=10)
    quote = next(c.quote for c in option if c.item_no == "o")
    assert 400 < len(quote) <= 1000  # 전체 검색 기본 400자보다 길게 싣는다

    loan = search.search("중도금 대출 이자 후불제 문구", scoped, k=10)
    quotes = [c.quote for c in loan if c.item_no == "v"]
    assert quotes == ["중도금 대출 이자 후불제 현재 문구"]  # 대체된 옛 버전은 나오지 않는다


def test_scoped_keyword_finds_chunks_the_selective_plan_drops(loaded):
    # 키워드 갈래만: 공고 안에서는 흔한 토큰도 idf 합으로 순위를 매긴다
    search = HybridNoticeSearch(lambda: nullcontext(loaded), EMBEDDER, mode="keyword")
    results = search.search("계약 장소", QueryConditions(notice_ids=("N1",)), k=5)
    assert [c.item_no for c in results][0] == "b"


def test_resolver_reads_notice_ids_and_block_codes_against_published_notices(loaded):
    resolver = _resolver(loaded)

    by_id = resolver.resolve(f"공고번호 {L6_ID} 계약 장소 어디예요?")
    assert by_id.notice_ids == (L6_ID,) and by_id.matched_by == MATCHED_BY_ID
    assert L6_ID not in by_id.search_text

    old = resolver.resolve("2020000001 공고 분양가")
    assert old.status is NoticeReferenceStatus.NOT_INDEXED
    assert [c.notice_id for c in old.candidates] == ["2020000001"]

    by_block = resolver.resolve("세종 L6 계약 장소")
    assert by_block.notice_ids == (L6_ID,) and by_block.matched_by == MATCHED_BY_BLOCK
    # 블록 표기만 있고 질문 지역(부산·경기)에 그 블록 공고가 없으면 정하지 않는다
    for question in ("부산 L6 분양가 얼마예요?", "경기 L6블록 계약 장소"):
        assert resolver.resolve(question).status is NoticeReferenceStatus.NONE, question


def test_unpublished_notice_has_no_scoped_results(loaded):
    search = HybridNoticeSearch(lambda: nullcontext(loaded), EMBEDDER)
    assert search.search("발코니", QueryConditions(notice_ids=("N3",)), k=5) == []


# --- 공고 여럿을 한 번에 (search_batch, per_notice) ----------------------------------


class _CountingConn:
    def __init__(self, conn) -> None:
        self.conn = conn
        self.opened = 0

    def __call__(self):
        self.opened += 1
        return nullcontext(self.conn)


class _CountingEmbedder:
    dimension = DIM

    def __init__(self) -> None:
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        return EMBEDDER.embed(texts)


SERIES = ("N1", "N2", L6_ID, "N3")  # N3은 게시하지 않은 배치뿐이라 결과가 없다


@pytest.mark.parametrize("mode", ["hybrid", "vector", "keyword"])
@pytest.mark.parametrize("per_notice_k", [1, 2, 3])
def test_per_notice_batch_equals_one_search_per_notice(loaded, mode, per_notice_k):
    conns, embedder = _CountingConn(loaded), _CountingEmbedder()
    search = HybridNoticeSearch(conns, embedder, mode=mode)
    conditions = QueryConditions(notice_ids=SERIES, household_situations=("맞벌이",))
    question = "발코니 확장비용 중도금 대출 이자 계약체결 장소 추가선택품목"
    income_query = "맞벌이 소득 산정 증빙 서류"

    general, income = search.search_batch(
        [
            EvidenceQuery(question, conditions, per_notice_k, per_notice=True),
            EvidenceQuery(income_query, conditions, 5),
        ]
    )
    assert conns.opened == 1  # 연결 하나
    assert embedder.calls == (0 if mode == "keyword" else 1)  # 임베딩 요청 한 번
    if mode != "vector":  # 키워드 갈래도 공고별 순위 질의 한 번 ('scoped' 계획)
        with loaded.cursor() as cur:
            assert search.plan_keyword(cur, question, scoped=True).strategy == "scoped"

    # 공고마다 따로 부른 옛 방식과 같은 인용·같은 순서
    one_by_one = [
        c
        for nid in SERIES
        for c in search.search(question, replace(conditions, notice_ids=(nid,)), per_notice_k)
    ]
    assert general == one_by_one
    assert income == search.search(income_query, conditions, 5)

    counts = Counter(c.notice_id for c in general)
    assert set(counts) <= {"N1", "N2", L6_ID}  # 게시하지 않은 N3은 없다
    assert counts["N1"] == per_notice_k  # 공고당 상한 (N1은 인용할 청크가 넉넉하다)
    assert all(n <= per_notice_k for n in counts.values())
    assert counts["N2"] == 1 and counts[L6_ID] == 1  # 청크가 하나뿐인 공고도 빠지지 않는다
    # 공고 순서: notice_ids 순서대로 이어 붙인다
    order = [c.notice_id for c in general]
    assert order == sorted(order, key=SERIES.index)
    # 정정 안내 박스 변경전(x)과 대체된 옛 버전 문구는 나오지 않는다
    assert "x" not in {c.item_no for c in general}
    assert all("구버전" not in c.quote for c in general + income)


def test_per_notice_batch_quotes_up_to_1000_chars_and_current_versions(loaded):
    search = HybridNoticeSearch(lambda: nullcontext(loaded), EMBEDDER)
    conditions = QueryConditions(notice_ids=("N1", "N2"))
    [option] = search.search_batch(
        [EvidenceQuery("추가선택품목 시스템에어컨", conditions, 4, per_notice=True)]
    )
    quote = next(c.quote for c in option if c.item_no == "o")
    assert 400 < len(quote) <= 1001  # 공고 안 검색 인용 상한(1000자 + 말줄임표)

    [loan] = search.search_batch(
        [EvidenceQuery("중도금 대출 이자 후불제 문구", conditions, 4, per_notice=True)]
    )
    current = [c for c in loan if c.item_no == "v"]
    assert [c.quote for c in current] == ["중도금 대출 이자 후불제 현재 문구"]
    assert current[0].valid_from_version == 2


def test_per_notice_batch_without_scoped_plan_searches_notice_by_notice(loaded):
    # 문서 빈도 표가 없는 옛 DB처럼 'all' 계획이면 같은 연결에서 공고마다 찾는다
    conns = _CountingConn(loaded)
    search = HybridNoticeSearch(conns, EMBEDDER, keyword_options=KeywordOptions(strategy="all"))
    conditions = QueryConditions(notice_ids=SERIES)
    question = "발코니 확장비용 계약체결 장소"
    [batch] = search.search_batch([EvidenceQuery(question, conditions, 2, per_notice=True)])
    assert conns.opened == 1
    one_by_one = [
        c
        for nid in SERIES
        for c in search.search(question, replace(conditions, notice_ids=(nid,)), 2)
    ]
    assert batch == one_by_one and batch


# --- 정정 안내 박스 대조 (EvidenceQuery.correction_box) ------------------------------


def test_correction_box_returns_box_chunks_with_section_and_no_embedding(loaded):
    conns, embedder = _CountingConn(loaded), _CountingEmbedder()
    search = HybridNoticeSearch(conns, embedder)
    conditions = QueryConditions(notice_ids=("N1", "N2"))

    general, box = search.search_batch(
        [
            EvidenceQuery("발코니 확장비용", conditions, 4, per_notice=True),
            EvidenceQuery("", conditions, 12, correction_box=True),
        ]
    )
    assert conns.opened == 1 and embedder.calls == 1  # 박스 읽기는 임베딩하지 않는다
    # 일반 검색에는 변경전 문구가 나오지 않고, 박스 대조에서만 섹션 표시를 달고 나온다
    assert "x" not in {c.item_no for c in general}
    assert [(c.notice_id, c.item_no) for c in box] == [("N1", "x")]
    assert getattr(box[0], "section", None) == "correction_before"
    assert search.correction_box(["N1"]) == box
    assert search.correction_box(["N2"]) == []  # 박스가 없는 공고


def test_correction_box_limit_applies_per_notice(loaded):
    """공고 여러 개를 물어도 앞 공고의 박스가 k개를 다 차지하지 않는다 (공고마다 k개)."""
    repo.upsert_documents(loaded, [_doc("N6"), _doc("N7")])
    _load(
        loaded,
        "b4",
        [
            _version("N6", "p", "변경전 표 1", **{META_SECTION: "correction_before"}),
            _version("N6", "q", "변경후 표 1", **{META_SECTION: "correction_after"}),
            _version("N7", "r", "변경후 표 2", **{META_SECTION: "correction_after"}),
        ],
        publish=True,
    )
    search = HybridNoticeSearch(lambda: nullcontext(loaded), EMBEDDER)
    box = search.correction_box(["N6", "N7"], k=1)
    assert [(c.notice_id, c.item_no) for c in box] == [("N6", "p"), ("N7", "r")]
    assert [c.item_no for c in search.correction_box(["N6", "N7"], k=2)] == ["p", "q", "r"]


def test_correction_box_skips_unpublished_batches(loaded):
    repo.upsert_documents(loaded, [_doc("N5")])
    _load(
        loaded,
        "b3",
        [_version("N5", "y", "변경후 문구", **{META_SECTION: "correction_after"})],
        publish=False,
    )
    search = HybridNoticeSearch(lambda: nullcontext(loaded), EMBEDDER)
    assert search.correction_box(["N5"]) == []


# --- 가구원수별 소득 금액표 (EvidenceQuery.income_table) -------------------------------

INCOME_ROWS = (
    "■ 소득기준\n열: 소득구분 | 비율 | 소득금액 3인 이하 | 소득금액 4인 | 소득금액 5인\n"
    "소득구분: 부부 모두 소득이 있는 경우 | 비율: 120% 이하 | 소득금액 3인 이하: ~9,040,516원 | "
    "소득금액 4인: ~10,562,642원 | 소득금액 5인: ~11,192,382원"
)


def _table(
    notice_id: str, item_no: str, text: str, page: int, kind: BlockKind = BlockKind.TABLE, **kw
) -> ChunkVersion:
    version = _version(notice_id, item_no, text, **kw)
    chunk = replace(version.chunk, kind=kind, page=page, heading="4 특별공급 > ■ 소득기준")
    return replace(version, chunk=chunk)


def test_income_table_reads_amount_tables_in_page_order_without_embedding(loaded):
    repo.upsert_documents(loaded, [_doc("N8"), _doc("N9")])
    _load(
        loaded,
        "b5",
        [
            _table("N8", "t2", INCOME_ROWS.replace("120%", "160%"), 19),
            _table("N8", "t1", INCOME_ROWS, 15),
            # 같은 금액이지만 표가 아닌 글, 'N인' 열이 없는 표, 금액이 둘뿐인 표는 아니다
            _table("N8", "x1", INCOME_ROWS, 15, BlockKind.TEXT),
            _table(
                "N8",
                "x2",
                "■ 소득기준\n열: 구분 | 금액\n가: 9,040,516 | 나: 10,562,642 | 다: 1,000,000",
                15,
            ),
            _table("N8", "x3", "■ 소득기준\n열: 3인 | 4인\n3인: 9,040,516 | 4인: 10,562,642", 15),
            # 정정 안내 박스의 변경전 표, 정정으로 닫힌 옛 버전은 읽지 않는다
            _table("N8", "x4", INCOME_ROWS, 16, **{META_SECTION: "correction_before"}),
            _table("N8", "x5", INCOME_ROWS, 17, valid_to=2),
            _table("N9", "u1", INCOME_ROWS, 11),
        ],
        publish=True,
    )
    _load(loaded, "b6", [_table("N9", "u2", INCOME_ROWS, 12)], publish=False)  # 게시 전

    conns, embedder = _CountingConn(loaded), _CountingEmbedder()
    search = HybridNoticeSearch(conns, embedder)
    conditions = QueryConditions(notice_ids=("N8", "N9"))
    [tables] = search.search_batch([EvidenceQuery("", conditions, 40, income_table=True)])
    assert embedder.calls == 0 and conns.opened == 1
    assert [(c.notice_id, c.page, c.item_no) for c in tables] == [
        ("N8", 15, "t1"),
        ("N8", 19, "t2"),
        ("N9", 11, "u1"),
    ]
    assert tables[0].quote == INCOME_ROWS  # 청크 전체 (공고 안 인용 길이)
    assert [c.item_no for c in search.income_table(["N8", "N9"], k=1)] == ["t1", "u1"]
    assert search.income_table(["N1"]) == []  # 금액표가 없는 공고
