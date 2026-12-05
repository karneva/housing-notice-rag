"""정정 반영본(원공고 없이 v1로 적재한 정정공고)과 정정 안내 박스의 카드 표시.

- 정정공고 문서인데 버전 1부터 유효한 문구 = 정정 반영본 → 유효한 인용.
  적용 버전 표시: "정정 반영본 문구(2026.08.06 정정), 원공고 미보관, 현재 게시 버전 v1 기준"
- 정정 안내 박스의 변경후 문구는 '정정 안내 박스의 변경후 문구'로 표시
- 변경전·섞인 내용(section이 NON_CITABLE_SECTIONS)은 검색이 거르지만 카드도 한 번 더 뺀다
- 정정 이력: 인용에 실린 공고별 정정 안내 박스 (정정일·사유·원공고 쪽)
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from housing_rag.agent.cards import NoticeChecklistCard
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import FakeCommuteTool, FakeCompetitionTool, FakeEvidenceTool
from housing_rag.agent.graph import (
    AgentSettings,
    AskGraph,
    applied_version_label,
    correction_history_label,
    is_valid_citation,
)
from housing_rag.domain import (
    Citation,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
)
from housing_rag.ingest.correction_notice import (
    SECTION_AFTER,
    SECTION_BEFORE,
    SECTION_MIXED,
    CorrectionAwareCitation,
    CorrectionEntry,
    CorrectionNote,
    DocumentCorrectionNote,
    with_source_date,
)

NOTICE = "2026000323"
REISSUE_DOC = "applyhome-2026000323-1929369-3"
NOTE = CorrectionNote(
    date(2026, 8, 6),
    "최초 입주자모집공고 내용 중 친환경주택의 성능 수준이 오표기되어 2026.08.06. "
    "다음과 같이 정정합니다.",
    (CorrectionEntry(71, "친환경주택의 성능 수준", "적용", "미적용"),),
)
HISTORY = (DocumentCorrectionNote(NOTICE, REISSUE_DOC, NOTE),)

# 정정 반영본 본문 문구 (71쪽, v1부터 유효)
BODY = CorrectionAwareCitation(
    NOTICE,
    REISSUE_DOC,
    1,
    71,
    "12-■3",
    "고효율 가정용보일러 (다목) | 적용여부: 미적용",
    valid_from_version=1,
    document_kind=DocumentKind.CORRECTION,
    document_note=NOTE,
    notice_history=HISTORY,
)
# 1쪽 정정 안내 박스의 변경후 표
BOX_AFTER = replace(BODY, page=1, item_no="■2", section=SECTION_AFTER)
# 1쪽 정정 안내 박스의 변경전 표 (현재 문구가 아니다)
BOX_BEFORE = replace(
    BODY,
    page=1,
    item_no="■1",
    quote="고효율 가정용보일러 (다목) | 적용여부: 적용",
    section=SECTION_BEFORE,
)

SETTINGS = AgentSettings(tool_timeout_s=1.0, extractor_timeout_s=1.0, request_budget_s=3.0)


def make_graph(citations: list[Citation]) -> AskGraph:
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=FakeEvidenceTool(default=citations),
        competition=FakeCompetitionTool(CompetitionResult((), None, (), 0, 0, None, {}, (), 0)),
        commute=FakeCommuteTool(CommuteResult("", ())),
        settings=SETTINGS,
    )


async def checklist_for(citations: list[Citation]) -> NoticeChecklistCard:
    graph = make_graph(citations)
    try:
        result = await graph.run("세종 신혼부부 특별공급 확인 항목")
    finally:
        graph.close()
    card = result.cards[0]
    assert isinstance(card, NoticeChecklistCard)
    return card


def test_reissue_citation_at_version_one_is_valid() -> None:
    assert is_valid_citation(BODY)
    # 원공고 문서가 버전 2부터 유효한 것은 여전히 틀린 기록이다
    assert not is_valid_citation(
        replace(BODY, notice_version=2, valid_from_version=2, document_kind=DocumentKind.ORIGINAL)
    )


@pytest.mark.parametrize("section", [SECTION_BEFORE, SECTION_MIXED])
def test_non_citable_box_sections_are_rejected(section: str) -> None:
    assert not is_valid_citation(replace(BOX_AFTER, section=section))
    assert is_valid_citation(BOX_AFTER)


def test_reissue_label_uses_correction_date_from_document_note() -> None:
    assert applied_version_label(BODY) == (
        "정정 반영본 문구(2026.08.06 정정), 원공고 미보관, 현재 게시 버전 v1 기준"
    )
    # 나중 정정(v2)이 게시된 뒤에도 바뀌지 않은 정정 반영본 문구는 v1부터 유효
    assert applied_version_label(replace(BODY, notice_version=2)) == (
        "정정 반영본 문구(2026.08.06 정정), 원공고 미보관, 현재 게시 버전 v2 기준"
    )


def test_reissue_label_without_known_date() -> None:
    # 저장소가 정정 반영본이라고 표시했지만 박스(정정일)는 없는 문서
    flagged = CorrectionAwareCitation(
        NOTICE,
        REISSUE_DOC,
        1,
        71,
        "12-■3",
        "문구",
        valid_from_version=1,
        document_kind=DocumentKind.CORRECTION,
        reissue=True,
    )
    assert is_valid_citation(flagged)
    assert applied_version_label(flagged) == (
        "정정 반영본 문구(정정일 미상), 원공고 미보관, 현재 게시 버전 v1 기준"
    )


def test_correction_citation_at_version_one_needs_store_citation() -> None:
    """정정공고 문구가 버전 1부터 유효하려면 저장소가 낸 인용(CorrectionAwareCitation)이어야
    한다. 표시 없는 domain.Citation은 예전 규칙(정정공고 ⇒ 버전 2 이상)대로 뺀다.

    저장소 인용은 reissue 값과 문서 박스가 없어도 받는다: store.retrieval은 reissue를 채우지
    않고, 박스를 찾지 못한 정정 반영본도 많다. 이것을 빼면 그 문서의 인용이 모두 사라진다
    (리뷰 차단 항목: 박스 없는 정정 반영본의 인용 손실)."""
    plain = Citation(
        NOTICE,
        REISSUE_DOC,
        1,
        71,
        "12-■3",
        "문구",
        valid_from_version=1,
        document_kind=DocumentKind.CORRECTION,
    )
    assert not is_valid_citation(plain)
    # 박스 없는 정정 반영본: store.retrieval._to_citation이 지금 내는 모양 그대로
    boxless = CorrectionAwareCitation(
        notice_id="N",
        document_id="D",
        notice_version=1,
        page=3,
        item_no="1",
        quote="q",
        valid_from_version=1,
        document_kind=DocumentKind.CORRECTION,
    )
    assert is_valid_citation(boxless)
    assert applied_version_label(boxless) == (
        "정정 반영본 문구(정정일 미상), 원공고 미보관, 현재 게시 버전 v1 기준"
    )
    unmarked = replace(BODY, document_note=None, reissue=False)
    assert is_valid_citation(unmarked)
    assert is_valid_citation(replace(unmarked, reissue=True))
    assert is_valid_citation(BODY)  # 문서 박스가 있으면 정정 반영본
    # 버전 2 이상인 정정공고 문구는 표시 없이도 유효
    assert is_valid_citation(replace(plain, notice_version=2, valid_from_version=2))


def test_reissue_label_with_date_from_collection_record() -> None:
    """박스에 정정일이 없어 수집 기록(파일명)의 정정일로 채운 문서는 출처를 붙여 보여 준다."""
    note = with_source_date(
        CorrectionNote(
            None, "아래와 같이 정정 공고합니다.", (CorrectionEntry(45, None, None, None),)
        ),
        date(2022, 12, 16),
        "filename_date",
    )
    citation = replace(BODY, document_note=note)
    assert applied_version_label(citation) == (
        "정정 반영본 문구(2022.12.16 정정(파일명 기준)), 원공고 미보관, 현재 게시 버전 v1 기준"
    )
    assert correction_history_label(note) == "2022.12.16 정정(파일명 기준): 원공고 45쪽"


async def test_history_item_carries_date_source() -> None:
    note = with_source_date(CorrectionNote(None, None, ()), date(2022, 12, 16), "filename_date")
    history = (DocumentCorrectionNote(NOTICE, REISSUE_DOC, note),)
    card = await checklist_for([replace(BODY, document_note=note, notice_history=history)])
    (item,) = card.correction_history
    assert (item.correction_date, item.correction_date_source) == (
        date(2022, 12, 16),
        "filename_date",
    )
    assert item.label == "2022.12.16 정정(파일명 기준)"
    assert card.evidence[0].applied_version_label.startswith(
        "정정 반영본 문구(2022.12.16 정정(파일명 기준))"
    )


async def test_checklist_shows_reissue_label_box_label_and_history() -> None:
    card = await checklist_for([BODY, BOX_AFTER, BOX_BEFORE])

    # 변경전 문구는 카드에 실리지 않는다
    assert [(e.page, e.item_no) for e in card.evidence] == [(71, "12-■3"), (1, "■2")]
    assert all("적용여부: 적용" not in e.quote for e in card.evidence)
    body, box = card.evidence
    assert body.applied_version_label.startswith("정정 반영본 문구(2026.08.06 정정), 원공고 미보관")
    assert (body.section, body.section_label) == (None, None)
    assert box.section == SECTION_AFTER
    assert box.section_label == "정정 안내 박스의 변경후 문구"
    assert (box.document_kind, box.valid_from_version) == (DocumentKind.CORRECTION, 1)

    assert card.correction_history_title == "정정 이력"
    (history,) = card.correction_history
    assert (history.notice_id, history.document_id) == (NOTICE, REISSUE_DOC)
    assert history.correction_date == date(2026, 8, 6)
    assert history.reason == NOTE.reason
    assert history.original_pages == [71]
    assert history.titles == ["친환경주택의 성능 수준"]
    assert history.label == "2026.08.06 정정: 원공고 71쪽 (친환경주택의 성능 수준)"
    assert any("원공고 파일이 보관되어 있지 않아" in item for item in card.to_confirm)


async def test_plain_citations_have_no_history_or_reissue_note() -> None:
    original = Citation(
        "N1",
        "N1-orig",
        1,
        3,
        "Ⅰ-1",
        "문구",
        valid_from_version=1,
        document_kind=DocumentKind.ORIGINAL,
    )
    card = await checklist_for([original])
    assert card.correction_history == []
    assert card.evidence[0].applied_version_label == "원공고 문구, 현재 게시 버전 v1 기준"
    assert not any("정정 반영본" in item for item in card.to_confirm)


def test_history_label_variants() -> None:
    unknown = CorrectionNote(None, None, (CorrectionEntry(45, None, None, None),))
    assert correction_history_label(unknown) == "정정(정정일 미상): 원공고 45쪽"
    assert correction_history_label(CorrectionNote(None, "사유", ())) == "정정(정정일 미상)"
    two = CorrectionNote(
        date(2026, 12, 2),
        None,
        (
            CorrectionEntry(43, "발코니 확장비", None, None),
            CorrectionEntry(12, "발코니 확장비", None, None),
        ),
    )
    assert correction_history_label(two) == "2026.12.02 정정: 원공고 12쪽, 43쪽 (발코니 확장비)"


async def test_history_lists_each_document_once_in_date_order() -> None:
    later = CorrectionNote(
        date(2026, 9, 1), "두 번째 정정", (CorrectionEntry(12, None, None, None),)
    )
    history = (*HISTORY, DocumentCorrectionNote(NOTICE, "corr-2", later))
    v2 = replace(
        BODY,
        document_id="corr-2",
        notice_version=2,
        valid_from_version=2,
        document_note=later,
        notice_history=history,
    )
    card = await checklist_for([v2, replace(BODY, notice_version=2, notice_history=history)])
    assert [h.document_id for h in card.correction_history] == [REISSUE_DOC, "corr-2"]
    assert card.evidence[0].applied_version_label == "정정공고 v2 문구, 현재 게시 버전 v2 기준"


def test_history_item_drops_unknown_date_source_from_json() -> None:
    """정정일 출처가 없으면(박스 날짜) 응답 JSON에서 키를 뺀다. pydantic 2.12의
    Field(exclude_if=...)에 기대지 않는다 (pyproject는 pydantic>=2.8). 응답 스키마에는 남는다."""
    from housing_rag.agent.cards import CorrectionHistoryItem

    boxed = CorrectionHistoryItem(notice_id=NOTICE, document_id=REISSUE_DOC, label="x")
    assert "correction_date_source" not in boxed.model_dump()
    assert "correction_date_source" not in boxed.model_dump_json()
    recorded = boxed.model_copy(update={"correction_date_source": "filename_date"})
    assert recorded.model_dump()["correction_date_source"] == "filename_date"
    schema = NoticeChecklistCard.model_json_schema(mode="serialization")
    item = schema["$defs"]["CorrectionHistoryItem"]["properties"]
    assert "correction_date_source" in item and "label" in item
