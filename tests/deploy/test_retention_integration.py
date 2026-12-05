"""deploy.retention 통합 테스트: 임시 스키마(원격 역할)에서 롤링 창 지우기.

원격은 원본 스키마에서 deploy.publish로 실은 실제 모양이다(운영 테이블·공고 목록 테이블 포함).
"""

from datetime import UTC, date, datetime

import pytest

from housing_rag.deploy import publish as pub
from housing_rag.deploy import retention as ret
from housing_rag.deploy.refresh import smoke_search
from housing_rag.domain import (
    META_REGION,
    BlockKind,
    Chunk,
    ChunkVersion,
    CompetitionRecord,
    DocumentKind,
    SourceDocument,
)
from housing_rag.ingest.correction_notice import CorrectionEntry, CorrectionNote
from housing_rag.store import notice_catalog as nc
from housing_rag.store import repository as repo
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.ops import OPS_TABLES, apply_ops_migrations

pytestmark = pytest.mark.integration

DIM = 16
EMBEDDER = HashingEmbedder(DIM)


def _doc(notice_id: str, document_id: str, base: date, *, correction_of: str | None = None):
    return SourceDocument(
        notice_id=notice_id,
        document_id=document_id,
        kind=DocumentKind.CORRECTION if correction_of else DocumentKind.ORIGINAL,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=base,
        collected_at=datetime(base.year, base.month, base.day, 9, tzinfo=UTC),
        checksum=f"sha-{document_id}",
        path=f"pdf/{document_id}.pdf",
        corrects_document_id=correction_of,
    )


def _version(notice_id, document_id, item_no, text, *, version=1, region="세종특별자치시"):
    chunk = Chunk(
        chunk_key=f"{notice_id}:{item_no}:0",
        notice_id=notice_id,
        document_id=document_id,
        page=1,
        item_no=item_no,
        kind=BlockKind.TEXT,
        heading=f"{item_no}항",
        text=text,
        content_hash=f"h-{document_id}-{item_no}-{len(text)}",
        metadata={META_REGION: region},
    )
    return ChunkVersion(chunk, version)


def _load(conn, batch_id, versions) -> None:
    repo.begin_batch(conn, batch_id)
    first = versions[0].chunk
    repo.mark_notice_validating(
        conn, first.notice_id, 1, batch_id=batch_id, document_id=first.document_id
    )
    repo.upsert_chunk_versions(
        conn, batch_id, versions, EMBEDDER.embed([v.chunk.text for v in versions])
    )
    repo.mark_batch_validated(conn, batch_id)
    assert repo.publish_batch(conn, batch_id).published


QUIET = {"log": lambda _message: None}
AS_OF = date(2026, 3, 10)

# 공고 기준일: N_OLD 2025-06-01(정정 2025-06-20), N_MID 2025-11-03, N_NEW 2026-03-02
TEXTS = {
    "N_OLD": "다자녀 특별공급 미성년 자녀 3명 이상 무주택 세대구성원",
    "N_MID": "생애최초 특별공급 소득세 납부 5년 이상 무주택",
    "N_NEW": "신혼부부 특별공급 소득 기준은 도시근로자 월평균소득 140% 이하",
}


def _seed_source(conn) -> None:
    repo.apply_migrations(conn, DIM)
    repo.set_embedding_identity(conn, *repo.embedding_identity_of(EMBEDDER), dim=DIM)
    repo.upsert_documents(
        conn,
        [
            _doc("N_OLD", "D_OLD", date(2025, 6, 1)),
            _doc("N_MID", "D_MID", date(2025, 11, 3)),
            _doc("N_NEW", "D_NEW", date(2026, 3, 2)),
        ],
    )
    for nid, doc, batch in (("N_OLD", "D_OLD", "b1"), ("N_MID", "D_MID", "b2")):
        _load(conn, batch, [_version(nid, doc, k, f"{TEXTS[nid]} {k}항") for k in ("1", "2")])
    _load(conn, "b3", [_version("N_NEW", "D_NEW", k, f"{TEXTS['N_NEW']} {k}항") for k in "12"])
    conn.execute("UPDATE ingest_batches SET data_as_of = %s WHERE batch_id = 'b3'", (AS_OF,))
    # N_OLD 정정공고 (v2): 1항 교체 + 정정 안내 박스
    repo.upsert_documents(
        conn, [_doc("N_OLD", "D_OLD_C", date(2025, 6, 20), correction_of="D_OLD")]
    )
    repo.begin_batch(conn, "b4")
    repo.mark_notice_validating(conn, "N_OLD", 2, batch_id="b4", document_id="D_OLD_C")
    new = _version("N_OLD", "D_OLD_C", "1", "다자녀 특별공급 자녀 2명 이상으로 정정", version=2)
    repo.upsert_chunk_versions(conn, "b4", [new], EMBEDDER.embed([new.chunk.text]))
    old = _version("N_OLD", "D_OLD", "1", f"{TEXTS['N_OLD']} 1항")
    closing = ChunkVersion(old.chunk, 1, valid_to_version=2, closed_by_document_id="D_OLD_C")
    repo.close_chunk_versions(conn, "b4", [closing])
    repo.upsert_correction_note(
        conn,
        "b4",
        "N_OLD",
        "D_OLD_C",
        CorrectionNote(date(2025, 6, 20), "자녀 수 정정", (CorrectionEntry(1, "자녀", "3", "2"),)),
    )
    repo.mark_batch_validated(conn, "b4")
    assert repo.publish_batch(conn, "b4").published
    repo.upsert_competition_records(
        conn,
        [
            CompetitionRecord("N_OLD", "부산광역시", date(2025, 6, 1), "다자녀", "59A", 5, 20),
            CompetitionRecord(
                "N_NEW", "세종특별자치시", date(2026, 3, 2), "신혼부부", "84A", 10, 300
            ),
        ],
    )


@pytest.fixture
def target(schema_pair):
    """원본에서 원격으로 전부 게시하고, 원격에만 있는 운영·공고 목록 행을 더한다."""
    _seed_source(schema_pair.source_admin)
    pub.publish_subset(
        schema_pair.source,
        schema_pair.target,
        date(2025, 1, 1),
        max_target_bytes=None,
        **QUIET,
    )
    conn = schema_pair.target
    apply_ops_migrations(conn)
    conn.execute(
        f"INSERT INTO {OPS_TABLES[0]} (day, cost_usd, llm_calls) VALUES ('2026-03-01', 0.5, 3)"
    )
    nc.upsert_catalog(
        conn,
        [nc.CatalogRow("N_OLD", "부산 옛 단지"), nc.CatalogRow("N_NEW", "세종 새 단지")],
    )
    return conn


def _count(conn, table: str, where: str = "", params=()) -> int:
    return conn.execute(f"SELECT count(*) FROM {table} {where}", params).fetchone()[0]


def _ops_counts(conn) -> dict[str, int]:
    return {t: _count(conn, t) for t in OPS_TABLES}


def test_dry_run_plan_counts_without_writing(target) -> None:
    before = {t: _count(target, t) for t in pub.MERGE_ORDER}
    plan = ret.plan_retention(target, 6, as_of=AS_OF, window_options=(6, 12), budget_bytes=None)

    assert plan.cutoff == "2025-09-10"
    assert plan.delete_notice_ids == ["N_OLD"]
    assert plan.rows == {
        "notices": 1,
        "documents": 2,
        "chunks": 3,  # 원공고 1·2항 + 정정본 1항 (닫힌 옛 버전 포함)
        "notice_versions": 2,  # v1 원공고, v2 정정공고
        "correction_notes": 1,
    }
    assert plan.keep_notices == 2 and plan.target_notices == 3
    assert [w["months"] for w in plan.windows] == [6, 12]
    assert plan.windows[1]["delete_notices"] == 0  # 12개월 창(2025-03-10~)은 다 남는다
    # 기본 상한 0.25에서는 1/3 삭제가 거부된다 (기록만 하고 지우지 않는다)
    assert plan.refused is not None and "25%" in plan.refused
    assert {t: _count(target, t) for t in pub.MERGE_ORDER} == before


def test_apply_removes_notice_and_all_dependents_only(target) -> None:
    ops_before = _ops_counts(target)
    df_before = repo.stored_search_token_df(target)
    plan = ret.plan_retention(target, 6, as_of=AS_OF, max_delete_fraction=0.5)
    result = ret.apply_retention(target, plan, **QUIET)

    assert result.deleted["notices"] == 1 and result.deleted["chunks"] == 3
    for table in ("notices", "documents", "chunks", "notice_versions", "correction_notes"):
        assert _count(target, table, "WHERE notice_id = 'N_OLD'") == 0, table
    # 다른 공고는 그대로
    assert _count(target, "notices") == 2
    assert _count(target, "chunks", "WHERE notice_id IN ('N_MID', 'N_NEW')") == 4
    # 경쟁률·배치·포인터·운영 테이블·공고 목록은 건드리지 않는다
    assert _count(target, "competition_records", "WHERE notice_id = 'N_OLD'") == 1
    assert _count(target, "ingest_batches") == 4
    assert _ops_counts(target) == ops_before
    assert _count(target, nc.CATALOG_TABLE) == 2
    # 검색 토큰 문서 빈도는 남은 청크와 같다 (지운 청크의 토큰이 빠졌다)
    expected, n_docs = repo.expected_search_token_df(target)
    assert repo.stored_search_token_df(target) == expected
    assert repo.search_token_stats(target).n_docs == n_docs == 4
    assert repo.stored_search_token_df(target) != df_before
    # 실행 기록
    row = target.execute(
        "SELECT kind, since, changed FROM publish_runs WHERE run_id = %s", (result.run_id,)
    ).fetchone()
    assert row[0] == "retention" and row[1] == date(2025, 9, 10)
    assert row[2]["deleted"]["chunks"] == 3
    assert (
        target.execute("SELECT value FROM schema_meta WHERE key = 'published_since'").fetchone()[0]
        == "2025-09-10"
    )
    # 남은 공고는 계속 검색된다 (HNSW·GIN)
    smoke = smoke_search(target, "N_NEW")
    assert smoke["vector_ok"] and smoke["keyword_ok"]
    assert result.vacuum_seconds is not None and result.database_bytes_after


def test_apply_is_idempotent(target) -> None:
    plan = ret.plan_retention(target, 6, as_of=AS_OF, max_delete_fraction=0.5)
    ret.apply_retention(target, plan, vacuum=False, **QUIET)
    runs = _count(target, "publish_runs")
    counts = {t: _count(target, t) for t in pub.MERGE_ORDER}

    again = ret.plan_retention(target, 6, as_of=AS_OF, max_delete_fraction=0.5)
    assert again.delete_notice_ids == [] and again.noop
    second = ret.apply_retention(target, again, vacuum=False, **QUIET)
    assert second.noop
    assert _count(target, "publish_runs") == runs
    assert {t: _count(target, t) for t in pub.MERGE_ORDER} == counts


def test_guard_refuses_over_deletion_and_emptying(target) -> None:
    counts = {t: _count(target, t) for t in pub.MERGE_ORDER}
    plan = ret.plan_retention(target, 6, as_of=AS_OF)  # 1/3 > 기본 상한 0.25
    assert plan.refused and "상한" in plan.refused
    with pytest.raises(ret.RetentionRefused):
        ret.apply_retention(target, plan, **QUIET)

    everything = ret.plan_retention(target, 1, as_of=date(2027, 6, 1), max_delete_fraction=1.0)
    assert everything.delete_notices == 3
    assert everything.refused and "하나도 남지" in everything.refused
    with pytest.raises(ret.RetentionRefused):
        ret.apply_retention(target, everything, **QUIET)
    assert {t: _count(target, t) for t in pub.MERGE_ORDER} == counts


def test_guard_is_rechecked_inside_the_transaction(target) -> None:
    """계획 뒤 원격이 바뀌어(다른 게시가 공고를 지움 등) 상한을 넘으면 트랜잭션 안에서 거부한다."""
    plan = ret.plan_retention(target, 6, as_of=AS_OF, max_delete_fraction=0.5)
    # 계획을 만든 뒤 N_MID가 오래된 것으로 바뀌면 지울 공고가 2/3이 된다
    target.execute("UPDATE documents SET base_date = '2025-01-01' WHERE notice_id = 'N_MID'")
    with pytest.raises(ret.RetentionRefused):
        ret.apply_retention(target, plan, **QUIET)
    assert _count(target, "notices") == 3


def test_notices_outside_the_plan_are_not_deleted(target) -> None:
    """계획 뒤 다른 공고가 창 밖이 되면(상한 안이어도) 계획에 없던 공고는 지우지 않고 거부한다."""
    plan = ret.plan_retention(target, 6, as_of=AS_OF, max_delete_fraction=1.0)
    assert plan.delete_notice_ids == ["N_OLD"]
    target.execute("UPDATE documents SET base_date = '2025-01-01' WHERE notice_id = 'N_MID'")
    with pytest.raises(ret.RetentionRefused, match="계획에 없던"):
        ret.apply_retention(target, plan, **QUIET)
    assert _count(target, "notices") == 3


def test_competition_rows_are_deleted_only_when_configured(target) -> None:
    plan = ret.plan_retention(target, 6, as_of=AS_OF, max_delete_fraction=0.5, competition_months=6)
    assert plan.rows["competition_records"] == 1
    result = ret.apply_retention(target, plan, vacuum=False, **QUIET)
    assert result.deleted["competition_records"] == 1
    assert _count(target, "competition_records") == 1


def test_publish_after_prune_does_not_bring_old_notices_back(schema_pair, target) -> None:
    plan = ret.plan_retention(target, 6, as_of=AS_OF, max_delete_fraction=0.5)
    ret.apply_retention(target, plan, vacuum=False, **QUIET)
    report = pub.publish_subset(
        schema_pair.source, target, date.fromisoformat(plan.cutoff), max_target_bytes=None, **QUIET
    )
    assert not report.divergence
    assert _count(target, "notices", "WHERE notice_id = 'N_OLD'") == 0
    assert _count(target, "notices") == 2
