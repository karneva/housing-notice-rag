"""청킹: 조항·표 단위로 자르고 메타데이터를 붙인다 (계획서 3장 4단계).

규칙
- 텍스트 블록(=조항 하나)은 그대로 한 청크. max_chars를 넘으면 한국어 문장 끝
  ('다.', '요.', '.\\n' 등)에서 나누고, 앞 청크의 마지막 문장들을 overlap_chars 안에서 겹친다.
- 표 블록은 행마다 '열: 값' 쌍으로 직렬화하고, 각 조각 앞에 캡션과 열 제목 줄(머리)을 반복한다.
  너무 길면 행 단위로 나누고 metadata["table_rows"]에 행 범위(1부터, 양끝 포함)를 남긴다.
  표에 왼쪽 위 모서리 칸(row_header_label, 예: '구분')이 있으면 행 제목도 '구분: 신혼부부'처럼
  쓴다.
- 표 조각 크기 상한: 머리는 캡션 TABLE_CAPTION_MAX_CHARS(150자), 열 제목 줄
  TABLE_COLUMNS_MAX_CHARS(300자)까지만 반복한다 (넘으면 '…'로 자른다. 전체 캡션은 블록 text와
  metadata에는 남지 않고, 파서가 긴 표 제목 행을 표 앞 글 블록으로 한 번 뺀다).
  행 몫(본문)은 max(max_chars - 머리 길이 - 1, max_chars // 2)자다. 그래서 조각은 머리가 짧으면
  max_chars 이하, 머리가 길어도 max_chars // 2 + 머리 상한(약 450자) 이하다.
  행 하나가 행 몫보다 길면 '열: 값' 쌍 경계에서 나누고, 이어지는 조각은 '{행 제목} (이어서)'로
  시작한다 (모서리 칸 이름 포함). 쌍 하나가 그래도 길면 글자 단위로 자른다. 이렇게 나뉜 조각의
  table_rows는 모두 그 행 하나('3-3')다. 실제 공고 표에는 한 칸에 쪽 하나 분량 글이 든 행이 있어
  (2,317개 표 조각 중 505개가 800자 초과, 최대 306,891자) 임베딩 입력 한도(8,192토큰)를 넘었다.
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

짧은 글 청크 합치기 (merge_short_text_chunks, 실험 옵션, 기본 꺼짐)
- 글 청크의 절반쯤이 200자 미만이라 행마다 붙는 고정 비용(키·메타데이터·임베딩·인덱스 항목)이
  크다. 이웃한 짧은 글 청크를 MERGE_MAX_CHARS(800자) 안에서 하나로 합치는 후처리다.
- chunk_blocks 안이 아니라 정정 안내 박스 표시(correction_notice.mark_correction_chunks) 뒤에
  부른다. 박스 표시는 조각의 내용 해시로 청크를 찾으므로 먼저 합치면 맞지 않고, 합칠 때 구역
  (metadata['section'])이 같은지도 봐야 하기 때문이다.
- 합치는 조건(모두): 둘 다 글(TEXT) 청크이고 각각 SHORT_TEXT_CHARS(200자) 미만, 목록에서 바로
  이웃, 같은 문서·공고·쪽 범위(page, end_page)·제목 경로(heading)·항목 번호(item_no), 공급 유형을
  뺀 메타데이터가 모두 같음(구역 section·쪽·블록 종류 포함), 합친 길이가 max_chars 이하. 그래서
  표 청크와는 절대 합치지 않고, 정정 박스의 변경전·변경후·섞임·안내 구역 경계나 박스 안팎을
  넘지 않는다. 항목 번호가 같아야 하는 이유: 정정공고는 항목 단위로 청크를 교체·삭제한다
  (ingest.versioning). 다른 항목을 합치면 한 항목의 정정이 다른 항목 문구까지 닫는다.
- 합친 청크: 본문 = 원래 본문들을 MERGE_SEPARATOR('\\n')로 이은 것 (원문 문구를 그대로 담아
  인용 문구가 원문에 있는 글자 그대로다), chunk_key = 첫 청크의 키, 내용 해시는 새로 계산,
  공급 유형은 처음 나온 순서의 합집합, metadata['merged_chunks'] = 합친 청크 수.
- 겹침 분할(split_text)의 다음 조각은 앞 조각 끝 문장으로 시작한다. 그런 두 조각은 합치지
  않는다(같은 문구가 두 번 들어가지 않게). 짧은 조각 둘이 이웃하는 일은 사실상 없지만 막아 둔다.

제어 문자 정리 (sanitize_text, sanitize_blocks)
- 일부 PDF는 글꼴 매핑이 깨져 띄어쓰기 자리에 NUL(0x00)이나 BEL(0x07) 같은 C0 제어 문자가
  나온다(1년치 전국 말뭉치 329건 중 4건: '단지\\x00주변으로', '•\\x07금회'). PostgreSQL text·jsonb는
  NUL을 받지 않아 적재(upsert)가 임베딩까지 계산한 뒤 DataError로 실패했다.
- 그래서 블록이 적재 경로에 들어오는 첫 자리에서 C0 제어 문자(탭·줄바꿈 제외)를 한 칸 공백으로
  바꾼다: chunk_blocks와 correction_notice.analyze_correction_box가 입력 블록에 sanitize_blocks를
  먼저 적용한다(멱등). 지우지 않고 공백으로 바꾸는 까닭은 그 문자가 원문의 띄어쓰기 자리이기
  때문이다(지우면 '단지주변으로'처럼 낱말이 붙는다). 길이가 그대로라 조각 경계도 그대로다.
- 청크 본문·제목·항목 번호·표 칸·캡션과 정정 안내 박스 문구가 모두 같은 정리된 블록에서
  나오므로 인용 문구는 저장된 본문과 글자 그대로 같다. 남은 제어 문자는 검증
  (validation.IssueCode.CONTROL_CHARACTERS)이 임베딩 전에 막는다.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from housing_rag.domain import META_SUPPLY_TYPES, BlockKind, Chunk, ParsedBlock, TableData

# 문장 경계: '다.' '요.' '음.' '함.' '임.' 뒤 공백, 마침표 뒤 줄바꿈, 빈 줄(문단).
# 마침표 없는 단순 줄바꿈은 PDF 줄바꿈일 가능성이 커서 경계로 보지 않는다.
_SENTENCE_BOUNDARY = re.compile(r"(?<=[다요음함임]\.)\s+|(?<=[.!?])\n\s*|\n\s*\n\s*")

# 청킹 크기 (적재·평가·용량 추정이 같이 쓴다). 박스 청크 표시(mark_correction_chunks)도
# 같은 값으로 조각을 맞춘다.
CHUNK_MAX_CHARS = 800
CHUNK_OVERLAP_CHARS = 100


@dataclass(frozen=True)
class ChunkingResult:
    chunks: list[Chunk]
    duplicates_dropped: int


def normalize_whitespace(text: str) -> str:
    return " ".join(text.split())


# C0 제어 문자 중 탭(\t)·줄바꿈(\n)을 뺀 것 (모듈 설명 '제어 문자 정리')
CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f]")
CONTROL_CHAR_REPLACEMENT = " "


def has_control_chars(text: str) -> bool:
    return CONTROL_CHARS.search(text) is not None


def sanitize_text(text: str) -> str:
    """C0 제어 문자(탭·줄바꿈 제외)를 한 칸 공백으로 바꾼다. 길이는 그대로다."""
    return CONTROL_CHARS.sub(CONTROL_CHAR_REPLACEMENT, text) if has_control_chars(text) else text


def _sanitize_table(table: TableData) -> TableData:
    return replace(
        table,
        columns=tuple(sanitize_text(c) for c in table.columns),
        rows=tuple(sanitize_text(r) for r in table.rows),
        cells=tuple(tuple(sanitize_text(c) for c in row) for row in table.cells),
        caption=sanitize_text(table.caption),
        row_header_label=sanitize_text(table.row_header_label),
    )


def _table_has_control_chars(table: TableData) -> bool:
    values = [table.caption, table.row_header_label, *table.columns, *table.rows]
    values.extend(c for row in table.cells for c in row)
    return any(has_control_chars(v) for v in values)


def block_has_control_chars(block: ParsedBlock) -> bool:
    return any(has_control_chars(v) for v in (block.text, block.heading, block.item_no)) or (
        block.table is not None and _table_has_control_chars(block.table)
    )


def sanitize_block(block: ParsedBlock) -> ParsedBlock:
    """블록의 글(본문·제목·항목 번호·표)에서 제어 문자를 공백으로 바꾼다. 없으면 같은 객체."""
    if not block_has_control_chars(block):
        return block
    return replace(
        block,
        item_no=sanitize_text(block.item_no),
        heading=sanitize_text(block.heading),
        text=sanitize_text(block.text),
        table=None if block.table is None else _sanitize_table(block.table),
    )


def sanitize_blocks(blocks: Sequence[ParsedBlock]) -> list[ParsedBlock]:
    """적재 경로 입구의 블록 정리 (멱등). 모듈 설명 '제어 문자 정리'."""
    return [sanitize_block(b) for b in blocks]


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


TABLE_CAPTION_MAX_CHARS = 150  # 표 조각마다 반복하는 캡션의 최대 길이
TABLE_COLUMNS_MAX_CHARS = 300  # 표 조각마다 반복하는 열 제목 줄의 최대 길이
ROW_CONTINUED = "(이어서)"  # 행 하나를 여러 조각으로 나눌 때 이어지는 조각의 표시
_ROW_MARKER_HEAD_CHARS = 40  # 이어지는 조각 앞에 다시 쓰는 행 제목의 최대 길이


def clip(text: str, limit: int) -> str:
    """limit자를 넘으면 limit자가 되도록 자르고 끝에 '…'를 붙인다."""
    return text if len(text) <= limit else text[: max(limit - 1, 0)] + "…"


def table_context_lines(table: TableData, caption: str = "", *, capped: bool = False) -> list[str]:
    """표 조각마다 반복하는 머리 줄: 캡션, 열 제목.

    capped이면 캡션·열 제목 줄을 TABLE_CAPTION_MAX_CHARS·TABLE_COLUMNS_MAX_CHARS로 자른다 (청크용).
    """
    lines: list[str] = []
    title = table.caption or caption
    if title:
        lines.append(clip(title, TABLE_CAPTION_MAX_CHARS) if capped else title)
    if table.columns:
        columns = "열: " + " | ".join(table.columns)
        lines.append(clip(columns, TABLE_COLUMNS_MAX_CHARS) if capped else columns)
    return lines


def _row_parts(table: TableData, row_index: int) -> tuple[str, list[str]]:
    """(행 제목, '열: 값' 쌍들). 빈 칸은 생략한다. 행 제목에는 모서리 칸 이름을 붙인다."""
    row_header = table.rows[row_index] if row_index < len(table.rows) else ""
    if row_header and table.row_header_label:
        row_header = f"{table.row_header_label}: {row_header}"
    cells = table.cells[row_index] if row_index < len(table.cells) else ()
    pairs = [
        f"{column}: {value}"
        for column, value in zip(table.columns, cells, strict=False)
        if value.strip()
    ]
    return row_header, pairs


def table_row_line(table: TableData, row_index: int) -> str:
    """'행제목 | 열: 값 | 열: 값'. 빈 칸은 생략한다.

    모서리 칸 이름(row_header_label)이 있으면 행 제목도 '구분: 신혼부부'처럼 쓴다.
    """
    row_header, pairs = _row_parts(table, row_index)
    return " | ".join([p for p in [row_header, *pairs] if p])


def split_row(table: TableData, row_index: int, limit: int) -> list[str]:
    """행 한 줄을 limit자 이하 조각들로 나눈다 (한도 안이면 한 조각).

    '열: 값' 쌍 경계에서 나누고, 둘째 조각부터는 '{행 제목 40자까지} (이어서) | '로 시작한다.
    쌍 하나가 한 조각에 들어가지 않으면 글자 단위로 자른다.
    """
    line = table_row_line(table, row_index)
    if len(line) <= limit:
        return [line]
    row_header, pairs = _row_parts(table, row_index)
    marker = ROW_CONTINUED
    if row_header:
        marker = f"{clip(row_header, min(_ROW_MARKER_HEAD_CHARS, limit // 3))} {ROW_CONTINUED}"
    prefix = f"{marker} | "
    room = max(limit - len(prefix), 1)  # 이어지는 조각에서 쌍 하나가 쓸 수 있는 길이
    tokens: list[str] = []
    for part in [p for p in [row_header, *pairs] if p]:
        cuts = (part[i : i + room].strip() for i in range(0, len(part), room))
        tokens.extend(c for c in cuts if c)
    pieces: list[str] = []
    current = ""
    for token in tokens:
        joined = f"{current} | {token}" if current else token
        if len(joined) <= limit:
            current = joined
            continue
        if current:
            pieces.append(current)
        current = prefix + token
    if current:
        pieces.append(current)
    return pieces


def serialize_table(table: TableData, caption: str = "") -> str:
    lines = table_context_lines(table, caption)
    lines.extend(table_row_line(table, r) for r in range(len(table.rows)))
    return "\n".join(lines)


def split_table(
    table: TableData, caption: str = "", max_chars: int = 800
) -> list[tuple[str, int, int]]:
    """행 단위로 나눈 (text, first_row, last_row). 행 번호는 1부터, 양끝 포함.

    머리(캡션·열 제목)는 잘라서(table_context_lines capped) 조각마다 반복한다. 행들은 행 몫
    (max(max_chars - 머리 - 1, max_chars // 2)자) 안에서 묶고, 행 몫보다 긴 행 하나는
    split_row로 나눈다 (그 조각들의 행 범위는 그 행 하나). 모듈 설명 '표 조각 크기 상한'.
    """
    header = "\n".join(table_context_lines(table, caption, capped=True))
    budget = max(max_chars - len(header) - 1, max_chars // 2) if header else max_chars
    pieces: list[tuple[str, int, int]] = []
    current: list[str] = []
    first = 0

    def emit(last: int) -> None:
        pieces.append((_join(header, current), first + 1, last))

    for r in range(len(table.rows)):
        parts = split_row(table, r, budget)
        if len(parts) > 1:
            if current:
                emit(r)
                current = []
            pieces.extend((_join(header, [part]), r + 1, r + 1) for part in parts)
            continue
        line = parts[0]
        if current and len("\n".join([*current, line])) > budget:
            emit(r)
            current = []
        if not current:
            first = r
        current.append(line)
    if current:
        emit(len(table.rows))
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
        caption = clip(block.table.caption or block.heading, TABLE_CAPTION_MAX_CHARS)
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
        "merged_chunks",  # merge_short_text_chunks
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
    max_chars: int = CHUNK_MAX_CHARS,
    overlap_chars: int = CHUNK_OVERLAP_CHARS,
    notice_metadata: Mapping[str, str] | None = None,
    supply_type_names: Sequence[str] = (),
) -> ChunkingResult:
    """블록들을 청크로 바꾼다. 같은 입력이면 항상 같은 chunk_key·순서가 나온다.

    notice_metadata는 모든 청크의 metadata에 합친다 (예: {META_REGION: '세종특별자치시'}).
    supply_type_names는 공고에 쓰인 공급 유형 원문명들이다. 청크 heading+text에서 찾은
    이름을 META_SUPPLY_TYPES에 '|'로 이어 넣는다. 공급 유형 표는 analytics가 갖고 있으므로
    ingest는 import하지 않고 호출하는 쪽이 넘긴다.
    블록과 notice_metadata 값의 제어 문자는 먼저 공백으로 바꾼다(모듈 설명 '제어 문자 정리').
    """
    _check_sizes(max_chars, overlap_chars)
    notice_metadata = {k: sanitize_text(v) for k, v in (notice_metadata or {}).items()}
    _check_metadata_args(notice_metadata, supply_type_names)
    blocks = sanitize_blocks(blocks)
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


# ---------------------------------------------------------------------------
# 짧은 글 청크 합치기 (모듈 설명 '짧은 글 청크 합치기')
# ---------------------------------------------------------------------------

SHORT_TEXT_CHARS = 200  # 이 길이 미만인 글 청크만 합친다
MERGE_MAX_CHARS = CHUNK_MAX_CHARS  # 합친 청크의 최대 길이
MERGE_SEPARATOR = "\n"
META_MERGED_CHUNKS = "merged_chunks"
# 겹침 분할의 이어지는 조각으로 볼 최소 겹침 길이 (앞 조각 끝 = 뒤 조각 앞)
_MIN_OVERLAP_CHARS = 10
# 서빙 적재 경로의 기본값 (꺼짐). 근거: eval/README.md '짧은 청크 합치기'.
MERGE_SHORT_TEXT_DEFAULT = False


def _merge_key(chunk: Chunk) -> tuple[object, ...]:
    """이 값이 같은 이웃 청크끼리만 합친다 (공급 유형은 합집합으로 합치므로 뺀다)."""
    metadata = tuple(sorted((k, v) for k, v in chunk.metadata.items() if k != META_SUPPLY_TYPES))
    return (
        chunk.document_id,
        chunk.notice_id,
        chunk.page,
        chunk.end_page,
        chunk.heading,
        chunk.item_no,
        metadata,
    )


def _is_short_text(chunk: Chunk, short_chars: int) -> bool:
    return chunk.kind is BlockKind.TEXT and len(chunk.text) < short_chars


def _overlaps(previous: str, following: str) -> bool:
    """following의 앞부분(_MIN_OVERLAP_CHARS자 이상)이 previous의 끝과 같은가.

    겹침 분할(split_text)의 이어지는 조각은 앞 조각의 끝 문장들로 시작한다.
    """
    longest = min(len(previous), len(following))
    return any(
        previous.endswith(following[:size])
        for size in range(longest, min(_MIN_OVERLAP_CHARS, longest) - 1, -1)
        if size > 0
    )


def _merge_run(run: Sequence[Chunk], separator: str) -> Chunk:
    if len(run) == 1:
        return run[0]
    first = run[0]
    text = separator.join(c.text for c in run)
    supply_types: list[str] = []
    for chunk in run:
        for name in (chunk.metadata.get(META_SUPPLY_TYPES) or "").split("|"):
            if name and name not in supply_types:
                supply_types.append(name)
    metadata = {k: v for k, v in first.metadata.items() if k != META_SUPPLY_TYPES}
    if supply_types:
        metadata[META_SUPPLY_TYPES] = "|".join(supply_types)
    metadata[META_MERGED_CHUNKS] = str(len(run))
    return replace(first, text=text, content_hash=content_hash(text), metadata=metadata)


def merge_short_text_chunks(
    chunks: Sequence[Chunk],
    *,
    short_chars: int = SHORT_TEXT_CHARS,
    max_chars: int = MERGE_MAX_CHARS,
    separator: str = MERGE_SEPARATOR,
) -> list[Chunk]:
    """이웃한 짧은 글 청크를 합친다 (모듈 설명의 조건). 순서는 그대로, 합친 청크는 첫 자리에.

    입력은 chunk_blocks(+ 정정 박스 표시)가 낸 문서 순서 목록이다. 결정적이다: 같은 입력이면
    같은 키·본문이 나온다. 합칠 것이 없으면 입력과 같은 목록을 돌려준다.
    """
    if short_chars <= 0 or max_chars <= 0:
        raise ValueError("short_chars·max_chars는 양수여야 합니다")
    out: list[Chunk] = []
    run: list[Chunk] = []
    run_chars = 0
    for chunk in chunks:
        if run and _is_short_text(chunk, short_chars):
            last = run[-1]
            joined = run_chars + len(separator) + len(chunk.text)
            if (
                _merge_key(chunk) == _merge_key(last)
                and joined <= max_chars
                and not _overlaps(last.text, chunk.text)
            ):
                run.append(chunk)
                run_chars = joined
                continue
        if run:
            out.append(_merge_run(run, separator))
            run, run_chars = [], 0
        if _is_short_text(chunk, short_chars):
            run, run_chars = [chunk], len(chunk.text)
        else:
            out.append(chunk)
    if run:
        out.append(_merge_run(run, separator))
    return out


def _check_sizes(max_chars: int, overlap_chars: int) -> None:
    if max_chars <= 0:
        raise ValueError("max_chars는 1 이상이어야 합니다")
    if not 0 <= overlap_chars < max_chars:
        raise ValueError("overlap_chars는 0 이상, max_chars 미만이어야 합니다")
