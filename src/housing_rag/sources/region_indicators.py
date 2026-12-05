"""KOSIS 시도별 월간 지표 → 지역 지표(region_stats) 행.

유사 지역 선정(analytics.competition.rank_similar_regions)에 쓰는 지표 세 가지:

=============  =====================  ==============  ======  ===========================
지표           통계표 (orgId 101)      항목            단위    뜻
=============  =====================  ==============  ======  ===========================
population     DT_1B040A3              T20 총인구수    명      주민등록인구 (월말)
households     DT_1B040B3              T1 세대수       세대    주민등록세대수 (월말)
net_migration  DT_1B26001_A01          T25 순이동      명      그 달 총전입 - 총전출
=============  =====================  ==============  ======  ===========================

region_stats 값의 뜻 (적재는 KOSIS 원값 그대로, 가공은 분석 쪽에서)
- population·households: 그 달 말 값. 분석은 공표된 가장 최근 달 값을 쓴다.
- net_migration: **그 달 한 달**의 순이동. 한 달 값은 변동이 커서 분석
  (analytics.competition.latest_stats_before)은 공표된 마지막 달까지 12개월 합을 지표로 쓰고,
  12개월 중 하나라도 비면 그 지역의 순이동 지표를 쓰지 않는다.
- 공표 지연: 월말 기준일 + PUBLICATION_LAG_DAYS(기본 45일) < 비교 기준일인 값만 쓴다
  (KOSIS 월간 지표는 다음 달 중순 이후 공표). 적재는 지연과 무관하게 받은 달을 모두 넣는다.

규칙
- 지역: 응답의 행정구역 이름(C1_NM)을 regions.province_key로 경쟁률 표와 같은 시도 키 17개로
  바꾼다(서울특별시 → 서울, 강원특별자치도·강원도 → 강원, 전북특별자치도·전라북도 → 전북 ...).
  '전국'은 버린다. 표에 없는 이름은 지어내지 않고 빼고 보고한다. 예: 2026-07부터 KOSIS에
  나오는 '전남광주통합특별시'는 경쟁률 표의 '광주'·'전남' 어느 한쪽이 아니라서 빼며, 그래서
  광주·전남 지표는 2026-06이 마지막이다(분석은 지역마다 기준일 이전 최신 값을 쓴다).
- 기준일(ref_date): 그 달의 말일.
- 같은 (지역, 기준일)에 세 지표가 **모두** 있는 달만 적재한다. 지표마다 마지막 달이 다르면
  (예: 인구·세대 2026-11, 순이동 2026-10) 공통 마지막 달까지만 남긴다. 한 지역에 지표마다
  다른 기준일이 섞이지 않게 하려는 것이다.
- 단위가 기대와 다르거나 값이 숫자가 아닌 행, 같은 (지역, 달)에 값이 둘 이상인 경우는 빼고
  보고한다(집계 단위가 다르면 비교하지 않는다).

CLI
    python -m housing_rag.sources.region_indicators --start 202112 --end latest
    ... --from-snapshots   # API를 부르지 않고 data/raw/kosis/의 최신 스냅샷으로
    ... --load             # region_stats에 upsert (테이블은 store 마이그레이션 소유)
    종료 코드: 0 성공, 2 적재 불가, 3 API 오류, 4 적재할 행 없음
"""

from __future__ import annotations

import argparse
import calendar
import os
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from housing_rag.regions import PROVINCE_KEYS, province_key
from housing_rag.sources.kosis import (
    DEFAULT_RAW_DIR,
    KosisClient,
    KosisError,
    KosisSnapshot,
    fetch_snapshot,
    latest_snapshot,
)
from housing_rag.store.repository import RegionIndicator

ORG_ID = "101"
NATIONWIDE = "전국"
# 시도 코드. 이름이 바뀐 곳은 옛 코드(강원도 42, 전라북도 45)도 요청한다(없으면 행이 없을 뿐).
# 12는 2026-07부터 나오는 '전남광주통합특별시'. 적재하지 않지만 빠진 이유를 보고하려고 받는다.
PROVINCE_CODES: tuple[str, ...] = (
    "11", "26", "27", "28", "29", "30", "31", "36", "41",
    "42", "43", "44", "45", "46", "47", "48", "50", "51", "52", "12",
)  # fmt: skip


@dataclass(frozen=True)
class IndicatorSpec:
    indicator: str  # domain.RegionStats 필드 이름
    tbl_id: str
    itm_id: str
    unit: str  # 응답 UNIT_NM이 이 값이어야 한다
    label: str


SPECS: tuple[IndicatorSpec, ...] = (
    IndicatorSpec("population", "DT_1B040A3", "T20", "명", "주민등록인구 총인구수"),
    IndicatorSpec("households", "DT_1B040B3", "T1", "세대", "주민등록세대수"),
    IndicatorSpec("net_migration", "DT_1B26001_A01", "T25", "명", "순이동(총전입-총전출)"),
)


def month_end(prd_de: str) -> date:
    """'202611' → 2026-11-30."""
    text = prd_de.replace(".", "").strip()
    if len(text) != 6 or not text.isdigit():
        raise ValueError(f"월 시점 형식이 아님: {prd_de!r}")
    y, m = int(text[:4]), int(text[4:])
    if not 1 <= m <= 12:
        raise ValueError(f"월이 1-12가 아님: {prd_de!r}")
    return date(y, m, calendar.monthrange(y, m)[1])


@dataclass
class Conversion:
    """지표 하나의 변환 결과. values: (시도 키, 기준일) → 값."""

    spec: IndicatorSpec
    values: dict[tuple[str, date], float] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    skipped_nationwide: int = 0


def convert_rows(spec: IndicatorSpec, rows: Iterable[Mapping[str, Any]]) -> Conversion:
    """KOSIS 응답 행 → (시도 키, 월말) 값. 문제 행은 빼고 이유를 남긴다."""
    out = Conversion(spec)
    seen: dict[tuple[str, date], set[float]] = defaultdict(set)
    unknown: Counter[str] = Counter()
    for row in rows:
        name = str(row.get("C1_NM") or "").strip()
        prd = str(row.get("PRD_DE") or "")
        where = f"{spec.indicator} {name} {prd}"
        if str(row.get("ITM_ID")) != spec.itm_id:
            out.problems.append(f"{where}: 항목 {row.get('ITM_ID')!r}는 {spec.itm_id}가 아님")
            continue
        if str(row.get("PRD_SE")) != "M":
            out.problems.append(f"{where}: 월 자료가 아님 (PRD_SE={row.get('PRD_SE')!r})")
            continue
        if name == NATIONWIDE:
            out.skipped_nationwide += 1
            continue
        region = province_key(name)
        if region is None:
            unknown[name] += 1
            continue
        if str(row.get("UNIT_NM") or "").strip() != spec.unit:
            out.problems.append(f"{where}: 단위 {row.get('UNIT_NM')!r} ≠ {spec.unit} (제외)")
            continue
        try:
            ref = month_end(prd)
            value = float(str(row.get("DT")).replace(",", "").strip())
        except ValueError:
            out.problems.append(f"{where}: 시점 또는 값을 읽을 수 없음 (DT={row.get('DT')!r})")
            continue
        seen[(region, ref)].add(value)
    for key, values in sorted(seen.items()):
        if len(values) > 1:
            out.problems.append(
                f"{spec.indicator} {key[0]} {key[1]:%Y-%m}: 값이 둘 이상 {sorted(values)} (제외)"
            )
            continue
        out.values[key] = next(iter(values))
    for name, n in sorted(unknown.items()):
        out.problems.append(
            f"{spec.indicator}: 시도 키가 없는 행정구역 '{name}' {n}개월 제외 "
            "(경쟁률 표의 시도 키 17개에 대응하지 않음)"
        )
    return out


@dataclass
class AlignedIndicators:
    indicators: list[RegionIndicator]
    # (지표, 지역) → 다른 지표가 없어 뺀 달들
    dropped_unaligned: dict[tuple[str, str], list[date]]

    def latest_by_region(self) -> dict[str, date]:
        latest: dict[str, date] = {}
        for ind in self.indicators:
            if ind.region not in latest or ind.ref_date > latest[ind.region]:
                latest[ind.region] = ind.ref_date
        return latest


def align(conversions: Sequence[Conversion]) -> AlignedIndicators:
    """같은 (지역, 기준일)에 모든 지표가 있는 행만 남긴다."""
    if not conversions:
        return AlignedIndicators([], {})
    common = set(conversions[0].values)
    for conv in conversions[1:]:
        common &= set(conv.values)
    indicators: list[RegionIndicator] = []
    dropped: dict[tuple[str, str], list[date]] = {}
    for conv in conversions:
        for (region, ref), value in sorted(conv.values.items()):
            if (region, ref) in common:
                indicators.append(RegionIndicator(region, conv.spec.indicator, value, ref))
            else:
                dropped.setdefault((conv.spec.indicator, region), []).append(ref)
    return AlignedIndicators(indicators, dropped)


def build_indicators(
    snapshots: Mapping[str, KosisSnapshot], specs: Sequence[IndicatorSpec] = SPECS
) -> tuple[AlignedIndicators, list[Conversion]]:
    """지표 이름 → 스냅샷 에서 적재할 행까지."""
    conversions = [convert_rows(spec, snapshots[spec.indicator].rows) for spec in specs]
    return align(conversions), conversions


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print(*parts: object) -> None:
    print(*parts, flush=True)  # noqa: T201 - CLI 출력


def _collect(args: argparse.Namespace) -> dict[str, KosisSnapshot]:
    snapshots: dict[str, KosisSnapshot] = {}
    if args.from_snapshots:
        for spec in SPECS:
            found = latest_snapshot(args.raw_dir, spec.tbl_id, spec.itm_id)
            if found is None:
                raise SystemExit(
                    f"{args.raw_dir}/{spec.tbl_id}에 {spec.itm_id} 스냅샷이 없습니다. "
                    "--from-snapshots 없이 실행하세요."
                )
            snapshots[spec.indicator] = found
        return snapshots
    with KosisClient.from_env(args.env_file) as client:
        for spec in SPECS:
            end = args.end
            if end == "latest":
                end = client.latest_period(org_id=ORG_ID, tbl_id=spec.tbl_id, prd_se="M")
            snap = fetch_snapshot(
                client,
                org_id=ORG_ID,
                tbl_id=spec.tbl_id,
                itm_ids=(spec.itm_id,),
                obj_l1=PROVINCE_CODES,
                prd_se="M",
                start=args.start,
                end=end,
                raw_dir=args.raw_dir,
            )
            snapshots[spec.indicator] = snap
        _print(f"KOSIS 요청 {client.requests_made}회")
    return snapshots


def _report(aligned: AlignedIndicators, conversions: Sequence[Conversion]) -> None:
    for conv in conversions:
        months = sorted({ref for _, ref in conv.values})
        span = f"{months[0]:%Y-%m}~{months[-1]:%Y-%m}" if months else "없음"
        _print(
            f"{conv.spec.indicator} ({conv.spec.tbl_id} {conv.spec.itm_id} {conv.spec.label}): "
            f"값 {len(conv.values)}개, 시도 {len({r for r, _ in conv.values})}곳, {span}, "
            f"전국 행 {conv.skipped_nationwide}개 제외"
        )
        for problem in conv.problems:
            _print(f"  - {problem}")
    by_indicator = Counter(i.indicator for i in aligned.indicators)
    _print(
        f"적재 대상: {len(aligned.indicators)}행 "
        + ", ".join(f"{k} {v}" for k, v in sorted(by_indicator.items()))
    )
    latest = aligned.latest_by_region()
    if latest:
        common_latest = max(latest.values())
        behind = {r: d for r, d in latest.items() if d != common_latest}
        _print(f"최신 기준일: {common_latest} (시도 {len(latest)}곳)")
        for region, d in sorted(behind.items()):
            _print(f"  - {region}: 마지막 기준일 {d}")
        missing = [k for k in PROVINCE_KEYS if k not in latest]
        if missing:
            _print(f"  - 지표가 없는 시도: {', '.join(missing)}")
    for (indicator, region), refs in sorted(aligned.dropped_unaligned.items()):
        shown = ", ".join(f"{d:%Y-%m}" for d in refs[:6]) + (" ..." if len(refs) > 6 else "")
        _print(f"  - {indicator} {region}: 다른 지표가 없는 달 {len(refs)}개 제외 ({shown})")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m housing_rag.sources.region_indicators",
        description="KOSIS 시도별 월간 인구·세대·순이동 → region_stats",
    )
    parser.add_argument("--start", default="202112", help="시작 월 YYYYMM (기본 202112)")
    parser.add_argument("--end", default="latest", help="끝 월 YYYYMM 또는 latest(표마다 최신)")
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--env-file", default=".env")
    parser.add_argument("--from-snapshots", action="store_true", help="API 대신 최신 스냅샷")
    parser.add_argument("--load", action="store_true", help="region_stats에 upsert")
    parser.add_argument("--database-url", default=None, help="기본: 환경 변수 DATABASE_URL")
    parser.add_argument("--db-schema", default=None, help="적재할 스키마 (search_path 앞)")
    args = parser.parse_args(argv)
    for name in ("start",) + (() if args.end == "latest" else ("end",)):
        try:
            month_end(getattr(args, name))
        except ValueError as exc:
            parser.error(f"--{name}: {exc}")

    try:
        snapshots = _collect(args)
    except KosisError as exc:
        _print(f"KOSIS 오류: {exc}")
        return 3
    for snap in snapshots.values():
        _print(f"스냅샷 {snap.path} ({len(snap.rows)}행)")
    aligned, conversions = build_indicators(snapshots)
    _report(aligned, conversions)
    if not aligned.indicators:
        _print("적재할 행이 없습니다.")
        return 4
    if not args.load:
        return 0

    from housing_rag.sources.competition_load import CompetitionTableError, connect
    from housing_rag.store.repository import upsert_region_stats

    url = args.database_url or os.environ.get("DATABASE_URL")
    if not url:
        from housing_rag.sources.competition_load import DEFAULT_DATABASE_URL

        url = DEFAULT_DATABASE_URL
    try:
        with connect(url, schema=args.db_schema) as conn:
            found = conn.execute("SELECT to_regclass('region_stats')::text").fetchone()
            if found is None or found[0] is None:
                _print(
                    "적재 불가: region_stats 테이블이 없습니다. "
                    "store 마이그레이션을 먼저 적용하세요."
                )
                return 2
            n = upsert_region_stats(conn, aligned.indicators)
            total = conn.execute("SELECT count(*) FROM region_stats").fetchone()[0]
    except CompetitionTableError as exc:
        _print(f"적재 불가: {exc}")
        return 2
    _print(f"적재: upsert {n}행 (region_stats 전체 {total}행)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
