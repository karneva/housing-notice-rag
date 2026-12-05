"""parse_pdf 제목 판정·표 머리 처리 단위 테스트.

실제 청약홈 공고(세종 15건)에서 본 꼴을 줄·글자 크기로 흉내 낸다. 본문 9pt 기준:
- '1 공통 유의사항': 색 상자 안 12pt 번호 + 제목 (마침표 없음)
- '5 일반공급 (「주택공급에 관한 규칙」 제28조)': 번호·제목만 12pt, 괄호는 9pt
- 'Ⅰ 공급내역 및 공급금액': 옛 공고의 12pt 로마 숫자 장
- '1. 공급규모': 옛 공고의 10.5pt 소제목, 본문 안 '1.' 목록과 구분해야 한다
- '■' 항목, '▣' 하위 항목, '가.' 목록, '※' 참고
"""

from __future__ import annotations

from types import SimpleNamespace

from housing_rag.domain import BlockKind, TableData
from housing_rag.ingest.parse_pdf import (
    PageLine,
    _split_heading_rows,
    _table_rows,
    _usable_tables,
    body_font_size,
    drop_repeated_header,
    is_table_continuation,
    split_items,
    table_from_rows,
    table_marker,
)

BODY = 9.0
LONG = "본문 설명이 이어지는 긴 줄입니다. 글자 수가 가장 많은 크기를 본문 크기로 정합니다."


def L(text: str, lead: float = BODY, size: float | None = None) -> PageLine:  # noqa: N802
    """크기를 아는 줄. lead는 첫 글자 크기, size는 줄 대부분의 크기 (없으면 lead)."""
    return PageLine(text, size if size is not None else lead, lead)


def items(blocks):
    return [(b.item_no, b.text) for b in blocks]


# --- 제목 판정 -------------------------------------------------------------------


def test_box_section_titles_bullets_and_lists_nest_without_swallowing():
    page = [
        L("세종 OO 입주자모집공고", 20),
        L("※ 정정내용 최초 입주자모집공고 내용 중 일부가 오표기되어 다음과 같이 정정합니다.", 11),
        L("1 공통 유의사항", 12),
        L("■ 청약홈 콜센터 상담내용은 법적 효력이 없으므로 참고자료로만 활용해 주시기 바랍니다."),
        L("청약자 본인에게 책임이 있으니 유의하여 주시기 바랍니다."),
        L("■ 「주택공급에 관한 규칙」에 의거 ‘세대’의 정의가 변경되었습니다."),
        L("- “세대”란 다음 각 목의 사람으로 구성된 집단"),
        L("가. 주택공급신청자"),
        L("나. 주택공급신청자의 배우자"),
        # 다음 ■가 가.~나. 목록을 닫는다 (예전에는 목록이 뒤 항목을 모두 삼켰다)
        L("■ 분양권등을 소유한 경우 주택을 소유한 것으로 봅니다."),
        L("5 일반공급 (「주택공급에 관한 규칙」 제28조)", lead=12, size=BODY),
        L("■ 일반공급 1순위 요건"),
        L("1. 청약통장 가입 후 6개월이 지났을 것"),
        L("2. 지역별·면적별 예치금을 충족할 것"),
        L("다. 본문 줄바꿈으로 줄 앞에 온 조각"),  # 열린 '가.' 목록이 없고 '가'가 아니라 본문
        L("※ 2순위는 1순위에 해당하지 않는 분"),  # 참고는 제목이 아니다
    ]
    blocks = split_items([page], "D")
    assert items(blocks) == [
        (
            "",
            "세종 OO 입주자모집공고\n"
            "※ 정정내용 최초 입주자모집공고 내용 중 일부가 오표기되어 다음과 같이 정정합니다.",
        ),
        # '1 공통 유의사항'은 바로 ■ 하위 항목이 와서 따로 블록이 되지 않는다
        (
            "1-■1",
            "■ 청약홈 콜센터 상담내용은 법적 효력이 없으므로 참고자료로만 활용해 주시기 바랍니다.\n"
            "청약자 본인에게 책임이 있으니 유의하여 주시기 바랍니다.",
        ),
        (
            "1-■2",
            "■ 「주택공급에 관한 규칙」에 의거 ‘세대’의 정의가 변경되었습니다.\n"
            "- “세대”란 다음 각 목의 사람으로 구성된 집단",
        ),
        ("1-■2-가", "가. 주택공급신청자"),
        ("1-■2-나", "나. 주택공급신청자의 배우자"),
        ("1-■3", "■ 분양권등을 소유한 경우 주택을 소유한 것으로 봅니다."),
        ("5-■1-1", "1. 청약통장 가입 후 6개월이 지났을 것"),
        (
            "5-■1-2",
            "2. 지역별·면적별 예치금을 충족할 것\n"
            "다. 본문 줄바꿈으로 줄 앞에 온 조각\n"
            "※ 2순위는 1순위에 해당하지 않는 분",
        ),
    ]
    assert blocks[3].heading == (
        "1 공통 유의사항 > ■ 「주택공급에 관한 규칙」에 의거 ‘세대’의 정의가 변경되었습니다. > "
        "가. 주택공급신청자"
    )
    assert blocks[-1].heading.startswith(
        "5 일반공급 (「주택공급에 관한 규칙」 제28조) > ■ 일반공급"
    )


def test_section_number_needs_larger_type_and_roman_needs_it_when_size_known():
    page = [
        L(LONG),
        L("1 공통 유의사항"),  # 본문 크기: 표 행 같은 '숫자 + 글'일 뿐
        L("2 인덕션 전타입 쿠첸 주방 500,000"),
        L("Ⅰ 문 방화문틀 및 문짝"),  # 본문 크기의 로마 숫자도 장이 아니다
        L("Ⅰ 공급내역 및 공급금액", 12),
        L("Ⅱ 특별공급", 12),
        L("Ⅸ 기타", 12),  # 강조된 장은 번호가 건너뛰어도 인정 (Ⅲ~Ⅷ 생략)
    ]
    assert [b.item_no for b in split_items([page])] == ["", "Ⅰ", "Ⅱ", "Ⅸ"]
    # 크기를 모르는 문자열은 로마 숫자가 다음 번호일 때만 장, 숫자+공백은 장이 아니다
    text = "Ⅰ 공급\n1 공통 유의사항\nⅢ 건너뜀\nⅡ 신청"
    assert items(split_items([text])) == [
        ("Ⅰ", "Ⅰ 공급\n1 공통 유의사항\nⅢ 건너뜀"),
        ("Ⅱ", "Ⅱ 신청"),
    ]


def test_emphasized_subsection_numbers_are_separate_from_body_number_lists():
    page = [
        L("Ⅰ 공급내역", 12),
        L("1. 공급규모", 10.5),
        L("■ 총 1,035세대 중 공공분양주택 560세대"),
        L("세부 내용"),
        L("1. 본문 목록의 첫째 줄입니다"),  # 본문 크기 '1.' 목록은 ■ 아래에 새로 연다
        L("2. 본문 목록의 둘째 줄입니다"),
        L("2. 공급대상", 10.5),  # 강조된 '2.'는 소제목 '1.'의 형제
        L("■ 주택형별 공급세대수"),
        L("3. 본문 크기 3.은 소제목이 아니다"),  # 열린 본문 목록이 없고 '1'이 아니라 본문
    ]
    assert [b.item_no for b in split_items([page])] == [
        "Ⅰ-1-■1",
        "Ⅰ-1-■1-1",
        "Ⅰ-1-■1-2",
        "Ⅰ-2-■1",
    ]


def test_repeated_emphasized_number_gets_suffix_so_item_no_stays_unique():
    page = [
        L("Ⅷ 유의사항 및 기타 안내사항", 12),
        L("1. 유의사항", 10.5),
        L(LONG),
        L("2. 내진성능 및 친환경주택성능의 표기", 10.5),
        L(LONG),
        L("2. 분양보증", 10.5),  # 원문 번호 오기: 2가 두 번
        L(LONG),
        L("3. 감리회사 및 감리금액", 10.5),
        L(LONG),
    ]
    blocks = split_items([page])
    assert [b.item_no for b in blocks] == ["Ⅷ-1", "Ⅷ-2", "Ⅷ-2#2", "Ⅷ-3"]
    assert blocks[2].heading == "Ⅷ 유의사항 및 기타 안내사항 > 2. 분양보증"


def test_sub_bullets_nest_under_bullets_and_next_bullet_closes_them():
    page = [
        L("Ⅱ 특별공급 신청자격 및 당첨자 선정방법", 12),
        L("■ 기관추천 특별공급(「주택공급에 관한 규칙」 제35조)"),
        L("▣ 신청자격"),
        L("- 최초 입주자모집공고일 현재 무주택세대구성원"),
        L("▣ 당첨자 선정방법"),
        L("- 해당 기관에서 선정"),
        L("■ 다자녀가구 특별공급(「주택공급에 관한 규칙」 제40조)"),
        L("▣ 신청자격"),
        L("- 미성년 자녀 2명 이상"),
    ]
    assert [b.item_no for b in split_items([page])] == [
        "Ⅱ-■1-▣1",
        "Ⅱ-■1-▣2",
        "Ⅱ-■2-▣1",
    ]


def test_body_number_list_before_first_bullet_never_parents_bullets():
    # 2026000573 23쪽: 장 머리의 '①~③' 본문 목록 뒤에 그 장의 ■ 항목들이 온다
    page = [
        L(LONG),
        L(LONG),
        L("5 일반공급", 12),
        L("① 청약예금 : 6개월 경과"),
        L("② 청약부금 : 6개월 경과"),
        L("③ 주택청약종합저축 : 6개월 경과"),
        L("■ 당첨자 선정 순서"),
        L("가. 1순위 내 경쟁 시 가점제"),
        L("▣ 가점 산정 기준"),  # 본문 목록 '가.'를 닫고 ■ 아래로
        L("■ ②가점"),
        L("1. 무주택기간"),
        L("2. 부양가족수"),
        L("■ 입주예정일 : 2029년 03월 예정"),
    ]
    blocks = split_items([page])
    assert [b.item_no for b in blocks] == [
        "",
        "5-①",
        "5-②",
        "5-③",
        "5-■1-가",
        "5-■1-▣1",
        "5-■2-1",
        "5-■2-2",
        "5-■3",
    ]
    assert blocks[-1].heading == "5 일반공급 > ■ 입주예정일 : 2029년 03월 예정"
    assert blocks[5].heading == "5 일반공급 > ■ 당첨자 선정 순서 > ▣ 가점 산정 기준"


def test_emphasized_subsection_still_parents_bullets():
    page = [
        L(LONG),
        L("Ⅷ 유의사항", 12),
        L("1. 분양보증", 10.5),
        L("■ 보증기관"),
        L("① 주택도시보증공사"),
        L("■ 보증범위"),  # 본문 '①' 목록만 닫고 강조 소제목 '1.' 아래에 남는다
    ]
    assert [b.item_no for b in split_items([page])] == ["", "Ⅷ-1-■1-①", "Ⅷ-1-■2"]


def test_number_with_missing_period_continues_open_list():
    # 2024000731 17쪽: '3 선순위'(마침표 빠짐) 하나로 목록이 끝나 4.~22.가 한 블록에 남던 문제
    page = [
        L("9 기타", 12),
        L("■ 사업주체"),
        L("1. 첫째 사항"),
        L("2. 둘째 사항"),
        L("3 선순위 담보권 설정"),
        L("4. 넷째 사항"),
        L("6 년 이상 거주"),  # 직전 번호 + 1이 아니면 본문
        L(LONG),
    ]
    assert [b.item_no for b in split_items([page])] == ["9-■1-1", "9-■1-2", "9-■1-3", "9-■1-4"]
    # 열린 '1.' 목록이 없으면 'N 글'은 본문이다
    assert [b.item_no for b in split_items([[L("9 기타", 12), L("■ 가"), L("1 본문")]])] == ["9-■1"]


def test_marker_without_text_is_not_a_heading():
    page = [L("1. 첫 항목"), L("본문"), L("2."), L("■"), L("2. 둘째 항목")]
    assert items(split_items([page])) == [("1", "1. 첫 항목\n본문\n2.\n■"), ("2", "2. 둘째 항목")]


def test_correction_box_items_come_before_first_section():
    page1 = [
        L("세종 OO 입주자모집공고(정정)", 20),
        L("※ 정정내용 최초 입주자모집공고 내용 중 친환경주택의 성능 수준이 오표기되어", 11),
        L("■ 입주자모집공고 71p 친환경주택의 성능 수준(변경전)", 11),
        L(table_marker(0)),
        L("■ 입주자모집공고 71p 친환경주택의 성능 수준(변경후)", 11),
        L(table_marker(1)),
        L("- 1 -", 10),
    ]
    page2 = [L("1 공통 유의사항", 12), L("■ 청약홈 콜센터 상담내용은 법적 효력이 없습니다.")]
    page2 += [L(LONG)] * 3
    before = [["구 분", None, "적용여부"], ["기계부문", "고효율 보일러", "적용"]]
    after = [["구 분", None, "적용여부"], ["기계부문", "고효율 보일러", "미적용"]]
    blocks = split_items([page1, page2], "D", [before, after])
    assert [(b.page, b.kind, b.item_no) for b in blocks] == [
        (1, BlockKind.TEXT, ""),
        (1, BlockKind.TABLE, "■1"),
        (1, BlockKind.TABLE, "■2"),
        (2, BlockKind.TEXT, "1-■1"),
    ]
    assert blocks[2].table.cells == (("고효율 보일러", "미적용"),)
    assert blocks[2].table.columns == ("구 분", "적용여부")  # '열1'이 아니다


def test_page_number_lines_are_dropped_and_do_not_break_table_continuation():
    header = ["구분", "공급세대수"]
    pages = [
        [L("1 공급대상", 12), L(LONG), L(table_marker(0)), L("- 3 -", 10)],
        [L(table_marker(1)), L("- 4 -", 10)],
    ]
    tables = [[header, ["신혼부부", "10"]], [header, ["생애최초", "5"]]]
    blocks = split_items(pages, "D", tables)
    assert [(b.kind, b.item_no, b.page, b.end_page) for b in blocks] == [
        (BlockKind.TEXT, "1", 1, None),
        (BlockKind.TABLE, "1", 1, 2),
    ]
    assert "- 3 -" not in blocks[0].text
    assert blocks[1].table.rows == ("신혼부부", "생애최초")


def test_page_numbers_argument_sets_original_pages():
    blocks = split_items(["1. 첫 항목", "2. 둘째"], page_numbers=[70, 71])
    assert [(b.item_no, b.page) for b in blocks] == [("1", 70), ("2", 71)]


def test_body_font_size_is_most_common_size_by_characters():
    pages = [[L("짧은 큰 제목", 12), L("본문이 훨씬 길어서 글자 수가 많은 줄입니다", 9)]]
    assert body_font_size(pages) == 9.0
    assert body_font_size([[PageLine("크기 모름")]]) == 0.0


def test_same_input_gives_same_item_numbers():
    page = [L("1 공통", 12), L("■ 가"), L("가. 하나"), L("■ 나"), L("2 단지", 12), L("■ 다")]
    first = [(b.item_no, b.heading, b.text) for b in split_items([page])]
    assert first == [(b.item_no, b.heading, b.text) for b in split_items([list(page)])]


# --- 표 머리 -----------------------------------------------------------------------


def test_two_level_header_joins_spanning_header_with_sub_headers():
    rows = [
        ["신청자격", "특별공급", None, None, "일반공급", None],
        [None, "기관추천", "다자녀가구", "신혼부부", "1순위", "2순위"],
        ["청약통장", "6개월 이상", None, None, "1순위 요건", None],
        ["세대주 요건", "-", "-", "필요", "-", "-"],
    ]
    block = table_from_rows(rows, 2, "D", "1-■4", caption="■ 신청자격 요약")
    assert block.table == TableData(
        columns=(
            "특별공급 기관추천",
            "특별공급 다자녀가구",
            "특별공급 신혼부부",
            "일반공급 1순위",
            "일반공급 2순위",
        ),
        rows=("청약통장", "세대주 요건"),
        cells=(("6개월 이상", "", "", "1순위 요건", ""), ("-", "-", "필요", "-", "-")),
        caption="■ 신청자격 요약",
        row_header_label="신청자격",
    )


def test_data_row_under_vertical_merges_is_not_taken_as_header():
    rows = [
        ["구분", "서류유형", None, "구비서류", "발급기준"],
        [None, "필수", "추가 (해당자)", None, None],
        # 행 제목이 세로 병합(None)이고 '○'가 '추가' 아래지만, '추가'는 한 칸짜리라 머리가 아니다
        [None, "", "○", "비사업자 확인각서", ""],
        ["공통", "○", "", "주민등록표등본", "본인"],
    ]
    table = table_from_rows(rows, 31, "D", "7-■2").table
    assert table.columns == ("서류유형 필수", "서류유형 추가 (해당자)", "구비서류", "발급기준")
    assert table.rows == ("행1", "공통")  # 첫 데이터 행은 PDF에 행 제목 글이 정말 없다
    assert table.cells[0] == ("", "○", "비사업자 확인각서", "")


def test_header_cell_spanning_row_header_column_and_title_row():
    rows = [
        ["공고상 주택형 045.97", None, None, None],  # 표 위 제목 행
        ["구 분", None, "적용여부", "비 고"],  # '구 분'이 두 칸 병합
        ["기계부문 설계기준", "고효율 가정용보일러", "적용", "인증 제품 사용"],
    ]
    block = table_from_rows(rows, 1, "D", "■1", caption="■ 성능 수준(변경전)")
    assert block.table == TableData(
        columns=("구 분", "적용여부", "비 고"),
        rows=("기계부문 설계기준",),
        cells=(("고효율 가정용보일러", "적용", "인증 제품 사용"),),
        caption="■ 성능 수준(변경전) / 공고상 주택형 045.97",
        row_header_label="구 분",
    )
    assert block.heading == "■ 성능 수준(변경전)"
    assert block.text.splitlines()[0] == "■ 성능 수준(변경전) / 공고상 주택형 045.97"


def test_paragraph_row_with_trailing_empty_column_is_title_not_column_names():
    # 2026000571 28쪽: pdfplumber가 표 오른쪽에 빈 열('')을 덧붙여 전폭 문단 행이 제목 행으로
    # 보이지 않았고, 문단 글이 모든 열 제목과 모서리 칸 이름에 복사되었다
    paragraph = "긴 안내 문단 " * 5
    rows = [
        [paragraph, None, None, ""],
        ["구분", "서류", "기준", ""],
        ["공통", "서약서", "본인", ""],
    ]
    table = table_from_rows(rows, 1, "D", "x").table
    assert table.columns == ("서류", "기준")
    assert table.row_header_label == "구분"
    assert table.rows == ("공통",)
    assert table.caption == paragraph.strip()


def test_long_merged_header_text_is_not_carried_to_neighbouring_columns():
    long_text = "가" * 61
    rows = [[long_text, None, "기준"], ["공통", "서약서", "본인"], ["추가", "확인서", "배우자"]]
    table = table_from_rows(rows, 1, "D", "x").table
    assert table.columns == ("열1", "기준")  # 61자 문단을 '열 제목'으로 잇지 않는다
    # 60자 이하 병합 머리는 예전처럼 이어받는다
    short = table_from_rows([["구 분", None, "적용"], ["a", "b", "c"]], 1, "D", "x").table
    assert short.columns == ("구 분", "적용")


def test_long_title_row_becomes_text_lines_with_heading_detection():
    # 2026000571 44쪽: 쪽 하나 분량의 안내 문단이 표 첫 칸에 들어 '▣ 추가 선택품목' 같은 제목이
    # 표 캡션 속에 묻혔다. 긴 제목 행은 표 앞 본문 줄로 돌린다.
    box = "\n".join(
        [
            "- 견본주택 내에는 기본 제공품목, 추가 선택품목, 전시품목 등이 혼합되어 있습니다.",
            "- 발코니 확장시 확장 부분의 외부 새시는 이중창호로 설치됩니다.",
            "▣ 추가 선택품목",
            "① IOT 시스템에어컨 (단위 : 원 / VAT 포함)",
        ]
    )
    table = [[box, None, None], ["주택형", "선택", "제조사"], ["84A", "선택 1", "LG전자"]]
    page = [L("9 별도 계약품목", 12), L("▣ 발코니 확장"), L(LONG), L(table_marker(0))]
    blocks = split_items([page], "D", [table])
    assert [(b.kind, b.item_no) for b in blocks] == [
        (BlockKind.TEXT, "9-▣1"),
        (BlockKind.TABLE, "9-▣2-①"),
    ]
    assert "추가 선택품목, 전시품목" in blocks[0].text
    assert blocks[1].heading == (
        "9 별도 계약품목 > ▣ 추가 선택품목 > ① IOT 시스템에어컨 (단위 : 원 / VAT 포함)"
    )
    assert blocks[1].table.caption == "① IOT 시스템에어컨 (단위 : 원 / VAT 포함)"
    assert blocks[1].table.columns == ("선택", "제조사")


def test_frame_row_repeating_the_table_is_dropped_keeping_text_above_it():
    # 2026000323 8쪽·2025000563 52쪽: 표 전체를 감싼 테두리 칸이 첫 행으로 잡혀, 표 위 글 +
    # 표 내용(줄 단위로 섞임)을 담았다. 표 위 글만 살리고 되풀이는 버린다.
    frame = "\n".join(
        [
            "• 발코니 비확장에 따른 계약조건은 견본주택에서 확인바랍니다. " * 2,
            "■ 시스템 에어컨 옵션품목 [단위 : 원]",
            "타입 옵션 공급금액",
            "59A 일반형 4,600,000",
            "59A 프리미엄형 5,600,000",
        ]
    )
    table = [
        [frame, None, None],
        ["타입", "옵션", "공급금액"],
        ["59A", "일반형", "4,600,000"],
        [None, "프리미엄형", "5,600,000"],
    ]
    page = [L("9 추가 선택 품목", 12), L(LONG), L(table_marker(0))]
    blocks = split_items([page], "D", [table])
    assert [(b.kind, b.item_no) for b in blocks] == [
        (BlockKind.TEXT, "9"),
        (BlockKind.TABLE, "9-■1"),
    ]
    assert "계약조건은 견본주택에서" in blocks[0].text
    assert "4,600,000" not in blocks[0].text  # 표 내용 되풀이는 글 블록에 없다
    assert blocks[1].heading == "9 추가 선택 품목 > ■ 시스템 에어컨 옵션품목 [단위 : 원]"
    assert blocks[1].table.rows == ("59A", "59A")
    # 표 내용만 되풀이한 테두리 칸은 통째로 버린다
    only_repeat = [["\n".join(frame.splitlines()[2:]) + " " + "59A " * 30, None, None], *table[1:]]
    blocks = split_items([[L("9 추가", 12), L(LONG), L(table_marker(0))]], "D", [only_repeat])
    assert [b.kind for b in blocks] == [BlockKind.TEXT, BlockKind.TABLE]
    assert "일반형" not in blocks[0].text


def test_repeated_multi_row_header_dropped_and_new_titled_table_not_merged():
    header = [["구분", "공급금액", None], [None, "대지비", "건축비"]]
    following = [*header, ["59A", "1", "2"]]
    assert drop_repeated_header([*header, ["45", "3", "4"]], following) == [["59A", "1", "2"]]
    titled = [["공고상 주택형 084.91", None, None], *following]
    assert is_table_continuation([*header, ["45", "3", "4"]], following)
    assert not is_table_continuation([*header, ["45", "3", "4"]], titled)


# --- pdfplumber 표 보정 -------------------------------------------------------------


def _char(text: str, x: float, top: float, size: float = 9) -> dict:
    return {
        "text": text,
        "x0": x,
        "x1": x + size,
        "top": top,
        "bottom": top + size,
        "upright": True,
        "size": size,
        "doctop": top,
    }


def test_text_in_grid_cells_pdfplumber_missed_is_recovered():
    # 3열 2행 격자에서 아래 행 첫 칸·셋째 칸의 셀 선이 빠져 pdfplumber가 None을 돌려준 경우
    found = SimpleNamespace(
        bbox=(0, 0, 300, 60),
        cells=[(0, 0, 100, 20), (100, 0, 200, 20), (200, 0, 300, 20), (100, 20, 200, 60)],
        extract=lambda: [["구분", "적용여부", "비고"], [None, "적용", None]],
    )
    chars = [
        _char("기", 10, 30),
        _char("계", 19, 30),
        _char("난", 210, 30),
        _char("방", 219, 30),
        _char("밖", 10, 100),  # 표 밖 글자는 건드리지 않는다
        _char("적", 110, 30),  # 잡힌 셀 안 글자는 그 셀 값이다
    ]
    assert _table_rows(found, chars) == [["구분", "적용여부", "비고"], ["기계", "적용", "난방"]]


def test_page_frame_tables_and_outer_boxes_are_not_used_as_tables():
    def table(bbox, n_columns):
        return SimpleNamespace(bbox=bbox, columns=[None] * n_columns)

    frame = table((-495, 38, 556, 794), 102)  # 쪽 테두리 선이 만든 100열짜리 가짜 표
    outer = table((38, 16, 803, 162), 2)  # 상자 표
    inner = table((118, 30, 777, 115), 4)  # 상자 안의 진짜 표
    other = table((40, 200, 800, 300), 5)
    assert _usable_tables([frame, outer, inner, other]) == [inner, other]


def test_section_title_box_caught_as_last_table_row_is_split_out():
    # 2024000733 16쪽: 이어진 표 바로 아래 '9 | 기타 사항 및 유의 사항' 상자가 표의 행이 됐다
    found = SimpleNamespace(
        bbox=(0, 0, 300, 50),
        cells=[(0, 0, 100, 20), (100, 0, 300, 20), (0, 20, 30, 50), (30, 20, 300, 50)],
    )
    rows = [["10. 제27조", "내용"], ["9", "기타 사항"]]
    chars = [_char("내", 110, 5), _char("용", 119, 5)]
    chars += [_char(t, 40 + 12 * i, 25, 12) for i, t in enumerate("기타사항")]
    chars.append(_char("9", 5, 25, 12))
    leading, kept, trailing = _split_heading_rows(found, rows, chars, body_size=9.0)
    assert (leading, kept) == ([], [["10. 제27조", "내용"]])
    assert trailing == [PageLine("9 기타 사항", 12.0, 12.0)]
    # 본문 크기의 '숫자 | 글' 행은 그대로 표에 남는다
    small = [c | {"size": 9} for c in chars]
    assert _split_heading_rows(found, rows, small, body_size=9.0) == ([], rows, [])


def test_one_row_chapter_title_box_table_becomes_heading_line():
    # 2025000628·2026000169: 장 제목 상자가 한 행짜리 표 ['1', '공통 유의사항', '']로 잡혀
    # 장이 빠지던 문제
    found = SimpleNamespace(
        bbox=(0, 0, 300, 30),
        cells=[(0, 0, 30, 30), (30, 0, 280, 30), (280, 0, 300, 30)],
    )
    rows = [["1", "공통 유의사항", ""]]
    chars = [_char("1", 5, 10, 16)] + [
        _char(t, 40 + 14 * i, 10, 14) for i, t in enumerate("공통유의사항")
    ]
    assert _split_heading_rows(found, rows, chars, body_size=8.0) == (
        [PageLine("1 공통 유의사항", 14.0, 16.0)],
        [],
        [],
    )
    # 본문 크기의 한 행 소상자('1 | 기관추천 특별공급 (…)')는 표로 남는다
    small = [c | {"size": 8} for c in chars]
    assert _split_heading_rows(found, rows, small, body_size=8.0) == ([], rows, [])
