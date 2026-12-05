"""여러 평가 결과(임베더·저장 형식·검색 방식)를 한 표로 비교하고, 차이의 부트스트랩 신뢰구간을 낸다.

    python -m housing_rag.eval.compare eval/results/emb-*-hybrid.json \\
        eval/results/emb-*-vector.json \\
        --baseline eval/results/emb-hashing256-vector-hybrid.json \\
        --baseline eval/results/emb-hashing256-vector-vector.json \\
        --out eval/results/embedding-compare.md

- 모든 실행에서 채점된(scored) 질문만 모아 다시 계산한다(report --common과 같다).
- 차이 신뢰구간: 질문 단위 짝지은 부트스트랩. 같은 질문 집합을 복원 추출(resamples번, 고정
  seed)해 두 실행의 평균 차이(R@10, MRR@10)를 다시 계산하고, 2.5·97.5 백분위(NumPy 기본과 같은
  선형 보간)를 95% 구간으로 쓴다. 표본 평균은 math.fsum으로 더하고 반올림해 부동소수 잡음(참값
  0이 8e-19가 되는 것)이 "0 제외" 판정을 뒤집지 않게 한다. 질문 69개짜리 평가에서 차이가
  우연인지 가늠하려는 것이다. 구간이 0을 걸치거나 닿으면 "차이를 주장할 수 없다"로 읽는다.
- 각 실행은 검색 방식(config.retriever.mode)이 같은 baseline과 비교한다. 상위 두 임베딩
  모델(모델마다 R@10, 동점이면 MRR@10이 가장 좋은 실행 하나)은 검색 방식마다 따로 비교한다(모델
  효과와 검색 방식 효과가 섞이지 않게). 방식을 가리지 않은 '모델별 최고 실행' 비교는 방식이
  섞인다고 표시한 참고 정보로만 남긴다. --pair로 준 쌍끼리도 비교한다.
- 말뭉치 청킹 소스 해시가 실행마다 다르면 경고한다(같은 말뭉치가 아니면 비교가 흐려진다).
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from housing_rag.eval.metrics import (
    ItemOutcome,
    aggregate,
    per_category,
    recall_at,
    reciprocal_rank,
)
from housing_rag.eval.report import common_item_ids, fmt
from housing_rag.eval.runner import load_outcomes

DEFAULT_RESAMPLES = 1000
DEFAULT_SEED = 20261205
MIB = 1024 * 1024

PerItem = Callable[[ItemOutcome], float]
Run = tuple[dict[str, Any], list[ItemOutcome]]
DIFF_METRICS: dict[str, PerItem] = {
    "R@10": lambda o: recall_at(o, 10),
    "MRR@10": lambda o: reciprocal_rank(o, 10),
}


@dataclass(frozen=True)
class DiffCI:
    metric: str
    a: str
    b: str
    n: int
    mean_a: float
    mean_b: float
    diff: float  # mean_a - mean_b
    lo: float
    hi: float
    share_le_zero: float  # 부트스트랩 표본 중 차이 <= 0 비율 (a가 낫지 않을 가능성의 대략치)

    @property
    def excludes_zero(self) -> bool:
        """구간이 0을 엄격히 벗어나는가. 끝점이 (반올림 뒤) 정확히 0이면 닿은 것이라 False."""
        return self.lo > 0 or self.hi < 0

    def to_json(self) -> dict[str, Any]:
        return {**self.__dict__, "excludes_zero": self.excludes_zero}


def paired_bootstrap(
    a: Sequence[float],
    b: Sequence[float],
    *,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> tuple[float, float, float, float]:
    """짝지은 값 a[i], b[i]의 평균 차이 (diff, lo, hi, share_le_zero). 95% 백분위 구간."""
    if len(a) != len(b):
        raise ValueError(f"짝 길이가 다르다: {len(a)} != {len(b)}")
    n = len(a)
    if n == 0:
        raise ValueError("빈 표본")
    if resamples < 1:
        raise ValueError("resamples는 1 이상이어야 한다")
    deltas = [x - y for x, y in zip(a, b, strict=True)]
    rng = random.Random(seed)
    means = sorted(
        exact_mean([deltas[rng.randrange(n)] for _ in range(n)]) for _ in range(resamples)
    )
    lo = percentile(means, 2.5)
    hi = percentile(means, 97.5)
    share = sum(1 for m in means if m <= 0) / resamples
    return exact_mean(deltas), lo, hi, share


MEAN_DECIMALS = 12  # 지표 값(0~1, 분모가 작은 분수)의 평균에는 충분하고, 부동소수 잡음은 지운다


def exact_mean(values: Sequence[float]) -> float:
    """fsum으로 더한 평균을 MEAN_DECIMALS 자리로 반올림한다.

    참값이 0인 평균이 1e-19 같은 잡음이 되어 "0 제외" 판정을 뒤집지 않게 한다.
    """
    return round(math.fsum(values) / len(values), MEAN_DECIMALS) + 0.0  # -0.0 → 0.0


def percentile(sorted_values: Sequence[float], q: float) -> float:
    """정렬된 값의 q 백분위(0~100).

    NumPy 기본(method='linear')과 같은 선형 보간이라 2.5와 97.5 백분위가 양끝에서 대칭이다.
    """
    if not sorted_values:
        raise ValueError("빈 표본")
    pos = (len(sorted_values) - 1) * q / 100
    i = math.floor(pos)
    j = min(i + 1, len(sorted_values) - 1)
    frac = pos - i
    value = sorted_values[i] + (sorted_values[j] - sorted_values[i]) * frac
    return round(value, MEAN_DECIMALS) + 0.0


def diff_ci(
    metric: str,
    a: tuple[str, list[ItemOutcome]],
    b: tuple[str, list[ItemOutcome]],
    item_ids: set[str],
    *,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
) -> DiffCI:
    per_item = DIFF_METRICS[metric]
    a_by = {o.id: o for o in a[1] if o.status == "scored" and o.id in item_ids}
    b_by = {o.id: o for o in b[1] if o.status == "scored" and o.id in item_ids}
    ids = sorted(a_by.keys() & b_by.keys())
    va = [per_item(a_by[i]) for i in ids]
    vb = [per_item(b_by[i]) for i in ids]
    diff, lo, hi, share = paired_bootstrap(va, vb, resamples=resamples, seed=seed)
    return DiffCI(
        metric=metric,
        a=a[0],
        b=b[0],
        n=len(ids),
        mean_a=exact_mean(va),
        mean_b=exact_mean(vb),
        diff=diff,
        lo=lo,
        hi=hi,
        share_le_zero=share,
    )


# ---------------------------------------------------------------------------
# 결과 파일에서 비교용 행 만들기
# ---------------------------------------------------------------------------


def model_of(result: dict[str, Any]) -> str:
    emb = result.get("config", {}).get("embedding") or {}
    return str(emb.get("model") or emb.get("provider") or result["name"])


def mode_of(result: dict[str, Any]) -> str:
    return str(result.get("config", {}).get("retriever", {}).get("mode", ""))


def config_label(result: dict[str, Any]) -> str:
    """사람이 읽는 임베딩 설정 이름: 공급자 모델 차원 저장형식."""
    emb = result.get("config", {}).get("embedding") or {}
    if not emb:
        return result["name"]
    model = emb.get("model") or emb.get("provider") or "?"
    return f"{model} {emb.get('dimension')} {emb.get('storage')}"


def cost_cell(result: dict[str, Any]) -> str:
    """말뭉치 임베딩 비용: 캐시 namespace별 누적 장부(run.update_ledger)의 실제 토큰·비용."""
    emb = result.get("config", {}).get("embedding") or {}
    provider = emb.get("provider")
    if provider in (None, "HashingEmbedder"):
        return "$0 (hash)"
    ledger = emb.get("corpus_ledger")
    if provider == "local":
        seconds = (ledger or {}).get("embed_seconds")
        return f"$0 API, CPU {seconds / 60:.0f} min" if seconds else "$0 API (local CPU)"
    if not ledger or not ledger.get("input_tokens"):
        return "unknown"
    cost = ledger.get("cost_usd")
    cost_text = "?" if cost is None else f"${cost:.4f}"
    return f"{ledger['input_tokens']:,} tok / {cost_text}"


def size_cells(result: dict[str, Any]) -> tuple[str, str, str]:
    stats = result.get("config", {}).get("corpus", {}).get("storage_stats") or {}
    if not stats:
        return "–", "–", "–"
    per_chunk = stats.get("bytes_per_chunk_total")
    return (
        f"{stats['vector_index_bytes'] / MIB:.1f}",
        f"{stats['table_total_bytes'] / MIB:.1f}",
        "–" if per_chunk is None else f"{per_chunk / 1024:.1f}",
    )


def chunking_fingerprints(results: Sequence[dict[str, Any]]) -> set[str]:
    return {
        str(r.get("config", {}).get("corpus", {}).get("chunking_fingerprint"))
        for r in results
        if r.get("config", {}).get("corpus")
    }


MAIN_COLUMNS = (
    ("R@1", "recall@1"),
    ("R@3", "recall@3"),
    ("R@5", "recall@5"),
    ("R@10", "recall@10"),
    ("MRR@10", "mrr@10"),
    ("nDCG@10", "ndcg@10"),
    ("forbidden@10", "forbidden_hit_rate@10"),
    ("abstain AUROC", "top_score_auroc"),
)


def _ms(metrics: dict[str, Any], a: str, b: str) -> str:
    return f"{fmt(metrics.get(a), 'ms')} / {fmt(metrics.get(b), 'ms')}"


def main_table(
    results: Sequence[dict[str, Any]], outcomes: Sequence[list[ItemOutcome]], keep: set[str]
) -> tuple[str, list[dict[str, Any]]]:
    header = [
        "config",
        "retriever",
        *(name for name, _ in MAIN_COLUMNS),
        "p50/p95 ms (search only)",
        "p50/p95 ms (incl. query embed)",
        "corpus embedding cost",
        "HNSW MB",
        "table MB",
        "KB/chunk",
    ]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    rows: list[dict[str, Any]] = []
    for result, items in zip(results, outcomes, strict=True):
        threshold = result.get("config", {}).get("abstain_threshold")
        kept = [o for o in items if o.id in keep]
        m = aggregate(kept, abstain_threshold=threshold)
        hnsw, table, per_chunk = size_cells(result)
        cells = [
            config_label(result),
            f"pg-{mode_of(result)}",
            *(fmt(m.get(key), "f") for _, key in MAIN_COLUMNS),
            _ms(m, "search_p50_ms", "search_p95_ms"),
            _ms(m, "latency_p50_ms", "latency_p95_ms"),
            cost_cell(result),
            hnsw,
            table,
            per_chunk,
        ]
        lines.append("| " + " | ".join(cells) + " |")
        rows.append({"name": result["name"], "config": config_label(result), "metrics": m})
    return "\n".join(lines), rows


def category_compare(
    pair: Sequence[tuple[dict[str, Any], list[ItemOutcome]]], keep: set[str]
) -> str:
    per = [
        per_category([o for o in items if o.id in keep], abstain_threshold=None)
        for _, items in pair
    ]
    names = [f"{config_label(r)} pg-{mode_of(r)}" for r, _ in pair]
    header = ["category", "n", *(f"R@10 {n}" for n in names), *(f"MRR@10 {n}" for n in names)]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for category in per[0]:
        n = per[0][category]["items_scored"]
        if not n:
            continue
        cells = [category, str(n)]
        cells += [fmt(p.get(category, {}).get("recall@10"), "f") for p in per]
        cells += [fmt(p.get(category, {}).get("mrr@10"), "f") for p in per]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def signed(x: float) -> str:
    """부호 붙은 3자리. 0이 아닌데 3자리에서 0으로 보이는 값은 유효숫자 두 자리로 적는다.

    "[+0.000, …] excl. 0 = yes"처럼 0에 닿은 것처럼 보이는데 실제로는 양수인 끝점을 드러낸다.
    """
    if x != 0 and round(x, 3) == 0:
        return f"{x:+.2g}"
    return f"{x:+.3f}"


def ci_table(cis: Sequence[DiffCI]) -> str:
    header = ["A", "B", "metric", "n", "A", "B", "A−B", "95% CI", "excl. 0", "P(Δ≤0)"]
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    for c in cis:
        lines.append(
            "| "
            + " | ".join(
                [
                    c.a,
                    c.b,
                    c.metric,
                    str(c.n),
                    f"{c.mean_a:.3f}",
                    f"{c.mean_b:.3f}",
                    signed(c.diff),
                    f"[{signed(c.lo)}, {signed(c.hi)}]",
                    "yes" if c.excludes_zero else "no",
                    f"{c.share_le_zero:.3f}",
                ]
            )
            + " |"
        )
    return "\n".join(lines)


def compare(
    results: Sequence[dict[str, Any]],
    baselines: Sequence[dict[str, Any]],
    *,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
    pairs: Sequence[tuple[str, str]] = (),
) -> tuple[str, dict[str, Any]]:
    """마크다운 보고서와 JSON 요약을 만든다. baselines도 표에 들어간다(앞에).

    pairs: 추가로 비교할 (실행 이름 A, 실행 이름 B) 쌍.
    """
    names_seen: set[str] = set()
    ordered: list[dict[str, Any]] = []
    for r in [*baselines, *results]:
        if r["name"] not in names_seen:
            names_seen.add(r["name"])
            ordered.append(r)
    outcomes = [load_outcomes(r) for r in ordered]
    keep = common_item_ids(outcomes)  # 모든 실행에서 막히지 않은 질문 (답 없는 질문 포함)
    table, rows = main_table(ordered, outcomes, keep)
    scored_ids = {o.id for o in outcomes[0] if o.id in keep and o.status == "scored"}
    by_name = {r["name"]: (r, o) for r, o in zip(ordered, outcomes, strict=True)}

    def label(r: dict[str, Any]) -> str:
        return f"{config_label(r)} pg-{mode_of(r)}"

    cis: list[DiffCI] = []
    baseline_names = {b["name"] for b in baselines}
    by_mode = {mode_of(b): b for b in baselines}
    for r in ordered:
        if r["name"] in baseline_names:
            continue
        base = by_mode.get(mode_of(r))
        if base is None:
            continue
        for metric in DIFF_METRICS:
            cis.append(
                diff_ci(
                    metric,
                    (label(r), by_name[r["name"]][1]),
                    (label(base), by_name[base["name"]][1]),
                    scored_ids,
                    resamples=resamples,
                    seed=seed,
                )
            )

    ranked = sorted(
        (row for row in rows if row["name"] not in baseline_names),
        key=lambda row: (row["metrics"]["recall@10"] or 0.0, row["metrics"]["mrr@10"] or 0.0),
        reverse=True,
    )

    def top_two_models(candidates: Sequence[dict[str, Any]]) -> list[Run]:
        # 상위 두 '임베딩 모델': 모델마다 가장 좋은 실행 하나씩. 같은 벡터의 vector/halfvec 쌍은
        # 순위가 같아 상위 둘을 차지하면 비교가 무의미해진다.
        best_per_model: dict[str, dict[str, Any]] = {}
        for row in candidates:
            best_per_model.setdefault(model_of(by_name[row["name"]][0]), row)
        return [by_name[row["name"]] for row in list(best_per_model.values())[:2]]

    # 방식을 가리지 않은 최고 실행끼리: 모델 효과와 검색 방식 효과가 섞인다(참고용).
    top_two = top_two_models(ranked)
    # 같은 검색 방식 안에서 상위 두 모델: 모델 차이를 주장할 때 쓰는 비교.
    top_two_by_mode: dict[str, list[Run]] = {}
    for mode in dict.fromkeys(mode_of(by_name[row["name"]][0]) for row in ranked):
        pair = top_two_models([r for r in ranked if mode_of(by_name[r["name"]][0]) == mode])
        if len(pair) == 2:
            top_two_by_mode[mode] = pair

    def pair_cis(
        a: dict[str, Any], b: dict[str, Any], name: Callable[[dict[str, Any]], str] = label
    ) -> list[DiffCI]:
        return [
            diff_ci(
                metric,
                (name(a), by_name[a["name"]][1]),
                (name(b), by_name[b["name"]][1]),
                scored_ids,
                resamples=resamples,
                seed=seed,
            )
            for metric in DIFF_METRICS
        ]

    mode_cis = {mode: pair_cis(a[0], b[0]) for mode, (a, b) in top_two_by_mode.items()}
    top_cis = pair_cis(top_two[0][0], top_two[1][0]) if len(top_two) == 2 else []
    extra_cis: list[DiffCI] = []
    for a_name, b_name in pairs:
        if a_name not in by_name or b_name not in by_name:
            raise ValueError(f"--pair 실행 이름을 찾지 못했다: {a_name}, {b_name}")
        # 사용자가 고른 쌍은 실행 이름으로 적는다. 임베딩 설정 이름은 같은 임베딩의 두 실행
        # (예: 키워드 질의 손잡이만 다른 실행)을 가르지 못한다.
        extra_cis += pair_cis(by_name[a_name][0], by_name[b_name][0], lambda r: r["name"])

    parts = [
        "# Embedding comparison",
        f"Items: {len(scored_ids)} scored + "
        f"{len(keep) - len(scored_ids)} unanswerable (common to all runs). "
        f"Bootstrap: {resamples} paired resamples over scored items, seed {seed}.",
    ]
    fingerprints = chunking_fingerprints(ordered)
    if len(fingerprints) > 1:
        parts.append(
            "**Warning: runs used different chunking sources** "
            f"({', '.join(sorted(fingerprints))}). The corpora are not identical."
        )
    parts += ["## Summary", table]
    for mode, pair in top_two_by_mode.items():
        parts += [
            f"## Per category (top two embedding models, pg-{mode})",
            category_compare(pair, keep),
        ]
    if not top_two_by_mode and len(top_two) == 2:
        parts += [
            "## Per category (top two embedding models, best run each, mixes retriever modes)",
            category_compare(top_two, keep),
        ]
    parts += ["## Differences vs baseline (same retriever mode)", ci_table(cis)]
    for mode, mode_ci in mode_cis.items():
        parts += [
            f"## Top two embedding models, same retriever mode (pg-{mode})",
            ci_table(mode_ci),
        ]
    if top_cis:
        parts += [
            "## Best run per model, any retriever mode (mixes model and retriever-mode effects)",
            "Reference only: when the two runs use different retriever modes, this difference "
            "is not a model difference. Use the same-mode tables above for model claims.",
            ci_table(top_cis),
        ]
    if extra_cis:
        parts += ["## Other pairs", ci_table(extra_cis)]
    summary = {
        "items_scored": len(scored_ids),
        "resamples": resamples,
        "seed": seed,
        "chunking_fingerprints": sorted(fingerprints),
        "runs": [{"name": row["name"], "config": row["config"], **row["metrics"]} for row in rows],
        "top_two_by_mode": {
            mode: [r["name"] for r, _ in pair] for mode, pair in top_two_by_mode.items()
        },
        "top_two_by_mode_diff": {
            mode: [c.to_json() for c in mode_ci] for mode, mode_ci in mode_cis.items()
        },
        "top_two": [r["name"] for r, _ in top_two],
        "top_two_mixes_modes": len({mode_of(r) for r, _ in top_two}) > 1,
        "vs_baseline": [c.to_json() for c in cis],
        "top_two_diff": [c.to_json() for c in top_cis],
        "pairs": [c.to_json() for c in extra_cis],
    }
    return "\n\n".join(parts) + "\n", summary


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="임베딩 설정 비교 표와 부트스트랩 신뢰구간")
    parser.add_argument("results", nargs="+")
    parser.add_argument(
        "--baseline", action="append", default=[], help="기준 결과 (검색 방식별로 하나씩)"
    )
    parser.add_argument(
        "--pair", action="append", default=[], help="추가 비교 쌍 '실행A,실행B' (결과 name)"
    )
    parser.add_argument("--resamples", type=int, default=DEFAULT_RESAMPLES)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED)
    parser.add_argument("--out", help="마크다운 저장 경로 (.json 요약도 같은 이름으로)")
    args = parser.parse_args(argv)

    def read(path: str) -> dict[str, Any]:
        return json.loads(Path(path).read_text(encoding="utf-8"))

    text, summary = compare(
        [read(p) for p in args.results],
        [read(p) for p in args.baseline],
        resamples=args.resamples,
        seed=args.seed,
        pairs=[tuple(p.split(",", 1)) for p in args.pair],  # type: ignore[misc]
    )
    if args.out:
        out = Path(args.out)
        out.write_text(text, encoding="utf-8")
        out.with_suffix(".json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
