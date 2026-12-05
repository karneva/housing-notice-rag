"""parse_pdf 리뷰·평가에서 나온 문제의 단위 테스트.

- 순위 제약: 강조 소제목은 열린 본문 목록·■를 닫는다 (본문 목록이 뒤 제목을 삼키지 않게)
- 표 제목 행: 오른쪽에 덧붙은 빈 열('')·공백 칸이 있어도 제목 행이다
- 장식용 빈 표는 버리고(ParseStats), 값 칸 없는 표는 글 블록으로 바꾼다 (게시 전 검증 empty_table)
- 표 캡션 길이 상한: 이어 붙인 캡션이 150자를 넘으면 제목 행을 표 앞 글 블록으로 뺀다
- 정정 안내 상자의 끝('※ 단지 주요정보'), 떨어진 '※' 기호, 정정 안내 문장, 문장인 번호 줄
"""

from __future__ import annotations

from housing_rag.domain import BlockKind
from housing_rag.ingest.chunking import TABLE_CAPTION_MAX_CHARS, chunk_blocks
from housing_rag.ingest.parse_pdf import (
    STATEMENT_TITLE_CHARS,
    PageLine,
    ParseStats,
    _is_title_row,
    is_blank_table,
    split_items,
    split_leading_text_rows,
    table_from_rows,
    table_marker,
)

BODY = 9.0
LONG = "본문 설명이 이어지는 긴 줄입니다. 글자 수가 가장 많은 크기를 본문 크기로 정합니다."


def L(text: str, lead: float = BODY, size: float | None = None) -> PageLine:  # noqa: N802
    return PageLine(text, size if size is not None else lead, lead)


def paths(blocks):
    return [(b.item_no, b.heading) for b in blocks]


# --- 순위 제약 -------------------------------------------------------------------


def test_emphasized_subsection_closes_open_body_list_and_bullets():
    page = [
        L(LONG),
        L("5 일반공급", 12),
        L("가. 본문 목록 첫째"),
        L(LONG),
        L("1. 공급규모", 10.5),  # 강조 소제목: 본문 '가.' 아래로 들어가지 않는다
        L("■ 주택형별 공급세대수"),
        L("① 첫째"),
        L("2. 공급대상", 10.5),  # ■와 '①'을 닫고 '1.'의 형제가 된다
        L("■ 공급대상 안내"),
    ]
    assert [b.item_no for b in split_items([page])] == [
        "",
        "5-가",
        "5-1-■1-①",
        "5-2-■1",
    ]


def test_bullet_closes_body_list_opened_before_any_bullet():
    # 장 아래 ■가 아직 없을 때 열린 본문 목록이 뒤의 ■ 항목들을 모두 삼키던 문제
    page = [L(LONG), L("3 신청자격", 12), L("1. 첫째 조건"), L("2. 둘째 조건")]
    page += [L("■ 특별공급"), L(LONG), L("■ 일반공급"), L("가. 1순위"), L("■ 유의사항")]
    assert [b.item_no for b in split_items([page])] == [
        "",
        "3-1",
        "3-2",
        "3-■1",
        "3-■2-가",
        "3-■3",
    ]


# --- 표 제목 행 --------------------------------------------------------------------


def test_title_row_with_trailing_empty_or_blank_column():
    assert _is_title_row(["전폭 문단", None, None, None, None, None, ""])
    assert _is_title_row(["전폭 문단", None, " ", "\n"])  # 공백 칸도 '글 없음'
    assert not _is_title_row(["값이 빈 데이터 행", "", ""])  # 병합 칸이 하나도 없으면 아니다
    assert not _is_title_row([" ", None, None])
    assert not _is_title_row(["구분", None, "값"])


def test_full_width_paragraph_row_with_trailing_empty_column_becomes_caption():
    rows = [
        ["▣ 발코니 확장 유의사항", None, None, None, None, None, ""],
        ["구분", "59A", "84A", "84B", "99A", "114A", ""],
        ["확장비", "1", "2", "3", "4", "5", ""],
    ]
    table = table_from_rows(rows, 28, "D", "1").table
    assert table.caption == "▣ 발코니 확장 유의사항"
    assert table.columns == ("59A", "84A", "84B", "99A", "114A")  # 문단이 열 제목에 복사되지 않음
    assert table.cells == (("1", "2", "3", "4", "5"),)


# --- 빈 표 --------------------------------------------------------------------------


def test_blank_tables_are_dropped_and_counted():
    assert is_blank_table([[None, ""], [" ", "\n"]])
    assert is_blank_table([])
    assert not is_blank_table([[None, "값"]])
    page = [L("1 공급", 12), L(LONG), L(table_marker(0)), L(table_marker(1))]
    stats = ParseStats()
    tables = [[["", None], [" ", ""]], [["구분", "세대수"], ["신혼부부", "10"]]]
    blocks = split_items([page], "D", tables, stats=stats)
    assert [b.kind for b in blocks] == [BlockKind.TEXT, BlockKind.TABLE]
    assert stats.empty_tables_dropped == 1


def test_blank_table_between_pages_does_not_break_continuation():
    header = ["구분", "세대수"]
    pages = [
        [L("1 공급", 12), L(LONG), L(table_marker(0))],
        [L(table_marker(1)), L(table_marker(2))],  # 다음 쪽 맨 앞의 장식 빈 표
    ]
    tables = [[header, ["신혼부부", "10"]], [[None, " "]], [header, ["생애최초", "5"]]]
    blocks = split_items(pages, "D", tables)
    # 빈 표는 이어짐을 끊지 않는다. 2쪽 첫 표 마커가 빈 표라 이어짐 판정은 다음 표가 받는다
    assert [(b.kind, b.page) for b in blocks] == [(BlockKind.TEXT, 1), (BlockKind.TABLE, 1)]
    assert blocks[1].table.rows == ("신혼부부", "생애최초")


def test_table_without_value_cells_becomes_text_block():
    # 2026000323 1쪽: 한 행짜리 '단지 주요정보 | (분양문의) …' 상자가 '빈 표'가 되던 문제
    one_row = table_from_rows([["단지 주요정보", "(분양문의) 044-866-3666"]], 1, "D", "")
    assert one_row.kind is BlockKind.TEXT and one_row.table is None
    assert one_row.text == "단지 주요정보 | (분양문의) 044-866-3666"
    # 제목 행 + 한 행 (2025000530 19쪽 '사업주체' 상자)
    titled = table_from_rows(
        [["사업주체", None], ["◈ 사업주체 : OO공단", "◈ 주소 : 제주"]], 19, "D", "9"
    )
    assert titled.kind is BlockKind.TEXT
    assert titled.text == "사업주체\n◈ 사업주체 : OO공단 | ◈ 주소 : 제주"
    # 행 제목만 있고 값 칸이 모두 빈 표
    labels = table_from_rows([["구분", "A", "B"], ["가", "", ""], ["나", None, ""]], 3, "D", "1")
    assert labels.kind is BlockKind.TEXT
    assert labels.text == "구분 | A | B\n가\n나"
    # 값 칸이 하나라도 있으면 그대로 표
    assert table_from_rows([["구분", "A"], ["가", "1"]], 3, "D", "1").kind is BlockKind.TABLE


def test_header_only_table_at_page_end_still_takes_continuation():
    header = ["구분", "세대수"]
    pages = [
        [L("1 공급", 12), L(LONG), L(table_marker(0))],
        [L(table_marker(1))],
    ]
    blocks = split_items(pages, "D", [[header], [header, ["신혼부부", "10"]]])
    assert [(b.kind, b.page, b.end_page) for b in blocks] == [
        (BlockKind.TEXT, 1, None),
        (BlockKind.TABLE, 1, 2),
    ]
    assert blocks[1].table.rows == ("신혼부부",)


# --- 표 캡션 길이 ------------------------------------------------------------------


def test_title_rows_that_would_make_caption_too_long_go_to_text():
    title_a = "▣ 추가 선택품목 " + "가" * 60  # 70자
    title_b = "※ 상기 금액은 부가가치세가 포함된 금액입니다 " + "나" * 50
    rows = [[title_a, None], [title_b, None], ["구분", "금액"], ["에어컨", "100"]]
    caption = "■ 추가선택품목 금액 및 제공 품목 현황 (단위: 원)"
    lines, kept = split_leading_text_rows(rows, caption)
    assert lines == [title_b]
    assert kept[0] == [title_a, None]
    assert len(f"{caption} / {title_a}") <= TABLE_CAPTION_MAX_CHARS

    stats = ParseStats()
    page = [L("4 공급금액", 12), L(LONG), L(caption), L(table_marker(0))]
    blocks = split_items([page], "D", [rows], stats=stats)
    table_block = next(b for b in blocks if b.kind is BlockKind.TABLE)
    assert len(table_block.table.caption) <= TABLE_CAPTION_MAX_CHARS
    text = "\n".join(b.text for b in blocks if b.kind is BlockKind.TEXT)
    assert title_b in text  # 긴 제목 글은 표 앞 글 블록에 한 번
    assert stats.title_rows_to_text == 1


# --- 정정 안내 상자 ----------------------------------------------------------------


def box_page() -> list[PageLine]:
    return [
        L("세종 OO 입주자모집공고(정정)", 20),
        L("※ 정정내용 최초 입주자모집공고 내용 중 일부가 오표기되어 다음과 같이 정정합니다.", 11),
        L("■ 입주자모집공고 71p 친환경주택의 성능 수준(변경전)", 11),
        L(table_marker(0)),
        L("■ 입주자모집공고 71p 친환경주택의 성능 수준(변경후)", 11),
        L(table_marker(1)),
        L(table_marker(2)),  # '단지 주요정보 | (분양문의)' 상자
        L("※", 12),  # 상자 옆에 떨어진 기호
        L(table_marker(3)),  # 일정 표
        L("- 1 -", 10),
    ]


BOX_TABLES = [
    [["구 분", "적용여부"], ["보일러", "적용"]],
    [["구 분", "적용여부"], ["보일러", "미적용"]],
    [["단지 주요정보", "(분양문의) 044-866-3666"]],
    [["구분", "당첨자발표일"], ["일정", "2026.08.19."]],
]


def test_blocks_after_correction_box_do_not_inherit_after_heading():
    page2 = [L("1 공통 유의사항", 12), L("■ 청약홈 콜센터 상담내용은 법적 효력이 없습니다.")]
    page2 += [L(LONG)] * 6
    blocks = split_items([box_page(), page2], "D", BOX_TABLES)
    assert [(b.page, b.kind, b.item_no, b.heading[-5:]) for b in blocks] == [
        (1, BlockKind.TEXT, "", ""),
        (1, BlockKind.TABLE, "■1", "(변경전)"),
        (1, BlockKind.TABLE, "■2", "(변경후)"),
        (1, BlockKind.TEXT, "", ""),
        (1, BlockKind.TABLE, "", ""),
        (2, BlockKind.TEXT, "1-■1", "없습니다."),
    ]
    # '※'는 혼자 블록이 되지 않고 상자 글 앞에 붙는다 (가짜 열 제목도 아니다)
    assert blocks[3].text == "※ 단지 주요정보 | (분양문의) 044-866-3666"
    assert blocks[4].table.caption == ""


def test_box_end_line_closes_preamble_items():
    # 2024000188 꼴: '※ 단지 주요정보'가 줄로 뽑힌 경우
    page = [
        L("OO 입주자 모집공고", 18),
        L("■ 공급금액 및 납부일정 (변경 후)", 11),
        L(table_marker(0)),
        L("※ 단지 주요정보", 11),
        L(table_marker(1)),
    ]
    page2 = [L("Ⅰ 공통 유의사항", 12)] + [L(LONG)] * 4
    tables = [BOX_TABLES[1], BOX_TABLES[3]]
    blocks = split_items([page, page2], "D", tables)
    assert [(b.kind, b.item_no) for b in blocks] == [
        (BlockKind.TEXT, ""),
        (BlockKind.TABLE, "■1"),
        (BlockKind.TEXT, ""),
        (BlockKind.TABLE, ""),
        (BlockKind.TEXT, "Ⅰ"),
    ]
    assert blocks[2].text == "※ 단지 주요정보"


def test_box_end_marker_inside_a_chapter_is_ordinary_text():
    page = [L("1 공통", 12), L("■ 안내"), L("※ 단지 주요정보는 1쪽을 보십시오"), L(LONG)]
    assert [b.item_no for b in split_items([page])] == ["1-■1"]


def test_lone_mark_line_is_attached_to_next_line_and_never_a_block():
    page = [L("1 공통", 12), L(LONG), L(table_marker(0)), L("※"), L("뒤 문장입니다.")]
    blocks = split_items([page], "D", [[["구분", "값"], ["가", "1"]]])
    assert blocks[-1].text == "※ 뒤 문장입니다."
    assert all(b.text.strip() != "※" for b in blocks)


def test_correction_statement_in_preamble_is_not_a_heading():
    # 2022000696: '▣ … 정정 공고합니다.'가 맨 위 제목이 되어 뒤 항목·본문을 모두 품던 문제
    page1 = [
        L("OO 아파트 입주자 모집공고", 18),
        L("▣ 2022년 12월 9일자 청약 home에 게시된 입주자모집공고를 아래와 같이 정정 공고합니다."),
        L("■ 플러스 옵션 납부계좌(45p)"),
        L(table_marker(0)),
        L("■ 감리회사 및 감리금액(60p)"),
        L(LONG),
    ]
    page2 = [L("1 공통 유의사항", 12), L("■ 견본주택은 사전예약제로 운영합니다.")] + [L(LONG)] * 3
    blocks = split_items([page1, page2], "D", [[["구분", "기존"], ["계약금", "농협"]]])
    assert [b.item_no for b in blocks] == ["", "■1", "■2", "1-■1"]
    assert "정정 공고합니다." in blocks[0].text
    # 장 안의 ■ 문장은 그대로 항목이다
    assert blocks[-1].heading == "1 공통 유의사항 > ■ 견본주택은 사전예약제로 운영합니다."


def test_long_sentence_opening_a_list_keeps_boundary_with_short_title():
    sentence = "① 주택소유 여부는 입주자모집공고일 현재 세대원 전원의 소유 여부로 판단하며, " + (
        "전산검색 결과에 따라 부적격 여부를 확인하시기 바랍니다."
    )
    assert len(sentence) > 60
    stats = ParseStats()
    page = [L(LONG), L("2 신청자격", 12), L("■ 주택소유"), L(sentence), L("② 두 번째 문장")]
    blocks = split_items([page], stats=stats)
    # 문장도 목록 경계다: 다음 형제 '②'가 '직전 번호 + 1'로 항목이 된다
    assert [b.item_no for b in blocks] == ["", "2-■1-①", "2-■1-②"]
    assert stats.sentence_headings == 1
    first = blocks[1]
    assert first.text == sentence  # 문장 전체는 본문에
    title = first.heading.split(" > ")[-1]
    assert title.endswith("…") and len(title) <= STATEMENT_TITLE_CHARS + 1  # 제목 글만 짧게
    assert sentence not in blocks[2].heading
    # 이미 열린 목록의 다음 번호는 길어도 항목이다
    long_second = "② " + sentence[2:]
    page = [L(LONG), L("2 신청자격", 12), L("■ 주택소유"), L("① 짧은 첫 항목"), L(long_second)]
    assert [b.item_no for b in split_items([page])] == ["", "2-■1-①", "2-■1-②"]


# --- 3차 리뷰: 문장 목록 경계, 긴 제목 줄, 상자 끝 칸, 캡션 재측정, 글이 된 표의 제목 ------------

HUG_FIRST = (
    "① 공사는 다음 각 호의 어느 하나에 해당하는 경우(분양계약 양도자에 대하여 다음 각 호의 "
    "사유가 있는 경우를 포함)에는 주택분양보증채무를 이행하지 아니합니다."
)


def test_statement_list_opener_keeps_boundary_for_next_sibling():
    # HUG 보증 조항 (2024000171 51쪽): ①이 문장이라 본문으로 두면 '②'가 '17.'의 본문이 되던 문제
    assert len(HUG_FIRST) > 60
    page = [
        L(LONG),
        L("13 기타 유의사항", 12),
        L("■ 주택도시보증공사 보증 안내"),
        L(HUG_FIRST),
        L("1. 천재지변으로 인한 채무"),
        L("2. 대물변제로 인한 채무"),
        L("② 공사가 제6조에 따라 분양이행으로 보증채무를 이행하는 경우"),
    ]
    blocks = split_items([page])
    assert [b.item_no for b in blocks] == [
        "",
        "13-■1-①",
        "13-■1-①-1",
        "13-■1-①-2",
        "13-■1-②",
    ]
    assert blocks[1].text == HUG_FIRST  # 문장 전체는 ① 블록 본문
    assert HUG_FIRST not in blocks[2].heading  # 하위 heading에는 짧은 제목 글만
    assert blocks[2].heading.split(" > ")[-2].endswith("…")


def test_heading_line_over_100_chars_survives_in_block_text_and_chunks():
    long_heading = "■ " + "가" * 98 + "TAIL_SHOULD_SURVIVE"
    page = [L(LONG), L("1 개요", 12), L(long_heading), L("본문")]
    blocks = split_items([page], "D")
    item = next(b for b in blocks if b.item_no == "1-■1")
    assert long_heading in item.text  # 본문에는 줄 전체
    assert "TAIL" not in item.heading  # heading만 100자에서 자른다
    chunks = chunk_blocks("N", blocks).chunks
    assert any("TAIL_SHOULD_SURVIVE" in c.text for c in chunks)
    # 바로 아래 하위 제목이 와도 잘린 제목 줄의 블록은 버리지 않는다
    page = [L(LONG), L("1 개요", 12), L(long_heading), L("가. 하위 항목"), L("본문")]
    blocks = split_items([page], "D")
    assert [b.item_no for b in blocks] == ["", "1-■1", "1-■1-가"]
    assert "TAIL_SHOULD_SURVIVE" in blocks[1].text


def test_box_end_table_with_mark_in_its_own_cell_closes_preamble_items():
    # 2025000628 2쪽: ['※', '단지 주요정보', '(분양문의) 1660-2792']처럼 칸이 나뉘면
    # 상자가 닫히지 않던 문제
    page = [
        L("OO 입주자모집공고(정정)", 18),
        L("▣ 개별 유상옵션 [변경후]", 11),
        L(table_marker(0)),
        L(table_marker(1)),
        L(table_marker(2)),
    ]
    page2 = [L("1 공통 유의사항", 12), L("■ 안내")] + [L(LONG)] * 4
    tables = [BOX_TABLES[1], [["※", "단지 주요정보", "(분양문의) 1660-2792"]], BOX_TABLES[3]]
    blocks = split_items([page, page2], "D", tables)
    assert [(b.kind, b.item_no) for b in blocks] == [
        (BlockKind.TEXT, ""),
        (BlockKind.TABLE, "▣1"),
        (BlockKind.TEXT, ""),
        (BlockKind.TABLE, ""),
        (BlockKind.TEXT, "1-■1"),
    ]
    assert "[변경후]" not in blocks[3].heading


def test_caption_is_remeasured_after_moved_title_row_becomes_heading():
    # 2024000237 45쪽: 돌린 제목 행이 새 제목이 되어 캡션이 150자를 넘고 잘려 사라지던 문제
    moved = "① 면적을 계산상 " + "가" * 100  # 100자 넘음: 본문 줄로 돌려 제목이 된다
    kept = "어린이놀이터 2개소 " + "나" * 70  # 첫 캡션(짧은 ■)과는 150자 안
    rows = [[moved, None], [kept, None], ["구분", "면적"], ["A동", "1"]]
    page = [L("4 단지", 12), L(LONG), L("■ 공용시설"), L(table_marker(0))]
    blocks = split_items([page], "D", [rows])
    table_block = next(b for b in blocks if b.kind is BlockKind.TABLE)
    assert table_block.item_no == "4-■1-①"
    assert len(table_block.table.caption) <= TABLE_CAPTION_MAX_CHARS
    text = "\n".join(b.text for b in blocks if b.kind is BlockKind.TEXT)
    assert kept in text  # 캡션에서 잘려 사라지지 않고 글 블록에 있다


def test_table_turned_to_text_keeps_heading_text_of_dropped_heading_only_block():
    # 2024000153 15쪽: 제목만 있는 블록은 버리고 표가 글 블록이 되어,
    # 제목 글이 청크 본문에서 사라지던 문제
    heading = "■ 만60세 이상의 직계존속이 주택을 소유한 경우 유주택자에 해당"
    page = [L("1 공급", 12), L(LONG), L(heading), L(table_marker(0))]
    box = [["※ 상자 첫째 줄"], ["상자 둘째 줄"]]  # 한 열짜리 상자: 글 블록이 된다
    blocks = split_items([page], "D", [box])
    assert blocks[-1].kind is BlockKind.TEXT and blocks[-1].item_no == "1-■1"
    assert blocks[-1].text == f"{heading}\n※ 상자 첫째 줄\n상자 둘째 줄"
    # 제목 아래 본문이 있으면(제목 블록이 남으면) 되풀이하지 않는다
    page = [L("1 공급", 12), L(LONG), L(heading), L("본문"), L(table_marker(0))]
    blocks = split_items([page], "D", [box])
    assert blocks[-1].text == "※ 상자 첫째 줄\n상자 둘째 줄"


def test_emphasized_circled_mark_does_not_close_bullets():
    # 크게 그린 원문자는 ■를 닫고 뒤 ■들의 부모가 되지 않는다 ('1.' 소제목만 닫는다)
    page = [L(LONG), L("3 신청자격", 12), L("■ 특별공급"), L("① 첫째", 11), L("■ 일반공급")]
    assert [b.item_no for b in split_items([page])] == ["", "3-■1-①", "3-■2"]


def test_parse_stats_count_tables_seen_dropped_and_turned_to_text():
    page = [L("1 공급", 12), L(LONG)] + [L(table_marker(i)) for i in range(3)]
    tables = [[[None, ""]], [["단지 주요정보", "(분양문의) 1"]], [["구분", "값"], ["가", "1"]]]
    stats = ParseStats()
    split_items([page], "D", tables, stats=stats)
    assert (stats.tables_seen, stats.empty_tables_dropped, stats.tables_to_text) == (3, 1, 1)
    assert stats.tables_kept == 1
