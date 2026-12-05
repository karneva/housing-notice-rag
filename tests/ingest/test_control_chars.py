"""제어 문자(NUL 등) 정리: 청킹 입구에서 공백으로 바꾸고, 남은 것은 검증이 임베딩 전에 막는다.

실제 사례(1년치 전국 말뭉치): 글꼴 매핑이 깨진 PDF에서 띄어쓰기 자리에 NUL·BEL이 나왔다
('단지\\x00주변으로', '•\\x07금회'). PostgreSQL은 NUL이 든 text·jsonb를 거부한다.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime

from housing_rag.domain import (
    BlockKind,
    Chunk,
    DocumentKind,
    ParsedBlock,
    SourceDocument,
    TableData,
)
from housing_rag.ingest.chunking import (
    block_has_control_chars,
    chunk_blocks,
    content_hash,
    has_control_chars,
    sanitize_block,
    sanitize_blocks,
    sanitize_text,
)
from housing_rag.ingest.correction_notice import (
    META_SECTION,
    SECTION_AFTER,
    SECTION_BEFORE,
    analyze_correction_box,
    mark_correction_chunks,
)
from housing_rag.ingest.parse_pdf import split_items, table_marker
from housing_rag.ingest.validation import IssueCode, control_char_fields, validate_batch


def doc(document_id: str) -> SourceDocument:
    return SourceDocument(
        notice_id="N1",
        document_id=document_id,
        kind=DocumentKind.ORIGINAL,
        source_url="https://example.invalid",
        source_name="청약홈",
        base_date=date(2026, 1, 1),
        collected_at=datetime(2026, 1, 2),
        checksum="c",
        path=f"/snap/{document_id}.pdf",
    )


def text_block(text: str, heading: str = "제목", item_no: str = "1") -> ParsedBlock:
    return ParsedBlock("D1", 1, BlockKind.TEXT, item_no, heading, text)


def test_sanitize_text_replaces_c0_controls_with_a_space_and_keeps_tab_and_newline() -> None:
    raw = "단지\x00주변으로\x07소공원\x0b1호\x0c&\r주차장\x1f끝\t탭\n줄"
    clean = sanitize_text(raw)

    assert clean == "단지 주변으로 소공원 1호 & 주차장 끝\t탭\n줄"
    assert len(clean) == len(raw)  # 길이가 같아 조각 경계가 그대로다
    assert not has_control_chars(clean)
    assert sanitize_text(clean) is clean  # 멱등, 정리할 것이 없으면 같은 객체
    assert not has_control_chars("탭\t줄바꿈\n한글 •")


def test_sanitize_block_cleans_text_heading_item_no_and_every_table_field() -> None:
    table = TableData(
        columns=("구\x00분", "금액"),
        rows=("주방\x00스타일업",),
        cells=(("ㄷ자 주방 / (주방\x00스타일업\x00미선택\x00시)", "860,000"),),
        caption="옵션\x07품목",
        row_header_label="항\x00목",
    )
    block = ParsedBlock("D1", 3, BlockKind.TABLE, "3\x00.2", "선택\x00품목", "직렬\x00화", table)

    clean = sanitize_block(block)

    assert block_has_control_chars(block)
    assert not block_has_control_chars(clean)
    assert (clean.item_no, clean.heading, clean.text) == ("3 .2", "선택 품목", "직렬 화")
    assert clean.table is not None
    assert clean.table.cells[0][0] == "ㄷ자 주방 / (주방 스타일업 미선택 시)"
    assert clean.table.columns == ("구 분", "금액")
    assert (clean.table.caption, clean.table.row_header_label) == ("옵션 품목", "항 목")
    assert (clean.page, clean.kind, clean.document_id) == (3, BlockKind.TABLE, "D1")
    clean_block = text_block("문제 없음")
    assert sanitize_block(clean_block) is clean_block


def test_chunks_carry_no_control_chars_and_match_pre_sanitised_input() -> None:
    raw = [
        text_block(
            "• 단지\x00주변으로\x00소공원1호\x00&\x00주차장이 있습니다.", heading="유의\x00사항"
        ),
        ParsedBlock(
            "D1",
            2,
            BlockKind.TABLE,
            "2",
            "옵션",
            "",
            TableData(("품목", "금액"), ("주방",), (("주방\x00스타일업", "860,000"),)),
        ),
    ]

    chunks = chunk_blocks("N1", raw, notice_metadata={"region": "세\x00종"}).chunks
    expected = chunk_blocks("N1", sanitize_blocks(raw), notice_metadata={"region": "세 종"}).chunks

    assert chunks == expected  # 청킹 입구에서 정리 = 미리 정리한 입력과 같은 청크
    assert all(not control_char_fields(c) for c in chunks)
    first = chunks[0]
    assert first.text == "• 단지 주변으로 소공원1호 & 주차장이 있습니다."
    assert first.heading == "유의 사항"
    assert first.content_hash == content_hash(first.text)  # 해시도 저장될 본문 기준
    assert "주방 스타일업" in chunks[1].text


def _performance_table(boiler: str, sep: str) -> list[list[str | None]]:
    return [
        ["구 분", None, "적용여부", "비 고"],
        [None, f"고효율{sep}가정용보일러 (다목)", boiler, None],
        [None, f"절수형설비{sep}설치 (바목)", "적용", None],
    ]


def _box(sep: str) -> list[ParsedBlock]:
    """정정 안내 박스(변경전·변경후 표)의 표 칸 띄어쓰기 자리에 sep을 넣는다."""
    page1 = "\n".join(
        [
            f"※ 정정내용 최초 입주자모집공고 내용 중 친환경주택의{sep}성능 수준이 오표기되어 "
            "2026.08.06. 다음과 같이 정정합니다.",
            "■ 입주자모집공고 71p 친환경주택의 성능 수준(변경전)",
            table_marker(0),
            "",
            "■ 입주자모집공고 71p 친환경주택의 성능 수준(변경후)",
            table_marker(1),
            "- 1 -",
        ]
    )
    body = "1 공통 유의사항\n■ 본 입주자모집공고는 관계법령에 따릅니다.\n- 2 -"
    tables = [_performance_table("적용", sep), _performance_table("미적용", sep)]
    return split_items([page1, body], "reissue-1", tables)


def test_correction_box_with_nul_marks_chunks_and_quotes_the_stored_text() -> None:
    assert any(block_has_control_chars(b) for b in _box("\x00"))
    raw_box = analyze_correction_box(_box("\x00"))
    clean_box = analyze_correction_box(_box(" "))

    # 박스 문구(note, correction_notes jsonb로 저장)에도 NUL이 남지 않는다
    assert raw_box.note == clean_box.note
    assert raw_box.note is not None
    for entry in raw_box.note.entries:
        assert not has_control_chars(entry.before_text or "")
        assert not has_control_chars(entry.after_text or "")
    assert raw_box.blocks == clean_box.blocks

    chunks = chunk_blocks("N1", raw_box.blocks).chunks
    marked = mark_correction_chunks(chunks, raw_box)  # 해시가 맞아 표시 오류가 나지 않는다
    sections = {c.metadata.get(META_SECTION) for c in marked}
    assert {SECTION_BEFORE, SECTION_AFTER} <= sections
    before = next(c for c in marked if c.metadata.get(META_SECTION) == SECTION_BEFORE)
    assert "고효율 가정용보일러 (다목)" in before.text  # 인용 문구 = 저장 본문 그대로

    # 박스를 직접 만든 호출자가 정리하지 않은 블록을 넘겨도 조각은 같은 규칙으로 정리해 맞춘다
    dirty_box = replace(clean_box, blocks=tuple(_dirty(b) for b in clean_box.blocks))
    assert any(block_has_control_chars(b) for b in dirty_box.blocks)
    redone = mark_correction_chunks(chunk_blocks("N1", dirty_box.blocks).chunks, dirty_box)
    assert redone == marked


def _dirty(block: ParsedBlock) -> ParsedBlock:
    """'고효율 ' 띄어쓰기를 NUL로 되돌린다 (본문과 표 칸 모두)."""

    def put(value: str) -> str:
        return value.replace("고효율 ", "고효율\x00")

    table = block.table
    if table is not None:
        table = replace(table, cells=tuple(tuple(put(c) for c in row) for row in table.cells))
    return replace(block, text=put(block.text), table=table)


def _chunk(**changes: object) -> Chunk:
    base = Chunk(
        chunk_key="x:1:0",
        notice_id="N1",
        document_id="x",
        page=1,
        item_no="1",
        kind=BlockKind.TEXT,
        heading="제목",
        text="본문\t탭과\n줄바꿈은 괜찮다",
        content_hash="h",
        metadata={"region": "세종"},
    )
    return replace(base, **changes)  # type: ignore[arg-type]


def test_validation_flags_control_chars_before_embedding() -> None:
    blocks = {"x": [text_block("본문")]}

    def codes(*chunks: Chunk) -> set[IssueCode]:
        return validate_batch([doc("x")], {"x": list(chunks)}, blocks).codes()

    assert codes(_chunk()) == set()
    assert codes(_chunk(text="단지\x00주변")) == {IssueCode.CONTROL_CHARACTERS}
    assert codes(_chunk(heading="•\x07금회")) == {IssueCode.CONTROL_CHARACTERS}
    assert codes(_chunk(metadata={"table_caption": "옵\x00션"})) == {IssueCode.CONTROL_CHARACTERS}
    assert control_char_fields(_chunk(text="\x00", item_no="1\x01")) == ["text", "item_no"]

    report = validate_batch(
        [doc("x")], {"x": [_chunk(), _chunk(chunk_key="x:1:1", text="a\x00b")]}, blocks
    )
    (issue,) = report.issues
    assert issue.document_id == "x" and "x:1:1" in issue.message and "1개" in issue.message
