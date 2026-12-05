"""deploy.publish 단위 테스트 (DB 없이: 질의 생성·갈라짐 판정·출력)."""

import pytest

from housing_rag.deploy import publish as pub


def test_merge_sql_updates_only_when_values_differ():
    sql = pub.NOTICES.merge_sql()
    assert "INSERT INTO notices (notice_id, region, title, published_version, created_at)" in sql
    assert "FROM _stage_notices" in sql
    assert "ON CONFLICT (notice_id) DO UPDATE SET region = EXCLUDED.region" in sql
    assert "IS DISTINCT FROM" in sql


def test_chunk_merge_casts_embedding_to_target_type_and_skips_id():
    spec = pub.chunks_spec("vector")
    sql = spec.merge_sql({"embedding": "halfvec(512)"})
    assert "embedding::halfvec(512)" in sql
    assert "ON CONFLICT (chunk_key, valid_from_version)" in sql
    assert " id," not in sql and "(id" not in sql  # 대리키는 원격이 새로 매긴다
    assert "embedding vector" in spec.stage_ddl()  # 스테이징은 원본 형식 그대로 (binary COPY)
    with pytest.raises(ValueError):
        pub.chunks_spec("float8")


def test_batch_merge_never_rewrites_publish_seq():
    sql = pub.BATCHES.merge_sql()
    update_part = sql.split("DO UPDATE SET", 1)[1]
    assert "publish_seq" not in update_part


def test_source_selects_only_published_scope():
    chunks = pub.chunks_spec("vector").source_select()
    assert "pb.publish_seq <= %(pseq)s" in chunks
    assert "(c.embedding)::vector AS embedding" in chunks  # binary COPY용 명시 캐스트
    assert "nv.status = 'published'" in pub.NOTICE_VERSIONS.source_select()
    assert "b.status = 'published'" in pub.BATCHES.source_select()
    # 게시 전 배치를 가리키는 공고 버전 표시는 batch_id를 비운다
    assert "THEN nv.batch_id END" in pub.NOTICE_VERSIONS.source_select()
    assert "cr.notice_date >= %(competition_since)s" in pub.COMPETITION.source_select()


def test_merge_order_respects_foreign_keys():
    order = list(pub.MERGE_ORDER)
    assert order.index("ingest_batches") < order.index("notice_versions")
    assert order.index("notices") < order.index("documents") < order.index("chunks")
    assert order.index("documents") < order.index("correction_notes")
    assert {s.table for s in pub.SMALL_TABLES} | {"chunks"} == set(order)


def test_divergence_detection():
    source = {"b1": 1, "b2": 2}
    assert pub.find_divergence(source, {}, 2, None) == []
    assert pub.find_divergence(source, {"b1": 1}, 2, 1) == []  # 원격이 뒤처짐 = 증분
    assert pub.find_divergence(source, {"b1": 1, "b2": 2}, 2, 2) == []

    only_target = pub.find_divergence(source, {"x9": 1}, 2, 1)
    assert any("x9" in p for p in only_target)
    assert any("순번 1" in p for p in only_target)  # b1의 순번을 x9가 쓴다
    moved = pub.find_divergence(source, {"b1": 5}, 2, 5)
    assert any("순번이 다르다" in p for p in moved)
    assert any("앞선다" in p for p in moved)


def test_report_formats_noop_and_dry_run():
    report = pub.PublishReport(since="2025-12-05", dry_run=False, noop=True)
    assert "no-op" in pub.format_report(report)
    dry = pub.PublishReport(
        since="2025-12-05",
        dry_run=True,
        source_rows={"chunks": 10},
        estimated_target_bytes=5 * 1024 * 1024,
        divergence=["원격에만 있는 게시 배치 x"],
    )
    text = pub.format_report(dry)
    assert "| chunks | 10 |" in text and "5.0 MB" in text and "주의" in text


def test_estimate_uses_measured_coefficients():
    small = pub.estimate_target_bytes(1000, "halfvec", 512, 0)
    big = pub.estimate_target_bytes(1000, "vector", 1536, 0)
    assert 0 < small < big
    # 청크가 없으면 다른 테이블 1.5배 + 운영 테이블(원격에만 있다) 추정치
    from housing_rag.store.ops import ops_size_estimate

    assert pub.estimate_target_bytes(0, "halfvec", 512, 1000) == 1500 + ops_size_estimate()


def test_cli_rejects_same_source_and_target(monkeypatch, capsys):
    monkeypatch.setenv("SAME_URL", "postgresql://u:pw@127.0.0.1:1/x")
    code = pub.main(
        ["--source-env", "SAME_URL", "--target-env", "SAME_URL", "--since", "2026-01-01"]
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "같은 DB" in err and "pw@" not in err


def test_budget_check_flags_only_when_estimate_exceeds_limit():
    logs: list[str] = []
    report = pub.PublishReport(
        since="2025-12-05", dry_run=True, estimated_target_bytes=800 * 1024 * 1024
    )
    report.max_target_bytes = pub.DEFAULT_MAX_TARGET_MB * 1024 * 1024
    assert pub._check_budget(report, logs.append) and report.over_budget
    assert logs and "717.0 MB" in logs[0]
    assert "실제 게시는 거부" in pub.format_report(report)
    report.max_target_bytes = None  # 검사 끔
    assert not pub._check_budget(report, logs.append) and not report.over_budget


def test_cli_max_target_mb_defaults_to_seventy_percent_of_free_plan():
    args = pub.build_parser().parse_args(["--since", "2026-01-01"])
    assert args.max_target_mb == 717 == round(1024 * 0.7)
    args = pub.build_parser().parse_args(["--since", "2026-01-01", "--max-target-mb", "0"])
    assert args.max_target_mb == 0
