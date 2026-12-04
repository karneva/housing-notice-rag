from datetime import date, datetime

import pytest

from housing_rag.domain import ChangeKind, DocumentKind, SourceDocument
from housing_rag.ingest.change_detection import classify_documents, sha256_bytes, sha256_file

# FIPS 180-2 표준 시험 벡터
SHA256_ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
SHA256_EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def doc(document_id: str, checksum: str) -> SourceDocument:
    return SourceDocument(
        notice_id="N1",
        document_id=document_id,
        kind=DocumentKind.ORIGINAL,
        source_url="https://example.invalid",
        source_name="청약홈",
        base_date=date(2026, 1, 1),
        collected_at=datetime(2026, 1, 2, 9, 0),
        checksum=checksum,
        path=f"/snap/{document_id}.pdf",
    )


def test_sha256_bytes_known_vectors():
    assert sha256_bytes(b"abc") == SHA256_ABC
    assert sha256_bytes(b"") == SHA256_EMPTY


def test_sha256_file_streams_in_small_blocks(tmp_path):
    path = tmp_path / "a.pdf"
    path.write_bytes(b"abc")
    # 1바이트씩 읽어도 한 번에 해시한 값과 같다
    assert sha256_file(path, block_size=1) == SHA256_ABC
    assert sha256_file(str(path)) == SHA256_ABC


def test_classify_new_changed_unchanged():
    known = {"d1": "aaa", "d2": "bbb", "gone": "zzz"}
    incoming = [doc("d1", "aaa"), doc("d2", "ccc"), doc("d3", "ddd")]
    assert classify_documents(incoming, known) == {
        "d1": ChangeKind.UNCHANGED,
        "d2": ChangeKind.CHANGED,
        "d3": ChangeKind.NEW,
    }


def test_classify_empty_known_everything_new():
    assert classify_documents([doc("d1", "a")], {}) == {"d1": ChangeKind.NEW}


def test_duplicate_incoming_with_same_checksum_is_collapsed():
    result = classify_documents([doc("d1", "a"), doc("d1", "a")], {"d1": "a"})
    assert result == {"d1": ChangeKind.UNCHANGED}


def test_duplicate_incoming_with_conflicting_checksum_raises():
    with pytest.raises(ValueError):
        classify_documents([doc("d1", "a"), doc("d1", "b")], {})
