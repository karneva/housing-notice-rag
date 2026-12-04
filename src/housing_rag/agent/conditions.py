"""질문에서 검색 조건(QueryConditions)을 뽑는다.

- RuleBasedExtractor: 결정적 규칙 기반. 테스트·LLM 장애 시 대체 경로.
- ClaudeExtractor: Anthropic SDK 구조화 출력. 거절·파싱 실패 시 규칙 기반으로 되돌아간다.

어느 쪽이든 자격 판정은 하지 않는다. 질문에 드러난 조건만 옮긴다.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from typing import Any, Protocol

from pydantic import BaseModel, Field

from housing_rag.domain import QueryConditions

CLAUDE_MODEL = "claude-opus-5-5"


class ConditionExtractor(Protocol):
    def extract(self, question: str) -> QueryConditions: ...


# ---------------------------------------------------------------------------
# 규칙 기반
# ---------------------------------------------------------------------------

# (표준 지역명, 질문에 나올 수 있는 표기). 긴 표기를 먼저 둬서
# "세종특별자치시"가 통째로 잡히게 한다. "경기 광주"는 광주광역시와 다른 곳이라 따로 둔다.
REGION_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("경기 광주", ("경기도 광주시", "경기도 광주", "경기 광주시", "경기 광주")),
    ("세종", ("세종특별자치시", "세종시", "세종")),
    ("대전", ("대전광역시", "대전시", "대전")),
    ("청주", ("청주시", "청주")),
    ("공주", ("공주시", "공주")),
    ("천안", ("천안시", "천안")),
    ("아산", ("아산시", "아산")),
    ("서울", ("서울특별시", "서울시", "서울")),
    ("부산", ("부산광역시", "부산시", "부산")),
    ("대구", ("대구광역시", "대구시", "대구")),
    ("인천", ("인천광역시", "인천시", "인천")),
    ("광주", ("광주광역시", "광주시", "광주")),
    ("울산", ("울산광역시", "울산시", "울산")),
    ("수원", ("수원시", "수원")),
    ("화성", ("화성시", "화성")),
    ("평택", ("평택시", "평택")),
)

# 키워드 → 원문 기준 공급 유형명
SUPPLY_TYPE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("신혼부부", "신혼부부 특별공급"),
    ("생애최초", "생애최초 특별공급"),
    ("다자녀", "다자녀가구 특별공급"),
    ("노부모", "노부모부양 특별공급"),
    ("기관추천", "기관추천 특별공급"),
    ("신생아", "신생아 특별공급"),
    ("청년", "청년 특별공급"),
    ("일반공급", "일반공급"),
)

# (정규식, 표준 표기). "배우자가 육아휴직" → "배우자 육아휴직"처럼 주체를 살린다.
HOUSEHOLD_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"배우자\S{0,2}\s*육아\s*휴직", "배우자 육아휴직"),
    (r"육아\s*휴직", "육아휴직"),
    (r"배우자\S{0,2}\s*출산\s*휴가", "배우자 출산휴가"),
    (r"출산\s*휴가", "출산휴가"),
    (r"맞벌이", "맞벌이"),
    (r"외벌이", "외벌이"),
    (r"임신", "임신 중"),
    (r"한부모", "한부모 가구"),
    (r"자영업", "자영업 소득"),
    (r"프리랜서", "프리랜서 소득"),
)

COMPETITION_KEYWORDS = ("경쟁률", "경쟁", "당첨 가능", "접수 건수", "청약 결과")
SIMILAR_REGION_KEYWORDS = ("비슷한 지역", "유사 지역", "유사한 지역", "다른 지역", "인근 지역")
# 통근 의도: "통근·출퇴근"은 그 자체로 경로 요청이다. "직장·회사·출근"은 소득 질문
# ("직장 소득", "회사 연봉")에도 흔히 나오므로 경로 단어와 함께 나올 때만 통근 요청으로 본다.
COMMUTE_INTENT_KEYWORDS = ("통근", "출퇴근")
COMMUTE_PLACE_KEYWORDS = ("출근", "직장", "회사", "근무지")
ROUTE_KEYWORDS = ("경로", "노선", "버스", "교통편", "가는 길")
CHILDCARE_KEYWORDS = ("어린이집", "유치원", "돌봄", "보육", "아이 맡길")

# "직장은 정부세종청사 근처야", "회사가 대전역 인근", "근무지는 오송역 쪽"
# "직장은 X야/입니다"는 직업·회사 규모 설명("공무원이야", "중소기업입니다")일 때가 많다.
# 서술격 조사로 끝나는 경우는 X가 장소 접미사로 끝날 때만 통근지로 본다.
_PLACE_SUFFIX = (
    r"(?:청사|역|시청|군청|구청|도청|청|센터|터미널|병원|대학교|학교|캠퍼스|"
    r"산단|산업단지|단지|타워|빌딩|공단|본사|사옥|공항|항|기지)"
)

_DESTINATION_PATTERNS = (
    re.compile(
        r"(?:직장|회사|근무지|출근지|일터)\s*(?:은|는|이|가)?\s+"
        r"(?P<dest>[0-9A-Za-z가-힣·]+(?:\s[0-9A-Za-z가-힣·]+)?)\s*"
        r"(?:근처|인근|부근|주변|쪽|에\s*있)"
    ),
    re.compile(
        r"(?:직장|회사|근무지|출근지|일터)\s*(?:은|는|이|가)?\s+"
        r"(?P<dest>[0-9A-Za-z가-힣·]*" + _PLACE_SUFFIX + r")\s*"
        r"(?:이에요|예요|이야|야|입니다|이고|고)"
    ),
    # "정부세종청사 근처에서 일해", "대전역 인근에서 근무"
    re.compile(
        r"(?P<dest>[0-9A-Za-z가-힣·]+)\s*(?:근처|인근|부근|주변)에서\s*(?:일|근무|출근)"
    ),
    re.compile(r"(?P<dest>[0-9A-Za-z가-힣·]+?)(?:으로|로|까지)\s*(?:출퇴근|통근|출근)"),
)


def _find_destination(text: str) -> tuple[str | None, tuple[int, int] | None]:
    for pattern in _DESTINATION_PATTERNS:
        m = pattern.search(text)
        if m:
            return m.group("dest").strip(), m.span("dest")
    return None, None


def _alias_positions(text: str, alias: str) -> list[int]:
    """별칭이 단어 앞머리에 나오는 위치만 돌려준다.

    한글 바로 뒤에 붙은 경우("정부세종청사"의 "세종")는 더 긴 고유명사의 일부로 보고 뺀다.
    뒤쪽은 조사("세종에서")가 붙으므로 검사하지 않는다.
    """
    return [
        m.start()
        for m in re.finditer(re.escape(alias), text)
        if m.start() == 0 or not ("가" <= text[m.start() - 1] <= "힣")
    ]


def _find_region(text: str) -> str | None:
    """가장 먼저 등장한 지역을 고른다. 같은 위치면 표에서 앞선(더 긴) 표기가 이긴다."""
    best: tuple[int, str] | None = None
    for canonical, aliases in REGION_ALIASES:
        for alias in aliases:
            positions = _alias_positions(text, alias)
            if positions and (best is None or positions[0] < best[0]):
                best = (positions[0], canonical)
    return best[1] if best else None


def canonical_region(value: str | None) -> str | None:
    """LLM·화면 입력 지역명을 표준 지역명으로 맞춘다. 표에 없는 지역은 입력 그대로 둔다."""
    if not value or not value.strip():
        return None
    return _find_region(value.strip()) or value.strip()


def canonical_supply_types(values: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """공급 유형을 원문 기준 표기로 맞춘다. 키워드가 없는 값은 입력 그대로 둔다."""
    result: list[str] = []
    for value in values:
        value = value.strip()
        if not value:
            continue
        name = next((n for k, n in SUPPLY_TYPE_KEYWORDS if k in value), value)
        if name not in result:
            result.append(name)
    return tuple(result)


def _wants_commute(text: str, destination: str | None) -> bool:
    """경로 추천 요청일 때만 참 (계획서 5장: 경로 추천을 요청한 경우에만 통근지를 되묻는다)."""
    if destination is not None or _contains_any(text, COMMUTE_INTENT_KEYWORDS):
        return True
    return _contains_any(text, COMMUTE_PLACE_KEYWORDS) and _contains_any(text, ROUTE_KEYWORDS)


def _ordered_unique(items: list[tuple[int, str]]) -> tuple[str, ...]:
    seen: list[str] = []
    for _, value in sorted(items):
        if value not in seen:
            seen.append(value)
    return tuple(seen)


def _contains_any(text: str, keywords: tuple[str, ...]) -> bool:
    return any(k in text for k in keywords)


class RuleBasedExtractor:
    """결정적 규칙 기반 추출기. 같은 질문이면 항상 같은 조건을 돌려준다."""

    def __init__(self, today: Callable[[], date] = date.today) -> None:
        self._today = today

    def extract(self, question: str) -> QueryConditions:
        text = question.strip()

        # 1) 통근지를 먼저 찾고, 그 구간은 지역 탐색에서 뺀다 ("정부세종청사"의 "세종" 오인 방지).
        destination, span = _find_destination(text)
        region_text = text if span is None else text[: span[0]] + " " + text[span[1] :]
        region = _find_region(region_text)

        supply = _ordered_unique(
            [(text.find(k), name) for k, name in SUPPLY_TYPE_KEYWORDS if k in text]
        )

        # 2) 가구 상황: 구체적인 패턴("배우자 육아휴직")이 잡은 구간은
        #    일반 패턴("육아휴직")이 다시 잡지 않게 한다.
        situations: list[tuple[int, str]] = []
        taken: list[tuple[int, int]] = []
        for pattern, label in HOUSEHOLD_PATTERNS:
            for m in re.finditer(pattern, text):
                if any(s <= m.start() < e for s, e in taken):
                    continue
                taken.append(m.span())
                situations.append((m.start(), label))

        wants_similar = _contains_any(text, SIMILAR_REGION_KEYWORDS)
        wants_competition = wants_similar or _contains_any(text, COMPETITION_KEYWORDS)
        wants_commute = _wants_commute(text, destination)
        wants_childcare = _contains_any(text, CHILDCARE_KEYWORDS)

        period_from, period_to = self._find_period(text)

        return QueryConditions(
            region=region,
            supply_types=supply,
            period_from=period_from,
            period_to=period_to,
            household_situations=_ordered_unique(situations),
            commute_destination=destination,
            wants_childcare=wants_childcare,
            wants_competition=wants_competition,
            wants_commute=wants_commute,
            wants_similar_regions=wants_similar,
        )

    def _find_period(self, text: str) -> tuple[date | None, date | None]:
        period_from: date | None = None
        period_to: date | None = None
        if m := re.search(r"최근\s*(\d{1,2})\s*년", text):
            today = self._today()
            period_from = date(today.year - int(m.group(1)), today.month, 1)
        if m := re.search(r"(20\d{2})\s*년\s*(?:이후|부터)", text):
            period_from = date(int(m.group(1)), 1, 1)
        if m := re.search(r"(20\d{2})\s*년\s*(?:이전|까지)", text):
            period_to = date(int(m.group(1)), 12, 31)
        return period_from, period_to


# ---------------------------------------------------------------------------
# Claude 구조화 출력
# ---------------------------------------------------------------------------


class ExtractedConditions(BaseModel):
    """Claude가 채우는 스키마. 날짜는 ISO 문자열로 받아 로컬에서 파싱한다."""

    region: str | None = Field(None, description="질문의 주 관심 지역. 예: 세종")
    supply_types: list[str] = Field(
        default_factory=list, description="공고 원문 표기 공급 유형. 예: 신혼부부 특별공급"
    )
    period_from: str | None = Field(None, description="관심 기간 시작 YYYY-MM-DD")
    period_to: str | None = Field(None, description="관심 기간 끝 YYYY-MM-DD")
    household_situations: list[str] = Field(
        default_factory=list, description="가구 상황. 예: 배우자 육아휴직, 맞벌이"
    )
    commute_destination: str | None = Field(None, description="직장 등 통근 목적지")
    wants_childcare: bool = False
    wants_competition: bool = False
    wants_commute: bool = False
    wants_similar_regions: bool = False


SYSTEM_PROMPT = (
    "청약 공고 질문에서 검색 조건만 추출한다. 질문에 없는 값은 비워 둔다. "
    "공급 유형은 공고 원문 표기(예: '신혼부부 특별공급')로 쓴다. "
    "가구 상황은 소득·증빙 확인이 필요한 사정(육아휴직, 맞벌이 등)을 짧게 쓴다. "
    "경쟁률 비교를 원하면 wants_competition, 비슷한 지역 비교를 원하면 wants_similar_regions, "
    "통근 경로·출퇴근 추천을 원하면 wants_commute(직장 소득 언급만으로는 거짓), "
    "어린이집 등 돌봄 시설을 원하면 wants_childcare를 참으로 둔다. "
    "자격 여부는 판단하지 않는다."
)


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


class ClaudeExtractor:
    """Anthropic SDK `messages.parse`로 조건을 뽑는다. 클라이언트는 주입받는다.

    거절(stop_reason == "refusal")이나 파싱 실패면 규칙 기반 결과를 돌려준다.
    질문 원문 외의 정보(키·내부 설정)는 보내지 않는다.
    """

    def __init__(self, client: Any, fallback: ConditionExtractor | None = None) -> None:
        self._client = client
        self._fallback = fallback or RuleBasedExtractor()

    def extract(self, question: str) -> QueryConditions:
        response = self._client.messages.parse(
            model=CLAUDE_MODEL,
            max_tokens=16000,
            output_config={"effort": "low"},
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": question}],
            output_format=ExtractedConditions,
        )
        if response.stop_reason == "refusal" or response.parsed_output is None:
            return self._fallback.extract(question)
        return to_conditions(response.parsed_output)


def to_conditions(parsed: ExtractedConditions) -> QueryConditions:
    """LLM 출력을 규칙 기반과 같은 표준 표기로 맞춘다(지역 별칭·원문 공급 유형)."""
    return QueryConditions(
        region=canonical_region(parsed.region),
        supply_types=canonical_supply_types(parsed.supply_types),
        period_from=_parse_date(parsed.period_from),
        period_to=_parse_date(parsed.period_to),
        household_situations=tuple(parsed.household_situations),
        commute_destination=parsed.commute_destination or None,
        wants_childcare=parsed.wants_childcare,
        wants_competition=parsed.wants_competition or parsed.wants_similar_regions,
        wants_commute=parsed.wants_commute or bool(parsed.commute_destination),
        wants_similar_regions=parsed.wants_similar_regions,
    )


def apply_overrides(
    conditions: QueryConditions, overrides: dict[str, Any] | None
) -> QueryConditions:
    """API 요청의 overrides(값이 None이 아닌 항목)로 추출 결과를 덮어쓴다."""
    if not overrides:
        return conditions
    changes: dict[str, Any] = {}
    for key, value in overrides.items():
        if value is None or not hasattr(conditions, key):
            continue
        changes[key] = tuple(value) if isinstance(value, list) else value
    if "region" in changes:
        changes["region"] = canonical_region(changes["region"])
    if "supply_types" in changes:
        changes["supply_types"] = canonical_supply_types(changes["supply_types"])
    # 추출기와 같은 불변식: 통근지가 있으면 통근 분기, 유사 지역 비교는 경쟁률 비교를 뜻한다.
    if changes.get("commute_destination"):
        changes.setdefault("wants_commute", True)
    if changes.get("wants_similar_regions"):
        changes.setdefault("wants_competition", True)
    return replace(conditions, **changes)
