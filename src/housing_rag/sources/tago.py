"""국토교통부 TAGO 버스노선·정류소 정보 수집 (공공데이터포털, apis.data.go.kr/1613000).

서비스
- BusRouteInfoInqireService (버스노선정보): getCtyCodeList, getRouteNoList, getRouteInfoIem,
  getRouteAcctoThrghSttnList. 통근 그래프는 이 서비스만으로 만든다. 노선별 경유 정류소 목록에
  정류소 좌표(gpslati, gpslong)·이름·순번(nodeord)이 들어 있기 때문이다.
- BusSttnInfoInqireService (버스정류소정보): **선택**. 2026-12-05 기준 이 키로는 403
  SERVICE_KEY_IS_NOT_REGISTERED_ERROR. 승인되지 않았으면 건너뛰고 나머지는 그대로 진행한다.

클라이언트 규칙 (odcloud 클라이언트와 같은 원칙)
- 인증키는 .env/환경 변수 DATA_GO_KR_SERVICE_KEY에서만 읽고, 예외·로그·스냅샷·repr 어디에도
  남기지 않는다. httpx 예외에는 요청 URL(=serviceKey)이 들어가므로 키를 지운 TagoError로 바꾸고
  원래 예외는 끊는다(from None). URL 인코딩 형태도 지운다(odcloud.redact + redact_key).
- 오류 문장에 넣는 응답 본문은 항상 **가린 뒤에** 자른다(clip_redacted). 자르고 나서 가리면
  경계에 걸친 키 앞부분이 남는다. 가림은 원문, URL 인코딩(대·소문자 %xx), JSON의 '\\/'
  이스케이프, 그리고 서버가 되돌려 준 URL의 serviceKey= 값 전체(서버가 잘라 보낸 키 앞부분
  포함)를 지운다.
- 호출 간격: 요청 시작 사이 min_interval(기본 0.2초) 이상.
- 재시도: 5xx·429(초당 한도)·전송 오류와 결과코드 01/04/05(일시 오류)는 지수 백오프.
  그 밖의 4xx와 결과코드(키 미등록 등)는 바로 실패한다.
- 일일 한도: 개발 계정 키는 오퍼레이션마다 하루 호출 수가 정해져 있다(2026-12-05 실측
  x-ratelimit-limit 10000, 오퍼레이션별 x-ratelimit-remaining). 다음 중 하나면
  TagoQuotaExceeded로 멈춘다(재시도하지 않는다): 결과코드 22
  LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR, 본문에 'quota'가 든 429, 이전 응답의
  x-ratelimit-remaining이 0인 오퍼레이션을 다시 부르려 할 때. 이미 쓴 스냅샷은 남으므로 다음 날
  같은 명령으로 이어 받는다.
- 응답: _type=json. 항목이 하나면 item이 목록이 아니라 객체로, 없으면 items가 빈 문자열로
  온다 → 항상 목록으로 바꾼다. 페이지는 totalCount까지 넘기고, 받은 건수가 totalCount와
  다르면 오류다.

원값 스냅샷
    data/raw/tago/<service>/<city>/<operation>/<stamp>.json             (도시 단위 목록)
    data/raw/tago/<service>/<city>/<operation>/<routeid>/<stamp>.json   (노선 단위)
내용: fetched_at, service, operation, city_code, params(인증키 제외), total_count, items.
이어받기: 노선 경유 정류소는 그 노선 스냅샷이 이미 있으면 다시 부르지 않는다(--refresh로 강제).

CLI
    python -m housing_rag.sources.tago                 # 세종·대전·청주 노선 + 경유 정류소
    python -m housing_rag.sources.tago --cities 12     # 세종만
    python -m housing_rag.sources.tago --max-calls 50  # 이번 실행 호출 상한
    python -m housing_rag.sources.tago --stops         # 정류소정보 서비스도 시도(미승인이면 건너뜀)
    종료 코드: 0 완료, 3 API 오류, 4 일일 한도·호출 상한으로 중단(스냅샷은 남음)
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import httpx

from housing_rag.sources.odcloud import ENV_KEY_NAME, REDACTED, redact

DEFAULT_BASE_URL = "https://apis.data.go.kr/1613000/"
ROUTE_SERVICE = "BusRouteInfoInqireService"
STOP_SERVICE = "BusSttnInfoInqireService"
OP_CITY_CODES = "getCtyCodeList"
OP_ROUTES = "getRouteNoList"
OP_ROUTE_INFO = "getRouteInfoIem"
OP_ROUTE_STOPS = "getRouteAcctoThrghSttnList"
OP_CITY_STOPS = "getSttnNoList"

DEFAULT_RAW_DIR = Path("data/raw/tago")
DEFAULT_ROWS = 1000

# 수집 범위: getCtyCodeList(2026-12-05)에서 확인한 도시 코드
CITY_SEJONG = "12"  # 세종특별시
CITY_DAEJEON = "25"  # 대전광역시/계룡시
CITY_CHEONGJU = "33010"  # 청주시
DEFAULT_CITIES: Mapping[str, str] = {
    CITY_SEJONG: "세종",
    CITY_DAEJEON: "대전",
    CITY_CHEONGJU: "청주",
}

_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
OK_CODES = frozenset({"00", "0", "000"})
QUOTA_CODES = frozenset({"22"})  # LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR
RETRY_CODES = frozenset({"01", "04", "05"})  # APPLICATION_ERROR, HTTP_ERROR, SERVICETIME_OUT
NOT_AUTHORIZED_CODES = frozenset({"20", "30", "31", "32", "33"})  # 접근 거부·미등록·기한 만료 등

_REASON_RE = re.compile(r"returnReasonCode\W+(\d+)")
_ERRMSG_RE = re.compile(r"(?:errMsg|returnAuthMsg)\W+([A-Za-z_가-힣 ]+)")
_SAFE_PART_RE = re.compile(r"[0-9A-Za-z_-]{1,60}")
# 서버가 되돌려 준 요청 URL의 serviceKey 값 (잘려 온 키 앞부분 포함). 값은 &·공백·따옴표·
# 꺾쇠·백슬래시(JSON 이스케이프) 앞까지.
_SERVICE_KEY_PARAM_RE = re.compile(r"""(serviceKey=)[^&\s"'<>\\]*""", re.IGNORECASE)


def redact_key(text: str, key: str | None) -> str:
    """text에서 인증키를 지운다. odcloud.redact(원문·URL 인코딩)에 더해
    - URL 인코딩의 다른 대소문자(%2b, %2f): 서버마다 소문자로 되돌려 준다
    - JSON 이스케이프된 슬래시('/' → '\\/')
    - serviceKey=값 (서버가 잘라 보낸 키 앞부분도)
    """
    if key:
        text = redact(text, key)
        variants = {quote(key, safe=""), quote_plus(key), quote(key), key.replace("/", "\\/")}
        for variant in sorted(variants, key=len, reverse=True):
            if variant and variant != key:
                text = re.sub(re.escape(variant), REDACTED, text, flags=re.IGNORECASE)
    return _SERVICE_KEY_PARAM_RE.sub(lambda m: m.group(1) + REDACTED, text)


def clip_redacted(text: str, key: str | None, limit: int) -> str:
    """가린 뒤에 자른다 (순서가 바뀌면 경계에 걸친 키 앞부분이 남는다)."""
    return redact_key(text, key)[:limit]


class TagoError(RuntimeError):
    """TAGO 조회 실패. 메시지에는 인증키가 없다."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code


class MissingServiceKeyError(TagoError):
    """인증키가 설정되지 않음."""


class TagoNotAuthorized(TagoError):
    """이 키로 쓸 수 없는 서비스(활용신청 전·미승인·기한 만료)."""


class TagoQuotaExceeded(TagoError):
    """일일 호출 한도 또는 이번 실행의 호출 상한에 걸림. 재시도하지 말고 멈춘다."""


@dataclass(frozen=True)
class TagoResult:
    items: list[dict[str, Any]]
    total_count: int
    pages: int


def normalize_items(body: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """body.items.item → 목록. 항목 하나면 객체, 없으면 ''·None으로 오는 것을 맞춘다."""
    if not isinstance(body, Mapping):
        return []
    items = body.get("items")
    if not isinstance(items, Mapping):  # '' 또는 None: 결과 없음
        return []
    item = items.get("item")
    if item is None or item == "":
        return []
    if isinstance(item, Mapping):
        return [dict(item)]
    if isinstance(item, list):
        return [dict(x) for x in item if isinstance(x, Mapping)]
    raise TagoError(f"items.item 형식을 알 수 없음: {type(item).__name__}")


def _gateway_reason(text: str) -> tuple[str | None, str]:
    """공공데이터포털 게이트웨이 오류 본문(XML 또는 JSON)에서 사유 코드·메시지."""
    code = _REASON_RE.search(text)
    msgs = _ERRMSG_RE.findall(text)
    return (code.group(1) if code else None, " / ".join(m.strip() for m in msgs if m.strip()))


class TagoClient:
    """TAGO REST 조회. http·sleep·clock은 테스트에서 주입한다.

    calls: 오퍼레이션별 실제 HTTP 요청 수(재시도 포함). remaining: 오퍼레이션별 마지막으로 본
    x-ratelimit-remaining. max_calls를 주면 이번 실행에서 그 수를 넘기기 전에 멈춘다.
    """

    def __init__(
        self,
        service_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        http: httpx.Client | None = None,
        min_interval: float = 0.2,
        max_retries: int = 4,
        backoff: float = 1.0,
        max_backoff: float = 30.0,
        timeout: float = 30.0,
        max_calls: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not service_key:
            raise MissingServiceKeyError(f"인증키가 비어 있음 ({ENV_KEY_NAME})")
        if min_interval < 0 or max_retries < 0 or (max_calls is not None and max_calls < 0):
            raise ValueError("min_interval·max_retries·max_calls는 0 이상이어야 한다")
        self._key = service_key
        self._base_url = base_url if base_url.endswith("/") else base_url + "/"
        self._http = http or httpx.Client(timeout=timeout)
        self._owns_http = http is None
        self._min_interval = min_interval
        self._max_retries = max_retries
        self._backoff = backoff
        self._max_backoff = max_backoff
        self._max_calls = max_calls
        self._sleep = sleep
        self._clock = clock
        self._last_call: float | None = None
        self.calls: Counter[str] = Counter()
        self.remaining: dict[str, int] = {}
        self.limit: dict[str, int] = {}

    @classmethod
    def from_env(cls, env_file: str | Path | None = ".env", **kwargs: Any) -> TagoClient:
        key = os.environ.get(ENV_KEY_NAME)
        if not key and env_file is not None and Path(env_file).exists():
            from dotenv import dotenv_values

            key = dotenv_values(env_file).get(ENV_KEY_NAME)
        if not key:
            raise MissingServiceKeyError(
                f"{ENV_KEY_NAME}가 없습니다. .env에 공공데이터포털 디코딩 인증키를 넣으세요."
            )
        return cls(key.strip(), **kwargs)

    def __repr__(self) -> str:
        return f"TagoClient(base_url={self._base_url!r}, service_key={REDACTED!r})"

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> TagoClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def total_calls(self) -> int:
        return sum(self.calls.values())

    def call_summary(self) -> str:
        parts = []
        for op, n in sorted(self.calls.items()):
            left = self.remaining.get(op)
            limit = self.limit.get(op)
            quota = f" (남은 한도 {left}/{limit})" if left is not None else ""
            parts.append(f"{op} {n}회{quota}")
        return f"API 호출 {self.total_calls}회: " + (", ".join(parts) or "없음")

    # ------------------------------------------------------------------

    def _redact(self, text: str) -> str:
        return redact_key(text, self._key)

    def _clip(self, text: str, limit: int) -> str:
        return clip_redacted(text, self._key, limit)

    def _wait_turn(self) -> None:
        if self._last_call is not None:
            remaining = self._min_interval - (self._clock() - self._last_call)
            if remaining > 0:
                self._sleep(remaining)
        self._last_call = self._clock()

    def _retry_delay(self, attempt: int, response: httpx.Response | None) -> float:
        if response is not None:
            retry_after = response.headers.get("Retry-After", "")
            if retry_after.strip().isdigit():
                return min(float(retry_after), self._max_backoff)
        return min(self._backoff * (2**attempt), self._max_backoff)

    def _before_call(self, operation: str, where: str) -> None:
        if self._max_calls is not None and self.total_calls >= self._max_calls:
            raise TagoQuotaExceeded(f"{where}: 이번 실행 호출 상한 {self._max_calls}회에 도달")
        if self.remaining.get(operation) == 0:
            raise TagoQuotaExceeded(
                f"{where}: {operation} 일일 한도 소진 (x-ratelimit-remaining 0). "
                "내일 같은 명령으로 이어 받으세요."
            )

    def _note_quota_headers(self, operation: str, response: httpx.Response) -> None:
        for header, store in (
            ("x-ratelimit-remaining", self.remaining),
            ("x-ratelimit-limit", self.limit),
        ):
            value = response.headers.get(header, "").strip()
            if value.isdigit():
                store[operation] = int(value)

    def get_page(
        self,
        service: str,
        operation: str,
        params: Mapping[str, str | int] | None = None,
        *,
        page: int = 1,
        rows: int = DEFAULT_ROWS,
    ) -> dict[str, Any]:
        """한 페이지의 response.body (items는 아직 정규화 전)."""
        query: dict[str, str | int] = {**(params or {}), "pageNo": page, "numOfRows": rows}
        query["_type"] = "json"
        query["serviceKey"] = self._key
        url = f"{self._base_url}{service}/{operation}"
        shown = {k: v for k, v in query.items() if k not in ("serviceKey", "_type")}
        where = self._redact(f"{operation} {shown}")

        attempt = 0
        while True:
            self._before_call(operation, where)
            self._wait_turn()
            self.calls[operation] += 1
            response: httpx.Response | None = None
            try:
                response = self._http.get(url, params=query)
            except httpx.TransportError as exc:
                failure = f"{where}: 전송 오류 {type(exc).__name__}: {self._redact(str(exc))}"
            except httpx.HTTPError as exc:
                raise TagoError(
                    f"{where}: HTTP 오류 {type(exc).__name__}: {self._redact(str(exc))}"
                ) from None
            else:
                self._note_quota_headers(operation, response)
                failure = self._classify(response, where)
                if not failure:
                    body = self._body(response, where)
                    if body is not None:
                        return body
                    failure = f"{where}: 일시 오류 결과코드"
            if attempt >= self._max_retries:
                raise TagoError(
                    f"{failure} (재시도 {self._max_retries}회 후 실패)",
                    status=None if response is None else response.status_code,
                ) from None
            self._sleep(self._retry_delay(attempt, response))
            attempt += 1

    def _classify(self, response: httpx.Response, where: str) -> str:
        """HTTP 상태 판정. 재시도할 실패면 사유 문자열, 성공이면 ''. 그 밖은 예외."""
        status = response.status_code
        if status == 200:
            return ""
        # 가린 뒤에 자른다: 자르는 경계에 걸친 키 앞부분이 남지 않게
        text = self._redact(response.text)
        code, msg = _gateway_reason(text)
        detail = f"{where}: HTTP {status}" + (
            f" 사유코드 {code} {self._clip(msg, 300)}" if code else f": {self._clip(text, 500)}"
        )
        exhausted = response.headers.get("x-ratelimit-remaining", "").strip() == "0"
        if code in QUOTA_CODES or (status == 429 and (exhausted or "quota" in text.lower())):
            raise TagoQuotaExceeded(detail, status=status, code=code) from None
        if code in NOT_AUTHORIZED_CODES or status in (401, 403):
            raise TagoNotAuthorized(detail, status=status, code=code) from None
        if status in _RETRY_STATUS:
            return detail
        raise TagoError(detail, status=status, code=code) from None

    def _body(self, response: httpx.Response, where: str) -> dict[str, Any] | None:
        """200 응답의 body. 일시 오류 결과코드면 None(재시도). 그 밖의 오류는 예외."""
        text = self._redact(response.text)
        try:
            payload = response.json()
        except ValueError:
            # 게이트웨이는 200이어도 XML 오류 본문을 줄 수 있다
            code, msg = _gateway_reason(text)
            detail = f"{where}: JSON이 아닌 응답 " + (
                f"사유코드 {code} {self._clip(msg, 300)}" if code else self._clip(text, 300)
            )
            if code in QUOTA_CODES:
                raise TagoQuotaExceeded(detail, status=200, code=code) from None
            if code in NOT_AUTHORIZED_CODES:
                raise TagoNotAuthorized(detail, status=200, code=code) from None
            if code in RETRY_CODES:
                return None
            raise TagoError(detail, status=200, code=code) from None
        if not isinstance(payload, Mapping):
            raise TagoError(f"{where}: 응답이 객체가 아님")
        if "response" not in payload:
            code, msg = _gateway_reason(self._redact(json.dumps(payload, ensure_ascii=False)))
            detail = f"{where}: response 없음 " + (
                f"사유코드 {code} {self._clip(msg, 300)}"
                if code
                else self._clip(json.dumps(payload, ensure_ascii=False), 300)
            )
            if code in QUOTA_CODES:
                raise TagoQuotaExceeded(detail, status=200, code=code)
            if code in NOT_AUTHORIZED_CODES:
                raise TagoNotAuthorized(detail, status=200, code=code)
            raise TagoError(detail, status=200, code=code)
        resp = payload["response"] or {}
        header = resp.get("header") or {}
        code = str(header.get("resultCode", "")).strip()
        if code not in OK_CODES:
            detail = self._redact(f"{where}: 결과코드 {code} {header.get('resultMsg', '')}")
            if code in QUOTA_CODES:
                raise TagoQuotaExceeded(detail, status=200, code=code)
            if code in NOT_AUTHORIZED_CODES:
                raise TagoNotAuthorized(detail, status=200, code=code)
            if code in RETRY_CODES:
                return None
            raise TagoError(detail, status=200, code=code)
        body = resp.get("body")
        return dict(body) if isinstance(body, Mapping) else {}

    def fetch_all(
        self,
        service: str,
        operation: str,
        params: Mapping[str, str | int] | None = None,
        *,
        rows: int = DEFAULT_ROWS,
        max_pages: int = 1000,
    ) -> TagoResult:
        """totalCount까지 페이지를 넘겨 모든 항목을 받는다."""
        items: list[dict[str, Any]] = []
        page = 1
        total = 0
        while True:
            body = self.get_page(service, operation, params, page=page, rows=rows)
            total_raw = body.get("totalCount")
            page_items = normalize_items(body)
            if total_raw is None:
                if page == 1:  # getRouteInfoIem처럼 totalCount가 없는 단건 응답
                    return TagoResult(items=page_items, total_count=len(page_items), pages=1)
                raise TagoError(f"{operation}: {page}쪽 응답에 totalCount 없음")
            total = int(total_raw)
            items.extend(page_items)
            if len(items) >= total or not page_items:
                break
            if page >= max_pages:
                raise TagoError(f"{operation}: 최대 페이지 수({max_pages}) 초과")
            page += 1
        if len(items) != total:
            raise TagoError(
                f"{operation} {dict(params or {})}: 받은 항목 {len(items)}건 ≠ totalCount "
                f"{total}건 (조회 중 데이터가 바뀌었거나 응답이 잘림)"
            )
        return TagoResult(items=items, total_count=total, pages=page)


# ---------------------------------------------------------------------------
# 스냅샷
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    service: str
    operation: str
    city_code: str
    params: dict[str, Any]
    total_count: int
    items: list[dict[str, Any]]
    fetched_at: datetime
    path: Path | None = field(default=None, compare=False)

    def to_json(self) -> dict[str, Any]:
        return {
            "fetched_at": self.fetched_at.isoformat(),
            "service": self.service,
            "operation": self.operation,
            "city_code": self.city_code,
            "params": self.params,
            "total_count": self.total_count,
            "items": self.items,
        }


def _safe_part(value: str) -> str:
    if not _SAFE_PART_RE.fullmatch(value):
        raise ValueError(f"경로에 쓸 수 없는 값: {value!r}")
    return value


def snapshot_dir(
    raw_dir: Path, service: str, city_code: str, operation: str, key: str | None = None
) -> Path:
    path = raw_dir / _safe_part(service) / _safe_part(city_code) / _safe_part(operation)
    return path / _safe_part(key) if key is not None else path


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")


def write_snapshot(snapshot: Snapshot, raw_dir: Path, key: str | None = None) -> Path:
    if any(k.lower() == "servicekey" for k in snapshot.params):
        raise ValueError("스냅샷 params에 인증키를 넣을 수 없다")
    folder = snapshot_dir(raw_dir, snapshot.service, snapshot.city_code, snapshot.operation, key)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{_stamp(snapshot.fetched_at)}.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(snapshot.to_json(), ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)  # 중단돼도 반쯤 쓴 파일이 최신 스냅샷이 되지 않게
    return path


def read_snapshot(path: Path) -> Snapshot:
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data["items"]
    if len(items) != int(data["total_count"]):
        raise ValueError(f"{path}: 항목 {len(items)}건 ≠ total_count {data['total_count']}")
    return Snapshot(
        service=data["service"],
        operation=data["operation"],
        city_code=str(data["city_code"]),
        params=dict(data.get("params") or {}),
        total_count=int(data["total_count"]),
        items=items,
        fetched_at=datetime.fromisoformat(data["fetched_at"]),
        path=path,
    )


def latest_snapshot(
    raw_dir: Path, service: str, city_code: str, operation: str, key: str | None = None
) -> Snapshot | None:
    folder = snapshot_dir(raw_dir, service, city_code, operation, key)
    files = sorted(folder.glob("*.json")) if folder.is_dir() else []
    return read_snapshot(files[-1]) if files else None


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _fetch_snapshot(
    client: TagoClient,
    service: str,
    operation: str,
    city_code: str,
    params: Mapping[str, str | int],
    *,
    now: Callable[[], datetime] = _utcnow,
) -> Snapshot:
    result = client.fetch_all(service, operation, params)
    return Snapshot(
        service=service,
        operation=operation,
        city_code=city_code,
        params=dict(params),
        total_count=result.total_count,
        items=result.items,
        fetched_at=now(),
    )


# ---------------------------------------------------------------------------
# 수집 (이어받기)
# ---------------------------------------------------------------------------


@dataclass
class CollectReport:
    city_code: str
    routes: int = 0
    fetched_routes: int = 0
    reused_routes: int = 0
    route_list_reused: bool = False
    stops: int | None = None  # 정류소정보 서비스 (선택)
    notes: list[str] = field(default_factory=list)


def collect_city(
    client: TagoClient,
    city_code: str,
    raw_dir: Path = DEFAULT_RAW_DIR,
    *,
    refresh: bool = False,
    refresh_routes: bool = False,
    now: Callable[[], datetime] = _utcnow,
    progress: Callable[[str], None] | None = None,
) -> CollectReport:
    """도시의 노선 목록과 노선별 경유 정류소를 받는다. 스냅샷이 있는 노선은 건너뛴다.

    TagoQuotaExceeded는 그대로 올린다. 그때까지 받은 노선은 이미 스냅샷으로 저장돼 있다.
    """
    report = CollectReport(city_code=city_code)
    routes_snap = (
        None if refresh_routes else latest_snapshot(raw_dir, ROUTE_SERVICE, city_code, OP_ROUTES)
    )
    if routes_snap is None:
        routes_snap = _fetch_snapshot(
            client, ROUTE_SERVICE, OP_ROUTES, city_code, {"cityCode": city_code}, now=now
        )
        write_snapshot(routes_snap, raw_dir)
    else:
        report.route_list_reused = True
    route_ids = list(dict.fromkeys(str(r["routeid"]) for r in routes_snap.items))
    report.routes = len(route_ids)

    for i, route_id in enumerate(route_ids, 1):
        if not refresh and latest_snapshot(
            raw_dir, ROUTE_SERVICE, city_code, OP_ROUTE_STOPS, route_id
        ):
            report.reused_routes += 1
            continue
        snap = _fetch_snapshot(
            client,
            ROUTE_SERVICE,
            OP_ROUTE_STOPS,
            city_code,
            {"cityCode": city_code, "routeId": route_id},
            now=now,
        )
        write_snapshot(snap, raw_dir, route_id)
        report.fetched_routes += 1
        if progress is not None and report.fetched_routes % 25 == 0:
            progress(f"  {city_code}: {i}/{len(route_ids)} 노선 ({client.call_summary()})")
    return report


def collect_city_stops(
    client: TagoClient,
    city_code: str,
    raw_dir: Path = DEFAULT_RAW_DIR,
    *,
    now: Callable[[], datetime] = _utcnow,
) -> int | None:
    """정류소정보 서비스(선택). 승인 전이면 None을 돌려주고 아무것도 쓰지 않는다."""
    try:
        snap = _fetch_snapshot(
            client, STOP_SERVICE, OP_CITY_STOPS, city_code, {"cityCode": city_code}, now=now
        )
    except TagoNotAuthorized:
        return None
    write_snapshot(snap, raw_dir)
    return snap.total_count


def find_city_codes(client: TagoClient, names: Iterable[str]) -> dict[str, str]:
    """getCtyCodeList에서 이름(부분 일치)으로 도시 코드를 찾는다. {코드: 도시명}."""
    rows = client.fetch_all(ROUTE_SERVICE, OP_CITY_CODES).items
    wanted = list(names)
    return {
        str(r["citycode"]): str(r["cityname"])
        for r in rows
        if any(n in str(r.get("cityname", "")) for n in wanted)
    }


def _print(*parts: object) -> None:
    print(*parts, flush=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="TAGO 버스노선·경유 정류소 수집 (이어받기)")
    parser.add_argument(
        "--cities",
        nargs="*",
        default=list(DEFAULT_CITIES),
        help="도시 코드 (기본: 세종 12, 대전 25, 청주 33010)",
    )
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--refresh", action="store_true", help="경유 정류소 스냅샷이 있어도 다시")
    parser.add_argument("--refresh-routes", action="store_true", help="노선 목록을 다시 받기")
    parser.add_argument("--max-calls", type=int, default=None, help="이번 실행 호출 상한")
    parser.add_argument("--stops", action="store_true", help="정류소정보 서비스도 시도 (선택)")
    parser.add_argument("--list-cities", action="store_true", help="도시 코드만 찾아 출력")
    args = parser.parse_args(argv)

    try:
        client = TagoClient.from_env(max_calls=args.max_calls)
    except MissingServiceKeyError as exc:
        _print(f"오류: {exc}")
        return 3
    code = 0
    with client:
        try:
            if args.list_cities:
                for c, name in find_city_codes(client, ["세종", "대전", "청주"]).items():
                    _print(f"{c}\t{name}")
                return 0
            for city in args.cities:
                _print(f"[{city} {DEFAULT_CITIES.get(city, '')}] 수집")
                report = collect_city(
                    client,
                    city,
                    args.raw_dir,
                    refresh=args.refresh,
                    refresh_routes=args.refresh_routes,
                    progress=_print,
                )
                _print(
                    f"  노선 {report.routes}개 (새로 받음 {report.fetched_routes}, "
                    f"스냅샷 재사용 {report.reused_routes}"
                    + (", 노선 목록 재사용" if report.route_list_reused else "")
                    + ")"
                )
                if args.stops:
                    n = collect_city_stops(client, city, args.raw_dir)
                    _print(
                        "  정류소정보: 서비스 미승인(건너뜀)"
                        if n is None
                        else f"  정류소정보 {n}개"
                    )
        except TagoQuotaExceeded as exc:
            _print(f"중단: {exc}")
            _print("받은 스냅샷은 남아 있습니다. 한도가 풀리면 같은 명령으로 이어 받으세요.")
            code = 4
        except TagoError as exc:
            _print(f"API 오류: {exc}")
            code = 3
        finally:
            _print(client.call_summary())
    return code


if __name__ == "__main__":
    sys.exit(main())
