"""규칙 기반 추출기의 경쟁률 의도·여러 공급 유형 (LLM 추출기 시간 초과 때의 대체 경로).

사용자 사례: "세종 신혼부부 특별공급이랑 신생아 특별공급 경쟁률 비교" 요청에서 LLM 추출기가
시간 초과(ExtractorTimeout)로 빠지면 규칙 기반 조건으로 카드를 만든다. 그때도 경쟁률 카드가
두 유형으로 나와야 한다.
"""

from __future__ import annotations

from datetime import date

import pytest

from housing_rag.agent.conditions import (
    ExtractionOutcome,
    ExtractorTimeout,
    RuleBasedExtractor,
    _find_regions,
    canonical_supply_types,
    wants_competition_text,
)
from housing_rag.agent.fakes import FakeEvidenceTool
from housing_rag.agent.graph import AgentSettings, AskGraph
from housing_rag.domain import (
    CompetitionResult,
    NoticeCounts,
    QueryConditions,
)

NEWLYWED = "신혼부부 특별공급"
NEWBORN = "신생아 특별공급"
TODAY = date(2026, 12, 5)


def extract(question: str) -> QueryConditions:
    return RuleBasedExtractor(today=lambda: TODAY).extract(question)


@pytest.mark.parametrize(
    "question",
    [
        "세종 신혼부부 특별공급이랑 신생아 특별공급 경쟁률 비교해줘",
        "세종 신혼부부 특별공급이랑 신생아 특별공급 경쟁률 비교해달라",
        "세종 신혼부부랑 신생아 특공 경쟁률 비교",
        "세종 신혼부부랑 신생아 특공 비교",
        "세종 신혼부부와 신생아 특별공급 비교해 주세요",
        "세종 신혼부부 특공과 신생아 특공 경쟁률 차이 알려줘",
        "세종 신혼부부하고 신생아 어디가 더 치열해?",
        "세종 신혼부부랑 신생아 중에 뭐가 더 높아?",
        "세종시 신혼부부 특공과 신생아 특공 몇 대 1인지 알려줘",
        "세종 신혼부부 신생아 몇대1이야",
        "세종 신혼부부, 신생아 특공 몇 대 몇이야?",
        "세종 신혼 특공이랑 신생아 특공 경쟁 세?",
        "세종특별자치시 신혼부부 특별공급 신생아 특별공급 경쟁율",
        "세종 신혼부부랑 신생아 특공 사람 많이 몰렸어?",
        "세종 신혼부부, 신생아 특공 얼마나 몰렸는지 비교",
    ],
)
def test_newlywed_vs_newborn_phrasings_request_competition_for_both_types(question: str) -> None:
    c = extract(question)
    assert c.region == "세종"
    assert c.supply_types == (NEWLYWED, NEWBORN)
    assert c.wants_competition, question
    assert not c.wants_commute


@pytest.mark.parametrize(
    ("question", "region", "supply_types"),
    [
        ("서울 생애최초 특별공급 경쟁률 어때?", "서울", ("생애최초 특별공급",)),
        ("서울 생애 최초 특공 몇 대 1이었어?", "서울", ("생애최초 특별공급",)),
        ("세종 다자녀 특별공급 경쟁 치열해?", "세종", ("다자녀가구 특별공급",)),
        ("대전 노부모부양 특공 몇 명이나 신청했어?", "대전", ("노부모부양 특별공급",)),
        ("세종 기관 추천 특공 경쟁률", "세종", ("기관추천 특별공급",)),
        ("부산 청년 특별공급 미달 났어?", "부산", ("청년 특별공급",)),
        ("세종 일반 공급 1순위 경쟁률", "세종", ("일반공급",)),
        (
            "세종 신혼부부, 생애최초, 다자녀 특공 경쟁률 비교",
            "세종",
            (NEWLYWED, "생애최초 특별공급", "다자녀가구 특별공급"),
        ),
        ("세종 신혼부부랑 일반공급 경쟁률 비교", "세종", (NEWLYWED, "일반공급")),
        ("경기도 광주시 신혼부부 경쟁률 3대 1 넘어?", "경기 광주", (NEWLYWED,)),
    ],
)
def test_competition_intent_and_types(
    question: str, region: str, supply_types: tuple[str, ...]
) -> None:
    c = extract(question)
    assert (c.region, c.supply_types, c.wants_competition) == (region, supply_types, True)


def test_two_regions_compared_requests_competition_with_first_region() -> None:
    # region은 먼저 나온 지역, 비교 지역은 compare_regions (자세한 것은 test_region_compare)
    c = extract("세종이랑 대전 신혼부부 경쟁률 비교해줘")
    assert (c.region, c.supply_types, c.wants_competition) == ("세종", (NEWLYWED,), True)
    assert c.compare_regions == ("세종", "대전")
    c = extract("세종이랑 대전 신혼부부 비교해줘")
    assert c.wants_competition


def test_period_is_extracted_like_the_llm_path() -> None:
    c = extract("최근 1년 세종 다자녀 특별공급 경쟁률")
    assert c.period_from == date(2025, 12, 1) and c.period_to is None
    assert c.supply_types == ("다자녀가구 특별공급",) and c.wants_competition


@pytest.mark.parametrize(
    "question",
    [
        # 비교 대상이 자격·조건이면 경쟁률이 아니다
        "세종 신혼부부랑 신생아 특공 자격 비교",
        "신혼부부 특별공급과 신생아 특별공급 소득 기준 차이",
        "신혼부부랑 생애최초 특공 서류 뭐가 더 많아?",
        "신혼부부 특공이랑 신생아 특공 신청 방법 비교",
        # 유형이나 지역이 하나뿐인 '비교'는 무엇을 비교하는지 알 수 없다
        "세종 신혼부부 특별공급 비교해줘",
        # 경쟁률이 아닌 말
        "1대1 상담 가능한가요 세종 신혼부부",
        "가격 경쟁력 있는 세종 신혼부부 단지",
        "소득 기준 미달이면 세종 신혼부부 신청 못 해?",
        "세종 신혼부부 특별공급 신청자격 알려줘",
        # '차이(점)'은 자격 차이를 묻는 말이 흔하다 (경쟁률 낱말이 있어야 경쟁률)
        "신혼부부랑 신생아 특공 차이점 알려줘",
        "신혼부부와 신생아 특별공급 차이",
        "세종 신혼부부 특공과 신생아 특공 차이 알려줘",
        # '뭐가 더 나아/유리해', '어디가 더 살기 좋아'는 경쟁률 질문이 아니다
        "신혼부부 특공이랑 신생아 특공 뭐가 더 나아?",
        "신혼부부랑 생애최초 중에 뭐가 더 유리해?",
        "세종이랑 대전 중 어디가 더 살기 좋아?",
        # '몰려/몰리'는 신청한 사람이 몰렸다는 말일 때만
        "역세권에 몰려 있는 세종 단지 알려줘",
        "청약홈 접속이 몰리는 시간",
        # 물량 비교
        "세종 생애최초랑 신혼부부 특공 대비 공급 물량",
        "세종 생애최초랑 신혼부부 특공 공급 물량 비교",
        # '더 세(다)'와 '더 세종…'·'더 세대…'를 구별한다
        "신혼부부랑 신생아 특공 둘 다 더 세종 쪽으로 알아볼까",
        "신혼부부랑 생애최초 특공 더 세대 많은 단지 알려줘",
    ],
)
def test_not_competition(question: str) -> None:
    assert not extract(question).wants_competition, question


def test_economy_gyeonggi_and_university_names_are_not_regions() -> None:
    c = extract("경기 침체인데 세종 신혼부부 경쟁률 어때?")
    assert c.region == "세종" and c.wants_competition
    c = extract("경기가 안 좋아서 신혼부부랑 신생아 특공 비교해보려고")
    assert c.region is None and c.wants_competition
    c = extract("충남대 근처 신혼부부 특공 경쟁률")
    assert c.region is None and c.wants_competition


def test_find_regions_counts_each_place_once() -> None:
    assert _find_regions("세종이랑 대전 비교") == ("세종", "대전")
    assert _find_regions("경기도 광주시 신혼부부") == ("경기 광주",)
    assert _find_regions("세종특별자치시와 세종 비교") == ("세종",)
    assert _find_regions("충남대 근처") == ()


def test_wants_competition_text_needs_two_items_to_compare() -> None:
    assert not wants_competition_text("비교해줘", supply_types=(NEWLYWED,))
    assert wants_competition_text("비교해줘", supply_types=(NEWLYWED, NEWBORN))
    assert wants_competition_text("비교해줘", regions=("세종", "대전"))
    assert not wants_competition_text("자격 비교해줘", supply_types=(NEWLYWED, NEWBORN))


def test_abbreviated_supply_types_are_canonicalized_for_llm_values_too() -> None:
    assert canonical_supply_types(["신혼 특공", "생애 최초"]) == (
        NEWLYWED,
        "생애최초 특별공급",
    )


# --- 그래프: LLM 추출기가 시간 초과여도 경쟁률 카드가 두 유형으로 나온다 ----------


class RecordingCompetitionTool:
    def __init__(self) -> None:
        self.conditions: list[QueryConditions] = []

    def compare(self, conditions: QueryConditions) -> CompetitionResult:
        self.conditions.append(conditions)
        return CompetitionResult(
            regions=("세종",),
            expansion_reason=None,
            included_notice_ids=("S1",),
            total_supply=10,
            total_applicants=30,
            aggregate_ratio=3.0,
            per_notice_ratios={"S1": 3.0},
            exclusions=(),
            sample_size=1,
            per_notice_counts={"S1": NoticeCounts(10, 30)},
            as_of=TODAY,
        )


class TimingOutExtractor:
    """LLM 추출기 흉내: 늘 시간 초과로 규칙 기반 대체를 알린다."""

    def extract(self, question: str) -> QueryConditions:  # pragma: no cover - 쓰지 않음
        raise AssertionError("graph should call extract_or_raise")

    def extract_or_raise(self, question: str) -> QueryConditions:
        fallback = RuleBasedExtractor().extract(question)
        raise ExtractorTimeout(fallback, ExtractionOutcome("fallback", "timeout"))


@pytest.mark.parametrize(
    "question",
    [
        "세종 신혼부부 특별공급이랑 신생아 특별공급 경쟁률 비교해줘",
        "세종 신혼부부랑 신생아 특공 비교",
        "세종 신혼부부랑 신생아 특공 몇 대 1이야?",
    ],
)
async def test_extractor_timeout_still_produces_competition_card(question: str) -> None:
    from housing_rag.agent.fakes import FakeCommuteTool
    from housing_rag.domain import CommuteResult

    competition = RecordingCompetitionTool()
    graph = AskGraph(
        extractor=TimingOutExtractor(),
        evidence=FakeEvidenceTool(default=[]),
        competition=competition,
        commute=FakeCommuteTool(CommuteResult("x", ())),
        settings=AgentSettings(tool_timeout_s=0.5, extractor_timeout_s=0.5, request_budget_s=3.0),
    )
    try:
        result = await graph.run(question)
    finally:
        graph.close()
    record = next(t for t in result.tools_called if t.tool == "condition_extractor")
    assert (record.ok, record.error_type) == (False, "ExtractorTimeout")
    assert [c.kind for c in result.cards] == ["notice_checklist", "competition"]
    assert competition.conditions[0].supply_types == (NEWLYWED, NEWBORN)
    assert competition.conditions[0].region == "세종"
