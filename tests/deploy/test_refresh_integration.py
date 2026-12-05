"""deploy.refresh 끝에서 끝까지 (네트워크·PDF·유료 API 없음).

원격 = 임시 스키마(원본 스키마에서 deploy.publish로 실은 실제 모양 + 운영 테이블).
작업 DB = 임시 데이터베이스 test_refresh_<hex> (끝나면 지운다). 수집·파싱·임베딩·경쟁률 API는
가짜로 바꾼다: 새 공고 하나(2026-12-01)가 목록에 올라온 상황.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from housing_rag.deploy import publish as pub
from housing_rag.deploy import refresh as rf
from housing_rag.deploy.corpus_stats import ParseResult
from housing_rag.deploy.load_corpus import LoadEmbedder
from housing_rag.domain import (
    META_REGION,
    BlockKind,
    Chunk,
    ChunkVersion,
    DocumentKind,
    ParsedBlock,
    SourceDocument,
)
from housing_rag.sources import competition_api as api
from housing_rag.store import repository as repo
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.ops import OPS_TABLES, apply_ops_migrations

pytestmark = pytest.mark.integration

DIM = 16
EMBEDDER = HashingEmbedder(DIM)
QUIET = {"log": lambda _message: None}
TODAY = date(2026, 12, 6)
NEW_ID = "2026000900"
NEW_DOC = f"applyhome-{NEW_ID}-1-1"
NEW_TEXT = "청주 테크노폴리스 신혼부부 특별공급 신청 자격은 혼인 기간 7년 이내 무주택 세대구성원"

# 원격에 있는 N_LATE에 새로 올라온 정정공고 (2항 교체)
CORR_DOC = "D_LATE_C1"
CORR_TEXT = "일반공급 1순위 청약통장 가입 1년으로 정정 2항"
CORR_RECORD = {
    "notice_id": "N_LATE",
    "document_id": CORR_DOC,
    "kind": "correction",
    "corrects_document_id": "D_LATE",
    "region": "세종",
    "name": "세종 늦가을 단지",
    "notice_date": "2026-12-03",
    "source_url": "https://example.invalid/corr.pdf",
    "checksum": "sha-corr",
    "path": f"pdf/{CORR_DOC}.pdf",
    "collected_at": "2026-12-06T03:00:00+09:00",
}

# 원격에 이미 있는 공고: N_OLD(창 밖), N_MID·N_LATE(창 안). 데이터 기준일 2026-11-20
SEED = (
    ("N_OLD", "D_OLD", date(2025, 6, 1), "b1", "다자녀 특별공급 자녀 3명 이상"),
    ("N_MID", "D_MID", date(2026, 10, 1), "b2", "생애최초 특별공급 소득세 납부 5년"),
    ("N_LATE", "D_LATE", date(2026, 11, 10), "b3", "일반공급 1순위 청약통장 가입 2년"),
)


def _doc(notice_id: str, document_id: str, base: date) -> SourceDocument:
    return SourceDocument(
        notice_id=notice_id,
        document_id=document_id,
        kind=DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=base,
        collected_at=datetime(base.year, base.month, base.day, 9, tzinfo=UTC),
        checksum=f"sha-{document_id}",
        path=f"pdf/{document_id}.pdf",
    )


def _seed_source(conn) -> None:
    repo.apply_migrations(conn, DIM)
    repo.set_embedding_identity(conn, *repo.embedding_identity_of(EMBEDDER), dim=DIM)
    repo.upsert_documents(conn, [_doc(n, d, day) for n, d, day, _, _ in SEED])
    for notice_id, document_id, _day, batch, text in SEED:
        versions = [
            ChunkVersion(
                Chunk(
                    chunk_key=f"{notice_id}:{k}:0",
                    notice_id=notice_id,
                    document_id=document_id,
                    page=1,
                    item_no=k,
                    kind=BlockKind.TEXT,
                    heading=f"{k}항",
                    text=f"{text} {k}항",
                    content_hash=f"h-{document_id}-{k}",
                    metadata={META_REGION: "세종특별자치시"},
                ),
                1,
            )
            for k in ("1", "2")
        ]
        repo.begin_batch(conn, batch)
        repo.mark_notice_validating(conn, notice_id, 1, batch_id=batch, document_id=document_id)
        repo.upsert_chunk_versions(
            conn, batch, versions, EMBEDDER.embed([v.chunk.text for v in versions])
        )
        repo.mark_batch_validated(conn, batch)
        assert repo.publish_batch(conn, batch).published
    conn.execute("UPDATE ingest_batches SET data_as_of = '2026-11-20' WHERE batch_id = 'b3'")


@pytest.fixture
def world(schema_pair, tmp_path):
    """원격 스키마 + 가짜 외부 의존 + 작업 데이터베이스 이름 (테스트 뒤 지운다)."""
    _seed_source(schema_pair.source_admin)
    pub.publish_subset(
        schema_pair.source, schema_pair.target, date(2025, 1, 1), max_target_bytes=None, **QUIET
    )
    apply_ops_migrations(schema_pair.target)
    schema_pair.target.execute(
        f"INSERT INTO {OPS_TABLES[0]} (day, cost_usd, llm_calls) VALUES ('2026-12-01', 0.4, 2)"
    )
    work_db = f"test_refresh_{uuid.uuid4().hex[:10]}"
    w = World(schema_pair, tmp_path, work_db)
    try:
        yield w
    finally:
        schema_pair.source_admin.execute(f'DROP DATABASE IF EXISTS "{work_db}" WITH (FORCE)')


class World:
    def __init__(self, pair, tmp_path: Path, work_db: str) -> None:
        self.pair = pair
        self.tmp = tmp_path
        self.work_db = work_db
        self.collect_dir = tmp_path / "collect"
        self.calls: dict[str, int] = {"list": 0, "collect": 0, "parse": 0, "competition": 0}
        self.competition_error: Exception | None = None
        self.extra_records: list[dict[str, Any]] = []  # 수집이 더 내놓을 문서 (정정공고 등)

    # -- 가짜 외부 의존 --------------------------------------------------------

    def lister(self, begin: str, end: str) -> list[dict[str, Any]]:
        self.calls["list"] += 1
        assert (begin, end) == ("202610", "202612")  # 오늘 2개월 전 ~ 이번 달
        return [
            {
                "house_manage_no": NEW_ID,
                "name": "청주 테크노폴리스 새단지",
                "region": "충북",
                "notice_date": "2026-12-01",
            },
            {
                "house_manage_no": "N_LATE",
                "name": "세종 늦가을 단지",
                "region": "세종",
                "notice_date": "2026-11-10",
            },
        ]

    def collector(self, folder: Path, begin: str, end: str) -> dict[str, Any]:
        """청약홈 수집 흉내: PDF 파일과 수집 기록 한 줄 (이미 있으면 다시 쓰지 않는다)."""
        self.calls["collect"] += 1
        manifest = folder / "manifest.jsonl"
        known = {
            json.loads(line)["document_id"]
            for line in manifest.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
        downloaded = 0
        for extra in self.extra_records:
            if extra["document_id"] in known:
                continue
            path = folder / extra["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"%PDF-1.4 fake")
            with manifest.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(extra, ensure_ascii=False) + "\n")
            downloaded += 1
        if NEW_DOC in known:
            return {"downloaded": downloaded}
        pdf = folder / "pdf" / f"{NEW_DOC}.pdf"
        pdf.parent.mkdir(parents=True, exist_ok=True)
        pdf.write_bytes(b"%PDF-1.4 fake")
        record = {
            "notice_id": NEW_ID,
            "document_id": NEW_DOC,
            "kind": "original",
            "region": "충북",
            "name": "청주 테크노폴리스 새단지",
            "notice_date": "2026-12-01",
            "source_url": "https://example.invalid/new.pdf",
            "checksum": "sha-new",
            "path": f"pdf/{NEW_DOC}.pdf",
            "collected_at": "2026-12-06T03:00:00+09:00",
        }
        with manifest.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return {"downloaded": 1}

    def parser(self, docs, _cache_dir) -> dict[str, ParseResult]:
        self.calls["parse"] += 1
        out = {}
        for doc in docs:
            did = doc.document.document_id
            if did == CORR_DOC:
                blocks = [ParsedBlock(did, 1, BlockKind.TEXT, "2", "2항", CORR_TEXT)]
                out[did] = ParseResult(did, blocks, None, False, 0.0)
                continue
            blocks = [
                ParsedBlock(did, 1, BlockKind.TEXT, "1", "신청 자격", NEW_TEXT),
                ParsedBlock(did, 2, BlockKind.TEXT, "2", "공급 일정", "청약 접수는 3일간 진행"),
            ]
            out[did] = ParseResult(did, blocks, None, False, 0.0)
        return out

    def competition(self, notice_ids) -> tuple[list[dict], list[dict]]:
        self.calls["competition"] += 1
        if self.competition_error is not None:
            raise self.competition_error
        assert NEW_ID in notice_ids
        general = [_general(NEW_ID, secd, req) for secd, req in (("01", "120"), ("02", "80"))]
        return general, [_special(NEW_ID)]

    # -- 실행 -----------------------------------------------------------------

    def config(self, **kw: Any) -> rf.RefreshConfig:
        base: dict[str, Any] = {
            "target_url": self.pair.url,
            "work_url": self.pair.url,
            "work_database": self.work_db,
            "work_schema": "refresh_work",
            "target_schema": self.pair.target_schema,
            "collect_dir": self.collect_dir,
            "parse_cache_dir": None,
            "competition_raw_dir": self.tmp / "competition",
            "run_dir": self.tmp / "run",
            "ledger": self.tmp / "ledger.json",
            "max_delete_fraction": 0.5,
            "max_target_bytes": None,
            "today": TODAY,
            "env_file": None,
        }
        base.update(kw)
        return rf.RefreshConfig(**base)

    def run(self, *, dry_run: bool, **kw: Any) -> rf.RefreshReport:
        steps = rf.LiveSteps(
            self.config(dry_run=dry_run, **kw),
            lister=self.lister,
            collector=self.collector,
            parser=self.parser,
            embedder_factory=lambda dim: LoadEmbedder(HashingEmbedder(dim)),
            competition_fetch=self.competition,
            **QUIET,
        )
        return rf.run_refresh(steps, dry_run=dry_run, run_id="t", **QUIET)

    def snapshot(self) -> dict[str, Any]:
        conn = self.pair.target
        out: dict[str, Any] = {t: _count(conn, t) for t in (*pub.MERGE_ORDER, *OPS_TABLES)}
        out["pointer"] = conn.execute(
            "SELECT batch_id, publish_seq FROM serving_pointer WHERE id = 1"
        ).fetchone()
        out["catalog"] = (
            _count(conn, "notice_catalog") if pub._table_exists(conn, "notice_catalog") else None
        )
        return out


def _general(nid: str, secd: str, req: str) -> dict:
    return {
        "CMPET_RATE": "-",
        "HOUSE_MANAGE_NO": nid,
        "HOUSE_TY": "059.9747 ",
        "MODEL_NO": "01",
        "PBLANC_NO": nid,
        "REQ_CNT": req,
        "RESIDE_SECD": secd,
        "RESIDE_SENM": api.RESIDE_CODES[secd],
        "SUBSCRPT_RANK_CODE": 1,
        "SUPLY_HSHLDCO": 30,
    }


def _special(nid: str) -> dict:
    row: dict = {"HOUSE_MANAGE_NO": nid, "PBLANC_NO": nid, "HOUSE_TY": "059.9747 "}
    row["SUBSCRPT_RESULT_NM"] = "청약접수 종료"
    for spec in api.SPECIAL_TYPES:
        row[spec.supply_field] = 0
        for f in spec.applicant_fields:
            row[f] = 0
    row["INSTT_RECOMEND_PREPAR_CNT"] = 0
    row["NWWDS_NMTW_HSHLDCO"] = 5
    row["CRSPAREA_NWWDS_NMTW_CNT"] = 12
    row["SPSPLY_HSHLDCO"] = sum(row[t.supply_field] for t in api.SPECIAL_TYPES)
    return row


def _count(conn, table: str, where: str = "", params=()) -> int:
    return conn.execute(f"SELECT count(*) FROM {table} {where}", params).fetchone()[0]


def _notices(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT notice_id FROM notices ORDER BY 1").fetchall()]


def test_dry_run_plans_without_touching_the_target(world) -> None:
    before = world.snapshot()
    report = world.run(dry_run=True)
    assert report.status == "dry_run", report.error
    assert report.target_written is False
    assert world.snapshot() == before
    plan = report.steps["plan"]["summary"]
    assert plan["window_months"] == 12 and plan["cutoff"] == "2025-12-01"
    assert plan["delete_notices"] == 1  # N_OLD
    assert plan["new_chunks"] == 2 and plan["problems"] == []
    load = report.steps["load"]["summary"]
    assert load["attempted"] == 1 and load["published"] == {}
    assert load["embedding"]["dry_run"]["distinct_texts"] == 2
    # 공고 목록은 파일로만 (원격에는 쓰지 않는다)
    lines = (world.tmp / "run" / "notice_catalog.jsonl").read_text(encoding="utf-8")
    assert NEW_ID in lines


def test_live_run_publishes_prunes_and_verifies_then_rerun_is_a_noop(world) -> None:
    ops_before = {t: _count(world.pair.target, t) for t in OPS_TABLES}
    report = world.run(dry_run=False)
    assert report.status == "ok", (report.error, report.steps.get("verify"))
    assert report.target_written is True

    conn = world.pair.target
    assert _notices(conn) == sorted(["N_LATE", "N_MID", NEW_ID])  # N_OLD는 창 밖이라 지웠다
    assert _count(conn, "documents", "WHERE notice_id = 'N_OLD'") == 0
    assert _count(conn, "chunks", "WHERE notice_id = %s", (NEW_ID,)) == 2
    assert repo.published_data_as_of(conn) >= date(2026, 12, 1)
    assert _count(conn, "competition_records", "WHERE notice_id = %s", (NEW_ID,)) > 0
    assert {t: _count(conn, t) for t in OPS_TABLES} == ops_before
    catalog = dict(
        conn.execute("SELECT notice_id, name FROM notice_catalog WHERE notice_id = %s", (NEW_ID,))
    )
    assert catalog == {NEW_ID: "청주 테크노폴리스 새단지"}
    kinds = [r[0] for r in conn.execute("SELECT kind FROM publish_runs ORDER BY started_at")]
    assert "retention" in kinds and kinds.count("publish") >= 2
    verify = report.steps["verify"]["summary"]
    assert verify["ok"] and verify["checks"]["new_notices_searchable"]

    # 같은 입력으로 다시: 새 문서·지울 공고가 없고 원격은 그대로다 (멱등)
    after_first = world.snapshot()
    again = world.run(dry_run=False)
    assert again.status == "ok", (again.error, again.steps.get("verify"))
    assert again.steps["load"]["summary"]["attempted"] == 0
    assert again.steps["prune"]["summary"]["noop"] is True
    assert again.steps["publish"]["summary"]["noop"] is True
    assert again.steps["write_catalog"]["summary"]["rows_written"] == 0
    assert world.snapshot() == after_first


def test_guard_refusal_leaves_the_target_unchanged(world) -> None:
    before = world.snapshot()
    report = world.run(dry_run=False, max_delete_fraction=0.25)  # 1/3을 지우려 한다
    assert report.status == "refused" and report.exit_code == rf.EXIT_REFUSED
    assert report.failed_step == "plan" and report.target_written is False
    assert "롤링 창 거부" in (report.error or "")
    assert world.snapshot() == before


def test_competition_failure_stops_before_any_write(world) -> None:
    world.competition_error = RuntimeError("odcloud 503")
    before = world.snapshot()
    report = world.run(dry_run=False)
    assert report.status == "failed" and report.failed_step == "competition"
    assert report.target_written is False
    assert world.snapshot() == before


def _late_state(conn) -> dict[str, Any]:
    return {
        "published_version": conn.execute(
            "SELECT published_version FROM notices WHERE notice_id = 'N_LATE'"
        ).fetchone()[0],
        "versions": conn.execute(
            "SELECT version, document_id, status FROM notice_versions "
            "WHERE notice_id = 'N_LATE' ORDER BY version"
        ).fetchall(),
        "open": conn.execute(
            "SELECT item_no, document_id, valid_from_version FROM chunks "
            "WHERE notice_id = 'N_LATE' AND valid_to_version IS NULL ORDER BY item_no"
        ).fetchall(),
        "closed": conn.execute(
            "SELECT item_no, document_id, valid_to_version, closed_by_document_id FROM chunks "
            "WHERE notice_id = 'N_LATE' AND valid_to_version IS NOT NULL ORDER BY item_no"
        ).fetchall(),
    }


def test_correction_waits_for_mapping_then_publishes_through_refresh(world) -> None:
    """정정공고: 매핑이 없으면 원격에 '검증 중'을 쓰고 needs_review(4)로 끝난다. 다른 새 공고는
    게시된다. 매핑 파일을 넣으면 같은 갱신 경로로 다음 공고 버전이 게시된다."""
    world.extra_records = [CORR_RECORD]
    conn = world.pair.target

    waiting = world.run(dry_run=False)
    assert waiting.status == "needs_review", (waiting.error, waiting.steps.get("verify"))
    assert waiting.exit_code == rf.EXIT_NEEDS_REVIEW
    assert set(waiting.needs_review) == {CORR_DOC}
    assert "needs item mappings" in waiting.needs_review[CORR_DOC]
    assert _count(conn, "chunks", "WHERE notice_id = %s", (NEW_ID,)) == 2  # 새 공고는 게시
    assert _count(conn, "documents", "WHERE document_id = %s", (CORR_DOC,)) == 0
    late = _late_state(conn)
    assert late["published_version"] == 1
    assert late["versions"] == [(1, "D_LATE", "published"), (2, None, "validating")]
    assert [r[:2] for r in late["open"]] == [("1", "D_LATE"), ("2", "D_LATE")]
    assert repo.validating_versions(conn, "N_LATE") == [2]
    load = waiting.steps["load"]["summary"]
    assert load["pending_corrections"] == {"N_LATE": CORR_DOC}
    template = json.loads(Path(load["correction_template"]).read_text(encoding="utf-8"))
    assert template[CORR_DOC]["_corrects_document_id"] == "D_LATE"
    assert template[CORR_DOC]["_correction_items"] == ["2"]
    assert template[CORR_DOC]["_open_items_in_notice"] == ["1", "2"]
    assert template[CORR_DOC]["mappings"] == []
    # 매핑을 기다리는 정정공고는 임베딩하지 않는다 (새 공고 청크 2개만)
    assert load["prepared_chunks"] == 2

    # 다시 돌려도 같다 (표시는 그대로, 원격 변화 없음)
    snapshot = world.snapshot()
    again = world.run(dry_run=False)
    assert again.status == "needs_review"
    assert again.steps["mark_corrections"]["summary"]["already"] == ["N_LATE v2"]
    assert world.snapshot() == snapshot

    # 매핑 파일: 2항 교체
    mapping = world.tmp / "mappings.json"
    template[CORR_DOC]["mappings"] = [{"item_no": "2", "action": "replace", "reason": "정정"}]
    mapping.write_text(json.dumps(template, ensure_ascii=False), encoding="utf-8")
    dry = world.run(dry_run=True, corrections_path=mapping)
    assert dry.status == "dry_run" and dry.needs_review == {}
    assert dry.steps["load"]["summary"]["corrections_planned"] == [CORR_DOC]
    assert world.snapshot() == snapshot

    applied = world.run(dry_run=False, corrections_path=mapping)
    assert applied.status == "ok", (applied.error, applied.steps.get("verify"))
    assert applied.steps["verify"]["summary"]["checks"]["corrections_published"] is True
    late = _late_state(conn)
    assert late["published_version"] == 2
    assert late["versions"] == [(1, "D_LATE", "published"), (2, CORR_DOC, "published")]
    assert late["open"] == [("1", "D_LATE", 1), ("2", CORR_DOC, 2)]
    assert late["closed"] == [("2", "D_LATE", 2, CORR_DOC)]
    assert repo.validating_versions(conn, "N_LATE") == []

    # 반영 뒤 다시: 적재할 문서가 없고 원격 그대로
    settled = world.snapshot()
    final = world.run(dry_run=False, corrections_path=mapping)
    assert final.status == "ok", final.error
    assert final.steps["load"]["summary"]["attempted"] == 0
    assert world.snapshot() == settled


def test_existing_foreign_schema_is_not_dropped_without_a_dedicated_database(world) -> None:
    """--work-database ''(기본 DB)에서 갱신이 만들지 않은 스키마 이름을 주면 지우지 않는다."""
    admin = world.pair.source_admin
    name = f"keep_{uuid.uuid4().hex[:8]}"
    admin.execute(f'CREATE SCHEMA "{name}"')
    admin.execute(f'CREATE TABLE "{name}".precious (id int)')
    try:
        report = world.run(dry_run=True, work_database=None, work_schema=name)
        assert report.status == "failed" and report.failed_step == "prepare_work"
        assert "지우지 않는다" in (report.error or "")
        row = admin.execute(
            "SELECT count(*) FROM pg_tables WHERE schemaname = %s AND tablename = 'precious'",
            (name,),
        ).fetchone()
        assert row[0] == 1
    finally:
        admin.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
