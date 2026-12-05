"""가짜 검색기로 실행기·막힘 처리·결과 파일·보고서를 돌린다."""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path

import pytest

from housing_rag.domain import BlockKind, Chunk
from housing_rag.eval.dataset import EvalItem, Span
from housing_rag.eval.matcher import RetrievedChunk
from housing_rag.eval.report import common_item_ids, render, summary_table
from housing_rag.eval.retrievers import (
    CorpusAware,
    KeywordBM25Retriever,
    Retriever,
    SearchFilters,
    with_notice_filter,
)
from housing_rag.eval.runner import (
    RunConfig,
    blocked_reason,
    build_result,
    evaluate_item,
    iter_result_files,
    load_outcomes,
    run_items,
    write_result,
)

DOC_A = "applyhome-2026000001-1-1"
DOC_B = "applyhome-2026000002-1-1"


def rc(doc: str, page: int, text: str, score: float = 1.0) -> RetrievedChunk:
    return RetrievedChunk(document_id=doc, page=page, text=text, score=score, notice_id=doc[10:20])


ITEMS = [
    EvalItem(
        "a1",
        "A 분양가",
        "price",
        ("2026000001",),
        (Span(DOC_A, 2, "분양가 674,800,000"),),
    ),
    EvalItem(
        "b1",
        "B 일정",
        "schedule",
        ("2026000002",),
        (Span(DOC_B, 1, "당첨자 발표 2026.12.15"),),
    ),
    EvalItem("u1", "없는 정보", "unanswerable", None, ()),
]


class FakeRetriever:
    """질문 -> 정해진 결과. 받은 필터를 기록한다."""

    name = "fake"

    def __init__(self, answers: dict[str, list[RetrievedChunk]], fail_on: str = "") -> None:
        self.answers = answers
        self.fail_on = fail_on
        self.calls: list[tuple[str, int, SearchFilters]] = []

    def search(self, question: str, k: int, filters: SearchFilters) -> list[RetrievedChunk]:
        self.calls.append((question, k, filters))
        if question == self.fail_on:
            raise RuntimeError("boom")
        return self.answers.get(question, [])[: k + 5]  # k보다 많이 줘도 실행기가 자른다


class FakeCorpusRetriever(FakeRetriever):
    def __init__(self, answers, corpus: list[RetrievedChunk], **kw) -> None:
        super().__init__(answers, **kw)
        self.corpus = corpus

    def indexed_document_ids(self) -> set[str]:
        return {c.document_id for c in self.corpus}

    def corpus_chunks(self) -> Iterable[RetrievedChunk]:
        return self.corpus


def ticking_clock(step: float = 0.002):
    t = [0.0]

    def clock() -> float:
        t[0] += step
        return t[0]

    return clock


def test_fake_retrievers_satisfy_protocols() -> None:
    plain = FakeRetriever({})
    aware = FakeCorpusRetriever({}, [])
    assert isinstance(plain, Retriever) and not isinstance(plain, CorpusAware)
    assert isinstance(aware, CorpusAware)


def test_run_items_scores_scopes_and_times() -> None:
    answers = {
        "A 분양가": [rc(DOC_A, 1, "다른 쪽", 3.0), rc(DOC_A, 2, "주택형 84A 분양가 674,800,000원")],
        "없는 정보": [rc(DOC_B, 4, "무관", 0.2)],
    }
    retriever = FakeRetriever(answers)
    outcomes = run_items(ITEMS, retriever, RunConfig(k=10), clock=ticking_clock())
    by_id = {o.id: o for o in outcomes}

    assert by_id["a1"].status == "scored"
    assert by_id["a1"].groups_found_at == {DOC_A: 2}
    assert by_id["a1"].top_score == 3.0
    assert by_id["a1"].latency_ms == pytest.approx(2.0)
    assert by_id["b1"].n_results == 0 and by_id["b1"].groups_found_at == {}
    assert by_id["u1"].status == "unanswerable" and by_id["u1"].top_score == 0.2
    assert [c[2].notice_ids for c in retriever.calls] == [("2026000001",), ("2026000002",), None]

    unscoped = FakeRetriever(answers)
    run_items(ITEMS, unscoped, RunConfig(scope=False))
    assert all(c[2].notice_ids is None for c in unscoped.calls)


def test_results_are_truncated_to_k() -> None:
    answers = {"A 분양가": [rc(DOC_A, 1, f"잡음 {i}") for i in range(20)]}
    (outcome,) = run_items(ITEMS[:1], FakeRetriever(answers), RunConfig(k=3))
    assert outcome.n_results == 3


def test_retriever_error_is_recorded_and_run_continues() -> None:
    retriever = FakeRetriever({}, fail_on="A 분양가")
    outcomes = run_items(ITEMS, retriever, RunConfig())
    assert outcomes[0].error == "RuntimeError: boom"
    assert outcomes[0].n_results == 0
    assert len(outcomes) == 3 and not outcomes[1].error


def test_blocked_bucket_when_gold_document_not_indexed() -> None:
    corpus = [rc(DOC_A, 2, "분양가 674,800,000")]
    retriever = FakeCorpusRetriever({"A 분양가": corpus}, corpus)
    outcomes = {o.id: o for o in run_items(ITEMS, retriever, RunConfig())}
    assert outcomes["a1"].status == "scored" and outcomes["a1"].groups_reachable == 1
    assert outcomes["b1"].status == "blocked"
    assert "gold document not indexed" in outcomes["b1"].blocked_reason
    assert outcomes["u1"].status == "unanswerable"  # 답 없는 질문은 막히지 않는다
    assert [c[0] for c in retriever.calls] == ["A 분양가", "없는 정보"]  # 막힌 질문은 검색 안 함


def test_blocked_reason_scope_notice_missing() -> None:
    item = EvalItem(
        "x", "q", "out_of_scope_judgement", ("2026000009",), (Span(DOC_A, 1, "분양가"),)
    )
    assert blocked_reason(item, None) == ""
    # 금본 문서는 있지만 범위 공고가 하나도 색인되지 않은 경우(형식상 드묾)도 막는다
    assert blocked_reason(item, {DOC_A}).startswith("scope notice not indexed")


def test_evaluate_item_counts_duplicate_hits_once() -> None:
    item = ITEMS[0]
    hit = rc(DOC_A, 2, "분양가 674,800,000")
    outcome = evaluate_item(item, [hit, hit, rc(DOC_A, 2, "무관")])
    assert outcome.new_group_ranks == [1]
    assert [t["groups"] for t in outcome.top] == [[DOC_A], [DOC_A], []]


def test_result_file_round_trip_and_report(tmp_path: Path) -> None:
    corpus = [rc(DOC_A, 2, "분양가 674,800,000")]
    run_a = run_items(ITEMS, FakeCorpusRetriever({"A 분양가": corpus}, corpus), RunConfig())
    full = [*corpus, rc(DOC_B, 1, "당첨자 발표 2026.12.15")]
    answers = {"A 분양가": [], "B 일정": full[1:]}
    run_b = run_items(ITEMS, FakeCorpusRetriever(answers, full), RunConfig())

    paths = []
    for name, outcomes in (("run-a", run_a), ("run-b", run_b)):
        result = build_result(name, outcomes, RunConfig(), {"retriever": {"name": name}})
        paths.append(write_result(result, tmp_path))
    data = json.loads(paths[0].read_text(encoding="utf-8"))
    assert data["name"] == "run-a"
    assert data["metrics"]["items_blocked"] == 1
    assert {"k", "scope", "created_at", "git"} <= set(data["config"])
    assert [o.id for o in load_outcomes(data)] == ["a1", "b1", "u1"]

    results = iter_result_files(paths)
    assert common_item_ids([load_outcomes(r) for r in results]) == {"a1", "u1"}
    table = summary_table(results, common=True)
    # 공통 질문만: run-a는 a1을 1위에서, run-b는 a1을 못 찾음
    assert "| run-a | 1 | 0 | 1.000 |" in table
    assert "| run-b | 1 | 0 | 0.000 |" in table
    text = render(results, common=True)
    assert "common scored items" in text and "### run-b by category" in text


# --- 기준선 검색기 -----------------------------------------------------------


def make_chunk(notice: str, doc: str, page: int, text: str, **metadata: str) -> Chunk:
    return Chunk(
        chunk_key=f"{doc}:{page}:{len(text)}",
        notice_id=notice,
        document_id=doc,
        page=page,
        item_no="",
        kind=BlockKind.TEXT,
        heading="",
        text=text,
        content_hash="",
        metadata=dict(metadata),
    )


def test_bm25_ranks_scopes_and_drops_noncitable_sections() -> None:
    chunks = [
        make_chunk("2026000001", DOC_A, 1, "재당첨 제한 10년 적용"),
        make_chunk("2026000001", DOC_A, 2, "분양가 상한제 적용 주택 분양가"),
        make_chunk("2026000002", DOC_B, 1, "분양가 안내 분양가 분양가"),
        make_chunk("2026000001", DOC_A, 3, "분양가 (변경전)", section="correction_before"),
    ]
    bm25 = KeywordBM25Retriever(chunks)
    assert bm25.describe()["excluded_noncitable_chunks"] == 1
    everywhere = bm25.search("분양가", 10, SearchFilters())
    assert [c.document_id for c in everywhere] == [DOC_B, DOC_A]
    scoped = bm25.search("분양가", 10, SearchFilters(notice_ids=("2026000001",)))
    assert [(c.document_id, c.page) for c in scoped] == [(DOC_A, 2)]
    assert scoped[0].score > 0
    assert bm25.search("   ", 10, SearchFilters()) == []
    assert bm25.indexed_document_ids() == {DOC_A, DOC_B}


def test_with_notice_filter_appends_clause_and_param() -> None:
    sql = "SELECT 1 FROM chunks c WHERE b.publish_seq <= sp.publish_seq AND x"
    scoped, params = with_notice_filter(sql, {"limit": 5}, ("n1", "n2"))
    assert "c.notice_id = ANY(%(eval_notice_ids)s)" in scoped
    assert params == {"limit": 5, "eval_notice_ids": ["n1", "n2"]}
    with pytest.raises(ValueError):
        with_notice_filter("SELECT 1", {}, ("n1",))


def test_with_notice_filter_matches_current_query_builders() -> None:
    from housing_rag.store.retrieval import build_keyword_query, build_vector_query

    for filter_mode in ("pre", "post"):
        for sql, params in (
            build_vector_query([0.1, 0.2], k=5, filter_mode=filter_mode),
            build_keyword_query("분양가", k=5, filter_mode=filter_mode),
        ):
            scoped, _ = with_notice_filter(sql, params, ("n1",))
            assert scoped.count("c.notice_id = ANY(") == 1
