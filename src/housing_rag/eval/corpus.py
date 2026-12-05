"""평가용 말뭉치: manifest의 PDF를 현재 파서로 읽어 블록·청크로 만든다.

- 파싱 결과(ParsedBlock 목록)는 eval/.cache/blocks/에 저장해 다시 쓴다. 키는 PDF 체크섬과
  파서 소스(ingest/parse_pdf.py)의 해시라서, 파서를 고치면 캐시가 저절로 무효가 된다.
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

CHUNK_MAX_CHARS = 800
CHUNK_OVERLAP_CHARS = 100
DEFAULT_CACHE_DIR = Path("eval/.cache")
REGION_NAMES = {"세종": "세종특별자치시"}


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
    """파서 소스 해시 (캐시 키·결과 기록용)."""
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


def parse_documents(
    documents: Sequence[ManifestDocument],
    *,
    cache_dir: Path | None = DEFAULT_CACHE_DIR,
) -> ParsedCorpus:
    """PDF를 파싱한다(캐시 사용). 파싱 실패 문서는 parse_errors에 남기고 건너뛴다."""
    import time

    from housing_rag.ingest.parse_pdf import parse_pdf

    fingerprint = parser_fingerprint()
    corpus = ParsedCorpus(documents=list(documents), blocks={})
    started = time.perf_counter()
    for doc in documents:
        document_id = doc.document.document_id
        cache_file = (
            None
            if cache_dir is None
            else Path(cache_dir)
            / "blocks"
            / f"{document_id}-{doc.document.checksum[:12]}-{fingerprint}.pkl"
        )
        if cache_file is not None and cache_file.exists():
            corpus.blocks[document_id] = pickle.loads(cache_file.read_bytes())
            corpus.cache_hits += 1
            continue
        if not doc.pdf_path.exists():
            corpus.parse_errors[document_id] = f"PDF 없음: {doc.pdf_path}"
            continue
        outcome = parse_pdf(doc.pdf_path, document_id)
        if not outcome.ok:
            corpus.parse_errors[document_id] = str(outcome.error)
            continue
        corpus.blocks[document_id] = list(outcome.blocks)
        if cache_file is not None:
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_bytes(pickle.dumps(list(outcome.blocks)))
    corpus.parse_seconds = time.perf_counter() - started
    return corpus


def notice_metadata(doc: ManifestDocument) -> dict[str, str]:
    return {META_REGION: doc.region} if doc.region else {}


def chunk_document(
    doc: ManifestDocument, blocks: Sequence[ParsedBlock], *, merge_short_text: bool = False
) -> list[Chunk]:
    """적재 경로와 같은 방식으로 청킹한다 (정정 안내 박스 나눔·구역 표시 포함, 있으면).

    merge_short_text: 실험 옵션. 박스 표시 뒤 이웃한 짧은 글 청크를 합친다
    (ingest.chunking.merge_short_text_chunks).
    """
    from housing_rag.ingest.chunking import chunk_blocks, merge_short_text_chunks

    if merge_short_text:
        return merge_short_text_chunks(chunk_document(doc, blocks))

    try:
        from housing_rag.ingest.correction_notice import (
            analyze_correction_box,
            mark_correction_chunks,
        )
    except ImportError:  # pragma: no cover
        analyze_correction_box = None  # type: ignore[assignment]
        mark_correction_chunks = None  # type: ignore[assignment]

    if analyze_correction_box is None or mark_correction_chunks is None:
        return chunk_blocks(
            doc.document.notice_id,
            blocks,
            max_chars=CHUNK_MAX_CHARS,
            overlap_chars=CHUNK_OVERLAP_CHARS,
            notice_metadata=notice_metadata(doc),
        ).chunks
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
