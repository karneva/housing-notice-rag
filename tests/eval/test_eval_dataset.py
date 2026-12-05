"""금본 데이터셋 형식과 PDF 대조 검사."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from housing_rag.eval.dataset import (
    CATEGORIES,
    MAX_QUOTE_CHARS,
    EvalItem,
    Span,
    check_format,
    load_dataset,
    pdf_paths_from_manifest,
    read_manifest,
    validate_dataset,
)

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "eval" / "datasets" / "notice_qa_v1.jsonl"
MANIFEST = ROOT / "data" / "raw" / "applyhome" / "manifest.jsonl"
DOC = "applyhome-2026000570-2026046-6"


def item(**kw) -> EvalItem:
    base = dict(
        id="q1",
        question="질문",
        category="price",
        notice_ids=("2026000570",),
        gold=(Span(DOC, 2, "분양가 674,800,000"),),
    )
    return EvalItem(**(base | kw))


def test_well_formed_item_has_no_errors() -> None:
    assert check_format([item()]) == []


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"category": "nope"}, "모르는 category"),
        ({"question": " "}, "질문이 비었다"),
        ({"category": "unanswerable"}, "unanswerable인데 gold"),
        ({"gold": ()}, "gold가 비었다"),
        ({"notice_ids": ()}, "notice_ids"),
        ({"gold": (Span(DOC, 0, "x"),)}, "page < 1"),
        ({"gold": (Span(DOC, 1, "가" * (MAX_QUOTE_CHARS + 1)),)}, "자 >"),
        ({"gold": (Span("applyhome-2099000001-1-1", 1, "x"),)}, "notice_ids 밖"),
        ({"forbidden": (Span(DOC, 1, ""),)}, "forbidden quote가 비었다"),
    ],
)
def test_format_errors(kw: dict, message: str) -> None:
    errors = check_format([item(**kw)])
    assert any(message in e for e in errors), errors


def test_duplicate_ids_are_reported() -> None:
    assert any("id 중복" in e for e in check_format([item(), item()]))


def test_validate_against_page_texts_ignores_whitespace_only() -> None:
    pages = {DOC: ["1쪽", "공급금액 표\n분양가 674,800,\n000 원"]}
    ok = validate_dataset([item()], {}, page_texts=pages)
    assert ok.ok and ok.checked_spans == 1 and ok.unchecked == []

    wrong = item(gold=(Span(DOC, 2, "분양가 674,800,001"),))
    problems = validate_dataset([wrong], {}, page_texts=pages)
    assert any("문구가" in e for e in problems.errors)

    past_end = item(gold=(Span(DOC, 3, "분양가"),))
    problems = validate_dataset([past_end], {}, page_texts=pages)
    assert any("p3 > 2쪽" in e for e in problems.errors)


def test_missing_pdf_is_unchecked_not_error(tmp_path: Path) -> None:
    problems = validate_dataset([item()], {DOC: tmp_path / "missing.pdf"})
    assert problems.ok
    assert problems.unchecked == [DOC]
    assert problems.checked_spans == 0


def test_load_dataset_reports_line_number(tmp_path: Path) -> None:
    path = tmp_path / "d.jsonl"
    good = {"id": "a", "question": "q", "category": "price", "notice_ids": None, "gold": []}
    path.write_text(json.dumps(good) + "\n\n" + json.dumps({"id": "b"}) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"d\.jsonl:3"):
        load_dataset(path)


def test_shipped_dataset_format_and_coverage() -> None:
    items = load_dataset(DATASET)
    assert check_format(items) == []
    assert 60 <= len(items) <= 80
    counts = Counter(i.category for i in items)
    assert set(counts) == set(CATEGORIES)
    assert all(n >= 5 for n in counts.values()), counts
    assert counts["unanswerable"] == sum(1 for i in items if not i.answerable)
    assert sum(1 for i in items if i.forbidden) >= 3


@pytest.mark.slow  # pdfplumber로 PDF 15개를 읽어 약 3분. 실행: pytest -m slow tests/eval
@pytest.mark.skipif(not MANIFEST.exists(), reason="원본 PDF(data/raw/applyhome)가 없다")
def test_shipped_dataset_quotes_are_verbatim_in_pdfs() -> None:
    """금본·금지 문구가 그 쪽 pdfplumber 텍스트에 공백 무시로 그대로 있다.

    같은 검사를 CLI로: python -m housing_rag.eval.dataset --strict
    """
    pytest.importorskip("pdfplumber")
    paths = pdf_paths_from_manifest(read_manifest(MANIFEST), ROOT)
    if not any(p.exists() for p in paths.values()):
        pytest.skip("manifest의 PDF가 없다")
    problems = validate_dataset(load_dataset(DATASET), paths)
    assert problems.errors == []
    assert problems.checked_spans >= 90
