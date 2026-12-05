"""조건 추출 테스트. 기대값은 계획서 1장 대표 질문을 사람이 읽고 정한 값이다."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from housing_rag.agent.conditions import (
    CLAUDE_MODEL,
    ClaudeExtractor,
    ExtractedConditions,
    RuleBasedExtractor,
    apply_overrides,
    to_conditions,
)
from housing_rag.domain import QueryConditions

REPRESENTATIVE = (
    "세종에서 신혼부부 특별공급을 알아보고 있어. 배우자가 육아휴직 중인데 무엇을 확인해야 해? "
    "세종의 경쟁률 자료가 적으면 비슷한 지역도 비교해줘. 직장은 정부세종청사 근처야."
)


def test_representative_question_conditions() -> None:
    conditions = RuleBasedExtractor().extract(REPRESENTATIVE)

    assert conditions == QueryConditions(
        region="세종",
        supply_types=("신혼부부 특별공급",),
        household_situations=("배우자 육아휴직",),
        commute_destination="정부세종청사",
        wants_childcare=False,  # 육아휴직은 돌봄 시설 요청이 아니다
        wants_competition=True,
        wants_commute=True,
        wants_similar_regions=True,
    )


def test_destination_span_is_not_mistaken_for_region() -> None:
    q = "직장은 정부세종청사 근처인데 대전 생애최초 특별공급 확인할 것 알려줘"
    conditions = RuleBasedExtractor().extract(q)
    assert conditions.region == "대전"
    assert conditions.commute_destination == "정부세종청사"
    assert conditions.supply_types == ("생애최초 특별공급",)


def test_flags_without_competition_or_commute() -> None:
    conditions = RuleBasedExtractor().extract("청주 다자녀 특별공급 신청 전에 뭘 확인해야 해?")
    assert conditions.region == "청주"
    assert conditions.supply_types == ("다자녀가구 특별공급",)
    assert not conditions.wants_competition
    assert not conditions.wants_commute
    assert not conditions.wants_similar_regions
    assert conditions.household_situations == ()


def test_household_situations_and_childcare() -> None:
    q = "공주 신혼부부 특별공급. 맞벌이고 출산휴가 중이야. 어린이집 가까운 단지면 좋겠어"
    conditions = RuleBasedExtractor().extract(q)
    assert conditions.household_situations == ("맞벌이", "출산휴가")
    assert conditions.wants_childcare


def test_commute_requested_without_destination() -> None:
    conditions = RuleBasedExtractor().extract("세종 신혼부부 특별공급, 출퇴근 버스도 봐줘")
    assert conditions.wants_commute
    assert conditions.commute_destination is None


def test_period_phrases() -> None:
    conditions = RuleBasedExtractor().extract("세종 2024년 이후 2025년까지 공고 경쟁률")
    assert conditions.period_from == date(2024, 1, 1)
    assert conditions.period_to == date(2025, 12, 31)

    recent = RuleBasedExtractor(today=lambda: date(2026, 12, 4)).extract("세종 최근 3년 경쟁률")
    assert recent.period_from == date(2023, 12, 1)


def test_apply_overrides_fills_destination_and_enables_commute() -> None:
    base = QueryConditions(region="세종")
    updated = apply_overrides(
        base, {"commute_destination": "세종시청", "supply_types": ["일반공급"]}
    )
    assert updated.commute_destination == "세종시청"
    assert updated.wants_commute
    assert updated.supply_types == ("일반공급",)
    assert updated.region == "세종"


# --- ClaudeExtractor: 가짜 클라이언트 (네트워크 없음) -------------------------


class _FakeMessages:
    def __init__(self, response: SimpleNamespace) -> None:
        self.response = response
        self.kwargs: dict | None = None

    def parse(self, **kwargs: object) -> SimpleNamespace:
        self.kwargs = kwargs
        return self.response


def _client(response: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(messages=_FakeMessages(response))


def test_claude_extractor_uses_parsed_output_and_request_shape() -> None:
    parsed = ExtractedConditions(
        region="세종",
        supply_types=["신혼부부 특별공급"],
        household_situations=["배우자 육아휴직"],
        commute_destination="정부세종청사",
        period_from="2024-01-01",
        wants_similar_regions=True,
    )
    client = _client(SimpleNamespace(stop_reason="end_turn", parsed_output=parsed))

    conditions = ClaudeExtractor(client).extract("질문")

    assert conditions.region == "세종"
    assert conditions.period_from == date(2024, 1, 1)
    assert conditions.wants_competition  # 유사 지역 비교는 경쟁률 비교를 뜻한다
    assert conditions.wants_commute  # 통근지가 있으면 통근 분기를 켠다
    kwargs = client.messages.kwargs
    assert kwargs["model"] == CLAUDE_MODEL == "claude-opus-5-5"
    assert kwargs["max_tokens"] == 16000
    assert kwargs["output_config"] == {"effort": "low"}
    assert kwargs["output_format"] is ExtractedConditions
    assert kwargs["messages"] == [{"role": "user", "content": "질문"}]
    assert "temperature" not in kwargs and "thinking" not in kwargs


def test_claude_extractor_refusal_falls_back_to_rules() -> None:
    client = _client(SimpleNamespace(stop_reason="refusal", parsed_output=None))
    conditions = ClaudeExtractor(client).extract(REPRESENTATIVE)
    assert conditions == RuleBasedExtractor().extract(REPRESENTATIVE)


# --- 통근 의도: 직장·회사 언급만으로는 통근 요청이 아니다 ---------------------


def test_income_questions_mentioning_workplace_do_not_request_commute() -> None:
    questions = [
        "배우자가 육아휴직 중이라 직장 소득이 없는데 "
        "세종 신혼부부 특별공급 소득 증빙은 뭘 내야 해?",
        "맞벌이인데 회사 연봉 기준으로 신혼부부 특별공급 소득 기준을 봐야 해?",
        "육아휴직 끝나고 회사에 출근하면 소득 산정이 달라져?",
    ]
    for q in questions:
        conditions = RuleBasedExtractor().extract(q)
        assert not conditions.wants_commute, q
        assert conditions.commute_destination is None, q


def test_workplace_with_route_word_requests_commute() -> None:
    q = "세종 신혼부부 특별공급, 회사까지 가는 버스 노선 봐줘"
    conditions = RuleBasedExtractor().extract(q)
    assert conditions.wants_commute
    assert conditions.commute_destination is None


# --- 지역·통근지 경계 -----------------------------------------------------------


def test_reversed_order_destination_is_not_mistaken_for_region() -> None:
    q = "정부세종청사 근처에서 일해. 대전 신혼부부 특별공급 알려줘"
    conditions = RuleBasedExtractor().extract(q)
    assert conditions.region == "대전"
    assert conditions.commute_destination == "정부세종청사"
    assert conditions.wants_commute


def test_region_inside_longer_proper_noun_is_ignored() -> None:
    # "정부세종청사"의 "세종"은 지역이 아니다. 통근지 패턴에 걸리지 않아도 마찬가지.
    conditions = RuleBasedExtractor().extract("정부세종청사 공무원인데 대전 생애최초 특별공급")
    assert conditions.region == "대전"


def test_gyeonggi_gwangju_is_not_gwangju_metropolitan_city() -> None:
    assert RuleBasedExtractor().extract("경기 광주시 신혼부부 특별공급").region == "경기 광주"
    assert RuleBasedExtractor().extract("경기도 광주 신혼부부 특별공급").region == "경기 광주"
    assert RuleBasedExtractor().extract("광주광역시 신혼부부 특별공급").region == "광주"


# --- LLM 출력·화면 보정값 표준화 ------------------------------------------------


def test_llm_output_is_canonicalized_like_rule_based() -> None:
    parsed = ExtractedConditions(
        region="세종특별자치시",
        supply_types=["신혼부부 특공", "신혼부부 특별공급", "생애최초"],
        wants_competition=True,
    )
    conditions = to_conditions(parsed)
    assert conditions.region == "세종"
    assert conditions.supply_types == ("신혼부부 특별공급", "생애최초 특별공급")


def test_llm_region_outside_alias_table_is_kept() -> None:
    assert to_conditions(ExtractedConditions(region="김포")).region == "김포"
    assert to_conditions(ExtractedConditions(region="  ")).region is None


def test_apply_overrides_similar_regions_enables_competition() -> None:
    updated = apply_overrides(QueryConditions(region="세종"), {"wants_similar_regions": True})
    assert updated.wants_similar_regions and updated.wants_competition


def test_apply_overrides_canonicalizes_region() -> None:
    updated = apply_overrides(QueryConditions(region="대전"), {"region": "세종시"})
    assert updated.region == "세종"


def test_job_description_is_not_a_commute_destination() -> None:
    # 리뷰 미해결 항목: "직장은 X야"가 직업·회사 규모 설명이면 통근지로 보지 않는다.
    questions = [
        "남편 직장은 공무원이야. 세종 신혼부부 특별공급 소득 기준이 뭐야?",
        "아내 회사는 중소기업입니다. 세종 신혼부부 특별공급 소득 기준?",
        "배우자 회사가 중소기업이야. 세종 신혼부부 특공 소득 증빙은?",
        "남편 직장은 대기업이고 맞벌이야. 세종 신혼부부 특공 소득 기준은?",
    ]
    for q in questions:
        conditions = RuleBasedExtractor().extract(q)
        assert conditions.commute_destination is None, q
        assert not conditions.wants_commute, q
        assert conditions.region == "세종", q


def test_place_like_workplace_with_copula_is_a_destination() -> None:
    for q, dest in [
        ("직장은 정부세종청사야. 세종 신혼부부 특공 단지 알려줘", "정부세종청사"),
        ("회사는 대전역입니다. 세종 신혼부부 특공 알아보는 중", "대전역"),
        ("근무지가 오송생명과학단지예요. 세종 신혼부부 특공", "오송생명과학단지"),
    ]:
        conditions = RuleBasedExtractor().extract(q)
        assert conditions.commute_destination == dest, q
        assert conditions.wants_commute, q


# --- 공급 유형: 경쟁률 데이터의 모든 유형을 알아본다 ------------------------------


def test_transfer_institution_special_supply_scopes_competition() -> None:
    """'경기 이전기관 특별공급 경쟁률' → 이전기관 특별공급 범위 하나 (기본 범위로 새지 않는다)."""
    from housing_rag.analytics.competition import plan_scopes
    from housing_rag.supply_types import SupplyTypeMapper

    conditions = RuleBasedExtractor().extract("경기 이전기관 특별공급 경쟁률")
    assert conditions.region == "경기"
    assert conditions.supply_types == ("이전기관 특별공급",)
    assert conditions.wants_competition
    assert (conditions.period_from, conditions.period_to) == (None, None)  # '이전'은 기간이 아님
    scopes = plan_scopes(conditions.supply_types, SupplyTypeMapper())
    assert [s.label for s in scopes] == ["이전기관 특별공급"]
    spaced = RuleBasedExtractor().extract("세종 이전 기관 종사자 특별공급 경쟁률")
    assert spaced.supply_types == ("이전기관 특별공급",)


def test_every_competition_supply_type_is_extractable() -> None:
    """경쟁률 적재가 만드는 표준 유형(sources.competition_api)마다 질문에서 그 범위로 간다."""
    from housing_rag.analytics.competition import plan_scopes
    from housing_rag.sources.competition_api import GENERAL_RANK_TYPES, SPECIAL_TYPES
    from housing_rag.supply_types import SupplyTypeMapper

    mapper = SupplyTypeMapper()
    loaded = [*GENERAL_RANK_TYPES.values(), *(t.supply_type for t in SPECIAL_TYPES)]
    assert set(loaded) == mapper.canonical_names()  # 별칭표와 적재 데이터의 유형이 같다
    for name in loaded:
        conditions = RuleBasedExtractor().extract(f"세종 {name} 경쟁률")
        assert conditions.supply_types, name
        labels = [s.label for s in plan_scopes(conditions.supply_types, mapper)]
        assert labels == [name], (name, conditions.supply_types)


def test_general_supply_ranks() -> None:
    extract = RuleBasedExtractor().extract
    # 1순위는 상위 구분 '일반공급'으로 (경쟁률은 1순위 범위, 근거 검색은 일반공급 조항 전체)
    assert extract("세종 일반공급 1순위 경쟁률").supply_types == ("일반공급",)
    assert extract("세종 1순위 경쟁률").supply_types == ("일반공급",)
    # 2순위만 물으면 2순위만
    assert extract("세종 일반공급 2순위 경쟁률").supply_types == ("일반공급 2순위",)
    assert extract("세종 2순위 경쟁률").supply_types == ("일반공급 2순위",)
    assert extract("세종 1순위와 2순위 경쟁률").supply_types == ("일반공급", "일반공급 2순위")
    # 특별공급의 순위(신혼부부 특별공급 1순위 등)는 일반공급 순위가 아니다
    assert extract("세종 신혼부부 특별공급 1순위 경쟁률").supply_types == ("신혼부부 특별공급",)
    assert extract("세종 특별공급 2순위 경쟁률").supply_types == ()
    # 앞에 '일반공급'을 붙이면 특별공급과 함께 물어도 일반공급 순위다
    assert extract("세종 신혼부부와 일반공급 2순위 경쟁률").supply_types == (
        "신혼부부 특별공급",
        "일반공급 2순위",
    )


def test_llm_supply_values_use_the_same_table() -> None:
    parsed = ExtractedConditions(
        region="경기",
        supply_types=["이전기관", "일반공급 2순위", "일반공급 1순위", "신혼부부·생애최초"],
        wants_competition=True,
    )
    assert to_conditions(parsed).supply_types == (
        "이전기관 특별공급",
        "일반공급 2순위",
        "일반공급",
        "신혼부부 특별공급",
        "생애최초 특별공급",
    )
