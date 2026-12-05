"""상위 구분 공급 유형 표기('일반공급', '특별공급')와 근거 검색.

리뷰 차단 항목 회귀 테스트: 조건 추출기(RuleBasedExtractor)는 '일반공급 1순위'가 든 질문도
supply_types=('일반공급',)으로 옮긴다. 근거 검색이 이 상위 구분 표기를 되묻으면(ToolNeedsInfo)
근거 카드 전체가 NEEDS_INFO가 되어 인용이 사라진다. 여기서는 추출기 출력을 실제
HybridNoticeSearch(필터 생성 + PostgreSQL)에 그대로 넣어 확인한다.

기대값은 아래 ROWS의 표시와 supply_types 모듈의 표(별칭표·상위 구분표)를 보고 손으로 적었다.

알려진 한계(리뷰 비차단 항목, 미해결): 청크 쪽 상위 구분 표기. '특별공급'으로만 표시된 공통
조항은 신혼부부 질문에서 빠진다(sp). 아래 EXPECTED가 현재 동작을 고정한다.
"""

from contextlib import contextmanager, nullcontext
from datetime import date, datetime

import pytest

from housing_rag.agent.conditions import RuleBasedExtractor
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
from housing_rag.store.retrieval import SUPPLY_TYPE_FILTER_SQL, HybridNoticeSearch
from housing_rag.supply_types import WHITESPACE_RUN_PATTERN

EXTRACTOR = RuleBasedExtractor(lambda: date(2026, 12, 4))

GENERAL_QUESTIONS = [
    "세종 일반공급 1순위 청약 자격 기준 알려줘",
    "세종 일반공급 청약 자격 알려줘",
]
SPECIAL_QUESTIONS = [
    "세종 신혼부부 특별공급 소득 기준 알려줘",
]


# --- 추출기 출력 -> 필터 생성 (DB 없이) ----------------------------------------------


class _Embedder:
    dimension = 2

    def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


class _Cursor:
    def __init__(self, executed):
        self._executed = executed

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None, *, prepare=None):
        self._executed.append((sql, params))

    def fetchall(self):
        return []


class _Conn:
    def __init__(self):
        self.executed: list = []

    @contextmanager
    def transaction(self):
        yield

    def cursor(self, row_factory=None):
        return _Cursor(self.executed)


def test_extractor_still_emits_the_umbrella_label_for_first_round_question():
    # 이 테스트가 깨지면 추출기가 바뀐 것: 아래 통합 테스트의 기대값(합집합)은 그대로 성립한다.
    conditions = EXTRACTOR.extract("세종 일반공급 1순위 청약 자격 기준 알려줘")
    assert conditions.supply_types in (("일반공급",), ("일반공급 1순위",))


@pytest.mark.parametrize("question", GENERAL_QUESTIONS + SPECIAL_QUESTIONS)
def test_extracted_conditions_build_a_filter_instead_of_needs_info(question):
    conditions = EXTRACTOR.extract(question)
    assert conditions.supply_types  # 공급 유형 조건이 실제로 걸린다
    conn = _Conn()

    @contextmanager
    def factory():
        yield conn

    HybridNoticeSearch(factory, _Embedder()).search(question, conditions, k=5)
    # 검색 질의만 (키워드 statement_timeout 상한 설정문은 빼고)
    queries = [(sql, p) for sql, p in conn.executed if p is not None and "FROM chunks" in sql]
    assert queries
    for sql, params in queries:
        assert SUPPLY_TYPE_FILTER_SQL in sql
        assert params["supply_types"]


@pytest.mark.parametrize("question", GENERAL_QUESTIONS)
def test_general_supply_question_filter_covers_first_round_aliases(question):
    conn = _Conn()

    @contextmanager
    def factory():
        yield conn

    HybridNoticeSearch(factory, _Embedder()).search(question, EXTRACTOR.extract(question), k=5)
    labels = next(p for _, p in conn.executed if p is not None)["supply_types"]
    assert {"일반공급 1순위", "일반공급1순위", "1순위"} <= set(labels)
    assert "특별공급" not in labels and "신혼부부" not in labels


# --- 실제 PostgreSQL ---------------------------------------------------------------

DIM = 16
EMBEDDER = HashingEmbedder(DIM)

# 모든 청크가 같은 지역이고, k=20 > 청크 수라 벡터 후보에 필터 통과 청크가 모두 든다.
ROWS = [
    ("gen", "일반공급 청약 자격 공통 기준", "일반공급"),  # 상위 구분 표기
    ("r1", "일반공급1순위 청약 자격 기준", "일반공급1순위"),  # 1순위 별칭 (띄어쓰기 없음)
    ("r2", "2순위 청약 자격 기준", "2순위"),  # 2순위 별칭
    ("sp", "특별공급 공통 자격 기준 무주택", "특별공급"),  # 특별공급 상위 구분 표기
    ("nw", "신혼부부 특별공급 자격 기준", "신혼부부 특별공급"),
    ("fh", "생애최초 특별공급 자격 기준", "생애최초"),
    ("com", "청약 자격 공통 유의사항", None),  # 표시 없음 = 공통 조항
    ("tot", "공급 세대수 합계 자격 기준", "합계"),  # 합계 표기
    ("unk", "신혼희망 자격 기준", "신혼희망"),  # 별칭표에 없는 유형
    ("mix", "일반공급·신혼부부 자격 기준", "일반공급|신혼부부"),
]

# 손으로 적은 기대값 (요청 -> 포함되는 청크). 표시 없는 com은 항상 포함.
# - 일반공급(상위): 1·2순위 별칭 + '일반공급' → gen r1 r2 mix com
# - 일반공급 1순위: 1순위 별칭만 → r1 com
#   ('일반공급'만 표시된 gen은 빠진다: 청크 쪽 상위 구분 표기는 아직 맞추지 않는다)
# - 신혼부부: 별칭만 → nw mix com ('특별공급'만 표시된 sp는 빠진다: 같은 이유)
# - 특별공급(상위): 모든 특별공급 유형 별칭 + '특별공급' → sp nw fh mix com
# - 2순위 + 생애최초: r2 fh com
# 합계 표시(tot)·미매핑 유형(unk)은 특정 유형 요청에서 항상 빠진다.
EXPECTED = {
    ("일반공급",): {"gen", "r1", "r2", "mix", "com"},
    ("일반공급 1순위",): {"r1", "com"},
    ("신혼부부 특공",): {"nw", "mix", "com"},
    ("특별공급",): {"sp", "nw", "fh", "mix", "com"},
    ("2순위", "생애최초"): {"r2", "fh", "com"},
}


def _doc() -> SourceDocument:
    return SourceDocument(
        notice_id="N1",
        document_id="D1",
        kind=DocumentKind.ORIGINAL,
        source_url="https://example.invalid/D1.pdf",
        source_name="청약홈",
        base_date=date(2026, 3, 2),
        collected_at=datetime(2026, 3, 3, 9, 0),
        checksum="sha-D1",
        path="/snapshots/D1.pdf",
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


@pytest.fixture
def loaded(pg_conn):
    repo.apply_migrations(pg_conn, DIM)
    repo.upsert_documents(pg_conn, [_doc()])
    versions = [_version(item, text, st) for item, text, st in ROWS]
    repo.begin_batch(pg_conn, "b1")
    repo.upsert_chunk_versions(
        pg_conn, "b1", versions, EMBEDDER.embed([v.chunk.text for v in versions])
    )
    repo.mark_batch_validated(pg_conn, "b1")
    assert repo.publish_batch(pg_conn, "b1").published
    return pg_conn


def _items(conn, conditions: QueryConditions, filter_mode: str = "pre") -> set[str]:
    search = HybridNoticeSearch(
        lambda: nullcontext(conn), EMBEDDER, mode="vector", filter_mode=filter_mode
    )
    return {c.item_no for c in search.search("청약 자격 기준", conditions, k=20)}


@pytest.mark.integration
@pytest.mark.parametrize("filter_mode", ["pre", "post"])
@pytest.mark.parametrize("requested", list(EXPECTED))
def test_umbrella_requests_expand_and_specific_requests_use_aliases(loaded, filter_mode, requested):
    conditions = QueryConditions(region="세종", supply_types=requested)
    assert _items(loaded, conditions, filter_mode) == EXPECTED[requested]


@pytest.mark.integration
@pytest.mark.parametrize("requested", [("합계",), ("일반공급", "신혼희망")])
def test_total_label_or_unknown_name_still_needs_info(loaded, requested):
    with pytest.raises(ToolNeedsInfo):
        _items(loaded, QueryConditions(supply_types=requested))


@pytest.mark.integration
@pytest.mark.parametrize("question", GENERAL_QUESTIONS)
def test_extracted_general_supply_question_returns_evidence(loaded, question):
    conditions = EXTRACTOR.extract(question)
    items = _items(loaded, conditions)
    # 예전: '일반공급'을 되물어 근거 0건(NEEDS_INFO). 이제 1순위 근거와 공통 조항이 나온다.
    # 추출기가 '일반공급'을 내든 '일반공급 1순위'를 내든 그 요청의 손 계산 기대값과 같다.
    assert items == EXPECTED[tuple(conditions.supply_types)]
    assert {"r1", "com"} <= items
    assert not items & {"sp", "nw", "fh", "unk", "tot"}


@pytest.mark.integration
def test_extracted_newlywed_question_returns_its_evidence(loaded):
    conditions = EXTRACTOR.extract(SPECIAL_QUESTIONS[0])
    assert _items(loaded, conditions) == EXPECTED[("신혼부부 특공",)]


@pytest.mark.integration
def test_filter_plan_unnests_chunk_names_once_per_row(loaded):
    # 리뷰 비차단 항목: 예전 식은 names를 두 번 펼쳤다(unnest Function Scan 2개).
    sql = f"EXPLAIN SELECT count(*) FROM chunks c WHERE {SUPPLY_TYPE_FILTER_SQL}"
    params = {"supply_types": ["신혼부부"], "whitespace_run": WHITESPACE_RUN_PATTERN}
    plan = "\n".join(row[0] for row in loaded.execute(sql, params).fetchall())
    assert plan.count("Function Scan on unnest") == 1, plan
