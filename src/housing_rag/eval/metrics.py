"""순위 지표. 모두 질문 하나의 결과(ItemOutcome)에서 계산하고 평균한다.

질문 하나의 정답 단위는 금본 group이다 (dataset.Span.group_key: 생략하면 문서).
검색 결과 i위(1부터)가 아직 찾지 않은 group을 하나 이상 맞히면 그 순위는 '새 정답'이다.
같은 group을 맞히는 청크가 또 나와도 다시 세지 않는다(중복 청크로 점수가 부풀지 않게).

- Recall@k   : 상위 k개가 맞힌 group 수 / 전체 group 수
- MRR@10     : 1 / (처음 정답이 나온 순위), 10위 안에 없으면 0
- nDCG@10    : 새 정답 순위의 이득 1 (아니면 0), DCG = Σ 1/log2(i+1).
               IDCG = 1~min(G,10)위가 모두 새 정답인 경우. G = group 수
- 금지 인용률@k : 금지 근거(forbidden)가 있는 질문 중 상위 k개에 금지 근거와 맞는 청크가 있는
               질문의 비율. 0이어야 한다
- 답 없음(unanswerable) 판정: 결과가 없거나 1위 점수 < threshold이면 '답 없음'으로 본다.
    abstain_recall    = 답 없는 질문 중 '답 없음'으로 본 비율
    abstain_precision = '답 없음'으로 본 질문 중 실제로 답 없는 질문 비율
    false_abstain     = 답 있는 질문 중 '답 없음'으로 본 비율
    top_score_auroc   = P(답 있는 질문의 1위 점수 > 답 없는 질문의 1위 점수), 동점 0.5.
                        임계값과 무관하게 점수가 답 유무를 가르는 힘. 0.5면 무작위
- 지연: 검색 호출 벽시계 시간의 p50/p95 (ms, 최근접 순위 백분위). 질의 임베딩 시간을 포함한다.
    검색기가 질의 임베딩 시간을 알려 주면(embed_ms) 그것을 뺀 검색만의 지연도 낸다
    (search_p50_ms / search_p95_ms, embed_p50_ms / embed_p95_ms). 모르면 None.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

KS = (1, 3, 5, 10)
NDCG_K = 10
MRR_K = 10


@dataclass
class ItemOutcome:
    """질문 하나의 평가 결과 (results JSON의 items 한 줄)."""

    id: str
    category: str
    status: str  # "scored" | "blocked" | "unanswerable"
    groups_total: int = 0
    new_group_ranks: list[int] = field(default_factory=list)  # 새 group을 맞힌 순위들(1부터)
    groups_found_at: dict[str, int] = field(default_factory=dict)  # group -> 처음 맞힌 순위
    forbidden_ranks: list[int] = field(default_factory=list)  # 금지 근거와 맞은 순위들
    has_forbidden: bool = False
    top_score: float | None = None
    n_results: int = 0
    latency_ms: float = 0.0
    embed_ms: float | None = None  # latency_ms 중 질의 임베딩 시간 (검색기가 알려 줄 때만)
    groups_reachable: int | None = None  # 색인 전체에서 찾을 수 있는 group 수 (모르면 None)
    blocked_reason: str = ""
    error: str = ""
    top: list[dict[str, Any]] = field(default_factory=list)  # 상위 결과 요약 (디버깅용)

    def to_json(self) -> dict[str, Any]:
        return dict(self.__dict__)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ItemOutcome:
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)


def recall_at(outcome: ItemOutcome, k: int) -> float:
    if outcome.groups_total == 0:
        return 0.0
    found = sum(1 for rank in outcome.groups_found_at.values() if rank <= k)
    return found / outcome.groups_total


def reciprocal_rank(outcome: ItemOutcome, k: int = MRR_K) -> float:
    ranks = [r for r in outcome.new_group_ranks if r <= k]
    return 1.0 / min(ranks) if ranks else 0.0


def ndcg_at(outcome: ItemOutcome, k: int = NDCG_K) -> float:
    if outcome.groups_total == 0:
        return 0.0
    dcg = sum(1.0 / math.log2(r + 1) for r in set(outcome.new_group_ranks) if r <= k)
    ideal = sum(1.0 / math.log2(i + 1) for i in range(1, min(outcome.groups_total, k) + 1))
    return dcg / ideal


def forbidden_hit(outcome: ItemOutcome, k: int) -> bool:
    return any(r <= k for r in outcome.forbidden_ranks)


def percentile(values: Sequence[float], q: float) -> float | None:
    """최근접 순위(nearest-rank) 백분위. 값이 없으면 None."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return ordered[rank - 1]


def auroc(positive: Sequence[float], negative: Sequence[float]) -> float | None:
    """P(positive > negative) + 0.5 P(동점). 한쪽이 비면 None."""
    if not positive or not negative:
        return None
    wins = 0.0
    for p in positive:
        for n in negative:
            if p > n:
                wins += 1.0
            elif p == n:
                wins += 0.5
    return wins / (len(positive) * len(negative))


def _score_or_floor(outcome: ItemOutcome) -> float:
    return -math.inf if outcome.top_score is None or outcome.n_results == 0 else outcome.top_score


def abstains(outcome: ItemOutcome, threshold: float | None) -> bool:
    if outcome.n_results == 0 or outcome.top_score is None:
        return True
    return threshold is not None and outcome.top_score < threshold


def _mean(values: Iterable[float]) -> float | None:
    values = list(values)
    return sum(values) / len(values) if values else None


def aggregate(
    outcomes: Sequence[ItemOutcome], *, abstain_threshold: float | None = None
) -> dict[str, Any]:
    """질문 결과 목록 -> 지표 dict. 막힌(blocked) 질문은 순위 지표에서 뺀다."""
    scored = [o for o in outcomes if o.status == "scored"]
    unanswerable = [o for o in outcomes if o.status == "unanswerable"]
    blocked = [o for o in outcomes if o.status == "blocked"]
    with_forbidden = [o for o in scored if o.has_forbidden]

    metrics: dict[str, Any] = {
        "items_total": len(outcomes),
        "items_scored": len(scored),
        "items_blocked": len(blocked),
        "items_unanswerable": len(unanswerable),
        "items_with_forbidden": len(with_forbidden),
    }
    for k in KS:
        metrics[f"recall@{k}"] = _mean(recall_at(o, k) for o in scored)
    metrics["mrr@10"] = _mean(reciprocal_rank(o) for o in scored)
    metrics["ndcg@10"] = _mean(ndcg_at(o) for o in scored)
    for k in (5, 10):
        metrics[f"forbidden_hit_rate@{k}"] = _mean(
            1.0 if forbidden_hit(o, k) else 0.0 for o in with_forbidden
        )

    reach = [o for o in scored if o.groups_reachable is not None and o.groups_total]
    metrics["gold_reachable_rate"] = (
        sum(o.groups_reachable or 0 for o in reach) / sum(o.groups_total for o in reach)
        if reach
        else None
    )

    # 답 없음 판정: 답 있는 질문(scored)과 답 없는 질문을 함께 본다.
    abstained_unans = sum(1 for o in unanswerable if abstains(o, abstain_threshold))
    abstained_ans = sum(1 for o in scored if abstains(o, abstain_threshold))
    metrics["abstain_threshold"] = abstain_threshold
    metrics["abstain_recall"] = abstained_unans / len(unanswerable) if unanswerable else None
    metrics["abstain_precision"] = (
        abstained_unans / (abstained_unans + abstained_ans)
        if (abstained_unans + abstained_ans)
        else None
    )
    metrics["false_abstain_rate"] = abstained_ans / len(scored) if scored else None
    metrics["top_score_auroc"] = auroc(
        [_score_or_floor(o) for o in scored], [_score_or_floor(o) for o in unanswerable]
    )

    latencies = [o.latency_ms for o in outcomes if o.status != "blocked" and not o.error]
    metrics["latency_p50_ms"] = percentile(latencies, 50)
    metrics["latency_p95_ms"] = percentile(latencies, 95)
    timed = [
        o for o in outcomes if o.status != "blocked" and not o.error and o.embed_ms is not None
    ]
    if timed and len(timed) == len(latencies):
        search_only = [max(0.0, o.latency_ms - (o.embed_ms or 0.0)) for o in timed]
        embeds = [o.embed_ms or 0.0 for o in timed]
        metrics["search_p50_ms"] = percentile(search_only, 50)
        metrics["search_p95_ms"] = percentile(search_only, 95)
        metrics["embed_p50_ms"] = percentile(embeds, 50)
        metrics["embed_p95_ms"] = percentile(embeds, 95)
    else:
        for key in ("search_p50_ms", "search_p95_ms", "embed_p50_ms", "embed_p95_ms"):
            metrics[key] = None
    metrics["errors"] = sum(1 for o in outcomes if o.error)
    return metrics


def per_category(
    outcomes: Sequence[ItemOutcome], *, abstain_threshold: float | None = None
) -> dict[str, dict[str, Any]]:
    categories = dict.fromkeys(o.category for o in outcomes)
    return {
        c: aggregate([o for o in outcomes if o.category == c], abstain_threshold=abstain_threshold)
        for c in categories
    }
