"""실제 청약홈 정정 반영본(세종)의 정정 안내 박스 추출.

data/raw/applyhome/ 아래 PDF·manifest는 git에 넣지 않는 로컬 데이터다. 파일이 없으면 건너뛴다.
박스는 1쪽에 있으므로 앞 3쪽만 파싱한다 (parse_pdf가 여는 pdfplumber.open에 pages를 넘긴다).
기대값은 PDF 1쪽을 직접 보고 적었다:
- 2026000323: '2026.08.06. 다음과 같이 정정', '71p 친환경주택의 성능 수준(변경전/변경후)',
  고효율 가정용보일러 적용 → 미적용
- 2026000570 / 2026000571: '2026.12.02. 다음과 같이 정정', '43P'·'42P 발코니 확장비'
- 2022000696: 정정일 없음(문장의 날짜는 원공고 게시일), '(45p)'·'(60p)' 항목,
  45p 납부계좌 표 '금융기관명 기존 | 금융기관명 정정': 농협은행 → KB국민은행
- 2025000563: 정정일 없음, '페이지 | 정정 전 | 정정 후' 표 4행 (57, 57, 59, 73쪽)
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from housing_rag.ingest.correction_notice import CorrectionNote, extract_correction_note
from housing_rag.ingest.parse_pdf import parse_pdf

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data" / "raw" / "applyhome"
MANIFEST = DATA / "manifest.jsonl"
FIRST_PAGES = [1, 2, 3]


def _manifest() -> list[dict[str, Any]]:
    if not MANIFEST.exists():
        return []
    rows = [json.loads(line) for line in MANIFEST.read_text(encoding="utf-8").splitlines() if line]
    return [r for r in rows if (ROOT / r["path"]).exists()]


ROWS = _manifest()


def _pdf(document_id: str) -> Path:
    return DATA / "pdf" / f"{document_id}.pdf"


def needs_pdf(document_id: str) -> pytest.MarkDecorator:
    return pytest.mark.skipif(
        not _pdf(document_id).exists(), reason=f"로컬 데이터 없음: {document_id}.pdf"
    )


@pytest.fixture
def first_pages(monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """parse_pdf가 앞 3쪽만 읽게 한다 (박스는 1쪽, 전체 파싱은 문서마다 십수 초)."""
    pdfplumber = pytest.importorskip("pdfplumber")
    original = pdfplumber.open

    def open_first_pages(path: Any, *args: Any, **kwargs: Any) -> Any:
        return original(path, *args, **{**kwargs, "pages": FIRST_PAGES})

    monkeypatch.setattr(pdfplumber, "open", open_first_pages)

    def read(document_id: str) -> CorrectionNote | None:
        outcome = parse_pdf(_pdf(document_id), document_id)
        assert outcome.ok, outcome.error
        return extract_correction_note(outcome.blocks)

    return read


def _line_with(text: str | None, needle: str) -> str:
    assert text is not None
    return next(line for line in text.splitlines() if needle in line)


@needs_pdf("applyhome-2026000323-1929369-3")
def test_2026000323_green_building_correction(first_pages) -> None:  # noqa: ANN001
    note = first_pages("applyhome-2026000323-1929369-3")

    assert note is not None
    assert note.correction_date == date(2026, 8, 6)
    assert note.reason is not None and "친환경주택의 성능 수준이 오표기" in note.reason
    (entry,) = note.entries
    assert entry.original_page_ref == 71
    assert entry.title is not None and "친환경주택의 성능 수준" in entry.title
    before = _line_with(entry.before_text, "고효율 가정용보일러")
    after = _line_with(entry.after_text, "고효율 가정용보일러")
    assert "적용여부: 적용" in before and "미적용" not in before
    assert "적용여부: 미적용" in after


CORRECTED = [
    ("applyhome-2026000570-2026046-6", date(2026, 12, 2), [(43, "발코니 확장비")]),
    ("applyhome-2026000571-2026043-5", date(2026, 12, 2), [(42, "발코니 확장비")]),
    (
        "applyhome-2022000696-799523-7",
        None,
        [(45, "플러스 옵션 납부계좌"), (60, "감리회사 및 감리금액")],
    ),
    ("applyhome-2025000563-1625180-3", None, [(57, None), (57, None), (59, None), (73, None)]),
]


@pytest.mark.parametrize(
    ("document_id", "correction_date", "entries"),
    [pytest.param(*case, marks=needs_pdf(case[0]), id=case[0]) for case in CORRECTED],
)
def test_other_corrected_reissues(
    first_pages,  # noqa: ANN001
    document_id: str,
    correction_date: date | None,
    entries: list[tuple[int, str | None]],
) -> None:
    note = first_pages(document_id)

    assert note is not None
    assert note.correction_date == correction_date
    assert note.reason is not None and note.reason.endswith("합니다.")
    assert [(e.original_page_ref, e.title) for e in note.entries] == entries


@needs_pdf("applyhome-2022000696-799523-7")
def test_696_inline_before_after(first_pages) -> None:  # noqa: ANN001
    note = first_pages("applyhome-2022000696-799523-7")
    assert note is not None
    account, fee = note.entries
    # 여러 줄 머리가 합쳐진 '금융기관명 기존 | 금융기관명 정정' 열 (45쪽 계약금 납부계좌)
    assert (account.before_text, account.after_text) == ("농협은행", "KB국민은행")
    assert (fee.before_text, fee.after_text) == ("(VAT별도)", "(VAT포함)")


@needs_pdf("applyhome-2025000563-1625180-3")
def test_563_table_cells_are_read_or_left_unknown(first_pages) -> None:  # noqa: ANN001
    """'정정 전 | 정정 후' 표가 표로 뽑히면 칸 값을, 글로 풀리면 None을 싣는다 (지어내지 않는다)."""
    note = first_pages("applyhome-2025000563-1625180-3")
    assert note is not None
    first = note.entries[0]
    assert first.before_text is None or first.before_text.endswith("59A(901동,903동)")
    assert first.after_text is None or first.after_text.endswith("59A(901동,903동 1호라인)")
    assert (first.before_text is None) == (first.after_text is None)


ORIGINALS = [r["document_id"] for r in ROWS if r.get("kind") == "original"]


@pytest.mark.skipif(not ORIGINALS, reason="로컬 데이터 없음: 원공고 PDF")
@pytest.mark.parametrize("document_id", ORIGINALS or ["none"])
def test_original_notices_have_no_correction_box(first_pages, document_id: str) -> None:  # noqa: ANN001
    assert first_pages(document_id) is None


# --- 전국 정정공고 (data/raw/applyhome-national, 로컬 데이터) ----------------------------
# 박스 구조(변경 전·후 머리 줄·열)를 읽지 못해 예전에는 변경전 문구가 표시 없이 인용 가능한
# 청크로 남던 문서들 (리뷰 표본). 기대값은 PDF 1쪽을 직접 보고 적었다:
# - 2026000101: '※ 변경전 : 오피스텔전용 엘리베이터 운행층은 지하5층에서 지상16층까지' 뒤
#   '※ 단지 주요정보'. 변경후는 '지상29층까지'
# - 2026000270: 표 행 '52Page | 정정 전 | “… 유리난간 일체형 창호가 설치되며 …”', 정정 후는
#   '철제난간'. 정정일은 '2026년 6월 26일자로'
# - 2026000618: '2026.12.04.(금)자로 아래와 같이 정정 공고합니다' (요일이 붙은 정정일)

NATIONAL = ROOT / "data" / "raw" / "applyhome-national" / "pdf"


def _national(document_id: str) -> Path:
    return NATIONAL / f"{document_id}.pdf"


def _marked_box_chunks(document_id: str) -> tuple[CorrectionNote | None, list[str], list[str]]:
    """정정공고로 적재할 때처럼 박스를 읽고 청크를 표시한다: (안내, 인용 가능, 인용 불가).

    격리 대상이면 CorrectionMarkingError가 그대로 올라간다.
    """
    from housing_rag.ingest.chunking import chunk_blocks
    from housing_rag.ingest.correction_notice import (
        META_SECTION,
        analyze_correction_box,
        is_citable_section,
        mark_correction_chunks,
    )

    outcome = parse_pdf(_national(document_id), document_id, pages=FIRST_PAGES)
    assert outcome.ok, outcome.error
    box = analyze_correction_box(outcome.blocks, is_correction=True)
    chunks = mark_correction_chunks(chunk_blocks(document_id, box.blocks).chunks, box)
    citable = [c.text for c in chunks if is_citable_section(c.metadata.get(META_SECTION))]
    hidden = [c.text for c in chunks if not is_citable_section(c.metadata.get(META_SECTION))]
    return box.note, citable, hidden


def _citable_box_texts(document_id: str) -> tuple[CorrectionNote | None, list[str]]:
    note, citable, _ = _marked_box_chunks(document_id)
    return note, citable


@pytest.mark.parametrize(
    ("document_id", "before", "after_page_text"),
    [
        ("applyhome-2026000101-1782116-8", "지상16층까지", "단지 주요정보"),
        ("applyhome-2026000270-1867014-5", "유리난간 일체형 창호", "단지 주요정보"),
    ],
)
def test_national_unstructured_box_never_leaves_before_text_citable(
    document_id: str, before: str, after_page_text: str
) -> None:
    if not _national(document_id).exists():
        pytest.skip(f"로컬 데이터 없음: {document_id}.pdf")
    note, citable = _citable_box_texts(document_id)
    assert note is not None
    assert not any(before in text for text in citable)
    # 박스 밖 본문(단지 주요정보)은 인용 가능하게 남는다
    assert any(after_page_text in text for text in citable)


def test_national_correction_date_with_weekday() -> None:
    document_id = "applyhome-2026000618-2042118-5"
    if not _national(document_id).exists():
        pytest.skip(f"로컬 데이터 없음: {document_id}.pdf")
    note, citable = _citable_box_texts(document_id)
    assert note is not None and note.correction_date == date(2026, 12, 4)
    assert not any("기존 공고내용" in text for text in citable)


# --- 표지 모양별 정정공고 (전국 351건 조사에서 뽑은 층화 표본, 로컬 데이터) ----------------
# 기대값은 PDF 1~3쪽을 직접 보고 적었다. old: 변경 전 값(인용 불가 청크에만 있어야 한다),
# keep: 박스 밖 본문(인용 가능하게 남아야 한다).
# - 2026000502: 1쪽 첫 줄이 '청약 Home 앱 설치' 안내(약한 본문 표지)이고 박스는 그 아래
#   '◎ 기존 / ◎ 변경' 공급금액 표. 예전에는 첫 줄을 박스 끝으로 읽어 섞인 블록이 0개였다.

MARKER_STYLES = [
    # (문서, 표지 모양, old, keep)
    (
        "applyhome-2026000502-2001080-4",
        "◎ 기존 / ◎ 변경, 약한 표지가 첫 줄",
        ["350,098,000", "34,986,000", "361,277,600"],
        ["단지 주요정보"],
    ),
    ("applyhome-2022000908-855013-7", "[변경 전] / [변경 후]", ["20698호"], []),
    (
        "applyhome-2022000029-649137-5",
        "■ 기존 : / ■ 정정 :",
        ["서동 39-1번지"],
        ["최초 입주자모집공고일은"],
    ),
    ("applyhome-2022000163-678991-5", "【당초】 / 【정정】", ["21,660,000", "27,370,000"], []),
    ("applyhome-2022000837-830335-9", "(정정전) / (정정후)", ["100퍼센트", "6,208,934"], []),
    (
        "applyhome-2026000553-2016014-9",
        "표 '정정 전 7 페이지'",
        ["6층-9층", "20층-29층"],
        ["단지 주요정보"],
    ),
    (
        "applyhome-2022000852-852185-10",
        "'기 존 변 경' 열 제목(글자 띄움)",
        ["발코니 확장비용 포함 금액임"],
        ["최초 입주자모집공고일은"],
    ),
    ("applyhome-2022000226-696107-3", "한 줄 '(기존) A → (변경) B'", ["113동 902호"], []),
    ("applyhome-2022000341-713007-2", "'A에서 B로 정정함'", ["2022.05.26."], []),
    ("applyhome-2024000089-1209024-3", "(수정 전) / (수정 후), 3쪽까지", ["6,509,452"], []),
    ("applyhome-2025000506-1605076-12", "<정정전> / <정정후>", ["2025.10.21.에서"], []),
    (
        "applyhome-2026000576-2023060-3",
        "'정정 공고 전 (42P) 정정 공고 후 (43P)'",
        ["미확인에 대한 모든 책임은"],
        ["단지 주요정보"],
    ),
]


def _squash(text: str) -> str:
    return "".join(text.split())


@pytest.mark.parametrize(
    ("document_id", "style", "old", "keep"),
    [pytest.param(*case, id=case[0]) for case in MARKER_STYLES],
)
def test_national_marker_style_hides_old_text(
    document_id: str, style: str, old: list[str], keep: list[str]
) -> None:
    if not _national(document_id).exists():
        pytest.skip(f"로컬 데이터 없음: {document_id}.pdf")
    note, citable, hidden = _marked_box_chunks(document_id)
    assert note is not None, style
    for value in old:
        assert not any(value in text for text in citable), (style, value)
        assert any(_squash(value) in _squash(text) for text in hidden), (style, value)
    for value in keep:
        assert any(value in text for text in citable), (style, value)


def test_national_before_marker_left_citable_is_quarantined() -> None:
    """2024000209: 파서가 '변경 전' 머리를 박스 밖 제목 줄로 떼어 낸다 -> 적재하지 않고 격리."""
    from housing_rag.ingest.correction_notice import (
        PROBLEM_BEFORE_CITABLE,
        CorrectionMarkingError,
    )

    document_id = "applyhome-2024000209-1266009-3"
    if not _national(document_id).exists():
        pytest.skip(f"로컬 데이터 없음: {document_id}.pdf")
    with pytest.raises(CorrectionMarkingError) as raised:
        _marked_box_chunks(document_id)
    assert raised.value.code == PROBLEM_BEFORE_CITABLE
