"""금본(gold) 질문 데이터셋: 형식, 읽기, 해시, PDF 대조 검증.

한 줄 = 질문 하나 (JSONL)

    {
      "id": "q001",
      "question": "...",                     # 실제 청약자가 쓸 법한 한국어 질문
      "category": "schedule",                # CATEGORIES 중 하나
      "notice_ids": ["2026000570"] | null,   # 질문이 단지를 특정하면 검색 범위, 아니면 null
      "gold": [{"document_id", "page", "quote", "group"?}],
      "forbidden": [{"document_id", "page", "quote"}],
      "notes": "..."
    }

- 금본은 item_no가 아니라 (document_id, page, quote)로 고정한다. 파서가 바뀌면 item_no는
  달라지지만 원문 쪽 번호와 문구는 그대로이기 때문이다. page는 PDF의 1부터 세는 쪽 번호
  (인쇄된 쪽 번호가 아님).
- quote는 pdfplumber page.extract_text()로 뽑은 그 쪽 텍스트에서 그대로 옮긴 120자 이하
  문구다. 공백만 무시하고(text.compact) 그 쪽 텍스트에 들어 있어야 한다 → validate_dataset.
- group: 같은 group의 금본은 서로 대체 가능한 근거다(하나만 찾아도 그 group을 찾은 것).
  생략하면 document_id가 group이다. 그래서 여러 공고에 걸친 질문(cross_notice)은 공고마다
  하나씩 찾아야 하고, 한 공고 안에서 같은 값을 다른 쪽에서도 말하면 어느 쪽이든 된다.
- forbidden: 인용하면 안 되는 문구 (예: 정정 안내 박스의 변경전 표). 같은 방식으로 검증한다.
- unanswerable 질문은 gold가 비어 있다.

검증 CLI
    python -m housing_rag.eval.dataset --dataset eval/datasets/notice_qa_v1.jsonl \
        --manifest data/raw/applyhome/manifest.jsonl
PDF가 없으면 그 문서의 금본은 검사하지 못했다고 보고한다(실패로 치지 않음, --strict면 실패).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from housing_rag.eval.text import compact

CATEGORIES = (
    "eligibility_rule",
    "schedule",
    "supply_count",
    "price",
    "special_supply",
    "restriction",
    "correction",
    "cross_notice",
    "unanswerable",
    "out_of_scope_judgement",
)
UNANSWERABLE = "unanswerable"
MAX_QUOTE_CHARS = 120


@dataclass(frozen=True)
class Span:
    """원문 근거 한 곳: 문서·쪽·문구."""

    document_id: str
    page: int
    quote: str
    group: str = ""  # 비면 document_id

    @property
    def group_key(self) -> str:
        return self.group or self.document_id

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> Span:
        return cls(
            document_id=str(data["document_id"]),
            page=int(data["page"]),
            quote=str(data["quote"]),
            group=str(data.get("group") or ""),
        )

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "document_id": self.document_id,
            "page": self.page,
            "quote": self.quote,
        }
        if self.group:
            out["group"] = self.group
        return out


@dataclass(frozen=True)
class EvalItem:
    id: str
    question: str
    category: str
    notice_ids: tuple[str, ...] | None
    gold: tuple[Span, ...]
    forbidden: tuple[Span, ...] = ()
    notes: str = ""

    @property
    def answerable(self) -> bool:
        return bool(self.gold)

    @property
    def groups(self) -> tuple[str, ...]:
        """금본 group 목록 (처음 나온 순서)."""
        return tuple(dict.fromkeys(s.group_key for s in self.gold))

    @property
    def gold_document_ids(self) -> frozenset[str]:
        return frozenset(s.document_id for s in self.gold)

    @classmethod
    def from_json(cls, data: Mapping[str, Any]) -> EvalItem:
        notice_ids = data.get("notice_ids")
        return cls(
            id=str(data["id"]),
            question=str(data["question"]),
            category=str(data["category"]),
            notice_ids=None if notice_ids is None else tuple(str(n) for n in notice_ids),
            gold=tuple(Span.from_json(s) for s in data.get("gold") or ()),
            forbidden=tuple(Span.from_json(s) for s in data.get("forbidden") or ()),
            notes=str(data.get("notes") or ""),
        )


@dataclass
class DatasetProblems:
    """형식 오류(errors)와 PDF 대조 결과."""

    errors: list[str] = field(default_factory=list)
    unchecked: list[str] = field(default_factory=list)  # PDF가 없어 대조하지 못한 문서
    checked_spans: int = 0

    @property
    def ok(self) -> bool:
        return not self.errors


def load_dataset(path: str | Path) -> list[EvalItem]:
    items = []
    with open(path, encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                items.append(EvalItem.from_json(json.loads(line)))
            except (KeyError, ValueError, TypeError) as exc:
                raise ValueError(f"{path}:{line_no}: {exc}") from exc
    return items


def dataset_hash(path: str | Path) -> str:
    """파일 바이트의 sha256 (결과 파일에 기록해 어느 판으로 쟀는지 남긴다)."""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def check_format(items: Sequence[EvalItem]) -> list[str]:
    """PDF 없이 할 수 있는 형식 검사."""
    errors: list[str] = []
    seen: set[str] = set()
    for item in items:
        where = f"{item.id}"
        if item.id in seen:
            errors.append(f"{where}: id 중복")
        seen.add(item.id)
        if item.category not in CATEGORIES:
            errors.append(f"{where}: 모르는 category {item.category!r}")
        if not item.question.strip():
            errors.append(f"{where}: 질문이 비었다")
        if item.category == UNANSWERABLE and item.gold:
            errors.append(f"{where}: unanswerable인데 gold가 있다")
        if item.category != UNANSWERABLE and not item.gold:
            errors.append(f"{where}: gold가 비었다")
        if item.notice_ids is not None and not item.notice_ids:
            errors.append(f"{where}: notice_ids는 null이거나 하나 이상")
        for kind, spans in (("gold", item.gold), ("forbidden", item.forbidden)):
            for span in spans:
                if not span.quote.strip():
                    errors.append(f"{where}: {kind} quote가 비었다")
                if len(span.quote) > MAX_QUOTE_CHARS:
                    errors.append(f"{where}: {kind} quote {len(span.quote)}자 > {MAX_QUOTE_CHARS}")
                if span.page < 1:
                    errors.append(f"{where}: {kind} page < 1")
                if item.notice_ids is not None and not any(
                    _notice_of(span.document_id) == n for n in item.notice_ids
                ):
                    errors.append(f"{where}: {kind} {span.document_id}가 notice_ids 밖")
    return errors


def _notice_of(document_id: str) -> str:
    """'applyhome-<notice_id>-<seq>-<sn>' 형식에서 notice_id. 형식이 다르면 그대로."""
    parts = document_id.split("-")
    return parts[1] if len(parts) >= 2 and parts[0] == "applyhome" else document_id


def read_manifest(path: str | Path) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def extract_page_texts(pdf_path: str | Path) -> list[str]:
    """pdfplumber page.extract_text() (금본 문구를 옮겨 온 그 방식)."""
    import pdfplumber

    with pdfplumber.open(pdf_path) as pdf:
        return [page.extract_text() or "" for page in pdf.pages]


def validate_dataset(
    items: Sequence[EvalItem],
    pdf_paths: Mapping[str, str | Path],
    *,
    page_texts: Mapping[str, Sequence[str]] | None = None,
) -> DatasetProblems:
    """형식 검사 + 금본/금지 문구가 그 쪽 텍스트에 공백 무시로 들어 있는지 검사.

    pdf_paths: document_id -> PDF 경로. page_texts를 주면 PDF를 열지 않는다(테스트용).
    """
    problems = DatasetProblems(errors=check_format(items))
    cache: dict[str, list[str] | None] = {k: list(v) for k, v in (page_texts or {}).items()}

    def pages_of(document_id: str) -> list[str] | None:
        if document_id not in cache:
            path = pdf_paths.get(document_id)
            cache[document_id] = (
                extract_page_texts(path) if path is not None and Path(path).exists() else None
            )
        return cache[document_id]

    for item in items:
        for kind, spans in (("gold", item.gold), ("forbidden", item.forbidden)):
            for span in spans:
                pages = pages_of(span.document_id)
                if pages is None:
                    if span.document_id not in problems.unchecked:
                        problems.unchecked.append(span.document_id)
                    continue
                problems.checked_spans += 1
                if span.page > len(pages):
                    problems.errors.append(
                        f"{item.id}: {kind} {span.document_id} p{span.page} > {len(pages)}쪽"
                    )
                    continue
                if compact(span.quote) not in compact(pages[span.page - 1]):
                    problems.errors.append(
                        f"{item.id}: {kind} 문구가 {span.document_id} p{span.page}에 없다: "
                        f"{span.quote[:40]!r}"
                    )
    return problems


def pdf_paths_from_manifest(
    manifest: Iterable[Mapping[str, Any]], root: str | Path = "."
) -> dict[str, Path]:
    return {str(m["document_id"]): Path(root) / str(m["path"]) for m in manifest}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="금본 데이터셋을 PDF 원문과 대조한다.")
    parser.add_argument("--dataset", default="eval/datasets/notice_qa_v1.jsonl")
    parser.add_argument("--manifest", default="data/raw/applyhome/manifest.jsonl")
    parser.add_argument("--root", default=".", help="manifest의 path 기준 디렉터리")
    parser.add_argument("--strict", action="store_true", help="PDF가 없으면 실패로 본다")
    args = parser.parse_args(argv)

    items = load_dataset(args.dataset)
    manifest = read_manifest(args.manifest) if Path(args.manifest).exists() else []
    problems = validate_dataset(items, pdf_paths_from_manifest(manifest, args.root))
    for error in problems.errors:
        print(f"ERROR {error}")
    if problems.unchecked:
        print(f"UNCHECKED (PDF 없음): {', '.join(problems.unchecked)}")
    print(
        f"items={len(items)} spans_checked={problems.checked_spans} "
        f"errors={len(problems.errors)} unchecked_documents={len(problems.unchecked)}"
    )
    if problems.errors or (args.strict and problems.unchecked):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
