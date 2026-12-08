"""Upstage Document Parse 호출: 설정, HTTP, 응답 캐시, 쪽 범위 나눔 (파서 교체 실험).

    POST {UPSTAGE_BASE_URL}/document-digitization   (multipart/form-data, Authorization: Bearer)
    필수 model, document. 그 밖의 필드는 UpstageParseSettings.request_fields 참고.
    문서: https://console.upstage.ai/api/parse/document-parsing (2026-12-08 확인)

설정 (환경 변수, .env. 모델 이름·단가는 코드 로직에 박지 않고 여기서 읽는다)
    UPSTAGE_API_KEY                   인증키. 로그·캐시·오류 문구에 남기지 않는다
    UPSTAGE_BASE_URL                  기본 https://api.upstage.ai/v1
    UPSTAGE_PARSE_MODEL               기본 document-parse (별칭. 응답의 model이 실제 스냅샷)
    UPSTAGE_PARSE_MODE                standard | enhanced | auto (기본 standard)
    UPSTAGE_PARSE_OCR                 auto | force (기본 auto: 디지털 PDF는 OCR하지 않는다)
    UPSTAGE_PARSE_PAGES_PER_REQUEST   한 요청의 쪽 수 상한 (기본 100 = 동기 API 한도)
    UPSTAGE_PARSE_TIMEOUT_S           기본 330 (서버 쪽 제한 5분보다 길게)
    UPSTAGE_PARSE_MAX_RETRIES         기본 2 (429·5xx·연결 오류만. 401/403/4xx는 다시 부르지 않는다)
    UPSTAGE_PARSE_CACHE_DIR           기본 data/cache/upstage_parse (.gitignore의 data/cache/)
    UPSTAGE_PARSE_OFFLINE             1이면 캐시만 쓴다 (캐시에 없으면 그 문서는 오류)
    UPSTAGE_PARSE_PRICE_STANDARD_USD  쪽당 단가 (기본 0.01), UPSTAGE_PARSE_PRICE_ENHANCED_USD (0.03)
        출처: https://console.upstage.ai/docs/models/document-parse (2026-12-08, 부가세 별도)

고정 요청 값 (실험 전에 정해 둔 것. 바꾸면 캐시 키와 파서 지문이 바뀐다)
    output_formats=["html","markdown","text"], coordinates=true, merge_multipage_tables=false
    (쪽마다 온 표 조각은 현재 파서와 같은 규칙으로 직접 잇는다 → 쪽 번호가 남는다),
    exclude_categories는 보내지 않는다(머리말·꼬리말은 어댑터가 고른다).

쪽 수 한도: 동기 API는 파일당 100쪽(넘으면 413). 쪽 범위 매개변수가 없으므로 한도를 넘는 PDF는
여기서 쪽 범위별 PDF로 나눠(pypdfium2) 차례로 보내고, 응답의 쪽 번호를 원문 쪽으로 옮겨 잇는다
(upstage_parse.merge_parts). 한도 안이면 원본 파일을 그대로 보낸다. 세종 15건은 18~94쪽이다.
표가 조각 경계를 넘어도 표 잇기는 split_items가 하므로 달라지지 않는다.

응답 캐시: <cache_dir>/<pdf sha256 앞 16자>-p<시작>-<끝>-<요청 해시 12자>.json
    키 = PDF 체크섬 + 쪽 범위 + 요청 필드(model, mode, ocr, …). 돈 드는 호출은 한 번만 하고
    다시 돌릴 때는 캐시를 읽는다. 파일에는 요청 필드, 응답 원본, 받은 시각, 걸린 시간,
    rate limit 응답 머리만 넣는다. 인증키·Authorization 머리는 넣지 않는다.

오류
    UpstageAccessError  401/403(키 없음·정지·크레딧 부족)과 키 미설정. 다시 부르지 않고, 문서
                        하나의 실패로 삼키지도 않는다(모든 문서가 같은 이유로 실패하므로 실행을
                        멈춘다). 예: 403 {"code":"api_key_is_not_allowed","message":"API key
                        suspended due to insufficient credit…"}
    UpstageRequestError 그 밖의 4xx(400 잘못된 값, 413 쪽·크기 초과, 415 형식), 재시도 소진,
                        응답이 JSON이 아님. 그 문서만 실패로 남긴다(ParseOutcome.error).
    429: X-Upstage-RateLimit-Retry-After-Requests/-Pages(Unix 초)까지 기다렸다가 다시 부른다.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from os import PathLike
from pathlib import Path
from typing import Any

from pydantic import SecretStr

from housing_rag.ingest.parse_pdf import ParseOutcome
from housing_rag.ingest.upstage_parse import (
    ResponsePart,
    blocks_from_elements,
    merge_parts,
    usage_pages,
    usage_pages_by_mode,
)

DEFAULT_BASE_URL = "https://api.upstage.ai/v1"
DEFAULT_MODEL = "document-parse"
DEFAULT_CACHE_DIR = Path("data/cache/upstage_parse")
SYNC_MAX_PAGES = 100  # 동기 API의 파일당 쪽 수 한도 (input-requirements 문서)
MODES = ("standard", "enhanced", "auto")
OCR_MODES = ("auto", "force")
OUTPUT_FORMATS = ("html", "markdown", "text")
CACHE_VERSION = 1
UPLOAD_NAME = "document.pdf"  # 원래 파일 이름(공고·단지 이름)은 밖으로 보내지 않는다
_MAX_WAIT_S = 120.0
_ERROR_BODY_CHARS = 300
_RATE_HEADER_PREFIX = "x-upstage-ratelimit-"


class UpstageError(RuntimeError):
    """Document Parse 호출 실패."""


class UpstageAccessError(UpstageError):
    """키가 없거나 거부됐다 (401/403). 다시 불러도 같으므로 재시도하지 않는다."""

    def __init__(self, message: str, *, status: int | None = None, code: str = "") -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class UpstageRequestError(UpstageError):
    """요청 하나의 실패 (4xx, 재시도 소진, 깨진 응답)."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class UpstageCacheMiss(UpstageError):
    """오프라인(캐시만)인데 캐시에 응답이 없다."""


def _env_str(env: Mapping[str, str], name: str, default: str) -> str:
    return (env.get(name) or "").strip() or default


def _env_choice(env: Mapping[str, str], name: str, allowed: Sequence[str], default: str) -> str:
    value = _env_str(env, name, default).lower()
    if value not in allowed:
        raise ValueError(f"{name}={value!r}: {', '.join(allowed)} 중 하나여야 한다")
    return value


@dataclass(frozen=True)
class UpstageParseSettings:
    api_key: SecretStr | None = field(default=None, repr=False)
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    mode: str = "standard"
    ocr: str = "auto"
    output_formats: tuple[str, ...] = OUTPUT_FORMATS
    coordinates: bool = True
    merge_multipage_tables: bool = False
    pages_per_request: int = SYNC_MAX_PAGES
    timeout_s: float = 330.0
    max_retries: int = 2
    cache_dir: Path = DEFAULT_CACHE_DIR
    offline: bool = False
    price_standard_usd: float | None = 0.01  # 쪽당. None이면 비용을 '알 수 없음'으로 보고한다
    price_enhanced_usd: float | None = 0.03

    def __post_init__(self) -> None:
        if not self.base_url.lower().startswith("https://"):
            raise ValueError(
                "UPSTAGE_BASE_URL은 https://로 시작해야 한다 (키를 평문으로 보내지 않게)"
            )
        if not 1 <= self.pages_per_request <= SYNC_MAX_PAGES:
            raise ValueError(f"UPSTAGE_PARSE_PAGES_PER_REQUEST는 1~{SYNC_MAX_PAGES}이어야 한다")

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None, *, env_file: str | Path | None = ".env"
    ) -> UpstageParseSettings:
        """environ을 주면 그것만 읽는다. 없으면 .env + os.environ (llm.settings.load_env)."""
        if environ is None:
            from housing_rag.llm.settings import load_env

            environ = load_env(env_file)
        env = environ
        key = (env.get("UPSTAGE_API_KEY") or "").strip()

        def price(name: str, default: float) -> float | None:
            raw = (env.get(name) or "").strip().lower()
            if raw in ("unknown", "none"):
                return None
            return float(raw) if raw else default

        return cls(
            api_key=SecretStr(key) if key else None,
            base_url=_env_str(env, "UPSTAGE_BASE_URL", DEFAULT_BASE_URL).rstrip("/"),
            model=_env_str(env, "UPSTAGE_PARSE_MODEL", DEFAULT_MODEL),
            mode=_env_choice(env, "UPSTAGE_PARSE_MODE", MODES, "standard"),
            ocr=_env_choice(env, "UPSTAGE_PARSE_OCR", OCR_MODES, "auto"),
            pages_per_request=int(
                _env_str(env, "UPSTAGE_PARSE_PAGES_PER_REQUEST", str(SYNC_MAX_PAGES))
            ),
            timeout_s=float(_env_str(env, "UPSTAGE_PARSE_TIMEOUT_S", "330")),
            max_retries=int(_env_str(env, "UPSTAGE_PARSE_MAX_RETRIES", "2")),
            cache_dir=Path(_env_str(env, "UPSTAGE_PARSE_CACHE_DIR", str(DEFAULT_CACHE_DIR))),
            offline=_env_str(env, "UPSTAGE_PARSE_OFFLINE", "0").lower()
            in ("1", "true", "yes", "on"),
            price_standard_usd=price("UPSTAGE_PARSE_PRICE_STANDARD_USD", 0.01),
            price_enhanced_usd=price("UPSTAGE_PARSE_PRICE_ENHANCED_USD", 0.03),
        )

    def request_fields(self) -> dict[str, str]:
        """multipart 양식 필드 (document 제외). 캐시 키와 파서 지문에 그대로 들어간다."""
        return {
            "model": self.model,
            "mode": self.mode,
            "ocr": self.ocr,
            "output_formats": json.dumps(list(self.output_formats), separators=(",", ":")),
            "coordinates": "true" if self.coordinates else "false",
            "merge_multipage_tables": "true" if self.merge_multipage_tables else "false",
        }

    def request_hash(self) -> str:
        payload = json.dumps(
            {"base_url": self.base_url, **self.request_fields()}, sort_keys=True
        ).encode()
        return hashlib.sha256(payload).hexdigest()[:12]

    def cost_usd(self, pages_by_mode: Mapping[str, int]) -> float | None:
        """쪽 수(모드별)의 비용. 단가를 모르는 모드에 쪽이 있으면 None."""
        total = 0.0
        prices = {"standard": self.price_standard_usd, "enhanced": self.price_enhanced_usd}
        for mode, pages in pages_by_mode.items():
            if not pages:
                continue
            price = prices.get(mode)
            if price is None:
                return None
            total += price * pages
        return round(total, 4)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FetchedResponse:
    response: dict[str, Any]
    seconds: float
    attempts: int
    rate_limit: dict[str, str]


def _error_detail(response: Any, secret: str) -> tuple[str, str]:
    """오류 응답의 (code, 사람이 읽을 문구). 키 문자열이 섞여 있으면 가린다."""
    code, message = "", ""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, Mapping):
        inner = body.get("error") if isinstance(body.get("error"), Mapping) else body
        code = str(inner.get("code") or "")
        message = str(inner.get("message") or "")
    if not message:
        message = (response.text or "")[:_ERROR_BODY_CHARS]
    message = message[:_ERROR_BODY_CHARS]
    if secret:
        message = message.replace(secret, "***")
    return code, message


class UpstageParseClient:
    """동기 Document Parse 호출 하나. http·sleep·clock은 테스트에서 가짜로 바꾼다."""

    def __init__(
        self,
        settings: UpstageParseSettings,
        http: Any = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self._http = http
        self._sleep = sleep
        self._clock = clock
        self.calls = 0  # 실제로 보낸 HTTP 요청 수

    def _client(self) -> Any:
        if self._http is None:
            import httpx

            self._http = httpx.Client(timeout=self.settings.timeout_s)
        return self._http

    def _wait_for_rate_limit(self, headers: Mapping[str, str], attempt: int) -> float:
        """429의 Retry-After 머리(Unix 초) 중 늦은 쪽까지 남은 시간. 없으면 2, 4, 8…초."""
        until = 0.0
        for kind in ("requests", "pages"):
            raw = headers.get(f"{_RATE_HEADER_PREFIX}retry-after-{kind}")
            try:
                until = max(until, float(raw)) if raw else until
            except ValueError:
                continue
        wait = until - self._clock() if until else 2.0 * 2**attempt
        return min(max(wait, 0.5), _MAX_WAIT_S)

    def parse(self, pdf: bytes) -> FetchedResponse:
        """PDF 바이트 하나를 보내 응답 JSON을 받는다."""
        import httpx

        key = self.settings.api_key.get_secret_value() if self.settings.api_key else ""
        if not key:
            raise UpstageAccessError(
                "UPSTAGE_API_KEY가 없다 (.env에 넣거나 --env-file로 알려 준다)"
            )
        url = f"{self.settings.base_url}/document-digitization"
        started = time.perf_counter()
        last_error = ""
        for attempt in range(self.settings.max_retries + 1):
            self.calls += 1
            try:
                response = self._client().post(
                    url,
                    headers={"Authorization": f"Bearer {key}"},
                    data=self.settings.request_fields(),
                    files={"document": (UPLOAD_NAME, pdf, "application/pdf")},
                    timeout=self.settings.timeout_s,
                )
            except httpx.TransportError as exc:  # 연결 실패·시간 초과
                last_error = type(exc).__name__
                if attempt < self.settings.max_retries:
                    self._sleep(min(2.0 * 2**attempt, _MAX_WAIT_S))
                continue
            status = response.status_code
            if status in (401, 403):
                code, message = _error_detail(response, key)
                raise UpstageAccessError(
                    f"Upstage Document Parse HTTP {status} {code}: {message} "
                    "(재시도하지 않음. 크레딧·키 상태를 확인한다)",
                    status=status,
                    code=code,
                )
            if status == 429 or status >= 500:
                last_error = f"HTTP {status}"
                if attempt < self.settings.max_retries:
                    wait = (
                        self._wait_for_rate_limit(response.headers, attempt)
                        if status == 429
                        else min(2.0 * 2**attempt, _MAX_WAIT_S)
                    )
                    self._sleep(wait)
                continue
            if status >= 400:
                code, message = _error_detail(response, key)
                raise UpstageRequestError(
                    f"Upstage Document Parse HTTP {status} {code}: {message}", status=status
                )
            try:
                body = response.json()
            except ValueError as exc:
                raise UpstageRequestError("응답이 JSON이 아니다", status=status) from exc
            if not isinstance(body, dict) or not isinstance(body.get("elements"), list):
                raise UpstageRequestError("응답에 elements 목록이 없다", status=status)
            rate = {
                k.lower(): v
                for k, v in response.headers.items()
                if k.lower().startswith(_RATE_HEADER_PREFIX)
            }
            return FetchedResponse(body, time.perf_counter() - started, attempt + 1, rate)
        raise UpstageRequestError(
            f"Upstage Document Parse: {self.settings.max_retries + 1}번 모두 실패 ({last_error})"
        )


# ---------------------------------------------------------------------------
# PDF 쪽 수·쪽 범위 나눔 (pypdfium2: pdfplumber가 함께 설치한다)
# ---------------------------------------------------------------------------


def pdf_page_count(pdf: bytes) -> int:
    import pypdfium2

    document = pypdfium2.PdfDocument(pdf)
    try:
        return len(document)
    finally:
        document.close()


def pdf_page_slice(pdf: bytes, start_page: int, end_page: int) -> bytes:
    """원문 start_page~end_page(1부터, 양끝 포함)만 담은 새 PDF."""
    import pypdfium2

    source = pypdfium2.PdfDocument(pdf)
    target = pypdfium2.PdfDocument.new()
    try:
        target.import_pages(source, pages=list(range(start_page - 1, end_page)))
        buffer = io.BytesIO()
        target.save(buffer)
        return buffer.getvalue()
    finally:
        target.close()
        source.close()


def page_ranges(page_count: int, pages_per_request: int) -> list[tuple[int, int]]:
    """1~page_count를 pages_per_request쪽씩 나눈 (시작, 끝) 목록 (1부터, 양끝 포함)."""
    if page_count < 1 or pages_per_request < 1:
        raise ValueError("쪽 수와 요청당 쪽 수는 1 이상이어야 한다")
    return [
        (start, min(start + pages_per_request - 1, page_count))
        for start in range(1, page_count + 1, pages_per_request)
    ]


# ---------------------------------------------------------------------------
# 캐시 + 파서
# ---------------------------------------------------------------------------


@dataclass
class DocumentReport:
    """문서 하나의 호출 기록 (결과 파일에 남긴다)."""

    pages: int = 0
    requests: int = 0  # 이번 실행에서 실제로 보낸 요청 조각 수
    cache_hits: int = 0  # 이번 실행에서 응답 캐시에서 읽은 조각 수
    pages_billed: int = 0  # 이번 실행에서 새로 받은 응답의 usage.pages 합 (캐시 조각은 0)
    # 응답을 받을 때 재시도가 있었던 조각 수 (이번 실행). 시간 초과·5xx 뒤 재시도는 앞 요청이
    # 서버에서 처리됐다면 두 번 과금됐을 수 있다
    retried_requests: int = 0
    # 캐시 포함, 이 문서 응답들의 usage.pages 합 = 문서를 한 번 파싱하는 데 과금되는 쪽 수.
    # 결과 파일의 합계(parse_pages_usage)는 이 값을 쓴다
    usage_pages: int = 0
    usage_by_mode: dict[str, int] = field(default_factory=dict)
    api_seconds: float = 0.0  # 응답을 받는 데 걸린 시간 합 (캐시 조각은 처음 받을 때의 시간)
    models: list[str] = field(default_factory=list)  # 응답의 model (스냅샷 이름)
    # usage_by_mode × 설정 단가 (이 문서를 한 번 파싱하는 비용, 추정). 단가를 모르거나 응답에
    # 모드별 쪽 목록이 없는데 요청 mode가 auto라 어느 단가인지 모르면 None
    cost_usd: float | None = None
    adapter: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "api_seconds": round(self.api_seconds, 2)}


class UpstageDocumentParser:
    """ingest.pdf_parsers.PdfParser 구현: Document Parse 응답(캐시) → 현재 파서와 같은 블록."""

    name = "upstage"

    def __init__(
        self,
        settings: UpstageParseSettings,
        client: UpstageParseClient | None = None,
        *,
        count_pages: Callable[[bytes], int] = pdf_page_count,
        slice_pages: Callable[[bytes, int, int], bytes] = pdf_page_slice,
    ) -> None:
        self.settings = settings
        self.client = client or UpstageParseClient(settings)
        self._count_pages = count_pages
        self._slice_pages = slice_pages
        self.reports: dict[str, DocumentReport] = {}

    def fingerprint(self) -> str:
        """블록을 정하는 것의 해시: 요청 필드 + 어댑터 소스 + split_items(parse_pdf) 소스."""
        from housing_rag.ingest import parse_pdf, upstage_parse

        digest = hashlib.sha256()
        digest.update(self.settings.request_hash().encode())
        digest.update(str(self.settings.pages_per_request).encode())
        for module in (upstage_parse, parse_pdf):
            digest.update(Path(module.__file__).read_bytes())
        return digest.hexdigest()[:16]

    def describe(self) -> dict[str, Any]:
        s = self.settings
        return {
            "name": self.name,
            "fingerprint": self.fingerprint(),
            "endpoint": f"{s.base_url}/document-digitization",
            "request": s.request_fields(),
            "pages_per_request": s.pages_per_request,
            "cache_dir": str(s.cache_dir),
            "offline": s.offline,
            "price_per_page_usd": {
                "standard": s.price_standard_usd,
                "enhanced": s.price_enhanced_usd,
            },
        }

    def document_report(self, document_id: str) -> dict[str, Any]:
        report = self.reports.get(document_id)
        return report.as_dict() if report is not None else {}

    # --- 캐시 -------------------------------------------------------------------

    def cache_path(self, pdf_sha256: str, start_page: int, end_page: int) -> Path:
        name = (
            f"{pdf_sha256[:16]}-p{start_page:04d}-{end_page:04d}-"
            f"{self.settings.request_hash()}.json"
        )
        return Path(self.settings.cache_dir) / name

    def _read_cache(self, path: Path) -> dict[str, Any] | None:
        if not path.is_file():
            return None
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None  # 깨진 캐시는 없는 것으로 본다 (다시 받는다)
        ok = isinstance(entry, dict) and isinstance(entry.get("response"), dict)
        return entry if ok and entry.get("cache_version") == CACHE_VERSION else None

    def _write_cache(self, path: Path, entry: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)

    # --- 응답 모으기 -------------------------------------------------------------

    def fetch_parts(self, pdf: bytes, report: DocumentReport) -> list[ResponsePart]:
        """PDF의 쪽 범위 조각마다 캐시를 보고, 없으면 호출해 캐시에 쓴다."""
        sha = hashlib.sha256(pdf).hexdigest()
        report.pages = self._count_pages(pdf)
        ranges = page_ranges(report.pages, self.settings.pages_per_request)
        parts: list[ResponsePart] = []
        by_mode = {"standard": 0, "enhanced": 0}
        mode_unknown = False
        for start, end in ranges:
            path = self.cache_path(sha, start, end)
            entry = self._read_cache(path)
            if entry is None:
                if self.settings.offline:
                    raise UpstageCacheMiss(
                        f"오프라인인데 응답 캐시가 없다: {path.name} ({start}~{end}쪽)"
                    )
                body = pdf if len(ranges) == 1 else self._slice_pages(pdf, start, end)
                fetched = self.client.parse(body)
                entry = {
                    "cache_version": CACHE_VERSION,
                    "pdf_sha256": sha,
                    "pages": [start, end],
                    "request": {
                        "base_url": self.settings.base_url,
                        **self.settings.request_fields(),
                    },
                    "fetched_at": datetime.now(UTC).isoformat(timespec="seconds"),
                    "seconds": round(fetched.seconds, 3),
                    "attempts": fetched.attempts,
                    "rate_limit": fetched.rate_limit,
                    "response": fetched.response,
                }
                self._write_cache(path, entry)
                report.requests += 1
                report.retried_requests += fetched.attempts > 1
                report.pages_billed += usage_pages(fetched.response) or 0
            else:
                report.cache_hits += 1
            response = entry["response"]
            report.api_seconds += float(entry.get("seconds") or 0.0)
            part_pages = usage_pages(response) or 0
            report.usage_pages += part_pages
            part_by_mode = usage_pages_by_mode(response)
            if part_pages and not any(part_by_mode.values()):
                # usage.pages는 있는데 모드별 목록이 없다: 요청 mode의 단가로 본다. auto면 모른다
                if self.settings.mode in by_mode:
                    part_by_mode = {self.settings.mode: part_pages}
                else:
                    mode_unknown = True
            for mode, pages in part_by_mode.items():
                by_mode[mode] += pages
            model = str(response.get("model") or "")
            if model and model not in report.models:
                report.models.append(model)
            parts.append(ResponsePart(start, end, response))
        report.usage_by_mode = by_mode
        report.cost_usd = None if mode_unknown else self.settings.cost_usd(by_mode)
        return parts

    def load_elements(
        self, path: str | PathLike[str], document_id: str = ""
    ) -> list[dict[str, Any]]:
        """PDF의 elements(원문 쪽 번호로 이은 것). 점검 도구가 응답 원문을 볼 때 쓴다."""
        report = DocumentReport()
        if document_id:
            self.reports[document_id] = report
        return merge_parts(self.fetch_parts(Path(path).read_bytes(), report))

    def parse(self, path: str | PathLike[str], document_id: str) -> ParseOutcome:
        """PDF 한 건 → 블록. UpstageAccessError만 밖으로 던지고 나머지는 error로 돌려준다."""
        report = DocumentReport()
        self.reports[document_id] = report
        try:
            elements = merge_parts(self.fetch_parts(Path(path).read_bytes(), report))
            blocks, stats, adapter = blocks_from_elements(elements, document_id, report.pages)
            report.adapter = adapter.as_dict()
            return ParseOutcome(document_id, blocks, stats=stats)
        except UpstageAccessError:
            raise
        except Exception as exc:  # 격리 대상: 문서 하나의 실패가 실행 전체를 멈추지 않게
            return ParseOutcome(document_id, [], f"{type(exc).__name__}: {exc}")
