"""경쟁률 API 원값 → CompetitionRecord 매핑, 스냅샷, CLI (네트워크 없음)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest

from housing_rag.domain import CompetitionRecord
from housing_rag.sources import competition_api as api
from housing_rag.sources import competition_load as cl
from housing_rag.sources.competition_load import (
    DbTypeTotals,
    compare_type_totals,
    raw_type_totals,
)
from housing_rag.sources.odcloud import OdcloudClient, OdcloudError
from housing_rag.supply_types import SupplyTypeMapper

NID = "2026000323"
SEJONG = api.NoticeMeta("세종", date(2026, 7, 31))


def general_row(ty: str, rank: int, secd: str, req: str, supply: int, rate: str = "-") -> dict:
    """API 응답과 같은 모양 (HOUSE_TY 뒤 공백, REQ_CNT 문자열, 순위·공급 정수)."""
    return {
        "CMPET_RATE": rate,
        "HOUSE_MANAGE_NO": NID,
        "HOUSE_TY": ty,
        "MODEL_NO": "01",
        "PBLANC_NO": NID,
        "REQ_CNT": req,
        "RESIDE_SECD": secd,
        "RESIDE_SENM": api.RESIDE_CODES.get(secd, "?"),
        "SUBSCRPT_RANK_CODE": rank,
        "SUPLY_HSHLDCO": supply,
    }


# 2026000323 045.9761 실제 응답 4행
GENERAL_SAMPLE = [
    general_row("045.9761 ", 1, "01", "91", 21, "7.00"),
    general_row("045.9761 ", 1, "02", "39", 21, "14.63"),
    general_row("045.9761 ", 2, "01", "0", 21),
    general_row("045.9761 ", 2, "02", "0", 21),
]

# 2026000323 084.9165A 특별공급 실제 응답 1행
SPECIAL_SAMPLE = {
    "CRSPAREA_LFE_FRST_CNT": 103,
    "CRSPAREA_MNYCH_CNT": 47,
    "CRSPAREA_NWBB_NWBBSHR_CNT": 98,
    "CRSPAREA_NWWDS_NMTW_CNT": 68,
    "CRSPAREA_OPS_CNT": 3,
    "CRSPAREA_YGMN_CNT": 0,
    "CTPRVN_LFE_FRST_CNT": 0,
    "CTPRVN_MNYCH_CNT": 0,
    "CTPRVN_NWBB_NWBBSHR_CNT": 0,
    "CTPRVN_NWWDS_NMTW_CNT": 0,
    "CTPRVN_OPS_CNT": 0,
    "CTPRVN_YGMN_CNT": 0,
    "ETC_AREA_LFE_FRST_CNT": 47,
    "ETC_AREA_MNYCH_CNT": 16,
    "ETC_AREA_NWBB_NWBBSHR_CNT": 48,
    "ETC_AREA_NWWDS_NMTW_CNT": 26,
    "ETC_AREA_OPS_CNT": 2,
    "ETC_AREA_YGMN_CNT": 0,
    "HOUSE_MANAGE_NO": NID,
    "HOUSE_TY": "084.9165A",
    "INSTT_RECOMEND_DCSN_CNT": 10,
    "INSTT_RECOMEND_HSHLDCO": 22,
    "INSTT_RECOMEND_PREPAR_CNT": 4,
    "LFE_FRST_HSHLDCO": 40,
    "MNYCH_HSHLDCO": 30,
    "NWBB_NWBBSHR_HSHLDCO": 24,
    "NWWDS_NMTW_HSHLDCO": 36,
    "OLD_PARNTS_SUPORT_HSHLDCO": 9,
    "PBLANC_NO": NID,
    "SPSPLY_HSHLDCO": 161,
    "SUBSCRPT_RESULT_NM": "청약접수 종료",
    "TRANSR_INSTT_ENFSN_CNT": 0,
    "TRANSR_INSTT_ENFSN_HSHLDCO": 0,
    "YGMN_HSHLDCO": 0,
}


def by_type(counts: list[api.TypeCount]) -> dict[str, tuple[int | None, int | None]]:
    return {c.supply_type: (c.supply_count, c.applicant_count) for c in counts}


# ---------------------------------------------------------------------------
# 표준명
# ---------------------------------------------------------------------------


def test_emitted_supply_types_are_canonical_in_alias_table() -> None:
    mapper = SupplyTypeMapper()
    names = [*api.GENERAL_RANK_TYPES.values(), *(t.supply_type for t in api.SPECIAL_TYPES)]
    for name in names:
        assert mapper.canonical(name) == name, name
    # 2순위는 잔여 물량이라 기본 대상이 아니다
    assert "일반공급 2순위" not in mapper.default_targets()


# ---------------------------------------------------------------------------
# 일반공급
# ---------------------------------------------------------------------------


def test_general_counts_supply_once_and_sums_residence_rows() -> None:
    counts, issues = api.general_counts(GENERAL_SAMPLE)
    assert issues == []
    assert counts == [
        api.TypeCount(NID, "일반공급 1순위", "045.9761", 21, 130),
        # 2순위 행의 SUPLY_HSHLDCO(21)는 1순위와 같은 값이지 2순위 물량이 아니다 → 공급 None
        api.TypeCount(NID, "일반공급 2순위", "045.9761", None, 0),
    ]
    rank1 = counts[0]
    assert rank1.applicant_count / rank1.supply_count == pytest.approx(130 / 21)


def test_rank2_without_supply_is_excluded_by_analytics() -> None:
    """2순위만 물으면 '공급 세대수 없음'으로 제외된다 (0.00 같은 틀린 경쟁률을 내지 않는다)."""
    from housing_rag.analytics.competition import summarize_notices

    mapped = api.map_rows(GENERAL_SAMPLE, [], {NID: SEJONG}.get)
    summaries = summarize_notices(
        mapped.records,
        supply_types=frozenset({"일반공급 2순위"}),
        mapper=SupplyTypeMapper(),
        as_of=date(2026, 12, 4),
    )
    assert [s.notice_id for s in summaries] == [NID]
    assert summaries[0].missing_supply_rows == 1
    assert any("공급 세대수" in p for p in summaries[0].problems())


def test_general_zero_supply_with_bad_count_is_kept_and_reported() -> None:
    counts, issues = api.general_counts([general_row("059A", 1, "01", "-", 0)])
    assert by_type(counts) == {"일반공급 1순위": (0, None)}
    assert sorted(i.kind for i in issues) == ["applicants_without_supply", "bad_count"]
    # 원값 합계 대조도 같은 값이고, 값 없는 행이라 불일치가 아니라 참고로 남는다
    raw = raw_type_totals([general_row("059A", 1, "01", "-", 0)], [])
    assert raw[(NID, "일반공급 1순위")] == (0, None)
    db = {(NID, "일반공급 1순위"): DbTypeTotals(0, 0, 1, 0, 1)}
    mismatches, notes = compare_type_totals(raw, db, [NID], SupplyTypeMapper())
    assert mismatches == [] and notes


def test_general_zero_supply_zero_applicants_is_skipped() -> None:
    counts, issues = api.general_counts([general_row("059A", 1, "01", "0", 0)])
    assert counts == [] and issues == []


def test_general_includes_gita_gyeonggi_code_03() -> None:
    rows = [
        general_row("084.9800A", 1, "01", "10", 5),
        general_row("084.9800A", 1, "03", "7", 5),
        general_row("084.9800A", 1, "02", "3", 5),
    ]
    counts, issues = api.general_counts(rows)
    assert issues == []
    assert by_type(counts) == {"일반공급 1순위": (5, 20)}


def test_general_supply_differs_between_residence_rows_is_flagged_not_picked() -> None:
    rows = [general_row("059A", 1, "01", "10", 5), general_row("059A", 1, "02", "3", 6)]
    counts, issues = api.general_counts(rows)
    assert by_type(counts) == {"일반공급 1순위": (None, 13)}
    assert [i.kind for i in issues] == ["supply_differs"]


def test_general_bad_values_and_duplicates_drop_applicants() -> None:
    rows = [
        general_row("059A", 1, "01", "-", 5),
        general_row("059A", 1, "02", "3", 5),
        general_row("059B", 1, "01", "1", 5),
        general_row("059B", 1, "01", "2", 5),  # 같은 거주코드 두 번
        general_row("059C", 1, "09", "2", 5),  # 명세에 없는 거주코드
    ]
    counts, issues = api.general_counts(rows)
    assert {c.housing_type: c.applicant_count for c in counts} == {
        "059A": None,
        "059B": None,
        "059C": None,
    }
    assert sorted(i.kind for i in issues) == [
        "bad_count",
        "duplicate_reside_row",
        "unknown_reside_code",
    ]


def test_general_unknown_rank_is_left_unmapped() -> None:
    counts, issues = api.general_counts([general_row("059A", 3, "01", "1", 5)])
    assert counts[0].supply_type == "일반공급 3순위"
    assert SupplyTypeMapper().canonical(counts[0].supply_type) is None
    assert [i.kind for i in issues] == ["unknown_rank"]


# ---------------------------------------------------------------------------
# 특별공급
# ---------------------------------------------------------------------------


def test_special_counts_hand_computed() -> None:
    counts, issues = api.special_counts([SPECIAL_SAMPLE])
    assert issues == []
    assert all(c.housing_type == "084.9165A" for c in counts)
    assert by_type(counts) == {
        "다자녀가구 특별공급": (30, 47 + 0 + 16),
        "신혼부부 특별공급": (36, 68 + 0 + 26),
        "생애최초 특별공급": (40, 103 + 0 + 47),
        "노부모부양 특별공급": (9, 3 + 0 + 2),
        "신생아 특별공급": (24, 98 + 0 + 48),
        "기관추천 특별공급": (22, 10),  # 예비자 접수(PREPAR) 4건은 넣지 않는다
        # 청년·이전기관: 배정 0, 접수 0 → 레코드 없음
    }


def test_special_ctprvn_is_gita_gyeonggi_and_counted() -> None:
    row = dict(SPECIAL_SAMPLE, CTPRVN_NWWDS_NMTW_CNT=5)
    counts, _ = api.special_counts([row])
    assert by_type(counts)["신혼부부 특별공급"] == (36, 68 + 5 + 26)
    assert api.SPECIAL_AREA_PREFIXES["CTPRVN_"] == "기타경기"


def test_special_relocated_institution_type() -> None:
    row = dict(SPECIAL_SAMPLE, TRANSR_INSTT_ENFSN_HSHLDCO=10, TRANSR_INSTT_ENFSN_CNT=25)
    row["SPSPLY_HSHLDCO"] = 171
    counts, issues = api.special_counts([row])
    assert issues == []
    assert by_type(counts)["이전기관 특별공급"] == (10, 25)


def test_special_anomalies_are_reported() -> None:
    row = dict(SPECIAL_SAMPLE, YGMN_HSHLDCO=0, CRSPAREA_YGMN_CNT=3)  # 배정 0, 접수 있음
    row["SPSPLY_HSHLDCO"] = 999  # 유형별 합과 다름
    row["NEWTYPE_HSHLDCO"] = 4  # 명세에 없는 유형
    counts, issues = api.special_counts([row])
    kinds = sorted(i.kind for i in issues)
    assert kinds == ["applicants_without_supply", "special_total_mismatch", "unknown_field"]
    types = by_type(counts)
    assert types["청년 특별공급"] == (0, 3)  # 집계가 공고를 제외하도록 공급 0으로 남긴다
    assert types[api.UNKNOWN_SPECIAL_PREFIX + "NEWTYPE_HSHLDCO"] == (4, None)


def test_special_duplicate_rows_become_one_record_without_values() -> None:
    mapped = api.map_rows([], [SPECIAL_SAMPLE, dict(SPECIAL_SAMPLE)], {NID: SEJONG}.get)
    keys = [(r.notice_id, r.supply_type, r.housing_type) for r in mapped.records]
    assert len(keys) == len(set(keys)) == 6
    assert all(r.supply_count is None and r.applicant_count is None for r in mapped.records)
    kinds = {i.kind for i in mapped.issues}
    assert {"duplicate_special_row", "duplicate_record"} <= kinds


def test_special_not_closed_has_no_applicants() -> None:
    row = dict(SPECIAL_SAMPLE, SUBSCRPT_RESULT_NM="청약접수 중")
    counts, issues = api.special_counts([row])
    assert all(c.applicant_count is None for c in counts)
    assert [i.kind for i in issues] == ["not_closed"]


# ---------------------------------------------------------------------------
# 지역·공고일
# ---------------------------------------------------------------------------


def test_to_records_attaches_meta_and_reports_missing() -> None:
    counts = [
        api.TypeCount(NID, "일반공급 1순위", "045.9761", 21, 130),
        api.TypeCount("2099000001", "일반공급 1순위", "059A", 1, 1),
    ]
    build = api.to_records(counts, {NID: SEJONG}.get)
    assert build.records == [
        CompetitionRecord(NID, "세종", date(2026, 7, 31), "일반공급 1순위", "045.9761", 21, 130)
    ]
    assert build.missing_meta == ["2099000001"]


def test_load_notice_meta(tmp_path: Path) -> None:
    manifest = tmp_path / "manifest.jsonl"
    lines = [
        {"notice_id": NID, "region": "세종", "notice_date": "2026-07-31", "kind": "original"},
        {"notice_id": NID, "region": "세종", "notice_date": "2026-07-31", "kind": "correction"},
        {"notice_id": "A1", "region": "세종", "notice_date": None},
        {"notice_id": "B1", "region": "세종", "notice_date": "2026-01-01"},
        {"notice_id": "B1", "region": "대전", "notice_date": "2026-01-01"},
    ]
    manifest.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    metas, problems = api.load_notice_meta(manifest)
    assert metas == {NID: SEJONG}
    assert any(p.startswith("A1") for p in problems)
    assert any(p.startswith("B1") for p in problems)
    assert api.manifest_notice_ids(manifest) == [NID, "A1", "B1"]


# ---------------------------------------------------------------------------
# 원값 합계 대조 (적재 전 순수 함수 부분)
# ---------------------------------------------------------------------------


def test_raw_type_totals_match_mapped_records() -> None:
    general = GENERAL_SAMPLE + [
        general_row("059.9747 ", 1, "01", "619", 48),
        general_row("059.9747 ", 1, "02", "367", 48),
    ]
    totals = raw_type_totals(general, [SPECIAL_SAMPLE])
    assert totals[(NID, "일반공급 1순위")] == (21 + 48, 130 + 986)
    assert totals[(NID, "일반공급 2순위")] == (None, 0)  # 2순위 공급은 규칙상 없음
    assert totals[(NID, "기관추천 특별공급")] == (22, 10)
    assert totals[(NID, "청년 특별공급")] == (0, 0)

    mapped = api.map_rows(general, [SPECIAL_SAMPLE], {NID: SEJONG}.get)
    sums: dict[tuple[str, str], list[int | None]] = {}
    for r in mapped.records:
        s = sums.setdefault((r.notice_id, r.supply_type), [0, 0])
        s[0] = None if s[0] is None or r.supply_count is None else s[0] + r.supply_count
        s[1] = None if s[1] is None or r.applicant_count is None else s[1] + r.applicant_count
    for key, (supply, applicants) in sums.items():
        assert totals[key] == (supply, applicants)


def test_check_tables_agree_with_mapping_tables() -> None:
    """교차 검증의 독립 표(문자열로 다시 적은 명세 열 이름)와 매핑 표가 같아야 한다."""
    mapping = {t.supply_type: (t.supply_field, t.applicant_fields) for t in api.SPECIAL_TYPES}
    assert mapping == dict(cl._CHECK_SPECIAL)
    assert {r: n for r, (n, _) in cl._CHECK_GENERAL_RANKS.items()} == dict(api.GENERAL_RANK_TYPES)
    absent = {r for r, (_, use) in cl._CHECK_GENERAL_RANKS.items() if not use}
    assert absent == set(api.RANKS_WITHOUT_SUPPLY)


def test_cross_check_catches_swapped_column_in_mapping_table(monkeypatch) -> None:
    """매핑 표의 열을 잘못 이어도 독립 표로 센 원값 합계가 어긋남을 잡는다."""
    swapped = tuple(
        api.SpecialType(t.supply_type, t.supply_field, api._area_fields("MNYCH"))
        if t.supply_type == "신혼부부 특별공급"
        else t
        for t in api.SPECIAL_TYPES
    )
    monkeypatch.setattr(api, "SPECIAL_TYPES", swapped)
    counts, _ = api.special_counts([SPECIAL_SAMPLE])
    db: dict[tuple[str, str], DbTypeTotals] = {}
    for c in counts:
        db[(c.notice_id, c.supply_type)] = DbTypeTotals(
            c.supply_count or 0, c.applicant_count or 0, 1, 0, 0
        )
    raw = raw_type_totals([], [SPECIAL_SAMPLE])
    mismatches, _ = compare_type_totals(raw, db, [NID], SupplyTypeMapper())
    assert any("신혼부부 특별공급" in m for m in mismatches)


def test_compare_type_totals_detects_db_drift() -> None:
    mapper = SupplyTypeMapper()
    raw = {(NID, "일반공급 1순위"): (21, 130), (NID, "청년 특별공급"): (0, 0)}
    ok = {(NID, "일반공급 1순위"): DbTypeTotals(21, 130, 1, 0, 0)}
    assert compare_type_totals(raw, ok, [NID], mapper) == ([], [])

    double = {(NID, "일반공급 1순위"): DbTypeTotals(42, 130, 2, 0, 0)}  # 공급 두 번 셈
    mismatches, _ = compare_type_totals(raw, double, [NID], mapper)
    assert len(mismatches) == 1 and "(42, 130)" in mismatches[0]

    missing, _ = compare_type_totals(raw, {}, [NID], mapper)
    assert len(missing) == 1 and "DB에 없음" in missing[0]


def test_compare_type_totals_rank2_supply_must_be_null_and_applicants_compared() -> None:
    mapper = SupplyTypeMapper()
    raw = {(NID, "일반공급 2순위"): (None, 5)}
    ok = {(NID, "일반공급 2순위"): DbTypeTotals(0, 5, 2, 2, 0)}
    assert compare_type_totals(raw, ok, [NID], mapper) == ([], [])

    with_supply = {(NID, "일반공급 2순위"): DbTypeTotals(21, 5, 2, 1, 0)}
    mismatches, _ = compare_type_totals(raw, with_supply, [NID], mapper)
    assert len(mismatches) == 1 and "NULL이어야" in mismatches[0]

    wrong_applicants = {(NID, "일반공급 2순위"): DbTypeTotals(0, 6, 2, 2, 0)}
    mismatches, _ = compare_type_totals(raw, wrong_applicants, [NID], mapper)
    assert len(mismatches) == 1 and "(0, 6)" in mismatches[0]


def test_special_shortfall_is_an_informational_note_not_an_issue() -> None:
    row = dict(SPECIAL_SAMPLE, MNYCH_HSHLDCO=30, CRSPAREA_MNYCH_CNT=5, ETC_AREA_MNYCH_CNT=0)
    # 원래 표본: 노부모 9-5=4, 기관추천 22-10=12 → 16. 다자녀를 30-5=25로 바꾸면 41
    assert api.special_shortfall([SPECIAL_SAMPLE]) == {NID: 16}
    assert api.special_shortfall([row]) == {NID: 41}
    full = dict(SPECIAL_SAMPLE, OLD_PARNTS_SUPORT_HSHLDCO=5, INSTT_RECOMEND_HSHLDCO=10)
    assert api.special_shortfall([full]) == {}
    mapped = api.map_rows(GENERAL_SAMPLE, [row], {NID: SEJONG}.get)
    # 일반·특별은 합산하지 않으므로(옵션 (a)) 문제가 아니라 안내다
    assert mapped.issues == []
    assert [n.kind for n in mapped.notes] == [api.NOTE_GENERAL_INCLUDES_CONVERSION]
    text = str(mapped.notes[0])
    assert "일반공급 세대수에는 특별공급 잔여 전환분이 포함될 수 있음" in text
    assert "분모" not in text and "부풀" not in text  # 옛 합산 경고 문구가 남지 않는다
    # 특별공급만 있는 공고는 안내하지 않는다 (일반공급 행이 없으면 전환분이 들어갈 곳이 없다)
    assert api.map_rows([], [row], {NID: SEJONG}.get).notes == []
    # 잔여가 없으면 안내도 없다
    assert api.map_rows(GENERAL_SAMPLE, [full], {NID: SEJONG}.get).notes == []
    # 레코드 값은 바꾸지 않는다 (유형별 값은 맞다)
    rank1 = [r for r in mapped.records if r.supply_type == "일반공급 1순위"]
    assert [(r.supply_count, r.applicant_count) for r in rank1] == [(21, 130)]


# ---------------------------------------------------------------------------
# 스냅샷·fetch·CLI
# ---------------------------------------------------------------------------


def fake_api(general: list[dict], special: list[dict]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        rows = general if request.url.path.endswith("getAPTLttotPblancCmpet") else special
        nid = request.url.params.get("cond[HOUSE_MANAGE_NO::EQ]")
        data = [r for r in rows if nid is None or r["HOUSE_MANAGE_NO"] == nid]
        return httpx.Response(
            200,
            json={
                "currentCount": len(data),
                "matchCount": len(data),
                "page": 1,
                "perPage": 1000,
                "totalCount": len(rows),
                "data": data,
            },
        )

    return httpx.MockTransport(handler)


def test_fetch_by_notice_writes_raw_snapshots_without_key(tmp_path: Path) -> None:
    key = "TOP-SECRET-KEY"
    client = OdcloudClient(
        key,
        http=httpx.Client(transport=fake_api(GENERAL_SAMPLE, [SPECIAL_SAMPLE])),
        sleep=lambda s: None,
    )
    fixed = datetime(2026, 12, 4, 3, 0, tzinfo=UTC)
    pair = api.fetch_by_notice(client, NID, tmp_path, now=lambda: fixed)
    assert pair.general.path == (
        tmp_path / "general" / "notice" / NID / "20261204T030000000000Z.json"
    )
    assert pair.general.rows == GENERAL_SAMPLE  # 원값 그대로 (HOUSE_TY 공백 포함)
    for snap in (pair.general, pair.special):
        assert snap.path is not None
        text = snap.path.read_text(encoding="utf-8")
        assert key not in text
        stored = json.loads(text)
        assert stored["fetched_at"] == "2026-12-04T03:00:00+00:00"
        assert stored["request"]["cond"] == {"HOUSE_MANAGE_NO::EQ": NID}
        assert api.read_snapshot(snap.path) == snap
    assert api.latest_snapshot(tmp_path, api.SPECIAL, NID) == pair.special


def test_partial_fetch_failure_writes_nothing_and_pairs_are_not_mixed(tmp_path: Path) -> None:
    ok = fake_api(GENERAL_SAMPLE, [SPECIAL_SAMPLE])
    first = datetime(2026, 12, 1, tzinfo=UTC)
    with OdcloudClient("k", http=httpx.Client(transport=ok), sleep=lambda s: None) as client:
        old = api.fetch_by_notice(client, NID, tmp_path, now=lambda: first)

    changed = [dict(r, REQ_CNT="999") for r in GENERAL_SAMPLE]
    good = fake_api(changed, [SPECIAL_SAMPLE])

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("getAPTSpsplyReqstStus"):
            return httpx.Response(401, text="unauthorized")
        return good.handle_request(request)

    second = datetime(2026, 12, 2, tzinfo=UTC)
    client = OdcloudClient("k", http=httpx.Client(transport=httpx.MockTransport(flaky)))
    client._sleep = lambda s: None
    with client, pytest.raises(OdcloudError):
        api.fetch_by_notice(client, NID, tmp_path, now=lambda: second)
    # 일반공급도 쓰지 않았다
    assert len(list((tmp_path / "general" / "notice" / NID).glob("*.json"))) == 1

    # 다른 경로로 일반공급만 새 파일이 생겨도(예: 예전 버전이 남긴 것) 짝이 맞는 것만 읽는다
    lone = api.Snapshot(**{**old.general.__dict__, "fetched_at": second.isoformat(), "path": None})
    api.write_snapshot(lone, tmp_path)
    pair = api.latest_pair(tmp_path, NID)
    assert pair is not None
    assert pair.general.fetched_at == pair.special.fetched_at == old.general.fetched_at
    assert api.latest_pair(tmp_path, "2099000001") is None


def test_fetch_all_writes_all_scope(tmp_path: Path) -> None:
    client = OdcloudClient(
        "k", http=httpx.Client(transport=fake_api(GENERAL_SAMPLE, [])), sleep=lambda s: None
    )
    snap = api.fetch_all_general(client, tmp_path)
    assert snap.scope == "all" and snap.house_manage_no is None
    assert snap.path is not None and snap.path.parent == tmp_path / "general" / "all"
    assert len(snap.rows) == 4


def test_snapshot_dir_rejects_path_like_notice_ids(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        api.snapshot_dir(tmp_path, api.GENERAL, "../../etc")


def test_cli_from_snapshots_without_load(tmp_path: Path, capsys) -> None:
    client = OdcloudClient(
        "k",
        http=httpx.Client(transport=fake_api(GENERAL_SAMPLE, [SPECIAL_SAMPLE])),
        sleep=lambda s: None,
    )
    raw_dir = tmp_path / "raw"
    api.fetch_by_notice(client, NID, raw_dir)
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(
        json.dumps({"notice_id": NID, "region": "세종", "notice_date": "2026-07-31"})
        + "\n"
        + json.dumps({"notice_id": "2026000570", "region": "세종", "notice_date": "2026-11-27"})
        + "\n",
        encoding="utf-8",
    )
    code = api.main(
        [
            "--notices-from",
            str(manifest),
            "--raw-dir",
            str(raw_dir),
            "--from-snapshots",
            "--show",
            NID,
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "2026000570: 짝이 맞는 저장된 스냅샷 없음" in out
    assert "일반공급 1순위: 공급 21, 접수 130, 경쟁률 6.19" in out
    assert "기관추천 특별공급: 공급 22, 접수 10" in out
    assert "일반공급 2순위: 공급 없음, 접수 0, 경쟁률 -" in out


def test_cli_load_value_error_exits_2_without_traceback(tmp_path: Path, capsys, monkeypatch):
    from contextlib import contextmanager

    raw_dir = tmp_path / "raw"
    with OdcloudClient(
        "k",
        http=httpx.Client(transport=fake_api(GENERAL_SAMPLE, [SPECIAL_SAMPLE])),
        sleep=lambda s: None,
    ) as client:
        api.fetch_by_notice(client, NID, raw_dir)
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(
        json.dumps({"notice_id": NID, "region": "세종", "notice_date": "2026-07-31"}) + "\n",
        encoding="utf-8",
    )

    @contextmanager
    def fake_connect(url, *, schema=None):
        yield object()

    def boom(conn, mapped, **kwargs):
        raise ValueError("같은 키의 레코드가 여러 개: [...]")

    monkeypatch.setattr(cl, "connect", fake_connect)
    monkeypatch.setattr(cl, "load_and_reconcile", boom)
    args = ["--notices-from", str(manifest), "--raw-dir", str(raw_dir), "--from-snapshots"]
    code = api.main([*args, "--load"])
    assert code == 2
    assert "적재 불가" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# 청약홈 목록 스냅샷(house_manage_no)과 공고일 범위
# ---------------------------------------------------------------------------


def _list_snapshot(path: Path, rows: list[tuple[str, str, str]]) -> Path:
    """collect_applyhome의 list-snapshot-*.jsonl과 같은 모양 (공고 번호가 house_manage_no)."""
    path.write_text(
        "".join(
            json.dumps(
                {
                    "house_manage_no": nid,
                    "pblanc_no": nid,
                    "region": region,
                    "house_type": "민영",
                    "supply_kind": "분양주택",
                    "name": "단지",
                    "notice_date": notice_date,
                },
                ensure_ascii=False,
            )
            + "\n"
            for nid, region, notice_date in rows
        ),
        encoding="utf-8",
    )
    return path


def test_list_snapshot_rows_are_read_as_notice_meta(tmp_path: Path) -> None:
    listing = _list_snapshot(
        tmp_path / "list-snapshot.jsonl",
        [(NID, "세종", "2026-07-31"), ("2025000001", "대전", "2025-12-04")],
    )
    metas, problems = api.load_notice_meta(listing)
    assert problems == []
    assert metas == {NID: SEJONG, "2025000001": api.NoticeMeta("대전", date(2025, 12, 4))}
    assert api.manifest_notice_ids(listing) == [NID, "2025000001"]


def test_select_by_notice_date_is_inclusive_and_reports_unknown_dates() -> None:
    metas = {
        "A": api.NoticeMeta("세종", date(2025, 12, 4)),
        "B": api.NoticeMeta("세종", date(2025, 12, 5)),
        "C": api.NoticeMeta("세종", date(2026, 12, 5)),
        "D": api.NoticeMeta("세종", date(2026, 12, 6)),
    }
    ids = ["A", "B", "C", "D", "X"]
    kept, problems = api.select_by_notice_date(
        ids, metas, since=date(2025, 12, 5), until=date(2026, 12, 5)
    )
    assert kept == ["B", "C"]
    assert problems == ["X: 공고일을 몰라 기간 범위에서 뺌"]
    # 범위가 없으면 그대로 (공고일 없는 공고도 남는다: to_records가 따로 보고한다)
    assert api.select_by_notice_date(ids, metas, since=None, until=None) == (ids, [])


def test_cli_notice_window_skips_out_of_range_notices_without_calling_api(
    tmp_path: Path, capsys
) -> None:
    calls: list[str | None] = []
    transport = fake_api(GENERAL_SAMPLE, [SPECIAL_SAMPLE])

    def counting(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params.get("cond[HOUSE_MANAGE_NO::EQ]"))
        return transport.handle_request(request)

    raw_dir = tmp_path / "raw"
    with OdcloudClient(
        "k", http=httpx.Client(transport=httpx.MockTransport(counting)), sleep=lambda s: None
    ) as client:
        api.fetch_by_notice(client, NID, raw_dir)
    listing = _list_snapshot(
        tmp_path / "list-snapshot.jsonl",
        [(NID, "세종", "2026-07-31"), ("2025000001", "대전", "2025-12-04")],
    )
    code = api.main(
        [
            "--notices-from",
            str(listing),
            "--raw-dir",
            str(raw_dir),
            "--from-snapshots",
            "--since",
            "2025-12-05",
            "--until",
            "2026-12-05",
            "--show",
            NID,
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert "공고일 범위 2025-12-05 ~ 2026-12-05: 공고 1건" in out
    # 범위 밖 공고는 스냅샷을 찾지도 않는다 (없다는 보고도 없음)
    assert "2025000001" not in out
    assert "일반공급 1순위: 공급 21, 접수 130, 경쟁률 6.19" in out
    assert set(calls) == {NID}


def test_cli_rejects_reversed_window(tmp_path: Path) -> None:
    listing = _list_snapshot(tmp_path / "l.jsonl", [(NID, "세종", "2026-07-31")])
    with pytest.raises(SystemExit):
        api.main(["--notices-from", str(listing), "--since", "2026-12-05", "--until", "2025-12-05"])


def test_show_table_has_no_ratio_without_applicant_counts() -> None:
    def rec(housing_type: str, applicants: int | None) -> CompetitionRecord:
        return CompetitionRecord(
            notice_id=NID,
            region="세종",
            notice_date=date(2026, 7, 31),
            supply_type="신혼부부 특별공급",
            housing_type=housing_type,
            supply_count=10,
            applicant_count=applicants,
            aggregation_unit=api.AGGREGATION_UNIT,
        )

    lines = api._notice_table([rec("059A", 30), rec("084A", None)], NID)
    assert lines[0] == "  신혼부부 특별공급: 공급 20, 접수 없음, 경쟁률 -"
