"""정정 안내 박스 추출·청크 표시 단위 테스트 (실제 박스 모양을 본뜬 합성 텍스트).

모양은 세종 실제 정정 반영본 1쪽에서 가져왔다 (ingest.correction_notice 모듈 설명 A·B·C).
표는 parse_pdf.split_items에 표 마커와 표 행을 넘겨 실제 파서와 같은 블록으로 만든다.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from housing_rag.domain import BlockKind, ParsedBlock, TableData
from housing_rag.ingest.chunking import chunk_blocks
from housing_rag.ingest.correction_notice import (
    META_SECTION,
    NON_CITABLE_SECTIONS,
    SECTION_AFTER,
    SECTION_BEFORE,
    SECTION_MIXED,
    SECTION_NOTICE,
    CorrectionEntry,
    CorrectionMarkingError,
    CorrectionNote,
    analyze_correction_box,
    correction_date_label,
    extract_correction_note,
    format_correction_date,
    is_citable_section,
    mark_correction_chunks,
    with_source_date,
)
from housing_rag.ingest.parse_pdf import split_items, table_marker

DOC = "reissue-1"
APP_TABLE = [["", "구글플레이스토어", "애플앱스토어"], [None, "청약Home 앱 설치 바로가기", None]]
SCHEDULE_TABLE = [
    ["구분", "입주자모집공고일", "특별공급 접수일"],
    ["일정", "2026.07.31.(금)", "2026.08.10.(월)"],
]
BODY_PAGE = "1 공통 유의사항\n■ 본 입주자모집공고는 관계법령에 따릅니다.\n- 2 -"


def _performance_table(boiler: str) -> list[list[str | None]]:
    return [
        ["구 분", None, "적용여부", "비 고"],
        [None, "고효율 가정용보일러 (다목)", boiler, None],
        [None, "절수형설비 설치 (바목)", "적용", None],
    ]


def side_by_side_box() -> list[ParsedBlock]:
    """A형 (2026000323 모양): 변경전 표 → 변경후 표, 그 뒤 박스 밖 일정 표."""
    page1 = "\n".join(
        [
            table_marker(0),
            "세종 OO 센터파크(행정중심복합도시 5-2생활권 S1블록,",
            "글미마을 9단지) 입주자모집공고(정정)",
            "※ 정정내용 최초 입주자모집공고 내용 중 친환경주택의 성능 수준이 오표기되어 "
            "2026.08.06. 다음과 같이 정정합니다.",
            "■ 입주자모집공고 71p 친환경주택의 성능 수준(변경전)",
            table_marker(1),
            "",
            "■ 입주자모집공고 71p 친환경주택의 성능 수준(변경후)",
            table_marker(2),
            "",
            "※",
            table_marker(3),
            "- 1 -",
        ]
    )
    tables = [APP_TABLE, _performance_table("적용"), _performance_table("미적용"), SCHEDULE_TABLE]
    return split_items([page1, BODY_PAGE], DOC, tables)


def text_only_box() -> list[ParsedBlock]:
    """A형 변형: 표 없이 글로만 바뀐 항목 두 개가 한 글 블록에 이어진다 + 단위 메모."""
    page1 = "\n".join(
        [
            "OO 아파트 입주자모집공고 (정정)",
            "※ 정정 내용 : 최초 입주자모집공고 내용 중 납부계좌와 입주예정월이 오표기되어 "
            "2026.12.02. 다음과 같이 정정합니다.",
            "■ 입주자모집공고 12P 계약금 납부계좌 (변경전) [단위 : 원]",
            "농협은행 111-22-333",
            "■ 입주자모집공고 12P 계약금 납부계좌 (변경후) [단위 : 원]",
            "국민은행 444-55-666",
            "■ 입주자모집공고 30p 입주예정월(변경전)",
            "2028년 3월 예정",
            "■ 입주자모집공고 30p 입주예정월(변경후)",
            "2028년 5월 예정",
            table_marker(0),
        ]
    )
    return split_items([page1, BODY_PAGE], DOC, [SCHEDULE_TABLE])


def page_titled_box() -> list[ParsedBlock]:
    """B형 (2022000696 모양): 항목 제목(원공고 쪽)만 있고 변경 전·후가 한 표·한 문장에."""
    account = [
        ["구 분", "납부시기", "금융기관명", None, "예금주"],
        [None, None, "기존", "정정", None],
        ["계약금", "계약 시", "농협은행", "KB국민은행", "OO건설(주)"],
    ]
    fee = [["구분", "건축감리"], ["금액", "998,140,000원"]]
    page1 = "\n".join(
        [
            table_marker(0),
            "OO 아파트 입주자 모집공고",
            "▣ 2022년 12월 9일자 청약 home 및 OO시청 홈페이지에 게시된 입주자모집공고를 "
            "아래와 같이 정정 공고합니다.",
            "■ 플러스 옵션 납부계좌(45p)",
            table_marker(1),
            "",
            "3. 감리회사 및 감리금액(60p)",
            "※ 감리금액 및 회사는 변경될 수 있습니다. 기존 : (VAT별도) / 정정 : (VAT포함)",
            table_marker(2),
        ]
    )
    page2 = "코로나19 관련 안내사항\n■ 견본주택은 사전예약제로 운영합니다."
    return split_items([page1, page2], DOC, [APP_TABLE, account, fee])


def before_after_table_box() -> list[ParsedBlock]:
    """C형 (2025000563 모양): '페이지 | 정정 전 | 정정 후' 표 하나, 정정일 없음."""
    changes = [
        ["페이지", "정정 전", "정정 후"],
        ["57Page", "열차단필름 59A(901동)", "열차단필름 59A(901동 1호라인)"],
        ["73Page", "하단 공란", "901동 1호라인은 측벽 창호가 설치됩니다."],
    ]
    page1 = "\n".join(
        [
            table_marker(0),
            "OO 스마트시티 입주자모집공고 (정정 )",
            "※ 2025년 11월 21일 입주자모집공고 내용 중 추가선택품목 유의사항을 아래와 같이",
            "정정합니다.",
            table_marker(1),
            "- 1 -",
            "※ 입주자모집공고일 이후 종전통장에서 전환한 경우 청약신청이 불가합니다.",
        ]
    )
    return split_items([page1, BODY_PAGE], DOC, [APP_TABLE, changes])


def _boiler_line(text: str | None) -> str:
    assert text is not None
    return next(line for line in text.splitlines() if "고효율 가정용보일러" in line)


# --- A형: 변경전/변경후 표 --------------------------------------------------------


def test_side_by_side_box_reads_date_reason_and_one_entry() -> None:
    note = extract_correction_note(side_by_side_box())

    assert note is not None
    assert note.correction_date == date(2026, 8, 6)
    assert note.reason == (
        "최초 입주자모집공고 내용 중 친환경주택의 성능 수준이 오표기되어 2026.08.06. "
        "다음과 같이 정정합니다."
    )
    (entry,) = note.entries
    assert (entry.original_page_ref, entry.title) == (71, "친환경주택의 성능 수준")
    assert _boiler_line(entry.before_text).endswith("적용여부: 적용")
    assert _boiler_line(entry.after_text).endswith("적용여부: 미적용")
    assert note.original_pages == (71,)


def test_side_by_side_box_sections_stop_before_schedule_table() -> None:
    # 파서가 머리 줄을 따로 된 글 블록으로 두든 표 캡션·heading으로 붙이든 같은 결과여야 한다.
    box = analyze_correction_box(side_by_side_box())
    pairs = list(zip(box.blocks, box.sections, strict=True))

    def sections_of(predicate) -> set[str | None]:  # noqa: ANN001
        return {s for b, s in pairs if predicate(b.text)}

    assert sections_of(lambda t: "구글플레이스토어" in t) == {None}  # 박스 앞 앱 설치 표
    assert sections_of(lambda t: "다음과 같이 정정합니다" in t) == {SECTION_NOTICE}
    assert sections_of(lambda t: "가정용보일러 (다목) | 적용여부: 적용" in t) == {SECTION_BEFORE}
    assert sections_of(lambda t: "적용여부: 미적용" in t) == {SECTION_AFTER}
    # 박스 뒤 '※'와 일정 표, 2쪽 본문은 박스 밖
    assert sections_of(lambda t: "2026.07.31" in t) == {None}
    assert {s for b, s in pairs if b.page == 2} == {None}
    assert {s for b, s in pairs if "변경전" in b.text} <= {SECTION_BEFORE}


def _text(page: int, text: str, heading: str = "", item: str = "") -> ParsedBlock:
    return ParsedBlock(DOC, page, BlockKind.TEXT, item, heading, text)


def _table(page: int, text: str, heading: str = "", item: str = "") -> ParsedBlock:
    return ParsedBlock(DOC, page, BlockKind.TABLE, item, heading, text)


STATEMENT = "※ 정정내용 성능 수준이 오표기되어 2026.08.06. 다음과 같이 정정합니다."
BEFORE_HEAD = "■ 입주자모집공고 71p 친환경주택의 성능 수준(변경전)"
AFTER_HEAD = "■ 입주자모집공고 71p 친환경주택의 성능 수준(변경후)"
BEFORE_ROW = "열: 구 분 | 적용여부\n구 분: 고효율 가정용보일러 (다목) | 적용여부: 적용"
AFTER_ROW = "열: 구 분 | 적용여부\n구 분: 고효율 가정용보일러 (다목) | 적용여부: 미적용"
SCHEDULE_ROW = "열: 입주자모집공고일\n구분: 일정 | 입주자모집공고일: 2026.07.31.(금)"

# 같은 박스를 두 가지 파서 모양으로: 머리 줄이 따로 된 글 블록 / 머리 줄이 제목(heading)이 되어
# 아래 블록의 첫 줄(표 캡션)로 반복되는 모양. 두 번째 모양에서는 박스 뒤 일정 표에도 같은
# (변경후) 캡션이 붙는다: 반복된 머리 줄은 새 항목이 아니다.
LAYOUTS = {
    "separate_header_blocks": [
        _text(1, "OO 입주자모집공고(정정)\n" + STATEMENT),
        _text(1, BEFORE_HEAD),
        _table(1, BEFORE_ROW),
        _text(1, AFTER_HEAD),
        _table(1, AFTER_ROW),
        _text(1, "※"),
        _table(1, SCHEDULE_ROW),
        _text(2, "1 공통 유의사항"),
    ],
    "header_as_heading": [
        _text(1, "OO 입주자모집공고(정정)\n" + STATEMENT),
        _table(1, f"{BEFORE_HEAD}\n{BEFORE_ROW}", BEFORE_HEAD, "■1"),
        _table(1, f"{AFTER_HEAD}\n{AFTER_ROW}", AFTER_HEAD, "■2"),
        _text(1, "※", AFTER_HEAD, "■2"),
        _table(1, f"{AFTER_HEAD}\n{SCHEDULE_ROW}", AFTER_HEAD, "■2"),
        _text(2, "1 공통 유의사항", "1 공통 유의사항", "1"),
    ],
}


@pytest.mark.parametrize("layout", sorted(LAYOUTS))
def test_box_is_read_the_same_for_both_parser_layouts(layout: str) -> None:
    box = analyze_correction_box(LAYOUTS[layout])

    assert box.note is not None
    (entry,) = box.note.entries
    assert (entry.original_page_ref, entry.title) == (71, "친환경주택의 성능 수준")
    assert entry.before_text == BEFORE_ROW
    assert entry.after_text == AFTER_ROW  # 일정 표는 변경후 내용이 아니다
    by_text = {b.text.splitlines()[-1]: s for b, s in zip(box.blocks, box.sections, strict=True)}
    assert by_text[BEFORE_ROW.splitlines()[-1]] == SECTION_BEFORE
    assert by_text[AFTER_ROW.splitlines()[-1]] == SECTION_AFTER
    assert by_text[SCHEDULE_ROW.splitlines()[-1]] is None
    # 변경후 표와 박스 밖 첫 본문(일정 표) 사이의 표시 없는 블록은 박스 안으로 본다 (인용 불가)
    assert by_text["※"] == SECTION_MIXED
    assert by_text["1 공통 유의사항"] is None


def test_statement_only_in_heading_is_found() -> None:
    """'▣ … 정정 공고합니다.' 줄이 제목이 되어 아래 블록의 heading에만 남는 모양 (B형)."""
    statement = "▣ 2022년 12월 9일자 게시된 입주자모집공고를 아래와 같이 정정 공고합니다."
    account_head = "■ 플러스 옵션 납부계좌(45p)"
    blocks = [
        _text(1, "OO 아파트 입주자 모집공고"),
        _table(
            1,
            f"{account_head}\n열: 기관 기존 | 기관 정정\n계약금 | 농협은행 | KB국민은행",
            f"{statement} > {account_head}",
            "▣1-■1",
        ),
        _text(
            1,
            "1.\n※ 감리금액은 변경될 수 있습니다. 기존 : (VAT별도) / 정정 : (VAT포함)",
            f"{statement} > {account_head} > 3. 감리회사 및 감리금액(60p) > 1.",
            "▣1-■1-3-1",
        ),
        _text(2, "코로나19 안내", f"{statement} > {account_head} > 3. 감리회사 및 감리금액(60p)"),
    ]
    box = analyze_correction_box(blocks)

    assert box.note is not None
    assert (
        box.note.reason == "2022년 12월 9일자 게시된 입주자모집공고를 아래와 같이 정정 공고합니다."
    )
    assert box.note.correction_date is None
    assert box.note.entries == (
        CorrectionEntry(45, "플러스 옵션 납부계좌", None, None),
        CorrectionEntry(60, "감리회사 및 감리금액", "(VAT별도)", "(VAT포함)"),
    )
    assert list(box.sections) == [None, SECTION_MIXED, SECTION_MIXED, None]


def test_before_chunks_are_marked_and_not_citable() -> None:
    box = analyze_correction_box(side_by_side_box())
    chunks = mark_correction_chunks(chunk_blocks(DOC, box.blocks).chunks, box)

    by_section: dict[str | None, list[str]] = {}
    for chunk in chunks:
        by_section.setdefault(chunk.metadata.get(META_SECTION), []).append(chunk.text)
    before = "\n".join(by_section[SECTION_BEFORE])
    after = "\n".join(by_section[SECTION_AFTER])
    assert "고효율 가정용보일러 (다목) | 적용여부: 적용" in before
    assert "미적용" not in before
    assert "고효율 가정용보일러 (다목) | 적용여부: 미적용" in after
    # 인용 가능한(검색에 남는) 청크 어디에도 변경전 값 줄은 없다
    citable = [c.text for c in chunks if is_citable_section(c.metadata.get(META_SECTION))]
    assert not any("가정용보일러 (다목) | 적용여부: 적용" in t for t in citable)
    assert SECTION_BEFORE in NON_CITABLE_SECTIONS and SECTION_AFTER not in NON_CITABLE_SECTIONS


def test_text_only_entries_are_split_into_separate_chunks() -> None:
    blocks = text_only_box()
    note = extract_correction_note(blocks)

    assert note is not None
    assert note.correction_date == date(2026, 12, 2)
    assert note.entries == (
        CorrectionEntry(12, "계약금 납부계좌", "농협은행 111-22-333", "국민은행 444-55-666"),
        CorrectionEntry(30, "입주예정월", "2028년 3월 예정", "2028년 5월 예정"),
    )
    box = analyze_correction_box(blocks)
    chunks = mark_correction_chunks(chunk_blocks(DOC, box.blocks).chunks, box)
    section_of = {c.text.splitlines()[-1]: c.metadata.get(META_SECTION) for c in chunks}
    assert section_of["농협은행 111-22-333"] == SECTION_BEFORE
    assert section_of["국민은행 444-55-666"] == SECTION_AFTER
    assert section_of["2028년 3월 예정"] == SECTION_BEFORE
    assert section_of["2028년 5월 예정"] == SECTION_AFTER
    # 박스 뒤 일정 표는 표시하지 않는다
    schedule = next(c for c in chunks if "2026.07.31" in c.text)
    assert META_SECTION not in schedule.metadata


# --- B형: 항목 제목(쪽)만, 변경 전·후가 섞임 ----------------------------------------


def test_page_titled_box_has_no_correction_date_and_mixed_content() -> None:
    blocks = page_titled_box()
    note = extract_correction_note(blocks)

    assert note is not None
    # '2022년 12월 9일자'는 원공고 게시일이다: 정정일로 쓰지 않는다
    assert note.correction_date is None
    assert note.reason is not None and note.reason.startswith("2022년 12월 9일자")
    assert note.entries == (
        # 여러 줄 머리 '금융기관명' 아래 '기존 | 정정' 열의 칸 값을 변경 전·후로 읽는다
        CorrectionEntry(45, "플러스 옵션 납부계좌", "농협은행", "KB국민은행"),
        CorrectionEntry(60, "감리회사 및 감리금액", "(VAT별도)", "(VAT포함)"),
    )
    box = analyze_correction_box(blocks)
    mixed = [b.text for b, s in zip(box.blocks, box.sections, strict=True) if s == SECTION_MIXED]
    assert any("KB국민은행" in t for t in mixed)
    assert any("998,140,000원" in t for t in mixed)
    # 2쪽(다음 쪽) 본문은 박스가 아니다
    assert all(s is None for b, s in zip(box.blocks, box.sections, strict=True) if b.page == 2)


# --- C형: '정정 전 | 정정 후' 표 ---------------------------------------------------


def test_before_after_table_rows_become_entries() -> None:
    blocks = before_after_table_box()
    note = extract_correction_note(blocks)

    assert note is not None
    assert note.correction_date is None  # 문장의 날짜는 원공고 게시일
    assert note.reason == (
        "2025년 11월 21일 입주자모집공고 내용 중 추가선택품목 유의사항을 아래와 같이 정정합니다."
    )
    assert note.entries == (
        CorrectionEntry(57, None, "열차단필름 59A(901동)", "열차단필름 59A(901동 1호라인)"),
        CorrectionEntry(73, None, "하단 공란", "901동 1호라인은 측벽 창호가 설치됩니다."),
    )
    assert note.original_pages == (57, 73)
    box = analyze_correction_box(blocks)
    table_sections = [
        s for b, s in zip(box.blocks, box.sections, strict=True) if b.kind is BlockKind.TABLE
    ]
    assert table_sections == [None, SECTION_MIXED]


def test_before_after_table_flattened_into_text_is_mixed_without_values() -> None:
    """파서가 바깥 표를 글로 풀고 칸 안의 작은 표만 뽑은 모양 (2025000563 다른 파싱 결과)."""
    blocks = [
        _text(
            1,
            "OO 입주자모집공고 (정정 )\n※ 2025년 11월 21일 공고 내용 중 일부를 아래와 같이\n"
            "정정합니다.\n페이지 정정 전 정정 후",
        ),
        _table(1, "열: 항목 | 타입\n구분: 가전 | 항목: 열차단필름 | 타입: 59A(901동)"),
        _text(1, "57Page"),
        _table(1, "열: 항목 | 타입\n구분: 가전 | 항목: 열차단필름 | 타입: 59A(901동 1호라인)"),
        _text(1, "- 안내 문구\n73Page “하단” 공란 : 추가 문구"),
        _table(2, "열: 입주자모집공고일\n구분: 일정 | 입주자모집공고일: 25.11.21."),
    ]
    box = analyze_correction_box(blocks)

    assert box.note is not None
    assert box.note.entries == (
        CorrectionEntry(57, None, None, None),
        CorrectionEntry(73, None, None, None),
    )
    assert list(box.sections) == [SECTION_NOTICE, *[SECTION_MIXED] * 4, None]


# --- 박스가 없는 문서·기타 ---------------------------------------------------------


def test_document_without_box_is_untouched() -> None:
    page1 = "\n".join(
        [
            "OO 아파트 입주자모집공고",
            "■ 본 공고의 내용이 정정될 경우 홈페이지에 게시합니다.",  # '정정' 단어만 있음
            table_marker(0),
        ]
    )
    blocks = split_items([page1, BODY_PAGE], DOC, [SCHEDULE_TABLE])
    box = analyze_correction_box(blocks)

    assert extract_correction_note(blocks) is None
    assert box.note is None
    assert box.blocks == tuple(blocks)
    assert set(box.sections) == {None}
    chunks = chunk_blocks(DOC, blocks).chunks
    assert mark_correction_chunks(chunks, box) == chunks


def test_statement_after_page_two_is_not_a_box() -> None:
    late = "※ 정정내용 2026.08.06. 다음과 같이 정정합니다.\n■ 71p 항목(변경전)\n옛 문구"
    assert extract_correction_note(["표지", "목차", late]) is None


def test_page_texts_input_and_labeled_date() -> None:
    page1 = "\n".join(
        [
            "OO 입주자모집공고 (정정공고)",
            "정정공고일 : 2026.03.15",
            "※ 입주자모집공고 내용 중 일부를 아래와 같이 정정합니다.",
            "■ 입주자모집공고 8p 견본주택 위치(변경전)",
            "OO시 1번지",
            "■ 입주자모집공고 8p 견본주택 위치(변경후)",
            "OO시 2번지",
        ]
    )
    note = extract_correction_note([page1])

    assert note == CorrectionNote(
        date(2026, 3, 15),
        "입주자모집공고 내용 중 일부를 아래와 같이 정정합니다.",
        (CorrectionEntry(8, "견본주택 위치", "OO시 1번지", "OO시 2번지"),),
    )


def test_impossible_date_is_unknown() -> None:
    note = extract_correction_note(["※ 정정내용 오표기되어 2026.13.40. 다음과 같이 정정합니다."])
    assert note is not None
    assert note.correction_date is None
    assert note.entries == ()


def test_entry_without_page_or_title_keeps_none() -> None:
    page1 = "※ 정정내용 2026.08.06. 다음과 같이 정정합니다.\n■ (변경전)\n가\n■ (변경후)\n나"
    note = extract_correction_note([page1])
    assert note is not None
    assert note.entries == (CorrectionEntry(None, None, "가", "나"),)


def test_entry_json_round_trip_and_date_format() -> None:
    entry = CorrectionEntry(71, "친환경주택의 성능 수준", None, "미적용")
    assert CorrectionEntry.from_json(entry.to_json()) == entry
    assert format_correction_date(date(2026, 8, 6)) == "2026.08.06"
    assert format_correction_date(None) is None


@pytest.mark.parametrize(
    ("section", "citable"),
    [
        (None, True),
        (SECTION_NOTICE, True),
        (SECTION_AFTER, True),
        (SECTION_BEFORE, False),
        (SECTION_MIXED, False),
    ],
)
def test_citable_sections(section: str | None, citable: bool) -> None:
    assert is_citable_section(section) is citable


# --- 열 제목 짝짓기 ------------------------------------------------------------------


def test_before_after_columns_pair_by_prefix() -> None:
    """여러 줄 머리가 합쳐진 'X 기존 | X 정정' 열은 앞 글이 같은 것끼리 짝짓는다."""
    table = TableData(
        columns=("계좌 기존", "금융기관명 기존", "금융기관명 정정", "비고"),
        rows=("계약금",),
        cells=(("111-22", "농협은행", "KB국민은행", "-"),),
    )
    blocks = [
        _text(1, "※ 정정내용 2026.03.02. 다음과 같이 정정합니다."),
        ParsedBlock(DOC, 1, BlockKind.TABLE, "", "", "표", table),
    ]
    note = extract_correction_note(blocks)
    assert note is not None
    assert note.entries == (CorrectionEntry(None, "계약금", "농협은행", "KB국민은행"),)


def test_columns_without_after_side_are_not_a_before_after_table() -> None:
    table = TableData(columns=("정정사유", "기존"), rows=("1",), cells=(("오기", "농협"),))
    blocks = [
        _text(1, "※ 정정내용 2026.03.02. 다음과 같이 정정합니다."),
        ParsedBlock(DOC, 1, BlockKind.TABLE, "", "", "표", table),
    ]
    box = analyze_correction_box(blocks)
    assert box.note is not None and box.note.entries == ()
    # 변경 전·후 표로 읽지 않지만, 박스 구조를 못 읽은 박스 내용이라 인용에서 뺀다
    # (_fallback_mixed: '기존' 칸의 옛 문구가 현재 문구로 인용되지 않게)
    assert box.sections[1] == SECTION_MIXED


# --- 글로 풀린 C형 표가 다음 쪽으로 이어질 때 -----------------------------------------

FLAT_HEAD = (
    "OO 공고 (정정)\n※ 2025년 11월 21일 공고 내용 중 일부를 아래와 같이\n"
    "정정합니다.\n페이지 정정 전 정정 후"
)


def _flat_box(last: ParsedBlock) -> list[ParsedBlock]:
    return [
        _text(1, FLAT_HEAD),
        _text(1, "57Page"),
        last,
        _table(2, "열: 입주자모집공고일\n구분: 일정 | 입주자모집공고일: 25.11.21."),
    ]


def test_flat_table_block_spanning_next_page_leaves_body_out_of_box() -> None:
    text = "73Page 하단 공란 : 추가 문구\n: 913동 안내\n※ 종전통장에서 전환하면 청약 불가"
    spanning = replace(_text(1, text), end_page=2)
    box = analyze_correction_box(_flat_box(spanning))

    assert box.note is not None
    assert [e.original_page_ref for e in box.note.entries] == [57, 73]
    by_text = {
        b.text: (b.page, b.end_page, s) for b, s in zip(box.blocks, box.sections, strict=True)
    }
    assert by_text["73Page 하단 공란 : 추가 문구\n: 913동 안내"] == (1, None, SECTION_MIXED)
    # 2쪽 본문은 따로 떼어 박스 밖(인용 가능)
    assert by_text["※ 종전통장에서 전환하면 청약 불가"] == (2, None, None)
    chunks = mark_correction_chunks(chunk_blocks(DOC, box.blocks).chunks, box)
    body = next(c for c in chunks if "종전통장" in c.text)
    assert META_SECTION not in body.metadata and body.page == 2


def test_flat_table_spanning_block_without_cut_point_stays_mixed() -> None:
    """나눌 곳(행 머리 뒤 글머리 기호 줄)이 없으면 블록 전체를 섞인 내용으로 둔다(안전한 쪽)."""
    spanning = replace(_text(1, "73Page 하단 공란 : 추가 문구\n이어지는 문장"), end_page=2)
    box = analyze_correction_box(_flat_box(spanning))
    assert box.sections[2] == SECTION_MIXED
    assert box.blocks[2] == spanning


# --- 표시 실패는 조용히 넘기지 않는다 --------------------------------------------------


def test_marking_fails_loudly_when_no_chunk_matches_box() -> None:
    box = analyze_correction_box(side_by_side_box())
    # 다른 청킹 설정으로 만든 청크: 박스 조각과 해시가 맞지 않는다
    chunks = chunk_blocks(DOC, box.blocks, max_chars=120, overlap_chars=10).chunks
    with pytest.raises(CorrectionMarkingError):
        mark_correction_chunks(chunks, box)
    with pytest.raises(CorrectionMarkingError, match="표시된 청크가 없다"):
        mark_correction_chunks([], box)


def test_marking_fails_when_a_before_piece_has_no_chunk() -> None:
    box = analyze_correction_box(side_by_side_box())
    marked = mark_correction_chunks(chunk_blocks(DOC, box.blocks).chunks, box)
    # 변경전 청크가 빠진 청크 목록 (예: 다른 블록으로 청킹): 다른 박스 청크는 맞아도 멈춘다
    without_before = [c for c in marked if c.metadata.get(META_SECTION) != SECTION_BEFORE]
    with pytest.raises(CorrectionMarkingError, match="인용 불가"):
        mark_correction_chunks(without_before, box)


# --- 정정일 출처 ----------------------------------------------------------------------


def test_source_date_fills_only_missing_box_date_with_label() -> None:
    no_date = CorrectionNote(None, "사유", ())
    filled = with_source_date(no_date, date(2022, 12, 16), "filename_date")
    assert (filled.correction_date, filled.date_source) == (date(2022, 12, 16), "filename_date")
    assert correction_date_label(filled) == "2022.12.16 정정(파일명 기준)"
    assert not filled.date_from_box
    # 박스 날짜가 우선
    boxed = CorrectionNote(date(2026, 8, 6), None, ())
    assert with_source_date(boxed, date(2026, 8, 1), "filename_date") == boxed
    assert correction_date_label(boxed) == "2026.08.06 정정"
    assert boxed.date_from_box
    # 출처를 밝힐 수 없으면 채우지 않는다 (공고일·수집일 같은 다른 날짜로 지어내지 않는다)
    assert with_source_date(no_date, date(2022, 12, 9), "notice_date") == no_date
    assert with_source_date(no_date, date(2022, 12, 9), None) == no_date
    assert with_source_date(no_date, None, "filename_date") == no_date
    assert correction_date_label(no_date) is None
    assert correction_date_label(None) is None


# --- 박스 구조를 못 읽은 박스 (전국 정정공고 리뷰: 변경전 문구가 표시 없이 남던 경우) --------

UNSTRUCTURED_STATEMENT = (
    "온천장 OO 입주자 모집공고(정정)\n"
    "※ 2026.04.03.(금) 공고한 'OO' 입주자모집공고를 아래와 같이 정정 공고 합니다.\n"
    "※ 변경내용 (기존입주자 모집공고 64p)"
)
UNSTRUCTURED_BEFORE = "※ 변경전 : 엘리베이터 운행층은 지하5층에서 지상16층까지 운행됩니다."
UNSTRUCTURED_AFTER = "※ 변경후 : 엘리베이터 운행층은 지하5층에서 지상17층까지 운행됩니다."


def _schedule_table(page: int) -> ParsedBlock:
    table = TableData(
        columns=("입주자모집공고일", "특별공급 접수일"),
        rows=("일정",),
        cells=(("2026.04.03. (금)", "2026.04.13. (월)"),),
    )
    return ParsedBlock(DOC, page, BlockKind.TABLE, "", "", "일정 표", table)


def unstructured_box() -> list[ParsedBlock]:
    """2026000101 모양: '변경전 :' 줄이 머리 줄((변경전)) 없이 글로 있고, 뒤에 박스 밖 본문."""
    return [
        _text(1, UNSTRUCTURED_STATEMENT),
        _text(1, "변경전\n변경후"),
        _text(1, f"{UNSTRUCTURED_BEFORE}\n{UNSTRUCTURED_AFTER}"),
        _text(1, "※ 단지 주요정보 | (분양문의) 051-000-0000"),
        _schedule_table(1),
        _text(2, "■ 한국부동산원 청약홈 콜센터는 청약자격 상담을 하고 있습니다."),
    ]


def _sections(box) -> dict[str, str | None]:  # noqa: ANN001
    return {b.text: s for b, s in zip(box.blocks, box.sections, strict=True)}


def test_unstructured_box_is_mixed_up_to_first_body_landmark() -> None:
    """안내 문장은 찾았지만 변경 전·후 구조를 못 읽으면, 문장 뒤부터 박스 밖 첫 본문(단지
    주요정보)까지를 섞인 내용으로 둔다. 예전에는 표시 없이 인용 가능한 청크로 남았다."""
    box = analyze_correction_box(unstructured_box())
    assert box.note is not None and box.note.entries == ()
    sections = _sections(box)
    # 안내 문장 블록에 이어 붙은 박스 내용은 떼어 낸다 (안내 문구는 인용 가능, 박스 내용은 불가)
    assert sections[UNSTRUCTURED_STATEMENT.rsplit("\n", 1)[0]] == SECTION_NOTICE
    assert sections["※ 변경내용 (기존입주자 모집공고 64p)"] == SECTION_MIXED
    assert sections["변경전\n변경후"] == SECTION_MIXED
    assert sections[f"{UNSTRUCTURED_BEFORE}\n{UNSTRUCTURED_AFTER}"] == SECTION_MIXED
    # 박스 밖 본문은 그대로
    assert sections["※ 단지 주요정보 | (분양문의) 051-000-0000"] is None
    assert sections["일정 표"] is None
    assert sections["■ 한국부동산원 청약홈 콜센터는 청약자격 상담을 하고 있습니다."] is None

    chunks = mark_correction_chunks(chunk_blocks(DOC, box.blocks).chunks, box)
    citable = [c.text for c in chunks if is_citable_section(c.metadata.get(META_SECTION))]
    assert not any("지상16층" in text for text in citable)
    assert any("단지 주요정보" in text for text in citable)


def test_unstructured_box_stops_at_schedule_table_and_splits_landmark_line() -> None:
    blocks = [
        _text(1, "※ 2026.01.30. 공고한 OO 입주자모집공고를 아래와 같이 정정합니다."),
        _text(1, "변경 전"),
        _text(1, "냉장고 1,000,000원\n※ 단지 주요정보 | (분양문의) 1566-0000"),
        _schedule_table(1),
    ]
    box = analyze_correction_box(blocks)
    sections = _sections(box)
    assert sections["변경 전"] == SECTION_MIXED
    # 박스 내용 뒤에 본문 첫 줄이 이어 붙은 블록은 그 줄 앞에서 나눈다
    assert sections["냉장고 1,000,000원"] == SECTION_MIXED
    assert sections["※ 단지 주요정보 | (분양문의) 1566-0000"] is None
    assert sections["일정 표"] is None

    only_table = analyze_correction_box([blocks[0], blocks[1], _schedule_table(1)])
    assert only_table.sections == (SECTION_NOTICE, SECTION_MIXED, None)


def test_unstructured_box_without_landmark_runs_to_end_of_box_pages() -> None:
    """박스 끝을 1~2쪽에서 찾지 못하면 2쪽 끝까지 인용에서 뺀다 (2026000010: 박스가 2쪽 끝까지)."""
    blocks = [
        _text(
            1,
            "※ 2026.01.30.(금) 공고한 OO 입주자모집공고를 2026.02.06.(금)부로 아래와 같이 "
            "정정공고 합니다.",
        ),
        _text(1, "변경 전"),
        _text(2, "변경 후\n아트월타일 + 월판넬"),
        _text(3, "Ⅰ. 공급내역"),
    ]
    box = analyze_correction_box(blocks)
    assert box.note is not None and box.note.correction_date == date(2026, 2, 6)
    assert box.sections == (SECTION_NOTICE, SECTION_MIXED, SECTION_MIXED, None)


def test_structured_box_is_not_widened_by_fallback() -> None:
    """변경 전·후 구조를 읽은 박스는 대체 표시를 쓰지 않는다 (박스 뒤 본문은 그대로)."""
    box = analyze_correction_box(side_by_side_box())
    assert SECTION_BEFORE in box.sections
    assert box.sections[-1] is None


@pytest.mark.parametrize(
    ("sentence", "expected"),
    [
        # 요일이 날짜 뒤에 붙은 정정일 (2026000618, 2026000010)
        (
            "■ 2026.12.03.(목) 공고한 “OO” 입주자모집공고를 2026.12.04.(금)자로 아래와 같이 "
            "정정 공고합니다.",
            date(2026, 12, 4),
        ),
        (
            "※ 2026.01.30.(금) 공고한 ‘OO’ 입주자모집공고 중 일부 오기가 있어 "
            "2026.02.06.(금)부로 아래와 같이 정정공고 합니다.",
            date(2026, 2, 6),
        ),
        # '일자로' (2024000177)
        (
            "※ 최초 입주자모집공고문의 내용 중 일부를 2024.04.30.일자로 아래와 같이 정정합니다.",
            date(2024, 4, 30),
        ),
        # 원공고 게시일 뒤 요일은 정정일이 아니다
        ("※ 2024.02.22.(목) 공고한 ‘OO’ 입주자모집공고를 아래와 같이 정정공고 합니다.", None),
    ],
)
def test_correction_date_allows_weekday(sentence: str, expected: date | None) -> None:
    note = extract_correction_note([sentence])
    assert note is not None
    assert note.correction_date == expected


@pytest.mark.parametrize(
    "sentence",
    [
        "※ 「청주 OO」의 입주자모집공고를 아래와 같이 정정하여 공고합니다.",  # 2022000366
        "※ OO 입주자모집공고 중 아래의 내용을 정정 공고하오니 참고하시기 바랍니다.",  # 2022000788
        "※ OO 입주자모집공고를 아래와 같이 정정 공급합니다.",  # 원문 오타
    ],
)
def test_statement_variants_are_detected(sentence: str) -> None:
    assert extract_correction_note([sentence]) is not None


def test_flat_table_tail_is_not_cut_at_a_cell_starting_with_a_mark() -> None:
    """표 칸이 '※'로 시작해도(2022000840 '※ 침실2[…]') 그 줄에서 다음 쪽 본문으로 나누지 않는다.
    알려진 본문 첫 줄('※ 종전통장 …')에서만 나누고, 그 앞 옛 문구는 섞인 내용으로 남는다."""
    text = "73Page 기존 문구\n※ 기존: 옛 문구 계속\n※ 종전통장에서 전환하면 청약 불가"
    box = analyze_correction_box(_flat_box(replace(_text(1, text), end_page=2)))
    sections = {b.text: (b.page, s) for b, s in zip(box.blocks, box.sections, strict=True)}
    assert sections["73Page 기존 문구\n※ 기존: 옛 문구 계속"] == (1, SECTION_MIXED)
    assert sections["※ 종전통장에서 전환하면 청약 불가"] == (2, None)

    unknown_tail = "73Page 기존 문구\n※ 기존: 옛 문구 계속"
    spanning = replace(_text(1, unknown_tail), end_page=2)
    box = analyze_correction_box(_flat_box(spanning))
    assert box.blocks[2] == spanning and box.sections[2] == SECTION_MIXED


def test_structured_box_extends_over_unread_items_up_to_body_landmark() -> None:
    """구조 읽기가 모르는 모양의 항목에서 멈춰도(전국 2023000258 '(정정 전)'), 박스 밖 첫 본문
    (단지 주요정보) 앞까지 표시 없는 블록은 섞인 내용으로 둔다."""
    blocks = [
        _text(1, STATEMENT),
        _text(1, f"{BEFORE_HEAD}\n고효율 보일러 적용"),
        _text(1, f"{AFTER_HEAD}\n고효율 보일러 미적용"),
        _text(1, "2. 발코니 확장 금액"),
        _text(1, "(정정 전)\n발코니 확장 9,000,000원"),
        _text(1, "※ 단지 주요정보 | (분양문의) 044-000-0000"),
        _schedule_table(1),
    ]
    box = analyze_correction_box(blocks)
    sections = _sections(box)
    assert sections[f"{BEFORE_HEAD}\n고효율 보일러 적용"] == SECTION_BEFORE
    assert sections[f"{AFTER_HEAD}\n고효율 보일러 미적용"] == SECTION_AFTER
    assert sections["2. 발코니 확장 금액"] == SECTION_MIXED
    assert sections["(정정 전)\n발코니 확장 9,000,000원"] == SECTION_MIXED
    assert sections["※ 단지 주요정보 | (분양문의) 044-000-0000"] is None
    assert sections["일정 표"] is None
    chunks = mark_correction_chunks(chunk_blocks(DOC, box.blocks).chunks, box)
    citable = [c.text for c in chunks if is_citable_section(c.metadata.get(META_SECTION))]
    assert not any("9,000,000원" in text for text in citable)
