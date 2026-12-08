"""Upstage Document Parse 어댑터: elements → 줄·표 행 → 현재 파서와 같은 블록.

**합성 응답이다.** 실제 API 응답을 녹음한 것이 아니라 공식 문서
(https://console.upstage.ai/api/parse/document-parsing, 2026-12-08)의 응답 모양대로 손으로 만든
것이다. 실제 청약 공고 표가 rowspan/colspan을 어떻게 싣는지는 아직 확인하지 못했다.
"""

from __future__ import annotations

import pytest

from housing_rag.domain import BlockKind
from housing_rag.ingest.correction_notice import (
    SECTION_AFTER,
    SECTION_BEFORE,
    analyze_correction_box,
)
from housing_rag.ingest.parse_pdf import split_items, table_marker
from housing_rag.ingest.upstage_parse import (
    ResponsePart,
    UpstageResponseError,
    blocks_from_elements,
    element_lines,
    elements_to_pages,
    font_size,
    host_tables,
    html_lines,
    html_segments,
    html_table_rows,
    merge_parts,
    usage_pages,
    usage_pages_by_mode,
)


def el(category: str, html: str, page: int = 1, id: int = 0, **content: str) -> dict:
    """문서의 element 모양 (합성)."""
    return {
        "category": category,
        "content": {"html": html, "markdown": "", "text": "", **content},
        "coordinates": [{"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.1}] * 2,
        "id": id,
        "page": page,
    }


def p(text: str, page: int = 1, size: int = 14) -> dict:
    return el(
        "paragraph",
        f"<p id='0' data-category='paragraph' style='font-size:{size}px'>{text}</p>",
        page,
    )


def h1(text: str, page: int = 1, size: int = 20) -> dict:
    return el("heading1", f"<h1 id='0' style='font-size:{size}px'>{text}</h1>", page)


def table(html: str, page: int = 1) -> dict:
    return el("table", html, page)


# --- HTML → 줄 -------------------------------------------------------------------


def test_html_lines_split_on_br_and_unescape_entities() -> None:
    html = "<br><p id='3' style='font-size:14px'>첫 줄<br>둘째  줄 &amp; 끝</p>"
    assert html_lines(html) == ["첫 줄", "둘째 줄 & 끝"]


def test_font_size_reads_first_real_tag_and_defaults_to_zero() -> None:
    assert font_size("<br><h1 id='0' style='font-size:22px'>INVOICE</h1>") == 22.0
    assert font_size("<p id='1' data-category='list'>글</p>") == 0.0
    assert font_size("") == 0.0


def test_element_lines_fall_back_to_text_then_markdown() -> None:
    assert element_lines(el("paragraph", "", text="가\n나")) == ["가", "나"]
    assert element_lines(el("paragraph", "", markdown="다")) == ["다"]


def test_figure_uses_alt_only_when_html_has_no_text() -> None:
    figure = el("figure", "<figure><img id='2' alt='단지 배치도\n101동' data-coord='x' /></figure>")
    assert element_lines(figure) == ["단지 배치도", "101동"]
    assert element_lines(el("paragraph", "<p><img alt='무시'/>본문</p>")) == ["본문"]


# --- HTML 표 → 행 ----------------------------------------------------------------


def test_plain_table_keeps_empty_cells_as_empty_strings() -> None:
    html = "<table><tr><th>구분</th><th>세대수</th></tr><tr><td>84A</td><td></td></tr></table>"
    assert html_table_rows(html) == ([["구분", "세대수"], ["84A", ""]], [])


def test_colspan_and_rowspan_leave_none_where_no_cell_starts() -> None:
    html = (
        "<table>"
        "<tr><th rowspan='2'>구분</th><th colspan='2'>공급세대수</th><th rowspan='2'>계</th></tr>"
        "<tr><th>일반</th><th>특별</th></tr>"
        "<tr><td>84A</td><td>10</td><td>5</td><td>15</td></tr>"
        "</table>"
    )
    rows, caption = html_table_rows(html)
    assert caption == []
    assert rows == [
        ["구분", "공급세대수", None, "계"],
        [None, "일반", "특별", None],
        ["84A", "10", "5", "15"],
    ]


def test_spanned_header_becomes_the_same_table_block_as_pdfplumber_rows() -> None:
    """병합 머리가 pdfplumber 행과 같은 모양이라 여러 줄 머리 규칙이 그대로 돈다."""
    html = (
        "<table><tr><th rowspan='2'>구분</th><th colspan='2'>공급세대수</th></tr>"
        "<tr><th>일반</th><th>특별</th></tr>"
        "<tr><td>84A</td><td>10</td><td>5</td></tr>"
        "<tr><td>84B</td><td>7</td><td>3</td></tr></table>"
    )
    elements = [h1("Ⅰ 공급내역"), p("아래 표와 같이 공급합니다."), table(html)]
    blocks, _, _ = blocks_from_elements(elements, "D1")
    pdfplumber_rows = [
        ["구분", "공급세대수", None],
        [None, "일반", "특별"],
        ["84A", "10", "5"],
        ["84B", "7", "3"],
    ]
    page = "Ⅰ 공급내역\n아래 표와 같이 공급합니다.\n" + table_marker(0)
    expected = split_items([page], "D1", [pdfplumber_rows])
    assert [(b.kind, b.item_no, b.text) for b in blocks] == [
        (b.kind, b.item_no, b.text) for b in expected
    ]
    assert blocks[-1].kind is BlockKind.TABLE
    assert blocks[-1].table == expected[-1].table
    assert blocks[-1].table.columns == ("공급세대수 일반", "공급세대수 특별")
    assert blocks[-1].table.row_header_label == "구분"
    assert blocks[-1].table.cells == (("10", "5"), ("7", "3"))


def test_rowspan_in_first_column_carries_over_rows() -> None:
    html = (
        "<table><tr><td>구분</td><td>타입</td><td>금액</td></tr>"
        "<tr><td rowspan='2'>일반</td><td>84A</td><td>1</td></tr>"
        "<tr><td>84B</td><td>2</td></tr></table>"
    )
    rows, _ = html_table_rows(html)
    assert rows == [["구분", "타입", "금액"], ["일반", "84A", "1"], [None, "84B", "2"]]


def test_trailing_rowspan_and_broken_span_values() -> None:
    html = (
        "<table><tr><td>a</td><td rowspan='2'>b</td></tr><tr><td>c</td></tr>"
        "<tr><td colspan='x'>d</td><td rowspan='0'>e</td></tr></table>"
    )
    rows, _ = html_table_rows(html)
    assert rows == [["a", "b"], ["c", None], ["d", "e"]]


def test_cell_line_breaks_and_caption() -> None:
    html = (
        "<table><caption>[단위 : 원]</caption><thead><tr><th>항목</th><th>내용</th></tr></thead>"
        "<tbody><tr><td>계약금<br>(10%)</td><td>1,000</td></tr></tbody></table>"
    )
    rows, caption = html_table_rows(html)
    assert caption == ["[단위 : 원]"]
    assert rows == [["항목", "내용"], ["계약금\n(10%)", "1,000"]]


def test_host_table_becomes_text_and_nested_tables_become_tables() -> None:
    # 실제 응답 모양(2026000573 15쪽): 쪽 상자가 바깥 표, 소득기준 표가 칸 안의 안쪽 표
    html = (
        "<table id='56' style='font-size:14px'><thead></thead><tbody>"
        "<tr><td>입주자모집공고일</td><td>확인 시점</td></tr>"
        '<tr><td colspan="2">- 2025년도 월평균 소득 기준 '
        "<table data-nested-id='16'><thead><tr><td rowspan=\"2\">소득구분</td>"
        '<td colspan="2">소득금액</td></tr><tr><td>3인 이하</td><td>4인</td></tr></thead>'
        "<tbody><tr><td>우선공급</td><td>~7,533,763원</td><td>~8,802,202원</td></tr></tbody>"
        "</table> ※ 9인 이상 가구 소득기준<br>※ 가구원수 산정 기준"
        "<table data-nested-id='17'><tr><td>가</td><td>나</td></tr></table></td></tr>"
        "</tbody></table>"
    )
    assert host_tables(html) == frozenset({0})
    segments = html_segments(html)
    assert [s.is_table for s in segments] == [False, True, False, True]
    assert segments[0].lines == ("입주자모집공고일", "확인 시점", "- 2025년도 월평균 소득 기준")
    assert segments[1].rows == [
        ["소득구분", "소득금액", None],
        [None, "3인 이하", "4인"],
        ["우선공급", "~7,533,763원", "~8,802,202원"],
    ]
    assert segments[2].lines == ("※ 9인 이상 가구 소득기준", "※ 가구원수 산정 기준")
    assert segments[3].rows == [["가", "나"]]

    pages, tables, stats = elements_to_pages([table(html, page=15)])
    assert len(tables) == 2 and stats.tables == 2
    assert stats.host_tables_unwrapped == 1 and stats.extra_tables_in_element == 1
    texts = [ln.text for ln in pages[14]]
    assert texts[:3] == ["입주자모집공고일", "확인 시점", "- 2025년도 월평균 소득 기준"]
    assert texts[3] == table_marker(0) and texts[-1] == table_marker(1)


def test_table_without_nested_table_is_not_a_host() -> None:
    html = "<table><tr><td>a</td></tr></table><table><tr><td>b</td></tr></table>"
    assert host_tables(html) == frozenset()
    assert [s.rows for s in html_segments(html)] == [[["a"]], [["b"]]]


def test_no_table_tag_returns_none() -> None:
    assert html_table_rows("<p>표 없음</p>") is None


# --- elements → 쪽별 줄 -----------------------------------------------------------


def test_elements_group_by_page_in_order_with_sizes_and_markers() -> None:
    elements = [
        h1("1 공통 유의사항", page=1),
        p("본문 가<br>본문 나", page=1),
        table("<table><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table>", page=3),
    ]
    pages, tables, stats = elements_to_pages(elements, page_count=4)
    assert [len(pg) for pg in pages] == [3, 0, 1, 0]
    assert [(ln.text, ln.size, ln.lead_size) for ln in pages[0]] == [
        ("1 공통 유의사항", 20.0, 20.0),
        ("본문 가", 14.0, 14.0),
        ("본문 나", 14.0, 14.0),
    ]
    assert pages[2][0].text == table_marker(0)
    assert tables == [[["a", "b"], ["c", "d"]]]
    assert stats.pages == 4 and stats.pages_without_elements == 2
    assert stats.tables == 1 and stats.categories == {"heading1": 1, "paragraph": 1, "table": 1}


def test_page_number_header_footer_dropped_other_header_kept() -> None:
    elements = [
        el("header", "<header id='0' style='font-size:10px'>입주자모집공고</header>"),
        p("본문"),
        el("footer", "<footer id='2' style='font-size:10px'>- 12 -</footer>"),
        el("footer", "<footer id='3'>3 / 94</footer>", page=2),
        el("footer", "<footer id='4'>문의 1866-0000</footer>", page=2),
    ]
    pages, _, stats = elements_to_pages(elements)
    assert [ln.text for ln in pages[0]] == ["입주자모집공고", "본문"]
    # 현재 파서가 버리는 '- 12 -' 꼴만 버린다. '3 / 94'는 현재 파서처럼 본문 줄로 남는다
    assert [ln.text for ln in pages[1]] == ["3 / 94", "문의 1866-0000"]
    assert stats.page_number_elements_dropped == 1
    assert stats.header_footer_kept == 3 and stats.page_number_like_kept == 1


def test_page_number_rule_is_the_current_parsers_rule() -> None:
    from housing_rag.ingest import parse_pdf, upstage_parse

    assert upstage_parse._PAGE_NUMBER_TEXT.pattern == parse_pdf._PAGE_NUMBER.pattern
    assert upstage_parse._PAGE_NUMBER_TEXT.flags == parse_pdf._PAGE_NUMBER.flags


def test_text_outside_table_and_second_table_in_one_element_are_kept_in_order() -> None:
    html = (
        "<p>앞 글</p><table><tr><td>a</td></tr></table>"
        "<p>뒤 글<br>둘째 줄</p><table><tr><td>b</td><td>c</td></tr></table>꼬리"
    )
    segments = html_segments(html)
    assert [s.is_table for s in segments] == [False, True, False, True, False]
    assert segments[0].lines == ("앞 글",) and segments[2].lines == ("뒤 글", "둘째 줄")
    assert segments[1].rows == [["a"]] and segments[3].rows == [["b", "c"]]
    assert html_table_rows(html) == ([["a"]], [])  # 첫 표만 보는 함수는 그대로다

    pages, tables, stats = elements_to_pages([table(html), el("paragraph", html, page=2)])
    assert [ln.text for ln in pages[0]] == [
        "앞 글", table_marker(0), "뒤 글", "둘째 줄", table_marker(1), "꼬리"
    ]  # fmt: skip
    assert tables == [[["a"]], [["b", "c"]]] * 2  # category가 table이 아니어도 같다
    assert (stats.tables, stats.extra_tables_in_element, stats.table_outside_lines) == (4, 2, 8)


def test_unclosed_table_keeps_rows_received_so_far() -> None:
    assert html_table_rows("<table><tr><td>a</td><td>b") == ([["a", "b"]], [])


def test_table_without_html_becomes_text_lines_and_is_counted() -> None:
    element = el("table", "", text="| 구분 | 값 |\n|---|---|\n| a | 1 |")
    pages, tables, stats = elements_to_pages([element])
    assert tables == []
    assert pages[0][0].text == "| 구분 | 값 |"
    assert stats.tables_without_html == 1 and stats.tables == 0


def test_unknown_category_is_kept_and_unknown_chars_counted() -> None:
    pages, _, stats = elements_to_pages([el("mystery", "<p>알 수 없는 � 글자</p>")])
    assert pages[0][0].text == "알 수 없는 � 글자"
    assert stats.unknown_chars == 1


@pytest.mark.parametrize("page", [None, 0, -1, "2", True])
def test_element_without_valid_page_is_an_error(page) -> None:
    element = p("본문")
    element["page"] = page
    with pytest.raises(UpstageResponseError):
        elements_to_pages([element])


# --- elements → 블록 (split_items 그대로) ------------------------------------------


def test_blocks_keep_page_numbers_and_heading_rules() -> None:
    elements = [
        h1("1 공통 유의사항", page=2),
        p("■ 청약 자격<br>세종시 거주자", page=2),
        h1("2 공급내역", page=3),
        p("본문입니다.", page=4),
    ]
    blocks, stats, adapter = blocks_from_elements(elements, "D1", page_count=5)
    assert [(b.item_no, b.page, b.end_page) for b in blocks] == [("1-■1", 2, None), ("2", 3, 4)]
    assert blocks[0].heading == "1 공통 유의사항 > ■ 청약 자격"
    assert blocks[1].text == "2 공급내역\n본문입니다."
    assert stats.tables_seen == 0 and adapter.pages == 5


def test_section_number_without_larger_font_is_not_a_chapter() -> None:
    """현재 파서와 같은 규칙: 본문 크기의 '1 글'은 장 제목이 아니다 (category=heading1이어도)."""
    blocks, _, _ = blocks_from_elements([h1("1 공통 유의사항", size=14), p("본문입니다.")], "D1")
    assert [b.item_no for b in blocks] == [""]


def test_table_split_across_pages_is_merged_with_end_page() -> None:
    first = "<table><tr><th>구분</th><th>금액</th></tr><tr><td>84A</td><td>100</td></tr></table>"
    second = "<table><tr><th>구분</th><th>금액</th></tr><tr><td>84B</td><td>200</td></tr></table>"
    elements = [
        h1("Ⅰ 공급금액", page=1),
        table(first, page=1),
        el("footer", "<footer>- 1 -</footer>", page=1),
        table(second, page=2),
    ]
    blocks, _, _ = blocks_from_elements(elements, "D1")
    tables = [b for b in blocks if b.kind is BlockKind.TABLE]
    assert len(tables) == 1
    assert (tables[0].page, tables[0].end_page) == (1, 2)
    assert tables[0].table.rows == ("84A", "84B")  # 반복된 머리 행은 버린다


def test_correction_box_is_still_found_from_adapter_blocks() -> None:
    """정정 박스는 correction_notice가 블록에서 찾는다: 줄·표가 따로 오면 그대로 돈다."""
    before = (
        "<table><tr><th>구분</th><th>확장비</th></tr><tr><td>84A</td><td>1,000</td></tr></table>"
    )
    after = (
        "<table><tr><th>구분</th><th>확장비</th></tr><tr><td>84A</td><td>2,000</td></tr></table>"
    )
    elements = [
        p("※ 정정내용 : 발코니 확장비가 오표기되어 2026.08.06. 다음과 같이 정정합니다."),
        p("■ 입주자모집공고 12p 발코니 확장비(변경전)"),
        table(before),
        p("■ 입주자모집공고 12p 발코니 확장비(변경후)"),
        table(after),
        p("※ 단지 주요정보"),
        h1("1 공통 유의사항", page=2),
        p("본문입니다.", page=2),
    ]
    blocks, _, _ = blocks_from_elements(elements, "D1")
    box = analyze_correction_box(blocks)
    sections = {s for s in box.sections if s}
    assert {SECTION_BEFORE, SECTION_AFTER} <= sections
    by_section = {s: b.text for s, b in zip(box.sections, box.blocks, strict=True) if s}
    assert "1,000" in by_section[SECTION_BEFORE]
    assert "2,000" in by_section[SECTION_AFTER]


# --- 쪽 범위 응답 합치기 -----------------------------------------------------------


def response(elements: list[dict], pages: int) -> dict:
    return {
        "api": "2.0",
        "content": {"html": "", "markdown": "", "text": ""},
        "elements": elements,
        "model": "document-parse-260930",
        "usage": {"pages": pages, "standard": list(range(1, pages + 1)), "enhanced": []},
    }


def test_merge_parts_offsets_pages_and_ids() -> None:
    first = response([p("가", page=1), p("나", page=100)], 100)
    second = response([p("다", page=1), p("라", page=20)], 20)
    for i, element in enumerate(first["elements"] + second["elements"]):
        element["id"] = i % 2
    merged = merge_parts([ResponsePart(101, 120, second), ResponsePart(1, 100, first)])
    assert [(e["id"], e["page"]) for e in merged] == [(0, 1), (1, 100), (2, 101), (3, 120)]
    assert first["elements"][0]["page"] == 1  # 캐시에서 읽은 원본은 바꾸지 않는다
    blocks, _, _ = blocks_from_elements(merged, "D1", page_count=120)
    assert (blocks[0].page, blocks[0].end_page) == (1, 120)


def test_merge_parts_rejects_page_outside_part_and_overlap() -> None:
    with pytest.raises(UpstageResponseError, match="조각 범위"):
        merge_parts([ResponsePart(1, 10, response([p("가", page=11)], 10))])
    one = response([p("가")], 10)
    with pytest.raises(UpstageResponseError, match="겹치"):
        merge_parts([ResponsePart(1, 10, one), ResponsePart(10, 20, one)])
    with pytest.raises(UpstageResponseError, match="elements"):
        merge_parts([ResponsePart(1, 10, {"usage": {}})])


def test_usage_tolerates_missing_mode_keys() -> None:
    assert usage_pages({"usage": {"pages": 3, "standard": [1, 2, 3]}}) == 3
    assert usage_pages_by_mode({"usage": {"pages": 3, "standard": [1, 2, 3]}}) == {
        "standard": 3,
        "enhanced": 0,
    }
    assert usage_pages({}) is None
    assert usage_pages_by_mode({}) == {"standard": 0, "enhanced": 0}
