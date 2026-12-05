"""짧은 글 청크 합치기 (ingest.chunking.merge_short_text_chunks) 규칙."""

from dataclasses import replace

import pytest

from housing_rag.domain import META_SUPPLY_TYPES, BlockKind, Chunk, ParsedBlock, TableData
from housing_rag.ingest.chunking import (
    MERGE_SEPARATOR,
    MERGE_SHORT_TEXT_DEFAULT,
    META_MERGED_CHUNKS,
    SHORT_TEXT_CHARS,
    chunk_blocks,
    content_hash,
    merge_short_text_chunks,
)
from housing_rag.ingest.correction_notice import (
    META_SECTION,
    SECTION_AFTER,
    SECTION_BEFORE,
    SECTION_MIXED,
    SECTION_NOTICE,
)


def chunk(
    text: str,
    seq: int,
    *,
    item_no: str = "1",
    page: int = 1,
    end_page: int | None = None,
    heading: str = "1 공급 > ■ 유의사항",
    kind: BlockKind = BlockKind.TEXT,
    doc: str = "D1",
    **metadata: str,
) -> Chunk:
    meta = {
        "notice_id": "N1",
        "document_id": doc,
        "page": str(page),
        "item_no": item_no,
        "block_kind": kind.value,
        **metadata,
    }
    return Chunk(
        chunk_key=f"{doc}:{item_no}:{seq}",
        notice_id="N1",
        document_id=doc,
        page=page,
        item_no=item_no,
        kind=kind,
        heading=heading,
        text=text,
        content_hash=content_hash(text),
        metadata=meta,
        end_page=end_page,
    )


def test_default_is_off():
    assert MERGE_SHORT_TEXT_DEFAULT is False


def test_adjacent_short_text_chunks_merge_into_first_key():
    a, b, c = chunk("가. 첫 문장", 0), chunk("나. 둘째 문장", 1), chunk("다. 셋째 문장", 2)
    merged = merge_short_text_chunks([a, b, c])
    assert len(merged) == 1
    m = merged[0]
    assert m.chunk_key == a.chunk_key
    assert m.text == MERGE_SEPARATOR.join([a.text, b.text, c.text])
    assert m.content_hash == content_hash(m.text)
    assert m.metadata[META_MERGED_CHUNKS] == "3"
    assert (m.page, m.end_page, m.item_no, m.heading, m.kind) == (1, None, "1", a.heading, a.kind)


def test_merged_text_quotes_each_source_chunk_verbatim():
    """인용 무결성: 합친 본문은 원래 본문들을 구분자로 이은 것뿐이다 (새 글자 없음)."""
    texts = ["■ 전매제한 기간: 1년", "※ 부적격 당첨자는 1년간 청약 제한", "(주) 시행사 문의"]
    merged = merge_short_text_chunks([chunk(t, i) for i, t in enumerate(texts)])
    assert merged[0].text.split(MERGE_SEPARATOR) == texts
    for t in texts:
        assert t in merged[0].text


def test_supply_types_are_unioned_in_first_seen_order():
    a = chunk("신혼부부 특별공급", 0, **{META_SUPPLY_TYPES: "신혼부부"})
    b = chunk("생애최초와 신혼부부", 1, **{META_SUPPLY_TYPES: "생애최초|신혼부부"})
    c = chunk("공통 안내", 2)
    merged = merge_short_text_chunks([a, b, c])
    assert merged[0].metadata[META_SUPPLY_TYPES] == "신혼부부|생애최초"


def test_common_chunks_without_supply_types_stay_without_key():
    merged = merge_short_text_chunks([chunk("공통 1", 0), chunk("공통 2", 1)])
    assert META_SUPPLY_TYPES not in merged[0].metadata


def test_table_chunks_are_never_merged_and_break_runs():
    a = chunk("짧은 글 A", 0)
    t = chunk("공급 규모\n열: 세대\n일반 | 세대: 10", 1, kind=BlockKind.TABLE)
    t2 = chunk("표 둘째 조각", 2, kind=BlockKind.TABLE)
    b = chunk("짧은 글 B", 3)
    merged = merge_short_text_chunks([a, t, t2, b])
    assert merged == [a, t, t2, b]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (SECTION_BEFORE, SECTION_AFTER),
        (SECTION_AFTER, SECTION_MIXED),
        (SECTION_NOTICE, SECTION_BEFORE),
        (SECTION_NOTICE, None),  # 박스 안 / 박스 밖
        (None, SECTION_AFTER),
    ],
)
def test_never_merges_across_correction_sections(first, second):
    def boxed(text, seq, section):
        extra = {} if section is None else {META_SECTION: section}
        return chunk(text, seq, **extra)

    a, b = boxed("변경 문구 A", 0, first), boxed("변경 문구 B", 1, second)
    assert merge_short_text_chunks([a, b]) == [a, b]


def test_same_correction_section_merges():
    a = chunk("(변경후) 발코니 확장비 100만원", 0, **{META_SECTION: SECTION_AFTER})
    b = chunk("(변경후) 납부일 2026.12.15", 1, **{META_SECTION: SECTION_AFTER})
    [m] = merge_short_text_chunks([a, b])
    assert m.metadata[META_SECTION] == SECTION_AFTER


@pytest.mark.parametrize(
    "change",
    [
        {"page": 2},
        {"end_page": 2},
        {"heading": "1 공급 > ■ 다른 항목"},
        {"item_no": "2"},
        {"doc": "D2"},
    ],
)
def test_never_merges_across_page_range_heading_item_or_document(change):
    a = chunk("짧은 글 A", 0)
    b = chunk("짧은 글 B", 1, **change)
    assert merge_short_text_chunks([a, b]) == [a, b]


def test_other_metadata_difference_blocks_merge():
    a = chunk("짧은 글 A", 0, table_caption="x")
    b = chunk("짧은 글 B", 1)
    assert merge_short_text_chunks([a, b]) == [a, b]


def test_long_text_chunk_is_kept_and_breaks_run():
    long_text = "가" * SHORT_TEXT_CHARS  # 200자 = 짧지 않다
    a, long_chunk, b = chunk("짧은 A", 0), chunk(long_text, 1), chunk("짧은 B", 2)
    assert merge_short_text_chunks([a, long_chunk, b]) == [a, long_chunk, b]


def test_merged_length_never_exceeds_max_chars():
    # 글자가 서로 다른 150자 본문 7개: 150 * 5 + 4 = 754 <= 800, 6개면 905
    texts = [chr(ord("가") + i) * 150 for i in range(7)]
    chunks = [chunk(t, i) for i, t in enumerate(texts)]
    merged = merge_short_text_chunks(chunks)
    assert [len(m.text) for m in merged] == [5 * 150 + 4, 2 * 150 + 1]
    assert all(len(m.text) <= 800 for m in merged)
    assert [m.chunk_key for m in merged] == [chunks[0].chunk_key, chunks[5].chunk_key]
    assert MERGE_SEPARATOR.join(m.text for m in merged).split(MERGE_SEPARATOR) == texts


def test_custom_limits():
    a, b = chunk("가" * 40, 0), chunk("나" * 40, 1)
    assert len(merge_short_text_chunks([a, b], max_chars=81)) == 1
    assert merge_short_text_chunks([a, b], max_chars=80) == [a, b]
    assert merge_short_text_chunks([a, b], short_chars=40) == [a, b]
    with pytest.raises(ValueError):
        merge_short_text_chunks([a, b], short_chars=0)


def test_overlapping_split_pieces_are_not_merged():
    """겹침 분할의 다음 조각(앞 조각 끝 문장으로 시작)은 합치지 않는다."""
    tail = "공급 신청은 인터넷으로만 받습니다."
    a = chunk("앞 문장입니다. " + tail, 0)
    b = chunk(tail + " 이어지는 문장입니다.", 1)
    assert merge_short_text_chunks([a, b]) == [a, b]


def test_short_texts_with_common_ending_still_merge():
    """문장 끝이 같을 뿐(10자 미만 겹침)이면 겹침 조각이 아니다."""
    a, b = chunk("가. 신청 자격을 확인합니다.", 0), chunk("나. 서류를 확인합니다.", 1)
    assert len(merge_short_text_chunks([a, b])) == 1


def test_single_and_empty_inputs():
    a = chunk("하나", 0)
    assert merge_short_text_chunks([]) == []
    assert merge_short_text_chunks([a]) == [a]


def test_deterministic_and_input_untouched():
    chunks = [chunk(f"문장 {i}", i) for i in range(4)]
    snapshot = [replace(c) for c in chunks]
    assert merge_short_text_chunks(chunks) == merge_short_text_chunks(chunks)
    assert chunks == snapshot


def test_pipeline_keeps_every_short_source_block_verbatim():
    """chunk_blocks 결과에 적용해도 짧은 블록 본문은 모두 어떤 청크에 그대로 남고, 표는 그대로다."""
    blocks = [
        ParsedBlock("D1", 3, BlockKind.TEXT, "4", "4 유의사항 > ■ 가", "■ 첫째 안내 문장"),
        ParsedBlock("D1", 3, BlockKind.TEXT, "4", "4 유의사항 > ■ 가", "- 둘째 안내"),
        ParsedBlock(
            "D1",
            3,
            BlockKind.TABLE,
            "4",
            "4 유의사항 > ■ 가",
            "",
            TableData(columns=("구분", "세대"), rows=("일반",), cells=(("일반", "10"),)),
        ),
        ParsedBlock("D1", 3, BlockKind.TEXT, "4", "4 유의사항 > ■ 가", "- 셋째 안내"),
        ParsedBlock("D1", 4, BlockKind.TEXT, "4", "4 유의사항 > ■ 가", "- 넷째(다른 쪽)"),
        ParsedBlock("D1", 4, BlockKind.TEXT, "5", "5 기타 > ■ 나", "- 다른 항목"),
    ]
    chunks = chunk_blocks("N1", blocks).chunks
    merged = merge_short_text_chunks(chunks)
    texts = [c.text for c in merged]
    assert texts[0] == "■ 첫째 안내 문장\n- 둘째 안내"
    assert [c.kind for c in merged] == [
        BlockKind.TEXT,
        BlockKind.TABLE,
        BlockKind.TEXT,
        BlockKind.TEXT,
        BlockKind.TEXT,
    ]
    for block in blocks:
        if block.kind is BlockKind.TEXT:
            assert any(block.text in t for t in texts)
    # 키는 유일하고, 원래 키 중 일부다 (새 키를 만들지 않는다)
    keys = [c.chunk_key for c in merged]
    assert len(set(keys)) == len(keys) and set(keys) <= {c.chunk_key for c in chunks}
