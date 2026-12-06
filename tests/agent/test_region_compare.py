"""이름을 든 지역끼리 경쟁률 비교 ('세종이랑 대전 신혼부부 특별공급 경쟁률 비교해줘').

예전에는 첫 지역(세종)만 답했다. 이제 지역마다 같은 범위를 따로 계산하고(유사 지역으로 넓히지
않음), 카드에 지역별로 나란히 싣고, 답변 첫 문장에서 지역별 경쟁률과 어느 쪽이 높은지 말한다.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from housing_rag.agent.answer import (
    AnswerDraft,
    AnswerInput,
    build_answer_input,
    fallback_answer,
    validate_draft,
)
from housing_rag.agent.cards import CompetitionCard
from housing_rag.agent.conditions import (
    ExtractedConditions,
    RuleBasedExtractor,
    apply_overrides,
    find_compare_regions,
    to_conditions,
    without_destination,
)
from housing_rag.agent.graph import (
    COMPETITION,
    BranchOutcome,
    build_branch_card,
    has_comparable_notices,
    validate_branch,
    validate_competition,
    validate_competition_groups,
)
from housing_rag.analytics.competition import compare_region_pairs
from housing_rag.analytics.reconcile import ReconcileError
from housing_rag.analytics.tools import (
    CompetitionService,
    CompetitionSettings,
    InMemoryCompetitionData,
)
from housing_rag.domain import CardStatus, CompetitionRecord, QueryConditions
from housing_rag.mcp.models import competition_fields

TODAY = date(2026, 12, 5)
NEWLYWED = "신혼부부 특별공급"
NEWBORN = "신생아 특별공급"


def rec(nid: str, region: str, d: date, supply_type: str, supply: int, applicants: int):
    return CompetitionRecord(nid, region, d, supply_type, "084A", supply, applicants)


# 세종 신혼부부 3건 65/30 = 2.17, 대전 2건 110/30 = 3.67 (표본 적음), 세종 신생아 1건 25/5 = 5.00
RECORDS = [
    rec("s1", "세종", date(2025, 3, 1), NEWLYWED, 10, 20),
    rec("s2", "세종", date(2025, 9, 1), NEWLYWED, 10, 15),
    rec("s3", "세종", date(2026, 5, 1), NEWLYWED, 10, 30),
    rec("s3", "세종", date(2026, 5, 1), NEWBORN, 5, 25),
    rec("d1", "대전", date(2025, 4, 1), NEWLYWED, 20, 100),
    rec("d2", "대전", date(2026, 1, 1), NEWLYWED, 10, 10),
    # 비슷한 지표의 다른 지역: 지역 비교는 여기로 넓히지 않는다
    rec("u1", "울산", date(2025, 6, 1), NEWLYWED, 10, 90),
    rec("u2", "울산", date(2025, 7, 1), NEWLYWED, 10, 90),
]


def service(records=RECORDS, *, raw=None, **kw) -> CompetitionService:
    data = InMemoryCompetitionData(records)
    return CompetitionService(
        data, data, raw_source=raw if raw is not None else data, today=lambda: TODAY, **kw
    )


def cond(*regions: str, types: tuple[str, ...] = (NEWLYWED,)) -> QueryConditions:
    return QueryConditions(
        region=regions[0], supply_types=types, compare_regions=regions, wants_competition=True
    )


def card_for(conditions: QueryConditions, svc: CompetitionService | None = None):
    result = (svc or service()).compare(conditions)
    status = CardStatus.OK if has_comparable_notices(result) else CardStatus.EMPTY
    outcome = validate_branch(COMPETITION, BranchOutcome(status, result), conditions)
    card = build_branch_card(COMPETITION, outcome, conditions)
    assert isinstance(card, CompetitionCard)
    return result, card


def answer_input(conditions: QueryConditions, svc: CompetitionService | None = None):
    _, card = card_for(conditions, svc)
    return build_answer_input([card], TODAY)


def draft(*sentences: tuple[str, list[int]]) -> AnswerDraft:
    return AnswerDraft(
        sentences=[{"section": "요약", "text": t, "citations": c} for t, c in sentences],
        missing_info=[],
    )


def fallback_draft(ai: AnswerInput) -> AnswerDraft:
    fb = fallback_answer(ai, "timeout")
    return AnswerDraft(
        sentences=[
            {"section": s.section, "text": s.text, "citations": s.citations} for s in fb.sentences
        ],
        missing_info=fb.missing_info,
    )


# ---------------------------------------------------------------------------
# 조건 추출 — 규칙 경로 (LLM 실패 시 대체 경로: 질문 끝에 고정된 세 꼴만, 놓침 허용)
# ---------------------------------------------------------------------------

# 리뷰가 든 음성 재현 질문. 규칙 경로에서 모두 비교가 아니어야 한다.
NEGATED_COMPARE_QUESTIONS = (  # 비교하지 말라는 말
    "세종이랑 대전 비교 말고 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교하지 말고 세종 신혼부부 경쟁률만",
    "세종 대전 비교 필요 없고 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 각각 말고 세종만 경쟁률 알려줘",
    "세종이랑 대전 말고 세종 신혼부부 경쟁률이 더 높은 곳 있어?",
)
FINISHED_COMPARE_QUESTIONS = (  # 이미 해 본 비교
    "세종이랑 대전 비교해봤는데 세종이 낫더라. 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교해 보고 세종으로 정함, 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 차이 별로 없던데 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교했는데 세종 신혼부부 경쟁률만 알려줘",
)
RESIDENCE_QUESTIONS = (  # 거주 고민·생활권·직장·연고
    "세종 대전 중 어디 살지 고민인데 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 중 어느 쪽에 살지 몰라서 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 중간쯤 사는데 세종 신혼부부 경쟁률 알려주세요",
    "세종 대전 사이에 사는데 세종 신혼부부 경쟁률 알려줘",
    "세종, 대전 오가며 사는데 세종 신혼부부 특공 경쟁률이 궁금해요",
    "세종이랑 대전 둘 다 회사가 가까운데 세종 신혼부부 경쟁률만 알려줘",
    "세종이랑 대전 둘 다 회사가 가까운데 세종 신혼부부 경쟁률 알려줘",
    "세종하고 대전 중에 고민인데 세종 신혼부부 경쟁률 알려줘",
    "서울/경기 사는 신혼부부인데 세종 신혼부부 경쟁률 알려줘",
    "대전, 세종 중 세종 신혼부부 경쟁률만 알려줘",
    "직장은 대전, 세종 신혼부부 경쟁률이 더 높아?",
    "세종이랑 대전에서 근무하는 맞벌이인데 세종 신혼부부 경쟁률이 더 높아?",
    "서울, 경기 쪽 직장인데 세종 신혼부부 경쟁률 더 높아?",
    "서울이랑 경기에서 맞벌이하는데 세종 신혼부부 경쟁률 비교해줘",
    "대전이랑 세종에 집이 있는데 세종 신혼부부 경쟁률 더 높아?",
    "세종 신혼부부 특공 경쟁률 비교해줘. 직장은 대전이야",
    "부모님이 부산에 사시는데 서울 신혼부부 경쟁률 비교 좀",
    "부산에 사는데 서울 신혼부부 경쟁률이 더 높아?",
    "서울에서 살다가 세종 신혼부부 특별공급 경쟁률 알려줘",
)
WITHIN_REGION_QUESTIONS = (  # 한 지역 안 단지끼리, 비교가 아닌 묶음
    "세종이랑 대전 집 보러 다니는데 세종 단지 중 어디가 경쟁률 높아?",
    "세종, 대전 둘러봤는데 세종 신혼부부 경쟁률 가장 높은 단지 알려줘",
    "세종이랑 대전 다녀왔는데 세종 신혼부부 특공 중 어느 단지가 더 높아?",
    "세종이랑 대전 다 가봤는데 더 세련된 세종 신혼부부 경쟁률 알려주세요",
    "세종이랑 대전 중 더 가까운 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 신혼부부 경쟁률 알려줘",  # 비교 요청이 없다
)
# 직장·거주지를 먼저 밝히고 쉼표로 이은 꼴: 앞 지역은 사정이지 비교 대상이 아니다.
ROLE_PREFIX_QUESTIONS = (
    "직장은 대전, 세종 신혼부부 특공 경쟁률 비교해줘",
    "근무지 대전, 세종 신혼부부 경쟁률 비교해줘",
    "거주지는 대전, 세종 신혼부부 특공 경쟁률 비교해줘",
    "현재 거주지 대전, 세종 신혼부부 특공 경쟁률 비교해줘",
    "사는 곳은 대전, 세종 신혼부부 경쟁률 비교해줘",
    "회사는 서울, 경기 신혼부부 특공 경쟁률 비교해줘",
    "본가는 부산, 서울 신혼부부 경쟁률 비교해줘",
)
# 'A가 B보다 …'이지만 묻는 비교가 아니다: 전제·이유·전언이거나 경쟁률이 아닌 것을 비교한다.
THAN_PREMISE_QUESTIONS = (
    "세종 경쟁률이 대전보다 낮아도 세종 신청할래요. 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 경쟁률 높을 것 같아서 걱정이에요. 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 경쟁률이 높을 텐데 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 경쟁률 높았던 걸로 아는데 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 경쟁률 높다 보니 세종 신혼부부 경쟁률이 궁금해요",
    "세종이 대전보다 치열하다더라. 세종 신혼부부 경쟁률 알려줘",
    "대전보다 세종 경쟁률이 높았던 것 같은데 세종 신혼부부 경쟁률 알려줘",
    "세종 경쟁률이 대전보다 높아서 대전 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 경쟁률이 높은 편인데 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 높아서 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 전세가 낮아서 세종 신혼부부 경쟁률 알려주세요",
    "세종이 대전보다 월세가 높은 편인데 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 집값이 높아서 고민인데 세종 신혼부부 특공 경쟁률 알려주세요",
    "세종은 대전보다 인기가 높다던데 세종 신혼부부 경쟁률 알려줘",
    "대전은 세종보다 집값이 낮아서 대전 신혼부부 경쟁률 알려주세요",
    "서울보다 부산 전세가 낮은데 부산 신혼부부 경쟁률 알려줘",
    "대전보다 세종 쪽이 집값 높아서 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 분양가 높아? 세종 신혼부부 경쟁률도",
    "대전에 사는 신혼부부예요. 세종보다 가까운 곳 위주로 신혼부부 경쟁률 알려주세요",
    "부산에 사는 신혼부부인데 서울보다 지방이 나을까요? 세종 신혼부부 경쟁률 알려주세요",
    "서울에 살고 있는데 세종보다 전세 싼 곳 신혼부부 경쟁률 알려줘",
    "서울에 사는데 세종보다 월세 싼 곳 신혼부부 경쟁률 알려줘",
    "대전에 사는데 세종보다 세금 적은 곳 신혼부부 경쟁률 알려줘",
    "세종 신혼부부 특공 경쟁률 알려줘. 대전보다는 가까워서 몰라서 물어봐",
    "세종이 대전보다 가까운데 신혼부부 경쟁률 알려주세요",
)
# 비교 표현이 질문 끝이 아니다: 미룬·그만둔·끝난 비교, 뒤에 다른 요청이 붙은 질문.
NOT_AT_END_QUESTIONS = (
    "세종이랑 대전 비교는 다음에 하고 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교는 나중에, 우선 세종 신혼부부 경쟁률만",
    "세종이랑 대전 비교는 됐고 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교 그만하고 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교 안 하고 세종 신혼부부 경쟁률만",
    "세종이랑 대전 비교 없이 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교 빼고 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교 대신 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교하는 건 의미 없고 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교는 빼줘. 세종 신혼부부 경쟁률만",
    "세종이랑 대전 비교했었는데 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교했고 이제 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교 끝났으니 세종 신혼부부 경쟁률 알려줘",
    "친구가 세종이랑 대전 비교해 줬는데 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교한 결과 세종이 나아서 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 비교 기사 보고 세종 신혼부부 경쟁률 궁금해졌어",
    "세종과 대전 비교 결과는 이미 알아요. 세종 신혼부부 경쟁률 알려주세요",
    "세종이랑 대전 비교해서 세종으로 골랐어. 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 중 어디서 살지 고민인데 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 중 어디로 이사 갈지 고민인데 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 중 어디에 집을 구할지 고민인데 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 중 어느 쪽으로 이사할지 모르겠는데 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 중 어느 곳에 거주할지 고민 중이에요. 세종 신혼부부 경쟁률 알려줘",
    "세종이랑 대전 중 어디가 출퇴근하기 편해? 세종 신혼부부 경쟁률도 알려줘",
    "세종이랑 대전 중 어디가 직장에서 가까워? 세종 신혼부부 경쟁률 알려줘",
    "세종 vs 대전 어디 살지 고민인데 세종 신혼부부 경쟁률 알려줘",
    "세종 vs 대전 집값 차이 크던데 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 경쟁률 높아. 그래서 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 경쟁률이 높아요. 그래도 세종 신혼부부 경쟁률 알려주세요.",
    "세종이 대전보다 경쟁률이 더 높았어요. 세종 신혼부부 공고 경쟁률 알려줘",
    "작년에 세종이 대전보다 경쟁률이 높았어. 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 경쟁률이 낮아\n세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 경쟁률 높지. 세종 신혼부부 경쟁률 알려줘",
    "세종이 대전보다 경쟁률 높죠. 세종 신혼부부 경쟁률 알려줘",
)
# 질문 끝이지만 '-아/-어/-지'를 문장부호로 맺은 평서문이다.
STATEMENT_AT_END_QUESTIONS = (
    "세종 경쟁률이 대전보다 높아!",
    "세종이 대전보다 경쟁률 높아.",
    "세종이 대전보다 경쟁률이 높아요.",
    "세종이 대전보다 경쟁률 높지.",
    "세종이 대전보다 경쟁률 높죠.",
)
# 기간 비교 (거주지·관심 지역이 함께 있어도 지역 비교가 아니다)
PERIOD_COMPARE_QUESTIONS = (
    "대전에 살아요. 세종 신혼부부 특공 경쟁률 알려주세요. 작년이랑 비교하면 더 높아졌나요?",
    "세종 신혼부부 경쟁률 예전보다 더 높아졌어?",
    "세종이랑 대전 신혼부부 경쟁률 전년 대비 어때?",
    "2024년과 비교해서 세종이 대전보다 높아?",
    "지난번보다 세종 대전 신혼부부 경쟁률 더 치열해?",
)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        # (a) 이어진 묶음 + (공급 유형·경쟁률) + '비교(해 줘)'로 끝, 또는 'A vs B (…)'로 끝
        ("세종이랑 대전 신혼부부 경쟁률 비교해줘", ("세종", "대전")),
        ("세종이랑 대전 신혼부부 특별공급 경쟁률 비교해줘", ("세종", "대전")),
        ("서울하고 부산 생애최초 특별공급 경쟁률 비교해줘", ("서울", "부산")),
        ("청주랑 천안 신혼부부 특별공급 경쟁률 비교해줘", ("청주", "천안")),
        ("청주랑 천안 신혼부부 경쟁률 비교해 주세요", ("청주", "천안")),
        ("세종이랑 대전 경쟁률 비교 좀 해 주세요~", ("세종", "대전")),
        ("세종이랑 대전 신혼부부 경쟁률 비교 부탁드려요.", ("세종", "대전")),
        ("서울, 부산, 대구 일반공급 1순위 경쟁률 비교", ("서울", "부산", "대구")),
        ("서울, 부산, 경기 신생아 특별공급 경쟁률 비교해줘", ("서울", "부산", "경기")),
        ("세종이랑 제주 기관추천 특별공급 경쟁률 비교해줘", ("세종", "제주")),
        ("최근 1년 서울이랑 경기 신혼부부 특공 경쟁률 비교해줘", ("서울", "경기")),
        ("세종 vs 대전 신혼부부 경쟁률", ("세종", "대전")),
        # (a') 이어진 묶음 + (…) + (중) '어디가' (더) <방향어>?로 끝
        ("서울하고 부산 신혼부부 특공 중 어디가 더 치열해?", ("서울", "부산")),
        ("세종이랑 대전 중 어느 쪽이 경쟁률 높아?", ("세종", "대전")),
        ("세종이랑 대전 생애최초 특공 경쟁률 어디가 더 높아?", ("세종", "대전")),  # n027
        # (b) 'A(이) (경쟁률이) B보다 (더) <방향어>?'로 끝
        ("세종이 대전보다 경쟁률 높아?", ("세종", "대전")),
        ("세종 경쟁률이 대전보다 높아?", ("세종", "대전")),
        ("세종 신혼부부 경쟁률이 대전보다 높습니까?", ("세종", "대전")),
        ("세종 신혼부부 경쟁률이 대전보다 높아?", ("세종", "대전")),
        ("세종이 대전보다 신혼부부 경쟁률 높니?", ("세종", "대전")),
        ("세종이 대전보다 경쟁률 높을까", ("세종", "대전")),
        ("세종 경쟁률이 대전보다 높아? 😊", ("세종", "대전")),
    ],
)
def test_rule_based_extracts_compare_regions_in_question_order(question, expected) -> None:
    conditions = RuleBasedExtractor().extract(question)
    assert conditions.compare_regions == expected
    assert conditions.region == expected[0]  # region은 첫 비교 지역 (기존 단일 지역 경로 호환)
    assert conditions.wants_competition is True


@pytest.mark.parametrize(
    "question",
    [
        *NEGATED_COMPARE_QUESTIONS,
        *FINISHED_COMPARE_QUESTIONS,
        *RESIDENCE_QUESTIONS,
        *WITHIN_REGION_QUESTIONS,
        *ROLE_PREFIX_QUESTIONS,
        *THAN_PREMISE_QUESTIONS,
        *PERIOD_COMPARE_QUESTIONS,
        *NOT_AT_END_QUESTIONS,
        *STATEMENT_AT_END_QUESTIONS,
        "청주랑 충북 신혼부부 경쟁률 비교해줘",  # 같은 시도 → 한 지역
        "세종이랑 비슷한 지역 신혼부부 경쟁률 비교해줘",  # 유사 지역 비교는 다른 경로
        "세종이랑 대전 신혼부부 공고 알려줘",  # 경쟁률 질문이 아님
        # 통근 목적지는 비교 지역이 아니다
        "대전으로 통근하는 신혼부부인데 세종 특공 경쟁률 비교해줘",
        "대전으로 통근하는데 세종 신혼부부 경쟁률이 더 높아?",
        "세종이랑 대전으로 출퇴근하는 맞벌이인데 세종 신혼부부 경쟁률이 더 높아?",
        # 방향어 어절이 묻는 말로 끝나지 않는다
        "세종이 대전보다 경쟁률 높다니까.",  # 의문 어미가 아니다('니까')
        "세종이 대전보다 경쟁률 높대요.",  # 전언
    ],
)
def test_rule_based_does_not_mistake_other_questions_for_region_comparison(question) -> None:
    assert RuleBasedExtractor().extract(question).compare_regions == ()


@pytest.mark.parametrize(
    "question",
    [
        "세종 경쟁률 높아? 대전보다",  # '보다'가 방향어 뒤에 온다
        "세종보다 대전 신혼부부 경쟁률이 높아?",  # 'B보다 C' 꼴
        "세종보다 대전이 경쟁률 더 높아?",
        "세종이 대전보다 경쟁률이 더 세?",  # '더 세'는 방향어 목록에 없다
        "세종이 대전보다 더 치열해? 신혼부부 특공",  # 비교 표현 뒤에 글이 남는다
        "세종이랑 대전 신혼부부 경쟁률 비교해서 알려줘",  # 허용한 요청 어미가 아니다
        "세종하고 대전 중에 고민인데 어디가 신혼부부 경쟁률이 더 높아?",
        "세종 신혼부부 특공하고 대전 신혼부부 특공 중 어디가 더 치열해?",  # 묶음이 끊긴다
    ],
)
@pytest.mark.xfail(strict=False, reason="놓침 허용: 규칙은 질문 끝 세 꼴만(운영은 LLM 경로)")
def test_rule_based_misses_are_allowed(question) -> None:
    assert len(RuleBasedExtractor().extract(question).compare_regions) == 2


def test_compare_regions_dedupe_by_province_keeps_question_order() -> None:
    assert compare_region_pairs(["청주", "충북", "천안"]) == [("청주", "충북"), ("천안", "충남")]
    assert find_compare_regions("세종이랑 대전이랑 세종 경쟁률 비교") == ("세종", "대전")


def test_rule_destination_removal_keeps_compare_region_with_same_name() -> None:
    # 통근지 표기는 통근 낱말에 붙은 출현만 지운다('직장은 세종'의 세종만)
    question = "세종이랑 대전 신혼부부 경쟁률 비교해줘. 직장은 세종"
    assert without_destination(question, "세종").startswith("세종이랑 대전")
    assert "직장은 세종" not in without_destination(question, "세종")
    # 규칙 경로는 비교 표현이 질문 끝이어야 해서 이 꼴은 놓친다(LLM 경로 몫). 앞에 오면 잡는다.
    assert RuleBasedExtractor().extract(question).compare_regions == ()
    leading = "직장은 세종인데 세종이랑 대전 신혼부부 경쟁률 비교해줘"
    assert RuleBasedExtractor().extract(leading).compare_regions == ("세종", "대전")
    # '대전으로 출퇴근'의 대전은 지운다 → '세종이랑 대전' 묶음이 생기지 않는다
    commute = "세종이랑 대전으로 출퇴근하는 맞벌이인데 세종 신혼부부 경쟁률이 더 높아?"
    assert "대전" not in without_destination(commute, "대전")
    assert find_compare_regions(commute) == ()  # 지우지 않아도 묶음 뒤가 질문 끝 꼴이 아니다


# ---------------------------------------------------------------------------
# 조건 추출 — LLM 경로 (LLM이 낸 compare_regions만 쓴다)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "세종이랑 대전 신혼부부 특별공급 경쟁률 비교해줘",
        "세종이 대전보다 경쟁률 높아?",
        *NEGATED_COMPARE_QUESTIONS,
        *THAN_PREMISE_QUESTIONS,
    ],
)
@pytest.mark.parametrize("llm_region", ["세종", None])
def test_llm_empty_compare_regions_means_no_comparison(question, llm_region) -> None:
    # 질문에 무엇이 있든 LLM이 비교 지역을 비우면 비교하지 않는다(규칙으로 보충하지 않는다)
    llm = ExtractedConditions(region=llm_region, wants_competition=True)
    conditions = to_conditions(llm)
    assert conditions.compare_regions == ()
    assert conditions.region == llm_region


def test_llm_compare_regions_are_normalized() -> None:
    llm = ExtractedConditions(
        region="세종특별자치시",
        compare_regions=["세종특별자치시", "대전광역시"],
        wants_competition=True,
    )
    conditions = to_conditions(llm)
    assert conditions.compare_regions == ("세종", "대전") and conditions.region == "세종"
    # 같은 시도 키는 처음 것만, 2곳 미만이면 비운다
    same = ExtractedConditions(
        region="청주", compare_regions=["청주", "충북"], wants_competition=True
    )
    assert to_conditions(same).compare_regions == ()
    three = ExtractedConditions(
        region="청주", compare_regions=["청주", "충북", "천안"], wants_competition=True
    )
    assert to_conditions(three).compare_regions == ("청주", "천안")
    # 경쟁률 질문이 아니거나 유사 지역 비교면 지역 비교가 아니다
    plain = ExtractedConditions(region="세종", compare_regions=["세종", "대전"])
    assert to_conditions(plain).compare_regions == ()
    similar = ExtractedConditions(
        region="세종", compare_regions=["세종", "대전"], wants_similar_regions=True
    )
    assert to_conditions(similar).compare_regions == ()
    # LLM이 주 지역을 비웠으면 첫 비교 지역이 region이다
    blank = ExtractedConditions(compare_regions=["서울", "부산"], wants_competition=True)
    filled = to_conditions(blank)
    assert filled.compare_regions == ("서울", "부산") and filled.region == "서울"


def test_llm_main_region_is_never_changed() -> None:
    # 첫 비교 지역이 주 지역과 다르면 주 지역을 앞으로 (나머지 순서는 유지)
    second = ExtractedConditions(
        region="부산", compare_regions=["서울", "부산", "대구"], wants_competition=True
    )
    moved = to_conditions(second)
    assert moved.region == "부산" and moved.compare_regions == ("부산", "서울", "대구")
    # 같은 시도 키면 그 자리를 주 지역 표기로 (청주 → 충북)
    province = ExtractedConditions(
        region="충북", compare_regions=["천안", "청주"], wants_competition=True
    )
    kept = to_conditions(province)
    assert kept.region == "충북" and kept.compare_regions == ("충북", "천안")
    # 주 지역이 비교 지역에 없으면 모순인 출력 → 단일 지역 질문으로
    contradiction = ExtractedConditions(
        region="세종", compare_regions=["서울", "부산"], wants_competition=True
    )
    single = to_conditions(contradiction)
    assert single.region == "세종" and single.compare_regions == ()


def test_overrides_keep_region_and_compare_regions_consistent() -> None:
    base = cond("세종", "대전")
    assert apply_overrides(base, {"region": "부산"}).compare_regions == ()  # 지역만 고치면 하나로
    changed = apply_overrides(base, {"compare_regions": ["서울", "부산"]})
    assert changed.compare_regions == ("서울", "부산") and changed.region == "서울"
    assert apply_overrides(base, {"wants_competition": False}).compare_regions == ()
    # region과 compare_regions를 함께 줘도 region은 첫 비교 지역으로 맞춘다
    both = apply_overrides(base, {"region": "부산", "compare_regions": ["서울", "부산"]})
    assert both.compare_regions == ("서울", "부산") and both.region == "서울"


# ---------------------------------------------------------------------------
# 경쟁률 서비스
# ---------------------------------------------------------------------------


def test_each_region_is_computed_separately_without_similar_regions() -> None:
    result = service().compare(cond("세종", "대전"))
    assert result.compare_regions == ("세종", "대전")
    assert result.regions == ("세종", "대전")
    by_region = {g.scope.region: g.result for g in result.groups}
    assert set(by_region) == {"세종", "대전"}
    assert by_region["세종"].included_notice_ids == ("s1", "s2", "s3")
    assert by_region["대전"].included_notice_ids == ("d1", "d2")
    for g in result.groups:
        assert g.result.regions == (g.scope.region,)  # 울산으로 넓히지 않는다
        assert g.result.expansion_reason is None
    assert by_region["대전"].sample_size == 2
    assert any("지역마다 따로 계산" in n for n in result.notes)
    assert any("'대전 신혼부부 특별공급'" in n and "넓히지 않았습니다" in n for n in result.notes)


def test_small_sample_scope_is_flagged_not_expanded() -> None:
    result = service().compare(cond("세종", "대전"))
    small = [g.scope.region for g in result.groups if getattr(g.result, "below_min_samples", False)]
    assert small == ["대전"]  # 2건 < 기준 3건: 표시만 하고 울산으로 넓히지 않는다


def test_region_comparison_is_reconciled_against_raw_values() -> None:
    raw = InMemoryCompetitionData(
        [r if r.notice_id != "d2" else replace(r, applicant_count=11) for r in RECORDS]
    )
    with pytest.raises(ReconcileError):
        service(raw=raw).compare(cond("세종", "대전"))


def test_regions_over_the_cap_are_named_in_a_note() -> None:
    svc = service(settings=CompetitionSettings(max_compare_regions=2))
    result = svc.compare(cond("세종", "대전", "부산"))
    assert result.compare_regions == ("세종", "대전")
    assert any("최대 2곳" in n and "부산" in n for n in result.notes)
    with pytest.raises(ValueError):
        CompetitionSettings(max_compare_regions=1)


def test_city_names_compare_their_provinces_with_note() -> None:
    records = [
        rec("c1", "충북", date(2025, 5, 1), NEWLYWED, 10, 30),
        rec("n1", "충남", date(2025, 6, 1), NEWLYWED, 10, 5),
    ]
    result = service(records).compare(cond("청주", "천안"))
    assert result.compare_regions == ("충북", "충남")
    assert any("시도 단위로만" in n for n in result.notes)
    # 같은 시도로 겹치면 한 지역 비교
    single = service(records).compare(cond("청주", "충북"))
    assert single.regions == ("충북",) and not single.compare_regions


# ---------------------------------------------------------------------------
# 검증·카드
# ---------------------------------------------------------------------------


def test_region_result_passes_validation_and_card_shows_regions() -> None:
    conditions = cond("세종", "대전", types=(NEWLYWED, NEWBORN))
    result, card = card_for(conditions)
    assert validate_competition(result, conditions) == []
    assert validate_competition_groups(result, conditions) == []
    assert card.status == CardStatus.OK
    assert card.compare_regions == ["세종", "대전"]
    assert card.basis.startswith("기준: 세종 · ")
    newlywed = [g for g in card.groups if g.label == NEWLYWED]
    assert [(g.compare_region, g.small_sample) for g in newlywed] == [
        ("세종", False),
        ("대전", True),
    ]
    # MCP 출력(직렬화)도 같은 지역 참고를 싣는다 (기간 안내만 도구 인자 표현으로 바뀐다)
    mcp = competition_fields(result)
    assert mcp["notes"][0] == card.notes[0]
    assert "whole_period" in mcp["notes"][1] and "넓히지 않았습니다" in mcp["notes"][1]


def test_validation_catches_group_from_an_unrequested_region() -> None:
    conditions = cond("세종", "대전")
    result = service().compare(conditions)
    first = result.groups[0]
    leaked = replace(first, result=replace(first.result, regions=("울산",)))
    tampered = replace(result, groups=(leaked, *result.groups[1:]))
    assert validate_competition_groups(tampered, conditions) != []
    other = replace(first, scope=replace(first.scope, region="부산"))
    assert validate_competition_groups(
        replace(result, groups=(other, *result.groups[1:])), conditions
    )


# ---------------------------------------------------------------------------
# 답변 첫 문장
# ---------------------------------------------------------------------------


def test_lead_states_each_region_and_which_is_higher_with_small_sample_caveat() -> None:
    ai = answer_input(cond("세종", "대전"))
    lead = ai.competition_lead_lines[0]
    assert lead.startswith("신혼부부 특별공급 경쟁률은 세종 2.17대 1(공고 3건, 2025.03 ~ 2026.05)")
    assert "대전 3.67대 1(공고 2건" in lead
    assert "대전이 세종보다 높지만" in lead and "표본이 적어 참고용" in lead
    assert [(r.region, r.label) for r in ai.lead_requirements] == [
        ("세종", NEWLYWED),
        ("대전", NEWLYWED),
    ]
    assert validate_draft(fallback_draft(ai), ai) == []


def test_lead_names_regions_without_comparable_notices() -> None:
    ai = answer_input(cond("세종", "대전", "부산", types=(NEWBORN,)))
    assert ai.competition_lead_lines == (
        "신생아 특별공급 경쟁률은 세종 5.00대 1(공고 1건, 2026.05, 표본 적음)입니다.",
        "대전·부산은 신생아 특별공급 비교 가능한 공고가 없습니다.",
    )
    assert [r.region for r in ai.lead_requirements] == ["세종"]
    assert validate_draft(fallback_draft(ai), ai) == []


def test_lead_does_not_rank_equal_ratios() -> None:
    records = [
        *[rec(f"a{i}", "서울", date(2025, i, 1), NEWLYWED, 10, 20) for i in (1, 2, 3)],
        *[rec(f"b{i}", "부산", date(2025, i, 1), NEWLYWED, 10, 20) for i in (1, 2, 3)],
    ]
    lead = answer_input(cond("서울", "부산"), service(records)).competition_lead_lines[0]
    assert "같습니다" in lead and "높습니다" not in lead


def test_three_regions_name_the_highest() -> None:
    records = [
        *[rec(f"a{i}", "서울", date(2025, i, 1), NEWLYWED, 10, 90) for i in (1, 2, 3)],
        *[rec(f"b{i}", "부산", date(2025, i, 1), NEWLYWED, 10, 10) for i in (1, 2, 3)],
        *[rec(f"c{i}", "경기", date(2025, i, 1), NEWLYWED, 10, 40) for i in (1, 2, 3)],
    ]
    lead = answer_input(cond("서울", "부산", "경기"), service(records)).competition_lead_lines[0]
    assert lead.endswith("로 서울이 가장 높습니다.")


def _lead_citations(ai: AnswerInput) -> list[int]:
    return list(ai.competition_lead_citations[0])


def test_region_swapped_values_are_mislabels() -> None:
    ai = answer_input(cond("세종", "대전"))
    swapped = (
        "신혼부부 특별공급 경쟁률은 세종 3.67대 1(공고 2건, 2025.03 ~ 2026.05), 대전 2.17대 1"
        "(공고 3건, 2025.04 ~ 2026.01)입니다."
    )
    problems = validate_draft(draft((swapped, _lead_citations(ai))), ai)
    assert "ratio_mislabel" in problems


@pytest.mark.parametrize(
    "sentence",
    [
        "신혼부부 특별공급 경쟁률은 2.17대 1(공고 3건, 2025.03 ~ 2026.05)인 세종보다 "
        "3.67대 1(공고 2건, 2025.04 ~ 2026.01)인 대전이 높습니다.",
        "신혼부부 특별공급 경쟁률은 2.17대 1인 세종(공고 3건, 2025.03 ~ 2026.05)과 "
        "3.67대 1인 대전(공고 2건, 2025.04 ~ 2026.01)입니다.",
    ],
)
def test_region_named_after_its_value_is_paired_with_that_value(sentence) -> None:
    ai = answer_input(cond("세종", "대전"))
    problems = validate_draft(draft((sentence, _lead_citations(ai))), ai)
    assert "ratio_mislabel" not in problems
    assert "missing_competition_lead" not in problems
    # 같은 꼴에서 값을 뒤바꾸면 여전히 잡는다
    swapped = sentence.replace("2.17대 1", "X").replace("3.67대 1", "2.17대 1")
    swapped = swapped.replace("X", "3.67대 1")
    assert "ratio_mislabel" in validate_draft(draft((swapped, _lead_citations(ai))), ai)


def test_lead_with_only_the_first_region_is_missing() -> None:
    ai = answer_input(cond("세종", "대전"))
    sejong = next(r for r in ai.lead_requirements if r.region == "세종")
    only_first = "신혼부부 특별공급 경쟁률은 세종 2.17대 1(공고 3건, 2025.03 ~ 2026.05)입니다."
    problems = validate_draft(draft((only_first, sorted(sejong.ids))), ai)
    assert "missing_competition_lead" in problems
