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
- 정정본 파일명 앞에 '(YYYY.MM.DD.정정)' 또는 '(YYYY.MM.DD.정정공고)'가 붙는다. 날짜는
  정정일이다. 정정본 PDF 첫 쪽에 '정정내용' 상자(변경전/변경후, 원문 쪽수)가 있다.

문서 식별과 정정 이력
- 같은 공고 안에서는 내용(sha256)이 문서의 정체다. 첨부 번호만 바뀌고 바이트가 같으면 새
  문서를 만들지 않고 attachment_aliases.jsonl에 별칭으로 남겨 다음 실행에서 다시 받지 않는다.
- 공고에 이미 문서가 있는데 내용이 다른 새 첨부가 나오면, 파일명에 '정정'이 없어도 직전
  문서를 정정한 것으로 연결한다(kind_source="inferred", 로그에 남긴다).
- 처음 받은 문서가 정정본이면(원공고를 못 받은 과거 공고) 그 공고의 첫 판으로 기록한다.
  kind=correction은 그대로 두고 corrects_document_id는 None이다(화면 표기 '정정 반영본').
  검증·적재 쪽이 이 경우를 어떻게 다룰지는 거기서 정한다. 수집기는 사실대로 적기만 한다.
- 정정본의 기준일(base_date)은 파일명 앞의 정정일이다. 목록의 모집공고일은 notice_date로
  따로 둔다. 정정일·공고일을 모를 때 수집일(한국 시각)로 대신하며 이 대체는 로그에 남긴다.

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
import email.utils
import hashlib
import html
import json
import logging
import os
import re
import time
import urllib.parse
from collections.abc import Callable, Iterator
from contextlib import contextmanager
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
_DATE_RE = re.compile(r"(\d{4})[-.](\d{1,2})[-.](\d{1,2})")
_YYYYMM_RE = re.compile(r"\d{6}")
# 관찰된 정정본 접두어: '(2026.08.06.정정)', '(2025.11.27.정정공고) '. 파일명 맨 앞에서만 찾는다.
_CORRECTION_PREFIX_RE = re.compile(r"^\s*\((\d{4})\.(\d{1,2})\.(\d{1,2})\.?\s*정정(?:공고)?\)")
_BRACKET_PREFIX_RE = re.compile(r"^\s*[(\[（［]([^)\]）］]*)[)\]）］]")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b.*?</\1\s*>", re.S | re.I)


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
    """

    attachments: list[AttachmentRef]
    other_file_links: int
    recognised: bool


@dataclass(frozen=True)
class FilenameInfo:
    """파일명으로 판단한 문서 종류. review_reason이 있으면 사람이 확인할 대상."""

    kind: DocumentKind
    correction_date: date | None = None
    review_reason: str | None = None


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
    correction_date: str | None = None  # 파일명 접두어의 정정일
    kind_source: str = "filename"  # "filename" | "inferred"
    base_date: str | None = None
    base_date_source: str | None = None  # "correction_date" | "notice_date" | "collected_at"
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
    for attrs, inner in _ANCHOR_RE.findall(detail_html):
        link = _FILE_LINK_RE.search(attrs)
        if link is None:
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
    return DetailPage(list(seen.values()), other, recognised)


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
    return m.group(1).strip() if m else ""


def classify_filename(filename: str) -> FilenameInfo:
    """파일명 맨 앞의 '(YYYY.MM.DD.정정)' / '(YYYY.MM.DD.정정공고)'로 정정본을 가린다.

    빈 파일명, 모르는 괄호 접두어, 접두어 밖의 '정정'은 review_reason을 단다.
    날짜 없는 '정정' 괄호 접두어는 정정본으로 보되 확인 대상으로 남긴다.
    """
    if not filename.strip():
        return FilenameInfo(DocumentKind.ORIGINAL, None, "empty filename")
    m = _CORRECTION_PREFIX_RE.match(filename)
    if m:
        try:
            corrected_on = date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return FilenameInfo(
                DocumentKind.CORRECTION, None, f"invalid date in correction prefix {m[0].strip()!r}"
            )
        return FilenameInfo(DocumentKind.CORRECTION, corrected_on)
    b = _BRACKET_PREFIX_RE.match(filename)
    if b:
        prefix = b[0].strip()
        if "정정" in b[1]:
            return FilenameInfo(
                DocumentKind.CORRECTION, None, f"correction prefix without date {prefix!r}"
            )
        return FilenameInfo(DocumentKind.ORIGINAL, None, f"unknown filename prefix {prefix!r}")
    if "정정" in filename:
        return FilenameInfo(DocumentKind.ORIGINAL, None, "'정정' outside the filename prefix")
    return FilenameInfo(DocumentKind.ORIGINAL)


def document_kind_from_filename(filename: str) -> DocumentKind:
    return classify_filename(filename).kind


def compute_base_date(
    kind: DocumentKind,
    correction_date: date | None,
    notice_date: date | None,
    collected_at: datetime,
) -> tuple[date, str]:
    """(기준일, 출처). 정정본=정정일, 원공고=모집공고일, 모르면 수집일(한국 시각)."""
    if kind is DocumentKind.CORRECTION and correction_date is not None:
        return correction_date, "correction_date"
    if kind is DocumentKind.ORIGINAL and notice_date is not None:
        return notice_date, "notice_date"
    local = collected_at.astimezone(KST) if collected_at.tzinfo else collected_at
    return local.date(), "collected_at"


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
    detail_unrecognized: int = 0  # 링크도 없고 공고 번호·이름도 안 보이는 화면 (오류 의심)
    other_file_links: int = 0  # '모집공고문'이 아닌 첨부 링크 (무시)
    failed: int = 0
    bytes: int = 0
    reverted: int = 0  # 새 첨부가 최신이 아닌 예전 문서와 바이트가 같음 (확인 대상)
    multi_new_pages: int = 0  # 새 공고문 파일이 둘 이상 한꺼번에 나온 상세 화면 (확인 대상)
    first_is_correction: int = 0  # 원공고 없이 정정본이 첫 판 (option A)
    inferred_corrections: int = 0  # 파일명에 정정 표시 없이 내용이 바뀐 새 판
    needs_review: int = 0  # 빈 파일명·모르는 접두어 등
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
) -> CollectStats:
    """공고 PDF를 out_dir/pdf/에 받고 out_dir/manifest.jsonl에 기록한다. 재실행 안전.

    같은 out_dir에서 동시에 돌리면 CollectorBusyError. stats를 넘기면 그 객체에 센다
    (도중에 예외가 나도 호출한 쪽이 그때까지의 수를 볼 수 있다).
    """
    next(month_windows(begin, end))  # 잠그기 전에 기간 형식부터 확인
    stats = stats if stats is not None else CollectStats()
    with run_lock(out_dir):
        return _collect_locked(http, out_dir, begin, end, region, limit, now, log, stats)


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
        info = classify_filename(d.filename)
        kind, kind_source = info.kind, "filename"
        reasons = [f"{info.review_reason} ({d.filename!r})"] if info.review_reason else []
        corrects: str | None = None
        if multi > 99:
            # 링크 순서로는 판의 순서를 알 수 없다: 추론으로 잇지 않고 파일명만 믿는다
            reasons.append(f"{multi} new 모집공고문 files on one detail page; versions not chained")
            if kind is DocumentKind.CORRECTION:
                corrects = latest_before
        elif latest_before is not None:
            corrects = latest_before
            if kind is DocumentKind.ORIGINAL:
                kind, kind_source = DocumentKind.CORRECTION, "inferred"
                stats.inferred_corrections += 1
                log(
                    f"{doc_id}: new content for {hmno} without a correction prefix "
                    f"({d.filename!r}); kind inferred as correction of {latest_before}"
                )
        if kind is DocumentKind.CORRECTION and corrects is None:
            stats.first_is_correction += 1
            log(
                f"{doc_id}: first collected version of {hmno} is already a correction; "
                "recorded as the first version (정정 반영본)"
            )
        if reasons:
            review(doc_id, "; ".join(reasons))
        base, base_source = compute_base_date(
            kind, info.correction_date, notice.notice_date, d.collected_at
        )
        if base_source == "collected_at":
            stats.base_date_fallback += 1
            log(f"{doc_id}: base_date falls back to collection date {base}")

        rel_path = f"pdf/{doc_id}.pdf"
        write_atomic(out_dir / rel_path, d.body)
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
            correction_date=info.correction_date.isoformat() if info.correction_date else None,
            kind_source=kind_source,
            base_date=base.isoformat(),
            base_date_source=base_source,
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
                log(f"no 모집공고문 link: {hmno} {notice.name}")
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
    for notice in iter_notices(http, begin, end, region, stats, log):
        stats.notices += 1
        collect_notice(notice)
        if limit is not None and stats.notices >= limit:
            break  # 다음 목록 쪽을 더 부르지 않는다
    return stats


def _yyyymm_arg(text: str) -> str:
    try:
        parse_yyyymm(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None
    return text


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description="청약홈 APT 입주자모집공고 PDF 수집")
    p.add_argument("--begin", required=True, type=_yyyymm_arg, help="YYYYMM")
    p.add_argument("--end", required=True, type=_yyyymm_arg, help="YYYYMM")
    p.add_argument("--region", default="", help="공급지역 (예: 세종). 비우면 전국")
    p.add_argument("--out", default="data/raw/applyhome")
    p.add_argument("--limit", type=int, default=None, help="공고 수 상한 (표본 수집용)")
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
        collect(http, Path(a.out), a.begin, a.end, a.region, a.limit, stats=stats)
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
