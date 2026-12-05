"""청약홈 APT 입주자모집공고 PDF 수집기 (계획서 3장 1단계 '수집').

청약홈 화면이 쓰는 요청을 그대로 따른다 (2026-12 확인).

1. 목록: GET  /ai/aia/selectAPTLttotPblancListView.do
   beginPd/endPd(YYYYMM, 최대 12개월), suplyAreaCode(지역, 빈 값=전국), pageIndex. 한 쪽에 10건.
   각 행 <tr data-hmno data-pbno>의 칸: 지역, 주택구분, 분양/임대, 주택명, 시공사, 문의처,
   모집공고일, 청약기간, 당첨자발표, ...
2. 상세: POST /ai/aia/selectAPTLttotPblancDetail.do (houseManageNo, pblancNo, gvPgmId)
   응답 HTML에서 글자가 '모집공고문'인 링크만 공고문 첨부(atchmnflSeqNo, atchmnflSn)로 본다.
3. PDF:  GET  static.applyhome.co.kr/ai/aia/getAtchmnfl.do

확인된 제약
- 청약홈은 최신 공고문 하나만 연결한다. 정정공고가 올라오면 링크가 정정본으로 바뀌고 이전
  첨부 순번은 받을 수 없다(500). 그래서 원공고를 남기려면 공고가 올라올 때부터 주기적으로
  수집해야 한다. 과거 공고는 정정본만 있을 수 있다.
- 정정본 파일명에는 대개 '정정' 낱말과 정정일이 붙지만 형식이 제각각이다(전국 1,637건에서 본
  예: '(2026.08.06.정정)', '(22. 8. 19. 정정)', '(정정2022.07.29.)', '(20220705정정)',
  "('23.07.03_정정공고)", '..._정정공고_수정.pdf', '...모집공고 240102정정.pdf', 날짜 없는
  '(정정)'). 파일명에 정정 표시가 전혀 없는 정정본도 있다. 정정본 PDF 첫 쪽에는 대개
  '정정내용' 상자('아래와 같이 정정합니다', 변경전/변경후, 원문 쪽수)가 있다.
- LH 공공분양·신혼희망타운 공고는 상세 화면에 공고문 파일 없이 'LH청약플러스 바로가기'
  (apply.lh.or.kr) 링크만 둔다. 전국 수집에서 링크가 없던 61건을 모두 다시 열어 보니 전부
  이 경우였고 getAtchmnfl 링크는 한 건도 없었다(2026-12-05). 그래서 링크 규칙은 넓히지 않고
  이런 화면을 no_attachment_lh로 따로 센다. 파일은 LH청약플러스에서 받아야 한다(이 수집기 밖).

종류 판정 (classify_document)
- 파일명: '정정' 낱말(정정·정정공고·정정공고문·추가정정·N차 정정·최종 정정 ...)이 어디에든
  있으면 정정본. '정정마을'처럼 다른 낱말 속 '정정'은 세지 않는다. 날짜는 그 낱말에 가장
  가까운 날짜 표현(YYYY.M.D, YY.M.D, YYYYMMDD, YYMMDD; 구분자 . _ 공백, 앞 작은따옴표 허용)
  이고, 실제 달력 날짜이며 공고일-30일 ~ 수집일 안에 있어야 한다. 연도 없는 '_11.28'은
  쓰지 않고 확인 사유에 적는다. '수정공고'·'변경공고'·'재공고'는 정정 표시가 아니다(내용을
  읽지 못했을 때만 확인 대상).
- 내용: PDF 1-2쪽 글자만 읽어 정정 상자 표지('아래와 같이 정정', '정정내용', '정정 전/후',
  제목의 '(정정)' 등)와 정정일('2026.08.06. 다음과 같이 정정합니다', '...일자로 ... 정정')을 찾는다.
  원공고에도 흔한 '변경 전/후', '아래와 같이 변경', '기존/정정' 표 머리 등은 파일명이 정정이라
  할 때 그 말을 뒷받침하는 데만 쓴다. PDF가 열리지 않으면 확인 대상(글자 없는 스캔본은 아님).
- 결정: 둘 다 정정 → 'both'. 파일명만 → 'filename'(내용이 확인해 주지 않으면 확인 대상).
  내용만 → 'content'. 같은 공고의 새 내용인데 둘 다 조용하면 → 'inferred'.
  정정일은 내용 > 파일명 > 목록 공고일(확인 대상) 순으로 쓴다. 날짜 출처는 base_date_source
  ('content_date' | 'filename_date' | 'notice_date' | 'collected_at')에 남긴다.
- 이미 모은 manifest는 `reclassify` 명령으로 같은 규칙에 맞춰 다시 판정한다(네트워크 없음).

문서 식별과 정정 이력
- 같은 공고 안에서는 내용(sha256)이 문서의 정체다. 첨부 번호만 바뀌고 바이트가 같으면 새
  문서를 만들지 않고 attachment_aliases.jsonl에 별칭으로 남겨 다음 실행에서 다시 받지 않는다.
- 공고에 이미 문서가 있는데 내용이 다른 새 첨부가 나오면, 파일명에 '정정'이 없어도 직전
  문서를 정정한 것으로 연결한다(kind_source="inferred", 로그에 남긴다).
- 처음 받은 문서가 정정본이면(원공고를 못 받은 과거 공고) 그 공고의 첫 판으로 기록한다.
  kind=correction은 그대로 두고 corrects_document_id는 None이다(화면 표기 '정정 반영본').
  검증·적재 쪽이 이 경우를 어떻게 다룰지는 거기서 정한다. 수집기는 사실대로 적기만 한다.
- 정정본의 기준일(base_date)은 정정일이다. 목록의 모집공고일은 notice_date로 따로 둔다.
  정정일을 모르면 목록 공고일로, 그것도 모르면 수집일(한국 시각)로 대신하며 이 대체는
  로그와 확인 대상에 남긴다.

- 한 상세 화면에 새 공고문 파일이 둘 이상 한꺼번에 나오면(링크 순서로는 판의 순서를 알 수
  없다) 판을 추론해 잇지 않는다. 파일명으로만 종류를 정하고 사람이 확인할 대상으로 남긴다.
- 새 첨부 번호의 바이트가 그 공고의 최신 문서가 아닌 예전 문서와 같으면(사이트가 예전 판으로
  되돌린 것으로 보인다) 별칭으로 남기되 확인 대상으로 올린다. manifest의 최신 판은 바꾸지 않는다.
- 알려진 한계(의도한 절충): 이미 받은 첨부 번호는 내려받기 전에 건너뛴다. 그래서 같은 첨부
  번호 아래 바이트가 바뀌면 알아채지 못한다. 청약홈은 정정 때 새 번호를 쓰므로(확인된 제약)
  재실행마다 모든 PDF를 다시 받는 비용보다 이 위험이 작다고 보았다.

수집 예절과 안전: 요청 간격 최소 1초(설정으로 낮출 수 없음), 재시도 백오프(최소 1초,
429/503의 Retry-After 존중), 식별 가능한 User-Agent. 이미 받은 문서는 manifest와 별칭으로
건너뛰어 재실행해도 다시 받지 않는다. PDF는 임시 파일에 쓴 뒤 os.replace로 바꿔 넣고,
같은 out_dir에서 두 실행이 겹치지 않게 잠금 파일을 둔다. manifest의 path는 out_dir 기준
상대 경로이며, 예전 실행이 남긴 cwd 기준 경로도 읽을 수 있다.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import hashlib
import html
import json
import logging
import os
import re
import shutil
import sys
import time
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from housing_rag.domain import DocumentKind, SourceDocument

BASE = "https://www.applyhome.co.kr/ai/aia/"
LIST_URL = BASE + "selectAPTLttotPblancListView.do"
DETAIL_URL = BASE + "selectAPTLttotPblancDetail.do"
FILE_URL = "https://static.applyhome.co.kr/ai/aia/getAtchmnfl.do"
GV_PGM_ID = "AIA01M01"
PAGE_SIZE = 10
MAX_PAGES_PER_WINDOW = 1000  # 사이트가 pageIndex를 무시할 때의 안전판
USER_AGENT = "Mozilla/5.0 (compatible; housing-notice-rag research collector; 1 req/s)"
SOURCE_NAME = "청약홈"
MIN_INTERVAL_S = 1.0  # 요청 간격·백오프의 하한. CLI로 낮출 수 없다
MAX_RETRY_AFTER_S = 300.0
ANNOUNCEMENT_LINK_TEXT = "모집공고문"
MANIFEST_NAME = "manifest.jsonl"
ALIASES_NAME = "attachment_aliases.jsonl"
LOCK_NAME = ".collect.lock"
KST = timezone(timedelta(hours=9))

logger = logging.getLogger(__name__)

_TR_RE = re.compile(r"<tr\b([^>]*)>(.*?)</tr>", re.S | re.I)
_HMNO_RE = re.compile(r"""\bdata-hmno\s*=\s*["']?(\d+)""", re.I)
_PBNO_RE = re.compile(r"""\bdata-pbno\s*=\s*["']?(\d+)""", re.I)
_TD_RE = re.compile(r"<td\b[^>]*>(.*?)</td>", re.S | re.I)
_TOTAL_RE = re.compile(r"총게시물\s*:\s*(?:<[^>]+>\s*)*([\d,]+)")
_ANCHOR_RE = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.S | re.I)
_FILE_LINK_RE = re.compile(r"getAtchmnfl\.do\?([^\"'\s>]+)")
_LH_LINK_RE = re.compile(r"""href\s*=\s*["']?https?://(?:www\.)?apply\.lh\.or\.kr""", re.I)
_DATE_RE = re.compile(r"(\d{4})[-.](\d{1,2})[-.](\d{1,2})")
_YYYYMM_RE = re.compile(r"\d{6}")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.S | re.I)

# --- 파일명의 정정 표시 -----------------------------------------------------------
# '정정' 낱말. 앞뒤가 한글이면 다른 낱말의 일부('정정마을')라 세지 않는다. 단 앞의 '추가',
# '최종', '모집'(입주자모집정정공고), '공고'(입주자모집공고정정), '재'(재정정), 'N차'와 뒤의
# '공고/공고문/공고전문/신고/사항/내용/본/안내/반영(본)/완료/후/판/입주자모집공고'는 같은
# 표시로 본다.
_CORRECTION_TOKEN_RE = re.compile(
    r"(?:(?<![가-힣])|(?<=추가)|(?<=최종)|(?<=모집)|(?<=공고)|(?<=재)|(?<=\d차))"
    r"정정"
    r"(?:공고전문|공고문|공고|신고|사항|내용|본|안내|반영본|반영|완료|후|판"
    r"|입주자모집공고문|입주자모집공고)?"
    r"(?![가-힣])"
)
# 파일명의 날짜 표현. 'YYYY.M.D' / 'YY.M.D' (구분자 . _ 공백, 뒤 공백 허용), 'YYYYMMDD', 'YYMMDD'.
# 앞 작은따옴표('23.07.03) 허용. 앞뒤가 숫자면(공고번호 2022000908 등) 날짜가 아니다.
_FILENAME_DATE_RE = re.compile(
    r"(?<!\d)'?(?:"
    r"(?P<y>\d{4}|\d{2})[._ ]\s*(?P<m>\d{1,2})[._ ]\s*(?P<d>\d{1,2})(?!\d)"
    r"|(?P<c8>\d{8})(?!\d)"
    r"|(?P<c6>\d{6})(?!\d)"
    r")"
)
_PERCENT_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}")
# 연도 없는 날짜('_11.28', '_0706'). 정정일로 쓰지 않고 확인 사유에만 적는다: '12.06공고기준'처럼
# 공고일을 가리키기도 해서 연도를 짐작해 붙이면 틀릴 수 있다.
_PARTIAL_DATE_RE = re.compile(
    r"(?<![\d.])(?P<m>\d{1,2})\.(?P<d>\d{1,2})(?![\d.]*\d)|(?<!\d)(?P<mm>\d{2})(?P<dd>\d{2})(?!\d)"
)
# '정정'은 아니지만 정정본일 수 있는 낱말. 종류는 원공고로 두고, 내용을 보지 못했을 때만 확인 대상.
_MAYBE_CORRECTION_RE = re.compile(r"변경공고|수정공고|재공고")

# --- PDF 1-2쪽의 정정 표지 (공백을 모두 지운 글에서 찾는다) ------------------------------
# 분명한 표지: 하나만 있어도 정정 상자가 있다고 본다.
_CONTENT_STRONG = (
    ("아래와 같이 정정", re.compile(r"(?:아래와|다음과|위와)같이.{0,12}?정정")),
    (
        "정정합니다",
        re.compile(r"정정(?:공고|공지|신고)?(?:합니다|하오니|하여|함|하였|했|되었|됨)"),
    ),
    ("정정내용", re.compile(r"정정(?:내용|사항|내역|안내|부분|부문)")),
    ("공고정정", re.compile(r"공고정정")),  # '입주자모집공고정정-', '[공고정정사항]'
    ("정정 전/후", re.compile(r"정정전.{0,3000}?정정후", re.S)),
    ("제목 (정정)", re.compile(r"[\[(（［]정정(?:공고|신고)?[\])）］]")),
)
_CONTENT_TITLE_SPAN = 300  # 1쪽 앞부분(제목 줄)에 '정정공고'가 있으면 분명한 표지
# 원공고의 안내문('오류가 있을 경우 정정하여 재공고할 수 있습니다', '공고 이후 정정사항은
# 홈페이지에 게시합니다')은 정정을 말하지 않는다. 이 표지들은 앞뒤 몇 글자에 조건·예고 낱말이
# 있으면 그 자리를 세지 않는다(같은 글의 다른 자리에서 조건 없이 나오면 센다).
_CONDITIONAL_MARKERS = frozenset({"아래와 같이 정정", "정정합니다", "정정내용"})
# 앞쪽은 바로 앞 몇 글자만 본다: 앞 문장 끝('...할 수 있습니다. 4쪽을 정정하였습니다')을 잡지 않게.
_CONDITIONAL_BEFORE_RE = re.compile(r"경우|이후|발생시|있을시|필요시|있으면")
_CONDITIONAL_AFTER_RE = re.compile(r"경우|수있|예정|될수|있으면|있을시")
_CONDITIONAL_BEFORE = 6
_CONDITIONAL_AFTER = 12
# 약한 표지: 정정본일 수 있지만 원공고에도 나올 수 있다. 판정에는 쓰지 않고 확인 대상만 만든다.
_CONTENT_WEAK = (
    ("변경 전/후", re.compile(r"변경전.{0,3000}?변경후", re.S)),
    ("정정공고", re.compile(r"정정공고")),
)
# 1쪽 앞부분에 '정정전'이나 '변경전'만 있는 짧은 정정 메모('고객상담 대표번호 정정전 1533-0507
# ... 변경')도 약한 표지로 본다. 원공고면 확인 대상이 된다.
_CONTENT_HEAD_WEAK = (("앞쪽 정정전/변경전", re.compile(r"정정전|변경전")),)
# 받침 표지: 원공고에도 흔해서 혼자서는 아무 뜻이 없다. 파일명이 정정이라 할 때 그 말을
# 뒷받침하는 데만 쓴다(원공고에서는 확인 사유도 만들지 않는다).
_CONTENT_SUPPORT = (
    ("아래와 같이 변경", re.compile(r"(?:아래와|다음과)같이.{0,12}?변경")),
    ("변경내용", re.compile(r"변경(?:내용|사항|안내)")),
    ("수정 전/후", re.compile(r"수정전.{0,3000}?수정후", re.S)),
    ("기존/정정", re.compile(r"기존정정")),  # 표 머리 '구분 | 기 존 | 정 정'
)
# PDF에 따라 낱말 사이를 공백 대신 NUL 등 제어 문자로 내보낸다: 이것도 지우고 찾는다.
_CONTENT_BLANK_RE = re.compile(r"[\s\x00-\x1f\u200b]+")
_CONTENT_DATE = (
    r"'?(?:(?P<y>\d{4})|(?P<yy>\d{2}))[.\-/](?P<m>\d{1,2})[.\-/](?P<d>\d{1,2})\.?"
    r"|(?P<ky>\d{4})년(?P<km>\d{1,2})월(?P<kd>\d{1,2})일"
)
_WEEKDAY = r"(?:\([월화수목금토일]\))?"
# 정정일을 말하는 문장. 원공고일('2022.07.22.(금)일자로 공고한 ...')은 잡지 않는다.
_CONTENT_DATE_PATTERNS = (
    # '2026.08.06. 다음과 같이 정정합니다'
    re.compile(rf"(?<!\d)(?:{_CONTENT_DATE}){_WEEKDAY}[)\]]?(?:아래와|다음과)같이.{{0,6}}?정정"),
    # '2024.08.14. 일자로 아래와 같이 정정합니다'
    re.compile(
        rf"(?<!\d)(?:{_CONTENT_DATE}){_WEEKDAY}(?:일자로|자로|부로)"
        r"(?:(?!공고한|공고된|게재|게시|승인).){0,20}?정정"
    ),
    # '[정정공고 : 2023.10.11]', '정정공고일 2025.01.02', '정정일자: ...'
    re.compile(rf"정정(?:공고)?(?:일자?[:：]?|[:：])(?:{_CONTENT_DATE})"),
    # '주택과-45911호(2022.11.11.)로 입주자모집공고 정정 승인'
    re.compile(rf"(?<!\d)(?:{_CONTENT_DATE})\)?로?(?:입주자)?(?:모집공고)?정정승인"),
    # '기존 [2023.12.22.] ... 변경 [2024.01.02.]'
    re.compile(rf"(?:변경|정정)\[(?:{_CONTENT_DATE})\]"),
)
CONTENT_PAGES = 2
_NO_DATE_REASON = "correction in filename without a date"
_EMPTY_REASON = "empty filename"


@dataclass(frozen=True)
class NoticeRef:
    """목록 한 행."""

    house_manage_no: str
    pblanc_no: str
    region: str
    house_type: str  # 민영 / 국민
    supply_kind: str  # 분양주택 / 분양전환 가능임대 ...
    name: str
    notice_date: date | None


@dataclass(frozen=True)
class ListPage:
    """목록 한 쪽. malformed는 공고 행처럼 보이지만 읽지 못한 행 수."""

    refs: list[NoticeRef]
    total: int | None
    malformed: int = 0

    @property
    def row_count(self) -> int:
        """화면이 이 쪽에 낸 행 수 (읽은 행 + 못 읽은 행). 쪽이 가득 찼는지 판단에 쓴다."""
        return len(self.refs) + self.malformed


@dataclass(frozen=True)
class AttachmentRef:
    house_manage_no: str
    pblanc_no: str
    seq_no: str  # atchmnflSeqNo
    sn: str  # atchmnflSn

    @property
    def document_id(self) -> str:
        return f"applyhome-{self.house_manage_no}-{self.seq_no}-{self.sn}"

    def params(self) -> dict[str, str]:
        return {
            "houseManageNo": self.house_manage_no,
            "pblancNo": self.pblanc_no,
            "atchmnflSeqNo": self.seq_no,
            "atchmnflSn": self.sn,
        }


@dataclass(frozen=True)
class DetailPage:
    """상세 화면에서 읽은 것.

    attachments: 글자가 '모집공고문'인 첨부 링크.
    other_file_links: 그 밖의 getAtchmnfl 링크 수 (무시하지만 센다).
    recognised: 화면에 보이는 글(태그·스크립트 밖)에 '주택관리번호 <번호>' 줄이나 주택명이
    있는가. 링크가 없을 때 '공고문이 없는 정상 화면'과 '오류처럼 보이는 화면'을 가른다.
    숨은 input 값이나 스크립트 안의 번호는 세지 않는다.
    lh_link: 'LH청약플러스 바로가기'(apply.lh.or.kr) 링크가 있는가. LH 공공분양·신혼희망타운
    공고는 청약홈에 공고문 파일 없이 이 링크만 둔다(2026-12, 링크 없는 61건 모두 확인).
    """

    attachments: list[AttachmentRef]
    other_file_links: int
    recognised: bool
    lh_link: bool = False


@dataclass(frozen=True)
class FilenameInfo:
    """파일명으로 판단한 문서 종류. review_reason이 있으면 사람이 확인할 대상."""

    kind: DocumentKind
    correction_date: date | None = None
    review_reason: str | None = None


@dataclass(frozen=True)
class ContentInfo:
    """PDF 1-2쪽 글자로 본 정정 표지.

    status: 'ok' | 'no_text'(글자 없음, 스캔본 등) | 'error'(열지 못함) | 'missing'(파일 없음).
    markers: 분명한 정정 표지 이름들. weak_markers: 약한 표지(원공고면 확인 사유).
    support_markers: 받침 표지(파일명이 정정이라 할 때만 확인으로 본다).
    correction_date: 정정일 문장에서 읽은 날짜(여럿이면 가장 늦은 날). date_note: 버린 날짜 등.
    """

    status: str
    markers: tuple[str, ...] = ()
    weak_markers: tuple[str, ...] = ()
    correction_date: date | None = None
    date_note: str | None = None
    support_markers: tuple[str, ...] = ()

    @property
    def is_correction(self) -> bool:
        return bool(self.markers)


@dataclass(frozen=True)
class Classification:
    """파일명 + 내용으로 내린 최종 판정. reasons가 있으면 확인 대상."""

    kind: DocumentKind
    kind_source: str  # 'filename' | 'content' | 'both' | 'inferred'
    correction_date: date | None
    base_date: date
    base_date_source: str  # 'content_date' | 'filename_date' | 'notice_date' | 'collected_at'
    reasons: tuple[str, ...] = ()


@dataclass
class ManifestRecord:
    """수집한 문서 한 건. manifest.jsonl 한 줄.

    처음 15개 필드는 첫 버전의 형식이다. 뒤에 붙은 필드는 기본값이 있어 예전 줄도 읽힌다.
    path는 out_dir 기준 상대 경로로 쓰고, load_manifest가 절대 경로로 풀어 준다.
    """

    notice_id: str
    document_id: str
    kind: str
    region: str
    house_type: str
    supply_kind: str
    name: str
    notice_date: str | None  # 목록의 모집공고일 (원공고일)
    source_url: str
    filename: str
    checksum: str
    size: int
    path: str
    collected_at: str
    corrects_document_id: str | None = None
    correction_date: str | None = None  # 정정일 (내용 > 파일명)
    kind_source: str = "filename"  # "filename" | "content" | "both" | "inferred"
    base_date: str | None = None
    # "content_date" | "filename_date" | "notice_date" | "collected_at"
    # (예전 줄: "correction_date" = 파일명 접두어의 정정일)
    base_date_source: str | None = None
    review_reason: str | None = None

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        out_dir: Path | None = None,
        log: Callable[[str], None] = logger.warning,
    ) -> ManifestRecord:
        """manifest 한 줄 → 레코드. 모르는 키는 버리고(로그), 예전 줄의 빈 필드를 채운다."""
        known = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - known)
        if unknown:
            log(f"manifest {data.get('document_id')}: ignoring unknown keys {unknown}")
        record = cls(**{k: v for k, v in data.items() if k in known})
        if record.kind == DocumentKind.CORRECTION.value and record.correction_date is None:
            info = classify_filename(record.filename)
            if info.correction_date is not None:
                record.correction_date = info.correction_date.isoformat()
        if out_dir is not None:
            record.path = resolve_document_path(record.path, out_dir)
        return record

    def resolved_base_date(self) -> tuple[date, str]:
        """(기준일, 출처). 저장된 값이 있으면 그것, 없으면(예전 줄) 같은 규칙으로 계산한다."""
        if self.base_date:
            return date.fromisoformat(self.base_date), self.base_date_source or "stored"
        return compute_base_date(
            DocumentKind(self.kind),
            date.fromisoformat(self.correction_date) if self.correction_date else None,
            date.fromisoformat(self.notice_date) if self.notice_date else None,
            datetime.fromisoformat(self.collected_at),
        )

    def to_source_document(self) -> SourceDocument:
        base, source = self.resolved_base_date()
        if source == "collected_at":
            logger.warning(
                "%s: base_date falls back to the collection date %s", self.document_id, base
            )
        return SourceDocument(
            notice_id=self.notice_id,
            document_id=self.document_id,
            kind=DocumentKind(self.kind),
            source_url=self.source_url,
            source_name=SOURCE_NAME,
            base_date=base,
            collected_at=datetime.fromisoformat(self.collected_at),
            checksum=self.checksum,
            path=self.path,
            corrects_document_id=self.corrects_document_id,
        )


# ---------------------------------------------------------------------------
# 순수 파싱 함수 (테스트 대상)
# ---------------------------------------------------------------------------


def _cell_text(cell_html: str) -> str:
    text = html.unescape(re.sub(r"<[^>]+>", " ", cell_html))
    return re.sub(r"\s+", " ", text).strip()


def _parse_date(text: str) -> date | None:
    m = _DATE_RE.search(text)
    if not m:
        return None
    try:
        return date(int(m[1]), int(m[2]), int(m[3]))
    except ValueError:
        return None


def parse_list_page(page_html: str) -> ListPage:
    """목록 HTML → ListPage. 총게시물 표시가 없으면 total=None.

    data-hmno가 있는데 칸이 7개 미만인 행, 칸은 7개 이상인데 data-hmno가 없는 행은
    malformed로 센다. 제목 행(<th>)이나 '결과 없음' 한 칸 행은 세지 않는다.
    """
    total_m = _TOTAL_RE.search(page_html)
    total = int(total_m.group(1).replace(",", "")) if total_m else None
    refs: list[NoticeRef] = []
    malformed = 0
    for attrs, body in _TR_RE.findall(page_html):
        hmno_m = _HMNO_RE.search(attrs)
        cells = [_cell_text(c) for c in _TD_RE.findall(body)]
        if hmno_m is None:
            if len(cells) >= 7:
                malformed += 1
            continue
        if len(cells) < 7:
            malformed += 1
            continue
        pbno_m = _PBNO_RE.search(attrs)
        refs.append(
            NoticeRef(
                house_manage_no=hmno_m[1],
                pblanc_no=pbno_m[1] if pbno_m else hmno_m[1],
                region=cells[0],
                house_type=cells[1],
                supply_kind=cells[2],
                name=cells[3],
                notice_date=_parse_date(cells[6]),
            )
        )
    return ListPage(refs, total, malformed)


def parse_detail(detail_html: str, notice: NoticeRef | None = None) -> DetailPage:
    """상세 HTML → DetailPage. 같은 첨부는 한 번만."""
    seen: dict[tuple[str, str], AttachmentRef] = {}
    other = 0
    lh_link = False
    for attrs, inner in _ANCHOR_RE.findall(detail_html):
        link = _FILE_LINK_RE.search(attrs)
        if link is None:
            if _LH_LINK_RE.search(attrs) and "LH청약플러스" in _cell_text(inner):
                lh_link = True
            continue
        if ANNOUNCEMENT_LINK_TEXT not in _cell_text(inner):
            other += 1
            continue
        q = urllib.parse.parse_qs(html.unescape(link.group(1)))
        try:
            ref = AttachmentRef(
                house_manage_no=q["houseManageNo"][0],
                pblanc_no=q["pblancNo"][0],
                seq_no=q["atchmnflSeqNo"][0],
                sn=q["atchmnflSn"][0],
            )
        except KeyError:
            other += 1
            continue
        seen.setdefault((ref.seq_no, ref.sn), ref)
    recognised = True
    if notice is not None:
        text = _cell_text(_SCRIPT_STYLE_RE.sub(" ", detail_html))
        number_row = re.search(
            r"주택관리번호\s*:?\s*" + re.escape(notice.house_manage_no) + r"(?!\d)", text
        )
        recognised = bool(number_row) or bool(notice.name and notice.name in text)
    return DetailPage(list(seen.values()), other, recognised, lh_link)


def parse_attachments(detail_html: str) -> list[AttachmentRef]:
    """상세 HTML에서 '모집공고문' 첨부 링크만 뽑는다. 같은 첨부는 한 번만."""
    return parse_detail(detail_html).attachments


def filename_from_disposition(header: str | None) -> str:
    """Content-Disposition에서 파일명. RFC 5987(filename*=UTF-8'') 우선."""
    if not header:
        return ""
    m = re.search(r"filename\*=UTF-8''([^;]+)", header, re.I)
    if m:
        return urllib.parse.unquote(m.group(1).strip().strip('"'))
    m = re.search(r'filename="?([^";]+)"?', header, re.I)
    return decode_filename(m.group(1).strip()) if m else ""


def decode_filename(name: str) -> str:
    """'%EA%B2%BD...'처럼 퍼센트 인코딩된 채로 온 파일명을 푼다. 풀어서 깨지면 그대로 둔다."""
    if not _PERCENT_ESCAPE_RE.search(name):
        return name
    try:
        decoded = urllib.parse.unquote(name, errors="strict")
    except UnicodeDecodeError:
        return name
    return decoded


def _kst_date(at: datetime) -> date:
    return (at.astimezone(KST) if at.tzinfo else at).date()


def _check_window(d: date, notice_date: date | None, collected_at: datetime | None) -> str | None:
    """정정일로 쓸 수 있는 날짜인가. 공고일-30일 ~ 수집일(한국 시각) 밖이면 이유를 준다."""
    if notice_date is not None and d < notice_date - timedelta(days=30):
        return f"{d} is more than 30 days before the notice date {notice_date}"
    if collected_at is not None and d > _kst_date(collected_at):
        return f"{d} is after the collection date {_kst_date(collected_at)}"
    return None


def _make_date(y: int, m: int, d: int) -> date | None:
    if y < 100:
        y += 2000
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _filename_date_matches(name: str) -> list[tuple[int, int, str, date | None]]:
    """파일명의 날짜 표현들: (시작, 끝, 원문, 날짜 또는 None=달력에 없는 날짜)."""
    out: list[tuple[int, int, str, date | None]] = []
    for m in _FILENAME_DATE_RE.finditer(name):
        if m["y"] is not None:
            parsed = _make_date(int(m["y"]), int(m["m"]), int(m["d"]))
        else:
            digits = m["c8"] or m["c6"]
            y = int(digits[:-4])
            parsed = _make_date(y, int(digits[-4:-2]), int(digits[-2:]))
        out.append((m.start(), m.end(), m[0], parsed))
    return out


def classify_filename(
    filename: str,
    notice_date: date | None = None,
    collected_at: datetime | None = None,
) -> FilenameInfo:
    """파일명의 '정정' 낱말로 정정본을 가리고 그 낱말에 가장 가까운 날짜를 정정일로 읽는다.

    날짜는 실제 달력 날짜이고 공고일-30일 ~ 수집일 안이어야 한다(공고일·수집일을 주면).
    가장 가까운 날짜가 맞지 않으면 다음으로 가까운 날짜를 쓰고 그 사실을 review_reason에 남긴다.
    날짜가 없는 정정본, 다른 낱말 속 '정정'('정정마을'), 빈 파일명도 review_reason을 단다.
    """
    name = decode_filename(filename).strip()
    if not name:
        return FilenameInfo(DocumentKind.ORIGINAL, None, _EMPTY_REASON)
    tokens = [(m.start(), m.end()) for m in _CORRECTION_TOKEN_RE.finditer(name)]
    if not tokens:
        if "정정" in name:
            return FilenameInfo(
                DocumentKind.ORIGINAL, None, "'정정' only inside another word in the filename"
            )
        maybe = _MAYBE_CORRECTION_RE.search(name)
        if maybe:
            return FilenameInfo(
                DocumentKind.ORIGINAL, None, f"filename says {maybe[0]!r}, not 정정"
            )
        return FilenameInfo(DocumentKind.ORIGINAL)

    def gap(span: tuple[int, int]) -> int:
        return min(max(0, max(span[0], ts) - min(span[1], te)) for ts, te in tokens)

    candidates = sorted(_filename_date_matches(name), key=lambda c: (gap((c[0], c[1])), c[0]))
    rejected: list[str] = []
    for _start, _end, text, parsed in candidates:
        problem = (
            "not a calendar date"
            if parsed is None
            else _check_window(parsed, notice_date, collected_at)
        )
        if problem is None:
            assert parsed is not None
            note = f"ignored filename date(s) {'; '.join(rejected)}" if rejected else None
            return FilenameInfo(DocumentKind.CORRECTION, parsed, note)
        rejected.append(f"{text.strip()!r} ({problem})")
    if rejected:
        return FilenameInfo(
            DocumentKind.CORRECTION,
            None,
            f"correction in filename but no usable date: {'; '.join(rejected)}",
        )
    partial = [
        m[0]
        for m in _PARTIAL_DATE_RE.finditer(name)
        if 1 <= int(m["m"] or m["mm"]) <= 12 and 1 <= int(m["d"] or m["dd"]) <= 31
    ]
    if partial:
        return FilenameInfo(
            DocumentKind.CORRECTION,
            None,
            f"{_NO_DATE_REASON}; date without a year {', '.join(map(repr, partial))} not used",
        )
    return FilenameInfo(DocumentKind.CORRECTION, None, _NO_DATE_REASON)


def _loose_filename_dates(
    filename: str, notice_date: date | None, collected_at: datetime | None
) -> list[date]:
    """'정정' 낱말이 없는 파일명의 날짜 중 공고일 뒤 ~ 수집일(한국 시각)의 것들 (중복 없이).

    공고일이 없으면 쓰지 않는다: 원공고 날짜와 정정일을 가를 아래 경계가 없다.
    """
    if notice_date is None:
        return []
    found = {
        parsed
        for _s, _e, _text, parsed in _filename_date_matches(decode_filename(filename))
        if parsed is not None
        and parsed > notice_date
        and _check_window(parsed, notice_date, collected_at) is None
    }
    return sorted(found)


def document_kind_from_filename(filename: str) -> DocumentKind:
    return classify_filename(filename).kind


def compute_base_date(
    kind: DocumentKind,
    correction_date: date | None,
    notice_date: date | None,
    collected_at: datetime,
    date_source: str = "filename_date",
) -> tuple[date, str]:
    """(기준일, 출처). 정정본=정정일, 그 밖에는 목록 공고일, 모르면 수집일(한국 시각).

    정정일을 모르는 정정본도 목록 공고일로 대신한다(호출한 쪽이 확인 대상으로 올린다).
    date_source: 정정일의 출처 이름('content_date' | 'filename_date').
    """
    if kind is DocumentKind.CORRECTION and correction_date is not None:
        return correction_date, date_source
    if notice_date is not None:
        return notice_date, "notice_date"
    return _kst_date(collected_at), "collected_at"


# ---------------------------------------------------------------------------
# PDF 내용 확인 (1-2쪽 글자만)
# ---------------------------------------------------------------------------


def _content_date(m: re.Match[str]) -> date | None:
    if m["ky"] is not None:
        return _make_date(int(m["ky"]), int(m["km"]), int(m["kd"]))
    year = m["y"] if m["y"] is not None else m["yy"]
    return _make_date(int(year), int(m["m"]), int(m["d"]))


def _is_conditional(text: str, m: re.Match[str]) -> bool:
    """표지 자리 앞뒤 몇 글자에 '경우', '수 있', '예정', '이후' 같은 조건·예고 낱말이 있는가."""
    before = text[max(0, m.start() - _CONDITIONAL_BEFORE) : m.start()]
    after = text[m.start() : m.end() + _CONDITIONAL_AFTER]
    return bool(_CONDITIONAL_BEFORE_RE.search(before) or _CONDITIONAL_AFTER_RE.search(after))


def scan_correction_text(
    pages: list[str],
    notice_date: date | None = None,
    collected_at: datetime | None = None,
) -> ContentInfo:
    """1-2쪽 글자 → 정정 표지와 정정일. 공백을 지우고 찾는다('정 정 내 용'도 잡힌다)."""
    text = _CONTENT_BLANK_RE.sub("", "".join(pages))
    if not text:
        return ContentInfo("no_text")
    markers = [
        name
        for name, rx in _CONTENT_STRONG
        if any(
            name not in _CONDITIONAL_MARKERS or not _is_conditional(text, m)
            for m in rx.finditer(text)
        )
    ]
    first_page = _CONTENT_BLANK_RE.sub("", pages[0]) if pages else ""
    head = first_page[:_CONTENT_TITLE_SPAN]
    if "정정공고" in head:
        markers.append("제목 정정공고")
    weak = [name for name, rx in _CONTENT_WEAK if rx.search(text)]
    if not weak:
        weak = [name for name, rx in _CONTENT_HEAD_WEAK if rx.search(head)]
    support = [name for name, rx in _CONTENT_SUPPORT if rx.search(text)]
    dates: list[date] = []
    notes: list[str] = []
    for rx in _CONTENT_DATE_PATTERNS:
        for m in rx.finditer(text):
            d = _content_date(m)
            if d is None:
                notes.append(f"{m[0][:20]!r} (not a calendar date)")
                continue
            problem = _check_window(d, notice_date, collected_at)
            if problem:
                notes.append(f"{d} ({problem})")
            else:
                dates.append(d)
    return ContentInfo(
        "ok",
        tuple(markers),
        tuple(weak),
        max(dates) if dates else None,
        f"ignored content date(s) {'; '.join(sorted(set(notes)))}" if notes else None,
        tuple(support),
    )


def read_first_pages_text(path: Path, pages: int = CONTENT_PAGES) -> list[str]:
    """PDF 앞 몇 쪽의 글자(표·그림 없이 글자만). pdfplumber는 쓸 때만 불러온다."""
    import pdfplumber

    with pdfplumber.open(path) as pdf:
        return [(page.extract_text() or "") for page in pdf.pages[:pages]]


def check_pdf_content(
    path: Path,
    notice_date: date | None = None,
    collected_at: datetime | None = None,
    reader: Callable[[Path], list[str]] = read_first_pages_text,
) -> ContentInfo:
    """PDF 1-2쪽에서 정정 표지를 찾는다. 못 열면 status='error'/'missing' (예외를 내지 않는다)."""
    if not path.is_file():
        return ContentInfo("missing")
    try:
        pages = reader(path)
    except Exception as exc:  # noqa: BLE001 - 깨진 PDF 하나로 전체를 멈추지 않는다
        return ContentInfo("error", date_note=f"{type(exc).__name__}: {exc}"[:200])
    return scan_correction_text(pages, notice_date, collected_at)


ContentChecker = Callable[[Path, date | None, datetime], ContentInfo]


def classify_document(
    filename: str,
    notice_date: date | None,
    collected_at: datetime,
    content: ContentInfo | None,
    inferred: bool = False,
) -> Classification:
    """파일명 + 내용 → 종류·정정일·기준일·확인 사유.

    content=None은 내용을 보지 않았다는 뜻(파일명만으로 판정). inferred=True는 같은 공고에
    이미 문서가 있는데 바이트가 다른 새 판이라는 뜻이다(수집기가 정한다).
    """
    fn = classify_filename(filename, notice_date, collected_at)
    fn_corr = fn.kind is DocumentKind.CORRECTION
    checked = content is not None and content.status == "ok"
    # 분명한 표지는 혼자서도, 약한·받침 표지는 파일명이 정정이라 할 때만 확인으로 본다
    c_corr = content is not None and (
        content.is_correction
        or (fn_corr and checked and bool(content.weak_markers or content.support_markers))
    )
    reasons: list[str] = []

    if fn_corr and c_corr:
        kind, source = DocumentKind.CORRECTION, "both"
    elif fn_corr:
        kind, source = DocumentKind.CORRECTION, "filename"
        if checked:
            reasons.append("filename says correction but pages 1-2 show no correction marker")
        elif content is not None:
            reasons.append(f"filename says correction; content not checked ({content.status})")
    elif c_corr:
        kind, source = DocumentKind.CORRECTION, "content"
    elif inferred:
        kind, source = DocumentKind.CORRECTION, "inferred"
    else:
        kind, source = DocumentKind.ORIGINAL, "filename"

    if kind is DocumentKind.ORIGINAL and content is not None and content.weak_markers:
        reasons.append(f"weak correction marker(s) in content: {', '.join(content.weak_markers)}")
    if not fn_corr and content is not None and content.status in ("error", "missing"):
        # 글자 없는 스캔본(no_text)은 흔해서 올리지 않는다. 열리지 않거나 없는 파일은 올린다
        detail = f": {content.date_note}" if content.date_note else ""
        reasons.append(f"pages 1-2 could not be read ({content.status}{detail})")

    corr_date: date | None = None
    date_source = "filename_date"
    if kind is DocumentKind.CORRECTION:
        content_date = content.correction_date if c_corr and content is not None else None
        if content_date is not None:
            corr_date, date_source = content_date, "content_date"
            if fn.correction_date is not None and fn.correction_date != content_date:
                reasons.append(
                    f"content date {content_date} differs from filename date "
                    f"{fn.correction_date}; using the content date"
                )
        elif fn.correction_date is not None:
            corr_date = fn.correction_date
        elif not fn_corr:
            # 파일명에 '정정' 낱말은 없지만 날짜는 있다('240307_..._모집공고(수정공고).pdf').
            # 공고일 ~ 수집일 안의 날짜면 정정일로 쓰되 확인 대상으로 남긴다.
            loose = _loose_filename_dates(filename, notice_date, collected_at)
            if loose:
                corr_date = max(loose)
                others = (
                    f" (also {', '.join(map(str, sorted(loose)[:-1]))})" if len(loose) > 1 else ""
                )
                reasons.append(
                    f"correction date {corr_date} taken from a filename date without a "
                    f"정정 mark{others}"
                )
        if c_corr and content is not None and content.date_note and corr_date is None:
            reasons.append(content.date_note)
    if fn.review_reason and fn.review_reason != _NO_DATE_REASON:
        if fn_corr and date_source != "content_date":
            reasons.append(fn.review_reason)  # 버린 파일명 날짜: 내용 날짜를 쓰면 상관없다
        elif not fn_corr and (not checked or fn.review_reason == _EMPTY_REASON):
            # 정정본이 아닌 문서의 파일명 이상(낱말 속 '정정', '수정공고' 등)은 내용을 읽었으면
            # 풀린다. 빈 파일명은 내용과 상관없이 기록이 빈 것이라 남긴다.
            reasons.append(fn.review_reason)
    base, base_source = compute_base_date(kind, corr_date, notice_date, collected_at, date_source)
    if kind is DocumentKind.CORRECTION and corr_date is None:
        reasons.append(f"correction date unknown; base_date falls back to {base_source} {base}")
    elif base_source == "collected_at":
        reasons.append(f"notice date unknown; base_date falls back to collected_at {base}")
    return Classification(kind, source, corr_date, base, base_source, tuple(dict.fromkeys(reasons)))


def parse_yyyymm(text: str) -> tuple[int, int]:
    """'202601' → (2026, 1). 형식이 틀리면 무엇이 틀렸는지 말하는 ValueError."""
    if not _YYYYMM_RE.fullmatch(text or ""):
        raise ValueError(f"expected YYYYMM (6 digits, e.g. 202601), got {text!r}")
    y, m = int(text[:4]), int(text[4:])
    if not 1 <= m <= 12:
        raise ValueError(f"month must be 01-12 in {text!r}")
    return y, m


def month_windows(begin: str, end: str, span: int = 12) -> Iterator[tuple[str, str]]:
    """YYYYMM 구간을 청약홈 제한(최대 12개월)에 맞게 자른다. 양 끝 포함."""
    y, m = parse_yyyymm(begin)
    ey, em = parse_yyyymm(end)
    if (y, m) > (ey, em):
        raise ValueError(f"begin {begin} > end {end}")
    while (y, m) <= (ey, em):
        total = y * 12 + (m - 1) + (span - 1)
        wy, wm = divmod(total, 12)
        wm += 1
        if (wy, wm) > (ey, em):
            wy, wm = ey, em
        yield f"{y:04d}{m:02d}", f"{wy:04d}{wm:02d}"
        nxt = wy * 12 + wm  # 다음 달
        y, m = divmod(nxt, 12)
        m += 1


# ---------------------------------------------------------------------------
# manifest / 별칭 / 잠금
# ---------------------------------------------------------------------------


def resolve_document_path(raw: str, out_dir: Path) -> str:
    """manifest의 path → 절대 경로 문자열.

    새 형식은 out_dir 기준 상대 경로('pdf/x.pdf'). 예전 형식은 cwd 기준
    ('data/raw/applyhome/pdf/x.pdf')이라 cwd가 달라도 찾도록 out_dir/pdf/<이름>을 먼저 보고,
    없으면 cwd 기준으로 본다.
    """
    p = Path(raw)
    if p.is_absolute():
        return p.as_posix()
    candidates = [out_dir / p, out_dir / "pdf" / p.name, Path.cwd() / p]
    for c in candidates:
        if c.exists():
            return c.absolute().as_posix()
    return (out_dir / p).absolute().as_posix()


def _read_jsonl(path: Path, log: Callable[[str], None]) -> list[dict[str, Any]]:
    """JSONL 읽기. 마지막 줄이 잘려 있으면 경고하고 버린다. 중간 줄이 깨졌으면 ValueError."""
    if not path.exists():
        return []
    lines = path.read_bytes().decode("utf-8", errors="replace").split("\n")
    numbered = [(i + 1, line) for i, line in enumerate(lines) if line.strip()]
    out: list[dict[str, Any]] = []
    for k, (lineno, line) in enumerate(numbered):
        try:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError("not a JSON object")
        except ValueError as exc:
            if k == len(numbered) - 1:
                log(f"warning: {path}:{lineno}: ignoring truncated last line ({exc})")
                break
            raise ValueError(f"{path}:{lineno}: corrupt line ({exc})") from exc
        out.append(obj)
    return out


def _repair_jsonl_tail(path: Path, log: Callable[[str], None]) -> None:
    """잘린 마지막 줄을 <name>.bad-tail로 옮기고 파일을 마지막 온전한 줄까지 자른다.

    마지막 줄이 온전한데 줄바꿈만 빠졌으면 줄바꿈을 붙인다. 이래야 다음 append가 깨진 줄
    뒤에 이어 붙지 않는다.
    """
    if not path.exists():
        return
    data = path.read_bytes()
    content = data.rstrip()
    if not content:
        return
    cut = content.rfind(b"\n") + 1
    last = content[cut:]
    try:
        ok = isinstance(json.loads(last.decode("utf-8")), dict)
    except (UnicodeDecodeError, ValueError):
        ok = False
    if ok:
        if not data.endswith(b"\n"):
            with path.open("ab") as f:
                f.write(b"\n")
        return
    bad = path.with_name(path.name + ".bad-tail")
    with bad.open("ab") as f:
        f.write(last + b"\n")
    with path.open("r+b") as f:
        f.truncate(cut)
    log(f"warning: {path}: moved truncated last line ({len(last)} bytes) to {bad.name}")


def _append_jsonl(path: Path, obj: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    with path.open("ab") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def load_manifest(path: Path, log: Callable[[str], None] = logger.warning) -> list[ManifestRecord]:
    """manifest.jsonl → 레코드들. path는 manifest가 있는 폴더 기준으로 풀어 절대 경로로 준다."""
    out_dir = path.parent
    return [ManifestRecord.from_dict(d, out_dir, log) for d in _read_jsonl(path, log)]


def append_manifest(path: Path, record: ManifestRecord) -> None:
    _append_jsonl(path, asdict(record))


def load_aliases(path: Path, log: Callable[[str], None] = logger.warning) -> dict[str, str]:
    """별칭 첨부 id → 같은 내용의 문서 id."""
    return {d["attachment_id"]: d["document_id"] for d in _read_jsonl(path, log)}


def previous_document_id(records: list[ManifestRecord], notice_id: str) -> str | None:
    """같은 공고에서 가장 최근에 받은 문서 (새 판이 정정하는 대상). 같은 시각이면 나중 줄."""
    same = [(i, r) for i, r in enumerate(records) if r.notice_id == notice_id]
    if not same:
        return None
    return max(same, key=lambda t: (t[1].collected_at, t[0]))[1].document_id


def write_atomic(path: Path, body: bytes) -> None:
    """임시 파일에 쓰고 fsync한 뒤 os.replace. 중간에 죽어도 반쪽 PDF가 남지 않는다."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.part")
    try:
        with tmp.open("wb") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class CollectorBusyError(RuntimeError):
    """같은 out_dir에서 다른 수집이 돌고 있다 (또는 죽은 실행이 잠금을 남겼다)."""


@contextmanager
def run_lock(out_dir: Path) -> Iterator[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    lock = out_dir / LOCK_NAME
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        holder = lock.read_text(encoding="utf-8", errors="replace").strip()
        raise CollectorBusyError(
            f"{lock} exists ({holder or 'no info'}). Another collection is running in this "
            "folder, or a crashed run left it behind: delete it only if no run is active."
        ) from None
    try:
        os.write(fd, f"pid={os.getpid()} started={datetime.now(UTC).isoformat()}\n".encode())
    finally:
        os.close(fd)
    try:
        yield lock
    finally:
        lock.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Retry-After(초 또는 HTTP 날짜) → 기다릴 초. 읽을 수 없으면 None."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


class PoliteClient:
    """요청 간격과 재시도를 지키는 얇은 httpx 래퍼. 간격·백오프는 1초 아래로 내려가지 않는다."""

    RETRY_STATUS = (429, 502, 503, 504)

    def __init__(
        self,
        client: httpx.Client | None = None,
        *,
        min_interval_s: float = MIN_INTERVAL_S,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        log: Callable[[str], None] = logger.warning,
    ) -> None:
        self.client = client or httpx.Client(
            headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=60
        )
        self.min_interval_s = max(MIN_INTERVAL_S, min_interval_s)
        self.max_retries = max_retries
        self._sleep = sleep
        self._clock = clock
        self._log = log
        self._last: float | None = None
        self.requests = 0
        self.retries = 0

    def backoff(self, attempt: int, resp: httpx.Response | None = None) -> float:
        wait = max(MIN_INTERVAL_S, 2**attempt * self.min_interval_s)
        if resp is not None and resp.status_code in (429, 503):
            retry_after = parse_retry_after(resp.headers.get("retry-after"))
            if retry_after is not None:
                wait = max(wait, min(retry_after, MAX_RETRY_AFTER_S))
        return wait

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        for attempt in range(self.max_retries + 1):
            if self._last is not None:
                wait = self.min_interval_s - (self._clock() - self._last)
                if wait > 0:
                    self._sleep(wait)
            self._last = self._clock()
            self.requests += 1
            try:
                resp = self.client.request(method, url, **kwargs)
            except httpx.TransportError as exc:
                if attempt == self.max_retries:
                    raise
                wait = self.backoff(attempt)
                self._log(f"{type(exc).__name__} on {url}; retry in {wait:.1f}s")
                self.retries += 1
                self._sleep(wait)
                continue
            if resp.status_code in self.RETRY_STATUS and attempt < self.max_retries:
                wait = self.backoff(attempt, resp)
                self._log(f"HTTP {resp.status_code} on {url}; retry in {wait:.1f}s")
                self.retries += 1
                self._sleep(wait)
                continue
            return resp
        raise RuntimeError("unreachable")


@dataclass
class CollectStats:
    notices: int = 0
    downloaded: int = 0
    skipped_known: int = 0  # 이미 받은 첨부 번호 (문서 id 또는 별칭)
    aliased: int = 0  # 새 첨부 번호지만 같은 공고의 기존 문서와 바이트가 같음
    no_attachment: int = 0  # 공고 화면은 맞는데 '모집공고문' 링크가 없음
    no_attachment_ids: list[str] = field(default_factory=list)  # 그 주택관리번호들 (재시도용)
    no_attachment_lh: int = 0  # 그중 'LH청약플러스 바로가기'만 있는 화면 (LH 공고, 파일은 LH에)
    detail_unrecognized: int = 0  # 링크도 없고 공고 번호·이름도 안 보이는 화면 (오류 의심)
    other_file_links: int = 0  # '모집공고문'이 아닌 첨부 링크 (무시)
    failed: int = 0
    bytes: int = 0
    reverted: int = 0  # 새 첨부가 최신이 아닌 예전 문서와 바이트가 같음 (확인 대상)
    multi_new_pages: int = 0  # 새 공고문 파일이 둘 이상 한꺼번에 나온 상세 화면 (확인 대상)
    first_is_correction: int = 0  # 원공고 없이 정정본이 첫 판 (option A)
    inferred_corrections: int = 0  # 파일명·1-2쪽에 정정 표시 없이 내용이 바뀐 새 판
    content_corrections: int = 0  # 파일명은 조용한데 1-2쪽에 정정 상자가 있음
    content_unreadable: int = 0  # 1-2쪽 글자를 읽지 못함 (스캔본·깨진 PDF)
    needs_review: int = 0  # 날짜 없는 정정본, 내용이 확인해 주지 않는 정정본 등
    base_date_fallback: int = 0  # 기준일을 수집일로 대신함
    list_pages: int = 0
    pages_without_total: int = 0
    malformed_rows: int = 0
    duplicate_rows: int = 0
    total_mismatch: int = 0  # 창별로 읽은 행 수 ≠ 총게시물
    suspect_list_pages: int = 0  # 1쪽에 총게시물도 행도 없음 (오류 화면 의심)
    list_failures: int = 0  # 재시도 뒤에도 실패한 목록 요청. 그 창의 나머지를 건너뜀
    review: list[str] = field(default_factory=list)  # 사람이 볼 항목 (id: 이유)


def iter_notices(
    http: PoliteClient,
    begin: str,
    end: str,
    region: str = "",
    stats: CollectStats | None = None,
    log: Callable[[str], None] = print,
) -> Iterator[NoticeRef]:
    """기간·지역의 모든 공고 행. 12개월 창으로 나눠 쪽을 넘긴다.

    총게시물이 있으면 그 수까지, 없으면 쪽이 PAGE_SIZE로 가득 차 있는 동안 넘긴다. 어느 쪽이든
    읽은 행이 모두 앞에서 본 행이면(사이트가 pageIndex를 무시) 그 창을 멈춘다.
    한 실행 안에서 같은 주택관리번호는 한 번만 낸다. 조용히 멈추지 않는다: 총게시물 없는 쪽,
    못 읽은 행, 중복 행, 읽은 수와 총게시물의 차이는 stats에 세고 로그에 남긴다.
    1쪽에 총게시물도 행도 없으면 오류 화면일 수 있어 stats.review에 올린다. 목록 요청이
    재시도 뒤에도 실패하면 그 창의 나머지를 건너뛰고 세며(list_failures) 다음 창으로 간다.
    """
    stats = stats if stats is not None else CollectStats()
    seen: set[str] = set()
    for wb, we in month_windows(begin, end):
        page = 1
        rows_read = 0
        reported: int | None = None
        window_failed = False
        while True:
            where = f"list {wb}-{we} page {page}"
            try:
                resp = http.request(
                    "GET",
                    LIST_URL,
                    params={
                        "beginPd": wb,
                        "endPd": we,
                        "suplyAreaCode": region,
                        "houseDetailSecd": "",
                        "houseNm": "",
                        "pageIndex": str(page),
                    },
                )
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                window_failed = True
                stats.list_failures += 1
                stats.review.append(
                    f"{where}: list request failed ({type(exc).__name__}); rest of window skipped"
                )
                log(f"error: {where}: {type(exc).__name__}: {exc}; skipping rest of this window")
                break
            lp = parse_list_page(resp.text)
            stats.list_pages += 1
            rows_read += lp.row_count
            if lp.malformed:
                stats.malformed_rows += lp.malformed
                log(f"warning: {where}: skipped {lp.malformed} malformed row(s)")
            if lp.total is None:
                stats.pages_without_total += 1
                log(f"warning: {where}: no '총게시물' count ({lp.row_count} rows)")
                if page == 1 and lp.row_count == 0:
                    stats.suspect_list_pages += 1
                    stats.review.append(f"{where}: no '총게시물' count and no rows (error page?)")
            else:
                if reported is not None and lp.total != reported:
                    log(f"warning: {where}: total changed {reported} -> {lp.total} while paging")
                reported = lp.total
            new_rows = 0
            for ref in lp.refs:
                if ref.house_manage_no in seen:
                    stats.duplicate_rows += 1
                    log(f"warning: {where}: duplicate row {ref.house_manage_no} skipped")
                    continue
                seen.add(ref.house_manage_no)
                new_rows += 1
                yield ref
            if lp.row_count == 0:
                break
            if lp.refs and new_rows == 0:
                log(f"warning: {where}: page repeats earlier rows; stopping this window")
                break
            if lp.total is not None:
                if page * PAGE_SIZE >= lp.total:
                    break
            elif lp.row_count < PAGE_SIZE:
                break
            if page >= MAX_PAGES_PER_WINDOW:
                log(f"warning: {where}: reached {MAX_PAGES_PER_WINDOW} pages; stopping")
                break
            page += 1
        if not window_failed and reported is not None and rows_read != reported:
            stats.total_mismatch += 1
            log(f"warning: list {wb}-{we}: read {rows_read} rows but site reported {reported}")


def fetch_detail(http: PoliteClient, notice: NoticeRef) -> DetailPage:
    resp = http.request(
        "POST",
        DETAIL_URL,
        data={
            "houseManageNo": notice.house_manage_no,
            "pblancNo": notice.pblanc_no,
            "gvPgmId": GV_PGM_ID,
        },
    )
    resp.raise_for_status()
    return parse_detail(resp.text, notice)


def fetch_attachments(http: PoliteClient, notice: NoticeRef) -> list[AttachmentRef]:
    return fetch_detail(http, notice).attachments


@dataclass(frozen=True)
class _Downloaded:
    """한 상세 화면에서 이번에 새로 받은 첨부 하나 (아직 기록 전)."""

    att: AttachmentRef
    body: bytes
    filename: str
    checksum: str
    source_url: str
    collected_at: datetime


def collect(
    http: PoliteClient,
    out_dir: Path,
    begin: str,
    end: str,
    region: str = "",
    limit: int | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    log: Callable[[str], None] = print,
    stats: CollectStats | None = None,
    content_checker: ContentChecker = check_pdf_content,
    only_notices: set[str] | None = None,
) -> CollectStats:
    """공고 PDF를 out_dir/pdf/에 받고 out_dir/manifest.jsonl에 기록한다. 재실행 안전.

    같은 out_dir에서 동시에 돌리면 CollectorBusyError. stats를 넘기면 그 객체에 센다
    (도중에 예외가 나도 호출한 쪽이 그때까지의 수를 볼 수 있다).
    content_checker: 받은 PDF의 1-2쪽 정정 표지를 보는 함수(테스트에서 바꾼다).
    only_notices: 주면 목록에서 이 주택관리번호만 상세·PDF를 요청한다(목록 쪽은 그대로 넘긴다).
    """
    next(month_windows(begin, end))  # 잠그기 전에 기간 형식부터 확인
    stats = stats if stats is not None else CollectStats()
    with run_lock(out_dir):
        return _collect_locked(
            http,
            out_dir,
            begin,
            end,
            region,
            limit,
            now,
            log,
            stats,
            content_checker,
            only_notices,
        )


def _multi_reason(multi: int) -> str:
    return f"{multi} new 모집공고문 files on one detail page; versions not chained"


_MULTI_REASON_RE = re.compile(r"\d+ new 모집공고문 files on one detail page; versions not chained")


def _collect_locked(
    http: PoliteClient,
    out_dir: Path,
    begin: str,
    end: str,
    region: str,
    limit: int | None,
    now: Callable[[], datetime],
    log: Callable[[str], None],
    stats: CollectStats,
    check_content: ContentChecker,
    only_notices: set[str] | None,
) -> CollectStats:
    manifest_path = out_dir / MANIFEST_NAME
    aliases_path = out_dir / ALIASES_NAME
    _repair_jsonl_tail(manifest_path, log)
    _repair_jsonl_tail(aliases_path, log)
    records = load_manifest(manifest_path, log)
    known = {r.document_id for r in records} | set(load_aliases(aliases_path, log))

    def review(item: str, reason: str) -> None:
        stats.needs_review += 1
        stats.review.append(f"{item}: {reason}")
        log(f"review {item}: {reason}")

    def write_alias(d: _Downloaded, document_id: str, latest: str | None) -> None:
        _append_jsonl(
            aliases_path,
            {
                "notice_id": d.att.house_manage_no,
                "attachment_id": d.att.document_id,
                "document_id": document_id,
                "checksum": d.checksum,
                "source_url": d.source_url,
                "seen_at": d.collected_at.isoformat(),
                "latest_document_id": latest,
            },
        )
        known.add(d.att.document_id)
        stats.aliased += 1

    def download(att: AttachmentRef) -> _Downloaded | None:
        try:
            resp = http.request("GET", FILE_URL, params=att.params())
        except httpx.HTTPError as exc:
            stats.failed += 1
            log(f"download failed {att.document_id}: {type(exc).__name__}")
            return None
        body = resp.content
        if resp.status_code != 200 or not body.startswith(b"%PDF"):
            stats.failed += 1
            log(f"not a pdf {att.document_id}: status={resp.status_code}")
            return None
        return _Downloaded(
            att=att,
            body=body,
            filename=filename_from_disposition(resp.headers.get("content-disposition")),
            checksum=hashlib.sha256(body).hexdigest(),
            source_url=f"{FILE_URL}?{urllib.parse.urlencode(att.params())}",
            collected_at=now(),
        )

    def record_document(
        d: _Downloaded, notice: NoticeRef, latest_before: str | None, multi: int
    ) -> None:
        hmno = notice.house_manage_no
        doc_id = d.att.document_id
        rel_path = f"pdf/{doc_id}.pdf"
        write_atomic(out_dir / rel_path, d.body)
        content = check_content(out_dir / rel_path, notice.notice_date, d.collected_at)
        # 링크 순서로는 판의 순서를 알 수 없다: 한 화면에 새 파일이 여럿이면 추론으로 잇지 않는다
        infer = multi <= 1 and latest_before is not None
        cl = classify_document(d.filename, notice.notice_date, d.collected_at, content, infer)
        kind = cl.kind
        reasons = list(cl.reasons)
        if content.status != "ok":
            stats.content_unreadable += 1
        corrects: str | None = None
        if multi > 1:
            reasons.append(_multi_reason(multi))
            if kind is DocumentKind.CORRECTION:
                corrects = latest_before
        elif latest_before is not None:
            corrects = latest_before
            if cl.kind_source == "inferred":
                stats.inferred_corrections += 1
                log(
                    f"{doc_id}: new content for {hmno} without a correction mark in the filename "
                    f"or pages 1-2 ({d.filename!r}); kind inferred as correction of {latest_before}"
                )
        if cl.kind_source == "content":
            stats.content_corrections += 1
            log(f"{doc_id}: pages 1-2 show a correction box; filename {d.filename!r} does not")
        if kind is DocumentKind.CORRECTION and corrects is None:
            stats.first_is_correction += 1
            log(
                f"{doc_id}: first collected version of {hmno} is already a correction; "
                "recorded as the first version (정정 반영본)"
            )
        if reasons:
            review(doc_id, f"{'; '.join(reasons)} ({d.filename!r})")
        if cl.base_date_source == "collected_at":
            stats.base_date_fallback += 1
            log(f"{doc_id}: base_date falls back to collection date {cl.base_date}")

        record = ManifestRecord(
            notice_id=hmno,
            document_id=doc_id,
            kind=kind.value,
            region=notice.region,
            house_type=notice.house_type,
            supply_kind=notice.supply_kind,
            name=notice.name,
            notice_date=notice.notice_date.isoformat() if notice.notice_date else None,
            source_url=d.source_url,
            filename=d.filename,
            checksum=d.checksum,
            size=len(d.body),
            path=rel_path,
            collected_at=d.collected_at.isoformat(),
            corrects_document_id=corrects,
            correction_date=cl.correction_date.isoformat() if cl.correction_date else None,
            kind_source=cl.kind_source,
            base_date=cl.base_date.isoformat(),
            base_date_source=cl.base_date_source,
            review_reason="; ".join(reasons) or None,
        )
        append_manifest(manifest_path, record)
        records.append(record)
        known.add(doc_id)
        stats.downloaded += 1
        stats.bytes += len(d.body)

    def collect_notice(notice: NoticeRef) -> None:
        hmno = notice.house_manage_no
        try:
            detail = fetch_detail(http, notice)
        except httpx.HTTPError as exc:
            stats.failed += 1
            log(f"detail failed {hmno}: {type(exc).__name__}")
            return
        if detail.other_file_links:
            stats.other_file_links += detail.other_file_links
            log(f"{hmno}: ignored {detail.other_file_links} file link(s) not labelled 모집공고문")
        if not detail.attachments:
            if detail.recognised:
                stats.no_attachment += 1
                stats.no_attachment_ids.append(hmno)
                if detail.lh_link:
                    stats.no_attachment_lh += 1
                where = (
                    " (LH청약플러스 link only; file is on apply.lh.or.kr)" if detail.lh_link else ""
                )
                log(f"no 모집공고문 link: {hmno} {notice.name}{where}")
            else:
                stats.detail_unrecognized += 1
                stats.review.append(f"{hmno}: detail page not recognised")
                log(f"detail page does not show {hmno} (error page?); nothing collected")
            return

        # 1) 모르는 첨부를 모두 받는다. 2) 바이트로 기존 문서·같은 화면의 다른 첨부와 맞춘다.
        # 3) 남은 새 내용을 기록한다. 같은 화면 안의 별칭은 대상 문서를 쓴 뒤에 쓴다.
        downloaded: list[_Downloaded] = []
        for att in detail.attachments:
            if att.document_id in known:
                stats.skipped_known += 1
                continue
            d = download(att)
            if d is not None:
                downloaded.append(d)
        latest_before = previous_document_id(records, hmno)
        fresh: list[_Downloaded] = []
        pending_aliases: list[tuple[_Downloaded, str]] = []
        for d in downloaded:
            twin = next(
                (r for r in records if r.notice_id == hmno and r.checksum == d.checksum), None
            )
            if twin is not None:
                write_alias(d, twin.document_id, latest_before)
                log(f"{d.att.document_id}: same bytes as {twin.document_id}; recorded as alias")
                if twin.document_id != latest_before:
                    stats.reverted += 1
                    review(
                        d.att.document_id,
                        f"same bytes as older {twin.document_id}, but the latest collected "
                        f"version is {latest_before}; site may have reverted (manifest unchanged)",
                    )
                continue
            sibling = next((f for f in fresh if f.checksum == d.checksum), None)
            if sibling is not None:
                pending_aliases.append((d, sibling.att.document_id))
                continue
            fresh.append(d)
        if len(fresh) > 1:
            stats.multi_new_pages += 1
        for d in fresh:
            record_document(d, notice, latest_before, len(fresh))
        for d, target in pending_aliases:
            write_alias(d, target, previous_document_id(records, hmno))
            log(f"{d.att.document_id}: same bytes as {target} on the same page; recorded as alias")

    if limit is not None and limit <= 0:
        return stats
    remaining = set(only_notices) if only_notices is not None else None
    for notice in iter_notices(http, begin, end, region, stats, log):
        if remaining is not None:
            if notice.house_manage_no not in remaining:
                continue
            remaining.discard(notice.house_manage_no)
        stats.notices += 1
        collect_notice(notice)
        if remaining is not None and not remaining:
            break  # 찾던 공고를 다 봤다: 목록을 더 넘기지 않는다
        if limit is not None and stats.notices >= limit:
            break  # 다음 목록 쪽을 더 부르지 않는다
    return stats


# ---------------------------------------------------------------------------
# 다시 판정 (오프라인)
# ---------------------------------------------------------------------------

_SUMMARY_KEYS = ("kind", "kind_source", "base_date_source")


@dataclass
class ReclassifySummary:
    """reclassify 결과. before/after는 항목별 개수, review는 남은 확인 대상('id: 사유')."""

    total: int = 0
    changed: int = 0
    before: dict[str, dict[str, int]] = field(default_factory=dict)
    after: dict[str, dict[str, int]] = field(default_factory=dict)
    transitions: dict[str, int] = field(default_factory=dict)  # 'original->correction': n
    content_status: dict[str, int] = field(default_factory=dict)
    review_before: int = 0
    review: list[str] = field(default_factory=list)
    written: bool = False
    backup: str | None = None


def _count(records: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for key in _SUMMARY_KEYS:
        counts: dict[str, int] = {}
        for r in records:
            value = str(r.get(key))
            counts[value] = counts.get(value, 0) + 1
        out[key] = dict(sorted(counts.items()))
    return out


def reclassify_record(data: dict[str, Any], content: ContentInfo | None) -> dict[str, Any]:
    """manifest 한 줄 → 파일명 + 내용으로 다시 판정한 줄. 다른 키와 키 순서는 그대로 둔다.

    수집할 때만 알 수 있던 사실은 남긴다: 'inferred'(같은 공고의 새 판), 한 화면의 여러 파일
    사유, corrects_document_id. 같은 입력이면 같은 결과다(두 번 돌려도 바뀌지 않는다).
    """
    rec = ManifestRecord.from_dict(data, log=lambda _m: None)
    notice_date = date.fromisoformat(rec.notice_date) if rec.notice_date else None
    collected_at = datetime.fromisoformat(rec.collected_at)
    # 같은 공고의 둘째 판 이후(corrects_document_id가 있음)는 내용이 다시 판정되더라도 새 판이다.
    # PDF를 나중에 못 읽게 되어도 원공고로 되돌리지 않는다.
    inferred = rec.kind_source == "inferred" or rec.corrects_document_id is not None
    cl = classify_document(rec.filename, notice_date, collected_at, content, inferred)
    context = _MULTI_REASON_RE.findall(rec.review_reason or "")
    out = dict(data)
    out.update(
        filename=decode_filename(rec.filename),
        kind=cl.kind.value,
        correction_date=cl.correction_date.isoformat() if cl.correction_date else None,
        kind_source=cl.kind_source,
        base_date=cl.base_date.isoformat(),
        base_date_source=cl.base_date_source,
        review_reason="; ".join([*cl.reasons, *context]) or None,
    )
    return out


def _content_job(args: tuple[str, str | None, str]) -> ContentInfo:
    """프로세스 풀에서 도는 내용 확인 한 건 (피클 가능한 최상위 함수)."""
    path, notice_date, collected_at = args
    logging.getLogger("pdfminer").setLevel(logging.ERROR)
    return check_pdf_content(
        Path(path),
        date.fromisoformat(notice_date) if notice_date else None,
        datetime.fromisoformat(collected_at),
    )


def reclassify(
    out_dir: Path,
    *,
    dry_run: bool = False,
    jobs: int = 1,
    content_checker: ContentChecker | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    log: Callable[[str], None] = print,
) -> ReclassifySummary:
    """out_dir/manifest.jsonl의 모든 줄을 파일명 + PDF 1-2쪽으로 다시 판정한다. 네트워크 없음.

    바뀐 줄이 있으면 manifest.jsonl.bak-<시각>으로 원본을 남기고 새 manifest를 원자적으로
    바꿔 넣는다. 바뀐 것이 없으면 쓰지 않는다. dry_run이면 아무것도 쓰지 않는다(잠금 파일도).
    jobs>1이면 PDF 확인을 프로세스 여럿으로 나눈다(content_checker를 주면 jobs는 무시).
    """
    manifest = out_dir / MANIFEST_NAME
    if not manifest.exists():
        raise FileNotFoundError(f"{manifest} does not exist")
    with ExitStack() as stack:
        if not dry_run:
            stack.enter_context(run_lock(out_dir))
            _repair_jsonl_tail(manifest, log)
        old = _read_jsonl(manifest, log)
        args = [
            (
                resolve_document_path(str(d.get("path", "")), out_dir),
                d.get("notice_date"),
                str(d["collected_at"]),
            )
            for d in old
        ]
        contents: list[ContentInfo] = []
        if content_checker is not None or jobs <= 1:
            check = content_checker or check_pdf_content
            for i, (path, nd, at) in enumerate(args, 1):
                contents.append(
                    check(
                        Path(path),
                        date.fromisoformat(nd) if nd else None,
                        datetime.fromisoformat(at),
                    )
                )
                if i % 200 == 0:
                    log(f"checked {i}/{len(args)} PDFs")
        else:
            with concurrent.futures.ProcessPoolExecutor(max_workers=jobs) as pool:
                for i, info in enumerate(pool.map(_content_job, args, chunksize=8), 1):
                    contents.append(info)
                    if i % 200 == 0:
                        log(f"checked {i}/{len(args)} PDFs")
        new = [reclassify_record(d, c) for d, c in zip(old, contents, strict=True)]

        summary = ReclassifySummary(total=len(old), before=_count(old), after=_count(new))
        summary.changed = sum(a != b for a, b in zip(old, new, strict=True))
        summary.review_before = sum(bool(d.get("review_reason")) for d in old)
        for a, b in zip(old, new, strict=True):
            if a.get("kind") != b["kind"]:
                key = f"{a.get('kind')}->{b['kind']}"
                summary.transitions[key] = summary.transitions.get(key, 0) + 1
        for c in contents:
            summary.content_status[c.status] = summary.content_status.get(c.status, 0) + 1
        summary.review = [
            f"{d['document_id']}: {d['review_reason']}" for d in new if d["review_reason"]
        ]
        if summary.changed and not dry_run:
            stamp = now().astimezone(KST).strftime("%Y%m%dT%H%M%S")
            backup = manifest.with_name(f"{MANIFEST_NAME}.bak-{stamp}")
            shutil.copy2(manifest, backup)
            body = "".join(json.dumps(d, ensure_ascii=False) + "\n" for d in new)
            write_atomic(manifest, body.encode("utf-8"))
            summary.written, summary.backup = True, str(backup)
    return summary


def format_summary(s: ReclassifySummary) -> str:
    """사람이 읽을 전후 요약."""
    lines = [f"records: {s.total}, changed: {s.changed}"]
    for key in _SUMMARY_KEYS:
        lines.append(f"{key}: before {s.before.get(key)} -> after {s.after.get(key)}")
    lines.append(
        "base_date_fallback (collected_at): before "
        f"{s.before.get('base_date_source', {}).get('collected_at', 0)} -> after "
        f"{s.after.get('base_date_source', {}).get('collected_at', 0)}"
    )
    lines.append(f"kind changes: {s.transitions or 'none'}")
    lines.append(f"content check: {s.content_status}")
    lines.append(f"review: before {s.review_before} -> after {len(s.review)}")
    lines.extend(f"  {item}" for item in s.review)
    if s.written:
        lines.append(f"manifest rewritten; backup at {s.backup}")
    else:
        lines.append("manifest not written" + (" (no changes)" if not s.changed else ""))
    return "\n".join(lines)


def _yyyymm_arg(text: str) -> str:
    try:
        parse_yyyymm(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    return text


def _parse_notice_ids(value: str) -> set[str]:
    """'2022000123,2023000456' 또는 번호가 한 줄에 하나씩 든 파일 경로 → 주택관리번호 집합."""
    path = Path(value)
    text = path.read_text(encoding="utf-8") if path.is_file() else value
    ids = {t for t in re.split(r"[\s,]+", text) if t}
    bad = sorted(t for t in ids if not t.isdigit())
    if bad:
        raise argparse.ArgumentTypeError(f"not a 주택관리번호: {bad[:5]}")
    if not ids:
        # 빈 집합이면 아무 공고도 고르지 않은 채 목록만 끝까지 넘긴다
        raise argparse.ArgumentTypeError(f"no 주택관리번호 in {value!r}")
    return ids


def main_reclassify(argv: list[str]) -> None:
    p = argparse.ArgumentParser(
        prog="collect_applyhome reclassify",
        description=(
            "manifest의 종류·정정일·기준일을 파일명 + PDF 1-2쪽으로 다시 판정 (네트워크 없음)"
        ),
    )
    p.add_argument("--out", required=True, help="manifest.jsonl이 있는 수집 폴더")
    p.add_argument("--dry-run", action="store_true", help="판정만 하고 아무것도 쓰지 않는다")
    p.add_argument("--jobs", type=int, default=1, help="PDF 확인 프로세스 수 (기본 1)")
    a = p.parse_args(argv)
    logging.getLogger("pdfminer").setLevel(logging.ERROR)
    try:
        summary = reclassify(Path(a.out), dry_run=a.dry_run, jobs=max(1, a.jobs))
    except (CollectorBusyError, FileNotFoundError) as exc:
        p.exit(2, f"{exc}\n")
    print(format_summary(summary))


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "reclassify":
        main_reclassify(argv[1:])
        return
    if argv and argv[0] == "collect":
        argv = argv[1:]
    p = argparse.ArgumentParser(
        description="청약홈 APT 입주자모집공고 PDF 수집. 다시 판정: `reclassify --out DIR`"
    )
    p.add_argument("--begin", required=True, type=_yyyymm_arg, help="YYYYMM")
    p.add_argument("--end", required=True, type=_yyyymm_arg, help="YYYYMM")
    p.add_argument("--region", default="", help="공급지역 (예: 세종). 비우면 전국")
    p.add_argument("--out", default="data/raw/applyhome")
    p.add_argument("--limit", type=int, default=None, help="공고 수 상한 (표본 수집용)")
    p.add_argument(
        "--notices",
        type=_parse_notice_ids,
        default=None,
        help="이 주택관리번호만 수집 (쉼표로 나열하거나 한 줄에 하나씩 쓴 파일 경로)",
    )
    p.add_argument(
        "--interval",
        type=float,
        default=MIN_INTERVAL_S,
        help=f"요청 간격(초). {MIN_INTERVAL_S}초 미만은 {MIN_INTERVAL_S}초로 올린다",
    )
    a = p.parse_args(argv)
    if a.begin > a.end:
        p.error(f"--begin {a.begin} is after --end {a.end}")
    if a.interval < MIN_INTERVAL_S:
        print(f"--interval {a.interval} raised to the {MIN_INTERVAL_S}s floor")
    http = PoliteClient(min_interval_s=a.interval, log=print)
    stats = CollectStats()

    def print_stats() -> None:
        print(
            json.dumps(asdict(stats), ensure_ascii=False),
            f"requests={http.requests} retries={http.retries}",
        )

    try:
        collect(
            http,
            Path(a.out),
            a.begin,
            a.end,
            a.region,
            a.limit,
            stats=stats,
            only_notices=a.notices,
        )
    except CollectorBusyError as exc:
        p.exit(2, f"{exc}\n")
    except BaseException:
        print_stats()
        print("collection aborted; the stats above are partial. Rerun to resume.")
        raise
    print_stats()
    if stats.list_failures:
        p.exit(1, f"{stats.list_failures} list request(s) failed; affected windows incomplete\n")


if __name__ == "__main__":
    main()
