"""공공데이터포털 odcloud(api.odcloud.kr) 조회 클라이언트.

- 인증키: 생성할 때 주입하거나 ``from_env``가 ``.env``/환경 변수 DATA_GO_KR_SERVICE_KEY
  (디코딩 키)에서 읽는다. 키는 로그·예외·repr 어디에도 남기지 않는다. httpx 예외 메시지에는
  요청 URL(= 쿼리의 serviceKey)이 들어가므로, 모든 오류를 키를 지운 OdcloudError로 바꾸고
  원래 예외는 체인에서 끊는다(``from None``).
- 호출 간격: 요청 시작 사이를 ``min_interval``(기본 0.2초) 이상 띄운다.
- 재시도: 429·5xx·전송 오류(타임아웃·연결 실패)는 지수 백오프로 다시 시도한다.
  Retry-After 헤더가 숫자면 그 값을 따른다. 4xx(인증키 오류 등)는 바로 실패한다.
- 페이지: ``perPage`` 기본 1000. 명세에는 상한이 없지만 2026-12-04 실측에서
  getAPTSpsplyReqstStus는 perPage 5000·10000에 HTTP 200 + ``{"code": 0, "msg": "정상"}``
  (data 없음)을 돌려줬다. 그래서 1000을 쓰고, data가 없는 200 응답은 오류로 본다.
- 끝까지 받은 행 수가 응답의 matchCount(조건 조회)/totalCount와 다르면 오류다
  (페이지를 넘기는 사이 데이터가 바뀌었거나 응답이 잘린 것).
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import httpx

DEFAULT_BASE_URL = "https://api.odcloud.kr/api/"
ENV_KEY_NAME = "DATA_GO_KR_SERVICE_KEY"
DEFAULT_PER_PAGE = 1000
REDACTED = "***"

_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})


class OdcloudError(RuntimeError):
    """odcloud 조회 실패. 메시지에는 인증키가 없다."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class MissingServiceKeyError(OdcloudError):
    """인증키가 설정되지 않음."""


def redact(text: str, secret: str | None) -> str:
    """text에서 secret과 그 URL 인코딩 형태를 모두 지운다."""
    if not secret:
        return text
    for variant in {secret, quote(secret, safe=""), quote_plus(secret), quote(secret)}:
        if variant:
            text = text.replace(variant, REDACTED)
    return text


@dataclass(frozen=True)
class PagedResult:
    """한 엔드포인트·조건의 전체 행."""

    rows: list[dict[str, Any]]
    total_count: int  # 데이터셋 전체 행 수 (조건 무관)
    match_count: int  # 조건에 맞는 행 수 (조건이 없으면 total_count)
    pages: int
    per_page: int
    meta: dict[str, Any] = field(default_factory=dict)  # 첫 페이지 응답의 data 외 필드


class OdcloudClient:
    """odcloud REST 조회. ``http``·``sleep``·``clock``은 테스트에서 주입한다."""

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
        per_page: int = DEFAULT_PER_PAGE,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not service_key:
            raise MissingServiceKeyError(f"인증키가 비어 있음 ({ENV_KEY_NAME})")
        if min_interval < 0 or max_retries < 0 or per_page <= 0:
            raise ValueError("min_interval·max_retries는 0 이상, per_page는 양수여야 한다")
        self._key = service_key
        self._base_url = base_url if base_url.endswith("/") else base_url + "/"
        self._http = http or httpx.Client(timeout=timeout)
        self._owns_http = http is None
        self._min_interval = min_interval
        self._max_retries = max_retries
        self._backoff = backoff
        self._max_backoff = max_backoff
        self.per_page = per_page
        self._sleep = sleep
        self._clock = clock
        self._last_call: float | None = None
        self.requests_made = 0

    @classmethod
    def from_env(cls, env_file: str | Path | None = ".env", **kwargs: Any) -> OdcloudClient:
        """``.env``(있으면)와 환경 변수에서 인증키를 읽는다. 환경 변수가 우선한다."""
        key = os.environ.get(ENV_KEY_NAME)
        if not key and env_file is not None and Path(env_file).exists():
            from dotenv import dotenv_values

            key = dotenv_values(env_file).get(ENV_KEY_NAME)
        if not key:
            raise MissingServiceKeyError(
                f"{ENV_KEY_NAME}가 없습니다. .env에 공공데이터포털 디코딩 인증키를 넣으세요."
            )
        return cls(key.strip(), **kwargs)

    def __repr__(self) -> str:  # 키가 디버그 출력에 새지 않게
        return f"OdcloudClient(base_url={self._base_url!r}, service_key={REDACTED!r})"

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> OdcloudClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------

    def _redact(self, text: str) -> str:
        return redact(text, self._key)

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

    def get_page(
        self,
        endpoint: str,
        *,
        page: int,
        per_page: int,
        cond: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """한 페이지 응답(JSON 객체). cond는 {'HOUSE_MANAGE_NO::EQ': '2026000323'} 꼴."""
        params: dict[str, str | int] = {
            "page": page,
            "perPage": per_page,
            "returnType": "JSON",
        }
        for key, value in (cond or {}).items():
            params[f"cond[{key}]"] = value
        params["serviceKey"] = self._key
        url = self._base_url + endpoint.lstrip("/")
        where = f"{endpoint} page={page}"

        attempt = 0
        while True:
            self._wait_turn()
            self.requests_made += 1
            response: httpx.Response | None = None
            failure: str
            try:
                response = self._http.get(url, params=params)
            except httpx.TransportError as exc:
                failure = f"{where}: 전송 오류 {type(exc).__name__}: {self._redact(str(exc))}"
            except httpx.HTTPError as exc:  # 그 밖의 httpx 오류: 재시도하지 않는다
                raise OdcloudError(
                    f"{where}: HTTP 오류 {type(exc).__name__}: {self._redact(str(exc))}"
                ) from None
            else:
                status = response.status_code
                if status == 200:
                    return self._parse(response, where)
                body = self._redact(response.text)[:300]
                if status not in _RETRY_STATUS:
                    raise OdcloudError(f"{where}: HTTP {status}: {body}", status=status) from None
                failure = f"{where}: HTTP {status}: {body}"
            if attempt >= self._max_retries:
                raise OdcloudError(
                    f"{failure} (재시도 {self._max_retries}회 후 실패)",
                    status=None if response is None else response.status_code,
                ) from None
            self._sleep(self._retry_delay(attempt, response))
            attempt += 1

    def _parse(self, response: httpx.Response, where: str) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError:
            raise OdcloudError(
                f"{where}: JSON이 아닌 응답: {self._redact(response.text)[:300]}"
            ) from None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            # 예: perPage가 너무 크면 200 + {"code": 0, "msg": "정상"} (data 없음)
            shown = (
                {k: v for k, v in payload.items() if k != "data"}
                if isinstance(payload, dict)
                else type(payload).__name__
            )
            raise OdcloudError(
                f"{where}: 응답에 data 목록이 없음 ({self._redact(str(shown))[:300]}). "
                "perPage를 줄여 보세요."
            )
        return payload

    def fetch_all(
        self,
        endpoint: str,
        *,
        cond: Mapping[str, str] | None = None,
        per_page: int | None = None,
        max_pages: int = 10_000,
    ) -> PagedResult:
        """조건에 맞는 모든 행을 페이지를 넘기며 받는다."""
        per_page = per_page or self.per_page
        rows: list[dict[str, Any]] = []
        page = 1
        first_meta: dict[str, Any] = {}
        total = match = 0
        while True:
            payload = self.get_page(endpoint, page=page, per_page=per_page, cond=cond)
            if page == 1:
                first_meta = {k: v for k, v in payload.items() if k != "data"}
            total = int(payload.get("totalCount") or 0)
            match_raw = payload.get("matchCount")
            match = int(match_raw) if match_raw is not None else total
            data = payload["data"]
            rows.extend(data)
            if not data or len(rows) >= match:
                break
            if page >= max_pages:
                raise OdcloudError(f"{endpoint}: 최대 페이지 수({max_pages}) 초과")
            page += 1
        if len(rows) != match:
            raise OdcloudError(
                f"{endpoint}: 받은 행 {len(rows)}건 ≠ 응답의 matchCount {match}건 "
                "(조회 중 데이터가 바뀌었거나 응답이 잘림)"
            )
        return PagedResult(
            rows=rows,
            total_count=total,
            match_count=match,
            pages=page,
            per_page=per_page,
            meta=first_meta,
        )
