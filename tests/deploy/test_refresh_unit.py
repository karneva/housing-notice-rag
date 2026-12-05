"""deploy.refresh 단위 테스트 (DB·네트워크 없이): 단계 순서, 실패·거부 처리, 순수 계산."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from housing_rag.deploy import refresh as rf
from housing_rag.deploy import retention as ret
from housing_rag.deploy.connection import DeployError

SECRET_URL = "postgresql://user:hunter2@ep-secret.neon.tech/neondb"


def _state(**kw: Any) -> rf.TargetState:
    base = {
        "publish_seq": 7,
        "batch_id": "b7",
        "data_as_of": date(2026, 12, 4),
        "counts": {"notices": 3, "chunks": 30},
        "database_bytes": 100 * rf.MIB,
        "storage": "halfvec",
        "dim": 512,
    }
    base.update(kw)
    return rf.TargetState(**base)


def _plan(problems: list[str] | None = None) -> rf.PublishPlan:
    return rf.PublishPlan(
        window_months=12,
        cutoff=date(2025, 12, 4),
        as_of=date(2026, 12, 4),
        retention=ret.RetentionPlan(as_of="2026-12-04", months=12, cutoff="2025-12-04"),
        new_chunks=10,
        projected_bytes=101 * rf.MIB,
        budget_bytes=717 * rf.MIB,
        problems=problems or [],
    )


class FakeSteps:
    """단계 호출 순서를 기록하는 가짜. fail={단계: 예외}, plan_problems, verify_checks로 조절."""

    def __init__(
        self,
        *,
        fail: dict[str, Exception] | None = None,
        plan_problems: list[str] | None = None,
        verify_checks: dict[str, bool] | None = None,
        needs_review: dict[str, str] | None = None,
    ) -> None:
        self.calls: list[str] = []
        self.fail = fail or {}
        self.plan_problems = plan_problems
        self.verify_checks = verify_checks or {"pointer_matches_work": True}
        self.needs_review = needs_review or {}
        self.dry_flags: dict[str, bool] = {}

    def _hit(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise self.fail[name]

    def inspect_target(self) -> rf.TargetState:
        self._hit("inspect")
        return _state()

    def prepare_work(self, state: rf.TargetState) -> dict[str, Any]:
        self._hit("prepare_work")
        return {"schema": "w"}

    def collect(self, state: rf.TargetState) -> rf.CollectResult:
        self._hit("collect")
        return rf.CollectResult(since=date(2026, 10, 1), begin="202610", end="202612")

    def load(self, state, collected, *, dry_run: bool) -> rf.LoadResult:
        self._hit("load")
        self.dry_flags["load"] = dry_run
        return rf.LoadResult(dry_run=dry_run, needs_review=dict(self.needs_review))

    def refresh_competition(self, collected) -> dict[str, Any]:
        self._hit("competition")
        return {"records": 0}

    def build_catalog(self, collected, *, dry_run: bool) -> rf.CatalogResult:
        self._hit("catalog")
        self.dry_flags["catalog"] = dry_run
        return rf.CatalogResult(total=1, listed=1)

    def plan(self, state, loaded) -> rf.PublishPlan:
        self._hit("plan")
        return _plan(self.plan_problems)

    def prune(self, plan) -> dict[str, Any]:
        self._hit("prune")
        return {"noop": True}

    def publish(self, plan) -> dict[str, Any]:
        self._hit("publish")
        return {"noop": True}

    def mark_pending_corrections(self, loaded) -> dict[str, Any]:
        self._hit("mark_corrections")
        return {"marked": sorted(loaded.pending_corrections)}

    def write_catalog(self, catalog) -> dict[str, Any]:
        self._hit("write_catalog")
        return {"rows_written": 0}

    def verify(self, before, plan, loaded) -> rf.VerifyResult:
        self._hit("verify")
        return rf.VerifyResult(checks=dict(self.verify_checks), warnings=["w1"])

    def close(self) -> None:
        self.calls.append("close")
        if "close" in self.fail:
            raise self.fail["close"]


ALL_STEPS = [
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
    "close",
]
READ_STEPS = ALL_STEPS[:7]


def _run(steps: FakeSteps, **kw: Any) -> rf.RefreshReport:
    fixed = datetime(2026, 12, 6, 3, 0, tzinfo=UTC)
    return rf.run_refresh(steps, log=lambda _m: None, run_id="r1", clock=lambda: fixed, **kw)


def test_steps_run_in_order_and_write_only_after_plan() -> None:
    steps = FakeSteps()
    report = _run(steps, dry_run=False)
    assert steps.calls == ALL_STEPS
    assert report.status == "ok" and report.exit_code == rf.EXIT_OK
    assert report.target_written is True
    assert list(report.steps) == [s for s in rf.STEP_ORDER]
    assert report.warnings == ["w1"]
    assert steps.dry_flags == {"load": False, "catalog": False}


def test_step_order_constant_matches_runner() -> None:
    assert list(rf.STEP_ORDER) == [s for s in ALL_STEPS if s != "close"]
    assert {"prune", "publish", "mark_corrections", "write_catalog"} == rf.WRITE_STEPS


def test_dry_run_stops_after_plan_and_never_writes() -> None:
    steps = FakeSteps()
    report = _run(steps, dry_run=True)
    assert steps.calls == READ_STEPS + ["close"]
    assert report.status == "dry_run" and report.exit_code == rf.EXIT_OK
    assert report.target_written is False
    assert steps.dry_flags == {"load": True, "catalog": True}


def test_dry_run_reports_what_a_live_run_would_refuse() -> None:
    report = _run(FakeSteps(plan_problems=["롤링 창 거부: x"]), dry_run=True)
    assert report.status == "dry_run"
    assert report.warnings == ["게시 거부 예정: 롤링 창 거부: x"]


def test_refused_plan_writes_nothing() -> None:
    steps = FakeSteps(plan_problems=["게시 갈라짐: seq"])
    report = _run(steps, dry_run=False)
    assert steps.calls == READ_STEPS + ["close"]
    assert report.status == "refused" and report.exit_code == rf.EXIT_REFUSED
    assert report.failed_step == "plan" and report.target_written is False
    assert "게시 갈라짐" in (report.error or "")


@pytest.mark.parametrize("failing", ["inspect", "collect", "load", "competition", "plan"])
def test_failure_before_writes_leaves_target_untouched(failing: str) -> None:
    steps = FakeSteps(fail={failing: RuntimeError("boom")})
    report = _run(steps, dry_run=False)
    index = ALL_STEPS.index(failing)
    assert steps.calls == ALL_STEPS[: index + 1] + ["close"]
    assert report.status == "failed" and report.exit_code == rf.EXIT_FAILED
    assert report.failed_step == failing
    assert report.target_written is False
    assert report.steps[failing]["status"] == "failed"


def test_refused_exception_maps_to_refused_status() -> None:
    steps = FakeSteps(fail={"load": rf.RefreshRefused("임베더가 원격과 다르다")})
    report = _run(steps, dry_run=False)
    assert report.status == "refused" and report.exit_code == rf.EXIT_REFUSED
    assert report.target_written is False


def test_failure_in_a_write_step_is_flagged_as_target_written() -> None:
    steps = FakeSteps(fail={"publish": RuntimeError("conn reset")})
    report = _run(steps, dry_run=False)
    assert steps.calls == ["inspect", "prepare_work", "collect", "load", "competition"] + [
        "catalog",
        "plan",
        "prune",
        "publish",
        "close",
    ]
    assert report.status == "failed" and report.failed_step == "publish"
    assert report.target_written is True  # 운영자가 원격을 확인해야 한다 (보고서에 표시)
    assert "write_catalog" not in report.steps


def test_verify_failure_has_its_own_exit_code() -> None:
    steps = FakeSteps(verify_checks={"pointer_matches_work": True, "keyword_search": False})
    report = _run(steps, dry_run=False)
    assert report.status == "verify_failed" and report.exit_code == rf.EXIT_VERIFY_FAILED
    assert report.error == "확인 실패: keyword_search"


def test_skip_competition_is_recorded() -> None:
    steps = FakeSteps()
    report = _run(steps, dry_run=True, skip_competition=True)
    assert "competition" not in steps.calls
    assert report.steps["competition"] == {"status": "skipped"}


def test_close_runs_and_close_failure_does_not_change_status() -> None:
    steps = FakeSteps(fail={"close": RuntimeError("x")})
    report = _run(steps, dry_run=True)
    assert steps.calls[-1] == "close" and report.status == "dry_run"


def test_needs_review_documents_become_warnings() -> None:
    steps = FakeSteps(needs_review={"applyhome-1-2-3": "needs item mappings"})
    report = _run(steps, dry_run=True)
    assert report.warnings == ["applyhome-1-2-3: needs item mappings"]
    assert report.status == "dry_run" and report.exit_code == rf.EXIT_OK
    assert report.needs_review == {"applyhome-1-2-3": "needs item mappings"}


def test_live_run_with_needs_review_publishes_but_does_not_end_ok() -> None:
    """정정공고가 매핑을 기다리면 게시는 하되 성공(0)으로 끝내지 않는다: 예약 실행이 알린다."""
    steps = FakeSteps(needs_review={"applyhome-1-2-3": "needs item mappings"})
    report = _run(steps, dry_run=False)
    assert steps.calls == ALL_STEPS  # 다른 공고의 게시·검증은 그대로 한다
    assert report.status == "needs_review" and report.exit_code == rf.EXIT_NEEDS_REVIEW
    assert report.failed_step is None and "1건" in (report.error or "")
    md = rf.format_markdown(report)
    assert "사람 확인 필요 1건" in md and "applyhome-1-2-3" in md


def test_verify_failure_wins_over_needs_review() -> None:
    steps = FakeSteps(
        needs_review={"d": "needs item mappings"},
        verify_checks={"pointer_matches_work": False},
    )
    report = _run(steps, dry_run=False)
    assert report.status == "verify_failed" and report.exit_code == rf.EXIT_VERIFY_FAILED


def test_github_annotations_escape_and_redact() -> None:
    report = rf.RefreshReport(run_id="r", dry_run=False, started_at="t")
    report.needs_review = {"doc-1": "line1\nline2 50%"}
    assert rf.github_annotations(report) == [
        "::warning title=사람 확인 필요 doc-1::line1%0Aline2 50%25"
    ]
    report.status, report.failed_step = "failed", "inspect"
    report.error = f"connect failed {SECRET_URL}"
    error = rf.github_annotations(report)[-1]
    assert error.startswith("::error title=refresh failed (inspect)::")
    assert "hunter2" not in error and "ep-secret" not in error


def test_read_correction_mappings(tmp_path: Path) -> None:
    from housing_rag.ingest.versioning import CorrectionAction, CorrectionMapping

    assert rf.read_correction_mappings(None) == {}
    assert rf.read_correction_mappings(tmp_path / "none.json") == {}
    path = tmp_path / "m.json"
    path.write_text(
        json.dumps(
            {
                "_help": "설명",
                "doc-a": {
                    "_notice_id": "n",
                    "mappings": [
                        {"item_no": "Ⅳ-1", "action": "REPLACE", "reason": "소득"},
                        {"item_no": "2", "action": "delete"},
                    ],
                },
                "doc-b": {"mappings": []},  # 아직 채우지 않은 서식
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    assert rf.read_correction_mappings(path) == {
        "doc-a": [
            CorrectionMapping("Ⅳ-1", CorrectionAction.REPLACE, "소득"),
            CorrectionMapping("2", CorrectionAction.DELETE, ""),
        ]
    }
    for bad in (
        [],
        {"d": {}},
        {"d": {"mappings": [{"item_no": "1", "action": "move"}]}},
        {"d": {"mappings": [{"action": "add"}]}},
    ):
        path.write_text(json.dumps(bad), encoding="utf-8")
        with pytest.raises(DeployError):
            rf.read_correction_mappings(path)


def test_errors_and_reports_never_carry_secrets(tmp_path: Path, monkeypatch) -> None:
    steps = FakeSteps(fail={"inspect": DeployError(f"connect failed {SECRET_URL}")})
    report = _run(steps, dry_run=False)
    assert "hunter2" not in (report.error or "")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    run_dir = rf.write_report(report, tmp_path / "reports")
    for path in (
        run_dir / "report.json",
        run_dir / "report.md",
        tmp_path / "reports" / "latest.json",
        summary,
    ):
        text = path.read_text(encoding="utf-8")
        assert "hunter2" not in text
        assert "ep-secret" not in text  # Neon 엔드포인트 호스트도 가린다
    data = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    assert data["status"] == "failed" and data["failed_step"] == "inspect"
    assert "**failed**" in summary.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 순수 계산
# ---------------------------------------------------------------------------


def test_today_kst_crosses_midnight() -> None:
    assert rf.today_kst(datetime(2026, 12, 5, 16, 0, tzinfo=UTC)) == date(2026, 12, 6)
    assert rf.yyyymm(date(2026, 3, 9)) == "202603"


def test_collect_since_overlaps_data_as_of_and_respects_window() -> None:
    today = date(2026, 12, 6)
    # 기준일 2주 전(11/20)보다 오늘 2개월 전(10/6)이 이르다
    assert rf.collect_since(today, date(2026, 12, 4), collect_months=2, window_months=12) == date(
        2026, 10, 6
    )
    # 기준일이 오래됐으면 기준일 2주 전부터 (빠진 공고를 채운다)
    assert rf.collect_since(today, date(2026, 6, 1), collect_months=2, window_months=12) == date(
        2026, 5, 18
    )
    # 창 밖까지는 가지 않는다
    assert rf.collect_since(today, date(2024, 1, 1), collect_months=2, window_months=12) == date(
        2025, 12, 6
    )
    assert rf.collect_since(today, None, collect_months=1, window_months=12) == date(2026, 11, 6)


def test_pending_records_filters_known_and_old_and_keeps_last_line() -> None:
    rows = [
        {"document_id": "A", "notice_id": "1", "notice_date": "2026-11-01", "checksum": "x"},
        {"document_id": "A", "notice_id": "1", "notice_date": "2026-11-01", "checksum": "y"},
        {"document_id": "B", "notice_id": "2", "notice_date": "2026-09-01"},  # 기간 밖
        {"document_id": "C", "notice_id": "3", "notice_date": "2026-11-20"},  # 원격에 있음
        {"document_id": "D", "notice_id": "0", "notice_date": "2026-10-15"},
        {"document_id": "E", "notice_id": "4", "notice_date": "bad"},
        {"document_id": "F", "notice_id": "5"},
    ]
    out = rf.pending_records(rows, date(2026, 10, 6), {"C"})
    assert [r["document_id"] for r in out] == ["D", "A"]
    assert out[1]["checksum"] == "y"


def test_classify_quarantine_flags_human_review_cases() -> None:
    assert rf.classify_quarantine("correction needs item mappings")
    assert rf.classify_quarantine("Notice already has published versions")
    assert rf.classify_quarantine("correction mapping: correction: no_open_version")
    assert rf.classify_quarantine("future base_date 2027-12-01 > 2026-12-13")
    assert not rf.classify_quarantine("no_chunks")
    assert not rf.classify_quarantine("missing_pdf")


def _stat(nid: str, day: str | None, chunks: int) -> ret.NoticeStat:
    return ret.NoticeStat(nid, None if day is None else date.fromisoformat(day), 1, chunks, 1, 0)


def test_choose_window_shrinks_until_projection_fits() -> None:
    stats = [
        _stat("old", "2025-12-20", 1000),
        _stat("mid", "2026-02-10", 1000),
        _stat("new", "2026-11-20", 1000),
    ]
    per_chunk = rf.sizing.estimated_bytes_per_chunk("halfvec", 512)
    db = int(3000 * per_chunk)
    # 예산이 넉넉하면 최대 창
    months, tried = rf.choose_window(
        stats,
        as_of=date(2026, 12, 4),
        max_months=12,
        min_months=9,
        database_bytes=db,
        new_chunks=500,
        storage="halfvec",
        dim=512,
        budget_bytes=None,
    )
    assert months == 12 and len(tried) == 1 and tried[0]["delete_notices"] == 0
    # 새 청크 500개가 들어가려면 'old'(12월)를 지워야 한다: 11개월 창
    months, tried = rf.choose_window(
        stats,
        as_of=date(2026, 12, 4),
        max_months=12,
        min_months=9,
        database_bytes=db,
        new_chunks=500,
        storage="halfvec",
        dim=512,
        budget_bytes=int(3000 * per_chunk),
    )
    assert months == 11
    assert [t["fits"] for t in tried] == [False, True]
    assert tried[1]["cutoff"] == "2026-01-04" and tried[1]["delete_notices"] == 1
    # 최소 창까지 줄여도 안 들어가면 None
    months, tried = rf.choose_window(
        stats,
        as_of=date(2026, 12, 4),
        max_months=12,
        min_months=11,
        database_bytes=db,
        new_chunks=5000,
        storage="halfvec",
        dim=512,
        budget_bytes=int(3000 * per_chunk),
    )
    assert months is None and len(tried) == 2


def test_config_refuses_public_work_schema_and_bad_windows() -> None:
    with pytest.raises(DeployError):
        rf.RefreshConfig(target_url="t", work_url="w", work_schema="public").validate()
    with pytest.raises(ValueError):
        rf.RefreshConfig(
            target_url="t", work_url="w", window_months=6, min_window_months=9
        ).validate()
    rf.RefreshConfig(target_url="t", work_url="w").validate()


def test_cli_refuses_neon_as_work_database(monkeypatch, capsys) -> None:
    monkeypatch.setenv("NEON_DIRECT_URL", SECRET_URL)
    code = rf.main(["--work-env", "NEON_DIRECT_URL", "--env-file", "missing.env", "--dry-run"])
    assert code == rf.EXIT_FAILED
    err = capsys.readouterr().err
    assert "hunter2" not in err


def test_markdown_lists_steps_and_write_flag() -> None:
    report = _run(FakeSteps(), dry_run=True)
    md = rf.format_markdown(report)
    assert "dry-run, 원격에 쓰지 않음" in md
    assert "| plan | ok |" in md and "| prune |" not in md
    assert "원격에 쓰는 단계 시작: 아니오" in md
