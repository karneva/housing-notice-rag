"""문구 겹침(coverage)과 금본/금지 판정 경계 사례."""

from __future__ import annotations

import pytest

from housing_rag.eval.dataset import EvalItem, Span
from housing_rag.eval.matcher import (
    FORBIDDEN_THRESHOLD,
    GOLD_THRESHOLD,
    RetrievedChunk,
    covers_page,
    is_forbidden,
    matched_groups,
    reachable_groups,
    span_matches,
)
from housing_rag.eval.text import compact, coverage, normalize

DOC = "applyhome-2026000570-2026046-6"


def chunk(text: str, page: int = 3, end_page: int | None = None, doc: str = DOC):
    return RetrievedChunk(document_id=doc, page=page, end_page=end_page, text=text)


# --- text ------------------------------------------------------------------


def test_normalize_and_compact() -> None:
    assert normalize("  Ａ |  b\n c ") == "a b c"
    assert compact("무주택 세대\n구성원") == "무주택세대구성원"


def test_exact_substring_is_full_coverage() -> None:
    assert coverage("소득 120% 이하", "도시근로자 월평균 소득 120% 이하인 자") == 1.0


def test_empty_quote_has_zero_coverage() -> None:
    assert coverage("   ", "아무 텍스트") == 0.0


def test_whitespace_and_line_breaks_do_not_matter() -> None:
    quote = "세대원 전원이 주택을 소유하고 있지 않은 세대의 구성원"
    text = "세대원 전원이\n주택을   소유하고 있지 않은\t세대의 구성원을 말하며"
    assert coverage(quote, text) == 1.0


def test_different_numbers_in_same_row_shape_do_not_match() -> None:
    # 같은 표의 다른 행: 글자 조각(',000')으로 맞으면 안 된다
    quote = "84A 674,800,000 67,480,000"
    other = "84B 668,100,000 66,810,000"
    assert coverage(quote, other) < 0.5


def test_number_must_match_whole() -> None:
    assert coverage("2026.12.15", "2026.12.16") == 0.0
    assert coverage("계약금 10%", "계약금 100%") < GOLD_THRESHOLD


def test_table_serialization_with_column_names_still_covers() -> None:
    # PDF 쪽 텍스트 '84A 59 123' vs 청크 '84A | 전용면적: 59 | 세대수: 123'
    quote = "84A 59 123 세대"
    text = "84A | 전용면적: 59 | 세대수: 123 세대"
    assert coverage(quote, text) >= GOLD_THRESHOLD


def test_korean_particle_attached_still_covers() -> None:
    quote = "당첨자 발표일로부터 10년간 재당첨 제한"
    text = "당첨자 발표일(2026.1.5)로부터 10년간 재당첨 제한을 적용"
    assert coverage(quote, text) >= GOLD_THRESHOLD


def test_tiny_accidental_overlaps_are_not_counted() -> None:
    assert coverage("가나다라마바사", "가 나 다 라") == 0.0


# --- matcher ---------------------------------------------------------------


def test_covers_page_uses_end_page() -> None:
    assert covers_page(chunk("x", page=3, end_page=5), 5)
    assert not covers_page(chunk("x", page=3, end_page=5), 6)
    assert not covers_page(chunk("x", page=3), 4)
    assert not covers_page(chunk("x", page=3), 2)


def test_span_requires_same_document_and_page() -> None:
    span = Span(DOC, 3, "무주택세대구성원")
    assert span_matches(span, chunk("무주택세대구성원이란"))
    assert not span_matches(span, chunk("무주택세대구성원이란", doc="applyhome-other-1-1"))
    assert not span_matches(span, chunk("무주택세대구성원이란", page=4))
    assert span_matches(span, chunk("무주택세대구성원이란", page=2, end_page=3))


def test_gold_threshold_boundary() -> None:
    span = Span(DOC, 3, "가나다라마바사아자차")  # 10자
    assert span_matches(span, chunk("가나다라마바사 ___"))  # 7/10
    assert not span_matches(span, chunk("가나다라마바 ___"))  # 6/10
    assert GOLD_THRESHOLD == 0.7 and FORBIDDEN_THRESHOLD == 0.9


def item_with(gold: list[Span], forbidden: list[Span] = ()) -> EvalItem:
    return EvalItem(
        id="q",
        question="질문",
        category="correction",
        notice_ids=("2026000570",),
        gold=tuple(gold),
        forbidden=tuple(forbidden),
    )


def test_forbidden_threshold_separates_before_and_after_rows() -> None:
    before = Span(DOC, 1, "발코니 확장비 (변경전) 12,000,000")
    after_gold = Span(DOC, 1, "발코니 확장비 (변경후) 13,500,000")
    item = item_with([after_gold], [before])
    after_chunk = chunk("정정 사항 발코니 확장비 (변경후) 13,500,000 원", page=1)
    before_chunk = chunk("정정 사항 발코니 확장비 (변경전) 12,000,000 원", page=1)
    assert not is_forbidden(item, after_chunk)
    assert matched_groups(item, after_chunk) == {DOC}
    assert is_forbidden(item, before_chunk)
    assert matched_groups(item, before_chunk) == set()


def test_forbidden_match_overrides_gold_in_mixed_chunk() -> None:
    before = Span(DOC, 1, "발코니 확장비 (변경전) 12,000,000")
    after_gold = Span(DOC, 1, "발코니 확장비 (변경후) 13,500,000")
    item = item_with([after_gold], [before])
    mixed = chunk("발코니 확장비 (변경전) 12,000,000 / 발코니 확장비 (변경후) 13,500,000", page=1)
    assert span_matches(after_gold, mixed)
    assert matched_groups(item, mixed) == set()


def test_groups_default_to_document_and_alternatives_share_group() -> None:
    other = "applyhome-2026000571-2026047-6"
    item = item_with(
        [
            Span(DOC, 3, "가나다라마바사아자차", group="g1"),
            Span(DOC, 5, "카타파하가나다라마바", group="g1"),
            Span(other, 2, "일이삼사오육칠팔구십"),
        ]
    )
    assert item.groups == ("g1", other)
    assert matched_groups(item, chunk("카타파하가나다라마바", page=5)) == {"g1"}


def test_reachable_groups_skip_forbidden_chunks() -> None:
    before = Span(DOC, 1, "발코니 확장비 (변경전) 12,000,000")
    gold = Span(DOC, 1, "발코니 확장비")
    item = item_with([gold], [before])
    only_mixed = [chunk("발코니 확장비 (변경전) 12,000,000", page=1)]
    assert reachable_groups(item, only_mixed) == set()
    assert reachable_groups(item, [*only_mixed, chunk("발코니 확장비 안내", page=1)]) == {DOC}


@pytest.mark.parametrize("text", ["", "전혀 다른 내용입니다"])
def test_unrelated_chunk_matches_nothing(text: str) -> None:
    item = item_with([Span(DOC, 3, "무주택세대구성원")])
    assert matched_groups(item, chunk(text)) == set()
