"""odcloud 클라이언트: 키 가림, 페이지 넘김, 재시도, 호출 간격."""

from __future__ import annotations

import traceback
from urllib.parse import quote, quote_plus

import httpx
import pytest

from housing_rag.sources.odcloud import (
    ENV_KEY_NAME,
    MissingServiceKeyError,
    OdcloudClient,
    OdcloudError,
    redact,
)

# 디코딩 키처럼 URL 인코딩이 필요한 문자를 넣는다
KEY = "Ab+Cd/Ef==SECRET-KEY-123"


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(handler, **kwargs) -> tuple[OdcloudClient, FakeClock, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    fake = FakeClock()
    client = OdcloudClient(
        KEY,
        http=httpx.Client(transport=httpx.MockTransport(recording)),
        sleep=fake.sleep,
        clock=fake.clock,
        **kwargs,
    )
    return client, fake, seen


def assert_no_key(text: str) -> None:
    for variant in (KEY, quote(KEY, safe=""), quote_plus(KEY), "SECRET-KEY-123"):
        assert variant not in text


def test_redact_removes_raw_and_url_encoded_forms() -> None:
    text = f"raw={KEY} enc={quote(KEY, safe='')} plus={quote_plus(KEY)}"
    assert_no_key(redact(text, KEY))
    assert redact("nothing", None) == "nothing"


def test_http_error_message_does_not_contain_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # 서버가 요청 URL(키 포함)을 그대로 되돌려 주는 최악의 경우
        return httpx.Response(401, text=f"invalid key for {request.url}")

    client, _, seen = make_client(handler)
    with pytest.raises(OdcloudError) as excinfo:
        client.get_page("svc/ep", page=1, per_page=10)
    assert excinfo.value.status == 401
    assert len(seen) == 1  # 4xx는 재시도하지 않는다
    assert KEY in str(seen[0].url.params["serviceKey"])  # 실제로는 키를 보냈다
    rendered = "".join(traceback.format_exception(excinfo.value))
    assert_no_key(rendered)
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


@pytest.mark.parametrize("status", [400, 200])
def test_key_cut_by_truncation_is_still_redacted(status: int) -> None:
    # 키가 300자 경계에 걸쳐도 앞부분이 남지 않아야 한다: 가린 뒤에 자른다
    body = "x" * 290 + KEY + " tail"

    client, _, _ = make_client(lambda r: httpx.Response(status, text=body))
    with pytest.raises(OdcloudError) as excinfo:
        client.get_page("svc/ep", page=1, per_page=10)
    message = str(excinfo.value)
    assert_no_key(message)
    assert KEY[:10] not in message


def test_transport_error_is_redacted_and_retried() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError(f"connection refused: {request.url}", request=request)

    client, fake, _ = make_client(handler, max_retries=2, backoff=0.5)
    with pytest.raises(OdcloudError) as excinfo:
        client.get_page("svc/ep", page=1, per_page=10)
    assert calls == 3  # 처음 + 재시도 2회
    rendered = "".join(traceback.format_exception(excinfo.value))
    assert_no_key(rendered)
    assert "ConnectError" in str(excinfo.value)
    assert [s for s in fake.sleeps if s >= 0.5] == [0.5, 1.0]  # 지수 백오프


def test_retries_429_and_5xx_then_succeeds() -> None:
    responses = [
        httpx.Response(503, text="busy"),
        httpx.Response(429, headers={"Retry-After": "3"}, text="slow down"),
        httpx.Response(200, json={"data": [{"a": 1}], "totalCount": 1, "matchCount": 1}),
    ]

    client, fake, seen = make_client(lambda r: responses.pop(0), backoff=1.0)
    payload = client.get_page("svc/ep", page=1, per_page=10)
    assert payload["data"] == [{"a": 1}]
    assert len(seen) == 3
    assert 1.0 in fake.sleeps  # 503: 백오프 1초
    assert 3.0 in fake.sleeps  # 429: Retry-After 3초
    assert client.requests_made == 3


def test_200_without_data_is_an_error() -> None:
    # 실측: perPage가 너무 크면 200 + {"code": 0, "msg": "정상"}
    client, _, _ = make_client(lambda r: httpx.Response(200, json={"code": 0, "msg": "정상"}))
    with pytest.raises(OdcloudError, match="data"):
        client.get_page("svc/ep", page=1, per_page=10000)


def test_min_interval_between_calls() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [], "totalCount": 0})

    client, fake, _ = make_client(handler, min_interval=0.2)
    client.get_page("svc/ep", page=1, per_page=10)
    fake.now += 0.05  # 0.05초 뒤 다음 호출
    client.get_page("svc/ep", page=2, per_page=10)
    assert fake.sleeps == [pytest.approx(0.15)]


def test_fetch_all_paginates_until_match_count() -> None:
    rows = [{"i": i} for i in range(2500)]

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        per = int(request.url.params["perPage"])
        assert request.url.params["returnType"] == "JSON"
        assert request.url.params["cond[HOUSE_MANAGE_NO::EQ]"] == "2026000323"
        chunk = rows[(page - 1) * per : page * per]
        return httpx.Response(
            200,
            json={
                "currentCount": len(chunk),
                "matchCount": len(rows),
                "page": page,
                "perPage": per,
                "totalCount": 56540,
                "data": chunk,
            },
        )

    client, _, seen = make_client(handler)
    result = client.fetch_all("svc/ep", cond={"HOUSE_MANAGE_NO::EQ": "2026000323"})
    assert [int(r.url.params["page"]) for r in seen] == [1, 2, 3]
    assert result.rows == rows
    assert (result.match_count, result.total_count, result.pages, result.per_page) == (
        2500,
        56540,
        3,
        1000,
    )


def test_fetch_all_fails_when_rows_do_not_match_count() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        data = [{"i": 1}] if page == 1 else []
        return httpx.Response(200, json={"data": data, "totalCount": 5, "matchCount": 5})

    client, _, _ = make_client(handler)
    with pytest.raises(OdcloudError, match="matchCount"):
        client.fetch_all("svc/ep", per_page=1)


def test_from_env_and_repr(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.delenv(ENV_KEY_NAME, raising=False)
    with pytest.raises(MissingServiceKeyError):
        OdcloudClient.from_env(tmp_path / "missing.env")
    env = tmp_path / ".env"
    env.write_text(f"{ENV_KEY_NAME}={KEY}\n", encoding="utf-8")
    client = OdcloudClient.from_env(env)
    assert_no_key(repr(client))
    client.close()
