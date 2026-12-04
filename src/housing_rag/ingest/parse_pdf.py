"""PDF 파싱: 조항·표 블록으로 나눈다 (계획서 3장 3단계).

IO(pdfplumber)는 parse_pdf에만 두고, 나머지는 문자열·리스트를 다루는 순수 함수라
PDF 없이 테스트한다.

항목 번호 체계 (얕은 것부터 순위 0~4)
    Ⅰ.  →  1.  →  가.  →  (1)  →  ①
- 줄 맨 앞에서만 찾는다.
- 같은 순위의 다음 번호(직전 번호 + 1, 상위 항목이 바뀌면 1부터)일 때만 제목으로 인정한다.
  PDF 줄바꿈으로 '다. 다음…'처럼 줄 앞에 온 문장 끝을 제목으로 오인하지 않기 위해서다.
- item_no는 상위 번호를 이은 경로다. 예: 'Ⅱ-3-나'. 정정공고 매핑의 기준 키가 된다.

쪽 범위
- 블록의 page는 시작 쪽, end_page는 내용이 이어진 마지막 쪽이다 (한 쪽이면 None).
- 표는 pdfplumber가 쪽마다 따로 뽑으므로, 다음 조건을 모두 만족하면 앞 표의 이어짐으로 보고
  한 표 블록으로 합친다: 앞 표 바로 다음 쪽이고, 앞 표와 이 표 사이에 글(제목·본문)이 없고,
  열 수가 같다. 이어진 표의 첫 행이 앞 표의 제목 행과 같으면 반복 제목으로 보고 버린다.
  쪽 머리말·쪽 번호가 표 사이에 글로 뽑히면 합치지 않는다 (실제 공고 PDF로 다시 확인할 것).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from os import PathLike
from typing import Any

from housing_rag.domain import BlockKind, ParsedBlock, TableData
from housing_rag.ingest.chunking import serialize_table

_ROMAN = "ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ"
_HANGUL = "가나다라마바사아자차카타파하"
_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"

# (순위, 정규식). group(1)은 번호 글자.
_HEADING_PATTERNS: tuple[tuple[int, re.Pattern[str]], ...] = (
    (0, re.compile(rf"^([{_ROMAN}])(?:\.|\s|$)")),
    (1, re.compile(r"^(\d{1,2})\.(?!\d)")),
    (2, re.compile(rf"^([{_HANGUL}])\.(?:\s|$)")),
    (3, re.compile(r"^\((\d{1,2})\)")),
    (4, re.compile(rf"^([{_CIRCLED}])")),
)

_TABLE_MARKER = re.compile(r"^⟦TABLE:(\d+)⟧$")
_MAX_HEADING_CHARS = 100


def table_marker(index: int) -> str:
    """페이지 텍스트 안에서 표 위치를 표시하는 줄. split_items가 이 자리에 표 블록을 넣는다."""
    return f"⟦TABLE:{index}⟧"


@dataclass(frozen=True)
class _Heading:
    rank: int
    ordinal: int
    label: str
    line: str


def _ordinal(rank: int, token: str) -> int:
    if rank == 0:
        return _ROMAN.index(token) + 1
    if rank == 2:
        return _HANGUL.index(token) + 1
    if rank == 4:
        return _CIRCLED.index(token) + 1
    return int(token)


def _label(rank: int, token: str) -> str:
    return f"({token})" if rank == 3 else token


def match_heading(line: str, last_ordinals: dict[int, int]) -> _Heading | None:
    """line이 '다음 번호'의 항목 제목이면 _Heading, 아니면 None."""
    for rank, pattern in _HEADING_PATTERNS:
        m = pattern.match(line)
        if not m:
            continue
        ordinal = _ordinal(rank, m.group(1))
        if ordinal != last_ordinals.get(rank, 0) + 1:
            return None
        return _Heading(rank, ordinal, _label(rank, m.group(1)), line[:_MAX_HEADING_CHARS])
    return None


@dataclass(frozen=True)
class _OpenTable:
    """마지막으로 넣은 표 블록. 다음 쪽 맨 앞의 표가 이 표의 이어짐인지 판단할 때 쓴다."""

    rows: list[list[str | None]]
    page: int
    end_page: int


@dataclass
class _Splitter:
    document_id: str
    tables: Sequence[Sequence[Sequence[str | None]]]
    blocks: list[ParsedBlock] = field(default_factory=list)
    stack: list[_Heading] = field(default_factory=list)
    last_ordinals: dict[int, int] = field(default_factory=dict)
    lines: list[str] = field(default_factory=list)
    page: int = 1  # 지금 모으는 텍스트 블록의 시작 쪽
    last_page: int = 1  # 지금 모으는 텍스트 블록에 글이 있는 마지막 쪽
    has_body: bool = False
    open_table: _OpenTable | None = None  # blocks[-1]이 표이고 그 뒤로 글이 없을 때만 있음

    @property
    def item_no(self) -> str:
        return "-".join(h.label for h in self.stack)

    @property
    def heading(self) -> str:
        return " > ".join(h.line for h in self.stack)

    def flush(self, keep_heading_only: bool) -> None:
        text = "\n".join(self.lines).strip()
        if text and (self.has_body or keep_heading_only):
            self.blocks.append(
                ParsedBlock(
                    document_id=self.document_id,
                    page=self.page,
                    kind=BlockKind.TEXT,
                    item_no=self.item_no,
                    heading=self.heading,
                    text=text,
                    end_page=self.last_page if self.last_page != self.page else None,
                )
            )
        self.lines = []
        self.has_body = False

    def on_heading(self, h: _Heading, page: int) -> None:
        # 바로 아래 하위 제목이 오면 제목만 있는 상위 블록은 버린다 (제목은 하위 heading에 남는다)
        is_child = bool(self.stack) and h.rank > self.stack[-1].rank
        self.flush(keep_heading_only=not is_child)
        self.last_ordinals = {r: o for r, o in self.last_ordinals.items() if r < h.rank}
        self.last_ordinals[h.rank] = h.ordinal
        self.stack = [s for s in self.stack if s.rank < h.rank] + [h]
        self.lines = [h.line]
        self.page = self.last_page = page
        self.open_table = None

    def _table_block(
        self, rows: Sequence[Sequence[str | None]], page: int, end_page: int | None
    ) -> ParsedBlock:
        caption = self.stack[-1].line if self.stack else ""
        block = table_from_rows(rows, page, self.document_id, self.item_no, caption, end_page)
        return replace(block, heading=self.heading)

    def on_table(self, index: int, page: int) -> None:
        rows = [list(r) for r in self.tables[index]] if index < len(self.tables) else []
        prev = self.open_table
        if (
            prev is not None
            and not self.lines  # 앞 표 뒤로 글이 없었다
            and page == prev.end_page + 1
            and is_table_continuation(prev.rows, rows)
        ):
            merged = prev.rows + drop_repeated_header(prev.rows, rows)
            self.blocks[-1] = self._table_block(merged, prev.page, page)
            self.open_table = _OpenTable(merged, prev.page, page)
            return

        self.flush(keep_heading_only=False)
        block = self._table_block(rows, page, None)
        self.blocks.append(block)
        self.open_table = _OpenTable(rows, page, page) if block.kind is BlockKind.TABLE else None

    def on_line(self, line: str, page: int) -> None:
        if not self.lines:
            self.page = page
        self.lines.append(line)
        self.last_page = page
        self.has_body = True
        self.open_table = None


def split_items(
    page_texts: Sequence[str],
    document_id: str = "",
    tables: Sequence[Sequence[Sequence[str | None]]] = (),
) -> list[ParsedBlock]:
    """페이지별 텍스트를 항목 블록으로 나눈다. page는 블록이 시작한 페이지(1부터).

    page_texts 안의 table_marker(i) 줄은 tables[i]를 표 블록으로 바꿔 그 자리에 넣는다.
    """
    s = _Splitter(document_id=document_id, tables=tables)
    for page_no, page_text in enumerate(page_texts, start=1):
        for raw in page_text.splitlines():
            line = raw.strip()
            if not line:
                if s.lines:
                    s.lines.append("")  # 빈 줄은 문단 경계로 남긴다
                continue
            marker = _TABLE_MARKER.match(line)
            if marker:
                s.on_table(int(marker.group(1)), page_no)
                continue
            heading = match_heading(line, s.last_ordinals)
            if heading:
                s.on_heading(heading, page_no)
            else:
                s.on_line(line, page_no)
    s.flush(keep_heading_only=True)
    return s.blocks


# ---------------------------------------------------------------------------
# 표
# ---------------------------------------------------------------------------


def _clean_cell(value: str | None) -> str | None:
    return None if value is None else " ".join(str(value).split())


def _clean_rows(rows: Sequence[Sequence[str | None]]) -> list[list[str | None]]:
    """칸 공백 정리, 전부 빈 행 제거, 짧은 행은 None으로 채워 너비를 맞춘다."""
    cleaned = [[_clean_cell(c) for c in row] for row in rows]
    cleaned = [row for row in cleaned if any(c for c in row)]
    width = max((len(r) for r in cleaned), default=0)
    return [row + [None] * (width - len(row)) for row in cleaned]


def is_table_continuation(
    previous: Sequence[Sequence[str | None]], following: Sequence[Sequence[str | None]]
) -> bool:
    """열 수가 같은(2열 이상) 표인지. 쪽·사이 글 조건은 호출하는 쪽(split_items)이 본다."""
    prev, nxt = _clean_rows(previous), _clean_rows(following)
    if not prev or not nxt:
        return False
    return len(prev[0]) == len(nxt[0]) > 1


def drop_repeated_header(
    previous: Sequence[Sequence[str | None]], following: Sequence[Sequence[str | None]]
) -> list[list[str | None]]:
    """이어진 표의 첫 행이 앞 표의 제목 행과 같으면(쪽마다 반복된 제목) 뺀 행들."""
    prev, nxt = _clean_rows(previous), _clean_rows(following)
    if prev and nxt and prev[0] == nxt[0]:
        return nxt[1:]
    return nxt


def table_from_rows(
    rows: Sequence[Sequence[str | None]],
    page: int,
    document_id: str,
    item_no: str,
    caption: str = "",
    end_page: int | None = None,
) -> ParsedBlock:
    """pdfplumber 표(list of rows) → 행·열 제목이 붙은 표 블록.

    - 첫 행 = 열 제목, 첫 열 = 행 제목. 왼쪽 위 칸(예: '구분')은 행 제목 열의 이름으로
      TableData.row_header_label에 둔다 (비어 있으면 "").
    - 병합된 열 제목(None 또는 빈 칸)은 왼쪽 제목을 이어받는다. 맨 앞이면 '열{n}'.
      같은 열 제목이 반복되면 '(2)', '(3)'을 붙여 구분한다.
    - 병합된 행 제목(None 또는 빈 칸)은 윗행 제목을 이어받는다. 맨 위면 '행{n}'.
    - 값 칸의 None은 빈 문자열로 둔다 (가로·세로 병합을 구분할 수 없어 값을 지어내지 않는다).
    - 모든 칸이 비어 있는 행은 버린다.
    - 열이 하나뿐인 표(※ 유의사항 상자 등)는 행·열 제목 구조가 없으므로 텍스트 블록으로
      바꾼다. 표로 두면 첫 행이 열 제목, 첫 열이 행 제목이 되어 값 칸이 0개인 '빈 표'가
      되고, 첫 줄(상자 제목)도 사라진다.
    """
    cleaned = _clean_rows(rows)
    width = len(cleaned[0]) if cleaned else 0
    end_page = None if end_page == page else end_page

    if width == 1:
        return ParsedBlock(
            document_id=document_id,
            page=page,
            kind=BlockKind.TEXT,
            item_no=item_no,
            heading=caption,
            text="\n".join(row[0] for row in cleaned if row[0]),
            end_page=end_page,
        )

    columns: list[str] = []
    rows_out: list[str] = []
    cells: list[tuple[str, ...]] = []
    row_header_label = ""
    if cleaned:
        header = cleaned[0]
        row_header_label = header[0] or ""
        raw_columns: list[str] = []
        for c in range(1, width):
            name = header[c]
            if not name:
                name = raw_columns[-1] if raw_columns else f"열{c}"
            raw_columns.append(name)
        counts: dict[str, int] = {}
        for name in raw_columns:
            counts[name] = counts.get(name, 0) + 1
            columns.append(name if counts[name] == 1 else f"{name}({counts[name]})")

        for r, row in enumerate(cleaned[1:], start=1):
            row_header = row[0] or (rows_out[-1] if rows_out else f"행{r}")
            rows_out.append(row_header)
            cells.append(tuple(c or "" for c in row[1:]))

    table = TableData(
        columns=tuple(columns),
        rows=tuple(rows_out),
        cells=tuple(cells),
        caption=caption,
        row_header_label=row_header_label,
    )
    return ParsedBlock(
        document_id=document_id,
        page=page,
        kind=BlockKind.TABLE,
        item_no=item_no,
        heading=caption,
        text=serialize_table(table),
        table=table,
        end_page=end_page,
    )


# ---------------------------------------------------------------------------
# IO: pdfplumber
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParseOutcome:
    document_id: str
    blocks: list[ParsedBlock]
    error: str | None = None  # 있으면 격리 테이블로 보낸다

    @property
    def ok(self) -> bool:
        return self.error is None


def _outside_boxes(boxes: Sequence[tuple[float, float, float, float]]) -> Any:
    """pdfplumber page.filter용: 객체 중심이 어느 표 영역에도 들지 않으면 True."""

    def keep(obj: dict[str, Any]) -> bool:
        if not all(k in obj for k in ("x0", "x1", "top", "bottom")):
            return True
        cx = (obj["x0"] + obj["x1"]) / 2
        cy = (obj["top"] + obj["bottom"]) / 2
        return not any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in boxes)

    return keep


def _extract_page(page: Any, tables: list[list[list[str | None]]]) -> str:
    """표 영역을 빼고 위에서 아래로 텍스트를 뽑되, 표 자리에는 마커 줄을 넣는다.

    표 안의 글자만 걸러 낸 페이지(text_page)에서 가로 띠를 잘라 읽는다. 그래서 표와 같은
    높이에 있는 옆 글(곁주, 2단 편집의 다른 단)도 버리지 않고 표 마커 바로 뒤에 넣는다.
    """
    x0, page_top, x1, page_bottom = page.bbox
    found_tables = sorted(page.find_tables(), key=lambda t: t.bbox[1])
    text_page = page.filter(_outside_boxes([t.bbox for t in found_tables]))

    def band(top: float, bottom: float) -> str:
        return text_page.crop((x0, top, x1, bottom)).extract_text() or ""

    parts: list[str] = []
    cursor = page_top
    for found in found_tables:
        t_top = min(max(found.bbox[1], cursor), page_bottom)
        if t_top > cursor:
            parts.append(band(cursor, t_top))
        parts.append(table_marker(len(tables)))
        tables.append(found.extract())
        t_bottom = min(max(cursor, found.bbox[3]), page_bottom)
        if t_bottom > t_top:
            parts.append(band(t_top, t_bottom))  # 표 옆 글
        cursor = t_bottom
    if cursor < page_bottom:
        parts.append(band(cursor, page_bottom))
    return "\n".join(parts)


DEFAULT_MAX_PAGES = 500  # 공고 PDF는 보통 수십 쪽. 넘으면 비정상 문서로 보고 격리한다


def parse_pdf(
    path: str | PathLike[str], document_id: str, max_pages: int | None = DEFAULT_MAX_PAGES
) -> ParseOutcome:
    """PDF 한 건을 파싱한다. 어떤 예외도 밖으로 던지지 않고 error로 돌려준다
    (문서 하나의 실패가 배치 전체를 멈추지 않게).

    max_pages를 넘는 문서는 파싱하지 않고 격리한다 (Spark task가 한 문서에 묶이지 않게).
    시간 제한은 두지 않았다: 필요하면 executor 쪽 task 타임아웃으로 건다.
    """
    try:
        import pdfplumber

        page_texts: list[str] = []
        tables: list[list[list[str | None]]] = []
        with pdfplumber.open(path) as pdf:
            if max_pages is not None and len(pdf.pages) > max_pages:
                return ParseOutcome(
                    document_id, [], f"TooManyPages: {len(pdf.pages)}쪽 > 한도 {max_pages}쪽"
                )
            for page in pdf.pages:
                page_texts.append(_extract_page(page, tables))
        return ParseOutcome(document_id, split_items(page_texts, document_id, tables))
    except Exception as exc:  # noqa: BLE001 - 격리 대상이므로 모든 예외를 잡는다
        return ParseOutcome(document_id, [], f"{type(exc).__name__}: {exc}")
