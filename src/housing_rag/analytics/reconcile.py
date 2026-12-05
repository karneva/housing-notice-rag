"""경쟁률 교차 검증 (계획서 6장: SQL 집계 ↔ API 원값 자동 비교, 총합 불일치 시 실패).

집계 경로(SQL 등)를 믿지 않고, 집계 범위(지역·기준일·기간·공급 유형) 안의 **모든** API 원값
행에서 "어떤 공고가 비교 가능한가"와 분모·분자를 독립적으로 다시 계산한 뒤 집계 결과와
맞춰 본다. 그래서 다음을 모두 잡는다.

- 비교 가능한 공고가 집계에서 빠짐 (예: SQL 정규화 차이로 잘못 제외)
- 비교 불가 공고가 집계에 들어감 (예: 집계 단위가 다른 공고 포함)
- 공고별 분모·분자(per_notice_counts)와 원값의 공고 단위 불일치
- 총합이 공고별 값의 합과 다름, 전체 분모·분자, 집계 경쟁률, 표본 수, 기준일 불일치
- 대조 범위의 공급 유형이 공급 계열 여러 개(일반공급·특별공급)에 걸침. 일반공급 공급세대수에는
  특별공급 잔여 세대 전환분이 들어 있어 한 분모로 더하면 전환분이 두 번 잡힌다(사용자 결정 a안).
  그래서 supply_types를 비워 두면(기본 대상 = 두 계열 모두) 이 대조는 실패한다. 계열별
  범위(competition.plan_scopes)마다 따로 대조한다.

competition.py의 요약 함수를 재사용하지 않고 비교 가능성 판정을 여기서 단순하게 다시 쓴다.
같은 코드를 쓰면 같은 버그가 양쪽에서 동시에 통과하기 때문이다. (공급 유형 이름의 해석,
즉 별칭표와 정규화는 공유한다. 그것은 집계 로직이 아니라 원문 매핑 규칙이다.)
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from housing_rag.analytics.competition import DEFAULT_AGGREGATION_UNIT, resolve_supply_types
from housing_rag.analytics.supply_types import SupplyTypeMapper
from housing_rag.domain import CompetitionRecord, CompetitionResult

_REL_TOL = 1e-9


@dataclass(frozen=True)
class ReconcileReport:
    expected_total_supply: int  # API 원값에서 다시 계산한 값
    expected_total_applicants: int
    actual_total_supply: int  # 집계 결과의 값
    actual_total_applicants: int
    expected_included: tuple[str, ...]  # 원값 기준 비교 가능 공고
    expected_excluded: tuple[str, ...]  # 원값 기준 비교 불가 공고
    mismatches: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.mismatches

    @property
    def failed(self) -> bool:
        return bool(self.mismatches)


class ReconcileError(RuntimeError):
    def __init__(self, report: ReconcileReport) -> None:
        super().__init__("경쟁률 교차 검증 실패: " + " / ".join(report.mismatches))
        self.report = report


def _expected_from_raw(
    raw_records: Iterable[CompetitionRecord],
    *,
    wanted: frozenset[str],
    regions: frozenset[str] | None,
    as_of: date,
    period_from: date | None,
    period_to: date | None,
    aggregation_unit: str,
    mapper: SupplyTypeMapper,
) -> tuple[dict[str, tuple[int, int]], set[str]]:
    """원값에서 (비교 가능 공고 → (공급, 접수)), 비교 불가 공고 집합을 계산한다."""
    by_notice: dict[str, list[CompetitionRecord]] = defaultdict(list)
    for rec in raw_records:
        by_notice[rec.notice_id].append(rec)

    included: dict[str, tuple[int, int]] = {}
    excluded: set[str] = set()
    for notice_id, rows in by_notice.items():
        dates = {r.notice_date for r in rows}
        notice_date = min(dates)  # 공고 단위 공고일
        if notice_date >= as_of:
            continue
        if period_from is not None and notice_date < period_from:
            continue
        if period_to is not None and notice_date > period_to:
            continue
        if regions is not None and min(r.region for r in rows) not in regions:
            continue

        target = [r for r in rows if mapper.canonical(r.supply_type) in wanted]
        has_unknown = any(not mapper.is_known(r.supply_type) for r in rows)
        if not target and not has_unknown:
            continue  # 범위 밖(다른 공급 유형만 있음)

        ok = (
            bool(target)
            and not has_unknown
            and len(dates) == 1
            and all(
                r.aggregation_unit == aggregation_unit
                and r.supply_count is not None
                and r.supply_count > 0
                and r.applicant_count is not None
                for r in target
            )
        )
        if ok:
            included[notice_id] = (
                sum(r.supply_count or 0 for r in target),
                sum(r.applicant_count or 0 for r in target),
            )
        else:
            excluded.add(notice_id)
    return included, excluded


def reconcile(
    aggregated: CompetitionResult,
    raw_records: Iterable[CompetitionRecord],
    *,
    as_of: date,
    supply_types: Iterable[str] = (),
    period_from: date | None = None,
    period_to: date | None = None,
    aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    nationwide: bool = False,
    mapper: SupplyTypeMapper | None = None,
    label: str | None = None,
) -> ReconcileReport:
    """집계 결과를 API 원값과 대조한다.

    raw_records는 집계 범위의 지역에 속한 **모든** 원값 행이어야 한다(포함 공고만이 아니라).
    지역 범위는 aggregated.regions이고, nationwide=True면 지역을 거르지 않는다.
    supply_types가 비면 기본 대상(잔여 물량 유형 제외)이고, 계열이 섞이므로 불일치로 보고한다.
    label을 주면 불일치 문장 앞에 '[label] '을 붙인다(범위 여러 개를 대조할 때).
    """
    mapper = mapper or SupplyTypeMapper()
    wanted = resolve_supply_types(supply_types, mapper)
    expected, expected_excluded = _expected_from_raw(
        raw_records,
        wanted=wanted,
        regions=None if nationwide else frozenset(aggregated.regions),
        as_of=as_of,
        period_from=period_from,
        period_to=period_to,
        aggregation_unit=aggregation_unit,
        mapper=mapper,
    )

    mismatches: list[str] = []
    families = mapper.split_by_family(wanted)
    if len(families) > 1:
        mismatches.append(
            "공급 계열이 섞인 범위: "
            + " + ".join(f for f, _ in families)
            + " (일반공급과 특별공급은 한 분모로 합치지 않음)"
        )
    included = set(aggregated.included_notice_ids)
    excluded = {e.notice_id for e in aggregated.exclusions}

    for notice_id in sorted(expected.keys() - included):
        mismatches.append(f"{notice_id}: 원값 기준 비교 가능한데 집계에서 빠짐")
    for notice_id in sorted(included - expected.keys()):
        why = "비교 불가" if notice_id in expected_excluded else "범위 밖이거나 원값에 없음"
        mismatches.append(f"{notice_id}: 원값 기준 {why}인데 집계에 포함됨")
    for notice_id in sorted(expected_excluded - excluded - included):
        mismatches.append(f"{notice_id}: 원값 기준 비교 불가인데 제외 사유 목록에 없음")
    for notice_id in sorted(excluded - expected_excluded - expected.keys()):
        mismatches.append(f"{notice_id}: 제외 사유 목록에 있지만 원값 기준 범위 밖")

    if aggregated.as_of is not None and aggregated.as_of != as_of:
        mismatches.append(f"집계 기준일 {aggregated.as_of} ≠ 대조 기준일 {as_of}")

    for notice_id in sorted(included ^ aggregated.per_notice_ratios.keys()):
        mismatches.append(f"{notice_id}: 포함 공고 목록과 개별 경쟁률 목록이 다름")
    counts = aggregated.per_notice_counts
    for notice_id in sorted(included ^ counts.keys()):
        mismatches.append(f"{notice_id}: 포함 공고 목록과 공고별 공급·접수 목록이 다름")

    # 공고별 공급·접수를 원값과 공고 단위로 맞춘다 (총합만 보면 서로 상쇄된 오류를 놓친다).
    for notice_id, got in sorted(counts.items()):
        want = expected.get(notice_id)
        if want is None:
            continue  # 포함 여부 불일치는 위에서 보고
        exp_s, exp_a = want
        if got.supply != exp_s:
            mismatches.append(f"{notice_id}: 공급 {got.supply} ≠ 원값 {exp_s}")
        if got.applicants != exp_a:
            mismatches.append(f"{notice_id}: 접수 {got.applicants} ≠ 원값 {exp_a}")

    # 총합은 공고별 값의 합이어야 한다 (집계 결과 자체의 일관성).
    sum_supply = sum(c.supply for c in counts.values())
    sum_applicants = sum(c.applicants for c in counts.values())
    if sum_supply != aggregated.total_supply:
        mismatches.append(f"총공급 {aggregated.total_supply} ≠ 공고별 공급 합 {sum_supply}")
    if sum_applicants != aggregated.total_applicants:
        mismatches.append(f"총접수 {aggregated.total_applicants} ≠ 공고별 접수 합 {sum_applicants}")

    for notice_id, ratio in sorted(aggregated.per_notice_ratios.items()):
        counts = expected.get(notice_id)
        if counts is None:
            continue  # 위에서 이미 보고
        supply, applicants = counts
        if not math.isclose(ratio, applicants / supply, rel_tol=_REL_TOL):
            mismatches.append(f"{notice_id}: 개별 경쟁률 {ratio} ≠ 원값 {applicants / supply}")

    exp_supply = sum(s for s, _ in expected.values())
    exp_applicants = sum(a for _, a in expected.values())
    if exp_supply != aggregated.total_supply:
        mismatches.append(f"총공급 {aggregated.total_supply} ≠ 원값 {exp_supply}")
    if exp_applicants != aggregated.total_applicants:
        mismatches.append(f"총접수 {aggregated.total_applicants} ≠ 원값 {exp_applicants}")

    exp_ratio = exp_applicants / exp_supply if exp_supply else None
    act_ratio = aggregated.aggregate_ratio
    if (exp_ratio is None) != (act_ratio is None) or (
        exp_ratio is not None
        and act_ratio is not None
        and not math.isclose(exp_ratio, act_ratio, rel_tol=_REL_TOL)
    ):
        mismatches.append(f"집계 경쟁률 {act_ratio} ≠ 원값 {exp_ratio}")
    if aggregated.sample_size != len(expected):
        mismatches.append(f"표본 수 {aggregated.sample_size} ≠ 원값 기준 {len(expected)}")

    if label:
        mismatches = [f"[{label}] {m}" for m in mismatches]
    return ReconcileReport(
        expected_total_supply=exp_supply,
        expected_total_applicants=exp_applicants,
        actual_total_supply=aggregated.total_supply,
        actual_total_applicants=aggregated.total_applicants,
        expected_included=tuple(sorted(expected)),
        expected_excluded=tuple(sorted(expected_excluded)),
        mismatches=tuple(mismatches),
    )


def reconcile_strict(
    aggregated: CompetitionResult,
    raw_records: Iterable[CompetitionRecord],
    *,
    as_of: date,
    supply_types: Iterable[str] = (),
    period_from: date | None = None,
    period_to: date | None = None,
    aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    nationwide: bool = False,
    mapper: SupplyTypeMapper | None = None,
    label: str | None = None,
) -> ReconcileReport:
    """불일치가 하나라도 있으면 ReconcileError. 통과하면 보고서를 돌려준다."""
    report = reconcile(
        aggregated,
        raw_records,
        as_of=as_of,
        supply_types=supply_types,
        period_from=period_from,
        period_to=period_to,
        aggregation_unit=aggregation_unit,
        nationwide=nationwide,
        mapper=mapper,
        label=label,
    )
    if report.failed:
        raise ReconcileError(report)
    return report
