"""정정공고 항목 단위 부분 대체 (계획서 3장 '정정공고 처리').

공고 버전: 1 = 원공고, 정정공고가 반영될 때마다 +1.
청크 유효 범위: valid_from_version <= v < valid_to_version (None = 현재 유효).

정정공고 하나를 반영하면 (new_version = current_version + 1)
- REPLACE / DELETE 항목: 그 항목의 열린 청크를 닫는다 (valid_to_version = new_version,
  closed_by_document_id = 정정공고 문서 ID). 닫은 버전들은 CorrectionResult.closed로도
  돌려준다 (store.repository.close_chunk_versions에 그대로 넘긴다).
- REPLACE / ADD 항목: 정정공고 청크를 새로 연다 (valid_from_version = new_version).
- 매핑에 없는 항목: 손대지 않는다 → 원공고 청크가 계속 인용된다.

검증 오류가 하나라도 있으면 아무것도 바꾸지 않는다 (부분 반영 금지).
current_version은 반드시 버전 기록의 최신 버전(latest_version)과 같아야 한다.
  DELETE만 있는 정정공고는 새 청크를 열지 않고 닫기만 하므로, 최신 버전은
  valid_from_version뿐 아니라 valid_to_version까지 봐야 알 수 있다.
같은 정정공고를 두 번 반영해도 아무것도 바꾸지 않는다 (멱등).
  - 버전 기록에 정정공고 문서 ID의 청크가 있거나, 그 문서가 닫은 버전
    (closed_by_document_id)이 있으면 반영된 것이다. DELETE만 있는 정정공고도 닫은 버전으로
    알아본다. 그래서 정정공고 문서 ID는 청크에서 추측하지 않고 인자로 받는다.
  - 반영된 내용(새 청크의 chunk_key·content_hash, 닫은 항목)이 들어온 것과 같으면
    already_applied=True로 기록을 그대로 돌려준다.
  - 문서 ID는 같은데 내용이 다르면(같은 문서 ID로 재수집된 수정본) 조용히 무시하지 않고
    CORRECTION_CONTENT_CHANGED 오류로 사람 확인을 요구한다.
  - 버전 번호는 정정공고 하나에 하나씩이므로, 반영된 버전 N에 닫힌 청크
    (valid_to_version = N)는 모두 그 정정공고가 닫은 것이다. closed_by_document_id가 없는
    예전 기록도 이 규칙으로 닫은 항목을 비교한다.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum

from housing_rag.domain import Chunk, ChunkVersion


class CorrectionAction(StrEnum):
    REPLACE = "replace"  # 항목 내용 교체
    DELETE = "delete"  # 항목 삭제
    ADD = "add"  # 새 항목 추가


@dataclass(frozen=True)
class CorrectionMapping:
    """정정공고의 '정정 사항' 표 한 줄: 어떤 항목을 어떻게 바꿨는지."""

    item_no: str
    action: CorrectionAction
    reason: str = ""


class CorrectionErrorCode(StrEnum):
    MISSING_CORRECTION_CHUNK = "missing_correction_chunk"  # 정정 대상 누락: 매핑은 있는데 청크 없음
    UNMAPPED_CORRECTION_CHUNK = "unmapped_correction_chunk"  # 매핑에 없는 항목의 정정 청크
    NO_OPEN_VERSION = "no_open_version"  # 교체·삭제할 현재 유효 청크가 없음
    ITEM_ALREADY_EXISTS = "item_already_exists"  # ADD인데 이미 유효한 항목
    DUPLICATE_MAPPING = "duplicate_mapping"  # 같은 항목에 매핑이 둘 이상
    DOCUMENT_MISMATCH = "document_mismatch"  # 정정 청크가 정정공고 문서의 것이 아님
    EMPTY_CORRECTION = "empty_correction"  # 매핑이 하나도 없음 (반영해도 흔적이 남지 않음)
    NOTICE_MISMATCH = "notice_mismatch"  # 다른 공고의 청크
    VERSION_MISMATCH = "version_mismatch"  # current_version이 버전 기록의 최신 버전과 다름
    CORRECTION_CONTENT_CHANGED = "correction_content_changed"  # 반영된 정정공고와 내용이 다름


@dataclass(frozen=True)
class CorrectionError:
    code: CorrectionErrorCode
    item_no: str
    message: str


@dataclass(frozen=True)
class CorrectionResult:
    new_version: int
    versions: list[ChunkVersion]
    replaced_items: tuple[str, ...] = ()
    deleted_items: tuple[str, ...] = ()
    added_items: tuple[str, ...] = ()
    errors: tuple[CorrectionError, ...] = ()
    already_applied: bool = False  # 같은 정정공고가 이미 반영되어 아무것도 바꾸지 않음
    # 이번에 닫은 이전 버전들 (valid_to_version=new_version, closed_by_document_id 채움).
    # store.repository.close_chunk_versions에 그대로 넘긴다. 반영하지 않았으면 빈 튜플.
    closed: tuple[ChunkVersion, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors


def initial_versions(chunks: Iterable[Chunk], version: int = 1) -> list[ChunkVersion]:
    """원공고 청크를 version부터 유효한 ChunkVersion으로 만든다."""
    return [ChunkVersion(chunk=c, valid_from_version=version) for c in chunks]


def valid_at(versions: Iterable[ChunkVersion], version: int) -> list[Chunk]:
    """공고 버전 version 시점에 유효한 청크들 (입력 순서 유지)."""
    return [v.chunk for v in versions if v.is_valid_at(version)]


def current(versions: Iterable[ChunkVersion]) -> list[Chunk]:
    """지금 유효한(닫히지 않은) 청크들."""
    return [v.chunk for v in versions if v.valid_to_version is None]


def latest_version(versions: Iterable[ChunkVersion]) -> int:
    """버전 기록이 나타내는 공고의 최신 버전. 기록이 비어 있으면 0.

    valid_to_version도 본다: DELETE만 있는 정정공고는 청크를 닫기만 해서(valid_to=N+1)
    valid_from_version의 최댓값만으로는 N+1이 보이지 않는다.
    """
    latest = 0
    for v in versions:
        latest = max(latest, v.valid_from_version)
        if v.valid_to_version is not None:
            latest = max(latest, v.valid_to_version)
    return latest


def apply_correction(
    current: Sequence[ChunkVersion],
    current_version: int,
    correction_chunks: Sequence[Chunk],
    mappings: Sequence[CorrectionMapping],
    *,
    correction_document_id: str,
) -> CorrectionResult:
    """정정공고 하나를 항목 단위로 반영한다. 입력은 바꾸지 않고 새 목록을 돌려준다.

    correction_document_id는 정정공고 PDF의 문서 ID다. DELETE만 있는 정정공고는 청크가
    없으므로 청크에서 알아낼 수 없어 따로 받는다.
    """
    versions = list(current)
    new_version = current_version + 1
    doc_id = correction_document_id

    replay = _check_already_applied(versions, doc_id, correction_chunks, mappings)
    if replay is not None:
        return replay

    errors = _validate(versions, current_version, doc_id, correction_chunks, mappings)
    if errors:
        return CorrectionResult(new_version=new_version, versions=versions, errors=tuple(errors))

    actions = {m.item_no: m.action for m in mappings}
    to_close = _closing_items(mappings)

    result: list[ChunkVersion] = []
    closed: list[ChunkVersion] = []
    for v in versions:
        if v.valid_to_version is None and v.chunk.item_no in to_close:
            done = replace(v, valid_to_version=new_version, closed_by_document_id=doc_id)
            result.append(done)
            closed.append(done)
        else:
            result.append(v)
    result.extend(ChunkVersion(chunk=c, valid_from_version=new_version) for c in correction_chunks)

    def items(action: CorrectionAction) -> tuple[str, ...]:
        return tuple(sorted(item for item, act in actions.items() if act is action))

    return CorrectionResult(
        new_version=new_version,
        versions=result,
        replaced_items=items(CorrectionAction.REPLACE),
        deleted_items=items(CorrectionAction.DELETE),
        added_items=items(CorrectionAction.ADD),
        closed=tuple(closed),
    )


def _closing_items(mappings: Sequence[CorrectionMapping]) -> set[str]:
    return {
        m.item_no
        for m in mappings
        if m.action in (CorrectionAction.REPLACE, CorrectionAction.DELETE)
    }


def _check_already_applied(
    versions: list[ChunkVersion],
    doc_id: str,
    correction_chunks: Sequence[Chunk],
    mappings: Sequence[CorrectionMapping],
) -> CorrectionResult | None:
    """이 정정공고가 이미 반영됐으면 그 결과(이미 반영됨 또는 내용 변경 오류), 아니면 None."""
    opened = [v for v in versions if v.chunk.document_id == doc_id]
    closed_by = [
        v.valid_to_version
        for v in versions
        if v.closed_by_document_id == doc_id and v.valid_to_version is not None
    ]
    if not opened and not closed_by:
        return None

    applied_version = min([v.valid_from_version for v in opened] + closed_by)
    stored_chunks = {(v.chunk.chunk_key, v.chunk.content_hash) for v in opened}
    incoming_chunks = {(c.chunk_key, c.content_hash) for c in correction_chunks}
    # 버전 하나는 정정공고 하나의 것이므로 applied_version에 닫힌 청크는 이 정정공고가 닫았다
    stored_closed = {v.chunk.item_no for v in versions if v.valid_to_version == applied_version}
    if stored_chunks == incoming_chunks and stored_closed == _closing_items(mappings):
        return CorrectionResult(
            new_version=applied_version, versions=versions, already_applied=True
        )
    # 같은 문서 ID로 내용이 바뀌어 들어왔다. 조용히 무시하면 낡은 정정 내용을 계속 인용한다.
    error = CorrectionError(
        CorrectionErrorCode.CORRECTION_CONTENT_CHANGED,
        "",
        f"버전 {applied_version}에 반영된 정정공고 {doc_id}와 청크·정정 항목이 다릅니다. "
        "새 문서 ID로 수집하거나 사람이 확인해야 합니다",
    )
    return CorrectionResult(new_version=applied_version, versions=versions, errors=(error,))


def _validate(
    versions: Sequence[ChunkVersion],
    current_version: int,
    doc_id: str,
    correction_chunks: Sequence[Chunk],
    mappings: Sequence[CorrectionMapping],
) -> list[CorrectionError]:
    errors: list[CorrectionError] = []
    E = CorrectionErrorCode

    # 낡은 버전(같은 N+1을 두 정정이 나눠 가짐)도, 앞선 버전(중간 버전이 비는 틈)도 막는다.
    latest = latest_version(versions)
    if versions and current_version != latest:
        errors.append(
            CorrectionError(
                E.VERSION_MISMATCH,
                "",
                f"current_version={current_version}가 기록된 최신 버전 {latest}과 다릅니다",
            )
        )

    if not mappings:
        errors.append(CorrectionError(E.EMPTY_CORRECTION, "", "정정 매핑이 하나도 없습니다"))

    other_docs = sorted({c.document_id for c in correction_chunks} - {doc_id})
    if other_docs:
        errors.append(
            CorrectionError(
                E.DOCUMENT_MISMATCH,
                "",
                f"정정공고 {doc_id}가 아닌 문서의 청크가 있습니다: {other_docs}",
            )
        )

    notice_ids = {v.chunk.notice_id for v in versions}
    if notice_ids:
        for notice_id in sorted({c.notice_id for c in correction_chunks} - notice_ids):
            errors.append(
                CorrectionError(E.NOTICE_MISMATCH, "", f"다른 공고의 정정 청크입니다: {notice_id}")
            )

    actions: dict[str, CorrectionAction] = {}
    for m in mappings:
        if m.item_no in actions:
            errors.append(
                CorrectionError(E.DUPLICATE_MAPPING, m.item_no, "같은 항목에 매핑이 둘 이상입니다")
            )
        actions[m.item_no] = m.action

    open_items = {v.chunk.item_no for v in versions if v.valid_to_version is None}
    chunk_items = {c.item_no for c in correction_chunks}

    for item, action in sorted(actions.items()):
        needs_chunk = action in (CorrectionAction.REPLACE, CorrectionAction.ADD)
        if needs_chunk and item not in chunk_items:
            errors.append(
                CorrectionError(
                    E.MISSING_CORRECTION_CHUNK,
                    item,
                    f"{action.value} 항목인데 정정공고에서 해당 청크를 찾지 못했습니다",
                )
            )
        needs_open = action in (CorrectionAction.REPLACE, CorrectionAction.DELETE)
        if needs_open and item not in open_items:
            # 매핑은 말단 항목 번호와 정확히 일치해야 한다. 상위 번호('Ⅱ-1')로 매핑했으면
            # 하위 항목('Ⅱ-1-가' …)을 알려 매핑 단계에서 고칠 수 있게 한다.
            children = sorted(o for o in open_items if o.startswith(f"{item}-"))
            hint = f" (하위 항목으로 매핑해야 합니다: {children})" if children else ""
            errors.append(
                CorrectionError(
                    E.NO_OPEN_VERSION,
                    item,
                    f"{action.value} 대상 항목에 현재 유효한 청크가 없습니다{hint}",
                )
            )
        if action is CorrectionAction.ADD and item in open_items:
            errors.append(
                CorrectionError(
                    E.ITEM_ALREADY_EXISTS, item, "이미 유효한 항목입니다. REPLACE로 매핑해야 합니다"
                )
            )

    for item in sorted(chunk_items):
        action = actions.get(item)
        if action is None or action is CorrectionAction.DELETE:
            errors.append(
                CorrectionError(
                    E.UNMAPPED_CORRECTION_CHUNK,
                    item,
                    "정정 매핑(교체·추가)에 없는 항목의 정정 청크입니다",
                )
            )
    return errors
