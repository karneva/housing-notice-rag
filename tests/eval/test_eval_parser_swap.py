"""파서 교체 배선(블록 캐시 키·문서별 기록·CLI)과 점검 도구(eval.parser_diag) 단위 테스트.

파서는 가짜 구현이다. 실제 PDF·API를 쓰지 않는다.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from housing_rag.domain import (
    BlockKind,
    Chunk,
    DocumentKind,
    ParsedBlock,
    SourceDocument,
    TableData,
)
from housing_rag.eval import parser_diag as diag
from housing_rag.eval import run as run_mod
from housing_rag.eval.corpus import ManifestDocument, block_cache_file, parse_documents
from housing_rag.eval.dataset import EvalItem, Span
from housing_rag.eval.metrics import ItemOutcome
from housing_rag.ingest.correction_notice import META_SECTION, SECTION_BEFORE
from housing_rag.ingest.parse_pdf import ParseOutcome
from housing_rag.ingest.upstage_client import UpstageAccessError

DOC = "applyhome-2026000570-2026046-6"
CHECKSUM = "ab" * 32


def manifest_document(tmp_path: Path, document_id: str = DOC) -> ManifestDocument:
    pdf = tmp_path / f"{document_id}.pdf"
    pdf.write_bytes(b"%PDF fake")
    return ManifestDocument(
        document=SourceDocument(
            notice_id="2026000570",
            document_id=document_id,
            kind=DocumentKind.ORIGINAL,
            source_url="",
            source_name="청약홈",
            base_date=date(2026, 1, 1),
            collected_at=datetime(2026, 1, 1, tzinfo=UTC),
            checksum=CHECKSUM,
            path=str(pdf),
        ),
        pdf_path=pdf,
        region="세종특별자치시",
        name="",
    )


def text_block(
    text: str, page: int = 1, end_page: int | None = None, doc: str = DOC
) -> ParsedBlock:
    return ParsedBlock(doc, page, BlockKind.TEXT, "", "", text, end_page=end_page)


class FakeParser:
    def __init__(self, name: str, fingerprint: str = "f" * 16, error: str | None = None) -> None:
        self.name = name
        self._fingerprint = fingerprint
        self.error = error
        self.calls: list[str] = []

    def fingerprint(self) -> str:
        return self._fingerprint

    def describe(self) -> dict:
        return {"name": self.name, "fingerprint": self._fingerprint}

    def parse(self, path, document_id: str) -> ParseOutcome:
        self.calls.append(document_id)
        if self.error:
            return ParseOutcome(document_id, [], self.error)
        return ParseOutcome(document_id, [text_block(f"{self.name} 본문")])

    def document_report(self, document_id: str) -> dict:
        if self.name != "upstage":
            return {}
        return {
            "requests": 1,
            "pages_billed": 7,
            "usage_pages": 7,
            "cost_usd": 0.07,
            "models": ["m-1"],
        }


# --- 블록 캐시 키·문서별 기록 --------------------------------------------------------


def test_block_cache_name_keeps_old_form_for_pdfplumber_and_adds_parser_kind(tmp_path) -> None:
    old = block_cache_file(tmp_path, DOC, CHECKSUM, "pdfplumber", "0123456789abcdef")
    new = block_cache_file(tmp_path, DOC, CHECKSUM, "upstage", "0123456789abcdef")
    assert old.name == f"{DOC}-{CHECKSUM[:12]}-0123456789abcdef.pkl"
    assert new.name == f"{DOC}-{CHECKSUM[:12]}-upstage-0123456789abcdef.pkl"


def test_two_parsers_with_same_fingerprint_never_share_cached_blocks(tmp_path) -> None:
    doc = manifest_document(tmp_path)
    cache = tmp_path / "cache"
    current, other = FakeParser("pdfplumber"), FakeParser("upstage")
    a = parse_documents([doc], cache_dir=cache, parser=current)
    b = parse_documents([doc], cache_dir=cache, parser=other)
    assert a.blocks[DOC][0].text == "pdfplumber 본문" and b.blocks[DOC][0].text == "upstage 본문"
    assert (a.parser_name, b.parser_name) == ("pdfplumber", "upstage")
    assert b.cache_hits == 0 and other.calls == [DOC]
    assert b.document_reports[DOC]["pages_billed"] == 7
    assert b.document_reports[DOC]["from_cache"] is False

    again = parse_documents([doc], cache_dir=cache, parser=FakeParser("upstage"))
    assert again.cache_hits == 1 and again.blocks[DOC][0].text == "upstage 본문"
    report = again.document_reports[DOC]  # 캐시 적중 실행에도 처음 파싱한 기록이 남는다
    assert report["from_cache"] is True and "seconds" in report
    assert (report["usage_pages"], report["cost_usd"], report["models"]) == (7, 0.07, ["m-1"])
    # 이번 실행은 파서를 부르지 않았다: '이번 실행' 값은 0이다
    assert (report["requests"], report["pages_billed"]) == (0, 0)


def test_parse_failure_is_recorded_and_not_cached(tmp_path) -> None:
    doc = manifest_document(tmp_path)
    failing = FakeParser("upstage", error="UpstageRequestError: HTTP 413")
    parsed = parse_documents([doc], cache_dir=tmp_path / "cache", parser=failing)
    assert parsed.blocks == {} and parsed.parse_errors == {DOC: "UpstageRequestError: HTTP 413"}
    assert not list((tmp_path / "cache").rglob("*.pkl"))


def test_corpus_config_records_parser_and_billed_pages(tmp_path) -> None:
    parsed = parse_documents(
        [manifest_document(tmp_path)], cache_dir=None, parser=FakeParser("upstage")
    )
    config = run_mod._corpus_config(parsed)
    assert config["parser"] == {"name": "upstage", "fingerprint": "f" * 16}
    assert config["parser_fingerprint"] == "f" * 16
    assert "parse_pages_billed" not in config  # 뜻이 둘로 읽히던 예전 이름은 쓰지 않는다
    assert config["parse_pages_usage"] == 7 and config["parse_cost_usd"] == 0.07
    assert config["parse_pages_billed_this_run"] == 7
    assert config["parse_documents"][DOC]["models"] == ["m-1"]


def _upstage_parser(tmp_path: Path, served: list[int], *, pages: int = 18, **env: str):
    """가짜 HTTP 뒤의 실제 UpstageDocumentParser. served에 응답한 호출마다 쪽 수를 쌓는다."""
    import httpx

    from housing_rag.ingest.upstage_client import (
        UpstageDocumentParser,
        UpstageParseClient,
        UpstageParseSettings,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        served.append(pages)
        usage = {"pages": pages, "standard": list(range(1, pages + 1)), "enhanced": []}
        element = {
            "category": "paragraph",
            "content": {"html": "<p id='0'>본문</p>", "markdown": "", "text": ""},
            "id": 0,
            "page": 1,
        }
        payload = {"api": "2.0", "elements": [element], "model": "m-1", "usage": usage}
        return httpx.Response(200, json=payload)

    settings = UpstageParseSettings.from_env(
        {
            "UPSTAGE_API_KEY": "up_test_key_for_unit_tests",
            "UPSTAGE_PARSE_CACHE_DIR": str(tmp_path / "responses"),
            **env,
        }
    )
    client = UpstageParseClient(settings, httpx.Client(transport=httpx.MockTransport(handler)))
    return UpstageDocumentParser(settings, client, count_pages=lambda pdf: pages)


def test_billed_pages_after_smoke_run_then_block_cache_rerun(tmp_path) -> None:
    """합성 응답. 스모크(응답 캐시만 생김) → 본 실행 → 블록 캐시 적중 재실행의 과금 쪽 수 기록."""
    doc = manifest_document(tmp_path)
    blocks = tmp_path / "blocks"
    served: list[int] = []

    # 1) 스모크: 파서를 직접 불러 한 건만 받는다. 응답 캐시만 생기고 블록 캐시는 없다
    assert _upstage_parser(tmp_path, served).parse(doc.pdf_path, DOC).ok
    assert served == [18] and not blocks.exists()

    # 2) 본 실행: 응답 캐시 적중 + 블록 캐시 미적중. 새 호출은 없지만 말뭉치 쪽 수는 18이다
    main_run = parse_documents([doc], cache_dir=blocks, parser=_upstage_parser(tmp_path, served))
    assert served == [18] and main_run.cache_hits == 0
    config = run_mod._corpus_config(main_run)
    assert config["parse_pages_usage"] == 18 and config["parse_cost_usd"] == 0.18
    assert config["parse_pages_billed_this_run"] == 0
    report = config["parse_documents"][DOC]
    assert (report["requests"], report["cache_hits"], report["from_cache"]) == (0, 1, False)

    # 3) 재실행: 블록 캐시 적중. 호출 0건이고, 말뭉치 쪽 수·비용은 그대로 남는다
    rerun = parse_documents([doc], cache_dir=blocks, parser=_upstage_parser(tmp_path, served))
    assert served == [18] and rerun.cache_hits == 1
    config = run_mod._corpus_config(rerun)
    assert config["parse_pages_usage"] == 18 and config["parse_cost_usd"] == 0.18
    assert config["parse_pages_billed_this_run"] == 0
    report = config["parse_documents"][DOC]
    assert report["from_cache"] is True
    assert (report["requests"], report["cache_hits"], report["pages_billed"]) == (0, 0, 0)


def test_billed_pages_of_first_run_and_block_cache_rerun_without_smoke(tmp_path) -> None:
    """합성 응답. 첫 실행은 새로 과금된 쪽 수가 남고, 블록 캐시 재실행은 0으로 남는다."""
    doc = manifest_document(tmp_path)
    blocks = tmp_path / "blocks"
    served: list[int] = []
    first = run_mod._corpus_config(
        parse_documents([doc], cache_dir=blocks, parser=_upstage_parser(tmp_path, served))
    )
    assert served == [18]
    assert (first["parse_pages_usage"], first["parse_pages_billed_this_run"]) == (18, 18)
    again = run_mod._corpus_config(
        parse_documents([doc], cache_dir=blocks, parser=_upstage_parser(tmp_path, served))
    )
    assert served == [18]
    assert (again["parse_pages_usage"], again["parse_pages_billed_this_run"]) == (18, 0)
    assert again["parse_cost_usd"] == first["parse_cost_usd"] == 0.18


def test_parse_cost_is_unknown_when_a_document_has_pages_but_no_price(tmp_path) -> None:
    served: list[int] = []
    parser = _upstage_parser(tmp_path, served, UPSTAGE_PARSE_PRICE_STANDARD_USD="unknown")
    config = run_mod._corpus_config(
        parse_documents([manifest_document(tmp_path)], cache_dir=None, parser=parser)
    )
    assert config["parse_pages_usage"] == 18 and config["parse_cost_usd"] is None


def test_default_parser_reports_no_billed_pages(tmp_path) -> None:
    parsed = parse_documents(
        [manifest_document(tmp_path)], cache_dir=None, parser=FakeParser("pdfplumber")
    )
    config = run_mod._corpus_config(parsed)
    assert config["parse_pages_usage"] == 0 and config["parse_cost_usd"] == 0.0
    assert config["parse_pages_billed_this_run"] == 0


# --- CLI ------------------------------------------------------------------------


def _write_inputs(tmp_path: Path) -> tuple[Path, Path]:
    doc = manifest_document(tmp_path)
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(
        json.dumps(
            {
                "notice_id": "2026000570",
                "document_id": DOC,
                "notice_date": "2026-01-01",
                "checksum": CHECKSUM,
                "path": str(doc.pdf_path),
                "region": "세종",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    dataset = tmp_path / "qa.jsonl"
    item = {
        "id": "q1",
        "question": "본문이 있나요",
        "category": "schedule",
        "notice_ids": ["2026000570"],
        "gold": [{"document_id": DOC, "page": 1, "quote": "upstage 본문"}],
    }
    dataset.write_text(json.dumps(item, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest, dataset


def test_run_cli_uses_selected_parser_and_records_it(tmp_path, monkeypatch) -> None:
    manifest, dataset = _write_inputs(tmp_path)
    built: list[tuple[str, dict]] = []

    def fake_build(kind: str, **kwargs):
        built.append((kind, kwargs))
        return FakeParser(kind)

    monkeypatch.setattr(run_mod, "build_pdf_parser", fake_build)
    common = [
        "--dataset", str(dataset), "--manifest", str(manifest), "--retriever", "keyword",
        "--results-dir", str(tmp_path / "results"), "--cache-dir", str(tmp_path / "cache"),
    ]  # fmt: skip
    assert run_mod.main([*common, "--name", "default"]) == 0
    extra = ["--parser", "upstage", "--upstage-offline", "--upstage-cache-dir", str(tmp_path / "u")]
    assert run_mod.main([*common, "--name", "swapped", *extra]) == 0
    assert [kind for kind, _ in built] == ["pdfplumber", "upstage"]  # 기본값은 현재 파서
    assert built[0][1]["offline"] is None
    assert built[1][1] == {"env_file": ".env", "cache_dir": str(tmp_path / "u"), "offline": True}
    default = json.loads((tmp_path / "results" / "default.json").read_text(encoding="utf-8"))
    swapped = json.loads((tmp_path / "results" / "swapped.json").read_text(encoding="utf-8"))
    assert default["config"]["corpus"]["parser"]["name"] == "pdfplumber"
    assert swapped["config"]["corpus"]["parser"]["name"] == "upstage"
    assert swapped["config"]["corpus"]["parse_pages_usage"] == 7
    assert swapped["config"]["corpus"]["parse_pages_billed_this_run"] == 7
    assert swapped["metrics"] != {} and swapped["items"][0]["groups_found_at"] == {DOC: 1}


def test_run_cli_stops_with_code_2_on_access_error(tmp_path, monkeypatch, capsys) -> None:
    manifest, dataset = _write_inputs(tmp_path)

    class Refused(FakeParser):
        def parse(self, path, document_id: str) -> ParseOutcome:
            self.calls.append(document_id)
            raise UpstageAccessError("Upstage Document Parse HTTP 403 api_key_is_not_allowed: x")

    refused = Refused("upstage")
    monkeypatch.setattr(run_mod, "build_pdf_parser", lambda kind, **kwargs: refused)
    code = run_mod.main(
        [
            "--dataset",
            str(dataset),
            "--manifest",
            str(manifest),
            "--retriever",
            "keyword",
            "--results-dir",
            str(tmp_path / "results"),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--name",
            "blocked",
            "--parser",
            "upstage",
        ]  # fmt: skip
    )
    assert code == 2 and refused.calls == [DOC]
    assert "HTTP 403" in capsys.readouterr().err
    assert not (tmp_path / "results").exists()  # 숫자 없는 결과 파일을 만들지 않는다


def test_run_cli_stops_with_code_3_when_swapped_parser_misses_documents(
    tmp_path, monkeypatch, capsys
) -> None:
    manifest, dataset = _write_inputs(tmp_path)
    failing = FakeParser("upstage", error="UpstageRequestError: HTTP 400")
    monkeypatch.setattr(run_mod, "build_pdf_parser", lambda kind, **kwargs: failing)
    common = [
        "--dataset", str(dataset), "--manifest", str(manifest), "--retriever", "keyword",
        "--results-dir", str(tmp_path / "results"), "--cache-dir", str(tmp_path / "cache"),
        "--name", "partial", "--parser", "upstage",
    ]  # fmt: skip
    assert run_mod.main(common) == 3
    assert "1/1 documents failed" in capsys.readouterr().err
    assert not (tmp_path / "results").exists()  # 분모가 다른 결과 파일을 만들지 않는다
    assert run_mod.main([*common, "--allow-parse-errors"]) == 0
    result = json.loads((tmp_path / "results" / "partial.json").read_text(encoding="utf-8"))
    assert result["config"]["corpus"]["parse_errors"] == {DOC: "UpstageRequestError: HTTP 400"}


def test_env_file_fills_missing_environment_only(tmp_path, monkeypatch) -> None:
    env = tmp_path / "other.env"
    env.write_text("UPSTAGE_PARSE_MODE=enhanced\nUPSTAGE_PARSE_OCR=force\n", encoding="utf-8")
    monkeypatch.setenv("UPSTAGE_PARSE_OCR", "auto")
    monkeypatch.delenv("UPSTAGE_PARSE_MODE", raising=False)
    run_mod._load_env_file(str(env))
    import os

    assert os.environ["UPSTAGE_PARSE_MODE"] == "enhanced"
    assert os.environ["UPSTAGE_PARSE_OCR"] == "auto"  # 환경 변수가 이긴다
    monkeypatch.delenv("UPSTAGE_PARSE_MODE")


# --- 쪽 번호·구역 ------------------------------------------------------------------


def chunk(text: str, page: int = 1, end_page: int | None = None, section: str = "") -> Chunk:
    return Chunk(
        chunk_key=f"{DOC}:p{page}:{abs(hash(text)) % 1000}",
        notice_id="2026000570",
        document_id=DOC,
        page=page,
        item_no="",
        kind=BlockKind.TEXT,
        heading="",
        text=text,
        content_hash="h",
        metadata={META_SECTION: section} if section else {},
        end_page=end_page,
    )


def test_page_stats_counts_spans_and_uncovered_pages() -> None:
    stats = diag.page_stats([chunk("a", 1), chunk("b", 2, 4), chunk("c", 4)], page_count=6)
    assert stats["chunks"] == 3 and stats["with_page_share"] == 1.0
    assert stats["page_span_histogram"] == {"1": 2, "3": 1}
    assert stats["multi_page_chunks"] == 1 and stats["max_page_span"] == 3
    assert stats["pages_without_chunks"] == [5, 6]
    assert diag.page_stats([chunk("x", 0)])["with_page_share"] == 0.0
    assert diag.page_stats([])["with_page_share"] is None


def test_section_counts() -> None:
    chunks = [chunk("a"), chunk("b", section=SECTION_BEFORE), chunk("c", section=SECTION_BEFORE)]
    assert diag.section_counts(chunks) == {"body": 1, SECTION_BEFORE: 2}


# --- 표 대조 ---------------------------------------------------------------------


def test_table_grid_render_and_cell_diff() -> None:
    a = TableData(("일반", "특별"), ("84A", "84B"), (("10", "5"), ("7", "3")), "", "구분")
    b = TableData(
        ("일 반", "특별", "계"), ("84A", "84B"), (("10", "6", "16"), ("7", "3", "10")), "", "구분"
    )
    assert diag.table_grid(a) == [["구분", "일반", "특별"], ["84A", "10", "5"], ["84B", "7", "3"]]
    assert diag.render_grid(diag.table_grid(a)).splitlines()[:2] == [
        "| 구분 | 일반 | 특별 |",
        "|---|---|---|",
    ]
    assert diag.render_grid([["a|b", "c\td"]], tsv=True) == "a|b\tc d"
    diff = diag.cell_diff(a, b)
    assert (diff["cells_aligned"], diff["cells_same"]) == (4, 3)  # '일반'·'일 반'은 같은 열
    wrong = [r for r in diff["rows"] if not r["same"] and r["a"] is not None and r["b"] is not None]
    assert [(r["row"], r["column"], r["a"], r["b"]) for r in wrong] == [("84A", "특별", "5", "6")]
    rendered = diag.render_cell_diff(diff, ["pdfplumber", "upstage"], only_different=True)
    assert "(없음)" in rendered and "| 84A | 특별 | 5 | 6 | X |" in rendered


def test_tables_on_page_uses_page_range() -> None:
    table = TableData(("값",), ("행",), (("1",),))
    blocks = [
        ParsedBlock(DOC, 3, BlockKind.TABLE, "", "", "t", table=table, end_page=5),
        ParsedBlock(DOC, 6, BlockKind.TABLE, "", "", "t", table=table),
        text_block("글", 4),
    ]
    assert diag.tables_on_page(blocks, 4) == [blocks[0]]
    assert diag.tables_on_page(blocks, 6) == [blocks[1]]


# --- 떨어진 질문의 원인 --------------------------------------------------------------

QUOTE = "당첨자 발표일은 2026.12.15(화)이며 계약 체결은 2026.12.28부터 진행합니다"


def item(forbidden: tuple[Span, ...] = ()) -> EvalItem:
    return EvalItem("q1", "질문", "schedule", ("2026000570",), (Span(DOC, 5, QUOTE),), forbidden)


def classify(chunks: list[Chunk], blocks: list[ParsedBlock], it: EvalItem | None = None) -> str:
    it = it or item()
    return diag.classify_group(it, it.gold, chunks, {DOC: blocks}).cause


def test_cause_ranking_when_a_matching_chunk_exists() -> None:
    assert classify([chunk(f"안내 {QUOTE} 끝", 5)], [text_block(QUOTE, 5)]) == "ranking"


def test_cause_page_when_text_matches_on_another_page() -> None:
    assert classify([chunk(QUOTE, 6)], [text_block(QUOTE, 6)]) == "page"
    # 청크 겹침은 없지만 옆 쪽 블록에 낱말이 다 있다
    assert (
        classify([chunk("다른 글", 5)], [text_block("다른 글", 5), text_block(QUOTE, 4)]) == "page"
    )


def test_cause_notation_when_words_are_on_the_page_but_no_chunk_covers() -> None:
    # 표가 다른 모양으로 와서 낱말은 모두 있지만 순서가 뒤섞이고 두 청크로 갈렸다
    first = "계약 체결은 | 진행합니다 | 2026.12.28부터"
    second = "2026.12.15(화)이며 | 발표일은 | 당첨자"
    chunks = [chunk(first, 5), chunk(second, 5)]
    blocks = [text_block(first + "\n" + second, 5)]
    diagnosis = diag.classify_group(item(), item().gold, chunks, {DOC: blocks})
    assert diagnosis.cause == "notation"
    assert diagnosis.best_coverage_on_page < 0.7 and diagnosis.presence_on_page == 1.0


def test_cause_missing_when_text_is_gone_or_garbled() -> None:
    garbled = "당첨자 발표일은 \ufffd\ufffd\ufffd 이며 계약"
    diagnosis = diag.classify_group(
        item(), item().gold, [chunk(garbled, 5)], {DOC: [text_block(garbled, 5)]}
    )
    assert diagnosis.cause == "missing" and diagnosis.presence_on_page < 0.9


def test_cause_nonciteable_when_match_is_inside_hidden_box_section() -> None:
    chunks = [chunk(QUOTE, 5, section=SECTION_BEFORE)]
    assert classify(chunks, [text_block(QUOTE, 5)]) == "nonciteable"


def test_forbidden_chunk_does_not_count_as_reachable() -> None:
    it = item(forbidden=(Span(DOC, 5, "변경전 문구입니다 확장비 1,000원"),))
    mixed = chunk(f"{QUOTE} 변경전 문구입니다 확장비 1,000원", 5)
    assert classify([mixed], [text_block(mixed.text, 5)], it) == "notation"


def outcome(
    found: dict[str, int], reachable: int = 1, forbidden: list[int] | None = None
) -> ItemOutcome:
    return ItemOutcome(
        id="q1",
        category="schedule",
        status="scored",
        groups_total=1,
        new_group_ranks=sorted(found.values()),
        groups_found_at=found,
        groups_reachable=reachable,
        forbidden_ranks=forbidden or [],
    )


def test_diagnose_drops_only_reports_worse_groups_and_counts_causes() -> None:
    chunks = {DOC: [chunk("표 | 다른 | 모양", 5)]}
    blocks = {DOC: [text_block("표 다른 모양", 5)]}
    same = diag.diagnose_drops(
        [item()], {"q1": outcome({DOC: 2})}, {"q1": outcome({DOC: 1})}, chunks, blocks
    )
    assert same["dropped_groups"] == 0 and same["rows"] == []

    report = diag.diagnose_drops(
        [item()],
        {"q1": outcome({DOC: 2})},
        {"q1": outcome({}, reachable=0, forbidden=[3])},
        chunks,
        blocks,
    )
    assert report["dropped_groups"] == 1 and report["dropped_questions"] == 1
    assert report["by_cause"] == {
        "ranking": 0,
        "page": 0,
        "notation": 0,
        "missing": 1,
        "nonciteable": 0,
    }
    row = report["rows"][0]
    assert (row["id"], row["baseline_rank"], row["candidate_rank"], row["gold_pages"]) == (
        "q1",
        2,
        None,
        [5],
    )
    assert report["forbidden_new"] == ["q1"]
    text = diag.render_drops(report)
    assert "missing" in text and "질문" not in text.replace("질문 1개", "").replace("질문:", "")


def test_diagnose_drops_rank_slip_is_ranking_and_blocked_is_not_compared() -> None:
    chunks = {DOC: [chunk(QUOTE, 5)]}
    blocks = {DOC: [text_block(QUOTE, 5)]}
    slipped = diag.diagnose_drops(
        [item()], {"q1": outcome({DOC: 1})}, {"q1": outcome({DOC: 4})}, chunks, blocks
    )
    assert slipped["by_cause"]["ranking"] == 1
    blocked = ItemOutcome(
        id="q1", category="schedule", status="blocked", blocked_reason="gold document not indexed"
    )
    skipped = diag.diagnose_drops(
        [item()], {"q1": outcome({DOC: 1})}, {"q1": blocked}, chunks, blocks
    )
    assert skipped["rows"] == [] and skipped["not_comparable"][0]["status"] == "scored -> blocked"


def test_token_presence_ignores_order_and_spacing() -> None:
    assert diag.token_presence("전용면적 84㎡ 분양가", "분양가 | 전용 면적 | 84㎡") == 1.0
    assert diag.token_presence("", "글") == 0.0
    assert diag.token_presence("가나다 라마바", "가나다") == pytest.approx(0.5)
