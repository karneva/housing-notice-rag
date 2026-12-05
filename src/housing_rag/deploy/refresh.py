"""자동 갱신: 새 공고 수집 → 작업 DB 적재 → 경쟁률 → 공고 목록 → 원격 게시(롤링 창) → 확인 → 보고.

    python -m housing_rag.deploy.refresh --dry-run            # 먼저: 원격에 쓰지 않는다
    python -m housing_rag.deploy.refresh                      # 게시까지
        [--target-env NEON_DIRECT_URL] [--work-env DATABASE_URL] [--work-database housing_refresh]
        [--collect-dir data/raw/applyhome-national] [--report-dir data/refresh]
        [--window-months 12] [--min-window-months 9] [--collect-months 2]
        [--competition-months 3] [--skip-competition] [--cost-cap-usd 0.5]
        [--corrections data/corrections/mappings.json]

원본(SOURCE) DB를 무엇으로 하나 (결정과 이유)
- 원격(Neon)에 바로 적재(wiring.load_original을 Neon에 대고 부르기)는 하지 않는다. 그 적재기는
  문서마다 배치를 게시(포인터 교체)하므로, 중간에 실패하면 원격이 반쯤 바뀐 채로 남는다(이 명령의
  "모든 검사가 통과한 뒤에만 게시" 규칙과 맞지 않는다). 원격 왕복이 문서마다 수십 번이라 느리다.
- 로컬 게시본(public)을 원본으로 두는 길은 GitHub Actions에서 쓸 수 없다(로컬 DB에 닿지 않는다).
  로컬 public은 답변 평가가 쓰는 복사본이기도 해서 자동 작업이 고치면 안 된다.
- 그래서 매 실행마다 **작업 DB를 원격 게시본에서 씨앗을 받아 새로 만든다**(prepare_work). 작업 DB는
  로컬 PostgreSQL의 별도 데이터베이스(기본 housing_refresh, 스키마 refresh_work)이고 CI에서는
  pgvector 서비스 컨테이너다. 원격의 게시 배치·공고·문서·공고 버전·정정 안내 박스를 그대로 복사하고
  (작다), 청크는 이번에 새 문서가 들어오는 공고의 것만 복사한다(정정·재적재 판단에 필요한 버전
  기록). 그 위에 같은 적재기(wiring)로 새 문서를 게시하고, deploy.publish로 원격에 옮긴다.
  게시 순번은 원격 순번 다음부터 이어지므로(MAX+1) 갈라짐 검사를 통과한다.
- 대가: 원격이 서빙 데이터의 기준(system of record)이 된다. 자동 갱신이 한 번 게시한 뒤에는 로컬
  public에서 deploy.publish로 원격에 올리면 "원격에만 있는 게시 배치"로 거부된다(그게 안전장치다).
  그래서 정정공고 반영도 이 명령 안에서 한다(아래 '정정공고'). 로컬 public(평가용)은 갱신과
  상관없이 그대로다. 로컬 public + publish --replace는 갱신이 실은 공고를 지우므로 최후 수단이다.

정정공고 (정정 대상 문서가 적힌 것: 항목 단위 부분 대체, wiring.load_correction)
- 항목 매핑(어느 항목을 교체·삭제·추가했는지)은 사람이 확인한다. 매핑 파일(--corrections, 기본
  data/corrections/mappings.json, 저장소에 커밋)에 그 문서의 매핑이 있으면 작업 DB에서
  load_correction으로 다음 공고 버전을 게시하고, 같은 게시 경로로 원격에 올린다.
- 매핑이 없으면 싣지 않고(임베딩도 하지 않는다) needs_review로 보고한다. 이때
  · 원격 notice_versions에 그 공고의 다음 버전을 'validating'(새 정정공고 검증 중)으로 표시하고
    (mark_corrections 단계. 게시가 지우지 않고, 나중에 정정이 게시되면 'published'로 바뀐다),
  · 보고 폴더에 매핑 서식(correction-mappings.template.json: 정정공고 청크의 항목 번호와 공고의
    현재 항목 번호)을 남기고,
  · 실행은 needs_review 상태·종료 코드 4로 끝난다(예약 실행이 실패 알림을 보낸다).
- 서빙 화면은 아직 이 표시를 읽지 않는다(답변 경로 agent/graph·answer의 몫, README '한계').
- 작업 DB의 이전 상태를 믿지 않으므로 다시 돌리면 처음부터 같은 결과를 만든다(멱등·이어서 하기).
  돈이 드는 임베딩은 영속 캐시(store.embedding_cache)와 장부의 실행별 비용 상한이 막는다.

단계 (run_refresh, 실패하면 그 자리에서 멈춘다)
1. inspect: 원격 게시본 상태(순번, 데이터 기준일, 행 수, 크기, 임베딩 형식·출처). 읽기만.
2. prepare_work: 작업 DB를 비우고 원격에서 씨앗을 받는다(위).
3. collect: 청약홈 목록·공고문(ingest.collect_applyhome). 기간은 원격 데이터 기준일 2주 전과
   오늘에서 --collect-months 전 중 이른 날부터 오늘까지(창 시작보다 앞서지는 않는다).
   수집 기록(manifest)이 없으면(CI) 원격 문서로 만든 씨앗 기록을 먼저 쓴다: 이미 게시된 첨부는
   다시 받지 않고, 새 판은 직전 문서의 정정으로 이어진다. 적재 대상 = 기간 안의 수집 기록 중
   원격 documents에 없는 문서.
4. load: 파싱(캐시) → 청킹·정정 박스·검증(deploy.corpus_stats) → 임베딩(캐시, 비용 상한) → 작업
   DB에 게시(deploy.load_corpus.load_documents → wiring.load_original). 정정 대상이 적힌 정정공고는
   매핑 파일에 있으면 wiring.load_correction으로 싣고, 없으면 needs_review(위 '정정공고').
   공고일이 오늘 + 7일보다 뒤인 문서(파싱 오류 의심)도 싣지 않고 needs_review로 보고한다.
   임베더의 출처가 원격과 다르면 돈을 내기 전에 멈춘다.
5. competition: 최근 --competition-months 공고의 경쟁률을 공공데이터포털에서 받아 작업 DB에 적재·
   교차 검증(sources.competition_load). 불일치면 실패.
6. catalog: 공고 목록(주택명) = 원격 notice_catalog 행 + 패키지 파일 + 이번 목록. 원격 테이블에
   넣을 바뀐 행을 고른다(store.notice_catalog '공고 목록 테이블': 다시 배포하지 않아도 서빙이
   새 이름을 찾는다). 보고 폴더에 파일로도 남긴다(--update-packaged-catalog면 패키지 파일도 고친다).
7. plan: 롤링 창(deploy.retention)과 게시 dry-run(deploy.publish). 창은 --window-months부터
   줄여 가며 "지운 뒤 예상 크기 + 새 청크"가 --max-target-mb 안에 드는 가장 긴 창을 고른다
   (--min-window-months까지). 갈라짐·임베딩 출처 불일치·창 안전장치·예산 초과면 거부(원격에
   아무것도 쓰지 않는다).
   --dry-run은 여기서 끝난다(임베딩도 하지 않고 예상 비용만 낸다).
8. prune → publish → mark_corrections → write_catalog: 원격에 쓰는 단계. 각각 트랜잭션 하나이고
   멱등이다. 지우기를 먼저 하고 VACUUM한 뒤 게시해서 새 청크가 빈 자리를 다시 쓴다(크기가 잠깐이라도
   예산을 넘지 않게). mark_corrections는 매핑을 기다리는 정정공고의 공고에 'validating' 표시를 쓴다.
   중간에 실패하면 원격은 일관된 상태(앞 단계까지 반영)로 남고, 다시 돌리면 나머지를 마친다.
9. verify: 포인터가 작업 DB와 같은지, 데이터 기준일이 뒤로 가지 않았는지(새 문서가 있으면 앞으로
   갔는지), 새 공고가 원격에 청크와 함께 있는지, 벡터(HNSW)·키워드(GIN) 검색이 되는지, 공고 목록
   행이 들어갔는지, 크기가 예산 안인지.
10. 보고: 보고 폴더(<report-dir>/<run_id>/report.json·report.md, latest.json)와 GITHUB_STEP_SUMMARY.
    접속 주소·인증키는 쓰지 않는다(deploy.connection.redact). 질문이 없는 작업이라 질문 원문도 없다.

종료 코드: 0 성공·dry-run, 1 단계 실패(원격에 쓰기 전이면 원격 그대로), 2 거부(안전장치),
3 확인 실패(게시는 됐는데 검사가 틀림: 보고서를 볼 것), 4 게시는 성공했지만 사람이 볼 문서가 남음
(needs_review: 정정공고 매핑 등). GitHub Actions에서는 그 문서마다 ::warning:: 주석도 남긴다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Protocol

import psycopg
from psycopg import sql as pgsql

from housing_rag.deploy import publish as pub
from housing_rag.deploy import retention as ret
from housing_rag.deploy import sizing
from housing_rag.deploy.connection import (
    DeployError,
    check_identifier,
    connect,
    redact,
    resolve_env_url,
)
from housing_rag.store import repository as repo
from housing_rag.store import schema

Log = Callable[[str], None]
KST = timezone(timedelta(hours=9))
MIB = 1024 * 1024

DEFAULT_WORK_DATABASE = "housing_refresh"
DEFAULT_WORK_SCHEMA = "refresh_work"
DEFAULT_COLLECT_DIR = Path("data/raw/applyhome-national")
DEFAULT_REPORT_DIR = Path("data/refresh")
DEFAULT_COMPETITION_RAW_DIR = Path("data/raw/competition")
DEFAULT_COLLECT_MONTHS = 2
DEFAULT_COMPETITION_MONTHS = 3
DEFAULT_MIN_WINDOW_MONTHS = 9
DEFAULT_COST_CAP_USD = 0.5
DEFAULT_CORRECTIONS_PATH = Path("data/corrections/mappings.json")
DATA_AS_OF_OVERLAP_DAYS = 14
FUTURE_BASE_DATE_DAYS = 7  # 공고일이 오늘 + 이 일수보다 뒤면 파싱 오류로 보고 싣지 않는다
NEEDS_MAPPING_REASON = "correction with target: needs item mappings (wiring.load_correction)"
CORRECTION_TEMPLATE_NAME = "correction-mappings.template.json"
WORK_SCHEMA_MARKER = "housing-rag refresh work schema (dropped and recreated every run)"

STEP_ORDER = (
    "inspect",
    "prepare_work",
    "collect",
    "load",
    "competition",
    "catalog",
    "plan",
    "prune",
    "publish",
    "mark_corrections",
    "write_catalog",
    "verify",
)
WRITE_STEPS = frozenset({"prune", "publish", "mark_corrections", "write_catalog"})

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2
EXIT_VERIFY_FAILED = 3
EXIT_NEEDS_REVIEW = 4


class RefreshRefused(DeployError):
    """사전 검사가 게시를 거부했다 (원격에 쓰지 않았다)."""


# ---------------------------------------------------------------------------
# 단계 결과
# ---------------------------------------------------------------------------


@dataclass
class TargetState:
    publish_seq: int | None
    batch_id: str | None
    data_as_of: date | None
    counts: dict[str, int]
    database_bytes: int
    storage: str
    dim: int
    identity_provider: str | None = None
    identity_model: str | None = None
    catalog_rows: int | None = None  # notice_catalog 테이블 행 (없으면 None)

    def summary(self) -> dict[str, Any]:
        out = asdict(self)
        out["data_as_of"] = None if self.data_as_of is None else self.data_as_of.isoformat()
        out["database_mb"] = round(self.database_bytes / MIB, 1)
        return out


@dataclass
class CollectResult:
    since: date
    begin: str  # YYYYMM
    end: str
    refs: list[dict[str, Any]] = field(default_factory=list)  # 목록 행 (house_manage_no, name, …)
    pending: list[dict[str, Any]] = field(default_factory=list)  # 적재할 수집 기록 (manifest 줄)
    stats: dict[str, Any] = field(default_factory=dict)
    seeded_manifest: int = 0

    def summary(self) -> dict[str, Any]:
        return {
            "since": self.since.isoformat(),
            "months": f"{self.begin}-{self.end}",
            "listed_notices": len(self.refs),
            "pending_documents": len(self.pending),
            "pending_ids": [r["document_id"] for r in self.pending][:50],
            "seeded_manifest_records": self.seeded_manifest,
            "collector": self.stats,
        }


@dataclass
class LoadResult:
    dry_run: bool = False
    attempted: int = 0
    prepared_chunks: int = 0
    published: dict[str, int] = field(default_factory=dict)  # 문서 → 청크 수
    already: list[str] = field(default_factory=list)
    quarantined: dict[str, str] = field(default_factory=dict)
    needs_review: dict[str, str] = field(default_factory=dict)  # 사람이 매핑할 정정공고 등
    # 매핑을 기다리는 정정공고: 공고 → 문서 (원격에 'validating' 표시를 쓴다)
    pending_corrections: dict[str, str] = field(default_factory=dict)
    # 매핑 파일로 반영한 정정공고: 문서 → {notice_id, notice_version, chunks, closed}
    corrections_applied: dict[str, dict[str, Any]] = field(default_factory=dict)
    corrections_planned: list[str] = field(default_factory=list)  # dry-run: 반영할 정정공고
    correction_template: str | None = None  # 매핑 서식 파일
    new_notices: list[str] = field(default_factory=list)
    new_notice_dates: dict[str, str] = field(default_factory=dict)
    seeded_chunk_notices: int = 0
    embedding: dict[str, Any] = field(default_factory=dict)

    @property
    def chunks_written(self) -> int:
        return sum(self.published.values())

    def summary(self) -> dict[str, Any]:
        out = asdict(self)
        out["chunks_written"] = self.chunks_written
        return out


@dataclass
class CatalogResult:
    total: int
    listed: int
    to_write: list[Any] = field(default_factory=list)  # CatalogRow
    file: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "listed": self.listed,
            "to_write": len(self.to_write),
            "file": self.file,
        }


@dataclass
class PublishPlan:
    window_months: int
    cutoff: date
    as_of: date
    retention: ret.RetentionPlan
    new_chunks: int
    projected_bytes: int
    budget_bytes: int | None
    publish_dry: dict[str, Any] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    windows_tried: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def summary(self) -> dict[str, Any]:
        return {
            "window_months": self.window_months,
            "cutoff": self.cutoff.isoformat(),
            "as_of": self.as_of.isoformat(),
            "delete_notices": self.retention.delete_notices,
            "delete_rows": self.retention.rows,
            "new_chunks": self.new_chunks,
            "database_mb": None
            if self.retention.database_bytes is None
            else round(self.retention.database_bytes / MIB, 1),
            "projected_mb": round(self.projected_bytes / MIB, 1),
            "budget_mb": None if self.budget_bytes is None else round(self.budget_bytes / MIB, 1),
            "windows_tried": self.windows_tried,
            "publish_dry": self.publish_dry,
            "problems": self.problems,
        }


@dataclass
class VerifyResult:
    checks: dict[str, bool] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(self.checks.values())

    def summary(self) -> dict[str, Any]:
        return {"ok": self.ok, **asdict(self)}


@dataclass
class RefreshReport:
    run_id: str
    dry_run: bool
    started_at: str
    finished_at: str | None = None
    status: str = "running"  # ok | dry_run | needs_review | refused | failed | verify_failed
    failed_step: str | None = None
    error: str | None = None
    target_written: bool = False  # 원격에 쓰는 단계를 시작했는가
    steps: dict[str, dict[str, Any]] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    # 사람이 볼 문서 → 이유 (정정공고 매핑, 미래 공고일 등). 게시가 성공해도 종료 코드 4
    needs_review: dict[str, str] = field(default_factory=dict)

    @property
    def exit_code(self) -> int:
        return {
            "ok": EXIT_OK,
            "dry_run": EXIT_OK,
            "needs_review": EXIT_NEEDS_REVIEW,
            "refused": EXIT_REFUSED,
            "verify_failed": EXIT_VERIFY_FAILED,
        }.get(self.status, EXIT_FAILED)

    def to_json(self) -> str:
        return redact(json.dumps(asdict(self), ensure_ascii=False, indent=2, default=str))


# ---------------------------------------------------------------------------
# 단계 계약 (테스트는 가짜 구현으로 순서·실패 처리를 본다)
# ---------------------------------------------------------------------------


class RefreshSteps(Protocol):
    def inspect_target(self) -> TargetState: ...

    def prepare_work(self, state: TargetState) -> dict[str, Any]: ...

    def collect(self, state: TargetState) -> CollectResult: ...

    def load(
        self, state: TargetState, collected: CollectResult, *, dry_run: bool
    ) -> LoadResult: ...

    def refresh_competition(self, collected: CollectResult) -> dict[str, Any]: ...

    def build_catalog(self, collected: CollectResult, *, dry_run: bool) -> CatalogResult: ...

    def plan(self, state: TargetState, loaded: LoadResult) -> PublishPlan: ...

    def prune(self, plan: PublishPlan) -> dict[str, Any]: ...

    def publish(self, plan: PublishPlan) -> dict[str, Any]: ...

    def mark_pending_corrections(self, loaded: LoadResult) -> dict[str, Any]: ...

    def write_catalog(self, catalog: CatalogResult) -> dict[str, Any]: ...

    def verify(
        self, before: TargetState, plan: PublishPlan, loaded: LoadResult
    ) -> VerifyResult: ...

    def close(self) -> None: ...


class _StepFailed(Exception):
    pass


def _summary(value: Any) -> Any:
    summary = getattr(value, "summary", None)
    if callable(summary):
        return summary()
    return value


def run_refresh(
    steps: RefreshSteps,
    *,
    dry_run: bool,
    skip_competition: bool = False,
    log: Log = print,
    run_id: str | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> RefreshReport:
    """단계를 순서대로 돌린다 (모듈 설명). 원격에 쓰는 단계는 사전 검사가 모두 통과해야 시작한다.

    실패한 단계 뒤의 단계는 돌리지 않는다. 쓰기 단계 전에 실패하면 report.target_written=False
    (원격 그대로)다. 예외는 삼키고 report.status·error에 남긴다(오류 문구는 redact).
    """
    report = RefreshReport(
        run_id=run_id or clock().strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6],
        dry_run=dry_run,
        started_at=clock().isoformat(timespec="seconds"),
    )

    def step(name: str, fn: Callable[[], Any]) -> Any:
        if name in WRITE_STEPS:
            report.target_written = True
        log(f"[{name}] 시작")
        started = time.perf_counter()
        try:
            value = fn()
        except Exception as exc:  # noqa: BLE001 - 단계 실패를 보고서에 남기고 멈춘다
            seconds = round(time.perf_counter() - started, 1)
            message = f"{type(exc).__name__}: {redact(exc)}"[:1000]
            report.steps[name] = {"status": "failed", "seconds": seconds, "error": message}
            report.failed_step = name
            report.error = message
            report.status = "refused" if isinstance(exc, RefreshRefused) else "failed"
            log(f"[{name}] 실패 ({seconds}s): {message}")
            raise _StepFailed(name) from exc
        seconds = round(time.perf_counter() - started, 1)
        report.steps[name] = {"status": "ok", "seconds": seconds, "summary": _summary(value)}
        log(f"[{name}] 끝 ({seconds}s)")
        return value

    try:
        state: TargetState = step("inspect", steps.inspect_target)
        step("prepare_work", lambda: steps.prepare_work(state))
        collected: CollectResult = step("collect", lambda: steps.collect(state))
        loaded: LoadResult = step("load", lambda: steps.load(state, collected, dry_run=dry_run))
        report.needs_review = dict(sorted(loaded.needs_review.items()))
        report.warnings += [f"{k}: {v}" for k, v in report.needs_review.items()]
        if skip_competition:
            report.steps["competition"] = {"status": "skipped"}
        else:
            step("competition", lambda: steps.refresh_competition(collected))
        catalog: CatalogResult = step(
            "catalog", lambda: steps.build_catalog(collected, dry_run=dry_run)
        )
        plan: PublishPlan = step("plan", lambda: steps.plan(state, loaded))
        if dry_run:
            report.status = "dry_run"
            if not plan.ok:
                report.warnings += [f"게시 거부 예정: {p}" for p in plan.problems]
            return report
        if not plan.ok:
            report.status = "refused"
            report.failed_step = "plan"
            report.error = "; ".join(plan.problems)
            return report
        step("prune", lambda: steps.prune(plan))
        step("publish", lambda: steps.publish(plan))
        step("mark_corrections", lambda: steps.mark_pending_corrections(loaded))
        step("write_catalog", lambda: steps.write_catalog(catalog))
        verified: VerifyResult = step("verify", lambda: steps.verify(state, plan, loaded))
        report.warnings += verified.warnings
        if verified.ok and report.needs_review:
            # 게시는 성공했다. 그래도 반영하지 못한 문서가 있으니 성공으로 끝내지 않는다.
            report.status = "needs_review"
            report.error = (
                f"사람 확인이 필요한 문서 {len(report.needs_review)}건 (정정공고 항목 매핑 등): "
                "보고서의 needs_review와 docs/runbook-refresh.md 6절"
            )
        elif verified.ok:
            report.status = "ok"
        else:
            report.status = "verify_failed"
            report.failed_step = "verify"
            report.error = "확인 실패: " + ", ".join(k for k, v in verified.checks.items() if not v)
    except _StepFailed:
        pass
    finally:
        try:
            steps.close()
        except Exception as exc:  # noqa: BLE001 - 닫기 실패는 결과를 바꾸지 않는다
            log(f"close 실패: {type(exc).__name__}")
        report.finished_at = clock().isoformat(timespec="seconds")
    return report


# ---------------------------------------------------------------------------
# 순수 계산 (단위 테스트 대상)
# ---------------------------------------------------------------------------


def today_kst(now: datetime | None = None) -> date:
    return (now or datetime.now(UTC)).astimezone(KST).date()


def yyyymm(day: date) -> str:
    return f"{day.year:04d}{day.month:02d}"


def collect_since(
    today: date,
    data_as_of: date | None,
    *,
    collect_months: int,
    window_months: int,
) -> date:
    """수집 기간의 시작(공고일). 데이터 기준일 2주 전과 오늘에서 collect_months 전 중 이른 날,
    단 창 시작(오늘 기준 window_months 전)보다 앞서지 않는다."""
    candidates = [ret.months_before(today, collect_months)]
    if data_as_of is not None:
        candidates.append(data_as_of - timedelta(days=DATA_AS_OF_OVERLAP_DAYS))
    floor = ret.months_before(today, window_months)
    return max(min(candidates), floor)


def pending_records(
    manifest_rows: Iterable[Mapping[str, Any]], since: date, known_documents: set[str]
) -> list[dict[str, Any]]:
    """기간(모집공고일 >= since) 안의 수집 기록 중 원격에 없는 문서 (문서 ID마다 마지막 줄)."""
    latest: dict[str, dict[str, Any]] = {}
    for row in manifest_rows:
        document_id = row.get("document_id")
        notice_date = row.get("notice_date")
        if not document_id or not notice_date or document_id in known_documents:
            continue
        try:
            when = date.fromisoformat(str(notice_date)[:10])
        except ValueError:
            continue
        if when >= since:
            latest[str(document_id)] = dict(row)
    return sorted(
        latest.values(), key=lambda r: (r["notice_date"], r["notice_id"], r["document_id"])
    )


def classify_quarantine(reason: str) -> bool:
    """사람이 볼 격리인가: 정정공고 매핑·이미 버전이 있는 공고에 온 새 판 (자동으로 못 싣는다)."""
    markers = (
        "needs item mappings",
        "already has published versions",
        "reissue without correction target",
        "original after corrected reissue",
        "correction box",
        "missing_correction_target",
        "correction mapping",
        "future base_date",
    )
    lowered = reason.lower()
    return any(m in lowered for m in markers)


def read_correction_mappings(path: Path | None) -> dict[str, list[Any]]:
    """매핑 파일 → {정정공고 문서 ID: [CorrectionMapping]}. 파일이 없으면 빈 사전.

    형식 (보고 폴더의 correction-mappings.template.json과 같다. '_'로 시작하는 키는 설명이라 읽지
    않는다. mappings가 빈 항목은 아직 채우지 않은 서식이라 건너뛴다):
        {"applyhome-2026000123-2-1": {"mappings": [
            {"item_no": "Ⅳ-1", "action": "replace", "reason": "소득 기준 변경"}]}}
    action: replace(항목 교체) | delete(항목 삭제) | add(새 항목).
    """
    from housing_rag.ingest.versioning import CorrectionAction, CorrectionMapping

    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DeployError(f"정정공고 매핑 파일을 읽지 못했다 ({path}): {exc}") from exc
    if not isinstance(data, dict):
        raise DeployError(f"정정공고 매핑 파일은 문서 ID → 항목의 객체여야 한다: {path}")
    out: dict[str, list[Any]] = {}
    for document_id, entry in data.items():
        if str(document_id).startswith("_"):
            continue
        items = entry.get("mappings") if isinstance(entry, dict) else None
        if not isinstance(items, list):
            raise DeployError(f"{path}: {document_id}: mappings 목록이 없다")
        mappings = []
        for item in items:
            if not isinstance(item, dict):
                raise DeployError(f"{path}: {document_id}: 매핑은 객체여야 한다")
            try:
                action = CorrectionAction(str(item.get("action", "")).strip().lower())
            except ValueError as exc:
                raise DeployError(
                    f"{path}: {document_id}: action은 replace|delete|add: {item.get('action')!r}"
                ) from exc
            item_no = str(item.get("item_no") or "").strip()
            if not item_no:
                raise DeployError(f"{path}: {document_id}: item_no가 비었다")
            mappings.append(CorrectionMapping(item_no, action, str(item.get("reason") or "")))
        if mappings:
            out[str(document_id)] = mappings
    return out


def _annotation(text: str) -> str:
    return str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def github_annotations(report: RefreshReport) -> list[str]:
    """GitHub Actions 주석 줄 (실행 화면·알림에 보인다). 비밀값은 redact를 거친다."""
    lines = [
        f"::warning title=사람 확인 필요 {document_id}::{_annotation(redact(reason))[:500]}"
        for document_id, reason in report.needs_review.items()
    ]
    if report.status in ("failed", "refused", "verify_failed"):
        lines.append(
            f"::error title=refresh {report.status} ({report.failed_step})::"
            f"{_annotation(redact(report.error or ''))[:1000]}"
        )
    return lines


def choose_window(
    stats: Sequence[ret.NoticeStat],
    *,
    as_of: date,
    max_months: int,
    min_months: int,
    database_bytes: int,
    new_chunks: int,
    storage: str,
    dim: int,
    budget_bytes: int | None,
) -> tuple[int | None, list[dict[str, Any]]]:
    """지운 뒤 예상 크기 + 새 청크가 예산 안에 드는 가장 긴 창. (개월 수 또는 None, 시도 기록).

    지운 행의 자리는 VACUUM 뒤 새 행이 다시 쓰므로 예상 = 지금 크기 - 지울 청크 + 새 청크
    (청크당 바이트는 deploy.sizing 실측). 지울 것이 새로 넣을 것보다 많으면 파일 크기는 그대로고
    빈 자리가 다음 게시에 쓰인다.
    """
    per_chunk = sizing.estimated_bytes_per_chunk(storage, dim)
    tried: list[dict[str, Any]] = []
    for months in range(max_months, min_months - 1, -1):
        cutoff = ret.window_cutoff(as_of, months)
        expired, _, _ = ret.select_expired(stats, cutoff)
        freed = sum(s.chunks for s in expired) * per_chunk
        live = database_bytes - freed + new_chunks * per_chunk
        fits = budget_bytes is None or live <= budget_bytes
        tried.append(
            {
                "months": months,
                "cutoff": cutoff.isoformat(),
                "delete_notices": len(expired),
                "projected_live_mb": round(live / MIB, 1),
                "fits": fits,
            }
        )
        if fits:
            return months, tried
    return None, tried


# ---------------------------------------------------------------------------
# 실제 단계
# ---------------------------------------------------------------------------


@dataclass
class RefreshConfig:
    target_url: str
    work_url: str
    work_database: str | None = DEFAULT_WORK_DATABASE
    work_schema: str = DEFAULT_WORK_SCHEMA
    target_schema: str | None = None
    collect_dir: Path = DEFAULT_COLLECT_DIR
    parse_cache_dir: Path | None = Path("eval/.cache")
    competition_raw_dir: Path = DEFAULT_COMPETITION_RAW_DIR
    run_dir: Path = DEFAULT_REPORT_DIR / "run"
    ledger: Path = DEFAULT_REPORT_DIR / "embedding-ledger.json"
    run_name: str = "refresh"
    window_months: int = ret.DEFAULT_WINDOW_MONTHS
    min_window_months: int = DEFAULT_MIN_WINDOW_MONTHS
    collect_months: int = DEFAULT_COLLECT_MONTHS
    competition_months: int = DEFAULT_COMPETITION_MONTHS
    cost_cap_usd: float = DEFAULT_COST_CAP_USD
    max_delete_fraction: float = ret.DEFAULT_MAX_DELETE_FRACTION
    max_target_bytes: int | None = pub.DEFAULT_MAX_TARGET_MB * MIB
    update_packaged_catalog: bool = False
    corrections_path: Path | None = None  # 정정공고 항목 매핑 파일 (read_correction_mappings)
    parse_jobs: int = 1
    env_file: str | None = ".env"
    dry_run: bool = False
    today: date | None = None

    def validate(self) -> None:
        check_identifier(self.work_schema)
        if self.work_schema == "public":
            raise DeployError("작업 스키마로 public을 쓰지 않는다 (매 실행 지우고 새로 만든다)")
        if self.work_database is not None:
            check_identifier(self.work_database, "데이터베이스")
        if not 1 <= self.min_window_months <= self.window_months:
            raise ValueError("1 <= --min-window-months <= --window-months")
        if self.collect_months < 1 or self.competition_months < 1:
            raise ValueError("--collect-months·--competition-months는 1 이상")
        if self.cost_cap_usd <= 0:
            raise ValueError("--cost-cap-usd는 양수")


# 주입 가능한 외부 의존 (테스트는 가짜로 바꾼다: 네트워크·PDF·유료 API 없음)
Lister = Callable[[str, str], list[dict[str, Any]]]  # (begin, end) → 목록 행
Collector = Callable[[Path, str, str], dict[str, Any]]  # (폴더, begin, end) → 통계
Parser = Callable[[Sequence[Any], Path | None], Mapping[str, Any]]  # 문서 → ParseResult
EmbedderFactory = Callable[[int], Any]  # 차원 → deploy.load_corpus.LoadEmbedder
CompetitionFetch = Callable[[Sequence[str]], tuple[list[dict], list[dict]]]


class LiveSteps:
    """RefreshSteps의 실제 구현 (모듈 설명). 연결은 처음 쓸 때 연다."""

    # 원격 → 작업 DB로 그대로 복사하는 테이블 (외래키 순서). 열은 publish 명세와 같다.
    SEED_SPECS = (
        pub.BATCHES,
        pub.NOTICES,
        pub.DOCUMENTS,
        pub.NOTICE_VERSIONS,
        pub.CORRECTION_NOTES,
    )

    def __init__(
        self,
        config: RefreshConfig,
        *,
        lister: Lister | None = None,
        collector: Collector | None = None,
        parser: Parser | None = None,
        embedder_factory: EmbedderFactory | None = None,
        competition_fetch: CompetitionFetch | None = None,
        log: Log = print,
    ) -> None:
        config.validate()
        self.config = config
        self.log = log
        self.today = config.today or today_kst()
        self._lister = lister
        self._collector = collector
        self._http: Any = None
        self._parser = parser
        self._embedder_factory = embedder_factory
        self._competition_fetch = competition_fetch
        self._target: psycopg.Connection | None = None
        self._work: psycopg.Connection | None = None
        self._work_source: psycopg.Connection | None = None
        self._work_url: str | None = None
        self._loader: Any = None
        self._before_seq: int | None = None

    # -- 연결 ---------------------------------------------------------------

    @property
    def target(self) -> psycopg.Connection:
        if self._target is None:
            conn = connect(
                self.config.target_url, autocommit=True, application_name="housing-rag-refresh"
            )
            if self.config.target_schema:
                pub.use_target_schema(conn, self.config.target_schema, create=False)
            if self.config.dry_run:
                conn.execute("SET default_transaction_read_only = on")
            self._target = conn
        return self._target

    @property
    def work(self) -> psycopg.Connection:
        if self._work is None:
            raise DeployError("작업 DB가 준비되지 않았다 (prepare_work 먼저)")
        return self._work

    def _work_database_url(self) -> str:
        from psycopg.conninfo import make_conninfo

        from housing_rag.deploy.load_corpus import check_local

        check_local("WORK", self.config.work_url)  # 작업 DB는 로컬(또는 CI 서비스)만
        name = self.config.work_database
        if name is None:
            return self.config.work_url
        with connect(self.config.work_url, autocommit=True) as admin:
            exists = admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,))
            if exists.fetchone() is None:
                admin.execute(pgsql.SQL("CREATE DATABASE {}").format(pgsql.Identifier(name)))
                self.log(f"작업 데이터베이스 {name} 생성")
        return make_conninfo(self.config.work_url, dbname=name)

    def close(self) -> None:
        for conn in (self._work_source, self._work, self._target):
            if conn is not None:
                conn.close()
        if self._http is not None:
            self._http.client.close()

    # -- 1. inspect ---------------------------------------------------------

    def inspect_target(self) -> TargetState:
        conn = self.target
        seq_batch = pub._target_pointer(conn)
        spec = repo.embedding_spec(conn, current_schema_only=True)
        if spec is None or seq_batch[1] is None:
            raise DeployError(
                "원격에 게시본이 없다: 처음 적재는 deploy.publish로 한다 (갱신은 증분만)"
            )
        identity = repo.get_embedding_identity(conn)
        catalog_rows = None
        if pub._table_exists(conn, "notice_catalog"):
            row = conn.execute("SELECT count(*) FROM notice_catalog").fetchone()
            catalog_rows = int(row[0]) if row else 0
        state = TargetState(
            publish_seq=int(seq_batch[1]),
            batch_id=seq_batch[0],
            data_as_of=repo.published_data_as_of(conn),
            counts=pub.target_counts(conn),
            database_bytes=ret.database_bytes(conn),
            storage=spec.storage,
            dim=spec.dim,
            identity_provider=identity.provider,
            identity_model=identity.model,
            catalog_rows=catalog_rows,
        )
        self._before_seq = state.publish_seq
        return state

    # -- 2. prepare_work ----------------------------------------------------

    def prepare_work(self, state: TargetState) -> dict[str, Any]:
        self._work_url = self._work_database_url()
        name = self.config.work_schema
        conn = connect(self._work_url, autocommit=True, application_name="housing-rag-refresh")
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        # 이 명령이 만든 스키마(표지)이거나 전용 작업 데이터베이스 안일 때만 지운다:
        # --work-database ''(기본 DB)에서 다른 스키마 이름을 주면 남의 스키마를 지우지 않는다.
        found = conn.execute(
            "SELECT obj_description(oid, 'pg_namespace') FROM pg_namespace WHERE nspname = %s",
            (name,),
        ).fetchone()
        ours = found is None or found[0] == WORK_SCHEMA_MARKER
        if not ours and self.config.work_database is None:
            conn.close()
            raise DeployError(
                f"작업 스키마 {name}가 이미 있고 갱신이 만든 스키마가 아니다: 지우지 않는다 "
                "(--work-schema로 다른 이름을 주거나 전용 --work-database를 쓴다)"
            )
        conn.execute(pgsql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(pgsql.Identifier(name)))
        conn.execute(pgsql.SQL("CREATE SCHEMA {}").format(pgsql.Identifier(name)))
        conn.execute(
            pgsql.SQL("COMMENT ON SCHEMA {} IS {}").format(
                pgsql.Identifier(name), pgsql.Literal(WORK_SCHEMA_MARKER)
            )
        )
        conn.execute(pgsql.SQL("SET search_path TO {}, public").format(pgsql.Identifier(name)))
        self._work = conn
        repo.apply_migrations(
            conn,
            state.dim,
            storage=state.storage,
            create_vector_index=False,  # type: ignore[arg-type]
        )
        if state.identity_provider and state.identity_model:
            repo.set_embedding_identity(
                conn, state.identity_provider, state.identity_model, dim=state.dim
            )
        copied: dict[str, int] = {}
        params = {"pseq": state.publish_seq, "ids": None}
        for spec in self.SEED_SPECS:
            copied[spec.table] = self._seed_table(spec, params)
        conn.execute(
            "UPDATE serving_pointer SET batch_id = %s, publish_seq = %s, published_at = now() "
            "WHERE id = 1",
            (state.batch_id, state.publish_seq),
        )
        self._work_source = connect(self._work_url, schema=name, autocommit=False)
        return {"schema": name, "seeded": copied}

    def _seed_table(self, spec: pub.TableSpec, params: Mapping[str, Any]) -> int:
        """원격 표 → 작업 표 (TEXT COPY: 서버·pgvector 판이 달라도 안전)."""
        columns = ", ".join(spec.column_names)
        where = {
            "ingest_batches": "WHERE status = 'published' AND publish_seq <= %(pseq)s",
            "notice_versions": "WHERE status = 'published'",
        }.get(spec.table, "")
        if spec.table == "chunks":
            where = "WHERE notice_id = ANY(%(ids)s::text[])"
        select = f"SELECT {columns} FROM {spec.table} {where}"
        used = {k: v for k, v in params.items() if f"%({k})s" in select}
        with (
            self.target.cursor() as src,
            src.copy(f"COPY ({select}) TO STDOUT", used or None) as out,
            self.work.cursor() as dst,
            dst.copy(f"COPY {spec.table} ({columns}) FROM STDIN") as into,
        ):
            for data in out:
                into.write(data)
        row = self.work.execute(
            pgsql.SQL("SELECT count(*) FROM {}").format(pgsql.Identifier(spec.table))
        ).fetchone()
        return int(row[0]) if row else 0

    def seed_chunks(self, notice_ids: Sequence[str], state: TargetState) -> int:
        """이번에 새 문서가 들어오는 기존 공고의 청크(버전 기록)를 원격에서 복사한다."""
        if not notice_ids:
            return 0
        spec = pub.chunks_spec(state.storage)
        before = self.work.execute("SELECT count(*) FROM chunks").fetchone()
        self._seed_table(spec, {"ids": list(notice_ids)})
        after = self.work.execute("SELECT count(*) FROM chunks").fetchone()
        return int(after[0] if after else 0) - int(before[0] if before else 0)

    # -- 3. collect ---------------------------------------------------------

    def _http_client(self) -> Any:
        if self._http is None:
            from housing_rag.ingest.collect_applyhome import PoliteClient

            self._http = PoliteClient(log=self.log)
        return self._http

    def _list(self, begin: str, end: str) -> list[dict[str, Any]]:
        if self._lister is not None:
            return self._lister(begin, end)
        from housing_rag.ingest.collect_applyhome import CollectStats, iter_notices

        stats = CollectStats()
        refs = [
            {**asdict(r), "notice_date": r.notice_date.isoformat() if r.notice_date else None}
            for r in iter_notices(self._http_client(), begin, end, "", stats, self.log)
        ]
        if stats.list_failures:
            raise DeployError(f"청약홈 목록 요청 {stats.list_failures}건 실패 (목록이 불완전)")
        return refs

    def _collect(self, folder: Path, begin: str, end: str) -> dict[str, Any]:
        if self._collector is not None:
            return self._collector(folder, begin, end)
        from housing_rag.ingest.collect_applyhome import CollectStats, collect

        stats = CollectStats()
        collect(self._http_client(), folder, begin, end, stats=stats, log=self.log)
        if stats.list_failures:
            raise DeployError(f"청약홈 목록 요청 {stats.list_failures}건 실패 (수집이 불완전)")
        out = asdict(stats)
        out["review"] = out["review"][:30]
        out["no_attachment_ids"] = out["no_attachment_ids"][:30]
        return out

    def _seed_manifest(self, manifest: Path) -> int:
        """수집 기록이 없으면(CI) 원격 문서로 씨앗 기록을 쓴다 (모듈 설명 3)."""
        from housing_rag.ingest.collect_applyhome import ManifestRecord, append_manifest

        rows = self.work.execute(
            """
            SELECT d.notice_id, d.document_id, d.kind, coalesce(n.region, ''), d.source_url,
                   d.checksum, d.base_date, d.collected_at, d.corrects_document_id
              FROM documents d JOIN notices n ON n.notice_id = d.notice_id
             ORDER BY d.notice_id, d.collected_at, d.document_id
            """
        ).fetchall()
        manifest.parent.mkdir(parents=True, exist_ok=True)
        for r in rows:
            append_manifest(
                manifest,
                ManifestRecord(
                    notice_id=r[0],
                    document_id=r[1],
                    kind=r[2],
                    region=r[3],
                    house_type="",
                    supply_kind="",
                    name="",
                    notice_date=r[6].isoformat(),
                    source_url=r[4],
                    filename="",
                    checksum=r[5],
                    size=0,
                    path="",
                    collected_at=r[7].isoformat(),
                    corrects_document_id=r[8],
                    base_date=r[6].isoformat(),
                    base_date_source="stored",
                ),
            )
        return len(rows)

    def collect(self, state: TargetState) -> CollectResult:
        since = collect_since(
            self.today,
            state.data_as_of,
            collect_months=self.config.collect_months,
            window_months=self.config.window_months,
        )
        result = CollectResult(since=since, begin=yyyymm(since), end=yyyymm(self.today))
        folder = self.config.collect_dir
        manifest = folder / "manifest.jsonl"
        if not manifest.exists():
            result.seeded_manifest = self._seed_manifest(manifest)
            self.log(f"수집 기록 없음: 원격 문서 {result.seeded_manifest}건으로 씨앗 기록을 썼다")
        result.refs = self._list(result.begin, result.end)
        result.stats = self._collect(folder, result.begin, result.end)
        known = {r[0] for r in self.work.execute("SELECT document_id FROM documents").fetchall()}
        from housing_rag.deploy.corpus_stats import read_jsonl

        result.pending = pending_records(read_jsonl(manifest), since, known)
        self.config.run_dir.mkdir(parents=True, exist_ok=True)
        _write_jsonl(self.config.run_dir / "list-snapshot.jsonl", result.refs)
        self.log(
            f"수집: 목록 {len(result.refs)}건 ({result.begin}-{result.end}), "
            f"적재 대상 문서 {len(result.pending)}건"
        )
        return result

    # -- 4. load ------------------------------------------------------------

    def _build_loader(self, dim: int) -> Any:
        if self._embedder_factory is not None:
            return self._embedder_factory(dim)
        from housing_rag.deploy import load_corpus as lc

        return lc.build_load_embedder(
            cap_usd=self.config.cost_cap_usd,
            ledger=self.config.ledger,
            run_name=self.config.run_name,
            overrides={"embedding_dim": dim},
        )

    def _parse(self, docs: Sequence[Any]) -> Mapping[str, Any]:
        if self._parser is not None:
            return self._parser(docs, self.config.parse_cache_dir)
        from housing_rag.deploy import corpus_stats as cs

        return cs.parse_all(
            docs, self.config.parse_cache_dir, jobs=self.config.parse_jobs, log=lambda _m: None
        )

    def load(self, state: TargetState, collected: CollectResult, *, dry_run: bool) -> LoadResult:
        from housing_rag import wiring
        from housing_rag.deploy import corpus_stats as cs
        from housing_rag.deploy import load_corpus as lc
        from housing_rag.domain import META_REGION, DocumentKind
        from housing_rag.eval.corpus import read_manifest_documents

        result = LoadResult(dry_run=dry_run, attempted=len(collected.pending))
        if not collected.pending:
            return result
        corrections = read_correction_mappings(self.config.corrections_path)
        pending_path = self.config.run_dir / "pending-manifest.jsonl"
        _write_jsonl(pending_path, collected.pending)
        docs = read_manifest_documents(pending_path, self.config.collect_dir)
        known_docs = {r[0] for r in self.work.execute("SELECT document_id FROM documents")}
        known_notices = {r[0] for r in self.work.execute("SELECT notice_id FROM notices")}
        existing = sorted({d.document.notice_id for d in docs} & known_notices)
        result.seeded_chunk_notices = len(existing)
        self.seed_chunks(existing, state)

        # 미래 공고일(파싱 오류 의심): 싣지 않는다 (창 끝·데이터 기준일을 미래로 밀지 않게)
        latest_ok = self.today + timedelta(days=FUTURE_BASE_DATE_DAYS)
        future = {
            d.document.document_id: f"future base_date {d.document.base_date.isoformat()} "
            f"> {latest_ok.isoformat()} (공고일 확인 필요)"
            for d in docs
            if d.document.base_date > latest_ok
        }
        selectable = [d for d in docs if d.document.document_id not in future]
        missing = {d.document.document_id for d in selectable if not Path(d.pdf_path).exists()}
        present = [d for d in selectable if d.document.document_id not in missing]
        parsed = self._parse(present)
        outcomes = cs.process_selection(
            selectable,
            parsed,
            missing,
            known_document_ids=known_docs,
            known_notice_ids=known_notices,
        )
        pre_quarantine = {o.document_id: ",".join(o.reasons) for o in outcomes if not o.passed}
        pre_quarantine.update(future)
        # 정정 대상이 적힌 정정공고: 매핑이 있으면 load_correction, 없으면 임베딩 전에 격리
        targeted = [
            d
            for d in docs
            if d.document.kind is DocumentKind.CORRECTION
            and d.document.corrects_document_id
            and d.document.document_id not in pre_quarantine
        ]
        mapped = [d for d in targeted if d.document.document_id in corrections]
        mapped_ids = {d.document.document_id for d in mapped}
        for d in targeted:
            if d.document.document_id not in mapped_ids:
                pre_quarantine[d.document.document_id] = NEEDS_MAPPING_REASON
        result.correction_template = self._write_correction_template(
            [d for d in targeted if d.document.document_id not in mapped_ids], outcomes
        )

        def embeds(document_id: str, item_no: str) -> bool:
            if document_id not in mapped_ids:
                return True
            return any(
                m.item_no == item_no and m.action.value != "delete"
                for m in corrections[document_id]
            )

        passed_chunks = [
            c
            for o in outcomes
            if o.passed and o.document_id not in pre_quarantine
            for c in o.chunks
            if embeds(o.document_id, c.item_no)
        ]
        texts = sorted({c.text for c in passed_chunks})
        result.prepared_chunks = len(passed_chunks)
        by_doc = {d.document.document_id: d for d in docs}

        loader = self._build_loader(state.dim)
        self._loader = loader
        provider, model = repo.embedding_identity_of(loader.embedder)
        target_identity = repo.EmbeddingIdentity(
            state.identity_provider, state.identity_model, state.dim, state.storage
        )
        requested = repo.EmbeddingIdentity(provider, model, loader.embedder.dimension)
        if target_identity.recorded and not target_identity.same_space(requested):
            raise RefreshRefused(
                f"임베더 {provider}:{model}({loader.embedder.dimension}) != 원격 "
                f"{state.identity_provider}:{state.identity_model}({state.dim}): "
                "돈을 내기 전에 멈춘다"
            )
        if dry_run:
            result.embedding = {"dry_run": lc.dry_run_estimate(loader, texts)}
            result.quarantined = pre_quarantine
            result.corrections_planned = sorted(mapped_ids)
            # 실을 예정인 공고 (창 기준일 계산이 실제 실행과 같도록)
            planned = {
                o.document_id
                for o in outcomes
                if o.passed
                and o.document_id not in pre_quarantine
                and o.document_id not in mapped_ids
            }
            for document_id in planned:
                document = by_doc[document_id].document
                nid, day = document.notice_id, document.base_date.isoformat()
                result.new_notice_dates[nid] = max(result.new_notice_dates.get(nid, ""), day)
            result.new_notices = sorted(result.new_notice_dates)
            self._classify(result, collected, by_doc)
            return result

        blocks = {k: r.blocks for k, r in parsed.items() if getattr(r, "blocks", None) is not None}
        rows_by_id = {r["document_id"]: r for r in collected.pending}
        writes_before = 0 if loader.cached is None else loader.cached.stats.writes
        started = time.perf_counter()
        try:
            result.embedding["warm"] = lc.warm_cache(loader, texts, log=self.log)
            summary = lc.load_documents(
                self.work,
                [d for d in docs if d.document.document_id not in mapped_ids],
                blocks,
                loader.embedder,
                manifest_rows=rows_by_id,
                quarantined=pre_quarantine,
                log=self.log,
            )
            # 원공고·정정 반영본을 먼저 싣고(load_documents) 정정공고를 기준일 순으로 반영한다
            for d in sorted(mapped, key=lambda m: (m.document.base_date, m.document.document_id)):
                document = d.document
                document_id = document.document_id
                if document_id not in blocks:
                    summary.quarantined[document_id] = "correction mapping: parse_error"
                    continue
                recorded, source = wiring.recorded_correction_date_from_manifest(
                    rows_by_id.get(document_id, {})
                )
                try:
                    outcome = wiring.load_correction(
                        self.work,
                        document,
                        blocks[document_id],
                        corrections[document_id],
                        loader.embedder,
                        notice_metadata={META_REGION: d.region} if d.region else None,
                        data_as_of=document.base_date,
                        recorded_correction_date=recorded,
                        recorded_correction_date_source=source,
                    )
                except lc.BudgetExceeded:
                    raise
                except Exception as exc:  # noqa: BLE001 - 문서 하나의 실패를 격리하고 계속한다
                    summary.quarantined[document_id] = (
                        f"correction mapping: {type(exc).__name__}: {redact(exc)}"[:500]
                    )
                    continue
                if outcome.published:
                    result.corrections_applied[document_id] = {
                        "notice_id": document.notice_id,
                        "notice_version": outcome.notice_version,
                        "chunks": outcome.chunks_written,
                        "closed": outcome.closed_chunks,
                    }
                    self.log(f"{document_id} 정정 반영: v{outcome.notice_version}")
                elif outcome.already_applied:
                    summary.already.append(document_id)
                else:
                    summary.quarantined[document_id] = (
                        f"correction mapping: {outcome.reason or 'not published'}"
                    )
        finally:
            usage = loader.usage()
            result.embedding["usage"] = usage
            if loader.namespace is not None:
                from housing_rag.eval.run import update_ledger

                written = loader.cached.stats.writes - writes_before
                self.config.ledger.parent.mkdir(parents=True, exist_ok=True)
                update_ledger(
                    self.config.ledger,
                    loader.namespace,
                    run=self.config.run_name,
                    texts=written,
                    usage=usage,
                    seconds=round(time.perf_counter() - started, 1),
                )
        result.published = {k: int(v["chunks"]) for k, v in summary.loaded.items()}
        result.already = list(summary.already)
        result.quarantined = dict(summary.quarantined)
        dates: dict[str, str] = {}
        for document_id in result.published:
            document = by_doc[document_id].document
            dates[document.notice_id] = max(
                dates.get(document.notice_id, ""), document.base_date.isoformat()
            )
        result.new_notices = sorted(dates)
        result.new_notice_dates = dates
        self._classify(result, collected, by_doc)
        return result

    def _classify(
        self, result: LoadResult, collected: CollectResult, by_doc: Mapping[str, Any]
    ) -> None:
        """격리 중 사람이 볼 것(needs_review)과 'validating' 표시를 쓸 공고를 고른다."""
        result.needs_review = {
            k: v
            for k, v in result.quarantined.items()
            if classify_quarantine(v) or _is_correction(collected.pending, k)
        }
        pending: dict[str, str] = {}
        for document_id in sorted(
            result.needs_review, key=lambda k: (by_doc[k].document.base_date, k)
        ):
            document = by_doc[document_id].document
            if document.kind.value == "correction":
                pending.setdefault(document.notice_id, document_id)
        result.pending_corrections = pending

    def _write_correction_template(
        self, waiting: Sequence[Any], outcomes: Sequence[Any]
    ) -> str | None:
        """매핑을 기다리는 정정공고의 매핑 서식 (보고 폴더). 사람이 채워 매핑 파일에 옮긴다."""
        if not waiting:
            return None
        chunk_items = {
            o.document_id: sorted({c.item_no for c in o.chunks if c.item_no}) for o in outcomes
        }
        ids = sorted({d.document.notice_id for d in waiting})
        open_items: dict[str, list[str]] = {nid: [] for nid in ids}
        for nid, item in self.work.execute(
            "SELECT DISTINCT notice_id, item_no FROM chunks WHERE notice_id = ANY(%s) "
            "AND valid_to_version IS NULL AND item_no <> '' ORDER BY 1, 2",
            (ids,),
        ).fetchall():
            open_items[nid].append(item)
        template: dict[str, Any] = {
            "_help": "mappings를 채워 data/corrections/mappings.json에 옮긴다. action: "
            "replace|delete|add. '_' 키는 읽지 않는다 (docs/runbook-refresh.md 6절)",
        }
        for d in sorted(waiting, key=lambda m: (m.document.base_date, m.document.document_id)):
            document = d.document
            template[document.document_id] = {
                "_notice_id": document.notice_id,
                "_corrects_document_id": document.corrects_document_id,
                "_base_date": document.base_date.isoformat(),
                "_correction_items": chunk_items.get(document.document_id, []),
                "_open_items_in_notice": open_items.get(document.notice_id, []),
                "mappings": [],
            }
        path = self.config.run_dir / CORRECTION_TEMPLATE_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(template, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return str(path)

    # -- 5. competition -----------------------------------------------------

    def _fetch_competition(self, notice_ids: Sequence[str]) -> tuple[list[dict], list[dict]]:
        if self._competition_fetch is not None:
            return self._competition_fetch(notice_ids)
        from housing_rag.sources.competition_api import fetch_by_notice
        from housing_rag.sources.odcloud import OdcloudClient

        general: list[dict] = []
        special: list[dict] = []
        with OdcloudClient.from_env(self.config.env_file) as client:
            for nid in notice_ids:
                pair = fetch_by_notice(client, nid, self.config.competition_raw_dir)
                general.extend(pair.general.rows)
                special.extend(pair.special.rows)
        return general, special

    def refresh_competition(self, collected: CollectResult) -> dict[str, Any]:
        from housing_rag.sources import competition_load as cl
        from housing_rag.sources.competition_api import NoticeMeta, map_rows

        since = ret.months_before(self.today, self.config.competition_months)
        metas: dict[str, NoticeMeta] = {}
        for r in collected.refs:
            raw = r.get("notice_date")
            if not raw or not r.get("region"):
                continue
            when = date.fromisoformat(str(raw)[:10])
            if when >= since:
                metas[str(r["house_manage_no"])] = NoticeMeta(str(r["region"]), when)
        ids = sorted(metas)
        if not ids:
            return {"notices": 0, "records": 0, "since": since.isoformat()}
        general, special = self._fetch_competition(ids)
        mapped = map_rows(general, special, metas.get)
        summary: dict[str, Any] = {
            "since": since.isoformat(),
            "notices": len(ids),
            "records": len(mapped.records),
            "with_rows": len({r.notice_id for r in mapped.records}),
            "issues": [str(i) for i in mapped.issues][:20],
        }
        if not mapped.records:
            return summary
        outcome = cl.load_and_reconcile(self.work, mapped, schema=self.config.work_schema)
        summary["upserted"] = outcome.load.upserted
        summary["deleted"] = outcome.load.deleted
        return summary

    # -- 6. catalog ---------------------------------------------------------

    def build_catalog(self, collected: CollectResult, *, dry_run: bool) -> CatalogResult:
        from housing_rag.store import notice_catalog as nc

        target_rows: list[Any] = []
        if pub._table_exists(self.target, nc.CATALOG_TABLE):
            target_rows = nc.catalog_rows_from_db(
                self.target.execute(nc.CATALOG_ROWS_SQL).fetchall()
            )
        listed = nc.catalog_rows_from_records(collected.refs)
        merged = nc.merge_rows(listed, nc.merge_rows(target_rows, nc.packaged_catalog()))
        current = {r.notice_id: r for r in target_rows}
        to_write = [r for r in merged if current.get(r.notice_id) != r]
        out = self.config.run_dir / "notice_catalog.jsonl"
        nc.write_catalog(merged, out)
        if self.config.update_packaged_catalog and not dry_run:
            nc.write_catalog(merged, nc.CATALOG_PATH)
        return CatalogResult(
            total=len(merged), listed=len(listed), to_write=to_write, file=str(out)
        )

    # -- 7. plan ------------------------------------------------------------

    def _new_chunk_rows(self, state: TargetState) -> int:
        row = self.work.execute(
            """
            SELECT count(*) FROM chunks c JOIN ingest_batches b ON b.batch_id = c.batch_id
             WHERE b.status = 'published' AND b.publish_seq > %s
            """,
            (state.publish_seq,),
        ).fetchone()
        return int(row[0]) if row else 0

    def plan(self, state: TargetState, loaded: LoadResult) -> PublishPlan:
        stats = ret.read_notice_stats(self.target)
        new_chunks = loaded.prepared_chunks if loaded.dry_run else self._new_chunk_rows(state)
        dates = [date.fromisoformat(d) for d in loaded.new_notice_dates.values()]
        as_of = max([d for d in (state.data_as_of, *dates) if d is not None], default=self.today)
        # 잘못 읽은 미래 날짜가 창을 앞당겨 공고를 지우지 않게 오늘로 자른다
        as_of = min(as_of, self.today)
        months, tried = choose_window(
            stats,
            as_of=as_of,
            max_months=self.config.window_months,
            min_months=self.config.min_window_months,
            database_bytes=state.database_bytes,
            new_chunks=new_chunks,
            storage=state.storage,
            dim=state.dim,
            budget_bytes=self.config.max_target_bytes,
        )
        problems: list[str] = []
        chosen = months or self.config.min_window_months
        if months is None:
            problems.append(
                f"창을 {self.config.min_window_months}개월까지 줄여도 예상 크기가 상한 "
                f"{(self.config.max_target_bytes or 0) / MIB:,.0f} MB를 넘는다"
            )
        retention_plan = ret.plan_retention(
            self.target,
            chosen,
            as_of=as_of,
            max_delete_fraction=self.config.max_delete_fraction,
            budget_bytes=self.config.max_target_bytes,
            stats=stats,
        )
        if retention_plan.refused:
            problems.append(f"롤링 창 거부: {retention_plan.refused}")
        cutoff = date.fromisoformat(retention_plan.cutoff)
        per_chunk = sizing.estimated_bytes_per_chunk(state.storage, state.dim)
        projected = int(
            state.database_bytes - retention_plan.estimated_freed_bytes + new_chunks * per_chunk
        )
        # 게시 dry-run: 갈라짐·임베딩 출처·옮길 공고 수 (원격에 쓰지 않는다)
        assert self._work_source is not None
        dry = pub.publish_subset(
            self._work_source,
            self.target,
            cutoff,
            dry_run=True,
            competition_since=cutoff,
            max_target_bytes=None,
            log=lambda _m: None,
        )
        problems += [f"게시 갈라짐: {d}" for d in dry.divergence]
        return PublishPlan(
            window_months=chosen,
            cutoff=cutoff,
            as_of=as_of,
            retention=retention_plan,
            new_chunks=new_chunks,
            projected_bytes=projected,
            budget_bytes=self.config.max_target_bytes,
            publish_dry={
                "notices_to_stage": dry.notices_to_stage,
                "chunk_rows_staged": dry.chunk_rows_staged,
                "source_publish_seq": dry.source_publish_seq,
                "divergence": dry.divergence,
            },
            problems=problems,
            windows_tried=tried,
        )

    # -- 8. 쓰기 ------------------------------------------------------------

    def prune(self, plan: PublishPlan) -> dict[str, Any]:
        result = ret.apply_retention(self.target, plan.retention, log=self.log)
        out = {
            "noop": result.noop,
            "deleted": result.deleted,
            "token_df_chunks": result.token_df_chunks,
            "vacuum_seconds": result.vacuum_seconds,
            "database_mb_after": None
            if result.database_bytes_after is None
            else round(result.database_bytes_after / MIB, 1),
        }
        return out

    def publish(self, plan: PublishPlan) -> dict[str, Any]:
        assert self._work_source is not None
        report = pub.publish_subset(
            self._work_source,
            self.target,
            plan.cutoff,
            competition_since=plan.cutoff,
            max_target_bytes=None,  # plan이 원격 크기 기준으로 이미 검사했다
            log=self.log,
        )
        return {
            "noop": report.noop,
            "changed": report.changed,
            "pointer_switched": report.pointer_switched,
            "source_publish_seq": report.source_publish_seq,
            "notices_staged": report.notices_to_stage,
            "chunk_rows_staged": report.chunk_rows_staged,
            "index_rebuilt": report.index_rebuilt,
            "target_mb_after": None
            if report.target_bytes_after is None
            else round(report.target_bytes_after / MIB, 1),
        }

    def mark_pending_corrections(self, loaded: LoadResult) -> dict[str, Any]:
        """매핑을 기다리는 정정공고의 공고에 다음 버전 'validating'(새 정정공고 검증 중)을 쓴다.

        문서 ID·배치는 비운다(그 문서·배치는 원격에 없다: 외래키). 게시는 notice_versions를
        upsert만 하므로 이 행을 지우지 않고, 정정이 게시되면 같은 (공고, 버전) 행이 'published'로
        바뀐다. 이미 'validating'이면 그대로 둔다(멱등). 원격에 없는 공고는 건너뛴다.
        """
        out: dict[str, Any] = {"marked": [], "already": [], "not_on_target": []}
        if not loaded.pending_corrections:
            return out
        with self.target.transaction():
            for notice_id in sorted(loaded.pending_corrections):
                row = self.target.execute(
                    "SELECT published_version FROM notices WHERE notice_id = %s", (notice_id,)
                ).fetchone()
                if row is None or row[0] is None:
                    out["not_on_target"].append(notice_id)
                    continue
                cur = self.target.execute(
                    """
                    INSERT INTO notice_versions (notice_id, version, document_id, batch_id, status)
                    VALUES (%s, %s, NULL, NULL, 'validating')
                    ON CONFLICT (notice_id, version) DO UPDATE
                        SET status = 'validating', updated_at = now()
                        WHERE notice_versions.status = 'failed'
                    """,
                    (notice_id, int(row[0]) + 1),
                )
                key = "marked" if cur.rowcount else "already"
                out[key].append(f"{notice_id} v{int(row[0]) + 1}")
        return out

    def write_catalog(self, catalog: CatalogResult) -> dict[str, Any]:
        from housing_rag.store import notice_catalog as nc

        changed = nc.upsert_catalog(self.target, catalog.to_write)
        return {"rows_written": changed, "candidates": len(catalog.to_write)}

    # -- 9. verify ----------------------------------------------------------

    def verify(self, before: TargetState, plan: PublishPlan, loaded: LoadResult) -> VerifyResult:
        out = VerifyResult()
        after = self.inspect_target()
        work_seq = self.work.execute(
            "SELECT publish_seq FROM serving_pointer WHERE id = 1"
        ).fetchone()
        expected_seq = int(work_seq[0]) if work_seq and work_seq[0] is not None else None
        out.details["after"] = after.summary()
        out.checks["pointer_matches_work"] = after.publish_seq == expected_seq
        out.checks["pointer_not_behind"] = (after.publish_seq or 0) >= (before.publish_seq or 0)
        out.checks["data_as_of_not_behind"] = before.data_as_of is None or (
            after.data_as_of is not None and after.data_as_of >= before.data_as_of
        )
        out.details["data_as_of_advanced"] = after.data_as_of is not None and (
            before.data_as_of is None or after.data_as_of > before.data_as_of
        )
        if not out.details["data_as_of_advanced"]:
            out.warnings.append(
                f"데이터 기준일이 그대로다 ({after.data_as_of}): 새로 실은 공고가 없다 "
                "(기준일은 게시된 공고의 공고일이다)"
            )
        if loaded.new_notices:
            newest = max(loaded.new_notice_dates.values())
            out.checks["data_as_of_reaches_new_notices"] = (
                after.data_as_of is not None and after.data_as_of.isoformat() >= newest
            )
        missing = [
            nid
            for nid in loaded.new_notices
            if not self.target.execute(
                "SELECT EXISTS (SELECT 1 FROM chunks WHERE notice_id = %s "
                "AND valid_to_version IS NULL)",
                (nid,),
            ).fetchone()[0]
        ]
        out.checks["new_notices_searchable"] = not missing
        # 매핑으로 반영한 정정공고: 원격 공고의 게시 버전이 그 버전에 닿았는가
        behind = []
        for document_id, applied in sorted(loaded.corrections_applied.items()):
            row = self.target.execute(
                "SELECT published_version FROM notices WHERE notice_id = %s",
                (applied["notice_id"],),
            ).fetchone()
            if row is None or row[0] is None or int(row[0]) < int(applied["notice_version"]):
                behind.append(document_id)
        if loaded.corrections_applied:
            out.checks["corrections_published"] = not behind
            out.details["corrections_applied"] = len(loaded.corrections_applied)
            if behind:
                out.details["corrections_behind"] = behind[:20]
        out.details["new_notices"] = len(loaded.new_notices)
        if missing:
            out.details["missing_new_notices"] = missing[:20]
        smoke = smoke_search(self.target, loaded.new_notices[0] if loaded.new_notices else None)
        out.details["smoke"] = smoke
        out.checks["vector_search"] = bool(smoke.get("vector_ok"))
        out.checks["keyword_search"] = bool(smoke.get("keyword_ok"))
        # load_original은 버전 기록이 없는 공고에만 싣는다: 새로 게시된 공고는 원격에 없던 공고다
        expected_notices = (
            before.counts.get("notices", 0)
            - plan.retention.delete_notices
            + len(loaded.new_notices)
        )
        out.details["notices_expected_at_least"] = expected_notices
        out.checks["notice_count"] = after.counts.get("notices", 0) >= expected_notices
        out.checks["catalog_present"] = after.catalog_rows is not None
        if plan.budget_bytes is not None and after.database_bytes > plan.budget_bytes:
            out.warnings.append(
                f"원격 DB {after.database_bytes / MIB:,.1f} MB > 예산 "
                f"{plan.budget_bytes / MIB:,.0f} MB (Neon 표시는 늦게 반영될 수 있다)"
            )
        return out


def _is_correction(pending: Sequence[Mapping[str, Any]], document_id: str) -> bool:
    for row in pending:
        if row.get("document_id") == document_id:
            return row.get("kind") == "correction" and bool(row.get("corrects_document_id"))
    return False


def smoke_search(conn: psycopg.Connection, notice_id: str | None = None) -> dict[str, Any]:
    """원격 검색 점검 (임베딩 API 없이): 저장된 청크 하나의 벡터로 최근접 검색(HNSW)해 그 청크가
    나오는지, 그 청크 본문의 토큰으로 키워드 식 인덱스(GIN) 검색이 되는지."""
    from housing_rag.store.tokenize import tokenize

    where = "c.valid_to_version IS NULL" + (" AND c.notice_id = %(nid)s" if notice_id else "")
    row = conn.execute(
        f"SELECT c.id, c.heading || ' ' || c.text FROM chunks c WHERE {where} "
        "ORDER BY c.id DESC LIMIT 1",
        {"nid": notice_id},
    ).fetchone()
    if row is None:
        return {"vector_ok": False, "keyword_ok": False, "reason": "no current chunk"}
    chunk_id, text = int(row[0]), str(row[1])
    started = time.perf_counter()
    nearest = [
        int(r[0])
        for r in conn.execute(
            "SELECT c.id FROM chunks c "
            "ORDER BY c.embedding <=> (SELECT embedding FROM chunks WHERE id = %s) LIMIT 5",
            (chunk_id,),
        ).fetchall()
    ]
    vector_ms = round((time.perf_counter() - started) * 1000, 1)
    tokens = [t for t in tokenize(text) if len(t) >= 2][:3]
    keyword_hits = 0
    keyword_ms = None
    if tokens:
        started = time.perf_counter()
        hit = conn.execute(
            f"SELECT count(*) FROM (SELECT 1 FROM chunks c WHERE "
            f"{schema.keyword_tsvector_sql('c')} @@ to_tsquery('simple', %s) LIMIT 5) s",
            (" & ".join(tokens),),
        ).fetchone()
        keyword_hits = int(hit[0]) if hit else 0
        keyword_ms = round((time.perf_counter() - started) * 1000, 1)
    return {
        "notice_id": notice_id,
        "vector_ok": chunk_id in nearest,
        "vector_ms": vector_ms,
        "keyword_ok": keyword_hits > 0,
        "keyword_ms": keyword_ms,
    }


# ---------------------------------------------------------------------------
# 보고
# ---------------------------------------------------------------------------


def _write_jsonl(path: Path, rows: Iterable[Mapping[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def format_markdown(report: RefreshReport) -> str:
    lines = [
        f"# 데이터 갱신 {report.run_id}",
        "",
        f"- 결과: **{report.status}**" + (" (dry-run, 원격에 쓰지 않음)" if report.dry_run else ""),
        f"- 시작 {report.started_at}, 끝 {report.finished_at}",
        f"- 원격에 쓰는 단계 시작: {'예' if report.target_written else '아니오'}",
    ]
    if report.error:
        lines.append(f"- 오류({report.failed_step}): {report.error}")
    lines += ["", "| 단계 | 상태 | 초 |", "|---|---|---:|"]
    for name in STEP_ORDER:
        info = report.steps.get(name)
        if info:
            lines.append(f"| {name} | {info['status']} | {info.get('seconds', '')} |")
    inspect = (report.steps.get("inspect") or {}).get("summary") or {}
    plan = (report.steps.get("plan") or {}).get("summary") or {}
    load = (report.steps.get("load") or {}).get("summary") or {}
    if inspect:
        lines += [
            "",
            f"원격(전): 순번 {inspect.get('publish_seq')}, "
            f"데이터 기준일 {inspect.get('data_as_of')}, "
            f"공고 {inspect.get('counts', {}).get('notices')}, 청크 "
            f"{inspect.get('counts', {}).get('chunks')}, 크기 {inspect.get('database_mb')} MB",
        ]
    if load:
        lines.append(
            f"적재: 대상 {load.get('attempted')}건, 게시 {len(load.get('published') or {})}건 "
            f"(청크 {load.get('chunks_written')}), 격리 {len(load.get('quarantined') or {})}건, "
            f"준비 청크 {load.get('prepared_chunks')}, 임베딩 {load.get('embedding')}"
        )
    if plan:
        lines.append(
            f"창: {plan.get('window_months')}개월 (시작 {plan.get('cutoff')}), 지울 공고 "
            f"{plan.get('delete_notices')}, 새 청크 {plan.get('new_chunks')}, 예상 "
            f"{plan.get('projected_mb')} / {plan.get('budget_mb')} MB"
        )
    if load.get("corrections_applied") or load.get("corrections_planned"):
        lines.append(
            f"정정공고 반영: {len(load.get('corrections_applied') or {})}건"
            + (
                f" (dry-run 예정 {len(load['corrections_planned'])}건)"
                if load.get("corrections_planned")
                else ""
            )
        )
    marked = (report.steps.get("mark_corrections") or {}).get("summary") or {}
    verify = (report.steps.get("verify") or {}).get("summary") or {}
    if verify:
        lines.append(f"확인: {verify.get('checks')}")
    if report.needs_review:
        lines += ["", f"사람 확인 필요 {len(report.needs_review)}건 (docs/runbook-refresh.md 6절):"]
        lines += [f"- {k}: {v}" for k, v in list(report.needs_review.items())[:50]]
        if load.get("correction_template"):
            lines.append(f"- 매핑 서식: {Path(str(load['correction_template'])).name}")
        if marked.get("marked") or marked.get("already"):
            lines.append(
                "- 원격 '검증 중' 표시: "
                + ", ".join([*marked.get("marked", []), *marked.get("already", [])][:20])
            )
    if report.warnings:
        lines += ["", "확인할 것:"] + [f"- {w}" for w in report.warnings[:50]]
    return redact("\n".join(lines)) + "\n"


def write_report(report: RefreshReport, report_dir: Path) -> Path:
    run_dir = report_dir / report.run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "report.json").write_text(report.to_json() + "\n", encoding="utf-8")
    (run_dir / "report.md").write_text(format_markdown(report), encoding="utf-8")
    (report_dir / "latest.json").write_text(report.to_json() + "\n", encoding="utf-8")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(format_markdown(report))
    return run_dir


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m housing_rag.deploy.refresh",
        description="새 공고 수집 → 적재 → 원격 게시(롤링 창) → 확인 (먼저 --dry-run).",
    )
    p.add_argument("--dry-run", action="store_true", help="원격에 쓰지 않고 임베딩도 하지 않는다")
    p.add_argument("--target-env", default="NEON_DIRECT_URL")
    p.add_argument("--target-schema", default=None)
    p.add_argument("--work-env", default="DATABASE_URL", help="작업 DB 서버 (로컬·CI만)")
    p.add_argument("--work-database", default=DEFAULT_WORK_DATABASE)
    p.add_argument("--work-schema", default=DEFAULT_WORK_SCHEMA)
    p.add_argument("--collect-dir", type=Path, default=DEFAULT_COLLECT_DIR)
    p.add_argument("--parse-cache-dir", type=Path, default=Path("eval/.cache"))
    p.add_argument("--competition-raw-dir", type=Path, default=DEFAULT_COMPETITION_RAW_DIR)
    p.add_argument("--report-dir", type=Path, default=DEFAULT_REPORT_DIR)
    p.add_argument(
        "--ledger", type=Path, default=None, help="기본: <report-dir>/embedding-ledger.json"
    )
    p.add_argument("--window-months", type=int, default=ret.DEFAULT_WINDOW_MONTHS)
    p.add_argument("--min-window-months", type=int, default=DEFAULT_MIN_WINDOW_MONTHS)
    p.add_argument("--collect-months", type=int, default=DEFAULT_COLLECT_MONTHS)
    p.add_argument("--competition-months", type=int, default=DEFAULT_COMPETITION_MONTHS)
    p.add_argument("--skip-competition", action="store_true")
    p.add_argument("--cost-cap-usd", type=float, default=DEFAULT_COST_CAP_USD)
    p.add_argument("--max-delete-fraction", type=float, default=ret.DEFAULT_MAX_DELETE_FRACTION)
    p.add_argument("--max-target-mb", type=int, default=pub.DEFAULT_MAX_TARGET_MB)
    p.add_argument("--update-packaged-catalog", action="store_true")
    p.add_argument(
        "--corrections",
        type=Path,
        default=DEFAULT_CORRECTIONS_PATH,
        help="정정공고 항목 매핑 파일 (없으면 매핑 없이: 정정공고는 needs_review)",
    )
    p.add_argument("--jobs", type=int, default=1, help="PDF 파싱 프로세스 수")
    p.add_argument("--env-file", default=".env")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(errors="replace")

    def log(message: str) -> None:
        print(f"{datetime.now().strftime('%H:%M:%S')} {redact(message)}", flush=True)

    now = datetime.now(UTC)
    run_id = now.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]
    try:
        config = RefreshConfig(
            target_url=resolve_env_url(args.target_env, args.env_file),
            work_url=resolve_env_url(args.work_env, args.env_file),
            work_database=args.work_database or None,
            work_schema=args.work_schema,
            target_schema=args.target_schema,
            collect_dir=args.collect_dir,
            parse_cache_dir=args.parse_cache_dir,
            competition_raw_dir=args.competition_raw_dir,
            run_dir=args.report_dir / run_id,
            ledger=args.ledger or args.report_dir / "embedding-ledger.json",
            run_name=f"refresh-{today_kst(now).isoformat()}",
            window_months=args.window_months,
            min_window_months=args.min_window_months,
            collect_months=args.collect_months,
            competition_months=args.competition_months,
            cost_cap_usd=args.cost_cap_usd,
            max_delete_fraction=args.max_delete_fraction,
            max_target_bytes=args.max_target_mb * MIB if args.max_target_mb > 0 else None,
            update_packaged_catalog=args.update_packaged_catalog,
            corrections_path=args.corrections,
            parse_jobs=max(1, args.jobs),
            env_file=args.env_file,
            dry_run=args.dry_run,
        )
        if "NEON" in args.work_env.upper():
            raise DeployError("작업 DB에 Neon 주소를 쓰지 않는다 (--work-env)")
        steps = LiveSteps(config, log=log)
    except (DeployError, ValueError) as exc:
        print(f"refresh 실패: {redact(exc)}", file=sys.stderr)
        return EXIT_FAILED
    report = run_refresh(
        steps,
        dry_run=args.dry_run,
        skip_competition=args.skip_competition,
        log=log,
        run_id=run_id,
    )
    run_dir = write_report(report, args.report_dir)
    print(format_markdown(report))
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for line in github_annotations(report):
            print(line)
    print(f"보고서: {run_dir}")
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
