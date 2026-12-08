"""Upstage Document Parse 응답 → 현재 파서와 같은 블록 (파서 교체 실험의 어댑터, 순수 함수).

현재 파서(parse_pdf)는 두 단계다: pdfplumber로 쪽마다 줄(PageLine)과 표 행(list[list[str|None]])을
뽑고, split_items가 그 줄·표를 조항·표 블록(ParsedBlock)으로 나눈다. 이 어댑터는 앞 단계만
바꾼다. Document Parse의 elements를 같은 줄·표 행으로 옮긴 뒤 **같은 split_items**를 부른다.
그래서 제목 판정, item_no, 표 머리·캡션 규칙(table_from_rows), 쪽을 넘는 표 잇기, 정정 안내
상자의 끝(close_box), 그리고 그 뒤의 청킹·정정 박스 표시(correction_notice)는 글자 하나 다르지
않은 같은 코드다. parse_pdf.py는 고치지 않았다(파서 지문·블록 캐시가 그대로다).

응답 모양 (https://console.upstage.ai/api/parse/document-parsing, 2026-12-08 확인)
    {"api": "2.0", "content": {...}, "model": "document-parse-260930",
     "elements": [{"category": "heading1", "id": 0, "page": 1,
                   "content": {"html": "<h1 id='0' style='font-size:22px'>…</h1>",
                               "markdown": "", "text": ""},
                   "coordinates": [...]}],
     "usage": {"pages": 1, "standard": [1], "enhanced": []}}

옮기는 규칙 (element 하나 → 줄 또는 표)
- 순서: elements가 온 순서(읽기 순서) 그대로, page(1부터)별로 모은다. 좌표는 쓰지 않는다.
  page가 없거나 1보다 작은 element는 버리지 않고 오류로 본다(쪽 번호 없는 인용을 만들지 않는다).
- 글: content.html에서 태그를 떼고 `<br>`·문단 끝을 줄바꿈으로 본다. html이 비었으면
  content.text, 그것도 비었으면 content.markdown을 쓴다. figure·chart는 html에 글이 없으면
  `<img alt>`를 쓴다(그림 안 글자). pdfplumber는 그림 속 글자를 못 읽으므로 이 줄은 현재
  파서에 없던 글일 수 있다(AdapterStats.figure_lines로 센다).
- 글자 크기: element 맨 앞 태그의 `style='font-size:NNpx'`를 그 element 모든 줄의 size·lead_size로
  쓴다(없으면 0 = 모름). 현재 파서는 '첫 글자가 본문보다 1.5pt 이상 크면 강조'로 장 제목
  ('1 공통 유의사항')을 가른다. 여기서는 단위가 px이고 줄이 아니라 element 단위 값이지만 같은
  규칙(본문 크기 = 글자 수가 가장 많은 크기, 차이 1.5 이상)을 그대로 적용한다. category가
  heading1인지는 제목 판정에 쓰지 않는다(현재 규칙이 굵기·모양이 아니라 크기만 보는 것과 같다).
  heading1 수는 AdapterStats에 남긴다.
- 표(category=table, 또는 html에 `<table>`이 있는 element): html 표를 행 목록으로 바꾼다
  (html_table_rows). rowspan/colspan으로 덮인 자리는 None, 빈 칸은 ''이다. pdfplumber 행의 약속
  (None = 그 자리에서 시작하는 셀이 없다, '' = 빈 셀)과 같아서 table_from_rows의 머리 행·제목 행
  규칙이 그대로 돈다. 칸 안의 `<br>`은 줄바꿈으로 남긴다(긴 제목 행을 본문 줄로 돌릴 때 줄 단위로
  쓴다). `<caption>`은 표 바로 앞 본문 줄로 둔다.
- 표 안의 표(`<table data-nested-id>`): 실제 응답은 쪽 테두리 상자를 바깥 표 하나로 주고 그 칸
  안에 진짜 표를 넣어 준다(세종 15건: 표 element 1,029개 중 315개가 안쪽 표 456개를 품는다).
  현재 파서의 _usable_tables와 같은 규칙으로 옮긴다: 다른 표를 품은 바깥 표는 표로 쓰지 않고
  그 칸의 글을 온 순서대로 본문 줄로 두며(칸 끝 = 줄 끝), 안쪽 표는 각각 표로 옮긴다.
  AdapterStats.host_tables_unwrapped로 센다. (첫 판은 안쪽 표를 바깥 칸의 글로 폈다. 문서의
  응답 예시에 안쪽 표가 없어서였고, 그 판으로 잰 결과도 지우지 않고 함께 적는다.)
  html에 표가 없으면(요청하지 않았거나 깨짐) 글 줄로 두고 tables_without_html로 센다.
  한 element의 html에 표 밖 글이나 표가 둘 이상 있으면(html_segments) 온 순서대로 글은 본문
  줄, 표는 각각 표로 옮기고 table_outside_lines·extra_tables_in_element로 센다(버리지 않는다).
- 쪽을 넘는 표: 요청은 merge_multipage_tables=false다. 쪽마다 따로 온 표 조각을 split_items의
  기존 이어짐 규칙(다음 쪽, 사이에 글 없음, 열 수 같음)이 합치고 end_page를 채운다. API가 합치면
  표가 첫 쪽 번호만 갖게 되어 뒤쪽 행의 쪽 인용을 잃는다.
- header / footer: 글 전체가 현재 파서가 버리는 쪽 번호 줄 꼴('- 12 -', parse_pdf의
  _PAGE_NUMBER와 같은 정규식)일 때만 버린다. 맨 숫자('12')나 '12 / 94' 꼴 쪽 번호와 다른
  머리말·꼬리말은 현재 파서와 똑같이 본문 줄로 둔다(그래서 표 사이에 낀 머리말이 표 이어짐을
  끊는 것도 같다). 버리는 규칙을 더 넓히면 pdfplumber 쪽에만 그 줄이 남아 비교가 기운다.
  본문으로 남긴 쪽 번호 꼴 줄은 page_number_like_kept로 센다. API의 exclude_categories는 쓰지
  않는다: 응답 원본을 캐시에 그대로 두고 여기서 고른다.
- 그 밖의 category(paragraph, list, caption, footnote, index, equation, code, 모르는 값)는 모두
  글 줄이다. 모르는 category도 버리지 않는다.

현재 파서에만 있는 추출 보정 (입력이 달라 옮길 수 없는 것. 차이가 나면 여기서 난다)
- _table_rows: 선이 빠진 격자 칸의 글자 살리기, _usable_tables: 60열 넘는 가짜 표·바깥 상자 표
  버리기. pdfplumber 선·글자 좌표가 있어야 한다. Document Parse 표는 받은 그대로 쓴다.
- _split_heading_rows: 표 행으로 잡힌 강조된 장 제목 상자를 제목 줄로 돌리기. 표 행별 글자
  크기가 없어 하지 않는다. 한 행짜리 표의 글이 '숫자 + 한글'·로마 숫자 꼴이면
  AdapterStats.section_like_single_row_tables로 세어, 장 제목이 표에 묻혔는지 볼 수 있게 한다.
- 표 옆 글(같은 높이의 곁주)을 표 마커 뒤에 두는 순서: Document Parse의 읽기 순서를 따른다.

정정 안내 박스(변경전/변경후)
- 박스는 파서가 아니라 ingest.correction_notice.analyze_correction_box가 블록에서 찾는다
  (1~2쪽 글 블록의 안내 문장, '■ …(변경전)' 머리 줄, '기존 | 정정' 열). 이 어댑터가 넘기는 것은
  줄·표 행뿐이므로 박스 찾기 코드는 그대로 돈다. 다만 찾을 수 있으려면 Document Parse가
  ① 안내 문장과 '■ …(변경전)' 머리 줄을 표 밖의 글 줄로 주고 ② 변경전·변경후 표를 따로 줘야
  한다. 머리 줄이 표 안 칸으로 들어오거나 두 표가 하나로 합쳐져 오면 박스 구역 표시가 달라져
  forbidden@10이 뜻을 잃을 수 있다. 실제 응답으로만 확인할 수 있으므로
  eval.parser_diag의 box 점검(구역별 청크 수 비교)으로 두 파서를 나란히 본다.

단위 테스트: tests/ingest/test_upstage_parse.py (문서의 응답 모양으로 만든 합성 응답).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from housing_rag.domain import ParsedBlock
from housing_rag.ingest.parse_pdf import PageLine, ParseStats, split_items, table_marker

TABLE = "table"
HEADER_FOOTER = frozenset({"header", "footer"})
FIGURES = frozenset({"figure", "chart"})
UNKNOWN_CHAR = "�"  # OCR이 읽지 못한 글자 (문서: '�'로 온다)

_FONT_SIZE = re.compile(r"font-size:\s*(\d+(?:\.\d+)?)\s*px", re.IGNORECASE)
_FIRST_TAG = re.compile(r"<[^>]*>")
# header/footer element의 글 전체가 이 꼴일 때만 버린다. parse_pdf._PAGE_NUMBER와 같은 정규식
# (현재 파서가 버리는 쪽 번호 줄 '- 12 -'). test_upstage_parse가 둘이 같은지 확인한다
_PAGE_NUMBER_TEXT = re.compile(r"^[-–]\s*\d{1,4}\s*[-–]$")
# 현재 파서도 버리지 않는 쪽 번호 꼴('12', '12 / 94'). 버리지 않고 세기만 한다
_PAGE_NUMBER_LIKE = re.compile(r"^(?:[-–—]\s*)?\d{1,4}(?:\s*/\s*\d{1,4})?(?:\s*[-–—])?$")
_SECTION_LIKE = re.compile(r"^(?:\d{1,2}\s+[가-힣]|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ](?:\.|\s|$))")
_LINE_BREAK_TAGS = frozenset(
    {"br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "caption", "figcaption"}
)
_CELL_TAGS = frozenset({"td", "th"})
_MAX_SPAN = 1000  # 깨진 rowspan/colspan 값이 메모리를 잡아먹지 않게


class UpstageResponseError(ValueError):
    """응답 모양이 문서와 달라 블록으로 옮길 수 없다 (쪽 번호 없음, 조각 쪽 범위 밖 등)."""


# ---------------------------------------------------------------------------
# HTML → 줄, 표 행
# ---------------------------------------------------------------------------


def _tidy_lines(text: str) -> list[str]:
    """줄마다 공백을 한 칸으로 줄이고 빈 줄은 뺀다."""
    lines = (" ".join(raw.split()) for raw in text.splitlines())
    return [ln for ln in lines if ln]


class _TextExtractor(HTMLParser):
    """태그를 떼고 글만 모은다. `<br>`과 문단 끝은 줄바꿈, 칸 끝은 공백."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.alts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "br":
            self.parts.append("\n")
        elif tag == "img":
            alt = dict(attrs).get("alt")
            if alt and alt.strip():
                self.alts.append(alt)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag in _LINE_BREAK_TAGS:
            self.parts.append("\n")
        elif tag in _CELL_TAGS:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_lines(html: str, *, use_alt: bool = False) -> list[str]:
    """HTML 조각의 글 줄. use_alt면 글이 없을 때 `<img alt>`를 줄로 쓴다."""
    parser = _TextExtractor()
    parser.feed(html)
    parser.close()
    lines = _tidy_lines("".join(parser.parts))
    if not lines and use_alt:
        lines = _tidy_lines("\n".join(parser.alts))
    return lines


def font_size(html: str) -> float:
    """element 맨 앞 태그의 font-size(px). 없으면 0(모름)."""
    first = _FIRST_TAG.search(html)
    while first is not None and first.group().lower().startswith("<br"):
        first = _FIRST_TAG.search(html, first.end())  # 문서: 맨 앞에 `<br>`이 붙기도 한다
    if first is None:
        return 0.0
    m = _FONT_SIZE.search(first.group())
    return float(m.group(1)) if m else 0.0


@dataclass
class _Cell:
    rowspan: int = 1
    colspan: int = 1
    parts: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        # 칸 안 줄바꿈은 남긴다 (split_leading_text_rows가 긴 제목 칸을 줄 단위로 본다)
        return "\n".join(_tidy_lines("".join(self.parts)))


def _span(value: str | None) -> int:
    try:
        n = int((value or "1").strip())
    except ValueError:
        return 1
    return min(max(n, 1), _MAX_SPAN)  # rowspan=0('끝까지')은 1로 본다


@dataclass(frozen=True)
class HtmlSegment:
    """element html의 한 토막: 표 밖 글(lines) 또는 맨 바깥 표 하나(rows + caption)."""

    lines: tuple[str, ...] = ()
    rows: list[list[str | None]] | None = None  # None이면 글 토막
    caption: tuple[str, ...] = ()

    @property
    def is_table(self) -> bool:
        return self.rows is not None


class _HostScan(HTMLParser):
    """다른 표를 품은 표가 몇 번째 `<table>`인지(여는 순서, 0부터) 찾는다."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hosts: set[int] = set()
        self._open: list[int] = []
        self._count = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            if self._open:
                self.hosts.add(self._open[-1])
            self._open.append(self._count)
            self._count += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "table" and self._open:
            self._open.pop()


def host_tables(html: str) -> frozenset[int]:
    """html에서 다른 표를 품은 `<table>`의 번호(여는 순서, 0부터)."""
    scan = _HostScan()
    scan.feed(html)
    scan.close()
    return frozenset(scan.hosts)


class _TableExtractor(HTMLParser):
    """표마다 행·칸(rowspan/colspan 포함)과 `<caption>`을, 표 밖은 글을 모은다.

    다른 표를 품은 바깥 표(hosts)는 표로 모으지 않는다: 그 칸의 글은 표 밖 글처럼 온 순서대로
    줄이 되고(칸·행 끝 = 줄 끝), 안쪽 표가 각각 표 토막이 된다. parse_pdf._usable_tables가
    바깥 상자 표를 버리고 그 글을 본문 줄로 남기는 것과 같은 규칙이다.
    """

    def __init__(self, hosts: frozenset[int] = frozenset()) -> None:
        super().__init__(convert_charrefs=True)
        self._hosts = hosts
        self._index = 0  # 지금까지 열린 `<table>` 수
        self._kinds: list[bool] = []  # 열려 있는 표가 바깥 표(True)인지
        self.segments: list[HtmlSegment] = []
        self.rows: list[list[_Cell]] = []
        self.caption: list[str] = []
        self._outside: list[str] = []
        self._depth = 0
        self._cell: _Cell | None = None
        self._in_caption = False

    def _flush_outside(self) -> None:
        lines = _tidy_lines("".join(self._outside))
        self._outside = []
        if lines:
            self.segments.append(HtmlSegment(lines=tuple(lines)))

    def _flush_table(self) -> None:
        rows = _grid([r for r in self.rows if r])
        caption = tuple(_tidy_lines("".join(self.caption)))
        self.segments.append(HtmlSegment(rows=rows, caption=caption))
        self.rows, self.caption = [], []
        self._cell, self._in_caption = None, False

    def finish(self) -> list[HtmlSegment]:
        self.close()
        if self._depth:  # `</table>` 없이 끝난 표도 받은 데까지 쓴다
            self._depth = 0
            self._flush_table()
        self._flush_outside()
        return self.segments

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            host = self._depth == 0 and self._index in self._hosts
            self._index += 1
            self._kinds.append(host)
            if host:  # 바깥 표: 표로 모으지 않고 글을 흘려보낸다
                self._outside.append("\n")
                return
            if self._depth == 0:
                self._flush_outside()
            self._depth += 1
            return
        if self._depth == 0:
            if tag == "br":
                self._outside.append("\n")
            return
        if self._depth == 1 and tag == "tr":
            self.rows.append([])
            self._cell = None
        elif self._depth == 1 and tag in _CELL_TAGS:
            if not self.rows:
                self.rows.append([])  # `<tr>` 없이 온 칸
            a = dict(attrs)
            self._cell = _Cell(_span(a.get("rowspan")), _span(a.get("colspan")))
            self.rows[-1].append(self._cell)
        elif self._depth == 1 and tag == "caption":
            self._in_caption = True
        elif tag == "br":
            self._text("\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag: str) -> None:
        if tag == "table":
            host = self._kinds.pop() if self._kinds else False
            if host or self._depth == 0:
                self._outside.append("\n")
                return
            self._depth -= 1
            if self._depth == 0:
                self._flush_table()
            else:
                self._text("\n")
        elif self._depth == 0:
            # 표 밖, 또는 바깥 표의 칸 안: 문단 끝과 (바깥 표의) 칸 끝이 줄 끝이다
            if tag in _LINE_BREAK_TAGS or (self._kinds and tag in _CELL_TAGS):
                self._outside.append("\n")
        elif self._depth == 1 and tag in _CELL_TAGS:
            self._cell = None
        elif self._depth == 1 and tag == "caption":
            self._in_caption = False
        elif self._depth > 1 and tag in _CELL_TAGS:
            self._text(" ")
        elif tag in _LINE_BREAK_TAGS:
            self._text("\n")

    def handle_data(self, data: str) -> None:
        if self._depth:
            self._text(data)
        else:
            self._outside.append(data)

    def _text(self, data: str) -> None:
        if self._in_caption:
            self.caption.append(data)
        elif self._cell is not None:
            self._cell.parts.append(data)


def _grid(rows: Sequence[Sequence[_Cell]]) -> list[list[str | None]]:
    """칸 목록을 격자로 편다. 병합으로 덮인 자리는 None (그 자리에서 시작하는 셀이 없다)."""
    out: list[list[str | None]] = []
    covered: dict[int, int] = {}  # 열 → 위 칸의 rowspan이 앞으로 덮을 행 수
    for cells in rows:
        row: list[str | None] = []

        def fill_covered(row: list[str | None] = row) -> None:
            while covered.get(len(row), 0) > 0:
                covered[len(row)] -= 1
                row.append(None)

        for cell in cells:
            fill_covered()
            start = len(row)
            row.append(cell.text)
            row.extend([None] * (cell.colspan - 1))
            if cell.rowspan > 1:
                for c in range(start, start + cell.colspan):
                    covered[c] = cell.rowspan - 1
        last = max((c for c, n in covered.items() if n > 0), default=-1)
        while len(row) <= last:  # 행 끝의 덮인 자리. 사이의 빈 자리도 None (칸이 없다)
            if covered.get(len(row), 0) > 0:
                covered[len(row)] -= 1
            row.append(None)
        out.append(row)
    return out


def html_segments(html: str) -> list[HtmlSegment]:
    """HTML 조각 → 온 순서대로 글 토막과 표 토막. 빈 글 토막은 없다.

    다른 표를 품은 바깥 표는 글 토막(칸의 글)과 안쪽 표 토막들로 풀린다.
    """
    parser = _TableExtractor(host_tables(html))
    parser.feed(html)
    return parser.finish()


def html_table_rows(html: str) -> tuple[list[list[str | None]], list[str]] | None:
    """HTML의 첫 표 → (행 목록, 캡션 줄). 표가 없으면 None. 표 밖 글·둘째 표는 html_segments.

    행 목록은 pdfplumber `Table.extract()`와 같은 약속이다: 칸 글, 빈 칸 '', 덮인 자리 None.
    행 길이는 맞추지 않는다(짧은 행은 table_from_rows의 _clean_rows가 None으로 채운다).
    """
    for segment in html_segments(html):
        if segment.rows is not None:
            return segment.rows, list(segment.caption)
    return None


# ---------------------------------------------------------------------------
# elements → 쪽별 줄·표 → 블록
# ---------------------------------------------------------------------------


@dataclass
class AdapterStats:
    """옮기면서 센 것 (점검·결과 기록용)."""

    elements: int = 0
    categories: dict[str, int] = field(default_factory=dict)
    pages: int = 0
    pages_without_elements: int = 0
    tables: int = 0  # 표 행으로 옮긴 표 element
    tables_with_spans: int = 0  # rowspan/colspan으로 덮인 자리가 있는 표
    tables_without_html: int = 0  # html에 `<table>`이 없어 글 줄로 둔 표 element
    section_like_single_row_tables: int = 0  # 장 제목 상자일 수 있는 한 행짜리 표
    table_outside_lines: int = 0  # 표가 든 element의 표 밖 글 줄 (본문 줄로 옮겼다)
    extra_tables_in_element: int = 0  # 한 element 안의 둘째 이후 표 (각각 표로 옮겼다)
    host_tables_unwrapped: int = 0  # 다른 표를 품어 표로 쓰지 않고 글로 푼 바깥 표
    page_number_elements_dropped: int = 0  # '- 12 -' 꼴 쪽 번호뿐인 header/footer
    header_footer_kept: int = 0  # 본문 줄로 둔 header/footer
    page_number_like_kept: int = 0  # 그 가운데 '12', '12 / 94' 꼴 (현재 파서도 버리지 않는다)
    figure_lines: int = 0  # figure·chart에서 나온 줄 (pdfplumber에는 없을 수 있다)
    lines: int = 0
    styled_lines: int = 0  # 글자 크기를 아는 줄
    unknown_chars: int = 0  # '�' 수

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "categories": dict(sorted(self.categories.items()))}


def _content(element: Mapping[str, Any], key: str) -> str:
    content = element.get("content")
    value = content.get(key) if isinstance(content, Mapping) else None
    return value if isinstance(value, str) else ""


def element_lines(element: Mapping[str, Any]) -> list[str]:
    """element의 글 줄: html → text → markdown 순으로 처음 비지 않은 것."""
    category = str(element.get("category") or "")
    lines = html_lines(_content(element, "html"), use_alt=category in FIGURES)
    if not lines:
        lines = _tidy_lines(_content(element, "text")) or _tidy_lines(_content(element, "markdown"))
    return lines


def _page_of(element: Mapping[str, Any]) -> int:
    page = element.get("page")
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise UpstageResponseError(
            f"element id={element.get('id')!r}: page={page!r} (1 이상의 정수여야 한다)"
        )
    return page


def elements_to_pages(
    elements: Sequence[Mapping[str, Any]], page_count: int | None = None
) -> tuple[list[list[PageLine]], list[list[list[str | None]]], AdapterStats]:
    """elements → (쪽별 줄, 표 행 목록, 통계). 쪽 i(0부터)는 원문 i+1쪽이다.

    줄 가운데 table_marker(n)는 tables[n] 자리다 (split_items 입력 형식).
    page_count를 주면 element가 없는 뒤쪽 쪽도 빈 쪽으로 채워 쪽 수를 맞춘다.
    """
    stats = AdapterStats(elements=len(elements))
    last_page = max([page_count or 0, *(_page_of(e) for e in elements)])
    pages: list[list[PageLine]] = [[] for _ in range(last_page)]
    tables: list[list[list[str | None]]] = []
    counts: Counter[str] = Counter()
    for element in elements:
        category = str(element.get("category") or "")
        counts[category] += 1
        out = pages[_page_of(element) - 1]
        html = _content(element, "html")
        size = font_size(html)

        def add(lines: Sequence[str], out: list[PageLine] = out, size: float = size) -> None:
            for text in lines:
                out.append(PageLine(text, size, size))
                stats.lines += 1
                stats.styled_lines += size > 0
                stats.unknown_chars += text.count(UNKNOWN_CHAR)

        has_table = category == TABLE or "<table" in html.lower()
        segments = html_segments(html) if has_table else []
        if any(s.is_table for s in segments):
            stats.host_tables_unwrapped += len(host_tables(html))
            stats.extra_tables_in_element += sum(s.is_table for s in segments) - 1
            for segment in segments:
                rows = segment.rows
                if rows is None:  # 표 밖 글: 버리지 않고 온 자리의 본문 줄로 둔다
                    stats.table_outside_lines += len(segment.lines)
                    add(segment.lines)
                    continue
                add(segment.caption)
                if not rows:
                    continue
                stats.tables += 1
                stats.tables_with_spans += any(c is None for row in rows for c in row)
                stats.unknown_chars += sum(c.count(UNKNOWN_CHAR) for row in rows for c in row if c)
                if len(rows) == 1 and _SECTION_LIKE.match(" ".join(c for c in rows[0] if c)):
                    stats.section_like_single_row_tables += 1
                out.append(PageLine(table_marker(len(tables))))
                tables.append(rows)
            continue
        lines = element_lines(element)
        if category == TABLE:
            stats.tables_without_html += 1
        elif category in HEADER_FOOTER:
            if _PAGE_NUMBER_TEXT.match(" ".join(lines)):
                stats.page_number_elements_dropped += 1
                continue
            stats.header_footer_kept += bool(lines)
            stats.page_number_like_kept += bool(_PAGE_NUMBER_LIKE.match(" ".join(lines)))
        elif category in FIGURES:
            stats.figure_lines += len(lines)
        add(lines)
    stats.categories = dict(counts)
    stats.pages = last_page
    stats.pages_without_elements = sum(1 for p in pages if not p)
    return pages, tables, stats


def blocks_from_elements(
    elements: Sequence[Mapping[str, Any]],
    document_id: str,
    page_count: int | None = None,
) -> tuple[list[ParsedBlock], ParseStats, AdapterStats]:
    """elements → 블록. 블록을 나누는 일은 현재 파서와 같은 split_items가 한다."""
    pages, tables, adapter_stats = elements_to_pages(elements, page_count)
    stats = ParseStats()
    blocks = split_items(pages, document_id, tables, stats=stats)
    return blocks, stats, adapter_stats


# ---------------------------------------------------------------------------
# 쪽 범위로 나눠 보낸 요청의 응답 합치기
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResponsePart:
    """원문 start_page~end_page(1부터, 양끝 포함)만 담은 PDF 조각의 응답."""

    start_page: int
    end_page: int
    response: Mapping[str, Any]


def merge_parts(parts: Sequence[ResponsePart]) -> list[dict[str, Any]]:
    """조각 응답들의 elements를 원문 쪽 번호로 옮겨 한 목록으로 잇는다.

    조각 PDF는 저마다 1쪽부터 시작하므로 element.page에 start_page - 1을 더한다. id도 조각마다
    0부터라 앞 조각들의 element 수만큼 민다. 조각은 쪽 순서로 겹치지 않아야 하고, element의 쪽이
    조각 범위를 벗어나면(쪽 번호가 어긋난 응답) 오류다.
    """
    merged: list[dict[str, Any]] = []
    previous_end = 0
    for part in sorted(parts, key=lambda p: p.start_page):
        if part.start_page <= previous_end or part.end_page < part.start_page:
            raise UpstageResponseError(
                f"조각 쪽 범위가 겹치거나 뒤집혔다: {part.start_page}~{part.end_page}"
            )
        previous_end = part.end_page
        elements = part.response.get("elements")
        if not isinstance(elements, list):
            raise UpstageResponseError("응답에 elements 목록이 없다")
        offset = len(merged)
        for index, element in enumerate(elements):
            if not isinstance(element, Mapping):
                raise UpstageResponseError(f"element가 객체가 아니다: {type(element).__name__}")
            page = _page_of(element) + part.start_page - 1
            if page > part.end_page:
                raise UpstageResponseError(
                    f"element id={element.get('id')!r}: 쪽 {page}이 조각 범위 "
                    f"{part.start_page}~{part.end_page} 밖이다"
                )
            merged.append({**element, "page": page, "id": offset + index})
    return merged


def usage_pages(response: Mapping[str, Any]) -> int | None:
    """usage.pages(과금 쪽 수). 없으면 None."""
    usage = response.get("usage")
    pages = usage.get("pages") if isinstance(usage, Mapping) else None
    return pages if isinstance(pages, int) and not isinstance(pages, bool) else None


def usage_pages_by_mode(response: Mapping[str, Any]) -> dict[str, int]:
    """usage.standard / usage.enhanced 쪽 수. 키가 빠져도(문서: 비면 생략될 수 있다) 0."""
    usage = response.get("usage")
    out: dict[str, int] = {}
    for mode in ("standard", "enhanced"):
        value = usage.get(mode) if isinstance(usage, Mapping) else None
        out[mode] = len(value) if isinstance(value, list) else 0
    return out
