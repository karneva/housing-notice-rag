"""Upstage Document Parse 호출: 요청 모양, 캐시, 쪽 범위 나눔, 403 무재시도, 429 대기, 파서 고르기.

HTTP는 httpx.MockTransport로 흉내 낸다. 응답은 공식 문서의 모양대로 만든 **합성 응답**이다.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from housing_rag.ingest.pdf_parsers import (
    DEFAULT_PARSER,
    PdfParser,
    PdfplumberParser,
    build_pdf_parser,
)
from housing_rag.ingest.upstage_client import (
    UPLOAD_NAME,
    UpstageAccessError,
    UpstageDocumentParser,
    UpstageParseClient,
    UpstageParseSettings,
    UpstageRequestError,
    page_ranges,
    pdf_page_count,
    pdf_page_slice,
)

KEY = "up_SECRET-KEY-123"
PDF = b"%PDF-1.4 fake bytes"
CREDIT_403 = {
    "code": "api_key_is_not_allowed",
    "message": "API key suspended due to insufficient credit. Please add credit.",
}


def settings(tmp_path: Path, **changes) -> UpstageParseSettings:
    env = {"UPSTAGE_API_KEY": KEY, "UPSTAGE_PARSE_CACHE_DIR": str(tmp_path / "cache")}
    base = UpstageParseSettings.from_env(env)
    from dataclasses import replace

    return replace(base, **changes)


def body(texts_by_page: dict[int, str]) -> dict:
    """문서 모양의 합성 응답: 쪽마다 문단 하나."""
    elements = [
        {
            "category": "paragraph",
            "content": {
                "html": f"<p id='{i}' data-category='paragraph' style='font-size:14px'>{text}</p>",
                "markdown": text,
                "text": text,
            },
            "coordinates": [],
            "id": i,
            "page": page,
        }
        for i, (page, text) in enumerate(sorted(texts_by_page.items()))
    ]
    pages = max(texts_by_page)
    return {
        "api": "2.0",
        "content": {"html": "", "markdown": "", "text": ""},
        "elements": elements,
        "model": "document-parse-260930",
        "usage": {"pages": pages, "standard": list(range(1, pages + 1)), "enhanced": []},
    }


class Fake:
    """요청을 기록하는 가짜 서버와 잠들지 않는 시계."""

    def __init__(self, handler) -> None:
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = 1000.0

        def recording(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        self.http = httpx.Client(transport=httpx.MockTransport(recording))

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def client(self, s: UpstageParseSettings) -> UpstageParseClient:
        return UpstageParseClient(s, self.http, sleep=self.sleep, clock=lambda: self.now)


def make_parser(tmp_path: Path, handler, *, pages: int = 3, **changes):
    s = settings(tmp_path, **changes)
    fake = Fake(handler)
    sliced: list[tuple[int, int]] = []

    def slice_pages(pdf: bytes, start: int, end: int) -> bytes:
        sliced.append((start, end))
        return b"%PDF part " + f"{start}-{end}".encode()

    parser = UpstageDocumentParser(
        s, fake.client(s), count_pages=lambda pdf: pages, slice_pages=slice_pages
    )
    return parser, fake, sliced


def pdf_file(tmp_path: Path) -> Path:
    path = tmp_path / "세종 어느 단지 입주자모집공고.pdf"
    path.write_bytes(PDF)
    return path


# --- 설정 ------------------------------------------------------------------------


def test_settings_defaults_and_secret_not_in_repr(tmp_path) -> None:
    s = UpstageParseSettings.from_env({"UPSTAGE_API_KEY": KEY})
    assert s.request_fields() == {
        "model": "document-parse",
        "mode": "standard",
        "ocr": "auto",
        "output_formats": '["html","markdown","text"]',
        "coordinates": "true",
        "merge_multipage_tables": "false",
    }
    assert s.pages_per_request == 100
    assert KEY not in repr(s) and KEY not in str(s)
    assert s.cost_usd({"standard": 856, "enhanced": 0}) == 8.56


def test_settings_env_overrides_and_validation() -> None:
    env = {
        "UPSTAGE_PARSE_MODEL": "document-parse-nightly",
        "UPSTAGE_PARSE_MODE": "enhanced",
        "UPSTAGE_PARSE_PRICE_ENHANCED_USD": "unknown",
        "UPSTAGE_PARSE_PAGES_PER_REQUEST": "20",
    }
    s = UpstageParseSettings.from_env(env)
    assert (s.model, s.mode, s.pages_per_request) == ("document-parse-nightly", "enhanced", 20)
    assert s.cost_usd({"standard": 0, "enhanced": 5}) is None  # 단가를 모르면 추정하지 않는다
    assert s.request_hash() != UpstageParseSettings.from_env({}).request_hash()
    with pytest.raises(ValueError):
        UpstageParseSettings.from_env({"UPSTAGE_PARSE_MODE": "fast"})
    with pytest.raises(ValueError):
        UpstageParseSettings.from_env({"UPSTAGE_PARSE_PAGES_PER_REQUEST": "101"})
    with pytest.raises(ValueError):
        UpstageParseSettings.from_env({"UPSTAGE_BASE_URL": "http://api.upstage.ai/v1"})


# --- 요청 모양 ---------------------------------------------------------------------


def test_request_shape_and_no_original_filename_sent(tmp_path) -> None:
    parser, fake, sliced = make_parser(
        tmp_path, lambda r: httpx.Response(200, json=body({1: "가"}))
    )
    outcome = parser.parse(pdf_file(tmp_path), "D1")
    assert outcome.ok, outcome.error
    (request,) = fake.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.upstage.ai/v1/document-digitization"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["content-type"].startswith("multipart/form-data")
    sent = request.content
    assert PDF in sent  # 한도 안이면 원본 파일을 그대로 보낸다
    assert sliced == []
    assert f'filename="{UPLOAD_NAME}"'.encode() in sent
    assert "세종".encode() not in sent
    for name, value in parser.settings.request_fields().items():
        assert f'name="{name}"'.encode() in sent and value.encode() in sent
    assert b"exclude_categories" not in sent


# --- 캐시 ------------------------------------------------------------------------


def test_second_parse_reads_cache_without_calling(tmp_path) -> None:
    parser, fake, _ = make_parser(
        tmp_path, lambda r: httpx.Response(200, json=body({1: "가", 3: "다"}))
    )
    path = pdf_file(tmp_path)
    first = parser.parse(path, "D1")
    report = parser.document_report("D1")
    assert (report["requests"], report["cache_hits"], report["pages_billed"]) == (1, 0, 3)
    assert report["models"] == ["document-parse-260930"]
    assert report["cost_usd"] == 0.03 and report["pages"] == 3

    again = parser.parse(path, "D1")
    assert len(fake.requests) == 1
    assert again.blocks == first.blocks
    report = parser.document_report("D1")
    assert (report["requests"], report["cache_hits"], report["pages_billed"]) == (0, 1, 0)
    assert report["usage_pages"] == 3 and report["cost_usd"] == 0.03

    files = list((tmp_path / "cache").glob("*.json"))
    assert len(files) == 1
    raw = files[0].read_text(encoding="utf-8")
    assert KEY not in raw and "authorization" not in raw.lower()
    entry = json.loads(raw)
    assert entry["pages"] == [1, 3] and entry["request"]["model"] == "document-parse"
    assert entry["response"]["usage"]["pages"] == 3


def test_cache_key_changes_with_request_params_and_pdf(tmp_path) -> None:
    handler = lambda r: httpx.Response(200, json=body({1: "가"}))  # noqa: E731
    parser, fake, _ = make_parser(tmp_path, handler)
    path = pdf_file(tmp_path)
    parser.parse(path, "D1")
    enhanced, fake2, _ = make_parser(tmp_path, handler, mode="enhanced")
    enhanced.parse(path, "D1")
    assert len(fake2.requests) == 1  # 요청 값이 다르면 다른 캐시
    assert enhanced.fingerprint() != parser.fingerprint()
    path.write_bytes(PDF + b" changed")
    parser.parse(path, "D1")
    assert len(fake.requests) == 2  # PDF가 바뀌면 다시 부른다


def test_offline_cache_miss_is_a_document_error_without_calls(tmp_path) -> None:
    parser, fake, _ = make_parser(
        tmp_path, lambda r: httpx.Response(200, json=body({1: "가"})), offline=True
    )
    outcome = parser.parse(pdf_file(tmp_path), "D1")
    assert not outcome.ok and "UpstageCacheMiss" in outcome.error
    assert fake.requests == []


# --- 쪽 범위 나눔 -----------------------------------------------------------------


def test_page_ranges() -> None:
    assert page_ranges(94, 100) == [(1, 94)]
    assert page_ranges(250, 100) == [(1, 100), (101, 200), (201, 250)]
    assert page_ranges(100, 100) == [(1, 100)]
    with pytest.raises(ValueError):
        page_ranges(0, 100)


def test_long_pdf_is_sent_in_page_ranges_and_pages_are_offset(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        part = request.content.split(b"%PDF part ")[1].split(b"\r\n")[0].decode()
        start, end = (int(v) for v in part.split("-"))
        return httpx.Response(200, json=body({1: f"{start}쪽 글", end - start + 1: f"{end}쪽 글"}))

    parser, fake, sliced = make_parser(tmp_path, handler, pages=250)
    path = pdf_file(tmp_path)
    elements = parser.load_elements(path, "D1")
    assert sliced == [(1, 100), (101, 200), (201, 250)]
    assert [e["page"] for e in elements] == [1, 100, 101, 200, 201, 250]
    assert [e["id"] for e in elements] == list(range(6))
    report = parser.document_report("D1")
    assert (report["requests"], report["pages_billed"], report["pages"]) == (3, 250, 250)

    outcome = parser.parse(path, "D1")  # 세 조각 모두 캐시
    assert len(fake.requests) == 3
    assert outcome.ok and (outcome.blocks[0].page, outcome.blocks[0].end_page) == (1, 250)
    assert "201쪽 글" in outcome.blocks[0].text


def test_real_pdf_slice_and_count() -> None:
    pypdfium2 = pytest.importorskip("pypdfium2")
    import io

    document = pypdfium2.PdfDocument.new()
    for width in (100, 200, 300, 400, 500):
        document.new_page(width, 100)
    buffer = io.BytesIO()
    document.save(buffer)
    document.close()
    pdf = buffer.getvalue()
    assert pdf_page_count(pdf) == 5
    part = pdf_page_slice(pdf, 3, 4)
    sliced = pypdfium2.PdfDocument(part)
    try:
        assert [round(sliced[i].get_width()) for i in range(len(sliced))] == [300, 400]
    finally:
        sliced.close()


# --- 오류 ------------------------------------------------------------------------


def test_403_insufficient_credit_raises_once_without_retry_or_cache(tmp_path) -> None:
    parser, fake, _ = make_parser(tmp_path, lambda r: httpx.Response(403, json=CREDIT_403))
    with pytest.raises(UpstageAccessError) as info:
        parser.parse(pdf_file(tmp_path), "D1")
    assert len(fake.requests) == 1 and fake.sleeps == []
    assert info.value.status == 403 and info.value.code == "api_key_is_not_allowed"
    message = str(info.value)
    assert "403" in message and "insufficient credit" in message and KEY not in message
    assert not list((tmp_path / "cache").glob("*"))


def test_401_and_missing_key_are_access_errors(tmp_path) -> None:
    parser, fake, _ = make_parser(
        tmp_path, lambda r: httpx.Response(401, json={"error": {"message": f"bad key {KEY}"}})
    )
    with pytest.raises(UpstageAccessError) as info:
        parser.parse(pdf_file(tmp_path), "D1")
    assert KEY not in str(info.value) and len(fake.requests) == 1

    no_key, fake2, _ = make_parser(tmp_path, lambda r: httpx.Response(200), api_key=None)
    with pytest.raises(UpstageAccessError, match="UPSTAGE_API_KEY"):
        no_key.parse(pdf_file(tmp_path), "D1")
    assert fake2.requests == []


@pytest.mark.parametrize("status", [400, 413, 415])
def test_other_client_errors_fail_that_document_without_retry(tmp_path, status) -> None:
    parser, fake, _ = make_parser(
        tmp_path, lambda r: httpx.Response(status, json={"message": "nope"})
    )
    outcome = parser.parse(pdf_file(tmp_path), "D1")
    assert not outcome.ok and f"HTTP {status}" in outcome.error
    assert len(fake.requests) == 1 and fake.sleeps == []


def test_429_waits_until_retry_after_header_then_succeeds(tmp_path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            headers = {"X-Upstage-RateLimit-Retry-After-Pages": "1030"}
            return httpx.Response(429, json={"message": "slow down"}, headers=headers)
        headers = {"X-Upstage-RateLimit-Remaining-Pages": "400", "X-Other": "x"}
        return httpx.Response(200, json=body({1: "가"}), headers=headers)

    parser, fake, _ = make_parser(tmp_path, handler)
    assert parser.parse(pdf_file(tmp_path), "D1").ok
    assert fake.sleeps == [30.0]  # 가짜 시계 1000 → 머리의 1030까지
    entry = json.loads(next((tmp_path / "cache").glob("*.json")).read_text(encoding="utf-8"))
    assert entry["attempts"] == 2
    assert entry["rate_limit"] == {"x-upstage-ratelimit-remaining-pages": "400"}
    assert parser.document_report("D1")["retried_requests"] == 1  # 재시도가 있었음을 드러낸다


@pytest.mark.parametrize(
    ("mode", "usage", "cost"),
    [
        ("standard", {"pages": 3}, 0.03),  # 모드별 목록이 없으면 요청 mode의 단가
        ("enhanced", {"pages": 3}, 0.09),
        ("auto", {"pages": 3}, None),  # 어느 단가인지 모른다: 0이 아니라 모름
        ("auto", {"pages": 3, "standard": [1, 2], "enhanced": [3]}, 0.05),
        ("standard", {}, 0.0),  # usage가 아예 없으면 쪽 수도 0
    ],
)
def test_cost_when_usage_has_no_per_mode_page_lists(tmp_path, mode, usage, cost) -> None:
    payload = {**body({1: "가"}), "usage": usage}
    parser, _, _ = make_parser(tmp_path, lambda r: httpx.Response(200, json=payload), mode=mode)
    assert parser.parse(pdf_file(tmp_path), "D1").ok
    report = parser.document_report("D1")
    assert report["usage_pages"] == usage.get("pages", 0)
    assert report["cost_usd"] == cost


def test_server_errors_and_timeouts_retry_then_fail_that_document(tmp_path) -> None:
    parser, fake, _ = make_parser(tmp_path, lambda r: httpx.Response(503), max_retries=2)
    outcome = parser.parse(pdf_file(tmp_path), "D1")
    assert not outcome.ok and "HTTP 503" in outcome.error
    assert len(fake.requests) == 3 and fake.sleeps == [2.0, 4.0]

    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    slow, fake2, _ = make_parser(tmp_path, timeout, max_retries=1)
    outcome = slow.parse(pdf_file(tmp_path), "D1")
    assert not outcome.ok and "ReadTimeout" in outcome.error and len(fake2.requests) == 2


def test_broken_success_body_is_a_request_error(tmp_path) -> None:
    s = settings(tmp_path)
    fake = Fake(lambda r: httpx.Response(200, json={"api": "2.0"}))
    with pytest.raises(UpstageRequestError, match="elements"):
        fake.client(s).parse(PDF)


# --- 파서 고르기 -------------------------------------------------------------------


def test_default_parser_is_pdfplumber_with_unchanged_fingerprint() -> None:
    from housing_rag.eval.corpus import parser_fingerprint

    parser = build_pdf_parser()
    assert DEFAULT_PARSER == "pdfplumber"
    assert isinstance(parser, PdfplumberParser) and isinstance(parser, PdfParser)
    assert parser.fingerprint() == parser_fingerprint()
    assert parser.describe()["name"] == "pdfplumber"
    assert parser.document_report("D1") == {}


def test_build_upstage_parser_reads_env_and_overrides(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("UPSTAGE_API_KEY", KEY)
    monkeypatch.delenv("UPSTAGE_PARSE_OFFLINE", raising=False)
    parser = build_pdf_parser("upstage", env_file=None, cache_dir=tmp_path / "c", offline=True)
    assert isinstance(parser, UpstageDocumentParser) and isinstance(parser, PdfParser)
    assert parser.settings.cache_dir == tmp_path / "c" and parser.settings.offline
    described = json.dumps(parser.describe(), ensure_ascii=False)
    assert KEY not in described and "document-digitization" in described
    with pytest.raises(ValueError):
        build_pdf_parser("tesseract")
