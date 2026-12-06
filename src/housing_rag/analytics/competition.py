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
- **일반공급과 특별공급은 한 분모로 합치지 않는다** (사용자 결정 a안, supply_types 모듈 설명).
  청약홈 API의 일반공급 공급세대수에는 특별공급 미달로 넘어온 잔여 세대 전환분이 들어 있어서,
  특별공급 배정과 더하면 전환분이 두 번 잡힌다(2022000696: 공고문 190세대인데 섞어 더하면 238).
  그래서 비교는 공급 계열(일반공급·특별공급)마다 따로 한다 (plan_scopes → compare_scopes).
  - 공급 유형 조건이 없으면: 일반공급 1순위 하나, 특별공급 합계(특별공급 유형끼리만), 특별공급
    유형별. 잔여 물량 유형(일반공급 2순위)은 빠진다. 2순위는 1순위에서 남은 세대라 함께 더하면
    분모가 두 번 잡힌다.
  - 요청한 유형이 두 계열에 걸치면 계열마다 따로 계산하고 참고(notes)에 그렇게 적는다.
  - 계열 이름으로 물으면 계열 범위로 받는다: '일반공급' → 일반공급 1순위, '특별공급' →
    특별공급 합계 + 유형별 (plan_scopes).
  - 공고 요약(summarize_notices, competition_sql.build_query_params)은 한 계열의 유형 집합만
    받는다. 빈 집합이나 계열이 섞인 집합은 ValueError — 섞인 분모를 만들 길을 막는다.
  - 결과(GroupedCompetitionResult)의 최상위 값은 첫 비교 범위(일반공급 1순위가 있으면 그것)의
    값이고, 모든 범위의 결과는 groups에 있다. domain.CompetitionResult의 하위 클래스라 기존
    도구 인터페이스(CompetitionTool.compare)와 카드는 그대로 쓴다. 다른 범위의 수치는 카드가
    groups를 그리기 전까지 참고 문장으로도 싣는다.
- 기간 판단은 **공고 단위**다. 공고일 = 그 공고 모든 행의 가장 이른 notice_date.
  기준일(as_of) 이전 공고만 쓴다(미래 정보 누설 방지).

지역 비교 (QueryConditions.compare_regions, 예: '세종이랑 대전 신혼부부 특공 경쟁률 비교')
- 서로 다른 지역(경쟁률 지역 키 = 시도)이 2곳 이상이면 지역마다 단일 지역 경로로 따로 계산한다
  (compute_region_scopes → combine_region_groups). 이름으로 콕 집은 지역이므로 **유사 지역으로
  넓히지 않는다**. 표본이 min_samples보다 적으면 '표본이 적다' 참고만 붙인다(below_min_samples).
- 결과는 GroupedCompetitionResult 하나: groups = (범위 × 지역), 각 그룹의 scope.region이 그 지역.
  범위 이름(label)은 공급 유형 범위 이름 그대로라 지역마다 되풀이된다. 대표 = 첫 범위의 첫 지역.
- 계열 분리·집계 단위 제외·접수 없음 제외 규칙은 범위마다 그대로다. 지역 수 상한은
  DEFAULT_MAX_COMPARE_REGIONS(4)이고 넘는 지역은 참고에 밝힌다.

조회 기간 (사용자 결정 2026-12-05)
- 질문에 기간이 없으면 최근 ``lookback_years``년(기본 3년, 환경 변수 COMPETITION_LOOKBACK_YEARS)
  공고만 비교한다: 시작 = (기준일 연도 - N)년 기준일 달 1일. 질문의 '최근 N년'과 같은 계산
  (lookback_start). 적재 데이터는 2022년~(5년치)라 표본은 넉넉하지만, 청약 제도가 해마다
  바뀌어 오래된 공고(예: 2022년 세종 일반공급 1순위)가 최근 값을 덮지 않게 한다.
- 질문에 기간이 있으면 그 기간을 쓴다(한쪽 끝만 있어도 기본값을 섞지 않는다). '전체 기간'은
  period_from = WHOLE_HISTORY(date.min)로 표시하고 기간 제한 없이 비교한다 (resolve_window).
- 조회 기간 안의 표본이 기준보다 적으면 **유사 지역 확장이 먼저**다. 그래도 적으면 기간을
  몰래 넓히지 않고 그렇다고 적는다(서비스가 카드 참고에 한 번).
- 범위마다 실제 비교한 공고의 공고일 최소·최대(period_start·period_end)를 결과에 싣는다
  (ScopeResult). 비교 공고가 2개 연도 넘게 걸치면(끝 연도 - 시작 연도 ≥ 2) 제도 변화 안내
  (ERA_NOTE)를 카드 참고에 한 번 싣는다.

유사 지역 (지표 거리)
- 지표는 공표 지연을 감안해 ref_date + publication_lag_days(기본 45일) < 기준일인 값만 쓴다.
  KOSIS 월간 지표는 다음 달 중순 이후 공표되므로 '기준일 전날까지 공표된 값'에 가깝게 맞춘다.
- 인구·세대 = 쓸 수 있는 가장 최근 달 값. 순이동 = 쓸 수 있는 가장 최근 달까지 **12개월 합**
  (한 달 값은 변동이 커서). 12개월이 모두 있어야 하고, 하나라도 비면 그 지역의 순이동은 없음.
  region_stats에는 KOSIS 원값(그 달 순이동)을 그대로 두고 합은 여기서(latest_stats_before) 낸다.
- 거리가 similar_region_max_distance(기본 1.5, z-점수 RMS 단위)보다 먼 지역은 쓰지 않는다.
  넓힐 지역이 없으면 가장 가까운 후보와 그 거리를 참고에 적는다.
- 유사 지역으로 넓힌 범위라도 요청 지역에 비교 가능 공고가 1건 이상 있으면, 요청 지역만의 값을
  따로 싣는다(ScopeResult.requested_region_result → combine_groups가 '<범위> · <지역>만' 범위로
  넓힌 범위 바로 뒤에 둔다). "세종만 4.00대 1(공고 1건, 표본 적음), 유사 지역 포함 1.16대 1
  (10건)"처럼 둘 다 말할 수 있게 한다. 같은 범위(같은 공급 유형 집합)의 부분 집합이라 계열·
  집계 단위·제외 규칙은 넓힌 범위와 같다. 표본 기준보다 적다는 참고(REGION_ONLY_NOTE)를 붙인다.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Literal

from housing_rag.domain import (
    CompetitionRecord,
    CompetitionResult,
    Exclusion,
    NoticeCounts,
    QueryConditions,
    RegionStats,  # 지역 지표 타입은 domain 소유. 기존 호출부를 위해 여기서도 import 가능
)
from housing_rag.regions import competition_region
from housing_rag.supply_types import (
    SupplyTypeMapper,
    normalize_name,
    resolve_canonical_names,
    unknown_supply_type_message,
)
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

# 조회 기간·유사 지역 기본값 (환경 변수로 바꾼다: analytics.tools.CompetitionSettings)
DEFAULT_LOOKBACK_YEARS = 3
# 실데이터로 정했다 (region_stats, 기준일 2026-12-05·공표 지연 45일 → 2026-09 지표, 광주·전남
# 2026-06; 인구·세대·순이동 12개월 합 z-점수 RMS). 17개 시도 쌍 136개: 최소 0.03, 10% 0.20,
# 25% 0.33, 중앙값 0.56, 75% 1.08, 90% 3.09, 최대 3.67. 분포가 둘로 갈린다: 서울·경기를 뺀
# 15개 시도끼리는 모두 1.23 이하이고, 서울·경기가 낀 쌍은 모두 1.87 이상이다(사이에 값 없음).
# 1.0 → 서울·경기는 어디로도 넓히지 않고(세종→경기 3.67·서울 2.60 같은 확장 차단),
# 나머지 시도는 이웃이 8곳(인천, 순이동 +2.1만 명으로 튐) ~ 14곳 남는다. 1.0~1.23 사이
# 6쌍은 모두 인천이 낀 쌍이다.
# 1.5 = 두 무리 사이 빈 구간(1.23~1.87)의 가운데 (2026-12-05 사용자 결정). 서울·경기는 어디로도
# 넓히지 않고, 나머지 15개 시도끼리는 모두 이웃이 된다(1.0이면 인천이 낀 6쌍이 잘렸다).
DEFAULT_SIMILAR_REGION_MAX_DISTANCE = 1.5
DEFAULT_PUBLICATION_LAG_DAYS = 45
NET_MIGRATION_MONTHS = 12  # 순이동은 이 개월 수의 합 (한 달 값은 변동이 커서)

# 질문이 '전체 기간'을 뜻할 때 period_from에 넣는 표시 (기간 제한 없음, 기본 조회 기간도 안 씀)
WHOLE_HISTORY = date.min
ERA_NOTE = "청약 제도는 해마다 바뀌어 기간이 길수록 다른 기준의 공고가 섞입니다."
# '기간을 넓히지 않았다' 안내의 공통 문장 (참고 문장마다 한 번, 테스트가 이 문장으로 찾는다)
PERIOD_NOT_WIDENED_HINT = "기간은 자동으로 넓히지 않았습니다."
# 기간을 바꾸는 방법. 질문(카드·답변)용은 자연어 예시, MCP용은 도구 인자 이름.
# 카드의 조회 기간 표시(agent.cards.competition_window_label)와 이 모듈의 참고 문장이 같은
# 예시를 쓴다. 예시는 모두 질문 추출기(agent.conditions.find_period)가 알아듣는 표현이다.
PERIOD_EXAMPLES = "'최근 1년'·'2024년 이후'·'전체 기간'"
PERIOD_CHANGE_HINT = f"{PERIOD_EXAMPLES}처럼 물으면 기간을 바꿀 수 있습니다."
PERIOD_CHANGE_HINT_MCP = (
    "기간을 바꾸려면 period_from·period_to(YYYY-MM-DD)를 주거나 whole_period=true로 다시 "
    "호출하세요."
)

WindowSource = Literal["default", "question", "all"]

# 일부 유형만 물었을 때의 계열 합계 범위 이름 꼬리 ('특별공급 합계(요청 유형)')
REQUESTED_TOTAL_MARK = "(요청 유형)"

# 유사 지역으로 넓힌 범위의 '요청 지역만' 값 (범위 이름: '<범위> · <지역>만')
REGION_ONLY_SEPARATOR = " · "
REGION_ONLY_SUFFIX = "만"
_REGION_ONLY_LABEL = re.compile(
    rf"^(?P<base>.+){re.escape(REGION_ONLY_SEPARATOR)}(?P<region>[가-힣 ]+){REGION_ONLY_SUFFIX}$"
)


def region_only_label(base: str, region: str) -> str:
    """'신생아 특별공급' + '세종' → '신생아 특별공급 · 세종만'."""
    return f"{base}{REGION_ONLY_SEPARATOR}{region}{REGION_ONLY_SUFFIX}"


def split_region_only_label(label: str | None) -> tuple[str, str] | None:
    """region_only_label의 역. 요청 지역만의 범위 이름이면 (기본 범위 이름, 지역), 아니면 None."""
    if not label:
        return None
    m = _REGION_ONLY_LABEL.match(label)
    return (m.group("base"), m.group("region")) if m else None


def region_only_note(region: str, n: int, min_samples: int) -> str:
    """요청 지역만의 값에 붙이는 참고 (표본이 기준보다 적다)."""
    return (
        f"{region}만 계산한 값입니다. 비교 가능 공고가 {n}건으로 기준 {min_samples}건보다 "
        "적어 표본이 적습니다(참고용)."
    )


def lookback_start(as_of: date, years: int) -> date:
    """'최근 N년'의 시작일: (기준일 연도 - N)년 기준일 달 1일. 질문 추출기와 같은 계산."""
    return date(as_of.year - years, as_of.month, 1)


def _dot(d: date) -> str:
    return f"{d.year:04d}.{d.month:02d}.{d.day:02d}"


@dataclass(frozen=True)
class ComparisonWindow:
    """경쟁률 비교에 실제로 건 공고일 조건 (양 끝 포함, None = 열림).

    source: 'default' = 질문에 기간이 없어 기본 최근 N년, 'question' = 질문의 기간,
    'all' = 기간 제한 없음('전체 기간' 또는 기본 조회 기간을 끈 설정).
    공고일은 따로 기준일(as_of) 이전이어야 한다.
    """

    start: date | None
    end: date | None
    source: WindowSource
    lookback_years: int | None = None

    def label(self) -> str:
        """화면 표시. 예: '최근 3년(2023.12.01 이후 공고, 기본값)', '2025.01.01 ~ 2025.12.31'."""
        if self.source == "all" and self.start is None and self.end is None:
            return "전체 기간"
        if self.start is not None and self.end is not None:
            span = f"{_dot(self.start)} ~ {_dot(self.end)}"
        elif self.start is not None:
            span = f"{_dot(self.start)} 이후 공고"
        elif self.end is not None:
            span = f"{_dot(self.end)}까지 공고"
        else:
            span = "전체 기간"
        if self.source == "default" and self.lookback_years:
            return f"최근 {self.lookback_years}년({span}, 기본값)"
        return span


def resolve_window(
    period_from: date | None,
    period_to: date | None,
    *,
    as_of: date,
    lookback_years: int | None,
) -> ComparisonWindow:
    """질문의 기간 → 실제 조회 기간.

    - period_from이 WHOLE_HISTORY면 시작 제한 없음('전체 기간'). 끝(period_to)은 그대로.
    - 질문에 기간(어느 한쪽 끝이라도)이 있으면 그대로 쓴다. 기본값과 섞지 않는다
      ('2023년까지'에 최근 3년을 겹치면 거의 빈 기간이 된다).
    - 둘 다 없으면 최근 lookback_years년. lookback_years가 None이거나 0 이하면 제한 없음.
    """
    if period_from == WHOLE_HISTORY:
        return ComparisonWindow(None, period_to, "all")
    if period_from is not None or period_to is not None:
        return ComparisonWindow(period_from, period_to, "question")
    if not lookback_years or lookback_years <= 0:
        return ComparisonWindow(None, None, "all")
    return ComparisonWindow(
        lookback_start(as_of, lookback_years), None, "default", lookback_years=lookback_years
    )


def month_span(start: date | None, end: date | None) -> str | None:
    """'2023.12 ~ 2026.10'. 같은 달이면 '2026.10'. 끝 하나라도 없으면 None."""
    if start is None or end is None:
        return None
    if (start.year, start.month) == (end.year, end.month):
        return f"{start:%Y.%m}"
    return f"{start:%Y.%m} ~ {end:%Y.%m}"


def compared_period_label(start: date | None, end: date | None, notices: int) -> str | None:
    """'비교 기간: 2023.12 ~ 2026.10 (공고 N건)'. 한 달이면 '비교 기간: 2026.10 (공고 N건)'.
    비교 공고가 없으면 None."""
    if start is None or end is None or notices <= 0:
        return None
    return f"비교 기간: {month_span(start, end)} (공고 {notices}건)"


def spans_eras(start: date | None, end: date | None) -> bool:
    """비교 공고가 2개 연도 넘게 걸치는가 (끝 연도 - 시작 연도 ≥ 2). 예: 2023.12 ~ 2025.01."""
    return start is not None and end is not None and end.year - start.year >= 2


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
    이 집합은 공급 계열이 섞일 수 있다. 경쟁률을 낼 때는 plan_scopes로 계열별 범위를 만든다.
    """
    return frozenset(resolve_canonical_names(names, mapper)) or mapper.default_targets()


def require_single_family(supply_types: Iterable[str], mapper: SupplyTypeMapper) -> frozenset[str]:
    """한 공급 계열의 표준명 집합이면 그대로(frozenset), 아니면 ValueError.

    공고 요약(파이썬·SQL)의 입력 검사. 빈 집합(= 예전의 '기본 대상', 두 계열)과 계열이 섞인
    집합은 일반공급과 특별공급을 한 분모로 더하게 되므로 받지 않는다. 표준명이 아닌 이름도
    ValueError (mapper.split_by_family).
    """
    targets = frozenset(supply_types)
    if not targets:
        raise ValueError("공급 유형 집합이 비어 있음: plan_scopes의 계열별 범위로 나눠 부를 것")
    families = mapper.split_by_family(targets)
    if len(families) > 1:
        raise ValueError(
            "공급 계열이 섞인 집합: "
            + " + ".join(f for f, _ in families)
            + " (일반공급과 특별공급은 한 분모로 합치지 않음)"
        )
    return targets


GENERAL_FAMILY = "일반공급"
TRANSFER_NOTE = (
    "일반공급 1순위 공급 세대수는 청약홈 집계 값이라 특별공급에서 남아 넘어온 잔여 세대"
    " 전환분이 포함될 수 있습니다(잔여 세대 전환분 포함). 그래서 공고문의 최초 일반공급"
    " 세대수보다 클 수 있고, 특별공급과 한 분모로 합치지 않습니다."
)


@dataclass(frozen=True)
class CompetitionScope:
    """경쟁률을 한 분모로 계산하는 범위. 한 범위의 유형은 모두 같은 공급 계열이다."""

    label: str  # 표시 이름. 예: '일반공급 1순위', '특별공급 합계', '신혼부부 특별공급'
    family: str  # 공급 계열. 예: '일반공급', '특별공급'
    supply_types: tuple[str, ...]  # 더하는 표준명 (별칭표 순서)
    family_total: bool = False  # 같은 계열 여러 유형의 합계 범위인가
    # 유사 지역으로 넓힌 범위의 '요청 지역만' 값이면 그 지역 (label: '<범위> · <지역>만')
    region_only: str | None = None
    # 지역 비교(QueryConditions.compare_regions)에서 이 범위를 계산한 지역(시도 키). label은 공급
    # 유형 범위 이름 그대로라서 지역마다 같은 label이 되풀이된다: 지역은 이 필드로 구별한다.
    # 지역 비교가 아니면 None.
    region: str | None = None

    @property
    def supply_type_set(self) -> frozenset[str]:
        return frozenset(self.supply_types)


@dataclass(frozen=True)
class ScopeResult(CompetitionResult):
    """비교 범위 하나의 결과 + 실제 비교한 공고의 공고일 최소·최대 (비교 공고가 없으면 None).

    requested_region_result: 유사 지역으로 넓혔고 요청 지역에 비교 가능 공고가 1건 이상이면
    요청 지역만의 결과(같은 공급 유형 집합, 지역 하나, 확장 없음). 그 밖에는 None.
    """

    period_start: date | None = None
    period_end: date | None = None
    requested_region_result: ScopeResult | None = None
    # 지역 비교에서 비교 가능 공고가 1건 이상이지만 표본 기준(min_samples)보다 적은 범위인가.
    # 이름으로 콕 집어 비교한 지역이라 유사 지역으로 넓히지 않고 '표본이 적다'고만 밝힌다.
    below_min_samples: bool = False


def result_period(result: CompetitionResult) -> tuple[date | None, date | None]:
    """결과의 (period_start, period_end). 기간을 모르는 결과(domain.CompetitionResult)면 None."""
    return getattr(result, "period_start", None), getattr(result, "period_end", None)


@dataclass(frozen=True)
class CompetitionGroup:
    """한 비교 범위의 결과."""

    scope: CompetitionScope
    result: CompetitionResult

    @property
    def label(self) -> str:
        return self.scope.label

    @property
    def period_start(self) -> date | None:
        """이 범위에서 실제 비교한 공고 중 가장 이른 공고일."""
        return result_period(self.result)[0]

    @property
    def period_end(self) -> date | None:
        """이 범위에서 실제 비교한 공고 중 가장 늦은 공고일."""
        return result_period(self.result)[1]


@dataclass(frozen=True)
class GroupedCompetitionResult(ScopeResult):
    """계열별 경쟁률. 최상위 값은 groups[0](대표 범위)의 결과와 같고, notes만 다르다.

    groups: 대표 범위를 포함한 모든 비교 범위의 결과 (표시 순서). 범위마다 지역 확장·제외
    사유·표본·비교 기간이 따로다. 일반공급과 특별공급을 더한 범위는 없다.
    period_start·period_end: 대표 범위의 비교 기간. window: 실제로 건 조회 기간(서비스가
    채운다. 순수 함수 경로에서는 None).
    """

    groups: tuple[CompetitionGroup, ...] = field(default=())
    window: ComparisonWindow | None = None
    # 지역 비교면 비교한 지역들(시도 키, 질문 순서). 그때 groups는 (범위 × 지역) 순서이고 각
    # 그룹의 scope.region이 그 지역이다. 지역 비교가 아니면 빈 튜플.
    compare_regions: tuple[str, ...] = ()


def _resolve_scope_names(
    names: Iterable[str], mapper: SupplyTypeMapper
) -> tuple[tuple[str, ...], frozenset[str]]:
    """(요청 표준명들(처음 나온 순서, 중복 제거), 상위 구분 표기로 통째 요청한 계열들).

    별칭표에 있는 이름은 그 표준명. 상위 구분 표기('일반공급', '특별공급', '특별공급 계',
    '특별공급 합계')는 그 표기가 묶는 유형 중 잔여 물량이 아닌 것으로 펼친다
    ('일반공급' → 일반공급 1순위만. 2순위는 1순위 잔여 물량이라 넣지 않는다).
    합계 표기('합계', '계', '소계')와 별칭표에 없는 이름은 UnknownSupplyTypeError.
    """
    resolved: list[str] = []
    whole: set[str] = set()
    unknown: list[str] = []
    for name in names:
        canonical = mapper.canonical(name)
        if canonical is not None:
            expanded: tuple[str, ...] = (canonical,)
        else:
            members = mapper.umbrella_members(name)
            if members is None:
                unknown.append(name)
                continue
            expanded = tuple(
                m
                for _, ms in mapper.split_by_family(members)
                for m in ms
                if not mapper.is_residual(m)
            )
            whole.update(mapper.family(m) for m in expanded)
        resolved.extend(m for m in expanded if m not in resolved)
    if unknown:
        raise UnknownSupplyTypeError(unknown_supply_type_message(unknown))
    return tuple(resolved), frozenset(whole)


def plan_scopes(names: Iterable[str], mapper: SupplyTypeMapper) -> tuple[CompetitionScope, ...]:
    """질문 조건의 공급 유형 → 계열별 비교 범위 (표시 순서). 모르는 이름은 UnknownSupplyTypeError.

    - 조건이 비면 기본 대상(잔여 물량 유형 제외)으로 범위를 만든다.
    - 상위 구분 표기는 계열 범위로 펼친다: '일반공급' → 일반공급 1순위,
      '특별공급'('특별공급 계', '특별공급 합계') → 특별공급 합계 + 특별공급 유형별.
      2순위는 넣지 않는다. 합계 표기('합계' 등)는 되묻는다.
    - 계열마다: 잔여 물량이 아닌 유형이 2개 이상이면 그 합계 범위를 먼저, 그다음 유형마다
      한 범위. 합계 범위 이름은 계열 전체면 '<계열> 합계', 일부 유형만 물었으면
      '<계열> 합계(요청 유형)'. 잔여 물량 유형(2순위)은 자기 범위만 가진다(합계에 넣지 않는다).
    """
    requested, whole_families = _resolve_scope_names(names, mapper)
    targets = requested or tuple(mapper.default_targets())
    scopes: list[CompetitionScope] = []
    for family, members in mapper.split_by_family(targets):
        summable = tuple(m for m in members if not mapper.is_residual(m))
        if len(summable) > 1:
            whole = not requested or family in whole_families
            label = f"{family} 합계" if whole else f"{family} 합계{REQUESTED_TOTAL_MARK}"
            scopes.append(CompetitionScope(label, family, summable, family_total=True))
        scopes.extend(CompetitionScope(m, family, (m,)) for m in members)
    return tuple(scopes)


def _is_empty(result: CompetitionResult) -> bool:
    return not result.included_notice_ids and not result.exclusions


def group_extras(result: CompetitionResult, primary: CompetitionResult) -> list[str]:
    """범위 하나의 지역 확장 이유·참고 중 대표 범위와 **다른 것만** (카드에 한 번만 보이게).

    대표 범위의 확장 이유는 카드 최상위(expansion_reason)에, 대표의 참고(확장 못 한 이유 등)는
    카드 참고(notes)에 이미 있다. 범위마다 같은 문장을 되풀이하지 않고, 범위만의 이유(그 범위만
    다른 지역으로 넓혔거나 넓히지 못한 경우)만 남긴다.
    """
    extras: list[str] = []
    if result.expansion_reason and result.expansion_reason != primary.expansion_reason:
        extras.append(f"지역 확장 이유: {result.expansion_reason}")
    extras.extend(n for n in result.notes if n not in primary.notes)
    return extras


def _group_line(group: CompetitionGroup, primary: CompetitionResult) -> str:
    """대표가 아닌 범위 한 줄. 대표와 다른 지역·확장 사유·참고만 붙인다(group_extras).

    지역 비교 범위(scope.region)는 대표와 같은 지역이어도 지역을 밝힌다(같은 이름의 범위가
    지역마다 있다)."""
    r = group.result
    where = ""
    if group.scope.region is not None:
        where = f" (지역: {group.scope.region})"
    elif r.regions != primary.regions and r.regions:
        where = f" (지역: {', '.join(r.regions)})"
    if r.aggregate_ratio is None:
        excluded = f", 제외 {len(r.exclusions)}건" if r.exclusions else ""
        line = f"{group.label}{where}: 비교 가능한 공고 없음{excluded}"
    else:
        line = (
            f"{group.label}{where}: 공고 {r.sample_size}건, 공급 {r.total_supply}세대, "
            f"접수 {r.total_applicants}건, 경쟁률 {r.aggregate_ratio:.2f}"
        )
    extras = group_extras(r, primary)
    return f"{line} ({' / '.join(extras)})" if extras else line


def combine_groups(
    computed: Sequence[tuple[CompetitionScope, CompetitionResult]],
) -> GroupedCompetitionResult:
    """범위별 결과를 하나로 묶는다. computed는 plan_scopes 순서, 비어 있으면 안 된다.

    - 공고가 하나도 없는 범위(포함·제외 모두 없음)는 뺀다. 단, 모두 비면 첫 범위 하나만
      남긴다(합계 범위여도 그대로. 예: 두 특별공급 유형을 물었는데 공고가 없으면
      '특별공급 합계(요청 유형): 비교 가능한 공고 없음').
    - 한 계열에 유형 범위가 하나만 남으면 그 계열 합계 범위는 그 유형과 같으므로 뺀다.
      이 규칙으로 아무 범위도 남지 않으면 빼기 전 목록을 쓴다(빈 결과를 내지 않는다).
    - 대표 = 남은 첫 범위. 최상위 값은 대표 결과 그대로, notes에는 대표의 참고 + 계열 분리
      안내 + 다른 범위 수치 + 일반공급 전환분 안내를 싣는다.
    """
    if not computed:
        raise ValueError("비교 범위가 없음")
    indices = _kept_scope_indices(
        [sc for sc, _ in computed], [i for i, (_, r) in enumerate(computed) if not _is_empty(r)]
    )
    groups = tuple(_with_region_only_groups([computed[i] for i in indices]))
    primary = groups[0]

    notes = list(primary.result.notes)
    # 요청 지역만의 범위는 넓힌 범위의 부분 값이라 '유형별 값' 안내·범위 줄에 넣지 않는다
    # (카드·MCP는 groups로 그 값을 보여 준다).
    main = [g for g in groups if g.scope.region_only is None]
    families = list(dict.fromkeys(g.scope.family for g in main))
    if len(main) > 1:
        if len(families) > 1:
            notes.append(
                f"{'과 '.join(families)}은 한 분모로 합치지 않고 계열마다 따로 계산했습니다. "
                f"위 경쟁률은 '{primary.label}' 값입니다."
            )
        else:
            notes.append(f"위 경쟁률은 '{primary.label}' 값이고, 유형별 값은 아래와 같습니다.")
        notes.extend(_group_line(g, primary.result) for g in main[1:])
    notes.extend(_shared_notes(groups))
    return _grouped(groups, notes, regions=primary.result.regions)


def _shared_notes(groups: Sequence[CompetitionGroup]) -> list[str]:
    """범위 전체에 한 번씩 붙는 안내: 일반공급 전환분(일반공급 비교 공고가 있으면), 제도 변화
    (비교 공고가 2개 연도 넘게 걸치면)."""
    notes: list[str] = []
    if any(g.scope.family == GENERAL_FAMILY and g.result.included_notice_ids for g in groups):
        notes.append(TRANSFER_NOTE)
    starts = [g.period_start for g in groups if g.period_start is not None]
    ends = [g.period_end for g in groups if g.period_end is not None]
    if starts and ends and spans_eras(min(starts), max(ends)):
        notes.append(ERA_NOTE)
    return notes


def _grouped(
    groups: tuple[CompetitionGroup, ...],
    notes: Sequence[str],
    *,
    regions: tuple[str, ...],
    compare_regions: tuple[str, ...] = (),
) -> GroupedCompetitionResult:
    """최상위 값 = 대표 범위(groups[0]) 값, 지역은 regions."""
    primary = groups[0]
    p = primary.result
    return GroupedCompetitionResult(
        regions=regions,
        expansion_reason=p.expansion_reason,
        included_notice_ids=p.included_notice_ids,
        total_supply=p.total_supply,
        total_applicants=p.total_applicants,
        aggregate_ratio=p.aggregate_ratio,
        per_notice_ratios=dict(p.per_notice_ratios),
        exclusions=p.exclusions,
        sample_size=p.sample_size,
        per_notice_counts=dict(p.per_notice_counts),
        as_of=p.as_of,
        notes=tuple(notes),
        period_start=primary.period_start,
        period_end=primary.period_end,
        groups=groups,
        compare_regions=compare_regions,
    )


def _kept_scope_indices(scopes: Sequence[CompetitionScope], non_empty: Sequence[int]) -> list[int]:
    """화면에 남길 범위 번호 (combine_groups 규칙). non_empty: 공고가 있는 범위 번호(순서대로).

    공고가 있는 범위만 남기고(모두 비면 첫 범위 하나), 한 계열에 유형 범위가 하나만 남으면 그
    계열 합계 범위는 그 유형과 같으므로 뺀다(그 규칙으로 다 빠지면 빼기 전 목록)."""
    if not non_empty:
        return [0]
    per_type_count: dict[str, int] = defaultdict(int)
    for i in non_empty:
        if not scopes[i].family_total:
            per_type_count[scopes[i].family] += 1
    return [
        i
        for i in non_empty
        if not (scopes[i].family_total and per_type_count[scopes[i].family] <= 1)
    ] or list(non_empty)


def _with_region_only_groups(
    kept: Sequence[tuple[CompetitionScope, CompetitionResult]],
) -> list[CompetitionGroup]:
    """범위마다 그룹을 만들고, 유사 지역으로 넓힌 범위 바로 뒤에 요청 지역만의 그룹을 둔다."""
    groups: list[CompetitionGroup] = []
    for scope, result in kept:
        groups.append(CompetitionGroup(scope, result))
        alone = getattr(result, "requested_region_result", None)
        if alone is None or not alone.regions:
            continue
        region = alone.regions[0]
        groups.append(
            CompetitionGroup(
                replace(
                    scope,
                    label=region_only_label(scope.label, region),
                    region_only=region,
                ),
                alone,
            )
        )
    return groups


def compute_scopes(
    scopes: Sequence[CompetitionScope],
    summaries_for: Callable[[CompetitionScope], Sequence[NoticeSummary]],
    region_stats: Iterable[RegionStats],
    *,
    target_region: str | None,
    as_of: date,
    aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    min_samples: int = 3,
    max_expansion_regions: int = 3,
    max_distance: float | None = DEFAULT_SIMILAR_REGION_MAX_DISTANCE,
    publication_lag_days: int = DEFAULT_PUBLICATION_LAG_DAYS,
) -> list[tuple[CompetitionScope, CompetitionResult]]:
    """범위마다 공고 요약을 받아 따로 비교한다 (combine_groups 전, 빈 범위 포함).

    교차 검증은 이 목록 전체에 한다. 화면에서 빠지는 빈 범위도 원값에는 공고가 있을 수 있다.
    """
    stats = list(region_stats)
    return [
        (
            scope,
            compare_notice_summaries(
                summaries_for(scope),
                stats,
                target_region=target_region,
                as_of=as_of,
                aggregation_unit=aggregation_unit,
                min_samples=min_samples,
                max_expansion_regions=max_expansion_regions,
                max_distance=max_distance,
                publication_lag_days=publication_lag_days,
            ),
        )
        for scope in scopes
    ]


def compare_scopes(
    scopes: Sequence[CompetitionScope],
    summaries_for: Callable[[CompetitionScope], Sequence[NoticeSummary]],
    region_stats: Iterable[RegionStats],
    *,
    target_region: str | None,
    as_of: date,
    aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    min_samples: int = 3,
    max_expansion_regions: int = 3,
    max_distance: float | None = DEFAULT_SIMILAR_REGION_MAX_DISTANCE,
    publication_lag_days: int = DEFAULT_PUBLICATION_LAG_DAYS,
) -> GroupedCompetitionResult:
    """compute_scopes + combine_groups."""
    return combine_groups(
        compute_scopes(
            scopes,
            summaries_for,
            region_stats,
            target_region=target_region,
            as_of=as_of,
            aggregation_unit=aggregation_unit,
            min_samples=min_samples,
            max_expansion_regions=max_expansion_regions,
            max_distance=max_distance,
            publication_lag_days=publication_lag_days,
        )
    )


# ---------------------------------------------------------------------------
# 지역 비교: 이름으로 고른 지역들을 지역마다 따로 (유사 지역 확장 없음)
# ---------------------------------------------------------------------------

DEFAULT_MAX_COMPARE_REGIONS = 4  # 한 번에 비교하는 지역 수 상한 (CompetitionSettings)


def compare_region_pairs(requested: Iterable[str]) -> list[tuple[str, str]]:
    """질문의 비교 지역 → (요청 이름, 경쟁률 지역 키) 목록. 질문 순서, 같은 시도는 처음 것만.

    경쟁률은 시도 단위라 '청주'·'충북'은 같은 지역이다(regions.competition_region).
    """
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for name in requested:
        key = competition_region(name)
        if key is None or key in seen:
            continue
        seen.add(key)
        pairs.append((name.strip(), key))
    return pairs


def plan_compare_regions(
    requested: Iterable[str], limit: int = DEFAULT_MAX_COMPARE_REGIONS
) -> tuple[list[tuple[str, str]], list[str]]:
    """(비교할 (요청 이름, 지역 키) 최대 limit개, 상한을 넘어 뺀 지역 키들).

    서로 다른 지역이 2곳보다 적으면 지역 비교가 아니다(부르는 쪽이 단일 지역 경로로 간다)."""
    pairs = compare_region_pairs(requested)
    return pairs[:limit], [key for _, key in pairs[limit:]]


def small_sample_note(region: str, label: str, n: int, min_samples: int) -> str:
    """지역 비교에서 표본이 기준보다 적은 범위의 참고. '유사 지역으로 넓히지 않았다'는 지역
    비교 머리 참고(combine_region_groups)가 한 번 밝히므로 되풀이하지 않는다."""
    return (
        f"{region} {label}은(는) 비교 가능 공고가 {n}건으로 기준 {min_samples}건보다 적어 "
        "표본이 적습니다(참고용)."
    )


def compute_region_scopes(
    scopes: Sequence[CompetitionScope],
    summaries_for: Callable[[CompetitionScope], Sequence[NoticeSummary]],
    regions: Sequence[str],
    *,
    as_of: date,
    aggregation_unit: str = DEFAULT_AGGREGATION_UNIT,
    min_samples: int = 3,
) -> list[tuple[str, list[tuple[CompetitionScope, CompetitionResult]]]]:
    """지역마다 모든 범위를 따로 비교한다 (combine_region_groups 전, 빈 범위 포함).

    - regions는 경쟁률 지역 키(시도), 중복 없이. 각 지역은 단일 지역 경로(compare_notice_summaries)
      그대로 계산하되 유사 지역으로 넓히지 않는다: 사용자가 이름으로 콕 집은 지역이라 다른 지역을
      섞으면 그 지역의 값이 아니게 된다.
    - 비교 가능 공고가 1건 이상이고 min_samples보다 적으면 '표본이 적다' 참고를 붙이고
      below_min_samples로 표시한다. 0건이면 그 범위는 '비교 가능한 공고 없음'이다.
    - 범위의 scope.region에 지역을 적는다. 공고 요약은 지역과 무관하므로 범위마다 한 번만 받는다.
    교차 검증은 이 목록 전체(지역 × 범위)에 한다.
    """
    cache: dict[CompetitionScope, Sequence[NoticeSummary]] = {}

    def summaries(scope: CompetitionScope) -> Sequence[NoticeSummary]:
        if scope not in cache:
            cache[scope] = summaries_for(scope)
        return cache[scope]

    out: list[tuple[str, list[tuple[CompetitionScope, CompetitionResult]]]] = []
    for region in regions:
        computed: list[tuple[CompetitionScope, CompetitionResult]] = []
        for scope in scopes:
            result = compare_notice_summaries(
                summaries(scope),
                (),
                target_region=region,
                as_of=as_of,
                aggregation_unit=aggregation_unit,
                min_samples=min_samples,
                max_expansion_regions=0,
            )
            n = result.sample_size
            if 0 < n < min_samples:
                result = replace(
                    result,
                    notes=(*result.notes, small_sample_note(region, scope.label, n, min_samples)),
                    below_min_samples=True,
                )
            computed.append((replace(scope, region=region), result))
        out.append((region, computed))
    return out


def combine_region_groups(
    per_region: Sequence[tuple[str, Sequence[tuple[CompetitionScope, CompetitionResult]]]],
) -> GroupedCompetitionResult:
    """지역별 범위 결과를 하나로 묶는다 (compute_region_scopes의 결과, 지역마다 같은 범위 목록).

    - 남길 범위는 combine_groups와 같은 규칙을 지역 전체에 건다: 어느 지역에서든 공고가 있는
      범위를 남기고, 남긴 범위는 **모든 지역**에 싣는다(공고가 없는 지역도 '비교 가능한 공고
      없음'으로 나란히 보인다). 모두 비면 첫 범위 하나.
    - groups 순서는 범위 × 지역(같은 공급 유형을 지역마다 나란히). 대표 = 첫 범위의 첫 지역.
    - 최상위 regions·compare_regions = 비교한 지역 전부. 최상위 수치는 대표 범위 값이다.
    - 일반공급과 특별공급을 한 분모로 더하지 않는 규칙, 제외 규칙은 범위마다 그대로다.
    """
    if not per_region or not per_region[0][1]:
        raise ValueError("비교 범위가 없음")
    regions = tuple(region for region, _ in per_region)
    scopes = [sc for sc, _ in per_region[0][1]]
    if any(len(computed) != len(scopes) for _, computed in per_region):
        raise ValueError("지역마다 비교 범위 목록이 다름")
    non_empty = [
        i
        for i in range(len(scopes))
        if any(not _is_empty(computed[i][1]) for _, computed in per_region)
    ]
    groups = tuple(
        CompetitionGroup(*computed[i])
        for i in _kept_scope_indices(scopes, non_empty)
        for _, computed in per_region
    )
    primary = groups[0]
    notes = [
        f"{'·'.join(regions)}을(를) 지역마다 따로 계산했습니다. 이름으로 비교한 지역이라 유사 "
        f"지역으로 넓히지 않았습니다. 위 경쟁률은 '{primary.scope.region} {primary.label}' "
        "값입니다.",
        *primary.result.notes,
    ]
    families = list(dict.fromkeys(g.scope.family for g in groups))
    if len(families) > 1:
        notes.append(f"{'과 '.join(families)}은 한 분모로 합치지 않고 계열마다 따로 계산했습니다.")
    notes.extend(_group_line(g, primary.result) for g in groups[1:])
    notes.extend(_shared_notes(groups))
    return _grouped(groups, notes, regions=regions, compare_regions=regions)


def region_compare_window_note(
    groups: Sequence[CompetitionGroup], window: ComparisonWindow, *, min_samples: int
) -> str | None:
    """지역 비교에서 표본이 기준보다 적은 범위가 있을 때 '기간을 넓히지 않았다' 안내 한 줄.
    없으면 None. 유사 지역으로 넓히지 않은 것은 머리 참고가 밝힌다(combine_region_groups)."""
    short = [g for g in groups if g.result.sample_size < min_samples]
    if not short:
        return None
    names = "·".join(f"'{g.scope.region} {g.label}'" for g in short)
    return (
        f"조회 기간 {window.label()} 안에서 {names}은(는) 비교 가능 공고가 기준 {min_samples}건"
        f"보다 적습니다. {PERIOD_NOT_WIDENED_HINT} {PERIOD_CHANGE_HINT}"
    )


def compare_region_note(skipped: Sequence[str], limit: int) -> str:
    """비교 지역이 상한보다 많아 뒤 지역을 뺐다는 참고."""
    return (
        f"지역은 한 번에 최대 {limit}곳까지 비교합니다. 비교하지 않은 지역: {', '.join(skipped)}."
    )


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
    """접수 실적 행을 공고 단위로 묶는다. supply_types는 한 공급 계열의 표준명 집합이다.

    - 빈 집합이나 계열이 섞인 집합(일반공급 + 특별공급)은 ValueError (require_single_family).
      예전처럼 '비면 기본 대상'으로 두면 두 계열이 한 분모로 더해진다. 조건 없는 질문은
      plan_scopes가 계열별 범위로 나눈 뒤 범위마다 부른다.

    - 기간 필터는 공고 단위: 공고일(모든 행의 가장 이른 notice_date)로 판단한다.
      한 공고의 행이 기준일 양쪽에 걸쳐 있어도 일부 행만 더해지는 일이 없다.
    - 비교 대상 행도, 매핑 불가 행도 없는 공고는 결과에 넣지 않는다(관심 밖 공고).
    """
    targets = require_single_family(supply_types, mapper)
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
# 유사 지역: 기준일 전에 공표된 지표의 z-점수 거리
# ---------------------------------------------------------------------------


def is_published(ref_date: date, as_of: date, publication_lag_days: int) -> bool:
    """기준일(as_of)에 이미 공표된 지표인가: ref_date + 공표 지연 < as_of.

    KOSIS 월간 지표(기준일 = 그 달 말일)는 다음 달 중순 이후에 나온다. 지연을 0으로 두면
    11월 지표를 12월 1일에 쓴 것처럼 되어, 그날 실제로 알 수 없던 값으로 지역을 고르게 된다.
    """
    return ref_date + timedelta(days=publication_lag_days) < as_of


def _month_index(d: date) -> int:
    return d.year * 12 + d.month - 1


def trailing_sum(
    monthly: dict[int, tuple[date, float]], months: int = NET_MIGRATION_MONTHS
) -> tuple[date, float] | None:
    """월별 값(월 번호 → (기준일, 값))에서 가장 최근 달까지 months개월 합. 한 달이라도 비면 None.

    돌려주는 기준일은 마지막 달의 기준일이다.
    """
    if not monthly:
        return None
    last = max(monthly)
    window = [monthly.get(m) for m in range(last - months + 1, last + 1)]
    if any(v is None for v in window):
        return None
    return monthly[last][0], sum(v for _, v in window if v is not None)


def latest_stats_before(
    stats: Iterable[RegionStats],
    as_of: date,
    *,
    publication_lag_days: int = DEFAULT_PUBLICATION_LAG_DAYS,
    net_migration_months: int = NET_MIGRATION_MONTHS,
) -> dict[str, RegionStats]:
    """지역별로 기준일에 공표된 지표(is_published)를 **지표마다** 모은다.

    - 인구·세대·통근 접근성: 지표마다 쓸 수 있는 가장 최근 값. 지표마다 마지막 기준일이 다를
      수 있다(예: 인구는 11월, 순이동은 10월까지 공표). (지역, 기준일)마다 한 행인 원자료에서
      가장 최근 행 하나만 고르면 그 행에 없는 지표가 통째로 빠지므로 지표별로 고른다.
    - 순이동: region_stats 한 행은 **그 달** 순이동(KOSIS 원값)이다. 쓸 수 있는 가장 최근 달까지
      net_migration_months개월(기본 12) 합을 지표로 쓴다. 한 달이라도 비면 그 지역의 순이동은
      없음(None) — 일부 달만 더한 값은 다른 지역과 견줄 수 없다.
    - 결과의 ref_date는 쓴 값들 중 가장 최근 기준일이다. 같은 지표·같은 기준일 값이 둘이면 나중 행.
    """
    best: dict[str, dict[str, tuple[date, float]]] = defaultdict(dict)
    migration: dict[str, dict[int, tuple[date, float]]] = defaultdict(dict)
    latest_ref: dict[str, date] = {}
    for s in stats:
        if not is_published(s.ref_date, as_of, publication_lag_days):
            continue
        if s.region not in latest_ref or s.ref_date > latest_ref[s.region]:
            latest_ref[s.region] = s.ref_date
        for ind in INDICATORS:
            value = getattr(s, ind)
            if value is None:
                continue
            if ind == "net_migration":
                migration[s.region][_month_index(s.ref_date)] = (s.ref_date, value)
                continue
            cur = best[s.region].get(ind)
            if cur is None or s.ref_date >= cur[0]:
                best[s.region][ind] = (s.ref_date, value)
    for region, monthly in migration.items():
        summed = trailing_sum(monthly, net_migration_months)
        if summed is not None:
            best[region]["net_migration"] = summed
    merged: dict[str, RegionStats] = {}
    for region, ref in latest_ref.items():
        values = best.get(region, {})
        used = [d for d, _ in values.values()]
        merged[region] = RegionStats(
            region=region,
            ref_date=max(used) if used else ref,
            **{ind: v for ind, (_, v) in values.items()},
        )
    return merged


def rank_similar_regions(
    target_region: str,
    stats: Iterable[RegionStats],
    *,
    as_of: date,
    candidates: Iterable[str],
    publication_lag_days: int = DEFAULT_PUBLICATION_LAG_DAYS,
) -> list[SimilarRegion]:
    """후보 지역을 대상 지역과의 표준화 거리 순으로 정렬한다 (거리 상한은 부르는 쪽이 건다).

    - 지표: latest_stats_before (공표 지연 반영, 순이동은 12개월 합).
    - 표준화 모집단: 기준일에 지표가 있는 **모든 지역** (후보만 쓰면 2~3개 값으로
      표준화하게 되어, 값이 2개면 z가 항상 ±1이 되는 식으로 거리가 왜곡된다).
    - 사용 지표: 대상 지역에 값이 있고 모집단 표준편차가 0이 아닌 지표.
    - 후보는 사용 지표를 **모두** 가져야 한다. 일부 지표만 있는 지역은 그 지표만으로 거리가
      작게 나와 유리해지므로 후보에서 뺀다(결측을 유리하게 취급하지 않음).
    - 거리: 사용 지표들에서 (z_후보 - z_대상)^2 평균의 제곱근(RMS).
    """
    latest = latest_stats_before(stats, as_of, publication_lag_days=publication_lag_days)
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
    max_distance: float | None = DEFAULT_SIMILAR_REGION_MAX_DISTANCE,
    publication_lag_days: int = DEFAULT_PUBLICATION_LAG_DAYS,
) -> ScopeResult:
    """공고 요약에서 비교 대상을 고르고 경쟁률을 계산한다.

    summaries는 이미 as_of·기간 필터를 거친 것이어야 하지만, 방어적으로 한 번 더 거른다.
    결과에는 포함 공고별 공급·접수(per_notice_counts), 기준일(as_of), 비교 기간(포함 공고의
    공고일 최소·최대), 그리고 확장이 필요했는데 못 했거나 요청보다 적게 넓힌 이유(notes)를
    담는다. 유사 지역은 거리 max_distance(None = 상한 없음) 이하만 쓴다. 기간은 넓히지 않는다
    (넓혀도 표본이 모자라면 with_window가 카드 참고에 한 번 적는다).
    """
    summaries = [s for s in summaries if s.notice_date < as_of]
    by_region: dict[str, list[NoticeSummary]] = defaultdict(list)
    for s in summaries:
        by_region[s.region].append(s)

    def comparable(region: str) -> list[NoticeSummary]:
        return [s for s in by_region.get(region, []) if not s.problems(aggregation_unit)]

    expansion_reason: str | None = None
    notes: list[str] = []
    n_target = 0
    if target_region is None:
        chosen = sorted(by_region)  # 지역 조건이 없으면 전국
    else:
        chosen = [target_region]
        n_target = len(comparable(target_region))
        if n_target < min_samples and max_expansion_regions > 0:
            stats = list(region_stats)
            candidates = [r for r in by_region if r != target_region and comparable(r)]
            ranked = rank_similar_regions(
                target_region,
                stats,
                as_of=as_of,
                candidates=candidates,
                publication_lag_days=publication_lag_days,
            )
            within = [s for s in ranked if max_distance is None or s.distance <= max_distance]
            similar = within[:max_expansion_regions]
            if similar:
                chosen += [s.region for s in similar]
                expansion_reason = _expansion_reason(
                    target_region, n_target, min_samples, as_of, similar, max_distance
                )
            beyond = next((s for s in ranked if s not in within), None)
            notes.extend(
                _expansion_notes(
                    target_region,
                    n_target,
                    min_samples,
                    as_of,
                    has_target_stats=target_region
                    in latest_stats_before(stats, as_of, publication_lag_days=publication_lag_days),
                    n_candidates=len(candidates),
                    n_similar=len(similar),
                    max_expansion_regions=max_expansion_regions,
                    nearest_beyond=beyond,
                    max_distance=max_distance,
                )
            )

    result = _scope_result(
        chosen,
        by_region,
        aggregation_unit=aggregation_unit,
        as_of=as_of,
        expansion_reason=expansion_reason,
        notes=notes,
    )
    if target_region is not None and expansion_reason is not None and n_target > 0:
        # 넓힌 값만 보이면 "세종은 몇 대 1인가"에 답할 수 없다. 요청 지역만의 값도 싣는다.
        alone = _scope_result(
            [target_region],
            by_region,
            aggregation_unit=aggregation_unit,
            as_of=as_of,
            expansion_reason=None,
            notes=[region_only_note(target_region, n_target, min_samples)],
        )
        result = replace(result, requested_region_result=alone)
    return result


def _scope_result(
    chosen: Sequence[str],
    by_region: dict[str, list[NoticeSummary]],
    *,
    aggregation_unit: str,
    as_of: date,
    expansion_reason: str | None,
    notes: Sequence[str],
) -> ScopeResult:
    """고른 지역들의 공고 요약 → 결과. 비교 불가 사유가 있는 공고는 제외 목록으로."""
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
    return ScopeResult(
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
        period_start=included[0].notice_date if included else None,
        period_end=max(s.notice_date for s in included) if included else None,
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
    nearest_beyond: SimilarRegion | None = None,
    max_distance: float | None = None,
) -> list[str]:
    """표본이 적어 유사 지역 확장이 필요했을 때, 못 넓혔거나 덜 넓힌 이유 (화면 표시용)."""
    short = f"{target}의 비교 가능 공고가 {n_target}건으로 기준 {min_samples}건보다 적지만"
    if n_similar == 0:
        if not has_target_stats:
            why = f"{as_of.isoformat()} 이전에 공표된 {target} 지역 지표가 없어"
        elif n_candidates == 0:
            why = "비교 가능한 공고가 있는 다른 지역이 없어"
        elif nearest_beyond is not None and max_distance is not None:
            why = (
                f"가장 가까운 후보 {nearest_beyond.region}도 지표 거리 "
                f"{nearest_beyond.distance:.2f}로 기준 {max_distance:.2f}보다 멀어"
            )
        else:
            why = f"{as_of.isoformat()} 이전 지역 지표로 {target}과(와) 견줄 수 있는 지역이 없어"
        return [f"{short}, {why} 유사 지역으로 넓히지 못했습니다."]
    if n_similar < max_expansion_regions:
        if nearest_beyond is not None and max_distance is not None:
            return [
                f"유사 지역을 최대 {max_expansion_regions}곳까지 찾았지만, 지표 거리 "
                f"{max_distance:.2f} 이내인 지역은 {n_similar}곳뿐입니다 (다음 후보 "
                f"{nearest_beyond.region} 거리 {nearest_beyond.distance:.2f})."
            ]
        return [
            f"유사 지역을 최대 {max_expansion_regions}곳까지 찾았지만, 비교 가능한 공고와 "
            f"기준일 이전 지표가 모두 있는 지역은 {n_similar}곳뿐입니다."
        ]
    return []


def _expansion_reason(
    target: str,
    n_target: int,
    min_samples: int,
    as_of: date,
    similar: Sequence[SimilarRegion],
    max_distance: float | None = None,
) -> str:
    used = [ind for ind in INDICATORS if any(ind in s.indicators for s in similar)]
    labels = "·".join(
        INDICATOR_LABELS[i] + ("(12개월 합)" if i == "net_migration" else "") for i in used
    )
    picked = ", ".join(f"{s.region}(거리 {s.distance:.2f})" for s in similar)
    cap = f" {max_distance:.2f} 이내로" if max_distance is not None else ""
    return (
        f"{target}의 비교 가능 공고가 {n_target}건으로 기준 {min_samples}건보다 적어, "
        f"{as_of.isoformat()} 이전에 공표된 지역 지표({labels})를 z-점수로 표준화한 "
        f"거리가{cap} 가까운 지역을 추가함: {picked}"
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
    lookback_years: int | None = DEFAULT_LOOKBACK_YEARS,
    max_distance: float | None = DEFAULT_SIMILAR_REGION_MAX_DISTANCE,
    publication_lag_days: int = DEFAULT_PUBLICATION_LAG_DAYS,
    max_compare_regions: int = DEFAULT_MAX_COMPARE_REGIONS,
) -> GroupedCompetitionResult:
    """질문 조건으로 경쟁률을 비교한다. 공급 계열마다 따로 (plan_scopes → 요약 → 비교).

    조회 기간은 resolve_window (질문에 기간이 없으면 최근 lookback_years년). 서로 다른 비교 지역
    (conditions.compare_regions)이 2곳 이상이면 지역마다 따로 계산한다(compute_region_scopes,
    유사 지역 확장 없음, 최대 max_compare_regions곳).
    """
    mapper = mapper or SupplyTypeMapper()
    records = list(records)
    scopes = plan_scopes(conditions.supply_types, mapper)
    window = resolve_window(
        conditions.period_from, conditions.period_to, as_of=as_of, lookback_years=lookback_years
    )

    def summaries_for(scope: CompetitionScope) -> list[NoticeSummary]:
        return summarize_notices(
            records,
            supply_types=scope.supply_type_set,
            mapper=mapper,
            as_of=as_of,
            aggregation_unit=aggregation_unit,
            period_from=window.start,
            period_to=window.end,
        )

    pairs, skipped = plan_compare_regions(conditions.compare_regions, max_compare_regions)
    if len(pairs) >= 2:
        keys = [key for _, key in pairs]
        grouped = combine_region_groups(
            compute_region_scopes(
                scopes,
                summaries_for,
                keys,
                as_of=as_of,
                aggregation_unit=aggregation_unit,
                min_samples=min_samples,
            )
        )
        if skipped:
            grouped = replace(
                grouped, notes=(compare_region_note(skipped, max_compare_regions), *grouped.notes)
            )
        return with_window(grouped, window, min_samples=min_samples, target_region=keys[0])

    result = compare_scopes(
        scopes,
        summaries_for,
        region_stats,
        target_region=conditions.region,
        as_of=as_of,
        aggregation_unit=aggregation_unit,
        min_samples=min_samples,
        max_expansion_regions=max_expansion_regions,
        max_distance=max_distance,
        publication_lag_days=publication_lag_days,
    )
    return with_window(result, window, min_samples=min_samples, target_region=conditions.region)


def with_window(
    result: GroupedCompetitionResult,
    window: ComparisonWindow,
    *,
    min_samples: int,
    target_region: str | None,
) -> GroupedCompetitionResult:
    """조회 기간을 결과에 싣는다. 표본이 기준보다 적은 범위가 있으면 기간을 넓히지 않았다고
    참고에 **한 번** 적는다 (유사 지역 확장은 이미 한 뒤다). period_not_widened_note 참고.

    기간 제한이 없으면(시작·끝 모두 None) 넓힐 기간이 없으므로 적지 않는다. 지역 조건이
    없으면(전국) 확장 대상이 아니므로 적지 않는다.
    """
    notes = list(result.notes)
    if target_region is not None and not (window.start is None and window.end is None):
        if result.compare_regions:
            note = region_compare_window_note(result.groups, window, min_samples=min_samples)
        else:
            note = period_not_widened_note(result.groups, window, min_samples=min_samples)
        if note is not None:
            notes.append(note)
    return replace(result, window=window, notes=tuple(notes))


def period_not_widened_note(
    groups: Sequence[CompetitionGroup], window: ComparisonWindow, *, min_samples: int
) -> str | None:
    """표본이 기준보다 적은 범위가 있을 때의 '기간은 넓히지 않았다' 안내 한 문장 묶음.

    - 대표 범위(groups[0])가 모자라면 대표 범위 기준으로 쓰고 기간을 바꾸는 방법을 붙인다.
      다른 범위도 모자라면 이름만 덧붙인다.
    - 대표 범위는 충분하고 다른 범위만 모자라면 그 범위 이름을 밝힌 짧은 한 줄만 쓴다.
    - 모자란 범위가 없으면 None.
    """
    # 요청 지역만의 범위는 원래 표본이 적다는 뜻으로 싣는 값이라 여기서 세지 않는다.
    short = [
        g
        for g in groups
        if g.result.sample_size < min_samples and getattr(g.scope, "region_only", None) is None
    ]
    if not short:
        return None
    primary = groups[0]
    others = [g.label for g in short if g is not primary]
    names = "·".join(f"'{label}'" for label in others)
    if short[0] is primary:
        text = (
            f"조회 기간 {window.label()} 안에서는 유사 지역 확장을 거쳐도 '{primary.label}' "
            f"비교 가능 공고가 {primary.result.sample_size}건으로 기준 {min_samples}건보다 "
            "적습니다."
        )
        if others:
            text += f" {names}도 기준보다 적습니다."
        return f"{text} {PERIOD_NOT_WIDENED_HINT} {PERIOD_CHANGE_HINT}"
    return f"{names}은(는) 조회 기간 안의 비교 공고가 기준 {min_samples}건보다 적습니다. " + (
        PERIOD_NOT_WIDENED_HINT
    )
