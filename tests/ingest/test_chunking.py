import hashlib
import string
from dataclasses import replace

import pytest

from housing_rag.domain import META_REGION, META_SUPPLY_TYPES, BlockKind, ParsedBlock, TableData
from housing_rag.ingest.chunking import (
    TABLE_CAPTION_MAX_CHARS,
    TABLE_COLUMNS_MAX_CHARS,
    chunk_blocks,
    content_hash,
    sentence_spans,
    split_table,
    split_text,
)
from housing_rag.ingest.versioning import (
    CorrectionAction,
    CorrectionMapping,
    apply_correction,
    initial_versions,
)


def text_block(text: str, item_no: str = "1", page: int = 1, doc: str = "D1") -> ParsedBlock:
    return ParsedBlock(
        document_id=doc, page=page, kind=BlockKind.TEXT, item_no=item_no, heading="제목", text=text
    )


SUPPLY_TABLE = TableData(
    columns=("공급세대", "비고"),
    rows=("일반공급", "특별공급"),
    cells=(("100", ""), ("50", "신혼부부 포함")),
    caption="공급 규모",
)


def table_block(table: TableData | None, item_no: str = "2", text: str = "") -> ParsedBlock:
    return ParsedBlock(
        document_id="D1",
        page=3,
        kind=BlockKind.TABLE,
        item_no=item_no,
        heading="2. 공급 규모",
        text=text,
        table=table,
    )


# 10글자 문장 4개. 공백 하나로 이어 전체 43자.
S0 = "가가가가가가가가다."
S1 = "나나나나나나나나다."
S2 = "라라라라라라라라요."
S3 = "마마마마마마마마다."
FOUR = f"{S0} {S1} {S2} {S3}"


# --- 문장 분할 ---------------------------------------------------------------


def test_sentence_spans_korean_endings():
    assert sentence_spans(FOUR) == [(0, 10), (11, 21), (22, 32), (33, 43)]


def test_sentence_spans_period_newline_and_wrapped_lines():
    # '.\n'은 경계, 마침표 없는 줄바꿈(PDF 줄바꿈)은 경계가 아님
    text = "기준일 2026.\n신청할 수 있\n습니다."
    # "기준일 2026." = 9자, 줄바꿈 1자, 이어지는 두 줄 = 12자
    assert sentence_spans(text) == [(0, 9), (10, 22)]
    assert text[10:22] == "신청할 수 있\n습니다."


def test_split_text_short_text_is_single_piece():
    assert split_text("  짧은 조항입니다.  ", max_chars=800) == ["짧은 조항입니다."]
    assert split_text("   ", max_chars=800) == []


def test_split_text_with_sentence_overlap():
    # max 25: 두 문장(21자)까지 들어감. overlap 10: 직전 마지막 한 문장(10자)을 겹친다.
    assert split_text(FOUR, max_chars=25, overlap_chars=10) == [
        f"{S0} {S1}",
        f"{S1} {S2}",
        f"{S2} {S3}",
    ]


def test_split_text_overlap_smaller_than_sentence_means_no_overlap():
    assert split_text(FOUR, max_chars=25, overlap_chars=5) == [f"{S0} {S1}", f"{S2} {S3}"]


def test_split_text_every_piece_within_limit():
    long_text = " ".join([S0, S1, S2, S3] * 30)
    pieces = split_text(long_text, max_chars=55, overlap_chars=12)
    assert all(len(p) <= 55 for p in pieces)
    assert pieces[0].startswith(S0)
    assert pieces[-1].endswith(S3)


def test_single_sentence_longer_than_limit_is_hard_split_with_overlap():
    text = string.ascii_letters[:30]  # abc...zABCD, 경계 없음
    # step = 12 - 2 = 10 → [0:12], [10:22], [20:30]
    assert split_text(text, max_chars=12, overlap_chars=2) == [
        "abcdefghijkl",
        "klmnopqrstuv",
        "uvwxyzABCD",
    ]


def test_invalid_sizes():
    with pytest.raises(ValueError):
        split_text("x", max_chars=10, overlap_chars=10)
    with pytest.raises(ValueError):
        chunk_blocks("N1", [], max_chars=0)


# --- 표 -------------------------------------------------------------------

HEADER = "공급 규모\n열: 공급세대 | 비고"
ROW1 = "일반공급 | 공급세대: 100"  # 빈 칸(비고)은 생략
ROW2 = "특별공급 | 공급세대: 50 | 비고: 신혼부부 포함"


def test_table_serialized_as_column_value_pairs():
    result = chunk_blocks("N1", [table_block(SUPPLY_TABLE)])
    assert len(result.chunks) == 1
    c = result.chunks[0]
    assert c.text == f"{HEADER}\n{ROW1}\n{ROW2}"
    assert c.kind is BlockKind.TABLE
    assert c.metadata["table_rows"] == "1-2"
    assert c.metadata["table_caption"] == "공급 규모"
    assert c.chunk_key == "D1:2:0"


def test_long_table_split_by_rows_repeating_header():
    # HEADER 18자, ROW1 16자, ROW2 29자. 행 몫 = 50 - 18 - 1 = 31: 행 하나씩은 들어가고 둘은 46자.
    assert len(HEADER) == 18 and len(ROW1) == 16 and len(ROW2) == 29
    result = chunk_blocks("N1", [table_block(SUPPLY_TABLE)], max_chars=50, overlap_chars=10)
    texts = [c.text for c in result.chunks]
    assert texts == [f"{HEADER}\n{ROW1}", f"{HEADER}\n{ROW2}"]
    assert all(len(t) <= 50 for t in texts)
    assert [c.metadata["table_rows"] for c in result.chunks] == ["1-1", "2-2"]
    assert [c.chunk_key for c in result.chunks] == ["D1:2:0", "D1:2:1"]


def test_row_longer_than_row_budget_is_split_at_pairs_with_marker():
    # 행 몫 = max(40 - 18 - 1, 40 // 2) = 21. ROW2(29자)는 '열: 값' 쌍 경계에서 나뉜다.
    result = chunk_blocks("N1", [table_block(SUPPLY_TABLE)], max_chars=40, overlap_chars=10)
    bodies = [c.text.removeprefix(HEADER + "\n") for c in result.chunks]
    assert bodies == [
        ROW1,
        "특별공급 | 공급세대: 50",
        "특별공급 (이어서) | 비고: 신혼부부",
        "특별공급 (이어서) | 포함",
    ]
    assert all(c.text.startswith(HEADER + "\n") for c in result.chunks)  # 머리는 조각마다 반복
    assert all(len(b) <= 21 for b in bodies)
    assert [c.metadata["table_rows"] for c in result.chunks] == ["1-1", "2-2", "2-2", "2-2"]


def test_giant_cell_is_split_by_characters_and_keeps_row_header_label():
    # 실제 공고: 칸 하나에 쪽 하나 분량 글 (표 조각 최대 306,891자)
    giant = "가" * 5000
    table = TableData(
        columns=("내용",), rows=("신혼부부",), cells=((giant,),), row_header_label="구분"
    )
    pieces = split_table(table, caption="■ 유의사항", max_chars=800)
    header = "■ 유의사항\n열: 내용"
    assert len(pieces) > 1
    assert all(len(text) <= 800 for text, _, _ in pieces)
    assert all(text.startswith(header + "\n") for text, _, _ in pieces)
    assert {(a, b) for _, a, b in pieces} == {(1, 1)}
    assert pieces[0][0].startswith(header + "\n구분: 신혼부부 | 내용: 가가")
    continued = header + "\n구분: 신혼부부 (이어서) | 가"
    assert all(text.startswith(continued) for text, _, _ in pieces[1:])
    # 글자는 하나도 잃지 않는다
    assert sum(text.count("가") for text, _, _ in pieces) == 5000


def test_rows_around_a_giant_row_keep_their_ranges():
    table = TableData(columns=("값",), rows=("a", "b", "c"), cells=(("1",), ("x" * 300,), ("3",)))
    pieces = split_table(table, max_chars=100)
    assert [(a, b) for _, a, b in pieces] == [(1, 1)] + [(2, 2)] * (len(pieces) - 2) + [(3, 3)]
    assert all(len(text) <= 100 for text, _, _ in pieces)


def test_long_caption_and_columns_are_capped_in_chunks_only():
    caption = "표 제목 " * 100  # 500자
    columns = tuple(f"아주 긴 열 제목 {i:02d}" for i in range(40))
    table = TableData(columns=columns, rows=("행",), cells=(("1",) * 40,), caption=caption)
    block = table_block(table, text="원문 직렬화")
    chunks = chunk_blocks("N1", [block], max_chars=800).chunks
    head = chunks[0].text.splitlines()
    assert len(head[0]) == TABLE_CAPTION_MAX_CHARS and head[0].endswith("…")
    assert len(head[1]) == TABLE_COLUMNS_MAX_CHARS and head[1].endswith("…")
    assert len(chunks[0].metadata["table_caption"]) == TABLE_CAPTION_MAX_CHARS
    # 머리 452자 → 행 몫은 max(800 - 452 - 1, 400) = 400. 조각은 머리 + 400자 이하
    assert all(len(c.text) <= 452 + 1 + 400 for c in chunks)
    # 파서 직렬화(블록 text)는 자르지 않는다
    assert block.text == "원문 직렬화"


def test_table_caption_falls_back_to_heading():
    table = TableData(columns=("값",), rows=("행",), cells=(("1",),))
    expected = ("2. 공급 규모\n열: 값\n행 | 값: 1", 1, 1)
    assert split_table(table, caption="2. 공급 규모") == [expected]


def test_table_without_rows_produces_no_chunks():
    empty = TableData(columns=("a",), rows=(), cells=())
    assert chunk_blocks("N1", [table_block(empty)]).chunks == []


def test_table_block_without_structure_falls_back_to_text():
    result = chunk_blocks("N1", [table_block(None, text="구분 세대수 일반 100")])
    assert [c.text for c in result.chunks] == ["구분 세대수 일반 100"]
    assert "table_rows" not in result.chunks[0].metadata


# --- 키·해시·메타데이터·중복 ---------------------------------------------------


def test_chunk_key_hash_and_metadata():
    block = text_block("소득 기준은\n  월평균 100%  이하입니다.", item_no="3.2", page=4)
    result = chunk_blocks("N1", [block])
    c = result.chunks[0]
    assert c.chunk_key == "D1:3.2:0"
    normalized = "소득 기준은 월평균 100% 이하입니다."
    assert c.content_hash == hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    assert c.metadata == {
        "notice_id": "N1",
        "document_id": "D1",
        "page": "4",
        "item_no": "3.2",
        "block_kind": "text",
    }
    assert (c.notice_id, c.document_id, c.page, c.item_no) == ("N1", "D1", 4, "3.2")


def test_block_without_item_no_uses_page_key():
    result = chunk_blocks("N1", [text_block("머리말입니다.", item_no="", page=2)])
    assert result.chunks[0].chunk_key == "D1:p2:0"


def test_sequence_counts_per_item_across_blocks():
    blocks = [
        text_block("첫째 조항입니다.", item_no="1"),
        text_block("둘째 조항입니다.", item_no="2"),
        text_block("첫째 조항 이어서입니다.", item_no="1"),
    ]
    keys = [c.chunk_key for c in chunk_blocks("N1", blocks).chunks]
    assert keys == ["D1:1:0", "D1:2:0", "D1:1:1"]


def test_split_text_pieces_get_consecutive_seq():
    result = chunk_blocks("N1", [text_block(FOUR, item_no="5")], max_chars=25, overlap_chars=10)
    assert [c.chunk_key for c in result.chunks] == ["D1:5:0", "D1:5:1", "D1:5:2"]


def test_duplicates_within_same_item_dropped_by_normalized_hash():
    blocks = [
        text_block("※ 자세한 사항은 청약홈 참조", item_no="1"),
        text_block("※  자세한 사항은\n청약홈 참조", item_no="1"),  # 같은 항목, 공백만 다름
    ]
    result = chunk_blocks("N1", blocks)
    assert [c.chunk_key for c in result.chunks] == ["D1:1:0"]
    assert result.duplicates_dropped == 1


def test_same_text_in_different_items_is_kept():
    # 본문이 같아도 항목이 다르면 각 항목의 유일한 청크다. 지우면 항목 2가 사라져
    # 정정공고가 항목 2를 교체·삭제할 수 없게 된다.
    blocks = [
        text_block("해당 없음", item_no="1"),
        text_block("해당  없음", item_no="2"),
    ]
    result = chunk_blocks("N1", blocks)
    assert [c.chunk_key for c in result.chunks] == ["D1:1:0", "D1:2:0"]
    assert result.duplicates_dropped == 0

    corr = chunk_blocks("N1", [text_block("변경 내용", item_no="2", doc="C1")]).chunks
    replaced = apply_correction(
        initial_versions(result.chunks),
        1,
        corr,
        [CorrectionMapping("2", CorrectionAction.REPLACE)],
        correction_document_id="C1",
    )
    assert replaced.ok
    assert [v.chunk.chunk_key for v in replaced.closed] == ["D1:2:0"]


def test_same_text_in_different_documents_is_kept():
    blocks = [text_block("동일 문구입니다.", doc="D1"), text_block("동일 문구입니다.", doc="D2")]
    result = chunk_blocks("N1", blocks)
    assert [c.chunk_key for c in result.chunks] == ["D1:1:0", "D2:1:0"]
    assert result.duplicates_dropped == 0


def test_content_hash_ignores_whitespace_differences():
    assert content_hash(" a  b\nc ") == content_hash("a b c")


def test_chunking_is_deterministic():
    blocks = [
        text_block(" ".join([S0, S1, S2, S3] * 10), item_no="1"),
        table_block(SUPPLY_TABLE),
        text_block("머리말입니다.", item_no="", page=1),
    ]
    first = chunk_blocks("N1", blocks, max_chars=60, overlap_chars=15)
    second = chunk_blocks("N1", list(blocks), max_chars=60, overlap_chars=15)
    assert first == second
    keys = [c.chunk_key for c in first.chunks]
    assert len(keys) == len(set(keys))


# --- 표 모서리 칸 이름 -----------------------------------------------------------


def test_row_header_label_prefixes_row_titles():
    table = TableData(
        columns=("공급세대수",),
        rows=("신혼부부", "생애최초"),
        cells=(("10",), ("5",)),
        caption="공급 내역",
        row_header_label="구분",
    )
    result = chunk_blocks("N1", [table_block(table)])
    assert result.chunks[0].text == (
        "공급 내역\n열: 공급세대수\n구분: 신혼부부 | 공급세대수: 10\n구분: 생애최초 | 공급세대수: 5"
    )


# --- 쪽 범위 -------------------------------------------------------------------


def test_end_page_propagates_to_every_piece_of_multi_page_block():
    block = replace(text_block(FOUR, item_no="5", page=3), end_page=4)
    result = chunk_blocks("N1", [block], max_chars=25, overlap_chars=10)
    # 조각별 정확한 쪽은 알 수 없으므로 세 조각 모두 블록의 쪽 범위(3~4쪽)를 갖는다
    assert [(c.page, c.end_page) for c in result.chunks] == [(3, 4), (3, 4), (3, 4)]


def test_end_page_none_for_single_page_block_and_normalized_when_equal():
    single = chunk_blocks("N1", [text_block("한 쪽 조항입니다.", page=2)]).chunks[0]
    same = chunk_blocks("N1", [replace(text_block("같은 쪽입니다.", page=2), end_page=2)]).chunks[0]
    assert single.end_page is None
    assert same.end_page is None


def test_end_page_of_split_table():
    block = replace(table_block(SUPPLY_TABLE), end_page=4)  # 3~4쪽 표
    result = chunk_blocks("N1", [block], max_chars=50, overlap_chars=10)
    assert [(c.page, c.end_page, c.metadata["table_rows"]) for c in result.chunks] == [
        (3, 4, "1-1"),
        (3, 4, "2-2"),
    ]


# --- 공고 메타데이터와 공급 유형 ------------------------------------------------------


def test_notice_metadata_is_merged_into_every_chunk():
    blocks = [text_block("첫째 조항입니다.", item_no="1"), table_block(SUPPLY_TABLE)]
    result = chunk_blocks("N1", blocks, notice_metadata={META_REGION: "세종특별자치시"})
    assert [c.metadata[META_REGION] for c in result.chunks] == ["세종특별자치시", "세종특별자치시"]
    assert result.chunks[0].metadata == {
        "region": "세종특별자치시",
        "notice_id": "N1",
        "document_id": "D1",
        "page": "1",
        "item_no": "1",
        "block_kind": "text",
    }


def test_notice_metadata_cannot_override_chunk_keys():
    with pytest.raises(ValueError, match="page"):
        chunk_blocks("N1", [text_block("본문입니다.")], notice_metadata={"page": "9"})
    with pytest.raises(ValueError, match="supply_types"):
        chunk_blocks("N1", [], notice_metadata={META_SUPPLY_TYPES: "신혼부부"})


NAMES = ("생애최초 특별공급", "신혼부부 특별공급", "노부모부양")


def test_supply_types_in_order_of_first_appearance():
    text = "신혼부부 특별공급 및 생애최초 특별공급은 중복 불가. 신혼부부 특별공급 우선."
    chunk = chunk_blocks("N1", [text_block(text)], supply_type_names=NAMES).chunks[0]
    # 텍스트 순서: 신혼부부(0번째 글자) → 생애최초(12번째). names 순서와 다르고 중복 등장은 한 번만
    assert chunk.metadata[META_SUPPLY_TYPES] == "신혼부부 특별공급|생애최초 특별공급"


def test_supply_types_found_in_heading_and_across_line_break():
    block = ParsedBlock(
        document_id="D1",
        page=2,
        kind=BlockKind.TEXT,
        item_no="Ⅱ-2",
        heading="Ⅱ. 신청 자격 > 2. 노부모부양",
        text="2. 노부모부양\n자격 요건은 신혼부부\n특별공급과 다릅니다.",
    )
    chunk = chunk_blocks("N1", [block], supply_type_names=NAMES).chunks[0]
    assert chunk.metadata[META_SUPPLY_TYPES] == "노부모부양|신혼부부 특별공급"


def test_supply_types_key_absent_when_none_found():
    chunk = chunk_blocks("N1", [text_block("공통 유의사항입니다.")], supply_type_names=NAMES)
    assert META_SUPPLY_TYPES not in chunk.chunks[0].metadata
    no_names = chunk_blocks("N1", [text_block("신혼부부 특별공급 조항입니다.")])
    assert META_SUPPLY_TYPES not in no_names.chunks[0].metadata


def test_supply_types_same_start_follows_given_order_and_ignores_duplicates():
    names = ("신혼부부", "신혼부부 특별공급", "신혼부부", "  ")
    chunk = chunk_blocks("N1", [text_block("신혼부부 특별공급 안내")], supply_type_names=names)
    assert chunk.chunks[0].metadata[META_SUPPLY_TYPES] == "신혼부부|신혼부부 특별공급"


def test_supply_types_per_table_piece():
    table = TableData(
        columns=("공급세대수",),
        rows=("신혼부부 특별공급", "생애최초 특별공급"),
        cells=(("10",), ("5",)),
        caption="공급 내역",
        row_header_label="구분",
    )
    # 머리 줄 15자 + 행 25자 = 41자 <= 50, 두 행이면 41 + 1 + 25 = 67자 > 50 → 행마다 한 조각
    result = chunk_blocks(
        "N1", [table_block(table)], max_chars=50, overlap_chars=10, supply_type_names=NAMES
    )
    assert [c.metadata[META_SUPPLY_TYPES] for c in result.chunks] == [
        "신혼부부 특별공급",
        "생애최초 특별공급",
    ]


def test_supply_type_name_with_separator_rejected():
    with pytest.raises(ValueError, match="구분자"):
        chunk_blocks("N1", [text_block("본문")], supply_type_names=("신혼|생애",))
