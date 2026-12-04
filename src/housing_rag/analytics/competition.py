"""경쟁률 비교 (계획서 2장 원칙, 4장 경쟁률 비교, 8장 평가).

흐름은 두 단계다.

1. ``summarize_notices`` — 접수 실적 행(CompetitionRecord)을 공고 단위로 묶어 합계와
   "비교 불가 사유" 집계를 만든다. PostgreSQL 경로(competition_sql.py)는 같은 결과를 SQL
   GROUP BY로 만든다.
2. ``compare_notice_summaries`` — 공고 요약에서 비교 대상을 고르고, 표본이 적으면 유사
   지역으로 넓힌 뒤 경쟁률을 계산한다.

핵심 규칙
- 여러 공고를 합친 경쟁률은 **총접수 ÷ 총공급**이다. 개별 경쟁률의 평균이 아니다.
  (공급 10/접수 50, 공급 30/접수 30 → 80/40 = 2.0. 평균이면 (5.0+1.0)/2 = 3.0)
- 집계 단위가 다르거나, 공급 세대수가 없거나 0이거나, 접수 건수가 없거나, 공급 유형을
  원문 기준으로 매핑할 수 없거나, 행마다 공고일이 다른 공고는 **공고 전체**를 제외하고
  사유를 남긴다. 일부 행만 빼고 계산하면 그 공고의 분모·분자가 어긋나기 때문이다.
- '일반공급'·'특별공급'·'합계' 같은 합계·상위 구분 행(supply_types.DEFAULT_NON_TARGET_LABELS)은
  특정 유형이 아니므로 행 단위로 무시한다. 표에 없는 이름만 '매핑 불가'로 본다.
- 공급 유형 조건이 없으면 잔여 물량 유형(일반공급 2순위)을 뺀 모든 유형이 대상이다.
  2순위는 1순위에서 남은 세대라 함께 더하면 분모가 두 번 잡힌다.
- 기간 판단은 **공고 단위**다. 공고일 = 그 공고 모든 행의 가장 이른 notice_date.
  기준일(as_of) 이전 공고와 기준일 이전 지역 지표만 쓴다(미래 정보 누설 방지).
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from housing_rag.domain import (
    CompetitionRecord,
    CompetitionResult,
    Exclusion,
    NoticeCounts,
    QueryConditions,
    RegionStats,  # 지역 지표 타입은 domain 소유. 기존 호출부를 위해 여기서도 import 가능
)
from housing_rag.supply_types import SupplyTypeMapper, normalize_name, resolve_canonical_names
from housing_rag.supply_types import (  # 기존 import 경로(analytics.competition) 유지
    UnknownSupplyTypeError as UnknownSupplyTypeError,
)

DEFAULT_AGGREGATION_UNIT = "housing_type"

# 유사 지역 판단 지표 (계획서 4장: 인구·가구 규모, 인구 이동, 통근 접근성)
INDICATORS: tuple[str, ...] = ("population", "households", "net_migration", "commute_accessibility")
INDICATOR_LABELS: dict[str, str] = {
    "population": "인구",
    "households": "가구 수",
    "net_migration": "순이동",
    "commute_accessibility": "통근 접근성",
}


@dataclass(frozen=True)
class NoticeSummary:
    """공고 하나의 비교 대상 행 합계와 비교 불가 사유 집계.

    합계(total_*)는 비교 대상 공급 유형 행만 더한 값이고, None은 0으로 더한다.
    ``problems``가 비어 있을 때만 의미가 있다.
    """

    notice_id: str
    region: str
    notice_date: date
    total_supply: int
    total_applicants: int
    target_rows: int  # 비교 대상 공급 유형 행 수
    unit_mismatch_rows: int = 0
    missing_supply_rows: int = 0  # 공급 세대수 None 또는 0
    missing_applicant_rows: int = 0  # 접수 건수 None
    unmapped_types: tuple[str, ...] = ()  # 별칭표에 없는 원문 공급 유형명 (정규화, 정렬)
    notice_date_count: int = 1  # 공고의 모든 행에 나타난 서로 다른 notice_date 수

    def problems(self, aggregation_unit: str = DEFAULT_AGGREGATION_UNIT) -> tuple[str, ...]:
        reasons: list[str] = []
        if self.unit_mismatch_rows:
            reasons.append(
                f"집계 단위가 '{aggregation_unit}'와 다른 행 {self.unit_mismatch_rows}건"
            )
        if self.unmapped_types:
            reasons.append(f"원문 공급 유형 매핑 불가: {', '.join(self.unmapped_types)}")
        if self.notice_date_count > 1:
            reasons.append(f"행마다 공고일이 다름 ({self.notice_date_count}개 날짜)")
        if self.missing_supply_rows:
            reasons.append(f"공급 세대수가 없거나 0인 행 {self.missing_supply_rows}건")
        if self.missing_applicant_rows:
            reasons.append(
                f"접수 건수가 없는 행 {self.missing_applicant_rows}건 (경쟁률 계산 안 함)"
            )
        if self.target_rows == 0 and not reasons:
            reasons.append("비교 대상 공급 유형 행 없음")
        return tuple(reasons)


@dataclass(frozen=True)
class SimilarRegion:
    region: str
    distance: float  # 표준화 지표 차이의 RMS
    indicators: tuple[str, ...]  # 거리 계산에 실제로 쓴 지표


# ---------------------------------------------------------------------------
# 1단계: 행 → 공고 요약
# ---------------------------------------------------------------------------


def resolve_supply_types(names: Iterable[str], mapper: SupplyTypeMapper) -> frozenset[str]:
    """질문 조건의 공급 유형을 표준명으로. 모르는 이름이 있으면 UnknownSupplyTypeError.

    조건이 비면 mapper.default_targets() (잔여 물량 유형을 뺀 모든 유형)를 돌려준다.
    해석 규칙·되묻기 문장은 공고 근거 검색과 같다 (supply_types.resolve_canonical_names).
    """
    return frozenset(resolve_canonical_names(names, mapper)) or mapper.default_targets()


def in_time_scope(
    notice_date: date, *, as_of: date, period_from: date | None, period_to: date | None
) -> bool:
    """공고일이 기준일 이전이고 기간 조건(양 끝 포함) 안에 있는가."""
    if notice_date >= as_of:
        return False
    if period_from is not None and notice_date < period_from:
        return False
    return period_to is None or notice_date <= period_to


def summarize_notices(
    records: Iterable[CompetitionRecord],
    *,
    supply_types: frozenset[str],
    mapper: SupplyTypeMapper,
    as_of: date,
    aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    period_from: date | None = None,
    period_to: date | None = None,
) -> list[NoticeSummary]:
    """접수 실적 행을 공고 단위로 묶는다. supply_types가 비면 mapper.default_targets().

    - 기간 필터는 공고 단위: 공고일(모든 행의 가장 이른 notice_date)로 판단한다.
      한 공고의 행이 기준일 양쪽에 걸쳐 있어도 일부 행만 더해지는 일이 없다.
    - 비교 대상 행도, 매핑 불가 행도 없는 공고는 결과에 넣지 않는다(관심 밖 공고).
    """
    targets = supply_types or mapper.default_targets()
    by_notice: dict[str, list[CompetitionRecord]] = defaultdict(list)
    for rec in records:
        by_notice[rec.notice_id].append(rec)

    summaries: list[NoticeSummary] = []
    for notice_id, rows in sorted(by_notice.items()):
        notice_date = min(r.notice_date for r in rows)
        if not in_time_scope(
            notice_date, as_of=as_of, period_from=period_from, period_to=period_to
        ):
            continue

        target = [r for r in rows if mapper.canonical(r.supply_type) in targets]
        unmapped = sorted(
            {normalize_name(r.supply_type) for r in rows if not mapper.is_known(r.supply_type)}
        )
        if not target and not unmapped:
            continue  # 다른 공급 유형만 있는 공고: 이 비교와 무관

        summaries.append(
            NoticeSummary(
                notice_id=notice_id,
                region=min(r.region for r in rows),
                notice_date=notice_date,
                total_supply=sum(r.supply_count or 0 for r in target),
                total_applicants=sum(r.applicant_count or 0 for r in target),
                target_rows=len(target),
                unit_mismatch_rows=sum(r.aggregation_unit != aggregation_unit for r in target),
                missing_supply_rows=sum(not r.supply_count for r in target),  # None 또는 0
                missing_applicant_rows=sum(r.applicant_count is None for r in target),
                unmapped_types=tuple(unmapped),
                notice_date_count=len({r.notice_date for r in rows}),
            )
        )
    return summaries


# ---------------------------------------------------------------------------
# 유사 지역: 기준일 이전 지표의 z-점수 거리
# ---------------------------------------------------------------------------


def latest_stats_before(stats: Iterable[RegionStats], as_of: date) -> dict[str, RegionStats]:
    """지역별로 ref_date < as_of 인 가장 최근 지표. 기준일 이후 지표는 보지 않는다."""
    latest: dict[str, RegionStats] = {}
    for s in stats:
        if s.ref_date >= as_of:
            continue
        cur = latest.get(s.region)
        if cur is None or s.ref_date > cur.ref_date:
            latest[s.region] = s
    return latest


def rank_similar_regions(
    target_region: str,
    stats: Iterable[RegionStats],
    *,
    as_of: date,
    candidates: Iterable[str],
) -> list[SimilarRegion]:
    """후보 지역을 대상 지역과의 표준화 거리 순으로 정렬한다.

    - 표준화 모집단: 기준일 이전 지표가 있는 **모든 지역** (후보만 쓰면 2~3개 값으로
      표준화하게 되어, 값이 2개면 z가 항상 ±1이 되는 식으로 거리가 왜곡된다).
    - 사용 지표: 대상 지역에 값이 있고 모집단 표준편차가 0이 아닌 지표.
    - 후보는 사용 지표를 **모두** 가져야 한다. 일부 지표만 있는 지역은 그 지표만으로 거리가
      작게 나와 유리해지므로 후보에서 뺀다(결측을 유리하게 취급하지 않음).
    - 거리: 사용 지표들에서 (z_후보 - z_대상)^2 평균의 제곱근(RMS).
    """
    latest = latest_stats_before(stats, as_of)
    target = latest.get(target_region)
    if target is None:
        return []

    z: dict[str, dict[str, float]] = defaultdict(dict)  # region -> indicator -> z
    used: list[str] = []
    for ind in INDICATORS:
        if getattr(target, ind) is None:
            continue
        values = {r: getattr(s, ind) for r, s in latest.items() if getattr(s, ind) is not None}
        if len(values) < 2:
            continue
        mean = sum(values.values()) / len(values)
        std = math.sqrt(sum((v - mean) ** 2 for v in values.values()) / len(values))
        if std == 0:
            continue
        used.append(ind)
        for r, v in values.items():
            z[r][ind] = (v - mean) / std
    if not used:
        return []

    ranked: list[SimilarRegion] = []
    for region in sorted({c for c in candidates if c != target_region and c in latest}):
        if any(ind not in z[region] for ind in used):
            continue
        sq = sum((z[region][ind] - z[target_region][ind]) ** 2 for ind in used)
        ranked.append(SimilarRegion(region, math.sqrt(sq / len(used)), tuple(used)))
    ranked.sort(key=lambda s: (s.distance, s.region))
    return ranked


# ---------------------------------------------------------------------------
# 2단계: 공고 요약 → 비교 결과
# ---------------------------------------------------------------------------


def compare_notice_summaries(
    summaries: Sequence[NoticeSummary],
    region_stats: Iterable[RegionStats],
    *,
    target_region: str | None,
    as_of: date,
    aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    min_samples: int = 3,
    max_expansion_regions: int = 3,
) -> CompetitionResult:
    """공고 요약에서 비교 대상을 고르고 경쟁률을 계산한다.

    summaries는 이미 as_of·기간 필터를 거친 것이어야 하지만, 방어적으로 한 번 더 거른다.
    결과에는 포함 공고별 공급·접수(per_notice_counts), 기준일(as_of), 그리고 확장이
    필요했는데 못 했거나 요청보다 적게 넓힌 이유(notes)를 담는다.
    """
    summaries = [s for s in summaries if s.notice_date < as_of]
    by_region: dict[str, list[NoticeSummary]] = defaultdict(list)
    for s in summaries:
        by_region[s.region].append(s)

    def comparable(region: str) -> list[NoticeSummary]:
        return [s for s in by_region.get(region, []) if not s.problems(aggregation_unit)]

    expansion_reason: str | None = None
    notes: list[str] = []
    if target_region is None:
        chosen = sorted(by_region)  # 지역 조건이 없으면 전국
    else:
        chosen = [target_region]
        n_target = len(comparable(target_region))
        if n_target < min_samples and max_expansion_regions > 0:
            stats = list(region_stats)
            candidates = [r for r in by_region if r != target_region and comparable(r)]
            similar = rank_similar_regions(
                target_region, stats, as_of=as_of, candidates=candidates
            )[:max_expansion_regions]
            if similar:
                chosen += [s.region for s in similar]
                expansion_reason = _expansion_reason(
                    target_region, n_target, min_samples, as_of, similar
                )
            notes.extend(
                _expansion_notes(
                    target_region,
                    n_target,
                    min_samples,
                    as_of,
                    has_target_stats=target_region in latest_stats_before(stats, as_of),
                    n_candidates=len(candidates),
                    n_similar=len(similar),
                    max_expansion_regions=max_expansion_regions,
                )
            )

    included: list[NoticeSummary] = []
    exclusions: list[Exclusion] = []
    for region in chosen:
        for s in by_region.get(region, []):
            problems = s.problems(aggregation_unit)
            if problems:
                exclusions.append(Exclusion(s.notice_id, "; ".join(problems)))
            else:
                included.append(s)
    included.sort(key=lambda s: (s.notice_date, s.notice_id))
    exclusions.sort(key=lambda e: e.notice_id)

    total_supply = sum(s.total_supply for s in included)
    total_applicants = sum(s.total_applicants for s in included)
    return CompetitionResult(
        regions=tuple(chosen),
        expansion_reason=expansion_reason,
        included_notice_ids=tuple(s.notice_id for s in included),
        total_supply=total_supply,
        total_applicants=total_applicants,
        aggregate_ratio=(total_applicants / total_supply) if total_supply else None,
        per_notice_ratios={s.notice_id: s.total_applicants / s.total_supply for s in included},
        exclusions=tuple(exclusions),
        sample_size=len(included),
        per_notice_counts={
            s.notice_id: NoticeCounts(supply=s.total_supply, applicants=s.total_applicants)
            for s in included
        },
        as_of=as_of,
        notes=tuple(notes),
    )


def _expansion_notes(
    target: str,
    n_target: int,
    min_samples: int,
    as_of: date,
    *,
    has_target_stats: bool,
    n_candidates: int,
    n_similar: int,
    max_expansion_regions: int,
) -> list[str]:
    """표본이 적어 유사 지역 확장이 필요했을 때, 못 넓혔거나 덜 넓힌 이유 (화면 표시용)."""
    short = f"{target}의 비교 가능 공고가 {n_target}건으로 기준 {min_samples}건보다 적지만"
    if n_similar == 0:
        if not has_target_stats:
            why = f"{as_of.isoformat()} 이전 기준일의 {target} 지역 지표가 없어"
        elif n_candidates == 0:
            why = "비교 가능한 공고가 있는 다른 지역이 없어"
        else:
            why = f"{as_of.isoformat()} 이전 지역 지표로 {target}과(와) 견줄 수 있는 지역이 없어"
        return [f"{short}, {why} 유사 지역으로 넓히지 못했습니다."]
    if n_similar < max_expansion_regions:
        return [
            f"유사 지역을 최대 {max_expansion_regions}곳까지 찾았지만, 비교 가능한 공고와 "
            f"기준일 이전 지표가 모두 있는 지역은 {n_similar}곳뿐입니다."
        ]
    return []


def _expansion_reason(
    target: str, n_target: int, min_samples: int, as_of: date, similar: Sequence[SimilarRegion]
) -> str:
    used = [ind for ind in INDICATORS if any(ind in s.indicators for s in similar)]
    labels = "·".join(INDICATOR_LABELS[i] for i in used)
    picked = ", ".join(f"{s.region}(거리 {s.distance:.2f})" for s in similar)
    return (
        f"{target}의 비교 가능 공고가 {n_target}건으로 기준 {min_samples}건보다 적어, "
        f"{as_of.isoformat()} 이전 기준일의 지역 지표({labels})를 z-점수로 표준화한 "
        f"거리가 가까운 지역을 추가함: {picked}"
    )


def compare_competition(
    conditions: QueryConditions,
    records: Iterable[CompetitionRecord],
    region_stats: Iterable[RegionStats],
    *,
    as_of: date,
    min_samples: int = 3,
    max_expansion_regions: int = 3,
    mapper: SupplyTypeMapper | None = None,
    aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
) -> CompetitionResult:
    """질문 조건으로 경쟁률을 비교한다. (요약 → 비교 두 단계를 묶은 진입점)"""
    mapper = mapper or SupplyTypeMapper()
    supply_types = resolve_supply_types(conditions.supply_types, mapper)
    summaries = summarize_notices(
        records,
        supply_types=supply_types,
        mapper=mapper,
        as_of=as_of,
        aggregation_unit=aggregation_unit,
        period_from=conditions.period_from,
        period_to=conditions.period_to,
    )
    return compare_notice_summaries(
        summaries,
        region_stats,
        target_region=conditions.region,
        as_of=as_of,
        aggregation_unit=aggregation_unit,
        min_samples=min_samples,
        max_expansion_regions=max_expansion_regions,
    )
