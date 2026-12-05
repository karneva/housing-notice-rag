"""KOSIS(국가통계포털) 공유서비스 OpenAPI 클라이언트.

- 자료 조회: ``statisticsParameterData.do?method=getList`` (통계표 ID·항목·분류값·시점 지정).
- 메타 조회: ``statisticsData.do?method=getMeta`` (type=TBL 표 이름, ITM 항목·분류, PRD 수록
  시점). 메타 응답은 키에 따옴표가 없는 자바스크립트 객체 꼴이라 parse_lenient_json으로 읽는다.
- 인증키: 주입하거나 ``from_env``가 환경 변수/``.env``의 KOSIS_API_KEY에서 읽는다. 키는 로그·
  예외·repr·스냅샷 어디에도 남기지 않는다. 오류 문장은 **키를 지운 뒤에** 자른다(잘린 키
  조각이 남지 않게). httpx 예외 메시지에는 요청 URL(= apiKey)이 들어가므로 원래 예외는
  체인에서 끊는다(``from None``).
- 인코딩: content-type은 UTF-8이라고 하지만 EUC-KR(CP949) 본문이 올 수 있다. 선언된
  charset이 EUC-KR 계열이면 CP949로, 아니면 UTF-8(BOM 허용)로 읽고 실패하면 CP949로 읽는다.
- 호출 간격: 요청 시작 사이를 ``min_interval``(기본 1초) 이상 띄운다. 429·5xx·전송 오류는
  지수 백오프로 재시도하고(Retry-After가 숫자면 따른다), 다른 4xx는 바로 실패한다.
- KOSIS 오류는 HTTP 200 + ``{"err": "<코드>", "errMsg": "..."}``로 온다. 코드 30(조회 결과
  없음)은 빈 목록, 그 밖의 코드는 KosisError. 50(서버 오류)은 재시도한다.
- 원값 스냅샷: data/raw/kosis/<tblId>/<itmId>_<시작>-<끝>_<수집시각>.json
  (fetched_at, 요청 조건(인증키 제외), 행 수, 원본 행 그대로).
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import httpx

DATA_URL = "https://kosis.kr/openapi/Param/statisticsParameterData.do"
META_URL = "https://kosis.kr/openapi/statisticsData.do"
ENV_KEY_NAME = "KOSIS_API_KEY"
DEFAULT_RAW_DIR = Path("data/raw/kosis")
REDACTED = "***"
MAX_ERROR_CHARS = 300

_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
# KOSIS 오류 코드 (OpenAPI 개발 가이드). 30은 오류가 아니라 '결과 없음'.
NO_DATA_CODE = "30"
_RETRY_CODES = frozenset({"50"})
_EUC_KR_CHARSETS = frozenset({"euc-kr", "euc_kr", "euckr", "cp949", "ms949", "ks_c_5601-1987"})


class KosisError(RuntimeError):
    """KOSIS 조회 실패. 메시지에는 인증키가 없다."""

    def __init__(self, message: str, *, code: str | None = None, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


class MissingKosisKeyError(KosisError):
    """인증키가 설정되지 않음."""


def redact(text: str, secret: str | None) -> str:
    """text에서 secret과 그 URL 인코딩 형태를 모두 지운다."""
    if not secret:
        return text
    for variant in sorted(
        {secret, quote(secret, safe=""), quote_plus(secret), quote(secret)}, key=len, reverse=True
    ):
        if variant:
            text = text.replace(variant, REDACTED)
    return text


def safe_excerpt(text: str, secret: str | None, limit: int = MAX_ERROR_CHARS) -> str:
    """키를 먼저 지우고 그다음 자른다 (자르고 지우면 잘린 키 조각이 남을 수 있다)."""
    return redact(text, secret)[:limit]


def _declared_charset(content_type: str | None) -> str | None:
    if not content_type:
        return None
    m = re.search(r"charset\s*=\s*\"?([\w.:-]+)", content_type, re.I)
    return m.group(1).lower() if m else None


def decode_body(raw: bytes, content_type: str | None = None) -> str:
    """응답 바이트 → 문자열. EUC-KR 선언이면 CP949, 아니면 UTF-8(BOM 허용) → 실패 시 CP949.

    CP949는 EUC-KR의 상위 집합이라 EUC-KR 본문도 읽는다. 둘 다 실패하면 KosisError.
    """
    charset = _declared_charset(content_type)
    order = ("cp949", "utf-8-sig") if charset in _EUC_KR_CHARSETS else ("utf-8-sig", "cp949")
    for encoding in order:
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise KosisError(f"응답을 UTF-8·CP949 어느 쪽으로도 읽을 수 없음 (charset={charset})")


_BARE_KEY = re.compile(r"([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)\s*:")


def parse_lenient_json(text: str) -> Any:
    """JSON. 실패하면 따옴표 없는 키({ORG_ID:"101"})에 따옴표를 붙여 다시 읽는다 (getMeta 응답)."""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # 문자열 값 안의 '{x:' 같은 글자를 건드리지 않도록 문자열 밖에서만 바꾼다.
    parts = re.split(r'("(?:\\.|[^"\\])*")', text)
    fixed = "".join(p if i % 2 else _BARE_KEY.sub(r'\1"\2":', p) for i, p in enumerate(parts))
    return json.loads(fixed)


class KosisClient:
    """KOSIS OpenAPI 조회. ``http``·``sleep``·``clock``은 테스트에서 주입한다."""

    def __init__(
        self,
        api_key: str,
        *,
        http: httpx.Client | None = None,
        data_url: str = DATA_URL,
        meta_url: str = META_URL,
        min_interval: float = 1.0,
        max_retries: int = 3,
        backoff: float = 2.0,
        max_backoff: float = 60.0,
        timeout: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not api_key:
            raise MissingKosisKeyError(f"인증키가 비어 있음 ({ENV_KEY_NAME})")
        if min_interval < 0 or max_retries < 0:
            raise ValueError("min_interval·max_retries는 0 이상이어야 한다")
        self._key = api_key
        self._http = http or httpx.Client(timeout=timeout)
        self._owns_http = http is None
        self._data_url = data_url
        self._meta_url = meta_url
        self._min_interval = min_interval
        self._max_retries = max_retries
        self._backoff = backoff
        self._max_backoff = max_backoff
        self._sleep = sleep
        self._clock = clock
        self._last_call: float | None = None
        self.requests_made = 0

    @classmethod
    def from_env(cls, env_file: str | Path | None = ".env", **kwargs: Any) -> KosisClient:
        """환경 변수(우선)와 ``.env``에서 인증키를 읽는다."""
        key = os.environ.get(ENV_KEY_NAME)
        if not key and env_file is not None and Path(env_file).exists():
            from dotenv import dotenv_values

            key = dotenv_values(env_file).get(ENV_KEY_NAME)
        if not key:
            raise MissingKosisKeyError(
                f"{ENV_KEY_NAME}가 없습니다. .env에 KOSIS 인증키를 넣으세요."
            )
        return cls(key.strip(), **kwargs)

    def __repr__(self) -> str:  # 키가 디버그 출력에 새지 않게
        return f"KosisClient(data_url={self._data_url!r}, api_key={REDACTED!r})"

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> KosisClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------

    def _excerpt(self, text: str) -> str:
        return safe_excerpt(text, self._key)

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

    def _get(self, url: str, params: Mapping[str, str], where: str) -> Any:
        """요청 하나(재시도 포함) → 읽은 JSON 값. KOSIS 오류 객체도 그대로 돌려준다."""
        full = {**params, "apiKey": self._key}
        attempt = 0
        while True:
            self._wait_turn()
            self.requests_made += 1
            response: httpx.Response | None = None
            try:
                response = self._http.get(url, params=full)
            except httpx.TransportError as exc:
                failure = f"{where}: 전송 오류 {type(exc).__name__}: {self._excerpt(str(exc))}"
            except httpx.HTTPError as exc:
                raise KosisError(
                    f"{where}: HTTP 오류 {type(exc).__name__}: {self._excerpt(str(exc))}"
                ) from None
            else:
                status = response.status_code
                body = decode_body(response.content, response.headers.get("content-type"))
                if status == 200:
                    try:
                        payload = parse_lenient_json(body)
                    except json.JSONDecodeError:
                        raise KosisError(
                            f"{where}: JSON이 아닌 응답: {self._excerpt(body)}"
                        ) from None
                    code = _error_code(payload)
                    if code is None or code not in _RETRY_CODES:
                        return payload
                    failure = f"{where}: KOSIS 오류 {code}: {self._excerpt(str(payload))}"
                elif status not in _RETRY_STATUS:
                    raise KosisError(
                        f"{where}: HTTP {status}: {self._excerpt(body)}", status=status
                    ) from None
                else:
                    failure = f"{where}: HTTP {status}: {self._excerpt(body)}"
            if attempt >= self._max_retries:
                raise KosisError(
                    f"{failure} (재시도 {self._max_retries}회 후 실패)",
                    status=None if response is None else response.status_code,
                ) from None
            self._sleep(self._retry_delay(attempt, response))
            attempt += 1

    def parameter_data(
        self,
        *,
        org_id: str,
        tbl_id: str,
        itm_ids: Sequence[str],
        obj_l1: Sequence[str],
        prd_se: str,
        start: str,
        end: str,
    ) -> list[dict[str, Any]]:
        """통계표 자료 (행 목록). 결과 없음(오류 코드 30)은 빈 목록, 다른 오류는 KosisError."""
        params = data_request(
            org_id=org_id,
            tbl_id=tbl_id,
            itm_ids=itm_ids,
            obj_l1=obj_l1,
            prd_se=prd_se,
            start=start,
            end=end,
        )
        where = f"{org_id}/{tbl_id} {'+'.join(itm_ids)} {start}-{end}"
        payload = self._get(self._data_url, params, where)
        code = _error_code(payload)
        if code == NO_DATA_CODE:
            return []
        if code is not None:
            raise KosisError(
                f"{where}: KOSIS 오류 {code}: {self._excerpt(_error_message(payload))}", code=code
            )
        if not isinstance(payload, list) or not all(isinstance(r, dict) for r in payload):
            raise KosisError(f"{where}: 행 목록이 아닌 응답: {self._excerpt(str(payload))}")
        return payload

    def meta(self, *, org_id: str, tbl_id: str, meta_type: str) -> list[dict[str, Any]]:
        """통계표 메타 (type: TBL·ITM·PRD 등)."""
        where = f"{org_id}/{tbl_id} meta {meta_type}"
        payload = self._get(
            self._meta_url,
            {
                "method": "getMeta",
                "type": meta_type,
                "orgId": org_id,
                "tblId": tbl_id,
                "format": "json",
            },
            where,
        )
        code = _error_code(payload)
        if code is not None:
            raise KosisError(
                f"{where}: KOSIS 오류 {code}: {self._excerpt(_error_message(payload))}", code=code
            )
        if not isinstance(payload, list):
            raise KosisError(f"{where}: 목록이 아닌 응답: {self._excerpt(str(payload))}")
        return payload

    def latest_period(self, *, org_id: str, tbl_id: str, prd_se: str = "M") -> str:
        """수록 시점 메타(PRD)의 마지막 시점. 월이면 'YYYYMM'."""
        label = {"M": "월", "Q": "분기", "Y": "년"}.get(prd_se, prd_se)
        for item in self.meta(org_id=org_id, tbl_id=tbl_id, meta_type="PRD"):
            if item.get("PRD_SE") in (label, prd_se):
                return str(item["END_PRD_DE"]).replace(".", "")
        raise KosisError(f"{org_id}/{tbl_id}: 수록 시점 메타에 {label} 주기가 없음")


def data_request(
    *,
    org_id: str,
    tbl_id: str,
    itm_ids: Sequence[str],
    obj_l1: Sequence[str],
    prd_se: str,
    start: str,
    end: str,
) -> dict[str, str]:
    """statisticsParameterData 요청 조건 (인증키 제외). 스냅샷에도 이대로 남긴다."""
    if not itm_ids or not obj_l1:
        raise ValueError("itm_ids·obj_l1은 비어 있으면 안 된다")
    return {
        "method": "getList",
        "orgId": org_id,
        "tblId": tbl_id,
        "itmId": "+".join(itm_ids) + "+",
        "objL1": "+".join(obj_l1) + "+",
        "format": "json",
        "jsonVD": "Y",
        "prdSe": prd_se,
        "startPrdDe": start,
        "endPrdDe": end,
    }


def _error_code(payload: Any) -> str | None:
    if isinstance(payload, dict) and "err" in payload:
        return str(payload["err"])
    return None


def _error_message(payload: Any) -> str:
    return str(payload.get("errMsg", "")) if isinstance(payload, dict) else ""


# ---------------------------------------------------------------------------
# 원값 스냅샷
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class KosisSnapshot:
    tbl_id: str
    fetched_at: str
    request: dict[str, str]  # 인증키 제외
    rows: list[dict[str, Any]]
    path: Path | None = None


def _stamp(fetched_at: str) -> str:
    return re.sub(r"[^0-9TZ]", "", fetched_at.replace("+00:00", "Z"))


def snapshot_dir(raw_dir: Path, tbl_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_]+", tbl_id):
        raise ValueError(f"통계표 ID 형식 오류: {tbl_id!r}")
    return raw_dir / tbl_id


def write_snapshot(snapshot: KosisSnapshot, raw_dir: Path = DEFAULT_RAW_DIR) -> KosisSnapshot:
    """원자적으로 쓴다(임시 파일 → 이름 바꾸기). 요청 조건에 인증키가 있으면 거부한다."""
    if any(k.lower() == "apikey" for k in snapshot.request):
        raise ValueError("스냅샷 요청 조건에 인증키를 넣지 않는다")
    folder = snapshot_dir(raw_dir, snapshot.tbl_id)
    folder.mkdir(parents=True, exist_ok=True)
    itm = re.sub(r"[^A-Za-z0-9]+", "-", snapshot.request.get("itmId", "")).strip("-")
    name = (
        f"{itm}_{snapshot.request.get('startPrdDe')}-{snapshot.request.get('endPrdDe')}_"
        f"{_stamp(snapshot.fetched_at)}.json"
    )
    path = folder / name
    body = {
        "fetched_at": snapshot.fetched_at,
        "request": snapshot.request,
        "row_count": len(snapshot.rows),
        "rows": snapshot.rows,
    }
    tmp = path.with_suffix(".json.part")
    tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return KosisSnapshot(
        snapshot.tbl_id, snapshot.fetched_at, snapshot.request, snapshot.rows, path
    )


def read_snapshot(path: Path) -> KosisSnapshot:
    body = json.loads(path.read_text(encoding="utf-8"))
    request = {str(k): str(v) for k, v in body["request"].items()}
    rows = body["rows"]
    if body.get("row_count") is not None and int(body["row_count"]) != len(rows):
        raise KosisError(f"{path}: row_count {body['row_count']} ≠ 행 {len(rows)}")
    tbl_id = request.get("tblId", path.parent.name)
    return KosisSnapshot(tbl_id, body["fetched_at"], request, rows, path)


def latest_snapshot(raw_dir: Path, tbl_id: str, itm_id: str) -> KosisSnapshot | None:
    """그 표·항목의 가장 최근 스냅샷 (파일 이름의 수집 시각 기준)."""
    folder = snapshot_dir(raw_dir, tbl_id)
    if not folder.is_dir():
        return None
    found = sorted(folder.glob(f"{itm_id}_*.json"), key=lambda p: p.stem.rsplit("_", 1)[-1])
    return read_snapshot(found[-1]) if found else None


def fetch_snapshot(
    client: KosisClient,
    *,
    org_id: str,
    tbl_id: str,
    itm_ids: Sequence[str],
    obj_l1: Sequence[str],
    prd_se: str,
    start: str,
    end: str,
    raw_dir: Path = DEFAULT_RAW_DIR,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> KosisSnapshot:
    """자료를 받아 원값 스냅샷으로 저장한다."""
    fetched_at = now().astimezone(UTC).isoformat()
    rows = client.parameter_data(
        org_id=org_id,
        tbl_id=tbl_id,
        itm_ids=itm_ids,
        obj_l1=obj_l1,
        prd_se=prd_se,
        start=start,
        end=end,
    )
    request = data_request(
        org_id=org_id,
        tbl_id=tbl_id,
        itm_ids=itm_ids,
        obj_l1=obj_l1,
        prd_se=prd_se,
        start=start,
        end=end,
    )
    return write_snapshot(KosisSnapshot(tbl_id, fetched_at, request, rows), raw_dir)
