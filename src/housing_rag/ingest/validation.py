"""게시 전 배치 검증 (계획서 3장 6단계).

검사 항목: 청크 0건 문서, 청크 수 이상치, 빈 표, 정정 대상 누락, 잘못된 쪽 범위.
이슈가 하나라도 있으면 passed=False이고, 그 배치는 게시하지 않는다
(서비스는 마지막 검증본을 계속 본다).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from statistics import median

from housing_rag.domain import BlockKind, Chunk, DocumentKind, ParsedBlock, SourceDocument


class IssueCode(StrEnum):
    ZERO_CHUNKS = "zero_chunks"
    CHUNK_COUNT_OUTLIER = "chunk_count_outlier"
    EMPTY_TABLE = "empty_table"  # 빈 표
    MISSING_CORRECTION_TARGET = "missing_correction_target"  # 정정 대상 누락
    INVALID_PAGE_RANGE = "invalid_page_range"  # end_page가 page보다 앞: 인용 쪽 범위가 틀림


@dataclass(frozen=True)
class ValidationIssue:
    code: IssueCode
    document_id: str
    message: str


@dataclass(frozen=True)
class ValidationReport:
    passed: bool
    issues: tuple[ValidationIssue, ...]

    def codes(self) -> set[IssueCode]:
        return {i.code for i in self.issues}


def page_range(page: int, end_page: int | None) -> str:
    """'3쪽' 또는 '3~4쪽' (이슈 메시지용)."""
    return f"{page}쪽" if end_page is None or end_page == page else f"{page}~{end_page}쪽"


def is_empty_table(block: ParsedBlock) -> bool:
    """표 블록인데 값이 든 칸이 하나도 없으면 빈 표."""
    if block.kind is not BlockKind.TABLE:
        return False
    if block.table is None:
        return not block.text.strip()
    return not any(cell.strip() for row in block.table.cells for cell in row)


def validate_batch(
    documents: Sequence[SourceDocument],
    chunks_by_document: Mapping[str, Sequence[Chunk]],
    blocks_by_document: Mapping[str, Sequence[ParsedBlock]],
    known_document_ids: Collection[str] = (),
    outlier_factor: float = 5.0,
    outlier_min_chunks: int = 50,
) -> ValidationReport:
    """배치 하나를 검증한다.

    청크 수 이상치 규칙(평균 대신 중앙값이라 이상치 자체에 끌려가지 않음):
      count > median * outlier_factor 이고 count > outlier_min_chunks 이면 이상치.
    정정 대상은 이미 적재된 문서(known_document_ids) 또는 같은 배치 문서여야 한다.
    blocks_by_document는 필수다: 선택 인자이면 빠뜨렸을 때 빈 표 검사가 조용히 건너뛰어진 채
    passed=True가 나와, 게시 관문이 검사하지 않고 통과한다.
    """
    issues: list[ValidationIssue] = []
    counts = {d.document_id: len(chunks_by_document.get(d.document_id, ())) for d in documents}

    for doc_id, count in counts.items():
        if count == 0:
            issues.append(ValidationIssue(IssueCode.ZERO_CHUNKS, doc_id, "청크가 0건입니다"))

    if counts:
        med = median(counts.values())
        for doc_id, count in counts.items():
            if count > med * outlier_factor and count > outlier_min_chunks:
                issues.append(
                    ValidationIssue(
                        IssueCode.CHUNK_COUNT_OUTLIER,
                        doc_id,
                        f"청크 {count}건: 배치 중앙값 {med}의 {outlier_factor}배 초과",
                    )
                )

    for doc in documents:
        for block in blocks_by_document.get(doc.document_id, ()):
            if is_empty_table(block):
                issues.append(
                    ValidationIssue(
                        IssueCode.EMPTY_TABLE,
                        doc.document_id,
                        f"빈 표: {page_range(block.page, block.end_page)} "
                        f"항목 '{block.item_no}'",
                    )
                )

    for doc in documents:
        for chunk in chunks_by_document.get(doc.document_id, ()):
            if chunk.end_page is not None and chunk.end_page < chunk.page:
                issues.append(
                    ValidationIssue(
                        IssueCode.INVALID_PAGE_RANGE,
                        doc.document_id,
                        f"청크 {chunk.chunk_key}의 끝 쪽({chunk.end_page})이 "
                        f"시작 쪽({chunk.page})보다 앞입니다",
                    )
                )

    available = set(known_document_ids) | {d.document_id for d in documents}
    for doc in documents:
        if doc.kind is not DocumentKind.CORRECTION:
            continue
        target = doc.corrects_document_id
        if target is None or target not in available:
            issues.append(
                ValidationIssue(
                    IssueCode.MISSING_CORRECTION_TARGET,
                    doc.document_id,
                    f"정정 대상 문서를 찾을 수 없습니다: {target}",
                )
            )

    return ValidationReport(passed=not issues, issues=tuple(issues))
