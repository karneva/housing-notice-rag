"""질문한 단지·공고 안에서 근거 찾기 (그래프·답변 입력, 가짜 도구만).

- 이름 해석(NoticeResolver)이 공고를 정하면 그 공고 안에서만, 단지 이름을 뺀 질문 글 + 물은
  주제의 원문 낱말로 찾는다.
- 목록에만 있는 공고(NOT_INDEXED)면 찾지 않고 '데이터에 없다'를 근거(공고 목록 대조)와 함께
  첫 문장으로 말한다. 다른 공고 문구로 대신 답하지 않는다.
- 하나로 정하지 못하면(AMBIGUOUS) 후보를 나열해 되묻는다.
- 이름 해석이 실패·시간 초과해도 요청은 예전처럼(공고를 좁히지 않고) 진행한다.
"""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    CATALOG_CHECK_TITLE,
    NOT_INDEXED_POLICY,
    NOTICE_NOT_INDEXED,
    AnswerDraft,
    AnswerFocus,
    DraftDone,
    build_answer_input,
    fallback_answer,
    not_indexed_fact,
    not_indexed_message,
    validate_draft,
    with_asked,
)
from housing_rag.agent.cards import NoticeChecklistCard
from housing_rag.agent.conditions import (
    ASKED_TERM_PATTERNS,
    ASKED_TERM_SOURCE,
    ASKED_TOPIC_PATTERNS,
    ECO_HOUSING_TOPIC,
    TOPIC_SEARCH_TERMS,
    RuleBasedExtractor,
    asked_form,
    asked_housing_types,
    asked_terms,
    asked_topics,
    topic_search_terms,
)
from housing_rag.agent.fakes import FakeCommuteTool, FakeCompetitionTool, FakeDataVersionTool
from housing_rag.agent.graph import (
    EVIDENCE,
    INCOME_TABLE_CANDIDATES,
    NOTICE_AMBIGUOUS,
    SCOPED_SINGLE_K,
    SCOPED_TOTAL_K,
    TOOL_EVIDENCE,
    TOOL_RESOLVER,
    AgentSettings,
    AskGraph,
    ambiguous_message,
    answer_focus,
    income_proof_query,
    region_conflicts,
    scoped_k,
    scoped_query,
    without_amounts,
)
from housing_rag.domain import (
    MATCHED_BY_BLOCK,
    MATCHED_BY_NAME,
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
    ToolNeedsInfo,
    search_evidence_batch,
)

FAST = AgentSettings(tool_timeout_s=0.3, extractor_timeout_s=0.3, request_budget_s=3.0)
AS_OF = date(2026, 12, 4)

NOTICE_DAY = date(2026, 11, 27)
L6 = NoticeCandidate("2026000570", "세종스마트시티 엘 수자인(L6블록)", "세종", NOTICE_DAY, True)
L7 = NoticeCandidate("2026000571", "세종스마트시티 엘 수자인(L7블록)", "세종", NOTICE_DAY, True)
# 이 파일의 질문은 경쟁률을 묻지 않는다 (경쟁률 분기는 돌지 않는다)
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
RICHVILLE = NoticeCandidate(
    "2024000731", "세종 번암리 리치빌 1차", "세종", date(2024, 12, 20), False
)


def _citation(notice_id: str, quote: str) -> Citation:
    return Citation(
        notice_id,
        f"applyhome-{notice_id}-1",
        1,
        5,
        "2-■2",
        quote,
        valid_from_version=1,
        document_kind=DocumentKind.ORIGINAL,
    )


class RecordingEvidence:
    """질의·조건·k를 모두 남기는 근거 도구. 공고 ID마다 다른 인용을 돌려준다."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, QueryConditions, int]] = []
        self._lock = threading.Lock()

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        with self._lock:
            self.calls.append((query, conditions, k))
        ids = conditions.notice_ids or ("2026000999",)
        return [_citation(nid, f"{nid} 당첨자 발표일은 2026.12.10.입니다.") for nid in ids]


class FakeResolver:
    def __init__(
        self,
        ref: NoticeReference | None = None,
        *,
        error: Exception | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self.ref = ref or NoticeReference()
        self.error = error
        self.delay_s = delay_s
        self.questions: list[str] = []

    def resolve(self, question: str) -> NoticeReference:
        self.questions.append(question)
        if self.delay_s:
            threading.Event().wait(self.delay_s)
        if self.error is not None:
            raise self.error
        return self.ref


class RecordingComposer:
    """받은 답변 입력을 남기고 생성 실패로 끝낸다(대체 답변으로 간다)."""

    def __init__(self) -> None:
        self.inputs: list[Any] = []

    async def stream(self, answer_input: Any):  # noqa: ANN201
        self.inputs.append(answer_input)
        yield DraftDone(status="failed", reason="test")


def make_graph(
    resolver: FakeResolver | None,
    evidence: RecordingEvidence,
    *,
    extractor: Any = None,
    composer: Any = None,
) -> AskGraph:
    return AskGraph(
        extractor=extractor or RuleBasedExtractor(),
        evidence=evidence,
        competition=FakeCompetitionTool(UNUSED_COMPETITION),
        commute=FakeCommuteTool(CommuteResult("정부세종청사", ())),
        settings=FAST,
        data_version=FakeDataVersionTool(AS_OF),
        composer=composer,
        resolver=resolver,
    )


def _checklist(result: Any) -> NoticeChecklistCard:
    return next(c for c in result.cards if isinstance(c, NoticeChecklistCard))


# --- 공고 안 검색 -------------------------------------------------------------------


async def test_resolved_notice_scopes_search_and_strips_the_name() -> None:
    ref = NoticeReference(
        NoticeReferenceStatus.RESOLVED, (L6,), search_text="당첨자 발표 언제 해요?"
    )
    evidence = RecordingEvidence()
    result = await make_graph(FakeResolver(ref), evidence).run(
        "세종 엘 수자인 L6블록 당첨자 발표 언제 해요?"
    )

    assert result.conditions.notice_ids == ("2026000570",)
    assert len(evidence.calls) == 1
    query, conditions, k = evidence.calls[0]
    assert conditions.notice_ids == ("2026000570",)
    assert "수자인" not in query and query.startswith("당첨자 발표 언제 해요?")
    assert TOPIC_SEARCH_TERMS["당첨자 발표일"] in query  # 원문 낱말을 덧붙인다
    assert k == SCOPED_SINGLE_K

    card = _checklist(result)
    assert card.status is CardStatus.OK
    assert card.message is not None and card.message.startswith("질문한 공고:")
    assert card.evidence[0].notice_name == L6.name
    resolver_call = next(t for t in result.tools_called if t.tool == TOOL_RESOLVER)
    assert resolver_call.ok


async def test_several_notices_fall_back_to_one_search_per_notice() -> None:
    # search_batch가 없는 도구(가짜 등)는 search_evidence_batch가 공고마다 search를 부른다
    ref = NoticeReference(NoticeReferenceStatus.RESOLVED, (L6, L7), search_text="중복청약 되나요")
    evidence = RecordingEvidence()
    result = await make_graph(FakeResolver(ref), evidence).run("엘 수자인 L6 L7 중복청약 되나요")

    scoped = [c.notice_ids for _, c, _ in evidence.calls]
    assert scoped == [("2026000570",), ("2026000571",)]
    assert all(k == scoped_k(5, 2) for _, _, k in evidence.calls)
    assert {e.notice_id for e in _checklist(result).evidence} == {"2026000570", "2026000571"}


class BatchEvidence(RecordingEvidence):
    """search_batch가 있는 근거 도구 (HybridNoticeSearch처럼). 호출마다 질의 목록을 남긴다."""

    def __init__(self, error: Exception | None = None) -> None:
        super().__init__()
        self.batches: list[list[EvidenceQuery]] = []
        self.error = error

    def search_batch(self, queries: Any) -> list[list[Citation]]:
        self.batches.append(list(queries))
        if self.error is not None:
            raise self.error
        return [
            [
                _citation(nid, f"{nid} {'소득 증빙' if i else '중복청약'} 문구")
                for nid in q.conditions.notice_ids
            ]
            for i, q in enumerate(queries)
        ]


async def test_several_notices_and_income_proof_are_one_tool_call() -> None:
    # 공고 둘 + 가구 조건(소득·증빙): 도구 호출 한 번 = 임베딩 요청 한 번, DB 연결 하나
    ref = NoticeReference(NoticeReferenceStatus.RESOLVED, (L6, L7), search_text="소득 기준")
    evidence = BatchEvidence()
    graph = make_graph(FakeResolver(ref), evidence)
    result = await graph.run("맞벌이인데 엘 수자인 L6 L7 신혼부부 특별공급 소득 기준")

    assert evidence.calls == []  # search는 부르지 않는다
    [batch] = evidence.batches
    general, income, table = batch
    assert general.per_notice and general.k == scoped_k(5, 2)
    assert general.conditions.notice_ids == ("2026000570", "2026000571")
    assert not income.per_notice and income.k == 5
    assert income.conditions.notice_ids == general.conditions.notice_ids
    assert "소득" in income.query and "증빙" in income.query
    # 소득 금액표 읽기도 같은 도구 호출 안에서 (순위 검색이 아니라 조건 읽기)
    assert table.income_table and table.k == INCOME_TABLE_CANDIDATES
    assert table.conditions.notice_ids == general.conditions.notice_ids

    evidence_calls = [t for t in result.tools_called if t.tool.startswith("notice_evidence")]
    assert [t.tool for t in evidence_calls] == [TOOL_EVIDENCE] and evidence_calls[0].ok
    card = _checklist(result)
    assert card.status is CardStatus.OK
    assert {e.notice_id for e in card.evidence} == {"2026000570", "2026000571"}
    assert graph.bulkheads[EVIDENCE].in_flight == 0


async def test_scoped_batch_failure_is_a_temporary_failure() -> None:
    ref = NoticeReference(NoticeReferenceStatus.RESOLVED, (L6, L7), search_text="소득 기준")
    evidence = BatchEvidence(error=RuntimeError("pool timeout"))
    result = await make_graph(FakeResolver(ref), evidence).run(
        "맞벌이인데 엘 수자인 L6 L7 소득 기준"
    )
    card = _checklist(result)
    assert card.status is CardStatus.TEMPORARY_FAILURE and card.error_type == "RuntimeError"


async def test_scoped_batch_needs_info_asks_back_once() -> None:
    ref = NoticeReference(NoticeReferenceStatus.RESOLVED, (L6,), search_text="소득 기준")
    evidence = BatchEvidence(error=ToolNeedsInfo("어느 공급 유형인가요?"))
    result = await make_graph(FakeResolver(ref), evidence).run("맞벌이인데 엘 수자인 L6 소득 기준")
    card = _checklist(result)
    assert card.status is CardStatus.NEEDS_INFO and card.message == "어느 공급 유형인가요?"


def test_search_evidence_batch_fallback_matches_the_contract() -> None:
    evidence = RecordingEvidence()
    scoped = QueryConditions(notice_ids=("2026000570", "2026000571", "2026000570"))
    per_notice, whole = search_evidence_batch(
        evidence,
        [EvidenceQuery("q", scoped, 3, per_notice=True), EvidenceQuery("q", scoped, 5)],
    )
    # 공고마다(중복 제거, 순서 유지) 한 번 + 전체 한 번
    assert [c.notice_ids for _, c, _ in evidence.calls] == [
        ("2026000570",),
        ("2026000571",),
        scoped.notice_ids,
    ]
    assert [c.notice_id for c in per_notice] == ["2026000570", "2026000571"]
    assert len(whole) == 3


async def test_not_indexed_notice_is_said_plainly_without_searching() -> None:
    ref = NoticeReference(NoticeReferenceStatus.NOT_INDEXED, (RICHVILLE,), search_text="분양권")
    evidence = RecordingEvidence()
    composer = RecordingComposer()
    result = await make_graph(FakeResolver(ref), evidence, composer=composer).run(
        "번암리 리치빌 1차 분양권 있으면 집 있는 걸로 쳐요?"
    )

    assert evidence.calls == []  # 다른 공고 문구로 대신 답하지 않는다
    card = _checklist(result)
    assert card.status is CardStatus.EMPTY and card.error_type == NOTICE_NOT_INDEXED
    assert "2024000731" in (card.message or "") and NOT_INDEXED_POLICY in (card.message or "")
    # 공고를 말했으므로 지역·공급 유형을 되묻지 않는다
    assert not any("지역" in t and "알려" in t for t in card.to_confirm)

    answer = result.answer
    assert answer is not None and answer.source == "fallback"
    first = answer.sentences[0]
    assert first.section == "요약" and "청약홈 모집공고 목록에는 있지만" in first.text
    cited = next(s for s in answer.citations if s.id == first.citations[0])
    assert cited.kind == "data" and cited.title == CATALOG_CHECK_TITLE
    assert NOT_INDEXED_POLICY in answer.missing_info


async def test_ambiguous_name_asks_back_with_candidates() -> None:
    ref = NoticeReference(NoticeReferenceStatus.AMBIGUOUS, (L6, L7))
    evidence = RecordingEvidence()
    result = await make_graph(FakeResolver(ref), evidence).run("엘 수자인 L9 분양가")

    assert evidence.calls == []
    card = _checklist(result)
    assert card.status is CardStatus.NEEDS_INFO and card.error_type == NOTICE_AMBIGUOUS
    assert "2026000570" in (card.message or "") and "2026000571" in (card.message or "")
    assert result.conditions.notice_ids == ()


def _block_only(*candidates: NoticeCandidate) -> NoticeReference:
    return NoticeReference(
        NoticeReferenceStatus.RESOLVED,
        candidates,
        search_text="분양가 얼마예요?",
        matched_by=MATCHED_BY_BLOCK,
    )


async def test_block_only_match_in_another_region_is_not_scoped() -> None:
    # 이름 없이 'L6'만 맞았는데 조건 추출의 지역(부산)이 그 공고(세종)와 다르다 → 세종 L6 공고로
    # 답하지 않고 예전처럼 지역 조건으로 찾는다
    evidence = RecordingEvidence()
    result = await make_graph(FakeResolver(_block_only(L6)), evidence).run(
        "부산 L6 분양가 얼마예요?"
    )

    assert result.conditions.region == "부산"
    assert result.conditions.notice_ids == ()
    assert len(evidence.calls) == 1 and evidence.calls[0][1].notice_ids == ()
    assert not (_checklist(result).message or "").startswith("질문한 공고:")


async def test_block_only_match_in_the_same_region_stays_scoped() -> None:
    evidence = RecordingEvidence()
    result = await make_graph(FakeResolver(_block_only(L6)), evidence).run(
        "세종 L6 분양가 얼마예요?"
    )
    assert result.conditions.notice_ids == ("2026000570",)


async def test_name_match_is_kept_even_if_the_region_differs() -> None:
    # 이름으로 정한 공고는 지역 검사를 하지 않는다 (질문의 지역은 거주지일 때가 많다)
    ref = replace(_block_only(L6), matched_by=MATCHED_BY_NAME)
    evidence = RecordingEvidence()
    result = await make_graph(FakeResolver(ref), evidence).run(
        "대전 사는데 엘 수자인 L6 분양가 얼마예요?"
    )
    assert result.conditions.notice_ids == ("2026000570",)


def test_region_conflicts_only_for_block_matches_with_a_known_province() -> None:
    ref = _block_only(L6)
    assert region_conflicts(ref, QueryConditions(region="부산"))
    assert region_conflicts(ref, QueryConditions(region="화성"))  # 시 → 경기
    assert not region_conflicts(ref, QueryConditions(region="세종"))
    assert not region_conflicts(ref, QueryConditions(region="해운대"))  # 표에 없는 지역
    assert not region_conflicts(ref, QueryConditions())
    assert not region_conflicts(
        replace(ref, matched_by=MATCHED_BY_NAME), QueryConditions(region="부산")
    )


def test_ambiguous_message_with_one_candidate_does_not_say_several() -> None:
    text = ambiguous_message((L6,))
    assert "여러 개" not in text and "2026000570" in text
    assert "여러 개" in ambiguous_message((L6, L7))


@pytest.mark.parametrize(
    "resolver",
    [None, FakeResolver(error=RuntimeError("db down")), FakeResolver(delay_s=1.0)],
    ids=["no-resolver", "error", "timeout"],
)
async def test_resolver_problems_fall_back_to_unscoped_search(resolver: Any) -> None:
    evidence = RecordingEvidence()
    result = await make_graph(resolver, evidence).run("세종 신혼부부 특별공급 소득 기준 알려줘")

    assert result.conditions.notice_ids == ()
    assert len(evidence.calls) == 1 and evidence.calls[0][1].notice_ids == ()
    assert _checklist(result).status is CardStatus.OK
    if resolver is not None:
        record = next(t for t in result.tools_called if t.tool == TOOL_RESOLVER)
        assert not record.ok


async def test_scope_survives_extractor_timeout() -> None:
    class SlowExtractor:
        def extract(self, question: str) -> QueryConditions:
            threading.Event().wait(1.0)
            return QueryConditions()

    ref = NoticeReference(NoticeReferenceStatus.RESOLVED, (L6,), search_text="계약금 얼마예요?")
    evidence = RecordingEvidence()
    result = await make_graph(FakeResolver(ref), evidence, extractor=SlowExtractor()).run(
        "엘 수자인 L6 계약금 얼마예요?"
    )
    assert result.conditions.notice_ids == ("2026000570",)
    assert evidence.calls[0][1].notice_ids == ("2026000570",)


async def test_answer_input_carries_asked_labels_but_not_the_question() -> None:
    ref = NoticeReference(
        NoticeReferenceStatus.RESOLVED, (L6,), search_text="84A 10층 분양가가 얼마예요?"
    )
    composer = RecordingComposer()
    question = "엘 수자인 L6블록 84A 10층 분양가가 얼마예요? 비밀가구조건"
    await make_graph(FakeResolver(ref), RecordingEvidence(), composer=composer).run(question)

    payload = json.loads(composer.inputs[0].prompt_payload())
    assert payload["asked"] == {
        "notice": True,
        "topics": ["분양가(공급금액)"],
        "housing_types": ["84A"],
        "supply_types": [],
        "form": "value",
    }
    raw = composer.inputs[0].prompt_payload()
    assert "비밀가구조건" not in raw and question not in raw
    # 근거 글에 주택명이 실려 이름의 숫자(L6)도 근거에 있다
    assert "주택명 세종스마트시티 엘 수자인(L6블록)" in raw


async def test_unscoped_question_sends_no_asked_block() -> None:
    composer = RecordingComposer()
    await make_graph(FakeResolver(), RecordingEvidence(), composer=composer).run(
        "세종 신혼부부 특별공급 소득 기준 알려줘"
    )
    assert "asked" not in json.loads(composer.inputs[0].prompt_payload())


# --- 순수 도우미 ------------------------------------------------------------------


def test_scoped_k_and_query() -> None:
    assert scoped_k(5, 1) == SCOPED_SINGLE_K
    assert scoped_k(10, 1) == 10
    assert scoped_k(5, 2) * 2 == SCOPED_TOTAL_K
    assert scoped_k(5, 8) == 2

    ref = NoticeReference(NoticeReferenceStatus.RESOLVED, (L6,), search_text="부모님 몇 년 모시고")
    q = scoped_query(ref, QueryConditions())
    assert q.startswith("부모님 몇 년 모시고") and "직계존속" in q
    # 이름만 물었으면 조건으로 만든 일반 질의
    empty = NoticeReference(NoticeReferenceStatus.RESOLVED, (L6,), search_text="  ")
    assert scoped_query(empty, QueryConditions()) != ""


@pytest.mark.parametrize(
    ("text", "kept"),
    [
        ("맞벌이 월 600만원인데 소득 기준 표 보여줘", "맞벌이 월 인데 소득 기준 표 보여줘"),
        ("합산 월소득 900만 원이면 몇 순위?", "합산 월소득 이면 몇 순위?"),
        ("자산 3억 2천만원 있는데 자산 기준은?", "자산 있는데 자산 기준은?"),
        ("통장에 1,200,000원 넣었어요", "통장에 넣었어요"),
        # 단위 없는 소득과 한글 숫자 금액
        ("맞벌이 월 600 벌어요", "맞벌이 벌어요"),
        ("연봉 칠천 맞벌이 기준", "맞벌이 기준"),
        ("월 오백만원 신혼부부", "신혼부부"),
        # 날짜·'월 이상'은 둔다
        ("6월 15일 접수 월 이상", "6월 15일 접수 월 이상"),
        # 금액이 아닌 숫자는 둔다 (주택형·가구원수·기간·비율)
        ("84A 3인 가구 2년 거주 120% 기준", "84A 3인 가구 2년 거주 120% 기준"),
    ],
)
def test_search_queries_drop_user_amounts(text: str, kept: str) -> None:
    assert without_amounts(text) == kept
    ref = NoticeReference(NoticeReferenceStatus.RESOLVED, (L6,), search_text=text)
    assert scoped_query(ref, QueryConditions()).startswith(kept)


def test_income_proof_query_uses_situation_labels() -> None:
    conditions = QueryConditions(household_situations=("맞벌이 월 600만원", "합산 월소득 900만원"))
    query = income_proof_query(conditions)
    assert "600" not in query and "900" not in query
    assert "맞벌이" in query and "소득 산정 증빙 서류" in query


def test_topic_helpers() -> None:
    assert asked_topics("분양가에 발코니 확장비 들어가 있는 거예요?") == (
        "분양가(공급금액)",
        "발코니 확장",
    )
    # '소득세'는 소득 기준이 아니고, '우선공급'만으로는 거주 요건이 아니다
    assert asked_topics("생애최초 소득세 몇 년") == ("소득세 납부",)
    assert "거주 요건·우선공급" not in asked_topics("소득 기준 몇 %까지 우선공급 돼요?")
    assert asked_housing_types("84a랑 84DT2, 59C 중에") == ("84A", "84DT2", "59C")
    assert topic_search_terms(("소득 기준", "자산 기준", "없는 주제")).split().count("기준") <= 1
    assert all(name in TOPIC_SEARCH_TERMS for name, _ in ASKED_TOPIC_PATTERNS)


@pytest.mark.parametrize(
    ("question", "form"),
    [
        ("분양가에 발코니 확장비 들어가 있는 거예요?", "yes_no"),
        ("둘 다 넣어도 되나요? 중복청약 되는지", "yes_no"),
        ("신생아 특별공급 물량 얼마나 돼요?", "value"),
        ("계약은 언제 어디서 하나요?", "value"),
        ("발코니", None),
        ("", None),
        # 자격·당첨 여부를 묻는 말투는 결론 꼴을 정하지 않는다
        ("월소득 700인데 L6 신혼특공 넣을 수 있나요? 자격 되나요?", None),
        ("이 조건이면 붙을까요?", None),
        ("당첨될까요?", None),
        ("L6 생애최초로 넣으면 붙을 확률 높아?", None),
        # 값을 묻는 질문은 그대로 value
        ("부적격 당첨되면 얼마 동안 다른 데 당첨 못 돼요?", "value"),
        ("당첨자 발표 언제예요?", "value"),
        ("신혼부부 특공 자격 조건이 뭐예요?", "value"),
    ],
)
def test_asked_form(question: str, form: str | None) -> None:
    assert asked_form(question) == form


def test_answer_focus_only_sets_asked_when_scoped() -> None:
    q = "엘 수자인 L6 분양가 얼마예요?"
    plain = answer_focus(q, QueryConditions())
    assert not plain.notice_scoped and plain.asked_topics == () and plain.asked_form is None
    conditions = QueryConditions(notice_ids=("1",), supply_types=("신혼부부 특별공급",))
    scoped = answer_focus(q, conditions)
    assert scoped.notice_scoped and scoped.asked_form == "value"
    assert scoped.asked_supply_types == ("신혼부부 특별공급",)


def test_not_indexed_fallback_passes_validation() -> None:
    label = "세종 번암리 리치빌 1차 (공고 2024000731, 2024.12.20 공고)"
    card = NoticeChecklistCard(
        status=CardStatus.EMPTY, error_type=NOTICE_NOT_INDEXED, message=not_indexed_message(label)
    )
    ai = build_answer_input([card], AS_OF)
    check = next(s for s in ai.sources if s.title == CATALOG_CHECK_TITLE)
    assert check.text == not_indexed_fact(label)
    fb = fallback_answer(ai, "no_sources")
    assert fb.sentences[0].citations == [check.id]
    draft = AnswerDraft.model_validate(
        {"sentences": [s.model_dump() for s in fb.sentences], "missing_info": fb.missing_info}
    )
    assert validate_draft(draft, ai) == []
    # 일반 안내('근거가 없어 카드 내용만…') 대신 대신 답하지 않는다 + 다음 할 일
    assert "근거가 없어" not in fb.text


def test_with_asked_leaves_unscoped_input_untouched() -> None:
    ai = build_answer_input([], AS_OF)
    assert with_asked(ai, AnswerFocus()) is ai
    focused = with_asked(ai, AnswerFocus(notice_scoped=True, asked_form="yes_no"))
    assert focused.asked_notice and focused.asked_form == "yes_no"
    assert replace(focused, asked_notice=False).prompt_payload() == ai.prompt_payload()


def test_answer_focus_has_no_form_when_household_conditions_are_given() -> None:
    scoped = QueryConditions(notice_ids=("2026000570",), household_situations=("맞벌이",))
    # 가구 조건과 함께 '넣어도 되나요?'는 자격 질문: 값·예/아니오가 아니라 확인 항목으로 답한다
    focus = answer_focus("맞벌이인데 L6 신혼특공 넣어도 되나요?", scoped)
    assert focus.notice_scoped and focus.asked_form == "eligibility"
    # 가구 조건이 있고 자격을 묻지 않으면 질문 꼴을 정하지 않는다
    asked = answer_focus("맞벌이인데 L6 신혼특공 소득 기준 알려 주세요", scoped)
    assert asked.notice_scoped and asked.asked_form is None
    plain = answer_focus("L6 신혼특공 넣어도 되나요?", replace(scoped, household_situations=()))
    assert plain.asked_form == "yes_no"


# --- 물은 표 행 (q052, 규칙 10-1) ----------------------------------------------------------


@pytest.mark.parametrize(
    ("question", "terms"),
    [
        ("우미린 센터파크 난방 보일러에 고효율 제품 의무가 적용되나요?", ("고효율 가정용보일러",)),
        ("집 안 수도꼭지는 어떤 법령 기준의 절수 제품으로 달려요?", ("절수형 설비",)),
        ("L6 분양가에 발코니 확장비 들어가 있는 거예요?", ("발코니 확장",)),
        ("분양가 말고 취득세는 따로 내야 해요?", ("취득세",)),
        # 물은 행이 목록에 없으면 넘기지 않는다(검사가 걸리지 않을 뿐이다)
        ("고효율 제품 의무가 적용되나요?", ()),
        ("L6 84A 분양가 얼마예요?", ()),
        ("당첨자 발표 언제 해요?", ()),
    ],
)
def test_asked_terms_are_labels_from_a_closed_list(question: str, terms: tuple[str, ...]) -> None:
    assert asked_terms(question) == terms


def test_asked_term_labels_match_their_own_source_pattern() -> None:
    for label, _, source in ASKED_TERM_PATTERNS:
        assert source.search(label), label
        assert ASKED_TERM_SOURCE[label] is source


def test_eco_housing_topic_does_not_lean_on_one_fixture() -> None:
    assert asked_topics("난방 보일러에 고효율 제품 의무가 적용되나요?") == (ECO_HOUSING_TOPIC,)
    assert "절수" not in ECO_HOUSING_TOPIC
    assert "절수" not in TOPIC_SEARCH_TERMS[ECO_HOUSING_TOPIC]
    ref = NoticeReference(
        NoticeReferenceStatus.RESOLVED,
        (L6,),
        search_text="난방 보일러에 고효율 제품 의무가 적용되나요?",
    )
    query = scoped_query(ref, QueryConditions())
    assert "고효율 가정용보일러" in query and "절수" not in query


async def test_scoped_yes_no_question_sends_row_labels_without_the_question() -> None:
    composer = RecordingComposer()
    question = "엘 수자인 L6 난방 보일러에 고효율 제품 의무가 적용되나요?"
    ref = NoticeReference(
        NoticeReferenceStatus.RESOLVED,
        (L6,),
        search_text="난방 보일러에 고효율 제품 의무가 적용되나요?",
    )
    await make_graph(FakeResolver(ref), RecordingEvidence(), composer=composer).run(question)
    raw = composer.inputs[0].prompt_payload()
    asked = json.loads(raw)["asked"]
    assert asked["terms"] == ["고효율 가정용보일러"] and asked["form"] == "yes_no"
    assert question not in raw and "난방 보일러에" not in raw


def test_row_labels_are_sent_only_for_scoped_value_or_yes_no_questions() -> None:
    q = "엘 수자인 L6 난방 보일러에 고효율 제품 의무가 적용되나요?"
    assert answer_focus(q, QueryConditions()).asked_terms == ()
    scoped = QueryConditions(notice_ids=("2026000570",))
    assert answer_focus(q, scoped).asked_terms == ("고효율 가정용보일러",)
    ai = build_answer_input([], AS_OF)
    eligibility = with_asked(
        ai,
        AnswerFocus(
            notice_scoped=True, asked_form="eligibility", asked_terms=("고효율 가정용보일러",)
        ),
    )
    assert eligibility.asked_terms == ()
    unknown_form = with_asked(
        ai, AnswerFocus(notice_scoped=True, asked_form=None, asked_terms=("분양권",))
    )
    assert unknown_form.asked_terms == ()
    assert "terms" not in json.loads(unknown_form.prompt_payload())["asked"]
