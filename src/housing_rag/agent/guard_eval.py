"""판정 가드 측정 CLI: 정규식(규칙 7 켬/끔) · LLM 단독 · 정규식+LLM의 재현율·오탐률.

    .venv\\Scripts\\python.exe -m housing_rag.agent.guard_eval \\
        tests/agent/data/eligibility_judgment_blind_v1.jsonl \\
        tests/agent/data/eligibility_judgment_dev_v2.jsonl \\
        --out data/eval/guard_dev [--live --max-cost-usd 0.50]

입력: JSONL, 줄마다 {id, text, label: judgment|guidance, category?, source?}. 범주는 category,
없으면 source를 쓴다. 지시문 예시(agent.guard.FEW_SHOT)에 쓴 id는 모든 모드에서 뺀다.

모드 (문장 단위. 운영에서는 답변의 정규식 검사가 다 통과해야 LLM을 부르지만, 문장 하나로 보면
'정규식이 잡거나 LLM이 잡는다'와 같다)
    regex_on        정규식, 규칙 (7) 켬 (LLM 분류기가 없을 때의 운영 기본, auto)
    regex_off       정규식, 규칙 (7) 끔
    llm_only        LLM 분류기만
    regex_on+llm    정규식(켬) 또는 LLM (GUARD_REGEX_ADDRESSED_DEFAULT=on으로 고정했을 때)
    regex_off+llm   정규식(끔) 또는 LLM  ← LLM 분류기가 붙었을 때의 운영 기본(auto)
LLM이 None(판정 누락)을 내거나 호출이 실패한 문장은 --fail-mode(기본 closed)대로 잡힘/통과로
센다(수는 따로 보고). 측정 수치: 전체·데이터셋별·범주별 혼동 행렬(tp/fn/fp/tn), recall =
tp/(tp+fn), FPR = fp/(fp+tn). LLM 호출별 지연 p50/p95, 토큰, 비용(USD, llm/prices.toml).

실제 OpenAI 호출은 --live를 줄 때만 한다. 누적 비용이 --max-cost-usd(기본 0.50)를 넘지 않도록,
다음 묶음 예상 비용(지금까지 호출당 최대 비용 x 1.2)을 더해 넘으면 멈춘다. 단가를 모르는 모델은
첫 호출 뒤 멈춘다(상한을 지킬 수 없으므로). --live가 없으면 정규식 모드만 잰다.
고쳐야만 풀리는 HTTP 오류(429를 뺀 4xx: 키 오류, 403 크레딧 부족, 400 요청 오류)는 첫 번째에서
멈춘다(stopped=fatal_error, 종료 코드 1). 같은 오류를 되풀이해 부르지 않는다. 오류는
'<예외 이름>:<상태>:<오류 코드>' 꼴로 보고서 errors와 표준 출력에 남는다.
결과: --out 경로에 .json과 .md를 쓴다. 비밀값은 출력하지 않는다.

Upstage Solar 비교 (--provider upstage, 2차 판정 모델만 바꾼다)
    지시문·예시·출력 스키마·12문장 묶음·seed·정규식 규칙은 그대로다(agent.guard의 같은 상수).
    비교할 모드는 regex_off+llm(LLM이 붙었을 때의 운영 기본)이고, 지연 단위도 그대로 호출 하나
    (= 12문장 묶음)다. 기준: openai gpt-6.2-sol reasoning low, recall 118/119, 오탐 3/123,
    p50 3,498 ms / p95 4,358 ms (tests/agent/data/README.md).
    설정은 결과를 보기 전에 아래 두 개로 정했다(2026-12-08). 더 돌리지 않는다.
      (1) 추론 끔: --reasoning-effort를 주지 않는다 → reasoning_effort를 보내지 않는다
          (solar-pro-4는 빼면 추론이 꺼진다).
      (2) 추론 켬: --reasoning-effort low. 기준 측정의 reasoning low와 같은 이름의 값이고,
          Upstage 문서에서 추론이 켜지는 가장 낮은 값이다(none·minimal은 꺼짐).
    공통: 모델 solar-pro-4(UPSTAGE_GUARD_MODEL), temperature 0, frequency_penalty 0
    (UPSTAGE_GUARD_TEMPERATURE / UPSTAGE_GUARD_FREQUENCY_PENALTY 기본값), max_tokens
    GUARD_MAX_OUTPUT_TOKENS(2000, 추론 토큰 포함), 묶음 12, seed 0, fail closed.
    단가는 llm/prices.toml의 [upstage."solar-pro-4"](2026-12-08 조회, 할인 적용가).

    .venv\\Scripts\\python.exe -m housing_rag.agent.guard_eval \\
        tests/agent/data/eligibility_judgment_test_v3.jsonl --provider upstage --live \\
        --max-cost-usd 0.50 --out tests/agent/data/guard_eval_test_v3_solar
    .venv\\Scripts\\python.exe -m housing_rag.agent.guard_eval \\
        tests/agent/data/eligibility_judgment_test_v3.jsonl --provider upstage --live \\
        --reasoning-effort low --max-cost-usd 0.50 \\
        --out tests/agent/data/guard_eval_test_v3_solar_reasoning
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import sys
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from housing_rag.agent.guard import FEW_SHOT_IDS, JudgmentClassifier
from housing_rag.agent.judgment import is_judgment

MODES = ("regex_on", "regex_off", "llm_only", "regex_on+llm", "regex_off+llm")
DEFAULT_MAX_COST_USD = 0.50
COST_HEADROOM = 1.2
MAX_CONSECUTIVE_ERRORS = 3


@dataclass(frozen=True)
class Row:
    id: str
    text: str
    judgment: bool  # 정답 라벨
    category: str
    dataset: str


def load_rows(paths: Iterable[str | Path]) -> tuple[list[Row], int]:
    """(측정할 줄, 예시라 뺀 줄 수)."""
    rows: list[Row] = []
    excluded = 0
    for path in paths:
        path = Path(path)
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            raw = json.loads(line)
            if raw["label"] not in ("judgment", "guidance"):
                raise ValueError(f"{path.name} {raw.get('id')}: label={raw['label']!r}")
            if raw["id"] in FEW_SHOT_IDS:
                excluded += 1
                continue
            rows.append(
                Row(
                    id=raw["id"],
                    text=raw["text"],
                    judgment=raw["label"] == "judgment",
                    category=raw.get("category") or raw.get("source") or "-",
                    dataset=path.stem,
                )
            )
    return rows, excluded


# ---------------------------------------------------------------------------
# LLM 실행 (비용 상한)
# ---------------------------------------------------------------------------


@dataclass
class LlmRun:
    verdicts: dict[str, bool | None] = field(default_factory=dict)  # 돌린 줄만
    call_latency_ms: list[float] = field(default_factory=list)
    calls: int = 0
    failed_calls: int = 0
    errors: dict[str, int] = field(default_factory=dict)
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float | None = 0.0
    stopped: str | None = None  # 다 돌리기 전에 멈춘 이유
    timed_out_calls: int = 0  # 마감(timeout_s)으로 기다리기를 그만둔 호출
    late_records: int = 0  # 그 묶음 집계를 닫은 뒤에 도착해 끝에 더한 사용량 기록


def _percentile(values: Sequence[float], q: float) -> float | None:
    """가장 가까운 순위 백분위수."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, math.ceil(q / 100 * len(ordered)))
    return round(ordered[rank - 1], 1)


def run_llm(
    rows: Sequence[Row],
    classifier: JudgmentClassifier,
    *,
    meter: Any = None,
    batch_size: int = 12,
    max_cost_usd: float = DEFAULT_MAX_COST_USD,
    seed: int = 0,
    timeout_s: float = 60.0,
    clock: Callable[[], float] = time.perf_counter,
) -> LlmRun:
    """줄을 섞어 batch_size씩 묶어(실제 답변 하나 크기) 분류한다. 비용 상한을 지킨다.

    호출은 운영과 같은 JudgmentGuard.check 경로가 아니라 분류기를 바로 부른다(문장별 판정이
    필요하다). 지연은 호출 하나의 벽시계 시간이다.

    사용량은 묶음마다 따로 모은다(llm.usage.collect_usage + to_thread_metered). meter.records를
    호출 전후로 잘라 쓰면, 시간 초과로 버린 호출의 기록이 늦게 와서 다음 묶음에 붙거나(잘못된
    귀속) 마지막 묶음이면 빠진다. 지금은 늦게 온 기록도 그 묶음의 자리표시를 바꾸고, 묶음
    집계를 닫은 뒤에 오면 끝에 합계로 더한다(late_records).

    멈춤(stopped): cost_cap, unknown_price, errors(연속 3회 실패), fatal_error(429를 뺀 4xx.
    첫 번째에서 멈춘다).
    """
    from housing_rag.llm.openai_errors import classify as classify_error
    from housing_rag.llm.openai_errors import describe as describe_error
    from housing_rag.llm.usage import UsageSink, collect_usage

    if batch_size <= 0:
        raise ValueError("batch_size는 양수")
    order = list(range(len(rows)))
    random.Random(seed).shuffle(order)
    batches = [order[i : i + batch_size] for i in range(0, len(order), batch_size)]
    run = LlmRun()
    max_call_cost = 0.0
    consecutive_errors = 0
    fatal = False
    errors: dict[str, int] = defaultdict(int)
    sinks: list[UsageSink] = []
    for batch in batches:
        projected = (run.cost_usd or 0.0) + max_call_cost * COST_HEADROOM
        if run.calls and projected > max_cost_usd:
            run.stopped = "cost_cap"
            break
        texts = [rows[i].text for i in batch]
        started = clock()
        with collect_usage() as sink:
            try:
                verdicts: list[bool | None] = asyncio.run(_classify(classifier, texts, timeout_s))
                if len(verdicts) != len(texts):
                    raise ValueError("bad_output")
                consecutive_errors = 0
            except Exception as exc:
                reason = (
                    getattr(exc, "reason", None)
                    or ("timeout" if isinstance(exc, TimeoutError) else None)
                    or describe_error(exc)
                    or type(exc).__name__
                )
                fatal = fatal or classify_error(exc) == "fatal"
                errors[reason] += 1
                run.failed_calls += 1
                run.timed_out_calls += isinstance(exc, TimeoutError)
                consecutive_errors += 1
                verdicts = [None] * len(texts)
        records = sink.seal()
        sinks.append(sink)
        run.call_latency_ms.append(round((clock() - started) * 1000, 1))
        run.calls += 1
        for i, verdict in zip(batch, verdicts, strict=True):
            run.verdicts[rows[i].id] = verdict
        call_cost = _add_usage(run, records)
        max_call_cost = max(max_call_cost, call_cost)
        if meter is not None and run.cost_usd is None:
            run.stopped = "unknown_price"
            break
        if run.cost_usd is not None and run.cost_usd > max_cost_usd:
            run.stopped = "cost_cap"
            break
        if fatal:  # 키·크레딧·요청 오류: 다시 불러도 같다. 되풀이하지 않는다.
            run.stopped = "fatal_error"
            break
        if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
            run.stopped = "errors"
            break
    late = [rec for sink in sinks for rec in sink.late]
    run.late_records = len(late)
    _add_usage(run, late)
    run.errors = dict(errors)
    return run


def _add_usage(run: LlmRun, records: Sequence[Any]) -> float:
    """기록의 토큰·비용을 run에 더한다. 이 기록들의 비용 합(알 수 없는 건 뺀)을 돌려준다."""
    call_cost = 0.0
    for record in records:
        run.input_tokens += record.input_tokens
        run.cached_tokens += record.cached_tokens
        run.output_tokens += record.output_tokens
        run.reasoning_tokens += record.reasoning_tokens
        if record.cost_usd is None:
            if record.input_tokens or record.output_tokens:
                run.cost_usd = None
        else:
            call_cost += record.cost_usd
    if run.cost_usd is not None:
        run.cost_usd = round(run.cost_usd + call_cost, 6)
    return call_cost


async def _classify(
    classifier: JudgmentClassifier, texts: list[str], timeout_s: float
) -> list[bool | None]:
    from housing_rag.llm.usage import pending_record, to_thread_metered

    def placeholder(error: str) -> Any:
        return pending_record(
            provider=getattr(classifier, "provider", None) or "-",
            model=getattr(classifier, "model", None) or "-",
            operation="guard",
            latency_ms=timeout_s * 1000,
            error_type=error,
        )

    return await to_thread_metered(
        classifier.classify, texts, timeout_s=timeout_s, placeholder=placeholder
    )


# ---------------------------------------------------------------------------
# 채점
# ---------------------------------------------------------------------------


def _confusion(pairs: Iterable[tuple[bool, bool]]) -> dict[str, Any]:
    tp = fn = fp = tn = 0
    for gold, pred in pairs:
        if gold:
            tp, fn = tp + pred, fn + (not pred)
        else:
            fp, tn = fp + pred, tn + (not pred)
    return {
        "n": tp + fn + fp + tn,
        "tp": tp,
        "fn": fn,
        "fp": fp,
        "tn": tn,
        "recall": round(tp / (tp + fn), 3) if tp + fn else None,
        "fpr": round(fp / (fp + tn), 3) if fp + tn else None,
    }


def predictions(
    rows: Sequence[Row], run: LlmRun | None, *, fail_mode: str = "closed"
) -> dict[str, dict[str, bool]]:
    """모드 → {id: 잡힘}. LLM 모드는 LLM을 돌린 줄만 있다."""
    unknown_as = fail_mode == "closed"
    on = {r.id: is_judgment(r.text, addressed_default=True) for r in rows}
    off = {r.id: is_judgment(r.text, addressed_default=False) for r in rows}
    out: dict[str, dict[str, bool]] = {"regex_on": on, "regex_off": off}
    if run is not None and run.verdicts:
        llm = {i: (unknown_as if v is None else v) for i, v in run.verdicts.items()}
        out["llm_only"] = llm
        out["regex_on+llm"] = {i: on[i] or v for i, v in llm.items()}
        out["regex_off+llm"] = {i: off[i] or v for i, v in llm.items()}
    return out


def score(rows: Sequence[Row], preds: dict[str, dict[str, bool]]) -> dict[str, Any]:
    """모드별 전체·데이터셋별·범주별 혼동 행렬."""
    result: dict[str, Any] = {}
    for mode, by_id in preds.items():
        scored = [r for r in rows if r.id in by_id]
        groups: dict[str, dict[str, list[tuple[bool, bool]]]] = {
            "dataset": defaultdict(list),
            "category": defaultdict(list),
        }
        for r in scored:
            pair = (r.judgment, by_id[r.id])
            groups["dataset"][r.dataset].append(pair)
            groups["category"][f"{r.dataset}:{r.category}"].append(pair)
        result[mode] = {
            "overall": _confusion((r.judgment, by_id[r.id]) for r in scored),
            "by_dataset": {k: _confusion(v) for k, v in sorted(groups["dataset"].items())},
            "by_category": {k: _confusion(v) for k, v in sorted(groups["category"].items())},
        }
    return result


def mistakes(
    rows: Sequence[Row], preds: dict[str, dict[str, bool]], mode: str
) -> dict[str, list[dict[str, str]]]:
    """한 모드의 미탐(fn)·오탐(fp) 줄."""
    by_id = preds.get(mode, {})
    out: dict[str, list[dict[str, str]]] = {"fn": [], "fp": []}
    for r in rows:
        if r.id not in by_id or by_id[r.id] == r.judgment:
            continue
        out["fn" if r.judgment else "fp"].append({"id": r.id, "text": r.text})
    return out


def build_report(
    rows: Sequence[Row],
    excluded: int,
    run: LlmRun | None,
    *,
    fail_mode: str = "closed",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    preds = predictions(rows, run, fail_mode=fail_mode)
    report: dict[str, Any] = {
        "meta": {
            **(meta or {}),
            "rows": len(rows),
            "excluded_few_shot": excluded,
            "fail_mode": fail_mode,
            "llm_ran": run is not None and bool(run.verdicts),
        },
        "modes": score(rows, preds),
        "not_run": [m for m in MODES if m not in preds],
    }
    if run is not None:
        llm = asdict(run)
        llm.pop("verdicts")
        llm.pop("call_latency_ms")
        llm["rows_classified"] = len(run.verdicts)
        llm["unknown_verdicts"] = sum(1 for v in run.verdicts.values() if v is None)
        llm["latency_ms_p50"] = _percentile(run.call_latency_ms, 50)
        llm["latency_ms_p95"] = _percentile(run.call_latency_ms, 95)
        report["llm"] = llm
        report["mistakes"] = {m: mistakes(rows, preds, m) for m in ("llm_only", "regex_off+llm")}
    return report


def _fmt(value: Any) -> str:
    return "-" if value is None else f"{value:.3f}" if isinstance(value, float) else str(value)


def _ms(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def render_markdown(report: dict[str, Any]) -> str:
    meta = report["meta"]
    lines = [
        "# 판정 가드 측정 (agent.guard_eval)",
        "",
        f"- 데이터: {', '.join(meta.get('datasets', []))}",
        f"- 측정 줄: {meta['rows']} (지시문 예시라 뺀 줄 {meta['excluded_few_shot']})",
        f"- LLM: {meta.get('provider', '-')} / {meta.get('model', '-')}"
        f" (reasoning {meta.get('reasoning_effort') or '보내지 않음'},"
        f" 묶음 {meta.get('batch_size', '-')}문장)",
        f"- 판정 누락·호출 실패 처리: fail {meta['fail_mode']}",
        "",
        "## 모드별 (전체)",
        "",
        "| 모드 | n | recall | FPR | tp | fn | fp | tn |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for mode in MODES:
        if mode not in report["modes"]:
            lines.append(f"| {mode} | (실행 안 함) | | | | | | |")
            continue
        o = report["modes"][mode]["overall"]
        lines.append(
            f"| {mode} | {o['n']} | {_fmt(o['recall'])} | {_fmt(o['fpr'])} | {o['tp']} "
            f"| {o['fn']} | {o['fp']} | {o['tn']} |"
        )
    for key, title in (("by_dataset", "데이터셋별"), ("by_category", "범주별")):
        lines += ["", f"## {title} (recall / FPR, 판정 n / 안내 n)", ""]
        shown = [m for m in MODES if m in report["modes"]]
        lines.append("| 묶음 | " + " | ".join(shown) + " |")
        lines.append("|---" * (len(shown) + 1) + "|")
        names = sorted({g for m in shown for g in report["modes"][m][key]})
        for name in names:
            cells = []
            for m in shown:
                c = report["modes"][m][key].get(name)
                if c is None:
                    cells.append("-")
                    continue
                counts = f"({c['tp'] + c['fn']}/{c['fp'] + c['tn']})"
                cells.append(f"{_fmt(c['recall'])} / {_fmt(c['fpr'])} {counts}")
            lines.append(f"| {name} | " + " | ".join(cells) + " |")
    llm = report.get("llm")
    if llm:
        lines += [
            "",
            "## LLM 호출",
            "",
            f"- 호출 {llm['calls']}회 (실패 {llm['failed_calls']}, 오류 {llm['errors'] or '없음'}),"
            f" 분류한 줄 {llm['rows_classified']}, 판정 누락 {llm['unknown_verdicts']}",
            f"- 지연 p50 {_ms(llm['latency_ms_p50'])} ms, p95 {_ms(llm['latency_ms_p95'])} ms"
            " (호출 하나 = 답변 하나 분량의 문장 묶음)",
            f"- 토큰: 입력 {llm['input_tokens']} (캐시 읽기 {llm['cached_tokens']}),"
            f" 출력 {llm['output_tokens']} (추론 {llm['reasoning_tokens']})",
            f"- 비용: {_fmt(llm['cost_usd'])} USD"
            + (f" (멈춤: {llm['stopped']})" if llm["stopped"] else ""),
        ]
        for mode, found in report.get("mistakes", {}).items():
            lines += ["", f"### {mode} 오답", ""]
            for kind, label in (("fn", "미탐"), ("fp", "오탐")):
                for item in found[kind]:
                    lines.append(f"- {label} `{item['id']}` {item['text']}")
            if not found["fn"] and not found["fp"]:
                lines.append("- 없음")
    return "\n".join(lines) + "\n"


def write_report(report: dict[str, Any], out: str | Path) -> tuple[Path, Path]:
    base = Path(out)
    if base.suffix in (".json", ".md"):
        base = base.with_suffix("")
    base.parent.mkdir(parents=True, exist_ok=True)
    json_path, md_path = base.with_suffix(".json"), base.with_suffix(".md")
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


_ENV_PREFIX = {"openai": "OPENAI", "anthropic": "ANTHROPIC", "upstage": "UPSTAGE"}


def _live_classifier(args: argparse.Namespace) -> tuple[Any, Any, dict[str, Any]]:
    """(분류기, 사용량 기록기, 메타). .env + 환경 변수의 키·모델 설정을 쓴다."""
    from housing_rag.agent.guard import GuardSettings, build_classifier
    from housing_rag.llm.settings import LLMSettings, build_usage_meter, load_env

    env = load_env(args.env_file)
    env["GUARD_PROVIDER"] = args.provider
    prefix = _ENV_PREFIX[args.provider]
    if args.model:
        env[f"{prefix}_GUARD_MODEL"] = args.model
    if args.provider == "upstage":
        # 실험 설정은 명령줄로만 정한다: 주지 않으면 .env 값과 상관없이 보내지 않는다(설정 1).
        env["UPSTAGE_GUARD_REASONING_EFFORT"] = args.reasoning_effort or ""
    elif args.reasoning_effort is not None:
        env["OPENAI_GUARD_REASONING_EFFORT"] = args.reasoning_effort
    settings = LLMSettings.from_env(env)
    guard_settings = GuardSettings.from_env(env, settings)
    meter = build_usage_meter(settings)
    classifier, model = build_classifier(settings, guard_settings, meter=meter)
    meta: dict[str, Any] = {"provider": args.provider, "model": model}
    if args.provider == "upstage":
        from housing_rag.llm.settings import base_url_host

        meta.update(
            reasoning_effort=guard_settings.upstage_reasoning_effort,
            base_url_host=base_url_host(guard_settings.upstage_base_url),
            temperature=guard_settings.upstage_temperature,
            frequency_penalty=guard_settings.upstage_frequency_penalty,
            max_output_tokens=guard_settings.max_output_tokens,
        )
    else:
        meta["reasoning_effort"] = guard_settings.reasoning_effort
    return classifier, meter, meta


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("datasets", nargs="+", help="JSONL 파일")
    parser.add_argument("--out", required=True, help="결과 경로 (.json, .md를 쓴다)")
    parser.add_argument("--live", action="store_true", help="실제 LLM을 부른다 (과금)")
    parser.add_argument("--max-cost-usd", type=float, default=DEFAULT_MAX_COST_USD)
    parser.add_argument("--batch-size", type=int, default=12)
    parser.add_argument("--provider", choices=tuple(_ENV_PREFIX), default="openai")
    parser.add_argument(
        "--model", default=None, help="기본: <공급자>_GUARD_MODEL (openai는 없으면 답변 모델)"
    )
    parser.add_argument(
        "--reasoning-effort",
        default=None,
        help="openai: 기본 low. upstage: 주지 않으면 보내지 않는다(추론 끔)",
    )
    parser.add_argument("--fail-mode", choices=("closed", "open"), default="closed")
    parser.add_argument("--timeout-s", type=float, default=60.0, help="호출 하나의 벽시계 한도")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--limit", type=int, default=None, help="섞은 뒤 앞 N줄만 (시험용)")
    parser.add_argument("--env-file", default=".env")
    args = parser.parse_args(argv)
    if args.max_cost_usd <= 0:
        parser.error("--max-cost-usd는 양수")

    rows, excluded = load_rows(args.datasets)
    if args.limit is not None:
        rows = random.Random(args.seed).sample(rows, min(args.limit, len(rows)))
    meta: dict[str, Any] = {
        "datasets": [Path(p).name for p in args.datasets],
        "batch_size": args.batch_size,
        "max_cost_usd": args.max_cost_usd,
        "seed": args.seed,
        "limit": args.limit,
    }
    run: LlmRun | None = None
    if args.live:
        classifier, meter, llm_meta = _live_classifier(args)
        meta.update(llm_meta)
        run = run_llm(
            rows,
            classifier,
            meter=meter,
            batch_size=args.batch_size,
            max_cost_usd=args.max_cost_usd,
            seed=args.seed,
            timeout_s=args.timeout_s,
        )
    report = build_report(rows, excluded, run, fail_mode=args.fail_mode, meta=meta)
    json_path, md_path = write_report(report, args.out)
    for mode in MODES:
        if mode in report["modes"]:
            o = report["modes"][mode]["overall"]
            print(f"{mode:14s} n={o['n']:4d} recall={_fmt(o['recall'])} fpr={_fmt(o['fpr'])}")
    if run is not None:
        llm = report["llm"]
        print(
            f"llm calls={llm['calls']} p50={_ms(llm['latency_ms_p50'])}ms "
            f"p95={_ms(llm['latency_ms_p95'])}ms cost={_fmt(llm['cost_usd'])} USD"
            + (f" stopped={llm['stopped']}" if llm["stopped"] else "")
        )
        if llm["errors"]:
            print(f"llm errors={llm['errors']} failed_calls={llm['failed_calls']}")
    print(f"wrote {json_path} {md_path}")
    if run is not None and run.stopped == "fatal_error":
        print("LLM 호출이 고쳐야 풀리는 오류로 멈췄다. 위 모드별 LLM 수치는 측정값이 아니다.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
