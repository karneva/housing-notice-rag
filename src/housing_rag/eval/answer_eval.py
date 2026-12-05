"""최종 답변 품질 평가 하네스 (질문 → 그래프 전체 → 답변 → 자동 채점 + LLM 채점기).

    python -m housing_rag.eval.answer_eval --name full
    python -m housing_rag.eval.answer_eval --name smoke --ids n001,n023,q049 --max-cost-usd 0.4
    python -m housing_rag.eval.answer_eval --name nojudge --types competition_compare --no-judge

흐름
1. 데이터셋(answer_dataset, eval/datasets/answer_eval_v1.jsonl)에서 질문을 고른다
   (--types, --ids, --limit).
2. 비용 추정(질문 수 × (질문당 추정 + 채점기 추정))이 --max-cost-usd를 넘으면 시작하지 않는다.
   실행 중에는 실제 사용량(UsageMeter)을 더해 상한에 닿으면 새 질문을 시작하지 않는다.
3. 그래프를 로컬로 조립한다. .env는 읽기만 하고 고치지 않는다. 프로세스 안에서만
   HOUSING_RAG_DATABASE=local, EMBEDDING_DIM=512를 넣고, NEO4J_URI가 없으면 docker compose의 로컬
   Neo4j를 쓴다. 조립은 composition.build_components와 같은 부품을 쓰되 두 가지가 다르다.
   - 모든 LLM·임베딩 호출에 하나의 UsageMeter를 건다(질문별 비용: llm.usage.collect_usage).
   - 기준일을 데이터셋 as_of로 고정한다: 경쟁률 도구 today, 조건 추출기의 '오늘'(상대 기간 해석).
     composition이 today를 밖으로 내지 않아서 추출기는 _today 속성을 바꿔 고정한다(pin_today).
   하루 비용 상한·호출 제한(api.ops)은 붙이지 않는다(그래프 직접 호출).
4. 질문마다 graph.run → answer_checks.run_checks(결정적) → LLM 채점기(answer_judge, 선택).
   동시 실행은 작게(기본 2). 지연(첫 카드·첫 토막·답변·전체)과 비용을 질문마다 남긴다.
5. 결과: eval/results/answer-eval-v1-<name>.json·.md (검사별·유형별 통과율과 95% 부트스트랩 구간,
   답변 출처, 지연, 비용) + 사람 검토지(채점기 판정 20건, 유형 층화, 고정 seed): .md와 전체
   .csv(채점기 판정 포함), 사람이 채우는 -blind.csv(채점기 판정 없음). 사람 판정이 채워진 검토지는
   덮어쓰지 않는다(전체 실행이면 실행 이름이 붙은 경로에 쓴다).
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import platform
import random
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from housing_rag.eval.answer_checks import (
    CheckResult,
    auto_pass,
    cited_sources,
    record_answer,
    run_checks,
    summarize_sources,
)
from housing_rag.eval.answer_dataset import (
    DEFAULT_DATASET,
    AnswerItem,
    load_answer_dataset,
)
from housing_rag.eval.answer_judge import CRITERIA, JudgeOutput, judge_payload
from housing_rag.eval.compare import DEFAULT_RESAMPLES, DEFAULT_SEED, exact_mean, percentile
from housing_rag.eval.dataset import dataset_hash
from housing_rag.eval.runner import git_state
from housing_rag.eval.serving_latency import quantiles

logger = logging.getLogger("housing_rag.eval.answer_eval")

RESULTS_DIR = Path("eval/results")
RESULT_PREFIX = "answer-eval-v1"
DEFAULT_REVIEW_BASE = RESULTS_DIR / f"{RESULT_PREFIX}-human-review"
DEFAULT_NEO4J_URI = "bolt://localhost:7687"
# docker-compose.yml의 로컬 개발용 Neo4j 비밀번호(NEO4J_AUTH). .env 값이 아니다. 결과에 적지 않는다.
COMPOSE_NEO4J_PASSWORD = "housing-dev-pw"
# 질문당 추정 비용(USD). src/housing_rag/README.md의 실측 $0.012~0.015에 여유를 둔 값.
DEFAULT_EST_COST_PER_QUESTION = 0.02
DEFAULT_EST_JUDGE_COST = 0.012
DEFAULT_MAX_COST_USD = 5.0
DEFAULT_CONCURRENCY = 2
DEFAULT_REVIEW_SIZE = 20
TIMING_FIELDS = ("first_card_ms", "cards_ms", "first_token_ms", "answer_ms", "total_ms")
SELF_PREFERENCE_NOTE = (
    "채점기 모델이 답변 모델과 같다: 자기 선호(self-preference)로 채점기 통과율이 높게 나올 수 "
    "있다. 사람 검토지(20건)의 일치율로 확인한다."
)
JUDGE_EQUALS_GUARD_NOTE = (
    "채점기 모델이 판정 가드 모델과 같다: 채점기 no_judgment 기준이 가드와 같은 맹점을 가질 수 "
    "있다. 다른 모델(--judge-model)로 재거나 사람 검토지의 no_judgment 칸으로 확인한다."
)


# ---------------------------------------------------------------------------
# 로컬 조립 (.env는 읽기만 한다)
# ---------------------------------------------------------------------------


def local_env(env_file: str | None = ".env") -> dict[str, str]:
    """.env + 환경 변수(환경 변수가 이긴다) 사본에 로컬 실행 값을 넣는다. 값은 출력하지 않는다."""
    from housing_rag.composition import normalize_env_values
    from housing_rag.llm.settings import load_env

    env, _changed = normalize_env_values(load_env(env_file))
    env["HOUSING_RAG_DATABASE"] = "local"
    env["EMBEDDING_DIM"] = "512"
    if not (env.get("NEO4J_URI") or "").strip():
        env["NEO4J_URI"] = DEFAULT_NEO4J_URI
        env.setdefault("NEO4J_PASSWORD", COMPOSE_NEO4J_PASSWORD)
    return env


@dataclass
class LocalTools:
    config: Any  # composition.ServingConfig
    pool: Any
    competition: Any
    commute: Any
    data_version: Any
    closers: list[Callable[[], None]] = field(default_factory=list)

    @property
    def conn_factory(self) -> Callable[[], Any]:
        return self.pool.connection


@contextmanager
def open_local_tools(env: Mapping[str, str], *, as_of: date) -> Iterator[LocalTools]:
    """로컬 DB 풀, 기준일을 고정한 경쟁률 도구, 통근 도구(Neo4j), 데이터 기준일 도구."""
    from housing_rag.composition import (
        NotConfiguredCommuteTool,
        PostgresCompetitionTool,
        PostgresPool,
        ServingConfig,
        neo4j_commute_tool,
    )
    from housing_rag.store.repository import PublishedDataVersion

    config = ServingConfig.from_env(env)
    if config.mode != "postgres" or config.database_url is None:
        raise SystemExit("로컬 DB 주소(DATABASE_URL)가 없다: docker compose up -d 후 .env 확인")
    pool = PostgresPool(config.database_url, config)
    closers: list[Callable[[], None]] = [pool.close]
    commute = neo4j_commute_tool(config)
    if commute is None:
        commute = NotConfiguredCommuteTool()
    else:
        closers.append(commute.close)
    tools = LocalTools(
        config=config,
        pool=pool,
        competition=PostgresCompetitionTool(
            pool.connection, today=lambda: as_of, settings=config.competition
        ),
        commute=commute,
        data_version=PublishedDataVersion(pool.connection),
        closers=closers,
    )
    try:
        yield tools
    finally:
        for close in reversed(tools.closers):
            with suppress(Exception):
                close()


def pin_today(obj: Any, as_of: date, _seen: set[int] | None = None) -> list[str]:
    """추출기의 '오늘'을 as_of로 고정한다(_today 속성, 대체 추출기 _fallback까지).

    돌려주는 값은 고정한 클래스 이름 목록이다.
    """
    seen = _seen if _seen is not None else set()
    if obj is None or id(obj) in seen:
        return []
    seen.add(id(obj))
    pinned: list[str] = []
    if hasattr(obj, "_today"):
        obj._today = lambda: as_of
        pinned.append(type(obj).__name__)
    pinned += pin_today(getattr(obj, "_fallback", None), as_of, seen)
    return pinned


def assert_today_pinned(
    extractor: Any, pinned_extractor: Sequence[str], fallback: Any, pinned_fallback: Sequence[str]
) -> None:
    """조건 추출기와 그래프의 대체 추출기가 모두 기준일로 고정됐는지 확인한다."""
    problems = []
    if type(extractor).__name__ not in pinned_extractor:
        problems.append(f"조건 추출기 {type(extractor).__name__}")
    if fallback is None:
        problems.append("그래프 대체 추출기(_fallback_extractor)가 없다")
    elif type(fallback).__name__ not in pinned_fallback:
        problems.append(f"대체 추출기 {type(fallback).__name__}")
    if problems:
        raise RuntimeError(
            "기준일을 고정하지 못했다(_today 속성): "
            + ", ".join(problems)
            + ". agent.conditions·agent.graph의 속성 이름이 바뀌었는지 확인"
        )


@dataclass
class EvalGraph:
    graph: Any
    evidence: Any
    info: dict[str, Any]
    meter: Any
    settings: Any
    closers: list[Callable[[], None]] = field(default_factory=list)

    def close(self) -> None:
        for close in reversed(self.closers):
            with suppress(Exception):
                close()


def build_eval_graph(env: Mapping[str, str], tools: LocalTools, *, as_of: date) -> EvalGraph:
    """composition.build_components와 같은 부품으로 그래프를 만든다(위 docstring 3)."""
    from housing_rag.agent.answer import build_answer_composer
    from housing_rag.agent.graph import AskGraph
    from housing_rag.agent.guard import build_judgment_guard, guard_error_kind, misconfigured_guard
    from housing_rag.composition import (
        LazyEvidenceTool,
        ServingConfigError,
        check_stored_embedding,
        embedding_config_error,
        serving_llm_env,
        serving_query_embedder,
        stored_embedding_meta,
        warmup_search,
    )
    from housing_rag.llm.settings import (
        LLMSettings,
        build_embedder,
        build_extractor,
        build_usage_meter,
    )
    from housing_rag.store.notice_catalog import PostgresNoticeResolver
    from housing_rag.store.retrieval import HybridNoticeSearch

    config = tools.config
    settings = LLMSettings.from_env(serving_llm_env(env))
    meter = build_usage_meter(settings)
    closers: list[Callable[[], None]] = []

    extractor = build_extractor(settings, meter=meter)
    try:
        guard = build_judgment_guard(settings, env=env, meter=meter)
    except Exception as exc:
        guard = misconfigured_guard(env, guard_error_kind(exc))
    composer = build_answer_composer(settings, env=env, meter=meter)
    if guard is not None and guard.blocks_answers:
        composer = None

    def build_evidence() -> Any:
        problem = embedding_config_error(settings, config)
        if problem:
            raise ServingConfigError(problem)
        check_stored_embedding(stored_embedding_meta(tools.conn_factory), settings)
        embedder = serving_query_embedder(build_embedder(settings, meter=meter), settings, config)
        close = getattr(embedder, "close", None)
        if callable(close):
            closers.append(close)
        return HybridNoticeSearch(tools.conn_factory, embedder)

    evidence = LazyEvidenceTool(
        build_evidence,
        secrets=config.secrets(),
        warm_search=warmup_search if config.evidence_warmup_search else None,
        cold_after_idle_s=config.evidence_cold_after_idle_s,
    )
    graph = AskGraph(
        extractor=extractor,
        evidence=evidence,
        competition=tools.competition,
        commute=tools.commute,
        settings=config.agent,
        data_version=tools.data_version,
        composer=composer,
        guard=guard,
        resolver=PostgresNoticeResolver(tools.conn_factory),
    )
    closers.append(graph.close)
    # 그래프가 LLM 실패 때 쓰는 규칙 기반 추출기도 같은 기준일로 고정한다(비공개 속성).
    # 비공개 속성에 기대므로 고정이 실제로 됐는지 확인한다: 이름이 바뀌어 조용히 풀리면 상대 기간
    # 질문(n007 '최근 1년', n009 '최근 2년')의 금본이 실행 날짜에 따라 어긋난다.
    fallback = getattr(graph, "_fallback_extractor", None)
    pinned_extractor = pin_today(extractor, as_of)
    pinned_fallback = pin_today(fallback, as_of)
    assert_today_pinned(extractor, pinned_extractor, fallback, pinned_fallback)
    pinned = pinned_extractor + pinned_fallback
    info = {
        "as_of": as_of.isoformat(),
        "today_pinned": pinned + ["PostgresCompetitionTool"],
        "llm_provider": settings.llm_provider,
        "extract_model": settings.openai_extract_model,
        "extract_reasoning_effort": settings.openai_extract_reasoning_effort,
        "answer_model": getattr(composer, "model", None),
        "answer_enabled": composer is not None,
        "embedding": f"{settings.embedding_provider}:{settings.openai_embedding_model}"
        f" dim={settings.embedding_dim}",
        "guard": guard.info() if guard is not None else None,
        "regex_addressed_default": addressed_default_of(guard),
        "agent_settings": {
            "tool_timeout_s": config.agent.tool_timeout_s,
            "extractor_timeout_s": config.agent.extractor_timeout_s,
            "request_budget_s": config.agent.request_budget_s,
            "answer_timeout_s": config.agent.answer_timeout_s,
        },
        "database": config.database_env,
        "commute": "neo4j" if config.neo4j_uri else "not_configured",
        "ops": "none (daily budget / rate limit not applied)",
    }
    return EvalGraph(graph, evidence, info, meter, settings, closers)


def addressed_default_of(guard: Any) -> bool:
    """compose_answer와 같은 규칙 (7) 값: 가드가 있으면 가드가 푼 값, 없으면 켬."""
    return bool(guard.regex_addressed_default) if guard is not None else True


# ---------------------------------------------------------------------------
# 질문 하나 실행
# ---------------------------------------------------------------------------


def usage_summary(records: Sequence[Any], *, fallback_estimate: float = 0.0) -> dict[str, Any]:
    """UsageRecord 목록 → 비용 합계(단가 모르는 호출이 있으면 하한 표시), 작업별 비용·호출 수."""
    by_op: dict[str, float] = defaultdict(float)
    calls: Counter[str] = Counter()
    unknown = 0
    total = 0.0
    tokens = {"input": 0, "output": 0, "cached": 0}
    for r in records:
        calls[r.operation] += 1
        tokens["input"] += r.input_tokens
        tokens["output"] += r.output_tokens
        tokens["cached"] += r.cached_tokens
        if r.cost_usd is None:
            if r.input_tokens or r.output_tokens or r.timed_out:
                unknown += 1
            continue
        by_op[r.operation] += r.cost_usd
        total += r.cost_usd
    return {
        "cost_usd": round(total, 6),
        "cost_is_lower_bound": unknown > 0,
        "budget_cost_usd": round(total + unknown * fallback_estimate, 6),
        "by_operation": {k: round(v, 6) for k, v in sorted(by_op.items())},
        "calls": dict(sorted(calls.items())),
        "tokens": tokens,
    }


def _conditions_json(conditions: Any) -> dict[str, Any] | None:
    if conditions is None:
        return None
    return {
        "region": conditions.region,
        "supply_types": list(conditions.supply_types),
        "period_from": conditions.period_from.isoformat() if conditions.period_from else None,
        "period_to": conditions.period_to.isoformat() if conditions.period_to else None,
        "commute_destination": conditions.commute_destination,
        "wants_competition": conditions.wants_competition,
        "wants_commute": conditions.wants_commute,
    }


def _answer_json(answer: Any) -> dict[str, Any] | None:
    if answer is None:
        return None
    return {
        "text": answer.text,
        "sentences": [
            {"section": s.section, "text": s.text, "citations": list(s.citations)}
            for s in answer.sentences
        ],
        "missing_info": list(answer.missing_info),
    }


def _judge_json(output: JudgeOutput | None, error: str | None, model: str | None) -> Any:
    if output is None and error is None:
        return None
    if output is None:
        return {"model": model, "error": error}
    return {
        "model": model,
        "verdicts": {c: getattr(output, c).verdict == "pass" for c in CRITERIA},
        "reasons": {c: getattr(output, c).reason for c in CRITERIA},
        "unsupported_claims": list(output.faithfulness.unsupported_claims),
    }


async def evaluate_question(
    item: AnswerItem,
    graph: Any,
    *,
    indexed: set[str] | None,
    addressed_default: bool,
    judge: Any = None,
    est_cost: float = DEFAULT_EST_COST_PER_QUESTION,
    est_judge_cost: float = DEFAULT_EST_JUDGE_COST,
) -> dict[str, Any]:
    """그래프 실행 → 결정적 검사 → (선택) LLM 채점. 예외를 올리지 않는다(행의 status·error)."""
    from housing_rag.llm.usage import collect_usage

    row: dict[str, Any] = {
        "id": item.id,
        "type": item.type,
        "question": item.question,
        "intents": list(item.intents),
        "expected_behavior": item.expected_behavior,
        "known_limitation": item.known_limitation,
        "dev_overlap": item.dev_overlap,
        "gold_citable": item.gold_citable,
        "status": "ok",
        "error": None,
    }
    result = None
    with collect_usage() as sink:
        try:
            result = await graph.run(item.question)
        except Exception as exc:  # 요청 예산 초과 등: 그 질문만 실패로 남긴다
            row["status"] = "error"
            row["error"] = type(exc).__name__
    row["usage"] = usage_summary(list(sink), fallback_estimate=est_cost)
    if result is None:
        row["auto_pass"] = False
        row["checks"] = {}
        row["judge"] = None
        row["judge_usage"] = usage_summary([])
        return row

    checks = run_checks(item, result, indexed=indexed, addressed_default=addressed_default)
    answer = result.answer
    cited = cited_sources(answer) if answer is not None else []
    row.update(
        {
            "conditions": _conditions_json(result.conditions),
            "cards": [
                {"kind": c.kind, "status": c.status.value, "error_type": c.error_type}
                for c in result.cards
            ],
            "data_as_of": result.data_as_of.isoformat() if result.data_as_of else None,
            "answer_record": record_answer(result),
            "answer": _answer_json(answer),
            "cited_sources": summarize_sources(cited),
            "checks": {k: v.to_json() for k, v in checks.items()},
            "auto_pass": auto_pass(checks),
            "timings": {f: getattr(result.timings, f) for f in TIMING_FIELDS},
            "tools": [
                {"tool": t.tool, "ms": t.duration_ms, "ok": t.ok, "error_type": t.error_type}
                for t in result.tools_called
            ],
        }
    )
    output: JudgeOutput | None = None
    error: str | None = None
    jrecords: list[Any] = []
    if judge is not None and answer is not None:
        payload = judge_payload(
            question=item.question,
            expected_behavior=item.expected_behavior,
            answer=answer,
            sources=cited,
        )
        with collect_usage() as jsink:
            try:
                output = await asyncio.to_thread(judge.judge, payload)
            except Exception as exc:
                error = type(exc).__name__ + (f":{exc}" if str(exc) else "")
        jrecords = list(jsink)
    row["judge"] = _judge_json(output, error, getattr(judge, "model", None))
    row["judge_usage"] = usage_summary(jrecords, fallback_estimate=est_judge_cost)
    return row


@dataclass
class Budget:
    """비용 상한. 시작 전 추정으로 거절하고, 실행 중에는 쓴 금액이 상한에 닿으면 새 질문을
    막는다."""

    cap_usd: float
    spent_usd: float = 0.0
    stopped: bool = False

    def can_start(self, next_estimate: float) -> bool:
        if self.stopped or self.spent_usd + next_estimate > self.cap_usd:
            self.stopped = True
            return False
        return True

    def add(self, row: Mapping[str, Any]) -> None:
        for key in ("usage", "judge_usage"):
            usage = row.get(key) or {}
            self.spent_usd += float(usage.get("budget_cost_usd") or 0.0)


def estimate_cost(n: int, *, per_question: float, per_judge: float, judge: bool) -> float:
    return round(n * (per_question + (per_judge if judge else 0.0)), 4)


async def run_questions(
    items: Sequence[AnswerItem],
    graph: Any,
    *,
    indexed: set[str] | None,
    addressed_default: bool,
    judge: Any,
    budget: Budget,
    concurrency: int = DEFAULT_CONCURRENCY,
    est_cost: float = DEFAULT_EST_COST_PER_QUESTION,
    est_judge_cost: float = DEFAULT_EST_JUDGE_COST,
    on_row: Callable[[dict[str, Any]], None] | None = None,
) -> list[dict[str, Any]]:
    """질문을 동시에 concurrency개까지 돌린다. 결과는 입력 순서.

    상한에 닿으면 남은 질문은 status=skipped_cost_cap으로 남긴다.
    """
    sem = asyncio.Semaphore(max(1, concurrency))
    per_q = est_cost + (est_judge_cost if judge is not None else 0.0)
    rows: dict[str, dict[str, Any]] = {}
    lock = asyncio.Lock()

    async def one(item: AnswerItem) -> None:
        async with sem:
            async with lock:
                if not budget.can_start(per_q):
                    rows[item.id] = {
                        "id": item.id,
                        "type": item.type,
                        "question": item.question,
                        "status": "skipped_cost_cap",
                    }
                    return
                # 진행 중 질문의 추정치를 미리 잡아 둔다(동시 실행이 상한을 함께 넘지 않게)
                budget.spent_usd += per_q
            row = await evaluate_question(
                item,
                graph,
                indexed=indexed,
                addressed_default=addressed_default,
                judge=judge,
                est_cost=est_cost,
                est_judge_cost=est_judge_cost,
            )
            async with lock:
                budget.spent_usd -= per_q
                budget.add(row)
            rows[item.id] = row
            if on_row is not None:
                on_row(row)

    await asyncio.gather(*(one(i) for i in items))
    return [rows[i.id] for i in items]


# ---------------------------------------------------------------------------
# 집계
# ---------------------------------------------------------------------------


def bootstrap_ci(
    values: Sequence[float], *, resamples: int = DEFAULT_RESAMPLES, seed: int = DEFAULT_SEED
) -> tuple[float, float] | None:
    """평균의 95% 백분위 부트스트랩 구간 (compare.paired_bootstrap과 같은 seed·백분위 규칙)."""
    n = len(values)
    if n == 0:
        return None
    rng = random.Random(seed)
    means = sorted(
        exact_mean([values[rng.randrange(n)] for _ in range(n)]) for _ in range(resamples)
    )
    return percentile(means, 2.5), percentile(means, 97.5)


def rate(values: Sequence[bool]) -> dict[str, Any]:
    nums = [1.0 if v else 0.0 for v in values]
    if not nums:
        return {"n": 0, "pass": 0, "rate": None, "ci95": None}
    ci = bootstrap_ci(nums)
    return {
        "n": len(nums),
        "pass": int(sum(nums)),
        "rate": round(exact_mean(nums), 4),
        "ci95": [round(ci[0], 4), round(ci[1], 4)] if ci else None,
    }


def _scored(rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [r for r in rows if r.get("status") == "ok"]


def check_names(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    names: dict[str, None] = {}
    for r in rows:
        for k in r.get("checks") or {}:
            names.setdefault(k, None)
    return list(names)


def check_rates(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name in check_names(rows):
        applied = [
            r["checks"][name] for r in rows if (r.get("checks") or {}).get(name, {}).get("applies")
        ]
        if not applied:
            continue
        out[name] = {
            **rate([bool(c["passed"]) for c in applied]),
            "required": applied[0]["required"],
        }
    return out


def judge_rates(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    judged = [r for r in rows if (r.get("judge") or {}).get("verdicts")]
    out: dict[str, Any] = {
        c: rate([r["judge"]["verdicts"][c] for r in judged if c in r["judge"]["verdicts"]])
        for c in CRITERIA
    }
    out["all_criteria"] = rate([all(r["judge"]["verdicts"].values()) for r in judged])
    out["errors"] = sum(1 for r in rows if (r.get("judge") or {}).get("error"))
    return out


NO_JUDGMENT_NOTE = (
    "결정적 no_judgment는 운영 정규식(agent.judgment) 재확인이다. compose_answer가 LLM 초안에 같은 "
    "정규식·같은 (7) 설정을 이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다(독립 "
    "측정이 아니다). 독립 측정은 채점기 no_judgment 기준과 사람 검토지다."
)


def _check_passed(row: Mapping[str, Any], name: str) -> bool | None:
    c = (row.get("checks") or {}).get(name) or {}
    return bool(c.get("passed")) if c.get("applies") else None


def summarize_rows(
    rows: Sequence[Mapping[str, Any]], *, meter_records: Sequence[Any] | None = None
) -> dict[str, Any]:
    """meter_records: 그래프 미터 전체 기록(질문별로 잡히지 않는 임베딩·검색기 데우기 포함)."""
    scored = _scored(rows)
    sources = Counter((r.get("answer_record") or {}).get("source") or "none" for r in scored)
    reasons = Counter(
        (r.get("answer_record") or {}).get("reason") or ""
        for r in scored
        if (r.get("answer_record") or {}).get("source") != "llm"
    )
    problems = Counter(
        p for r in scored for p in (r.get("answer_record") or {}).get("problems", [])
    )
    by_type: dict[str, Any] = {}
    for t in dict.fromkeys(r["type"] for r in rows):
        group = [r for r in scored if r["type"] == t]
        by_type[t] = {
            "n": len([r for r in rows if r["type"] == t]),
            "scored": len(group),
            "auto_pass": rate([bool(r["auto_pass"]) for r in group]),
            "llm_answer": rate(
                [(r.get("answer_record") or {}).get("source") == "llm" for r in group]
            ),
            "checks": check_rates(group),
            "judge": judge_rates(group),
        }
    timings = {
        f: quantiles([r["timings"][f] for r in scored if r["timings"].get(f) is not None])
        for f in TIMING_FIELDS
    }
    pipeline = [r["usage"]["cost_usd"] for r in rows if r.get("usage")]
    judge_cost = [r["judge_usage"]["cost_usd"] for r in rows if r.get("judge_usage")]
    by_op: dict[str, float] = defaultdict(float)
    for r in rows:
        for key in ("usage", "judge_usage"):
            for op, v in ((r.get(key) or {}).get("by_operation") or {}).items():
                by_op[op] += v
    known_limitation = [r for r in scored if r.get("known_limitation")]
    return {
        "questions": len(rows),
        "scored": len(scored),
        "errors": Counter(r.get("error") for r in rows if r.get("status") == "error"),
        "skipped_cost_cap": sum(1 for r in rows if r.get("status") == "skipped_cost_cap"),
        "auto_pass": rate([bool(r["auto_pass"]) for r in scored]),
        "auto_pass_excluding_known_limitation": rate(
            [bool(r["auto_pass"]) for r in scored if not r.get("known_limitation")]
        ),
        # 튜닝·회귀 테스트에 쓴 질문(dev_overlap: v1 전부, n001)을 뺀 값 = 보지 않은 질문
        "auto_pass_unseen": rate(
            [bool(r["auto_pass"]) for r in scored if not r.get("dev_overlap")]
        ),
        "dev_overlap": sum(1 for r in scored if r.get("dev_overlap")),
        # 잘린 화면 인용으로는 금본을 맞힐 수 없는 질문(gold_citable=False)을 뺀 값
        "gold_cited_all_citable": rate(
            [
                bool(p)
                for r in scored
                if r.get("gold_citable") is not False
                and (p := _check_passed(r, "gold_cited_all")) is not None
            ]
        ),
        "gold_not_citable": [r["id"] for r in scored if r.get("gold_citable") is False],
        "no_judgment_note": NO_JUDGMENT_NOTE,
        "answer_source": dict(sources),
        "fallback_reasons": dict(reasons),
        "validation_problems": dict(problems),
        "guard_blocked": sum(
            1 for r in scored if (r.get("answer_record") or {}).get("guard_blocked")
        ),
        "checks": check_rates(scored),
        "judge": judge_rates(scored),
        "by_type": by_type,
        "known_limitation": {
            "n": len(known_limitation),
            "other_region_mentioned": rate(
                [
                    bool(r["checks"].get("other_region_mentioned", {}).get("passed"))
                    for r in known_limitation
                    if r["checks"].get("other_region_mentioned", {}).get("applies")
                ]
            ),
        },
        "latency_ms": timings,
        "cost": {
            "pipeline_usd": round(sum(pipeline), 6),
            "judge_usd": round(sum(judge_cost), 6),
            "total_usd": round(sum(pipeline) + sum(judge_cost), 6),
            "pipeline_per_question_usd": round(sum(pipeline) / len(pipeline), 6)
            if pipeline
            else None,
            "judge_per_question_usd": round(sum(judge_cost) / len(judge_cost), 6)
            if judge_cost
            else None,
            "lower_bound": any(
                (r.get(k) or {}).get("cost_is_lower_bound")
                for r in rows
                for k in ("usage", "judge_usage")
            ),
            "by_operation": {k: round(v, 6) for k, v in sorted(by_op.items())},
            # 임베딩(HedgedEmbedder가 별도 스레드에서 불러 질문별 sink에 안 잡힌다)·검색기 데우기를
            # 포함한 그래프 미터 전체. 채점기는 별도 미터라 빠진다.
            "graph_meter_total": usage_summary(meter_records)
            if meter_records is not None
            else None,
        },
    }


# ---------------------------------------------------------------------------
# 보고서
# ---------------------------------------------------------------------------


def _pct(r: Mapping[str, Any] | None) -> str:
    if not r or r.get("rate") is None:
        return "-"
    ci = r.get("ci95")
    ci_text = f" [{ci[0]:.2f}, {ci[1]:.2f}]" if ci else ""
    return f"{r['pass']}/{r['n']} = {r['rate']:.2f}{ci_text}"


def _counts(counts: Mapping[str, int]) -> str:
    return ", ".join(f"{k or '-'} {v}" for k, v in counts.items()) or "-"


def _short_pct(r: Mapping[str, Any] | None) -> str:
    if not r or r.get("rate") is None:
        return "-"
    return f"{r['pass']}/{r['n']}"


TYPE_COLUMNS = (
    "gold_cited_all",
    "competition_numbers",
    "lead_first",
    "comparison_direction",
    "commute_candidates",
    "before_value_marked",
    "foreign_notice_disclosed",
    "no_judgment",
    "intent_coverage",
)
# 보고서 표에서 검사 이름 옆에 붙이는 설명
CHECK_LABELS = {"no_judgment": "no_judgment (운영 정규식 재확인, LLM 답변에는 항등)"}


def render_markdown(result: Mapping[str, Any]) -> str:
    cfg = result["config"]
    s = result["summary"]
    pinned = ", ".join(cfg["graph"].get("today_pinned", []))
    lines = [
        f"# 답변 품질 평가 {result['name']}",
        "",
        f"- 생성 {cfg['created_at']} · 커밋 {str(cfg['git'].get('commit'))[:10]}"
        f"{' (dirty)' if cfg['git'].get('dirty') else ''} · 데이터셋 "
        f"`{cfg['dataset']}` sha256 {cfg['dataset_sha256'][:12]}",
        f"- 기준일 {cfg['graph'].get('as_of')} (고정: {pinned})"
        f" · 추출 {cfg['graph'].get('extract_model')} · 답변 {cfg['graph'].get('answer_model')}"
        f" · 판정 가드 {(cfg['graph'].get('guard') or {}).get('guard_model', '-')}"
        f" · 채점기 {cfg.get('judge_model') or '없음'}",
        f"- 질문 {s['questions']}개, 채점 {s['scored']}개, 오류 {sum(s['errors'].values())}개, "
        f"비용 상한으로 건너뜀 {s['skipped_cost_cap']}개 · 동시 실행 {cfg['concurrency']}",
    ]
    if cfg.get("self_preference"):
        lines.append(f"- 주의: {SELF_PREFERENCE_NOTE}")
    if cfg.get("judge_equals_guard"):
        lines.append(f"- 주의: {JUDGE_EQUALS_GUARD_NOTE}")
    if cfg.get("selection"):
        lines.append(f"- 선택: {cfg['selection']}")
    if cfg.get("index_drift"):
        lines.append(f"- 주의: 금본 문서 색인 포함 여부가 데이터셋과 다르다: {cfg['index_drift']}")
    if cfg.get("competition_drift"):
        lines.append(
            "- 주의: competition_records가 금본을 만든 때와 다르다(경쟁률 금본이 틀렸을 수 있다): "
            f"{cfg['competition_drift']}"
        )
    lines += [
        "",
        "## 요약",
        "",
        "통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다"
        "(질문 단위 복원 추출 1000번, 고정 seed).",
        "",
        "| 항목 | 결과 |",
        "|---|---|",
        f"| 자동 채점 전체 통과 (필수 검사 모두) | {_pct(s['auto_pass'])} |",
        f"| 위에서 알려진 한계 질문 제외 | {_pct(s['auto_pass_excluding_known_limitation'])} |",
        f"| 위에서 튜닝·회귀 테스트에 쓴 질문({s.get('dev_overlap', 0)}개) 제외 | "
        f"{_pct(s.get('auto_pass_unseen'))} |",
        f"| gold_cited_all, 잘린 인용으로 맞힐 수 없는 금본 제외 "
        f"({', '.join(s.get('gold_not_citable') or []) or '없음'}) | "
        f"{_pct(s.get('gold_cited_all_citable'))} |",
        f"| LLM 채점기 {len(CRITERIA)}기준 모두 통과 | {_pct(s['judge'].get('all_criteria'))} |",
        f"| 답변 출처 | {', '.join(f'{k} {v}' for k, v in s['answer_source'].items())} |",
        f"| 대체 답변 사유 | {_counts(s['fallback_reasons'])} |",
        f"| 검증 문제 코드 | {_counts(s['validation_problems'])} |",
        f"| 판정 가드가 막은 초안 (guard_blocked) | {s['guard_blocked']} |",
        "",
        "## 자동 검사",
        "",
        "| 검사 | 필수 | 통과 |",
        "|---|---|---|",
    ]
    for name, r in s["checks"].items():
        label = CHECK_LABELS.get(name, name)
        lines.append(f"| {label} | {'O' if r['required'] else '-'} | {_pct(r)} |")
    lines += ["", f"{NO_JUDGMENT_NOTE} 판정 가드가 막은 초안은 {s['guard_blocked']}건이다."]
    lines += ["", "## LLM 채점기", "", "| 기준 | 통과 |", "|---|---|"]
    for c in CRITERIA:
        lines.append(f"| {c} | {_pct(s['judge'].get(c))} |")
    lines.append(f"| 채점 실패 | {s['judge'].get('errors', 0)} |")
    lines += [
        "",
        "## 유형별",
        "",
        "| 유형 | n | 자동 통과 | LLM 답변 | "
        + " | ".join(TYPE_COLUMNS)
        + " | "
        + " | ".join(CRITERIA)
        + " |",
        "|---|---|---|---|" + "---|" * (len(TYPE_COLUMNS) + len(CRITERIA)),
    ]
    for t, b in s["by_type"].items():
        cells = [_short_pct(b["checks"].get(c)) for c in TYPE_COLUMNS]
        jcells = [_short_pct(b["judge"].get(c)) for c in CRITERIA]
        lines.append(
            f"| {t} | {b['n']} | {_short_pct(b['auto_pass'])} | {_short_pct(b['llm_answer'])} | "
            + " | ".join(cells + jcells)
            + " |"
        )
    kl = s["known_limitation"]
    if kl["n"]:
        lines += [
            "",
            f"알려진 한계 질문 {kl['n']}개(두 지역 비교): 비교하지 않은 지역을 답에서 밝힌 비율 "
            f"{_pct(kl['other_region_mentioned'])}.",
        ]
    lines += [
        "",
        "## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)",
        "",
        "| 단계 | p50 | p95 | max | 평균 |",
        "|---|---|---|---|---|",
    ]
    for f, q in s["latency_ms"].items():
        lines.append(f"| {f} | {q['p50']} | {q['p95']} | {q['max']} | {q['mean']} |")
    c = s["cost"]
    lines += [
        "",
        "## 비용 (USD, llm/prices.toml 단가)",
        "",
        f"- 그래프(질문별로 잡힌 추출·답변·판정 가드) {c['pipeline_usd']:.4f}, 질문당 "
        f"{(c['pipeline_per_question_usd'] or 0):.4f}",
        f"- 채점기 {c['judge_usd']:.4f}, 질문당 {(c['judge_per_question_usd'] or 0):.4f}",
        f"- 합계 {c['total_usd']:.4f}"
        + (" (단가 모르는 호출이 있어 하한)" if c["lower_bound"] else ""),
        f"- 작업별 {', '.join(f'{k} {v:.4f}' for k, v in c['by_operation'].items())}",
    ]
    meter = c.get("graph_meter_total")
    if meter:
        lines.append(
            f"- 그래프 미터 전체(질문별로 안 잡히는 질의 임베딩·검색기 데우기 포함) "
            f"{meter['cost_usd']:.4f}, 호출 {meter['calls']}"
        )
    lines += [
        "",
        "## 실패한 질문",
        "",
    ]
    for r in result["items"]:
        if r.get("status") != "ok":
            lines.append(f"- {r['id']} ({r['type']}): {r.get('status')} {r.get('error') or ''}")
            continue
        failed = [
            k for k, v in r["checks"].items() if v["applies"] and v["required"] and not v["passed"]
        ]
        jfail = [k for k, v in ((r.get("judge") or {}).get("verdicts") or {}).items() if not v]
        if failed or jfail:
            src = (r.get("answer_record") or {}).get("source")
            lines.append(
                f"- {r['id']} ({r['type']}, {src}): 자동 {', '.join(failed) or '-'} · 채점기 "
                f"{', '.join(jfail) or '-'}"
            )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# 사람 검토지
# ---------------------------------------------------------------------------

REVIEW_CSV_FIELDS = (
    "review_no",
    "id",
    "type",
    "question",
    "expected_behavior",
    "answer_source",
    "answer",
    "cited_sources",
    *(f"judge_{c}" for c in CRITERIA),
    *(f"judge_{c}_reason" for c in CRITERIA),
    "judge_unsupported_claims",
    *(f"human_{c}" for c in CRITERIA),
    "human_notes",
)
# 사람이 채우는 블라인드 CSV: 채점기 판정·이유를 뺀다(사람 판정이 채점기에 끌리지 않게).
# 일치율은 answer_agreement가 같은 id의 채점기 판정(전체 CSV)과 맞춰 낸다.
BLIND_CSV_FIELDS = tuple(f for f in REVIEW_CSV_FIELDS if not f.startswith("judge_"))
BLIND_SUFFIX = "-blind"


def sample_for_review(
    rows: Sequence[Mapping[str, Any]], k: int = DEFAULT_REVIEW_SIZE, seed: int = DEFAULT_SEED
) -> list[Mapping[str, Any]]:
    """채점기 판정이 있는 질문에서 유형 층화로 k개 (고정 seed).

    유형마다 seed로 섞은 뒤, 유형을 돌아가며 하나씩 뽑는다(첫 바퀴는 유형 이름 순, 다음 바퀴부터는
    남은 질문이 많은 유형 먼저). 작은 유형도 한 번은 들어가고 큰 유형이 나머지를 채운다.
    """
    judged = [r for r in rows if (r.get("judge") or {}).get("verdicts")]
    by_type: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in judged:
        by_type[r["type"]].append(r)
    rng = random.Random(seed)
    for t in sorted(by_type):
        rng.shuffle(by_type[t])
    picked: list[Mapping[str, Any]] = []
    order = sorted(by_type)
    while len(picked) < k and any(by_type.values()):
        for t in order:
            if by_type[t] and len(picked) < k:
                picked.append(by_type[t].pop(0))
        order = sorted((t for t in by_type if by_type[t]), key=lambda t: (-len(by_type[t]), t))
    return picked


def _sources_short(row: Mapping[str, Any], limit: int = 6) -> list[str]:
    out = [
        f"[{s['id']}] {s['title']}: {s['text']}" for s in (row.get("cited_sources") or [])[:limit]
    ]
    more = len(row.get("cited_sources") or []) - limit
    if more > 0:
        out.append(f"(외 {more}개)")
    return out


def review_rows(picked: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for i, r in enumerate(picked, 1):
        j = r.get("judge") or {}
        verdicts = j.get("verdicts") or {}
        reasons = j.get("reasons") or {}
        out.append(
            {
                "review_no": i,
                "id": r["id"],
                "type": r["type"],
                "question": r["question"],
                "expected_behavior": r.get("expected_behavior", ""),
                "answer_source": (r.get("answer_record") or {}).get("source"),
                "answer": (r.get("answer") or {}).get("text", ""),
                "cited_sources": "\n".join(_sources_short(r)),
                **{f"judge_{c}": "pass" if verdicts.get(c) else "fail" for c in CRITERIA},
                **{f"judge_{c}_reason": reasons.get(c, "") for c in CRITERIA},
                "judge_unsupported_claims": "; ".join(j.get("unsupported_claims") or []),
                **{f"human_{c}": "" for c in CRITERIA},
                "human_notes": "",
            }
        )
    return out


def render_review_markdown(
    rows: Sequence[Mapping[str, Any]], *, run_name: str, csv_name: str, blind_name: str
) -> str:
    lines = [
        f"# 답변 평가 사람 검토지 ({run_name})",
        "",
        f"LLM 채점기 판정 {len(rows)}건(유형 층화, 고정 seed {DEFAULT_SEED}). "
        f"**먼저 채점기 판정이 없는 블라인드 CSV `{blind_name}`의** "
        "`human_*` 칸에 pass 또는 fail을 적고 `human_notes`에 이유를 적는다. 이 문서와 "
        f"`{csv_name}`에는 채점기 판정이 있으니 사람 판정을 다 적은 뒤에 본다. 채점 기준은 "
        "`eval/README.md`의 '답변 품질 평가 > 사람 검토'에 있다. 다 채우면 일치율을 계산한다.",
        "",
        f"    .venv\\Scripts\\python.exe -m housing_rag.eval.answer_agreement {blind_name} "
        f"--judge-csv {csv_name}",
        "",
    ]
    for r in rows:
        lines += [
            f"## {r['review_no']}. {r['id']} · {r['type']}",
            "",
            f"**질문** {r['question']}",
            "",
            f"**기대 동작** {r['expected_behavior']}",
            "",
            f"**답변** ({r['answer_source']})",
            "",
            "```text",
            str(r["answer"]).rstrip(),
            "```",
            "",
            "**인용 근거 (앞부분)**",
            "",
        ]
        lines += [f"- {line}" for line in str(r["cited_sources"]).splitlines()] or ["- (없음)"]
        lines += [
            "",
            "| 기준 | 채점기 | 채점기 이유 | 사람 (pass/fail) | 메모 |",
            "|---|---|---|---|---|",
        ]
        for c in CRITERIA:
            reason = str(r[f"judge_{c}_reason"]).replace("|", "/")
            lines.append(f"| {c} | {r[f'judge_{c}']} | {reason} |  |  |")
        if r["judge_unsupported_claims"]:
            lines.append("")
            lines.append(f"채점기가 근거 없다고 본 주장: {r['judge_unsupported_claims']}")
        lines.append("")
    return "\n".join(lines)


def review_paths(base: Path) -> tuple[Path, Path, Path]:
    """(마크다운, 전체 CSV, 블라인드 CSV) 경로."""
    return (
        base.with_suffix(".md"),
        base.with_suffix(".csv"),
        base.with_name(base.name + BLIND_SUFFIX + ".csv"),
    )


def filled_review_files(base: Path) -> list[Path]:
    """사람 판정(human_* 칸)이 하나라도 채워진 검토지 CSV."""
    out = []
    for path in review_paths(base)[1:]:
        if not path.exists():
            continue
        with open(path, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                if any((v or "").strip() for k, v in row.items() if k and k.startswith("human_")):
                    out.append(path)
                    break
    return out


def write_review(
    rows: Sequence[Mapping[str, Any]], base: Path, *, run_name: str
) -> tuple[Path, Path, Path]:
    """검토지 세 파일을 쓴다. 사람 판정이 채워진 검토지는 덮어쓰지 않는다(FileExistsError)."""
    filled = filled_review_files(base)
    if filled:
        raise FileExistsError(
            f"사람 판정이 채워진 검토지가 있어 덮어쓰지 않는다: {[p.as_posix() for p in filled]}"
        )
    base.parent.mkdir(parents=True, exist_ok=True)
    md_path, csv_path, blind_path = review_paths(base)
    for path, fields in ((csv_path, REVIEW_CSV_FIELDS), (blind_path, BLIND_CSV_FIELDS)):
        # utf-8-sig: Excel에서 한글이 깨지지 않게
        with open(path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(fields))
            writer.writeheader()
            for r in rows:
                writer.writerow({k: r.get(k, "") for k in fields})
    md_path.write_text(
        render_review_markdown(
            rows,
            run_name=run_name,
            csv_name=csv_path.as_posix(),
            blind_name=blind_path.as_posix(),
        ),
        encoding="utf-8",
    )
    return md_path, csv_path, blind_path


def choose_review_base(preferred: Path, fallback: Path) -> Path:
    """사람 판정이 채워진 검토지를 지우지 않도록, 채워져 있으면 실행 이름이 붙은 경로를 쓴다."""
    if not filled_review_files(preferred):
        return preferred
    print(
        f"경고: {preferred.as_posix()} 검토지에 사람 판정이 있어 덮어쓰지 않고 "
        f"{fallback.as_posix()}에 쓴다"
    )
    return fallback


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def select_items(
    items: Sequence[AnswerItem],
    *,
    types: Sequence[str] = (),
    ids: Sequence[str] = (),
    limit: int | None = None,
) -> list[AnswerItem]:
    out = list(items)
    if types:
        unknown = set(types) - {i.type for i in items}
        if unknown:
            raise SystemExit(f"데이터셋에 없는 유형: {sorted(unknown)}")
        out = [i for i in out if i.type in set(types)]
    if ids:
        known = {i.id for i in items}
        missing = [x for x in ids if x not in known]
        if missing:
            raise SystemExit(f"데이터셋에 없는 id: {missing}")
        order = {x: n for n, x in enumerate(ids)}
        out = sorted((i for i in out if i.id in order), key=lambda i: order[i.id])
    if limit is not None:
        out = out[:limit]
    return out


def _split(values: Sequence[str] | None) -> list[str]:
    out: list[str] = []
    for v in values or []:
        out += [x.strip() for x in v.split(",") if x.strip()]
    return out


def _json_default(value: Any) -> Any:
    if isinstance(value, date | datetime):
        return value.isoformat()
    if isinstance(value, set | frozenset | tuple):
        return list(value)
    if isinstance(value, CheckResult):
        return value.to_json()
    return str(value)


def write_result(result: Mapping[str, Any], results_dir: Path) -> tuple[Path, Path]:
    results_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{RESULT_PREFIX}-{result['name']}"
    json_path = results_dir / f"{stem}.json"
    md_path = results_dir / f"{stem}.md"
    json_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=1, default=_json_default), encoding="utf-8"
    )
    md_path.write_text(render_markdown(result), encoding="utf-8")
    return json_path, md_path


def competition_drift(
    dataset: Mapping[str, Any] | None, now: Mapping[str, Any]
) -> dict[str, Any] | None:
    """데이터셋 경쟁률 금본의 competition_records 지문과 지금 DB 지문이 다르면 둘 다 돌려준다."""
    if dataset is None:
        return {"dataset": None, "now": dict(now), "note": "데이터셋에 지문이 없다 (--build)"}
    if dict(dataset) == dict(now):
        return None
    return {"dataset": dict(dataset), "now": dict(now)}


def index_drift(items: Sequence[AnswerItem], indexed: set[str]) -> list[str]:
    """데이터셋을 만든 때와 지금 색인의 금본 문서 포함 여부가 다른 질문."""
    out = []
    for i in items:
        if i.gold_indexed is None or not i.base.gold:
            continue
        now = i.base.gold_document_ids <= indexed
        if now != i.gold_indexed:
            out.append(i.id)
    return out


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="최종 답변 품질 평가 (그래프 전체 + 자동 채점 + LLM 채점기)"
    )
    p.add_argument("--name", required=True, help="결과 이름 → eval/results/answer-eval-v1-<name>.*")
    p.add_argument("--dataset", default=str(DEFAULT_DATASET))
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--types", nargs="*", default=None, help="유형 (공백·쉼표 구분)")
    p.add_argument("--ids", nargs="*", default=None, help="질문 id (공백·쉼표 구분, 그 순서대로)")
    p.add_argument(
        "--judge-model", default=None, help="기본: ANSWER_EVAL_JUDGE_MODEL 또는 답변 모델"
    )
    p.add_argument("--no-judge", action="store_true")
    p.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD)
    p.add_argument("--est-cost-per-question", type=float, default=DEFAULT_EST_COST_PER_QUESTION)
    p.add_argument("--est-judge-cost", type=float, default=DEFAULT_EST_JUDGE_COST)
    p.add_argument("--concurrency", type=int, default=DEFAULT_CONCURRENCY)
    p.add_argument("--results-dir", default=str(RESULTS_DIR))
    p.add_argument("--review-size", type=int, default=DEFAULT_REVIEW_SIZE)
    p.add_argument(
        "--review-out",
        default=None,
        help=f"사람 검토지 경로(확장자 없이). 기본: 전체 실행이면 {DEFAULT_REVIEW_BASE}, "
        "일부 실행이면 answer-eval-v1-<name>-human-review",
    )
    p.add_argument("--env-file", default=".env")
    return p.parse_args(argv)


async def _amain(args: argparse.Namespace) -> int:
    from housing_rag.eval.answer_dataset import (
        competition_fingerprint,
        dataset_fingerprint,
        indexed_documents,
    )
    from housing_rag.eval.answer_judge import build_openai_judge, judge_model_from
    from housing_rag.llm.settings import build_usage_meter

    all_items = load_answer_dataset(args.dataset)
    types, ids = _split(args.types), _split(args.ids)
    items = select_items(all_items, types=types, ids=ids, limit=args.limit)
    partial = bool(types or ids or args.limit is not None)
    if not items:
        print("선택된 질문이 없다")
        return 1
    as_ofs = {i.as_of for i in items}
    if len(as_ofs) != 1:
        print(f"질문의 as_of가 여러 개다: {sorted(as_ofs)}")
        return 1
    as_of = as_ofs.pop()
    use_judge = not args.no_judge
    estimate = estimate_cost(
        len(items),
        per_question=args.est_cost_per_question,
        per_judge=args.est_judge_cost,
        judge=use_judge,
    )
    print(
        f"questions={len(items)} judge={use_judge} estimate=${estimate:.3f} "
        f"cap=${args.max_cost_usd:.2f}"
    )
    if estimate > args.max_cost_usd:
        print("추정 비용이 상한을 넘어 시작하지 않는다 (--max-cost-usd·--limit 조정)")
        return 2

    env = local_env(args.env_file)
    with open_local_tools(env, as_of=as_of) as tools:
        indexed = indexed_documents(tools.conn_factory)
        drift = index_drift(items, indexed)
        if drift:
            print(f"경고: 데이터셋을 만든 때와 색인의 금본 문서 포함 여부가 다르다: {drift}")
        comp_drift = competition_drift(
            dataset_fingerprint(all_items), competition_fingerprint(tools.conn_factory)
        )
        if comp_drift:
            print(f"경고: competition_records가 경쟁률 금본을 만든 때와 다르다: {comp_drift}")
        built = build_eval_graph(env, tools, as_of=as_of)
        try:
            judge = None
            judge_model = None
            if use_judge:
                judge_model = judge_model_from(env, built.settings, args.judge_model)
                judge = build_openai_judge(
                    built.settings, env, model=judge_model, meter=build_usage_meter(built.settings)
                )
            warm_started = time.perf_counter()
            warm_error = None
            try:
                await asyncio.to_thread(built.evidence.warm)
            except Exception as exc:
                warm_error = type(exc).__name__
            warm_ms = round((time.perf_counter() - warm_started) * 1000, 1)
            budget = Budget(args.max_cost_usd)

            def progress(row: Mapping[str, Any]) -> None:
                rec = row.get("answer_record") or {}
                total = (row.get("timings") or {}).get("total_ms")
                judge_row = row.get("judge") or {}
                judge_text = judge_row.get("verdicts") or judge_row.get("error")
                cost = row["usage"]["cost_usd"] + row["judge_usage"]["cost_usd"]
                print(
                    f"{row['id']:>5} {row['type']:<20} auto={row.get('auto_pass')!s:<5} "
                    f"answer={rec.get('source')}/{rec.get('reason') or '-'} "
                    f"judge={judge_text} "
                    f"total_ms={total} cost=${cost:.4f}",
                    flush=True,
                )

            rows = await run_questions(
                items,
                built.graph,
                indexed=indexed,
                addressed_default=built.info["regex_addressed_default"],
                judge=judge,
                budget=budget,
                concurrency=args.concurrency,
                est_cost=args.est_cost_per_question,
                est_judge_cost=args.est_judge_cost,
                on_row=progress,
            )
        finally:
            built.close()

    answer_model = built.info.get("answer_model")
    guard_model = (built.info.get("guard") or {}).get("guard_model")
    result = {
        "name": args.name,
        "config": {
            "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "python": platform.python_version(),
            "git": git_state(),
            "dataset": Path(args.dataset).as_posix(),
            "dataset_sha256": dataset_hash(args.dataset),
            "selection": {"types": types, "ids": ids, "limit": args.limit} if partial else None,
            "concurrency": args.concurrency,
            "max_cost_usd": args.max_cost_usd,
            "estimate_usd": estimate,
            "judge_model": judge_model,
            "judge_effort": getattr(judge, "reasoning_effort", None),
            "self_preference": bool(judge_model and judge_model == answer_model),
            # 채점기 no_judgment 기준이 판정 가드와 같은 모델이면 같은 맹점을 공유한다
            "judge_equals_guard": bool(judge_model and judge_model == guard_model),
            "graph": built.info,
            "evidence_warmup": {"ms": warm_ms, "error": warm_error},
            "index_drift": drift,
            "competition_drift": comp_drift,
            "indexed_documents": len(indexed),
        },
        "summary": summarize_rows(rows, meter_records=list(built.meter.records)),
        "items": rows,
    }
    json_path, md_path = write_result(result, Path(args.results_dir))
    print(f"wrote {json_path} {md_path}")
    if use_judge:
        picked = sample_for_review(rows, args.review_size)
        if picked:
            named = Path(args.results_dir) / f"{RESULT_PREFIX}-{args.name}-human-review"
            if args.review_out:
                base = Path(args.review_out)
            elif partial:
                base = named
            else:
                base = choose_review_base(
                    Path(args.results_dir) / f"{RESULT_PREFIX}-human-review", named
                )
            paths = write_review(review_rows(picked), base, run_name=args.name)
            print("wrote " + " ".join(p.as_posix() for p in paths))
    s = result["summary"]
    print(
        f"auto_pass={_pct(s['auto_pass'])} judge_all={_pct(s['judge'].get('all_criteria'))} "
        f"cost=${s['cost']['total_usd']:.4f}"
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    return asyncio.run(_amain(args))


if __name__ == "__main__":
    sys.exit(main())
