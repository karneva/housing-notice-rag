"""TAGO 클라이언트: 항목 정규화, 페이지, 재시도, 일일 한도 멈춤, 키 가림, 스냅샷 이어받기."""

from __future__ import annotations

import json
import traceback
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, quote_plus

import httpx
import pytest

from housing_rag.sources.tago import (
    OP_CITY_STOPS,
    OP_ROUTE_STOPS,
    OP_ROUTES,
    ROUTE_SERVICE,
    STOP_SERVICE,
    MissingServiceKeyError,
    Snapshot,
    TagoClient,
    TagoError,
    TagoNotAuthorized,
    TagoQuotaExceeded,
    collect_city,
    collect_city_stops,
    latest_snapshot,
    normalize_items,
    write_snapshot,
)

KEY = "Ab+Cd/Ef==TAGO-SECRET-123"


def assert_no_key(text: str) -> None:
    for variant in (KEY, quote(KEY, safe=""), quote_plus(KEY), "TAGO-SECRET-123"):
        assert variant not in text


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(handler, **kwargs):
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    fake = FakeClock()
    client = TagoClient(
        KEY,
        http=httpx.Client(transport=httpx.MockTransport(recording)),
        sleep=fake.sleep,
        clock=fake.clock,
        **kwargs,
    )
    return client, fake, seen


def ok(items, total=None, *, headers=None) -> httpx.Response:
    if isinstance(items, list) and not items:
        body_items: object = ""
    else:
        body_items = {"item": items}
    body = {"items": body_items, "numOfRows": 1000, "pageNo": 1}
    if total is not None:
        body["totalCount"] = total
    payload = {
        "response": {"header": {"resultCode": "00", "resultMsg": "NORMAL SERVICE."}, "body": body}
    }
    return httpx.Response(200, json=payload, headers=headers or {})


def result_code(code: str, msg: str = "ERR") -> httpx.Response:
    return httpx.Response(
        200, json={"response": {"header": {"resultCode": code, "resultMsg": msg}}}
    )


GATEWAY_XML = (
    "<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
    "<returnAuthMsg>{msg}</returnAuthMsg><returnReasonCode>{code}</returnReasonCode>"
    "</cmmMsgHeader></OpenAPI_ServiceResponse>"
)


# --- 항목 정규화 ---------------------------------------------------------------


def test_normalize_items_single_object_list_and_empty() -> None:
    assert normalize_items({"items": {"item": {"a": 1}}}) == [{"a": 1}]
    assert normalize_items({"items": {"item": [{"a": 1}, {"a": 2}]}}) == [{"a": 1}, {"a": 2}]
    assert normalize_items({"items": ""}) == []  # 결과 없음은 빈 문자열로 온다
    assert normalize_items({"items": None}) == []
    assert normalize_items({"items": {"item": ""}}) == []
    assert normalize_items({}) == []
    assert normalize_items(None) == []
    with pytest.raises(TagoError):
        normalize_items({"items": {"item": 3}})


def test_single_item_response_becomes_list() -> None:
    client, _, _ = make_client(lambda r: ok({"routeid": "R1"}, total=1))
    result = client.fetch_all(ROUTE_SERVICE, OP_ROUTES, {"cityCode": "12"})
    assert result.items == [{"routeid": "R1"}]
    assert result.total_count == 1


def test_route_info_without_total_count_is_single_page() -> None:
    client, _, seen = make_client(lambda r: ok({"routeid": "R1", "routeno": 661}))
    result = client.fetch_all(ROUTE_SERVICE, "getRouteInfoIem", {"routeId": "R1"})
    assert result.items == [{"routeid": "R1", "routeno": 661}]
    assert len(seen) == 1


# --- 페이지 ---------------------------------------------------------------------


def test_pages_until_total_count() -> None:
    total = 5

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["pageNo"])
        rows = int(request.url.params["numOfRows"])
        start = (page - 1) * rows
        items = [{"i": i} for i in range(start, min(start + rows, total))]
        return ok(items, total)

    client, _, seen = make_client(handler)
    result = client.fetch_all(ROUTE_SERVICE, OP_ROUTES, {"cityCode": "12"}, rows=2)
    assert [x["i"] for x in result.items] == [0, 1, 2, 3, 4]
    assert result.pages == 3
    assert [r.url.params["pageNo"] for r in seen] == ["1", "2", "3"]
    params = seen[0].url.params
    assert params["_type"] == "json" and params["cityCode"] == "12"
    assert client.calls[OP_ROUTES] == 3


def test_short_page_before_total_is_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["pageNo"])
        return ok([{"i": 0}, {"i": 1}] if page == 1 else [], 5)

    client, _, _ = make_client(handler)
    with pytest.raises(TagoError, match="totalCount"):
        client.fetch_all(ROUTE_SERVICE, OP_ROUTES, {"cityCode": "12"}, rows=2)


# --- 재시도·오류 분류 ------------------------------------------------------------


def test_retries_5xx_and_rate_limit_then_succeeds() -> None:
    responses = [
        httpx.Response(503, text="busy"),
        httpx.Response(429, text="API rate limit exceeded"),
        ok([{"a": 1}], 1),
    ]
    client, fake, seen = make_client(lambda r: responses.pop(0), backoff=1.0)
    assert client.fetch_all(ROUTE_SERVICE, OP_ROUTES).items == [{"a": 1}]
    assert len(seen) == 3
    assert 1.0 in fake.sleeps and 2.0 in fake.sleeps  # 지수 백오프


def test_transport_error_retried_and_redacted() -> None:
    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        raise httpx.ConnectError(f"connect failed for {request.url}", request=request)

    client, _, _ = make_client(handler, max_retries=2)
    with pytest.raises(TagoError) as info:
        client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    assert len(attempts) == 3
    assert_no_key(str(info.value))
    assert_no_key("".join(traceback.format_exception(info.value)))
    assert info.value.__cause__ is None


def test_client_errors_are_not_retried() -> None:
    client, _, seen = make_client(lambda r: httpx.Response(400, text=f"bad request {KEY}"))
    with pytest.raises(TagoError) as info:
        client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    assert len(seen) == 1
    assert info.value.status == 400
    assert_no_key(str(info.value))


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, text="x" * 490 + KEY),  # 500자 경계에 키가 걸침
        httpx.Response(200, text="y" * 290 + KEY),  # JSON 아님, 300자 경계
        httpx.Response(200, json={"z": "w" * 280 + KEY}),  # response 없음, 300자 경계
    ],
    ids=["http-400", "non-json", "no-response"],
)
def test_key_cut_at_truncation_boundary_is_still_redacted(response: httpx.Response) -> None:
    client, _, _ = make_client(lambda r: response)
    with pytest.raises(TagoError) as info:
        client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    message = str(info.value)
    assert_no_key(message)
    for n in range(4, len(KEY)):  # 잘린 키 앞부분도 남지 않아야 한다
        assert KEY[:n] not in message


ENCODED_KEYS = {
    "raw": KEY,
    "quote": quote(KEY, safe=""),
    "quote_plus": quote_plus(KEY),
    "quote_lower": quote(KEY, safe="").replace("%2B", "%2b").replace("%2F", "%2f"),
    "json_slash": KEY.replace("/", "\\/"),
}


def _boundary_responses() -> list:
    """(id, 응답, 잘리는 위치 근처에 놓인 키 형태). 키가 자르는 경계(500/300자)를 가로지른다."""
    cases = []
    for name, shown in ENCODED_KEYS.items():
        for offset in (1, len(shown) // 2, len(shown) - 1):
            cases += [
                pytest.param(
                    httpx.Response(400, text="x" * (500 - offset) + shown),
                    shown,
                    id=f"http400-{name}-{offset}",
                ),
                pytest.param(
                    httpx.Response(200, text="y" * (300 - offset) + shown),
                    shown,
                    id=f"nonjson-{name}-{offset}",
                ),
                pytest.param(
                    httpx.Response(
                        200,
                        text='{"z": "' + "w" * (300 - offset - 7) + shown + '"}',
                        headers={"content-type": "application/json"},
                    ),
                    shown,
                    id=f"noresponse-{name}-{offset}",
                ),
            ]
    return cases


@pytest.mark.parametrize(("response", "shown"), _boundary_responses())
def test_any_key_form_across_truncation_boundary_is_redacted(
    response: httpx.Response, shown: str
) -> None:
    client, _, _ = make_client(lambda r: response)
    with pytest.raises(TagoError) as info:
        client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    message = str(info.value)
    assert_no_key(message)
    for n in range(4, len(shown) + 1):  # 잘린 앞부분도 (어느 형태든) 남지 않는다
        assert shown[:n] not in message, (n, message[-60:])
    assert "*" in message  # 가린 표시(일부라도)가 남는다: 가린 뒤에 잘랐다


@pytest.mark.parametrize("name", list(ENCODED_KEYS))
def test_gateway_reason_message_is_redacted_before_truncation(name: str) -> None:
    shown = ENCODED_KEYS[name]
    body = (
        "<OpenAPI_ServiceResponse><cmmMsgHeader><errMsg>SERVICE ERROR</errMsg>"
        f"<returnAuthMsg>{'A' * 295}{shown}</returnAuthMsg>"
        "<returnReasonCode>99</returnReasonCode></cmmMsgHeader></OpenAPI_ServiceResponse>"
    )
    client, _, _ = make_client(lambda r: httpx.Response(400, text=body))
    with pytest.raises(TagoError) as info:
        client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    message = str(info.value)
    assert "사유코드 99" in message
    for n in range(4, len(shown) + 1):
        assert shown[:n] not in message


def test_server_echoed_url_with_cut_key_is_redacted() -> None:
    """서버가 요청 URL을 잘라 되돌려 주면 키 앞부분만 온다: serviceKey= 값 전체를 지운다."""
    from housing_rag.sources.tago import clip_redacted, redact_key

    echoed = f"GET /x?pageNo=1&serviceKey={quote(KEY, safe='')[:9]}"
    client, _, _ = make_client(lambda r: httpx.Response(400, text=echoed))
    with pytest.raises(TagoError) as info:
        client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    assert "serviceKey=***" in str(info.value)
    assert quote(KEY, safe="")[:9] not in str(info.value)
    # 순서: 가린 뒤에 자른다
    text = "a" * 10 + KEY
    assert clip_redacted(text, KEY, 15) == ("a" * 10 + "***")[:15]
    assert redact_key(text, None) == text  # 키가 없으면 그대로 (serviceKey= 규칙만)


def test_unregistered_key_403_is_not_authorized_without_retry() -> None:
    body = {
        "OpenAPI_ServiceResponse": {
            "cmmMsgHeader": {
                "errMsg": "SERVICE_KEY_IS_NOT_REGISTERED_ERROR",
                "returnAuthMsg": "등록되지 않은 서비스키",
                "returnReasonCode": "30",
            }
        }
    }
    client, _, seen = make_client(lambda r: httpx.Response(403, json=body))
    with pytest.raises(TagoNotAuthorized) as info:
        client.fetch_all(STOP_SERVICE, OP_CITY_STOPS, {"cityCode": "12"})
    assert len(seen) == 1
    assert info.value.code == "30"


def test_temporary_result_code_is_retried() -> None:
    responses = [result_code("05", "SERVICETIME_OUT"), ok([{"a": 1}], 1)]
    client, _, seen = make_client(lambda r: responses.pop(0))
    assert client.fetch_all(ROUTE_SERVICE, OP_ROUTES).items == [{"a": 1}]
    assert len(seen) == 2


# --- 일일 한도 --------------------------------------------------------------------


@pytest.mark.parametrize(
    "response",
    [
        result_code("22", "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR"),
        httpx.Response(
            200,
            text=GATEWAY_XML.format(
                code="22", msg="LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR"
            ),
        ),
        httpx.Response(429, text="API token quota exceeded"),
        # 본문에 'quota'가 없어도 일일 잔여가 0이면 한도 초과다
        httpx.Response(429, text="API rate limit exceeded", headers={"x-ratelimit-remaining": "0"}),
    ],
    ids=["json-code-22", "xml-code-22", "429-quota", "429-remaining-zero"],
)
def test_quota_errors_stop_without_retry(response: httpx.Response) -> None:
    client, fake, seen = make_client(lambda r: response)
    with pytest.raises(TagoQuotaExceeded):
        client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    assert len(seen) == 1
    assert fake.sleeps == []


def test_429_rate_limit_with_remaining_left_is_retried_not_quota() -> None:
    responses = [
        httpx.Response(
            429, text="API rate limit exceeded", headers={"x-ratelimit-remaining": "42"}
        ),
        ok([{"a": 1}], 1),
    ]
    client, fake, seen = make_client(lambda r: responses.pop(0))
    assert client.fetch_all(ROUTE_SERVICE, OP_ROUTES).items == [{"a": 1}]
    assert len(seen) == 2
    assert len(fake.sleeps) >= 1


def test_remaining_header_zero_stops_next_call_before_http() -> None:
    client, _, seen = make_client(
        lambda r: ok(
            [{"a": 1}], 1, headers={"x-ratelimit-remaining": "0", "x-ratelimit-limit": "10000"}
        )
    )
    client.fetch_all(ROUTE_SERVICE, OP_ROUTE_STOPS, {"routeId": "R1"})
    with pytest.raises(TagoQuotaExceeded, match="일일 한도"):
        client.fetch_all(ROUTE_SERVICE, OP_ROUTE_STOPS, {"routeId": "R2"})
    assert len(seen) == 1
    # 한도는 오퍼레이션별: 다른 오퍼레이션은 계속 부를 수 있다
    client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    assert len(seen) == 2
    assert "남은 한도 0/10000" in client.call_summary()


def test_max_calls_bounds_the_run() -> None:
    client, _, seen = make_client(lambda r: ok([{"a": 1}], 1), max_calls=2)
    client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    with pytest.raises(TagoQuotaExceeded, match="상한"):
        client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    assert len(seen) == 2
    assert client.total_calls == 2


# --- 호출 간격·키 ---------------------------------------------------------------


def test_min_interval_between_calls() -> None:
    client, fake, _ = make_client(lambda r: ok([{"a": 1}], 1), min_interval=0.2)
    client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    client.fetch_all(ROUTE_SERVICE, OP_ROUTES)
    assert fake.sleeps == [pytest.approx(0.2)]


def test_key_sent_but_never_shown() -> None:
    client, _, seen = make_client(lambda r: result_code("99", f"echo {KEY}"))
    with pytest.raises(TagoError) as info:
        client.fetch_all(ROUTE_SERVICE, OP_ROUTES, {"cityCode": "12"})
    assert seen[0].url.params["serviceKey"] == KEY
    assert_no_key(str(info.value))
    assert_no_key(repr(client))


def test_missing_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("DATA_GO_KR_SERVICE_KEY", raising=False)
    with pytest.raises(MissingServiceKeyError):
        TagoClient.from_env(tmp_path / "none.env")
    with pytest.raises(MissingServiceKeyError):
        TagoClient("")


# --- 스냅샷·이어받기 --------------------------------------------------------------


def test_snapshot_refuses_service_key_and_roundtrips(tmp_path: Path) -> None:
    at = datetime(2026, 12, 5, tzinfo=UTC)
    bad = Snapshot(ROUTE_SERVICE, OP_ROUTES, "12", {"serviceKey": KEY}, 0, [], at)
    with pytest.raises(ValueError):
        write_snapshot(bad, tmp_path)
    good = Snapshot(ROUTE_SERVICE, OP_ROUTES, "12", {"cityCode": "12"}, 1, [{"a": 1}], at)
    path = write_snapshot(good, tmp_path)
    assert path.parent == tmp_path / ROUTE_SERVICE / "12" / OP_ROUTES
    assert latest_snapshot(tmp_path, ROUTE_SERVICE, "12", OP_ROUTES) == good
    with pytest.raises(ValueError):
        write_snapshot(good, tmp_path, key="../escape")


class RouteApi:
    """노선 3개 도시. quota_after번째 경유 정류소 호출부터 한도 오류."""

    def __init__(self, quota_after: int | None = None) -> None:
        self.quota_after = quota_after
        self.station_calls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.rsplit("/", 1)[-1]
        if op == OP_ROUTES:
            return ok([{"routeid": f"R{i}", "routeno": i} for i in (1, 2, 3)], 3)
        self.station_calls += 1
        if self.quota_after is not None and self.station_calls > self.quota_after:
            return result_code("22", "LIMITED_NUMBER_OF_SERVICE_REQUESTS_EXCEEDS_ERROR")
        rid = request.url.params["routeId"]
        return ok({"nodeid": f"{rid}-S1", "nodeord": 1, "routeid": rid}, 1)


def test_collect_resumes_after_quota_stop(tmp_path: Path) -> None:
    api = RouteApi(quota_after=2)
    client, _, _ = make_client(api)
    with pytest.raises(TagoQuotaExceeded):
        collect_city(client, "12", tmp_path)
    folder = tmp_path / ROUTE_SERVICE / "12" / OP_ROUTE_STOPS
    assert sorted(p.name for p in folder.iterdir()) == ["R1", "R2"]  # 받은 만큼은 남는다

    api2 = RouteApi()
    client2, _, _ = make_client(api2)
    report = collect_city(client2, "12", tmp_path)
    assert report.route_list_reused
    assert (report.reused_routes, report.fetched_routes) == (2, 1)
    assert api2.station_calls == 1  # 이미 받은 노선은 다시 부르지 않는다
    assert client2.calls[OP_ROUTES] == 0

    for f in tmp_path.rglob("*.json"):
        text = f.read_text(encoding="utf-8")
        assert_no_key(text)
        assert "serviceKey" not in json.loads(text)["params"]


def test_optional_stop_service_skipped_when_not_authorized(tmp_path: Path) -> None:
    client, _, _ = make_client(
        lambda r: httpx.Response(
            403, text=GATEWAY_XML.format(code="30", msg="등록되지 않은 서비스키")
        )
    )
    assert collect_city_stops(client, "12", tmp_path) is None
    assert not any(tmp_path.rglob("*.json"))
