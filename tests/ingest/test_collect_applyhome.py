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

REPO_MANIFEST = (
    Path(__file__).resolve().parents[2] / "data" / "raw" / "applyhome" / "manifest.jsonl"
)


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


def _collect(site: FakeSite, out: Path, when: datetime, **kw: object) -> ca.CollectStats:
    return ca.collect(
        _http(site.handler),
        out,
        "202601",
        "202612",
        now=lambda: when,
        log=_quiet,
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
    assert ca.compute_base_date(CORR, d2, d1, at) == (d2, "correction_date")
    assert ca.compute_base_date(ORIG, None, d1, at) == (d1, "notice_date")
    assert ca.compute_base_date(CORR, None, d1, at) == (date(2026, 12, 7), "collected_at")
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
    site.files[("90005", "1")] = (200, b"%PDF-1.6 c5", "(2026.03.09.정정)2026000005 단지5.pdf")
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
    assert corr["kind"] == "correction" and corr["kind_source"] == "filename"
    assert corr["corrects_document_id"] is None  # 첫 판
    assert corr["notice_date"] == "2026-03-06"  # 목록의 공고일은 그대로 둔다
    assert corr["correction_date"] == "2026-03-09"
    assert (corr["base_date"], corr["base_date_source"]) == ("2026-03-09", "correction_date")
    assert corr["path"] == "pdf/applyhome-2026000005-90005-1.pdf"  # out_dir 기준
    orig = next(r for r in lines if r["notice_id"] == h[0])
    assert (orig["kind"], orig["base_date"], orig["base_date_source"]) == (
        "original",
        "2026-03-01",
        "notice_date",
    )

    records = ca.load_manifest(tmp_path / "manifest.jsonl")
    rec5 = next(r for r in records if r.notice_id == h[5])
    assert Path(rec5.path) == (tmp_path / "pdf" / "applyhome-2026000005-90005-1.pdf").absolute()
    assert Path(rec5.path).read_bytes() == b"%PDF-1.6 c5"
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
        _http(site.handler), tmp_path, "202601", "202612", now=lambda: DAY3, log=logs.append
    )
    assert (stats.downloaded, stats.inferred_corrections, stats.base_date_fallback) == (1, 1, 1)
    assert any("inferred" in m and h1 in m for m in logs)
    new = _manifest_lines(tmp_path)[-1]
    assert (new["kind"], new["kind_source"]) == ("correction", "inferred")
    assert new["corrects_document_id"] == "applyhome-2026000001-90001-1"
    assert new["correction_date"] is None
    # 정정일을 모르니 수집일(한국 시각)로 대신한다
    assert (new["base_date"], new["base_date_source"]) == ("2026-12-07", "collected_at")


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


def test_unknown_prefix_is_counted_for_review(tmp_path: Path) -> None:
    site = FakeSite(2)
    site.files[("90001", "1")] = (200, b"%PDF-1.6 r", "(2026.03.05.변경공고)2026000001.pdf")
    site.files[("90000", "1")] = (200, b"%PDF-1.6 e", "")
    stats = _collect(site, tmp_path, DAY1)
    assert stats.downloaded == 2 and stats.needs_review == 2
    assert [r.split(":")[0] for r in stats.review] == [
        "applyhome-2026000000-90000-1",
        "applyhome-2026000001-90001-1",
    ]
    lines = _manifest_lines(tmp_path)
    assert [r["kind"] for r in lines] == ["original", "original"]
    assert lines[1]["review_reason"].startswith("unknown filename prefix")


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
