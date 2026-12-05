"""순위 지표 계산을 손으로 계산한 값과 맞춘다."""

from __future__ import annotations

import math

import pytest

from housing_rag.eval.metrics import (
    ItemOutcome,
    abstains,
    aggregate,
    auroc,
    forbidden_hit,
    ndcg_at,
    per_category,
    percentile,
    recall_at,
    reciprocal_rank,
)


def scored(
    item_id: str = "q",
    *,
    groups_total: int,
    found: dict[str, int] | None = None,
    category: str = "price",
    **kw,
) -> ItemOutcome:
    found = found or {}
    return ItemOutcome(
        id=item_id,
        category=category,
        status="scored",
        groups_total=groups_total,
        groups_found_at=dict(found),
        new_group_ranks=sorted(set(found.values())),
        **kw,
    )


def test_recall_counts_groups_found_within_k() -> None:
    outcome = scored(groups_total=2, found={"a": 2, "b": 7})
    assert recall_at(outcome, 1) == 0.0
    assert recall_at(outcome, 3) == 0.5
    assert recall_at(outcome, 5) == 0.5
    assert recall_at(outcome, 10) == 1.0


def test_recall_with_no_groups_is_zero_not_division_error() -> None:
    assert recall_at(scored(groups_total=0), 10) == 0.0


def test_reciprocal_rank_uses_first_new_group_within_cutoff() -> None:
    assert reciprocal_rank(scored(groups_total=2, found={"a": 4, "b": 2})) == 0.5
    assert reciprocal_rank(scored(groups_total=1, found={"a": 11})) == 0.0
    assert reciprocal_rank(scored(groups_total=1)) == 0.0


def test_ndcg_binary_gain_against_ideal_ordering() -> None:
    # 두 group, 1위와 3위에서 찾음: DCG = 1 + 1/log2(4) = 1.5, IDCG = 1 + 1/log2(3)
    outcome = scored(groups_total=2, found={"a": 1, "b": 3})
    expected = 1.5 / (1 + 1 / math.log2(3))
    assert ndcg_at(outcome) == pytest.approx(expected)
    assert ndcg_at(scored(groups_total=1, found={"a": 1})) == 1.0
    assert ndcg_at(scored(groups_total=1, found={"a": 2})) == pytest.approx(1 / math.log2(3))


def test_ndcg_ignores_ranks_beyond_k() -> None:
    assert ndcg_at(scored(groups_total=1, found={"a": 11})) == 0.0


def test_forbidden_hit_respects_cutoff() -> None:
    outcome = scored(groups_total=1, forbidden_ranks=[7], has_forbidden=True)
    assert not forbidden_hit(outcome, 5)
    assert forbidden_hit(outcome, 10)


@pytest.mark.parametrize(
    ("q", "expected"),
    [(50, 3.0), (95, 5.0), (0, 1.0), (100, 5.0), (20, 1.0), (21, 2.0)],
)
def test_percentile_is_nearest_rank(q: float, expected: float) -> None:
    assert percentile([5.0, 1.0, 4.0, 2.0, 3.0], q) == expected


def test_percentile_of_nothing_is_none() -> None:
    assert percentile([], 50) is None


def test_auroc_counts_ties_as_half() -> None:
    assert auroc([0.9, 0.8], [0.1]) == 1.0
    assert auroc([0.1], [0.9]) == 0.0
    assert auroc([0.5, 0.9], [0.5]) == pytest.approx(0.75)
    assert auroc([], [0.1]) is None


def test_abstains_on_empty_results_or_below_threshold() -> None:
    empty = ItemOutcome(id="u", category="unanswerable", status="unanswerable")
    assert abstains(empty, None)
    low = ItemOutcome(
        id="u", category="unanswerable", status="unanswerable", top_score=0.2, n_results=3
    )
    assert not abstains(low, None)
    assert abstains(low, 0.3)
    assert not abstains(low, 0.2)


def test_aggregate_excludes_blocked_items_from_rank_metrics() -> None:
    outcomes = [
        scored("a", groups_total=1, found={"g": 1}, top_score=0.9, n_results=10, latency_ms=10),
        scored("b", groups_total=2, found={"g": 4}, top_score=0.8, n_results=10, latency_ms=30),
        ItemOutcome(id="c", category="price", status="blocked", groups_total=1),
        ItemOutcome(
            id="u",
            category="unanswerable",
            status="unanswerable",
            top_score=0.1,
            n_results=10,
            latency_ms=20,
        ),
    ]
    m = aggregate(outcomes, abstain_threshold=0.5)
    assert (m["items_scored"], m["items_blocked"], m["items_unanswerable"]) == (2, 1, 1)
    assert m["recall@1"] == pytest.approx(0.5)  # (1 + 0) / 2
    assert m["recall@5"] == pytest.approx(0.75)  # (1 + 0.5) / 2
    assert m["mrr@10"] == pytest.approx((1 + 0.25) / 2)
    assert m["abstain_recall"] == 1.0
    assert m["abstain_precision"] == 1.0
    assert m["false_abstain_rate"] == 0.0
    assert m["top_score_auroc"] == 1.0
    assert m["latency_p50_ms"] == 20
    assert m["latency_p95_ms"] == 30
    assert m["forbidden_hit_rate@10"] is None  # 금지 근거가 있는 질문이 없다
    assert m["gold_reachable_rate"] is None


def test_aggregate_forbidden_rate_and_reachability() -> None:
    outcomes = [
        scored("a", groups_total=1, has_forbidden=True, forbidden_ranks=[3], groups_reachable=1),
        scored("b", groups_total=2, has_forbidden=True, groups_reachable=1),
        scored("c", groups_total=1, groups_reachable=0),
    ]
    m = aggregate(outcomes)
    assert m["forbidden_hit_rate@5"] == 0.5
    assert m["gold_reachable_rate"] == pytest.approx(2 / 4)


def test_errors_are_counted_and_left_out_of_latency() -> None:
    outcomes = [
        scored("a", groups_total=1, latency_ms=10),
        scored("b", groups_total=1, latency_ms=999, error="RuntimeError: boom"),
    ]
    m = aggregate(outcomes)
    assert m["errors"] == 1
    assert m["latency_p95_ms"] == 10


def test_per_category_keeps_first_seen_order() -> None:
    outcomes = [
        scored("a", groups_total=1, category="schedule", found={"g": 1}),
        scored("b", groups_total=1, category="price"),
        scored("c", groups_total=1, category="schedule"),
    ]
    cats = per_category(outcomes)
    assert list(cats) == ["schedule", "price"]
    assert cats["schedule"]["recall@1"] == 0.5
    assert cats["price"]["recall@10"] == 0.0


def test_outcome_json_round_trip_ignores_unknown_keys() -> None:
    outcome = scored("a", groups_total=2, found={"g": 3}, top_score=0.4)
    data = outcome.to_json() | {"future_field": 1}
    assert ItemOutcome.from_json(data) == outcome
