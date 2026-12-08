"""평가용 말뭉치: manifest의 PDF를 파서로 읽어 블록·청크로 만든다.

- 파서는 ingest.pdf_parsers.PdfParser 구현이다. 기본은 현재 파서(pdfplumber, parse_pdf)이고,
  파서 교체 실험은 parse_documents(parser=...)로 다른 구현을 넘긴다.
- 파싱 결과(ParsedBlock 목록)는 eval/.cache/blocks/에 저장해 다시 쓴다. 키는 PDF 체크섬과
  파서 종류·지문(PdfParser.fingerprint)이다. pdfplumber의 지문은 파서 소스
  (ingest/parse_pdf.py)의 해시라서, 파서를 고치면 캐시가 저절로 무효가 된다. 파일 이름은
  pdfplumber가 '<문서>-<체크섬>-<지문>.pkl'(예전 그대로), 다른 파서는
  '<문서>-<체크섬>-<파서 이름>-<지문>.pkl'이라 두 파서의 블록이 섞이지 않는다.
- 문서별 기록(파싱 시간, 파서가 알려 준 usage 쪽 수·비용 등)은 같은 이름의 '.report.json'에
  함께 두어 캐시에서 읽은 실행에도 남는다(ParsedCorpus.document_reports). 다만 '이번 실행'에만
  해당하는 값(THIS_RUN_REPORT_KEYS: 보낸 요청 수, 새로 과금된 쪽 수 등)은 블록 캐시에서 읽은
  실행에서는 0으로 둔다. 그 실행은 파서를 부르지 않았기 때문이다. 문서를 한 번 파싱하는 데 드는
  쪽 수·비용(usage_pages, cost_usd)은 캐시와 무관하게 그대로 남는다.
- 청킹은 매번 새로 한다(빠르다). 적재 경로(wiring)와 같은 크기(800자, 겹침 100자)를 쓰고,
  ingest.correction_notice가 있으면 정정 안내 박스를 나누고 구역 표시(section)를 붙인다.
"""

from __future__ import annotations

import hashlib
import json
import pickle
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from housing_rag.domain import (
    META_REGION,
    Chunk,
    DocumentKind,
    ParsedBlock,
    SourceDocument,
)
from housing_rag.ingest.chunking import CHUNK_MAX_CHARS, CHUNK_OVERLAP_CHARS

DEFAULT_CACHE_DIR = Path("eval/.cache")
REGION_NAMES = {"세종": "세종특별자치시"}
# 문서별 기록 가운데 '이번 실행에서 한 일'을 세는 키. 블록 캐시 적중 실행에서는 0이다
THIS_RUN_REPORT_KEYS = ("requests", "cache_hits", "pages_billed", "retried_requests")


@dataclass
class ManifestDocument:
    document: SourceDocument
    pdf_path: Path
    region: str
    name: str


@dataclass
class ParsedCorpus:
    documents: list[ManifestDocument]
    blocks: dict[str, list[ParsedBlock]]  # document_id -> 블록 (파싱 성공한 문서만)
    parse_errors: dict[str, str] = field(default_factory=dict)  # document_id -> 오류
    parse_seconds: float = 0.0
    cache_hits: int = 0
    parser_name: str = "pdfplumber"
    parser_fingerprint: str = ""
    parser_config: dict[str, Any] = field(default_factory=dict)
    # document_id -> {"seconds": 파싱 시간, "from_cache": 블록 캐시 적중 여부, …파서 기록}
    document_reports: dict[str, dict[str, Any]] = field(default_factory=dict)


def read_manifest_documents(
    manifest_path: str | Path, root: str | Path = "."
) -> list[ManifestDocument]:
    """manifest.jsonl -> SourceDocument. kind·corrects_document_id는 manifest 값 그대로."""
    out: list[ManifestDocument] = []
    with open(manifest_path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            m = json.loads(line)
            region = REGION_NAMES.get(m.get("region", ""), m.get("region", ""))
            out.append(
                ManifestDocument(
                    document=SourceDocument(
                        notice_id=str(m["notice_id"]),
                        document_id=str(m["document_id"]),
                        kind=DocumentKind(m.get("kind", "original")),
                        source_url=str(m.get("source_url", "")),
                        source_name="청약홈",
                        base_date=date.fromisoformat(m["notice_date"]),
                        collected_at=_parse_dt(m.get("collected_at")),
                        checksum=str(m["checksum"]),
                        path=str(m["path"]),
                        corrects_document_id=m.get("corrects_document_id"),
                    ),
                    pdf_path=Path(root) / str(m["path"]),
                    region=region,
                    name=str(m.get("name", "")),
                )
            )
    return out


def _parse_dt(value: str | None) -> datetime:
    if not value:
        return datetime(1970, 1, 1, tzinfo=UTC)
    return datetime.fromisoformat(value)


def _source_hash(module: Any) -> str:
    path = getattr(module, "__file__", None)
    if not path:
        return "unknown"
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()[:16]


def parser_fingerprint() -> str:
    """현재 파서(pdfplumber) 소스 해시. PdfplumberParser.fingerprint와 같다."""
    from housing_rag.ingest import parse_pdf as parse_module

    return _source_hash(parse_module)


def chunking_fingerprint() -> str:
    from housing_rag.ingest import chunking

    parts = [_source_hash(chunking)]
    try:
        from housing_rag.ingest import correction_notice

        parts.append(_source_hash(correction_notice))
    except ImportError:  # pragma: no cover - 모듈이 없던 시점
        parts.append("none")
    return "-".join(parts)


def block_cache_file(
    cache_dir: Path, document_id: str, checksum: str, parser_name: str, fingerprint: str
) -> Path:
    """블록 캐시 파일. pdfplumber는 예전 이름 그대로, 다른 파서는 이름에 파서 종류가 들어간다."""
    kind = "" if parser_name == "pdfplumber" else f"{parser_name}-"
    return Path(cache_dir) / "blocks" / f"{document_id}-{checksum[:12]}-{kind}{fingerprint}.pkl"


def _report_file(cache_file: Path) -> Path:
    return cache_file.with_suffix(".report.json")


def parse_documents(
    documents: Sequence[ManifestDocument],
    *,
    cache_dir: Path | None = DEFAULT_CACHE_DIR,
    parser: Any = None,
) -> ParsedCorpus:
    """PDF를 파싱한다(캐시 사용). 파싱 실패 문서는 parse_errors에 남기고 건너뛴다.

    parser: ingest.pdf_parsers.PdfParser. None이면 현재 파서(pdfplumber).
    파서가 문서 하나의 실패로 돌려주지 않고 던지는 예외(예: Upstage 401/403)는 그대로 올라간다.
    """
    import time

    if parser is None:
        from housing_rag.ingest.pdf_parsers import PdfplumberParser

        parser = PdfplumberParser()
    fingerprint = parser.fingerprint()
    corpus = ParsedCorpus(
        documents=list(documents),
        blocks={},
        parser_name=parser.name,
        parser_fingerprint=fingerprint,
        parser_config=parser.describe(),
    )
    started = time.perf_counter()
    for doc in documents:
        document_id = doc.document.document_id
        cache_file = (
            None
            if cache_dir is None
            else block_cache_file(
                Path(cache_dir), document_id, doc.document.checksum, parser.name, fingerprint
            )
        )
        if cache_file is not None and cache_file.exists():
            corpus.blocks[document_id] = pickle.loads(cache_file.read_bytes())
            corpus.cache_hits += 1
            report: dict[str, Any] = {}
            if _report_file(cache_file).exists():
                report = json.loads(_report_file(cache_file).read_text(encoding="utf-8"))
            idle = {key: 0 for key in THIS_RUN_REPORT_KEYS if key in report}
            corpus.document_reports[document_id] = {**report, **idle, "from_cache": True}
            continue
        if not doc.pdf_path.exists():
            corpus.parse_errors[document_id] = f"PDF 없음: {doc.pdf_path}"
            continue
        doc_started = time.perf_counter()
        outcome = parser.parse(doc.pdf_path, document_id)
        report = {
            "seconds": round(time.perf_counter() - doc_started, 2),
            **parser.document_report(document_id),
        }
        corpus.document_reports[document_id] = {**report, "from_cache": False}
        if not outcome.ok:
            corpus.parse_errors[document_id] = str(outcome.error)
            continue
        corpus.blocks[document_id] = list(outcome.blocks)
        if cache_file is not None:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_bytes(pickle.dumps(list(outcome.blocks)))
            _report_file(cache_file).write_text(
                json.dumps(report, ensure_ascii=False), encoding="utf-8"
            )
    corpus.parse_seconds = time.perf_counter() - started
    return corpus


def notice_metadata(doc: ManifestDocument) -> dict[str, str]:
    return {META_REGION: doc.region} if doc.region else {}


def chunk_document(
    doc: ManifestDocument, blocks: Sequence[ParsedBlock], *, merge_short_text: bool = False
) -> list[Chunk]:
    """청킹한다 (정정 안내 박스 나눔·구역 표시 포함, 있으면).

    서빙 적재 경로(wiring._chunk)와 완전히 같지는 않다: analyze_correction_box에 is_correction을,
    chunk_blocks에 supply_type_names를 넘기지 않는다. 그래서 안내 문장이 없는 정정공고는 박스를
    찾지 못하고, 청크에 공급 유형 메타데이터가 붙지 않는다.

    merge_short_text: 실험 옵션. 박스 표시 뒤 이웃한 짧은 글 청크를 합친다
    (ingest.chunking.merge_short_text_chunks).
    """
    from housing_rag.ingest.chunking import chunk_blocks, merge_short_text_chunks

    if merge_short_text:
        return merge_short_text_chunks(chunk_document(doc, blocks))

    from housing_rag.ingest.correction_notice import analyze_correction_box, mark_correction_chunks

    box = analyze_correction_box(blocks)
    chunks = chunk_blocks(
        doc.document.notice_id,
        box.blocks,
        max_chars=CHUNK_MAX_CHARS,
        overlap_chars=CHUNK_OVERLAP_CHARS,
        notice_metadata=notice_metadata(doc),
    ).chunks
    return list(
        mark_correction_chunks(
            chunks, box, max_chars=CHUNK_MAX_CHARS, overlap_chars=CHUNK_OVERLAP_CHARS
        )
    )


def documents_by_id(documents: Sequence[ManifestDocument]) -> Mapping[str, ManifestDocument]:
    return {d.document.document_id: d for d in documents}
