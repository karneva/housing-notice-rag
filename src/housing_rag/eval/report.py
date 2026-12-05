"""결과 파일(들)을 마크다운 표로 만든다.

    python -m housing_rag.eval.report eval/results/a.json eval/results/b.json --common

--common: 모든 실행에서 채점된(막히지 않은) 질문만 모아 지표를 다시 계산한다. 실행마다
적재된 문서가 다르면(예: 정정 반영본 적재 전후) 채점 대상이 달라 숫자를 바로 비교할 수 없기
때문이다. 결과 파일의 질문별 기록(items)으로 다시 계산하므로 검색을 다시 돌리지 않는다.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from housing_rag.eval.metrics import ItemOutcome, aggregate, per_category
from housing_rag.eval.runner import iter_result_files, load_outcomes

SUMMARY_COLUMNS = (
    ("scored", "items_scored", "d"),
    ("blocked", "items_blocked", "d"),
    ("R@1", "recall@1", "f"),
    ("R@3", "recall@3", "f"),
    ("R@5", "recall@5", "f"),
    ("R@10", "recall@10", "f"),
    ("MRR@10", "mrr@10", "f"),
    ("nDCG@10", "ndcg@10", "f"),
    ("gold reachable", "gold_reachable_rate", "f"),
    ("forbidden@10", "forbidden_hit_rate@10", "f"),
    ("abstain AUROC", "top_score_auroc", "f"),
    ("p50 ms", "latency_p50_ms", "ms"),
    ("p95 ms", "latency_p95_ms", "ms"),
)
CATEGORY_COLUMNS = (
    ("n", "items_scored", "d"),
    ("blocked", "items_blocked", "d"),
    ("R@1", "recall@1", "f"),
    ("R@5", "recall@5", "f"),
    ("R@10", "recall@10", "f"),
    ("MRR@10", "mrr@10", "f"),
    ("forbidden@10", "forbidden_hit_rate@10", "f"),
)


def fmt(value: Any, kind: str) -> str:
    if value is None:
        return "–"
    if kind == "d":
        return str(int(value))
    if kind == "ms":
        return f"{value:.1f}"
    return f"{value:.3f}"


def _row(label: str, metrics: dict[str, Any], columns: Sequence[tuple[str, str, str]]) -> str:
    return (
        "| "
        + " | ".join([label, *(fmt(metrics.get(key), kind) for _, key, kind in columns)])
        + " |"
    )


def _header(first: str, columns: Sequence[tuple[str, str, str]]) -> list[str]:
    names = [first, *(name for name, _, _ in columns)]
    return ["| " + " | ".join(names) + " |", "|" + "---|" * len(names)]


def common_item_ids(runs: Sequence[list[ItemOutcome]]) -> set[str]:
    """모든 실행에서 막히지 않은 질문 ID."""
    sets = [{o.id for o in outcomes if o.status != "blocked"} for outcomes in runs]
    return set.intersection(*sets) if sets else set()


def summary_table(results: Sequence[dict[str, Any]], *, common: bool = False) -> str:
    runs = [load_outcomes(r) for r in results]
    keep = common_item_ids(runs) if common else None
    lines = _header("run", SUMMARY_COLUMNS)
    for result, outcomes in zip(results, runs, strict=True):
        if keep is not None:
            outcomes = [o for o in outcomes if o.id in keep]
        threshold = result.get("config", {}).get("abstain_threshold")
        lines.append(
            _row(result["name"], aggregate(outcomes, abstain_threshold=threshold), SUMMARY_COLUMNS)
        )
    return "\n".join(lines)


def category_table(result: dict[str, Any], *, item_ids: set[str] | None = None) -> str:
    outcomes = load_outcomes(result)
    if item_ids is not None:
        outcomes = [o for o in outcomes if o.id in item_ids]
    threshold = result.get("config", {}).get("abstain_threshold")
    lines = _header("category", CATEGORY_COLUMNS)
    for category, metrics in per_category(outcomes, abstain_threshold=threshold).items():
        lines.append(_row(category, metrics, CATEGORY_COLUMNS))
    return "\n".join(lines)


def abstain_table(results: Sequence[dict[str, Any]]) -> str:
    cols = (
        ("threshold", "abstain_threshold", "f"),
        ("abstain recall", "abstain_recall", "f"),
        ("abstain precision", "abstain_precision", "f"),
        ("false abstain", "false_abstain_rate", "f"),
        ("top-score AUROC", "top_score_auroc", "f"),
    )
    lines = _header("run", cols)
    for result in results:
        lines.append(_row(result["name"], result["metrics"], cols))
    return "\n".join(lines)


def blocked_list(result: dict[str, Any]) -> str:
    rows = [o for o in load_outcomes(result) if o.status == "blocked"]
    if not rows:
        return "(none)"
    return "\n".join(f"- {o.id} ({o.category}): {o.blocked_reason}" for o in rows)


def render(results: Sequence[dict[str, Any]], *, common: bool) -> str:
    parts = [
        "## Summary" + (" (common scored items)" if common else ""),
        summary_table(results, common=common),
    ]
    keep = common_item_ids([load_outcomes(r) for r in results]) if common else None
    for result in results:
        parts += [f"### {result['name']} by category", category_table(result, item_ids=keep)]
    parts += ["## Unanswerable / abstention", abstain_table(results)]
    return "\n\n".join(parts) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="평가 결과를 마크다운 표로")
    parser.add_argument("results", nargs="+")
    parser.add_argument("--common", action="store_true", help="모든 실행에서 채점된 질문만")
    parser.add_argument("--out", help="파일로 저장")
    args = parser.parse_args(argv)
    text = render(iter_result_files(args.results), common=args.common)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
