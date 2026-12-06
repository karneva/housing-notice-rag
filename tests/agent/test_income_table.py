"""소득 질문: 질문한 공고의 가구원수별 소득 금액표를 원문대로, 사용자 금액은 어디에도 싣지 않는다.

- 공고를 정한 소득 질문: 금액표 청크를 조건으로 읽어(EvidenceQuery.income_table) 공급 유형·맞벌이
  행으로 공고마다 2청크를 고르고, '소득 기준표' 주제로 카드 소득 칸 앞에 싣는다.
- 공고를 정하지 않은 자격·소득 질문: 예시 공고의 금액표를 싣지 않는다. 검색에 걸린 금액표
  조각도 LLM 입력에서 빼고, 공고를 알려 달라는 다음 할 일을 카드에 남긴다.
- 가구 사정은 범주 라벨로만 카드·LLM 입력에 싣는다(사용자 금액 '600만원'·'900만원' 없음).
- 소득 기준표를 인용한 문장·missing_info가 사용자 소득과 표 금액을 견주면 판정이다.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import date
from typing import Any

import pytest

from housing_rag.agent.answer import (
    INCOME_TABLE_NEXT_STEP,
    INCOME_TABLE_TOPIC,
    AnswerCitation,
    AnswerDraft,
    AnswerFocus,
    AnswerInput,
    CardStatusNote,
    DraftDone,
    build_answer_input,
    fallback_answer,
    income_compares,
    is_grounded,
    is_income_amount_text,
    source_numbers,
    trim_prompt_sources,
    validate_draft,
)
from housing_rag.agent.cards import EvidenceItem, NoticeChecklistCard
from housing_rag.agent.conditions import (
    GENERIC_SITUATION_LABEL,
    SITUATION_LABELS,
    RuleBasedExtractor,
    is_income_situation,
    is_situation_line,
    situation_label,
    situation_topic,
)
from housing_rag.agent.fakes import (
    FakeCommuteTool,
    FakeCompetitionTool,
    FakeDataVersionTool,
    FakeEvidenceTool,
)
from housing_rag.agent.graph import (
    INCOME_TABLE_CANDIDATES,
    AgentSettings,
    AskGraph,
    checklist_to_confirm,
    income_table_body,
    income_table_notes,
    select_income_table_chunks,
    supply_type_stem,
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

AS_OF = date(2026, 12, 4)
FAST = AgentSettings(tool_timeout_s=0.5, extractor_timeout_s=0.5, request_budget_s=3.0)
L11 = NoticeCandidate("2026000573", "세종 L11 블록", "세종", date(2026, 11, 27), True)

# 2026000573 15쪽 4-■14 (원문 표 청크 모양: 제목 줄, '열:' 줄, 행들)
L11_TABLE_1 = (
    "■ 소득기준\n"
    "열: 소득구분 | 비율 | 소득금액 3인 이하 | 소득금액 4인 | 소득금액 5인\n"
    "소득구분: 행1 | 소득구분: 부부 중 한 명만 소득이 있는 경우 | 비율: 100% 이하 | "
    "소득금액 3인 이하: ~7,533,763원 | 소득금액 4인: ~8,802,202원 | 소득금액 5인: ~9,326,985원\n"
    "소득구분: 우선공급 | 소득구분: 부부 모두 소득이 있는 경우 | 비율: 120% 이하 | "
    "소득금액 3인 이하: ~9,040,516원 | 소득금액 4인: ~10,562,642원 | 소득금액 5인: ~11,192,382원"
)
L11_TABLE_2 = (
    "■ 소득기준\n"
    "열: 소득구분 | 비율 | 소득금액 3인 이하 | 소득금액 4인\n"
    "소득구분: 일반공급 | 소득구분: 부부 모두 소득이 있는 경우 | 비율: 120% 초과 160% 이하 | "
    "소득금액 3인 이하: 9,040,517원~ 12,054,021원 | 소득금액 4인: 10,562,643원~ 14,083,523원"
)
# 19쪽 4-■34: 맞벌이 행 없는 다른 표
L11_TABLE_3 = (
    "■ 소득기준\n"
    "열: 소득구분 | 비율 | 소득금액 3인 이하 | 소득금액 4인\n"
    "소득구분: 우선공급 | 비율: 130% 이하 | 소득금액 3인 이하: ~9,793,892원 | "
    "소득금액 4인: ~11,442,863원 | 소득금액 5인: ~12,125,081원"
)
# 2026000527 16쪽 Ⅱ-■22: 제목 줄에 여러 공급 유형 이름이 함께 있다
TITLE_527 = "■ 다자녀ㆍ신혼부부ㆍ생애최초ㆍ노부모부양ㆍ신생아 및 일반공급 소득기준\n"
COLS_527 = "열: 공급유형 | 구분 | 3인 이하 | 4인 | 5인\n"
T527_MULTI = (
    TITLE_527
    + COLS_527
    + (
        "공급유형: 다자녀 가구 | 공급유형: 우선공급(90%) | 구분: 도시근로자 가구당 월평균소득액의 "
        "120% | 3인 이하: 9,040,516 | 4인: 10,562,642 | 5인: 11,192,382\n"
        "공급유형: 다자녀 가구 | 구분: 도시근로자 가구당 월평균소득액의 130% "
        "(본인 및 배우자가 모두 소득이 있는 경우) | 3인 이하: 9,793,892 | 4인: 11,442,863 | "
        "5인: 12,125,081"
    )
)
T527_NEWLYWED = (
    TITLE_527
    + COLS_527
    + (
        "공급유형: 신혼 부부 | 공급유형: 우선공급(30%) | 구분: 도시근로자 가구당 월평균소득액의 "
        "130% | 3인 이하: 9,793,892 | 4인: 11,442,863 | 5인: 12,125,081\n"
        "공급유형: 신혼 부부 | 구분: 도시근로자 가구당 월평균소득액의 140% "
        "(본인 및 배우자가 모두 소득이 있는 경우) | 3인 이하: 10,547,268 | 4인: 12,323,083 | "
        "5인: 13,057,779"
    )
)
T527_FIRST = (
    TITLE_527
    + COLS_527
    + (
        "공급유형: 생애 최초 | 공급유형: 우선공급(70%) | 구분: 도시근로자 가구당 월평균소득액의 "
        "100% | 3인 이하: 7,533,763 | 4인: 8,802,202 | 5인: 9,326,985"
    )
)


def has_user_amount(text: str) -> bool:
    """사용자가 말한 금액(600만원·900만원)이 글에 남았는가.

    공고번호('2026000527')에 든 '600'은 사용자 금액이 아니다.
    """
    return re.search(r"(?<![\d,])[69]00\s*만", text) is not None


def _cite(notice_id: str, page: int, item_no: str, quote: str) -> Citation:
    return Citation(
        notice_id,
        f"applyhome-{notice_id}-1",
        1,
        page,
        item_no,
        quote,
        valid_from_version=1,
        document_kind=DocumentKind.ORIGINAL,
    )


L11_CANDIDATES = [
    _cite("2026000573", 15, "4-■14", L11_TABLE_1),
    _cite("2026000573", 15, "4-■14", L11_TABLE_2),
    _cite("2026000573", 19, "4-■34", L11_TABLE_3),
]


# --- 가구 사정 라벨 ----------------------------------------------------------------------

LABEL_CASES = [
    ("맞벌이 월 600만원", "맞벌이"),
    ("맞벌이 부부 합산 월소득 900만원", "맞벌이"),
    ("합산 월소득 900만원", "소득 금액"),
    ("월 600만원", "소득 금액"),
    ("연봉 7천", "소득 금액"),
    ("배우자 육아휴직", "배우자 육아휴직"),
    ("거주 2년", "거주 기간·지역"),
    ("무주택 5년", "주택 소유"),
    ("부모님 3년 부양", "부양 가족"),
    ("자녀 2명", "자녀"),
    ("결혼 3년차", "혼인 기간"),
    ("청약통장 10년", "청약통장"),
    ("1인 가구", "단독 세대·혼인 여부"),
    ("3인 가구", "가구원수"),
    ("만 34세", "나이"),
    ("기타 사정", GENERIC_SITUATION_LABEL),
]


@pytest.mark.parametrize(("situation", "label"), LABEL_CASES)
def test_situation_label_drops_numbers_and_wording(situation: str, label: str) -> None:
    got = situation_label(situation)
    assert got == label
    assert got in SITUATION_LABELS
    assert not any(ch.isdigit() for ch in got)
    # 라벨로 바꿔도 소득 사정 여부와 확인 항목은 그대로다
    assert is_income_situation(got) == is_income_situation(situation)
    assert situation_topic(got) == situation_topic(situation)


def test_no_label_has_digits() -> None:
    assert not any(ch.isdigit() for label in SITUATION_LABELS for ch in label)


def test_checklist_lines_use_labels_only() -> None:
    conditions = QueryConditions(
        notice_ids=("2026000573",),
        household_situations=("맞벌이 월 600만원", "합산 월소득 900만원", "월 900만원"),
    )
    items = checklist_to_confirm(conditions, [])
    text = " ".join(items)
    assert not has_user_amount(text) and "만원" not in text
    assert items[0].startswith("맞벌이: ")
    assert items[1].startswith("소득 금액: ")
    assert len(items) == 2  # 같은 라벨 줄은 한 번만
    assert all(is_situation_line(i) for i in items)
    assert not is_situation_line(INCOME_TABLE_NEXT_STEP)


# --- 금액표 청크 고르기 ------------------------------------------------------------------


def test_supply_type_stem_matches_spaced_table_wording() -> None:
    assert supply_type_stem("신혼부부 특별공급") == "신혼부부"
    assert supply_type_stem("다자녀가구 특별공급") == "다자녀가구"
    assert supply_type_stem("일반공급 2순위") == "일반공급"
    # 제목 줄은 고르기에 쓰지 않는다 ('열:' 줄부터)
    assert income_table_body(T527_MULTI).startswith("열:")
    assert "신혼부부" not in income_table_body(T527_MULTI)


def test_dual_income_rows_win_over_page_order() -> None:
    earlier = _cite("2026000573", 14, "4-■13", L11_TABLE_3)  # 맞벌이 행 없는 앞쪽 표
    candidates = [earlier, L11_CANDIDATES[0]]
    picked = select_income_table_chunks(candidates, (), dual_income=True)
    assert [c.page for c in picked] == [15, 14]
    picked = select_income_table_chunks(candidates, (), dual_income=False)
    assert [c.page for c in picked] == [14, 15]


def test_chunks_of_the_first_table_are_filled_before_other_tables() -> None:
    """1순위는 A표, 2순위는 B표의 맞벌이 행처럼 이름 없는 다른 표 조각을 섞지 않는다: 1순위 청크와
    같은 표(항목 번호)의 청크를 먼저 채운다. 물은 공급 유형 이름이 본문에 있는 다른 표는 그보다
    먼저다(2026000527의 신혼부부 특별공급 표 Ⅲ-■11-④)."""
    named_a = _cite("2026000527", 16, "Ⅱ-■22", T527_NEWLYWED)
    other_a = _cite("2026000527", 17, "Ⅱ-■22", L11_TABLE_3)  # 같은 표의 맞벌이 행 없는 조각
    dual_b = _cite("2026000527", 18, "Ⅲ-■5", L11_TABLE_1)  # 다른 표의 맞벌이 행
    picked = select_income_table_chunks(
        [dual_b, other_a, named_a], ("신혼부부 특별공급",), dual_income=True
    )
    assert [c.item_no for c in picked] == ["Ⅱ-■22", "Ⅱ-■22"]
    # 같은 표에 남은 조각이 없으면 다른 표로 채운다
    picked = select_income_table_chunks([dual_b, named_a], ("신혼부부 특별공급",), dual_income=True)
    assert [c.item_no for c in picked] == ["Ⅱ-■22", "Ⅲ-■5"]
    named_b = _cite("2026000527", 23, "Ⅲ-■11-④", T527_NEWLYWED)
    picked = select_income_table_chunks(
        [dual_b, other_a, named_b, named_a], ("신혼부부 특별공급",), dual_income=True
    )
    assert [c.item_no for c in picked] == ["Ⅱ-■22", "Ⅲ-■11-④"]


def test_page_order_without_supply_type_or_dual_income() -> None:
    picked = select_income_table_chunks(list(reversed(L11_CANDIDATES)), (), dual_income=False)
    assert sorted(c.quote for c in picked) == sorted([L11_TABLE_1, L11_TABLE_2])


def test_supply_type_in_body_wins_and_title_line_is_ignored() -> None:
    candidates = [
        _cite("2026000527", 16, "Ⅱ-■22", T527_MULTI),
        _cite("2026000527", 16, "Ⅱ-■22", T527_FIRST),
        _cite("2026000527", 16, "Ⅱ-■22", T527_NEWLYWED),
    ]
    picked = select_income_table_chunks(
        candidates, ("신혼부부 특별공급",), dual_income=True, limit=1
    )
    assert [c.quote for c in picked] == [T527_NEWLYWED]
    picked = select_income_table_chunks(candidates, ("생애최초 특별공급",), dual_income=True)
    # 생애최초 행이 든 청크가 먼저, 그다음은 맞벌이 행이 든 청크
    assert [c.quote for c in picked] == [T527_FIRST, T527_MULTI]


def test_limit_applies_per_notice() -> None:
    other = [_cite("2026000527", 16, "Ⅱ-■22", T527_MULTI)] * 3
    picked = select_income_table_chunks([*L11_CANDIDATES, *other], (), dual_income=False)
    assert [c.notice_id for c in picked] == ["2026000573"] * 2 + ["2026000527"] * 2


def test_notes_list_tables_when_supply_type_is_not_confirmed() -> None:
    picked = select_income_table_chunks(L11_CANDIDATES, ("생애최초 특별공급",), dual_income=True)
    [note] = income_table_notes(L11_CANDIDATES, picked, ("생애최초 특별공급",))
    assert "15쪽 4-■14, 19쪽 4-■34" in note and "공급 유형의 표인지" in note
    # 표가 하나뿐이거나 고른 청크 본문이 물은 공급 유형을 적었으면 안내하지 않는다
    assert income_table_notes(L11_CANDIDATES[:2], L11_CANDIDATES[:2], ()) == []
    named = [
        _cite("2026000527", 16, "Ⅱ-■22", T527_NEWLYWED),
        _cite("2026000527", 23, "Ⅲ-■11-④", T527_NEWLYWED.replace(TITLE_527, "④ 소득\n")),
    ]
    assert income_table_notes(named, named[:1], ("신혼부부 특별공급",)) == []


# --- 도구 계약 (domain.search_evidence_batch) -----------------------------------------------


class _ReadOnlyTool:
    def __init__(self) -> None:
        self.reads: list[tuple[tuple[str, ...], int]] = []

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        return []

    def income_table(self, notice_ids: Any, k: int) -> list[Citation]:
        self.reads.append((tuple(notice_ids), k))
        return L11_CANDIDATES[:k]


def test_search_evidence_batch_reads_income_table_without_search_batch() -> None:
    tool = _ReadOnlyTool()
    scoped = QueryConditions(notice_ids=("2026000573", "2026000573"))
    [hits, empty] = search_evidence_batch(
        tool,
        [
            EvidenceQuery("", scoped, 2, income_table=True),
            EvidenceQuery("", QueryConditions(), 2, income_table=True),  # 공고 없음 → 빈 결과
        ],
    )
    assert hits == L11_CANDIDATES[:2] and empty == []
    assert tool.reads == [(("2026000573",), 2)]
    assert search_evidence_batch(
        FakeEvidenceTool(), [EvidenceQuery("", scoped, 2, income_table=True)]
    ) == [[]]
    with pytest.raises(ValueError):
        EvidenceQuery("", scoped, 2, correction_box=True, income_table=True)


# --- 그래프: 공고를 정한 질문 / 정하지 않은 질문 ------------------------------------------


class _Resolver:
    def resolve(self, question: str) -> NoticeReference:
        return NoticeReference(
            NoticeReferenceStatus.RESOLVED, (L11,), search_text="신혼부부 특별공급 소득 기준"
        )


class _BatchEvidence:
    def __init__(self) -> None:
        self.batches: list[list[EvidenceQuery]] = []

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        raise AssertionError("공고 안 검색은 search_batch 한 번이어야 한다")

    def search_batch(self, queries: Any) -> list[list[Citation]]:
        self.batches.append(list(queries))
        out: list[list[Citation]] = []
        for n, q in enumerate(queries):
            if q.income_table:
                out.append(L11_CANDIDATES[: q.k])
            else:
                note = (
                    "※ 9인 이상 가구 소득기준 : 8인 가구원수별 가구당 월평균소득 + 1인당 평균소득"
                )
                out.append([_cite(L11.notice_id, 14 + n, f"4-■{n}", note)])
        return out


class _Composer:
    def __init__(self) -> None:
        self.inputs: list[AnswerInput] = []

    async def stream(self, answer_input: AnswerInput):  # noqa: ANN201
        self.inputs.append(answer_input)
        yield DraftDone(status="failed", reason="test")


def _graph(evidence: Any, composer: _Composer, *, resolver: Any = None) -> AskGraph:
    unused = CompetitionResult(("세종",), None, (), 0, 0, None, {}, (), 0)
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=evidence,
        competition=FakeCompetitionTool(unused),
        commute=FakeCommuteTool(CommuteResult("정부세종청사", ())),
        settings=FAST,
        data_version=FakeDataVersionTool(AS_OF),
        composer=composer,
        resolver=resolver,
    )


def _checklist(result: Any) -> NoticeChecklistCard:
    return next(c for c in result.cards if isinstance(c, NoticeChecklistCard))


# q071 꼴: 공고를 정했고 사용자가 합산 소득 금액을 말했다 (LLM 추출기가 사정에 금액을 넣은 경우)
Q071 = "L11 신혼부부 특별공급인데 맞벌이 부부 합산 월소득 900만원이면 소득 기준 넘나요?"
Q071_SITUATIONS = ["맞벌이 부부 합산 월소득 900만원", "월 900만원"]


async def test_scoped_income_question_reads_the_table_and_keeps_user_amount_out() -> None:
    evidence, composer = _BatchEvidence(), _Composer()
    result = await _graph(evidence, composer, resolver=_Resolver()).run(
        Q071, {"household_situations": Q071_SITUATIONS}
    )
    [batch] = evidence.batches
    [table_query] = [q for q in batch if q.income_table]
    assert table_query.k == INCOME_TABLE_CANDIDATES and table_query.query == ""
    assert table_query.conditions.notice_ids == (L11.notice_id,)

    card = _checklist(result)
    tables = [e for e in card.income_proof_evidence if e.topic == INCOME_TABLE_TOPIC]
    assert [e.quote for e in tables] == [L11_TABLE_1, L11_TABLE_2]  # 맞벌이 행, 원문 그대로
    assert card.income_proof_evidence[0].topic == INCOME_TABLE_TOPIC
    # 화면 카드에도 사용자 금액을 되풀이하지 않는다 (라벨만)
    to_confirm = " ".join(card.to_confirm)
    assert not has_user_amount(to_confirm) and "만원" not in to_confirm
    assert any(t.startswith("맞벌이: ") for t in card.to_confirm)
    assert any("19쪽 4-■34" in t for t in card.to_confirm)  # 표가 여러 곳

    [ai] = composer.inputs
    payload = ai.prompt_payload()
    assert not has_user_amount(payload) and "만원" not in payload and Q071 not in payload
    sources = json.loads(payload)["sources"]
    assert any(s["text"].startswith(INCOME_TABLE_TOPIC) for s in sources)
    assert any("~9,040,516원" in s["text"] for s in sources)
    # 검색 질의(외부 임베딩 API·키워드 검색)에도 사용자 금액을 보내지 않는다
    assert all(not has_user_amount(q.query) and "만원" not in q.query for q in batch)


async def test_scoped_question_with_only_a_non_income_situation_skips_the_table() -> None:
    """소득과 상관없는 가구 사정(자녀 수)만 있는 공고 지정 질문은 소득 금액표를 읽지 않는다."""

    class _ChildResolver:
        def resolve(self, question: str) -> NoticeReference:
            return NoticeReference(
                NoticeReferenceStatus.RESOLVED, (L11,), search_text="자녀 2명인데 다자녀 배점은?"
            )

    evidence, composer = _BatchEvidence(), _Composer()
    await _graph(evidence, composer, resolver=_ChildResolver()).run(
        "L11 자녀 2명인데 다자녀 배점은?", {"household_situations": ["자녀 2명"]}
    )
    [batch] = evidence.batches
    assert not any(q.income_table for q in batch)


# n024 꼴: 공고를 정하지 않은 자격 질문 + 맞벌이 월 소득 금액
N024 = "내 소득이면 자격 돼? 맞벌이 월 600만원이야"
N024_SITUATIONS = ["맞벌이 월 600만원"]
FRAGMENT = (
    "■ 소득기준 적용\n열: 공급유형 | 가구원수별 가구당 월평균소득 비율 | 2인\n"
    "공급유형: 일반공급 | 가구원수별 가구당 월평균소득 비율: 도시근로자 가구원수별 가구당 "
    "월평균소득액의 110% | 2인: 6,024,703 / 공급유형: 일반공급 | 비율: 140% (본인 및 배우자가 "
    "모두 소득이 있는 경우) | 2인: 7,667,804"
)
RATIO = "신혼부부 특별공급 소득기준: 도시근로자 가구당 월평균소득 130%(맞벌이 200%) 이하"


async def test_unscoped_income_question_withholds_tables_and_asks_for_the_notice() -> None:
    evidence = FakeEvidenceTool(
        default=[
            _cite("2025000647", 11, "Ⅱ-3-■10", FRAGMENT),
            _cite("2026000527", 4, "■54", RATIO),
        ]
    )
    composer = _Composer()
    result = await _graph(evidence, composer).run(N024, {"household_situations": N024_SITUATIONS})
    card = _checklist(result)
    assert INCOME_TABLE_NEXT_STEP in card.to_confirm
    assert not any(e.topic == INCOME_TABLE_TOPIC for e in card.income_proof_evidence)
    assert not has_user_amount(" ".join(card.to_confirm))

    [ai] = composer.inputs
    payload = ai.prompt_payload()
    assert not has_user_amount(payload) and "만원" not in payload and N024 not in payload
    texts = [s["text"] for s in json.loads(payload)["sources"]]
    assert not any("6,024,703" in t for t in texts)  # 다른 공고의 금액표 조각은 LLM에 싣지 않는다
    assert any("130%(맞벌이 200%)" in t for t in texts)  # 비율 근거는 남긴다
    assert INCOME_TABLE_NEXT_STEP in payload
    # 화면 인용 칩과 대체 답변은 전체 근거를 그대로 쓴다 (근거 유지)
    answer = result.answer
    assert answer is not None and answer.source == "fallback"
    assert any("6,024,703" in (c.quote or "") for c in answer.citations)
    assert INCOME_TABLE_NEXT_STEP in answer.missing_info
    assert not has_user_amount(" ".join(answer.missing_info))


# --- LLM 입력 다듬기 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (L11_TABLE_1, True),
        (FRAGMENT, True),
        (T527_FIRST, True),
        (RATIO, False),  # 비율만
        ("소득 산정 기간: 전년도 소득, 근로소득원천징수영수증 제출", False),
        ("공급금액 3인 이하 세대 501,000,000원 | 4인 512,000,000원", False),  # 금액 꼴이 다름
        ("월평균소득 3인 이하 7,533,763원", False),  # 금액 하나
    ],
)
def test_is_income_amount_text(text: str, expected: bool) -> None:
    assert is_income_amount_text(text) is expected


def test_trim_keeps_table_fragments_for_scoped_questions() -> None:
    card = NoticeChecklistCard(
        status=CardStatus.OK,
        evidence=[_item(FRAGMENT, topic="공고 근거"), _item(RATIO, topic="공고 근거")],
    )
    base = build_answer_input([card], AS_OF)
    withheld = trim_prompt_sources(base, AnswerFocus(income_table_withheld=True))
    assert withheld.prompt_excluded == {1}
    kept = trim_prompt_sources(base, AnswerFocus(notice_scoped=True))
    assert kept.prompt_excluded == frozenset()


# --- 결정적 검증: 표 인용은 통과, 사용자 소득과 견주면 판정 ---------------------------------


def _item(quote: str, *, topic: str = INCOME_TABLE_TOPIC, page: int = 15) -> EvidenceItem:
    return EvidenceItem(
        topic=topic,
        notice_id="2026000573",
        document_id="applyhome-2026000573-1",
        notice_version=1,
        page=page,
        page_label=f"{page}쪽",
        item_no="4-■14",
        quote=quote,
        valid_from_version=1,
        document_kind=DocumentKind.ORIGINAL,
        applied_version_label="원공고 v1 문구, 현재 게시 버전 v1 기준",
    )


def _table_input(*to_confirm: str) -> AnswerInput:
    card = NoticeChecklistCard(
        status=CardStatus.OK,
        income_proof_evidence=[_item(L11_TABLE_1), _item(L11_TABLE_2)],
        to_confirm=list(to_confirm),
    )
    return build_answer_input([card], AS_OF)


def _draft(text: str, citations: list[int], missing: list[str] | None = None) -> AnswerDraft:
    return AnswerDraft.model_validate(
        {
            "sentences": [{"section": "소득·증빙", "text": text, "citations": citations}],
            "missing_info": missing or [],
        }
    )


QUOTE_OK = [
    "공고 2026000573 15쪽 4-■14 표에서 부부 모두 소득이 있는 경우 120% 이하 기준은 3인 이하 "
    "~9,040,516원, 4인 ~10,562,642원입니다.",
    "부부 모두 소득이 있는 경우 일반공급은 120% 초과 160% 이하로 3인 이하 9,040,517원~ "
    "12,054,021원입니다.",
    "부부 중 한 명만 소득이 있는 경우는 100% 이하, 3인 이하 ~7,533,763원입니다.",
    "본인 가구원수 열의 금액은 15쪽 4-■14 원문 표에서 확인하세요.",
]


@pytest.mark.parametrize("text", QUOTE_OK)
def test_table_quotes_pass_validation(text: str) -> None:
    ai = _table_input()
    assert validate_draft(_draft(text, [1, 2]), ai) == []


def test_range_tokens_are_grounded() -> None:
    allowed = source_numbers(L11_TABLE_2)
    for token in ("9,040,517", "12,054,021", "10,562,643", "14,083,523", "120", "160", "3"):
        assert is_grounded(token, allowed), token
    assert not is_grounded("9,000,000", allowed)


# 음성 사례: 표 금액을 옮기거나 공고 규칙을 조건·의문형으로 옮긴 문장은 판정이 아니다
INCOME_COMPARE_NEGATIVE = [
    *QUOTE_OK,
    "소득이 120%를 넘는 경우 일반공급 기준을 확인해야 합니다.",
    "월평균소득이 3인 이하 ~9,040,516원을 넘지 않아야 합니다.",
    "말씀하신 소득이 기준을 넘는지는 15쪽 원문 표에서 확인하세요.",
    "부부 모두 소득이 있는 경우의 기준이 한 명만 있는 경우보다 높습니다.",
    "기준에 미달하는 경우 부적격 처리될 수 있습니다.",
    "소득 기준에 못 미치는 경우의 처리는 원문에서 확인하세요.",
    "본인 및 배우자가 모두 소득이 있는 경우 3인 이하 15,067,526원입니다.",
    "가구원수에 맞는 열이 표 안에 있는지 확인하세요.",
    "말씀하신 소득이 기준을 넘었는지는 원문 표에서 확인하세요.",
    "표 안에 들어 있는 금액은 2025년도 도시근로자 기준입니다.",
    "이 금액은 부부 중 한 명만 소득이 있는 경우보다 높습니다.",
    "소득이 기준을 밑돌아도 자산 기준을 함께 확인해야 합니다.",
    "기준에 못 미쳐도 신청할 수 있는지는 공고 원문에서 확인하세요.",
    "말씀하신 소득이 기준을 넘어서는 안 되는지 원문에서 확인하세요.",
    # 표끼리 견주는 설명 (사용자를 가리키지 않는다)
    "맞벌이 기준(200%)은 일반 기준(130%)을 웃돕니다.",
    "부부 모두 소득이 있는 경우 기준 금액은 한 명만 있는 경우를 웃돌고 있습니다.",
    "1인 가구 기준 금액은 3인 기준을 밑돕니다.",
    # 공고 규칙을 옮기는 경계 말 (본인 지칭 없음)
    "맞벌이 소득은 도시근로자 월평균소득의 140% 이하입니다.",
    "신혼부부 우선공급 소득 기준은 3인 이하 9,040,516원 이하입니다.",
    "120% 초과 160% 이하 구간은 추첨제로 공급합니다.",
    "소득이 기준을 초과하는 경우 일반공급으로 신청합니다.",
    "표의 범위 안 금액은 세전 기준입니다.",
    "120% 초과 140% 이하 금액이 추첨제 구간에 해당합니다.",
    # 조건절로 공고 규칙을 옮긴 문장·맞벌이 행 설명 (본인 지칭 없음)
    "부부 소득이 모두 있는 경우 월평균소득 200% 기준에 해당합니다.",
    "맞벌이 소득은 도시근로자 월평균소득의 200% 범위 안입니다.",
    "부부 소득이 있는 경우 200% 기준이 적용되며, 이는 1인 소득 기준보다 높습니다.",
    INCOME_TABLE_NEXT_STEP,
]
# 양성 사례: 사용자 소득을 표 금액과 견주는 단정
INCOME_COMPARE_POSITIVE = [
    "합산 월소득 900만원은 3인 이하 9,040,516원보다 적습니다.",
    "월 600만원은 3인 이하 15,067,526원 안쪽입니다.",
    "말씀하신 600만원은 그 안에 들어갑니다.",
    "말씀하신 소득은 3인 이하 기준을 넘습니다.",
    "말씀하신 소득은 기준 금액에 못 미칩니다.",
    "가구 소득이 표 금액보다 낮습니다.",
    "합산 소득은 기준을 넘지 않습니다.",
    "소득이 기준 이내에 듭니다.",
    "소득이 기준선을 밑돕니다.",
    "말씀하신 소득은 3인 기준 9,040,516원 이하입니다.",
    "월 소득은 기준 금액을 초과합니다.",
    "말씀하신 소득은 표의 범위 안입니다.",
    "합산 소득은 기준보다 적은 편입니다.",
    "가구 소득은 기준선 아래입니다.",
    "고객님 소득은 상한보다 낮은 수준입니다.",
    "말씀하신 소득은 기준을 웃돕니다.",
    "합산 소득은 120% 구간에 해당합니다.",
]


@pytest.mark.parametrize("text", INCOME_COMPARE_NEGATIVE)
def test_income_compare_negatives(text: str) -> None:
    assert not income_compares(text)


@pytest.mark.parametrize("text", INCOME_COMPARE_POSITIVE)
def test_income_compare_positives(text: str) -> None:
    assert income_compares(text)


def test_comparing_sentence_citing_the_table_is_a_judgment() -> None:
    ai = _table_input()
    draft = _draft("말씀하신 소득은 3인 이하 ~9,040,516원 안쪽입니다.", [1])
    assert "eligibility_judgment" in validate_draft(draft, ai)
    # 같은 비교라도 missing_info에 쓰면 판정이다 (근거 인용 여부와 상관없이)
    draft = _draft(QUOTE_OK[0], [1], ["말씀하신 소득은 기준보다 적습니다."])
    assert "eligibility_judgment" in validate_draft(draft, ai)


def test_judgment_falls_back_to_cards_with_the_table_kept() -> None:
    ai = _table_input()
    answer = fallback_answer(ai, "validation_failed", ["eligibility_judgment"])
    assert answer.source == "fallback"
    assert [s.section for s in answer.sentences].count("소득·증빙") == 2
    assert {c.quote for c in answer.citations} >= {L11_TABLE_1, L11_TABLE_2}


def test_missing_info_cannot_reuse_numbers_from_situation_lines() -> None:
    # 덮어쓴 조건 등으로 사정 줄에 사용자 값이 들어와도 missing_info의 숫자 근거로 치지 않는다
    line = (
        "소득 금액: 소득 산정 기간과 제출할 증빙 서류를 공고 원문의 소득·증빙 항목에서 확인하세요."
    )
    leaked = AnswerInput(
        sources=(
            AnswerCitation(id=1, kind="notice", title="공고", text="공고 근거 | 원문: 산정 기간"),
        ),
        cards=(CardStatusNote("notice_checklist", "확인", CardStatus.OK, None, (line + " 900",)),),
    )
    draft = _draft(
        "소득 산정 기간을 확인하세요.", [1], ["말씀하신 900만원의 산정 기간을 확인하세요."]
    )
    assert "ungrounded_number" in validate_draft(draft, leaked)
    # 사정 줄이 아닌 카드 줄(표 위치 안내)의 숫자는 그대로 근거다
    note = "공고 2026000573에는 가구원수별 소득 기준표가 여러 곳(15쪽 4-■14, 19쪽 4-■34) 있습니다."
    ai = replace(leaked, cards=(replace(leaked.cards[0], to_confirm=(note,)),))
    draft = _draft("소득 산정 기간을 확인하세요.", [1], ["19쪽 4-■34 표도 확인하세요."])
    assert validate_draft(draft, ai) == []
