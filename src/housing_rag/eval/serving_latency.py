"""서빙 경로 검색 지연 (실규모): 공고 범위 없이 HybridNoticeSearch.search를 서비스와 같게 부른다.

    python -m housing_rag.eval.serving_latency --schema public --name serving-latency-1y

무엇을 재나
- 질문: 금본 데이터셋에서 고르게 n_gold개(질문 ID 순으로 같은 간격) + 전국 단위의 넓은 질문
  (BROAD_QUESTIONS). 공고 범위(공고 ID 필터)는 쓰지 않는다(서비스 검색 도구에 없다).
- 모드: keyword, vector, hybrid. 서비스와 같은 기본값(HybridNoticeSearch(conn, embedder),
  KeywordOptions 기본, k=5)으로 search()를 부른다 (정정 이력 조회까지 포함).
- 질의 벡터: 실제 임베더(기본 OpenAI, 설정은 .env)로 질문마다 한 번 만들고, 재는 동안에는 그
  벡터를 돌려주는 FixedEmbedder를 쓴다. 그래서 지연은 DB 시간(+파이썬 처리)이고, 임베딩 API
  지연은 embed_ms로 따로 적는다.
- 지연: 질문마다 첫 호출(first) 1회, 이어서 repeat회의 중앙값(warm). 질문 전체의 p50/p95.
- 키워드 갈래: 계획(토큰 개수만), 걸린 행 수(matched: 고른 토큰 GIN 조건에 맞는 검색 범위 행),
  순위 매긴 행 수(ranked = min(matched, candidate_cap)), 결과(searched/skipped/timeout).
- EXPLAIN (ANALYZE, BUFFERS): 걸린 행이 중앙값인 질문, 최대인 질문, 넓은 질문 하나의 키워드·벡터
  질의. 같은 질문에 옛 질의(모든 토큰 OR, 시간 상한 없음)의 지연·걸린 행도 참고로 잰다
  (--baseline-all, 질문당 수십 초 걸릴 수 있다).

결과의 질문별 행에는 질문 문구·토큰을 남기지 않는다 (질문 ID와 개수만). 넓은 질문 문구는 이
모듈 상수다. JSON의 EXPLAIN 원문에는 tsquery 토큰이 그대로 들어 있다(금본·고정 질문이라 사용자
입력이 아니다); .md 요약은 조건·정렬 키 줄을 뺀다.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from housing_rag.eval.dataset import EvalItem, load_dataset

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"
MODES: tuple[str, ...] = ("keyword", "vector", "hybrid")
SERVING_K = 5  # agent.graph 기본 evidence_k

# 전국 단위의 넓은 질문 (지역·단지 이름이 없어 흔한 토큰이 많다)
BROAD_QUESTIONS: tuple[tuple[str, str], ...] = (
    ("n01", "청약 일정"),
    ("n02", "신혼부부 특별공급 소득 기준"),
    ("n03", "서울 분양가"),
    ("n04", "생애최초 특별공급 자격 요건이 뭐예요?"),
    ("n05", "다자녀 가구 특별공급 배점 기준"),
    ("n06", "무주택 세대구성원 요건"),
    ("n07", "전매제한 기간이 어떻게 되나요"),
    ("n08", "경기도 공공분양 입주자 모집공고"),
)


@dataclass(frozen=True)
class Question:
    id: str
    text: str
    kind: str  # 'gold' | 'broad'


def select_questions(items: Sequence[EvalItem], n_gold: int) -> list[Question]:
    """금본에서 ID 순으로 같은 간격 n_gold개 + 넓은 질문 전부."""
    if n_gold < 0:
        raise ValueError("n_gold는 0 이상")
    ordered = sorted(items, key=lambda item: item.id)
    n_gold = min(n_gold, len(ordered))
    picks = sorted({int(i * len(ordered) / n_gold) for i in range(n_gold)}) if n_gold else []
    gold = [Question(ordered[i].id, ordered[i].question, "gold") for i in picks]
    return gold + [Question(qid, text, "broad") for qid, text in BROAD_QUESTIONS]


class FixedEmbedder:
    """미리 만든 질의 벡터를 돌려준다 (지연에서 임베딩 API 시간을 뺀다)."""

    def __init__(self, vectors: dict[str, list[float]], dimension: int) -> None:
        self._vectors = vectors
        self.dimension = dimension

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self._vectors[text] for text in texts]


def quantiles(values: Sequence[float]) -> dict[str, float | None]:
    """p50(중앙값)·p95(가장 가까운 순위)·max·mean."""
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


def _timed(fn: Callable[[], Any]) -> float:
    started = time.perf_counter()
    fn()
    return (time.perf_counter() - started) * 1000


def _matched_count(conn: Any, plan: Any) -> int:
    from housing_rag.eval.keyword_cost import _matched_sql
    from housing_rag.store.tokenize import tsquery_at_least

    if plan.skipped:
        return 0
    tokens = plan.match_tokens
    tsquery = tsquery_at_least(tokens, plan.min_match) if plan.strategy == "selective" else None
    if tsquery is None:
        tsquery = " | ".join(tokens)
    row = conn.execute(_matched_sql(), (tsquery,)).fetchone()
    return int(row[0]) if row else 0


def measure(
    conn: Any,
    questions: Sequence[Question],
    vectors: dict[str, list[float]],
    *,
    dim: int,
    repeat: int,
    keyword_options: Any = None,
) -> list[dict[str, Any]]:
    """질문마다 모드별 first/warm 지연과 키워드 계획·행 수."""
    from psycopg.rows import dict_row

    from housing_rag.domain import QueryConditions
    from housing_rag.store.retrieval import HybridNoticeSearch, KeywordReport

    embedder = FixedEmbedder(vectors, dim)
    reports: list[KeywordReport] = []
    searches = {
        mode: HybridNoticeSearch(
            lambda: nullcontext(conn),
            embedder,
            mode=mode,
            keyword_options=keyword_options,
            on_keyword=reports.append,
        )
        for mode in MODES
    }
    rows: list[dict[str, Any]] = []
    for q in questions:
        row: dict[str, Any] = {"id": q.id, "kind": q.kind}
        with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            plan = searches["keyword"].plan_keyword(cur, q.text)
        matched = _matched_count(conn, plan)
        cap = plan.candidate_cap
        row["plan"] = plan.describe()
        row["matched"] = matched
        row["ranked"] = matched if cap is None else min(matched, cap)
        for mode in MODES:

            def call(search: Any = searches[mode], text: str = q.text) -> list[Any]:
                return search.search(text, QueryConditions(), SERVING_K)

            reports.clear()
            started = time.perf_counter()
            results = call()
            first = (time.perf_counter() - started) * 1000
            outcomes = [r.outcome for r in reports]
            warm = [_timed(call) for _ in range(repeat)]
            outcomes += [r.outcome for r in reports[len(outcomes) :]]
            row[mode] = {
                "first_ms": round(first, 1),
                "warm_ms": round(statistics.median(warm), 1) if warm else None,
                "results": len(results),
                "keyword_outcomes": sorted(set(outcomes)),
            }
        rows.append(row)
        print(
            q.id,
            f"matched={matched}",
            " ".join(f"{m}={row[m]['first_ms']}/{row[m]['warm_ms']}ms" for m in MODES),
            flush=True,
        )
    return rows


def summarize(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "questions": len(rows),
        "matched": quantiles([r["matched"] for r in rows]),
        "ranked": quantiles([r["ranked"] for r in rows]),
        "keyword_skipped": sum(1 for r in rows if r["plan"]["skip_reason"]),
        "keyword_timeouts": sum(
            1 for r in rows for m in ("keyword", "hybrid") if "timeout" in r[m]["keyword_outcomes"]
        ),
    }
    for mode in MODES:
        summary[mode] = {
            "first_ms": quantiles([r[mode]["first_ms"] for r in rows]),
            "warm_ms": quantiles(
                [r[mode]["warm_ms"] for r in rows if r[mode]["warm_ms"] is not None]
            ),
        }
    for kind in ("gold", "broad"):
        subset = [r for r in rows if r["kind"] == kind]
        if subset:
            summary[f"hybrid_warm_ms_{kind}"] = quantiles([r["hybrid"]["warm_ms"] for r in subset])
            summary[f"matched_{kind}"] = quantiles([r["matched"] for r in subset])
    return summary


def pick_explain_ids(rows: Sequence[dict[str, Any]]) -> list[str]:
    """걸린 행이 중앙값인 금본 질문, 걸린 행이 가장 많은 질문, 키워드 갈래가 도는 넓은 질문 중
    걸린 행이 가장 많은 것 (중복 없이)."""
    gold = sorted((r for r in rows if r["kind"] == "gold"), key=lambda r: (r["matched"], r["id"]))
    picks: list[str] = []
    if gold:
        picks.append(gold[len(gold) // 2]["id"])
    worst = max(rows, key=lambda r: (r["matched"], r["id"]), default=None)
    if worst is not None and worst["id"] not in picks:
        picks.append(worst["id"])
    broad = [r for r in rows if r["kind"] == "broad" and r["id"] not in picks]
    if broad:
        picks.append(max(broad, key=lambda r: (r["matched"], r["id"]))["id"])
    return picks


def transport_probe(conn: Any, sizes: Sequence[int] = (8000, 10000), repeat: int = 7) -> dict:
    """파라미터 크기별 왕복 시간 중앙값(ms). 질의 벡터 리터럴(512차원 약 10 KB)이 연결 경로에서
    따로 늦는지 본다 (로컬 Docker Desktop에서는 8 KB를 넘는 메시지가 약 44 ms 늦었다)."""
    out: dict[str, float] = {}
    for size in sizes:
        payload = "x" * size
        times = [
            _timed(lambda p=payload: conn.execute("SELECT length(%s::text)", (p,)).fetchone())
            for _ in range(repeat)
        ]
        out[str(size)] = round(statistics.median(times), 2)
    return out


def explain(
    conn: Any, question: Question, vector: list[float], *, keyword_options: Any = None
) -> dict[str, Any]:
    """서비스와 같은 키워드·벡터 질의의 EXPLAIN (ANALYZE, BUFFERS) 텍스트."""
    from psycopg.rows import dict_row

    from housing_rag.domain import QueryConditions
    from housing_rag.store.retrieval import (
        HybridNoticeSearch,
        MetadataFilters,
        build_keyword_query,
        build_vector_query,
        ef_search_statement,
        effective_ef_search,
        vector_candidate_limit,
    )

    search = HybridNoticeSearch(
        lambda: nullcontext(conn),
        FixedEmbedder({question.text: vector}, len(vector)),
        keyword_options=keyword_options,
    )
    candidate_k = max(SERVING_K, search.candidate_k)
    common = dict(
        k=candidate_k,
        filters=MetadataFilters.from_conditions(QueryConditions()),
        filter_mode=search.filter_mode,
        overfetch=search.overfetch,
        current_only=search.current_only,
    )
    out: dict[str, Any] = {"id": question.id}
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        plan = search.plan_keyword(cur, question.text)
        out["plan"] = plan.describe()
        if not plan.skipped:
            source = search.resolve_keyword_source(cur)
            sql, params = build_keyword_query(
                question.text, keyword_source=source, plan=plan, **common
            )
            cur.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params)
            out["keyword"] = [r["QUERY PLAN"] for r in cur.fetchall()]
        storage = search._resolve_storage(cur)
        limit = vector_candidate_limit(candidate_k, search.filter_mode, search.overfetch)
        cur.execute(ef_search_statement(effective_ef_search(search.ef_search, limit)))
        sql, params = build_vector_query(vector, storage=storage, **common)
        cur.execute("EXPLAIN (ANALYZE, BUFFERS) " + sql, params)
        out["vector"] = [r["QUERY PLAN"] for r in cur.fetchall()]
    return out


def baseline_all(conn: Any, question: Question, vector: list[float], dim: int) -> dict[str, Any]:
    """옛 질의(모든 토큰 OR, 상한·시간 제한 없음)의 키워드 지연과 걸린 행 (참고용)."""
    from psycopg.rows import dict_row

    from housing_rag.domain import QueryConditions
    from housing_rag.store.retrieval import HybridNoticeSearch, KeywordOptions

    options = KeywordOptions(strategy="all", timeout_ms=0)
    search = HybridNoticeSearch(
        lambda: nullcontext(conn),
        FixedEmbedder({question.text: vector}, dim),
        mode="keyword",
        keyword_options=options,
    )
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        plan = search.plan_keyword(cur, question.text)
    matched = _matched_count(conn, plan)
    ms = _timed(lambda: search.search(question.text, QueryConditions(), SERVING_K))
    return {"id": question.id, "matched": matched, "keyword_ms": round(ms, 1)}


def explain_summary(lines: Sequence[str], width: int = 150) -> list[str]:
    """EXPLAIN 텍스트를 보고서용으로 줄인다: 긴 조건·정렬 키 줄은 빼고 나머지는 width에서 자른다."""
    drop = ("Sort Key:", "Recheck Cond:", "Index Cond: (chunk_search", "Filter: ((valid_to")
    out = []
    for line in lines:
        if any(k in line for k in drop):
            continue
        out.append(line if len(line) <= width else line[: width - 3] + "...")
    return out


def to_markdown(result: dict[str, Any]) -> str:
    s = result["summary"]
    cfg = result["config"]
    lines = [
        f"# {result['name']}",
        "",
        f"schema `{cfg['schema']}`: chunks n_docs={cfg['n_docs']:,} (searchable), "
        f"questions={s['questions']} (gold {cfg['n_gold']} + broad {len(BROAD_QUESTIONS)}), "
        f"service path HybridNoticeSearch.search(k={SERVING_K}), no notice scope, "
        f"warm = median of {cfg['repeat']} after the first call. "
        "Latency excludes the query-embedding API call (see embed_ms).",
        "",
        "| mode | first p50 / p95 / max ms | warm p50 / p95 / max ms |",
        "|---|---|---|",
    ]

    def q(d: dict[str, Any], keys: Sequence[str] = ("p50", "p95", "max")) -> str:
        return " / ".join(f"{d[k]:,}" if d[k] is not None else "-" for k in keys)

    for mode in MODES:
        lines.append(f"| {mode} | {q(s[mode]['first_ms'])} | {q(s[mode]['warm_ms'])} |")
    lines += [
        "",
        f"- keyword matched rows p50 / p95 / max: {q(s['matched'])}; ranked: {q(s['ranked'])}",
        f"- keyword arm skipped (no rare token): {s['keyword_skipped']}, "
        f"timeouts: {s['keyword_timeouts']}",
    ]
    for kind in ("gold", "broad"):
        if f"hybrid_warm_ms_{kind}" in s:
            lines.append(
                f"- {kind}: hybrid warm ms {q(s[f'hybrid_warm_ms_{kind}'])}, "
                f"matched {q(s[f'matched_{kind}'])}"
            )
    embed = result.get("embed_ms")
    if embed:
        lines.append(
            f"- query embedding API ({cfg['embedder']}) ms p50 / p95: {q(embed, ('p50', 'p95'))}"
        )
    transport = result.get("transport_roundtrip_ms_by_param_bytes")
    if transport:
        lines.append(
            "- round trip by parameter size (bytes: ms): "
            + ", ".join(f"{size}: {ms}" for size, ms in transport.items())
            + " (the 512-d query vector literal is ~10 KB)"
        )
    target = cfg.get("target_hybrid_p95_ms")
    if target:
        p95 = s["hybrid"]["warm_ms"]["p95"]
        verdict = "met" if p95 is not None and p95 < target else "NOT met"
        lines.append(f"- target hybrid warm p95 < {target:,} ms: {verdict} ({p95:,} ms)")
    if result.get("baseline_all"):
        lines += [
            "",
            "## Old query (all tokens OR, no cap, no timeout) for reference",
            "",
            "| id | matched | keyword ms |",
            "|---|---:|---:|",
        ]
        for b in result["baseline_all"]:
            lines.append(f"| {b['id']} | {b['matched']:,} | {b['keyword_ms']:,} |")
    lines += [
        "",
        "## Per question",
        "",
        "| id | kind | match tok | min | matched | ranked "
        "| kw warm | vec warm | hyb first | hyb warm |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in result["items"]:
        lines.append(
            f"| {r['id']} | {r['kind']} | {r['plan']['match_tokens']} | {r['plan']['min_match']} "
            f"| {r['matched']:,} | {r['ranked']:,} | {r['keyword']['warm_ms']} "
            f"| {r['vector']['warm_ms']} | {r['hybrid']['first_ms']} | {r['hybrid']['warm_ms']} |"
        )
    for e in result.get("explain", []):
        lines += [
            "",
            f"## EXPLAIN (ANALYZE, BUFFERS) {e['id']} (matched {e.get('matched', '-')})",
            "",
        ]
        for arm in ("keyword", "vector"):
            if arm in e:
                lines += [f"{arm}:", "", "```", *explain_summary(e[arm]), "```", ""]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    import psycopg

    from housing_rag.eval.run import build_eval_embedders, parse_keyword_options
    from housing_rag.store import repository as repo

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="서빙 경로 검색 지연 (공고 범위 없음)")
    p.add_argument("--schema", default="public")
    p.add_argument("--name", required=True)
    p.add_argument("--dataset", default="eval/datasets/notice_qa_v1.jsonl")
    p.add_argument("--n-gold", type=int, default=32)
    p.add_argument("--repeat", type=int, default=3)
    p.add_argument("--embedder", choices=("openai", "hashing"), default="openai")
    p.add_argument("--keyword-option", action="append", default=[], metavar="NAME=VALUE")
    p.add_argument("--baseline-all", action="store_true", help="EXPLAIN 질문에 옛 질의도 잰다")
    p.add_argument("--target-hybrid-p95-ms", type=int, default=1500)
    p.add_argument("--results-dir", default="eval/results")
    p.add_argument("--database-url", default=os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL))
    args = p.parse_args(argv)
    if not args.schema.isidentifier():
        p.error(f"--schema: {args.schema!r}")

    options = parse_keyword_options("selective", args.keyword_option)
    questions = select_questions(load_dataset(args.dataset), args.n_gold)
    conn = psycopg.connect(args.database_url, autocommit=True)
    try:
        conn.execute(f"SET search_path TO {args.schema}, public")
        spec = repo.embedding_spec(conn, current_schema_only=True)
        if spec is None:
            p.error(f"스키마 {args.schema}에 chunks가 없다")
        stats = repo.search_token_stats(conn)
        embedders = build_eval_embedders(args.embedder, spec.dim)
        vectors: dict[str, list[float]] = {}
        embed_ms: list[float] = []
        for q in questions:  # 질문마다 한 번 (서비스처럼 한 건씩), 캐시 없는 실제 호출
            started = time.perf_counter()
            vectors[q.text] = list(embedders.query.embed([q.text])[0])
            embed_ms.append((time.perf_counter() - started) * 1000)
        rows = measure(
            conn, questions, vectors, dim=spec.dim, repeat=args.repeat, keyword_options=options
        )
        transport = transport_probe(conn)
        by_id = {q.id: q for q in questions}
        explains = []
        baselines = []
        for qid in pick_explain_ids(rows):
            q = by_id[qid]
            entry = explain(conn, q, vectors[q.text], keyword_options=options)
            entry["matched"] = next(r["matched"] for r in rows if r["id"] == qid)
            explains.append(entry)
            if args.baseline_all:
                baselines.append(baseline_all(conn, q, vectors[q.text], spec.dim))
                print("baseline", baselines[-1], flush=True)
    finally:
        conn.close()
    result = {
        "name": args.name,
        "config": {
            "schema": args.schema,
            "embedding": f"{spec.column_type}",
            "embedder": (
                f"{type(embedders.query).__name__}"
                f"({getattr(embedders.query, 'model', '-')}, dim={spec.dim})"
            ),
            "query_embedding_usage": embedders.usage_since(0),
            "n_docs": None if stats is None else stats.n_docs,
            "n_gold": sum(1 for q in questions if q.kind == "gold"),
            "broad_ids": [qid for qid, _ in BROAD_QUESTIONS],
            "repeat": args.repeat,
            "k": SERVING_K,
            "keyword_options": asdict(options),
            "scope": "none (service path HybridNoticeSearch.search, no notice filter)",
            "target_hybrid_p95_ms": args.target_hybrid_p95_ms,
        },
        "embed_ms": quantiles(embed_ms),
        "transport_roundtrip_ms_by_param_bytes": transport,
        "summary": summarize(rows),
        "items": rows,
        "explain": explains,
        "baseline_all": baselines,
    }
    out = Path(args.results_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{args.name}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    path.with_suffix(".md").write_text(to_markdown(result), encoding="utf-8")
    print(to_markdown(result).split("## Per question")[0])
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
