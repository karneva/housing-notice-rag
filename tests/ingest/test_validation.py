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
from housing_rag.ingest.parse_pdf import ParseStats
from housing_rag.ingest.validation import (
    EMPTY_TABLE_MIN_TABLES,
    IssueCode,
    is_empty_table,
    page_range,
    validate_batch,
)


def doc(document_id: str, kind=DocumentKind.ORIGINAL, corrects: str | None = None):
    return SourceDocument(
        notice_id="N1",
        document_id=document_id,
        kind=kind,
        source_url="https://example.invalid",
        source_name="청약홈",
        base_date=date(2026, 1, 1),
        collected_at=datetime(2026, 1, 2),
        checksum="c",
        path=f"/snap/{document_id}.pdf",
        corrects_document_id=corrects,
    )


CHUNK = Chunk(
    chunk_key="k",
    notice_id="N1",
    document_id="x",
    page=1,
    item_no="1",
    kind=BlockKind.TEXT,
    heading="",
    text="t",
    content_hash="h",
)


def n_chunks(n: int) -> list[Chunk]:
    return [CHUNK] * n


def table(cells, text: str = "x") -> ParsedBlock:
    t = None if cells is None else TableData(columns=("a", "b"), rows=("r",), cells=cells)
    return ParsedBlock("d1", 2, BlockKind.TABLE, "3", "", text, t)


# 표가 없는 배치 (빈 표 검사는 하되 대상이 없음)
NO_BLOCKS: dict[str, list[ParsedBlock]] = {}


def test_clean_batch_passes():
    report = validate_batch(
        [doc("d1"), doc("d2")], {"d1": n_chunks(3), "d2": n_chunks(4)}, NO_BLOCKS
    )
    assert report.passed
    assert report.issues == ()


def test_document_with_zero_chunks_fails():
    report = validate_batch([doc("d1"), doc("d2")], {"d1": n_chunks(3)}, NO_BLOCKS)
    assert not report.passed
    assert [(i.code, i.document_id) for i in report.issues] == [(IssueCode.ZERO_CHUNKS, "d2")]


def test_chunk_count_outlier_uses_median_and_minimum():
    docs = [doc(f"d{i}") for i in range(4)]
    # 중앙값 (10+10)/2 = 10. 60 > 10*5 이고 60 > 50 → 이상치
    report = validate_batch(
        docs,
        {"d0": n_chunks(10), "d1": n_chunks(10), "d2": n_chunks(10), "d3": n_chunks(60)},
        NO_BLOCKS,
    )
    assert [(i.code, i.document_id) for i in report.issues] == [
        (IssueCode.CHUNK_COUNT_OUTLIER, "d3")
    ]


def test_outlier_boundaries_are_strict():
    docs = [doc(f"d{i}") for i in range(4)]
    # 50은 50을 넘지 않음 → 통과
    at_min = validate_batch(
        docs,
        {"d0": n_chunks(10), "d1": n_chunks(10), "d2": n_chunks(10), "d3": n_chunks(50)},
        NO_BLOCKS,
    )
    assert at_min.passed
    # 49는 중앙값 1의 5배를 넘지만 최소 50건을 넘지 않음 → 통과 (작은 문서 배치의 오탐 방지)
    small = validate_batch(
        docs,
        {"d0": n_chunks(1), "d1": n_chunks(1), "d2": n_chunks(1), "d3": n_chunks(49)},
        NO_BLOCKS,
    )
    assert small.passed


def test_empty_table_detection():
    assert is_empty_table(table((("", " "),)))
    assert is_empty_table(table(None, text=""))
    assert not is_empty_table(table((("", "100"),)))
    text_block = ParsedBlock("d1", 1, BlockKind.TEXT, "1", "", "")
    assert not is_empty_table(text_block)


def test_decorative_empty_table_is_only_a_warning():
    # 세종 공고 12건이 장식용 빈 표 1~17개 때문에 통째로 게시되지 못하던 문제
    filled = table((("", "100"),))
    blocks = [table((("", ""),)), filled, table(None, text="")]
    report = validate_batch([doc("d1")], {"d1": n_chunks(2)}, blocks_by_document={"d1": blocks})
    assert report.passed
    assert report.codes() == set()
    assert [(w.code, w.document_id) for w in report.warnings] == [
        (IssueCode.EMPTY_TABLE, "d1"),
        (IssueCode.EMPTY_TABLE, "d1"),
    ]
    assert "2쪽" in report.warnings[0].message


def test_document_whose_tables_are_all_empty_fails():
    # 표가 3개 이상인데 하나도 값이 없으면 표 추출이 깨진 문서다: 게시를 막는다
    empty = [table((("", ""),)) for _ in range(EMPTY_TABLE_MIN_TABLES)]
    report = validate_batch([doc("d1")], {"d1": n_chunks(2)}, {"d1": empty})
    assert not report.passed
    assert report.codes() == {IssueCode.EMPTY_TABLE}
    assert [i.document_id for i in report.issues] == ["d1"]
    assert "모두 비었습니다" in report.issues[0].message
    assert len(report.warnings) == EMPTY_TABLE_MIN_TABLES
    # 하나라도 값이 있으면 경고만
    mixed = [*empty, table((("", "100"),))]
    assert validate_batch([doc("d1")], {"d1": n_chunks(2)}, {"d1": mixed}).passed
    # 표가 적으면(장식 표 2개뿐인 문서) 경고만
    assert validate_batch([doc("d1")], {"d1": n_chunks(2)}, {"d1": empty[:2]}).passed


def test_parse_stats_catch_documents_whose_tables_were_all_dropped_or_turned_to_text():
    # 파서가 빈 표를 버리고 값 없는 표를 글로 바꾸면 블록에는 빈 표가 남지 않는다: 원래 표 수로 본다
    text_only = {"d1": [ParsedBlock("d1", 1, BlockKind.TEXT, "1", "", "글")]}
    broken = ParseStats(tables_seen=4, empty_tables_dropped=3, tables_to_text=1)
    report = validate_batch([doc("d1")], {"d1": n_chunks(2)}, text_only, parse_stats={"d1": broken})
    assert not report.passed
    assert report.codes() == {IssueCode.EMPTY_TABLE}
    assert "빈 표 3개 버림" in report.issues[0].message
    assert [w.document_id for w in report.warnings] == ["d1"]  # 버리고 바꾼 수는 경고로 남는다
    # 표가 하나라도 남았으면 경고만
    some_kept = ParseStats(tables_seen=5, empty_tables_dropped=3, tables_to_text=1)
    ok = validate_batch([doc("d1")], {"d1": n_chunks(2)}, text_only, parse_stats={"d1": some_kept})
    assert ok.passed and len(ok.warnings) == 1
    # 표가 적은 문서, 버리거나 바꾼 표가 없는 문서
    few = ParseStats(tables_seen=2, empty_tables_dropped=2)
    assert validate_batch(
        [doc("d1")], {"d1": n_chunks(2)}, text_only, parse_stats={"d1": few}
    ).passed
    clean = validate_batch(
        [doc("d1")], {"d1": n_chunks(2)}, text_only, parse_stats={"d1": ParseStats(tables_seen=9)}
    )
    assert clean.passed and clean.warnings == ()


def test_correction_target_known_or_in_same_batch_passes():
    corr = doc("c1", DocumentKind.CORRECTION, corrects="orig")
    known = validate_batch([corr], {"c1": n_chunks(1)}, NO_BLOCKS, known_document_ids={"orig"})
    assert known.passed
    same_batch = validate_batch(
        [doc("orig"), corr], {"orig": n_chunks(2), "c1": n_chunks(1)}, NO_BLOCKS
    )
    assert same_batch.passed


def test_correction_with_unknown_or_missing_target_fails():
    unknown = doc("c1", DocumentKind.CORRECTION, corrects="nope")
    missing = doc("c2", DocumentKind.CORRECTION, corrects=None)
    report = validate_batch(
        [unknown, missing],
        {"c1": n_chunks(1), "c2": n_chunks(1)},
        NO_BLOCKS,
        known_document_ids={"orig"},
    )
    assert [(i.code, i.document_id) for i in report.issues] == [
        (IssueCode.MISSING_CORRECTION_TARGET, "c1"),
        (IssueCode.MISSING_CORRECTION_TARGET, "c2"),
    ]
    assert not report.passed


def test_empty_table_message_shows_page_range():
    spanning = replace(table((("", ""),)), end_page=3)  # 2~3쪽에 걸친 빈 표
    report = validate_batch([doc("d1")], {"d1": n_chunks(1)}, {"d1": [spanning]})
    assert report.warnings[0].message == "빈 표: 2~3쪽 항목 '3'"


def test_page_range_format():
    assert page_range(4, None) == "4쪽"
    assert page_range(4, 4) == "4쪽"
    assert page_range(4, 6) == "4~6쪽"


def test_chunk_end_page_before_start_page_fails():
    good = replace(CHUNK, chunk_key="ok", page=3, end_page=4)
    bad = replace(CHUNK, chunk_key="bad", page=3, end_page=2)
    assert validate_batch([doc("d1")], {"d1": [good]}, NO_BLOCKS).passed
    report = validate_batch([doc("d1")], {"d1": [good, bad]}, NO_BLOCKS)
    assert [(i.code, i.document_id) for i in report.issues] == [
        (IssueCode.INVALID_PAGE_RANGE, "d1")
    ]
    assert "bad" in report.issues[0].message
