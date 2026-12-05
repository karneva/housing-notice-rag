"""원문 공급 유형명 → 표준 공급 유형명 매핑.

원칙(계획서 2장): 공급 유형은 원문 기준으로 매핑한다. 그래서 규칙 기반 추측(부분 문자열,
유사도)은 하지 않고 **명시적 표**에 있는 이름만 다룬다. 원문 이름은 세 가지 중 하나다.

1. 별칭표(DEFAULT_ALIASES)에 있는 이름 → 표준 공급 유형명
2. 비대상 표기(DEFAULT_NON_TARGET_LABELS) → '일반공급', '특별공급', '합계'처럼 특정 공급 유형이
   아니라 여러 유형을 묶은 합계·상위 구분 행. 어떤 비교의 대상도 아니므로 행 단위로 무시한다.
3. 둘 다 아닌 이름 → 미매핑. 비교 대상 유형의 다른 표기일 수도 있으므로 추측하지 않고,
   호출하는 쪽(경쟁률 집계)이 그 공고를 "미매핑 공급 유형"으로 제외한다.

정규화는 공백 문자 묶음을 한 칸으로 줄이고 앞뒤 공백을 지우는 것까지만 한다. 띄어쓰기가
없는 표기('신혼부부특별공급')는 정규화로 맞추지 않고 별칭표에 따로 적는다.

공백 문자의 정의(WHITESPACE_CHARS)는 파이썬 정규식과 SQL 정규식이 **같은 문자열에서**
만든다. PostgreSQL의 btrim은 ASCII 공백만, ``\\s``는 NBSP(U+00A0) 등을 못 잡기 때문에
DB 기본 동작에 맡기면 두 경로의 결과가 달라진다.

공용 모듈인 이유: 경쟁률 집계(analytics)와 공고 근거 검색(store.retrieval)이 **같은 별칭표**로
공급 유형을 맞춘다. 그래서 이 모듈은 domain만 import하고 analytics·store·ingest에 기대지
않는다. ``housing_rag.analytics.supply_types``는 예전 import 경로를 위한 재노출이다.

질문 조건의 공급 유형 해석 — 경쟁률 집계(resolve_canonical_names, match_aliases)
- 요청한 이름마다 표준명을 찾는다. 별칭표에 없는 이름(비대상 표기 '일반공급' 등 포함)이 하나라도
  있으면 UnknownSupplyTypeError(= domain.ToolNeedsInfo)로 되묻는다. 조건을 조용히 버리지 않는다.
  ('일반공급' 경쟁률을 1·2순위 합으로 내면 2순위가 1순위 잔여 물량이라 분모가 겹친다.)
- 경쟁률 범위 계획(analytics.competition.plan_scopes)은 이 함수 대신 상위 구분 표기를 계열
  범위로 받는다: '일반공급' → 일반공급 1순위(2순위 제외), '특별공급'·'특별공급 계'·'특별공급 합계'
  → 특별공급 합계 + 유형별. 계열마다 따로 계산하므로 분모가 섞이지 않는다. 합계 표기는 되묻는다.
- 검색은 표준명마다 그 표준명으로 매핑되는 모든 별칭(정규화)으로 넓혀 원문 표기를 맞춘다.
  예: '신혼부부 특공' → 표준명 '신혼부부 특별공급' → {'신혼부부', '신혼부부 특공',
  '신혼부부 특별공급', '신혼부부특별공급', '신혼특공'}.

질문 조건의 공급 유형 해석 — 공고 근거 검색(resolve_evidence_names, match_evidence_labels)
경쟁률과 달리 근거 검색은 "그 유형에 적용되는 조항"을 찾으므로 상위 구분 표기도 뜻이 있다.
질문 조건 추출기는 '일반공급 1순위'가 든 질문도 '일반공급'으로 옮기므로, 되묻으면 근거가 빈다.
- 상위 구분 표기(DEFAULT_UMBRELLA_GROUPS: '일반공급', '특별공급' 등)는 그 표기가 묶는 표준
  유형들로 펼치고, 그 표기 자체도 청크 표기와 맞출 이름에 넣는다.
  '일반공급' → 1·2순위의 모든 별칭 + '일반공급'.
- 합계 표기('합계', '계', '소계')는 어떤 유형도 가리키지 않으므로 되묻는다. 별칭표에 없는 이름도
  되묻는다.
- 특정 유형 요청('신혼부부')은 경쟁률과 같은 별칭 목록이다. '특별공급'으로만 표시된 청크를
  신혼부부 질문에 포함하는 규칙은 아직 없다 (청크 쪽 상위 구분 표기).

공급 계열(DEFAULT_SUPPLY_FAMILIES) — 경쟁률의 분모 규칙 (사용자 결정 a안)
- 일반공급과 특별공급은 **한 분모로 합치지 않는다.** 청약홈 API의 일반공급 공급세대수에는 특별공급
  미달로 넘어온 잔여 세대 전환분이 들어 있어, 특별공급 배정(전환 전)과 더하면 전환분이 두 번 잡힌다.
  (2022000696: 공고문 총 190세대 = 일반 89 + 특별 101. API 일반 1순위는 전환 후 137이라
  섞어 더하면 238.)
- 특별공급 유형끼리는 더해도 된다. 유형별 배정세대수는 전환 전 값이고, 그 합은 특별공급
  공급세대수(SPSPLY_HSHLDCO)와 같다(2026-12-05 세종 7개 공고 전수 확인).
- 계열에 없는 표준명은 그 유형 혼자 한 계열이다(다른 유형과 합치지 않는다).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from types import MappingProxyType

from housing_rag.domain import ToolNeedsInfo

# 표준명 → 원문에서 실제로 쓰이는 별칭들 (표준명 자신은 자동으로 포함된다)
DEFAULT_ALIASES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "신혼부부 특별공급": ("신혼부부", "신혼부부특별공급", "신혼부부 특공", "신혼특공"),
        "생애최초 특별공급": ("생애최초", "생애최초특별공급", "생애최초 특공"),
        "다자녀가구 특별공급": ("다자녀", "다자녀가구", "다자녀특별공급", "다자녀가구특별공급"),
        "노부모부양 특별공급": ("노부모부양", "노부모", "노부모부양특별공급"),
        "기관추천 특별공급": ("기관추천", "기관추천특별공급"),
        "이전기관 특별공급": ("이전기관", "이전기관특별공급", "이전기관 종사자 특별공급"),
        "신생아 특별공급": ("신생아", "신생아특별공급"),
        "청년 특별공급": ("청년", "청년특별공급"),
        "일반공급 1순위": ("1순위", "일반공급1순위", "일반 1순위"),
        "일반공급 2순위": ("2순위", "일반공급2순위", "일반 2순위"),
    }
)

# 특정 공급 유형이 아닌 합계·상위 구분 행. 비교 대상이 아니며 공고를 제외할 이유도 아니다.
# (예: 신혼부부 비교에서 같은 공고의 '일반공급' 행, '특별공급' 소계 행)
DEFAULT_NON_TARGET_LABELS: tuple[str, ...] = (
    "일반공급",
    "특별공급",
    "특별공급 계",
    "특별공급 합계",
    "합계",
    "계",
    "소계",
)

_SPECIAL_SUPPLY_TYPES: tuple[str, ...] = tuple(
    name for name in DEFAULT_ALIASES if name.endswith(" 특별공급")
)

# 상위 구분 표기 → 그 표기가 묶는 표준 유형. 공고 근거 검색에서만 쓴다(경쟁률은 되묻는다).
# 비대상 표기 중 여기 없는 것('합계', '계', '소계')은 합계 표기: 특정 유형을 가리키지 않는다.
DEFAULT_UMBRELLA_GROUPS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "일반공급": ("일반공급 1순위", "일반공급 2순위"),
        "특별공급": _SPECIAL_SUPPLY_TYPES,
        "특별공급 계": _SPECIAL_SUPPLY_TYPES,
        "특별공급 합계": _SPECIAL_SUPPLY_TYPES,
    }
)

# 공급 계열 → 계열에 속한 표준명. 경쟁률은 계열이 다른 유형을 한 분모로 더하지 않는다.
# (일반공급 공급세대수에는 특별공급 잔여 세대 전환분이 들어 있다. 모듈 설명 참고.)
DEFAULT_SUPPLY_FAMILIES: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "일반공급": ("일반공급 1순위", "일반공급 2순위"),
        "특별공급": _SPECIAL_SUPPLY_TYPES,
    }
)

# 다른 유형의 남은 물량을 다시 받는 유형. 공급 유형 조건이 없을 때 이것까지 더하면
# 같은 세대가 분모에 두 번 들어가므로 기본 대상에서 뺀다.
DEFAULT_RESIDUAL_TYPES: tuple[str, ...] = ("일반공급 2순위",)

# 파이썬 str.isspace()가 참인 모든 문자. 테스트가 이 목록과 파이썬 정의가 같은지 확인한다.
WHITESPACE_CHARS: str = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0 "
    + "".join(chr(c) for c in range(0x2000, 0x200B))
    + "    　"
)
# 공백 문자 1개 이상. 대괄호 안에 문자를 그대로 넣으므로 파이썬 re와 PostgreSQL 정규식에서
# 뜻이 같다(공백 문자 중에는 대괄호 안의 특수 문자 ] \ ^ - 가 없다).
WHITESPACE_RUN_PATTERN: str = f"[{WHITESPACE_CHARS}]+"

_WS = re.compile(WHITESPACE_RUN_PATTERN)


def normalize_name(name: str) -> str:
    """공백 문자 묶음을 한 칸으로 줄인 뒤 앞뒤 공백(' ')을 지운다.

    SQL: btrim(regexp_replace(x, WHITESPACE_RUN_PATTERN, ' ', 'g'), ' ')
    """
    return _WS.sub(" ", name).strip(" ")


class SupplyTypeMapper:
    """명시적 표로만 매핑한다. 모르는 이름은 None (추측하지 않는다).

    umbrella_groups: 상위 구분 표기 → 묶는 표준명들. 키는 비대상 표기, 값은 표준명이어야 한다.
        None이면 기본 별칭표(DEFAULT_ALIASES 그 객체)일 때만 DEFAULT_UMBRELLA_GROUPS를 쓰고,
        다른 별칭표면 상위 구분 없음(비대상 표기 요청은 근거 검색에서도 되묻는다)으로 둔다.
    families: 공급 계열 → 계열에 속한 표준명. 한 표준명은 한 계열에만 속한다. None이면 기본
        별칭표일 때만 DEFAULT_SUPPLY_FAMILIES, 다른 별칭표면 계열 없음(모든 유형이 혼자 한 계열).
    """

    def __init__(
        self,
        aliases: Mapping[str, Iterable[str]] = DEFAULT_ALIASES,
        *,
        non_target_labels: Iterable[str] = DEFAULT_NON_TARGET_LABELS,
        residual_types: Iterable[str] = DEFAULT_RESIDUAL_TYPES,
        umbrella_groups: Mapping[str, Iterable[str]] | None = None,
        families: Mapping[str, Iterable[str]] | None = None,
    ) -> None:
        table: dict[str, str] = {}
        order: list[str] = []  # 표준명의 별칭표 순서 (계열 안 유형 표시 순서)
        for canonical, names in aliases.items():
            canonical_key = normalize_name(canonical)
            for raw in (canonical, *names):
                key = normalize_name(raw)
                previous = table.get(key)
                if previous is not None and previous != canonical_key:
                    raise ValueError(
                        f"별칭 '{raw}'가 '{previous}'와 '{canonical_key}'에 중복 등록됨"
                    )
                table[key] = canonical_key
            if canonical_key not in order:
                order.append(canonical_key)
        non_target = frozenset(normalize_name(n) for n in non_target_labels)
        overlap = non_target & table.keys()
        if overlap:
            raise ValueError(f"비대상 표기가 별칭표에도 있음: {sorted(overlap)}")
        if umbrella_groups is None:
            umbrella_groups = DEFAULT_UMBRELLA_GROUPS if aliases is DEFAULT_ALIASES else {}
        canonical_set = frozenset(table.values())
        groups: dict[str, frozenset[str]] = {}
        for label, members in umbrella_groups.items():
            key = normalize_name(label)
            if key not in non_target:
                raise ValueError(f"상위 구분 표기 '{label}'가 비대상 표기에 없음")
            member_keys = frozenset(normalize_name(m) for m in members)
            if not member_keys:
                raise ValueError(f"상위 구분 표기 '{label}'에 묶인 유형이 없음")
            missing = member_keys - canonical_set
            if missing:
                raise ValueError(
                    f"상위 구분 표기 '{label}'의 유형이 표준명이 아님: {sorted(missing)}"
                )
            groups[key] = member_keys
        if families is None:
            families = DEFAULT_SUPPLY_FAMILIES if aliases is DEFAULT_ALIASES else {}
        family_of: dict[str, str] = {}
        family_order: list[str] = []
        for label, members in families.items():
            family = normalize_name(label)
            member_keys = [normalize_name(m) for m in members]
            if not member_keys:
                raise ValueError(f"공급 계열 '{label}'에 유형이 없음")
            missing = set(member_keys) - canonical_set
            if missing:
                raise ValueError(f"공급 계열 '{label}'의 유형이 표준명이 아님: {sorted(missing)}")
            for m in member_keys:
                previous_family = family_of.get(m)
                if previous_family is not None and previous_family != family:
                    raise ValueError(
                        f"유형 '{m}'가 공급 계열 '{previous_family}'와 '{family}'에 중복 등록됨"
                    )
                family_of[m] = family
            if family not in family_order:
                family_order.append(family)
        self._table = table
        self._order = tuple(order)
        self._family_of = family_of
        self._family_order = tuple(family_order)
        self._non_target = non_target
        self._residual = frozenset(normalize_name(n) for n in residual_types)
        self._groups = groups

    def canonical(self, name: str) -> str | None:
        """원문 이름의 표준명. 별칭표에 없으면 None."""
        return self._table.get(normalize_name(name))

    def is_non_target_label(self, name: str) -> bool:
        """합계·상위 구분처럼 어떤 비교의 대상도 아닌 표기인가."""
        return normalize_name(name) in self._non_target

    def is_known(self, name: str) -> bool:
        """별칭표 또는 비대상 표기에 있는 이름인가. False면 '미매핑'."""
        key = normalize_name(name)
        return key in self._table or key in self._non_target

    def canonical_names(self) -> frozenset[str]:
        return frozenset(self._table.values())

    def default_targets(self) -> frozenset[str]:
        """공급 유형 조건이 없을 때의 대상: 잔여 물량 유형(2순위 등)을 뺀 모든 표준명."""
        return self.canonical_names() - self._residual

    def known_aliases(self) -> tuple[str, ...]:
        """정규화된 모든 별칭(표준명 포함)."""
        return tuple(sorted(self._table))

    def known_labels(self) -> tuple[str, ...]:
        """별칭 + 비대상 표기. SQL의 '미매핑 아님' 판정에 쓴다."""
        return tuple(sorted(self._table.keys() | self._non_target))

    def aliases_for(self, canonical_names: Iterable[str]) -> tuple[str, ...]:
        """주어진 표준명들로 매핑되는 정규화 별칭 목록. SQL의 '대상 유형' 판정에 쓴다."""
        wanted = set(canonical_names)
        return tuple(sorted(alias for alias, c in self._table.items() if c in wanted))

    def umbrella_members(self, name: str) -> frozenset[str] | None:
        """상위 구분 표기가 묶는 표준명들. 상위 구분 표기가 아니면 None."""
        return self._groups.get(normalize_name(name))

    def is_residual(self, canonical: str) -> bool:
        """다른 유형의 남은 물량을 다시 받는 유형(2순위 등)인가."""
        return normalize_name(canonical) in self._residual

    def family(self, canonical: str) -> str:
        """표준명의 공급 계열. 계열에 없는 유형은 그 이름 자체가 계열(혼자 한 계열)."""
        key = normalize_name(canonical)
        return self._family_of.get(key, key)

    def split_by_family(
        self, canonical_names: Iterable[str]
    ) -> tuple[tuple[str, tuple[str, ...]], ...]:
        """표준명들을 공급 계열별로 나눈다: ((계열, (표준명, ...)), ...).

        계열 순서는 계열 표의 순서(일반공급 → 특별공급), 계열 표에 없는 유형(혼자 한 계열)은
        그 뒤에 이름순. 계열 안 유형 순서는 별칭표 순서. 별칭표에 없는 이름은 ValueError.
        """
        wanted = {normalize_name(n) for n in canonical_names}
        unknown = wanted - set(self._order)
        if unknown:
            raise ValueError(f"표준명이 아님: {sorted(unknown)}")
        grouped: dict[str, list[str]] = {}
        for name in self._order:
            if name in wanted:
                grouped.setdefault(self.family(name), []).append(name)
        declared = [f for f in self._family_order if f in grouped]
        rest = sorted(f for f in grouped if f not in self._family_order)
        return tuple((f, tuple(grouped[f])) for f in (*declared, *rest))


# ---------------------------------------------------------------------------
# 질문 조건의 공급 유형 해석 (경쟁률 집계와 공고 근거 검색이 같이 쓴다)
# ---------------------------------------------------------------------------


class UnknownSupplyTypeError(ToolNeedsInfo, ValueError):
    """질문 조건의 공급 유형을 별칭표로 매핑할 수 없을 때. 에이전트는 NEEDS_INFO로 다룬다."""


def unknown_supply_type_message(unknown: Iterable[str]) -> str:
    """화면에 그대로 보여도 되는 되묻기 문장 (내부 표·SQL 정보 없음)."""
    return (
        f"공급 유형 '{', '.join(unknown)}'을(를) 공고 원문 기준 유형으로 찾지 못했습니다. "
        "공고에 적힌 공급 유형 이름(예: 신혼부부 특별공급, 생애최초 특별공급)으로 알려 주세요."
    )


def resolve_canonical_names(names: Iterable[str], mapper: SupplyTypeMapper) -> tuple[str, ...]:
    """요청한 공급 유형들의 표준명 (처음 나온 순서, 중복 제거).

    별칭표에 없는 이름이 하나라도 있으면 그 이름들(입력 순서)을 담아 UnknownSupplyTypeError.
    빈 입력이면 빈 튜플 — '조건 없음'을 어떻게 다룰지는 호출하는 쪽이 정한다.
    """
    resolved: list[str] = []
    unknown: list[str] = []
    for name in names:
        canonical = mapper.canonical(name)
        if canonical is None:
            unknown.append(name)
        elif canonical not in resolved:
            resolved.append(canonical)
    if unknown:
        raise UnknownSupplyTypeError(unknown_supply_type_message(unknown))
    return tuple(resolved)


def match_aliases(names: Iterable[str], mapper: SupplyTypeMapper) -> tuple[str, ...]:
    """요청한 공급 유형들의 표준명으로 매핑되는 모든 정규화 별칭 (표준명 포함, 정렬).

    원문 표기(청크 메타데이터 등)를 normalize_name으로 정규화해 이 목록과 맞추면, 요청과 같은
    표준 유형을 가리키는 표기를 모두 찾는다. 모르는 이름은 UnknownSupplyTypeError.
    """
    return mapper.aliases_for(resolve_canonical_names(names, mapper))


def _resolve_evidence(
    names: Iterable[str], mapper: SupplyTypeMapper
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(표준명들, 요청에 쓰인 상위 구분 표기들(정규화)). 둘 다 처음 나온 순서, 중복 제거."""
    resolved: list[str] = []
    umbrellas: list[str] = []
    unknown: list[str] = []
    for name in names:
        canonical = mapper.canonical(name)
        if canonical is not None:
            expanded: Iterable[str] = (canonical,)
        else:
            members = mapper.umbrella_members(name)
            if members is None:
                unknown.append(name)
                continue
            label = normalize_name(name)
            if label not in umbrellas:
                umbrellas.append(label)
            expanded = sorted(members)
        for item in expanded:
            if item not in resolved:
                resolved.append(item)
    if unknown:
        raise UnknownSupplyTypeError(unknown_supply_type_message(unknown))
    return tuple(resolved), tuple(umbrellas)


def resolve_evidence_names(names: Iterable[str], mapper: SupplyTypeMapper) -> tuple[str, ...]:
    """근거 검색용 요청 해석: 표준명 (처음 나온 순서, 중복 제거).

    resolve_canonical_names와 같되, 상위 구분 표기('일반공급' 등)는 그 표기가 묶는 표준명들
    (정렬)로 펼친다. 합계 표기('합계')와 별칭표에 없는 이름은 UnknownSupplyTypeError.
    """
    return _resolve_evidence(names, mapper)[0]


def match_evidence_labels(names: Iterable[str], mapper: SupplyTypeMapper) -> tuple[str, ...]:
    """근거 검색에서 청크의 정규화 공급 유형 표기와 맞출 이름들 (정렬).

    = resolve_evidence_names가 낸 표준명들의 모든 별칭 + 요청에 쓰인 상위 구분 표기.
    특정 유형만 요청하면 match_aliases와 같다. 빈 요청이면 빈 튜플.
    모르는 이름은 UnknownSupplyTypeError.
    """
    canonical, umbrellas = _resolve_evidence(names, mapper)
    return tuple(sorted({*mapper.aliases_for(canonical), *umbrellas}))
