"""정정공고 항목 단위 부분 대체.

시나리오: 원공고 ORIG(버전 1)에 항목 1, 2(청크 2개), 3이 있다.
"""

from dataclasses import replace

from housing_rag.domain import BlockKind, Chunk, ChunkVersion
from housing_rag.ingest.versioning import (
    CorrectionAction,
    CorrectionErrorCode,
    CorrectionMapping,
    apply_correction,
    current,
    initial_versions,
    latest_version,
    valid_at,
)

R, D, A = CorrectionAction.REPLACE, CorrectionAction.DELETE, CorrectionAction.ADD


def correct(versions, current_version, chunks, mappings, doc: str | None = None):
    """정정공고 문서 ID는 따로 주지 않으면 정정 청크의 문서 (청크가 없으면 'CORR1')."""
    if doc is None:
        doc = chunks[0].document_id if chunks else "CORR1"
    return apply_correction(versions, current_version, chunks, mappings, correction_document_id=doc)


def ch(doc: str, item: str, seq: int = 0, notice: str = "N1") -> Chunk:
    return Chunk(
        chunk_key=f"{doc}:{item}:{seq}",
        notice_id=notice,
        document_id=doc,
        page=1,
        item_no=item,
        kind=BlockKind.TEXT,
        heading=item,
        text=f"{doc} 항목 {item} 내용 {seq}",
        content_hash=f"h-{doc}-{item}-{seq}",
    )


def keys(chunks: list[Chunk]) -> list[str]:
    return [c.chunk_key for c in chunks]


def original() -> list[ChunkVersion]:
    chunks = [ch("ORIG", "1"), ch("ORIG", "2", 0), ch("ORIG", "2", 1), ch("ORIG", "3")]
    return initial_versions(chunks)


def by_key(versions: list[ChunkVersion]) -> dict[str, ChunkVersion]:
    return {v.chunk.chunk_key: v for v in versions}


ORIG_ALL = ["ORIG:1:0", "ORIG:2:0", "ORIG:2:1", "ORIG:3:0"]


# --- 기본 부분 대체 -----------------------------------------------------------


def test_initial_versions_open_from_version_1():
    versions = original()
    assert all(v.valid_from_version == 1 and v.valid_to_version is None for v in versions)
    assert keys(current(versions)) == ORIG_ALL


def test_replace_only_closes_mapped_item_and_keeps_others_open():
    result = correct(
        original(), 1, [ch("CORR1", "2")], [CorrectionMapping("2", R, "공급금액 정정")]
    )
    assert result.ok
    assert result.new_version == 2
    assert result.replaced_items == ("2",)
    # 닫은 이전 버전: 저장 계층(close_chunk_versions)에 그대로 넘길 수 있는 모양
    assert [
        (c.chunk.chunk_key, c.valid_from_version, c.valid_to_version, c.closed_by_document_id)
        for c in result.closed
    ] == [("ORIG:2:0", 1, 2, "CORR1"), ("ORIG:2:1", 1, 2, "CORR1")]
    assert all(by_key(result.versions)[c.chunk.chunk_key] == c for c in result.closed)

    v = by_key(result.versions)
    assert v["ORIG:2:0"].valid_to_version == 2
    assert v["ORIG:2:1"].valid_to_version == 2
    assert (v["CORR1:2:0"].valid_from_version, v["CORR1:2:0"].valid_to_version) == (2, None)
    # 매핑에 없는 항목은 원공고 청크가 그대로 열려 있다
    assert v["ORIG:1:0"].valid_to_version is None
    assert v["ORIG:3:0"].valid_to_version is None
    assert len(result.versions) == 5


def test_valid_from_and_valid_to_boundaries():
    result = correct(original(), 1, [ch("CORR1", "2")], [CorrectionMapping("2", R)])
    v = by_key(result.versions)
    # 닫힌 원공고 청크: 1에서는 유효, 2부터 무효 (valid_to는 배타)
    assert v["ORIG:2:0"].is_valid_at(1)
    assert not v["ORIG:2:0"].is_valid_at(2)
    # 정정 청크: 1에서는 무효, 2부터 유효 (valid_from은 포함)
    assert not v["CORR1:2:0"].is_valid_at(1)
    assert v["CORR1:2:0"].is_valid_at(2)

    assert keys(valid_at(result.versions, 1)) == ORIG_ALL
    assert keys(valid_at(result.versions, 2)) == ["ORIG:1:0", "ORIG:3:0", "CORR1:2:0"]
    assert keys(current(result.versions)) == keys(valid_at(result.versions, 2))


def test_unchanged_items_are_cited_from_original_document():
    result = correct(original(), 1, [ch("CORR1", "2")], [CorrectionMapping("2", R)])
    docs = {c.item_no: c.document_id for c in current(result.versions)}
    assert docs == {"1": "ORIG", "2": "CORR1", "3": "ORIG"}


def test_input_versions_are_not_mutated():
    before = original()
    snapshot = list(before)
    correct(before, 1, [ch("CORR1", "2")], [CorrectionMapping("2", R)])
    assert before == snapshot


# --- 연속 정정 ---------------------------------------------------------------


def test_two_successive_corrections():
    first = correct(original(), 1, [ch("CORR1", "2")], [CorrectionMapping("2", R)])
    second = correct(
        first.versions,
        first.new_version,
        [ch("CORR2", "2"), ch("CORR2", "4")],
        [CorrectionMapping("2", R), CorrectionMapping("4", A, "항목 신설")],
    )
    assert second.ok
    assert second.new_version == 3
    assert second.replaced_items == ("2",)
    assert second.added_items == ("4",)

    v = by_key(second.versions)
    # 첫 정정 때 닫힌 원공고 청크의 종료 버전은 2로 남는다 (3으로 덮어쓰지 않음)
    assert v["ORIG:2:0"].valid_to_version == 2
    # 첫 정정 청크는 버전 2에서만 유효
    assert (v["CORR1:2:0"].valid_from_version, v["CORR1:2:0"].valid_to_version) == (2, 3)
    assert (v["CORR2:2:0"].valid_from_version, v["CORR2:2:0"].valid_to_version) == (3, None)

    assert keys(valid_at(second.versions, 1)) == ORIG_ALL
    assert keys(valid_at(second.versions, 2)) == ["ORIG:1:0", "ORIG:3:0", "CORR1:2:0"]
    assert keys(valid_at(second.versions, 3)) == [
        "ORIG:1:0",
        "ORIG:3:0",
        "CORR2:2:0",
        "CORR2:4:0",
    ]
    # 누가 닫았는지: 원공고 청크는 첫 정정이, 첫 정정 청크는 둘째 정정이 닫았다
    assert v["ORIG:2:0"].closed_by_document_id == "CORR1"
    assert v["CORR1:2:0"].closed_by_document_id == "CORR2"
    assert v["CORR2:2:0"].closed_by_document_id is None
    assert [c.chunk.chunk_key for c in second.closed] == ["CORR1:2:0"]


# --- 삭제 --------------------------------------------------------------------


def test_delete_then_remaining_items_still_cited():
    result = correct(original(), 1, [], [CorrectionMapping("3", D, "항목 삭제")])
    assert result.ok
    assert result.deleted_items == ("3",)
    assert keys(current(result.versions)) == ["ORIG:1:0", "ORIG:2:0", "ORIG:2:1"]
    # 과거 버전 조회에서는 삭제 전 항목이 보인다
    assert "ORIG:3:0" in keys(valid_at(result.versions, 1))
    assert by_key(result.versions)["ORIG:3:0"].valid_to_version == 2


def test_replace_and_delete_in_one_correction():
    result = correct(
        original(),
        1,
        [ch("CORR1", "1")],
        [CorrectionMapping("1", R), CorrectionMapping("2", D)],
    )
    assert result.ok
    assert keys(current(result.versions)) == ["ORIG:3:0", "CORR1:1:0"]


def test_delete_only_correction_records_closing_document():
    result = correct(original(), 1, [], [CorrectionMapping("3", D)], doc="CORR1")
    assert [
        (c.chunk.chunk_key, c.valid_to_version, c.closed_by_document_id) for c in result.closed
    ] == [("ORIG:3:0", 2, "CORR1")]


def test_delete_only_correction_reapplied_is_already_applied():
    first = correct(original(), 1, [], [CorrectionMapping("3", D)], doc="CORR1")
    again = correct(first.versions, 2, [], [CorrectionMapping("3", D)], doc="CORR1")
    assert again.ok
    assert again.already_applied
    assert again.new_version == 2
    assert again.versions == first.versions
    assert again.closed == ()


def test_delete_only_correction_reapplied_after_newer_correction_is_already_applied():
    first = correct(original(), 1, [], [CorrectionMapping("3", D)], doc="CORR1")
    second = correct(first.versions, 2, [ch("CORR2", "2")], [CorrectionMapping("2", R)])
    assert second.new_version == 3
    replay = correct(second.versions, 3, [], [CorrectionMapping("3", D)], doc="CORR1")
    assert replay.already_applied
    assert replay.new_version == 2
    assert replay.versions == second.versions


def test_delete_only_correction_reapplied_with_different_items_is_content_changed():
    first = correct(original(), 1, [], [CorrectionMapping("3", D)], doc="CORR1")
    again = correct(first.versions, 2, [], [CorrectionMapping("1", D)], doc="CORR1")
    assert not again.already_applied
    assert [e.code for e in again.errors] == [CorrectionErrorCode.CORRECTION_CONTENT_CHANGED]
    assert again.versions == first.versions
    assert again.closed == ()


# --- 멱등성 ------------------------------------------------------------------


def test_reapplying_same_correction_is_noop():
    mappings = [CorrectionMapping("2", R)]
    first = correct(original(), 1, [ch("CORR1", "2")], mappings)
    again = correct(first.versions, first.new_version, [ch("CORR1", "2")], mappings)

    assert again.already_applied
    assert again.ok
    assert again.new_version == 2  # 이미 반영된 버전을 알려준다
    assert again.versions == first.versions
    assert len(again.versions) == 5
    assert again.closed == ()  # 저장 계층에 다시 닫을 것이 없다


def test_reapplying_with_history_lacking_closing_document_is_noop():
    # closed_by_document_id가 없던 예전 기록: 버전 2에 닫힌 항목은 버전 2의 정정공고가 닫았다
    mappings = [CorrectionMapping("2", R)]
    first = correct(original(), 1, [ch("CORR1", "2")], mappings)
    legacy = [replace(v, closed_by_document_id=None) for v in first.versions]
    again = correct(legacy, 2, [ch("CORR1", "2")], mappings)
    assert again.already_applied
    assert again.versions == legacy


def test_reapplying_replace_as_add_is_content_changed():
    first = correct(original(), 1, [ch("CORR1", "2")], [CorrectionMapping("2", R)])
    again = correct(first.versions, 2, [ch("CORR1", "2")], [CorrectionMapping("2", A)])
    assert [e.code for e in again.errors] == [CorrectionErrorCode.CORRECTION_CONTENT_CHANGED]
    assert again.versions == first.versions


def test_reapplying_older_correction_after_newer_one_is_noop():
    first = correct(original(), 1, [ch("CORR1", "2")], [CorrectionMapping("2", R)])
    second = correct(first.versions, 2, [ch("CORR2", "2")], [CorrectionMapping("2", R)])
    replay = correct(second.versions, 3, [ch("CORR1", "2")], [CorrectionMapping("2", R)])
    assert replay.already_applied
    assert replay.new_version == 2
    assert replay.versions == second.versions


# --- 검증 오류: 하나라도 있으면 아무것도 바꾸지 않는다 ----------------------------------


def assert_unchanged(result, before):
    assert result.versions == before
    assert not result.replaced_items and not result.deleted_items and not result.added_items


def test_replace_without_correction_chunk_is_missing_target():
    before = original()
    result = correct(
        before,
        1,
        [ch("CORR1", "1")],
        [
            CorrectionMapping("1", R),
            CorrectionMapping("2", R),  # 정정 청크 없음
        ],
    )
    assert [(e.code, e.item_no) for e in result.errors] == [
        (CorrectionErrorCode.MISSING_CORRECTION_CHUNK, "2")
    ]
    assert_unchanged(result, before)  # 항목 1도 반영하지 않는다


def test_add_without_correction_chunk_is_missing_target():
    result = correct(original(), 1, [], [CorrectionMapping("9", A)])
    assert [(e.code, e.item_no) for e in result.errors] == [
        (CorrectionErrorCode.MISSING_CORRECTION_CHUNK, "9")
    ]


def test_correction_chunk_not_in_mappings():
    before = original()
    result = correct(before, 1, [ch("CORR1", "2"), ch("CORR1", "3")], [CorrectionMapping("2", R)])
    assert [(e.code, e.item_no) for e in result.errors] == [
        (CorrectionErrorCode.UNMAPPED_CORRECTION_CHUNK, "3")
    ]
    assert_unchanged(result, before)


def test_correction_chunk_for_deleted_item_is_rejected():
    result = correct(original(), 1, [ch("CORR1", "3")], [CorrectionMapping("3", D)])
    assert [e.code for e in result.errors] == [CorrectionErrorCode.UNMAPPED_CORRECTION_CHUNK]


def test_replace_or_delete_item_without_open_version():
    before = original()
    result = correct(
        before, 1, [ch("CORR1", "7")], [CorrectionMapping("7", R), CorrectionMapping("8", D)]
    )
    assert sorted((e.code, e.item_no) for e in result.errors) == [
        (CorrectionErrorCode.NO_OPEN_VERSION, "7"),
        (CorrectionErrorCode.NO_OPEN_VERSION, "8"),
    ]
    assert_unchanged(result, before)


def test_replace_item_already_closed_is_no_open_version():
    first = correct(original(), 1, [], [CorrectionMapping("3", D)])
    result = correct(first.versions, 2, [ch("CORR2", "3")], [CorrectionMapping("3", R)])
    assert [e.code for e in result.errors] == [CorrectionErrorCode.NO_OPEN_VERSION]


def test_add_for_existing_item_is_rejected():
    result = correct(original(), 1, [ch("CORR1", "1")], [CorrectionMapping("1", A)])
    assert [e.code for e in result.errors] == [CorrectionErrorCode.ITEM_ALREADY_EXISTS]


def test_duplicate_mapping_rejected():
    result = correct(
        original(), 1, [ch("CORR1", "1")], [CorrectionMapping("1", R), CorrectionMapping("1", R)]
    )
    assert CorrectionErrorCode.DUPLICATE_MAPPING in [e.code for e in result.errors]


def test_chunks_from_multiple_documents_rejected():
    result = correct(
        original(),
        1,
        [ch("CORR1", "1"), ch("CORR2", "2")],
        [CorrectionMapping("1", R), CorrectionMapping("2", R)],
        doc="CORR1",
    )
    assert [e.code for e in result.errors] == [CorrectionErrorCode.DOCUMENT_MISMATCH]
    assert "['CORR2']" in result.errors[0].message


def test_chunks_not_from_correction_document_rejected():
    before = original()
    result = correct(before, 1, [ch("CORR1", "1")], [CorrectionMapping("1", R)], doc="CORR9")
    assert [e.code for e in result.errors] == [CorrectionErrorCode.DOCUMENT_MISMATCH]
    assert_unchanged(result, before)
    assert result.closed == ()


def test_empty_correction_rejected():
    # 매핑이 없으면 반영해도 기록에 흔적이 없어 다시 반영했는지 알 수 없다
    result = correct(original(), 1, [], [])
    assert [e.code for e in result.errors] == [CorrectionErrorCode.EMPTY_CORRECTION]


def test_chunks_from_other_notice_rejected():
    result = correct(original(), 1, [ch("CORR1", "1", notice="N2")], [CorrectionMapping("1", R)])
    assert [e.code for e in result.errors] == [CorrectionErrorCode.NOTICE_MISMATCH]


def test_stale_current_version_rejected():
    first = correct(original(), 1, [ch("CORR1", "2")], [CorrectionMapping("2", R)])
    # 이미 버전 2가 있는데 current_version=1로 반영하려 함
    result = correct(first.versions, 1, [ch("CORR2", "1")], [CorrectionMapping("1", R)])
    assert [e.code for e in result.errors] == [CorrectionErrorCode.VERSION_MISMATCH]
    assert result.versions == first.versions


# --- 최신 버전 계산과 낡은/앞선 current_version ------------------------------------


def test_latest_version_counts_closing_versions():
    assert latest_version([]) == 0
    assert latest_version(original()) == 1
    # DELETE만 있는 정정: 새 청크는 없고 ORIG:3:0이 2에서 닫힌다 → 최신 버전은 2
    deleted = correct(original(), 1, [], [CorrectionMapping("3", D)])
    assert max(v.valid_from_version for v in deleted.versions) == 1
    assert latest_version(deleted.versions) == 2


def test_stale_version_after_delete_only_correction_is_rejected():
    # 리뷰 재현: 삭제 전용 정정으로 버전 2가 된 뒤, current_version=1로 다른 정정을 반영하면
    # 두 정정이 모두 버전 2가 되어 이력이 뒤섞인다 → VERSION_MISMATCH로 막아야 한다.
    first = correct(original(), 1, [], [CorrectionMapping("1", D)])
    assert first.ok and first.new_version == 2
    stale = correct(first.versions, 1, [ch("CORR2", "2")], [CorrectionMapping("2", R)])
    assert [e.code for e in stale.errors] == [CorrectionErrorCode.VERSION_MISMATCH]
    assert stale.versions == first.versions

    # 올바른 current_version(2)이면 버전 3으로 반영된다
    ok = correct(first.versions, 2, [ch("CORR2", "2")], [CorrectionMapping("2", R)])
    assert ok.ok and ok.new_version == 3
    v = by_key(ok.versions)
    assert v["ORIG:1:0"].valid_to_version == 2
    assert v["ORIG:2:0"].valid_to_version == 3
    assert v["CORR2:2:0"].valid_from_version == 3


def test_current_version_ahead_of_history_is_rejected():
    # 기록의 최신은 1인데 3에서 이어 붙이면 버전 2·3이 비는 틈이 생긴다
    result = correct(original(), 3, [ch("CORR1", "2")], [CorrectionMapping("2", R)])
    assert [e.code for e in result.errors] == [CorrectionErrorCode.VERSION_MISMATCH]


# --- 같은 문서 ID, 다른 내용 ----------------------------------------------------------


def test_same_document_id_with_changed_content_is_not_silently_ignored():
    first = correct(original(), 1, [ch("CORR1", "2")], [CorrectionMapping("2", R)])
    fixed = replace(ch("CORR1", "2"), text="고친 내용", content_hash="h-new")
    again = correct(
        first.versions,
        2,
        [fixed, ch("CORR1", "3")],
        [CorrectionMapping("2", R), CorrectionMapping("3", R)],
    )
    assert not again.already_applied
    assert [e.code for e in again.errors] == [CorrectionErrorCode.CORRECTION_CONTENT_CHANGED]
    assert again.versions == first.versions


# --- 상위 번호 매핑 ------------------------------------------------------------------


def test_parent_item_mapping_reports_leaf_items():
    versions = initial_versions([ch("ORIG", "Ⅰ-1-가"), ch("ORIG", "Ⅰ-1-나"), ch("ORIG", "Ⅰ-10")])
    result = correct(versions, 1, [], [CorrectionMapping("Ⅰ-1", D)])
    assert [(e.code, e.item_no) for e in result.errors] == [
        (CorrectionErrorCode.NO_OPEN_VERSION, "Ⅰ-1")
    ]
    # 'Ⅰ-10'은 'Ⅰ-1'의 하위가 아니다
    assert "['Ⅰ-1-가', 'Ⅰ-1-나']" in result.errors[0].message
