"""지역 표기 표: 시도 표준 키, 표기 별칭, 경쟁률 비교용 시 → 시도 매핑.

- 시도 표준 키는 청약홈 목록·경쟁률 표(competition_records.region)가 쓰는 짧은 이름 17개다
  ('서울', '부산', ..., '세종', '경기', '강원', '충북', '충남', '전북', '전남', '경북', '경남',
  '제주'). 지역 지표(region_stats)도 같은 키로 적재한다.
- 시도 별칭은 공식 이름과 옛 이름을 모두 받는다(강원도 → 강원특별자치도, 전라북도 →
  전북특별자치도 등 이름이 바뀐 곳). KOSIS 응답의 행정구역 이름(C1_NM)도 이 표로 바꾼다.
- 시(청주, 수원, ...)는 질문 조건에서는 시 이름 그대로 둔다(통근 도구가 단지 지역을 시 단위로
  거른다). 경쟁률은 시도 단위로만 있으므로 경쟁률 도구만 competition_region으로 시도 키로
  바꾼다.
- '광주'는 광주광역시다. 경기도 광주시는 '경기 광주'로 따로 둔다(경쟁률은 '경기').

이 모듈은 다른 housing_rag 모듈을 import하지 않는다(에이전트·분석·수집이 함께 쓴다).
"""

from __future__ import annotations

import re

# (시도 표준 키, 표기들). 표기는 정확히 같은 문자열로 비교한다(공백은 한 칸으로 정규화).
PROVINCES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("서울", ("서울특별시", "서울시", "서울")),
    ("부산", ("부산광역시", "부산시", "부산")),
    ("대구", ("대구광역시", "대구시", "대구")),
    ("인천", ("인천광역시", "인천시", "인천")),
    ("광주", ("광주광역시", "광주시", "광주")),
    ("대전", ("대전광역시", "대전시", "대전")),
    ("울산", ("울산광역시", "울산시", "울산")),
    ("세종", ("세종특별자치시", "세종시", "세종")),
    ("경기", ("경기도", "경기")),
    ("강원", ("강원특별자치도", "강원도", "강원")),
    ("충북", ("충청북도", "충북")),
    ("충남", ("충청남도", "충남")),
    ("전북", ("전북특별자치도", "전라북도", "전북")),
    ("전남", ("전라남도", "전남")),
    ("경북", ("경상북도", "경북")),
    ("경남", ("경상남도", "경남")),
    ("제주", ("제주특별자치도", "제주도", "제주")),
)
PROVINCE_KEYS: tuple[str, ...] = tuple(key for key, _ in PROVINCES)

# (시 표준 이름, 표기들, 시도 키). 경쟁률은 시도 키로 비교한다.
# '경기 광주'의 표기는 '경기도 광주시'처럼 시도 이름으로 시작하므로, 질문에서 찾을 때
# 시도 표기('경기도')보다 먼저 봐야 한다(agent.conditions.REGION_ALIASES 순서).
CITIES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("경기 광주", ("경기도 광주시", "경기도 광주", "경기 광주시", "경기 광주"), "경기"),
    ("청주", ("청주시", "청주"), "충북"),
    ("공주", ("공주시", "공주"), "충남"),
    ("천안", ("천안시", "천안"), "충남"),
    ("아산", ("아산시", "아산"), "충남"),
    ("수원", ("수원시", "수원"), "경기"),
    ("화성", ("화성시", "화성"), "경기"),
    ("평택", ("평택시", "평택"), "경기"),
)
CITY_PROVINCE: dict[str, str] = {city: province for city, _, province in CITIES}

_SPACES = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _SPACES.sub(" ", text).strip()


_PROVINCE_BY_FORM: dict[str, str] = {_norm(form): key for key, forms in PROVINCES for form in forms}
_CITY_BY_FORM: dict[str, str] = {_norm(form): city for city, forms, _ in CITIES for form in forms}


def province_key(name: str | None) -> str | None:
    """시도 표기(공식·옛 이름·짧은 이름) → 시도 표준 키. 시도 표기가 아니면 None.

    '전국', 시 이름, 통합 전후로 새로 생긴 이름처럼 표에 없는 값은 None이다(지어내지 않는다).
    """
    if not name:
        return None
    return _PROVINCE_BY_FORM.get(_norm(name))


def city_name(name: str | None) -> str | None:
    """시 표기('청주시', '경기도 광주') → 시 표준 이름. 표에 없으면 None."""
    if not name:
        return None
    return _CITY_BY_FORM.get(_norm(name))


def competition_region(region: str | None) -> str | None:
    """경쟁률 비교에 쓸 지역 키. 경쟁률은 시도 단위로만 있다.

    - 시도 표기 → 시도 키 ('충청북도' → '충북', '강원도' → '강원')
    - 표에 있는 시 → 그 시가 속한 시도 키 ('청주' → '충북', '경기 광주' → '경기')
    - 그 밖의 값은 그대로 둔다(모르는 지역을 다른 시도로 바꾸지 않는다). 비어 있으면 None.
    """
    if region is None or not region.strip():
        return None
    key = province_key(region)
    if key is not None:
        return key
    city = city_name(region)
    if city is not None:
        return CITY_PROVINCE[city]
    return region.strip()


def is_city(region: str | None) -> bool:
    """시 표의 시인가 (경쟁률은 그 시가 속한 시도 전체로 비교한다)."""
    return city_name(region) is not None


def province_scope_note(requested: str, province: str) -> str:
    """시를 물었는데 시도 전체로 비교했을 때 카드 참고 문장."""
    return (
        f"경쟁률은 시도 단위로만 제공되어 {province} 전체로 비교했습니다 (요청 지역: {requested})."
    )
