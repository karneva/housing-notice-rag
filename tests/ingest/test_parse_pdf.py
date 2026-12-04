from housing_rag.domain import BlockKind, TableData
from housing_rag.ingest.parse_pdf import parse_pdf, split_items, table_from_rows, table_marker


def summary(blocks):
    return [(b.item_no, b.page, b.text) for b in blocks]


# --- 항목 분할 ----------------------------------------------------------------

PAGE1 = """2026년 세종 OO 입주자모집공고
Ⅰ. 공급 개요
1. 공급위치: 세종시 집현동
2. 공급규모
가. 일반공급 100세대
나. 특별공급 50세대"""

PAGE2 = """다. 기타 사항은 다음과 같습니
다. 계약 시 확인
Ⅱ. 신청 자격
1. 무주택세대구성원
(1) 소득 기준
① 도시근로자 월평균소득 100% 이하"""


def test_split_items_builds_hierarchical_item_numbers_across_pages():
    blocks = split_items([PAGE1, PAGE2], document_id="D1")
    assert summary(blocks) == [
        ("", 1, "2026년 세종 OO 입주자모집공고"),
        # 'Ⅰ. 공급 개요'는 바로 하위 제목이 와서 별도 블록이 아님
        ("Ⅰ-1", 1, "1. 공급위치: 세종시 집현동"),
        ("Ⅰ-2-가", 1, "가. 일반공급 100세대"),
        ("Ⅰ-2-나", 1, "나. 특별공급 50세대"),
        # 둘째 줄의 '다.'는 줄바꿈된 문장 끝: 다음 번호가 '라'여야 하므로 본문으로 남는다
        ("Ⅰ-2-다", 2, "다. 기타 사항은 다음과 같습니\n다. 계약 시 확인"),
        ("Ⅱ-1-(1)-①", 2, "① 도시근로자 월평균소득 100% 이하"),
    ]
    assert all(b.document_id == "D1" and b.kind is BlockKind.TEXT for b in blocks)
    assert blocks[2].heading == "Ⅰ. 공급 개요 > 2. 공급규모 > 가. 일반공급 100세대"


def test_numbered_list_inside_body_is_not_a_heading():
    text = "1. 신청 일정\n가. 특별공급\n1. 이 줄은 본문 목록\n2. 신청 방법"
    assert summary(split_items([text])) == [
        ("1-가", 1, "가. 특별공급\n1. 이 줄은 본문 목록"),
        ("2", 1, "2. 신청 방법"),
    ]


def test_dates_and_decimals_at_line_start_are_not_headings():
    text = "1. 일정\n2026.12.01 공고\n1.5배 이내"
    assert summary(split_items([text])) == [("1", 1, "1. 일정\n2026.12.01 공고\n1.5배 이내")]


def test_block_page_is_where_it_starts_and_blank_pages_are_skipped():
    blocks = split_items(["1. 첫 항목", "", "본문 이어짐\n2. 둘째"])
    assert summary(blocks) == [("1", 1, "1. 첫 항목\n본문 이어짐"), ("2", 3, "2. 둘째")]
    # 항목 1은 1쪽에서 시작해 3쪽까지 이어진다. 항목 2는 한 쪽이라 end_page가 없다
    assert [b.end_page for b in blocks] == [3, None]


def test_end_page_is_last_page_with_text_not_trailing_blank_page():
    blocks = split_items(["1. 첫 항목\n본문", "2. 둘째\n둘째 본문", "\n\n"])
    assert [(b.item_no, b.page, b.end_page) for b in blocks] == [("1", 1, None), ("2", 2, None)]


def test_heading_at_page_end_with_body_on_next_page():
    blocks = split_items(["머리말\n1. 신청 자격", "무주택세대구성원"])
    assert [(b.item_no, b.page, b.end_page) for b in blocks] == [("", 1, None), ("1", 1, 2)]


def test_table_marker_inserts_table_block_in_current_item():
    page = f"1. 공급 규모\n{table_marker(0)}\n※ 세대수는 변동될 수 있음"
    blocks = split_items([page], "D1", tables=[[["구분", "세대수"], ["일반", "100"]]])
    assert [(b.kind, b.item_no) for b in blocks] == [(BlockKind.TABLE, "1"), (BlockKind.TEXT, "1")]
    tbl = blocks[0]
    assert tbl.table == TableData(
        columns=("세대수",),
        rows=("일반",),
        cells=(("100",),),
        caption="1. 공급 규모",
        row_header_label="구분",
    )
    assert tbl.heading == "1. 공급 규모"
    assert blocks[1].text == "※ 세대수는 변동될 수 있음"


# --- 표 -------------------------------------------------------------------------


def test_table_from_rows_headers_and_merged_cells():
    rows = [
        ["구분", "주택형", "공급\n세대", None],  # 병합된 열 제목(None) → 왼쪽 제목 이어받기
        ["특별공급", "59A", "10", "3"],
        [None, "84B", "5", None],  # 병합된 행 제목 → 윗행 이어받기, 값 None → ""
        [None, None, None, None],  # 전부 빈 행은 버림
        ["일반공급", "84B"],  # 짧은 행은 채워 넣음
    ]
    block = table_from_rows(rows, page=7, document_id="D1", item_no="Ⅱ-2", caption="공급 내역")
    assert block.kind is BlockKind.TABLE
    assert (block.page, block.item_no, block.document_id) == (7, "Ⅱ-2", "D1")
    assert block.table == TableData(
        columns=("주택형", "공급 세대", "공급 세대(2)"),
        rows=("특별공급", "특별공급", "일반공급"),
        cells=(("59A", "10", "3"), ("84B", "5", ""), ("84B", "", "")),
        caption="공급 내역",
        row_header_label="구분",  # 왼쪽 위 모서리 칸
    )
    assert block.end_page is None
    assert block.text == (
        "공급 내역\n"
        "열: 주택형 | 공급 세대 | 공급 세대(2)\n"
        "구분: 특별공급 | 주택형: 59A | 공급 세대: 10 | 공급 세대(2): 3\n"
        "구분: 특별공급 | 주택형: 84B | 공급 세대: 5\n"
        "구분: 일반공급 | 주택형: 84B"
    )


def test_table_from_rows_blank_leading_headers_get_placeholders():
    block = table_from_rows([[None, "", "B"], ["", "1", "2"]], 1, "D1", "1")
    assert block.table.columns == ("열1", "B")
    assert block.table.rows == ("행1",)
    assert block.table.row_header_label == ""  # 빈 모서리 칸
    assert block.text == "열: 열1 | B\n행1 | 열1: 1 | B: 2"  # 모서리 이름 없이 행 제목만


def test_table_from_rows_end_page():
    rows = [["구분", "세대수"], ["일반", "100"]]
    assert table_from_rows(rows, 3, "D1", "1", end_page=4).end_page == 4
    assert table_from_rows(rows, 3, "D1", "1", end_page=3).end_page is None  # 한 쪽
    assert table_from_rows([["※ 유의"], ["본문"]], 3, "D1", "1", end_page=4).end_page == 4


# --- 여러 쪽에 걸친 표 ------------------------------------------------------------

HEADER_ROW = ["구분", "공급세대수"]


def test_table_continued_on_next_page_with_repeated_header_is_merged():
    pages = ["1. 공급 규모\n" + table_marker(0), table_marker(1) + "\n※ 세대수는 변동될 수 있음"]
    tables = [
        [HEADER_ROW, ["신혼부부", "10"]],
        [HEADER_ROW, ["생애최초", "5"]],  # 쪽마다 반복된 제목 행은 버린다
    ]
    blocks = split_items(pages, "D1", tables)
    assert [(b.kind, b.item_no, b.page, b.end_page) for b in blocks] == [
        (BlockKind.TABLE, "1", 1, 2),
        (BlockKind.TEXT, "1", 2, None),
    ]
    assert blocks[0].table == TableData(
        columns=("공급세대수",),
        rows=("신혼부부", "생애최초"),
        cells=(("10",), ("5",)),
        caption="1. 공급 규모",
        row_header_label="구분",
    )
    assert blocks[0].heading == "1. 공급 규모"
    assert blocks[0].text == (
        "1. 공급 규모\n열: 공급세대수\n구분: 신혼부부 | 공급세대수: 10\n"
        "구분: 생애최초 | 공급세대수: 5"
    )


def test_table_continued_without_header_keeps_all_rows_and_merged_row_header():
    pages = ["1. 공급\n" + table_marker(0), table_marker(1), table_marker(2)]
    tables = [
        [HEADER_ROW, ["신혼부부", "10"]],
        [[None, "3"], ["다자녀", "4"]],  # 앞 쪽 행 제목이 병합되어 이어짐
        [["노부모", "2"]],
    ]
    blocks = split_items(pages, "D1", tables)
    assert len(blocks) == 1
    assert (blocks[0].page, blocks[0].end_page) == (1, 3)
    assert blocks[0].table.rows == ("신혼부부", "신혼부부", "다자녀", "노부모")
    assert blocks[0].table.cells == (("10",), ("3",), ("4",), ("2",))


def test_tables_not_merged_when_text_between_or_shape_or_page_differs():
    tables = [[HEADER_ROW, ["신혼부부", "10"]], [HEADER_ROW, ["생애최초", "5"]]]
    three_col = [[HEADER_ROW, ["신혼부부", "10"]], [["a", "b", "c"], ["r", "1", "2"]]]

    def shape(pages, tbls):
        return [(b.kind, b.page, b.end_page) for b in split_items(pages, "D1", tbls)]

    # 표 뒤에 글이 있으면 다음 쪽 표는 새 표
    assert shape(["1. 공급\n" + table_marker(0) + "\n비고", table_marker(1)], tables) == [
        (BlockKind.TABLE, 1, None),
        (BlockKind.TEXT, 1, None),
        (BlockKind.TABLE, 2, None),
    ]
    # 다음 쪽 표 앞에 글이 있어도 새 표
    assert shape(["1. 공급\n" + table_marker(0), "머리말\n" + table_marker(1)], tables) == [
        (BlockKind.TABLE, 1, None),
        (BlockKind.TEXT, 2, None),
        (BlockKind.TABLE, 2, None),
    ]
    # 같은 쪽에 붙어 있는 두 표
    assert shape(["1. 공급\n" + table_marker(0) + "\n" + table_marker(1)], tables) == [
        (BlockKind.TABLE, 1, None),
        (BlockKind.TABLE, 1, None),
    ]
    # 한 쪽을 건너뛴 표
    assert shape(["1. 공급\n" + table_marker(0), "", table_marker(1)], tables) == [
        (BlockKind.TABLE, 1, None),
        (BlockKind.TABLE, 3, None),
    ]
    # 열 수가 다르다
    assert shape(["1. 공급\n" + table_marker(0), table_marker(1)], three_col) == [
        (BlockKind.TABLE, 1, None),
        (BlockKind.TABLE, 2, None),
    ]


def test_single_column_table_becomes_text_block_keeping_title():
    rows = [
        ["※ 유의사항"],
        ["청약 신청은 1인 1건만 가능합니다"],
        [None],  # 빈 행은 버린다
        ["중복 신청 시 모두 무효"],
    ]
    block = table_from_rows(rows, 3, "D", "Ⅱ-1", caption="1. 신청")
    assert block.kind is BlockKind.TEXT
    assert block.table is None
    assert (block.page, block.item_no, block.heading) == (3, "Ⅱ-1", "1. 신청")
    assert block.text == "※ 유의사항\n청약 신청은 1인 1건만 가능합니다\n중복 신청 시 모두 무효"


def test_table_from_rows_empty_input():
    block = table_from_rows([], 1, "D1", "1")
    assert block.table == TableData(columns=(), rows=(), cells=())


# --- IO ------------------------------------------------------------------------


def test_parse_pdf_missing_file_is_quarantined_not_raised(tmp_path):
    outcome = parse_pdf(tmp_path / "none.pdf", "D1")
    assert not outcome.ok
    assert outcome.blocks == []
    assert outcome.document_id == "D1"


def test_parse_pdf_corrupt_file_is_quarantined(tmp_path):
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"this is not a pdf")
    outcome = parse_pdf(path, "D1")
    assert outcome.error is not None


def _minimal_pdf(lines: list[str]) -> bytes:
    """Helvetica 텍스트만 있는 1쪽 PDF를 손으로 만든다 (xref 오프셋 계산 포함)."""
    ops = ["BT", "/F1 12 Tf", "14 TL", "72 720 Td"]
    for line in lines:
        ops.append(f"({line}) Tj T*")
    ops.append("ET")
    stream = "\n".join(ops).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref_at = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref_at,
    )
    return bytes(out)


def test_parse_pdf_reads_real_pdf_file(tmp_path):
    path = tmp_path / "notice.pdf"
    path.write_bytes(_minimal_pdf(["1. Scope", "Body text.", "2. Rules"]))
    outcome = parse_pdf(path, "D1")
    assert outcome.ok, outcome.error
    assert summary(outcome.blocks) == [("1", 1, "1. Scope\nBody text."), ("2", 1, "2. Rules")]


def _pdf_from_streams(page_streams: list[str]) -> bytes:
    """쪽마다 내용 스트림을 직접 주는 PDF (300x400pt, 원점은 왼쪽 아래)."""
    n = len(page_streams)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(n))
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, stream in enumerate(page_streams):
        data = stream.encode("latin-1")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 400] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(data) + data + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref_at = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref_at,
    )
    return bytes(out)


def _text(x: int, y: int, s: str) -> str:
    return f"BT /F1 10 Tf {x} {y} Td ({s}) Tj ET"


# 왼쪽 절반(x 20~140, 위에서 100~200pt)에 2x2 표, 같은 높이 오른쪽(x 170)에 곁주.
HALF_WIDTH_TABLE_PAGE = "\n".join(
    [
        "0 0 0 RG 1 w",
        "20 200 120 100 re S",  # 표 바깥 선
        "80 200 m 80 300 l S",  # 세로 칸막이
        "20 250 m 140 250 l S",  # 가로 칸막이
        _text(20, 370, "1. Intro"),
        _text(25, 270, "H1"),
        _text(85, 270, "H2"),
        _text(25, 220, "R1"),
        _text(85, 220, "V1"),
        _text(170, 260, "Side note"),
        _text(20, 100, "After table"),
    ]
)


def test_text_beside_half_width_table_is_kept(tmp_path):
    path = tmp_path / "side.pdf"
    path.write_bytes(_pdf_from_streams([HALF_WIDTH_TABLE_PAGE]))
    outcome = parse_pdf(path, "D1")
    assert outcome.ok, outcome.error
    assert [(b.kind, b.item_no, b.text) for b in outcome.blocks] == [
        (BlockKind.TABLE, "1", "1. Intro\n열: H2\nH1: R1 | H2: V1"),
        (BlockKind.TEXT, "1", "Side note\nAfter table"),
    ]


def test_parse_pdf_over_page_limit_is_quarantined(tmp_path):
    path = tmp_path / "long.pdf"
    path.write_bytes(_pdf_from_streams([_text(20, 370, f"page {i}") for i in range(3)]))
    assert parse_pdf(path, "D1", max_pages=3).ok
    outcome = parse_pdf(path, "D1", max_pages=2)
    assert outcome.blocks == []
    assert outcome.error is not None and outcome.error.startswith("TooManyPages: 3")
