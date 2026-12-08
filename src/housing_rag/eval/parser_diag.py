"""파서 교체 실험의 점검 도구: 쪽 번호 유지, 정정 박스 구역, 표 칸 대조, 떨어진 질문의 원인.

모두 캐시만으로 돈다(오프라인). upstage 파서는 응답 캐시(data/cache/upstage_parse)와 블록 캐시
(eval/.cache/blocks)만 읽고 API를 부르지 않는다. 채점 규칙(matcher)·데이터셋은 건드리지 않고
읽기만 한다. 출력에는 질문 원문을 넣지 않는다(질문 id만).

공통 옵션(--manifest, --cache-dir, --parsers, --document, --out 등)은 하위 명령 앞에 쓴다.

    python -m housing_rag.eval.parser_diag [--out pages.json] pages
        파서별·문서별: 청크 수, 쪽 번호가 있는 청크 비율, 쪽 범위 길이 분포(1쪽, 2쪽, …),
        청크가 하나도 덮지 않는 쪽 수.
    python -m housing_rag.eval.parser_diag box
        파서별·문서별: 정정 안내 박스 구역(correction_notice/before/after/mixed) 청크 수.
        변경전·섞임 구역이 사라지면 그 문구가 검색에 들어가 forbidden@10이 뜻을 잃는다.
    python -m housing_rag.eval.parser_diag --document <id> table --page 12 [--index 0,1] [--tsv]
        그 쪽을 덮는 표 블록을 파서마다 격자(마크다운 또는 TSV)로 내고, 행 제목·열 제목이 같은
        칸끼리 나란히 놓은 대조표를 붙인다. 사람이 원문 PDF와 맞춰 볼 때 쓴다. --index는 그 쪽
        표 가운데 몇 번째인지(0부터)이고, 파서마다 다르면 --parsers 순서대로 쉼표로 준다.
    python -m housing_rag.eval.parser_diag [--out d.json] drops --baseline a.json --candidate b.json
        기준 실행보다 나빠진 질문(금본 group의 첫 순위가 밀리거나 사라짐, 닿을 수 있는 group이
        줆)을 원인별로 센다. 금본 문구는 pdfplumber extract_text()에서 옮긴 것이라, 다른 파서가
        표를 다른 모양으로 내면 내용이 맞아도 겹침 0.7에 못 미칠 수 있다. 그런 손실이 '검색이
        나빠졌다'에 섞이지 않게 따로 센다.

떨어진 금본 group의 원인 (classify_group, 위에서부터 먼저 맞는 것)
    ranking   후보 색인에 금본과 맞는 인용 가능한 청크가 있다(닿을 수 있다). 순위만 밀렸다.
    page      문구는 겹침 0.7 이상으로 있는데 청크의 쪽 범위가 금본 쪽을 덮지 않는다. 또는 금본
              쪽에는 낱말이 없고 앞뒤 PAGE_WINDOW(2)쪽에 있다. 쪽 번호가 어긋났다.
    notation  금본 쪽을 덮는 블록 글에 금본 낱말의 PRESENT_SHARE(0.9, 글자 수 기준) 이상이
              순서와 무관하게 들어 있는데 어느 청크도 겹침 0.7이 안 된다. 표 직렬화·줄 순서·
              청크 경계 같은 표기 차이다.
    missing   금본 쪽 근처 어디에도 낱말이 그만큼 없다. 파싱에서 글이 빠졌거나 깨졌다.
    (nonciteable: 맞는 청크가 있지만 정정 박스의 인용 불가 구역이다. 박스 표시가 달라졌다는 뜻.)

실행 위치가 저장소 밖(작업 트리)이면 --manifest, --pdf-root, --cache-dir, --upstage-cache-dir에
원본·캐시가 있는 경로를 준다.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from housing_rag.domain import BlockKind, Chunk, ParsedBlock, TableData
from housing_rag.eval import corpus as corpus_mod
from housing_rag.eval.dataset import EvalItem, Span, load_dataset
from housing_rag.eval.matcher import GOLD_THRESHOLD, is_forbidden, span_matches
from housing_rag.eval.metrics import ItemOutcome
from housing_rag.eval.retrievers import NON_CITABLE_SECTIONS, SECTION_KEY, to_retrieved
from housing_rag.eval.text import compact, coverage, normalize
from housing_rag.ingest.pdf_parsers import PARSER_KINDS, build_pdf_parser

PRESENT_SHARE = 0.9  # 금본 낱말(글자 수 기준)의 이만큼이 쪽 글에 있으면 '문구는 있다'
PAGE_WINDOW = 2  # 쪽 번호 어긋남을 찾을 때 볼 앞뒤 쪽 수
CAUSES = ("ranking", "page", "notation", "missing", "nonciteable")


# ---------------------------------------------------------------------------
# 쪽 번호 유지
# ---------------------------------------------------------------------------


def page_stats(chunks: Sequence[Chunk], page_count: int | None = None) -> dict[str, Any]:
    """청크의 쪽 번호 현황. page_count를 주면 어느 청크도 덮지 않는 쪽 수도 센다."""
    spans: Counter[int] = Counter()
    covered: set[int] = set()
    with_page = 0
    for chunk in chunks:
        if chunk.page >= 1:
            with_page += 1
            last = max(chunk.page, chunk.end_page or chunk.page)
            spans[last - chunk.page + 1] += 1
            covered.update(range(chunk.page, last + 1))
    total = len(chunks)
    out: dict[str, Any] = {
        "chunks": total,
        "with_page": with_page,
        "with_page_share": round(with_page / total, 4) if total else None,
        "multi_page_chunks": sum(n for span, n in spans.items() if span > 1),
        "page_span_histogram": {str(k): spans[k] for k in sorted(spans)},
        "max_page_span": max(spans, default=0),
        "pages_covered": len(covered),
    }
    if page_count is not None:
        out["page_count"] = page_count
        out["pages_without_chunks"] = sorted(set(range(1, page_count + 1)) - covered)
    return out


def section_counts(chunks: Sequence[Chunk]) -> dict[str, int]:
    """정정 안내 박스 구역별 청크 수 (박스 밖은 'body')."""
    counts = Counter(c.metadata.get(SECTION_KEY, "") or "body" for c in chunks)
    return dict(sorted(counts.items()))


# ---------------------------------------------------------------------------
# 표 칸 대조
# ---------------------------------------------------------------------------


def covers(block: ParsedBlock | Chunk, page: int) -> bool:
    return block.page <= page <= max(block.page, block.end_page or block.page)


def tables_on_page(blocks: Sequence[ParsedBlock], page: int) -> list[ParsedBlock]:
    return [b for b in blocks if b.kind is BlockKind.TABLE and b.table and covers(b, page)]


def table_grid(table: TableData) -> list[list[str]]:
    """표를 격자로: 첫 행은 [모서리 칸, 열 제목…], 나머지는 [행 제목, 값…]."""
    grid = [[table.row_header_label, *table.columns]]
    for label, cells in zip(table.rows, table.cells, strict=True):
        grid.append([label, *cells])
    return grid


def _escape(cell: str, tsv: bool) -> str:
    flat = " ".join(cell.split())
    return flat.replace("\t", " ") if tsv else flat.replace("|", "\\|")


def render_grid(grid: Sequence[Sequence[str]], *, tsv: bool = False) -> str:
    if tsv:
        return "\n".join("\t".join(_escape(c, True) for c in row) for row in grid)
    lines = []
    for i, row in enumerate(grid):
        lines.append("| " + " | ".join(_escape(c, False) for c in row) + " |")
        if i == 0:
            lines.append("|" + "---|" * len(row))
    return "\n".join(lines)


def _keyed_cells(table: TableData) -> dict[tuple[str, int, str], tuple[str, str, str]]:
    """(행 제목, 같은 행 제목 가운데 몇 번째, 열 제목) -> (원래 행 제목, 원래 열 제목, 값).

    키의 제목은 공백·대소문자를 무시한 것(text.compact)이다.
    """
    seen: Counter[str] = Counter()
    out: dict[tuple[str, int, str], tuple[str, str, str]] = {}
    for label, cells in zip(table.rows, table.cells, strict=True):
        row_key = compact(label)
        seen[row_key] += 1
        for column, value in zip(table.columns, cells, strict=False):
            out[(row_key, seen[row_key], compact(column))] = (label, column, value)
    return out


def cell_diff(a: TableData, b: TableData) -> dict[str, Any]:
    """두 표를 행 제목·열 제목으로 맞춰 칸을 대조한다 (값은 공백을 무시하고 비교)."""
    left, right = _keyed_cells(a), _keyed_cells(b)
    rows = []
    same = 0
    for key in dict.fromkeys([*left, *right]):
        row, column, _ = left.get(key) or right[key]
        va = left[key][2] if key in left else None
        vb = right[key][2] if key in right else None
        equal = va is not None and vb is not None and compact(va) == compact(vb)
        same += equal
        rows.append({"row": row, "nth": key[1], "column": column, "a": va, "b": vb, "same": equal})
    return {
        "shape_a": [len(a.rows), len(a.columns)],
        "shape_b": [len(b.rows), len(b.columns)],
        "cells_a": len(left),
        "cells_b": len(right),
        "cells_aligned": sum(1 for r in rows if r["a"] is not None and r["b"] is not None),
        "cells_same": same,
        "rows": rows,
    }


def render_cell_diff(diff: Mapping[str, Any], names: Sequence[str], *, only_different: bool) -> str:
    grid = [["행 제목", "열 제목", names[0], names[1], "같음"]]
    for row in diff["rows"]:
        if only_different and row["same"]:
            continue
        label = row["row"] if row["nth"] == 1 else f"{row['row']} #{row['nth']}"
        grid.append(
            [
                label,
                row["column"],
                "(없음)" if row["a"] is None else row["a"],
                "(없음)" if row["b"] is None else row["b"],
                "O" if row["same"] else "X",
            ]
        )
    return render_grid(grid)


# ---------------------------------------------------------------------------
# 떨어진 질문의 원인
# ---------------------------------------------------------------------------


def token_presence(quote: str, text: str) -> float:
    """quote 낱말 가운데 text에 (공백 무시, 순서 무관하게) 들어 있는 것의 글자 수 비율."""
    tokens = normalize(quote).split()
    haystack = compact(text)
    total = sum(len(t) for t in tokens)
    if not total:
        return 0.0
    return sum(len(t) for t in tokens if compact(t) in haystack) / total


def page_text(blocks: Sequence[ParsedBlock], page: int) -> str:
    """그 쪽을 덮는 블록의 제목·본문(표는 직렬화한 글)."""
    return "\n".join(f"{b.heading}\n{b.text}" for b in blocks if covers(b, page))


@dataclass(frozen=True)
class GroupDiagnosis:
    cause: str
    best_coverage_on_page: float  # 금본 쪽을 덮는 청크 가운데 가장 높은 겹침
    best_coverage_any_page: float
    presence_on_page: float  # token_presence(금본 문구, 금본 쪽 블록 글)
    presence_nearby: float  # 앞뒤 PAGE_WINDOW쪽에서 가장 높은 값

    def as_dict(self) -> dict[str, Any]:
        return {k: (round(v, 3) if isinstance(v, float) else v) for k, v in self.__dict__.items()}


def classify_group(
    item: EvalItem,
    spans: Sequence[Span],
    chunks: Sequence[Chunk],
    blocks: Mapping[str, Sequence[ParsedBlock]],
) -> GroupDiagnosis:
    """금본 group 하나(spans)가 후보 파서의 색인에서 왜 떨어졌는지.

    chunks: 후보 파서로 만든 금본 문서들의 청크 전부(인용 불가 구역 포함),
    blocks: 후보 파서의 문서별 블록.
    """
    on_page = any_page = here = nearby = 0.0
    reachable = hidden = wrong_page = False
    for span in spans:
        for chunk in chunks:
            if chunk.document_id != span.document_id:
                continue
            retrieved = to_retrieved(chunk)
            score = coverage(span.quote, chunk.text)
            any_page = max(any_page, score)
            if not covers(chunk, span.page):
                wrong_page = wrong_page or score >= GOLD_THRESHOLD
                continue
            on_page = max(on_page, score)
            if span_matches(span, retrieved) and not (
                item.forbidden and is_forbidden(item, retrieved)
            ):
                if chunk.metadata.get(SECTION_KEY, "") in NON_CITABLE_SECTIONS:
                    hidden = True
                else:
                    reachable = True
        document = blocks.get(span.document_id, ())
        here = max(here, token_presence(span.quote, page_text(document, span.page)))
        for page in range(max(1, span.page - PAGE_WINDOW), span.page + PAGE_WINDOW + 1):
            if page != span.page:
                nearby = max(nearby, token_presence(span.quote, page_text(document, page)))
    if reachable:
        cause = "ranking"
    elif hidden:
        cause = "nonciteable"
    elif wrong_page:
        # 어림 규칙의 한계: 공고문은 같은 문구가 여러 쪽에 되풀이된다. 다른 쪽 청크가 0.7 이상
        # 겹치면 여기서 'page'가 되므로, 실제로는 금본 쪽의 표기 차이(notation)나 누락(missing)인
        # 질문이 'page'로 잡힐 수 있다. presence_on_page가 낮은 'page'는 사람이 원문을 본다
        cause = "page"
    elif here >= PRESENT_SHARE:
        cause = "notation"
    elif nearby >= PRESENT_SHARE:
        cause = "page"
    else:
        cause = "missing"
    return GroupDiagnosis(cause, on_page, any_page, here, nearby)


def dropped_groups(baseline: ItemOutcome, candidate: ItemOutcome, k: int) -> list[str]:
    """기준 실행에서는 k위 안에 찾았는데 후보에서 순위가 밀렸거나 못 찾은 group."""
    out = []
    for group, rank in baseline.groups_found_at.items():
        if rank > k:
            continue
        new_rank = candidate.groups_found_at.get(group)
        if new_rank is None or new_rank > rank:
            out.append(group)
    return out


def diagnose_drops(
    items: Sequence[EvalItem],
    baseline: Mapping[str, ItemOutcome],
    candidate: Mapping[str, ItemOutcome],
    chunks_by_document: Mapping[str, Sequence[Chunk]],
    blocks: Mapping[str, Sequence[ParsedBlock]],
    k: int = 10,
) -> dict[str, Any]:
    """나빠진 질문을 group 단위로 분류한다. 두 실행 모두 채점된(scored) 질문만 본다."""
    rows: list[dict[str, Any]] = []
    not_comparable: list[dict[str, str]] = []
    for item in items:
        if not item.answerable:
            continue
        base, cand = baseline.get(item.id), candidate.get(item.id)
        if base is None or cand is None or base.status != "scored" or cand.status != "scored":
            status = f"{base.status if base else 'absent'} -> {cand.status if cand else 'absent'}"
            reason = cand.blocked_reason if cand is not None else ""
            not_comparable.append({"id": item.id, "status": status, "reason": reason})
            continue
        groups = dropped_groups(base, cand, k)
        lost_reach = (
            base.groups_reachable is not None
            and cand.groups_reachable is not None
            and cand.groups_reachable < base.groups_reachable
        )
        if not groups and not lost_reach:
            continue
        chunks = [c for d in item.gold_document_ids for c in chunks_by_document.get(d, ())]
        if not groups:  # 기준에서도 k위 안에 못 찾았지만 닿을 수 있던 group이 줄었다
            groups = [g for g in item.groups if g not in cand.groups_found_at]
        for group in groups:
            spans = [s for s in item.gold if s.group_key == group]
            diagnosis = classify_group(item, spans, chunks, blocks)
            if not base.groups_found_at.get(group) and diagnosis.cause == "ranking":
                continue  # 기준에서도 순위 밖이었고 지금도 닿을 수 있다: 떨어진 것이 아니다
            rows.append(
                {
                    "id": item.id,
                    "category": item.category,
                    "group": group,
                    "gold_pages": sorted({s.page for s in spans}),
                    "baseline_rank": base.groups_found_at.get(group),
                    "candidate_rank": cand.groups_found_at.get(group),
                    **diagnosis.as_dict(),
                }
            )
    counts = Counter(r["cause"] for r in rows)
    forbidden_new = sorted(
        item.id
        for item in items
        if item.id in baseline
        and item.id in candidate
        and candidate[item.id].forbidden_ranks
        and not baseline[item.id].forbidden_ranks
    )
    return {
        "k": k,
        "thresholds": {
            "gold_coverage": GOLD_THRESHOLD,
            "present_share": PRESENT_SHARE,
            "page_window": PAGE_WINDOW,
        },
        "dropped_groups": len(rows),
        "dropped_questions": len({r["id"] for r in rows}),
        "by_cause": {cause: counts.get(cause, 0) for cause in CAUSES},
        "forbidden_new": forbidden_new,  # 후보에서만 금지 근거가 상위에 든 질문
        "not_comparable": not_comparable,
        "rows": rows,
    }


def render_drops(report: Mapping[str, Any]) -> str:
    head = [["원인", "group 수"], *[[c, str(n)] for c, n in report["by_cause"].items()]]
    detail = [["id", "유형", "금본 쪽", "기준 순위", "후보 순위", "원인", "쪽 겹침", "쪽 낱말"]]
    for r in report["rows"]:
        detail.append(
            [
                r["id"],
                r["category"],
                ",".join(map(str, r["gold_pages"])),
                str(r["baseline_rank"] or "-"),
                str(r["candidate_rank"] or "-"),
                r["cause"],
                f"{r['best_coverage_on_page']:.2f}",
                f"{r['presence_on_page']:.2f}",
            ]
        )
    parts = [
        f"떨어진 group {report['dropped_groups']}개 (질문 {report['dropped_questions']}개, "
        f"k={report['k']})",
        render_grid(head),
        render_grid(detail),
    ]
    if report["forbidden_new"]:
        parts.append("후보에서만 금지 근거가 상위에 든 질문: " + ", ".join(report["forbidden_new"]))
    if report["not_comparable"]:
        skipped = ", ".join(f"{r['id']}({r['status']})" for r in report["not_comparable"])
        parts.append(f"비교하지 않은 질문: {skipped}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _load(args: argparse.Namespace, kinds: Iterable[str]) -> dict[str, corpus_mod.ParsedCorpus]:
    documents = corpus_mod.read_manifest_documents(args.manifest, args.pdf_root)
    wanted = set(args.document or ())
    if wanted:
        documents = [d for d in documents if d.document.document_id in wanted]
    out: dict[str, corpus_mod.ParsedCorpus] = {}
    for kind in kinds:
        parser = build_pdf_parser(
            kind, env_file=args.env_file, cache_dir=args.upstage_cache_dir, offline=True
        )
        out[kind] = corpus_mod.parse_documents(
            documents, cache_dir=Path(args.cache_dir), parser=parser
        )
    return out


def _chunks(parsed: corpus_mod.ParsedCorpus) -> dict[str, list[Chunk]]:
    by_id = corpus_mod.documents_by_id(parsed.documents)
    return {d: corpus_mod.chunk_document(by_id[d], blocks) for d, blocks in parsed.blocks.items()}


def _outcomes(path: str) -> dict[str, ItemOutcome]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return {row["id"]: ItemOutcome.from_json(row) for row in data.get("items", [])}


def _emit(args: argparse.Namespace, data: Any, text: str) -> None:
    print(text)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\nwrote {args.out}")


def _cmd_pages(args: argparse.Namespace) -> int:
    data: dict[str, Any] = {}
    grid = [["파서", "문서", "청크", "쪽 있음", "여러 쪽 청크", "최대 쪽 범위", "빈 쪽"]]
    for kind, parsed in _load(args, args.parsers).items():
        per_document = {}
        for document_id, chunks in _chunks(parsed).items():
            pages = parsed.document_reports.get(document_id, {}).get("pages")
            last = max(
                (max(b.page, b.end_page or b.page) for b in parsed.blocks[document_id]), default=0
            )
            stats = page_stats(chunks, pages or last)
            per_document[document_id] = stats
            grid.append(
                [
                    kind,
                    document_id,
                    str(stats["chunks"]),
                    f"{stats['with_page_share']}",
                    str(stats["multi_page_chunks"]),
                    str(stats["max_page_span"]),
                    str(len(stats["pages_without_chunks"])),
                ]
            )
        data[kind] = {"documents": per_document, "parse_errors": parsed.parse_errors}
        for document_id, reason in parsed.parse_errors.items():
            grid.append([kind, document_id, "-", "-", "-", "-", f"파싱 없음: {reason[:60]}"])
    _emit(args, data, render_grid(grid))
    return 0


def _cmd_box(args: argparse.Namespace) -> int:
    data: dict[str, Any] = {}
    grid = [["파서", "문서", "구역별 청크 수"]]
    for kind, parsed in _load(args, args.parsers).items():
        data[kind] = {d: section_counts(chunks) for d, chunks in _chunks(parsed).items()}
        for document_id, counts in data[kind].items():
            if set(counts) - {"body"}:
                grid.append([kind, document_id, json.dumps(counts, ensure_ascii=False)])
    _emit(args, data, render_grid(grid))
    return 0


def _cmd_table(args: argparse.Namespace) -> int:
    if not args.document or len(args.document) != 1:
        raise SystemExit("table: --document를 하나만 준다")
    document_id = args.document[0]
    chosen: dict[str, TableData] = {}
    indexes = [int(v) for v in str(args.index).split(",")]
    if len(indexes) not in (1, len(args.parsers)):
        raise SystemExit("table: --index는 하나 또는 --parsers 수만큼 준다")
    for n, (kind, parsed) in enumerate(_load(args, args.parsers).items()):
        index = indexes[n] if len(indexes) > 1 else indexes[0]
        print(f"## {kind} — {document_id} {args.page}쪽")
        if document_id not in parsed.blocks:
            reason = parsed.parse_errors.get(document_id, "문서가 manifest에 없다")
            print(f"파싱 결과 없음: {reason}\n")
            continue
        tables = tables_on_page(parsed.blocks[document_id], args.page)
        texts = sum(
            1
            for b in parsed.blocks[document_id]
            if b.kind is BlockKind.TEXT and covers(b, args.page)
        )
        print(f"이 쪽을 덮는 표 블록 {len(tables)}개, 글 블록 {texts}개")
        for i, block in enumerate(tables):
            table = block.table
            assert table is not None
            mark = "*" if i == index else " "
            print(
                f" {mark}[{i}] {block.page}~{block.end_page or block.page}쪽 "
                f"{len(table.rows)}행 x {len(table.columns)}열 item_no={block.item_no!r} "
                f"캡션={table.caption[:60]!r}"
            )
        if 0 <= index < len(tables) and tables[index].table is not None:
            table = tables[index].table
            assert table is not None
            chosen[kind] = table
            print()
            print(render_grid(table_grid(table), tsv=args.tsv))
        print()
    if len(chosen) == 2:
        (name_a, a), (name_b, b) = chosen.items()
        diff = cell_diff(a, b)
        print(
            f"## 칸 대조: {name_a} {diff['shape_a']} vs {name_b} {diff['shape_b']} — "
            f"맞춘 칸 {diff['cells_aligned']}, 같은 칸 {diff['cells_same']}"
        )
        print(render_cell_diff(diff, [name_a, name_b], only_different=not args.all_cells))
    return 0


def _cmd_drops(args: argparse.Namespace) -> int:
    items = load_dataset(args.dataset)
    parsed = _load(args, [args.candidate_parser])[args.candidate_parser]
    report = diagnose_drops(
        items,
        _outcomes(args.baseline),
        _outcomes(args.candidate),
        _chunks(parsed),
        parsed.blocks,
        k=args.k,
    )
    report["baseline"] = args.baseline
    report["candidate"] = args.candidate
    report["candidate_parser"] = parsed.parser_config
    report["parse_errors"] = parsed.parse_errors
    _emit(args, report, render_drops(report))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="파서 교체 실험 점검 (오프라인)")
    parser.add_argument("--manifest", default="data/raw/applyhome/manifest.jsonl")
    parser.add_argument("--pdf-root", default=".", help="manifest의 path가 상대 경로일 때 기준")
    parser.add_argument("--cache-dir", default=str(corpus_mod.DEFAULT_CACHE_DIR), help="블록 캐시")
    parser.add_argument("--upstage-cache-dir", default=None, help="Document Parse 응답 캐시")
    parser.add_argument(
        "--env-file",
        default=".env",
        help="UPSTAGE_PARSE_* 설정을 읽을 .env (실행 때와 같아야 한다)",
    )
    parser.add_argument(
        "--parsers",
        type=lambda v: [p.strip() for p in v.split(",") if p.strip()],
        default=list(PARSER_KINDS),
        help=f"쉼표 구분 (기본 {','.join(PARSER_KINDS)})",
    )
    parser.add_argument("--document", action="append", help="문서 id (여러 번 줄 수 있다)")
    parser.add_argument("--out", default=None, help="JSON으로도 저장할 경로")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("pages", help="쪽 번호 유지 점검").set_defaults(run=_cmd_pages)
    sub.add_parser("box", help="정정 안내 박스 구역별 청크 수").set_defaults(run=_cmd_box)
    table = sub.add_parser("table", help="표 칸 대조")
    table.add_argument("--page", type=int, required=True)
    table.add_argument("--index", default="0", help="그 쪽 표 가운데 몇 번째 (0부터, 파서별 쉼표)")
    table.add_argument("--tsv", action="store_true", help="격자를 TSV로 (기본 마크다운)")
    table.add_argument("--all-cells", action="store_true", help="같은 칸도 대조표에 넣는다")
    table.set_defaults(run=_cmd_table)
    drops = sub.add_parser("drops", help="떨어진 질문의 원인 분류")
    drops.add_argument("--baseline", required=True, help="기준 결과 JSON (현재 파서)")
    drops.add_argument("--candidate", required=True, help="후보 결과 JSON (바꾼 파서)")
    drops.add_argument("--candidate-parser", choices=PARSER_KINDS, default="upstage")
    drops.add_argument("--dataset", default="eval/datasets/notice_qa_v1.jsonl")
    drops.add_argument("--k", type=int, default=10)
    drops.set_defaults(run=_cmd_drops)
    args = parser.parse_args(argv)
    unknown = [p for p in args.parsers if p not in PARSER_KINDS]
    if unknown:
        parser.error(f"모르는 파서: {unknown}")
    return int(args.run(args))


if __name__ == "__main__":
    sys.exit(main())
