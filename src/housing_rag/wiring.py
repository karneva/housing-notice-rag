"""트랙 연결 글루: 적재(ingest) 결과를 저장소(store)에 게시한다.

공고 문서 하나를 적재하는 흐름 (계획서 3장)

    ParsedBlock → ingest.chunking.chunk_blocks          (META_REGION 등 메타데이터, end_page)
               → ingest.validation.validate_batch       (0건·빈 표·쪽 범위·정정 대상 누락)
               → ingest.versioning                      (원공고: initial_versions,
                                                         정정공고: apply_correction)
               → store.repository                       (begin_batch → upsert_chunk_versions
                                                         → close_chunk_versions (교체, 삭제)
                                                         → mark_batch_validated → publish_batch)

- 정정공고의 버전 기록은 DB의 **게시본**에서 읽는다(published_chunk_versions). 게시 전 배치의
  청크는 보지 않는다. 버전 기록을 메모리로 따로 들고 다니면 DB와 어긋날 수 있기 때문이다.
- 검증이나 정정 반영에 실패하면 게시하지 않는다. 배치를 시작한 뒤의 실패는 failed로 남긴다
  (서비스는 마지막 게시본을 계속 본다). 정정 반영 오류는 DB를 건드리기 전에 걸러진다.
- 같은 정정공고를 다시 적재하면 versioning이 already_applied로 알려 주고 아무것도 쓰지 않는다.
- DELETE 항목이 닫는 이전 버전은 '삭제' 닫기(close_chunk_versions kind='delete')로 예약한다.
  저장소는 교체 닫기에 후속 버전 청크를 요구하는데, 삭제는 후속 청크가 없는 것이 정상이기
  때문이다. 어느 닫기가 삭제인지는 닫힌 청크의 item_no가 CorrectionResult.deleted_items에
  드는지로 정한다. 그래서 DELETE만 있는 정정공고도 게시되어 공고 버전이 N+1이 된다.
- DELETE만 있는 정정공고는 새 청크가 0건이다. 검증의 '청크 0건' 이슈는 이때만 무시한다
  (REPLACE/ADD가 하나라도 있으면 청크가 있어야 하므로 그대로 실패한다).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

import psycopg
from psycopg.rows import dict_row

from housing_rag.domain import (
    BlockKind,
    Chunk,
    ChunkVersion,
    DocumentKind,
    Embedder,
    ParsedBlock,
    SourceDocument,
)
from housing_rag.ingest.batch import compute_batch_id
from housing_rag.ingest.chunking import chunk_blocks
from housing_rag.ingest.validation import IssueCode, validate_batch
from housing_rag.ingest.versioning import (
    CorrectionAction,
    CorrectionMapping,
    CorrectionResult,
    apply_correction,
    initial_versions,
    latest_version,
)
from housing_rag.store import repository as repo


@dataclass(frozen=True)
class LoadOutcome:
    """문서 하나를 적재·게시한 결과."""

    batch_id: str
    notice_version: int  # 이 문서가 만든(또는 이미 반영된) 공고 버전
    published: bool
    reason: str = ""  # 게시하지 않은 이유 (게시했으면 "")
    chunks_written: int = 0
    closed_chunks: int = 0  # 닫힌 이전 버전 수 (교체 + 삭제)
    correction: CorrectionResult | None = None
    already_applied: bool = False
    deleted_chunks: int = 0  # 그중 DELETE 항목으로 닫힌 수


def published_chunk_versions(conn: psycopg.Connection, notice_id: str) -> list[ChunkVersion]:
    """게시본에 든 공고 하나의 청크 버전 기록 (닫힌 버전 포함, closed_by_document_id 포함).

    ingest.versioning.apply_correction에 그대로 넘기는 입력이다.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        rows = cur.execute(
            """
            SELECT c.chunk_key, c.notice_id, c.document_id, c.page, c.end_page, c.item_no,
                   c.kind, c.heading, c.text, c.content_hash, c.metadata,
                   c.valid_from_version, c.valid_to_version, c.closed_by_document_id
              FROM chunks c
              JOIN ingest_batches b ON b.batch_id = c.batch_id
              JOIN serving_pointer sp ON sp.id = 1
             WHERE c.notice_id = %s AND b.publish_seq <= sp.publish_seq
             ORDER BY c.valid_from_version, c.chunk_key
            """,
            (notice_id,),
        ).fetchall()
    return [_row_to_version(r) for r in rows]


def _row_to_version(row: Mapping[str, Any]) -> ChunkVersion:
    metadata = row["metadata"] or {}
    chunk = Chunk(
        chunk_key=row["chunk_key"],
        notice_id=row["notice_id"],
        document_id=row["document_id"],
        page=int(row["page"]),
        item_no=row["item_no"],
        kind=BlockKind(row["kind"]),
        heading=row["heading"],
        text=row["text"],
        content_hash=row["content_hash"],
        metadata={str(k): str(v) for k, v in metadata.items()},
        end_page=None if row["end_page"] is None else int(row["end_page"]),
    )
    return ChunkVersion(
        chunk=chunk,
        valid_from_version=int(row["valid_from_version"]),
        valid_to_version=None if row["valid_to_version"] is None else int(row["valid_to_version"]),
        closed_by_document_id=row["closed_by_document_id"],
    )


def _known_document_ids(conn: psycopg.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT document_id FROM documents").fetchall()}


def _chunk(
    document: SourceDocument,
    blocks: Sequence[ParsedBlock],
    notice_metadata: Mapping[str, str] | None,
    supply_type_names: Sequence[str],
) -> list[Chunk]:
    return chunk_blocks(
        document.notice_id,
        blocks,
        notice_metadata=notice_metadata,
        supply_type_names=supply_type_names,
    ).chunks


def _validation_failure(
    conn: psycopg.Connection,
    document: SourceDocument,
    blocks: Sequence[ParsedBlock],
    chunks: Sequence[Chunk],
    *,
    allow_zero_chunks: bool = False,
) -> str | None:
    """검증 실패 이유. 통과하면 None.

    allow_zero_chunks: 청크 0건 이슈를 무시한다 (DELETE만 있는 정정공고용).
    """
    report = validate_batch(
        [document],
        {document.document_id: chunks},
        {document.document_id: blocks},
        known_document_ids=_known_document_ids(conn),
    )
    codes = report.codes()
    if allow_zero_chunks:
        codes.discard(IssueCode.ZERO_CHUNKS)
    if not codes:
        return None
    return "validation: " + ", ".join(sorted(str(c) for c in codes))


def _needs_correction_chunks(mappings: Sequence[CorrectionMapping]) -> bool:
    """정정공고에 새 청크가 있어야 하는지 (REPLACE/ADD가 하나라도 있으면 True)."""
    return any(m.action is not CorrectionAction.DELETE for m in mappings)


def _write_and_publish(
    conn: psycopg.Connection,
    batch_id: str,
    document: SourceDocument,
    version: int,
    new_versions: Sequence[ChunkVersion],
    closed: Sequence[ChunkVersion],
    embedder: Embedder,
    data_as_of: date | None,
    deleted: Sequence[ChunkVersion] = (),
) -> tuple[repo.PublishResult, int]:
    """closed: 정정본으로 교체되어 닫을 버전, deleted: DELETE 항목이라 후속 없이 닫을 버전."""
    repo.upsert_documents(conn, [document])
    if repo.begin_batch(conn, batch_id, data_as_of=data_as_of) == "published":
        current = repo.current_serving_batch(conn)
        return repo.PublishResult(False, batch_id, current, reason="status=published"), 0
    repo.mark_notice_validating(
        conn, document.notice_id, version, batch_id=batch_id, document_id=document.document_id
    )
    embeddings = embedder.embed([v.chunk.text for v in new_versions]) if new_versions else []
    upserted = repo.upsert_chunk_versions(conn, batch_id, new_versions, embeddings)
    repo.close_chunk_versions(conn, batch_id, closed, kind=repo.CLOSURE_REPLACE)
    repo.close_chunk_versions(conn, batch_id, deleted, kind=repo.CLOSURE_DELETE)
    repo.mark_batch_validated(conn, batch_id, {"chunks": upserted.written})
    result = repo.publish_batch(conn, batch_id)
    if not result.published:
        repo.mark_batch_failed(conn, batch_id, result.reason)
    return result, upserted.written


def load_original(
    conn: psycopg.Connection,
    document: SourceDocument,
    blocks: Sequence[ParsedBlock],
    embedder: Embedder,
    *,
    notice_metadata: Mapping[str, str] | None = None,
    supply_type_names: Sequence[str] = (),
    batch_id: str | None = None,
    data_as_of: date | None = None,
) -> LoadOutcome:
    """원공고 문서를 청킹·검증해 공고 버전 1로 게시한다."""
    if document.kind is not DocumentKind.ORIGINAL:
        raise ValueError(f"원공고 문서가 아닙니다: {document.document_id} ({document.kind})")
    batch_id = batch_id or compute_batch_id([(document.document_id, document.checksum)])
    history = published_chunk_versions(conn, document.notice_id)
    if history:
        already = any(v.chunk.document_id == document.document_id for v in history)
        reason = "already published" if already else "notice already has published versions"
        return LoadOutcome(
            batch_id, latest_version(history), False, reason, already_applied=already
        )

    chunks = _chunk(document, blocks, notice_metadata, supply_type_names)
    failure = _validation_failure(conn, document, blocks, chunks)
    if failure:
        return LoadOutcome(batch_id, 1, False, failure)
    result, written = _write_and_publish(
        conn, batch_id, document, 1, initial_versions(chunks), (), embedder, data_as_of
    )
    return LoadOutcome(batch_id, 1, result.published, result.reason, written)


def load_correction(
    conn: psycopg.Connection,
    document: SourceDocument,
    blocks: Sequence[ParsedBlock],
    mappings: Sequence[CorrectionMapping],
    embedder: Embedder,
    *,
    notice_metadata: Mapping[str, str] | None = None,
    supply_type_names: Sequence[str] = (),
    batch_id: str | None = None,
    data_as_of: date | None = None,
) -> LoadOutcome:
    """정정공고 문서를 게시본 위에 항목 단위로 반영해 다음 공고 버전으로 게시한다.

    바뀐 항목(REPLACE/ADD)만 새 청크 버전을 열고, REPLACE/DELETE 항목의 이전 버전은
    closed_by_document_id=정정공고로 닫는다(게시할 때 반영). REPLACE는 교체 닫기, DELETE는
    삭제 닫기로 예약한다. 매핑에 없는 항목은 원공고 청크가 그대로 유효하다.
    DELETE만 있는 정정공고는 blocks가 비어 있어도 된다(새 청크 없이 닫기만 한다).
    """
    if document.kind is not DocumentKind.CORRECTION:
        raise ValueError(f"정정공고 문서가 아닙니다: {document.document_id} ({document.kind})")
    batch_id = batch_id or compute_batch_id([(document.document_id, document.checksum)])
    chunks = _chunk(document, blocks, notice_metadata, supply_type_names)
    # 매핑이 비었으면 청크 0건도 그대로 실패로 둔다 (EMPTY_CORRECTION보다 먼저 걸린다).
    delete_only = bool(mappings) and not _needs_correction_chunks(mappings)
    failure = _validation_failure(conn, document, blocks, chunks, allow_zero_chunks=delete_only)
    if failure:
        return LoadOutcome(batch_id, 0, False, failure)

    history = published_chunk_versions(conn, document.notice_id)
    correction = apply_correction(
        history,
        latest_version(history),
        chunks,
        mappings,
        correction_document_id=document.document_id,
    )
    if correction.already_applied:
        return LoadOutcome(
            batch_id,
            correction.new_version,
            False,
            "already applied",
            correction=correction,
            already_applied=True,
        )
    if not correction.ok:
        codes = ", ".join(sorted({str(e.code) for e in correction.errors}))
        return LoadOutcome(
            batch_id, correction.new_version, False, f"correction: {codes}", correction=correction
        )

    opened = [
        v
        for v in correction.versions
        if v.valid_from_version == correction.new_version
        and v.chunk.document_id == document.document_id
    ]
    # 닫힌 청크의 항목이 DELETE 항목이면 삭제 닫기, 아니면(REPLACE) 교체 닫기
    deleted_items = set(correction.deleted_items)
    deleted = [v for v in correction.closed if v.chunk.item_no in deleted_items]
    replaced = [v for v in correction.closed if v.chunk.item_no not in deleted_items]
    result, written = _write_and_publish(
        conn,
        batch_id,
        document,
        correction.new_version,
        opened,
        replaced,
        embedder,
        data_as_of,
        deleted=deleted,
    )
    return LoadOutcome(
        batch_id,
        correction.new_version,
        result.published,
        result.reason,
        written,
        result.closed_chunks,
        correction,
        deleted_chunks=result.deleted_chunks,
    )
