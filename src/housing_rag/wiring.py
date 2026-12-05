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

정정 반영본 (청약홈은 공고마다 최신 파일만 남긴다)
- 정정 대상이 없는 정정공고(kind=correction, corrects_document_id=None)가 공고의 첫 문서이면
  load_original이 공고 버전 1로 적재한다. 검증 규칙은 validation.is_first_version_reissue.
  인용은 document_kind=correction, valid_from_version=1로 나오고 화면은 '정정 반영본 문구,
  원공고 미보관'으로 표시한다.
- 그 뒤에 오는 정정공고는 corrects_document_id(정정 반영본 문서)를 적어 load_correction으로
  평소처럼 반영한다(v2, 항목 단위 부분 대체).
- 정정 반영본 뒤에 같은 공고의 원공고가 오면 적재하지 않는다. 원공고는 정정 반영본보다 옛
  내용이라 v2로 올리면 고쳐진 문구를 옛 문구로 되돌린다. LoadOutcome.reason에 이유를 남긴다.
- 대상 없는 정정공고가 이미 버전이 있는 공고에 오면 검증(MISSING_CORRECTION_TARGET) 전에
  같은 이유로 거른다: 어느 문서를 고치는지 모르면 부분 대체를 할 수 없다.

정정 안내 박스 (ingest.correction_notice)
- 1~2쪽의 정정 안내 박스를 읽어(CorrectionNote) 문서별로 correction_notes에 저장한다(배치와
  함께 게시). 박스 블록은 머리 줄 앞에서 나눠 청킹하고, 박스에서 나온 청크에
  metadata['section']을 붙인다. 검색은 변경전·섞인 내용 청크를 빼고(store.retrieval),
  카드는 변경후 문구를 '정정 안내 박스' 문구로, 저장된 박스를 '정정 이력'으로 보여 준다.
- 정정공고 문서(kind=correction)는 안내 문장이 없어도 박스 표지로 박스를 찾는다
  (analyze_correction_box(is_correction=True)). 원공고는 안내 문장으로만 찾는다.
- 박스를 청크에 표시하지 못하거나 표시 결과를 믿을 수 없으면(correction_notice.
  CorrectionMarkingError: 변경 전 표지가 있는데 인용 불가 블록이 없음, 1~2쪽 인용 가능한 블록에
  변경 전 표지 줄이 남음, 청크가 박스 조각과 맞지 않음) 그 문서는 게시하지 않는다(격리).
  표시 없이 올리면 변경전 문구가 인용 가능한 청크로 남기 때문이다. LoadOutcome.reason은
  'correction box: <문서>: [<이유 코드>] …'이다 (이유 코드는 correction_notice.PROBLEM_*).
- 박스에 정정일이 없으면 호출자가 넘긴 수집 기록의 정정일(recorded_correction_date와 그 출처,
  recorded_correction_date_from_manifest)로 채운다. 출처가 없는 날짜는 쓰지 않는다.
  LoadOutcome.correction_note에는 채운 박스가 실린다. 저장소가 정정일 출처를 저장하지 못하면
  (repository.CORRECTION_NOTE_STORES_DATE_SOURCE가 없음) 채운 날짜는 저장하지 않는다:
  출처 표시 없이 읽혀 박스의 날짜처럼 보이기 때문이다.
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
from housing_rag.ingest.correction_notice import (
    DATE_SOURCE_LABELS,
    CorrectionBox,
    CorrectionMarkingError,
    CorrectionNote,
    analyze_correction_box,
    mark_correction_chunks,
    with_source_date,
)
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

# 청킹 크기. 박스 청크 표시(mark_correction_chunks)도 같은 값으로 조각을 맞춘다.
CHUNK_MAX_CHARS = 800
CHUNK_OVERLAP_CHARS = 100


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
    correction_note: CorrectionNote | None = None  # 문서 1~2쪽의 정정 안내 박스 (없으면 None)
    reissue: bool = False  # 정정 대상 없는 정정공고를 공고 버전 1로 적재한 경우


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


def _known_notice_ids(conn: psycopg.Connection, document: SourceDocument) -> set[str]:
    """이 문서 말고 다른 문서가 하나라도 있는 공고들 (검증의 '공고의 첫 문서' 판정용)."""
    rows = conn.execute(
        "SELECT DISTINCT notice_id FROM documents WHERE document_id <> %s",
        (document.document_id,),
    ).fetchall()
    return {r[0] for r in rows}


def _document_kinds(conn: psycopg.Connection, document_ids: Sequence[str]) -> dict[str, str]:
    rows = conn.execute(
        "SELECT document_id, kind FROM documents WHERE document_id = ANY(%s)",
        (list(document_ids),),
    ).fetchall()
    return {r[0]: r[1] for r in rows}


def is_reissue(document: SourceDocument) -> bool:
    """정정 대상이 없는 정정공고 (공고의 첫 문서이면 버전 1로 적재하는 정정 반영본)."""
    return document.kind is DocumentKind.CORRECTION and document.corrects_document_id is None


def _chunk(
    document: SourceDocument,
    blocks: Sequence[ParsedBlock],
    notice_metadata: Mapping[str, str] | None,
    supply_type_names: Sequence[str],
) -> tuple[list[Chunk], CorrectionBox]:
    """정정 안내 박스를 나눠 청킹하고 박스 청크에 구역(metadata['section'])을 붙인다.

    정정공고 문서는 안내 문장이 없어도 박스 표지('■ 정정내용', '변경전·변경후' 등)로 박스를 찾는다.
    """
    box = analyze_correction_box(blocks, is_correction=document.kind is DocumentKind.CORRECTION)
    chunks = chunk_blocks(
        document.notice_id,
        box.blocks,
        max_chars=CHUNK_MAX_CHARS,
        overlap_chars=CHUNK_OVERLAP_CHARS,
        notice_metadata=notice_metadata,
        supply_type_names=supply_type_names,
    ).chunks
    marked = mark_correction_chunks(
        chunks, box, max_chars=CHUNK_MAX_CHARS, overlap_chars=CHUNK_OVERLAP_CHARS
    )
    return marked, box


def recorded_correction_date_from_manifest(
    row: Mapping[str, Any],
) -> tuple[date | None, str | None]:
    """수집 기록(manifest.jsonl 한 줄)의 정정일과 그 출처. 없거나 출처를 모르면 (None, None).

    정정본의 manifest는 correction_date(내용 > 파일명)와 base_date_source(정정일을 기준일로
    썼으면 그 출처 'content_date' | 'filename_date', 예전 줄은 'correction_date' = 파일명
    접두어)를 적는다. 기준일이 공고일·수집일에서 왔으면 정정일의 출처를 알 수 없으므로 쓰지 않는다.
    """
    if row.get("kind") != DocumentKind.CORRECTION.value or not row.get("correction_date"):
        return None, None
    source = row.get("base_date_source")
    if source not in DATE_SOURCE_LABELS:
        return None, None
    try:
        return date.fromisoformat(str(row["correction_date"])), str(source)
    except ValueError:
        return None, None


def _stored_note(note: CorrectionNote | None) -> CorrectionNote | None:
    """저장할 박스. 저장소가 정정일 출처를 저장하지 못하면 수집 기록에서 채운 날짜는 뺀다."""
    if note is None or note.correction_date is None or note.date_from_box:
        return note
    if getattr(repo, "CORRECTION_NOTE_STORES_DATE_SOURCE", False):
        return note
    return CorrectionNote(None, note.reason, note.entries)


def _with_recorded_date(
    note: CorrectionNote | None, recorded: date | None, source: str | None
) -> CorrectionNote | None:
    return None if note is None else with_source_date(note, recorded, source)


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
        known_notice_ids=_known_notice_ids(conn, document),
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
    note: CorrectionNote | None = None,
) -> tuple[repo.PublishResult, int]:
    """closed: 정정본으로 교체되어 닫을 버전, deleted: DELETE 항목이라 후속 없이 닫을 버전.

    note: 문서의 정정 안내 박스. 배치에 실어 함께 게시한다.
    """
    repo.upsert_documents(conn, [document])
    if repo.begin_batch(conn, batch_id, data_as_of=data_as_of) == "published":
        current = repo.current_serving_batch(conn)
        return repo.PublishResult(False, batch_id, current, reason="status=published"), 0
    repo.mark_notice_validating(
        conn, document.notice_id, version, batch_id=batch_id, document_id=document.document_id
    )
    stored = _stored_note(note)
    if stored is not None:
        repo.upsert_correction_note(
            conn, batch_id, document.notice_id, document.document_id, stored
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
    recorded_correction_date: date | None = None,
    recorded_correction_date_source: str | None = None,
) -> LoadOutcome:
    """공고의 첫 문서를 청킹·검증해 공고 버전 1로 게시한다.

    받는 문서: 원공고, 또는 정정 대상이 없는 정정공고(정정 반영본, 모듈 설명). 정정 반영본은
    검증이 '공고의 첫 문서'인지 확인한다(아니면 MISSING_CORRECTION_TARGET).
    공고에 이미 게시된 버전이 있으면 적재하지 않는다. 정정 반영본(v1) 뒤에 온 원공고는 옛
    내용이므로 그 이유를 reason에 적는다.
    recorded_correction_date(_source): 박스에 정정일이 없을 때 쓸 수집 기록의 정정일과 출처
    (recorded_correction_date_from_manifest). 박스를 청크에 표시하지 못하면 게시하지 않는다.
    """
    reissue = is_reissue(document)
    if document.kind is not DocumentKind.ORIGINAL and not reissue:
        raise ValueError(
            f"원공고나 정정 대상 없는 정정공고가 아닙니다: {document.document_id} "
            f"({document.kind}, 정정 대상 {document.corrects_document_id}) → load_correction"
        )
    batch_id = batch_id or compute_batch_id([(document.document_id, document.checksum)])
    history = published_chunk_versions(conn, document.notice_id)
    if history:
        already = any(v.chunk.document_id == document.document_id for v in history)
        return LoadOutcome(
            batch_id,
            latest_version(history),
            False,
            "already published" if already else _refusal_reason(conn, document, history),
            already_applied=already,
            reissue=reissue,
        )

    try:
        chunks, box = _chunk(document, blocks, notice_metadata, supply_type_names)
    except CorrectionMarkingError as exc:
        return LoadOutcome(batch_id, 1, False, f"correction box: {exc}", reissue=reissue)
    note = _with_recorded_date(box.note, recorded_correction_date, recorded_correction_date_source)
    failure = _validation_failure(conn, document, box.blocks, chunks)
    if failure:
        return LoadOutcome(batch_id, 1, False, failure, correction_note=note, reissue=reissue)
    result, written = _write_and_publish(
        conn,
        batch_id,
        document,
        1,
        initial_versions(chunks),
        (),
        embedder,
        data_as_of,
        note=note,
    )
    return LoadOutcome(
        batch_id,
        1,
        result.published,
        result.reason,
        written,
        correction_note=note,
        reissue=reissue,
    )


def _published_version_of(history: Sequence[ChunkVersion], document_id: str) -> int | None:
    """문서가 게시본에 반영된 버전 (청크를 열었거나 닫은 가장 이른 버전). 없으면 None."""
    versions = [v.valid_from_version for v in history if v.chunk.document_id == document_id]
    versions += [
        v.valid_to_version
        for v in history
        if v.closed_by_document_id == document_id and v.valid_to_version is not None
    ]
    return min(versions, default=None)


def _refusal_reason(
    conn: psycopg.Connection, document: SourceDocument, history: Sequence[ChunkVersion]
) -> str:
    """이미 버전이 있는 공고에 첫 문서용 적재(load_original)가 왔을 때 거절 이유."""
    current = latest_version(history)
    first_documents = sorted({v.chunk.document_id for v in history if v.valid_from_version == 1})
    kinds = _document_kinds(conn, first_documents)
    reissues = [d for d in first_documents if kinds.get(d) == DocumentKind.CORRECTION.value]
    if document.kind is DocumentKind.ORIGINAL and reissues:
        return (
            f"original after corrected reissue: notice {document.notice_id} v1 is the corrected "
            f"reissue {reissues[0]}; this original is older content and is not loaded as "
            f"v{current + 1}"
        )
    if is_reissue(document):
        return (
            f"reissue without correction target: notice {document.notice_id} already has "
            f"published versions (v{current}); set corrects_document_id and use load_correction"
        )
    return "notice already has published versions"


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
    correction_note: CorrectionNote | None = None,
    recorded_correction_date: date | None = None,
    recorded_correction_date_source: str | None = None,
) -> LoadOutcome:
    """정정공고 문서를 게시본 위에 항목 단위로 반영해 다음 공고 버전으로 게시한다.

    correction_note: 이 정정공고의 정정 안내 박스. 없으면 blocks의 1~2쪽에서 읽는다(바뀐
    항목 블록만 넘기는 호출자는 미리 extract_correction_note로 읽어 넘긴다).
    recorded_correction_date(_source): 박스에 정정일이 없을 때 쓸 수집 기록의 정정일과 출처.

    바뀐 항목(REPLACE/ADD)만 새 청크 버전을 열고, REPLACE/DELETE 항목의 이전 버전은
    closed_by_document_id=정정공고로 닫는다(게시할 때 반영). REPLACE는 교체 닫기, DELETE는
    삭제 닫기로 예약한다. 매핑에 없는 항목은 원공고 청크가 그대로 유효하다.
    DELETE만 있는 정정공고는 blocks가 비어 있어도 된다(새 청크 없이 닫기만 한다).
    """
    if document.kind is not DocumentKind.CORRECTION:
        raise ValueError(f"정정공고 문서가 아닙니다: {document.document_id} ({document.kind})")
    batch_id = batch_id or compute_batch_id([(document.document_id, document.checksum)])
    history = published_chunk_versions(conn, document.notice_id)
    if not history and is_reissue(document):
        return LoadOutcome(
            batch_id,
            0,
            False,
            "reissue without correction target and no published versions: "
            "load it with load_original as the notice's first version (v1)",
            reissue=True,
        )
    try:
        chunks, box = _chunk(document, blocks, notice_metadata, supply_type_names)
    except CorrectionMarkingError as exc:
        # 반영 여부는 청크 내용으로 판정하므로(apply_correction) 여기서 already_applied라 할 수
        # 없다. 이미 게시된 문서면 이유에 적어 둔다: 아무것도 쓰지 않았고 게시본은 그대로다.
        published_at = _published_version_of(history, document.document_id)
        reason = f"correction box: {exc}"
        if published_at is not None:
            reason += f" (document already published at v{published_at}; nothing written)"
        return LoadOutcome(batch_id, 0, False, reason, correction_note=correction_note)
    note = _with_recorded_date(
        correction_note if correction_note is not None else box.note,
        recorded_correction_date,
        recorded_correction_date_source,
    )
    # 매핑이 비었으면 청크 0건도 그대로 실패로 둔다 (EMPTY_CORRECTION보다 먼저 걸린다).
    delete_only = bool(mappings) and not _needs_correction_chunks(mappings)
    failure = _validation_failure(conn, document, box.blocks, chunks, allow_zero_chunks=delete_only)
    if failure:
        return LoadOutcome(batch_id, 0, False, failure, correction_note=note)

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
            correction_note=note,
        )
    if not correction.ok:
        codes = ", ".join(sorted({str(e.code) for e in correction.errors}))
        return LoadOutcome(
            batch_id,
            correction.new_version,
            False,
            f"correction: {codes}",
            correction=correction,
            correction_note=note,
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
        note=note,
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
        correction_note=note,
    )
