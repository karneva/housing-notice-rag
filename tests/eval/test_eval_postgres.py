"""PostgreSQL 검색 경로 통합 테스트: 현재 적재 경로로 작은 말뭉치를 올리고 평가를 돌린다.

실행: docker compose up -d 후 pytest -m integration tests/eval
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from housing_rag.domain import BlockKind, DocumentKind, ParsedBlock, SourceDocument
from housing_rag.eval.corpus import ManifestDocument
from housing_rag.eval.dataset import EvalItem, Span
from housing_rag.eval.metrics import aggregate
from housing_rag.eval.retrievers import (
    CorpusAware,
    PostgresRetriever,
    SearchFilters,
    create_temp_schema,
    drop_schema,
    load_corpus_into_postgres,
)
from housing_rag.eval.runner import RunConfig, run_items

pytestmark = pytest.mark.integration

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"
KST = timezone(timedelta(hours=9))
N1, N2, N3 = "2026900001", "2026900002", "2026900003"
D1, D2, D3 = (f"applyhome-{n}-1-1" for n in (N1, N2, N3))

PRICE_1 = "주택형 84A 분양가 674,800,000원, 계약금 10% 납부"
PRICE_2 = "주택형 84A 분양가 512,300,000원, 계약금 5% 납부"


@pytest.fixture
def pg_conn() -> Iterator[Any]:
    psycopg = pytest.importorskip("psycopg")
    url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL 연결 실패 ({exc.__class__.__name__}): docker compose up -d")
    schema = create_temp_schema(conn, prefix="test_eval")
    try:
        yield conn
    finally:
        drop_schema(conn, schema)
        conn.close()


def doc(notice: str, document_id: str) -> ManifestDocument:
    source = SourceDocument(
        notice_id=notice,
        document_id=document_id,
        kind=DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=date(2026, 11, 2),
        collected_at=datetime(2026, 11, 2, 9, 0, tzinfo=KST),
        checksum=f"sha-{document_id}",
        path=f"/snapshots/{document_id}.pdf",
    )
    return ManifestDocument(source, Path(source.path), "세종특별자치시", document_id)


def text(document_id: str, page: int, item_no: str, heading: str, body: str) -> ParsedBlock:
    return ParsedBlock(document_id, page, BlockKind.TEXT, item_no, heading, body)


DOCUMENTS = [doc(N1, D1), doc(N2, D2), doc(N3, D3)]
BLOCKS = {
    D1: [
        text(D1, 2, "Ⅱ-1", "공급금액", PRICE_1),
        text(D1, 3, "Ⅲ-1", "신청자격", "세종특별자치시 1년 이상 계속 거주자 우선공급"),
        text(D1, 4, "Ⅳ-1", "일정", "당첨자 발표 2026.12.15 청약홈 게시"),
    ],
    D2: [
        text(D2, 2, "Ⅱ-1", "공급금액", PRICE_2),
        text(D2, 3, "Ⅲ-1", "신청자격", "해당지역 6개월 이상 거주자 우선공급"),
    ],
    # 표 3개가 모두 비었다(표 추출 실패): 게시 전 검증이 empty_table로 막는다
    # (ingest.validation: 빈 표 하나는 경고, EMPTY_TABLE_MIN_TABLES개 이상 모두 비면 이슈)
    D3: [
        text(D3, 1, "Ⅰ-1", "개요", "주택형 59A 분양가 401,000,000원"),
        *(ParsedBlock(D3, 1, BlockKind.TABLE, f"Ⅰ-{n}", "장식 표", "") for n in (2, 3, 4)),
    ],
}

ITEMS = [
    EvalItem("p1", "84A 분양가 얼마예요?", "price", (N1,), (Span(D1, 2, PRICE_1),)),
    EvalItem("p2", "84A 분양가 얼마예요?", "price", (N2,), (Span(D2, 2, PRICE_2),)),
    EvalItem("p3", "59A 분양가?", "price", (N3,), (Span(D3, 1, "59A 분양가 401,000,000원"),)),
    EvalItem("u1", "관리비 얼마예요?", "unanswerable", None, ()),
]


def load(conn: Any, **kw: Any):
    from housing_rag.store.embedding import HashingEmbedder

    embedder = HashingEmbedder(dimension=64)
    report = load_corpus_into_postgres(conn, DOCUMENTS, BLOCKS, embedder, **kw)
    return embedder, report


def test_loads_through_wiring_and_records_skipped_documents(pg_conn) -> None:
    embedder, report = load(pg_conn)
    assert set(report.loaded) == {D1, D2}
    assert report.loaded[D1]["chunks"] >= 1
    assert "empty_table" in report.skipped[D3]
    assert report.validation_bypassed == {}

    retriever = PostgresRetriever(pg_conn, embedder, mode="hybrid")
    assert isinstance(retriever, CorpusAware)
    assert retriever.indexed_document_ids() == {D1, D2}
    assert {c.document_id for c in retriever.corpus_chunks()} == {D1, D2}


@pytest.mark.parametrize("mode", ["hybrid", "vector", "keyword"])
def test_prefilter_scope_returns_only_scoped_notice(pg_conn, mode: str) -> None:
    embedder, _ = load(pg_conn)
    retriever = PostgresRetriever(pg_conn, embedder, mode=mode)
    hits = retriever.search("84A 분양가", 5, SearchFilters(notice_ids=(N2,)))
    assert hits, mode
    assert {h.notice_id for h in hits} == {N2}
    assert all(h.document_id == D2 for h in hits)

    unscoped = retriever.search("84A 분양가", 10, SearchFilters())
    assert {h.notice_id for h in unscoped} == {N1, N2}


def test_postfilter_strategy_matches_prefilter_on_small_corpus(pg_conn) -> None:
    embedder, _ = load(pg_conn)
    pre = PostgresRetriever(pg_conn, embedder, mode="keyword")
    post = PostgresRetriever(pg_conn, embedder, mode="keyword", scope_strategy="postfilter")
    scope = SearchFilters(notice_ids=(N1,))
    assert [h.chunk_id for h in pre.search("분양가", 3, scope)] == [
        h.chunk_id for h in post.search("분양가", 3, scope)
    ]
    assert post.describe()["scope_strategy"] == "postfilter"
    with pytest.raises(ValueError):
        PostgresRetriever(pg_conn, embedder, scope_strategy="sideways")


def test_run_items_blocks_skipped_document_and_scores_the_rest(pg_conn) -> None:
    embedder, _ = load(pg_conn)
    retriever = PostgresRetriever(pg_conn, embedder, mode="hybrid")
    outcomes = {o.id: o for o in run_items(ITEMS, retriever, RunConfig(k=5))}
    assert outcomes["p3"].status == "blocked"
    assert outcomes["p1"].groups_found_at == {D1: 1}
    assert outcomes["p2"].groups_found_at == {D2: 1}
    assert outcomes["p1"].groups_reachable == 1
    metrics = aggregate(list(outcomes.values()))
    assert metrics["items_blocked"] == 1
    assert metrics["recall@1"] == 1.0


def test_validation_bypass_is_diagnostic_and_recorded(pg_conn) -> None:
    embedder, report = load(pg_conn, bypass_validation=True)
    assert set(report.loaded) == {D1, D2, D3}
    assert "empty_table" in report.validation_bypassed[D3]

    from housing_rag import wiring

    # 우회는 그 호출 안에서만: 끝나면 원래 검증이 돌아온다
    assert wiring._validation_failure.__name__ == "_validation_failure"


R_NOTICE = "2026900009"
R_DOC = f"applyhome-{R_NOTICE}-1-1"
R_BEFORE = "계약금 납부계좌 농협은행 111-22-333"
R_AFTER = "계약금 납부계좌 국민은행 444-55-666"


def test_corpus_chunks_skip_non_citable_box_sections(pg_conn) -> None:
    """정정 반영본의 박스 변경전 문구는 색인 범위(corpus_chunks)에서도 빠진다.

    걸러 내는 구역 이름은 적재와 같은 상수(ingest.correction_notice)에서 온다.
    """
    from dataclasses import replace

    from housing_rag.eval.retrievers import NON_CITABLE_SECTIONS, SECTION_KEY
    from housing_rag.ingest import correction_notice
    from housing_rag.store.embedding import HashingEmbedder

    assert SECTION_KEY == correction_notice.META_SECTION
    assert NON_CITABLE_SECTIONS is correction_notice.NON_CITABLE_SECTIONS

    base = doc(R_NOTICE, R_DOC)
    reissue = replace(base, document=replace(base.document, kind=DocumentKind.CORRECTION))
    blocks = {
        R_DOC: [
            text(R_DOC, 1, "", "", "OO 공고(정정)\n※ 정정내용 2026.08.06. 다음과 같이 정정합니다."),
            text(R_DOC, 1, "", "", f"■ 입주자모집공고 12p 계약금 납부계좌(변경전)\n{R_BEFORE}"),
            text(R_DOC, 1, "", "", f"■ 입주자모집공고 12p 계약금 납부계좌(변경후)\n{R_AFTER}"),
            text(R_DOC, 12, "Ⅳ-1", "납부계좌", f"본문: {R_AFTER}"),
        ]
    }
    embedder = HashingEmbedder(dimension=64)
    report = load_corpus_into_postgres(pg_conn, [reissue], blocks, embedder)
    assert set(report.loaded) == {R_DOC}, report.skipped

    retriever = PostgresRetriever(pg_conn, embedder, mode="hybrid")
    texts = [c.text for c in retriever.corpus_chunks()]
    assert texts and not any(R_BEFORE in t for t in texts)
    assert any(R_AFTER in t for t in texts)


@pytest.mark.parametrize("storage", ["vector", "halfvec"])
def test_storage_is_read_from_column_and_used_by_all_paths(pg_conn, storage: str) -> None:
    """halfvec 열이면 질의 벡터도 halfvec로 캐스팅한다(공고 범위 사전 필터 경로 포함)."""
    from housing_rag.eval.retrievers import embedding_storage_of, vector_storage_stats
    from housing_rag.store.repository import embedding_spec
    from housing_rag.store.retrieval import build_vector_query

    embedder, report = load(pg_conn, storage=storage)
    assert set(report.loaded) == {D1, D2}  # D3는 빈 표 검증에 막힌다(위 픽스처)
    spec = embedding_spec(pg_conn)
    assert spec is not None and (spec.storage, spec.dim) == (storage, 64)
    assert embedding_storage_of(pg_conn) == storage

    retriever = PostgresRetriever(pg_conn, embedder, mode="vector")
    assert retriever.storage == storage
    assert retriever.describe()["embedding_storage"] == storage
    sql, _ = build_vector_query([0.0] * 64, k=3, storage=retriever.storage)
    assert f"::{storage}" in sql
    for mode in ("vector", "hybrid"):
        r = PostgresRetriever(pg_conn, embedder, mode=mode)
        scoped = r.search("84A 분양가", 3, SearchFilters(notice_ids=(N1,)))
        assert scoped and scoped[0].document_id == D1, mode
        assert r.last_embed_ms > 0.0
        assert r.search("84A 분양가", 3, SearchFilters())  # 서비스 경로(범위 없음)

    stats = vector_storage_stats(pg_conn)
    assert stats["chunks"] >= 3
    assert stats["vector_index_bytes"] > 0
    assert stats["table_total_bytes"] >= stats["table_heap_bytes"] + stats["vector_index_bytes"]
    expected_column = 8 + 2 * 64 if storage == "halfvec" else 8 + 4 * 64
    assert stats["avg_embedding_column_bytes"] == pytest.approx(expected_column, abs=8)


def test_explicit_storage_overrides_catalog(pg_conn) -> None:
    embedder, _ = load(pg_conn, storage="halfvec")
    with pytest.raises(ValueError):
        PostgresRetriever(pg_conn, embedder, storage="float8")
    assert PostgresRetriever(pg_conn, embedder, storage="halfvec").storage == "halfvec"
