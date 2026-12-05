"""deploy.retention·sizing 롤링 창 단위 테스트 (DB 없이)."""

from datetime import date

import pytest

from housing_rag.deploy import retention as ret
from housing_rag.deploy import sizing


def test_months_before_clamps_to_month_end() -> None:
    assert ret.months_before(date(2026, 3, 31), 1) == date(2026, 2, 28)
    assert ret.months_before(date(2024, 3, 31), 1) == date(2024, 2, 29)
    assert ret.months_before(date(2026, 1, 15), 13) == date(2024, 12, 15)
    assert ret.months_before(date(2026, 12, 4), 0) == date(2026, 12, 4)
    with pytest.raises(ValueError):
        ret.months_before(date(2026, 1, 1), -1)


def test_window_cutoff_needs_at_least_one_month() -> None:
    assert ret.window_cutoff(date(2026, 12, 4), 12) == date(2025, 12, 4)
    with pytest.raises(ValueError):
        ret.window_cutoff(date(2026, 12, 4), 0)


def test_select_expired_keeps_cutoff_day_and_undated() -> None:
    stats = [
        ret.NoticeStat("a", date(2025, 12, 3)),
        ret.NoticeStat("b", date(2025, 12, 4)),
        ret.NoticeStat("c", None),
    ]
    expired, keep, undated = ret.select_expired(stats, date(2025, 12, 4))
    assert [s.notice_id for s in expired] == ["a"]
    assert [s.notice_id for s in keep] == ["b"]
    assert [s.notice_id for s in undated] == ["c"]


def test_guard_problem() -> None:
    assert ret.guard_problem(10, 0, 10, 0.25) is None
    assert ret.guard_problem(10, 2, 8, 0.25) is None
    assert "25%" in (ret.guard_problem(10, 3, 7, 0.25) or "")
    assert "하나도 남지" in (ret.guard_problem(3, 3, 0, 1.0) or "")


def test_chunks_by_month_skips_undated() -> None:
    stats = [
        ret.NoticeStat("a", date(2026, 1, 3), chunks=5),
        ret.NoticeStat("b", date(2026, 1, 30), chunks=7),
        ret.NoticeStat("c", None, chunks=100),
    ]
    assert ret.chunks_by_month(stats) == {"2026-01": 12}


def test_contiguous_months_fills_gaps_across_years() -> None:
    assert sizing.contiguous_months({"2025-11": 3, "2026-02": 5}) == [
        ("2025-11", 3),
        ("2025-12", 0),
        ("2026-01", 0),
        ("2026-02", 5),
    ]
    assert sizing.contiguous_months({}) == []


def test_project_window_latest_and_worst() -> None:
    by_month = {"2026-01": 100, "2026-02": 400, "2026-03": 100, "2026-04": 50}
    p = sizing.project_window(by_month, 2, "halfvec", 512, budget_bytes=None, other_bytes=0)
    assert p.latest_chunks == 150 and p.worst_chunks == 500
    assert p.latest_bytes == sizing.window_bytes(150, "halfvec", 512, other_bytes=0)
    assert p.fits and p.worst_fits
    tight = sizing.project_window(
        by_month, 2, "halfvec", 512, budget_bytes=p.latest_bytes, other_bytes=0
    )
    assert tight.fits and not tight.worst_fits
    with pytest.raises(ValueError):
        sizing.project_window(by_month, 0, "halfvec", 512)


def test_window_bytes_grows_with_chunks() -> None:
    small = sizing.window_bytes(1000, "halfvec", 512)
    large = sizing.window_bytes(2000, "halfvec", 512)
    per_chunk = sizing.estimated_bytes_per_chunk("halfvec", 512)
    assert large - small >= int(1000 * per_chunk)


def test_largest_fitting_window() -> None:
    by_month = {f"2026-{m:02d}": 10_000 for m in range(1, 13)}
    budget = sizing.window_bytes(60_000, "halfvec", 512)
    assert (
        sizing.largest_fitting_window(by_month, "halfvec", 512, budget_bytes=budget, max_months=12)
        == 6
    )
    assert (
        sizing.largest_fitting_window(
            by_month, "halfvec", 512, budget_bytes=budget, max_months=12, min_months=7
        )
        is None
    )


def test_plan_to_dict_truncates_ids_and_reports_noop() -> None:
    plan = ret.RetentionPlan(
        as_of="2026-12-04",
        months=12,
        cutoff="2025-12-04",
        delete_notice_ids=[str(i) for i in range(30)],
    )
    out = plan.to_dict()
    assert out["delete_notices"] == 30 and len(out["delete_notice_ids"]) == 20
    assert not plan.noop
    assert ret.RetentionPlan(as_of="x", months=1, cutoff="y").noop
