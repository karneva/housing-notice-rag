"""전국 청약홈 공고 PDF로 parse_pdf 3차 리뷰 수정을 확인한다.

data/raw/applyhome-national/pdf/ 아래 PDF는 git에 넣지 않는 로컬 데이터다. 파일이 없으면 건너뛴다.
필요한 쪽만 읽으므로(parse_pdf(pages=...)) 기대 item_no는 '그 쪽들만 읽었을 때'의 값이다.

- 2024000171 48~52쪽: '13 기타 유의사항' > ■ 주택도시보증공사의 보증약관(■9) > ① 긴 문장
  ('… 이행하지 않습니다.') > '1.'~'17.' > ② … HUG 보증 조항. ①을 본문으로 내리면 ②가
  '17.'의 본문이 되었다.
- 2026000169: 장 제목 상자가 한 행짜리 표 ['4', '특별공급', '']로 잡히는 문서 (9쪽 '4', 19쪽 '5').
  11쪽의 '1 | 기관추천 특별공급 (…)'은 본문 크기 소상자라 장이 아니다.
- 2025000628 1~2쪽: 정정 상자의 끝 '※ | 단지 주요정보 | (분양문의) …'가 칸으로 나뉜 표.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from housing_rag.domain import BlockKind
from housing_rag.ingest.parse_pdf import parse_pdf

PDF_DIR = Path(__file__).resolve().parents[2] / "data" / "raw" / "applyhome-national" / "pdf"

D171 = "applyhome-2024000171-1248094-5"
D169 = "applyhome-2026000169-1807097-4"
D628 = "applyhome-2025000628-1666072-3"


def _parse(document_id: str, pages: list[int]):
    path = PDF_DIR / f"{document_id}.pdf"
    if not path.exists():
        pytest.skip(f"로컬 데이터 없음: {document_id}.pdf")
    outcome = parse_pdf(path, document_id, pages=pages)
    assert outcome.ok, outcome.error
    return outcome.blocks


def test_guarantee_clause_two_is_not_body_of_item_seventeen():
    blocks = _parse(D171, [48, 49, 50, 51, 52])
    by_item = {b.item_no: b for b in blocks if b.page == 51}
    assert "13-■9-①" in by_item and "13-■9-①-17" in by_item
    second = by_item["13-■9-②"]
    assert second.text.startswith("② 공사가 제6조에 따라 분양이행으로")
    seventeen = by_item["13-■9-①-17"]
    assert "②" not in seventeen.text
    # ① 문장은 본문에 전체가, heading에는 짧은 제목 글만
    first = by_item["13-■9-①"]
    assert first.text.endswith("보증채무를 이행하지 않습니다.")
    assert seventeen.heading.split(" > ")[-2].endswith("…")


def test_one_row_chapter_title_boxes_open_chapters():
    blocks = _parse(D169, [9, 11, 19])
    roots = {(b.page, b.item_no.split("-")[0]) for b in blocks}
    assert (9, "4") in roots and (19, "5") in roots
    # 본문 크기 소상자 '1 | 기관추천 특별공급'은 장이 아니다 (4장 안에 남는다)
    assert {r for p, r in roots if p == 11} == {"4"}


def test_correction_box_ends_at_split_cell_complex_info_box():
    blocks = _parse(D628, [1, 2, 3])
    assert any("[변경후]" in b.heading for b in blocks if b.page == 1)
    page2 = [b for b in blocks if b.page == 2]
    assert page2[0].kind is BlockKind.TEXT and page2[0].text.startswith("※ | 단지 주요정보")
    assert all("[변경후]" not in b.heading for b in page2)
    assert any(b.item_no.startswith("1-■") for b in page2)
