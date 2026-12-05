"""KOSIS 클라이언트: 키 가림(가린 뒤 자르기), 재시도, 호출 간격, 오류 코드, 인코딩, 스냅샷."""

from __future__ import annotations

import json
import traceback
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, quote_plus

import httpx
import pytest

from housing_rag.sources.kosis import (
    ENV_KEY_NAME,
    KosisClient,
    KosisError,
    KosisSnapshot,
    MissingKosisKeyError,
    data_request,
    decode_body,
    fetch_snapshot,
    latest_snapshot,
    parse_lenient_json,
    read_snapshot,
    redact,
    safe_excerpt,
    write_snapshot,
)

KEY = "Kq+Zx/Yw==SECRET-KOSIS-456"
DATA = Path(__file__).parent / "data" / "kosis"
POP_FIXTURE = next((DATA / "DT_1B040A3").glob("T20_*.json"))


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_client(handler, **kwargs) -> tuple[KosisClient, FakeClock, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    fake = FakeClock()
    client = KosisClient(
        KEY,
        http=httpx.Client(transport=httpx.MockTransport(recording)),
        sleep=fake.sleep,
        clock=fake.clock,
        **kwargs,
    )
    return client, fake, seen


def assert_no_key(text: str) -> None:
    for variant in (KEY, quote(KEY, safe=""), quote_plus(KEY), "SECRET-KOSIS-456"):
        assert variant not in text


def fixture_rows() -> list[dict]:
    return json.loads(POP_FIXTURE.read_text(encoding="utf-8"))["rows"]


def query(client: KosisClient) -> list[dict]:
    return client.parameter_data(
        org_id="101",
        tbl_id="DT_1B040A3",
        itm_ids=("T20",),
        obj_l1=("11", "36"),
        prd_se="M",
        start="202605",
        end="202607",
    )


# ---------------------------------------------------------------------------
# 키 가림
# ---------------------------------------------------------------------------


def test_redact_removes_raw_and_url_encoded_forms() -> None:
    text = f"raw={KEY} enc={quote(KEY, safe='')} plus={quote_plus(KEY)}"
    assert_no_key(redact(text, KEY))
    assert redact("nothing", None) == "nothing"


def test_excerpt_masks_before_truncating() -> None:
    # 키가 자르는 경계에 걸쳐도 앞 조각이 남지 않는다
    text = "x" * 290 + KEY + " tail"
    out = safe_excerpt(text, KEY, limit=300)
    assert_no_key(out)
    assert KEY[:8] not in out
    # 거꾸로(자른 뒤 가리기) 하면 조각이 남는다는 것을 확인해 테스트가 의미 있음을 보인다
    assert KEY[:8] in redact(text[:300], KEY)


@pytest.mark.parametrize("status", [401, 200])
def test_error_messages_never_contain_the_key(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # 서버가 요청 URL(키 포함)을 되돌려 주고, 키가 300자 경계에 걸치는 최악의 경우
        return httpx.Response(status, text="x" * 280 + f"bad {request.url} end")

    client, _, seen = make_client(handler)
    with pytest.raises(KosisError) as excinfo:
        query(client)
    assert seen[0].url.params["apiKey"] == KEY  # 실제로는 키를 보냈다
    rendered = "".join(traceback.format_exception(excinfo.value))
    assert_no_key(rendered)
    assert excinfo.value.__cause__ is None
    assert "KosisClient" in repr(client) and KEY not in repr(client)


def test_transport_error_is_redacted_and_retried_with_backoff() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError(f"refused: {request.url}", request=request)

    client, fake, _ = make_client(handler, max_retries=2, backoff=0.5, min_interval=0)
    with pytest.raises(KosisError) as excinfo:
        query(client)
    assert calls == 3
    assert_no_key("".join(traceback.format_exception(excinfo.value)))
    assert fake.sleeps == [0.5, 1.0]


def test_retries_429_5xx_and_kosis_server_error_then_succeeds() -> None:
    rows = fixture_rows()
    responses = [
        httpx.Response(503, text="busy"),
        httpx.Response(429, headers={"Retry-After": "7"}, text="slow"),
        httpx.Response(200, json={"err": "50", "errMsg": "서버오류"}),
        httpx.Response(200, json=rows),
    ]
    client, fake, seen = make_client(lambda r: responses.pop(0), backoff=1.0, min_interval=0)
    assert query(client) == rows
    assert len(seen) == 4 and client.requests_made == 4
    assert fake.sleeps == [1.0, 7.0, 4.0]


def test_min_interval_spaces_requests() -> None:
    client, fake, _ = make_client(lambda r: httpx.Response(200, json=[]), min_interval=1.5)
    query(client)
    query(client)
    assert fake.sleeps == [1.5]


def test_no_data_code_is_empty_and_other_codes_raise() -> None:
    client, _, _ = make_client(
        lambda r: httpx.Response(200, json={"err": "30", "errMsg": "조회결과 없음"})
    )
    assert query(client) == []
    client, _, seen = make_client(
        lambda r: httpx.Response(200, json={"err": "31", "errMsg": "조회건수 초과"})
    )
    with pytest.raises(KosisError) as excinfo:
        query(client)
    assert excinfo.value.code == "31" and len(seen) == 1  # 재시도하지 않는다


def test_request_parameters() -> None:
    client, _, seen = make_client(lambda r: httpx.Response(200, json=[]))
    query(client)
    params = seen[0].url.params
    assert params["method"] == "getList"
    assert params["tblId"] == "DT_1B040A3" and params["orgId"] == "101"
    assert params["itmId"] == "T20+" and params["objL1"] == "11+36+"
    assert params["prdSe"] == "M" and params["startPrdDe"] == "202605"
    assert params["format"] == "json" and params["jsonVD"] == "Y"


def test_from_env_reads_dotenv_and_requires_key(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv(ENV_KEY_NAME, raising=False)
    env = tmp_path / ".env"
    env.write_text(f"{ENV_KEY_NAME}={KEY}\n", encoding="utf-8")
    client = KosisClient.from_env(env)
    assert KEY not in repr(client)
    client.close()
    with pytest.raises(MissingKosisKeyError):
        KosisClient.from_env(tmp_path / "missing.env")


# ---------------------------------------------------------------------------
# 인코딩·메타
# ---------------------------------------------------------------------------


def test_cp949_body_labelled_utf8_is_decoded() -> None:
    rows = fixture_rows()
    body = json.dumps(rows, ensure_ascii=False).encode("cp949")
    client, _, _ = make_client(
        lambda r: httpx.Response(
            200, content=body, headers={"content-type": "text/html;charset=UTF-8"}
        )
    )
    got = query(client)
    assert got == rows
    assert {r["C1_NM"] for r in got} >= {"세종특별자치시", "전남광주통합특별시"}


@pytest.mark.parametrize(
    ("raw", "content_type"),
    [
        ("행정구역".encode("euc-kr"), "text/html; charset=EUC-KR"),
        ("행정구역".encode("cp949"), None),
        ("﻿행정구역".encode(), "application/json; charset=utf-8"),
        ("행정구역".encode(), None),
    ],
)
def test_decode_body(raw: bytes, content_type: str | None) -> None:
    assert decode_body(raw, content_type) == "행정구역"


def test_lenient_json_reads_meta_with_bare_keys() -> None:
    # 실제 getMeta(type=TBL·PRD) 응답 꼴: 키에 따옴표가 없다
    text = (
        '[{TBL_NM_ENG:"Resident Population by City, County, and District",'
        'TBL_NM:"행정구역(시군구)별, 성별 인구수"}]'
    )
    assert parse_lenient_json(text)[0]["TBL_NM"] == "행정구역(시군구)별, 성별 인구수"
    # 문자열 값 안의 '{x:' 꼴은 건드리지 않는다
    assert parse_lenient_json('[{A:"{b: 1}"}]') == [{"A": "{b: 1}"}]


def test_latest_period_from_prd_meta() -> None:
    meta = (
        '[{PRD_SE:"월",STRT_PRD_DE:"1970.01",END_PRD_DE:"2026.10"},'
        '{PRD_SE:"년",STRT_PRD_DE:"1970",END_PRD_DE:"2025"}]'
    )
    client, _, seen = make_client(lambda r: httpx.Response(200, text=meta))
    assert client.latest_period(org_id="101", tbl_id="DT_1B26001_A01") == "202610"
    assert seen[0].url.params["method"] == "getMeta" and seen[0].url.params["type"] == "PRD"


# ---------------------------------------------------------------------------
# 스냅샷
# ---------------------------------------------------------------------------


def test_fetch_snapshot_writes_rows_without_key(tmp_path) -> None:
    rows = fixture_rows()
    client, _, _ = make_client(lambda r: httpx.Response(200, json=rows))
    snap = fetch_snapshot(
        client,
        org_id="101",
        tbl_id="DT_1B040A3",
        itm_ids=("T20",),
        obj_l1=("11",),
        prd_se="M",
        start="202605",
        end="202607",
        raw_dir=tmp_path,
        now=lambda: datetime(2026, 12, 5, 3, 0, tzinfo=UTC),
    )
    assert snap.path is not None and snap.path.parent == tmp_path / "DT_1B040A3"
    assert snap.path.name == "T20_202605-202607_20261205T030000Z.json"
    text = snap.path.read_text(encoding="utf-8")
    assert_no_key(text)
    assert "apiKey" not in text
    again = read_snapshot(snap.path)
    assert again.rows == rows and again.request["tblId"] == "DT_1B040A3"
    assert latest_snapshot(tmp_path, "DT_1B040A3", "T20").path == snap.path
    assert latest_snapshot(tmp_path, "DT_1B040A3", "T2") is None  # T20과 섞이지 않는다


def test_write_snapshot_refuses_key_in_request(tmp_path) -> None:
    request = {**data_request(
        org_id="101", tbl_id="X", itm_ids=("T1",), obj_l1=("11",), prd_se="M",
        start="202601", end="202601",
    ), "apiKey": KEY}  # fmt: skip
    with pytest.raises(ValueError, match="인증키"):
        write_snapshot(KosisSnapshot("X", "2026-12-05T00:00:00+00:00", request, []), tmp_path)


def test_latest_snapshot_picks_newest_fetch(tmp_path) -> None:
    req = data_request(
        org_id="101", tbl_id="T", itm_ids=("T1",), obj_l1=("11",), prd_se="M",
        start="202601", end="202602",
    )  # fmt: skip
    write_snapshot(KosisSnapshot("T", "2026-12-01T00:00:00+00:00", req, [{"v": 1}]), tmp_path)
    write_snapshot(KosisSnapshot("T", "2026-12-05T00:00:00+00:00", req, [{"v": 2}]), tmp_path)
    assert latest_snapshot(tmp_path, "T", "T1").rows == [{"v": 2}]


def test_recorded_fixtures_have_no_key_material() -> None:
    for path in DATA.rglob("*.json"):
        body = json.loads(path.read_text(encoding="utf-8"))
        assert "apiKey" not in body["request"]
        assert body["row_count"] == len(body["rows"])
