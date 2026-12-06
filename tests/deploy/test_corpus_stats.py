"""deploy.corpus_stats: 작은 manifest 픽스처로 선택·처리·통계·보고를 확인한다 (PDF 없이)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date

import pytest

from housing_rag.deploy import corpus_stats as cs
from housing_rag.domain import BlockKind, Chunk, ParsedBlock
from housing_rag.eval.corpus import read_manifest_documents
from housing_rag.ingest.correction_notice import META_SECTION, SECTION_AFTER, SECTION_BEFORE

SINCE, UNTIL = date(2025, 12, 5), date(2026, 12, 5)

STATEMENT = "※ 정정내용 성능 수준이 오표기되어 2026.08.06. 다음과 같이 정정합니다."
BEFORE_HEAD = "■ 입주자모집공고 71p 친환경주택의 성능 수준(변경전)"
AFTER_HEAD = "■ 입주자모집공고 71p 친환경주택의 성능 수준(변경후)"
BEFORE_ROW = "열: 구 분 | 적용여부\n구 분: 고효율 가정용보일러 (다목) | 적용여부: 적용"
AFTER_ROW = "열: 구 분 | 적용여부\n구 분: 고효율 가정용보일러 (다목) | 적용여부: 미적용"
COMMON = "청약 신청 전 공고문 전체를 반드시 확인하시기 바랍니다."


def _row(notice_id: str, doc: str, notice_date: str, kind: str = "original") -> dict:
    return {
        "notice_id": notice_id,
        "document_id": doc,
        "kind": kind,
        "region": "세종",
        "name": f"{notice_id} 단지",
        "notice_date": notice_date,
        "source_url": f"https://example.invalid/{doc}.pdf",
        "checksum": f"{doc}-checksum",
        "path": f"pdf/{doc}.pdf",
        "collected_at": "2026-12-04T00:00:00+00:00",
        "corrects_document_id": None,
    }


ROWS = [
    _row("N1", "d1", "2026-01-10"),
    _row("N2", "d2", "2026-03-02", kind="correction"),  # 정정 반영본 (정정 대상 없음)
    _row("N3", "d3", "2026-05-05"),  # 파싱 실패
    _row("N4", "d4", "2026-06-01"),  # 파일 없음
    _row("N5", "d5", "2026-07-01"),  # 블록 0개 → 청크 0건
    _row("OLD", "d0", "2025-12-04"),  # 창 밖 (하루 전)
    _row("END", "d9", "2026-12-05"),  # 창 밖 (until은 제외)
]


def _text(doc: str, page: int, text: str, item: str = "") -> ParsedBlock:
    return ParsedBlock(doc, page, BlockKind.TEXT, item, "", text)


def _table(doc: str, page: int, text: str) -> ParsedBlock:
    return ParsedBlock(doc, page, BlockKind.TABLE, "", "", text)


BLOCKS = {
    "d1": [
        _text("d1", 1, "1 공급 개요\n세종 OO 단지 일반공급 안내", "1"),
        _text("d1", 2, COMMON, "2"),
        _text("d1", 3, COMMON, "3"),  # 다른 항목의 같은 문구: 같은 공고 안 중복
    ],
    "d2": [
        _text("d2", 1, "OO 입주자모집공고(정정)\n" + STATEMENT),
        _text("d2", 1, BEFORE_HEAD),
        _table("d2", 1, BEFORE_ROW),
        _text("d2", 1, AFTER_HEAD),
        _table("d2", 1, AFTER_ROW),
        _text("d2", 2, "1 공통 유의사항\n청약 자격은 공고문 기준으로 확인합니다.", "1"),
        _text("d2", 3, COMMON, "2"),  # 다른 공고(d1)에도 있는 문구
    ],
    "d5": [],
}


@pytest.fixture()
def corpus(tmp_path):
    root = tmp_path / "raw"
    (root / "pdf").mkdir(parents=True)
    manifest = root / "manifest.jsonl"
    manifest.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in ROWS) + "\n", encoding="utf-8"
    )
    for row in ROWS:
        if row["document_id"] != "d4":
            (root / row["path"]).write_bytes(b"%PDF-1.4 fixture")
    (root / cs.NO_ATTACHMENT_NAME).write_text("# LH\nL1\nL2\nL3\n", encoding="utf-8")
    snapshot = tmp_path / "list.jsonl"
    snapshot_rows = [
        {"house_manage_no": "L1", "notice_date": "2026-02-01"},
        {"house_manage_no": "L2", "notice_date": "2025-11-01"},
        {"house_manage_no": "N1", "notice_date": "2026-01-10"},
        {"house_manage_no": "X9", "notice_date": "2026-04-01"},  # 파일도 LH 표시도 없음
    ]
    snapshot.write_text("\n".join(json.dumps(r) for r in snapshot_rows) + "\n", encoding="utf-8")
    return root, manifest, snapshot


def _fake_parse(doc, cache_dir):
    document_id = doc.document.document_id
    if document_id == "d3":
        return cs.ParseResult(document_id, None, "PdfminerException: Unexpected EOF", False, 0.1)
    return cs.ParseResult(document_id, list(BLOCKS[document_id]), None, False, 0.1)


def test_chunk_sizes_match_load_path():
    """적재 경로와 같은 청킹 크기(800/100)를 쓴다. 상수는 ingest.chunking 하나에서 오므로
    값 자체와 chunk_blocks 기본값을 본다(이름끼리 비교하면 항상 참이다)."""
    import inspect

    from housing_rag.ingest.chunking import chunk_blocks

    assert (cs.CHUNK_MAX_CHARS, cs.CHUNK_OVERLAP_CHARS) == (800, 100)
    params = inspect.signature(chunk_blocks).parameters
    assert (params["max_chars"].default, params["overlap_chars"].default) == (800, 100)


def test_select_records_window_kinds_missing_and_lh(corpus):
    root, manifest, snapshot = corpus
    rows = cs.read_jsonl(manifest)
    selection = cs.select_records(
        rows,
        SINCE,
        UNTIL,
        root,
        no_attachment_ids=cs.read_notice_ids(root / cs.NO_ATTACHMENT_NAME),
        list_snapshot=cs.read_jsonl(snapshot),
    )
    assert [r["document_id"] for r in selection.records] == ["d1", "d2", "d3", "d4", "d5"]
    assert selection.counts == {
        "documents": 5,
        "notices": 5,
        "originals": 4,
        "corrections": 1,
        "corrections_without_target": 1,
        "missing_files": 1,
    }
    assert selection.missing_files == ["d4"]
    lh = selection.no_attachment
    assert (lh["in_window"], lh["outside_window"], lh["date_unknown"]) == (1, 1, 1)
    assert lh["in_window_ids"] == ["L1"]
    assert lh["list_snapshot_rows_in_window"] == 3
    assert lh["list_snapshot_in_window_without_file_or_lh_mark"] == ["X9"]


def test_process_selection_quarantines_with_reason_codes(corpus):
    root, manifest, _ = corpus
    docs = [
        d for d in read_manifest_documents(manifest, root) if d.document.document_id[-1] in "12345"
    ]
    parsed = {
        d.document.document_id: _fake_parse(d, None) for d in docs if d.document.document_id != "d4"
    }
    outcomes = {o.document_id: o for o in cs.process_selection(docs, parsed, ["d4"])}

    assert outcomes["d1"].passed and outcomes["d2"].passed
    assert outcomes["d3"].reasons == ["parse_error"]
    assert outcomes["d4"].reasons == ["missing_file"]
    assert outcomes["d5"].reasons == ["validation:zero_chunks"]
    # 정정 반영본: 박스를 찾아 변경전은 검색 제외 구역으로 표시한다
    d2 = outcomes["d2"]
    assert d2.box_found and d2.box_entries == 1 and d2.box_date_from_box
    sections = {c.metadata.get(META_SECTION) for c in d2.chunks}
    assert {SECTION_BEFORE, SECTION_AFTER} <= sections

    summary = cs.outcome_summary(list(outcomes.values()))
    assert (summary["processed"], summary["passed"], summary["quarantined"]) == (5, 2, 3)
    assert summary["quarantine_reasons"] == {
        "missing_file": 1,
        "parse_error": 1,
        "validation:zero_chunks": 1,
    }
    assert summary["correction_box"]["corrections_without_box"] == 0


def test_correction_without_target_is_quarantined_when_notice_already_known(corpus):
    root, manifest, _ = corpus
    (doc,) = [d for d in read_manifest_documents(manifest, root) if d.document.document_id == "d2"]
    outcome = cs.process_document(doc, BLOCKS["d2"], known_notice_ids={"N2"})
    assert outcome.reasons == ["validation:missing_correction_target"]


def test_chunk_statistics_duplicates_and_distinct_texts(corpus):
    root, manifest, _ = corpus
    docs = {d.document.document_id: d for d in read_manifest_documents(manifest, root)}
    chunks = [
        c
        for doc_id in ("d1", "d2")
        for c in cs.process_document(docs[doc_id], BLOCKS[doc_id]).chunks
    ]
    stats = cs.chunk_statistics(chunks)
    dup = stats["duplicates"]
    assert dup["within_notice_duplicate_rows"] == 1  # d1의 2·3항목
    assert dup["texts_shared_by_two_or_more_notices"] == 1  # COMMON: d1·d2
    assert dup["rows_whose_text_appears_in_other_notices"] == 3
    assert dup["redundant_rows_total"] == 2
    assert stats["distinct_texts"] == stats["chunks"] - dup["redundant_rows_total"]
    assert len(cs.distinct_texts(chunks)) == stats["distinct_texts"]
    assert stats["by_kind"]["table"] == 2
    assert stats["length_chars"]["count"] == stats["chunks"]
    assert sum(stats["length_chars"]["buckets"].values()) == stats["chunks"]


def test_token_estimate_falls_back_to_chars(monkeypatch):
    monkeypatch.setattr(cs, "_tiktoken_counter", lambda: None)
    est = cs.token_estimate(["가" * 16, "나" * 17])
    assert est["tokens"] == 10 + 11 and est["method"].startswith("chars/1.6")
    assert est["chars"] == 33
    assert est["calibrated_tokens"] == 16 + 17  # ceil(16 / 1.056) = 16, ceil(17 / 1.056) = 17
    exact = cs.token_estimate(["abc", "de"], counter=len)
    assert exact["tokens"] == 5 and exact["method"] == "tiktoken cl100k_base"
    assert exact["calibrated_tokens"] is None


def test_costs_and_storage_projection():
    costs = cs.embedding_costs(
        1460,
        2_000_000,
        None,
        price_per_million=0.02,
        openai_tokens_calibrated=3_000_000,
        mean_chars=2 * cs.LOCAL_REFERENCE_MEAN_CHARS,
    )
    assert costs["openai_text_embedding_3_small"]["usd"] == pytest.approx(0.04)
    assert costs["openai_text_embedding_3_small"]["usd_calibrated"] == pytest.approx(0.06)
    assert costs["hosted_bge_m3"]["usd"] is None
    assert costs["local_bge_m3_cpu"]["seconds"] == 1000
    assert costs["local_bge_m3_cpu"]["hours_length_adjusted"] == round(2000 / 3600, 2)

    fitted = cs.storage_projection(1000, fixed_mb=0)
    assert all(p["mb_expression_index"] < p["mb_stored_tsvector"] for p in fitted)
    assert fitted[0]["source"] == "sizing.BYTES_PER_CHUNK_FIT"

    from housing_rag.deploy.sizing import SizeMeasurement

    m = SizeMeasurement("halfvec", 512, 10, 50_000, 0, 0, 0, 0, 1.0, 1.0, {"search_tokens": 1000})
    config = cs.StorageConfig("x", "halfvec", 512)
    (p,) = cs.storage_projection(1000, [config], {"x": m}, fixed_mb=0)
    assert p["bytes_per_chunk_stored_tsvector"] == 5000
    assert p["bytes_per_chunk_expression_index"] == 4000
    assert p["source"] == "measured" and p["measured_schema_shape"] == "stored_tsvector"

    # 저장 tsvector 열이 없는 스키마에서 잰 값은 식 인덱스 모양이다. 저장 모양은 앞선 실측에서.
    expr_m = SizeMeasurement("halfvec", 512, 10, 41_000, 0, 0, 0, 0, 1.0, 1.0, {"text": 500})
    (q,) = cs.storage_projection(1000, [config], {"x": expr_m}, fixed_mb=0)
    assert q["measured_schema_shape"] == "expression_index"
    assert q["bytes_per_chunk_expression_index"] == 4100
    assert q["bytes_per_chunk_stored_tsvector"] is None and q["mb_stored_tsvector"] is None
    (r,) = cs.storage_projection(
        1000, [config], {"x": expr_m}, fixed_mb=0, stored_baseline={"x": p}
    )
    assert r["bytes_per_chunk_stored_tsvector"] == 5000
    assert r["bytes_per_chunk_expression_index"] == 4100
    assert r["source"].startswith("measured (stored shape")
    # 실측이 아닌(맞춤 계수) 기준은 쓰지 않는다
    (s,) = cs.storage_projection(
        1000, [config], {"x": expr_m}, fixed_mb=0, stored_baseline={"x": fitted[1]}
    )
    assert s["bytes_per_chunk_stored_tsvector"] is None


def test_cli_writes_json_and_markdown(corpus, tmp_path, monkeypatch, capsys):
    root, manifest, snapshot = corpus
    monkeypatch.setattr(cs, "parse_one", _fake_parse)
    json_out, md_out = tmp_path / "out" / "stats.json", tmp_path / "out" / "stats.md"
    code = cs.main(
        [
            "--manifest",
            str(manifest),
            "--since",
            "2025-12-05",
            "--until",
            "2026-12-05",
            "--list-snapshot",
            str(snapshot),
            "--cache-dir",
            str(tmp_path / "cache"),
            "--json-out",
            str(json_out),
            "--md-out",
            str(md_out),
        ]
    )
    assert code == 0
    stats = json.loads(json_out.read_text(encoding="utf-8"))
    assert stats["outcomes"]["passed"] == 2
    assert stats["selection"]["no_attachment"]["in_window"] == 1
    assert stats["embedding_cost"]["openai_text_embedding_3_small"]["usd_per_million"] == 0.02
    assert stats["storage"][0]["rows"] == stats["chunks_passed"]["chunks"]
    assert "1년치 말뭉치 준비 통계" in md_out.read_text(encoding="utf-8")


def test_cli_refuses_neon_env():
    assert cs.main(["--since", "2025-12-05", "--until", "2026-12-05", "--env", "NEON_X"]) == 2


def test_nul_byte_in_blocks_is_sanitised_before_chunking_so_the_document_passes(corpus):
    # 청킹 입구(chunking.sanitize_blocks)가 NUL을 공백으로 바꾼다. 예전에는 격리(store:nul)였다.
    root, manifest, _ = corpus
    (doc,) = [d for d in read_manifest_documents(manifest, root) if d.document.document_id == "d1"]
    blocks = [*BLOCKS["d1"], _text("d1", 4, "신청\x00자격 안내", "4")]
    outcome = cs.process_document(doc, blocks)
    assert outcome.passed and outcome.reasons == []
    assert not any(cs.has_nul(c) for c in outcome.chunks)
    assert any(c.text == "신청 자격 안내" for c in outcome.chunks)


def test_nul_left_in_a_chunk_is_still_detected_like_the_store_would():
    chunk = Chunk("k", "N1", "d1", 1, "1", BlockKind.TEXT, "", "신청\x00자격", "h", {})
    assert cs.has_nul(chunk)
    assert not cs.has_nul(replace(chunk, text="신청 자격"))
