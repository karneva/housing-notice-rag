"""넓은 질문의 지역 공고 목록 ('세종 청약 일정 알려줘', '요즘 세종에서 분양하는 아파트 뭐 있어?').

가짜 도구만 쓴다(네트워크·LLM 없음).
- 질문 꼴(asks_notice_list)과 목록 모드 판정(notice_list_mode): 공급 유형·경쟁률·통근·자격·
  공고 지정·이름 힌트·범위 밖 주제·기간이 있으면 예전 흐름이다.
- 그래프: 이름 해석기의 list_published(region, limit)로 목록을 받고, 목록 공고의 일정 표를
  근거 도구 한 번(EvidenceQuery.schedule)에 읽는다. 신청 자격 조항 검색은 하지 않는다.
- 카드: listed_notices·listed_total·listed_summary. 목록이 없으면 JSON에 이 키가 없다.
- 답변: 첫 문장은 '공고 목록' 근거를 인용한 목록 안내, 이어서 공고마다 한 문장
  (missing_list_lead, repair_list_lead). 대체 답변은 원문 일정 칸을 그대로 옮긴다.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    ANSWER_INSTRUCTIONS,
    LIST_FORM,
    LIST_SCHEDULE_MISMATCH,
    LIST_STATUS_NOTE,
    LIST_STATUS_NOTE_MISSING,
    NOTICE_LIST_TITLE,
    REPAIRABLE,
    SCHEDULE_TOPIC,
    SUPPLY_TYPE_HINT,
    AnswerDraft,
    DraftDone,
    build_answer_input,
    compose_answer,
    fallback_answer,
    list_lead_missing,
    list_schedule_mismatches,
    list_status_note_missing,
    notice_list_summary,
    repair_list_lead,
    repair_list_schedule,
    repair_list_status_note,
    schedule_cells,
    validate_draft,
    with_asked,
)
from housing_rag.agent.cards import NoticeChecklistCard
from housing_rag.agent.conditions import (
    RuleBasedExtractor,
    asks_notice_list,
    asks_self_application,
)
from housing_rag.agent.fakes import FakeCommuteTool, FakeCompetitionTool, FakeDataVersionTool
from housing_rag.agent.graph import (
    LIST_SCHEDULE_FAILED,
    TOOL_EVIDENCE,
    TOOL_NOTICE_LIST,
    AgentSettings,
    AskGraph,
    ToolCallRecord,
    answer_focus,
    notice_list_mode,
    tool_call_listener,
)
from housing_rag.domain import (
    CardStatus,
    Citation,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    EvidenceQuery,
    NoticeCandidate,
    NoticeReference,
    NoticeReferenceStatus,
    QueryConditions,
    search_evidence_batch,
)

FAST = AgentSettings(tool_timeout_s=0.3, extractor_timeout_s=0.3, request_budget_s=3.0)
AS_OF = date(2026, 12, 4)
WINDOW = (date(2025, 12, 5), date(2026, 12, 4))
UNUSED_COMPETITION = CompetitionResult(
    regions=("세종",),
    expansion_reason=None,
    included_notice_ids=(),
    total_supply=0,
    total_applicants=0,
    aggregate_ratio=None,
    per_notice_ratios={},
    exclusions=(),
    sample_size=0,
)

# 실제 1쪽 일정 표 청크 꼴 (2026000572)
SCHEDULE_TEXT = (
    "열: 입주자모집공고일 | 특별공급 접수일 | 일반공급 1순위 접수일 | 일반공급 2순위 접수일 | "
    "당첨자발표일 | 서류접수 | 계약체결\n구분: 일정 | 입주자모집공고일: 2026.11.27.(금) | "
    "특별공급 접수일: 2026.12.07.(월) | 일반공급 1순위 접수일: 2026.12.08.(화) | "
    "일반공급 2순위 접수일: 2026.12.09.(수) | 당첨자발표일: 2026.12.17.(목) | "
    "서류접수: 2026.12.19.(토)~ 2026.12.25.(금,성탄절) | 계약체결: 2026.12.29.(화)~ 2026.12.31.(목)"
)
# 실제 5쪽 '2-■3' 표 꼴 (2026000029): 키에 '접수일'이 없고 방법 행(날짜 없음)이 뒤따른다
METHOD_ROWS_TEXT = (
    "■ 청약 및 계약 등 주요일정을 안내해 드립니다.\n열: 특별공급 | 일반공급 1순위 | "
    "일반공급 2순위 | 당첨자발표 | 서류접수 | 계약체결\n구 분: 일 정 | 특별공급: 2026.03.18.(수) | "
    "일반공급 1순위: 2026.03.19.(목) | 일반공급 2순위: 2026.03.20.(금) | "
    "당첨자발표: 2026.03.26.(목) | "
    "서류접수: 2026.03.27.(금)~ 2026.04.06.(월) | 계약체결: 2026.04.07.(화)~ 2026.04.09.(목)\n"
    "구 분: 방 법 | 특별공급: ▪ (PC·모바일) 청약홈(09:00 ~ 17:30) | "
    "당첨자발표: ▪ (PC·모바일) 청약홈"
)
# 칸 구분 없이 편 표 (2026000419): 옮길 칸이 없다
FLAT_TEXT = (
    "■ 청약 및 계약 등 주요일정을 안내해 드립니다.\n구 분 특별공급 일반공급 1순위 당첨자발표 "
    "2026.09.23.(수) 2026.10.05.(월) 일 정 2026.09.14.(월) 2026.09.15.(화)"
)


def _cand(nid: str, name: str, region: str, day: date) -> NoticeCandidate:
    return NoticeCandidate(nid, name, region, day, True)


SEJONG = (
    _cand("2026000570", "세종스마트시티 엘 수자인(L6블록)", "세종", date(2026, 11, 27)),
    _cand("2026000572", "세종스마트시티 엘 수자인(L8블록)", "세종", date(2026, 11, 27)),
    _cand("2026000323", "세종 우미 린 센터파크", "세종", date(2026, 7, 31)),
)
CHUNGBUK = tuple(
    _cand(f"20260004{n:02d}", f"청주 단지 {n}", "충북", date(2026, 10, n)) for n in range(1, 8)
)


def _schedule_citation(nid: str, text: str = SCHEDULE_TEXT) -> Citation:
    return Citation(
        nid,
        f"applyhome-{nid}-1",
        1,
        1,
        "",
        text,
        valid_from_version=1,
        document_kind=DocumentKind.ORIGINAL,
    )


class ListResolver:
    """이름 해석기 + 선택 메서드 list_published·indexed_window."""

    def __init__(
        self,
        by_region: dict[str | None, tuple[NoticeCandidate, ...]],
        ref: NoticeReference | None = None,
    ) -> None:
        self.by_region = by_region
        self.ref = ref or NoticeReference()
        self.list_calls: list[tuple[str | None, int]] = []

    def resolve(self, question: str) -> NoticeReference:
        return self.ref

    def list_published(
        self, region: str | None, limit: int
    ) -> tuple[tuple[NoticeCandidate, ...], int]:
        self.list_calls.append((region, limit))
        found = self.by_region.get(region, ())
        return found[:limit], len(found)

    def indexed_window(self) -> tuple[date, date]:
        return WINDOW


class FailingListResolver(ListResolver):
    """list_published가 예외를 내거나(error) 시간 초과로 늦거나(delay_s) 형식이 틀린 값을 준다."""

    def __init__(
        self, *, error: bool = False, delay_s: float = 0.0, bad_value: bool = False
    ) -> None:
        super().__init__({"세종": SEJONG})
        self.error = error
        self.delay_s = delay_s
        self.bad_value = bad_value

    def list_published(self, region: str | None, limit: int) -> Any:
        self.list_calls.append((region, limit))
        if self.error:
            raise RuntimeError("세종 청약 일정 알려줘")  # 메시지는 기록에 남지 않아야 한다
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.bad_value:
            return ["not", "a", "tuple"]
        return SEJONG, len(SEJONG)


class PlainResolver:
    """list_published가 없는 이름 해석기 (예전 구현)."""

    def resolve(self, question: str) -> NoticeReference:
        return NoticeReference()


class ScheduleEvidence:
    """search와 schedule 읽기를 모두 남긴다. without: 일정 표가 없는 공고."""

    def __init__(self, *, without: frozenset[str] = frozenset(), error: bool = False) -> None:
        self.searches: list[str] = []
        self.schedule_calls: list[tuple[tuple[str, ...], int]] = []
        self.without = without
        self.error = error
        self._lock = threading.Lock()

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        with self._lock:
            self.searches.append(query)
        return []

    def schedule(self, notice_ids: Any, k: int = 1) -> list[Citation]:
        with self._lock:
            self.schedule_calls.append((tuple(notice_ids), k))
        if self.error:
            raise RuntimeError("db down")
        return [_schedule_citation(n) for n in notice_ids if n not in self.without]


def make_graph(resolver: Any, evidence: ScheduleEvidence) -> AskGraph:
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=evidence,
        competition=FakeCompetitionTool(UNUSED_COMPETITION),
        commute=FakeCommuteTool(CommuteResult("정부세종청사", ())),
        settings=FAST,
        data_version=FakeDataVersionTool(AS_OF),
        resolver=resolver,
    )


def _checklist(result: Any) -> NoticeChecklistCard:
    return next(c for c in result.cards if isinstance(c, NoticeChecklistCard))


async def _run(question: str, resolver: Any, evidence: ScheduleEvidence) -> Any:
    graph = make_graph(resolver, evidence)
    try:
        return await graph.run(question)
    finally:
        graph.close()


def _answer_input(question: str, result: Any) -> Any:
    ai = build_answer_input(result.cards, AS_OF)
    return with_asked(ai, answer_focus(question, result.conditions))


def _as_draft(answer: Any) -> AnswerDraft:
    return AnswerDraft(
        sentences=[
            {"section": s.section, "text": s.text, "citations": s.citations}
            for s in answer.sentences
        ],
        missing_info=list(answer.missing_info),
    )


# --- 질문 꼴 ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "question",
    [
        "세종 청약 일정 알려줘",  # n021
        "요즘 세종에서 분양하는 아파트 뭐 있어?",  # n022
        "세종에 지금 청약 가능한 단지 어디 있어요?",
        "경기 공고 목록 보여줘",
        "대전에서 모집 중인 공고 있어?",
        # '(청약|분양) 가능한/중인 (아파트|단지|곳) 있…' 꼴
        "광주에 요즘 청약 가능한 아파트 있어?",
        "부산 분양 중인 단지 있나요?",
        "강원에 청약 가능한 곳 있을까?",
        "부산에 청약할 수 있는 단지 있습니까?",
    ],
)
def test_broad_list_questions_are_recognized(question: str) -> None:
    assert asks_notice_list(question)


@pytest.mark.parametrize(
    "question",
    [
        "번암리 리치빌 3차는 몇 세대 공급하는 거예요?",  # q020
        "2027년에 세종에서 분양 예정인 아파트 있어요?",  # q067 (향후 분양 계획)
        "세종 신혼부부 특별공급 경쟁률 알려줘",
        "정부세종청사까지 버스로 30분 안에 가는 단지 뭐 있어?",
        "엘 수자인 L6 분양가 얼마예요?",
    ],
)
def test_other_questions_are_not_list_questions(question: str) -> None:
    assert not (
        asks_notice_list(question)
        and notice_list_mode(question, RuleBasedExtractor().extract(question), None)
    )


@pytest.mark.parametrize(
    "question",
    [
        "세종 경쟁률 높은 분양 아파트 뭐 있어?",  # 경쟁률
        "신혼부부 특공 있는 세종 아파트 뭐 있어?",  # 공급 유형: 목록이 유형을 걸러 주지 못한다
        "세종 분양가 얼마인 아파트 뭐 있어?",  # 일정 말고 다른 공고 사실 주제
        "2027년 세종 청약 일정 알려줘",  # 기간
        "맞벌이인데 세종에서 분양하는 아파트 뭐 있어?",  # 가구 사정
        "세종에서 분양하는 아파트 뭐 있어? 나 당첨될 수 있어?",  # 자격·당첨 여부
        # 본인이 신청·청약할 수 있는 공고 (1인칭 + 신청·청약·가능·자격): 목록은 자격을 걸러 주지
        # 못한다
        "내가 신청할 수 있는 세종 아파트 뭐 있어?",
        "세종에 나 청약 가능한 아파트 뭐 있어?",
        "세종 분양 아파트 뭐 있어? 내가 넣을 수 있는 걸로",
        "광주에 제가 청약 가능한 아파트 있나요?",
        "저희가 넣을 수 있는 강원 아파트 뭐 있어?",
        # 공고 조항(서류·신청 방법·당첨자 선정): 목록 분기는 일정 표만 읽는다
        "세종 청약 일정 알려줘 서류는 뭐 필요해?",
        "세종 분양하는 아파트 뭐 있어? 신청 방법도",
        "세종 분양하는 아파트 뭐 있어? 당첨자 선정 방식은?",
        # 목록이 걸러 주지 못하는 조건: 주택형·주택 유형·여러 시도·상대 기간
        "세종 84타입 분양하는 아파트 뭐 있어?",
        "세종 84A 분양하는 아파트 뭐 있어?",
        "세종 행복주택 모집 일정 알려줘",
        "세종 임대 아파트 모집 중인 곳 있어?",
        "세종 국민임대 공고 목록 보여줘",
        "세종 공공분양 일정 알려줘",
        "세종 민간 분양하는 아파트 뭐 있어?",
        "세종이랑 대전 분양 일정 알려줘",
        "이번 달 세종 청약 일정 알려줘",
        "다음 주 세종 청약 일정 알려줘",
        "12월 세종 청약 일정 알려줘",
        # 통근: 통근지·통근 낱말·경로 낱말·걸리는 시간
        "정부세종청사까지 버스로 30분 안에 가는 단지 뭐 있어?",
        "직장이 대전역 근처인데 세종에서 분양하는 아파트 뭐 있어?",
        "세종으로 출퇴근하기 좋은 분양 아파트 뭐 있어?",
    ],
)
def test_list_mode_excludes_questions_the_list_cannot_answer(question: str) -> None:
    conditions = RuleBasedExtractor().extract(question)
    assert asks_notice_list(question)  # 질문 꼴은 목록이다: 제외 조건이 가른다
    assert not notice_list_mode(question, conditions, None)


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("내가 신청할 수 있는 세종 아파트 뭐 있어?", True),
        ("세종에 나 청약 가능한 아파트 뭐 있어?", True),
        ("우리 가족이 신청할 수 있는 부산 단지 있어?", True),
        ("저도 자격 되는 단지 있나요?", True),
        ("세종에 지금 청약 가능한 단지 어디 있어요?", False),  # 1인칭 없음
        ("내가 궁금한 건 세종 분양 아파트야", False),  # 신청·청약·가능·자격 없음
        ("하나만 더, 강원 청약 일정 알려줘", False),
        ("우리은행 청약통장으로 신청 가능한가요?", False),  # '우리은행'은 1인칭이 아니다
        # 신청자 조건: 목록은 이 조건으로 거르지 못한다
        ("1주택자도 청약 가능한 단지 있나요?", True),
        ("다주택자 청약 가능한 곳 있어?", True),
        ("외국인도 청약 가능한 아파트 있어?", True),
        ("미성년자도 청약 가능한 곳 있을까?", True),
        ("부산에 1주택자도 청약 가능한 아파트 있어?", True),
        ("직장인도 넣을 수 있는 단지 뭐 있어?", True),
        ("경기도 청약 가능한 아파트 있어?", False),  # '경기도'는 신청자가 아니다
        ("부산 분양 중인 단지 있나요?", False),
    ],
)
def test_asks_self_application(question: str, expected: bool) -> None:
    assert asks_self_application(question) is expected


def test_list_mode_excludes_a_commute_destination_from_the_extractor() -> None:
    # LLM 추출기가 통근지만 뽑았고(wants_commute 없음) 질문 글에 통근 낱말이 없어도 뺀다
    q = "세종 청약 일정 알려줘"
    conditions = RuleBasedExtractor().extract(q)
    assert notice_list_mode(q, conditions, None)
    with_destination = replace(conditions, commute_destination="정부세종청사")
    assert not notice_list_mode(q, with_destination, None)


@pytest.mark.parametrize(
    "question",
    [
        "세종 청약 일정 알려줘",  # n021
        "요즘 세종에서 분양하는 아파트 뭐 있어?",  # n022
        "세종에 지금 청약 가능한 단지 어디 있어요?",
        "충북 청주 분양 일정 알려줘",  # 시와 그 시도는 한 지역이다
        "경기 공고 목록 보여줘",
        "광주에 요즘 청약 가능한 아파트 있어?",  # 1인칭이 없으면 목록이다
        "부산 분양 중인 단지 있나요?",
        "하나만 더, 강원 청약 일정 알려줘",  # '나'가 다른 낱말의 일부다
    ],
)
def test_list_mode_keeps_plain_list_questions(question: str) -> None:
    assert notice_list_mode(question, RuleBasedExtractor().extract(question), None)


def test_list_mode_excludes_resolved_and_name_hint_questions() -> None:
    # 단지 이름이 있는 질문('엘 수자인 L6 청약 일정 알려줘')은 이름 해석 결과로 가른다
    q = "세종 청약 일정 알려줘"
    conditions = RuleBasedExtractor().extract(q)
    assert notice_list_mode(q, conditions, None)
    assert notice_list_mode(q, conditions, NoticeReference())
    assert not notice_list_mode(q, conditions, NoticeReference(name_hint=True))
    resolved = NoticeReference(NoticeReferenceStatus.RESOLVED, (SEJONG[0],))
    assert not notice_list_mode(q, conditions, resolved)


# --- 근거 읽기 계약 (domain) --------------------------------------------------------------


def test_schedule_query_is_exclusive_and_read_by_name() -> None:
    scoped = QueryConditions(notice_ids=("N1", "N2"))
    assert EvidenceQuery("", scoped, 1, schedule=True).read_kind == "schedule"
    assert EvidenceQuery("", scoped, 1, income_table=True).read_kind == "income_table"
    assert EvidenceQuery("q", scoped, 1).read_kind is None
    with pytest.raises(ValueError):
        EvidenceQuery("", scoped, 1, income_table=True, schedule=True)
    with pytest.raises(ValueError):
        EvidenceQuery("", scoped, 1, correction_box=True, schedule=True)

    evidence = ScheduleEvidence(without=frozenset({"N2"}))
    [found, empty] = search_evidence_batch(
        evidence,  # type: ignore[arg-type]
        [
            EvidenceQuery("", scoped, 1, schedule=True),
            EvidenceQuery("", QueryConditions(), 1, schedule=True),  # 공고 없음 → 빈 결과
        ],
    )
    assert [c.notice_id for c in found] == ["N1"] and empty == []
    assert evidence.schedule_calls == [(("N1", "N2"), 1)] and evidence.searches == []


# --- 그래프 -------------------------------------------------------------------------------


async def test_broad_question_lists_region_notices_with_one_schedule_read() -> None:
    q = "세종 청약 일정 알려줘"
    resolver = ListResolver({"세종": SEJONG})
    evidence = ScheduleEvidence(without=frozenset({"2026000323"}))
    result = await _run(q, resolver, evidence)

    assert resolver.list_calls == [("세종", 5)]
    assert evidence.schedule_calls == [(tuple(c.notice_id for c in SEJONG), 1)]
    assert evidence.searches == []  # 신청 자격 조항 검색은 하지 않는다
    assert [t.tool for t in result.tools_called].count(TOOL_EVIDENCE) == 1

    card = _checklist(result)
    assert card.status is CardStatus.OK and card.message is None
    assert [n.notice_id for n in card.listed_notices] == [c.notice_id for c in SEJONG]
    assert card.listed_notices[0].name == SEJONG[0].name
    assert card.listed_notices[0].notice_date == date(2026, 11, 27)
    assert card.listed_total == 3
    assert card.listed_summary == [
        "세종에서 이 서비스 데이터(공고일 2025.12.05 ~ 2026.12.04)에 있는 분양 공고는 3건입니다.",
        LIST_STATUS_NOTE,
    ]
    assert {e.notice_id for e in card.evidence} == {"2026000570", "2026000572"}
    assert all(e.topic == SCHEDULE_TOPIC for e in card.evidence)
    assert SUPPLY_TYPE_HINT not in card.to_confirm


async def test_list_answer_fallback_copies_schedule_cells_and_passes_checks() -> None:
    q = "세종 청약 일정 알려줘"
    result = await _run(
        q, ListResolver({"세종": SEJONG}), ScheduleEvidence(without=frozenset({"2026000323"}))
    )
    ai = _answer_input(q, result)
    assert ai.asked_form == LIST_FORM
    list_source = next(s for s in ai.sources if s.title == NOTICE_LIST_TITLE)
    assert ai.notice_list_source == list_source.id
    assert [nid for nid, _ in ai.notice_list_items] == [c.notice_id for c in SEJONG]

    # LLM 입력의 '공고 목록' 근거에도 접수 가능 여부 안내가 있다
    assert LIST_STATUS_NOTE in list_source.text

    fb = fallback_answer(ai, "timeout")
    texts = [s.text for s in fb.sentences]
    assert texts[0].startswith("세종에서 이 서비스 데이터(공고일 2025.12.05 ~ 2026.12.04)")
    assert list_source.id in fb.sentences[0].citations
    assert texts[1] == LIST_STATUS_NOTE  # 목록 안내 줄의 고정 문장 (날짜 추론 없음)
    assert "공고 2026000570" in texts[2]
    # 칸끼리는 '; '로 잇는다 (값 안의 쉼표와 구분)
    assert (
        "특별공급 접수일 2026.12.07.(월); 일반공급 1순위 접수일 2026.12.08.(화); "
        "당첨자발표일 2026.12.17.(목)"
    ) in texts[2]
    assert "2순위" not in texts[2] and "계약" not in texts[2]
    # 일정 표가 없는 공고는 목록 줄만
    assert texts[4] == "세종 우미 린 센터파크: 공고 2026000323, 모집공고일 2026.07.31."
    assert validate_draft(_as_draft(fb), ai) == []


async def test_province_without_region_lists_nationwide_and_says_how_many_are_left() -> None:
    q = "요즘 분양하는 아파트 뭐 있어?"
    nationwide = SEJONG + CHUNGBUK
    resolver = ListResolver({None: nationwide})
    result = await _run(q, resolver, ScheduleEvidence())
    assert resolver.list_calls == [(None, 5)]
    card = _checklist(result)
    assert card.listed_total == len(nationwide) and len(card.listed_notices) == 5
    assert card.listed_summary[0].startswith("전국에서 이 서비스 데이터")
    assert card.listed_summary[1].startswith("아래는 모집공고일이 최근인 5건이고, 나머지 5건은")
    assert card.listed_summary[-1] == LIST_STATUS_NOTE


async def test_city_question_lists_the_whole_province_and_says_so() -> None:
    resolver = ListResolver({"충북": CHUNGBUK})
    result = await _run("청주 분양 일정 알려줘", resolver, ScheduleEvidence())
    assert resolver.list_calls == [("충북", 5)]
    card = _checklist(result)
    assert card.listed_summary[0].startswith("충북에서 이 서비스 데이터")
    assert "요청 지역: 청주" in card.listed_summary[1]


async def test_schedule_read_failure_keeps_the_list() -> None:
    result = await _run(
        "세종 청약 일정 알려줘", ListResolver({"세종": SEJONG}), ScheduleEvidence(error=True)
    )
    card = _checklist(result)
    assert card.status is CardStatus.OK and card.message == LIST_SCHEDULE_FAILED
    assert len(card.listed_notices) == 3 and card.evidence == []
    ai = _answer_input("세종 청약 일정 알려줘", result)
    assert validate_draft(_as_draft(fallback_answer(ai, "timeout")), ai) == []


@pytest.mark.parametrize(
    "resolver",
    [
        PlainResolver(),
        ListResolver({}),
        ListResolver({"세종": SEJONG}, NoticeReference(name_hint=True)),
    ],
    ids=["no-method", "empty", "name-hint"],
)
async def test_without_a_list_the_old_flow_runs(resolver: Any) -> None:
    q = "세종 청약 일정 알려줘"
    evidence = ScheduleEvidence()
    result = await _run(q, resolver, evidence)
    assert evidence.schedule_calls == [] and evidence.searches  # 예전 근거 검색
    card = _checklist(result)
    assert card.listed_notices == [] and card.listed_total is None
    assert "listed_notices" not in json.dumps(card.model_dump(mode="json"))
    ai = _answer_input(q, result)
    assert ai.notice_list_source is None and ai.asked_form != LIST_FORM
    assert NOTICE_LIST_TITLE not in ai.for_prompt().prompt_payload()


@pytest.mark.parametrize(
    ("resolver", "error_type"),
    [
        (FailingListResolver(error=True), "RuntimeError"),
        (FailingListResolver(delay_s=1.0), "timeout"),
        (FailingListResolver(bad_value=True), "invalid_result"),
    ],
    ids=["error", "timeout", "bad-value"],
)
async def test_list_failure_is_recorded_without_the_question_and_falls_back(
    resolver: FailingListResolver, error_type: str
) -> None:
    q = "세종 청약 일정 알려줘"
    records: list[ToolCallRecord] = []
    evidence = ScheduleEvidence()
    with tool_call_listener(records.append):
        result = await _run(q, resolver, evidence)
    assert resolver.list_calls == [("세종", 5)]
    failed = [r for r in records if r.tool == TOOL_NOTICE_LIST]
    assert len(failed) == 1
    assert failed[0].ok is False and failed[0].error_type == error_type
    assert q not in repr(failed[0]) and "세종" not in repr(failed[0])
    # 예전 흐름(일반 근거 검색)으로 답한다
    assert evidence.schedule_calls == [] and evidence.searches
    assert _checklist(result).listed_notices == []


async def test_empty_list_is_not_recorded_as_a_failure() -> None:
    records: list[ToolCallRecord] = []
    with tool_call_listener(records.append):
        await _run("세종 청약 일정 알려줘", ListResolver({}), ScheduleEvidence())
    assert not [r for r in records if r.tool == TOOL_NOTICE_LIST]


async def test_supply_type_question_is_not_listed() -> None:
    resolver = ListResolver({"세종": SEJONG})
    evidence = ScheduleEvidence()
    await _run("신혼부부 특공 있는 세종 아파트 뭐 있어?", resolver, evidence)
    assert resolver.list_calls == [] and evidence.schedule_calls == []


# --- 카드 직렬화 ----------------------------------------------------------------------------


def test_listing_fields_are_dropped_from_json_only_when_empty() -> None:
    plain = NoticeChecklistCard(status=CardStatus.OK)
    dumped = plain.model_dump(mode="json")
    assert not {"listed_notices", "listed_total", "listed_summary"} & dumped.keys()
    schema = NoticeChecklistCard.model_json_schema()["properties"]
    assert {"listed_notices", "listed_total", "listed_summary"} <= schema.keys()


# --- 답변 첫머리 (규칙 15) -------------------------------------------------------------------


def test_instructions_have_the_list_rule_after_the_existing_rules() -> None:
    assert "15. 공고 목록." in ANSWER_INSTRUCTIONS
    assert "list=" in ANSWER_INSTRUCTIONS
    assert ANSWER_INSTRUCTIONS.index("14. ") < ANSWER_INSTRUCTIONS.index("15. 공고 목록.")


def test_summary_lines() -> None:
    assert notice_list_summary("세종", 2, 2) == [
        "세종에서 이 서비스 데이터에 있는 분양 공고는 2건입니다.",
        LIST_STATUS_NOTE,
    ]
    lines = notice_list_summary("충북", 7, 5, WINDOW, "청주")
    assert (
        lines[1] == "공고 목록은 시도 단위로만 찾을 수 있어 충북 전체 공고입니다(요청 지역: 청주)."
    )
    assert "나머지 2건" in lines[2]
    assert lines[3] == LIST_STATUS_NOTE


def test_status_note_has_no_numbers_and_no_status_inference() -> None:
    # 숫자 검증과 겹치지 않고(숫자 없음), 접수 중·마감 같은 상태를 말하지 않는다
    assert not any(ch.isdigit() for ch in LIST_STATUS_NOTE)
    assert not any(w in LIST_STATUS_NOTE for w in ("접수 중", "마감", "예정", "진행 중"))
    assert "판단하지 않" in LIST_STATUS_NOTE and "원문에서 확인" in LIST_STATUS_NOTE


async def test_missing_list_lead_is_repaired_deterministically() -> None:
    q = "세종 청약 일정 알려줘"
    result = await _run(q, ListResolver({"세종": SEJONG}), ScheduleEvidence())
    ai = _answer_input(q, result)
    sid = ai.notice_list_source
    schedule_ids = {s.notice_id: s.id for s in ai.sources if s.topic == SCHEDULE_TOPIC}
    l8 = schedule_ids["2026000572"]
    # LLM이 목록 안내 없이 한 공고의 일정부터 말했다
    draft = AnswerDraft(
        sentences=[
            {
                "section": "요약",
                "text": "공고 2026000572의 당첨자발표일은 2026.12.17.(목)입니다.",
                "citations": [l8],
            },
            {"section": "요약", "text": "세종 공고는 3건입니다.", "citations": [sid]},
        ],
        missing_info=[],
    )
    assert list_lead_missing(draft, ai)
    assert "missing_list_lead" in validate_draft(draft, ai)

    fixed = repair_list_lead(draft, ai)
    texts = [s.text for s in fixed.sentences]
    assert texts[0] == "세종 공고는 3건입니다."  # 목록을 인용한 문장을 앞으로
    assert texts[1] == "세종스마트시티 엘 수자인(L6블록): 공고 2026000570, 모집공고일 2026.11.27."
    assert texts[2].startswith("공고 2026000572의")  # 그 공고를 말한 LLM 문장을 옮긴다
    assert texts[3].startswith("세종 우미 린 센터파크: 공고 2026000323")
    assert not list_lead_missing(fixed, ai)
    assert "missing_list_lead" not in validate_draft(fixed, ai)


async def _sejong_list_input() -> Any:
    q = "세종 청약 일정 알려줘"
    result = await _run(q, ListResolver({"세종": SEJONG}), ScheduleEvidence())
    return _answer_input(q, result)


def _good_list_draft(ai: Any, l6_text: str, l6_citations: list[int]) -> AnswerDraft:
    sid = ai.notice_list_source
    return AnswerDraft(
        sentences=[
            {"section": "요약", "text": ai.notice_list_lines[0], "citations": [sid]},
            {"section": "요약", "text": LIST_STATUS_NOTE, "citations": [sid]},
            {"section": "요약", "text": l6_text, "citations": l6_citations},
            {
                "section": "요약",
                "text": "세종스마트시티 엘 수자인(L8블록): 공고 2026000572, 모집공고일 2026.11.27.",
                "citations": [sid],
            },
            {
                "section": "요약",
                "text": "세종 우미 린 센터파크: 공고 2026000323, 모집공고일 2026.07.31.",
                "citations": [sid],
            },
        ],
        missing_info=[],
    )


async def test_schedule_of_another_notice_is_caught_and_repaired() -> None:
    ai = await _sejong_list_input()
    sid = ai.notice_list_source
    schedule_ids = {s.notice_id: s.id for s in ai.sources if s.topic == SCHEDULE_TOPIC}
    l6, l8 = schedule_ids["2026000570"], schedule_ids["2026000572"]
    # L6 문장이 L8의 일정 근거를 인용했다: 숫자는 인용 근거에 있어 숫자 검사로는 못 잡는다
    wrong = _good_list_draft(
        ai,
        "세종스마트시티 엘 수자인(L6블록): 공고 2026000570, 당첨자발표일 2026.12.17.(목).",
        [sid, l8],
    )
    assert list_schedule_mismatches(wrong, ai) == [(2, ("2026000570",))]
    assert validate_draft(wrong, ai) == [LIST_SCHEDULE_MISMATCH]
    assert LIST_SCHEDULE_MISMATCH in REPAIRABLE

    fixed = repair_list_schedule(wrong, ai)
    assert len(fixed.sentences) == len(wrong.sentences)
    replaced = fixed.sentences[2]
    assert replaced.citations == [sid, l6]  # 그 공고 자신의 일정 근거
    assert replaced.text.startswith(
        "세종스마트시티 엘 수자인(L6블록): 공고 2026000570, 모집공고일 2026.11.27, 주요 일정("
    )
    assert [s.text for s in fixed.sentences[3:]] == [s.text for s in wrong.sentences[3:]]
    assert validate_draft(fixed, ai) == []


async def test_one_sentence_with_two_listed_notices_and_a_schedule_is_split() -> None:
    ai = await _sejong_list_input()
    sid = ai.notice_list_source
    schedule_ids = {s.notice_id: s.id for s in ai.sources if s.topic == SCHEDULE_TOPIC}
    l6, l8 = schedule_ids["2026000570"], schedule_ids["2026000572"]
    both = _good_list_draft(
        ai,
        "공고 2026000570과 공고 2026000572의 당첨자발표일은 2026.12.17.(목)입니다.",
        [sid, l6, l8],
    )
    assert list_schedule_mismatches(both, ai) == [(2, ("2026000570", "2026000572"))]
    fixed = repair_list_schedule(both, ai)
    assert [s.citations for s in fixed.sentences[2:4]] == [[sid, l6], [sid, l8]]
    assert LIST_SCHEDULE_MISMATCH not in validate_draft(fixed, ai)
    # compose_answer 순서(일정 근거 → 목록 첫머리)로 고치면 통과한다
    assert validate_draft(repair_list_lead(fixed, ai), ai) == []


async def test_own_schedule_and_other_questions_are_not_mismatches() -> None:
    ai = await _sejong_list_input()
    sid = ai.notice_list_source
    l6 = next(s.id for s in ai.sources if s.topic == SCHEDULE_TOPIC and s.notice_id == "2026000570")
    good = _good_list_draft(
        ai,
        "세종스마트시티 엘 수자인(L6블록): 공고 2026000570, 당첨자발표일 2026.12.17.(목).",
        [sid, l6],
    )
    assert list_schedule_mismatches(good, ai) == []
    assert validate_draft(good, ai) == []
    assert repair_list_schedule(good, ai) == good

    # 목록 질문이 아니면 걸지 않는다
    q = "세종 신혼부부 특별공급 소득 기준"
    other = _answer_input(q, await _run(q, ListResolver({"세종": SEJONG}), ScheduleEvidence()))
    assert list_schedule_mismatches(good, other) == []


async def test_two_listed_notices_without_numbers_are_not_a_mismatch() -> None:
    # 숫자 없이 두 공고를 함께 말한 문장: 옮긴 값이 없으니 고치지 않는다 (공고 ID는 숫자로 치지
    # 않는다)
    ai = await _sejong_list_input()
    sid = ai.notice_list_source
    schedule_ids = {s.notice_id: s.id for s in ai.sources if s.topic == SCHEDULE_TOPIC}
    l6, l8 = schedule_ids["2026000570"], schedule_ids["2026000572"]
    draft = _good_list_draft(
        ai,
        "세종스마트시티 엘 수자인(L6블록): 공고 2026000570, 모집공고일 2026.11.27.",
        [sid],
    )
    closing = {
        "section": "요약",
        "text": "공고 2026000570와 공고 2026000572는 각 공고의 일정 표를 확인하세요.",
        "citations": [sid, l6, l8],
    }
    both = AnswerDraft(
        sentences=[*(s.model_dump() for s in draft.sentences), closing], missing_info=[]
    )
    assert list_schedule_mismatches(both, ai) == []
    assert validate_draft(both, ai) == []
    assert repair_list_schedule(both, ai) == both


async def test_repair_does_not_duplicate_a_deterministic_line_already_in_the_answer() -> None:
    ai = await _sejong_list_input()
    sid = ai.notice_list_source
    schedule_ids = {s.notice_id: s.id for s in ai.sources if s.topic == SCHEDULE_TOPIC}
    l6, l8 = schedule_ids["2026000570"], schedule_ids["2026000572"]
    # 대체 답변 줄을 그대로 옮긴 초안 + 두 공고의 날짜를 한 문장에 말한 맺음 문장
    base = _as_draft(fallback_answer(ai, "timeout"))
    head = [s.model_dump() for s in base.sentences if s.section == "요약"]
    closing = {
        "section": "요약",
        "text": "공고 2026000570와 공고 2026000572의 당첨자발표일은 2026.12.17.(목)입니다.",
        "citations": [sid, l6, l8],
    }
    draft = AnswerDraft(sentences=[*head, closing], missing_info=[])
    assert list_schedule_mismatches(draft, ai) == [(len(head), ("2026000570", "2026000572"))]

    fixed = repair_list_schedule(draft, ai)
    texts = [s.text for s in fixed.sentences]
    assert texts == [s["text"] for s in head]  # 문장만 빠지고 같은 줄을 다시 넣지 않는다
    assert len(texts) == len(set(texts))
    assert validate_draft(fixed, ai) == []


async def test_missing_status_note_is_appended_deterministically() -> None:
    ai = await _sejong_list_input()
    sid = ai.notice_list_source
    good = _good_list_draft(
        ai,
        "세종스마트시티 엘 수자인(L6블록): 공고 2026000570, 모집공고일 2026.11.27.",
        [sid],
    )
    tail = {"section": "기타", "text": "자세한 내용은 원문을 확인하세요.", "citations": [sid]}
    without = AnswerDraft(
        sentences=[
            *(s.model_dump() for s in good.sentences if s.text != LIST_STATUS_NOTE),
            tail,
        ],
        missing_info=[],
    )
    assert list_status_note_missing(without, ai)
    assert validate_draft(without, ai) == [LIST_STATUS_NOTE_MISSING]
    assert LIST_STATUS_NOTE_MISSING in REPAIRABLE

    fixed = repair_list_status_note(without, ai)
    texts = [s.text for s in fixed.sentences]
    # 목록 첫머리(마지막 목록 공고 문장) 바로 뒤, 같은 section, '공고 목록' 근거 인용
    assert texts.index(LIST_STATUS_NOTE) == len(without.sentences) - 1
    note = fixed.sentences[texts.index(LIST_STATUS_NOTE)]
    assert note.section == "요약" and note.citations == [sid]
    assert texts[-1] == tail["text"]
    assert validate_draft(fixed, ai) == []
    # 이미 있으면 그대로
    assert not list_status_note_missing(good, ai)
    assert repair_list_status_note(good, ai) == good


class _FixedComposer:
    def __init__(self, draft: AnswerDraft) -> None:
        self.raw = draft.model_dump_json()

    async def stream(self, answer_input: Any) -> Any:
        yield DraftDone("completed", text=self.raw, model="fake")


async def test_compose_answer_adds_the_status_note_without_a_new_call() -> None:
    ai = await _sejong_list_input()
    sid = ai.notice_list_source
    good = _good_list_draft(
        ai,
        "세종스마트시티 엘 수자인(L6블록): 공고 2026000570, 모집공고일 2026.11.27.",
        [sid],
    )
    without = AnswerDraft(
        sentences=[s.model_dump() for s in good.sentences if s.text != LIST_STATUS_NOTE],
        missing_info=[],
    )
    out = await compose_answer(_FixedComposer(without), ai, timeout_s=5)
    assert out.source == "llm"
    assert [s.text for s in out.sentences].count(LIST_STATUS_NOTE) == 1


async def test_status_note_is_not_required_for_other_questions() -> None:
    q = "세종 신혼부부 특별공급 소득 기준"
    other = _answer_input(q, await _run(q, ListResolver({"세종": SEJONG}), ScheduleEvidence()))
    draft = AnswerDraft(
        sentences=[{"section": "요약", "text": "확인", "citations": [1]}], missing_info=[]
    )
    assert not list_status_note_missing(draft, other)
    assert LIST_STATUS_NOTE_MISSING not in validate_draft(draft, other)
    assert repair_list_status_note(draft, other) == draft


async def test_list_lead_is_not_required_for_other_questions() -> None:
    q = "세종 신혼부부 특별공급 소득 기준"
    result = await _run(q, ListResolver({"세종": SEJONG}), ScheduleEvidence())
    ai = _answer_input(q, result)
    draft = AnswerDraft(
        sentences=[{"section": "요약", "text": "확인", "citations": [1]}], missing_info=[]
    )
    assert not list_lead_missing(draft, ai)


# --- 원문 일정 칸 ----------------------------------------------------------------------------


def test_schedule_cells_from_the_first_page_table() -> None:
    assert schedule_cells(SCHEDULE_TEXT) == [
        "특별공급 접수일 2026.12.07.(월)",
        "일반공급 1순위 접수일 2026.12.08.(화)",
        "당첨자발표일 2026.12.17.(목)",
    ]


def test_schedule_cells_skip_method_rows_without_dates() -> None:
    assert schedule_cells(METHOD_ROWS_TEXT) == [
        "특별공급 2026.03.18.(수)",
        "일반공급 1순위 2026.03.19.(목)",
        "당첨자발표 2026.03.26.(목)",
    ]


def test_schedule_cells_need_key_value_cells() -> None:
    assert schedule_cells(FLAT_TEXT) == []
    assert schedule_cells("") == []
