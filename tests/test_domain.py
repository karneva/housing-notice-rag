from housing_rag.domain import BlockKind, Chunk, ChunkVersion


def _chunk() -> Chunk:
    return Chunk(
        chunk_key="doc1:3.2:0",
        notice_id="N1",
        document_id="doc1",
        page=4,
        item_no="3.2",
        kind=BlockKind.TEXT,
        heading="소득 기준",
        text="...",
        content_hash="h",
    )


def test_chunk_version_open_ended_is_valid_from_start():
    cv = ChunkVersion(_chunk(), valid_from_version=2)
    assert not cv.is_valid_at(1)
    assert cv.is_valid_at(2)
    assert cv.is_valid_at(99)


def test_chunk_version_end_is_exclusive():
    cv = ChunkVersion(_chunk(), valid_from_version=1, valid_to_version=2)
    assert cv.is_valid_at(1)
    assert not cv.is_valid_at(2)
