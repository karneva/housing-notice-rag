"""지역 표기: 시도 17곳 긴·짧은 이름, 시 → 시도(경쟁률 전용), 광주 vs 경기 광주."""

from __future__ import annotations

import pytest

from housing_rag.agent.conditions import RuleBasedExtractor, canonical_region
from housing_rag.regions import (
    CITY_PROVINCE,
    PROVINCE_KEYS,
    competition_region,
    is_city,
    province_key,
)

# (시도 키, 질문에 나올 수 있는 표기들)
PROVINCE_FORMS: list[tuple[str, tuple[str, ...]]] = [
    ("서울", ("서울특별시", "서울시", "서울")),
    ("부산", ("부산광역시", "부산시", "부산")),
    ("대구", ("대구광역시", "대구시", "대구")),
    ("인천", ("인천광역시", "인천시", "인천")),
    ("광주", ("광주광역시", "광주")),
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
]
CASES = [(key, form) for key, forms in PROVINCE_FORMS for form in forms]


def test_table_covers_the_17_competition_keys() -> None:
    assert sorted(PROVINCE_KEYS) == sorted(k for k, _ in PROVINCE_FORMS)
    assert len(PROVINCE_KEYS) == 17


@pytest.mark.parametrize(("key", "form"), CASES)
def test_every_province_form_maps_to_short_key(key: str, form: str) -> None:
    assert province_key(form) == key
    assert canonical_region(form) == key
    assert competition_region(form) == key
    assert RuleBasedExtractor().extract(f"{form} 신혼부부 특별공급 경쟁률").region == key
    assert RuleBasedExtractor().extract(f"{form}에서 청약 경쟁률 알려줘").region == key


@pytest.mark.parametrize(
    ("question", "city", "province"),
    [
        ("청주 경쟁률", "청주", "충북"),
        ("청주시 신혼부부 경쟁률", "청주", "충북"),
        ("수원 경쟁률", "수원", "경기"),
        ("화성시 생애최초 경쟁률", "화성", "경기"),
        ("평택 경쟁률", "평택", "경기"),
        ("천안 경쟁률", "천안", "충남"),
        ("아산시 경쟁률", "아산", "충남"),
        ("공주 경쟁률", "공주", "충남"),
        ("경기 광주 경쟁률", "경기 광주", "경기"),
        ("경기도 광주시 신혼부부 경쟁률", "경기 광주", "경기"),
    ],
)
def test_cities_stay_city_in_conditions_but_compete_at_province(question, city, province):
    conditions = RuleBasedExtractor().extract(question)
    assert conditions.region == city  # 통근 도구는 시 단위 그대로
    assert competition_region(conditions.region) == province
    assert is_city(conditions.region)
    assert CITY_PROVINCE[city] == province


@pytest.mark.parametrize(
    ("question", "region", "competition"),
    [
        ("광주 경쟁률", "광주", "광주"),
        ("광주광역시 경쟁률", "광주", "광주"),
        ("광주시 경쟁률", "광주", "광주"),
        ("경기 광주 경쟁률", "경기 광주", "경기"),
        ("경기도 광주 경쟁률", "경기 광주", "경기"),
        ("경기도 경쟁률", "경기", "경기"),
    ],
)
def test_gwangju_metropolitan_vs_gyeonggi_gwangju(question, region, competition) -> None:
    conditions = RuleBasedExtractor().extract(question)
    assert conditions.region == region
    assert competition_region(region) == competition


def test_competition_region_handles_raw_mcp_inputs() -> None:
    assert competition_region("청주시") == "충북"
    assert competition_region("  충청북도 ") == "충북"
    assert competition_region("경기도 광주시") == "경기"
    assert competition_region("김포") == "김포"  # 표에 없는 시는 지어내지 않는다
    assert competition_region("") is None and competition_region(None) is None
    assert not is_city("충북") and not is_city("세종")


def test_province_key_rejects_nationwide_and_merged_names() -> None:
    assert province_key("전국") is None
    assert province_key("전남광주통합특별시") is None
    assert province_key("청주시") is None


def test_ex_husband_is_not_jeonnam() -> None:
    assert RuleBasedExtractor().extract("전남편 소득도 증빙해야 하나요").region is None
    assert RuleBasedExtractor().extract("전남 신혼부부 경쟁률").region == "전남"


@pytest.mark.parametrize(
    ("question", "region"),
    [
        ("요즘 경기가 안 좋은데 세종 경쟁률 어때", "세종"),
        ("경기 침체에도 대전 신혼부부 경쟁률이 높아?", "대전"),
        ("경기 회복 전망이면 청주 경쟁률은", "청주"),
        ("경기 경쟁률", "경기"),
        ("경기가 서울보다 경쟁률 높아?", "경기"),
        ("경기도 생애최초 경쟁률", "경기"),
        ("경기 광주 경쟁률", "경기 광주"),
    ],
)
def test_economy_word_gyeonggi_is_not_the_province(question: str, region: str) -> None:
    assert RuleBasedExtractor().extract(question).region == region


@pytest.mark.parametrize(
    ("question", "region"),
    [
        ("충남대 근처 대전 경쟁률", "대전"),
        ("전남대 다니는데 광주 신혼부부 경쟁률", "광주"),
        ("경북대 앞 대구 경쟁률", "대구"),
        ("충남대비 충북 경쟁률", "충남"),
        ("충남 경쟁률", "충남"),
        ("경북 생애최초 경쟁률", "경북"),
    ],
)
def test_university_names_outside_their_province_are_not_regions(
    question: str, region: str
) -> None:
    assert RuleBasedExtractor().extract(question).region == region


def test_destination_inside_province_name_still_excluded() -> None:
    conditions = RuleBasedExtractor().extract("충청북도 경쟁률, 직장은 정부세종청사 근처야")
    assert conditions.region == "충북"
    assert conditions.commute_destination == "정부세종청사"
