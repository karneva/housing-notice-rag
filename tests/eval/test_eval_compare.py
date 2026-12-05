"""임베딩 비교: 부트스트랩 구간, 비교 표, 질의 임베딩 시간 분리, 임베딩 장부."""

from __future__ import annotations

import json
import random
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from housing_rag.eval.compare import (
    DiffCI,
    compare,
    cost_cell,
    diff_ci,
    exact_mean,
    paired_bootstrap,
    percentile,
    signed,
)
from housing_rag.eval.dataset import EvalItem, Span
from housing_rag.eval.matcher import RetrievedChunk
from housing_rag.eval.metrics import ItemOutcome, aggregate
from housing_rag.eval.retrievers import SearchFilters, TimedEmbedder
from housing_rag.eval.run import update_ledger
from housing_rag.eval.runner import RunConfig, load_outcomes, run_items

RESULTS = Path(__file__).resolve().parents[2] / "eval" / "results"


def outcome(item_id: str, rank: int | None, *, status: str = "scored") -> ItemOutcome:
    found = {"g": rank} if rank is not None else {}
    return ItemOutcome(
        id=item_id,
        category="price",
        status=status,
        groups_total=1 if status == "scored" else 0,
        groups_found_at=found,
        new_group_ranks=[rank] if rank is not None else [],
        top_score=0.5,
        n_results=10,
        latency_ms=12.0,
        embed_ms=10.0,
    )


def result(
    name: str, ranks: Sequence[int | None], *, mode: str, embedding: dict[str, Any] | None = None
) -> dict[str, Any]:
    items = [outcome(f"q{i}", r) for i, r in enumerate(ranks)]
    items.append(outcome("u", None, status="unanswerable"))
    return {
        "name": name,
        "config": {
            "retriever": {"mode": mode},
            "embedding": embedding or {},
            "corpus": {"chunking_fingerprint": "same"},
        },
        "metrics": {},
        "items": [o.to_json() for o in items],
    }


# --- 부트스트랩 ---------------------------------------------------------------


def test_paired_bootstrap_is_seeded_and_brackets_the_mean() -> None:
    a = [1.0, 0.0, 1.0, 1.0, 0.0, 1.0, 1.0, 0.0]
    b = [0.0, 0.0, 1.0, 0.0, 0.0, 1.0, 0.0, 0.0]
    first = paired_bootstrap(a, b, resamples=500, seed=7)
    assert first == paired_bootstrap(a, b, resamples=500, seed=7)
    diff, lo, hi, share = first
    assert diff == pytest.approx(3 / 8)
    assert lo <= diff <= hi
    assert 0.0 <= share <= 1.0


def test_paired_bootstrap_identical_runs_give_zero_interval() -> None:
    a = [1.0, 0.5, 0.0]
    assert paired_bootstrap(a, a, resamples=100, seed=1) == (0.0, 0.0, 0.0, 1.0)


def test_paired_bootstrap_rejects_mismatched_or_empty() -> None:
    with pytest.raises(ValueError):
        paired_bootstrap([1.0], [1.0, 0.0])
    with pytest.raises(ValueError):
        paired_bootstrap([], [])


def test_percentile_matches_numpy_linear_and_is_symmetric() -> None:
    np = pytest.importorskip("numpy")
    assert percentile([0.0, 1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0], 2.5) == 0.225
    rng = random.Random(11)
    for size in (1, 2, 7, 40, 41, 1000):
        values = sorted(rng.uniform(-1, 1) for _ in range(size))
        for q in (0.0, 2.5, 50.0, 97.5, 100.0):
            assert percentile(values, q) == pytest.approx(float(np.percentile(values, q)))
    # 대칭: 1000개에서 아래로 25개를 버리면 위로도 25개를 버린다(예전에는 25 vs 24).
    ranks = [float(i) for i in range(1000)]
    assert percentile(ranks, 2.5) - ranks[0] == pytest.approx(ranks[-1] - percentile(ranks, 97.5))


def test_paired_bootstrap_interval_matches_independent_exact_reference() -> None:
    np = pytest.importorskip("numpy")
    a = [1.0, 0.0, 0.5, 1 / 3, 1.0, 0.25, 0.0, 2 / 3, 1.0, 0.5, 0.2]
    b = [0.0, 0.0, 1.0, 0.0, 0.5, 0.25, 1.0, 1 / 3, 1.0, 0.0, 0.1]
    deltas = [Fraction(x) - Fraction(y) for x, y in zip(a, b, strict=True)]
    n, resamples, seed = len(a), 1000, 42
    rng = random.Random(seed)  # paired_bootstrap과 같은 추출 순서를 따로 재현한다
    means = [float(sum(deltas[rng.randrange(n)] for _ in range(n)) / n) for _ in range(resamples)]
    ref_lo, ref_hi = np.percentile(means, [2.5, 97.5])
    diff, lo, hi, share = paired_bootstrap(a, b, resamples=resamples, seed=seed)
    assert diff == pytest.approx(float(sum(deltas) / n), abs=1e-12)
    assert lo == pytest.approx(float(ref_lo), abs=1e-12)
    assert hi == pytest.approx(float(ref_hi), abs=1e-12)
    assert share == sum(1 for m in means if m <= 0) / resamples


def test_bootstrap_lower_bound_exactly_zero_does_not_exclude_zero() -> None:
    # 델타 [-1/6, 1/3, 1/3]: 표본 {-1/6, -1/6, 1/3}의 평균은 정확히 0이지만 부동소수 합은
    # 1.85e-17이다. 41회면 2.5 백분위가 정확히 2번째 값이라 보간 없이 그 값이 하한이 된다.
    a = [0.5, 1 / 3, 2 / 3]
    b = [2 / 3, 0.0, 1 / 3]
    deltas = [x - y for x, y in zip(a, b, strict=True)]
    rng = random.Random(3)
    naive = sorted(sum(deltas[rng.randrange(3)] for _ in range(3)) / 3 for _ in range(41))
    assert 0 < naive[1] < 1e-12  # 예전 계산은 하한을 양수로 만들어 "0 제외 = yes"였다

    diff, lo, hi, share = paired_bootstrap(a, b, resamples=41, seed=3)
    assert lo == 0.0
    assert exact_mean([0.1, 0.2, -0.3]) == 0.0
    ci = DiffCI("R@10", "a", "b", 3, 0.5, 1 / 3, diff, lo, hi, share)
    assert not ci.excludes_zero
    assert DiffCI("R@10", "a", "b", 3, 0.0, 0.0, 0.0, -0.1, 0.0, 1.0).excludes_zero is False
    assert DiffCI("R@10", "a", "b", 3, 0.0, 0.0, 0.0, 1e-9, 0.2, 0.0).excludes_zero is True


def _saved(name: str) -> tuple[str, list[ItemOutcome]]:
    path = RESULTS / f"{name}.json"
    if not path.exists():
        pytest.skip(f"{path.name} 없음")
    return name, load_outcomes(json.loads(path.read_text(encoding="utf-8")))


def test_saved_results_borderline_intervals_touch_zero() -> None:
    """리뷰에서 나온 실제 경계 사례: 하한이 수학적으로 0이거나 0에 닿는 구간은 '0 제외'가 아니다."""
    openai = _saved("emb-openai3s-1536-vector-hybrid")
    hashing = _saved("emb-hashing256-vector-hybrid")
    bge = _saved("emb-bgem3-1024-halfvec-hybrid")
    ids = {o.id for o in openai[1] if o.status == "scored"}
    vs_hash = diff_ci("R@10", openai, hashing, ids)
    assert vs_hash.lo <= 0 and not vs_hash.excludes_zero
    same_mode = diff_ci("R@10", bge, openai, ids)
    assert same_mode.diff == pytest.approx(0.114, abs=0.001)
    assert not same_mode.excludes_zero


def test_diff_ci_pairs_by_item_id_and_ignores_unanswerable() -> None:
    better = [outcome("a", 1), outcome("b", 2), outcome("u", None, status="unanswerable")]
    worse = [outcome("b", None), outcome("a", 1)]  # 순서가 달라도 질문 ID로 짝짓는다
    ci = diff_ci("R@10", ("x", better), ("y", worse), {"a", "b", "u"}, resamples=200, seed=3)
    assert ci.n == 2
    assert ci.mean_a == 1.0 and ci.mean_b == 0.5
    assert ci.diff == pytest.approx(0.5)
    mrr = diff_ci("MRR@10", ("x", better), ("y", worse), {"a", "b"}, resamples=200, seed=3)
    assert mrr.mean_a == pytest.approx(0.75)


# --- 비교 표 -------------------------------------------------------------------


def test_compare_uses_same_mode_baseline_and_ranks_top_two() -> None:
    ranks_good = [1, 1, 2, 3, None, 1]
    ranks_mid = [1, 2, None, 3, None, 1]
    ranks_base = [None, 5, None, None, None, 2]
    base_h = result("base-hybrid", ranks_base, mode="hybrid")
    base_v = result("base-vector", ranks_base, mode="vector")
    good = result("good-hybrid", ranks_good, mode="hybrid")
    mid = result("mid-vector", ranks_mid, mode="vector")
    text, summary = compare([good, mid], [base_h, base_v], resamples=200, seed=5)

    assert summary["items_scored"] == 6
    assert summary["top_two"] == ["good-hybrid", "mid-vector"]
    pairs = {(c["a"], c["b"], c["metric"]) for c in summary["vs_baseline"]}
    assert ("good-hybrid pg-hybrid", "base-hybrid pg-hybrid", "R@10") in pairs
    assert ("mid-vector pg-vector", "base-vector pg-vector", "MRR@10") in pairs
    assert len(summary["top_two_diff"]) == 2
    assert summary["pairs"] == []
    assert summary["top_two_mixes_modes"] is True and summary["top_two_by_mode"] == {}
    assert "## Per category (top two embedding models, best run each, mixes retriever" in text
    assert "Warning" not in text


def test_compare_warns_when_corpora_differ() -> None:
    a = result("a", [1, 2], mode="hybrid")
    b = result("b", [1, None], mode="hybrid")
    b["config"]["corpus"]["chunking_fingerprint"] = "other"
    text, summary = compare([a], [b], resamples=50)
    assert "Warning: runs used different chunking sources" in text
    assert summary["chunking_fingerprints"] == ["other", "same"]


def test_cost_cell_reads_ledger_not_this_runs_cache_hits() -> None:
    openai = result(
        "o",
        [1],
        mode="vector",
        embedding={
            "provider": "openai",
            "corpus_load_usage": {"input_tokens": 0, "cost_usd": 0.0},  # 캐시 적중 재실행
            "corpus_ledger": {"input_tokens": 1_742_037, "cost_usd": 0.034841},
        },
    )
    assert cost_cell(openai) == "1,742,037 tok / $0.0348"
    local = result(
        "l",
        [1],
        mode="vector",
        embedding={"provider": "local", "corpus_ledger": {"embed_seconds": 3600}},
    )
    assert cost_cell(local) == "$0 API, CPU 60 min"
    assert cost_cell(result("h", [1], mode="vector")) == "$0 (hash)"


# --- 질의 임베딩 시간 분리 ---------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class SlowEmbedder:
    dimension = 4
    provider = "fake"
    model = "m"

    def __init__(self, clock: Clock, seconds: float) -> None:
        self.clock, self.seconds = clock, seconds

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        self.clock.now += self.seconds
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


def test_timed_embedder_accumulates_until_reset() -> None:
    clock = Clock()
    timed = TimedEmbedder(SlowEmbedder(clock, 0.25), clock=clock)
    assert timed.dimension == 4 and timed.provider == "fake" and timed.model == "m"
    timed.embed(["a"])
    timed.embed(["b"])
    assert timed.elapsed_ms == pytest.approx(500.0)
    timed.reset()
    assert timed.elapsed_ms == 0.0
    assert timed.calls == 2


class EmbeddingRetriever:
    """질의를 임베딩하고(시계를 0.2초 진행) 검색에 0.05초 더 쓰는 가짜 검색기."""

    name = "fake-embed"

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.embedder = TimedEmbedder(SlowEmbedder(clock, 0.2), clock=clock)
        self.last_embed_ms = 0.0

    def search(self, question: str, k: int, filters: SearchFilters) -> list[RetrievedChunk]:
        self.embedder.reset()
        self.embedder.embed([question])
        self.clock.now += 0.05
        self.last_embed_ms = self.embedder.elapsed_ms
        return [RetrievedChunk("applyhome-2026000001-1-1", 2, "분양가 674,800,000", score=0.9)]


def test_runner_records_query_embedding_time_and_metrics_split_it() -> None:
    clock = Clock()
    items = [
        EvalItem(
            "a1",
            "분양가",
            "price",
            ("2026000001",),
            (Span("applyhome-2026000001-1-1", 2, "분양가 674,800,000"),),
        )
    ]
    outcomes = run_items(items, EmbeddingRetriever(clock), RunConfig(k=5), clock=clock)
    assert outcomes[0].latency_ms == pytest.approx(250.0)
    assert outcomes[0].embed_ms == pytest.approx(200.0)
    m = aggregate(outcomes)
    assert m["latency_p50_ms"] == pytest.approx(250.0)
    assert m["search_p50_ms"] == pytest.approx(50.0)
    assert m["embed_p50_ms"] == pytest.approx(200.0)


def test_search_only_latency_is_none_when_embedding_time_unknown() -> None:
    known = outcome("a", 1)
    unknown = outcome("b", 1)
    unknown.embed_ms = None
    m = aggregate([known, unknown])
    assert m["latency_p50_ms"] == 12.0
    assert m["search_p50_ms"] is None and m["embed_p95_ms"] is None
    assert ItemOutcome.from_json({**known.to_json()}).embed_ms == 10.0


# --- 임베딩 장부 --------------------------------------------------------------


def test_ledger_accumulates_cache_misses_per_namespace(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    usage = {"input_tokens": 1000, "cost_usd": 0.00002}
    first = update_ledger(path, "openai|m|512", run="r1", texts=10, usage=usage, seconds=2.0)
    assert first["texts_embedded"] == 10 and first["input_tokens"] == 1000
    again = update_ledger(
        path, "openai|m|512", run="r2", texts=0, usage={"input_tokens": 0}, seconds=0
    )
    assert again["texts_embedded"] == 10 and again["ledger_runs"] == 1  # 캐시 적중: 그대로
    more = update_ledger(path, "openai|m|512", run="r3", texts=2, usage=usage, seconds=1.0)
    assert more["input_tokens"] == 2000
    assert more["cost_usd"] == pytest.approx(0.00004)
    assert more["embed_seconds"] == pytest.approx(3.0)
    other = update_ledger(path, "local|bge|1024", run="r4", texts=0, usage={}, seconds=0)
    assert other["texts_embedded"] == 0
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert set(saved) == {"openai|m|512"}  # 0건 갱신은 파일에 쓰지 않는다
    assert [r["run"] for r in saved["openai|m|512"]["runs"]] == ["r1", "r3"]


def test_ledger_unknown_cost_stays_unknown(tmp_path: Path) -> None:
    path = tmp_path / "ledger.json"
    update_ledger(
        path, "ns", run="r1", texts=1, usage={"input_tokens": 5, "cost_usd": None}, seconds=0
    )
    entry = update_ledger(
        path, "ns", run="r2", texts=1, usage={"input_tokens": 5, "cost_usd": 0.1}, seconds=0
    )
    assert entry["cost_usd"] is None


def test_top_two_takes_one_run_per_embedding_model_and_pairs_are_extra() -> None:
    base = result("base", [None, None, 3], mode="vector")
    a_vec = result("a-vector", [1, 1, 1], mode="vector", embedding={"model": "A"})
    a_half = result("a-halfvec", [1, 1, 1], mode="vector", embedding={"model": "A"})
    b = result("b", [1, None, 2], mode="vector", embedding={"model": "B"})
    _, summary = compare(
        [a_vec, a_half, b], [base], resamples=50, pairs=[("a-vector", "a-halfvec")]
    )
    assert summary["top_two"] == ["a-vector", "b"]
    assert [c["metric"] for c in summary["pairs"]] == ["R@10", "MRR@10"]
    assert summary["pairs"][0]["diff"] == 0.0
    # 같은 임베딩 설정의 두 실행도 가를 수 있게 쌍은 실행 이름으로 적는다
    assert (summary["pairs"][0]["a"], summary["pairs"][0]["b"]) == ("a-vector", "a-halfvec")
    with pytest.raises(ValueError):
        compare([a_vec], [base], resamples=10, pairs=[("a-vector", "missing")])


def test_top_two_is_compared_within_each_retriever_mode() -> None:
    """모델 A는 vector에서, B는 hybrid에서 가장 좋다. 방식이 섞인 비교는 참고용으로만 남는다."""
    base_v = result("base-v", [None, None, 3, None], mode="vector")
    base_h = result("base-h", [None, 2, 3, None], mode="hybrid")
    a_vec = result("a-vec", [1, 1, 1, 1], mode="vector", embedding={"model": "A"})
    a_hyb = result("a-hyb", [1, 2, None, 3], mode="hybrid", embedding={"model": "A"})
    b_hyb = result("b-hyb", [1, 1, 2, None], mode="hybrid", embedding={"model": "B"})
    b_vec = result("b-vec", [1, None, None, 4], mode="vector", embedding={"model": "B"})
    text, summary = compare([a_vec, a_hyb, b_hyb, b_vec], [base_v, base_h], resamples=50)

    assert summary["top_two"] == ["a-vec", "b-hyb"]
    assert summary["top_two_mixes_modes"] is True
    assert summary["top_two_by_mode"] == {
        "vector": ["a-vec", "b-vec"],
        "hybrid": ["b-hyb", "a-hyb"],
    }
    hybrid = summary["top_two_by_mode_diff"]["hybrid"]
    assert [(c["a"], c["b"], c["metric"]) for c in hybrid] == [
        ("B None None pg-hybrid", "A None None pg-hybrid", "R@10"),
        ("B None None pg-hybrid", "A None None pg-hybrid", "MRR@10"),
    ]
    assert "## Top two embedding models, same retriever mode (pg-hybrid)" in text
    assert "## Top two embedding models, same retriever mode (pg-vector)" in text
    assert "mixes model and retriever-mode effects" in text
    assert text.index("same retriever mode (pg-vector)") < text.index("any retriever mode")


def test_top_two_by_mode_skips_modes_with_one_model() -> None:
    base = result("base", [None, 2], mode="vector")
    a = result("a", [1, 1], mode="vector", embedding={"model": "A"})
    kw = result("kw", [2, None], mode="keyword", embedding={"model": "A"})
    _, summary = compare([a, kw], [base], resamples=20)
    assert summary["top_two_by_mode"] == {}
    assert summary["top_two_by_mode_diff"] == {}


def test_signed_shows_tiny_nonzero_endpoints() -> None:
    assert signed(0.0) == "+0.000"
    assert signed(0.1234) == "+0.123"
    assert signed(-0.0104) == "-0.010"
    assert signed(3.594433e-06) == "+3.6e-06"  # "+0.000"으로 적으면 0에 닿은 것처럼 보인다
