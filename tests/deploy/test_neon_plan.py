"""deploy.neon_plan 순수 함수 (DB 없이)."""

from datetime import date

import pytest

from housing_rag.deploy import neon_plan as plan


def _measured(**kw):
    base = dict(
        chunk_rows=100,
        chunk_heap_toast=1000,
        chunk_indexes={"hnsw": 500, "gin": 300, "btree": 100},
        chunk_weight_total=2000,
        table_bytes={"competition_records": 1000},
        table_rows={"competition_records": 10},
        token_df_bytes_per_token=80.0,
        empty_db_bytes=7_000_000,
        fresh_gin_bytes=200,
    )
    base.update(kw)
    return plan.Measured(**base)


def test_candidate_dates_go_back_by_month_and_end_at_earliest_key():
    keys = [date(2025, 12, 5), date(2025, 12, 20), date(2026, 1, 3), date(2026, 3, 9)]
    assert plan.candidate_dates(keys) == [
        date(2026, 3, 1),
        date(2026, 1, 1),
        date(2025, 12, 5),
    ]
    assert plan.candidate_dates([]) == []
    # 가장 이른 날이 달 첫날이면 중복 없이 한 번
    assert plan.candidate_dates([date(2026, 1, 1), date(2026, 2, 2)]) == [
        date(2026, 2, 1),
        date(2026, 1, 1),
    ]


def test_allocate_chunks_splits_heap_by_weight_and_indexes_by_rows():
    m = _measured()
    out = plan.allocate_chunks(m, rows=50, weight=500)
    assert out["chunks_heap_toast"] == pytest.approx(250)  # 500 / 2000 of 1000
    assert out["chunks_hnsw"] == pytest.approx(250)
    assert out["chunks_gin"] == pytest.approx(150)
    assert plan.allocate_chunks(m, 50, 500, fresh_gin=True)["chunks_gin"] == pytest.approx(100)
    assert m.bytes_per_chunk == pytest.approx(19)
    assert m.per_row("competition_records") == 100
    assert m.per_row("missing") == 0


def _cand(since, measured, guard, budget=700):
    return plan.Candidate(
        since=since,
        notices=1,
        chunk_rows=10,
        months=1,
        measured_mib=measured,
        publish_estimate_mib=guard,
        fits_measured=measured <= budget,
        fits_publish_guard=guard <= budget,
    )


def test_choose_needs_both_measured_and_guard_within_budget():
    cands = [
        _cand("2026-11-01", 100, 120),
        _cand("2026-10-01", 600, 650),
        _cand("2026-09-01", 690, 720),  # 실측은 들지만 상한 검사에 걸린다
        _cand("2026-08-01", 750, 760),
    ]
    assert plan.choose(cands).since == "2026-10-01"
    assert plan.choose([_cand("2026-08-01", 750, 760)]) is None


def test_derived_notes_report_margin_and_gin_saving():
    cands = [_cand("2026-11-01", 100, 100), _cand("2026-10-01", 150, 150)]
    notes = plan.derived_notes(cands, cands[1], _measured(), 200)
    assert "margin 50.0 MiB" in notes[0] and "median 50" in notes[0]
    assert "REINDEX" in notes[1]


def test_publish_command_targets_neon_direct_url_and_dry_run_flag():
    cmd = plan.publish_command("2025-12-05", storage="halfvec")
    assert cmd.endswith("--since 2025-12-05 --storage halfvec --dry-run")
    assert "--target-env NEON_DIRECT_URL" in cmd
    assert "--dry-run" not in plan.publish_command("2025-12-05", storage="halfvec", dry_run=False)


def test_cli_refuses_non_local_source(monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("REMOTE_URL", "postgresql://u:pw@db.example.com:5432/x")
    code = plan.main(
        ["--name", "x", "--source-env", "REMOTE_URL", "--env-file", str(tmp_path / "none.env")]
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "로컬" in err and "pw" not in err
