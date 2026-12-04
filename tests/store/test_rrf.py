import pytest

from housing_rag.store.retrieval import rrf_fuse


def test_rrf_two_rankings_hand_computed():
    # a: 1/61, b: 1/62 + 1/61, c: 1/63 + 1/62, d: 1/63
    fused = rrf_fuse([["a", "b", "c"], ["b", "c", "d"]], k=60)
    ids = [doc_id for doc_id, _ in fused]
    scores = dict(fused)

    assert ids == ["b", "c", "a", "d"]
    assert scores["a"] == pytest.approx(1 / 61)
    assert scores["b"] == pytest.approx(1 / 62 + 1 / 61)
    assert scores["c"] == pytest.approx(1 / 63 + 1 / 62)
    assert scores["d"] == pytest.approx(1 / 63)


def test_rrf_k_zero_rewards_top_rank():
    # x: 1/1 = 1.0 ; y: 1/2 + 1/1 = 1.5
    fused = rrf_fuse([["x", "y"], ["y"]], k=0)
    assert fused == [("y", pytest.approx(1.5)), ("x", pytest.approx(1.0))]


def test_rrf_duplicate_in_one_ranking_counted_once():
    # 중복 a는 무시 -> a 순위 1, b 순위 2 (k=0): a=1, b=1/2
    fused = rrf_fuse([["a", "a", "b"]], k=0)
    assert fused == [("a", pytest.approx(1.0)), ("b", pytest.approx(0.5))]


def test_rrf_tie_keeps_first_seen_order():
    fused = rrf_fuse([["a"], ["b"]], k=60)
    assert [doc_id for doc_id, _ in fused] == ["a", "b"]
    assert fused[0][1] == pytest.approx(fused[1][1])


def test_rrf_empty():
    assert rrf_fuse([]) == []
    assert rrf_fuse([[], []]) == []


def test_rrf_negative_k_rejected():
    with pytest.raises(ValueError):
        rrf_fuse([["a"]], k=-1)
