"""청킹: 조항·표 단위로 자르고 메타데이터를 붙인다 (계획서 3장 4단계).

규칙
- 텍스트 블록(=조항 하나)은 그대로 한 청크. max_chars를 넘으면 한국어 문장 끝
  ('다.', '요.', '.\\n' 등)에서 나누고, 앞 청크의 마지막 문장들을 overlap_chars 안에서 겹친다.
- 표 블록은 행마다 '열: 값' 쌍으로 직렬화하고, 각 조각 앞에 캡션과 열 제목 줄을 반복한다.
  너무 길면 행 단위로 나누고 metadata["table_rows"]에 행 범위(1부터, 양끝 포함)를 남긴다.
  표에 왼쪽 위 모서리 칸(row_header_label, 예: '구분')이 있으면 행 제목도 '구분: 신혼부부'처럼
  쓴다.
- chunk_key = "{document_id}:{item_no 또는 'p'+page}:{seq}" (seq는 항목별 0부터).
- 쪽 범위: 청크는 블록의 page·end_page를 그대로 물려받는다. 여러 쪽에 걸친 블록을 나눈
  조각도 마찬가지다. 블록 텍스트에는 쪽 경계가 남아 있지 않아 조각별 정확한 쪽을 알 수 없으므로,
  조각을 반드시 포함하는(더 넓을 수 있는) 블록의 쪽 범위로 인용한다.
- 메타데이터: notice_metadata(예: {META_REGION: '세종특별자치시'})를 모든 청크에 합친다.
  supply_type_names가 주어지면 청크의 heading+text에서 찾은 이름을 처음 나온 순서대로
  '|'로 이어 META_SUPPLY_TYPES에 넣는다 (하나도 없으면 키를 넣지 않는다 = 공통 조항).
- content_hash = 공백을 정규화한 text의 sha256. 같은 문서·같은 항목 안의 중복 청크는 버린다
  (겹침 분할이나 한 항목 안에 반복된 표에서 생기는 중복).
  항목이 다르면 본문이 같아도('해당 없음' 등) 지우지 않는다. 지우면 그 항목에 청크가 없어져
  정정공고의 교체·삭제 대상이 사라지고, 질문에 다른 항목의 쪽·번호로 답하게 된다.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from housing_rag.domain import META_SUPPLY_TYPES, BlockKind, Chunk, ParsedBlock, TableData

# 문장 경계: '다.' '요.' '음.' '함.' '임.' 뒤 공백, 마침표 뒤 줄바꿈, 빈 줄(문단).
# 마침표 없는 단순 줄바꿈은 PDF 줄바꿈일 가능성이 커서 경계로 보지 않는다.
_SENTENCE_BOUNDARY = re.compile(r"(?<=[다요음함임]\.)\s+|(?<=[.!?])\n\s*|\n\s*\n\s*")


@dataclass(frozen=True)
class ChunkingResult:
    chunks: list[Chunk]
    duplicates_dropped: int


def normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


def content_hash(text: str) -> str:
    return hashlib.sha256(normalize_whitespace(text).encode("utf-8")).hexdigest()


def item_key(item_no: str, page: int) -> str:
    """항목 번호가 없는 블록(머리말 등)은 페이지로 구분한다."""
    return item_no if item_no else f"p{page}"


# ---------------------------------------------------------------------------
# 텍스트 분할
# ---------------------------------------------------------------------------


def sentence_spans(text: str) -> list[tuple[int, int]]:
    """문장들의 (start, end) 구간. text[start:end]는 앞뒤 공백이 없는 문장이다."""
    spans: list[tuple[int, int]] = []
    pos = 0
    for match in [*_SENTENCE_BOUNDARY.finditer(text), None]:
        end = match.start() if match else len(text)
        segment = text[pos:end]
        stripped = segment.strip()
        if stripped:
            start = pos + (len(segment) - len(segment.lstrip()))
            spans.append((start, start + len(stripped)))
        if match:
            pos = match.end()
    return spans


def _hard_split(text: str, max_chars: int, overlap_chars: int) -> list[str]:
    """문장 하나가 max_chars보다 길 때 글자 단위로 겹치며 자른다."""
    step = max_chars - overlap_chars
    pieces: list[str] = []
    start = 0
    while True:
        pieces.append(text[start : start + max_chars])
        if start + max_chars >= len(text):
            return pieces
        start += step


def split_text(text: str, max_chars: int = 800, overlap_chars: int = 100) -> list[str]:
    """문장 경계에서 max_chars 이하로 나눈다. 다음 조각은 앞 조각의 마지막 문장들
    (합계 overlap_chars 이하)로 시작해 문맥을 잇는다."""
    _check_sizes(max_chars, overlap_chars)
    stripped = text.strip()
    if not stripped:
        return []
    if len(stripped) <= max_chars:
        return [stripped]

    spans = sentence_spans(text)
    pieces: list[str] = []
    i = 0
    while i < len(spans):
        start = spans[i][0]
        j = i
        while j + 1 < len(spans) and spans[j + 1][1] - start <= max_chars:
            j += 1
        if spans[j][1] - start > max_chars:
            # 문장 하나가 한도보다 길다 → 글자 단위 분할, 다음 문장부터 새로 시작
            pieces.extend(_hard_split(text[spans[j][0] : spans[j][1]], max_chars, overlap_chars))
            i = j + 1
            continue
        pieces.append(text[start : spans[j][1]])
        if j + 1 >= len(spans):
            break
        # 겹칠 문장 시작점 k: 뒤에서부터 overlap_chars 안에 들어오는 만큼 (최소 한 문장은 전진)
        k = j + 1
        while k - 1 > i and spans[j][1] - spans[k - 1][0] <= overlap_chars:
            k -= 1
        # 겹침 + 다음 문장이 한도를 넘으면 겹침을 줄인다
        while k <= j and spans[j + 1][1] - spans[k][0] > max_chars:
            k += 1
        i = k
    return pieces


# ---------------------------------------------------------------------------
# 표 직렬화
# ---------------------------------------------------------------------------


def table_context_lines(table: TableData, caption: str = "") -> list[str]:
    """표 조각마다 반복하는 머리 줄: 캡션, 열 제목."""
    lines: list[str] = []
    title = table.caption or caption
    if title:
        lines.append(title)
    if table.columns:
        lines.append("열: " + " | ".join(table.columns))
    return lines


def table_row_line(table: TableData, row_index: int) -> str:
    """'행제목 | 열: 값 | 열: 값'. 빈 칸은 생략한다.

    모서리 칸 이름(row_header_label)이 있으면 행 제목도 '구분: 신혼부부'처럼 쓴다.
    """
    row_header = table.rows[row_index] if row_index < len(table.rows) else ""
    if row_header and table.row_header_label:
        row_header = f"{table.row_header_label}: {row_header}"
    cells = table.cells[row_index] if row_index < len(table.cells) else ()
    pairs = [
        f"{column}: {value}"
        for column, value in zip(table.columns, cells, strict=False)
        if value.strip()
    ]
    return " | ".join([p for p in [row_header, *pairs] if p])


def serialize_table(table: TableData, caption: str = "") -> str:
    lines = table_context_lines(table, caption)
    lines.extend(table_row_line(table, r) for r in range(len(table.rows)))
    return "\n".join(lines)


def split_table(
    table: TableData, caption: str = "", max_chars: int = 800
) -> list[tuple[str, int, int]]:
    """행 단위로 나눈 (text, first_row, last_row). 행 번호는 1부터, 양끝 포함.

    행 하나는 쪼개지 않는다. 머리 줄 + 한 행이 max_chars를 넘어도 그 행만 담아 내보낸다.
    """
    header = "\n".join(table_context_lines(table, caption))
    row_lines = [table_row_line(table, r) for r in range(len(table.rows))]
    pieces: list[tuple[str, int, int]] = []
    current: list[str] = []
    first = 0

    def body_len(lines: list[str]) -> int:
        body = "\n".join(lines)
        return len(f"{header}\n{body}") if header else len(body)

    for r, line in enumerate(row_lines):
        if current and body_len([*current, line]) > max_chars:
            pieces.append((_join(header, current), first + 1, r))
            current = []
        if not current:
            first = r
        current.append(line)
    if current:
        pieces.append((_join(header, current), first + 1, len(row_lines)))
    return pieces


def _join(header: str, lines: list[str]) -> str:
    body = "\n".join(lines)
    return f"{header}\n{body}" if header else body


# ---------------------------------------------------------------------------
# 블록 → 청크
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Piece:
    block: ParsedBlock
    text: str
    extra: dict[str, str]


def _block_pieces(block: ParsedBlock, max_chars: int, overlap_chars: int) -> list[_Piece]:
    if block.kind is BlockKind.TABLE and block.table is not None:
        caption = block.table.caption or block.heading
        return [
            _Piece(block, text, {"table_rows": f"{a}-{b}", "table_caption": caption})
            for text, a, b in split_table(block.table, block.heading, max_chars)
        ]
    # 텍스트 블록, 또는 구조 정보 없이 직렬화 텍스트만 있는 표
    return [_Piece(block, t, {}) for t in split_text(block.text, max_chars, overlap_chars)]


# chunk_blocks가 직접 채우는 메타데이터 키. notice_metadata로 덮어쓸 수 없다.
RESERVED_METADATA_KEYS = frozenset(
    {
        "notice_id",
        "document_id",
        "page",
        "item_no",
        "block_kind",
        "table_rows",
        "table_caption",
        META_SUPPLY_TYPES,
    }
)


def find_supply_types(text: str, names: Sequence[str]) -> list[str]:
    """text에 나오는 공급 유형 이름들을 처음 나온 위치 순서로 돌려준다.

    공백 문자 묶음은 한 칸으로 맞춰 비교한다 (PDF 줄바꿈으로 '신혼부부'와 '특별공급'이
    두 줄로 갈려도 찾는다). 띄어쓰기 자체가 다른 표기는 맞추지 않으므로 호출하는 쪽이 별칭을 넘긴다.
    같은 위치에서 시작하면 names에 먼저 온 이름이 앞이다. 중복·빈 이름은 무시한다.
    """
    haystack = normalize_whitespace(text)
    found: list[tuple[int, int, str]] = []
    seen: set[str] = set()
    for order, name in enumerate(names):
        needle = normalize_whitespace(name)
        if not needle or needle in seen:
            continue
        seen.add(needle)
        pos = haystack.find(needle)
        if pos >= 0:
            found.append((pos, order, name))
    return [name for _, _, name in sorted(found)]


def _check_metadata_args(
    notice_metadata: Mapping[str, str], supply_type_names: Sequence[str]
) -> None:
    reserved = sorted(RESERVED_METADATA_KEYS & set(notice_metadata))
    if reserved:
        raise ValueError(f"notice_metadata에 청킹이 채우는 키가 있습니다: {reserved}")
    bad = [n for n in supply_type_names if "|" in n]
    if bad:
        raise ValueError(f"공급 유형 이름에 구분자 '|'가 들어 있습니다: {bad}")


def chunk_blocks(
    notice_id: str,
    blocks: Sequence[ParsedBlock],
    max_chars: int = 800,
    overlap_chars: int = 100,
    notice_metadata: Mapping[str, str] | None = None,
    supply_type_names: Sequence[str] = (),
) -> ChunkingResult:
    """블록들을 청크로 바꾼다. 같은 입력이면 항상 같은 chunk_key·순서가 나온다.

    notice_metadata는 모든 청크의 metadata에 합친다 (예: {META_REGION: '세종특별자치시'}).
    supply_type_names는 공고에 쓰인 공급 유형 원문명들이다. 청크 heading+text에서 찾은
    이름을 META_SUPPLY_TYPES에 '|'로 이어 넣는다. 공급 유형 표는 analytics가 갖고 있으므로
    ingest는 import하지 않고 호출하는 쪽이 넘긴다.
    """
    _check_sizes(max_chars, overlap_chars)
    notice_metadata = dict(notice_metadata or {})
    _check_metadata_args(notice_metadata, supply_type_names)
    chunks: list[Chunk] = []
    seen_hashes: dict[tuple[str, str], set[str]] = {}  # (document_id, item_key) -> 해시 집합
    next_seq: dict[tuple[str, str], int] = {}  # (document_id, item_key) -> 다음 순번
    dropped = 0

    for block in blocks:
        key = item_key(block.item_no, block.page)
        for piece in _block_pieces(block, max_chars, overlap_chars):
            digest = content_hash(piece.text)
            item_hashes = seen_hashes.setdefault((block.document_id, key), set())
            if digest in item_hashes:
                dropped += 1
                continue
            item_hashes.add(digest)

            seq = next_seq.get((block.document_id, key), 0)
            next_seq[(block.document_id, key)] = seq + 1

            metadata = {
                **notice_metadata,
                "notice_id": notice_id,
                "document_id": block.document_id,
                "page": str(block.page),
                "item_no": block.item_no,
                "block_kind": block.kind.value,
                **piece.extra,
            }
            supply_types = find_supply_types(f"{block.heading} {piece.text}", supply_type_names)
            if supply_types:
                metadata[META_SUPPLY_TYPES] = "|".join(supply_types)
            chunks.append(
                Chunk(
                    chunk_key=f"{block.document_id}:{key}:{seq}",
                    notice_id=notice_id,
                    document_id=block.document_id,
                    page=block.page,
                    item_no=block.item_no,
                    kind=block.kind,
                    heading=block.heading,
                    text=piece.text,
                    content_hash=digest,
                    metadata=metadata,
                    end_page=None if block.end_page == block.page else block.end_page,
                )
            )
    return ChunkingResult(chunks=chunks, duplicates_dropped=dropped)


def _check_sizes(max_chars: int, overlap_chars: int) -> None:
    if max_chars <= 0:
        raise ValueError("max_chars는 1 이상이어야 합니다")
    if not 0 <= overlap_chars < max_chars:
        raise ValueError("overlap_chars는 0 이상, max_chars 미만이어야 합니다")
