"""키워드 질의 비용: 옛 질의(모든 토큰 OR) vs 고르는 질의(store.retrieval '키워드 질의').

    python -m housing_rag.eval.run --retriever pg-keyword --name tmp --keep-schema   # 스키마 준비
    python -m housing_rag.eval.keyword_cost --schema eval_xxxx --name selective-keyword-cost

이미 적재한 평가 스키마(--keep-schema)에서 질문마다 공고 범위 없이(서비스 경로) 잰다.
- matched: GIN으로 걸리는 행 수 (검색 범위: 게시된 현재 버전의 인용 가능 청크). 옛 질의는 이
  행 전부에 ts_rank_cd(행마다 토큰 함수 재계산)를 매기므로 지연이 이 수에 비례한다.
- ranked: 순위를 매기는 행 수 = min(matched, candidate_cap). 옛 질의는 matched와 같다.
- 지연: HybridNoticeSearch.search_scored(keyword, hybrid) 한 번의 시간. 워밍업 1회 뒤 repeat번의
  중앙값. hybrid의 질의 벡터는 스키마 차원의 HashingEmbedder로 만든다(검색 시간만 잰다; 벡터
  품질은 상관없다).
문서 빈도 표가 없으면 마이그레이션(repository.apply_migrations)이 먼저 센다. 질문 문구·토큰은
결과에 남기지 않는다(질문 ID와 개수만).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any

from housing_rag.eval.dataset import EvalItem, load_dataset

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"


def _matched_sql() -> str:
    from housing_rag.store.repository import citable_section_sql
    from housing_rag.store.schema import keyword_tsvector_sql

    return f"""
SELECT count(*)
  FROM chunks c
  JOIN ingest_batches b ON b.batch_id = c.batch_id
  JOIN serving_pointer sp ON sp.id = 1
 WHERE b.publish_seq <= sp.publish_seq
   AND c.valid_to_version IS NULL
   AND {citable_section_sql("c")}
   AND {keyword_tsvector_sql("c")} @@ to_tsquery('simple', %s)"""


def _quantiles(values: Sequence[float]) -> dict[str, float | None]:
    if not values:
        return {"p50": None, "p95": None, "max": None, "mean": None}
    ordered = sorted(values)
    p95 = ordered[min(len(ordered) - 1, max(0, round(0.95 * len(ordered)) - 1))]
    return {
        "p50": round(statistics.median(ordered), 1),
        "p95": round(p95, 1),
        "max": round(ordered[-1], 1),
        "mean": round(statistics.fmean(ordered), 1),
    }


def measure(
    conn: Any,
    items: Sequence[EvalItem],
    options: dict[str, Any],
    *,
    repeat: int = 3,
    dim: int,
) -> dict[str, Any]:
    """options: 이름 -> KeywordOptions. 질문별 행과 요약을 돌려준다."""
    from contextlib import nullcontext

    from psycopg.rows import dict_row

    from housing_rag.domain import QueryConditions
    from housing_rag.store.embedding import HashingEmbedder
    from housing_rag.store.retrieval import HybridNoticeSearch
    from housing_rag.store.tokenize import tsquery_at_least

    embedder = HashingEmbedder(dim)
    matched_sql = _matched_sql()
    rows: list[dict[str, Any]] = []
    searches = {
        (name, mode): HybridNoticeSearch(
            lambda: nullcontext(conn), embedder, mode=mode, keyword_options=opt
        )
        for name, opt in options.items()
        for mode in ("keyword", "hybrid")
    }
    for item in items:
        row: dict[str, Any] = {"id": item.id}
        for name in options:
            search = searches[(name, "keyword")]
            with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
                plan = search.plan_keyword(cur, item.question)
            entry: dict[str, Any] = {"plan": plan.describe()}
            if plan.skipped:
                entry.update(matched=0, ranked=0)
            else:
                tsquery = tsquery_at_least(plan.match_tokens, plan.min_match)
                count = conn.execute(matched_sql, (tsquery,)).fetchone()
                matched = int(count[0]) if count else 0
                cap = plan.candidate_cap
                entry.update(matched=matched, ranked=matched if cap is None else min(matched, cap))
            for mode in ("keyword", "hybrid"):
                runner = searches[(name, mode)]
                runner.search_scored(item.question, QueryConditions(), k=10)  # 워밍업
                times = []
                for _ in range(repeat):
                    started = time.perf_counter()
                    runner.search_scored(item.question, QueryConditions(), k=10)
                    times.append((time.perf_counter() - started) * 1000)
                entry[f"{mode}_ms"] = round(statistics.median(times), 2)
            row[name] = entry
        rows.append(row)
        print(
            item.id,
            {n: (row[n]["matched"], row[n]["keyword_ms"]) for n in options},
            flush=True,
        )
    return {"items": rows, "summary": summarize(rows, list(options))}


def summarize(rows: Sequence[dict[str, Any]], names: Sequence[str]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for name in names:
        entries = [r[name] for r in rows]
        summary[name] = {
            "matched": _quantiles([e["matched"] for e in entries]),
            "ranked": _quantiles([e["ranked"] for e in entries]),
            "keyword_ms": _quantiles([e["keyword_ms"] for e in entries]),
            "hybrid_ms": _quantiles([e["hybrid_ms"] for e in entries]),
            "skipped": sum(1 for e in entries if e["plan"]["skip_reason"]),
            "fallback": sum(1 for e in entries if e["plan"]["fallback_reason"] == "no_df"),
        }
    if len(names) >= 2:
        base, new = names[0], names[1]
        ratios = [
            r[base]["matched"] / max(r[new]["matched"], 1) for r in rows if r[base]["matched"]
        ]
        summary["reduction"] = {
            "of": f"{base} / {new}",
            "matched_p50_ratio": round(
                summary[base]["matched"]["p50"] / max(summary[new]["matched"]["p50"], 1), 1
            ),
            "ranked_p50_ratio": round(
                summary[base]["ranked"]["p50"] / max(summary[new]["ranked"]["p50"], 1), 1
            ),
            "per_question_ratio": _quantiles(ratios),
            "questions_below_10x": sum(1 for x in ratios if x < 10),
        }
    return summary


def to_markdown(result: dict[str, Any]) -> str:
    names = result["config"]["options"]
    lines = [
        f"# {result['name']}",
        "",
        f"schema chunks n_docs={result['config']['n_docs']}, questions={len(result['items'])}, "
        f"repeat={result['config']['repeat']} (median), unscoped service path",
        "",
        "| strategy | matched p50 / p95 / max | ranked p50 / p95 / max | keyword ms p50 / p95 "
        "| hybrid ms p50 / p95 | skipped |",
        "|---|---|---|---|---|---|",
    ]
    for name in names:
        s = result["summary"][name]

        def q(d: dict[str, Any], keys: Sequence[str] = ("p50", "p95", "max")) -> str:
            return " / ".join(f"{d[k]:,}" if d[k] is not None else "-" for k in keys)

        lines.append(
            f"| {name} | {q(s['matched'])} | {q(s['ranked'])} "
            f"| {q(s['keyword_ms'], ('p50', 'p95'))} | {q(s['hybrid_ms'], ('p50', 'p95'))} "
            f"| {s['skipped']} |"
        )
    reduction = result["summary"].get("reduction")
    if reduction:
        per = reduction["per_question_ratio"]
        lines += [
            "",
            f"reduction ({reduction['of']}): matched p50 {reduction['matched_p50_ratio']}x, "
            f"ranked p50 {reduction['ranked_p50_ratio']}x, per-question matched ratio "
            f"p50 {per['p50']}x, questions below 10x: {reduction['questions_below_10x']}",
        ]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    from housing_rag.eval.retrievers import connect
    from housing_rag.eval.run import parse_keyword_options
    from housing_rag.store import repository as repo

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="키워드 질의 비용 (옛 질의 vs 고르는 질의)")
    p.add_argument("--schema", required=True, help="eval.run --keep-schema로 남긴 스키마")
    p.add_argument("--name", required=True)
    p.add_argument("--dataset", default="eval/datasets/notice_qa_v1.jsonl")
    p.add_argument("--results-dir", default="eval/results")
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--keyword-option", action="append", default=[], metavar="NAME=VALUE")
    p.add_argument("--database-url", default=os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL))
    args = p.parse_args(argv)
    if not args.schema.isidentifier():
        p.error(f"--schema: {args.schema!r}")

    options = {
        "current": parse_keyword_options("all", []),
        "selective": parse_keyword_options("selective", args.keyword_option),
    }
    items = load_dataset(args.dataset)
    conn = connect(args.database_url)
    try:
        conn.execute(f"SET search_path TO {args.schema}, public")
        spec = repo.embedding_spec(conn, current_schema_only=True)
        if spec is None:
            p.error(f"스키마 {args.schema}에 chunks가 없다")
        started = time.perf_counter()
        repo.apply_migrations(conn, spec.dim)  # 문서 빈도가 없으면 센다
        migrate_s = round(time.perf_counter() - started, 2)
        stats = repo.search_token_stats(conn)
        measured = measure(conn, items, options, repeat=args.repeat, dim=spec.dim)
    finally:
        conn.close()
    result = {
        "name": args.name,
        "config": {
            "schema_embedding": spec.column_type,
            "n_docs": None if stats is None else stats.n_docs,
            "migrate_seconds": migrate_s,
            "repeat": args.repeat,
            "options": {name: asdict(opt) for name, opt in options.items()},
            "scope": "none (service path HybridNoticeSearch, no notice filter)",
            "hybrid_query_vector": f"HashingEmbedder({spec.dim}) (timing only)",
        },
        **measured,
    }
    out = Path(args.results_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{args.name}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    path.with_suffix(".md").write_text(to_markdown(result), encoding="utf-8")
    print(to_markdown(result))
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
