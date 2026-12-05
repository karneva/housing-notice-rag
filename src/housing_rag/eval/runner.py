"""데이터셋 전체를 검색기에 돌려 질문별 결과(ItemOutcome)와 결과 파일을 만든다.

막힌(blocked) 질문
- 검색기가 색인 범위를 알려 주면(CorpusAware), 금본 문서가 하나라도 색인에 없는 질문은
  순위 지표에서 빼고 'blocked'로 따로 센다. 적재에 실패한 문서(예: 아직 받지 못하는 정정
  반영본) 때문에 생긴 손실을 검색 실패로 섞어 세지 않기 위해서다. 범위(notice_ids) 공고가
  모두 색인에 없을 때도 막힌 것으로 본다.
- 답 없는(unanswerable) 질문은 막히지 않는다.

결과 파일 (eval/results/<name>.json)
- config: 검색기 설정, 데이터셋 경로·해시, git 커밋·작업 트리 변경 여부, 파서 해시, 말뭉치 현황
- metrics: 전체 지표 (metrics.aggregate), per_category: 유형별 지표
- items: 질문별 순위 기록 (report가 이것으로 여러 실행의 공통 질문 지표를 다시 계산한다)
"""

from __future__ import annotations

import json
import platform
import subprocess
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from housing_rag.eval.dataset import UNANSWERABLE, EvalItem
from housing_rag.eval.matcher import (
    RetrievedChunk,
    is_forbidden,
    matched_groups,
    reachable_groups,
)
from housing_rag.eval.metrics import ItemOutcome, aggregate, per_category
from housing_rag.eval.retrievers import CorpusAware, Retriever, SearchFilters

DEFAULT_K = 10
TOP_SUMMARY = 10
SNIPPET_CHARS = 80


@dataclass
class RunConfig:
    k: int = DEFAULT_K
    scope: bool = True  # notice_ids가 있는 질문은 그 공고로 범위를 좁힌다
    abstain_threshold: float | None = None


@dataclass
class RunResult:
    name: str
    config: dict[str, Any]
    outcomes: list[ItemOutcome]
    metrics: dict[str, Any] = field(default_factory=dict)
    categories: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "config": self.config,
            "metrics": self.metrics,
            "per_category": self.categories,
            "items": [o.to_json() for o in self.outcomes],
        }


def _notice_of(document_id: str) -> str:
    parts = document_id.split("-")
    return parts[1] if len(parts) >= 2 and parts[0] == "applyhome" else document_id


def blocked_reason(item: EvalItem, indexed: set[str] | None) -> str:
    if indexed is None or item.category == UNANSWERABLE:
        return ""
    missing = sorted(item.gold_document_ids - indexed)
    if missing:
        return "gold document not indexed: " + ", ".join(missing)
    if item.notice_ids is not None:
        indexed_notices = {_notice_of(d) for d in indexed}
        if not set(item.notice_ids) & indexed_notices:
            return "scope notice not indexed: " + ", ".join(item.notice_ids)
    return ""


def evaluate_item(
    item: EvalItem,
    results: Sequence[RetrievedChunk],
    *,
    latency_ms: float = 0.0,
    corpus_by_document: dict[str, list[RetrievedChunk]] | None = None,
) -> ItemOutcome:
    """검색 결과(순위 순) 하나를 채점한다."""
    outcome = ItemOutcome(
        id=item.id,
        category=item.category,
        status="unanswerable" if not item.answerable else "scored",
        groups_total=len(item.groups),
        has_forbidden=bool(item.forbidden),
        top_score=results[0].score if results else None,
        n_results=len(results),
        latency_ms=latency_ms,
    )
    for rank, chunk in enumerate(results, start=1):
        groups = matched_groups(item, chunk) if item.answerable else set()
        new = groups - outcome.groups_found_at.keys()
        for group in new:
            outcome.groups_found_at[group] = rank
        if new:
            outcome.new_group_ranks.append(rank)
        forbidden = bool(item.forbidden) and is_forbidden(item, chunk)
        if forbidden:
            outcome.forbidden_ranks.append(rank)
        if rank <= TOP_SUMMARY:
            outcome.top.append(
                {
                    "rank": rank,
                    "document_id": chunk.document_id,
                    "page": chunk.page,
                    "end_page": chunk.end_page,
                    "score": round(chunk.score, 6),
                    "groups": sorted(groups),
                    "forbidden": forbidden,
                    "snippet": " ".join(chunk.text.split())[:SNIPPET_CHARS],
                }
            )
    if corpus_by_document is not None and item.answerable:
        pool = [c for d in item.gold_document_ids for c in corpus_by_document.get(d, ())]
        outcome.groups_reachable = len(reachable_groups(item, pool))
    return outcome


def run_items(
    items: Sequence[EvalItem],
    retriever: Retriever,
    config: RunConfig,
    *,
    clock: Callable[[], float] = time.perf_counter,
) -> list[ItemOutcome]:
    indexed: set[str] | None = None
    corpus_by_document: dict[str, list[RetrievedChunk]] | None = None
    if isinstance(retriever, CorpusAware):
        indexed = set(retriever.indexed_document_ids())
        corpus_by_document = {}
        for chunk in retriever.corpus_chunks():
            corpus_by_document.setdefault(chunk.document_id, []).append(chunk)

    outcomes: list[ItemOutcome] = []
    for item in items:
        reason = blocked_reason(item, indexed)
        if reason:
            outcomes.append(
                ItemOutcome(
                    id=item.id,
                    category=item.category,
                    status="blocked",
                    groups_total=len(item.groups),
                    has_forbidden=bool(item.forbidden),
                    blocked_reason=reason,
                )
            )
            continue
        filters = SearchFilters(notice_ids=item.notice_ids if config.scope else None)
        started = clock()
        try:
            results = retriever.search(item.question, config.k, filters)
            error = ""
        except Exception as exc:  # noqa: BLE001 - 질문 하나의 오류는 기록하고 계속한다
            results, error = [], f"{type(exc).__name__}: {exc}"
        latency_ms = (clock() - started) * 1000
        embed_ms = getattr(retriever, "last_embed_ms", None)
        outcome = evaluate_item(
            item,
            results[: config.k],
            latency_ms=latency_ms,
            corpus_by_document=corpus_by_document,
        )
        outcome.error = error
        outcome.embed_ms = None if embed_ms is None else float(embed_ms)
        outcomes.append(outcome)
    return outcomes


def git_state(cwd: str | Path = ".") -> dict[str, Any]:
    def run(*args: str) -> str | None:
        try:
            out = subprocess.run(
                ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=10, check=True
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return out.stdout.strip()

    commit = run("rev-parse", "HEAD")
    status = run("status", "--porcelain")
    return {"commit": commit, "dirty": bool(status) if status is not None else None}


def build_result(
    name: str,
    outcomes: list[ItemOutcome],
    config: RunConfig,
    extra_config: dict[str, Any],
) -> RunResult:
    full_config = {
        "k": config.k,
        "scope": config.scope,
        "abstain_threshold": config.abstain_threshold,
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "python": platform.python_version(),
        "git": git_state(),
        **extra_config,
    }
    return RunResult(
        name=name,
        config=full_config,
        outcomes=outcomes,
        metrics=aggregate(outcomes, abstain_threshold=config.abstain_threshold),
        categories=per_category(outcomes, abstain_threshold=config.abstain_threshold),
    )


def write_result(result: RunResult, results_dir: str | Path) -> Path:
    path = Path(results_dir) / f"{result.name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(result.to_json(), ensure_ascii=False, indent=1, default=_json_default),
        encoding="utf-8",
    )
    return path


def _json_default(value: Any) -> Any:
    if isinstance(value, set | frozenset | tuple):
        return sorted(value)
    return str(value)


def load_outcomes(data: dict[str, Any]) -> list[ItemOutcome]:
    return [ItemOutcome.from_json(row) for row in data.get("items", [])]


def iter_result_files(paths: Iterable[str | Path]) -> list[dict[str, Any]]:
    return [json.loads(Path(p).read_text(encoding="utf-8")) for p in paths]
