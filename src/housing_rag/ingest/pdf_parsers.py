"""PDF → 블록 파서의 계약(Protocol)과 고르기 (파서 교체 실험).

파서는 PDF 한 건을 받아 ParseOutcome(블록 목록 또는 오류)을 돌려준다. 블록을 받는 쪽(청킹,
정정 안내 박스, 검증, 적재)은 어느 파서가 만들었는지 모른다.

    pdfplumber  PdfplumberParser: ingest.parse_pdf.parse_pdf 그대로 (기본값, 서비스 적재 경로)
    upstage     UpstageDocumentParser: Upstage Document Parse 응답을 같은 split_items로 나눈다
                (ingest.upstage_client, ingest.upstage_parse)

fingerprint()는 블록을 정하는 것(소스·요청 설정)의 해시다. 평가의 블록 캐시 키와 결과 파일에
파서 이름과 함께 남겨, 두 파서로 만든 색인이 섞이지 않게 한다. pdfplumber의 지문은 예전과 같이
parse_pdf.py 소스 해시다(이미 있는 블록 캐시를 그대로 쓴다).
"""

from __future__ import annotations

import hashlib
from os import PathLike
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from housing_rag.ingest.parse_pdf import ParseOutcome

PDFPLUMBER = "pdfplumber"
UPSTAGE = "upstage"
PARSER_KINDS = (PDFPLUMBER, UPSTAGE)
DEFAULT_PARSER = PDFPLUMBER


@runtime_checkable
class PdfParser(Protocol):
    name: str

    def fingerprint(self) -> str:
        """블록을 정하는 소스·설정의 해시 (캐시 키·결과 기록용)."""
        ...

    def describe(self) -> dict[str, Any]:
        """결과 파일에 남길 설정 (비밀값 없음)."""
        ...

    def parse(self, path: str | PathLike[str], document_id: str) -> ParseOutcome:
        """PDF 한 건을 파싱한다. 문서 하나의 실패는 ParseOutcome.error로 돌려준다."""
        ...

    def document_report(self, document_id: str) -> dict[str, Any]:
        """방금 파싱한 문서의 호출 기록 (과금 쪽 수 등). 없으면 {}."""
        ...


class PdfplumberParser:
    """현재 파서. parse_pdf를 그대로 부른다."""

    name = PDFPLUMBER

    def fingerprint(self) -> str:
        from housing_rag.ingest import parse_pdf as module

        return hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()[:16]

    def describe(self) -> dict[str, Any]:
        from importlib import metadata

        try:
            version: str | None = metadata.version("pdfplumber")
        except metadata.PackageNotFoundError:
            version = None
        return {"name": self.name, "fingerprint": self.fingerprint(), "pdfplumber": version}

    def parse(self, path: str | PathLike[str], document_id: str) -> ParseOutcome:
        from housing_rag.ingest.parse_pdf import parse_pdf

        return parse_pdf(path, document_id)

    def document_report(self, document_id: str) -> dict[str, Any]:
        return {}


def build_pdf_parser(
    kind: str = DEFAULT_PARSER,
    *,
    env_file: str | Path | None = ".env",
    cache_dir: str | Path | None = None,
    offline: bool | None = None,
) -> PdfParser:
    """파서를 만든다. upstage는 설정을 환경 변수(.env)에서 읽는다.

    cache_dir·offline을 주면 환경 변수 값(UPSTAGE_PARSE_CACHE_DIR, UPSTAGE_PARSE_OFFLINE)을 덮는다.
    """
    if kind == PDFPLUMBER:
        return PdfplumberParser()
    if kind == UPSTAGE:
        from dataclasses import replace

        from housing_rag.ingest.upstage_client import UpstageDocumentParser, UpstageParseSettings

        settings = UpstageParseSettings.from_env(env_file=env_file)
        if cache_dir is not None:
            settings = replace(settings, cache_dir=Path(cache_dir))
        if offline is not None:
            settings = replace(settings, offline=offline)
        return UpstageDocumentParser(settings)
    raise ValueError(f"모르는 파서: {kind!r} ({', '.join(PARSER_KINDS)} 중 하나)")
