"""정정 안내 박스 표지·범위·격리 (전국 정정공고 351건에서 모은 모양을 본뜬 합성 텍스트).

모양마다 '변경 전 문구가 인용 가능한 청크로 남지 않는다'와 '박스 밖 본문은 인용 가능하다'를
확인한다. 괄호 안 번호는 모양을 가져온 실제 공고(주택관리번호)다. 실제 PDF 회귀는
test_correction_notice_real_pdf.py에 있다.
"""

from __future__ import annotations

import pytest

from housing_rag.domain import BlockKind, ParsedBlock, TableData
from housing_rag.ingest.chunking import chunk_blocks
from housing_rag.ingest.correction_notice import (
    META_SECTION,
    NON_CITABLE_SECTIONS,
    PROBLEM_BEFORE_CITABLE,
    PROBLEM_NO_NONCITABLE,
    SECTION_MIXED,
    SECTION_NOTICE,
    CorrectionBox,
    CorrectionMarkingError,
    CorrectionNote,
    analyze_correction_box,
    is_citable_section,
    mark_correction_chunks,
)

DOC = "correction-1"
TITLE = "OO 입주자모집공고(정정)\n청약Home 앱 설치 바로가기"
BODY = "※ 단지 주요정보 | (분양문의) 1577-0000"


def _text(page: int, text: str, heading: str = "") -> ParsedBlock:
    return ParsedBlock(DOC, page, BlockKind.TEXT, "", heading, text)


def _table(
    page: int, columns: tuple[str, ...], rows: tuple[str, ...], cells: tuple[tuple[str, ...], ...]
) -> ParsedBlock:
    table = TableData(columns=columns, rows=rows, cells=cells)
    lines = [f"열: {' | '.join(columns)}"]
    for row, values in zip(rows, cells, strict=True):
        lines.append(" | ".join(f"{c}: {v}" for c, v in zip(columns, values, strict=True)))
        lines[-1] = f"구분: {row} | {lines[-1]}"
    return ParsedBlock(DOC, page, BlockKind.TABLE, "", "", "\n".join(lines), table)


def _schedule(page: int) -> ParsedBlock:
    return _table(
        page, ("입주자모집공고일", "특별공급 접수일"), ("일정",), (("2026.10.21.", "2026.11.02."),)
    )


def _citable_and_hidden(
    blocks: list[ParsedBlock], *, is_correction: bool = True
) -> tuple[CorrectionBox, list[str], list[str]]:
    box = analyze_correction_box(blocks, is_correction=is_correction)
    chunks = mark_correction_chunks(chunk_blocks(DOC, box.blocks).chunks, box)
    citable = [c.text for c in chunks if is_citable_section(c.metadata.get(META_SECTION))]
    hidden = [c.text for c in chunks if c.metadata.get(META_SECTION) in NON_CITABLE_SECTIONS]
    return box, citable, hidden


# --- 2026000502: 약한 본문 표지('청약Home 앱 설치')가 박스 블록 첫 줄에 있다 -----------------


def box_502() -> list[ParsedBlock]:
    return [
        _text(
            1,
            "화성 OO 입주자모집공고(정정공고)\n※ 2026.10.21.(수)의 내용 중 일부를 "
            "2026.10.28.(수) 일자로 아래와 같이 정정공고 합니다.",
        ),
        _text(
            1,
            "청약Home앱 설치 바로가기\n※ 최초 입주자모집공고문(2026.10.21.)의 내용 중 102타입의 "
            "건축비 일부 오기가 있어 아래와 같이 정정공고 합니다.\n"
            "◎ 기존 (최초 입주자모집공고 7페이지)",
        ),
        _table(1, ("층", "대지비", "건축비"), ("102",), (("2층", "209,916,000", "350,098,000"),)),
        _text(1, "◎ 변경 (정정 입주자모집공고 8페이지)"),
        _table(1, ("층", "대지비", "건축비"), ("102",), (("2층", "209,916,000", "350,076,364"),)),
        _text(2, "화성 OO"),
        _text(2, "※ 단지 주요정보"),
        _schedule(2),
    ]


@pytest.mark.parametrize("is_correction", [False, True])
def test_502_weak_landmark_on_first_line_does_not_end_the_box(is_correction: bool) -> None:
    """예전에는 블록 첫 줄의 '청약Home앱 설치'를 박스 끝으로 보아 박스 내용이 하나도 표시되지
    않았고(인용 불가 블록 0개) 표시 검사도 통과했다. 안내 문장이 있으므로 원공고 경로로도 같다."""
    box, citable, hidden = _citable_and_hidden(box_502(), is_correction=is_correction)
    assert box.note is not None and box.problem is None
    assert box.note.correction_date is not None
    assert not any("350,098,000" in text for text in citable)
    assert any("350,098,000" in text for text in hidden)
    assert any("단지 주요정보" in text for text in citable)
    sections = dict(zip((b.text for b in box.blocks), box.sections, strict=True))
    # 두 번째 안내 문장 블록은 안내 문구 (끝의 '◎ 기존 (…)' 머리 줄은 뒤 표가 인용 불가라 괜찮다)
    assert sections[box_502()[1].text] == SECTION_NOTICE
    assert sections["※ 단지 주요정보"] is None


# --- 표지 모양별 (안내 문장 '아래와 같이 정정'이 없는 박스 포함) ------------------------------

STYLES = {
    # [변경 전]/[변경 후], 안내 문장 '아래와 같이 변경 및 정정함' (2022000908)
    "bracket_before_after": (
        [
            "■ 2022년 12월 29일 모집공고 내용 중 표기 오류가 있어 아래와 같이 변경 및 정정함.",
            "■ (9 page)\n[변경 전]\n-안양시 도시정비과 - 20698호로 승인\n[변경 후]\n"
            "-안양시 도시정비과 - 2051호로 승인",
        ],
        "20698호",
    ),
    # '■ 기존 : …' / '■ 정정 : …' (2022000029)
    "lead_colon": (
        [
            "■ 정정내용 : 공급 위치 주소 표기 수정-\n■ 기존 : 경기도 오산시 서동 39-1번지 일원\n"
            "■ 정정 : 경기도 오산시 서동 7-5번지 일원"
        ],
        "39-1번지",
    ),
    # 【당초】/【정정】, 글자 띄운 '정 정 합 니 다' (2022000163)
    "lenticular_brackets": (
        [
            "정 정 합 니 다",
            "【당초】\n51 54,900,000 21,660,000",
            "【정정】\n51 54,990,000 39,990,000",
        ],
        "21,660,000",
    ),
    # 줄 머리 '(정정전) …' / '(정정후) …' (2022000837)
    "paren_lead": (
        [
            "■ 자격검증 서류제출일 변경\n(정정전) 2022.12.08.(목)~2022.12.15.(목)\n"
            "(정정후) 2022.12.08.(목)~2022.12.13.(화)"
        ],
        "12.15.(목)",
    ),
    # '<정정전>' / '<정정후>' (2025000506)
    "angle_brackets": (
        [
            "(정정내용) 입주자모집공고일 변경\n<정정전>\n입주자모집공고일 2025.10.21.",
            "<정정후>\n2025.10.28.",
        ],
        "2025.10.21.",
    ),
    # '▶ 기존' / '▶ 변경' (2022000389)
    "arrow_bullets": (
        ["▶ 기존\n유상옵션 패키지 1,2,3", "▶ 변경\n유상옵션(개별항목)"],
        "패키지 1,2,3",
    ),
    # 글자 띄운 열 제목 '기 존 변 경' (2022000852)
    "spaced_columns": (
        [
            "■ 모집공고 정정내역\n(6페이지)\n기 존 변 경\n"
            "상기 공급금액은 발코니 확장비용 포함 금액임. 문구 삭제"
        ],
        "발코니 확장비용 포함",
    ),
    # '정정 공고 전 (56P) 정정 공고 후 (57P)', '…일자로 정정공고 합니다' (2026000576)
    "notice_before_after_columns": (
        [
            "※ 2026.11.12.(목) 공고한 『OO』 입주자모집공고를 "
            "2026.11.20.(금)일자로 정정공고 합니다.",
            "정정 공고 전 (56P) 정정 공고 후 (57P)\n• 미확인에 대한 모든 책임은 수분양자에게 "
            "• 입주민은 이의를 제기할 수 없습니다",
        ],
        "미확인에 대한",
    ),
    # 한 줄 '(기존) A → (변경) B' (2022000226)
    "inline_arrow": (
        [
            "※ (정정사항) 4페이지 공급세대 및 분양가격 "
            "(기존)59C 113동 902호 → (변경)59C 112동 1406호"
        ],
        "113동 902호",
    ),
    # 'A에서 B로 정정함' 한 문장 (2022000341)
    "from_to_sentence": (
        ["※ 본 사업지 모집공고 분양승인일 오기로 2022.05.26.에서 2022.05.27.로 정정함"],
        "05.26.",
    ),
    # 표 캡션 끝 '… / 정정 전' (2023000088)
    "trailing_caption": (
        [
            "※ 2023년 3월 30일 공고 내용 중 유상옵션 품목의 일부 변경이 있어 "
            "아래와 같이 정정합니다.",
            "(1) 개별 추가선택사항 옵션품목 / 정정 전\n현관 중문 1,950,000",
            "(1) 개별 추가선택사항 옵션품목 / 정정 후\n현관 중문 2,050,000",
        ],
        "1,950,000",
    ),
    # 한 줄 안내 '정정공고 - A / B 변경 -' (2021000906)
    "one_line_notice": (["OO 정정공고 - 63J 타입 101동4호 / 63J 타입 102동4호 변경 -"], "101동4호"),
    # '- 변경 전)' / '- 변경 후)' (2024000540)
    "dash_close_paren": (
        ["변경내용 : 59B타입 1세대 삭제\n변경 전)\n601동 0303호 930,000,000\n변경 후)\n삭제"],
        "930,000,000",
    ),
}


@pytest.mark.parametrize("style", sorted(STYLES))
def test_marker_style_hides_before_text(style: str) -> None:
    texts, old = STYLES[style]
    blocks = [_text(1, TITLE), *(_text(1, t) for t in texts), _text(1, BODY), _schedule(1)]
    box, citable, hidden = _citable_and_hidden(blocks)
    assert box.note is not None and box.problem is None
    assert not any(old in text for text in citable)
    assert any(old in text for text in hidden)
    assert any("단지 주요정보" in text for text in citable)


def test_before_after_columns_table_without_statement() -> None:
    """'구분 | 기존 | 정정' 열 표 하나뿐인 박스 (머리 문구 '■ 정정내용')."""
    blocks = [
        _text(1, TITLE),
        _text(1, "■ 정정내용"),
        _table(1, ("기존", "정정"), ("공급위치",), (("서동 39-1번지", "서동 7-5번지"),)),
        _text(1, BODY),
    ]
    box, citable, hidden = _citable_and_hidden(blocks)
    assert box.note is not None and box.note.reason == "■ 정정내용"
    assert not any("39-1번지" in text for text in citable)
    assert any("39-1번지" in text for text in hidden)


def test_original_notice_is_not_given_a_box_from_markers_alone() -> None:
    """원공고(is_correction=False)는 안내 문장으로만 박스를 찾는다: 본문의 '기존 :' 같은 줄로
    박스를 지어내지 않는다."""
    blocks = [
        _text(1, "OO 입주자모집공고"),
        _text(1, "■ 기존 : 주택 소유 여부 판단 기준"),
        _text(1, BODY),
    ]
    box = analyze_correction_box(blocks)
    assert box.note is None
    assert box.sections == (None, None, None)


def test_body_words_are_not_markers() -> None:
    """한글에 붙은 낱말('기존주택', '변경될')·줄바꿈된 문장 끝 '기존'은 표지가 아니다."""
    blocks = [
        _text(1, "※ 2026.01.30. 공고한 OO 입주자모집공고를 아래와 같이 정정합니다."),
        _text(1, BODY),
        _text(2, "■ 재당첨 제한을 적용받게 되며 기존\n주택 당첨으로 인해 제한 기간 내에 있는 자"),
        _text(2, "■ 기존주택 처분 조건, 일정은 변경될 수 있습니다."),
    ]
    box, citable, _ = _citable_and_hidden(blocks)
    assert box.problem is None
    assert box.sections == (SECTION_NOTICE, None, None, None)
    assert any("기존주택" in text for text in citable)


def test_weak_landmark_before_the_box_is_not_its_end() -> None:
    """'…숙지한 후 청약' 줄이 박스 앞에 있는 모양 (2022000862): 박스는 그 뒤 표지부터다."""
    blocks = [
        _text(
            1,
            "※ 본 아파트 입주자모집공고의 내용을 숙지한 후 청약 및 계약에 응하시기 바랍니다.\n"
            "■ 모집공고 정정내역\n[8페이지]\n변경전 변경후\n특별공급 152세대 특별공급 180세대",
        ),
        _text(1, "■ 코로나19 확산 상황에 따라 공급계약 일정은 변경될 수 있습니다."),
    ]
    box, citable, hidden = _citable_and_hidden(blocks)
    assert box.problem is None
    assert not any("152세대" in text for text in citable)
    assert any("152세대" in text for text in hidden)
    assert any("코로나19" in text for text in citable)


def test_box_continuing_on_page_three_is_hidden_there_too() -> None:
    """박스가 3쪽까지 이어지는 정정공고 (2024000089 '(수정 전)' 표가 3쪽)."""
    blocks = [
        _text(1, "※ 2024.02.29. 공고한 OO 입주자모집공고를 아래와 같이 정정합니다."),
        _text(2, "■ 40p 개별 플러스옵션 공급대금 (수정 전)"),
        _text(3, "현관 중문 3연동 자동식 1,700,000"),
        _text(3, "■ 43p 개별 플러스옵션 공급대금 (수정 후)\n현관 중문 3연동 자동식 1,750,000"),
        _text(3, BODY),
        _text(4, "Ⅰ. 공급내역"),
    ]
    box, citable, hidden = _citable_and_hidden(blocks)
    assert box.problem is None
    assert not any("1,700,000" in text for text in citable)
    assert any("1,700,000" in text for text in hidden)
    assert any("단지 주요정보" in text for text in citable)
    assert any("공급내역" in text for text in citable)


def test_notice_only_box_is_published_without_noncitable_chunks() -> None:
    """표지 없는 박스(안내 문장 뒤 바로 본문: 바뀐 문구는 본문에만)는 알림뿐인 박스로 게시한다."""
    blocks = [
        _text(1, "※ 2026.11.12.(목) 공고한 OO 입주자모집공고를 아래와 같이 정정공고 합니다."),
        _text(1, BODY),
        _schedule(1),
    ]
    box, citable, hidden = _citable_and_hidden(blocks)
    assert box.note is not None and box.problem is None
    assert box.sections == (SECTION_NOTICE, None, None)
    assert hidden == []
    assert any("정정공고 합니다" in text for text in citable)


def test_statement_with_old_value_is_not_citable() -> None:
    """안내 문장에 옛 값이 든 경우('A에서 B로 정정')는 안내 문구라도 인용하지 않는다."""
    blocks = [
        _text(1, "※ 분양승인일을 2022.05.26.에서 2022.05.27.로 아래와 같이 정정합니다."),
        _text(1, BODY),
    ]
    box = analyze_correction_box(blocks)
    assert box.sections == (SECTION_MIXED, None)


# --- 격리 (fail-closed) ------------------------------------------------------------------


def test_before_marker_left_outside_the_box_is_quarantined() -> None:
    """박스 범위를 잘못 읽어 변경 전 표지 줄이 박스 밖(인용 가능)에 남으면 게시하지 않는다."""
    blocks = [
        _text(1, "※ 2026.01.30. 공고한 OO 입주자모집공고를 아래와 같이 정정합니다."),
        _text(1, "[변경 후]\n새 문구"),
        _text(1, BODY),
        _schedule(1),
        _text(2, "[변경 전]\n옛 문구"),
    ]
    box = analyze_correction_box(blocks, is_correction=True)
    assert box.problem is not None and box.problem[0] == PROBLEM_BEFORE_CITABLE
    with pytest.raises(CorrectionMarkingError, match=PROBLEM_BEFORE_CITABLE) as caught:
        mark_correction_chunks(chunk_blocks(DOC, box.blocks).chunks, box)
    assert caught.value.code == PROBLEM_BEFORE_CITABLE


def test_box_with_before_text_but_nothing_noncitable_is_quarantined() -> None:
    """변경 전 문구 표지가 박스 블록에 있는데 인용 불가 블록이 없는 박스(직접 만든 결과 포함)는
    표시 단계에서도 다시 검사해 멈춘다."""
    block = _text(1, "※ 아래와 같이 정정합니다.\n■ 기존 : 경기도 오산시 서동 39-1번지")
    box = CorrectionBox((block,), (SECTION_NOTICE,), CorrectionNote(None, "사유", ()))
    with pytest.raises(CorrectionMarkingError) as caught:
        mark_correction_chunks(chunk_blocks(DOC, box.blocks).chunks, box)
    assert caught.value.code == PROBLEM_NO_NONCITABLE
    assert f"[{PROBLEM_NO_NONCITABLE}]" in str(caught.value)
