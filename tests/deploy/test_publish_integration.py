"""deploy.publish 통합 테스트: 같은 로컬 DB의 두 임시 스키마를 원본·원격으로 쓴다."""

from contextlib import nullcontext
from datetime import UTC, date, datetime

import pytest

from housing_rag.deploy import publish as pub
from housing_rag.domain import (
    META_REGION,
    BlockKind,
    Chunk,
    ChunkVersion,
    CompetitionRecord,
    DocumentKind,
    QueryConditions,
    SourceDocument,
)
from housing_rag.ingest.correction_notice import CorrectionEntry, CorrectionNote
from housing_rag.store import repository as repo
from housing_rag.store import schema
from housing_rag.store.embedding import HashingEmbedder
from housing_rag.store.retrieval import HybridNoticeSearch

pytestmark = pytest.mark.integration

DIM = 16
EMBEDDER = HashingEmbedder(DIM)
SINCE_NEW = date(2026, 1, 1)
SINCE_ALL = date(2025, 1, 1)
QUIET = {"log": lambda _message: None}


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
        path=f"/snapshots/{document_id}.pdf",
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


def _load(conn, batch_id, versions, *, publish=True, closures=()):
    repo.begin_batch(conn, batch_id)
    repo.upsert_chunk_versions(
        conn, batch_id, versions, EMBEDDER.embed([v.chunk.text for v in versions])
    )
    if closures:
        repo.close_chunk_versions(conn, batch_id, closures)
    repo.mark_batch_validated(conn, batch_id)
    if publish:
        assert repo.publish_batch(conn, batch_id).published


NEW_TEXTS = {
    "1": "신혼부부 특별공급 소득 기준은 도시근로자 월평균소득 140% 이하",
    "2": "일반공급 1순위 청약통장 가입기간 24개월 이상",
}
OLD_TEXTS = {
    "1": "다자녀 특별공급 미성년 자녀 3명 이상 무주택 세대구성원",
    "2": "생애최초 특별공급 소득세 납부 5년 이상",
}


def _seed_source(conn) -> None:
    """원본: 옛 공고 N_OLD(2025-06), 새 공고 N_NEW(2026-03)를 배치 b1로 게시."""
    repo.apply_migrations(conn, DIM)
    repo.upsert_documents(
        conn,
        [_doc("N_OLD", "D_OLD", date(2025, 6, 1)), _doc("N_NEW", "D_NEW", date(2026, 3, 2))],
    )
    versions = [_version("N_NEW", "D_NEW", k, v) for k, v in NEW_TEXTS.items()]
    versions += [
        _version("N_OLD", "D_OLD", k, v, region="부산광역시") for k, v in OLD_TEXTS.items()
    ]
    _load(conn, "b1", versions)
    repo.upsert_competition_records(
        conn,
        [
            CompetitionRecord(
                "N_NEW", "세종특별자치시", date(2026, 3, 2), "신혼부부", "84A", 10, 300
            ),
            CompetitionRecord("N_OLD", "부산광역시", date(2025, 6, 1), "다자녀", "59A", 5, 20),
        ],
    )
    repo.upsert_region_stats(
        conn, [repo.RegionIndicator("세종특별자치시", "population", 390000.0, date(2025, 12, 31))]
    )


def _publish_correction(conn) -> None:
    """원본: N_NEW 정정공고(v2)가 1항을 바꾸고 정정 안내 박스를 싣는다 (배치 b2)."""
    repo.upsert_documents(
        conn, [_doc("N_NEW", "D_NEW_C", date(2026, 3, 10), correction_of="D_NEW")]
    )
    repo.begin_batch(conn, "b2")
    new = _version(
        "N_NEW", "D_NEW_C", "1", "신혼부부 특별공급 소득 기준 160% 이하로 정정", version=2
    )
    repo.upsert_chunk_versions(conn, "b2", [new], EMBEDDER.embed([new.chunk.text]))
    old = _version("N_NEW", "D_NEW", "1", NEW_TEXTS["1"])
    closing = ChunkVersion(old.chunk, 1, valid_to_version=2, closed_by_document_id="D_NEW_C")
    repo.close_chunk_versions(conn, "b2", [closing])
    note = CorrectionNote(
        correction_date=date(2026, 3, 10),
        reason="소득 기준 정정",
        entries=(CorrectionEntry(1, "소득 기준", "140%", "160%"),),
    )
    repo.upsert_correction_note(conn, "b2", "N_NEW", "D_NEW_C", note)
    repo.mark_batch_validated(conn, "b2")
    assert repo.publish_batch(conn, "b2").published


def _ids(conn, sql: str) -> list:
    return [r[0] for r in conn.execute(sql).fetchall()]


def _publish(pair, since, **kwargs) -> pub.PublishReport:
    return pub.publish_subset(pair.source, pair.target, since, **QUIET, **kwargs)


def _search(conn, query: str, **conditions):
    search = HybridNoticeSearch(lambda: nullcontext(conn), EMBEDDER)
    return search.search(query, QueryConditions(**conditions), k=5)


# ---------------------------------------------------------------------------


def test_publish_copies_published_subset_and_switches_pointer(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)
    # 게시되지 않은 배치 b3의 행은 옮기지 않는다
    _load(
        pair.source_admin,
        "b3",
        [_version("N_NEW", "D_NEW", "9", "검증 중인 미게시 청크")],
        publish=False,
    )

    report = _publish(pair, SINCE_NEW)

    tgt = pair.target
    assert not report.noop and report.pointer_switched
    assert _ids(tgt, "SELECT notice_id FROM notices ORDER BY 1") == ["N_NEW"]
    assert _ids(tgt, "SELECT document_id FROM documents") == ["D_NEW"]
    assert _ids(tgt, "SELECT chunk_key FROM chunks ORDER BY 1") == ["N_NEW:1:0", "N_NEW:2:0"]
    assert _ids(tgt, "SELECT batch_id FROM ingest_batches") == ["b1"]  # b3는 게시 전
    assert _ids(tgt, "SELECT notice_id FROM competition_records") == ["N_NEW"]
    assert _ids(tgt, "SELECT region FROM region_stats") == ["세종특별자치시"]
    pointer = tgt.execute("SELECT batch_id, publish_seq FROM serving_pointer").fetchone()
    assert pointer == ("b1", 1)
    assert repo.published_data_as_of(tgt) == repo.published_data_as_of(pair.source_admin)
    assert report.changed["chunks"] == 2 and report.notices_to_stage == 1
    # 첫 적재: 인덱스를 적재 뒤에 만든다
    assert report.index_rebuilt and report.index_build_seconds is not None
    assert repo.vector_index_params(tgt) == {"m": 16, "ef_construction": 64}
    assert tgt.execute(
        "SELECT to_regclass(%s) IS NOT NULL", (schema.KEYWORD_INDEX_NAME,)
    ).fetchone()[0]
    # 원격에서 실제 검색이 된다
    citations = _search(tgt, "신혼부부 소득 기준", region="세종")
    assert citations[0].notice_id == "N_NEW" and citations[0].item_no == "1"
    runs = tgt.execute("SELECT since, source_publish_seq, replaced FROM publish_runs").fetchall()
    assert runs == [(SINCE_NEW, 1, False)]
    meta = dict(tgt.execute("SELECT key, value FROM schema_meta").fetchall())
    assert meta["published_since"] == "2026-01-01"


def test_rerun_with_same_state_is_noop(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_NEW)
    published_at = pair.target.execute("SELECT published_at FROM serving_pointer").fetchone()

    again = _publish(pair, SINCE_NEW)

    assert again.noop and not again.pointer_switched
    assert again.notices_to_stage == 0 and again.chunk_rows_staged == 0  # 청크 전송 없음
    assert sum(again.changed.values()) == 0
    assert (
        pair.target.execute("SELECT published_at FROM serving_pointer").fetchone() == published_at
    )
    assert pair.target.execute("SELECT count(*) FROM publish_runs").fetchone()[0] == 1


def test_extended_range_adds_only_older_notices(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_NEW)

    wider = _publish(pair, SINCE_ALL)

    assert not wider.noop
    assert wider.notices_in_range == 2 and wider.notices_to_stage == 1  # N_OLD만 옮긴다
    assert wider.chunk_rows_staged == 2
    assert wider.changed["chunks"] == 2 and wider.changed["notices"] == 1
    tgt = pair.target
    assert _ids(tgt, "SELECT notice_id FROM notices ORDER BY 1") == ["N_NEW", "N_OLD"]
    assert sorted(_ids(tgt, "SELECT notice_id FROM competition_records")) == ["N_NEW", "N_OLD"]
    # 옮길 청크(2행)가 원격 기존 청크(2행) 이상이라 인덱스를 적재 뒤 다시 만든다
    assert wider.index_rebuilt
    assert _search(tgt, "다자녀 특별공급", region="부산")[0].notice_id == "N_OLD"
    meta = dict(tgt.execute("SELECT key, value FROM schema_meta").fetchall())
    assert meta["published_since"] == "2025-01-01"

    # 범위를 다시 좁혀도 원격 데이터는 지우지 않는다
    narrower = _publish(pair, SINCE_NEW)
    assert narrower.noop
    assert _ids(tgt, "SELECT notice_id FROM notices ORDER BY 1") == ["N_NEW", "N_OLD"]


def test_small_increment_keeps_existing_index(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_ALL)
    oid = pair.target.execute("SELECT to_regclass(%s)::oid", (schema.VECTOR_INDEX_NAME,)).fetchone()
    _publish_correction(pair.source_admin)  # 청크 1행 추가 < 기존 4행

    report = _publish(pair, SINCE_ALL)

    assert not report.index_rebuilt
    after = pair.target.execute(
        "SELECT to_regclass(%s)::oid", (schema.VECTOR_INDEX_NAME,)
    ).fetchone()
    assert after == oid  # 같은 인덱스


def test_new_correction_closes_old_version_on_target(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_NEW)
    _publish_correction(pair.source_admin)

    report = _publish(pair, SINCE_NEW)

    tgt = pair.target
    assert report.pointer_switched and report.source_publish_seq == 2
    rows = tgt.execute(
        "SELECT chunk_key, valid_from_version, valid_to_version, closed_by_document_id "
        "FROM chunks WHERE chunk_key = 'N_NEW:1:0' ORDER BY valid_from_version"
    ).fetchall()
    assert rows == [("N_NEW:1:0", 1, 2, "D_NEW_C"), ("N_NEW:1:0", 2, None, None)]
    assert tgt.execute(
        "SELECT published_version FROM notices WHERE notice_id = 'N_NEW'"
    ).fetchone() == (2,)
    assert tgt.execute("SELECT batch_id, publish_seq FROM serving_pointer").fetchone() == ("b2", 2)
    citation = _search(tgt, "신혼부부 소득 기준", region="세종")[0]
    assert citation.notice_version == 2 and "160%" in citation.quote
    assert [n.document_id for n in citation.notice_history] == ["D_NEW_C"]


def test_halfvec_target_from_vector_source(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)

    report = _publish(pair, SINCE_ALL, storage="halfvec")

    assert report.source_embedding == f"vector({DIM})"
    assert report.target_embedding == f"halfvec({DIM})"
    assert repo.embedding_spec(pair.target) == repo.EmbeddingSpec("halfvec", DIM)
    assert repo.vector_index_opclass(pair.target) == "halfvec_cosine_ops"
    assert _search(pair.target, "신혼부부 소득 기준", region="세종")[0].item_no == "1"
    # 다시 돌리면 (halfvec 캐스팅 후 같은 값이므로) no-op
    assert _publish(pair, SINCE_ALL).noop


def test_storage_change_on_non_empty_target_needs_replace(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_ALL)

    with pytest.raises(repo.SchemaMismatchError, match="--replace"):
        _publish(pair, SINCE_ALL, storage="halfvec")
    assert repo.embedding_spec(pair.target) == repo.EmbeddingSpec("vector", DIM)

    report = _publish(pair, SINCE_NEW, storage="halfvec", replace=True)
    assert report.replaced and not report.noop
    assert repo.embedding_spec(pair.target) == repo.EmbeddingSpec("halfvec", DIM)
    assert _ids(pair.target, "SELECT notice_id FROM notices") == ["N_NEW"]  # 비우고 다시
    meta = dict(pair.target.execute("SELECT key, value FROM schema_meta").fetchall())
    assert meta["published_since"] == "2026-01-01"
    assert meta["embedding_storage"] == "halfvec"


def test_diverged_target_is_refused_without_replace(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_NEW)
    # 원본 DB를 새로 만들어 다른 배치 ID로 다시 게시
    pair.reset_source()
    pair.source_admin.execute(f"SET search_path TO {pair.source_schema}, public")
    repo.apply_migrations(pair.source_admin, DIM)
    repo.upsert_documents(pair.source_admin, [_doc("N_NEW", "D_NEW", date(2026, 3, 2))])
    _load(pair.source_admin, "rebuilt-1", [_version("N_NEW", "D_NEW", "1", "다시 만든 원본")])

    with pytest.raises(pub.PublishDivergedError, match="--replace") as info:
        _publish(pair, SINCE_NEW)
    assert "b1" in str(info.value)
    assert _ids(pair.target, "SELECT batch_id FROM ingest_batches") == ["b1"]  # 그대로

    report = _publish(pair, SINCE_NEW, replace=True)
    assert report.replaced
    assert _ids(pair.target, "SELECT batch_id FROM ingest_batches") == ["rebuilt-1"]
    assert _ids(pair.target, "SELECT text FROM chunks") == ["다시 만든 원본"]


def test_dry_run_writes_nothing(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)

    report = _publish(pair, SINCE_ALL, dry_run=True, storage="halfvec")

    assert report.dry_run and not report.pointer_switched
    assert report.source_rows["chunks"] == 4 and report.source_rows["notices"] == 2
    assert report.source_bytes["chunks"] > 0
    assert report.estimated_target_bytes and report.estimated_target_bytes > 0
    assert report.notices_to_stage == 2 and report.chunk_rows_staged == 4
    tables = pair.target.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = %s",
        (pair.target_schema,),
    ).fetchone()[0]
    assert tables == 0
    text = pub.format_report(report)
    assert "chunks" in text and "halfvec(16)" in text

    # 원격이 있으면 옮길 공고만 센다
    _publish(pair, SINCE_NEW)
    report = _publish(pair, SINCE_ALL, dry_run=True)
    assert report.notices_to_stage == 1 and report.chunk_rows_staged == 2
    assert report.target_rows_before["chunks"] == 2


def test_cli_publishes_between_schemas_and_redacts_errors(schema_pair, monkeypatch, capsys):
    pair = schema_pair
    _seed_source(pair.source_admin)
    pair.source.close()  # CLI가 자기 연결을 연다
    pair.source = pair.connect(pair.source_schema, autocommit=False)
    monkeypatch.setenv("PUB_TEST_URL", pair.url)

    code = pub.main(
        [
            "--source-env",
            "PUB_TEST_URL",
            "--target-env",
            "PUB_TEST_URL",
            "--source-schema",
            pair.source_schema,
            "--target-schema",
            pair.target_schema,
            "--since",
            "2026-01-01",
            "--storage",
            "halfvec",
            "--env-file",
            "does-not-exist.env",
        ]
    )
    out = capsys.readouterr()
    assert code == 0, out.err
    assert "포인터 교체" in out.out
    assert pair.target.execute("SELECT count(*) FROM chunks").fetchone()[0] == 2

    monkeypatch.setenv("PUB_BAD_URL", "postgresql://u:TopSecretPw@127.0.0.1:1/x")
    code = pub.main(
        ["--source-env", "PUB_BAD_URL", "--target-env", "PUB_TEST_URL", "--since", "2026-01-01"]
    )
    out = capsys.readouterr()
    assert code == 1
    assert "TopSecretPw" not in out.err + out.out


# --- 리뷰 회귀: 범위 밖 정정, search_path 뒤쪽 스키마, 용량 상한 -----------------------


def _publish_old_correction(conn) -> None:
    """원본: 범위 밖 옛 공고 N_OLD에 정정공고(v2)가 1항을 바꾼다 (배치 b2)."""
    repo.upsert_documents(
        conn, [_doc("N_OLD", "D_OLD_C", date(2025, 6, 20), correction_of="D_OLD")]
    )
    repo.begin_batch(conn, "b2")
    new = _version(
        "N_OLD",
        "D_OLD_C",
        "1",
        "다자녀 특별공급 미성년 자녀 2명 이상으로 정정",
        version=2,
        region="부산광역시",
    )
    repo.upsert_chunk_versions(conn, "b2", [new], EMBEDDER.embed([new.chunk.text]))
    old = _version("N_OLD", "D_OLD", "1", OLD_TEXTS["1"], region="부산광역시")
    closing = ChunkVersion(old.chunk, 1, valid_to_version=2, closed_by_document_id="D_OLD_C")
    repo.close_chunk_versions(conn, "b2", [closing])
    repo.mark_batch_validated(conn, "b2")
    assert repo.publish_batch(conn, "b2").published


def test_correction_of_out_of_range_notice_already_on_target_is_published(schema_pair):
    """넓은 범위로 실은 뒤 옛 공고가 정정되면, 좁은 범위로 돌려도 원격의 옛 버전을 닫는다."""
    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_ALL)
    _publish_old_correction(pair.source_admin)

    report = _publish(pair, SINCE_NEW)

    tgt = pair.target
    assert report.notices_in_range == 1 and report.notices_carried_over == 1
    assert report.notices_to_stage == 1  # N_OLD만 바뀌었다
    rows = tgt.execute(
        "SELECT chunk_key, valid_from_version, valid_to_version, closed_by_document_id "
        "FROM chunks WHERE notice_id = 'N_OLD' ORDER BY chunk_key, valid_from_version"
    ).fetchall()
    assert rows == [
        ("N_OLD:1:0", 1, 2, "D_OLD_C"),
        ("N_OLD:1:0", 2, None, None),
        ("N_OLD:2:0", 1, None, None),
    ]
    assert tgt.execute(
        "SELECT published_version FROM notices WHERE notice_id = 'N_OLD'"
    ).fetchone() == (2,)
    assert tgt.execute("SELECT batch_id, publish_seq FROM serving_pointer").fetchone() == ("b2", 2)
    citation = _search(tgt, "다자녀 특별공급 미성년 자녀", region="부산")[0]
    assert citation.notice_version == 2 and "2명" in citation.quote
    # 지문이 같아졌으니 다시 돌리면 no-op
    assert _publish(pair, SINCE_NEW).noop


def test_dry_run_counts_out_of_range_change_on_target(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_ALL)
    _publish_old_correction(pair.source_admin)

    report = _publish(pair, SINCE_NEW, dry_run=True)

    assert report.notices_carried_over == 1 and report.notices_to_stage == 1
    assert "범위 밖 공고 1건" in pub.format_report(report)


def test_replace_drops_carried_notices(schema_pair):
    """--replace는 원격을 비우므로 범위 밖 기존 공고를 다시 싣지 않는다."""
    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_ALL)

    report = _publish(pair, SINCE_NEW, replace=True)

    assert report.notices_carried_over == 0
    assert _ids(pair.target, "SELECT notice_id FROM notices") == ["N_NEW"]


def test_competition_since_copies_older_competition_rows_without_their_notices(schema_pair):
    """공고 본문은 1년치만, 경쟁률은 더 긴 기간을 옮길 수 있다."""
    pair = schema_pair
    _seed_source(pair.source_admin)

    report = _publish(pair, SINCE_NEW, competition_since=SINCE_ALL)

    tgt = pair.target
    assert _ids(tgt, "SELECT notice_id FROM notices") == ["N_NEW"]
    assert sorted(_ids(tgt, "SELECT notice_id FROM competition_records")) == ["N_NEW", "N_OLD"]
    assert report.source_rows["competition_records"] == 2

    with pytest.raises(ValueError, match="competition_since"):
        _publish(pair, SINCE_ALL, competition_since=SINCE_NEW)


def test_publish_creates_ops_tables_and_replace_keeps_their_rows(schema_pair):
    """운영 테이블(사용량·IP 제한·의견)은 원격에 만들기만 하고 복사·비우기를 하지 않는다."""
    from housing_rag.store.ops import OPS_TABLES

    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_ALL)

    rows = pair.target.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = current_schema() AND table_name = ANY(%s)",
        (list(OPS_TABLES),),
    ).fetchall()
    present = [r[0] for r in rows]
    assert sorted(present) == sorted(OPS_TABLES)

    pair.target.execute("INSERT INTO usage_daily (day, cost_usd) VALUES ('2026-12-05', 1.25)")
    pair.target.commit()
    _publish(pair, SINCE_NEW, replace=True)

    row = pair.target.execute("SELECT cost_usd FROM usage_daily").fetchone()
    assert row is not None and float(row[0]) == 1.25


def _all_index_oids(conn, nspname: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT c.relname, c.oid::bigint FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = %s AND c.relkind = 'i'",
        (nspname,),
    ).fetchall()
    return {r[0]: int(r[1]) for r in rows}


def test_publish_ignores_tables_and_indexes_in_later_search_path_schema(schema_pair):
    """원격 search_path 둘째 스키마(운영 public 역할)의 인덱스·공고를 건드리거나 읽지 않는다."""
    pair = schema_pair
    decoy = f"{pair.target_schema}_decoy"
    decoy_conn = pair.connect(decoy, autocommit=True)
    try:
        _seed_source(decoy_conn)  # N_OLD·N_NEW, HNSW·GIN 인덱스가 있는 '운영' 스키마
        decoy_conn.execute(
            "INSERT INTO notices (notice_id, region, title, published_version) "
            "VALUES ('N_DECOY', '서울특별시', '다른 스키마 공고', 1)"
        )
        before = _all_index_oids(decoy_conn, decoy)
        assert {schema.VECTOR_INDEX_NAME, schema.KEYWORD_INDEX_NAME} <= set(before)
        _seed_source(pair.source_admin)
        pair.target.execute(f"SET search_path TO {pair.target_schema}, {decoy}, public")

        dry = _publish(pair, SINCE_NEW, dry_run=True)
        first = _publish(pair, SINCE_NEW)  # 첫 적재: 인덱스를 지우고 다시 만드는 경로
        _publish_correction(pair.source_admin)
        second = _publish(pair, SINCE_NEW, rebuild_index=True)

        assert dry.notices_carried_over == 0 and dry.target_rows_before == {}
        assert first.notices_carried_over == 0  # decoy.notices를 원격 공고로 읽지 않았다
        assert first.index_rebuilt and second.index_rebuilt
        assert _all_index_oids(decoy_conn, decoy) == before  # decoy 인덱스 그대로
        mine = _all_index_oids(pair.target, pair.target_schema)
        assert {schema.VECTOR_INDEX_NAME, schema.KEYWORD_INDEX_NAME} <= set(mine)
        assert _ids(pair.target, "SELECT notice_id FROM notices ORDER BY 1") == ["N_NEW"]
        assert decoy_conn.execute("SELECT count(*) FROM chunks").fetchone() == (4,)
    finally:
        decoy_conn.execute(f"DROP SCHEMA IF EXISTS {decoy} CASCADE")
        decoy_conn.close()


def test_over_budget_publish_is_refused_before_writing(schema_pair):
    pair = schema_pair
    _seed_source(pair.source_admin)

    dry = _publish(pair, SINCE_ALL, dry_run=True, max_target_bytes=1)
    assert dry.over_budget and "상한" in pub.format_report(dry)

    with pytest.raises(pub.DeployError, match="상한"):
        _publish(pair, SINCE_ALL, max_target_bytes=1)
    tables = pair.target.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = %s",
        (pair.target_schema,),
    ).fetchone()[0]
    assert tables == 0  # 원격에 아무것도 만들지 않았다

    ok = _publish(pair, SINCE_ALL, max_target_bytes=None)
    assert ok.pointer_switched and not ok.over_budget


def _add_legacy_search_tokens(conn) -> None:
    """옛 모양(저장 키워드 열 + 열 GIN, 식 인덱스·함수 없음)으로 되돌린다."""
    conn.execute(f"DROP INDEX IF EXISTS {schema.KEYWORD_INDEX_NAME}")
    conn.execute(f"DROP FUNCTION IF EXISTS {schema.SEARCH_TOKENS_FUNCTION}(text, text)")
    conn.execute(
        "ALTER TABLE chunks ADD COLUMN search_tokens tsvector "
        "DEFAULT to_tsvector('simple', 'legacy') NOT NULL"
    )
    conn.execute(
        f"CREATE INDEX {schema.LEGACY_KEYWORD_INDEX_NAME} ON chunks USING gin (search_tokens)"
    )


def test_publish_migrates_legacy_stored_keyword_column(schema_pair):
    """옛 원본(저장 열 있음)에서 옛 원격(저장 열 있음)으로 게시해도 원격은 새 모양이 된다."""
    pair = schema_pair
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_NEW)
    _add_legacy_search_tokens(pair.source_admin)
    _add_legacy_search_tokens(pair.target)
    assert repo.has_legacy_search_tokens(pair.target, current_schema_only=True)
    _publish_correction(pair.source_admin)

    messages: list[str] = []
    report = pub.publish_subset(pair.source, pair.target, SINCE_NEW, log=messages.append)

    tgt = pair.target
    assert report.pointer_switched
    assert not repo.has_legacy_search_tokens(tgt, current_schema_only=True)
    assert any("VACUUM FULL" in m for m in messages)
    indexes = set(_ids(tgt, "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"))
    assert schema.KEYWORD_INDEX_NAME in indexes
    assert schema.LEGACY_KEYWORD_INDEX_NAME not in indexes
    citations = _search(tgt, "신혼부부 소득 기준 정정", region="세종")
    assert citations[0].notice_id == "N_NEW" and "160%" in citations[0].quote
    # 원본은 게시가 건드리지 않는다 (옛 열 그대로)
    assert repo.has_legacy_search_tokens(pair.source_admin, current_schema_only=True)


def _assert_target_df_exact(conn) -> dict[str, int]:
    """원격 문서 빈도 == 원격 청크에서 처음부터 센 값 (store.schema '키워드 질의 고르기')."""
    expected, n_docs = repo.expected_search_token_df(conn)
    assert repo.stored_search_token_df(conn) == expected
    stats = repo.search_token_stats(conn)
    assert stats is not None and stats.current and stats.n_docs == n_docs
    return expected


def test_target_token_df_follows_publish_extend_correction_and_replace(schema_pair):
    """원격 df는 원격에 실린 청크만 센다: 첫 게시, 범위 확장, 정정(옛 버전 닫힘), --replace."""
    pair = schema_pair
    tgt = pair.target
    _seed_source(pair.source_admin)

    first = _publish(pair, SINCE_NEW)
    df = _assert_target_df_exact(tgt)
    assert first.token_df_chunks == 2 and repo.search_token_stats(tgt).n_docs == 2
    assert "다자" not in df  # 범위 밖 N_OLD의 토큰은 원격에 없다

    _publish(pair, SINCE_ALL)
    df = _assert_target_df_exact(tgt)
    assert df["다자"] == 1 and repo.search_token_stats(tgt).n_docs == 4

    _publish_correction(pair.source_admin)
    report = _publish(pair, SINCE_ALL)
    df = _assert_target_df_exact(tgt)
    assert repo.search_token_stats(tgt).n_docs == 4  # 1항 v1이 닫히고 v2가 열림
    assert df["정정"] == 1
    assert report.token_df_chunks == 2  # 바뀐 공고(N_NEW)의 현재 청크만 다시 더한다

    noop = _publish(pair, SINCE_ALL)
    assert noop.noop and repo.stored_search_token_df(tgt) == df

    _publish(pair, SINCE_NEW, replace=True)
    df = _assert_target_df_exact(tgt)
    assert "다자" not in df and repo.search_token_stats(tgt).n_docs == 2

    # 원격 검색은 고르는 질의로 돈다
    reports: list = []
    search = HybridNoticeSearch(lambda: nullcontext(tgt), EMBEDDER, on_keyword=reports.append)
    assert search.search("신혼부부 소득 기준 정정", QueryConditions(region="세종"), k=3)
    assert reports[-1].plan.strategy == "selective" and reports[-1].outcome == "searched"


def test_publish_to_target_without_df_tables_counts_existing_chunks(schema_pair):
    """표가 없던 옛 원격: 마이그레이션이 기존 청크로 세고, 병합이 증분으로 고친다."""
    pair = schema_pair
    tgt = pair.target
    _seed_source(pair.source_admin)
    _publish(pair, SINCE_NEW)
    tgt.execute(f"DROP TABLE {schema.SEARCH_TOKEN_DF_TABLE}, {schema.SEARCH_TOKEN_STATS_TABLE}")
    _publish_correction(pair.source_admin)

    _publish(pair, SINCE_NEW)

    _assert_target_df_exact(tgt)
    assert repo.search_token_stats(tgt).n_docs == 2
