"""게시 전 배치 검증 (계획서 3장 6단계).

검사 항목: 청크 0건 문서, 청크 수 이상치, 빈 표, 정정 대상 누락, 잘못된 쪽 범위, 제어 문자.
이슈(issues)가 하나라도 있으면 passed=False이고, 그 배치는 게시하지 않는다
(서비스는 마지막 검증본을 계속 본다). 경고(warnings)는 게시를 막지 않는다.

빈 표 규칙 (EMPTY_TABLE)
- 값 칸이 하나도 없는 표 블록 하나하나는 경고다. 공고 PDF에는 장식 선·빈 상자가 만든 빈 표가
  흔하고(세종 15건 중 12건에 1~17개), 그 표 때문에 문서 전체를 막으면 서비스에 공고가 빠진다.
  파서는 칸이 모두 빈 표를 버리고 값 칸 없는 표를 글 블록으로 바꾸므로 보통은 남지 않는다.
- 문서의 표 블록이 EMPTY_TABLE_MIN_TABLES(3)개 이상인데 모두 비었으면 이슈(게시 막음)다.
  표 추출이 통째로 깨진 문서(칸 글자를 모두 잃음)로 본다.
- 파서는 빈 표를 버리고 값 칸 없는 표를 글 블록으로 바꾸므로, 블록만 보면 위 규칙이 걸리지
  않는다. 그래서 파싱 통계(parse_stats, parse_pdf.ParseStats)를 받으면 원래 표 수로도 본다:
  pdfplumber가 찾은 표가 EMPTY_TABLE_MIN_TABLES개 이상인데 표 블록으로 남은 것이 하나도
  없으면(모두 빈 표로 버렸거나 글 블록으로 바꿈) 이슈다. 버린 빈 표·글로 바꾼 표가 있으면 문서마다
  경고 하나로 수를 남긴다.

정정 대상 규칙 (MISSING_CORRECTION_TARGET)
- 정정공고는 정정 대상 문서(corrects_document_id)가 이미 적재된 문서이거나 같은 배치에 있어야
  한다.
- 예외 하나: 대상이 없는(None) 정정공고가 **그 공고의 첫 문서**이면 통과한다. 청약홈은 공고마다
  최신 파일만 남겨서, 지난 공고는 처음 보는 문서가 정정 반영본(정정 내용이 본문에 반영된 전체
  공고 + 1쪽 정정 안내 박스)인 경우가 많다. 이 문서는 공고 버전 1로 적재한다
  (is_first_version_reissue, wiring.load_original).
  '첫 문서'란 그 공고에 이미 알려진 문서가 없고(known_notice_ids에 없음) 같은 배치에도 그 공고의
  다른 문서가 없다는 뜻이다. 둘 중 하나라도 있으면 어느 것이 먼저인지 알 수 없거나 이미 버전이
  있으므로 그대로 MISSING_CORRECTION_TARGET이다.
- 대상을 적었는데 그 문서를 찾을 수 없으면 예외 없이 MISSING_CORRECTION_TARGET이다.

제어 문자 규칙 (CONTROL_CHARACTERS)
- 청크의 본문·제목·항목 번호·메타데이터(키와 값)에 C0 제어 문자(탭·줄바꿈 제외)가 남아 있으면
  이슈다. PostgreSQL text·jsonb는 NUL(0x00)을 받지 않아 upsert가 실패하는데, 그 실패는 임베딩을
  계산한(돈을 낸) 뒤에 난다. 적재 경로(wiring)는 이 검증을 임베딩 전에 부르므로 여기서 막는다.
- 청킹(chunking.sanitize_blocks)이 블록을 먼저 정리하므로 보통은 걸리지 않는다. 걸리면 청킹을
  거치지 않고 만든 청크이거나 정리 규칙이 빠뜨린 자리다.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from statistics import median

from housing_rag.domain import BlockKind, Chunk, DocumentKind, ParsedBlock, SourceDocument
from housing_rag.ingest.chunking import CONTROL_CHARS
from housing_rag.ingest.parse_pdf import ParseStats


class IssueCode(StrEnum):
    ZERO_CHUNKS = "zero_chunks"
    CHUNK_COUNT_OUTLIER = "chunk_count_outlier"
    EMPTY_TABLE = "empty_table"  # 빈 표
    MISSING_CORRECTION_TARGET = "missing_correction_target"  # 정정 대상 누락
    INVALID_PAGE_RANGE = "invalid_page_range"  # end_page가 page보다 앞: 인용 쪽 범위가 틀림
    CONTROL_CHARACTERS = "control_characters"  # NUL 등 C0 제어 문자: 저장소가 행을 거부한다


@dataclass(frozen=True)
class ValidationIssue:
    code: IssueCode
    document_id: str
    message: str


@dataclass(frozen=True)
class ValidationReport:
    passed: bool
    issues: tuple[ValidationIssue, ...]  # 게시를 막는다
    warnings: tuple[ValidationIssue, ...] = ()  # 기록만 한다 (게시를 막지 않는다)

    def codes(self) -> set[IssueCode]:
        """게시를 막는 이슈 코드들 (경고는 넣지 않는다)."""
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


EMPTY_TABLE_MIN_TABLES = 3  # 표가 이만큼 이상인데 모두 비었으면 표 추출이 깨진 문서로 본다


def control_char_fields(chunk: Chunk) -> list[str]:
    """제어 문자가 남은 청크 필드 이름들 (모듈 설명 '제어 문자 규칙'). 없으면 []."""
    fields = [
        name
        for name, value in (
            ("text", chunk.text),
            ("heading", chunk.heading),
            ("item_no", chunk.item_no),
        )
        if CONTROL_CHARS.search(value)
    ]
    if any(CONTROL_CHARS.search(k) or CONTROL_CHARS.search(v) for k, v in chunk.metadata.items()):
        fields.append("metadata")
    return fields


def _control_char_issues(document_id: str, chunks: Sequence[Chunk]) -> list[ValidationIssue]:
    """제어 문자가 남은 청크가 있으면 문서마다 이슈 하나 (첫 청크와 개수를 적는다)."""
    found = [(c, fields) for c in chunks if (fields := control_char_fields(c))]
    if not found:
        return []
    first, fields = found[0]
    return [
        ValidationIssue(
            IssueCode.CONTROL_CHARACTERS,
            document_id,
            f"제어 문자가 남은 청크 {len(found)}개 (예: {first.chunk_key}의 {', '.join(fields)}): "
            "PostgreSQL이 NUL을 거부하므로 임베딩 전에 막습니다",
        )
    ]


def _empty_table_findings(
    document_id: str, blocks: Sequence[ParsedBlock]
) -> tuple[list[ValidationIssue], list[ValidationIssue]]:
    """(이슈, 경고). 빈 표 하나하나는 경고, 표가 모두 빈 문서는 이슈 (모듈 설명)."""
    tables = [b for b in blocks if b.kind is BlockKind.TABLE]
    empty = [b for b in tables if is_empty_table(b)]
    warnings = [
        ValidationIssue(
            IssueCode.EMPTY_TABLE,
            document_id,
            f"빈 표: {page_range(b.page, b.end_page)} 항목 '{b.item_no}'",
        )
        for b in empty
    ]
    if len(tables) >= EMPTY_TABLE_MIN_TABLES and len(empty) == len(tables):
        issue = ValidationIssue(
            IssueCode.EMPTY_TABLE,
            document_id,
            f"표 {len(tables)}개가 모두 비었습니다: 표 추출 실패로 봅니다",
        )
        return [issue], warnings
    return [], warnings


def _parse_stats_findings(
    document_id: str, stats: ParseStats
) -> tuple[list[ValidationIssue], list[ValidationIssue]]:
    """(이슈, 경고). 원래 표 수로 본 표 추출 실패와 버리거나 바꾼 표 수 (모듈 설명)."""
    changed = stats.empty_tables_dropped + stats.tables_to_text
    if not changed:
        return [], []
    detail = (
        f"빈 표 {stats.empty_tables_dropped}개 버림, 글 블록으로 바꾼 표 {stats.tables_to_text}개"
    )
    warning = ValidationIssue(
        IssueCode.EMPTY_TABLE, document_id, f"표 {stats.tables_seen}개 중 {detail}"
    )
    if stats.tables_seen >= EMPTY_TABLE_MIN_TABLES and stats.tables_kept <= 0:
        issue = ValidationIssue(
            IssueCode.EMPTY_TABLE,
            document_id,
            f"표 {stats.tables_seen}개가 하나도 표로 남지 않았습니다({detail}): "
            "표 추출 실패로 봅니다",
        )
        return [issue], [warning]
    return [], [warning]


def is_first_version_reissue(
    document: SourceDocument,
    batch: Sequence[SourceDocument],
    known_notice_ids: Collection[str],
) -> bool:
    """정정 대상이 없는 정정공고를 공고의 첫 버전(정정 반영본)으로 받아도 되는지.

    정정공고이고, 정정 대상이 없고, 그 공고에 이미 알려진 문서가 없고(known_notice_ids는
    이 배치 밖에서 문서가 하나라도 있는 공고들), 같은 배치에도 같은 공고의 다른 문서가 없을 때만
    True.
    """
    if document.kind is not DocumentKind.CORRECTION or document.corrects_document_id is not None:
        return False
    if document.notice_id in known_notice_ids:
        return False
    return not any(
        d.notice_id == document.notice_id and d.document_id != document.document_id for d in batch
    )


def validate_batch(
    documents: Sequence[SourceDocument],
    chunks_by_document: Mapping[str, Sequence[Chunk]],
    blocks_by_document: Mapping[str, Sequence[ParsedBlock]],
    known_document_ids: Collection[str] = (),
    outlier_factor: float = 5.0,
    outlier_min_chunks: int = 50,
    *,
    known_notice_ids: Collection[str] | None = None,
    parse_stats: Mapping[str, ParseStats] | None = None,
) -> ValidationReport:
    """배치 하나를 검증한다.

    청크 수 이상치 규칙(평균 대신 중앙값이라 이상치 자체에 끌려가지 않음):
      count > median * outlier_factor 이고 count > outlier_min_chunks 이면 이상치.
    정정 대상은 이미 적재된 문서(known_document_ids) 또는 같은 배치 문서여야 한다. 대상이 없는
    정정공고는 공고의 첫 문서일 때만 통과한다(모듈 설명, is_first_version_reissue).
    known_notice_ids: 이 배치 밖에서 문서가 하나라도 알려진 공고 ID들. None(기본)이면 공고의
        첫 문서인지 알 수 없으므로 대상 없는 정정공고를 받지 않는다 (빠뜨려도 느슨해지지 않게).
    blocks_by_document는 필수다: 선택 인자이면 빠뜨렸을 때 빈 표 검사가 조용히 건너뛰어진 채
    passed=True가 나와, 게시 관문이 검사하지 않고 통과한다.
    빈 표 하나하나는 warnings에만 남고, 표가 모두 빈 문서만 이슈다(모듈 설명).
    parse_stats: 문서 ID → 파싱 통계 (ParseOutcome.stats). 주면 원래 표 수로도 빈 표 규칙을 본다.
    """
    issues: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = []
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
        blocking, warned = _empty_table_findings(
            doc.document_id, blocks_by_document.get(doc.document_id, ())
        )
        issues.extend(blocking)
        warnings.extend(warned)
        stats = (parse_stats or {}).get(doc.document_id)
        if stats is not None:
            blocking, warned = _parse_stats_findings(doc.document_id, stats)
            issues.extend(blocking)
            warnings.extend(warned)

    for doc in documents:
        issues.extend(
            _control_char_issues(doc.document_id, chunks_by_document.get(doc.document_id, ()))
        )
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
        if target is None:
            if known_notice_ids is not None and is_first_version_reissue(
                doc, documents, known_notice_ids
            ):
                continue  # 공고의 첫 문서인 정정 반영본: 버전 1로 적재한다
            why = (
                "공고의 첫 문서인지 확인할 수 없어"
                if known_notice_ids is None
                else f"공고 {doc.notice_id}에 다른 문서가 있어"
            )
            issues.append(
                ValidationIssue(
                    IssueCode.MISSING_CORRECTION_TARGET,
                    doc.document_id,
                    f"정정 대상이 없습니다: {why} 첫 버전(정정 반영본)으로 볼 수 없습니다",
                )
            )
        elif target not in available:
            issues.append(
                ValidationIssue(
                    IssueCode.MISSING_CORRECTION_TARGET,
                    doc.document_id,
                    f"정정 대상 문서를 찾을 수 없습니다: {target}",
                )
            )

    return ValidationReport(passed=not issues, issues=tuple(issues), warnings=tuple(warnings))
