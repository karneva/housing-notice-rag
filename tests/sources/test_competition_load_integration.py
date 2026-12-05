"""경쟁률 적재·교차 검증 통합 테스트 (PostgreSQL 필요: docker compose up -d postgres).

테스트마다 임시 스키마를 만들고 store 마이그레이션(store.repository.apply_migrations)으로
테이블을 만든다. 끝나면 스키마를 지운다.
"""

from __future__ import annotations

import os
import uuid
from datetime import date

import pytest

from housing_rag.domain import NoticeCounts
from housing_rag.sources import competition_api as api
from housing_rag.sources import competition_load as cl

NID = "2026000323"
OTHER = "2025000563"
METAS = {
    NID: api.NoticeMeta("세종", date(2026, 7, 31)),
    OTHER: api.NoticeMeta("세종", date(2025, 11, 21)),
}


def g(nid: str, ty: str, rank: int, secd: str, req: str, supply: int) -> dict:
    return {
        "CMPET_RATE": "-",
        "HOUSE_MANAGE_NO": nid,
        "HOUSE_TY": ty,
        "MODEL_NO": "01",
        "PBLANC_NO": nid,
        "REQ_CNT": req,
        "RESIDE_SECD": secd,
        "RESIDE_SENM": api.RESIDE_CODES[secd],
        "SUBSCRPT_RANK_CODE": rank,
        "SUPLY_HSHLDCO": supply,
    }


def s(nid: str, ty: str, **values: int) -> dict:
    row: dict = {"HOUSE_MANAGE_NO": nid, "PBLANC_NO": nid, "HOUSE_TY": ty}
    row["SUBSCRPT_RESULT_NM"] = "청약접수 종료"
    for spec in api.SPECIAL_TYPES:
        row[spec.supply_field] = 0
        for f in spec.applicant_fields:
            row[f] = 0
    row["INSTT_RECOMEND_PREPAR_CNT"] = 0
    row.update(values)
    row["SPSPLY_HSHLDCO"] = sum(row[t.supply_field] for t in api.SPECIAL_TYPES)
    return row


GENERAL = [
    g(NID, "045.9761 ", 1, "01", "91", 21),
    g(NID, "045.9761 ", 1, "02", "39", 21),
    g(NID, "045.9761 ", 2, "01", "0", 21),
    g(NID, "045.9761 ", 2, "02", "0", 21),
    g(NID, "059.9747 ", 1, "01", "619", 48),
    g(NID, "059.9747 ", 1, "02", "367", 48),
    g(OTHER, "084.0000A", 1, "01", "10", 4),
    g(OTHER, "084.0000A", 1, "03", "2", 4),
    g(OTHER, "084.0000A", 1, "02", "1", 4),
]
SPECIAL = [
    s(
        NID,
        "045.9761 ",
        LFE_FRST_HSHLDCO=8,
        CRSPAREA_LFE_FRST_CNT=35,
        ETC_AREA_LFE_FRST_CNT=11,
        NWWDS_NMTW_HSHLDCO=7,
        INSTT_RECOMEND_HSHLDCO=4,
        INSTT_RECOMEND_DCSN_CNT=2,
        NWBB_NWBBSHR_HSHLDCO=4,
    ),
    s(OTHER, "084.0000A", NWWDS_NMTW_HSHLDCO=3, CRSPAREA_NWWDS_NMTW_CNT=9),
]


@pytest.fixture
def pg():
    psycopg = pytest.importorskip("psycopg")
    url = os.environ.get("DATABASE_URL", cl.DEFAULT_DATABASE_URL)
    try:
        admin = psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL 연결 실패 ({exc.__class__.__name__}): docker compose up -d")
    admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
    schema = f"test_sources_{uuid.uuid4().hex[:10]}"
    admin.execute(f"CREATE SCHEMA {schema}")
    try:
        with cl.connect(url, schema=schema) as conn:
            yield conn
    finally:
        admin.execute(f"DROP SCHEMA {schema} CASCADE")
        admin.close()


def migrate(conn) -> None:
    from housing_rag.store.repository import apply_migrations

    apply_migrations(conn, 8)


def db_rows(conn) -> dict[tuple[str, str, str], tuple[int | None, int | None]]:
    rows = conn.execute(
        "SELECT notice_id, supply_type, housing_type, supply_count, applicant_count "
        "FROM competition_records"
    ).fetchall()
    return {(r[0], r[1], r[2]): (r[3], r[4]) for r in rows}


@pytest.mark.integration
def test_missing_table_is_reported_not_created(pg) -> None:
    # search_path 뒤의 public에 실제 적재한 competition_records가 있어도 '테이블 없음'을
    # 재현하도록 이 테스트에서는 임시 스키마만 본다.
    schema = pg.execute("SELECT current_schema()").fetchone()[0]
    pg.execute(f"SET search_path TO {schema}")
    mapped = api.map_rows(GENERAL, SPECIAL, METAS.get)
    with pytest.raises(cl.CompetitionTableError, match="apply_migrations"):
        cl.load_and_reconcile(pg, mapped)
    assert pg.execute("SELECT to_regclass('competition_records')").fetchone()[0] is None


@pytest.mark.integration
def test_load_reconcile_idempotent_and_replaces_stale_rows(pg) -> None:
    migrate(pg)
    mapped = api.map_rows(GENERAL, SPECIAL, METAS.get)
    outcome = cl.load_and_reconcile(pg, mapped)
    assert outcome.report.passed, outcome.report.mismatches
    assert outcome.load.deleted == 0
    rows = db_rows(pg)
    assert rows[(NID, "일반공급 1순위", "045.9761")] == (21, 130)
    assert rows[(NID, "일반공급 2순위", "045.9761")] == (None, 0)  # 2순위 물량은 API에 없음
    assert rows[(NID, "기관추천 특별공급", "045.9761")] == (4, 2)
    assert rows[(OTHER, "일반공급 1순위", "084.0000A")] == (4, 13)
    assert (NID, "청년 특별공급", "045.9761") not in rows  # 배정 0 유형은 없음
    first = len(rows)

    # SQL 집계 결과: 계열마다 따로 (일반공급과 특별공급을 한 분모로 합치지 않음)
    counts = outcome.report.sql_counts
    # NID 일반공급 1순위: 21+48 / 130+986
    assert counts[cl.GENERAL_SCOPE_LABEL][NID] == NoticeCounts(21 + 48, 130 + 986)
    # NID 특별공급 합계: 생애최초 8/46 + 신혼부부 7/0 + 기관추천 4/2 + 신생아 4/0
    assert counts[cl.SPECIAL_TOTAL_LABEL][NID] == NoticeCounts(8 + 7 + 4 + 4, 46 + 0 + 2 + 0)
    assert counts["생애최초 특별공급"][NID] == NoticeCounts(8, 46)
    # 섞인 범위(옛 '기본 대상')는 없다
    assert not any("기본 대상" in label for label in counts)
    lines = "\n".join(outcome.report.summary_lines([NID]))
    assert "special_shortfall" not in lines
    assert "잔여 세대 전환분 포함" in lines
    assert f"{NID}: 공급 69, 접수 1116, 경쟁률 16.17" in lines
    assert f"{NID}: 공급 23, 접수 48, 경쟁률 2.09" in lines
    assert outcome.report.sql_counts["신혼부부 특별공급"][OTHER].applicants == 9
    # 2순위만 물으면 공급 세대수가 없어 제외된다 (0.00 같은 경쟁률을 내지 않음)
    assert NID not in outcome.report.sql_counts["일반공급 2순위"]
    reasons = [e.reason for e in outcome.report.exclusions["일반공급 2순위"] if e.notice_id == NID]
    assert reasons and "공급 세대수" in reasons[0]

    # 같은 원값으로 다시: 행 수 같고 지울 것 없음
    again = cl.load_and_reconcile(pg, api.map_rows(GENERAL, SPECIAL, METAS.get))
    assert again.report.passed and again.load.deleted == 0
    assert len(db_rows(pg)) == first

    # 주택형 하나가 원값에서 사라지면(정정 등) 그 키는 지운다
    shrunk = [r for r in GENERAL if r["HOUSE_TY"] != "059.9747 "]
    third = cl.load_and_reconcile(pg, api.map_rows(shrunk, SPECIAL, METAS.get))
    assert third.report.passed and third.load.deleted == 1
    assert (NID, "일반공급 1순위", "059.9747") not in db_rows(pg)


@pytest.mark.integration
def test_reconcile_mismatch_fails_and_rolls_back(pg) -> None:
    migrate(pg)
    good = api.map_rows(GENERAL, SPECIAL, METAS.get)
    cl.load_and_reconcile(pg, good)
    before = db_rows(pg)

    # 레코드 매핑이 원값과 어긋난 경우 (예: 거주지역 행마다 공급을 더한 버그)
    broken = api.map_rows(GENERAL, SPECIAL, METAS.get)
    broken.build.records = [
        r
        if r.supply_type != "일반공급 1순위" or r.notice_id != NID
        else type(r)(**{**r.__dict__, "supply_count": (r.supply_count or 0) * 2})
        for r in broken.records
    ]
    with pytest.raises(cl.CompetitionLoadReconcileError) as excinfo:
        cl.load_and_reconcile(pg, broken)
    assert any("일반공급 1순위" in m for m in excinfo.value.report.mismatches)
    assert db_rows(pg) == before  # 되돌림


@pytest.mark.integration
def test_reconcile_detects_db_drift_after_load(pg) -> None:
    migrate(pg)
    mapped = api.map_rows(GENERAL, SPECIAL, METAS.get)
    cl.load_and_reconcile(pg, mapped)
    pg.execute(
        "UPDATE competition_records SET applicant_count = applicant_count + 1 "
        "WHERE notice_id = %s AND supply_type = '신혼부부 특별공급'",
        (OTHER,),
    )
    raw = cl.raw_type_totals(mapped.general_rows, mapped.special_rows)
    report = cl.reconcile_loaded(pg, mapped.records, raw)
    assert not report.passed
    joined = " ".join(report.mismatches)
    assert OTHER in joined and "신혼부부 특별공급" in joined


@pytest.mark.integration
def test_stale_delete_keeps_rows_of_other_aggregation_units(pg) -> None:
    migrate(pg)
    pg.execute(
        "INSERT INTO competition_records (notice_id, region, notice_date, supply_type, "
        "housing_type, supply_count, applicant_count, aggregation_unit) "
        "VALUES (%s, '세종', '2026-07-31', '일반공급 1순위', '', 240, 5843, 'notice')",
        (NID,),
    )
    mapped = api.map_rows(GENERAL, SPECIAL, METAS.get)
    with pg.transaction():
        stats = cl.load_records(pg, mapped.records)
    assert stats.deleted == 0

    def units() -> dict[str, int]:
        rows = pg.execute(
            "SELECT aggregation_unit, count(*) FROM competition_records WHERE notice_id = %s "
            "GROUP BY 1",
            (NID,),
        ).fetchall()
        return dict(rows)

    assert units()["notice"] == 1 and units()["housing_type"] > 0

    # 같은 공고에 집계 단위가 섞이면 분석 SQL이 그 공고를 비교에서 빼므로 교차 검증이
    # 알린다(지우지 않고, 적재는 되돌린다)
    with pytest.raises(cl.CompetitionLoadReconcileError) as excinfo:
        cl.load_and_reconcile(pg, mapped)
    assert any(NID in m for m in excinfo.value.report.mismatches)
    assert units()["notice"] == 1


@pytest.mark.integration
def test_missing_schema_or_table_in_schema_does_not_fall_back(pg) -> None:
    url = os.environ.get("DATABASE_URL", cl.DEFAULT_DATABASE_URL)
    with (
        pytest.raises(cl.CompetitionTableError, match="스키마"),
        cl.connect(url, schema="no_such_schema_x1"),
    ):
        pass

    # 테이블이 다른 스키마(search_path 뒤쪽)에만 있으면 지정한 스키마로 보지 않는다
    migrate(pg)
    target = pg.execute("SELECT current_schemas(false)").fetchone()[0][0]
    empty = f"{target}_empty"
    pg.execute(f"CREATE SCHEMA {empty}")
    try:
        pg.execute(f"SET search_path = {empty}, {target}, public")
        with pytest.raises(cl.CompetitionTableError, match=empty):
            cl.load_and_reconcile(pg, api.map_rows(GENERAL, SPECIAL, METAS.get), schema=empty)
        cl.check_table(pg, schema=target)  # 실제로 있는 스키마는 통과
    finally:
        pg.execute(f"DROP SCHEMA {empty} CASCADE")
