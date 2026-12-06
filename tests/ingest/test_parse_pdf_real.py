"""실제 청약홈 공고 PDF(세종)로 parse_pdf 제목·표 처리를 확인한다.

data/raw/applyhome/pdf/ 아래 PDF는 git에 넣지 않는 로컬 데이터다. 파일이 없으면 건너뛴다.
전체 파싱은 문서마다 십수 초라, 필요한 쪽만 읽는다 (parse_pdf(pages=...)). 그래서 기대
item_no는 '그 쪽들만 읽었을 때'의 값이다. 제목은 PDF 텍스트를 직접 보고 확인했다:

- 2026000323 (정정 반영본) 1쪽: 정정 상자
  '■ 입주자모집공고 71p 친환경주택의 성능 수준(변경전/변경후)'과 각 표.
  표의 '비 고' 열은 셀 선이 빠져 pdfplumber가 셀을 못 찾던 곳이다.
  2쪽: '1 공통 유의사항'(12pt 상자 번호), 열 번째 ■ 아래 '가.'~'마.'(마는 3쪽), 3쪽 다음 ■.
  71쪽: '12 기타사항' > ■ 지하주차장 높이 / ■ 주차시설 / ■ 친환경주택의 성능 수준(+표).
- 2022000054 3~4쪽: 'Ⅰ 공급규모…'(로마 숫자 장) > '1. 공급규모'·'2. 공급대상'(8.5pt 소제목,
  본문 6.4pt) > ■. 쪽마다 테두리 선이 100열 넘는 가짜 표를 만드는 문서다.
- 2022000052 11~13쪽: 'Ⅱ 특별공급…' > ■ 기관추천 특별공급 > ▣ 신청자격 / ▣ 당첨자 선정방법.
- 2024000733 15~16쪽: '9 기타 사항 및 유의 사항' 상자가 앞 표의 마지막 행으로 잡히는 문서.
- 2024000731 (18쪽, 전체): 장 '1 공통 유의사항' ~ '9 기타 사항 및 유의 사항'. '4 일반공급 (…)'은
  번호·제목만 12pt이고 괄호는 9pt다.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from housing_rag.domain import BlockKind
from housing_rag.ingest.chunking import CHUNK_MAX_CHARS
from housing_rag.ingest.parse_pdf import ParseOutcome, parse_pdf

PDF_DIR = Path(__file__).resolve().parents[2] / "data" / "raw" / "applyhome" / "pdf"
PLACEHOLDER = re.compile(r"(열|행)\d+(\(\d+\))?")


def _pdf(document_id: str) -> Path:
    return PDF_DIR / f"{document_id}.pdf"


def needs_pdf(document_id: str) -> pytest.MarkDecorator:
    return pytest.mark.skipif(
        not _pdf(document_id).exists(), reason=f"로컬 데이터 없음: {document_id}.pdf"
    )


_CACHE: dict[tuple[str, tuple[int, ...] | None], ParseOutcome] = {}


def parsed(document_id: str, pages: tuple[int, ...] | None = None) -> ParseOutcome:
    key = (document_id, pages)
    if key not in _CACHE:
        outcome = parse_pdf(_pdf(document_id), document_id, pages=pages)
        assert outcome.ok, outcome.error
        _CACHE[key] = outcome
    return _CACHE[key]


def last_heading(block) -> str:
    return block.heading.split(" > ")[-1]


D323 = "applyhome-2026000323-1929369-3"
D054 = "applyhome-2022000054-661042-3"
D052 = "applyhome-2022000052-641352-2"
D731 = "applyhome-2024000731-1417085-3"
D733 = "applyhome-2024000733-1418073-3"


@needs_pdf(D323)
def test_correction_target_on_page_71_has_item_path_with_its_title():
    blocks = parsed(D323, (1, 2, 3, 71, 72)).blocks
    target = [b for b in blocks if b.page == 71 and "친환경주택의 성능 수준" in last_heading(b)]
    assert target, "71쪽 '친환경주택의 성능 수준' 블록이 없다"
    assert {b.item_no for b in target} == {"12-■3"}
    assert all(b.heading.startswith("12 기타사항 > ■ 친환경주택의 성능 수준") for b in target)
    assert BlockKind.TABLE in {b.kind for b in target}
    # 같은 장의 앞 ■ 항목들
    page71 = [(b.item_no, last_heading(b)) for b in blocks if b.page == 71]
    assert ("12-■1", "■ 지하주차장 높이 - 『주택공급에 관한 규칙』 제21조제3항제29의2") in page71
    assert ("12-■2", "■ 주차시설") in page71


@needs_pdf(D323)
def test_correction_box_tables_keep_headers_and_missed_cells():
    blocks = parsed(D323, (1, 2, 3, 71, 72)).blocks
    box = {}
    for b in blocks:  # 항목마다 첫 표 (■2 뒤로는 단지 주요정보 표들이 이어진다)
        if b.page == 1 and b.kind is BlockKind.TABLE and "71p 친환경주택" in b.heading:
            box.setdefault(b.item_no, b)
    assert set(box) == {"■1", "■2"}
    assert box["■1"].heading.endswith("(변경전)") and box["■2"].heading.endswith("(변경후)")
    for block in box.values():
        table = block.table
        assert table.columns == ("구 분", "적용여부", "비 고")  # 예전: ('열1', '적용여부', '비 고')
        assert table.row_header_label == "구 분"
        assert not any(PLACEHOLDER.fullmatch(name) for name in (*table.columns, *table.rows))
    after = box["■2"].table
    boiler = next(
        r for r, row in enumerate(after.cells) if row[0].startswith("고효율 가정용보일러")
    )
    assert after.cells[boiler][1:] == ("미적용", "지역난방 적용으로 해당없음")
    before = box["■1"].table
    assert before.cells[0][1] == "적용"
    assert before.cells[0][2].startswith("가정용보일러는")  # 예전에는 이 열 글이 사라졌다


@needs_pdf(D323)
def test_box_numbered_section_bullets_and_list_closed_by_next_bullet():
    blocks = parsed(D323, (1, 2, 3, 71, 72)).blocks
    by_item = {}
    for b in blocks:
        by_item.setdefault(b.item_no, b)
    assert by_item["1-■1"].page == 2
    assert by_item["1-■1"].heading.startswith("1 공통 유의사항 > ■ 한국부동산원 청약홈 콜센터")
    assert [by_item[f"1-■10-{h}"].page for h in "가나다라마"] == [2, 2, 2, 2, 3]
    assert last_heading(by_item["1-■10-가"]) == "가. 주택공급신청자"
    # 3쪽의 다음 ■가 가.~마. 목록을 닫는다
    assert by_item["1-■11"].page == 3
    assert "제2조제7호의2" in last_heading(by_item["1-■11"])
    assert not any(b.item_no.split("-")[0] in "가나다라마" for b in blocks if b.item_no)


@needs_pdf(D054)
def test_roman_chapter_and_larger_numbered_subsections_in_old_layout():
    blocks = parsed(D054, (3, 4)).blocks
    items = [(b.page, b.item_no, last_heading(b)) for b in blocks if b.item_no.startswith("Ⅰ")]
    assert items[0][:2] == (3, "Ⅰ-1-■1")
    assert blocks[[b.item_no for b in blocks].index("Ⅰ-1-■1")].heading.startswith(
        "Ⅰ 공급규모․공급대상 및 공급가격 등 > 1. 공급규모 > ■"
    )
    subsections = {(p, i) for p, i, h in items if re.fullmatch(r"\d\. .*", h)}
    assert subsections >= {(3, "Ⅰ-2"), (4, "Ⅰ-3"), (4, "Ⅰ-4")}
    two = next(b for b in blocks if b.item_no == "Ⅰ-2" and b.kind is BlockKind.TABLE)
    assert (two.page, two.end_page) == (3, 4)  # 쪽 번호 줄을 건너 다음 쪽 표와 합쳤다
    assert "Ⅰ-4-■1" in {b.item_no for b in blocks}
    # 쪽 테두리 가짜 표(100열 넘음)가 쪽 본문을 삼키지 않는다
    assert all(len(b.table.columns) < 60 for b in blocks if b.table)


@needs_pdf(D052)
def test_sub_bullets_under_bullets():
    blocks = parsed(D052, (11, 12, 13)).blocks
    page13 = [(b.item_no, last_heading(b)) for b in blocks if b.page == 13]
    assert [i for i, _ in page13 if "▣" in i] == [
        "Ⅱ-■3-▣1",
        "Ⅱ-■3-▣1",
        "Ⅱ-■3-▣2",
        "Ⅱ-■4-▣1",
        "Ⅱ-■4-▣2",
    ]
    assert dict(page13)["Ⅱ-■3-▣2"] == "▣ 당첨자 선정방법"
    first = next(b for b in blocks if b.item_no == "Ⅱ-■3-▣1")
    assert first.heading.startswith("Ⅱ 특별공급 신청자격 및 당첨자 선정방법 > ■ 기관추천 특별공급")


@needs_pdf(D731)
def test_whole_document_sections_and_stable_item_numbers():
    outcome = parsed(D731)
    chapters: list[tuple[str, int, str]] = []
    for b in outcome.blocks:
        top = b.item_no.split("-")[0]
        if b.item_no and (not chapters or chapters[-1][0] != top):
            chapters.append((top, b.page, b.heading.split(" > ")[0]))
    assert [(c[0], c[1]) for c in chapters] == [
        ("1", 1),
        ("2", 5),
        ("3", 5),
        ("4", 7),
        ("5", 9),
        ("6", 10),
        ("7", 12),
        ("8", 15),
        ("9", 16),
    ]
    assert chapters[3][2] == "4 일반공급 (「주택공급에 관한 규칙」 제28조)"
    assert chapters[-1][2] == "9 기타 사항 및 유의 사항"
    assert all(re.fullmatch(r"(\d+(-.+)?)?", b.item_no) for b in outcome.blocks)

    again = parse_pdf(_pdf(D731), D731)
    assert again.ok
    assert [(b.item_no, b.page, b.kind, b.heading, b.text) for b in again.blocks] == [
        (b.item_no, b.page, b.kind, b.heading, b.text) for b in outcome.blocks
    ]


@needs_pdf(D733)
def test_section_title_inside_table_region_still_opens_section():
    blocks = parsed(D733, (15, 16)).blocks
    page16 = [(b.item_no, b.heading.split(" > ")[0]) for b in blocks if b.page == 16]
    assert ("9-■1", "9 기타 사항 및 유의 사항") in page16
    assert last_heading(next(b for b in blocks if b.item_no == "9-■1")) == "■ 사업주체"
    assert not any("기타 사항 및 유의 사항" in b.text for b in blocks if b.table)


D570 = "applyhome-2026000570-2026046-6"
D571 = "applyhome-2026000571-2026043-5"
D573 = "applyhome-2026000573-2026041-6"


@needs_pdf(D323)
def test_bullets_after_section_head_list_are_not_children_of_the_list():
    # 41쪽 '9 참고사항' 머리의 '가.~다.' 목록 뒤 ■ 항목들. 예전에는 '9-다-■1'~'9-다-■8'이었다.
    blocks = parsed(D323, (40, 41, 42, 43)).blocks
    bullets = {b.item_no: last_heading(b) for b in blocks if "■" in b.item_no}
    assert not any(i.startswith("9-다") for i in bullets)
    assert bullets["9-■6"].startswith("■ 입주예정일")
    assert bullets["9-■7"] == "■ 부대복리시설"
    assert bullets["9-■8"].startswith("■ 하자보수")
    assert next(b for b in blocks if b.item_no == "9-■6").heading.startswith("9 참고사항 > ■ 입주")


@needs_pdf(D573)
def test_general_supply_bullets_after_circled_list_stay_under_section():
    # 23쪽 '5 일반공급' 머리의 '①~③' 청약통장 목록 뒤 ■ 항목들 (예전: '5-③-■1'~'5-③-■3')
    blocks = parsed(D573, (22, 23)).blocks
    bullets = [(b.item_no, last_heading(b)) for b in blocks if b.page == 23 and "■" in b.item_no]
    assert not any("③" in i for i, _ in bullets)
    assert ("5-■1", "■ 당첨자 선정 순서") in bullets
    assert ("5-■3", "■ ②가점") in bullets


@needs_pdf(D571)
def test_document_table_header_is_not_replaced_by_paragraph_text():
    # 28쪽: 전폭 안내 문단 행 + 빈 열('') 때문에 문단이 모든 열 제목에 복사되던 표
    tables = [b.table for b in parsed(D571, (28,)).blocks if b.table]
    assert tables
    main = max(tables, key=lambda t: len(t.rows))
    assert main.columns[0].startswith("서류유형")
    assert main.row_header_label == "구분"
    assert max(len(c) for c in main.columns) <= 60
    assert all(len(t.caption) <= 200 for t in tables)


@needs_pdf(D571)
def test_headings_inside_page_long_table_title_row_are_detected():
    # 44쪽: 쪽 하나 분량의 안내 문단과 '▣ 추가 선택품목', '① IOT 시스템에어컨'이 표 첫 칸에 있다
    blocks = parsed(D571, (42, 43, 44, 45)).blocks
    option = [b for b in blocks if b.page == 44 and b.table]
    assert option
    assert all("추가 선택품목" in b.heading and "견본주택" not in b.table.caption for b in option)
    assert last_heading(option[0]).startswith("① IOT 시스템에어컨")
    assert any(last_heading(b).startswith("② 천장형") for b in blocks if b.page == 45)


@needs_pdf(D570)
def test_bullet_after_numbered_guarantee_clause_is_not_its_child():
    # 91쪽: '▣ 사업관계자 현황'이 HUG 약관의 '② … > 4. 시공자의 부도…' 아래로 들어가던 문제
    blocks = parsed(D570, (90, 91)).blocks
    target = next(b for b in blocks if last_heading(b) == "▣ 사업관계자 현황")
    assert not re.search(r"-[②4]-", target.item_no)
    assert "4. 시공자의 부도" not in target.heading


@needs_pdf(D323)
def test_supply_price_table_frame_cell_is_not_repeated_in_caption():
    # 8쪽 공급금액 표: 표 전체를 감싼 테두리 칸(4,958자)이 표 캡션으로 들어가 조각마다 반복됐다
    blocks = parsed(D323, (8,)).blocks
    price = max((b for b in blocks if b.table), key=lambda b: len(b.table.rows))
    assert len(price.table.caption) < 100
    assert all(len(b.text) < 2000 for b in blocks if b.kind is BlockKind.TEXT)


@needs_pdf(D731)
def test_number_with_missing_period_does_not_end_the_list():
    # 17쪽 '3 선순위 …'(원문에 마침표 없음) 뒤 '4.'~'32.'가 한 블록 본문에 남던 문제
    by_item = {b.item_no: b for b in parsed(D731).blocks}
    assert by_item["9-■8-3"].text.startswith("3 선순위")
    assert by_item["9-■8-4"].text.startswith("4. ")
    assert by_item["9-■8-32"].page == 18


# --- 빈 표·표 조각 크기·정정 상자 끝 (평가·배포 점검에서 나온 문제) -----------------------

D725 = "applyhome-2024000725-1437028-2"
D563 = "applyhome-2025000563-1625180-3"
D696 = "applyhome-2022000696-799523-7"

# 예전 파서가 값 칸 없는 '빈 표'를 내던 쪽들 (게시 전 검증 empty_table로 문서가 통째로 막혔다)
EMPTY_TABLE_PAGES = [
    (D323, (1, 5, 6)),
    (D725, (1, 11, 12)),
    (D563, (2, 3, 5)),
    (D054, (10,)),
    (D696, (61,)),
]


@pytest.mark.parametrize(
    ("document_id", "pages"),
    [pytest.param(d, p, marks=needs_pdf(d), id=f"{d}-{p}") for d, p in EMPTY_TABLE_PAGES],
)
def test_pages_that_had_empty_tables_now_have_none(document_id: str, pages: tuple[int, ...]):
    from housing_rag.ingest.validation import is_empty_table

    blocks = parsed(document_id, pages).blocks
    assert blocks
    assert [b.page for b in blocks if is_empty_table(b)] == []


@needs_pdf(D731)
def test_whole_document_passes_pre_publish_validation():
    from datetime import date, datetime

    from housing_rag.domain import DocumentKind, SourceDocument
    from housing_rag.ingest.chunking import chunk_blocks
    from housing_rag.ingest.validation import validate_batch

    outcome = parsed(D731)
    doc = SourceDocument(
        "2024000731", D731, DocumentKind.ORIGINAL, "", "청약홈",
        date(2024, 1, 1), datetime(2024, 1, 1), "", str(_pdf(D731)),
    )  # fmt: skip
    chunks = chunk_blocks("2024000731", outcome.blocks, max_chars=CHUNK_MAX_CHARS).chunks
    report = validate_batch([doc], {D731: chunks}, {D731: outcome.blocks}, known_notice_ids=set())
    assert report.passed, report.issues
    assert report.warnings == ()


@needs_pdf(D323)
def test_correction_box_ends_at_complex_info_box():
    # 1쪽: '■ … (변경후)' 표 뒤의 '※ 단지 주요정보' 상자·자격·일정 표가 그 항목을 물려받았고,
    # '※'만 든 블록과 '열: (분양문의) …' 가짜 열 제목이 생겼다
    page1 = [b for b in parsed(D323, (1, 2, 3, 71, 72)).blocks if b.page == 1]
    info = [b for b in page1 if "단지 주요정보" in b.text]
    assert [(b.kind, b.item_no, b.text) for b in info] == [
        (BlockKind.TEXT, "", "※ 단지 주요정보 | (분양문의) 044-866-3666")
    ]
    after_box = page1[page1.index(info[0]) :]
    assert all(b.item_no == "" and "(변경후)" not in b.heading for b in after_box)
    assert len(after_box) == 3  # 상자 + 자격 표 + 일정 표
    assert all(b.text.strip() != "※" for b in page1)
    # 정정 상자 안의 두 항목은 그대로
    assert [b.item_no for b in page1 if b.item_no] == ["■1", "■2"]


@needs_pdf(D696)
def test_correction_statement_is_not_a_heading_over_the_box():
    blocks = parsed(D696, (1,)).blocks
    statement = next(b for b in blocks if "정정 공고합니다" in b.text)
    assert statement.item_no == ""
    assert not any(b.heading.startswith("▣") for b in blocks)
    account = next(b for b in blocks if "플러스 옵션 납부계좌" in b.heading)
    assert account.item_no == "■1"


@needs_pdf(D323)
def test_table_chunks_are_capped_on_supply_price_page():
    from housing_rag.ingest.chunking import TABLE_CAPTION_MAX_CHARS, chunk_blocks

    blocks = parsed(D323, (8,)).blocks
    chunks = chunk_blocks("2026000323", blocks, max_chars=CHUNK_MAX_CHARS).chunks
    tables = [c for c in chunks if c.kind is BlockKind.TABLE]
    assert tables
    assert max(len(c.text) for c in tables) <= CHUNK_MAX_CHARS
    assert all(len(b.table.caption) <= TABLE_CAPTION_MAX_CHARS for b in blocks if b.table)


SEJONG = sorted(p.stem for p in PDF_DIR.glob("*.pdf")) if PDF_DIR.exists() else []


@pytest.mark.slow
@pytest.mark.parametrize("document_id", SEJONG)
def test_every_sejong_notice_passes_validation_with_capped_table_chunks(document_id: str):
    """세종 15건 전체 파싱 (문서마다 십수 초, 기본 실행 제외: -m slow)."""
    from datetime import date, datetime

    from housing_rag.domain import DocumentKind, SourceDocument
    from housing_rag.ingest.chunking import chunk_blocks
    from housing_rag.ingest.validation import validate_batch

    outcome = parsed(document_id)
    notice_id = document_id.split("-")[1]
    doc = SourceDocument(
        notice_id, document_id, DocumentKind.ORIGINAL, "", "청약홈",
        date(2024, 1, 1), datetime(2024, 1, 1), "", str(_pdf(document_id)),
    )  # fmt: skip
    chunks = chunk_blocks(notice_id, outcome.blocks, max_chars=CHUNK_MAX_CHARS).chunks
    report = validate_batch(
        [doc], {document_id: chunks}, {document_id: outcome.blocks}, known_notice_ids=set()
    )
    assert report.passed, report.issues
    assert max(len(c.text) for c in chunks) <= CHUNK_MAX_CHARS
