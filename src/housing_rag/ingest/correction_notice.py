"""정정 안내 박스: 정정 반영본 1쪽 머리 박스의 추출과 청크 표시.

배경
- 청약홈은 공고마다 최신 파일만 남긴다. 그래서 지난 공고는 처음 보는 문서가 대개 정정
  반영본이다: 정정 내용이 본문에 이미 반영된 전체 공고에, 1쪽 머리에 '무엇을 어떻게
  고쳤는지' 박스가 붙어 있다. 이 문서는 공고의 첫 버전(v1)으로 적재한다 (wiring.load_original,
  validation.is_first_version_reissue).
- 박스의 '변경전' 내용은 지금은 틀린 문구다. 검색이 이를 현재 문구로 인용하면 안 된다.

박스 모양 (세종 실제 PDF 5건에서 확인. 모르는 값은 None으로 두고 추측하지 않는다)
  A. '※ 정정내용 … 오표기되어 2026.08.06. 다음과 같이 정정합니다.' 뒤에
     '■ 입주자모집공고 71p 친환경주택의 성능 수준(변경전)' + 표,
     '■ 입주자모집공고 71p 친환경주택의 성능 수준(변경후)' + 표. 단위 메모('[단위 : 원]')가
     머리 줄 끝에 붙기도 한다. (2026000323, 2026000570, 2026000571)
  B. '▣ 2022년 12월 9일자 … 입주자모집공고를 아래와 같이 정정 공고합니다.' 뒤에
     '■ 플러스 옵션 납부계좌(45p)' + 표처럼 항목 제목(원공고 쪽)만 있고, 변경 전·후는 한 표
     ('기존 | 정정' 열)나 한 문장('기존 : (VAT별도) / 정정 : (VAT포함)')에 함께 있다. (2022000696)
  C. '※ 2025년 11월 21일 입주자모집공고 내용 중 … 아래와 같이 정정합니다.' 뒤에
     '페이지 | 정정 전 | 정정 후' 표 하나. 행마다 항목 하나. (2025000563)
- 안내 문장 변형(전국 정정공고): '아래와 같이 정정하여 공고합니다', '아래와 같이 정정
  공급합니다'(원문 오타), '아래의 내용을 정정 공고하오니'.
- 정정일(correction_date)은 '다음과/아래와 같이 정정' 바로 앞의 날짜나 '정정일: 날짜'에서만
  읽는다. 날짜 뒤 요일('2026.12.04.(금)자로')과 '일자로'('2024.04.30.일자로')는 받는다.
  B·C 문장의 날짜는 원공고 게시일이라 정정일로 쓰지 않는다(None).
  박스에 날짜가 없으면 적재가 수집 기록(manifest)의 정정일을 출처와 함께 채울 수 있다
  (with_source_date, date_source). 화면은 '2022.12.16 정정(파일명 기준)'처럼 출처를 붙인다.
  출처를 밝힐 수 없는 날짜(공고일·수집일)는 쓰지 않는다.
- 정정 사유(reason)는 안내 문장을 그대로(공백만 정리) 싣는다.
- B의 항목 아래 표에 '기존 | 정정' 열(여러 줄 머리가 합쳐진 '금융기관명 기존 | 금융기관명 정정'
  포함)이 있으면 칸 값을 변경 전·후로 싣는다 (2022000696 45p: 농협은행 → KB국민은행).

인용 규칙 (청크 metadata[META_SECTION])
- SECTION_NOTICE  'correction_notice' : 박스 제목·안내 문장·항목 제목(B). 인용 가능.
- SECTION_BEFORE  'correction_before' : 변경전 머리 줄과 내용. **검색에서 뺀다.**
- SECTION_AFTER   'correction_after'  : 변경후 머리 줄과 내용. 인용 가능하되 화면에
  '정정 안내 박스의 변경후 문구'로 표시한다.
- SECTION_MIXED   'correction_mixed'  : 변경 전·후가 한 표·한 문장에 함께 있는 내용(B·C).
  나눌 수 없으므로 변경전과 같이 **검색에서 뺀다.**
  정정 반영본은 본문에 바뀐 문구가 이미 들어 있으므로 박스 내용을 빼도 근거가 사라지지 않는다.
- 박스 밖 청크에는 키를 넣지 않는다. store.retrieval은 NON_CITABLE_SECTIONS를 항상 거른다.

박스 찾기 (analyze_correction_box)
- 1~2쪽(BOX_MAX_PAGE)의 글 블록에서 안내 문장을 찾으면 박스가 있다. 파서가 안내 문장 줄('▣ …')을
  제목으로 삼으면 문장은 아래 블록의 heading에만 남으므로 heading도 본다.
- 정정공고 문서(is_correction=True, 적재는 documents.kind='correction')는 안내 문장이 없어도 박스
  표지가 있으면 박스가 있다. 전국 정정공고 351건 중 118건이 '아래와 같이 정정' 문장 없이 박스를
  두었다 ('■ 정정내용 : …', '입주자모집공고 정정 안내', '…일자로 정정공고 합니다', '[변경 전]').
  원공고에는 쓰지 않는다 (본문의 '기존'·'변경' 낱말로 박스를 지어내지 않게).
- 박스 표지 (_is_cue; 전국 정정공고 351건 1~3쪽에서 모은 모양):
  · 머리·안내 문구: '정정내용', '정정내역', '정정 안내', '수정 사항', '변경내용', '…정정합니다',
    '…정정공고 합니다', '…정정 공공합니다'(원문 오타), '…정정되었습니다', '정정공고 - …'
  · 변경 전 표지 (_is_before_label): 줄 머리 '◎ 기존 (…7페이지)', '■ 기존 : 주소', '[변경 전]',
    '【당초】', '▶ 기존', '(2)정정 - 7p', 괄호 안 '(변경전)', '<정정전>', '(기존)59C',
    줄 끝 '… / 정정 전',
    변경 전·후 열 제목 줄 '변경전 변경후', '기 존 변 경', '구분 기존 정정 비고',
    '정정 공고 전 (42P) 정정 공고 후 (43P)'. 앞뒤가 한글이면 표지가 아니다('기존주택', '변경될').
  · 한 줄 변경 (_is_inline_change): 'A → B', 'A에서 B로 정정', '기존 : A / 정정 : B'
  · 변경 전·후 열이 있는 표 ('기존 | 정정', '정정 전 | 정정 후')

박스 구조 읽기 (항목·변경 전·후)
- 항목 머리 줄은 블록 텍스트의 첫 줄(따로 된 글 블록, 표 캡션) 또는 heading의 가장 안쪽 제목에서
  읽는다. 파서가 '■' 줄을 제목으로 삼으면 그 아래 블록마다(박스 뒤 일정 표까지) 같은 머리 줄이
  캡션·heading으로 반복된다. 앞에서 본 머리 줄이 다시 나오면 새 항목이 아니라 이어지는 블록이다.
- 안내 문장이 든 블록부터 1~2쪽 글 블록을 머리 줄(A의 '(변경전/후)', B의 '(45p)') 앞에서
  나눈다. 글로만 된 변경(머리 줄 아래 문장)이 한 블록에 섞여 한 청크가 되지 않게 하기 위해서다.
- 변경전 머리 줄 다음 블록은 다음 머리 줄 전까지 모두 변경전이다(다음 머리 줄이 없으면 한
  블록만). 변경후는 머리 줄 블록에 내용이 없으면 바로 다음 블록 하나까지다.
- B의 항목은 다음 머리 줄 전까지, 같은 쪽 안에서 최대 MAX_MIXED_BLOCKS 블록을 섞인 내용으로 본다.
- C의 '정정 전/후' 열이 있는 표는 섞인 내용이고, 행마다 항목을 만든다.
  파서가 이 표를 글로 풀어 내면('페이지 정정 전 정정 후' 줄 + '57Page …' 줄) 안내 문장이 있는
  쪽의 나머지를 섞인 내용으로 보고, 'NNPage' 줄마다 쪽만 든 항목을 만든다(칸 값은 None).
  그 쪽에서 시작해 다음 쪽으로 이어진 글 블록은 다음 쪽 본문을 떼어 박스 밖에 둔다
  (_split_page_tail). 다음 쪽 본문 첫 줄로 알려진 줄('※ 입주자모집공고일 이후 …', '종전통장',
  박스 끝 표지)에서만 나눈다. 나눌 곳을 모르면 블록 전체를 섞인 내용으로 둔다.

박스 범위 (_box_end): 구조로 읽지 못한 블록도 박스 안이면 섞인 내용(인용 불가)
- 첫 박스 표지부터, 강한 본문 표지 전까지에서 마지막 박스 표지를 찾고, 그 뒤 첫 본문 표지 앞까지가
  박스다. 박스 안에서 구조로 읽지 못한 블록은 섞인 내용이다 (안내 문장뿐인 블록은 안내 문구).
  · 강한 본문 표지(늘 박스 밖): '※ 단지 주요정보', '■ 한국부동산원 청약홈 콜센터…', '본 아파트의
    최초 입주자모집공고일은', '‘무주택세대구성원’의 정의', '코로나… 변경될 수', 일정 표
    ('입주자모집공고일' 열), 자격 요약 표('기관추천 … 신혼부부 … 1순위 2순위' 열)
  · 약한 본문 표지: '청약Home 앱 설치', '…숙지한 후 청약'. 공고 머리에 있어 박스 앞에 오기도
    한다. 뒤에 박스 표지가 더 있으면 박스 끝이 아니다 (2026000502: 블록 첫 줄 '청약Home앱 설치
    바로가기' 뒤에 두 번째 안내 문장과 '◎ 기존' 표가 이어진다. 예전에는 이 줄을 박스 끝으로 보아
    박스 내용이 하나도 표시되지 않았다).
- 본문 첫 줄이 표시 없는 글 블록 중간에 있으면 그 줄 앞에서 블록을 나눈다(첫 줄이면 블록 전체가
  박스 밖).
- 박스는 3쪽 이후로 이어질 수 있다 (BOX_SPILL_MAX_PAGE까지: 2024000089 '(수정 전)' 표가 3쪽).
- 본문 표지가 없으면 구조를 못 읽은 박스는 마지막 표지가 있는 쪽(2쪽보다 앞이면 2쪽) 끝까지,
  구조를 읽은 박스는 마지막 표지 블록까지(그 표지가 블록 끝의 머리 줄이면 다음 블록까지)다.
- 변경 전 문구 표지가 든 인용 가능 블록(안내 문구·변경후)은 섞인 내용으로 바꾼다
  ('분양승인일 오기로 2022.05.26.에서 2022.05.27.로 정정함', 변경후 표 캡션에 반복된
  '(기존) 거실+안방+알파룸 → (변경) …').

격리 (fail-closed: CorrectionBox.problem, mark_correction_chunks)
- PROBLEM_NO_NONCITABLE: 박스 블록에 변경 전 문구 표지가 있는데 인용 불가 블록이 하나도 없다.
  표지가 없는 박스(안내 문장뿐, 바뀐 문구는 본문에만)는 알림뿐인 박스로 보고 게시한다.
- PROBLEM_BEFORE_CITABLE: 1~2쪽(박스가 더 이어지면 그 쪽까지)의 인용 가능한 블록(박스 밖·안내
  문구·변경후)에 변경 전 표지 줄이 남았다. 박스 범위를 잘못 읽었다는 뜻이다. 안내 문구 블록 끝의
  열 제목 줄('페이지 정정 전 정정 후')은 뒤따르는 내용 블록이 인용 불가면 괜찮다.
- PROBLEM_NO_MARKED_CHUNK / PROBLEM_UNMATCHED_PIECE: 청크를 내용 해시로 박스 블록에 맞추지 못했다
  (청킹 설정·블록이 어긋남).
- 조용히 넘어가면 변경전 문구가 표시 없이 인용 가능한 청크로 남는다. 적재(wiring)는 그 문서를
  게시하지 않고 이유('correction box: <문서>: [<코드>] …')를 남긴다.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

from housing_rag.domain import BlockKind, Chunk, Citation, ParsedBlock, TableData
from housing_rag.ingest.chunking import (
    CHUNK_MAX_CHARS,
    CHUNK_OVERLAP_CHARS,
    content_hash,
    sanitize_block,
    sanitize_blocks,
    split_table,
    split_text,
)

# ---------------------------------------------------------------------------
# 청크 표시 (metadata 키·값). store.retrieval이 같은 상수로 거른다.
# ---------------------------------------------------------------------------

META_SECTION = "section"
SECTION_NOTICE = "correction_notice"
SECTION_BEFORE = "correction_before"
SECTION_AFTER = "correction_after"
SECTION_MIXED = "correction_mixed"
BOX_SECTIONS = (SECTION_NOTICE, SECTION_BEFORE, SECTION_AFTER, SECTION_MIXED)
# 현재 문구로 인용하면 안 되는 박스 내용
NON_CITABLE_SECTIONS = frozenset({SECTION_BEFORE, SECTION_MIXED})
# 화면 표시 (인용 가능한 박스 내용만)
SECTION_LABELS = {
    SECTION_NOTICE: "정정 안내 박스 문구",
    SECTION_AFTER: "정정 안내 박스의 변경후 문구",
}

BOX_MAX_PAGE = 2  # 박스를 찾는 마지막 쪽
# 박스 내용이 이어질 수 있는 마지막 쪽. 1~2쪽에서 시작한 박스가 3쪽까지 이어지는 정정공고가
# 있다 (2024000089 '■ 입주자모집공고문 40p 개별 플러스옵션 공급대금 (수정 전)' 표가 3쪽,
# 2024000148 '■ 가전 옵션 정정내역 – 61P. / 기존'). 박스 범위는 이 쪽까지만 넓힌다.
BOX_SPILL_MAX_PAGE = 4
MAX_GAP_BLOCKS = 2  # 안내 문장과 첫 항목 사이에 끼어도 되는 다른 블록 수
MAX_MIXED_BLOCKS = 3  # B 항목 하나가 차지할 수 있는 내용 블록 수


# ---------------------------------------------------------------------------
# 결과 타입
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CorrectionEntry:
    """정정 항목 하나. 원문에서 읽지 못한 값은 None."""

    original_page_ref: int | None  # 원공고 쪽 (예: '71p' -> 71)
    title: str | None  # 예: '친환경주택의 성능 수준'
    before_text: str | None
    after_text: str | None

    def to_json(self) -> dict[str, Any]:
        return {
            "original_page_ref": self.original_page_ref,
            "title": self.title,
            "before_text": self.before_text,
            "after_text": self.after_text,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> CorrectionEntry:
        page = data.get("original_page_ref")
        return cls(
            original_page_ref=None if page is None else int(page),
            title=data.get("title"),
            before_text=data.get("before_text"),
            after_text=data.get("after_text"),
        )


class CorrectionMarkingError(ValueError):
    """정정 안내 박스를 청크에 표시하지 못했다 (mark_correction_chunks). 문서를 게시하지 않는다.

    code: 격리 이유 코드 (PROBLEM_*). 메시지에도 '[code]'로 들어 있어 적재 이유에 남는다.
    """

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = code


# 격리 이유 코드 (CorrectionMarkingError.code)
# 박스 블록에 맞는 청크가 하나도 없음 (청킹 설정·블록이 어긋남)
PROBLEM_NO_MARKED_CHUNK = "no_marked_chunk"
# 인용 불가 박스 조각 중 맞는 청크가 없는 것이 있음
PROBLEM_UNMATCHED_PIECE = "unmatched_noncitable_piece"
# 박스에 변경 전 문구 표지(머리 줄·열 제목·한 줄 변경)가 있는데 인용 불가로 표시한 블록이 없음
PROBLEM_NO_NONCITABLE = "box_without_noncitable_content"
# 1~2쪽의 인용 가능한 블록(박스 밖·안내 문구·변경후)에 변경 전 표지 줄이 남음
PROBLEM_BEFORE_CITABLE = "before_marker_left_citable"


# 정정일의 출처 (CorrectionNote.date_source)
DATE_SOURCE_BOX = "box"  # 박스 문장에서 읽음 (None도 같은 뜻: 예전에 저장한 박스)
# 박스에 날짜가 없을 때 수집 기록(manifest)에서 가져온 정정일의 출처 이름과 화면 표시.
# 이름은 수집기(ingest.collect_applyhome)의 정정일 출처 이름을 따른다. 'correction_date'는
# 예전 manifest가 파일명 접두어의 정정일에 붙이던 이름이다.
DATE_SOURCE_LABELS = {
    "filename_date": "파일명 기준",
    "correction_date": "파일명 기준",
    "content_date": "공고문 1~2쪽 기준",
}


@dataclass(frozen=True)
class CorrectionNote:
    """정정 안내 박스 하나 (정정 반영본 문서 하나에 하나).

    date_source: correction_date를 어디서 읽었는지. None 또는 DATE_SOURCE_BOX는 박스 문장,
    DATE_SOURCE_LABELS의 이름은 박스에 날짜가 없어 수집 기록에서 채운 것(with_source_date).
    """

    correction_date: date | None
    reason: str | None
    entries: tuple[CorrectionEntry, ...] = ()
    date_source: str | None = None

    @property
    def original_pages(self) -> tuple[int, ...]:
        """정정된 원공고 쪽 (중복 없이 오름차순)."""
        return tuple(sorted({e.original_page_ref for e in self.entries if e.original_page_ref}))

    @property
    def date_from_box(self) -> bool:
        return self.correction_date is not None and self.date_source in (None, DATE_SOURCE_BOX)


def with_source_date(
    note: CorrectionNote, value: date | None, source: str | None
) -> CorrectionNote:
    """박스에 정정일이 없을 때만 수집 기록의 정정일(value)을 출처(source)와 함께 채운다.

    박스 날짜가 있으면 그대로 둔다(박스가 우선). value나 source가 없거나 source가 알려진
    출처 이름(DATE_SOURCE_LABELS)이 아니면 채우지 않는다: 출처를 밝힐 수 없는 날짜는 쓰지 않는다.
    """
    if note.correction_date is not None or value is None or source not in DATE_SOURCE_LABELS:
        return note
    return replace(note, correction_date=value, date_source=source)


def correction_date_label(note: CorrectionNote | None) -> str | None:
    """화면 표시 '2026.08.06 정정' 또는 '2022.12.16 정정(파일명 기준)'. 정정일을 모르면 None."""
    if note is None or note.correction_date is None:
        return None
    when = format_correction_date(note.correction_date)
    if note.date_source in (None, DATE_SOURCE_BOX):
        return f"{when} 정정"
    label = DATE_SOURCE_LABELS.get(note.date_source or "", f"출처 {note.date_source}")
    return f"{when} 정정({label})"


@dataclass(frozen=True)
class DocumentCorrectionNote:
    """저장된 정정 안내 박스: 어느 공고·문서의 것인지."""

    notice_id: str
    document_id: str
    note: CorrectionNote


@dataclass(frozen=True)
class CorrectionAwareCitation(Citation):
    """정정 정보가 붙은 인용 (store.retrieval이 돌려준다. domain.Citation 그대로 쓸 수 있다).

    section: 인용 청크의 META_SECTION (박스 밖이면 None)
    document_note: 인용 문서 자체의 정정 안내 박스 (정정 반영본이면 있음)
    notice_history: 같은 공고의 게시된 정정 안내 박스 전부 (정정 이력)
    reissue: 인용 문서가 정정 반영본(정정 대상 없이 공고 버전 1로 적재한 정정공고,
        wiring.load_original)인지. 저장소가 documents.kind='correction' AND
        corrects_document_id IS NULL로 채운다. 정정공고 문구를 버전 1부터 유효하다고 받는
        근거다 (agent.graph.is_valid_citation).
    """

    section: str | None = None
    document_note: CorrectionNote | None = None
    notice_history: tuple[DocumentCorrectionNote, ...] = ()
    reissue: bool = False


def format_correction_date(value: date | None) -> str | None:
    """화면 표시용 '2026.08.06'. 모르면 None."""
    return None if value is None else value.strftime("%Y.%m.%d")


# ---------------------------------------------------------------------------
# 정규식
# ---------------------------------------------------------------------------

_MARKS = "※▣■□◆◇●○◎▶►"
_PAGE_UNIT = r"(?:p|P|page|Page|PAGE|페이지|쪽)"
# 정정 안내 문장의 '아래와 같이 정정' 부분. 실제 변형: '아래와 같이 정정하여 공고합니다',
# '아래와 같이 정정 공급합니다'(원문 오타), '아래의 내용을 정정 공고하오니' (전국 정정공고)
_AS_BELOW = r"(?:다음|아래)(?:[과와]\s*같이|의\s*내용[을과]?)\s*정정"
_STATEMENT = re.compile(
    rf"(?:^|[{_MARKS}])\s*(?P<body>[^{_MARKS}]*?{_AS_BELOW}\s*(?:하여\s*)?"
    r"(?:공고|공급)?\s*(?:합니다|함|하오니)\.?)"
)
_REASON_PREFIX = re.compile(r"^.*?정정\s*내용\s*[:：]?\s*")
_DATE = (
    r"(?P<y>\d{4})\s*(?:[.\-/]|년)\s*(?P<m>\d{1,2})\s*(?:[.\-/]|월)\s*(?P<d>\d{1,2})\s*(?:일)?\.?"
)
# 날짜 뒤 요일('2026.12.04.(금)자로')과 '일자로'('2024.04.30.일자로')를 받는다
_WEEKDAY = r"(?:\s*\(\s*[월화수목금토일](?:요일)?\s*\)|\s*[월화수목금토일]요일)?"
_DATE_THEN_STATEMENT = re.compile(
    _DATE + _WEEKDAY + r"\s*(?:일\s*)?(?:자로|자|부로|부)?\s*,?\s*" + _AS_BELOW
)
_LABELED_DATE = re.compile(r"정정\s*(?:공고\s*)?일(?:자)?\s*[:：]?\s*" + _DATE)
# A: '■ 입주자모집공고 71p 친환경주택의 성능 수준(변경전) [단위 : 원]'
_SIDE_HEADER = re.compile(
    rf"^[{_MARKS}]?\s*(?:입주자\s*모집\s*공고(?:문)?\s*)?"
    rf"(?:(?P<page>\d{{1,3}})\s*{_PAGE_UNIT}\.?\s*)?(?P<title>.*?)\s*"
    r"\(\s*(?P<side>(?:변경|정정)\s*[전후])\s*\)\s*(?P<rest>.*)$"
)
# B: '■ 플러스 옵션 납부계좌(45p)', '3. 감리회사 및 감리금액(60p)'
_PAGE_HEADER = re.compile(
    rf"^[{_MARKS}]?\s*(?:\d{{1,2}}\.\s*)?(?P<title>[^()]+?)\s*"
    rf"\(\s*(?P<page>\d{{1,3}})\s*{_PAGE_UNIT}\s*\)\s*$"
)
_UNIT_NOTE = re.compile(r"^(?:\[[^\]]*\]|\([^)]*\))$")  # 머리 줄 끝의 단위 메모
# B 문장: '기존 : (VAT별도) / 정정 : (VAT포함)'
_INLINE = re.compile(
    r"(?:기존|(?:변경|정정)\s*전)\s*[:：]\s*(?P<before>[^/]+?)\s*/\s*"
    r"(?:(?:변경|정정)\s*후|정정|변경)\s*[:：]\s*(?P<after>.+?)\s*$"
)
# 열 제목: '정정 전' / '정정 후', 또는 여러 줄 머리가 합쳐진 '금융기관명 기존' / '금융기관명 정정'
# (2022000696 1쪽). 앞 글(prefix)은 두 열이 같은 것끼리 짝짓는다.
_BEFORE_COLUMN = re.compile(r"^(?P<prefix>(?:.*\S)?)\s*(?:(?:변경|정정)\s*전|기존)$")
_AFTER_COLUMN = re.compile(r"^(?P<prefix>(?:.*\S)?)\s*(?:(?:변경|정정)\s*후|정정)$")
_ROW_PAGE = re.compile(rf"^(?P<page>\d{{1,3}})\s*{_PAGE_UNIT}\.?$")
# 표 구조 없이 글로 풀린 '정정 전 | 정정 후' 표: 열 제목 줄과 행 머리('59Page …')
_FLAT_COLUMNS = re.compile(r"^(?!.*\()(?:.*\s)?(?:정정|변경)\s*전\s+(?:.*\s)?(?:정정|변경)\s*후")
_FLAT_ROW_PAGE = re.compile(r"^(?P<page>\d{1,3})\s*(?:Page|PAGE|page|페이지|쪽|p|P)(?=\s|$)")

# 박스가 끝난 뒤 1~2쪽에 오는 공고 본문의 첫 줄 (전국 정정공고에서 확인):
# '※ 단지 주요정보', '■ 한국부동산원 청약홈(의 청약)콜센터는 …', '※ 본 입주자모집공고의 내용을
# 숙지한 후 청약 …', 공고 머리의 '청약Home 앱 설치'. 표는 일정 표('입주자모집공고일 | …')
_BOX_END_LINE = re.compile(
    rf"^[{_MARKS}]?\s*(?:단지\s*주요\s*정보"
    r"|한국부동산원\s*청약\s*(?:홈|Home)\s*(?:의\s*)?(?:청약\s*)?콜\s*센터)"
    r"|숙지\s*한?\s*후\s*청약|청약\s*Home\s*앱\s*설치"
)
_BOX_END_COLUMN = re.compile(r"^입주자\s*모집\s*공고\s*일")
# 다음 쪽 본문의 첫 줄로 볼 수 있는 줄 (_split_page_tail). 2025000563 2쪽:
# '※ 입주자모집공고일 이후 종전통장에서 전환한 경우 … 청약신청이 불가'
_PAGE_TAIL_LINE = re.compile(r"입주자\s*모집\s*공고\s*일\s*이후|종전\s*통장")

# --- 박스 범위 (_box_end) ----------------------------------------------------------------
# 박스 밖 본문의 첫 줄. 강한 표지는 늘 박스 밖이다. 약한 표지('청약Home 앱 설치', '…숙지한 후
# 청약')는 공고 머리에 있어 박스 앞에 오기도 하므로(2026000502: '청약Home앱 설치 바로가기' 뒤에
# 두 번째 안내 문장과 '◎ 기존' 표, 2022000862: '숙지한 후 청약' 뒤에 박스) 그 뒤에 박스 표지가
# 더 없을 때만 박스 끝으로 본다.
_STRONG_END_LINE = re.compile(
    r"단지\s*주요\s*정보"
    r"|한국부동산원\s*청약\s*(?:홈|Home)\s*(?:의\s*)?(?:청약\s*)?콜\s*센터"
    r"|(?:아파트|주택|단지)\s*의\s*최초\s*입주자\s*모집\s*공고\s*일\s*은"
    r"|무주택\s*세대\s*구성원\s*[’'」]?\s*의\s*정의"
    r"|코로나.*변경\s*될\s*수"
)
_WEAK_END_LINE = re.compile(r"숙지\s*한?\s*후\s*청약|청약\s*Home\s*앱\s*설치")
# 자격 요약 표 ('특별공급 기관추천 | … | 일반공급 1순위 | 일반공급 2순위'): 박스 뒤 공고 본문.
# 공급대상 표도 특별공급 열(기관추천·신혼부부)이 있고 박스 안에 오므로(2024000083 '■ 공급대상'
# 변경 전·후 표) 순위 열까지 있어야 한다.
_ELIGIBILITY_COLUMNS = re.compile(r"기관\s*추천.*신혼\s*부부.*1\s*순위.*2\s*순위")

# --- 박스 표지 (전국 정정공고 351건 1~2쪽에서 모은 모양) ------------------------------------
# 낱말 경계: 앞뒤가 한글이 아니어야 한다 ('기존주택', '변경될'은 표지가 아니다).
_NH_BEFORE = r"(?<![가-힣])"
_NH_AFTER = r"(?![가-힣])"
_OPEN = r"[\[(（【<〈《「『]"
_CLOSE = r"[\])）】>〉》」』]"
_BULLETS = rf"[{_MARKS}•·▪Ÿ\-–]"
# 변경 전 쪽 낱말: 변경전·정정전·수정전·정정 공고 전·기존·당초 (글자 사이 공백 허용: '기 존')
_BEFORE_WORD = r"(?:(?:변\s?경|정\s?정|수\s?정)\s?(?:공\s?고\s?)?전|기\s?존|당\s?초)"
# 변경 후 쪽 낱말: 변경후·정정후·수정후, 표지 자리의 '변경'·'정정'·'수정'
_AFTER_WORD = r"(?:(?:변\s?경|정\s?정|수\s?정)\s?(?:공\s?고\s?)?후|변\s?경|정\s?정|수\s?정)"
_SIDE_TAIL = r"(?:\s?(?:공고\s?)?(?:내\s?용|사\s?항|내\s?역))?"
# 줄 머리의 표지: '[변경 전]', '◎ 기존 (최초 …7페이지)', '■ 기존 : 주소', '기존 - 대지비 …',
# '당초 103-1101 …', '▶ 변경', '■ 정정 : 주소', '정정 – 3) 설비 …', '(2)정정 - 7p'
_LEAD = rf"^(?:{_BULLETS}\s*|\(?\d{{1,2}}[.)]\s*)*{_OPEN}?\s*"
_LABEL_END = rf"\s*{_CLOSE}?\s*(?:$|[:：\-–(（\[<]|\d|[pP]\.|입주자\s*모집)"
_LEAD_BEFORE = re.compile(_LEAD + _BEFORE_WORD + _SIDE_TAIL + _NH_AFTER + _LABEL_END)
_LEAD_AFTER = re.compile(_LEAD + _AFTER_WORD + _SIDE_TAIL + _NH_AFTER + _LABEL_END)
# 괄호 안 표지 (줄 어디서든): '(변경전)', '[변경 후]', '<정정전>', '(기존)59C', '(당초)201',
# 줄 머리의 '변경 전)' (2024000540)
_BRACKET_BEFORE = re.compile(
    rf"{_OPEN}\s*{_BEFORE_WORD}{_SIDE_TAIL}\s*{_CLOSE}|^{_BEFORE_WORD}\s*{_CLOSE}"
)
# 괄호 안의 맨 '정정'은 표지가 아니다: 제목 '입주자모집공고(정정)', '[정정] 공고'
_BRACKET_AFTER_WORD = r"(?:(?:변\s?경|정\s?정|수\s?정)\s?(?:공\s?고\s?)?후|변\s?경|수\s?정)"
_BRACKET_AFTER = re.compile(
    rf"{_OPEN}\s*{_BRACKET_AFTER_WORD}{_SIDE_TAIL}\s*{_CLOSE}|^{_AFTER_WORD}\s*{_CLOSE}"
)
# 줄 끝의 표지: '(1) 개별 추가선택사항 옵션품목 / 정정 전' (2023000088 표 캡션),
# '84C타입 공급금액 해당세대수 변경 전' (2023000238). '전'·'후'가 붙은 낱말만 본다: 줄 끝의
# '기존'·'변경'은 본문 문장이 줄바꿈된 자리에 흔하다
# ('… 재당첨 제한을 적용받게 되며 기존' + 줄바꿈).
_TRAIL_BEFORE = re.compile(
    rf"{_NH_BEFORE}(?:변\s?경|정\s?정|수\s?정)\s?(?:공\s?고\s?)?전\s*{_CLOSE}?\s*$"
)
_TRAIL_AFTER = re.compile(
    rf"{_NH_BEFORE}(?:변\s?경|정\s?정|수\s?정)\s?(?:공\s?고\s?)?후\s*{_CLOSE}?\s*$"
)
# 열 제목 줄: '변경전 변경후', '기 존 변 경', '구분 기존 정정 비고', '열: 구분 | 정정 전 | 정정 후',
# '정정 공고 전 (42P) 정정 공고 후 (43P)', '기존 입주자모집공고 p.42 정정 내용 입주자모집공고43p'
_COLUMN_PAIR = re.compile(
    rf"{_NH_BEFORE}{_BEFORE_WORD}{_NH_AFTER}.{{0,40}}?{_NH_BEFORE}{_AFTER_WORD}{_NH_AFTER}"
)
_COLUMN_LINE_MAX = 90
# 한 줄 안의 변경: '(기존)… → (변경)…', '18층 → 19층', '2022.05.26.에서 2022.05.27.로 정정함',
# '기존 : (VAT별도) / 정정 : (VAT포함)'
_ARROW = re.compile(r"\S\s*(?:→|->|⇒|➡)\s*\S")
_FROM_TO = re.compile(
    r"에서\s*\S.{0,60}?(?:으로|로)\s*(?:(?:아래|다음)[와과]\s*같이\s*)?(?:변경|정정|수정)"
)
# 박스 머리·안내 문구 (정정공고 문서에서만 박스 시작으로 쓴다): '■ 정정내용', '모집공고 정정내역',
# '입주자모집공고 정정 안내', '[공고정정사항]', '■ 입주자모집공고 수정 사항', '변경내용',
# '변경비교표', '… 정정합니다', '… 정정공고 합니다', '… 정정 공공합니다'(원문 오타),
# '… 정정되었습니다'
_INTRO = re.compile(
    r"정\s?정\s?(?:공\s?고\s?)?(?:내\s?용|내\s?역|사\s?항|안\s?내|부\s?문|사\s?유|신\s?고)"
    r"|수\s?정\s?(?:사\s?항|내\s?용)|변\s?경\s?(?:내\s?용|사\s?항|비\s?교\s?표)"
    r"|(?:정\s?정|수\s?정)\s?(?:공\s?[고지공급]\s?)?(?:\([^)]*\)\s*)?(?:하여\s?\S+\s?)?"
    r"(?:합\s?니\s?다|하오니|함|하였|되었|드립니다|안내)"
    r"|(?:다음|아래)\s*(?:[과와아]\s*)?같이\s*(?:\S+\s+)?(?:정정|변경|수정)"
    # 한 줄 안내: '더퍼스트시티 송도 정정공고 - 63J 타입 101동4호 … / … 변경 -' (2021000906)
    r"|정\s?정\s?공\s?고\s*[-–:：]"
)


def _is_before_label(line: str) -> bool:
    """변경 전 문구가 뒤따르는 표지 줄인지 (줄 머리·괄호 안 표지, 변경 전·후 열 제목 줄)."""
    flat = _flat(line)
    if _LEAD_BEFORE.match(flat) or _BRACKET_BEFORE.search(flat) or _TRAIL_BEFORE.search(flat):
        return True
    return len(flat) <= _COLUMN_LINE_MAX and bool(_COLUMN_PAIR.search(flat))


def _is_after_label(line: str) -> bool:
    flat = _flat(line)
    return bool(_LEAD_AFTER.match(flat) or _BRACKET_AFTER.search(flat) or _TRAIL_AFTER.search(flat))


# 표지 낱말만 있는 줄 (열 제목·머리 줄): '페이지 정정 전 정정 후', '변경전 변경후',
# '정정 전 7 페이지',
# '◎ 기존 (최초 입주자모집공고 7페이지)'. 변경 전 문구 자체는 들어 있지 않다.
_LABEL_WORDS = re.compile(
    r"변\s?경|정\s?정|수\s?정|기\s?존|당\s?초|최\s?초|공\s?고|전|후|내\s?용|사\s?항|내\s?역|구\s?분"
    r"|페\s?이\s?지|비\s?고|사\s?유|항\s?목|입주자\s?모집\s?공고문?|[pP]age|PAGE|[pP]|쪽|\d"
    rf"|{_BULLETS}|{_OPEN}|{_CLOSE}|[.,:：~|\s]"
)
_LABEL_ONLY_REST = 4  # 표지 낱말을 뺀 뒤 남아도 되는 글자 수


def _is_label_only(line: str) -> bool:
    return len(_LABEL_WORDS.sub("", _flat(line))) <= _LABEL_ONLY_REST


def _is_inline_change(line: str) -> bool:
    """한 줄에 변경 전·후가 함께 있는지 ('A → B', 'A에서 B로 정정', '기존: A / 정정: B')."""
    flat = _flat(line)
    return bool(_ARROW.search(flat) or _FROM_TO.search(flat) or _INLINE.search(flat))


def _is_content_marker(line: str) -> bool:
    """박스에 변경 전 문구가 있다는 표지 (머리 줄·열 제목·한 줄 변경)."""
    return _is_before_label(line) or _is_after_label(line) or _is_inline_change(line)


def _is_cue(line: str) -> bool:
    """박스의 일부로 볼 줄 (안내 문장·머리 문구·변경 전·후 표지). 화살표만 있는 줄은 본문에도
    흔하므로('청약Home → 청약당첨조회') 박스 범위를 넓히는 데 쓰지 않는다."""
    flat = _flat(line)
    if not flat:
        return False
    return bool(
        _STATEMENT.search(flat)
        or _INTRO.search(flat)
        or _is_before_label(flat)
        or _is_after_label(flat)
        or _FROM_TO.search(flat)
        or _INLINE.search(flat)
    )


def _is_strong_end(line: str) -> bool:
    return bool(_STRONG_END_LINE.search(_flat(line)))


def _is_weak_end(line: str) -> bool:
    return bool(_WEAK_END_LINE.search(_flat(line)))


def _flat(text: str) -> str:
    return " ".join(text.replace("\x00", " ").split())


def _date(match: re.Match[str]) -> date | None:
    try:
        return date(int(match["y"]), int(match["m"]), int(match["d"]))
    except ValueError:
        return None


@dataclass(frozen=True)
class _Header:
    kind: str  # "before" | "after" | "page"
    page: int | None
    title: str | None
    rest: str  # 머리 줄 뒤 같은 블록의 내용 (없으면 "")
    line: str  # 머리 줄 원문 (같은 머리 줄이 다시 나오면 이어지는 블록으로 본다)


def _parse_header_line(line: str, rest_lines: Sequence[str]) -> _Header | None:
    side = _SIDE_HEADER.match(line)
    if side:
        inline_rest = side["rest"].strip()
        if _UNIT_NOTE.match(inline_rest):
            inline_rest = ""
        rest = "\n".join([inline_rest, *rest_lines] if inline_rest else rest_lines)
        kind = "before" if side["side"].endswith("전") else "after"
        page = int(side["page"]) if side["page"] else None
        return _Header(kind, page, side["title"].strip(" .:-") or None, rest.strip(), line)
    paged = _PAGE_HEADER.match(line)
    if paged:
        title = paged["title"].strip(" .:-") or None
        return _Header("page", int(paged["page"]), title, "\n".join(rest_lines).strip(), line)
    return None


def _header(block: ParsedBlock) -> _Header | None:
    """블록이 속한 박스 항목 머리 줄.

    파서에 따라 머리 줄이 블록 텍스트의 첫 줄(글 블록, 또는 표 캡션)로 오거나, 블록의
    heading(열린 제목 줄들을 ' > '로 이은 것)에만 있다. 첫 줄을 먼저 보고, 없으면 heading에서
    가장 안쪽 머리 줄을 쓴다 (이때 블록 텍스트 전체가 내용이다).
    """
    lines = [line.strip() for line in block.text.splitlines() if line.strip()]
    if lines:
        found = _parse_header_line(lines[0], lines[1:])
        if found:
            return found
    for segment in reversed(block.heading.split(" > ")):
        found = _parse_header_line(segment.strip(), lines)
        if found:
            return found
    return None


def _split_at_headers(block: ParsedBlock) -> list[ParsedBlock]:
    """글 블록을 박스 머리 줄 앞에서 나눈다. 나눌 곳이 없으면 그대로."""
    if block.kind is not BlockKind.TEXT:
        return [block]
    segments: list[list[str]] = [[]]
    for line in block.text.splitlines():
        stripped = line.strip()
        is_head = bool(stripped) and bool(
            _SIDE_HEADER.match(stripped) or _PAGE_HEADER.match(stripped)
        )
        if is_head and any(s.strip() for s in segments[-1]):
            segments.append([])
        segments[-1].append(line)
    texts = ["\n".join(s).strip() for s in segments]
    texts = [t for t in texts if t]
    if len(texts) <= 1:
        return [block]
    return [replace(block, text=t) for t in texts]


def _content_text(block: ParsedBlock) -> str:
    return block.text.strip()


# ---------------------------------------------------------------------------
# 박스 분석
# ---------------------------------------------------------------------------


@dataclass
class _Draft:
    page: int | None
    title: str | None
    before: list[str] = field(default_factory=list)
    after: list[str] = field(default_factory=list)
    mixed: list[str] = field(default_factory=list)
    fixed: CorrectionEntry | None = None  # 표 행에서 바로 만든 항목

    def build(self) -> CorrectionEntry:
        if self.fixed is not None:
            return self.fixed
        before = "\n".join(p for p in self.before if p) or None
        after = "\n".join(p for p in self.after if p) or None
        if before is None and after is None:
            for part in self.mixed:
                for line in part.splitlines():
                    found = _INLINE.search(line.strip())
                    if found:
                        return CorrectionEntry(
                            self.page, self.title, found["before"].strip(), found["after"].strip()
                        )
        return CorrectionEntry(self.page, self.title, before, after)


def _before_after_columns(table: TableData) -> tuple[int, int] | None:
    """변경 전·후 열 번호. 앞 글이 같은 짝('금융기관명 기존'·'금융기관명 정정')을 먼저 고르고,
    없으면 첫 변경전 열과 첫 변경후 열. 둘 중 하나라도 없으면 None."""
    befores: list[tuple[int, str]] = []
    afters: list[tuple[int, str]] = []
    for index, column in enumerate(table.columns):
        name = _flat(column)
        before = _BEFORE_COLUMN.match(name)
        if before:
            befores.append((index, before["prefix"].strip()))
            continue
        after = _AFTER_COLUMN.match(name)
        if after:
            afters.append((index, after["prefix"].strip()))
    if not befores or not afters:
        return None
    for b_index, b_prefix in befores:
        for a_index, a_prefix in afters:
            if b_prefix == a_prefix:
                return b_index, a_index
    return befores[0][0], afters[0][0]


def _table_pairs(
    table: TableData, columns: tuple[int, int]
) -> list[tuple[str, str | None, str | None]]:
    """표의 행마다 (행 머리, 변경전 칸, 변경후 칸). 두 칸이 모두 비면 뺀다."""
    before_col, after_col = columns
    pairs: list[tuple[str, str | None, str | None]] = []
    for r, cells in enumerate(table.cells):
        row_header = _flat(table.rows[r]) if r < len(table.rows) else ""

        def cell(index: int, cells: Sequence[str] = cells) -> str | None:
            value = _flat(cells[index]) if index < len(cells) else ""
            return value or None

        before, after = cell(before_col), cell(after_col)
        if before is None and after is None:
            continue
        pairs.append((row_header, before, after))
    return pairs


def _add_table_values(draft: _Draft, block: ParsedBlock) -> None:
    """B 항목 아래 표에 '기존 | 정정' 열이 있으면 칸 값을 변경 전·후로 싣는다.

    행이 여럿이면 행 머리를 앞에 붙인다('계약금: 농협은행'). 표는 그대로 섞인 내용(인용 불가)이다.
    """
    if block.kind is not BlockKind.TABLE or block.table is None:
        return
    columns = _before_after_columns(block.table)
    if columns is None:
        return
    pairs = _table_pairs(block.table, columns)
    many = len(pairs) > 1
    for row_header, before, after in pairs:
        label = f"{row_header}: " if many and row_header else ""
        if before is not None:
            draft.before.append(label + before)
        if after is not None:
            draft.after.append(label + after)


def _table_entries(
    table: TableData, columns: tuple[int, int], header: _Header | None
) -> list[CorrectionEntry]:
    """'정정 전 | 정정 후' 열이 있는 표의 행마다 항목 하나 (C)."""
    entries: list[CorrectionEntry] = []
    for row_header, before, after in _table_pairs(table, columns):
        page_match = _ROW_PAGE.match(row_header)
        page = int(page_match["page"]) if page_match else (header.page if header else None)
        title = header.title if header else None
        if not page_match and row_header and not re.fullmatch(r"행\d+", row_header):
            title = row_header
        entries.append(CorrectionEntry(page, title, before, after))
    return entries


@dataclass(frozen=True)
class CorrectionBox:
    """박스 분석 결과.

    blocks: 박스 머리 줄 앞에서 나눈 문서 전체 블록 (박스가 없으면 입력 그대로).
        청킹은 이 블록으로 한다.
    sections: blocks와 같은 길이. 박스에 든 블록은 SECTION_* 값, 아니면 None.
    note: 정정 안내 박스 (없으면 None).
    problem: 박스를 믿고 게시할 수 없는 이유 (PROBLEM_* 코드와 설명). 있으면
        mark_correction_chunks가 CorrectionMarkingError로 멈춘다(적재는 격리).
    """

    blocks: tuple[ParsedBlock, ...]
    sections: tuple[str | None, ...]
    note: CorrectionNote | None
    problem: tuple[str, str] | None = None

    @property
    def last_page(self) -> int:
        pages = [b.page for b, s in zip(self.blocks, self.sections, strict=True) if s]
        return max(pages, default=0)


@dataclass(frozen=True)
class _Statement:
    index: int  # 안내 문장이 든 블록
    body: str  # 안내 문장 (공백 정리)
    in_text: bool  # 블록 텍스트에 있으면 True, 제목(heading)에만 있으면 False


def _find_statement(blocks: Sequence[ParsedBlock]) -> _Statement | None:
    """1~2쪽에서 '다음과/아래와 같이 정정(공고)합니다' 문장을 찾는다.

    파서가 '▣ … 정정 공고합니다.' 줄을 제목으로 삼으면 문장이 블록 텍스트가 아니라 아래
    블록들의 heading에만 남는다. 텍스트를 먼저 보고, 없으면 heading을 본다.
    """
    for index, block in enumerate(blocks):
        if block.page > BOX_MAX_PAGE:
            break
        if block.kind is BlockKind.TEXT:
            found = _STATEMENT.search(_flat(block.text))
            if found:
                return _Statement(index, found["body"], True)
        found = _STATEMENT.search(_flat(block.heading))
        if found:
            return _Statement(index, found["body"], False)
    return None


def _reason(body: str) -> str | None:
    reason = _REASON_PREFIX.sub("", body, count=1) if "정정내용" in body.replace(" ", "") else body
    return reason.strip() or None


def _correction_date(texts: Sequence[str]) -> date | None:
    for text in texts:
        flat = _flat(text)
        for pattern in (_DATE_THEN_STATEMENT, _LABELED_DATE):
            found = pattern.search(flat)
            if found:
                return _date(found)
    return None


def _new_headers(blocks: Sequence[ParsedBlock], start: int, end: int) -> dict[int, _Header]:
    """start~end 블록 중 새 머리 줄로 시작하는 블록. 앞에서 본 머리 줄이 다시 나오면(표 캡션이나
    heading으로 반복된 같은 제목) 그 제목 아래 이어지는 블록이라 새 항목으로 치지 않는다."""
    seen: set[str] = set()
    heads: dict[int, _Header] = {}
    for k in range(start, end):
        header = _header(blocks[k])
        if header is None or header.line in seen:
            continue
        seen.add(header.line)
        heads[k] = header
    return heads


def _has_flat_columns(block: ParsedBlock) -> bool:
    """글 블록에 '페이지 정정 전 정정 후'처럼 풀린 표 열 제목 줄이 있는지."""
    if block.kind is not BlockKind.TEXT:
        return False
    return any(_FLAT_COLUMNS.match(line.strip()) for line in block.text.splitlines())


def _split_page_tail(block: ParsedBlock, page: int) -> tuple[ParsedBlock, ParsedBlock] | None:
    """page에서 시작해 다음 쪽으로 이어진 글 블록을 박스 부분과 다음 쪽 본문으로 나눈다.

    블록에는 줄별 쪽 정보가 없다. 마지막 행 머리('73Page …') 줄 뒤에서 처음으로, 글머리
    기호(※ ■ ▣ …)로 시작하면서 알려진 본문 첫 줄(_PAGE_TAIL_LINE, _BOX_END_LINE)인 줄을 다음
    쪽 본문의 시작으로 본다 (2025000563: 박스 표 뒤 2쪽 '※ 입주자모집공고일 이후 … 청약신청이
    불가'). 표 칸도 '※'로 시작하곤 하므로(2022000840 '※ 침실2[…] 붙박이장 선택시') 글머리
    기호만으로는 나누지 않는다. 행 머리 줄이나 그런 줄이 없으면 나누지 않는다(None): 블록
    전체가 섞인 내용으로 남아 인용에서 빠진다(틀린 문구 인용보다 안전).
    """
    if block.kind is not BlockKind.TEXT or not block.end_page or block.end_page <= page:
        return None
    lines = block.text.splitlines()
    rows = [n for n, line in enumerate(lines) if _FLAT_ROW_PAGE.match(line.strip())]
    if not rows:
        return None
    cut = next(
        (
            n
            for n in range(rows[-1] + 1, len(lines))
            if lines[n].strip()
            and lines[n].strip()[0] in _MARKS
            and (_PAGE_TAIL_LINE.search(lines[n]) or _BOX_END_LINE.search(lines[n].strip()))
        ),
        None,
    )
    if cut is None:
        return None
    head = "\n".join(lines[:cut]).strip()
    tail = "\n".join(lines[cut:]).strip()
    if not head or not tail:
        return None
    next_page = page + 1
    return (
        replace(block, text=head, end_page=None),
        replace(
            block,
            text=tail,
            page=next_page,
            end_page=block.end_page if block.end_page > next_page else None,
        ),
    )


def _flat_table(
    blocks: Sequence[ParsedBlock], start: int, end: int, page: int
) -> tuple[list[int], list[CorrectionEntry]]:
    """글로 풀린 C형 표: start부터 같은 쪽 본문 블록 전까지를 섞인 내용으로 본다.

    변경 전·후 칸을 가를 수 없으므로 항목은 행 머리의 원공고 쪽만 싣는다(나머지는 None).
    다음 쪽으로 이어진 블록은 호출 전에 _split_page_tail로 나눠 둔다.
    """
    covered: list[int] = []
    for k in range(start, end):
        if blocks[k].page != page or _is_body_block(blocks[k]):
            break  # 박스 밖 본문(단지 주요정보·일정 표 등)부터는 표가 아니다
        covered.append(k)
    entries = [
        CorrectionEntry(int(found["page"]), None, None, None)
        for k in covered
        for line in blocks[k].text.splitlines()
        if (found := _FLAT_ROW_PAGE.match(line.strip()))
    ]
    return covered, entries


def _table_columns(block: ParsedBlock) -> tuple[str, ...] | None:
    """표 블록의 열 제목. 표 구조가 없으면 직렬화한 첫 줄('열: A | B')에서 읽는다.

    표가 아니면 None.
    """
    if block.kind is not BlockKind.TABLE:
        return None
    if block.table is not None:
        return block.table.columns
    lines = [line.strip() for line in block.text.splitlines() if line.strip()]
    head = next((line for line in lines if line.startswith("열:")), None)
    if head is None:
        return ()
    return tuple(c.strip() for c in head.removeprefix("열:").split("|"))


def _table_is_strong_end(block: ParsedBlock) -> bool:
    """박스 밖 공고 본문의 표인지 (일정 표 '입주자모집공고일 | …', 자격 요약 표 '기관추천 | …')."""
    columns = _table_columns(block)
    if not columns:
        return False
    if any(_BOX_END_COLUMN.match(_flat(c)) for c in columns):
        return True
    return bool(_ELIGIBILITY_COLUMNS.search(" ".join(_flat(c) for c in columns)))


def _table_is_cue(block: ParsedBlock) -> bool:
    """'정정 전 | 정정 후', '기존 | 정정' 열이 있는 표인지."""
    columns = _table_columns(block)
    if not columns:
        return False
    return _before_after_columns(TableData(columns, (), ())) is not None


def _block_cue(block: ParsedBlock) -> bool:
    """블록에 박스 표지가 있는지 (텍스트 줄, 변경 전·후 열 표, 파서가 제목으로 삼은 줄)."""
    if _table_is_cue(block) or any(_is_cue(line) for line in block.text.splitlines()):
        return True
    return any(_is_cue(segment) for segment in block.heading.split(" > ") if segment.strip())


def _has_old_text_marker(block: ParsedBlock) -> bool:
    """블록에 변경 전 문구가 든 표지가 있는지: 내용이 붙은 변경 전 표지 줄('■ 기존 : 주소',
    '(정정전) 본 아파트는 …'), 한 줄 변경('A → B', 'A에서 B로 정정'), 변경 전·후 열 표.
    표지 낱말만 있는 줄('변경전 변경후' 열 제목)은 뒤 블록에 내용이 있다는 뜻이라 세지 않는다."""
    if _table_is_cue(block):
        return True
    return any(
        (_is_before_label(line) and not _is_label_only(line)) or _is_inline_change(line)
        for line in block.text.splitlines()
    )


def _is_statement_block(block: ParsedBlock) -> bool:
    """안내 문장만 있는 글 블록 (변경 전 문구 표지 없음): 인용 가능한 안내 문구로 둔다."""
    return (
        block.kind is BlockKind.TEXT
        and bool(_STATEMENT.search(_flat(block.text)))
        and not _has_old_text_marker(block)
    )


def _is_body_block(block: ParsedBlock) -> bool:
    """박스 밖 본문이 시작되는 블록인지: 본문 표, 첫 줄이 강한 본문 표지, 또는 첫 줄이 약한 본문
    표지이고 뒤에 박스 표지가 없는 블록."""
    if _table_is_strong_end(block):
        return True
    lines = [line for line in block.text.splitlines() if line.strip()]
    if not lines:
        return False
    if _is_strong_end(lines[0]):
        return True
    return _is_weak_end(lines[0]) and not any(_is_cue(line) for line in lines[1:])


def _split_flat_columns_tail(out: list[ParsedBlock], sections: list[str | None], k: int) -> bool:
    """글로 풀린 표의 열 제목 줄('변경전 변경후')이 든 글 블록에 그 뒤 줄(표 내용)이 이어 붙어
    있으면 열 제목 줄 뒤에서 나눈다 (열 제목까지는 안내 문구, 뒤는 표 내용). 나누면 True.

    2022000862: '■ 모집공고 정정내역 / [8페이지] / 변경전 변경후 / 옛 문구 새 문구'가 한 블록.
    """
    block = out[k]
    lines = block.text.splitlines()
    last = max((n for n, line in enumerate(lines) if _FLAT_COLUMNS.match(line.strip())), default=-1)
    head, tail = "\n".join(lines[: last + 1]).strip(), "\n".join(lines[last + 1 :]).strip()
    if last < 0 or not head or not tail:
        return False
    out[k : k + 1] = [replace(block, text=head), replace(block, text=tail)]
    sections.insert(k + 1, None)
    return True


def _find_cue(blocks: Sequence[ParsedBlock]) -> int | None:
    """1~2쪽에서 박스 표지가 있는 첫 블록 (정정공고 문서에서만 쓴다: 안내 문장 없는 박스)."""
    for index, block in enumerate(blocks):
        if block.page > BOX_MAX_PAGE:
            break
        if _block_cue(block):
            return index
    return None


def _first_cue_line(block: ParsedBlock) -> int:
    lines = block.text.splitlines()
    return next((n for n, line in enumerate(lines) if _is_cue(line)), 0)


def _cue_reason(block: ParsedBlock) -> str | None:
    """안내 문장이 없는 박스의 사유: 첫 머리·안내 문구 줄.

    예: '■ 정정내용 : 공급 위치 주소 표기 수정' (2022000029)
    """
    lines = [*block.text.splitlines(), *block.heading.split(" > ")]
    for line in lines:
        flat = _flat(line)
        if flat and _INTRO.search(flat):
            return flat
    return None


def _split_statement_tail(block: ParsedBlock) -> tuple[ParsedBlock, ParsedBlock] | None:
    """안내 문장이 든 글 블록을 문장 줄까지와 그 뒤 줄로 나눈다. 뒤 줄이 없으면 None.

    문장 블록 안에 이어 붙은 박스 내용('※ 변경전 : …', 2026000101)이 안내 문구(인용 가능)로
    남지 않게 하기 위해서다.
    """
    if block.kind is not BlockKind.TEXT:
        return None
    lines = block.text.splitlines()
    for n in range(1, len(lines)):
        if _STATEMENT.search(_flat("\n".join(lines[:n]))):
            head, tail = "\n".join(lines[:n]).strip(), "\n".join(lines[n:]).strip()
            if head and tail:
                return replace(block, text=head), replace(block, text=tail)
            return None
    return None


_Pos = tuple[int, int]  # (블록 번호, 줄 번호)


def _box_end(out: Sequence[ParsedBlock], start: _Pos, region_end: int) -> tuple[_Pos | None, _Pos]:
    """박스 밖 첫 본문 줄의 자리와 마지막 박스 표지 블록 번호.

    start(첫 박스 표지 줄)부터 강한 본문 표지(_STRONG_END_LINE, 본문 표) 전까지에서 마지막 박스
    표지(_is_cue, 변경 전·후 열 표)를 찾고, 그 뒤 첫 본문 표지(약한 표지 포함)를 박스 끝으로 본다.
    약한 표지('청약Home 앱 설치', '숙지한 후 청약') 뒤에 박스 표지가 더 있으면 그 표지는 박스 끝이
    아니다 (2026000502: 블록 첫 줄 '청약Home앱 설치 바로가기' 뒤에 '◎ 기존' 표가 이어진다).
    돌려주는 값: (박스 끝 자리 또는 본문 표지가 없으면 None, 마지막 박스 표지 자리).
    """
    strong: _Pos | None = None
    last_cue = start
    for k in range(start[0], region_end):
        block = out[k]
        if k > start[0] and _table_is_strong_end(block):
            strong = (k, 0)
            break
        if _table_is_cue(block):
            last_cue = max(last_cue, (k, 0))
        lines = block.text.splitlines()
        for n in range(start[1] if k == start[0] else 0, len(lines)):
            if (k, n) != start and _is_strong_end(lines[n]):
                strong = (k, n)
                break
            if _is_cue(lines[n]):
                last_cue = (k, n)
        if strong is not None:
            break
    for k in range(last_cue[0], region_end):
        if strong is not None and k > strong[0]:
            break
        if k > last_cue[0] and _table_is_strong_end(out[k]):
            return (k, 0), last_cue
        lines = out[k].text.splitlines()
        for n in range(last_cue[1] + 1 if k == last_cue[0] else 0, len(lines)):
            if strong is not None and (k, n) >= strong:
                return strong, last_cue
            if _is_weak_end(lines[n]):
                return (k, n), last_cue
    return strong, last_cue


def _cut_at(out: list[ParsedBlock], sections: list[str | None], pos: _Pos) -> int:
    """박스 끝 자리(pos)를 블록 번호로 바꾼다: pos 블록부터 박스 밖이다.

    본문 첫 줄이 표시 없는 글 블록 중간에 있으면 그 줄 앞에서 블록을 나눈다. 박스로 읽은 블록이나
    표의 중간이면 그 블록까지 박스에 둔다. out·sections를 그 자리에서 고친다.
    """
    k, n = pos
    if n == 0:
        return k
    block = out[k]
    if block.kind is BlockKind.TEXT and sections[k] is None:
        lines = block.text.splitlines()
        head, tail = "\n".join(lines[:n]).strip(), "\n".join(lines[n:]).strip()
        if not head:
            return k
        if tail:
            out[k : k + 1] = [replace(block, text=head), replace(block, text=tail)]
            sections.insert(k + 1, None)
    return k + 1


def _problem(out: Sequence[ParsedBlock], sections: Sequence[str | None]) -> tuple[str, str] | None:
    """박스 표시 결과를 믿고 게시할 수 없는 이유 (fail-closed 검사). 없으면 None.

    - 변경 전 문구 표지가 박스 블록(구역이 붙은 블록)에 있는데 인용 불가(변경전·섞인 내용)
      블록이 하나도 없다. 표지가 전혀 없는 박스(안내 문장뿐, 바뀐 문구는 본문에만: '…를
      정정공고 합니다' 뒤 바로 본문)는 알림뿐인 박스로 보고 게시한다.
    - 1~2쪽의 인용 가능한 블록(박스 밖·안내 문구·변경후)에 변경 전 표지 줄이 남았다
      (박스 범위를 잘못 읽어 변경 전 문구가 인용될 수 있다).
    """
    noncitable = any(s in NON_CITABLE_SECTIONS for s in sections)
    last_page = max((b.page for b, s in zip(out, sections, strict=True) if s), default=0)
    if not noncitable:
        marker = next(
            (b for b, s in zip(out, sections, strict=True) if s and _has_old_text_marker(b)),
            None,
        )
        if marker is not None:
            return (
                PROBLEM_NO_NONCITABLE,
                f"변경 전 문구 표지가 있는데(쪽 {marker.page}) 인용 불가로 표시한 박스 블록이 없다",
            )
    for k, (block, section) in enumerate(zip(out, sections, strict=True)):
        if block.page > max(BOX_MAX_PAGE, last_page) or section in NON_CITABLE_SECTIONS:
            continue
        # 안내 문구 블록 끝의 열 제목 줄('페이지 정정 전 정정 후', '정정 전')은 뒤따르는 내용 블록
        # (안내 문구인 항목 제목 '※ 공급금액 및 납부일정(9페이지)'은 건너뛴다)이 인용 불가면 괜찮다
        following = next((s for s in sections[k + 1 :] if s != SECTION_NOTICE), None)
        heading_ok = section == SECTION_NOTICE and following in NON_CITABLE_SECTIONS
        line = next(
            (
                x
                for x in block.text.splitlines()
                if _is_before_label(x) and not (heading_ok and _is_label_only(x))
            ),
            None,
        )
        if line is not None:
            where = "박스 밖" if section is None else section
            return (
                PROBLEM_BEFORE_CITABLE,
                f"{where} 블록(쪽 {block.page})에 변경 전 표지 줄이 인용 가능하게 남았다: "
                f"{_flat(line)[:40]!r}",
            )
    return None


def analyze_correction_box(
    blocks: Sequence[ParsedBlock], *, is_correction: bool = False
) -> CorrectionBox:
    """1~2쪽 블록에서 정정 안내 박스를 찾아 블록을 나누고 박스 블록에 SECTION_*을 붙인다.

    is_correction: 정정공고 문서인지 (documents.kind='correction'). 그러면 안내 문장이 없어도
    박스 표지(머리 문구 '■ 정정내용', '변경전·변경후'·'기존·정정' 표지와 열, '…에서 …로 정정')로
    박스를 찾는다. 원공고에는 쓰지 않는다(본문의 '기존' 같은 낱말로 박스를 지어내지 않게).
    입력 블록의 제어 문자는 먼저 공백으로 바꾼다(chunking.sanitize_blocks, 적재 경로의 입구):
    박스 문구(note)·나눈 블록·청크가 모두 같은 정리된 글에서 나온다.
    """
    blocks = sanitize_blocks(blocks)
    located = _find_statement(blocks)
    cue = _find_cue(blocks) if is_correction else None
    if located is None and cue is None:
        return CorrectionBox(tuple(blocks), (None,) * len(blocks), None)
    origin = min(i for i in (cue, located.index if located else None) if i is not None)

    out: list[ParsedBlock] = blocks[:origin]
    first_piece: dict[int, int] = {}
    for index in range(origin, len(blocks)):
        first_piece[index] = len(out)
        block = blocks[index]
        out.extend(_split_at_headers(block) if block.page <= BOX_MAX_PAGE else [block])
    region_end = next((i for i in range(origin, len(out)) if out[i].page > BOX_MAX_PAGE), len(out))
    sections: list[str | None] = [None] * len(out)
    box_from = first_piece[origin]
    if located is not None:
        start = first_piece[located.index]
        reason = _reason(located.body)
    else:
        start = box_from
        reason = _cue_reason(out[start])
    if located is not None and located.in_text:
        # 안내 문장이 든 조각 (머리 줄 앞에서 나눴으므로 start부터 찾는다)
        first = next(
            (i for i in range(start, region_end) if _STATEMENT.search(_flat(out[i].text))), start
        )
        sections[first] = SECTION_NOTICE
        walk_from = first + 1
    else:  # 문장이 제목에만 있거나 문장이 없다: 그 블록부터 항목이다
        walk_from = start
    heads = _new_headers(out, walk_from, region_end)
    drafts: list[_Draft] = []
    by_key: dict[tuple[int | None, str | None], _Draft] = {}

    def draft_for(header: _Header) -> _Draft:
        key = (header.page, header.title)
        if key not in by_key:
            by_key[key] = _Draft(header.page, header.title)
            drafts.append(by_key[key])
        return by_key[key]

    def next_header(after: int) -> int | None:
        return next((k for k in range(after, region_end) if k in heads), None)

    gap = 0
    i = walk_from
    # 글로 풀린 C형 표의 첫 블록 (열 제목 줄이 든 블록의 다음). 안내 문장 블록에 있을 수도 있다
    flat_from: int | None = None
    if located is not None and located.in_text and _has_flat_columns(out[walk_from - 1]):
        if _split_flat_columns_tail(out, sections, walk_from - 1):
            region_end += 1
        flat_from = walk_from
        i = region_end
    while i < region_end:
        block = out[i]
        header = heads.get(i)
        if header is not None and header.kind in ("before", "after"):
            draft = draft_for(header)
            section = SECTION_BEFORE if header.kind == "before" else SECTION_AFTER
            parts = draft.before if header.kind == "before" else draft.after
            sections[i] = section
            if header.rest:
                parts.append(header.rest)
            following = next_header(i + 1)
            own_content = 1 if not header.rest else 0
            if header.kind == "before":
                # 변경전은 다음 머리 줄(보통 변경후) 전까지 모두. 머리 줄이 더 없으면 한 블록만
                stop = following if following is not None else i + 1 + own_content
            else:
                # 변경후는 머리 줄 블록에 내용이 없을 때 다음 한 블록까지
                stop = i + 1 + own_content
                if following is not None:
                    stop = min(stop, following)
            stop = min(stop, region_end)
            for k in range(i + 1, stop):
                sections[k] = section
                parts.append(_content_text(out[k]))
            i = stop
            if header.kind == "after" and i not in heads:
                break  # 변경후 뒤가 새 머리 줄이 아니면 박스 끝
            continue
        if header is not None:  # B: 쪽만 있는 항목 제목
            draft = draft_for(header)
            sections[i] = SECTION_MIXED if header.rest else SECTION_NOTICE
            if header.rest:
                draft.mixed.append(header.rest)
                _add_table_values(draft, block)
            following = next_header(i + 1)
            k = i + 1
            while (
                k < region_end
                and (following is None or k < following)
                and out[k].page == block.page
                and k - i <= MAX_MIXED_BLOCKS
                and not _is_body_block(out[k])
            ):
                sections[k] = SECTION_MIXED
                draft.mixed.append(_content_text(out[k]))
                _add_table_values(draft, out[k])
                k += 1
            i = k
            if i not in heads:
                break
            continue
        columns = (
            _before_after_columns(block.table)
            if block.kind is BlockKind.TABLE and block.table is not None
            else None
        )
        if columns is not None and block.table is not None:  # C: '정정 전 | 정정 후' 표
            sections[i] = SECTION_MIXED
            for entry in _table_entries(block.table, columns, None):
                drafts.append(_Draft(entry.original_page_ref, entry.title, fixed=entry))
            i += 1
            continue
        if drafts:
            break
        if _has_flat_columns(block):
            if _split_flat_columns_tail(out, sections, i):
                region_end += 1
            sections[i] = SECTION_NOTICE
            flat_from = i + 1
            break
        gap += 1
        if gap > MAX_GAP_BLOCKS:
            break
        i += 1

    page_tail: int | None = None  # 글로 풀린 표 블록에서 떼어 낸 다음 쪽 본문 (박스 밖)
    if flat_from is not None and not drafts:
        page = out[flat_from - 1].page
        # 박스 쪽에서 시작해 다음 쪽으로 이어진 블록은 다음 쪽 본문을 떼어 박스 밖에 둔다
        k = flat_from
        while k < region_end:
            split = _split_page_tail(out[k], page) if out[k].page == page else None
            if split is not None:
                out[k : k + 1] = split
                sections.insert(k + 1, None)
                region_end += 1
                k += 1
                page_tail = k if page_tail is None else page_tail
            k += 1
        covered, entries = _flat_table(out, flat_from, region_end, page)
        for k in covered:
            sections[k] = SECTION_MIXED
        drafts.extend(_Draft(e.original_page_ref, e.title, fixed=e) for e in entries)

    structured = any(s in (SECTION_BEFORE, SECTION_AFTER, SECTION_MIXED) for s in sections)
    if located is not None and located.in_text:
        # 안내 문장 블록에 이어 붙은 박스 내용은 떼어 낸다 (안내 문구는 인용 가능, 내용은 불가)
        statement = walk_from - 1
        tail_text = _has_old_text_marker(out[statement])
        split = _split_statement_tail(out[statement]) if not structured or tail_text else None
        if split is not None:
            out[statement : statement + 1] = split
            sections.insert(statement + 1, None)
            region_end += 1
            page_tail = None if page_tail is None else page_tail + 1

    # 박스 범위: 첫 박스 표지부터 박스 밖 첫 본문 앞까지. 구조로 읽지 못한 블록은 섞인 내용이다.
    # 본문 표지가 없으면 구조를 못 읽은 박스는 2쪽 끝까지, 구조를 읽은 박스는 마지막 표지 블록까지.
    # 박스는 3쪽 이후로 이어질 수 있으므로 BOX_SPILL_MAX_PAGE까지 본다.
    scan_end = next(
        (i for i in range(box_from, len(out)) if out[i].page > BOX_SPILL_MAX_PAGE), len(out)
    )
    end_pos, last_cue = _box_end(out, (box_from, _first_cue_line(out[box_from])), scan_end)
    if end_pos is not None:
        end = _cut_at(out, sections, end_pos)
    elif structured:
        # 마지막 표지 블록까지. 그 표지가 블록 끝의 머리 줄('변경 전 입주자모집공고 54P')이면
        # 내용은 다음 블록(대개 다음 쪽)에 있으므로 한 블록 더
        end = last_cue[0] + 1
        lines = [x for x in out[last_cue[0]].text.splitlines() if x.strip()]
        if lines and _is_cue(lines[-1]) and _is_label_only(lines[-1]):
            end = min(end + 1, scan_end)
    else:  # 마지막 표지가 있는 쪽(2쪽보다 앞이면 2쪽)의 끝까지
        through = max(BOX_MAX_PAGE, out[last_cue[0]].page)
        end = next((i for i in range(box_from, len(out)) if out[i].page > through), len(out))
    if page_tail is not None:
        end = min(end, page_tail)
    for k in range(box_from, end):
        if sections[k] is None:
            sections[k] = SECTION_NOTICE if _is_statement_block(out[k]) else SECTION_MIXED
    # 변경 전 문구 표지가 든 인용 가능 블록(안내 문구·변경후)은 인용하지 않는다:
    # '분양승인일 오기로 2022.05.26.에서 2022.05.27.로 정정함' (2022000341), 변경후 표 캡션으로
    # 반복된 항목 제목 '… 표기 정정 : (기존) 거실+안방+알파룸 → (변경) …' (2023000281)
    for k, section in enumerate(sections):
        if section in (SECTION_NOTICE, SECTION_AFTER) and _has_old_text_marker(out[k]):
            sections[k] = SECTION_MIXED

    box_texts = [
        *([located.body] if located is not None else []),
        *(out[k].text for k, s in enumerate(sections) if s is not None),
    ]
    note = CorrectionNote(
        correction_date=_correction_date(box_texts),
        reason=reason,
        entries=tuple(d.build() for d in drafts),
    )
    return CorrectionBox(tuple(out), tuple(sections), note, _problem(out, sections))


def extract_correction_note(
    source: Sequence[ParsedBlock] | Sequence[str], *, is_correction: bool = False
) -> CorrectionNote | None:
    """정정 안내 박스를 읽는다. 박스가 없으면 None.

    source: 파싱한 블록(1~2쪽만 넘겨도 된다) 또는 쪽별 텍스트(1쪽부터).
    쪽별 텍스트에는 표 구조가 없으므로 표로 된 변경 전·후 내용은 비어(None) 있을 수 있다.
    is_correction: analyze_correction_box와 같다 (정정공고 문서면 안내 문장 없는 박스도 찾는다).
    """
    blocks: list[ParsedBlock] = []
    for index, item in enumerate(source):
        if isinstance(item, str):
            blocks.append(ParsedBlock("", index + 1, BlockKind.TEXT, "", "", item))
        else:
            blocks.append(item)
    return analyze_correction_box(blocks, is_correction=is_correction).note


# ---------------------------------------------------------------------------
# 청크 표시
# ---------------------------------------------------------------------------

# 같은 내용이 여러 구역에 나오면 더 엄격한(인용 불가) 쪽을 따른다.
_STRICTNESS = {SECTION_NOTICE: 0, SECTION_AFTER: 1, SECTION_MIXED: 2, SECTION_BEFORE: 3}


def _piece_texts(block: ParsedBlock, max_chars: int, overlap_chars: int) -> list[str]:
    """chunking.chunk_blocks가 이 블록에서 만드는 조각 텍스트 (같은 규칙, 같은 제어 문자 정리)."""
    block = sanitize_block(block)
    if block.kind is BlockKind.TABLE and block.table is not None:
        return [text for text, _, _ in split_table(block.table, block.heading, max_chars)]
    return split_text(block.text, max_chars, overlap_chars)


def mark_correction_chunks(
    chunks: Sequence[Chunk],
    box: CorrectionBox,
    *,
    max_chars: int = CHUNK_MAX_CHARS,
    overlap_chars: int = CHUNK_OVERLAP_CHARS,
) -> list[Chunk]:
    """box.blocks를 청킹한 청크 중 박스에서 나온 청크에 metadata[META_SECTION]을 붙인다.

    max_chars·overlap_chars는 chunk_blocks에 준 값과 같아야 한다. 청크와 블록은 조각의
    내용 해시(content_hash)로 맞추고, 박스가 있는 쪽 범위 밖의 청크는 건드리지 않는다
    (본문에 같은 표가 다시 나와도 본문 쪽 청크는 표시하지 않는다).

    다음은 CorrectionMarkingError(code=PROBLEM_*)로 멈춘다. 적재는 그 문서를 게시하지 않고
    이유를 남긴다(격리). 조용히 넘어가면 변경 전 문구가 표시 없이 인용 가능한 청크로 남는다.
    - 박스 분석이 게시할 수 없다고 본 경우 (box.problem: 변경 전 표지가 있는데 인용 불가 블록이
      없음, 1~2쪽의 인용 가능한 블록에 변경 전 표지 줄이 남음)
    - 박스(note)가 있는데 어느 청크에도 구역이 붙지 않음 (청킹 설정이 다르거나 다른 블록으로 청킹)
    - 인용 불가 구역(변경전·섞인 내용) 블록의 조각 중 맞는 청크가 없는 것이 있음
    - 변경 전 문구 표지가 있는 박스인데 인용 불가로 표시된 청크가 하나도 없음
    """
    if box.note is None:
        return list(chunks)
    document = chunks[0].document_id if chunks else "?"
    # 분석 결과를 다시 검사한다 (직접 만든 CorrectionBox도 같은 규칙으로 막는다)
    problem = box.problem or _problem(box.blocks, box.sections)
    if problem is not None:
        code, detail = problem
        raise CorrectionMarkingError(f"{document}: [{code}] {detail}", code)
    by_hash: dict[str, str] = {}
    for block, section in zip(box.blocks, box.sections, strict=True):
        if section is None:
            continue
        for text in _piece_texts(block, max_chars, overlap_chars):
            digest = content_hash(text)
            known = by_hash.get(digest)
            if known is None or _STRICTNESS[section] > _STRICTNESS[known]:
                by_hash[digest] = section
    last_page = box.last_page
    marked: list[Chunk] = []
    matched: set[str] = set()
    for chunk in chunks:
        section = by_hash.get(chunk.content_hash) if chunk.page <= last_page else None
        if section is None:
            marked.append(chunk)
        else:
            matched.add(chunk.content_hash)
            marked.append(replace(chunk, metadata={**chunk.metadata, META_SECTION: section}))
    if not matched:
        raise CorrectionMarkingError(
            f"{document}: [{PROBLEM_NO_MARKED_CHUNK}] 정정 안내 박스가 있는데 표시된 청크가 없다 "
            f"(박스 구역 조각 {len(by_hash)}개, 청크 {len(chunks)}개; 청킹 설정·블록 확인)",
            PROBLEM_NO_MARKED_CHUNK,
        )
    missing = sorted(
        digest
        for digest, section in by_hash.items()
        if section in NON_CITABLE_SECTIONS and digest not in matched
    )
    if missing:
        raise CorrectionMarkingError(
            f"{document}: [{PROBLEM_UNMATCHED_PIECE}] 인용 불가 박스 조각 {len(missing)}개가 "
            f"어느 청크와도 맞지 않는다 (예: {missing[0][:12]}); "
            "변경 전 문구가 표시 없이 남을 수 있다",
            PROBLEM_UNMATCHED_PIECE,
        )
    return marked


def is_citable_section(section: str | None) -> bool:
    """현재 문구로 인용해도 되는 구역인지 (박스 밖 = None은 인용 가능)."""
    return section not in NON_CITABLE_SECTIONS
