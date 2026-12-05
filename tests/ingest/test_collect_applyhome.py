"""청약홈 수집기: 파싱·창 나누기·재실행 안전성·정정 이력. 네트워크 없이 httpx.MockTransport로 돈다.

픽스처 HTML은 실제 화면 구조(행의 data-hmno/data-pbno, 칸 순서, '총게시물', 상세의
'모집공고문 보기' getAtchmnfl 링크)를 본뜨되, 따옴표·속성 순서·안쪽 태그를 일부러 섞어
파서의 정규식을 그대로 베끼지 않게 했다. 기대값은 모두 손으로 셈한 값이다.
"""

from __future__ import annotations

import json
import logging
import urllib.parse
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from housing_rag.domain import DocumentKind
from housing_rag.ingest import collect_applyhome as ca

DATA = Path(__file__).resolve().parents[2] / "data" / "raw"
REPO_MANIFEST = DATA / "applyhome" / "manifest.jsonl"
NATIONAL_MANIFEST = DATA / "applyhome-national" / "manifest.jsonl"


def _quiet(_: str) -> None:
    pass


# ---------------------------------------------------------------------------
# 픽스처
# ---------------------------------------------------------------------------


def _hmno(i: int) -> str:
    return f"20260000{i:02d}"


def _row(
    hmno: str,
    name: str,
    notice_date: str,
    region: str = "세종",
    *,
    single_quotes: bool = False,
    n_cells: int = 11,
) -> str:
    cells = [
        region,
        "민영",
        "분양주택",
        f"<a href='#b' class=\"txt_l\"><b>{name}</b></a>",
        "시공사",
        "☎ 044-000-0000",
        notice_date,
        "2026-01-10 ~ 2026-01-12",
        "2026-01-19",
        "<span>신청현황</span>",
        "경쟁률",
    ][:n_cells]
    tds = "\n".join(f"<td class='c{i}'>\n {c} </td>" for i, c in enumerate(cells))
    if single_quotes:
        attrs = f"class='row' data-hmno='{hmno}' data-honm='{name}' data-pbno='{hmno}'"
    else:
        attrs = f'data-pbno="{hmno}" data-hmno="{hmno}" data-honm="{name}"'
    return f"<tr {attrs}>\n{tds}\n</tr>"


def _list_page(rows: list[str], total: int | None) -> str:
    head = "<thead><tr><th>지역</th><th>주택구분</th><th>주택명</th></tr></thead>"
    total_html = (
        f'<p class="total">총게시물 : <b class="color_blue"><span>{total:,}</span></b>건</p>'
        if total is not None
        else ""
    )
    return f"<div>{total_html}<table>{head}<tbody>{''.join(rows)}</tbody></table></div>"


def _link(hmno: str, seq: str, sn: str, text: str = "모집공고문 보기") -> str:
    q = f"houseManageNo={hmno}&amp;pblancNo={hmno}&amp;atchmnflSeqNo={seq}&amp;atchmnflSn={sn}"
    return (
        f"<a class='btn_pdf' target=\"_blank\" "
        f"href='https://static.applyhome.co.kr/ai/aia/getAtchmnfl.do?{q}'>"
        f"<span class='ico'></span>{text}</a>"
    )


def _detail(hmno: str, name: str, links: list[str]) -> str:
    return (
        f"<div class='popup'><h3 class='tit'>{name}</h3>"
        f"<table><tr><th>주택관리번호</th><td>{hmno}</td></tr></table>"
        f"<ul>{''.join(f'<li>{a}</li>' for a in links)}</ul></div>"
    )


ERROR_PAGE = "<html><body><h1>시스템 오류</h1><p>잠시 후 다시 시도해 주세요.</p></body></html>"


def _disposition(filename: str) -> str:
    return "attachment; filename*=UTF-8''" + urllib.parse.quote(filename)


class FakeTime:
    """sleep이 시계를 앞으로 민다."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s

    def clock(self) -> float:
        return self.now


class FakeSite:
    """목록·상세·PDF. 기본은 공고 n건, 공고마다 모집공고문 첨부 1건(번호 900NN-1).

    links[hmno]: 상세 화면의 첨부 (seq, sn, 링크 글자) 목록.
    files[(seq, sn)]: (status, body, filename).
    details[hmno]: 상세 HTML 통째로 덮어쓰기.
    window_rows[beginPd]: 그 창에서만 낼 행 (없으면 row_html). 창마다 다른 공고를 낼 때.
    list_status[(beginPd, pageIndex)]: 목록 응답 상태 코드 덮어쓰기.
    """

    def __init__(self, n: int = 11, total: int | None | str = "exact") -> None:
        self.names = {_hmno(i): f"단지{i}" for i in range(n)}
        self.row_html = [
            _row(_hmno(i), f"단지{i}", f"2026-03-{i + 1:02d}", single_quotes=i % 2 == 1)
            for i in range(n)
        ]
        self.total = len(self.row_html) if total == "exact" else total
        self.links: dict[str, list[tuple[str, str, str]]] = {
            h: [("900" + h[-2:], "1", "모집공고문 보기")] for h in self.names
        }
        self.files: dict[tuple[str, str], tuple[int, bytes, str]] = {}
        self.details: dict[str, str] = {}
        self.list_params: list[dict[str, str]] = []
        self.detail_forms: list[dict[str, str]] = []
        self.file_params: list[dict[str, str]] = []
        self.ignore_page_index = False
        self.window_rows: dict[str, list[str]] = {}
        self.list_status: dict[tuple[str, str], int] = {}

    def page_rows(self, page: int) -> list[str]:
        if self.ignore_page_index:
            page = 1
        return self.row_html[(page - 1) * 10 : page * 10]

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("selectAPTLttotPblancListView.do"):
            assert request.method == "GET"
            params = dict(request.url.params)
            self.list_params.append(params)
            status = self.list_status.get((params["beginPd"], params["pageIndex"]))
            if status is not None:
                return httpx.Response(status, text=ERROR_PAGE)
            page = int(params["pageIndex"])
            if params["beginPd"] in self.window_rows:
                rows = self.window_rows[params["beginPd"]][(page - 1) * 10 : page * 10]
                total = len(self.window_rows[params["beginPd"]])
                return httpx.Response(200, text=_list_page(rows, total))
            rows = self.page_rows(page)
            return httpx.Response(200, text=_list_page(rows, self.total))
        if path.endswith("selectAPTLttotPblancDetail.do"):
            assert request.method == "POST"
            form = dict(httpx.QueryParams(request.content.decode()))
            self.detail_forms.append(form)
            hmno = form["houseManageNo"]
            if hmno in self.details:
                return httpx.Response(200, text=self.details[hmno])
            links = [_link(hmno, s, n, t) for s, n, t in self.links[hmno]]
            return httpx.Response(200, text=_detail(hmno, self.names[hmno], links))
        if path.endswith("getAtchmnfl.do"):
            assert request.url.host == "static.applyhome.co.kr"
            params = dict(request.url.params)
            self.file_params.append(params)
            hmno = params["houseManageNo"]
            key = (params["atchmnflSeqNo"], params["atchmnflSn"])
            default = (200, b"%PDF-1.6 " + hmno.encode(), f"{hmno} 입주자모집공고문.pdf")
            status, body, name = self.files.get(key, default)
            return httpx.Response(
                status, content=body, headers={"content-disposition": _disposition(name)}
            )
        return httpx.Response(404)


def _http(
    handler: Callable[[httpx.Request], httpx.Response],
    t: FakeTime | None = None,
    max_retries: int = 3,
) -> ca.PoliteClient:
    t = t or FakeTime()
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return ca.PoliteClient(client, max_retries=max_retries, sleep=t.sleep, clock=t.clock)


def _fake_pdf_text(path: Path) -> list[str]:
    """가짜 PDF('%PDF-1.6 ' + 글)의 1쪽 글. 테스트는 이 글로 정정 상자 유무를 정한다."""
    return [path.read_bytes().decode("utf-8", "replace").removeprefix("%PDF-1.6")]


def _text_checker(path: Path, notice_date: date | None, at: datetime) -> ca.ContentInfo:
    return ca.check_pdf_content(path, notice_date, at, reader=_fake_pdf_text)


def _collect(site: FakeSite, out: Path, when: datetime, **kw: object) -> ca.CollectStats:
    kw.setdefault("content_checker", _text_checker)
    kw.setdefault("log", _quiet)
    return ca.collect(
        _http(site.handler),
        out,
        "202601",
        "202612",
        now=lambda: when,
        **kw,  # type: ignore[arg-type]
    )


def _manifest_lines(out: Path) -> list[dict]:
    text = (out / "manifest.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


DAY1 = datetime(2026, 12, 4, 3, 0, tzinfo=UTC)
DAY2 = datetime(2026, 12, 5, 3, 0, tzinfo=UTC)
DAY3 = datetime(2026, 12, 6, 20, 0, tzinfo=UTC)  # 한국 시각 2026-12-07 05:00


# ---------------------------------------------------------------------------
# 목록 파싱
# ---------------------------------------------------------------------------


def test_parse_list_page_reads_ids_cells_and_total() -> None:
    page = _list_page([_row("2026000323", "세종 우미 린", "2026-07-31")], total=5)
    lp = ca.parse_list_page(page)
    assert lp.total == 5 and lp.malformed == 0
    assert lp.refs == [
        ca.NoticeRef(
            "2026000323",
            "2026000323",
            "세종",
            "민영",
            "분양주택",
            "세종 우미 린",
            date(2026, 7, 31),
        )
    ]


def test_parse_list_page_accepts_single_quotes_and_attribute_order() -> None:
    page = _list_page([_row("2026000999", "A&amp;B", "2026-01-02", single_quotes=True)], 1)
    (ref,) = ca.parse_list_page(page).refs
    assert (ref.house_manage_no, ref.pblanc_no, ref.name) == ("2026000999", "2026000999", "A&B")


def test_parse_list_page_counts_malformed_rows() -> None:
    rows = [
        _row("2026000001", "a", "2026-01-01"),
        _row("2026000002", "b", "2026-01-01", n_cells=5),  # 칸 부족
        "<tr>" + "<td>x</td>" * 8 + "</tr>",  # 칸은 많은데 data-hmno 없음
        "<tr><td colspan='11'>검색 결과가 없습니다</td></tr>",  # 안내 행: 세지 않음
    ]
    lp = ca.parse_list_page(_list_page(rows, 3))
    assert [r.house_manage_no for r in lp.refs] == ["2026000001"]
    assert lp.malformed == 2 and lp.row_count == 3


def test_parse_list_page_total_with_comma_missing_total_and_bad_date() -> None:
    lp = ca.parse_list_page("<p>총게시물 : <b>1,234</b></p>")
    assert lp.refs == [] and lp.total == 1234
    lp = ca.parse_list_page(_list_page([_row("2026000001", "a", "2026-13-45")], None))
    assert lp.total is None and lp.refs[0].notice_date is None


# ---------------------------------------------------------------------------
# 상세 파싱
# ---------------------------------------------------------------------------


def test_parse_detail_takes_only_announcement_links_and_dedupes() -> None:
    notice = ca.NoticeRef("2026000323", "2026000323", "세종", "민영", "분양주택", "우미 린", None)
    html = _detail(
        "2026000323",
        "우미 린",
        [
            _link("2026000323", "1929369", "3"),
            _link("2026000323", "1929369", "3", "<b>모집공고문</b> 다운로드"),  # 같은 첨부
            _link("2026000323", "1929370", "1", "청약 안내문"),  # 공고문 아님
            _link("2026000323", "1929371", "1", "정정 공고문 보기"),  # '모집공고문' 아님
        ],
    )
    page = ca.parse_detail(html, notice)
    assert [a.document_id for a in page.attachments] == ["applyhome-2026000323-1929369-3"]
    assert page.attachments[0].params()["atchmnflSn"] == "3"
    assert page.other_file_links == 2
    assert page.recognised
    assert ca.parse_attachments(html) == page.attachments


def test_parse_detail_distinguishes_no_link_from_error_page() -> None:
    notice = ca.NoticeRef("2026000001", "2026000001", "세종", "민영", "분양주택", "단지1", None)
    no_link = ca.parse_detail(_detail("2026000001", "단지1", []), notice)
    assert no_link.attachments == [] and no_link.recognised
    error = ca.parse_detail(ERROR_PAGE, notice)
    assert error.attachments == [] and not error.recognised
    # 번호가 숨은 input이나 스크립트에만 있는 오류 화면은 공고 화면이 아니다
    hidden = ERROR_PAGE.replace(
        "</body>",
        "<input type=hidden name=houseManageNo value=2026000001>"
        "<script>var hmno='2026000001'; var nm='단지1';</script></body>",
    )
    assert not ca.parse_detail(hidden, notice).recognised
    # '주택관리번호 : 번호'가 보이면 이름이 달라도 공고 화면
    row = "<dl><dt>주택관리번호</dt><dd> : <b>2026000001</b></dd></dl>"
    other = ca.NoticeRef("2026000001", "2026000001", "세종", "민영", "분양주택", "딴이름", None)
    assert ca.parse_detail(row, other).recognised
    # 다른 번호의 접두어로만 맞는 것은 세지 않는다
    assert not ca.parse_detail(row.replace("2026000001", "20260000012"), other).recognised


# ---------------------------------------------------------------------------
# 파일명 → 종류·정정일
# ---------------------------------------------------------------------------


def test_filename_from_disposition() -> None:
    header = "attachment; filename*=UTF-8''%282026.08.06.%EC%A0%95%EC%A0%95%292026000323%20a.pdf"
    assert ca.filename_from_disposition(header) == "(2026.08.06.정정)2026000323 a.pdf"
    assert ca.filename_from_disposition('attachment; filename="x y.pdf"') == "x y.pdf"
    assert ca.filename_from_disposition(None) == ""


CORR, ORIG = DocumentKind.CORRECTION, DocumentKind.ORIGINAL


@pytest.mark.parametrize(
    ("filename", "kind", "corrected_on", "flagged"),
    [
        ("(2026.08.06.정정)2026000323 우미 린.pdf", CORR, date(2026, 8, 6), False),
        ("(2025.11.27.정정공고)2025000563 x.pdf", CORR, date(2025, 11, 27), False),
        ("(2026.12.02.정정공고) 2026000571 x.pdf", CORR, date(2026, 12, 2), False),
        (" (2026.8.6 정정) x.pdf", CORR, date(2026, 8, 6), False),
        ("2026000573 공고문.pdf", ORIG, None, False),
        ("2026000999 정정마을 입주자모집공고문.pdf", ORIG, None, True),  # 이름 속 '정정'
        ("", ORIG, None, True),
        ("(2026.08.06.변경공고)x.pdf", ORIG, None, True),
        ("(재공고)2026000001 x.pdf", ORIG, None, True),
        ("(정정)x.pdf", CORR, None, True),
        ("(2026.02.30.정정)x.pdf", CORR, None, True),
    ],
)
def test_classify_filename(
    filename: str, kind: DocumentKind, corrected_on: date | None, flagged: bool
) -> None:
    info = ca.classify_filename(filename)
    assert info.kind is kind
    assert info.correction_date == corrected_on
    assert (info.review_reason is not None) is flagged
    assert ca.document_kind_from_filename(filename) is kind


def test_compute_base_date() -> None:
    at = datetime(2026, 12, 6, 20, 0, tzinfo=UTC)  # 한국 2026-12-07
    d1, d2 = date(2026, 7, 31), date(2026, 8, 6)
    assert ca.compute_base_date(CORR, d2, d1, at) == (d2, "filename_date")
    assert ca.compute_base_date(CORR, d2, d1, at, "content_date") == (d2, "content_date")
    assert ca.compute_base_date(ORIG, None, d1, at) == (d1, "notice_date")
    # 정정일을 모르는 정정본은 목록 공고일로 대신한다 (호출한 쪽이 확인 대상으로 올린다)
    assert ca.compute_base_date(CORR, None, d1, at) == (d1, "notice_date")
    assert ca.compute_base_date(CORR, None, None, at) == (date(2026, 12, 7), "collected_at")
    assert ca.compute_base_date(ORIG, None, None, at) == (date(2026, 12, 7), "collected_at")


# ---------------------------------------------------------------------------
# 기간
# ---------------------------------------------------------------------------


def test_month_windows_split_at_12_months_and_clip_end() -> None:
    assert list(ca.month_windows("202201", "202612")) == [
        ("202201", "202212"),
        ("202301", "202312"),
        ("202401", "202412"),
        ("202501", "202512"),
        ("202601", "202612"),
    ]
    assert list(ca.month_windows("202211", "202402")) == [
        ("202211", "202310"),
        ("202311", "202402"),
    ]
    assert list(ca.month_windows("202605", "202605")) == [("202605", "202605")]
    with pytest.raises(ValueError, match="begin"):
        list(ca.month_windows("202602", "202601"))


@pytest.mark.parametrize("bad", ["202613", "202600", "2026", "20261", "abcdef", "2026-01"])
def test_month_windows_rejects_bad_yyyymm(bad: str) -> None:
    with pytest.raises(ValueError, match="YYYYMM|month"):
        list(ca.month_windows(bad, "202612"))
    with pytest.raises(ValueError, match="YYYYMM|month"):
        list(ca.month_windows("202501", bad))


def test_main_rejects_bad_yyyymm(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        ca.main(["--begin", "2026", "--end", "202612", "--out", "unused"])
    assert exc.value.code == 2
    assert "YYYYMM" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 목록 넘기기
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("n_rows", "total", "list_requests"),
    [
        (10, "exact", 1),
        (20, "exact", 2),
        (11, "exact", 2),
        (0, "exact", 1),
        (10, None, 2),  # 총게시물 없음: 가득 찬 쪽 다음을 한 번 더 본다
        (20, None, 3),
        (11, None, 2),
        (0, None, 1),
    ],
)
def test_iter_notices_pages_with_and_without_total(
    n_rows: int, total: str | None, list_requests: int
) -> None:
    site = FakeSite(n_rows, total)
    stats = ca.CollectStats()
    refs = list(ca.iter_notices(_http(site.handler), "202601", "202612", "", stats, _quiet))
    assert [r.house_manage_no for r in refs] == [_hmno(i) for i in range(n_rows)]
    assert len(site.list_params) == list_requests
    assert stats.pages_without_total == (list_requests if total is None else 0)
    assert stats.total_mismatch == 0 and stats.duplicate_rows == 0
    # 1쪽에 총게시물도 행도 없으면 오류 화면일 수 있다: 확인 대상
    suspect = 1 if (n_rows, total) == (0, None) else 0
    assert stats.suspect_list_pages == suspect and len(stats.review) == suspect


def test_iter_notices_sends_window_region_and_page_params() -> None:
    site = FakeSite(0)
    site.window_rows["202501"] = [
        _row(f"20250000{i:02d}", f"a{i}", "2025-03-01") for i in range(11)
    ]
    site.window_rows["202601"] = [
        _row(f"20260000{i:02d}", f"b{i}", "2026-01-05") for i in range(12)
    ]
    refs = list(ca.iter_notices(_http(site.handler), "202501", "202602", "세종", log=_quiet))
    assert len(refs) == 23
    windows = [(p["beginPd"], p["endPd"], p["pageIndex"]) for p in site.list_params]
    assert windows == [
        ("202501", "202512", "1"),
        ("202501", "202512", "2"),
        ("202601", "202602", "1"),
        ("202601", "202602", "2"),
    ]
    assert {p["suplyAreaCode"] for p in site.list_params} == {"세종"}


def test_iter_notices_stops_repeating_pages_even_with_total() -> None:
    site = FakeSite(10, total=500)  # 총게시물 500인데 사이트가 pageIndex를 무시
    site.ignore_page_index = True
    stats = ca.CollectStats()
    refs = list(ca.iter_notices(_http(site.handler), "202601", "202612", "", stats, _quiet))
    assert len(refs) == 10 and stats.duplicate_rows == 10
    assert len(site.list_params) == 2  # 50쪽이 아니라 2쪽에서 멈춘다
    assert stats.total_mismatch == 1  # 20행을 읽었는데 500이라 함


def test_iter_notices_failed_list_window_is_counted_and_next_window_continues() -> None:
    site = FakeSite(0)
    site.window_rows["202501"] = [_row(f"20250000{i:02d}", f"a{i}", "2025-03-01") for i in range(3)]
    site.window_rows["202601"] = [_row(f"20260000{i:02d}", f"b{i}", "2026-01-05") for i in range(2)]
    site.list_status[("202501", "1")] = 500
    stats = ca.CollectStats()
    refs = list(ca.iter_notices(_http(site.handler), "202501", "202612", "", stats, _quiet))
    assert [r.house_manage_no for r in refs] == ["2026000000", "2026000001"]
    assert stats.list_failures == 1 and stats.total_mismatch == 0
    assert stats.review == [
        "list 202501-202512 page 1: list request failed (HTTPStatusError); rest of window skipped"
    ]


def test_iter_notices_transport_failure_after_retries_skips_window() -> None:
    site = FakeSite(0)
    site.window_rows["202601"] = [_row(f"20260000{i:02d}", f"b{i}", "2026-01-05") for i in range(2)]
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params["beginPd"] == "202501":
            attempts["n"] += 1
            raise httpx.ConnectTimeout("down", request=request)
        return site.handler(request)

    stats = ca.CollectStats()
    refs = list(
        ca.iter_notices(_http(handler, max_retries=2), "202501", "202612", "", stats, _quiet)
    )
    assert attempts["n"] == 3 and len(refs) == 2 and stats.list_failures == 1


def test_iter_notices_dedupes_shifted_rows_and_reports_mismatch() -> None:
    site = FakeSite(20, total=20)
    rows = site.row_html
    # 둘째 쪽을 읽기 전에 새 공고가 앞에 끼어 한 행씩 밀렸다: 9번 행이 다시 나온다
    site.page_rows = lambda page: rows[:10] if page == 1 else rows[9:19]  # type: ignore[method-assign]
    stats = ca.CollectStats()
    refs = list(ca.iter_notices(_http(site.handler), "202601", "202612", "", stats, _quiet))
    assert len(refs) == 19 and stats.duplicate_rows == 1
    assert stats.total_mismatch == 0  # 화면은 20행을 냈다

    site = FakeSite(11, total=15)  # 총게시물보다 적게 나옴
    stats = ca.CollectStats()
    refs = list(ca.iter_notices(_http(site.handler), "202601", "202612", "", stats, _quiet))
    assert len(refs) == 11 and stats.total_mismatch == 1


def test_iter_notices_keeps_paging_past_malformed_rows_without_total() -> None:
    site = FakeSite(12, total=None)
    site.row_html[3] = _row(_hmno(3), "단지3", "2026-03-04", n_cells=4)
    stats = ca.CollectStats()
    refs = list(ca.iter_notices(_http(site.handler), "202601", "202612", "", stats, _quiet))
    assert len(refs) == 11 and stats.malformed_rows == 1
    assert len(site.list_params) == 2  # 9행 + 못 읽은 1행 = 가득 찬 쪽이라 2쪽도 읽는다


def test_iter_notices_stops_when_site_ignores_page_index() -> None:
    site = FakeSite(15, total=None)
    site.ignore_page_index = True
    stats = ca.CollectStats()
    refs = list(ca.iter_notices(_http(site.handler), "202601", "202612", "", stats, _quiet))
    assert len(refs) == 10 and stats.duplicate_rows == 10
    assert len(site.list_params) == 2


# ---------------------------------------------------------------------------
# 수집 전체
# ---------------------------------------------------------------------------


def test_collect_end_to_end(tmp_path: Path) -> None:
    site = FakeSite(11)
    h = {i: _hmno(i) for i in range(11)}
    # 3: 공고 화면은 맞는데 모집공고문 링크가 없음 (안내문 링크만)
    site.links[h[3]] = [("80003", "1", "청약 안내문")]
    # 5: 처음 받은 문서가 이미 정정본 (option A)
    c5 = "%PDF-1.6 단지5 입주자모집공고(정정) 2026.03.09. 다음과 같이 정정합니다".encode()
    site.files[("90005", "1")] = (200, c5, "(2026.03.09.정정)2026000005 단지5.pdf")
    # 7: 200이지만 PDF가 아님, 9: 첨부가 500 (예전 첨부 번호)
    site.files[("90007", "1")] = (200, b"<html>error</html>", "x.pdf")
    site.files[("90009", "1")] = (500, b"", "")
    # 8: 상세가 오류 화면
    site.details[h[8]] = ERROR_PAGE

    stats = _collect(site, tmp_path, DAY1, region="세종")

    assert (stats.notices, stats.downloaded, stats.failed) == (11, 7, 2)
    assert (stats.no_attachment, stats.detail_unrecognized, stats.other_file_links) == (1, 1, 1)
    assert (stats.first_is_correction, stats.inferred_corrections, stats.needs_review) == (1, 0, 0)
    assert stats.review == [f"{h[8]}: detail page not recognised"]
    assert stats.list_pages == 2 and stats.total_mismatch == 0

    # 요청 인자
    assert [p["pageIndex"] for p in site.list_params] == ["1", "2"]
    assert {(p["beginPd"], p["endPd"], p["suplyAreaCode"]) for p in site.list_params} == {
        ("202601", "202612", "세종")
    }
    assert [f["houseManageNo"] for f in site.detail_forms] == list(h.values())
    assert all(f["gvPgmId"] == "AIA01M01" for f in site.detail_forms)
    assert all(f["pblancNo"] == f["houseManageNo"] for f in site.detail_forms)
    assert [p["houseManageNo"] for p in site.file_params] == [
        h[i] for i in (0, 1, 2, 4, 5, 6, 7, 9, 10)
    ]
    assert sum(p["atchmnflSeqNo"] == "90009" for p in site.file_params) == 1  # 500은 재시도 안 함

    lines = _manifest_lines(tmp_path)
    assert [r["notice_id"] for r in lines] == [h[i] for i in (0, 1, 2, 4, 5, 6, 10)]
    corr = next(r for r in lines if r["notice_id"] == h[5])
    assert corr["kind"] == "correction" and corr["kind_source"] == "both"
    assert corr["corrects_document_id"] is None  # 첫 판
    assert corr["notice_date"] == "2026-03-06"  # 목록의 공고일은 그대로 둔다
    assert corr["correction_date"] == "2026-03-09"
    assert (corr["base_date"], corr["base_date_source"]) == ("2026-03-09", "content_date")
    assert corr["review_reason"] is None
    assert corr["path"] == "pdf/applyhome-2026000005-90005-1.pdf"  # out_dir 기준
    orig = next(r for r in lines if r["notice_id"] == h[0])
    assert (orig["kind"], orig["kind_source"], orig["base_date"], orig["base_date_source"]) == (
        "original",
        "filename",
        "2026-03-01",
        "notice_date",
    )

    records = ca.load_manifest(tmp_path / "manifest.jsonl")
    rec5 = next(r for r in records if r.notice_id == h[5])
    assert Path(rec5.path) == (tmp_path / "pdf" / "applyhome-2026000005-90005-1.pdf").absolute()
    assert Path(rec5.path).read_bytes() == c5
    doc = rec5.to_source_document()
    assert doc.kind is DocumentKind.CORRECTION and doc.base_date == date(2026, 3, 9)
    assert doc.corrects_document_id is None
    assert not list((tmp_path / "pdf").glob("*.part"))
    assert not (tmp_path / ca.LOCK_NAME).exists()


def test_collect_rerun_skips_known_documents(tmp_path: Path) -> None:
    site = FakeSite(10)
    first = _collect(site, tmp_path, DAY1)
    n_files = len(site.file_params)
    second = _collect(site, tmp_path, DAY2)
    assert first.downloaded == 10 and second.downloaded == 0 and second.skipped_known == 10
    assert len(site.file_params) == n_files == 10  # 다시 받지 않는다
    assert len(_manifest_lines(tmp_path)) == 10


def test_collect_limit_stops_without_extra_requests(tmp_path: Path) -> None:
    site = FakeSite(11)
    stats = _collect(site, tmp_path, DAY1, limit=3)
    assert stats.notices == 3 and stats.downloaded == 3
    assert len(site.list_params) == 1 and len(site.detail_forms) == 3


def test_same_bytes_under_new_attachment_number_becomes_alias(tmp_path: Path) -> None:
    site = FakeSite(10)
    _collect(site, tmp_path, DAY1)
    h1 = _hmno(1)
    site.links[h1] = [("777777", "2", "모집공고문 보기")]
    site.files[("777777", "2")] = (200, b"%PDF-1.6 " + h1.encode(), "(2026.12.05.정정)x.pdf")

    second = _collect(site, tmp_path, DAY2)
    assert (second.downloaded, second.aliased, second.skipped_known) == (0, 1, 9)
    assert len(_manifest_lines(tmp_path)) == 10
    aliases = (tmp_path / "attachment_aliases.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(aliases) == 1
    alias = json.loads(aliases[0])
    assert alias["attachment_id"] == "applyhome-2026000001-777777-2"
    assert alias["document_id"] == "applyhome-2026000001-90001-1"
    assert ca.load_aliases(tmp_path / "attachment_aliases.jsonl") == {
        "applyhome-2026000001-777777-2": "applyhome-2026000001-90001-1"
    }

    n_files = len(site.file_params)
    third = _collect(site, tmp_path, DAY3)
    assert (third.downloaded, third.aliased, third.skipped_known) == (0, 0, 10)
    assert len(site.file_params) == n_files  # 별칭 첨부도 다시 받지 않는다


def test_new_correction_with_prefix_links_to_previous_document(tmp_path: Path) -> None:
    site = FakeSite(10)
    _collect(site, tmp_path, DAY1)
    h1 = _hmno(1)
    site.links[h1] = [("777777", "2", "모집공고문 보기")]
    site.files[("777777", "2")] = (
        200,
        b"%PDF-1.6 corrected",
        "(2026.12.05.정정공고) 2026000001 단지1 입주자모집공고문.pdf",
    )
    stats = _collect(site, tmp_path, DAY2)
    assert (stats.downloaded, stats.inferred_corrections) == (1, 0)
    new = ca.load_manifest(tmp_path / "manifest.jsonl")[-1]
    assert (new.kind, new.kind_source) == ("correction", "filename")
    assert new.corrects_document_id == "applyhome-2026000001-90001-1"
    assert new.notice_date == "2026-03-02"
    assert new.correction_date == "2026-12-05"
    assert new.to_source_document().base_date == date(2026, 12, 5)


def test_new_content_without_prefix_is_inferred_correction(tmp_path: Path) -> None:
    site = FakeSite(10)
    _collect(site, tmp_path, DAY1)
    h1 = _hmno(1)
    site.links[h1] = [("777777", "2", "모집공고문 보기")]
    site.files[("777777", "2")] = (200, b"%PDF-1.6 v2", "2026000001 단지1 입주자모집공고문.pdf")
    logs: list[str] = []
    stats = ca.collect(
        _http(site.handler),
        tmp_path,
        "202601",
        "202612",
        now=lambda: DAY3,
        log=logs.append,
        content_checker=_text_checker,
    )
    assert (stats.downloaded, stats.inferred_corrections, stats.base_date_fallback) == (1, 1, 0)
    assert any("inferred" in m and h1 in m for m in logs)
    new = _manifest_lines(tmp_path)[-1]
    assert (new["kind"], new["kind_source"]) == ("correction", "inferred")
    assert new["corrects_document_id"] == "applyhome-2026000001-90001-1"
    assert new["correction_date"] is None
    # 정정일을 모르니 목록 공고일로 대신하고 확인 대상으로 남긴다
    assert (new["base_date"], new["base_date_source"]) == ("2026-03-02", "notice_date")
    assert "correction date unknown" in new["review_reason"]


def test_several_new_files_on_one_page_are_not_chained(tmp_path: Path) -> None:
    site = FakeSite(1)
    h0 = _hmno(0)
    # 첫 실행에 공고문 두 개. 링크 순서(정정본 먼저)로 판 순서를 추론하면 안 된다
    site.links[h0] = [("2", "1", "모집공고문 보기"), ("1", "1", "모집공고문")]
    site.files[("2", "1")] = (200, b"%PDF-1.6 c", "(2026.03.05.정정)2026000000 x.pdf")
    site.files[("1", "1")] = (200, b"%PDF-1.6 o", "2026000000 x.pdf")
    stats = _collect(site, tmp_path, DAY1)
    assert (stats.downloaded, stats.inferred_corrections, stats.multi_new_pages) == (2, 0, 1)
    assert (stats.first_is_correction, stats.needs_review) == (1, 2)
    lines = _manifest_lines(tmp_path)
    got = [
        (r["document_id"], r["kind"], r["kind_source"], r["corrects_document_id"], r["base_date"])
        for r in lines
    ]
    assert got == [
        ("applyhome-2026000000-2-1", "correction", "filename", None, "2026-03-05"),
        ("applyhome-2026000000-1-1", "original", "filename", None, "2026-03-01"),
    ]
    assert all("2 new 모집공고문 files" in r["review_reason"] for r in lines)

    # 기존 문서가 있는 공고에 다시 둘: 정정본만 직전 문서(나중 줄 1-1)에 잇고, 나머지는 잇지 않는다
    site.links[h0] = [("3", "1", "모집공고문"), ("4", "1", "모집공고문")]
    site.files[("3", "1")] = (200, b"%PDF-1.6 p", "2026000000 y.pdf")
    site.files[("4", "1")] = (200, b"%PDF-1.6 q", "(2026.04.02.정정공고)y.pdf")
    stats = _collect(site, tmp_path, DAY1)  # 같은 수집 시각: 나중 줄이 직전 문서
    assert (stats.downloaded, stats.inferred_corrections, stats.multi_new_pages) == (2, 0, 1)
    third, fourth = _manifest_lines(tmp_path)[2:]
    assert (third["kind"], third["corrects_document_id"]) == ("original", None)
    assert (fourth["kind"], fourth["corrects_document_id"]) == (
        "correction",
        "applyhome-2026000000-1-1",
    )


def test_identical_files_on_one_page_become_one_document_and_alias(tmp_path: Path) -> None:
    site = FakeSite(1)
    h0 = _hmno(0)
    site.links[h0] = [("1", "1", "모집공고문"), ("1", "2", "모집공고문 보기")]
    site.files[("1", "1")] = (200, b"%PDF-1.6 same", "2026000000 x.pdf")
    site.files[("1", "2")] = (200, b"%PDF-1.6 same", "2026000000 x(1).pdf")
    stats = _collect(site, tmp_path, DAY1)
    assert (stats.downloaded, stats.aliased, stats.multi_new_pages, stats.needs_review) == (
        1,
        1,
        0,
        0,
    )
    assert ca.load_aliases(tmp_path / "attachment_aliases.jsonl") == {
        "applyhome-2026000000-1-2": "applyhome-2026000000-1-1"
    }


def test_reverted_content_is_aliased_and_flagged(tmp_path: Path) -> None:
    site = FakeSite(1)
    h0 = _hmno(0)
    a_bytes = b"%PDF-1.6 " + h0.encode()  # 기본 첨부 90000-1의 바이트
    _collect(site, tmp_path, DAY1)
    site.links[h0] = [("2", "1", "모집공고문")]
    site.files[("2", "1")] = (200, b"%PDF-1.6 B", "(2026.04.01.정정)x.pdf")
    _collect(site, tmp_path, DAY2)
    # 사이트가 원공고 바이트를 새 번호로 다시 올렸다
    site.links[h0] = [("3", "1", "모집공고문")]
    site.files[("3", "1")] = (200, a_bytes, "2026000000 x.pdf")
    stats = _collect(site, tmp_path, DAY3)
    assert (stats.downloaded, stats.aliased, stats.reverted, stats.needs_review) == (0, 1, 1, 1)
    assert stats.review[0].startswith(
        "applyhome-2026000000-3-1: same bytes as older applyhome-2026000000-90000-1, "
        "but the latest collected version is applyhome-2026000000-2-1"
    )
    assert len(_manifest_lines(tmp_path)) == 2  # 최신 판은 그대로
    alias = json.loads((tmp_path / "attachment_aliases.jsonl").read_text(encoding="utf-8"))
    assert alias["document_id"] == "applyhome-2026000000-90000-1"
    assert alias["latest_document_id"] == "applyhome-2026000000-2-1"


def test_known_attachment_number_is_not_redownloaded_even_if_bytes_change(
    tmp_path: Path,
) -> None:
    """의도한 절충(모듈 설명 참고): 같은 번호 아래 바뀐 바이트는 알아채지 못한다."""
    site = FakeSite(1)
    _collect(site, tmp_path, DAY1)
    site.files[("90000", "1")] = (200, b"%PDF-1.6 changed", "x.pdf")
    stats = _collect(site, tmp_path, DAY2)
    assert (stats.downloaded, stats.skipped_known) == (0, 1)
    assert len(site.file_params) == 1


def test_previous_document_id_tie_break_prefers_later_line() -> None:
    a = ca.ManifestRecord.from_dict(
        _legacy_record("applyhome-2026000001-1-1", "original", "x.pdf", None)
    )
    b = ca.ManifestRecord.from_dict(
        _legacy_record("applyhome-2026000001-2-1", "original", "y.pdf", None)
    )
    assert a.collected_at == b.collected_at
    assert ca.previous_document_id([a, b], "2026000001") == "applyhome-2026000001-2-1"
    assert ca.previous_document_id([b, a], "2026000001") == "applyhome-2026000001-1-1"
    later = ca.ManifestRecord.from_dict(
        {
            **_legacy_record("applyhome-2026000001-3-1", "original", "z.pdf", None),
            "collected_at": "2026-12-05T00:00:00+00:00",
        }
    )
    assert ca.previous_document_id([later, a, b], "2026000001") == "applyhome-2026000001-3-1"
    assert ca.previous_document_id([a], "2026000099") is None


def _patch_client(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    real = ca.PoliteClient
    t = FakeTime()

    def fake(**_: object) -> ca.PoliteClient:
        client = httpx.Client(transport=httpx.MockTransport(handler))
        return real(client, sleep=t.sleep, clock=t.clock)

    monkeypatch.setattr(ca, "PoliteClient", fake)


def test_main_prints_stats_and_exits_1_when_a_list_window_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site = FakeSite(2)
    site.window_rows["202501"] = []
    site.window_rows["202601"] = site.row_html
    site.list_status[("202501", "1")] = 500
    _patch_client(monkeypatch, site.handler)
    with pytest.raises(SystemExit) as exc:
        ca.main(["--begin", "202501", "--end", "202612", "--out", str(tmp_path)])
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert '"downloaded": 2' in out and '"list_failures": 1' in out
    assert not (tmp_path / ca.LOCK_NAME).exists()


def test_main_prints_partial_stats_when_the_run_crashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site = FakeSite(3)

    def crash_on_third(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("Detail.do") and b"houseManageNo=2026000002" in (
            request.content
        ):
            raise RuntimeError("boom")
        return site.handler(request)

    _patch_client(monkeypatch, crash_on_third)
    with pytest.raises(RuntimeError, match="boom"):
        ca.main(["--begin", "202601", "--end", "202612", "--out", str(tmp_path)])
    out = capsys.readouterr().out
    assert '"downloaded": 2' in out and "partial" in out
    assert len(_manifest_lines(tmp_path)) == 2


def test_filename_oddities_are_reviewed_unless_content_settles_them(tmp_path: Path) -> None:
    site = FakeSite(3)
    site.files[("90000", "1")] = (200, b"%PDF-1.6 e", "")  # 빈 파일명: 늘 확인 대상
    # '변경공고'는 정정이 아니다. 1-2쪽이 조용하면 원공고로 끝난다
    site.files[("90001", "1")] = (200, b"%PDF-1.6 r", "(2026.03.05.변경공고)2026000001.pdf")
    # 글자 없는 PDF(스캔본)라 내용으로 풀 수 없으면 확인 대상
    site.files[("90002", "1")] = (200, b"%PDF-1.6 ", "(재공고)2026000002.pdf")
    stats = _collect(site, tmp_path, DAY1)
    assert stats.downloaded == 3 and stats.needs_review == 2 and stats.content_unreadable == 1
    assert [r.split(":")[0] for r in stats.review] == [
        "applyhome-2026000000-90000-1",
        "applyhome-2026000002-90002-1",
    ]
    lines = _manifest_lines(tmp_path)
    assert [r["kind"] for r in lines] == ["original", "original", "original"]
    assert lines[0]["review_reason"] == "empty filename"
    assert lines[1]["review_reason"] is None
    assert lines[2]["review_reason"] == "filename says '재공고', not 정정"


def test_detail_transport_errors_are_retried_then_counted(tmp_path: Path) -> None:
    site = FakeSite(3)
    detail_attempts: dict[str, int] = {}

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("Detail.do"):
            hmno = dict(httpx.QueryParams(request.content.decode()))["houseManageNo"]
            detail_attempts[hmno] = detail_attempts.get(hmno, 0) + 1
            if hmno == _hmno(1):  # 끝까지 실패
                raise httpx.ConnectError("refused", request=request)
            if hmno == _hmno(2) and detail_attempts[hmno] == 1:  # 한 번 실패 후 성공
                raise httpx.ReadTimeout("slow", request=request)
        return site.handler(request)

    stats = ca.collect(
        _http(flaky, max_retries=2), tmp_path, "202601", "202612", now=lambda: DAY1, log=_quiet
    )
    assert detail_attempts == {_hmno(0): 1, _hmno(1): 3, _hmno(2): 2}
    assert (stats.notices, stats.downloaded, stats.failed) == (3, 2, 1)


# ---------------------------------------------------------------------------
# manifest 형식·복구·잠금
# ---------------------------------------------------------------------------

LEGACY_KEYS = [
    "notice_id",
    "document_id",
    "kind",
    "region",
    "house_type",
    "supply_kind",
    "name",
    "notice_date",
    "source_url",
    "filename",
    "checksum",
    "size",
    "path",
    "collected_at",
    "corrects_document_id",
]


def _legacy_record(document_id: str, kind: str, filename: str, notice_date: str | None) -> dict:
    hmno = document_id.split("-")[1]
    return {
        "notice_id": hmno,
        "document_id": document_id,
        "kind": kind,
        "region": "세종",
        "house_type": "민영",
        "supply_kind": "분양주택",
        "name": "세종 우미 린",
        "notice_date": notice_date,
        "source_url": "https://static.applyhome.co.kr/ai/aia/getAtchmnfl.do?houseManageNo=" + hmno,
        "filename": filename,
        "checksum": "ab" * 32,
        "size": 9,
        "path": f"data/raw/applyhome/pdf/{document_id}.pdf",  # 예전: cwd 기준
        "collected_at": "2026-12-04T12:12:01.487695+00:00",
        "corrects_document_id": None,
    }


def test_load_manifest_reads_legacy_records(tmp_path: Path) -> None:
    corr = _legacy_record(
        "applyhome-2026000323-1929369-3",
        "correction",
        "(2026.08.06.정정)2026000323 세종 우미 린.pdf",
        "2026-07-31",
    )
    orig = _legacy_record("applyhome-2022000121-671000-2", "original", "x.pdf", None)
    assert list(corr) == LEGACY_KEYS
    (tmp_path / "pdf").mkdir()
    (tmp_path / "pdf" / "applyhome-2026000323-1929369-3.pdf").write_bytes(b"%PDF-1.6")
    with (tmp_path / "manifest.jsonl").open("w", encoding="utf-8") as f:
        for r in (corr, orig):
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    rec_c, rec_o = ca.load_manifest(tmp_path / "manifest.jsonl")
    assert Path(rec_c.path) == (tmp_path / "pdf" / "applyhome-2026000323-1929369-3.pdf").absolute()
    assert rec_c.correction_date == "2026-08-06"  # 파일명에서 채운다
    assert rec_c.kind_source == "filename" and rec_c.base_date is None
    doc = rec_c.to_source_document()
    assert doc.kind is DocumentKind.CORRECTION
    assert doc.base_date == date(2026, 8, 6)  # 목록의 2026-07-31이 아니라 정정일
    assert doc.corrects_document_id is None

    # 공고일도 정정일도 없으면 수집일(한국 시각 2026-12-04 21:12)로 대신한다
    assert rec_o.resolved_base_date() == (date(2026, 12, 4), "collected_at")


def test_load_manifest_ignores_unknown_future_keys(tmp_path: Path) -> None:
    rec = _legacy_record("applyhome-2026000001-1-1", "original", "x.pdf", "2026-01-02")
    rec["some_future_field"] = 1
    (tmp_path / "manifest.jsonl").write_text(json.dumps(rec) + "\n", encoding="utf-8")
    msgs: list[str] = []
    (loaded,) = ca.load_manifest(tmp_path / "manifest.jsonl", log=msgs.append)
    assert loaded.document_id == "applyhome-2026000001-1-1"
    assert any("some_future_field" in m for m in msgs)


@pytest.mark.skipif(not REPO_MANIFEST.exists(), reason="no collected manifest in this checkout")
def test_existing_repo_manifest_still_loads() -> None:
    records = ca.load_manifest(REPO_MANIFEST)
    assert len(records) >= 15
    for r in records:
        doc = r.to_source_document()
        assert Path(doc.path).is_file()
        if r.kind == "correction":
            assert r.correction_date is not None
    uomi = next(r for r in records if r.notice_id == "2026000323")
    assert uomi.notice_date == "2026-07-31"
    assert uomi.to_source_document().base_date == date(2026, 8, 6)


def test_truncated_last_manifest_line_is_ignored_and_repaired(tmp_path: Path) -> None:
    site = FakeSite(3)
    _collect(site, tmp_path, DAY1)
    manifest = tmp_path / "manifest.jsonl"
    good = manifest.read_bytes()
    manifest.write_bytes(good + b'{"notice_id": "20260000')  # 쓰다 죽음

    msgs: list[str] = []
    assert len(ca.load_manifest(manifest, log=msgs.append)) == 3
    assert any("truncated" in m for m in msgs)

    site.row_html.append(_row(_hmno(3), "단지3", "2026-03-04"))
    site.names[_hmno(3)] = "단지3"
    site.links[_hmno(3)] = [("90003", "1", "모집공고문 보기")]
    site.total = 4
    stats = _collect(site, tmp_path, DAY2)
    assert (stats.downloaded, stats.skipped_known) == (1, 3)
    lines = _manifest_lines(tmp_path)  # 모든 줄이 온전하다
    assert [r["notice_id"] for r in lines] == [_hmno(i) for i in range(4)]
    bad_tail = (tmp_path / "manifest.jsonl.bad-tail").read_bytes()
    assert bad_tail == b'{"notice_id": "20260000\n'


def test_corrupt_middle_line_is_an_error(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.jsonl"
    rec = json.dumps(_legacy_record("applyhome-2026000001-1-1", "original", "x.pdf", None))
    manifest.write_text(f"{rec}\n{{broken\n{rec}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=":2: corrupt"):
        ca.load_manifest(manifest)


def test_lock_prevents_concurrent_runs(tmp_path: Path) -> None:
    (tmp_path / ca.LOCK_NAME).write_text("pid=1", encoding="utf-8")
    site = FakeSite(2)
    with pytest.raises(ca.CollectorBusyError, match="pid=1"):
        _collect(site, tmp_path, DAY1)
    assert site.list_params == []  # 아무 요청도 하지 않았다
    (tmp_path / ca.LOCK_NAME).unlink()

    def boom(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("crash")

    with pytest.raises(RuntimeError):
        ca.collect(_http(boom), tmp_path, "202601", "202612", log=_quiet)
    assert not (tmp_path / ca.LOCK_NAME).exists()  # 실패해도 잠금을 푼다


def test_write_atomic_replaces_without_leftovers(tmp_path: Path) -> None:
    target = tmp_path / "pdf" / "a.pdf"
    ca.write_atomic(target, b"%PDF-old")
    ca.write_atomic(target, b"%PDF-new")
    assert target.read_bytes() == b"%PDF-new"
    assert [p.name for p in target.parent.iterdir()] == ["a.pdf"]


def test_resolve_document_path_variants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = tmp_path / "out"
    (out / "pdf").mkdir(parents=True)
    (out / "pdf" / "a.pdf").write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    expected = (out / "pdf" / "a.pdf").absolute().as_posix()
    assert ca.resolve_document_path("pdf/a.pdf", out) == expected  # 새 형식
    assert ca.resolve_document_path("out/pdf/a.pdf", out) == expected  # 예전 형식, cwd 기준
    assert ca.resolve_document_path("data/raw/x/pdf/a.pdf", out) == expected  # cwd가 달라도
    assert ca.resolve_document_path(expected, out) == expected


# ---------------------------------------------------------------------------
# HTTP 예절
# ---------------------------------------------------------------------------


def test_polite_client_interval_has_one_second_floor() -> None:
    t = FakeTime()
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    http = ca.PoliteClient(client, min_interval_s=0, sleep=t.sleep, clock=t.clock)
    assert http.min_interval_s == 1.0
    http.request("GET", "https://x.test/a")
    t.now += 0.25
    http.request("GET", "https://x.test/b")
    assert t.slept == [0.75]
    assert http.backoff(0) == 1.0 and http.backoff(2) == 4.0


def test_polite_client_retries_transport_errors_with_backoff() -> None:
    t = FakeTime()
    outcomes = iter([httpx.ConnectError("x"), httpx.ReadTimeout("y"), httpx.Response(200)])

    def handler(request: httpx.Request) -> httpx.Response:
        o = next(outcomes)
        if isinstance(o, Exception):
            raise o
        return o

    http = _http(handler, t)
    assert http.request("GET", "https://x.test/a").status_code == 200
    # 첫 실패 뒤 1초, 둘째 실패 뒤 2초. 백오프가 간격보다 길어 간격 대기는 따로 없다
    assert t.slept == [1.0, 2.0]
    assert (http.requests, http.retries) == (3, 2)


def test_polite_client_gives_up_after_max_retries() -> None:
    t = FakeTime()

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    http = _http(handler, t, max_retries=2)
    with pytest.raises(httpx.ConnectError):
        http.request("GET", "https://x.test/a")
    assert http.requests == 3 and t.slept == [1.0, 2.0]


@pytest.mark.parametrize(
    ("status", "retry_after", "expected_wait"),
    [
        (503, "7", 7.0),
        (429, "9999", 300.0),  # 상한
        (503, "Wed, 21 Oct 2015 07:28:00 GMT", 1.0),  # 지난 시각 → 최소 백오프
        (502, "7", 1.0),  # 502의 Retry-After는 보지 않는다
        (503, None, 1.0),
    ],
)
def test_polite_client_honours_retry_after(
    status: int, retry_after: str | None, expected_wait: float
) -> None:
    t = FakeTime()
    headers = {"retry-after": retry_after} if retry_after else {}
    responses = iter([httpx.Response(status, headers=headers), httpx.Response(200)])
    http = _http(lambda r: next(responses), t)
    assert http.request("GET", "https://x.test/a").status_code == 200
    assert t.slept == [expected_wait]


def test_parse_retry_after() -> None:
    now = datetime(2015, 10, 21, 7, 27, tzinfo=UTC)
    assert ca.parse_retry_after("120") == 120.0
    assert ca.parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now) == 60.0
    assert ca.parse_retry_after("soon") is None
    assert ca.parse_retry_after(None) is None


def test_base_date_fallback_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    rec = ca.ManifestRecord.from_dict(
        _legacy_record("applyhome-2026000001-1-1", "original", "x.pdf", None)
    )
    with caplog.at_level(logging.WARNING, logger=ca.__name__):
        assert rec.to_source_document().base_date == date(2026, 12, 4)
    assert "falls back" in caplog.text


# ---------------------------------------------------------------------------
# 실제 파일명 (전국 1,637건 수집 때 확인 대상으로 올라온 162건, 손으로 확인한 기대값)
# ---------------------------------------------------------------------------
# 칸: 목록 공고일 | 종류(C=정정본, O=원공고) | 정정일(-=없음) | 파일명
# 정정일이 없는 정정본만 확인 대상이다. 연도 없는 '_11.28', '_0706', '12.06공고기준'은
# 정정일로 쓰지 않는다('12.06공고기준'은 공고일을 가리킨다).
REAL_REVIEW_NAMES = """
2022-12-29 | C | 2023-02-24 | (23.02.24. 정정공고) 2022000908 평촌 센텀퍼스트 입주자모집공고문.pdf
2022-12-09 | C | 2022-12-09 | (22.12.09 정정공고문)2022000887 마포 더 클래시 입주자모집공고문.pdf
2022-12-09 | C | 2022-12-14 | (22.12.14. 정정공고) 2022000785 힐스테이트 선화 더와이즈 입주자모집공고문.pdf.pdf
2022-12-01 | C | 2023-10-11 | (23.10.11. 정정공고) 2022000842 힐스테이트 천안역 스카이움 입주자모집공고문.pdf
2022-11-18 | C | 2022-11-24 | (22.11.24.정정)2022000833 충남내포신도시 대광로제비앙 입주자모집공고문.pdf.pdf
2022-11-03 | C | 2022-11-04 | (22.11.04. 정정공고문)2022000757 평택 고덕 국제신도시 A-55 대광로제비앙 모아엘가 입주자모집공고문.pdf
2022-10-21 | C | 2022-10-27 | 22.10.27( 정정공고문)2022000753 오산 SK VIEW 2차 입주자모집공고문.pdf.pdf
2022-10-14 | C | - | 2022000709 도안 우미린 트리쉐이드 입주자모집공고문(정정).pdf
2022-10-14 | C | 2022-10-21 | (22.10.21정정공고문)2022000675 파주운정 경남아너스빌 디원(A18블록) 입주자모집공고문.pdf.pdf
2022-10-13 | C | 2022-10-13 | (정정2022.10.13.)2022000558 신창 유탑 유블레스 리버시티 입주자모집공고문.pdf
2022-09-29 | C | 2022-09-30 | (2022.09.30. 2차 정정공고) 2022000615 포항 푸르지오 마린시티 입주자모집공고문.pdf
2022-09-27 | C | - | 2022000653 양정자이더샵SKVIEW 입주자모집공고문(정정).pdf
2022-08-26 | C | - | 2022000584 힐스테이트 원주 레스티지 입주자모집공고문(정정공고).pdf
2022-08-26 | C | 2022-09-01 | (22.9.1. 정정공고) 2022000579 아산 한신더휴 입주자모집공고문.pdf
2022-08-26 | C | 2022-08-29 | (2022.8.29.추가정정)2022000554 남전주IC 서희스타힐스 입주자모집공고문.pdf
2022-08-25 | C | 2022-08-29 | (정정.2022.08.29.)2022000592 음성 푸르지오 마크베르 입주자모집공고문.pdf
2022-08-19 | C | 2022-08-24 | 20220824_수원 아이파크 시티 10단지 모집공고_ver17(정정공고전문).pdf
2022-08-12 | C | 2022-08-19 | (22. 8. 19. 정정) 2022000236 라포르테 공도 입주자모집공고문.pdf
2022-08-05 | C | - | 2022000532 의정부역 브라운스톤 리버뷰 입주자모집공고문(정정공고문).pdf
2022-08-05 | C | - | 주안 극동스타클 래스 더 로얄_아파트 입주자모집공고(정정).pdf
2022-08-05 | C | 2022-08-12 | (22.8.12. 정정) 2022000379 화성 봉담자이 라젠느 입주자모집공고문.pdf
2022-07-29 | C | 2022-07-29 | (정정2022.07.29.)2022000512 한화 포레나 대전월평공원 2단지 입주자모집공고문.pdf
2022-07-29 | C | 2022-07-29 | (정정2022.07.29.)2022000511 한화 포레나 대전월평공원 1단지 입주자모집공고문.pdf
2022-07-29 | C | 2022-08-05 | (22.8.5. 정정공고)2022000487 여수 한국아델리움 프라하 입주자모집공고문.pdf
2022-07-28 | C | - | 2022000510 e편한세상 부평역 센트럴파크 입주자모집공고문(정정공고문).pdf
2022-07-22 | C | - | 2022000500 속초 헤리엇 THE 228 입주자모집공고문(정정).pdf
2022-07-22 | C | 2022-07-25 | (정정2022.07.25.)2022000461 칠곡 왜관 월드메르디앙 웰리지 입주자모집공고문.pdf
2022-07-20 | C | - | 2022000452 구미 해모로 리버시티 입주자모집공고문(정정).pdf
2022-07-14 | C | 2022-07-18 | (22.07.18. 정정) 2022000488 송도 하늘채 아이비원(M2-3-1,2BL) 입주자모집공고문.pdf
2022-07-07 | C | 2022-07-15 | (정정2022.07.15.)2022000428 힐스테이트 대명 센트럴 2차 입주자모집공고문.pdf
2022-06-30 | C | 2024-08-23 | 원당역 롯데캐슬 스카이엘 - 민간임대주택 입주자모집공고(20240823)-정정.pdf
2022-06-23 | C | 2022-06-28 | (정정2022.06.28.)2022000400 더샵 거창포르시엘 2차 입주자모집공고문.pdf
2022-06-17 | C | 2022-06-17 | (22.6.17. 정정공고) 2021000906 더퍼스트시티 송도 입주자모집공고문.pdf.pdf
2022-06-10 | C | - | 2022000366 청주 SK VIEW 자이 입주자모집공고문(정정).pdf
2022-06-10 | C | 2022-07-05 | (20220705정정)2022000363 힐스테이트 불로 포레스트 입주자모집공고문.pdf
2022-06-09 | C | - | 2022000361 음성 푸르지오 센터피크 입주자모집공고문(정정).pdf
2022-05-27 | C | - | 2022000341 힐스테이트 황성 입주자모집공고문(정정).pdf
2022-05-06 | C | 2022-05-12 | (정정2022.05.12.)2022000262 제천자이 더 스카이 입주자모집공고문.pdf
2022-04-08 | C | - | (정정)2022000209 엘리프 송촌 더 파크 입주자모집공고문.pdf
2022-03-31 | C | - | 화성 비봉지구 B3블록 예미지 입주자모집공고_정정공고.pdf
2022-03-31 | C | 2022-03-31 | ★★(정정공고, 최종)파주운정신도시 디에트르 에듀타운(A38BL) 입주자모집공고_220331.pdf
2022-03-30 | C | 2022-03-30 | (2022. 3. 30. 정정) 2021000996 인천 신흥동 3가 숭의역 엘크루 입주자모집공고문.pdf
2022-03-29 | C | - | (정정)2022000163 창원현동 A-2BL 10년 분양전환 공공임대주택 입주자모집공고문.pdf.pdf
2022-03-25 | C | - | 2022000138_힐스테이트 검단 웰카운티 입주자모집공고(공공분양주택_정정공고)_2차.pdf
2022-03-25 | C | - | 2022000137_힐스테이트 검단 웰카운티 입주자모집공고(민영주택_정정공고)_2차.pdf
2022-02-18 | C | - | (정정공고)신양주모아엘가니케_입주자모집공고문.pdf
2022-02-18 | C | 2022-02-22 | (정정2022.02.22.)2022000067 제주 더 힐 테라스 입주자모집공고문.pdf
2022-02-17 | C | - | 2022000074 힐스테이트 구리역 입주자모집공고문_정정공고.pdf.pdf
2022-02-17 | C | - | 2022000051신영지웰 에스테이트 개봉역 입주자모집공고문(정정).pdf
2022-02-11 | C | 2022-02-16 | 평택화양 휴먼빌 퍼스트시티 입주자모집공고(정정 공고)2022.02.16.pdf
2022-02-11 | C | - | 2022000029 오산세교 한양수자인 입주자모집공고문_정정공고.pdf.pdf
2022-02-11 | C | - | 2022000001 해링턴 플레이스 휴리움 입주자모집공고문(정정).pdf.pdf
2022-01-14 | C | - | 2021000820 화성파크드림 공주월송 입주자모집공고문(정정).pdf
2022-01-11 | C | 2022-01-20 | 220120 북서울자이폴라리스 모집공고(정정 공고) ver 12.pdf
2023-12-29 | C | 2024-01-04 | (24.01.04 정정) 2023000681 안성 하우스토리 퍼스트시티 입주자모집공고문.pdf
2023-12-22 | C | 2024-01-02 | 2023000688광명자이힐스테이트SKVIEW 모집공고 240102정정.pdf
2023-12-22 | C | 2024-01-03 | 정정공고문(2024.01.03.)2023000557 두산위브더제니스 센트럴 계양 입주자모집공고문.pdf
2023-12-04 | C | 2023-12-04 | (23.12.04. 정정공고) 2023000638 아산 탕정 대광로제비앙 입주자모집공고문.pdf
2023-12-01 | C | 2023-12-08 | (23.12.8. 정정) 2023000532 청계리버뷰자이 입주자모집공고문.pdf
2023-11-27 | C | 2023-12-06 | (23.12.6. 정정 공고) 2023000589 소사역 롯데캐슬 더 뉴엘 입주자모집공고문.pdf
2023-11-24 | C | 2023-11-27 | 20231127_왕길역_로열파크씨티_모집공고_정정공고_수정.pdf
2023-11-24 | C | 2023-11-27 | (23.11.27정정)2023000628 부산에코델타시티 디에트르 그랑루체(13BL) 입주자모집공고문.pdf
2023-11-23 | C | 2023-11-30 | (정정공고 23.11.30) 2023000642 e편한세상 제물포역 파크메종 입주자모집공고문.pdf.pdf
2023-11-06 | C | 2023-11-06 | (정정공고23.11.06.)2023000570 용인 에버랜드역 칸타빌 입주자모집공고문.pdf
2023-11-03 | C | 2023-11-08 | (정정공고 23.11.08) 2023000585 파주 운정신도시 우미 린 더 센텀 입주자모집공고문.pdf
2023-11-03 | C | - | ★★★힐스테이트 e편한세상 문정 입주자 모집공고(정정)★★★.pdf
2023-10-27 | C | 2023-10-31 | (23.10.31. 정정) 2023000528 의정부 푸르지오 클라시엘 입주자모집공고문.pdf
2023-10-20 | C | 2023-10-25 | (23.10.25. 정정공고) 2023000552 군산 레이크시티 아이파크 입주자모집공고문.pdf
2023-10-20 | C | 2023-10-27 | 정정공고(23.10.27.)2023000535 이천자이 더 리체 입주자모집공고문.pdf
2023-10-13 | C | 2023-10-24 | (23.10.24 정정공고) 2023000527 힐스테이트 더웨이브시티 입주자모집공고문.pdf
2023-10-06 | C | - | 더샵 강동센트럴시티 입주자모집공고 정정공고-1.pdf
2023-09-25 | C | 2023-09-27 | (23.9.27. 정정) 2023000463 월드메르디앙 송도 입주자모집공고문.pdf
2023-09-22 | C | 2023-09-25 | 정정공고(23.09.25) 2023000449 e편한세상 검단 웰카운티(민영주택) 입주자모집공고문.pdf
2023-09-22 | C | 2023-09-22 | (23.09.22. 정정) 2023000438 e편한세상 답십리 아르테포레(국민주택) 입주자모집공고문.pdf
2023-09-15 | C | 2023-09-18 | ★★23.09.18_관악센트씨엘_입주자모집공고_정정공고(최종).pdf
2023-09-01 | C | 2023-09-06 | (23.09.06.정정공고)2023000442 오목천역 더리브 입주자모집공고문.pdf
2023-08-28 | C | 2023-09-05 | (2023. 9. 5. 정정) 2023000413 포천대광로제비 입주자모집공고문.pdf
2023-08-25 | C | 2023-08-30 | 개봉5구역 호반써밋 정정입주자모집공고_230830(청약홈등록).pdf
2023-08-04 | C | 2023-08-11 | (23.08.11. 최종 정정공고문) 2023000280 진위역 서희스타힐스 더 파크뷰 입주자모집공고문.pdf
2023-07-28 | C | 2023-08-01 | (23.8.1.정정) 2023000367 원주자이 센트로 입주자모집공고문.pdf
2023-07-20 | O | - | (이천중리B2-BL 우미린 트리쉐이드) 입주자모집공고.pdf
2023-06-30 | C | - | 시흥 롯데캐슬 시그니처_입주자모집정정공고(2블럭)_0706.pdf
2023-06-30 | C | - | 시흥 롯데캐슬 시그니처_입주자모집정정공고(1블럭)_0706.pdf
2023-06-30 | C | 2023-07-10 | (23.07.10. 정정공고) 2023000276 광주 서구 광천동 PH543 입주자모집공고문.pdf
2023-06-30 | C | 2023-07-03 | ('23.07.03_정정공고)2023000224 평택 브레인시티 2BL 대광로제비앙 모아엘가 입주자모집공고문.pdf
2023-05-26 | C | 2023-05-30 | 230530 운정자이_입주자모집공고(안)_v27_최종★★★★정정.pdf
2023-04-24 | C | 2023-04-26 | 20230426_광명자이더샵포레나_입주자모집공고_정정공고.pdf
2023-03-30 | C | - | (정정공고)파주운정신도시 디에트르 센트럴(A36BL) 입주자모집공고.pdf
2023-03-16 | C | 2023-03-22 | (23.3.22. 정정) 2023000079 왕길역 금호어울림 에듀그린 입주자모집공고문.pdf
2023-03-16 | C | 2023-03-24 | (23.03.24.)(정정공고)2023000070 고덕자이 센트로(A-5BL) 입주자모집공고문.pdf
2023-03-02 | C | 2023-03-10 | (정정공고 23.03.10.)2023000053 검단신도시 금강펜테리움 3차 센트럴파크 입주자모집공고문.pdf
2023-02-03 | C | 2023-02-09 | (20230209 정정공고문)2023000015 더샵 아르테 입주자모집공고문.pdf
2023-02-03 | C | 2023-02-06 | (23.02.06. 정정공고) 2022000893 복대자이 더 스카이 입주자모집공고문.pdf
2023-01-06 | C | 2023-01-10 | (23.01.10. 정정공고) 2022000931 양주 회천지구 A-20BL 대광로제비앙 센트럴(본청약) 입주자모집공고문.pdf
2024-12-31 | C | 2025-01-09 | (25.01.09. 정정공고) 2024000715 더 팰리스트 데시앙 입주자모집공고문.pdf
2024-12-24 | C | 2024-12-26 | (24.12.26. 정정공고) 2024000726 천안 두정역 양우내안애 퍼스트로 입주자모집공고문.pdf
2024-12-06 | C | 2024-12-09 | (24.12.09. 정정공고) 2024000710 순천 한양립스 파크포레 입주자모집공고문.pdf
2024-12-06 | C | 2024-12-12 | (정정공고_2024.12.12.) 2024000695 브레인시티 푸르지오 입주자모집공고문.pdf
2024-12-06 | C | - | (정정). 입주자모집공고_12.06공고기준.pdf
2024-11-26 | C | - | 2024000672 아크로 리츠카운티 입주자모집공고문(정정공고)_11.28.pdf
2024-11-25 | C | 2024-11-29 | (24.11.29. 정정) 2024000688 힐스테이트 등촌역 입주자모집공고문.pdf
2024-11-22 | C | 2024-11-22 | (정정공고_2024.11.22) 2024000675 인하대역 푸르지오 에듀포레 입주자모집공고문.pdf
2024-11-15 | C | 2024-11-19 | ★★[서울원 아이파크]입주자모집공고_정정공고_241119.pdf
2024-11-08 | C | 2024-11-13 | (24.11.13. 정정공고) 2024000655 힐스테이트 도안리버파크 5단지 입주자모집공고문.pdf
2024-11-07 | C | - | 2024000604_e편한세상 일산 메이포레 3단지 입주자모집공고(정정공고).pdf
2024-10-17 | C | 2024-10-24 | (정정공고 2024.10.24) 2024000592 성남판교 산운마을9단지 대방노블랜드 아파트 우선 분양전환 후 잔여세대 입주자모집공고문.pdf
2024-10-11 | C | 2024-10-17 | 2024000585 두산위브 더센트럴부평 정정공고_20241017.pdf
2024-09-27 | C | - | ★ [B2BL]부천아테라자이 입주자모집공고(정정공고).pdf
2024-09-27 | C | - | 프레스티어자이_입주자모집공고(정정공고).pdf
2024-09-25 | C | 2024-09-30 | (정정공고_2024.09.30) 2024000540 판교원마을 6단지 대광로제비앙 우선 분양 후 잔여세대 입주자모집공고문.pdf
2024-09-20 | C | 2024-09-26 | (정정공고 2024.09.26) 2024000307 의정부 롯데캐슬 나리벡시티 입주자모집공고문.pdf
2024-08-30 | C | 2024-08-30 | (24.08.30. 정정) 2024000290 힐스테이트 이천역 1단지 입주자모집공고문.pdf
2024-08-09 | C | 2024-08-20 | 24.08.20 _ HS 레이크 송도 5차_아파트_입주자모집공고 _ V14 _ 정정공고.pdf
2024-08-07 | C | - | 2024000313_이천 부발역 에피트 입주자모집공고(정정).pdf
2024-07-29 | C | 2024-08-06 | 계양 롯데캐슬 파크시티 1단지 입주자모집 정정공고_20240806.pdf
2024-06-28 | C | 2024-07-02 | (정정공고_2024.07.02) 2024000214 파주 운정3 이지더원(A44BL) 입주자모집공고문.pdf
2024-06-21 | C | 2024-06-27 | 240627 마포자이힐스테이트 라첼스_입주자모집공고(정정공고).pdf
2024-06-21 | C | 2024-06-26 | (정정공고_2024.06.26) 2024000265 산성역 헤리스톤 입주자모집공고문.pdf
2024-06-20 | C | 2024-06-28 | (24.6.28. 정정) 2024000249 과천 디에트르 퍼스티지(S2BL) 입주자모집공고문.pdf
2024-06-14 | C | 2024-06-20 | (24.06.20. 정정공고) 2024000260 롯데캐슬 위너스포레 입주자모집공고문.pdf
2024-06-14 | C | 2024-06-26 | 240626_[붙임1]모집공고_옵션내용 정정_ver2.pdf
2024-06-07 | C | 2024-06-07 | (정정공고_24.06.07) 2024000168 금정역 푸르지오 그랑블 입주자모집공고문.pdf
2024-05-10 | C | 2024-05-17 | 1. 입주자 모집공고_정정공고(안).240517.pdf
2024-04-25 | C | 2024-04-30 | (24.4.30. 정정공고) 2024000177 평택 화양 동문 디 이스트 입주자모집공고문.pdf
2024-04-25 | C | 2024-05-03 | 240503_ 광명 롯데캐슬 시그니처 입주자모집공고문_정정공고-2 (1).pdf
2024-04-24 | C | 2024-04-24 | (24.04.24 정정공고) 2024000175 부천 원미 동문 디 이스트 입주자모집공고문.pdf
2024-04-12 | C | 2024-04-19 | (24.04.19. 정정공고) 2024000148 힐스테이트 죽림더프라우드 A4BL(공공분양주택) 입주자모집공고문.pdf
2024-04-12 | C | 2024-04-19 | (24.04.19. 정정공고) 2024000147 힐스테이트 죽림더프라우드 A2BL(공공분양주택) 입주자모집공고문.pdf
2024-04-12 | C | 2024-04-19 | (24.04.19. 정정공고) 2024000146힐스테이트 죽림더프라우드 A2BL(민영주택) 입주자모집공고문.pdf
2024-04-05 | C | 2024-04-11 | (24.04.11정정)부산장안지구 디에트르 디 오션(B3BL) 입주자모집공고문 정정공고.pdf
2024-02-29 | C | 2024-03-05 | (정정공고 2024.03.05.) 2024000094 지제역 반도체밸리 해링턴 플레이스 입주자모집공고문.pdf
2024-02-29 | C | 2024-03-06 | (정정공고 2024.03.06) 2024000083 한화포레나 안산고잔2차 입주자모집공고문.pdf
2024-02-29 | C | 2024-03-05 | (정정공고 2024.03.05) 2024000080 두산위브더제니스 센트럴 용인 입주자모집공고문.pdf
2024-02-29 | C | 2024-03-06 | (정정공고 2024.03.06.) 2024000066 분당 금호어울림 그린파크 입주자모집공고문.pdf
2024-02-29 | C | 2024-03-05 | (정정공고 2024.03.05.) 2024000001 더샵 둔촌포레 입주자모집공고문.pdf
2024-02-22 | C | 2024-02-28 | 경희궁 유보라 아파트 입주자모집정정공고_20240228.pdf
2024-02-22 | C | 2024-02-27 | (24.02.27 정정공고) 2024000004 e편한세상 검단 에코비스타 입주자모집공고문.pdf
2024-02-16 | C | 2024-02-16 | (24.2.16.정정공고)2024000064 힐스테이트 두정역 입주자모집공고문.pdf
2024-02-08 | C | - | 2023000617 판교TH212(판교대장지구 B2,B3BL) 입주자모집공고_정정.pdf
2024-02-07 | C | 2024-02-16 | 2024000012 영통자이 센트럴파크 입주자모집공고문_정정(2024.02.16.).pdf
2024-01-26 | C | 2024-02-21 | (24.02.21. 정정공고) 2024000027 장성 남양휴튼 리버파크 입주자모집공고문.pdf
2024-01-09 | C | 2024-01-18 | (24.1.18 정정)2023000689 어등산 진아리채 리버필드 입주자모집공고문.pdf
2025-11-28 | C | 2025-12-03 | (25.12.03 정정공고) 2025000587 e편한세상 내포 에듀플라츠(민영주택) 입주자모집공고문.pdf
2025-11-28 | C | 2025-12-03 | (25.12.03 정정공고) 2025000586 e편한세상 내포 에듀플라츠(공공주택) 입주자모집공고문.pdf
2025-11-21 | C | 2025-11-25 | 2025000560 시티오씨엘 8단지 입주자모집공고문(정정)_'25.11.25.pdf
2025-11-14 | C | 2025-11-18 | (25.11.18.정정공고) 2025000565 대상 웰라움 순창 입주자모집공고문.pdf
2025-11-14 | C | 2025-11-18 | (25.11.18.정정공고) 2025000542 울산 다운2지구 유승한내들 에듀포레 입주자모집공고문.pdf
2025-10-10 | C | 2025-10-16 | (25.10.16.정정공고)2025000462 더파크 비스타동원 입주자모집공고문.pdf
2025-10-02 | C | 2025-10-13 | (정정공고_2025.10.13.)2025000430 힐스테이트 이수역센트럴 입주자모집공고문.pdf
2025-09-12 | C | 2025-09-18 | (250918정정공고)2025000367 서면 어반센트 데시앙 입주자모집공고문.pdf
2025-07-25 | C | 2025-07-28 | (25.7.28. 정정공고) 2025000260 트리븐 창원 입주자모집공고문.pdf
2025-07-11 | C | 2025-07-16 | 25.07.16_클러스터용인 경남아너스빌_입주자모집공고(안)_(최종)(정정).pdf
2025-06-27 | C | - | (정정)2025000267리버센트푸르지오위브_입주자모집공고문.pdf
2025-06-27 | C | 2025-06-30 | (정정공고 2025.06.30) 2025000249 송도역 한신더휴 프레스턴 입주자모집공고문.pdf
2025-06-27 | C | 2025-07-02 | (25.07.02. 정정공고) 2025000163 쌍용 더 플래티넘 서면 입주자모집공고문.pdf
2025-06-26 | C | 2025-07-04 | (2025.7.04. 추가 정정)_오티에르 포레 입주자모집공고.pdf
2025-06-05 | C | 2025-06-05 | (2025.6.5. 추가 정정) 2025000179 여주역 로제비앙 더센텀 입주자모집공고문.pdf
2025-04-25 | C | - | ★★(청약홈 정정)수원이목2차(A3BL) 디에트르 입주자 모집공고.pdf
2025-04-18 | C | 2025-04-22 | (25.04.22. 정정공고) 2025000113 더샵 당리센트리체 입주자모집공고문.pdf
2025-01-24 | C | 2025-01-31 | (25.01.31. 정정공고) 2024000750 남울산 노르웨이숲 입주자모집공고문.pdf
2025-01-17 | C | 2025-01-22 | (25.1.22. 정정) 2024000396 부천 중앙하이츠 심곡 102동 입주자모집공고문.pdf
2026-06-26 | C | 2026-07-02 | (26.07.02.정정)2026000300 천안 아이파크 시티 1단지(2회차) 입주자모집공고문.pdf
"""  # noqa: E501
NATIONAL_COLLECTED_AT = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def _real_review_rows() -> list[tuple[str, date, DocumentKind, date | None]]:
    rows = []
    for line in REAL_REVIEW_NAMES.strip("\n").split("\n"):
        notice, kind, corrected, filename = line.split(" | ", 3)
        rows.append(
            (
                filename,
                date.fromisoformat(notice),
                CORR if kind == "C" else ORIG,
                None if corrected == "-" else date.fromisoformat(corrected),
            )
        )
    return rows


def test_real_review_table_is_complete() -> None:
    rows = _real_review_rows()
    assert len(rows) == 162 and len({r[0] for r in rows}) == 162
    assert sum(r[2] is CORR for r in rows) == 161
    assert sum(r[2] is CORR and r[3] is None for r in rows) == 36


@pytest.mark.parametrize(
    ("filename", "notice_date", "kind", "corrected_on"),
    _real_review_rows(),
    ids=[f"real{i:03d}" for i in range(162)],
)
def test_classify_filename_real_names(
    filename: str, notice_date: date, kind: DocumentKind, corrected_on: date | None
) -> None:
    info = ca.classify_filename(filename, notice_date, NATIONAL_COLLECTED_AT)
    assert info.kind is kind
    assert info.correction_date == corrected_on
    # 날짜를 못 읽은 정정본만 확인 대상
    assert (info.review_reason is not None) is (kind is CORR and corrected_on is None)
    if info.review_reason is not None:
        assert info.review_reason.startswith("correction in filename without a date")


@pytest.mark.parametrize(
    ("filename", "kind", "corrected_on", "reason"),
    [
        # 지명 속 '정정'은 표시가 아니다. 같은 이름에 진짜 표시가 있으면 그것을 본다
        ("정정마을 3단지 입주자모집공고.pdf", ORIG, None, "inside another word"),
        (
            "세종 정정로 아파트(정정공고 2026.03.05) 입주자모집공고.pdf",
            CORR,
            date(2026, 3, 5),
            None,
        ),
        ("추정정보 입주자모집공고.pdf", ORIG, None, "inside another word"),
        # 공고일-30일보다 이른 날짜, 수집일 뒤의 날짜, 달력에 없는 날짜는 쓰지 않는다
        ("(2025.11.01.정정)x.pdf", CORR, None, "more than 30 days before"),
        ("(2026.12.25.정정)x.pdf", CORR, None, "after the collection date"),
        ("(2026.02.30.정정)x.pdf", CORR, None, "not a calendar date"),
        # 가장 가까운 날짜가 틀리면 다음으로 가까운 날짜를 쓰고 그 사실을 남긴다
        ("(2026.02.30.정정) 2026.03.05 x.pdf", CORR, date(2026, 3, 5), "ignored filename date"),
        # 여러 날짜: '정정'에 가장 가까운 것
        ("20260301_x 모집공고_정정공고_20260310.pdf", CORR, date(2026, 3, 10), None),
        ("x_정정공고(1블럭)_0706.pdf", CORR, None, "'0706' not used"),
        ("2026000672 x 입주자모집공고문(정정공고)_03.12.pdf", CORR, None, "'03.12' not used"),
        ("x 입주자모집공고(수정공고).pdf", ORIG, None, "'수정공고', not 정정"),
        ("%282026.03.05.%EC%A0%95%EC%A0%95%29x.pdf", CORR, date(2026, 3, 5), None),  # 인코딩된 채
        ("(26.3.5 최종정정)x.pdf", CORR, date(2026, 3, 5), None),
        ("(정정사항 반영) 26.03.05 x.pdf", CORR, date(2026, 3, 5), None),
        # 흔한 정정 표기: 앞의 '재'·'공고', 뒤의 '반영(본)'·'완료'·'후'·'판'
        ("(재정정공고)2026000001 XX 입주자모집공고문.pdf", CORR, None, "without a date"),
        ("XX 입주자모집공고정정(26.03.10).pdf", CORR, date(2026, 3, 10), None),
        ("XX 입주자모집공고_정정반영본_260310.pdf", CORR, date(2026, 3, 10), None),
        ("XX 입주자모집공고_정정반영_260310.pdf", CORR, date(2026, 3, 10), None),
        ("XX(정정완료)_260310.pdf", CORR, date(2026, 3, 10), None),
        ("XX(정정후)_260310.pdf", CORR, date(2026, 3, 10), None),
        ("XX 입주자모집공고(정정판).pdf", CORR, None, "without a date"),
        # 지명은 여전히 표시가 아니다
        ("세종 정정로 아파트 입주자모집공고.pdf", ORIG, None, "inside another word"),
    ],
)
def test_classify_filename_tokens_and_date_window(
    filename: str, kind: DocumentKind, corrected_on: date | None, reason: str | None
) -> None:
    info = ca.classify_filename(filename, date(2026, 3, 1), DAY1)
    assert (info.kind, info.correction_date) == (kind, corrected_on)
    if reason is None:
        assert info.review_reason is None
    else:
        assert info.review_reason is not None and reason in info.review_reason


# ---------------------------------------------------------------------------
# PDF 1-2쪽 내용 확인
# ---------------------------------------------------------------------------

ND = date(2026, 3, 1)


def test_scan_correction_text_reads_box_and_date() -> None:
    page = (
        "세종스마트시티 엘 수자인 입주자모집공고 (정정)\n청약Home 앱 설치 바로가기\n"
        "※ 정정 내용 : 최초 입주자모집공고 내용 중 발코니 확장비가 오표기되어 "
        "2026.03.12. 다음과 같이 정정합니다.\n■ 42P 발코니 확장비 (변경전) ... (변경후)"
    )
    info = ca.scan_correction_text([page, "2쪽"], ND, DAY1)
    assert info.status == "ok" and info.is_correction
    assert set(info.markers) >= {"아래와 같이 정정", "정정합니다", "정정내용", "제목 (정정)"}
    assert info.weak_markers == ("변경 전/후",)
    assert info.correction_date == date(2026, 3, 12) and info.date_note is None


@pytest.mark.parametrize(
    ("text", "corrected_on"),
    [
        ("공고한 ‘x’를 아래와 같이 2026.03.17(월)자로 정정 공고합니다.", date(2026, 3, 17)),
        ("[정정공고 : 2026.03.11] 입주자모집공고 정정 안내", date(2026, 3, 11)),
        ("주택과-45911호(2026.03.11.)로 입주자모집공고 정정 승인완료", date(2026, 3, 11)),
        ("'26.03.20. 아래와 같이 정정합니다", date(2026, 3, 20)),
        ("2026년 3월 9일 다음과 같이 정정합니다", date(2026, 3, 9)),
        # 원공고일을 말하는 문장은 정정일이 아니다
        ("※ 2026.03.01.(금)일자로 공고한 ‘x’와 관련하여 아래와 같이 정정공고 합니다", None),
        ("2026년 3월 1일 게재된 입주자 모집공고를 다음과 같이 정정합니다", None),
    ],
)
def test_scan_correction_text_dates(text: str, corrected_on: date | None) -> None:
    info = ca.scan_correction_text([text], ND, DAY1)
    assert info.is_correction
    assert info.correction_date == corrected_on


def test_scan_correction_text_drops_dates_outside_the_window() -> None:
    info = ca.scan_correction_text(["2025.01.02. 아래와 같이 정정합니다"], ND, DAY1)
    assert info.is_correction and info.correction_date is None
    assert info.date_note is not None and "more than 30 days before" in info.date_note


@pytest.mark.parametrize(
    ("text", "markers", "weak", "support"),
    [
        # 낱말 사이가 NUL로 나온 PDF, 글자마다 띄운 제목
        ("내용\x00중\x00일부를\x00정정\x00하였습니다.", ("정정합니다",), (), ()),
        ("■ 정 정 내 용 : 주소 표기", ("정정내용",), (), ()),
        ("[공고정정사항] 4페이지 오타 수정", ("정정내용", "공고정정"), (), ()),
        # 원공고에 흔한 문장은 표지가 아니다
        (
            "일정은 변경될 수 있으며 ‘세대’의 정의가 변경되었습니다. 정정마을 3단지",
            (),
            (),
            (),
        ),
        ("주택형 변경 전 ... 변경 후", (), ("변경 전/후",), ()),
        ("구분 기 존 정 정 | 40P → 41P", (), (), ("기존/정정",)),
        ("입주자모집공고를 아래와 같이 변경 공고합니다", (), (), ("아래와 같이 변경",)),
        # 원공고의 조건·예고 안내문은 정정 표지가 아니다
        ("본 공고 내용 중 오류가 있을 경우 정정하여 재공고할 수 있습니다.", (), (), ()),
        ("공고 이후 정정사항은 홈페이지에 게시합니다", (), (), ()),
        ("정정내용이 있으면 홈페이지에 게시할 예정입니다", (), (), ()),
        # 같은 글에 조건 없는 자리가 있으면 센다
        (
            "오류가 있을 경우 정정하여 재공고할 수 있습니다. 4쪽 주소를 정정하였습니다",
            ("정정합니다",),
            (),
            (),
        ),
        # 1쪽 앞부분의 짧은 정정 메모('정정전'만 있고 '정정후'는 없음): 약한 표지
        (
            "*고객상담 대표번호 정정전 1533-0507 14page,17page 고객상담 대표번호 1533-2612 변경",
            (),
            ("앞쪽 정정전/변경전",),
            (),
        ),
    ],
)
def test_scan_correction_text_markers(
    text: str, markers: tuple[str, ...], weak: tuple[str, ...], support: tuple[str, ...]
) -> None:
    info = ca.scan_correction_text([text], ND, DAY1)
    assert (info.markers, info.weak_markers, info.support_markers) == (markers, weak, support)


def test_scan_correction_text_head_memo_only_counts_near_the_top() -> None:
    late = "가" * 400 + " 대표번호 정정전 1533-0507"
    assert ca.scan_correction_text([late], ND, DAY1).weak_markers == ()
    # 2쪽 첫머리도 1쪽 앞부분이 아니다
    assert ca.scan_correction_text(["x", "변경전 1533"], ND, DAY1).weak_markers == ()
    memo = ca.scan_correction_text(["대표번호 정정전 1533-0507 → 1533-2612 변경"], ND, DAY1)
    cl = ca.classify_document("x.pdf", ND, DAY1, memo)
    assert cl.kind is ORIG
    assert any("weak correction marker" in r for r in cl.reasons)


def test_scan_correction_text_title_span() -> None:
    title = "x 입주자모집 정정공고 청약Home 앱 설치 바로가기"
    assert "제목 정정공고" in ca.scan_correction_text([title], ND, DAY1).markers
    # 1쪽 뒤쪽(제목이 아닌 곳)의 '정정공고' 한 낱말은 약한 표지일 뿐이다
    late = "가" * 400 + " 정정공고"
    info = ca.scan_correction_text([late], ND, DAY1)
    assert info.markers == () and info.weak_markers == ("정정공고",)


def test_check_pdf_content_status(tmp_path: Path) -> None:
    assert ca.check_pdf_content(tmp_path / "none.pdf").status == "missing"
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.6")

    def broken(_: Path) -> list[str]:
        raise ValueError("bad xref")

    info = ca.check_pdf_content(pdf, reader=broken)
    assert info.status == "error" and "bad xref" in (info.date_note or "")
    assert ca.check_pdf_content(pdf, reader=lambda _: ["", " \x00"]).status == "no_text"
    assert ca.scan_correction_text([], ND, DAY1).status == "no_text"


# ---------------------------------------------------------------------------
# 파일명 + 내용 → 판정
# ---------------------------------------------------------------------------

BOX = ca.ContentInfo("ok", ("정정합니다",), correction_date=date(2026, 3, 9))
BOX_NO_DATE = ca.ContentInfo("ok", ("정정합니다",))
QUIET = ca.ContentInfo("ok")
WEAK = ca.ContentInfo("ok", weak_markers=("변경 전/후",))
SUPPORT = ca.ContentInfo("ok", support_markers=("기존/정정",))
NO_TEXT = ca.ContentInfo("no_text")
DATED = "(2026.03.09.정정)x.pdf"


@pytest.mark.parametrize(
    ("filename", "content", "inferred", "expected", "reason"),
    [
        (DATED, BOX, False, ("correction", "both", "2026-03-09", "content_date"), None),
        (
            "(2026.03.10.정정)x.pdf",
            BOX,
            False,
            ("correction", "both", "2026-03-09", "content_date"),
            "differs from filename date 2026-03-10",
        ),
        (DATED, BOX_NO_DATE, False, ("correction", "both", "2026-03-09", "filename_date"), None),
        (
            DATED,
            QUIET,
            False,
            ("correction", "filename", "2026-03-09", "filename_date"),
            "no correction marker",
        ),
        (
            DATED,
            NO_TEXT,
            False,
            ("correction", "filename", "2026-03-09", "filename_date"),
            "content not checked (no_text)",
        ),
        (DATED, WEAK, False, ("correction", "both", "2026-03-09", "filename_date"), None),
        (DATED, SUPPORT, False, ("correction", "both", "2026-03-09", "filename_date"), None),
        (DATED, None, False, ("correction", "filename", "2026-03-09", "filename_date"), None),
        ("x.pdf", BOX, False, ("correction", "content", "2026-03-09", "content_date"), None),
        (
            "x.pdf",
            BOX_NO_DATE,
            False,
            ("correction", "content", "2026-03-01", "notice_date"),
            "correction date unknown; base_date falls back to notice_date 2026-03-01",
        ),
        ("x.pdf", WEAK, False, ("original", "filename", "2026-03-01", "notice_date"), "weak"),
        ("x.pdf", SUPPORT, False, ("original", "filename", "2026-03-01", "notice_date"), None),
        (
            "x.pdf",
            ca.ContentInfo("error", date_note="PdfminerException: Unexpected EOF"),
            False,
            ("original", "filename", "2026-03-01", "notice_date"),
            "pages 1-2 could not be read (error: PdfminerException: Unexpected EOF)",
        ),
        ("x.pdf", NO_TEXT, False, ("original", "filename", "2026-03-01", "notice_date"), None),
        (
            "x.pdf",
            QUIET,
            True,
            ("correction", "inferred", "2026-03-01", "notice_date"),
            "correction date unknown",
        ),
        (
            "(정정)x.pdf",
            QUIET,
            False,
            ("correction", "filename", "2026-03-01", "notice_date"),
            "correction date unknown",
        ),
        (
            "정정마을 x.pdf",
            QUIET,
            False,
            ("original", "filename", "2026-03-01", "notice_date"),
            None,
        ),
        (
            "정정마을 x.pdf",
            NO_TEXT,
            False,
            ("original", "filename", "2026-03-01", "notice_date"),
            "inside another word",
        ),
        # 내용·추론으로만 정정본이면 '정정' 낱말 없는 파일명 날짜(공고일 뒤 ~ 수집일)를 쓴다
        (
            "260307_x_모집공고(수정공고).pdf",
            BOX_NO_DATE,
            False,
            ("correction", "content", "2026-03-07", "filename_date"),
            "correction date 2026-03-07 taken from a filename date without a 정정 mark",
        ),
        (
            "x 모집공고 260303 (260306).pdf",
            QUIET,
            True,
            ("correction", "inferred", "2026-03-06", "filename_date"),
            "(also 2026-03-03)",
        ),
        # 공고일 당일·그 전·수집일 뒤의 날짜는 정정일이 아니다
        (
            "260301_x.pdf",
            BOX_NO_DATE,
            False,
            ("correction", "content", "2026-03-01", "notice_date"),
            "correction date unknown",
        ),
        (
            "x_261231.pdf",
            BOX_NO_DATE,
            False,
            ("correction", "content", "2026-03-01", "notice_date"),
            "correction date unknown",
        ),
        # 내용 날짜가 있으면 파일명 날짜는 보지 않는다
        ("260307_x.pdf", BOX, False, ("correction", "content", "2026-03-09", "content_date"), None),
        # 원공고는 파일명 날짜로 기준일을 바꾸지 않는다
        ("260307_x.pdf", QUIET, False, ("original", "filename", "2026-03-01", "notice_date"), None),
    ],
)
def test_classify_document(
    filename: str,
    content: ca.ContentInfo | None,
    inferred: bool,
    expected: tuple[str, str, str, str],
    reason: str | None,
) -> None:
    cl = ca.classify_document(filename, ND, DAY1, content, inferred)
    assert (cl.kind.value, cl.kind_source, cl.base_date.isoformat(), cl.base_date_source) == (
        expected
    )
    if expected[0] == "original":
        assert cl.correction_date is None
    if reason is None:
        assert cl.reasons == ()
    else:
        assert any(reason in r for r in cl.reasons), cl.reasons


def test_classify_document_without_notice_date_falls_back_to_collection_day() -> None:
    cl = ca.classify_document("x.pdf", None, DAY3, QUIET)
    assert (cl.base_date, cl.base_date_source) == (date(2026, 12, 7), "collected_at")
    assert cl.reasons == ("notice date unknown; base_date falls back to collected_at 2026-12-07",)


def test_content_only_correction_is_counted(tmp_path: Path) -> None:
    site = FakeSite(1)
    body = "%PDF-1.6 단지0 입주자모집공고 [정정공고] 2026.03.04. 아래와 같이 정정합니다".encode()
    site.files[("90000", "1")] = (200, body, "2026000000 단지0 입주자모집공고문.pdf")
    stats = _collect(site, tmp_path, DAY1)
    assert (stats.content_corrections, stats.first_is_correction, stats.needs_review) == (1, 1, 0)
    (line,) = _manifest_lines(tmp_path)
    assert (line["kind"], line["kind_source"], line["base_date"]) == (
        "correction",
        "content",
        "2026-03-04",
    )


# ---------------------------------------------------------------------------
# 상세 화면: LH 공고 (공고문 파일 없이 LH청약플러스 링크만)
# ---------------------------------------------------------------------------

LH_BUTTON = (
    '<a href="https://apply.lh.or.kr/lhapply/apply/wt/wrtanc/selectWrtancList.do?mi=1027" '
    'class="radius_btn" target="_blank">LH청약플러스<br>바로가기</a>'
)


def test_parse_detail_marks_lh_only_pages() -> None:
    notice = ca.NoticeRef("2025000642", "2025000642", "인천", "국민", "분양주택", "영종 A24", None)
    page = ca.parse_detail(_detail("2025000642", "영종 A24", [LH_BUTTON]), notice)
    assert page.attachments == [] and page.recognised and page.lh_link
    # 사업주체 홈페이지 링크나 글자 없는 LH 주소만으로는 LH 화면이라 하지 않는다
    plain = '<a href="https://apply.lh.or.kr">https://apply.lh.or.kr</a>'
    assert not ca.parse_detail(_detail("2025000642", "영종 A24", [plain]), notice).lh_link


def test_lh_only_notice_is_counted_and_listed(tmp_path: Path) -> None:
    site = FakeSite(2)
    h1 = _hmno(1)
    site.details[h1] = _detail(h1, "단지1", [LH_BUTTON])
    logs: list[str] = []
    stats = _collect(site, tmp_path, DAY1, log=logs.append)
    assert (stats.downloaded, stats.no_attachment, stats.no_attachment_lh) == (1, 1, 1)
    assert stats.no_attachment_ids == [h1] and stats.needs_review == 0
    assert any("LH청약플러스" in m and h1 in m for m in logs)


def test_main_notices_option_collects_only_those(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    site = FakeSite(12)
    _patch_client(monkeypatch, site.handler)
    ids = tmp_path / "ids.txt"
    ids.write_text(f"{_hmno(1)}\n{_hmno(10)}\n", encoding="utf-8")
    ca.main(["--begin", "202601", "--end", "202612", "--out", str(tmp_path), "--notices", str(ids)])
    assert [f["houseManageNo"] for f in site.detail_forms] == [_hmno(1), _hmno(10)]
    assert [r["notice_id"] for r in _manifest_lines(tmp_path)] == [_hmno(1), _hmno(10)]
    assert '"downloaded": 2' in capsys.readouterr().out
    with pytest.raises(SystemExit):
        ca.main(["--begin", "202601", "--end", "202612", "--notices", "2026000001,abc"])


@pytest.mark.parametrize("value", [",", "  ", "EMPTY_FILE"])
def test_main_rejects_empty_notices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    """빈 --notices는 아무 공고도 고르지 않은 채 목록을 끝까지 넘기므로 시작하지 않는다."""
    site = FakeSite(3)
    _patch_client(monkeypatch, site.handler)
    if value == "EMPTY_FILE":
        empty = tmp_path / "ids.txt"
        empty.write_text("\n", encoding="utf-8")
        value = str(empty)
    with pytest.raises(SystemExit) as exc:
        ca.main(
            ["--begin", "202601", "--end", "202612", "--out", str(tmp_path), "--notices", value]
        )
    assert exc.value.code == 2
    assert "no 주택관리번호" in capsys.readouterr().err
    assert site.detail_forms == []


# ---------------------------------------------------------------------------
# reclassify (오프라인 다시 판정)
# ---------------------------------------------------------------------------

STAMP = datetime(2026, 12, 5, 1, 2, 3, tzinfo=UTC)  # 한국 10:02:03


def _legacy_manifest(out: Path) -> bytes:
    """예전 형식 줄들 + PDF 파일. 내용은 가짜 PDF 글(_fake_pdf_text)로 정한다."""
    rows = [
        # 1: 파일명·내용 모두 조용한 원공고
        ("applyhome-2026000001-1-1", "original", "2026000001 a.pdf", "a"),
        # 2: 예전 규칙이 놓친 꼬리 '(정정)' + 내용 정정일
        (
            "applyhome-2026000002-1-1",
            "original",
            "2026000002 b 입주자모집공고문(정정).pdf",
            "b 2026.03.10. 아래와 같이 정정합니다",
        ),
        # 3: 파일명은 조용한데 1쪽에 정정 상자
        ("applyhome-2026000003-1-1", "original", "2026000003 c.pdf", "c [정정공고] 정정 내용"),
        # 4: 퍼센트 인코딩된 채 저장된 파일명, 내용은 조용함
        (
            "applyhome-2026000004-1-1",
            "correction",
            "%282026.03.09.%EC%A0%95%EC%A0%95%29d.pdf",
            "d",
        ),
    ]
    (out / "pdf").mkdir(parents=True)
    lines = []
    for doc_id, kind, filename, text in rows:
        (out / "pdf" / f"{doc_id}.pdf").write_bytes(f"%PDF-1.6 {text}".encode())
        rec = _legacy_record(doc_id, kind, filename, "2026-03-01")
        rec["path"] = f"pdf/{doc_id}.pdf"
        lines.append(json.dumps(rec, ensure_ascii=False))
    # 5: 수집 때 정한 사실(같은 공고의 새 판 'inferred', 한 화면 여러 파일)은 남긴다
    inferred = _legacy_record("applyhome-2026000001-2-1", "correction", "a2.pdf", "2026-03-01")
    inferred.update(
        path="pdf/applyhome-2026000001-2-1.pdf",
        corrects_document_id="applyhome-2026000001-1-1",
        kind_source="inferred",
        base_date="2026-12-04",
        base_date_source="collected_at",
        review_reason="2 new 모집공고문 files on one detail page; versions not chained",
    )
    (out / "pdf" / "applyhome-2026000001-2-1.pdf").write_bytes(b"%PDF-1.6 a2")
    lines.append(json.dumps(inferred, ensure_ascii=False))
    body = ("\n".join(lines) + "\n").encode("utf-8")
    (out / "manifest.jsonl").write_bytes(body)
    return body


def _reclassify(out: Path, **kw: object) -> ca.ReclassifySummary:
    kw.setdefault("now", lambda: STAMP)
    return ca.reclassify(out, content_checker=_text_checker, log=_quiet, **kw)  # type: ignore[arg-type]


def test_reclassify_rewrites_with_backup_and_is_idempotent(tmp_path: Path) -> None:
    original = _legacy_manifest(tmp_path)
    summary = _reclassify(tmp_path)
    assert (summary.total, summary.changed, summary.written) == (5, 5, True)
    assert summary.transitions == {"original->correction": 2}
    assert summary.before["kind"] == {"correction": 2, "original": 3}
    assert summary.after["kind"] == {"correction": 4, "original": 1}
    assert summary.after["kind_source"] == {"both": 1, "content": 1, "filename": 2, "inferred": 1}
    assert summary.content_status == {"ok": 5}
    backup = tmp_path / "manifest.jsonl.bak-20261205T100203"
    assert summary.backup == str(backup) and backup.read_bytes() == original

    lines = {r["document_id"]: r for r in _manifest_lines(tmp_path)}
    assert list(lines["applyhome-2026000001-1-1"])[:15] == LEGACY_KEYS  # 키 순서 유지
    b = lines["applyhome-2026000002-1-1"]
    assert (b["kind"], b["kind_source"], b["correction_date"], b["base_date_source"]) == (
        "correction",
        "both",
        "2026-03-10",
        "content_date",
    )
    c = lines["applyhome-2026000003-1-1"]
    assert (c["kind"], c["kind_source"], c["base_date"]) == ("correction", "content", "2026-03-01")
    assert "correction date unknown" in c["review_reason"]
    d = lines["applyhome-2026000004-1-1"]
    assert d["filename"] == "(2026.03.09.정정)d.pdf"  # 풀어서 저장
    assert (d["kind_source"], d["base_date"]) == ("filename", "2026-03-09")
    assert "no correction marker" in d["review_reason"]
    e = lines["applyhome-2026000001-2-1"]
    assert (e["kind_source"], e["corrects_document_id"]) == (
        "inferred",
        "applyhome-2026000001-1-1",
    )
    assert (e["base_date"], e["base_date_source"]) == ("2026-03-01", "notice_date")
    assert "2 new 모집공고문 files on one detail page" in e["review_reason"]
    assert len(summary.review) == 3

    # 다시 판정한 manifest도 그대로 읽힌다
    records = ca.load_manifest(tmp_path / "manifest.jsonl")
    assert {r.document_id: r.to_source_document().base_date for r in records}[
        "applyhome-2026000002-1-1"
    ] == date(2026, 3, 10)

    # 두 번째 실행: 바뀐 것이 없으면 쓰지도, 백업을 만들지도 않는다
    rewritten = (tmp_path / "manifest.jsonl").read_bytes()
    again = _reclassify(tmp_path, now=lambda: datetime(2026, 12, 6, tzinfo=UTC))
    assert (again.changed, again.written, again.transitions) == (0, False, {})
    assert again.after == summary.after and len(again.review) == 3
    assert (tmp_path / "manifest.jsonl").read_bytes() == rewritten
    assert len(list(tmp_path.glob("manifest.jsonl.bak-*"))) == 1
    assert not (tmp_path / ca.LOCK_NAME).exists()


@pytest.mark.parametrize("kind_source", ["content", "both", "filename"])
def test_reclassify_keeps_a_later_version_a_correction_when_its_pdf_is_gone(
    kind_source: str,
) -> None:
    """같은 공고의 둘째 판(corrects_document_id 있음)은 PDF를 못 읽어도 원공고가 되지 않는다."""
    rec = _legacy_record("applyhome-2026000001-2-1", "correction", "x.pdf", "2026-03-01")
    rec.update(
        corrects_document_id="applyhome-2026000001-1-1",
        kind_source=kind_source,
        correction_date="2026-03-09",
        base_date="2026-03-09",
        base_date_source="content_date",
    )
    out = ca.reclassify_record(rec, ca.ContentInfo("missing"))
    assert (out["kind"], out["kind_source"], out["corrects_document_id"]) == (
        "correction",
        "inferred",
        "applyhome-2026000001-1-1",
    )
    assert "pages 1-2 could not be read (missing)" in out["review_reason"]
    # 첫 판(corrects_document_id 없음)은 예전대로 원공고
    rec.update(corrects_document_id=None)
    assert ca.reclassify_record(rec, ca.ContentInfo("missing"))["kind"] == "original"


def test_reclassify_dry_run_writes_nothing(tmp_path: Path) -> None:
    original = _legacy_manifest(tmp_path)
    (tmp_path / ca.LOCK_NAME).write_text("pid=1", encoding="utf-8")  # 수집 중이어도 읽기만 한다
    summary = _reclassify(tmp_path, dry_run=True)
    assert summary.changed == 5 and not summary.written and summary.backup is None
    assert (tmp_path / "manifest.jsonl").read_bytes() == original
    assert not list(tmp_path.glob("manifest.jsonl.bak-*"))
    assert "manifest not written" in ca.format_summary(summary)
    with pytest.raises(ca.CollectorBusyError):  # 실제로 쓰려면 잠금을 지킨다
        _reclassify(tmp_path)


def test_main_reclassify_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _legacy_manifest(tmp_path)
    real = ca.check_pdf_content

    def fake(path: Path, notice_date: date | None, at: datetime) -> ca.ContentInfo:
        return real(path, notice_date, at, reader=_fake_pdf_text)

    monkeypatch.setattr(ca, "check_pdf_content", fake)
    ca.main(["reclassify", "--out", str(tmp_path), "--dry-run"])
    out = capsys.readouterr().out
    assert "records: 5, changed: 5" in out and "original->correction" in out
    assert "manifest not written" in out
    with pytest.raises(SystemExit) as exc:
        ca.main(["reclassify", "--out", str(tmp_path / "missing")])
    assert exc.value.code == 2


SEJONG = DATA / "applyhome"


@pytest.mark.skipif(not REPO_MANIFEST.exists(), reason="no collected manifest in this checkout")
def test_reclassify_dry_run_on_sejong_pdfs_agrees_with_known_corrections() -> None:
    """실제 PDF 15건(정정본 5건). 쓰지 않는다. 2026000570은 내용의 정정일(12-02)이 파일명(12-03)과 다르다."""  # noqa: E501
    before = REPO_MANIFEST.read_bytes()
    known = {r.document_id: r.kind for r in ca.load_manifest(REPO_MANIFEST)}
    summary = ca.reclassify(SEJONG, dry_run=True, log=_quiet)
    assert REPO_MANIFEST.read_bytes() == before
    assert not list(SEJONG.glob("manifest.jsonl.bak-*"))
    assert summary.content_status == {"ok": 15} and summary.transitions == {}
    assert summary.after["kind"] == {
        "correction": sum(k == "correction" for k in known.values()),
        "original": sum(k == "original" for k in known.values()),
    }
    assert summary.after["kind_source"] == {"both": 5, "filename": 10}
    assert summary.review == [
        "applyhome-2026000570-2026046-6: content date 2026-12-02 differs from filename date "
        "2026-12-03; using the content date"
    ]


@pytest.mark.skipif(not NATIONAL_MANIFEST.exists(), reason="no national manifest in this checkout")
def test_national_manifest_is_consistent_with_filename_rules() -> None:
    """전국 manifest(다시 판정한 뒤): 파일명에 정정 표시가 있으면 정정본이고 출처 칸이 채워져 있다."""  # noqa: E501
    records = ca.load_manifest(NATIONAL_MANIFEST, log=_quiet)
    assert len(records) >= 1600
    for r in records:
        assert r.kind_source in {"filename", "content", "both", "inferred"}
        assert r.base_date_source in {"content_date", "filename_date", "notice_date"}
        info = ca.classify_filename(r.filename)
        if info.kind is CORR:
            assert r.kind == "correction", r.filename
        if r.kind == "correction" and r.correction_date is None:
            assert r.review_reason and "correction date unknown" in r.review_reason
