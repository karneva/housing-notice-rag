"""PDF 파싱: 조항·표 블록으로 나눈다 (계획서 3장 3단계).

IO(pdfplumber)는 parse_pdf·_extract_page에만 두고, 나머지는 줄·표 리스트를 다루는 순수 함수라
PDF 없이 테스트한다.

입력 줄 (PageLine)
- 쪽마다 줄 목록. 줄에는 글자 크기가 붙는다: size(줄에서 가장 많은 글자의 크기),
  lead_size(첫 글자 크기). 문자열로 준 쪽은 크기를 모르는 줄(size=0)로 보고 번호 규칙만 쓴다.
- 본문 크기 = 문서 전체에서 글자 수가 가장 많은 크기 (같으면 작은 쪽).
  첫 글자가 본문보다 EMPHASIS_PT(1.5pt) 이상 크면 '강조' 줄이다. 청약홈 공고의
  '1 공통 유의사항'(색 상자 안 큰 번호), 'Ⅰ 공급내역', 옛 공고의 '1. 공급규모' 소제목이 해당한다.
  굵기는 쓰지 않는다: 같은 단계의 '■' 줄도 강조하려고 굵게 쓴 것과 아닌 것이 섞여 있다.

제목(항목) 종류
- 장(root): 'Ⅰ'~'Ⅹ' 로마 숫자, 또는 강조된 '숫자 + 공백 + 한글'('1 공통 유의사항', '12 기타사항').
  장 제목은 늘 맨 위 단계로 돌아간다 (열린 목록을 모두 닫는다). 번호가 건너뛰어도 인정한다.
  크기를 아는 줄은 강조된 줄만 장으로 본다 (표 근처 본문의 'Ⅰ 문 방화문틀' 같은 줄 제외).
  크기를 모르는 줄(문자열 입력)은 로마 숫자가 직전 장 번호 + 1일 때만 장으로 본다.
- 번호 목록: '1.' · '가.' · '(1)' · '①'
- 글머리표 항목: '■' · '▣'. 번호가 없으므로 같은 부모 아래에서 나온 순서로 센다 (■1, ■2, …).
- 제목이 아닌 것: '※' 참고, '-' '•' '○' 'Ÿ' '§' 등 다른 글머리표, '1)' '가)' 목록, 번호·글머리표만
  있고 뒤에 글이 없는 줄. 본문으로 둔다.
- 문장인 줄 (_Splitter._is_statement):
  - 새 본문 목록을 여는 60자(SENTENCE_HEADING_CHARS) 넘는 '…다.' 줄 ('① 공사는 다음 각 호의 …
    이행하지 아니합니다.')은 항목 경계(목록 첫 항목)로 두되, heading·표 캡션에는 앞
    STATEMENT_TITLE_CHARS(30자)와 '…'만 쓴다. 문장 전체는 블록 본문에 남는다. 경계를 지우면
    다음 형제('②')가 '직전 번호 + 1' 규칙에 걸려 안쪽 목록('1.~17.') 마지막 항목의 본문이 된다
    (HUG 보증 조항, 2024000171 51쪽). 이미 열린 목록의 다음 번호는 길어도 그대로 제목이다.
  - 첫 장 앞 머리말의 '▣ 2022년 12월 9일자 … 정정 공고합니다.' 같은 ■/▣ 정정 안내 문장은
    제목이 아니다. 제목으로 두면 뒤의 정정 항목과 본문 전체가 그 아래로 들어간다 (2022000696).
  - ■/▣ 항목은 문장이어도('■ … 유의하시기 바랍니다.') 항목 경계로 둔다. 정정공고가 항목
    단위('12-■3')로 대체하므로 경계를 지우면 안 된다.
- 제목 글(heading·표 캡션)은 100자에서 자른다. 잘린 제목 줄은 원문 줄 전체를 블록 본문 첫 줄로
  남기고, 바로 아래 하위 제목이 와도 그 블록을 버리지 않는다 (잘린 뒷부분이 청크에서 사라지지
  않게).
- 글 없이 기호만 있는 줄('※')은 혼자 블록이 되지 않는다: 바로 앞이 같은 쪽 표에서 나온 글
  블록이면 그 앞에, 아니면 다음 본문 줄 앞에 붙인다.

정정 안내 상자의 끝: 첫 장 앞 머리말에서 '※ 단지 주요정보'(청약홈 공고 1쪽 상자) 줄이나 첫 행
글이 그렇게 시작하는 표(['※', '단지 주요정보', '(분양문의) …']처럼 칸이 나뉘어도)가 오면
머리말에 열린 제목(정정 상자의 '■ … (변경후)')을 닫는다. 뒤의 단지 정보·일정 표가 '(변경후)'
항목을 물려받지 않게 하기 위해서다 (2026000323·570·571 1쪽, 2025000628 2쪽).

단계(계층)는 고정 순위가 아니라 나온 순서로 정한다 (공고마다 장 > '1.' > ■ 또는 장 > ■ > '가.'
처럼 쓰는 순서가 다르다).
- 같은 종류의 제목이 이미 열려 있으면 그 단계로 돌아가 형제가 되고, 그 아래 단계는 닫는다.
  예: '■' 항목 안의 '가.~마.' 목록 뒤에 다음 '■'가 오면 목록이 닫힌다. 그래서 앞쪽 목록이
  뒤의 항목·장을 삼키지 않는다.
- 열려 있지 않은 종류면 지금 단계의 자식으로 연다.
- 종류는 무늬와 강조 여부로 가른다. 강조된 '1. 공급규모' 소제목과 본문 크기의 '1. …' 목록은
  다른 종류라, 본문 목록이 소제목 번호를 이어받지 않는다.
- 순위 제약: 장 > 강조 소제목 > ■/▣ > 본문 크기 번호 목록('1.' '가.' '(1)' '①'). 낮은 순위의
  열린 제목은 높은 순위 제목의 부모가 될 수 없다. ■/▣가 오면 열린 본문 목록을, 강조된 '1.'
  소제목이 오면 열린 ■/▣와 본문 목록을 먼저 닫고 남은 단계에서 위 규칙을 쓴다. 장 머리의 '①~③' 목록
  뒤에 오는 그 장의 ■ 항목들이 목록 마지막 번호 아래로 들어가지 않게 하기 위해서다
  (2026000323 41~43쪽 '9 참고사항', 2026000573 23쪽 '5 일반공급'). ■와 ▣ 사이는 나온 순서를
  따른다.
- 줄바꿈 방어: 번호 목록은 이미 열린 종류면 '직전 번호 + 1', 새로 여는 종류면 첫 번호
  ('1', '가', '①')일 때만 제목으로 인정한다. PDF 줄바꿈으로 '다. 다음…'처럼 줄 앞에 온
  문장 끝을 제목으로 오인하지 않기 위해서다. 강조된 번호 제목은 번호가 건너뛰거나 겹쳐도
  인정한다 (원문 번호 오기 대비).
- 마침표가 빠진 'N 글'(원문 오기 '3 선순위')은 가장 안쪽 본문 목록들 가운데 '1.' 목록이 열려
  있고 N이 직전 번호 + 1일 때만 그 목록의 다음 항목으로 본다 (2024000731~733 17쪽).

item_no 형식
- 열린 제목들의 라벨을 바깥부터 '-'로 이은 경로. 라벨은
  장 'Ⅱ' 또는 '3' | '1.' → '1' | '■' → '■2' | '▣' → '▣1' | '가.' → '가' | '(1)' → '(1)' | '①' → '①'.
  예: '12-■3' (12 기타사항 > 셋째 ■ 항목), 'Ⅰ-2-가', '4-■1-▣2-(1)'.
- 첫 장 앞 머리말의 항목은 장 라벨 없이 시작한다 (예: 정정 상자의 '■1'). 제목이 없으면 ''.
- 한 문서 안에서 경로가 겹치면(강조 제목의 번호 중복) 뒤의 것 라벨에 '#2', '#3'을 붙인다.
- 같은 파일을 다시 파싱하면 같은 item_no가 나온다 (줄 텍스트와 글자 크기만으로 정해진다).
  ■ 순번은 부모 아래 순서라, 정정공고가 앞쪽 ■ 항목을 더하거나 빼면 뒤 순번이 밀린다.
  정정 상자의 '71p 친환경주택의 성능 수준' 같은 항목은 page와 heading의 제목 글로 맞춘다.
- heading은 열린 제목 줄들을 ' > '로 이은 것이다 (예: '12 기타사항 > ■ 친환경주택의 성능 수준').

쪽 범위
- 블록의 page는 시작 쪽, end_page는 내용이 이어진 마지막 쪽이다 (한 쪽이면 None).
- 표는 pdfplumber가 쪽마다 따로 뽑으므로, 다음 조건을 모두 만족하면 앞 표의 이어짐으로 보고
  한 표 블록으로 합친다: 앞 표 바로 다음 쪽이고, 앞 표와 이 표 사이에 글(제목·본문)이 없고,
  열 수가 같고, 이 표가 제목 행(첫 칸만 있고 나머지가 병합된 행)으로 시작하지 않는다.
  이어진 표의 앞 행들이 앞 표의 머리 행들과 같으면 반복 머리로 보고 버린다.
  쪽 번호 줄('- 12 -', 실제 공고 15건 모두 이 꼴)은 버리므로 이어짐을 끊지 않는다.
  그 밖의 쪽 머리말이 표 사이에 글로 뽑히면 합치지 않는다.

표 추출 보정 (실제 공고 15건에서 본 문제, 자세한 규칙은 각 함수 설명)
- 셀 선이 빠진 격자 칸의 글자를 그 칸 값으로 살린다 (_table_rows).
- 쪽 테두리가 만든 60열 넘는 가짜 표와, 다른 표를 품은 바깥 상자 표는 표로 쓰지 않는다
  (_usable_tables).
- 표 맨 위·아래 행으로 잡힌 장 제목 상자는 표에서 떼어 제목 줄로 돌린다 (_split_heading_rows).
- 여러 줄 머리(병합된 상위 열 제목 + 하위 열 제목)와 표 위 제목 행 (table_from_rows).
- 모든 행이 빈 열은 뺀다 (_clean_rows). 표 오른쪽에 덧붙은 빈 열('') 때문에 전폭 문단 행이
  제목 행으로 보이지 않아 문단이 모든 열 제목에 복사되던 문제 (2026000571 28쪽).
- 100자 넘는 표 맨 앞 제목 행(쪽 하나 분량의 문단이 든 테두리 칸)은 표 제목이 아니라 표 앞
  본문 줄로 돌려 제목 판정을 받게 한다. 그 칸이 표 내용을 되풀이하는 부분은 버린다
  (split_leading_text_rows). 짧은 제목 행도 이어 붙인 표 캡션이 150자
  (chunking.TABLE_CAPTION_MAX_CHARS)를 넘게 되면 본문 줄로 돌린다: 캡션은 표 청크마다
  반복되므로 짧게 두고, 긴 제목 글은 표 앞 글 블록에 한 번만 싣는다. 돌린 줄이 새 제목이 되어
  캡션이 바뀌면 바뀐 캡션으로 다시 잰다.
- 모든 칸이 비었거나 공백뿐인 표(장식 선·빈 상자)는 버린다 (is_blank_table, ParseStats에 센다).
  세종 15건 중 12건이 이런 표 1~17개 때문에 게시 전 검증(empty_table)에서 막혔다.
- 제목 행을 뺀 뒤 값 칸이 하나도 없는 표(한 행짜리 '단지 주요정보 | (분양문의) …' 상자, 머리
  행만 잡힌 표)는 글 블록으로 바꾼다 (table_from_rows). 표로 두면 글이 모두 열·행 제목에
  들어간 '빈 표'가 된다. 표 바로 앞에 제목만 있는 블록(버리는 블록)이 있으면 그 제목 글을
  이 글 블록 앞에 붙인다: 표 캡션이 없으므로 제목 글이 청크 본문에서 사라지지 않게.
- 한 행짜리 표가 강조된 장 제목 상자 자체이면(['1', '공통 유의사항', '']) 표가 아니라 장 제목
  줄로 돌린다 (_split_heading_rows).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from os import PathLike
from typing import Any

from housing_rag.domain import BlockKind, ParsedBlock, TableData
from housing_rag.ingest.chunking import TABLE_CAPTION_MAX_CHARS, serialize_table

_ROMAN = "ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩ"
_HANGUL = "가나다라마바사아자차카타파하"
_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"

EMPHASIS_PT = 1.5  # 첫 글자가 본문 크기보다 이만큼 이상 크면 강조 줄

_ROOT = "root"
_BULLETS = "■▣"
_ROMAN_RE = re.compile(rf"^([{_ROMAN}])(?:\.|\s|$)")
_SECTION_RE = re.compile(r"^(\d{1,2})\s+(?=[가-힣])")  # 강조된 줄에만 쓴다
_LOOSE_ARABIC_RE = re.compile(r"^(\d{1,2})\s+(?=[가-힣「『])")  # 열린 '1.' 목록 안에서만 쓴다
# (종류, 정규식). group(1)은 번호 글자.
_NUMBERED: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("arabic", re.compile(r"^(\d{1,2})\.(?!\d)")),
    ("hangul", re.compile(rf"^([{_HANGUL}])\.(?:\s|$)")),
    ("paren", re.compile(r"^\((\d{1,2})\)")),
    ("circled", re.compile(rf"^([{_CIRCLED}])")),
)

_TABLE_MARKER = re.compile(r"^⟦TABLE:(\d+)⟧$")
_PAGE_NUMBER = re.compile(r"^[-–]\s*\d{1,4}\s*[-–]$")  # 쪽 번호 줄 '- 12 -'
_MAX_HEADING_CHARS = 100
SENTENCE_HEADING_CHARS = 60  # 이보다 길고 '다.'로 끝나는 번호 줄은 목록 제목이 아니라 문장
STATEMENT_TITLE_CHARS = 30  # 문장인 목록 첫 항목의 제목 글(heading·캡션)은 이만큼만 쓴다
_SENTENCE_END = re.compile(r"[다요]\.[\s)\]]*$")
# 청약홈 공고 1쪽 '※ 단지 주요정보' 상자: 정정 안내 상자가 여기서 끝난다
_BOX_END = re.compile(r"^※?\s*단지\s*주요\s*정보")
_LONE_MARK = re.compile(r"^[※■▣□◆◇○●•·Ÿ▶▷►*-]$")  # 글 없이 기호만 있는 줄


def table_marker(index: int) -> str:
    """페이지 텍스트 안에서 표 위치를 표시하는 줄. split_items가 이 자리에 표 블록을 넣는다."""
    return f"⟦TABLE:{index}⟧"


@dataclass(frozen=True)
class PageLine:
    """한 줄과 글자 크기(pt). 0이면 모른다."""

    text: str
    size: float = 0.0  # 줄에서 가장 많은 글자의 크기
    lead_size: float = 0.0  # 첫 글자(번호·글머리표)의 크기

    @property
    def styled(self) -> bool:
        return self.size > 0


Page = str | Sequence[PageLine]


def _as_lines(page: Page) -> list[PageLine]:
    if isinstance(page, str):
        return [PageLine(raw.strip()) for raw in page.splitlines()]
    return [replace(line, text=line.text.strip()) for line in page]


def body_font_size(pages: Sequence[Sequence[PageLine]]) -> float:
    """글자 수가 가장 많은 크기. 같으면 작은 크기. 크기를 아는 줄이 없으면 0."""
    weights: Counter[float] = Counter()
    for lines in pages:
        for line in lines:
            if line.styled and not _TABLE_MARKER.match(line.text):
                weights[line.size] += len(line.text)
    if not weights:
        return 0.0
    return max(weights.items(), key=lambda kv: (kv[1], -kv[0]))[0]


# ---------------------------------------------------------------------------
# 제목 판정
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Candidate:
    """번호·글머리표 무늬로 본 제목 후보. 순서 규칙은 아직 보지 않았다."""

    kind: str  # _ROOT, 'arabic', 'hangul', 'paren', 'circled', '■', '▣'
    emphasized: bool
    ordinal: int  # 글머리표는 0
    token: str


def _ordinal(kind: str, token: str) -> int:
    if kind == "hangul":
        return _HANGUL.index(token) + 1
    if kind == "circled":
        return _CIRCLED.index(token) + 1
    return int(token)


def _heading_candidate(line: PageLine, body_size: float) -> _Candidate | None:
    text = line.text
    emphasized = line.styled and body_size > 0 and line.lead_size >= body_size + EMPHASIS_PT
    m = _ROMAN_RE.match(text)
    if m:
        return _Candidate(_ROOT, emphasized, _ROMAN.index(m.group(1)) + 1, m.group(1))
    if emphasized:
        m = _SECTION_RE.match(text)
        if m:
            return _Candidate(_ROOT, True, int(m.group(1)), m.group(1))
    # 글머리표·번호만 있는 줄('1.' 한 줄, 작은 글씨 조각)은 제목이 아니다
    if text[:1] and text[0] in _BULLETS:
        return _Candidate(text[0], emphasized, 0, text[0]) if text[1:].strip() else None
    for kind, pattern in _NUMBERED:
        m = pattern.match(text)
        if m:
            if not text[m.end() :].strip():
                return None
            return _Candidate(kind, emphasized, _ordinal(kind, m.group(1)), m.group(1))
    return None


@dataclass(frozen=True)
class _Heading:
    kind: str
    emphasized: bool
    ordinal: int
    label: str
    line: str  # heading·표 캡션에 쓰는 제목 글 (잘린 것일 수 있다)
    text: str  # 원문 줄 전체: 블록 본문의 첫 줄이 된다 (글이 잘려 사라지지 않게)

    @property
    def cut(self) -> bool:
        """제목 글이 원문 줄보다 짧다(잘렸다): 원문 줄은 본문으로 따로 남겨야 한다."""
        return self.line != self.text


def _is_body_list(h: _Heading) -> bool:
    """본문 크기 번호 목록('1.' '가.' '(1)' '①')인지. 장·강조 소제목·글머리표는 아니다."""
    return h.kind not in (_ROOT, *_BULLETS) and not h.emphasized


def _outranks(c: _Candidate, h: _Heading) -> bool:
    """후보 c가 열린 제목 h보다 높은 순위라 h를 닫고 그 위에서 자리를 찾아야 하는지.

    - ■/▣는 본문 크기 번호 목록을 닫는다 (목록은 ■/▣의 부모가 될 수 없다).
    - 강조된 '1.' 번호 소제목('1. 공급규모')은 본문 크기 제목(■/▣·번호 목록)을 모두 닫는다
      (큰 글씨 소제목이 앞 소제목의 본문 목록이나 ■ 아래로 들어가지 않게). 강조된 '①' '가.'
      '(1)'은 닫지 않는다: 첫 글자만 큰 기호(크게 그린 원문자)가 ■를 닫고 뒤 ■들의 부모가
      되지 않게 한다 (실제 공고 86건에 강조된 '①' '가.' '(1)' 소제목은 없었다).
    장은 늘 맨 위로 돌아가므로 여기서 보지 않는다.
    """
    if c.kind in _BULLETS:
        return _is_body_list(h)
    if c.emphasized and c.kind == "arabic":
        return h.kind != _ROOT and not h.emphasized
    return False


@dataclass
class ParseStats:
    """파싱 중 버리거나 바꾼 것의 수 (점검·지표용). split_items가 채운다."""

    empty_tables_dropped: int = 0  # 모든 칸이 비어 있어 버린 장식 표
    title_rows_to_text: int = 0  # 표 제목 행이 길어 표 앞 본문 줄로 돌린 표 수
    sentence_headings: int = 0  # 번호·글머리표가 있지만 문장인 줄 (본문으로 두거나 제목을 줄임)
    tables_seen: int = 0  # 표 마커 수 (pdfplumber가 찾은 표)
    tables_to_text: int = 0  # 값 칸이 없어 글 블록으로 바꾼 표

    @property
    def tables_kept(self) -> int:
        """표 블록으로 남은 표 수 (쪽을 넘어 합쳐진 표는 따로 센다)."""
        return self.tables_seen - self.empty_tables_dropped - self.tables_to_text


def is_blank_table(rows: Sequence[Sequence[str | None]]) -> bool:
    """모든 칸이 비었거나(None, '') 공백뿐인 표: 장식 선·빈 상자가 만든 표."""
    return not any(c is not None and str(c).strip() for row in rows for c in row)


@dataclass(frozen=True)
class _OpenTable:
    """마지막으로 넣은 표 블록. 다음 쪽 맨 앞의 표가 이 표의 이어짐인지 판단할 때 쓴다."""

    rows: list[list[str | None]]
    page: int
    end_page: int
    prefix: str = ""  # 표가 글 블록이 될 때 앞에 붙인 제목 글 (이어 붙여 다시 만들 때 쓴다)


@dataclass
class _Splitter:
    document_id: str
    tables: Sequence[Sequence[Sequence[str | None]]]
    body_size: float = 0.0
    blocks: list[ParsedBlock] = field(default_factory=list)
    stack: list[_Heading] = field(default_factory=list)
    last_root: int = 0  # 크기를 모르는 로마 숫자 장의 '다음 번호' 판정용
    used_paths: set[str] = field(default_factory=set)
    lines: list[str] = field(default_factory=list)
    page: int = 1  # 지금 모으는 텍스트 블록의 시작 쪽
    last_page: int = 1  # 지금 모으는 텍스트 블록에 글이 있는 마지막 쪽
    has_body: bool = False
    open_table: _OpenTable | None = None  # blocks[-1]이 표이고 그 뒤로 글이 없을 때만 있음
    stats: ParseStats = field(default_factory=ParseStats)
    pending_mark: str = ""  # 글 없이 떨어져 나온 '※' 같은 기호: 다음 본문 줄 앞에 붙인다

    @property
    def in_preamble(self) -> bool:
        """첫 장 제목 앞(머리말·정정 안내 상자)인지."""
        return self.last_root == 0 and not any(h.kind == _ROOT for h in self.stack)

    def _is_statement(self, c: _Candidate, text: str) -> bool:
        """번호·글머리표가 붙었지만 제목이 아니라 문장인 줄.

        - 머리말의 '▣ 2022년 12월 9일자 … 정정 공고합니다.' 같은 정정 안내 문장 (■/▣).
          제목으로 두면 뒤의 정정 항목(■)과 본문 전체가 그 아래로 들어간다. match가 본문으로 둔다.
        - 새 본문 목록을 여는 SENTENCE_HEADING_CHARS(60자) 넘는 '…다.' 문장 ('① … 합니다.').
          match는 이 줄을 목록 첫 항목(경계)으로 두되 제목 글만 줄인다. 이미 열린 목록의 다음
          번호는 문장으로 보지 않는다 (그대로 제목).
        ■/▣ 항목(공통 유의사항의 '■ … 바랍니다.')은 문장이어도 항목 경계로 둔다: 정정공고가
        항목 단위('12-■3')로 대체하므로 경계를 지우면 안 된다.
        """
        if not _SENTENCE_END.search(text):
            return False
        if c.kind in _BULLETS:
            return self.in_preamble and "정정" in text
        if c.kind == _ROOT or c.emphasized or len(text) <= SENTENCE_HEADING_CHARS:
            return False
        return not any(h.kind == c.kind and not h.emphasized for h in self.stack)

    def close_box(self) -> None:
        """모은 글을 블록으로 내고 머리말에 열린 제목(정정 안내 상자 항목)을 닫는다.

        뒤 블록이 '(변경후)' 항목을 물려받지 않게 한다 (모듈 설명 '정정 안내 상자의 끝').
        """
        self.flush(keep_heading_only=True)
        self.stack = []
        self.open_table = None

    @property
    def item_no(self) -> str:
        return "-".join(h.label for h in self.stack)

    @property
    def heading(self) -> str:
        return " > ".join(h.line for h in self.stack)

    def match(self, line: PageLine) -> tuple[_Heading, int] | None:
        """line이 제목이면 (제목, 스택에서 남길 부모 수). 아니면 None."""
        c = _heading_candidate(line, self.body_size) or self._loose_arabic(line)
        if c is None:
            return None
        text = line.text
        title = text[:_MAX_HEADING_CHARS]
        if c.kind == _ROOT:
            if (line.styled and not c.emphasized) or (
                not line.styled and c.ordinal != self.last_root + 1
            ):
                return None
            return _Heading(_ROOT, c.emphasized, c.ordinal, c.token, title, text), 0
        statement = self._is_statement(c, text)
        if statement and c.kind in _BULLETS:
            self.stats.sentence_headings += 1
            return None  # 머리말 정정 안내 문장: 본문
        if statement:  # 목록을 여는 긴 문장: 경계는 두고 제목 글만 줄인다 (모듈 설명)
            title = text[:STATEMENT_TITLE_CHARS].rstrip() + "…"

        # 순위 제약: 낮은 순위의 열린 제목은 높은 순위 제목의 부모가 될 수 없다 (_outranks)
        scope = len(self.stack)
        while scope and _outranks(c, self.stack[scope - 1]):
            scope -= 1
        depth = next(
            (
                i
                for i, h in enumerate(self.stack[:scope])
                if h.kind == c.kind and h.emphasized == c.emphasized
            ),
            None,
        )
        previous = self.stack[depth].ordinal if depth is not None else 0
        if c.kind in _BULLETS:
            ordinal, label = previous + 1, f"{c.kind}{previous + 1}"
        else:
            if c.ordinal != previous + 1 and not c.emphasized:
                return None
            ordinal, label = c.ordinal, f"({c.token})" if c.kind == "paren" else c.token
        if statement:
            self.stats.sentence_headings += 1
        keep = depth if depth is not None else scope
        return _Heading(c.kind, c.emphasized, ordinal, label, title, text), keep

    def _loose_arabic(self, line: PageLine) -> _Candidate | None:
        """마침표가 빠진 'N 글' 줄을 열린 본문 '1.' 목록의 다음 번호로 본다 (원문 오기 '3 선순위').

        가장 안쪽 본문 목록들 가운데 '1.' 목록이 열려 있고 N이 그 직전 번호 + 1일 때만 인정한다.
        아니면 한 번의 오기로 목록이 끝나 뒤 번호(4.~22.)가 모두 한 블록 본문에 남는다.
        """
        m = _LOOSE_ARABIC_RE.match(line.text)
        if m is None:
            return None
        for h in reversed(self.stack):
            if not _is_body_list(h):
                return None
            if h.kind == "arabic":
                n = int(m.group(1))
                return _Candidate("arabic", False, n, m.group(1)) if n == h.ordinal + 1 else None
        return None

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

    def on_heading(self, h: _Heading, keep: int, page: int) -> None:
        # 바로 아래 하위 제목이 오면 제목만 있는 상위 블록은 버린다 (제목은 하위 heading에 남는다)
        is_child = bool(self.stack) and keep == len(self.stack)
        self.flush(keep_heading_only=not is_child)
        parent = self.stack[:keep]
        prefix = "".join(f"{p.label}-" for p in parent)
        label, n = h.label, 1
        while prefix + label in self.used_paths:
            n += 1
            label = f"{h.label}#{n}"
        self.used_paths.add(prefix + label)
        self.stack = [*parent, replace(h, label=label)]
        if h.kind == _ROOT:
            self.last_root = h.ordinal
        self.lines = [h.text]
        # 잘린 제목 줄은 원문 줄 전체가 본문이다: 하위 제목이 바로 와도 블록을 버리지 않는다
        self.has_body = h.cut
        self.page = self.last_page = page
        self.open_table = None
        self.pending_mark = ""

    def _table_block(
        self,
        rows: Sequence[Sequence[str | None]],
        page: int,
        end_page: int | None,
        prefix: str = "",
    ) -> ParsedBlock:
        """표 블록. 표가 글 블록이 되면 prefix(버려질 제목만 있는 블록의 글)를 앞에 붙인다."""
        caption = self.stack[-1].line if self.stack else ""
        block = table_from_rows(rows, page, self.document_id, self.item_no, caption, end_page)
        if block.kind is BlockKind.TEXT and prefix:
            block = replace(block, text=f"{prefix}\n{block.text}" if block.text else prefix)
        return replace(block, heading=self.heading)

    def _move_title_rows(self, rows: list[list[str | None]], page: int) -> list[list[str | None]]:
        """긴 제목 행을 표 앞 본문 줄로 돌린다 (split_leading_text_rows). 돌린 줄이 새 제목이
        되면 캡션이 바뀌므로, 바뀐 캡션으로 다시 재어 150자를 넘는 제목 행을 더 돌린다."""
        moved = False
        for _ in range(_MAX_HEADER_ROWS + len(rows)):  # 돌릴 때마다 행이 줄어 끝난다
            caption = self.stack[-1].line if self.stack else ""
            text_lines, rows = split_leading_text_rows(rows, caption)
            if not text_lines:
                break
            moved = True
            for text in text_lines:  # 표 위 본문으로 돌린 제목 행: 제목 판정도 받는다
                self.feed(PageLine(text), page)
        if moved:
            self.stats.title_rows_to_text += 1
        return rows

    def on_table(self, index: int, page: int) -> None:
        rows = [list(r) for r in self.tables[index]] if index < len(self.tables) else []
        self.stats.tables_seen += 1
        if is_blank_table(rows):
            # 장식 표: 블록을 만들지 않는다. 글이 없으므로 앞 표의 이어짐(open_table)도 그대로 둔다
            self.stats.empty_tables_dropped += 1
            return
        rows = self._move_title_rows(rows, page)
        self.pending_mark = ""
        first_row = next((r for r in rows if any(c and str(c).strip() for c in r)), [])
        first_text = " ".join(str(c).strip() for c in first_row if c and str(c).strip())
        if self.in_preamble and _BOX_END.match(first_text):  # '※' | '단지 주요정보' 칸도 본다
            self.close_box()
        prev = self.open_table
        if (
            prev is not None
            and not self.lines  # 앞 표 뒤로 글이 없었다
            and page == prev.end_page + 1
            and is_table_continuation(prev.rows, rows)
        ):
            merged = prev.rows + drop_repeated_header(prev.rows, rows)
            was_text = self.blocks[-1].kind is BlockKind.TEXT
            self.blocks[-1] = self._table_block(merged, prev.page, page, prev.prefix)
            if was_text and self.blocks[-1].kind is BlockKind.TABLE:
                self.stats.tables_to_text -= 1
            self.open_table = _OpenTable(merged, prev.page, page, prev.prefix)
            return

        # 제목만 있는 블록은 버린다(제목은 표 캡션·heading에 남는다). 다만 표가 글 블록이 되면
        # 캡션이 없으므로 제목 글을 그 글 블록 앞에 붙인다
        prefix = "" if self.has_body else "\n".join(self.lines).strip()
        self.flush(keep_heading_only=False)
        block = self._table_block(rows, page, None, prefix)
        if block.kind is BlockKind.TEXT:
            self.stats.tables_to_text += 1
        self.blocks.append(block)
        # 값 칸 없이 글 블록이 된 표(쪽 끝의 머리 행만 잡힌 표)도 다음 쪽 이어짐을 받는다.
        # 한 열짜리 상자는 is_table_continuation이 이어짐으로 보지 않는다
        self.open_table = _OpenTable(rows, page, page, prefix) if rows else None

    def on_line(self, line: str, page: int) -> None:
        if not self.lines:
            self.page = page
        if self.pending_mark:
            line, self.pending_mark = f"{self.pending_mark} {line}", ""
        self.lines.append(line)
        self.last_page = page
        self.has_body = True
        self.open_table = None

    def feed(self, line: PageLine, page: int) -> None:
        """표 마커가 아닌 줄 하나: 제목이면 새 항목을 열고, 아니면 본문에 붙인다."""
        if not line.text:
            if self.lines:
                self.lines.append("")  # 빈 줄은 문단 경계로 남긴다
            return
        if _PAGE_NUMBER.match(line.text):
            return  # 쪽 번호는 본문이 아니고, 쪽을 넘는 표의 이어짐도 끊지 않는다
        if _LONE_MARK.match(line.text) and not self.lines:
            self._place_lone_mark(line.text, page)
            return
        if self.in_preamble and _BOX_END.match(line.text):
            self.close_box()
        found = self.match(line)
        if found:
            self.on_heading(found[0], found[1], page)
        else:
            self.on_line(line.text, page)

    def _place_lone_mark(self, mark: str, page: int) -> None:
        """글 없이 기호만 있는 줄('※'): 혼자 블록이 되지 않게 한다.

        바로 앞이 같은 쪽의 표에서 나온 글 블록이면(표 옆에 떨어진 '※' + '단지 주요정보' 상자)
        그 블록 앞에 붙이고, 아니면 다음 본문 줄 앞에 붙인다 (표·제목이 먼저 오면 버린다).
        """
        last = self.blocks[-1] if self.blocks else None
        if (
            self.open_table is not None
            and last is not None
            and last.kind is BlockKind.TEXT
            and last.page == page
        ):
            self.blocks[-1] = replace(last, text=f"{mark} {last.text}")
            return
        self.pending_mark = mark


def split_items(
    page_texts: Sequence[Page],
    document_id: str = "",
    tables: Sequence[Sequence[Sequence[str | None]]] = (),
    page_numbers: Sequence[int] | None = None,
    stats: ParseStats | None = None,
) -> list[ParsedBlock]:
    """페이지별 줄을 항목 블록으로 나눈다. page는 블록이 시작한 페이지(1부터).

    쪽은 문자열(크기 모름) 또는 PageLine 목록이다.
    table_marker(i) 줄은 tables[i]를 표 블록으로 바꿔 그 자리에 넣는다.
    page_numbers는 각 쪽의 원문 쪽 번호다 (일부 쪽만 파싱할 때). 없으면 1, 2, 3, ….
    stats를 주면 버린 장식 표 수 등을 거기에 더한다.
    """
    pages = [_as_lines(p) for p in page_texts]
    numbers = list(page_numbers) if page_numbers is not None else range(1, len(pages) + 1)
    if len(numbers) != len(pages):
        raise ValueError("page_numbers는 쪽 수와 같아야 합니다")
    s = _Splitter(
        document_id=document_id,
        tables=tables,
        body_size=body_font_size(pages),
        stats=stats if stats is not None else ParseStats(),
    )
    for page_no, lines in zip(numbers, pages, strict=True):
        for line in lines:
            marker = _TABLE_MARKER.match(line.text)
            if marker:
                s.on_table(int(marker.group(1)), page_no)
            else:
                s.feed(line, page_no)
    s.flush(keep_heading_only=True)
    return s.blocks


# ---------------------------------------------------------------------------
# 표
# ---------------------------------------------------------------------------

_MAX_HEADER_ROWS = 3
_MAX_SPAN_HEADER_CHARS = 60  # 병합된 첫 머리 칸 글을 옆 열로 이어 줄 최대 길이
_MAX_CAPTION_ROW_CHARS = 100  # 이보다 긴 제목 행은 표 제목이 아니라 표 위 본문으로 돌린다


def _clean_cell(value: str | None) -> str | None:
    return None if value is None else " ".join(str(value).split())


def _clean_rows(rows: Sequence[Sequence[str | None]]) -> list[list[str | None]]:
    """칸 공백 정리, 전부 빈 행 제거, 짧은 행은 None으로 채워 너비를 맞춘다.

    모든 행에서 비어 있는(None 또는 '') 열은 뺀다 (행 제목 열인 첫 열은 남긴다). pdfplumber는
    표 오른쪽에 빈 열('')을 하나 더 잡기도 하는데, 그러면 전폭 문단 행이 제목 행으로 보이지 않는다.
    """
    cleaned = [[_clean_cell(c) for c in row] for row in rows]
    cleaned = [row for row in cleaned if any(c for c in row)]
    width = max((len(r) for r in cleaned), default=0)
    padded = [row + [None] * (width - len(row)) for row in cleaned]
    keep = [c for c in range(width) if c == 0 or any(row[c] for row in padded)]
    if len(keep) == width:
        return padded
    return [[row[c] for c in keep] for row in padded]


def _is_title_row(row: Sequence[str | None]) -> bool:
    """첫 칸에만 글이 있고 나머지가 병합(None)된 행: 표 위에 붙은 제목 줄.

    나머지 칸의 빈 칸('')·공백 칸은 None과 같이 '글 없음'으로 본다. 전폭 문단 행 뒤에 빈 열('')이
    붙어도([글, None, None, None, None, None, '']) 제목 행이다. 다만 병합 칸(None)이 하나도 없으면
    ([글, '', ''] = 값이 빈 데이터 행) 제목 행으로 보지 않는다.
    """
    rest = row[1:]
    return (
        len(row) > 1
        and bool(row[0] and str(row[0]).strip())
        and all(c is None or not str(c).strip() for c in rest)
        and any(c is None for c in rest)
    )


def _span_owners(row: Sequence[str | None], horizontal: bool) -> list[int | None]:
    """칸마다 그 칸을 덮는 셀의 시작 열.

    horizontal이면 None 칸을 왼쪽 셀이 가로로 이어진 것으로 본다 (첫 머리 행). 아니면 None 칸은
    위 셀이 세로로 이어진 것으로 보고 None으로 둔다 (아래 머리 행: 가로·세로 병합을 구분할 수
    없으므로 하위 제목 칸만 셀로 친다).
    """
    owners: list[int | None] = []
    for c, value in enumerate(row):
        if value is not None:
            owners.append(c)
        else:
            owners.append(owners[-1] if horizontal and owners else None)
    return owners


def _continues_header(header: Sequence[Sequence[str | None]], row: Sequence[str | None]) -> bool:
    """row가 머리 행의 아래 단(하위 열 제목)인지.

    왼쪽 위 칸이 세로로 병합되어(row[0]이 비었다) 이어지고, row의 글 칸이 모두 위 머리 행에서
    가로로 병합된 셀(2칸 이상) 아래에 있을 때만 그렇다. 예: '공급세대수'(3칸 병합) 아래
    '일반 | 특별 | 계'. 위 칸이 비어(None) 있으면 그 위 행을 본다.
    """
    if row[0]:
        return False
    text_cols = [c for c in range(1, len(row)) if row[c]]
    if not text_cols:
        return False
    owners = [_span_owners(h, horizontal=(i == 0)) for i, h in enumerate(header)]
    for c in text_cols:
        width = 0
        for owner_row in reversed(owners):
            owner = owner_row[c]
            if owner is not None:
                width = owner_row.count(owner)
                break
        if width < 2:
            return False
    return True


def header_row_count(rows: Sequence[Sequence[str | None]]) -> int:
    """정리된 rows(_clean_rows 결과)의 머리 행 수 (1 ~ _MAX_HEADER_ROWS). 데이터 행 1개는 남긴다."""
    h = 1
    while h < min(len(rows) - 1, _MAX_HEADER_ROWS) and _continues_header(rows[:h], rows[h]):
        h += 1
    return h


def is_table_continuation(
    previous: Sequence[Sequence[str | None]], following: Sequence[Sequence[str | None]]
) -> bool:
    """열 수가 같은(2열 이상) 표이고, 뒤 표가 자기 제목 행으로 시작하지 않는지.
    쪽·사이 글 조건은 호출하는 쪽(split_items)이 본다."""
    prev, nxt = _clean_rows(previous), _clean_rows(following)
    if not prev or not nxt:
        return False
    return len(prev[0]) == len(nxt[0]) > 1 and not _is_title_row(nxt[0])


def drop_repeated_header(
    previous: Sequence[Sequence[str | None]], following: Sequence[Sequence[str | None]]
) -> list[list[str | None]]:
    """이어진 표의 앞 행들이 앞 표의 머리 행들과 같으면(쪽마다 반복된 머리) 뺀 행들."""
    prev, nxt = _clean_rows(previous), _clean_rows(following)
    repeated = 0
    while repeated < min(len(prev), len(nxt), _MAX_HEADER_ROWS) and prev[repeated] == nxt[repeated]:
        repeated += 1
    return nxt[repeated:]


_FRAME_WORD_SHARE = 0.7  # 낱말의 이만큼 이상이 표 안 낱말이면 표 내용을 되풀이한 줄로 본다


def _text_before_repeated_table(
    lines: Sequence[str], rest: Sequence[Sequence[str | None]]
) -> list[str]:
    """긴 제목 행의 줄들 가운데 표 내용 되풀이 앞까지만 남긴다.

    표 전체를 감싼 테두리 칸이 첫 행으로 잡히면 그 칸 글은 표 위 글 + 표 내용(줄 단위로 섞임)이다
    (2026000323 8쪽 공급금액 표: 4,958자 첫 칸, 2025000563 52쪽: 안내 문단 + '▣ 시스템 에어컨…'
    제목 + 표). 낱말(2자 이상)의 70% 이상이 나머지 행에도 있는 첫 줄(■/▣ 줄 제외)부터
    끝까지가 대체로(낱말 70% 이상) 표 낱말이면 그 앞 줄만 돌려준다. 아니면(표 위 안내 문단)
    줄을 모두 돌려준다.
    """
    table_words = {w for row in rest for c in row if c for w in c.split() if len(w) >= 2}

    def share(words: list[str]) -> float:
        return sum(w in table_words for w in words) / len(words) if words else 0.0

    def words_of(text: str) -> list[str]:
        return [w for w in text.split() if len(w) >= 2]

    # ■/▣ 제목 줄은 표 낱말과 겹쳐도('■ 생애최초 특별공급 자격 …') 되풀이의 시작으로 보지 않는다
    start = next(
        (
            k
            for k, ln in enumerate(lines)
            if ln[:1] not in _BULLETS and share(words_of(ln)) >= _FRAME_WORD_SHARE
        ),
        None,
    )
    if start is None:
        return list(lines)
    tail = [w for ln in lines[start:] for w in words_of(ln)]
    return list(lines[:start]) if share(tail) >= _FRAME_WORD_SHARE else list(lines)


def split_leading_text_rows(
    rows: Sequence[Sequence[str | None]],
    caption: str = "",
) -> tuple[list[str], list[list[str | None]]]:
    """표 맨 앞의 긴 제목 행을 떼어 본문 줄로 돌려준다: (줄, 남은 행).

    전폭 칸 하나에 문단이나 쪽 하나 분량의 글이 들어 있으면 표 제목이 아니다. 표 제목으로 두면
    표 조각마다 반복되고, 그 안의 '▣ 추가 선택품목' 같은 제목도 제목 판정을 받지 못한다.
    - _MAX_CAPTION_ROW_CHARS(100자)를 넘는 제목 행은 본문 줄로 돌린다. 표 내용을 되풀이하는
      테두리 칸이면 되풀이 부분은 버린다(_text_before_repeated_table).
    - 짧은 제목 행도, caption(표가 붙을 제목 줄)과 앞 제목 행들에 이어 붙인 표 캡션이
      TABLE_CAPTION_MAX_CHARS(150자)를 넘게 되면 본문 줄로 돌린다. 표 캡션은 청크마다
      반복되므로 짧게 두고, 긴 제목 글은 표 앞 글 블록에 한 번만 싣는다.
    나머지 짧은 제목 행은 그대로 둔다(표 제목).
    """
    raw = [list(r) for r in rows if any(_clean_cell(c) for c in r)]
    cleaned = _clean_rows(raw)  # 빈 행을 이미 뺐으므로 raw와 행 순서가 같다
    lines: list[str] = []
    kept: list[list[str | None]] = []
    titles = [caption] if caption else []
    i = 0
    while len(cleaned) - i > 1 and _is_title_row(cleaned[i]):
        title = cleaned[i][0] or ""
        if len(title) <= _MAX_CAPTION_ROW_CHARS:
            if len(" / ".join([*titles, title])) <= TABLE_CAPTION_MAX_CHARS:
                kept.append(raw[i])
                titles.append(title)
            else:
                lines.append(title)
        else:
            source = next(str(c) for c in raw[i] if c and str(c).strip())
            own = [ln.strip() for ln in source.splitlines() if ln.strip()]
            lines.extend(_text_before_repeated_table(own, cleaned[i + 1 :]))
        i += 1
    if not lines and len(kept) == i:
        return [], [list(r) for r in rows]
    return lines, kept + raw[i:]


def table_from_rows(
    rows: Sequence[Sequence[str | None]],
    page: int,
    document_id: str,
    item_no: str,
    caption: str = "",
    end_page: int | None = None,
) -> ParsedBlock:
    """pdfplumber 표(list of rows) → 행·열 제목이 붙은 표 블록.

    pdfplumber 행에서 None은 '그 자리에서 시작하는 셀이 없다'(병합된 칸), ''는 빈 셀이다.

    - 맨 앞의 제목 행(첫 칸만 있고 나머지가 병합)은 표 제목으로 보고 caption 뒤에 ' / '로 붙인다.
      split_items는 긴 제목 행을 미리 본문으로 돌리므로(split_leading_text_rows) 여기에는
      짧은 제목 행만 온다.
    - 머리 행: 첫 행. 그 아래 행이 하위 열 제목이면(header_row_count) 3행까지 머리로 본다.
    - 열 제목: 첫 머리 행의 병합 칸(None)은 왼쪽 셀 글을 이어받는다(왼쪽 위 모서리 칸 포함).
      왼쪽 글이 _MAX_SPAN_HEADER_CHARS(60자)보다 길면 열 제목이 아니라 문단이라 잇지 않는다.
      아래 머리 행의 글을 공백으로 이어 붙인다. 예: '공급세대수 일반'.
      그래도 비면 왼쪽 열 제목을 이어받고, 맨 앞이면 '열{n}' (PDF에 제목 글이 정말 없을 때).
      같은 열 제목이 반복되면 '(2)', '(3)'을 붙여 구분한다.
    - 첫 열 = 행 제목. 왼쪽 위 칸(머리 행들의 첫 칸 글, 예: '구분')은 행 제목 열의 이름으로
      TableData.row_header_label에 둔다 (비어 있으면 "").
    - 병합된 행 제목(None 또는 빈 칸)은 윗행 제목을 이어받는다. 맨 위면 '행{n}'.
    - 값 칸의 None은 빈 문자열로 둔다 (가로·세로 병합을 구분할 수 없어 값을 지어내지 않는다).
    - 모든 칸이 비어 있는 행은 버린다.
    - 열이 하나뿐인 표(※ 유의사항 상자 등)는 행·열 제목 구조가 없으므로 텍스트 블록으로
      바꾼다. 표로 두면 첫 행이 열 제목, 첫 열이 행 제목이 되어 값 칸이 0개인 '빈 표'가
      되고, 첫 줄(상자 제목)도 사라진다.
    - 제목 행을 뺀 뒤 값 칸이 하나도 없는 표(한 행짜리 상자 '(분양문의) | 1866-2122', 머리 행만
      잡힌 표)도 같은 이유로 텍스트 블록으로 바꾼다. 행마다 글 칸을 ' | '로 잇는다.
    """
    cleaned = _clean_rows(rows)
    width = len(cleaned[0]) if cleaned else 0
    end_page = None if end_page == page else end_page

    def as_text(lines: Sequence[str]) -> ParsedBlock:
        return ParsedBlock(
            document_id=document_id,
            page=page,
            kind=BlockKind.TEXT,
            item_no=item_no,
            heading=caption,
            text="\n".join(ln for ln in lines if ln),
            end_page=end_page,
        )

    if width == 1:
        return as_text([row[0] or "" for row in cleaned])

    all_rows = list(cleaned)
    titles: list[str] = []
    while len(cleaned) > 1 and _is_title_row(cleaned[0]):
        titles.append(cleaned.pop(0)[0] or "")
    if cleaned and not any(c for row in cleaned[header_row_count(cleaned) :] for c in row[1:]):
        # 값 칸이 하나도 없는 표(한 행짜리 '(분양문의) | 1866-2122' 상자, 제목 행 + 한 행,
        # 머리 행만 잡힌 표, 행 제목만 있는 표): 표로 두면 글이 모두 열·행 제목에만 들어간
        # '빈 표'가 된다. 행마다 글 칸을 ' | '로 이은 줄로 둔다
        return as_text([" | ".join(c for c in row if c) for row in all_rows])
    table_caption = " / ".join(t for t in [caption, *titles] if t)

    columns: list[str] = []
    rows_out: list[str] = []
    cells: list[tuple[str, ...]] = []
    row_header_label = ""
    if cleaned:
        h = header_row_count(cleaned)
        header = cleaned[:h]
        top: list[str | None] = []  # 첫 머리 행, 병합 칸은 왼쪽 글을 이어받음
        for value in header[0]:
            left = top[-1] if top else None
            # 긴 글(문단)은 열 제목이 아니므로 옆 칸으로 이어 주지 않는다
            carried = left if left and len(left) <= _MAX_SPAN_HEADER_CHARS else None
            top.append(value if value is not None else carried)

        def header_text(c: int) -> str:
            parts: list[str] = [top[c]] if top[c] else []
            for row in header[1:]:
                value = row[c]
                if value and (not parts or parts[-1] != value):
                    parts.append(value)
            return " ".join(parts)

        row_header_label = header_text(0)
        raw_columns: list[str] = []
        for c in range(1, width):
            name = header_text(c) or (raw_columns[-1] if raw_columns else f"열{c}")
            raw_columns.append(name)
        counts: dict[str, int] = {}
        for name in raw_columns:
            counts[name] = counts.get(name, 0) + 1
            columns.append(name if counts[name] == 1 else f"{name}({counts[name]})")

        for r, row in enumerate(cleaned[h:], start=1):
            row_header = row[0] or (rows_out[-1] if rows_out else f"행{r}")
            rows_out.append(row_header)
            cells.append(tuple(c or "" for c in row[1:]))

    table = TableData(
        columns=tuple(columns),
        rows=tuple(rows_out),
        cells=tuple(cells),
        caption=table_caption,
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
    stats: ParseStats = field(default_factory=ParseStats)

    @property
    def ok(self) -> bool:
        return self.error is None


def _center_in(obj: dict[str, Any], box: Sequence[float]) -> bool:
    """객체 중심이 box(x0, top, x1, bottom) 안인지. 오른쪽·아래 경계는 제외 (pdfplumber와 같다)."""
    cx = (obj["x0"] + obj["x1"]) / 2
    cy = (obj["top"] + obj["bottom"]) / 2
    return box[0] <= cx < box[2] and box[1] <= cy < box[3]


def _outside_boxes(boxes: Sequence[tuple[float, float, float, float]]) -> Any:
    """pdfplumber page.filter용: 객체 중심이 어느 표 영역에도 들지 않으면 True."""

    def keep(obj: dict[str, Any]) -> bool:
        if not all(k in obj for k in ("x0", "x1", "top", "bottom")):
            return True
        cx = (obj["x0"] + obj["x1"]) / 2
        cy = (obj["top"] + obj["bottom"]) / 2
        return not any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in boxes)

    return keep


def _table_rows(found: Any, page_chars: Sequence[dict[str, Any]]) -> list[list[str | None]]:
    """pdfplumber 표 → 행 목록. 셀로 잡히지 않은 격자 자리의 글자도 살린다.

    표 선이 일부 빠지면 pdfplumber가 그 자리의 셀을 못 찾아 None을 돌려주는데, 글자는 표 영역
    안이라 본문에서도 빠진다 (실제 공고 1쪽 정정 상자 표의 '비 고' 열이 통째로 사라졌다).
    그래서 None 자리의 격자 칸(열 시작 x ~ 다음 열 시작, 행 시작 top ~ 다음 행 시작)에서
    어느 셀에도 들지 않은 글자를 모아 그 칸 값으로 쓴다. 병합 셀이 덮는 자리는 글자가
    그 셀 안에 있으므로 그대로 None으로 남는다.
    """
    from pdfplumber.utils import extract_text

    rows: list[list[str | None]] = found.extract()
    boxes = list(found.cells)
    if not boxes or all(v is not None for row in rows for v in row):
        return rows
    stray = [
        ch
        for ch in page_chars
        if _center_in(ch, found.bbox) and not any(_center_in(ch, b) for b in boxes)
    ]
    if not stray:
        return rows
    xs = sorted({b[0] for b in boxes}) + [found.bbox[2]]
    ys = sorted({b[1] for b in boxes}) + [found.bbox[3]]
    for r, row in enumerate(rows[: len(ys) - 1]):
        for c in range(min(len(row), len(xs) - 1)):
            if row[c] is not None:
                continue
            grid = (xs[c], ys[r], xs[c + 1], ys[r + 1])
            mine = [ch for ch in stray if _center_in(ch, grid)]
            if mine:
                row[c] = extract_text(mine)
    return rows


def _size_mode(chars: Sequence[dict[str, Any]]) -> float:
    sizes = Counter(round(float(c["size"]), 1) for c in chars if str(c.get("text", "")).strip())
    return max(sizes.items(), key=lambda kv: (kv[1], -kv[0]))[0] if sizes else 0.0


def _split_heading_rows(
    found: Any,
    rows: list[list[str | None]],
    page_chars: Sequence[dict[str, Any]],
    body_size: float,
) -> tuple[list[PageLine], list[list[str | None]], list[PageLine]]:
    """표 맨 위·맨 아래 행이 장 제목이면 표에서 떼어 줄로 돌려준다: (앞 줄, 남은 행, 뒤 줄).

    장 제목 상자가 표 선에 붙어 있으면 pdfplumber가 제목을 표의 행으로 잡는다
    (2024000733 16쪽 '9 | 기타 사항 및 유의 사항'). 그대로 두면 장 하나가 통째로 앞 장에 붙는다.
    행 글을 이은 줄이 강조된(첫 글자가 이 쪽 본문보다 EMPHASIS_PT 이상 큰) 장 제목일 때만 뗀다.
    한 행짜리 표가 장 제목 상자 자체이면(['1', '공통 유의사항', ''], 2025000628·2026000169의 장
    제목 전부) 그 행을 앞 줄로 돌리고 남은 행은 없다. 상자 안 본문 크기의 '1 | 기관추천
    특별공급 (…)' 같은 소상자는 강조가 아니라 표로 남는다.
    """
    cell_tops = sorted({b[1] for b in found.cells})
    if len(cell_tops) != len(rows) or not rows:
        return [], rows, []
    ys = [*cell_tops, found.bbox[3]]
    x0, x1 = found.bbox[0], found.bbox[2]

    def as_heading(r: int) -> PageLine | None:
        text = " ".join(v.strip() for v in rows[r] if v and v.strip())
        band = (x0, ys[r], x1, ys[r + 1])
        chars = sorted(
            (c for c in page_chars if str(c["text"]).strip() and _center_in(c, band)),
            key=lambda c: (round(c["top"]), c["x0"]),
        )
        if not text or not chars:
            return None
        line = PageLine(
            " ".join(text.split()), _size_mode(chars), round(float(chars[0]["size"]), 1)
        )
        c = _heading_candidate(line, body_size)
        return line if c is not None and c.kind == _ROOT and c.emphasized else None

    if len(rows) == 1:
        line = as_heading(0)
        return ([line], [], []) if line is not None else ([], rows, [])
    first, last = 0, len(rows)
    leading: list[PageLine] = []
    trailing: list[PageLine] = []
    while last - first > 1 and (line := as_heading(first)) is not None:
        leading.append(line)
        first += 1
    while last - first > 1 and (line := as_heading(last - 1)) is not None:
        trailing.insert(0, line)
        last -= 1
    return leading, rows[first:last], trailing


MAX_TABLE_COLUMNS = 60  # 실제 공고 표는 20열 안팎. 이보다 넓으면 쪽 테두리·장식 선이 만든 가짜 표


def _contains(outer: Sequence[float], inner: Sequence[float], tol: float = 1.0) -> bool:
    return (
        outer[0] - tol <= inner[0]
        and outer[1] - tol <= inner[1]
        and inner[2] <= outer[2] + tol
        and inner[3] <= outer[3] + tol
    )


def _usable_tables(found_tables: Sequence[Any]) -> list[Any]:
    """표로 쓸 것만 남긴다.

    - 열이 MAX_TABLE_COLUMNS보다 많은 표는 버린다. 옛 공고(2022000054)는 쪽마다 테두리 선이
      쪽 밖까지 이어져 100열이 넘는 '표'가 쪽 전체를 덮는다. 그대로 두면 쪽의 본문이 모두
      그 표 영역으로 빠져 글자 단위로 쪼개진다.
    - 다른 표를 품은 바깥 표(상자 안의 표)는 버린다. 안쪽 표와 내용이 겹치고, 바깥 표의
      나머지 글('[ 청약예금의 예치금액 ]' 같은 상자 제목)은 본문 줄로 남는다.
    """
    kept = [t for t in found_tables if len(t.columns) <= MAX_TABLE_COLUMNS]
    return [
        t
        for t in kept
        if not any(o is not t and o.bbox != t.bbox and _contains(t.bbox, o.bbox) for o in kept)
    ]


def _page_line(line: dict[str, Any]) -> PageLine:
    chars = [c for c in line.get("chars", ()) if str(c.get("text", "")).strip()]
    if not chars:
        return PageLine(line["text"])
    sizes = Counter(round(float(c["size"]), 1) for c in chars)
    size = max(sizes.items(), key=lambda kv: (kv[1], -kv[0]))[0]
    return PageLine(line["text"], size, round(float(chars[0]["size"]), 1))


def _extract_page(page: Any, tables: list[list[list[str | None]]]) -> list[PageLine]:
    """표 영역을 빼고 위에서 아래로 줄을 뽑되, 표 자리에는 마커 줄을 넣는다.

    표 안의 글자만 걸러 낸 페이지(text_page)에서 가로 띠를 잘라 읽는다. 그래서 표와 같은
    높이에 있는 옆 글(곁주, 2단 편집의 다른 단)도 버리지 않고 표 마커 바로 뒤에 넣는다.
    """
    x0, page_top, x1, page_bottom = page.bbox
    found_tables = sorted(_usable_tables(page.find_tables()), key=lambda t: t.bbox[1])
    text_page = page.filter(_outside_boxes([t.bbox for t in found_tables]))

    def band(top: float, bottom: float) -> list[PageLine]:
        cropped = text_page.crop((x0, top, x1, bottom))
        return [_page_line(ln) for ln in cropped.extract_text_lines(return_chars=True)]

    lines: list[PageLine] = []
    cursor = page_top
    page_body = _size_mode(page.chars) if found_tables else 0.0
    for found in found_tables:
        t_top = min(max(found.bbox[1], cursor), page_bottom)
        if t_top > cursor:
            lines.extend(band(cursor, t_top))
        leading, rows, trailing = _split_heading_rows(
            found, _table_rows(found, page.chars), page.chars, page_body
        )
        lines.extend(leading)
        if rows:  # 한 행짜리 장 제목 상자는 제목 줄만 남는다
            lines.append(PageLine(table_marker(len(tables))))
            tables.append(rows)
        lines.extend(trailing)
        t_bottom = min(max(cursor, found.bbox[3]), page_bottom)
        if t_bottom > t_top:
            lines.extend(band(t_top, t_bottom))  # 표 옆 글
        cursor = t_bottom
    if cursor < page_bottom:
        lines.extend(band(cursor, page_bottom))
    return lines


DEFAULT_MAX_PAGES = 500  # 공고 PDF는 보통 수십 쪽. 넘으면 비정상 문서로 보고 격리한다


def parse_pdf(
    path: str | PathLike[str],
    document_id: str,
    max_pages: int | None = DEFAULT_MAX_PAGES,
    pages: Sequence[int] | None = None,
) -> ParseOutcome:
    """PDF 한 건을 파싱한다. 어떤 예외도 밖으로 던지지 않고 error로 돌려준다
    (문서 하나의 실패가 배치 전체를 멈추지 않게).

    max_pages를 넘는 문서는 파싱하지 않고 격리한다 (Spark task가 한 문서에 묶이지 않게).
    시간 제한은 두지 않았다: 필요하면 executor 쪽 task 타임아웃으로 건다.
    pages(1부터)를 주면 그 쪽만 읽는다 (테스트·점검용). 블록의 page는 원문 쪽 번호다.
    빠진 쪽의 제목은 모르므로 item_no는 전체 파싱과 다를 수 있다.
    """
    try:
        import pdfplumber

        lines: list[list[PageLine]] = []
        numbers: list[int] = []
        tables: list[list[list[str | None]]] = []
        with pdfplumber.open(path, pages=list(pages) if pages is not None else None) as pdf:
            if max_pages is not None and len(pdf.pages) > max_pages:
                return ParseOutcome(
                    document_id, [], f"TooManyPages: {len(pdf.pages)}쪽 > 한도 {max_pages}쪽"
                )
            for page in pdf.pages:
                lines.append(_extract_page(page, tables))
                numbers.append(page.page_number)
        stats = ParseStats()
        blocks = split_items(lines, document_id, tables, numbers, stats=stats)
        return ParseOutcome(document_id, blocks, stats=stats)
    except Exception as exc:  # noqa: BLE001 - 격리 대상이므로 모든 예외를 잡는다
        return ParseOutcome(document_id, [], f"{type(exc).__name__}: {exc}")
