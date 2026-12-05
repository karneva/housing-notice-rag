"""KOSIS 스냅샷 → RegionIndicator (실제 응답을 잘라 기록한 fixture로)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from housing_rag.analytics.competition import latest_stats_before
from housing_rag.domain import RegionStats
from housing_rag.regions import PROVINCE_KEYS
from housing_rag.sources import region_indicators as ri
from housing_rag.sources.kosis import read_snapshot

DATA = Path(__file__).parent / "data" / "kosis"


def snapshots() -> dict:
    return {
        spec.indicator: read_snapshot(next((DATA / spec.tbl_id).glob(f"{spec.itm_id}_*.json")))
        for spec in ri.SPECS
    }


def row(name, prd, dt, *, itm="T20", unit="명", prd_se="M"):
    return {
        "C1_NM": name,
        "PRD_DE": prd,
        "DT": dt,
        "ITM_ID": itm,
        "UNIT_NM": unit,
        "PRD_SE": prd_se,
    }


POP = ri.SPECS[0]
MIG = ri.SPECS[2]


def test_month_end() -> None:
    assert ri.month_end("202602") == date(2026, 2, 28)
    assert ri.month_end("202402") == date(2024, 2, 29)
    assert ri.month_end("2026.11") == date(2026, 11, 30)
    with pytest.raises(ValueError):
        ri.month_end("202613")


def test_specs_match_kosis_tables() -> None:
    assert [(s.indicator, s.tbl_id, s.itm_id, s.unit) for s in ri.SPECS] == [
        ("population", "DT_1B040A3", "T20", "명"),
        ("households", "DT_1B040B3", "T1", "세대"),
        ("net_migration", "DT_1B26001_A01", "T25", "명"),
    ]


def test_recorded_responses_convert_to_short_province_keys() -> None:
    aligned, conversions = ri.build_indicators(snapshots())
    regions = {i.region for i in aligned.indicators}
    assert regions == {"서울", "세종", "광주", "전남", "강원", "전북"}
    assert regions <= set(PROVINCE_KEYS)
    by = {(i.region, i.indicator, i.ref_date): i.value for i in aligned.indicators}
    # 실제 값 (KOSIS 2026-12-05 수집분)
    sejong_pop = json.loads(next((DATA / "DT_1B040A3").glob("*.json")).read_text("utf-8"))
    expected = next(
        float(r["DT"])
        for r in sejong_pop["rows"]
        if r["C1_NM"] == "세종특별자치시" and r["PRD_DE"] == "202606"
    )
    assert by[("세종", "population", date(2026, 6, 30))] == expected
    # 통합특별시는 17개 시도 키에 없어 빼고 보고한다 (광주·전남을 지어내지 않는다)
    for conv in conversions:
        assert any("전남광주통합특별시" in p for p in conv.problems)
    latest = aligned.latest_by_region()
    assert latest["광주"] == latest["전남"] == date(2026, 6, 30)
    assert latest["세종"] == date(2026, 7, 31)


def test_every_region_and_month_has_all_three_indicators() -> None:
    aligned, _ = ri.build_indicators(snapshots())
    by_key: dict[tuple[str, date], set[str]] = {}
    for i in aligned.indicators:
        by_key.setdefault((i.region, i.ref_date), set()).add(i.indicator)
    assert by_key and all(v == {s.indicator for s in ri.SPECS} for v in by_key.values())
    # 순이동에만 있는 광주·전남 2026-07(통합 전 코드로 나온 행)은 다른 지표가 없어 빠진다
    assert ("광주", date(2026, 7, 31)) not in by_key
    assert aligned.dropped_unaligned[("net_migration", "광주")] == [date(2026, 7, 31)]


def test_old_and_new_province_names_map_to_same_key() -> None:
    conv = ri.convert_rows(
        POP,
        [
            row("강원도", "202301", "1536000"),
            row("강원특별자치도", "202401", "1527000"),
            row("전라북도", "202301", "1769000"),
            row("전북특별자치도", "202401", "1754000"),
            row("제주특별자치도", "202401", "675000"),
            row("전국", "202401", "51000000"),
        ],
    )
    assert set(conv.values) == {
        ("강원", date(2023, 1, 31)),
        ("강원", date(2024, 1, 31)),
        ("전북", date(2023, 1, 31)),
        ("전북", date(2024, 1, 31)),
        ("제주", date(2024, 1, 31)),
    }
    assert conv.skipped_nationwide == 1 and not conv.problems


def test_bad_rows_are_dropped_with_reasons() -> None:
    conv = ri.convert_rows(
        POP,
        [
            row("서울특별시", "202601", "-"),  # 값 없음
            row("부산광역시", "202601", "3200000", unit="천명"),  # 단위 다름
            row("대구광역시", "202601", "2300000", itm="T21"),  # 다른 항목
            row("인천광역시", "2026", "3000000", prd_se="Y"),  # 연 자료
            row("대전광역시", "202601", "1440000"),
            row("대전광역시", "202601", "1440001"),  # 같은 달 값 둘
            row("울산광역시", "202601", "1,100,000"),  # 천 단위 쉼표
        ],
    )
    assert conv.values == {("울산", date(2026, 1, 31)): 1_100_000.0}
    text = "\n".join(conv.problems)
    for needle in ("서울특별시", "천명", "T21", "PRD_SE", "대전 2026-01: 값이 둘 이상"):
        assert needle in text


def test_aligned_months_keep_every_indicator_for_latest_stats() -> None:
    # 적재 대상 → load_region_stats와 같은 (지역, 기준일) 피벗 → latest_stats_before
    aligned, _ = ri.build_indicators(snapshots())
    pivot: dict[tuple[str, date], dict[str, float]] = {}
    for i in aligned.indicators:
        pivot.setdefault((i.region, i.ref_date), {})[i.indicator] = i.value
    stats = [RegionStats(region=r, ref_date=d, **v) for (r, d), v in pivot.items()]
    latest = latest_stats_before(stats, date(2026, 12, 5))
    assert latest
    for s in latest.values():
        assert None not in (s.population, s.households)
        # region_stats의 순이동은 그 달 값이다. 분석은 12개월 합을 쓰므로 2~3개월뿐인
        # 픽스처에서는 순이동 지표가 없다 (일부 달만 더한 값으로 지역을 견주지 않는다).
        assert s.net_migration is None


def test_net_migration_rows_are_monthly_and_analytics_sums_twelve_months() -> None:
    # 적재 행은 그 달 순이동 그대로, 유사 지역 지표는 공표된 마지막 달까지 12개월 합.
    months = [f"2025{m:02d}" for m in range(10, 13)] + [f"2026{m:02d}" for m in range(1, 10)]
    conv = ri.convert_rows(
        MIG,
        [
            row("세종특별자치시", prd, str(100 + i), itm=MIG.itm_id, unit=MIG.unit)
            for i, prd in enumerate(months)
        ],
    )
    assert conv.values[("세종", date(2026, 9, 30))] == 111.0  # 원값 그대로
    stats = [RegionStats("세종", ref, net_migration=v) for (_, ref), v in conv.values.items()]
    latest = latest_stats_before(stats, date(2026, 12, 5))["세종"]
    assert latest.net_migration == sum(range(100, 112))  # 2025-10 ~ 2026-09
    # 공표 지연 45일: 2026-09-30 + 45일 = 2026-11-14. 그 전날 기준으로는 8월까지라 11개월뿐
    assert latest_stats_before(stats, date(2026, 11, 14))["세종"].net_migration is None


def test_cli_from_snapshots_reports_without_loading(tmp_path, capsys) -> None:
    for spec in ri.SPECS:
        src = next((DATA / spec.tbl_id).glob(f"{spec.itm_id}_*.json"))
        dest = tmp_path / spec.tbl_id / src.name
        dest.parent.mkdir(parents=True)
        dest.write_bytes(src.read_bytes())
    assert ri.main(["--from-snapshots", "--raw-dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "적재 대상: 48행" in out  # 6개 시도 x (2개월 또는 3개월) x 3지표
    assert "최신 기준일: 2026-07-31" in out
    assert "광주: 마지막 기준일 2026-06-30" in out
    assert "전남광주통합특별시" in out
