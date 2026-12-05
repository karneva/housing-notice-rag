"""eval.serving_latency 순수 함수 (DB 없이)."""

from housing_rag.eval import serving_latency as sl
from housing_rag.eval.dataset import EvalItem


def _item(i: int) -> EvalItem:
    return EvalItem(id=f"q{i:03d}", question=f"질문 {i}", category="c", notice_ids=None, gold=())


def test_select_questions_spreads_gold_and_appends_broad():
    items = [_item(i) for i in range(1, 76)]
    qs = sl.select_questions(items, 32)
    gold = [q for q in qs if q.kind == "gold"]
    assert len(gold) == 32 and len(qs) == 32 + len(sl.BROAD_QUESTIONS)
    assert gold[0].id == "q001" and len({q.id for q in gold}) == 32
    assert sl.select_questions(items, 0) == [
        sl.Question(qid, text, "broad") for qid, text in sl.BROAD_QUESTIONS
    ]


def test_quantiles_nearest_rank_p95():
    q = sl.quantiles(list(range(1, 41)))
    assert q["p50"] == 20.5 and q["p95"] == 38 and q["max"] == 40
    assert sl.quantiles([])["p50"] is None


def _row(qid, kind, matched, hybrid=100.0, outcomes=("searched",)):
    mode = {"first_ms": hybrid, "warm_ms": hybrid, "results": 5, "keyword_outcomes": list(outcomes)}
    return {
        "id": qid,
        "kind": kind,
        "matched": matched,
        "ranked": min(matched, 200),
        "plan": {"skip_reason": None if matched else "no_rare_tokens"},
        "keyword": mode,
        "vector": mode,
        "hybrid": mode,
    }


def test_pick_explain_ids_median_worst_and_busiest_broad():
    rows = [
        _row("q1", "gold", 10),
        _row("q2", "gold", 50),
        _row("q3", "gold", 900),
        _row("n1", "broad", 0),
        _row("n2", "broad", 300),
    ]
    assert sl.pick_explain_ids(rows) == ["q2", "q3", "n2"]


def test_summarize_counts_timeouts_and_skips():
    rows = [_row("q1", "gold", 10, 50.0), _row("n1", "broad", 0, 30.0, ("timeout",))]
    s = sl.summarize(rows)
    assert s["keyword_skipped"] == 1 and s["keyword_timeouts"] == 2
    assert s["hybrid"]["warm_ms"]["max"] == 50.0


def test_explain_summary_drops_long_conditions_and_truncates():
    lines = ["Limit (cost=1)", "  Sort Key: x", "  Recheck Cond: y", "-> " + "a" * 300]
    out = sl.explain_summary(lines, width=20)
    assert out[0] == "Limit (cost=1)" and len(out) == 2 and out[1].endswith("...")


def test_fixed_embedder_returns_precomputed_vectors():
    emb = sl.FixedEmbedder({"a": [1.0, 0.0]}, 2)
    assert emb.embed(["a"]) == [[1.0, 0.0]] and emb.dimension == 2
