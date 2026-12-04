"""트랙 연결 테스트: 각 트랙의 실제 구현을 이어 공용 필드가 끝까지 흐르는지 본다.

단위(가짜는 공고 근거 도구와 데이터 기준일 도구뿐):
- 분석 트랙의 CompetitionService / CommuteService를 메모리 데이터 위에서 돌려 에이전트
  그래프와 API에 그대로 꽂는다.
통합(@pytest.mark.integration, PostgreSQL 필요):
- ingest(청킹·검증·정정 버전) → store(적재·게시) → store.retrieval 검색 → 에이전트 카드.

테스트 데이터(손으로 계산한 기대값, 기준일 2026-12-01)
- 경쟁률(신혼부부 특별공급):
  세종 N-SJ-1 공급 40·접수 200 (비교 가능 1건 < 기준 3건 → 유사 지역 확장)
  세종 N-SJ-2 집계 단위가 'complex' → 제외
  대전 N-DJ-1 공급 60·접수 180, N-DJ-2 공급 20·접수 30
  부산 N-BS-1 공급 100·접수 900 (지표가 세종과 멀어 확장 1곳에는 안 들어감)
  같은 공고의 '일반공급 1순위' 행은 비교 대상이 아니라 합계에 들어가지 않는다.
  → 세종+대전: 총공급 120, 총접수 410, 종합 410 ÷ 120
- 통근: 노선 B1 상행 S1(1) → S2(2) → S3(3) → S4(4)
  C-101(세종) 근처 S1, 정부세종청사 근처 S4 → 승차 1 < 하차 4 직행
  C-102(세종) 근처 S4만 → 같은 정류장 승·하차라 후보 아님
  C-201(대전) 근처 S2 → 지역 조건(세종) 밖
- 통근(정류장 순서 자료 없음): 좌표 직선거리로 대체. 세종 단지만, 가까운 순.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest
from fastapi.testclient import TestClient

from housing_rag.agent.cards import CommuteCard, CompetitionCard, NoticeChecklistCard
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import FakeDataVersionTool, FakeEvidenceTool
from housing_rag.agent.graph import AgentSettings, AskGraph
from housing_rag.analytics.commute import Coord, haversine_m
from housing_rag.analytics.tools import (
    CommuteService,
    CompetitionService,
    InMemoryCommuteGraph,
    InMemoryCompetitionData,
)
from housing_rag.api.app import create_app
from housing_rag.domain import (
    META_REGION,
    BlockKind,
    CardStatus,
    Citation,
    CommuteTool,
    CompetitionRecord,
    CompetitionResult,
    CompetitionTool,
    DataVersionTool,
    DocumentKind,
    NoticeEvidenceTool,
    ParsedBlock,
    QueryConditions,
    RegionStats,
    RouteStop,
    SourceDocument,
)

REPRESENTATIVE = (
    "세종에서 신혼부부 특별공급을 알아보고 있어. 배우자가 육아휴직 중인데 무엇을 확인해야 해? "
    "세종의 경쟁률 자료가 적으면 비슷한 지역도 비교해줘. 직장은 정부세종청사 근처야."
)
TODAY = date(2026, 12, 1)
DATA_AS_OF = date(2026, 11, 30)  # 마지막 게시 배치의 기준일 (가짜 DataVersionTool)
NEWLYWED = "신혼부부 특별공급"
SETTINGS = AgentSettings(tool_timeout_s=2.0, extractor_timeout_s=2.0, request_budget_s=5.0)

# 정정공고(v2)로 바뀐 문구 / 원공고 문구(v2에서도 유효, 두 쪽에 걸침)
GENERAL = Citation(
    "N-SJ-1",
    "N-SJ-1-corr1",
    2,
    7,
    "Ⅲ-2",
    "신혼부부 특별공급 신청자격",
    valid_from_version=2,
    document_kind=DocumentKind.CORRECTION,
)
INCOME = Citation(
    "N-SJ-1",
    "N-SJ-1-orig",
    2,
    12,
    "Ⅳ-1",
    "휴직자는 휴직 전 소득 증빙",
    end_page=13,
    valid_from_version=1,
    document_kind=DocumentKind.ORIGINAL,
)


def _rec(
    notice_id: str,
    region: str,
    supply: int | None,
    applicants: int | None,
    *,
    supply_type: str = NEWLYWED,
    housing_type: str = "084.9800A",
    unit: str = "housing_type",
    notice_date: date = date(2025, 6, 1),
) -> CompetitionRecord:
    return CompetitionRecord(
        notice_id, region, notice_date, supply_type, housing_type, supply, applicants, unit
    )


RECORDS = [
    _rec("N-SJ-1", "세종", 30, 150),
    _rec("N-SJ-1", "세종", 10, 50, housing_type="059.9900A"),
    _rec("N-SJ-1", "세종", 200, 4000, supply_type="일반공급 1순위"),
    _rec("N-SJ-2", "세종", 50, 100, unit="complex"),
    _rec("N-DJ-1", "대전", 60, 180, notice_date=date(2024, 3, 1)),
    _rec("N-DJ-2", "대전", 20, 30, notice_date=date(2025, 9, 1)),
    _rec("N-BS-1", "부산", 100, 900),
    # 기준일 이후 공고: 미래 정보라 보지 않는다.
    _rec("N-SJ-9", "세종", 10, 999, notice_date=date(2026, 12, 15)),
]
STATS = [
    RegionStats("세종", date(2025, 12, 31), 390_000, 150_000, 8_000, 0.70),
    RegionStats("대전", date(2025, 12, 31), 1_440_000, 620_000, -5_000, 0.65),
    RegionStats("부산", date(2025, 12, 31), 3_290_000, 1_430_000, -20_000, 0.40),
    RegionStats("서울", date(2025, 12, 31), 9_390_000, 4_100_000, -40_000, 0.95),
]

ROUTE = [RouteStop("B1", "상행", f"S{i}", i) for i in range(1, 5)]
COMPLEX_STOPS = {"C-101": ["S1"], "C-102": ["S4"], "C-201": ["S2"]}
COMPLEX_REGIONS = {"C-101": "세종", "C-102": "세종", "C-201": "대전"}

# 직선거리 대체용 좌표 (위도, 경도)
GOV_COMPLEX: Coord = (36.5040, 127.2650)
COMPLEX_COORDS: dict[str, Coord] = {
    "C-101": (36.4800, 127.2890),
    "C-102": (36.5100, 127.2600),
    "C-201": (36.3500, 127.3850),
}


class InMemoryCoordinates:
    """analytics.tools.CoordinateSource 구현 (테스트용)."""

    def complex_coords(self, region: str | None) -> Mapping[str, Coord]:
        return {
            cid: coord
            for cid, coord in COMPLEX_COORDS.items()
            if region is None or COMPLEX_REGIONS[cid] == region
        }

    def destination_coord(self, destination: str) -> Coord | None:
        return GOV_COMPLEX if destination == "정부세종청사" else None


def competition_service() -> CompetitionService:
    data = InMemoryCompetitionData(RECORDS, STATS)
    return CompetitionService(
        data, data, raw_source=data, today=lambda: TODAY, max_expansion_regions=1
    )


def commute_service(*, stop_order: bool = True) -> CommuteService:
    graph = InMemoryCommuteGraph(
        complex_stops=COMPLEX_STOPS,
        destination_stops={"정부세종청사": ["S4"]},
        route_stops=ROUTE if stop_order else [],  # 비면 StopOrderUnavailable → 직선거리
        complex_regions=COMPLEX_REGIONS,
    )
    return CommuteService(graph, coordinates=InMemoryCoordinates())


def build_graph(
    evidence: NoticeEvidenceTool,
    *,
    competition: CompetitionTool | None = None,
    commute: CommuteTool | None = None,
    data_version: DataVersionTool | None = None,
) -> AskGraph:
    return AskGraph(
        extractor=RuleBasedExtractor(today=lambda: TODAY),
        evidence=evidence,
        competition=competition or competition_service(),
        commute=commute or commute_service(),
        settings=SETTINGS,
        data_version=data_version,
    )


def test_real_implementations_satisfy_domain_protocols() -> None:
    competition_tool: CompetitionTool = competition_service()
    commute_tool: CommuteTool = commute_service()
    data_version_tool: DataVersionTool = FakeDataVersionTool(DATA_AS_OF)
    assert callable(competition_tool.compare)
    assert callable(commute_tool.recommend)
    assert callable(data_version_tool.data_as_of)


@pytest.mark.asyncio
async def test_representative_question_returns_three_cards_with_shared_fields() -> None:
    evidence = FakeEvidenceTool(by_keyword={"소득": [INCOME]}, default=[GENERAL])
    graph = build_graph(evidence, data_version=FakeDataVersionTool(DATA_AS_OF))
    try:
        result = await graph.run(REPRESENTATIVE)
    finally:
        graph.close()

    assert result.status == "ok"
    assert all(r.ok for r in result.tools_called), result.tools_called
    assert [c.kind for c in result.cards] == ["notice_checklist", "competition", "commute"]
    checklist, competition, commute = result.cards
    assert all(c.status is CardStatus.OK for c in result.cards)

    # 데이터 기준일: DataVersionTool → AskResult
    assert result.data_as_of == DATA_AS_OF
    assert "data_as_of" in [r.tool for r in result.tools_called]

    # 신청 전 확인 항목: 인용의 유효 시작 버전·문서 종류·쪽 범위가 카드까지 온다
    assert isinstance(checklist, NoticeChecklistCard)
    assert len(evidence.queries) == 2
    [general] = checklist.evidence
    assert (general.page, general.end_page, general.page_label) == (7, None, "7쪽")
    assert (general.valid_from_version, general.document_kind) == (2, DocumentKind.CORRECTION)
    assert general.applied_version_label == "정정공고 v2 문구, 현재 게시 버전 v2 기준"
    [income] = checklist.income_proof_evidence
    assert (income.page, income.end_page, income.page_label) == (12, 13, "12~13쪽")
    assert (income.valid_from_version, income.document_kind) == (1, DocumentKind.ORIGINAL)
    assert income.applied_version_label == "원공고 문구, 현재 게시 버전 v2 기준"

    # 경쟁률: 세종 표본 부족 → 대전으로 확장, 총접수 ÷ 총공급.
    # 공고별 모집·접수 건수와 기준일은 분석 트랙 결과(per_notice_counts, as_of)에서 온다.
    assert isinstance(competition, CompetitionCard)
    assert competition.regions == ["세종", "대전"]
    assert competition.expansion_reason and "세종" in competition.expansion_reason
    assert [
        (n.notice_id, n.supply_count, n.applicant_count) for n in competition.compared_notices
    ] == [("N-DJ-1", 60, 180), ("N-SJ-1", 40, 200), ("N-DJ-2", 20, 30)]
    for n in competition.compared_notices:
        assert n.ratio == pytest.approx(n.applicant_count / n.supply_count)
    assert competition.total_supply == 120
    assert competition.total_applicants == 410
    assert competition.aggregate_ratio == pytest.approx(410 / 120)
    assert competition.sample_size == 3
    assert [e.notice_id for e in competition.exclusions] == ["N-SJ-2"]
    assert competition.as_of == TODAY

    # 통근: 세종 단지 중 직행 후보만, 승차 순서 < 하차 순서. 노선 후보에는 거리가 없다.
    assert isinstance(commute, CommuteCard)
    assert commute.destination == "정부세종청사"
    [candidate] = commute.candidates
    assert (candidate.complex_id, candidate.board_seq, candidate.alight_seq) == ("C-101", 1, 4)
    assert (candidate.distance_kind, candidate.distance_label) == ("route", "노선 경로")
    assert candidate.distance_m is None
    assert commute.childcare_facilities is None


def test_competition_service_result_matches_card_contract() -> None:
    """분석 트랙이 채운 공고별 건수가 총계와 맞는다 (에이전트 검증이 기대하는 계약)."""
    conditions = QueryConditions(region="세종", supply_types=(NEWLYWED,), wants_competition=True)
    result: CompetitionResult = competition_service().compare(conditions)
    assert set(result.per_notice_counts) == set(result.included_notice_ids)
    assert sum(c.supply for c in result.per_notice_counts.values()) == result.total_supply
    assert sum(c.applicants for c in result.per_notice_counts.values()) == result.total_applicants
    assert result.as_of == TODAY


@pytest.mark.asyncio
async def test_straight_line_fallback_reaches_commute_card_with_distance() -> None:
    graph = build_graph(
        FakeEvidenceTool(default=[GENERAL]), commute=commute_service(stop_order=False)
    )
    try:
        result = await graph.run("세종 단지 중 직장은 정부세종청사 근처야. 통근하기 좋은 곳 알려줘")
    finally:
        graph.close()

    commute = next(c for c in result.cards if c.kind == "commute")
    assert isinstance(commute, CommuteCard)
    assert commute.status is CardStatus.OK
    # 세종 단지만(C-201 대전 제외), 가까운 순. 노선·정류장 필드는 비고 직선거리만 있다.
    expected = sorted(
        (round(haversine_m(COMPLEX_COORDS[cid], GOV_COMPLEX)), cid) for cid in ("C-101", "C-102")
    )
    assert [(c.complex_id, c.distance_m) for c in commute.candidates] == [
        (cid, float(d)) for d, cid in expected
    ]
    for c in commute.candidates:
        assert (c.distance_kind, c.distance_label) == ("straight_line", "직선거리")
        assert c.distance_m is not None and c.distance_m > 0
        assert c.route_id is None and c.board_stop_id is None and c.board_seq is None


def test_api_response_carries_shared_fields() -> None:
    graph = build_graph(
        FakeEvidenceTool(by_keyword={"소득": [INCOME]}, default=[GENERAL]),
        commute=commute_service(stop_order=False),
        data_version=FakeDataVersionTool(DATA_AS_OF),
    )
    try:
        with TestClient(create_app(lambda: graph)) as client:
            response = client.post("/api/ask", json={"question": REPRESENTATIVE})
    finally:
        graph.close()

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["data_as_of"] == "2026-11-30"
    cards = {c["kind"]: c for c in body["cards"]}

    income = cards["notice_checklist"]["income_proof_evidence"][0]
    assert (income["end_page"], income["page_label"]) == (13, "12~13쪽")
    assert (income["valid_from_version"], income["document_kind"]) == (1, "original")
    general = cards["notice_checklist"]["evidence"][0]
    assert (general["valid_from_version"], general["document_kind"]) == (2, "correction")

    competition = cards["competition"]
    assert competition["as_of"] == "2026-12-01"
    assert {
        n["notice_id"]: (n["supply_count"], n["applicant_count"])
        for n in competition["compared_notices"]
    } == {"N-DJ-1": (60, 180), "N-SJ-1": (40, 200), "N-DJ-2": (20, 30)}

    candidates = cards["commute"]["candidates"]
    assert candidates and all(c["distance_label"] == "직선거리" for c in candidates)
    assert all(isinstance(c["distance_m"], float) and c["distance_m"] > 0 for c in candidates)


# ---------------------------------------------------------------------------
# 통합: ingest → store 게시 → 검색 → 카드 (PostgreSQL 필요)
# ---------------------------------------------------------------------------

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"
KST = timezone(timedelta(hours=9))
NOTICE = "N-SJ-7"
ORIG_DOC = "N-SJ-7-orig"
CORR_DOC = "N-SJ-7-corr1"
ELIGIBILITY_ITEM = "Ⅲ-2"  # 정정되지 않는 항목 (원공고 7~8쪽)
INCOME_ITEM = "Ⅳ-1"  # 정정공고가 교체하는 항목


def _source(document_id: str, kind: DocumentKind, collected: datetime) -> SourceDocument:
    return SourceDocument(
        notice_id=NOTICE,
        document_id=document_id,
        kind=kind,
        source_url=f"https://example.invalid/{document_id}.pdf",
        source_name="청약홈",
        base_date=collected.date(),
        collected_at=collected,
        checksum=f"sha-{document_id}",
        path=f"/snapshots/{document_id}.pdf",
        corrects_document_id=ORIG_DOC if kind is DocumentKind.CORRECTION else None,
    )


def _block(document_id: str, page: int, item_no: str, heading: str, text: str, **kw: Any):
    return ParsedBlock(document_id, page, BlockKind.TEXT, item_no, heading, text, **kw)


@pytest.fixture
def pg_factory() -> Iterator[Any]:
    """테스트 전용 스키마. 호출마다 새 연결을 주는 conn_factory를 돌려준다.

    에이전트는 도구를 여러 스레드에서 동시에 부르므로 연결 하나를 나눠 쓰지 않는다.
    """
    psycopg = pytest.importorskip("psycopg")
    url = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    try:
        admin = psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL 연결 실패 ({exc.__class__.__name__}): docker compose up -d")
    admin.execute("CREATE EXTENSION IF NOT EXISTS vector")
    schema = f"test_wiring_{uuid.uuid4().hex[:10]}"
    admin.execute(f"CREATE SCHEMA {schema}")

    @contextmanager
    def factory() -> Iterator[Any]:
        conn = psycopg.connect(
            url, autocommit=True, connect_timeout=5, options=f"-c search_path={schema},public"
        )
        try:
            yield conn
        finally:
            conn.close()

    try:
        yield factory
    finally:
        admin.execute(f"DROP SCHEMA {schema} CASCADE")
        admin.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_correction_flows_from_ingest_through_store_to_cards(pg_factory) -> None:
    from housing_rag.ingest.versioning import CorrectionAction, CorrectionMapping
    from housing_rag.store import repository as repo
    from housing_rag.store.embedding import HashingEmbedder
    from housing_rag.store.retrieval import HybridNoticeSearch
    from housing_rag.wiring import load_correction, load_original, published_chunk_versions

    embedder = HashingEmbedder(16)
    factory: Any = pg_factory
    metadata = {META_REGION: "세종특별자치시"}

    original = _source(ORIG_DOC, DocumentKind.ORIGINAL, datetime(2026, 11, 2, 9, 0, tzinfo=KST))
    original_blocks = [
        _block(
            ORIG_DOC,
            7,
            ELIGIBILITY_ITEM,
            "신청자격",
            "신혼부부 특별공급 신청자격: 혼인 기간 7년 이내 무주택 세대구성원",
            end_page=8,
        ),
        _block(
            ORIG_DOC,
            12,
            INCOME_ITEM,
            "소득 기준",
            "소득 기준: 도시근로자 월평균 소득 120% 이하. 휴직자는 휴직 전 소득 증빙 서류 제출",
        ),
    ]
    correction = _source(
        CORR_DOC, DocumentKind.CORRECTION, datetime(2026, 11, 30, 9, 0, tzinfo=KST)
    )
    correction_blocks = [
        _block(
            CORR_DOC,
            2,
            INCOME_ITEM,
            "소득 기준",
            "소득 기준: 도시근로자 월평균 소득 140% 이하. 휴직자는 휴직 전 소득 증빙 서류 제출",
        ),
    ]
    mappings = [CorrectionMapping(INCOME_ITEM, CorrectionAction.REPLACE, "소득 기준 완화")]

    with factory() as conn:
        repo.apply_migrations(conn, embedder.dimension)
        loaded = load_original(conn, original, original_blocks, embedder, notice_metadata=metadata)
        assert loaded.published, loaded.reason
        assert (loaded.notice_version, loaded.chunks_written) == (1, 2)

        corrected = load_correction(
            conn, correction, correction_blocks, mappings, embedder, notice_metadata=metadata
        )
        assert corrected.published, corrected.reason
        assert (corrected.notice_version, corrected.chunks_written) == (2, 1)
        assert corrected.closed_chunks == 1

        # 닫힌 원공고 소득 항목은 정정공고 문서가 닫았다고 기록된다
        history = published_chunk_versions(conn, NOTICE)
        closed = [v for v in history if v.valid_to_version is not None]
        assert [(v.chunk.document_id, v.chunk.item_no, v.valid_to_version) for v in closed] == [
            (ORIG_DOC, INCOME_ITEM, 2)
        ]
        assert closed[0].closed_by_document_id == CORR_DOC

        # 같은 정정공고를 다시 적재해도 아무것도 바꾸지 않는다
        again = load_correction(
            conn, correction, correction_blocks, mappings, embedder, notice_metadata=metadata
        )
        assert again.already_applied and not again.published
        assert len(published_chunk_versions(conn, NOTICE)) == len(history)

    # 검색: 교체된 항목은 정정공고에서, 바뀌지 않은 항목은 원공고에서 인용 (둘 다 v2 기준)
    search = HybridNoticeSearch(factory, embedder)
    cited = {
        c.item_no: c
        for c in search.search("소득 기준 신청자격", QueryConditions(region="세종"), k=5)
    }
    assert set(cited) == {ELIGIBILITY_ITEM, INCOME_ITEM}
    income = cited[INCOME_ITEM]
    assert "140%" in income.quote
    assert (income.document_id, income.document_kind, income.valid_from_version) == (
        CORR_DOC,
        DocumentKind.CORRECTION,
        2,
    )
    assert (income.notice_version, income.page, income.end_page) == (2, 2, None)
    eligibility = cited[ELIGIBILITY_ITEM]
    assert (eligibility.document_id, eligibility.document_kind, eligibility.valid_from_version) == (
        ORIG_DOC,
        DocumentKind.ORIGINAL,
        1,
    )
    assert (eligibility.notice_version, eligibility.page, eligibility.end_page) == (2, 7, 8)

    # 에이전트: 실제 검색 도구와 게시본 기준일(PublishedDataVersion)을 그대로 꽂는다
    graph = AskGraph(
        extractor=RuleBasedExtractor(today=lambda: TODAY),
        evidence=search,
        competition=competition_service(),
        commute=commute_service(),
        settings=SETTINGS,
        data_version=repo.PublishedDataVersion(factory),
    )
    try:
        result = await graph.run(
            "세종 신혼부부 특별공급 신청 전에 확인할 것? 배우자가 육아휴직 중이야"
        )
    finally:
        graph.close()

    assert result.data_as_of == date(2026, 11, 30)  # 마지막 게시 배치(정정공고 수집일)
    checklist = result.cards[0]
    assert isinstance(checklist, NoticeChecklistCard)
    assert checklist.status is CardStatus.OK
    items = {e.item_no: e for e in [*checklist.evidence, *checklist.income_proof_evidence]}
    assert items[INCOME_ITEM].applied_version_label == "정정공고 v2 문구, 현재 게시 버전 v2 기준"
    assert items[INCOME_ITEM].document_id == CORR_DOC
    assert items[ELIGIBILITY_ITEM].applied_version_label == "원공고 문구, 현재 게시 버전 v2 기준"
    assert items[ELIGIBILITY_ITEM].page_label == "7~8쪽"
    assert all("120%" not in e.quote for e in items.values())


# ---------------------------------------------------------------------------
# 통합: DELETE 항목이 있는 정정공고 (삭제 닫기)
#
# 원공고(v1, 11/2 수집): Ⅲ-2 신청자격(7~8쪽), Ⅳ-1 소득 기준 120%(12쪽), Ⅴ-3 다자녀 가점(15쪽)
# - 삭제만 있는 정정공고(11/20 수집): Ⅴ-3 삭제 → v2. 새 청크 0건, 닫힘 1건(삭제 1건).
#   Ⅲ-2·Ⅳ-1은 원공고 청크(valid_from 1)가 v2 기준으로 인용되고 Ⅴ-3은 검색에서 빠진다.
#   데이터 기준일은 11/20. 다시 적재하면 already_applied(행·버전 그대로).
#   그다음 Ⅳ-1 교체 정정공고는 v3 (삭제로 닫힌 버전까지 보고 최신 버전을 안다).
# - 교체+삭제 정정공고(11/30 수집): Ⅳ-1 교체(140%), Ⅴ-3 삭제 → v2. 새 청크 1건, 닫힘 2건
#   (삭제 1건). Ⅳ-1은 정정공고(valid_from 2), Ⅲ-2는 원공고(valid_from 1), Ⅴ-3 없음.
# ---------------------------------------------------------------------------

BONUS_ITEM = "Ⅴ-3"  # 정정공고가 삭제하는 항목
DELETE_QUERY = "소득 기준 신청자격 다자녀 가점"


def _three_item_original() -> tuple[SourceDocument, list[ParsedBlock]]:
    original = _source(ORIG_DOC, DocumentKind.ORIGINAL, datetime(2026, 11, 2, 9, 0, tzinfo=KST))
    blocks = [
        _block(
            ORIG_DOC,
            7,
            ELIGIBILITY_ITEM,
            "신청자격",
            "신혼부부 특별공급 신청자격: 혼인 기간 7년 이내 무주택 세대구성원",
            end_page=8,
        ),
        _block(
            ORIG_DOC,
            12,
            INCOME_ITEM,
            "소득 기준",
            "소득 기준: 도시근로자 월평균 소득 120% 이하. 휴직자는 휴직 전 소득 증빙 서류 제출",
        ),
        _block(ORIG_DOC, 15, BONUS_ITEM, "다자녀 가점", "다자녀 가점: 미성년 자녀 3명 이상 가점"),
    ]
    return original, blocks


def _cited(factory: Any) -> dict[str, Citation]:
    from housing_rag.store.embedding import HashingEmbedder
    from housing_rag.store.retrieval import HybridNoticeSearch

    search = HybridNoticeSearch(factory, HashingEmbedder(16))
    return {c.item_no: c for c in search.search(DELETE_QUERY, QueryConditions(region="세종"), k=10)}


def _notice_state(conn: Any) -> tuple[int, int, str | None]:
    """(chunks 행 수, 공고 게시 버전, 서비스 배치)."""
    rows = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    version = conn.execute(
        "SELECT published_version FROM notices WHERE notice_id = %s", (NOTICE,)
    ).fetchone()[0]
    serving = conn.execute("SELECT batch_id FROM serving_pointer WHERE id = 1").fetchone()[0]
    return rows, version, serving


@pytest.mark.integration
def test_delete_only_correction_publishes_next_version(pg_factory) -> None:
    from housing_rag.ingest.versioning import CorrectionAction, CorrectionMapping
    from housing_rag.store import repository as repo
    from housing_rag.store.embedding import HashingEmbedder
    from housing_rag.wiring import load_correction, load_original, published_chunk_versions

    embedder = HashingEmbedder(16)
    factory: Any = pg_factory
    metadata = {META_REGION: "세종특별자치시"}
    original, original_blocks = _three_item_original()
    delete_doc_id = "N-SJ-7-corr-del"
    deletion = _source(
        delete_doc_id, DocumentKind.CORRECTION, datetime(2026, 11, 20, 9, 0, tzinfo=KST)
    )
    delete_mappings = [CorrectionMapping(BONUS_ITEM, CorrectionAction.DELETE, "가점 항목 삭제")]

    with factory() as conn:
        repo.apply_migrations(conn, embedder.dimension)
        loaded = load_original(conn, original, original_blocks, embedder, notice_metadata=metadata)
        assert loaded.published, loaded.reason
        assert (loaded.notice_version, loaded.chunks_written) == (1, 3)
        assert repo.published_data_as_of(conn) == date(2026, 11, 2)

        # 삭제만 있는 정정공고: 정정 청크가 없어도 '청크 0건' 검증에 걸리지 않는다
        corrected = load_correction(
            conn, deletion, [], delete_mappings, embedder, notice_metadata=metadata
        )
        assert corrected.published, corrected.reason
        assert (corrected.notice_version, corrected.chunks_written) == (2, 0)
        assert (corrected.closed_chunks, corrected.deleted_chunks) == (1, 1)
        assert corrected.correction is not None
        assert corrected.correction.deleted_items == (BONUS_ITEM,)

        history = published_chunk_versions(conn, NOTICE)
        closed = [v for v in history if v.valid_to_version is not None]
        assert [
            (v.chunk.document_id, v.chunk.item_no, v.valid_to_version, v.closed_by_document_id)
            for v in closed
        ] == [(ORIG_DOC, BONUS_ITEM, 2, delete_doc_id)]
        assert repo.notice_version_statuses(conn, NOTICE) == {1: "published", 2: "published"}
        # 데이터 기준일은 삭제 정정공고의 수집일로 넘어간다
        assert repo.published_data_as_of(conn) == date(2026, 11, 20)
        state = _notice_state(conn)
        assert state == (3, 2, corrected.batch_id)

        # 다시 적재: 이미 반영됨. 행도 게시 버전도 서비스 배치도 그대로
        again = load_correction(
            conn, deletion, [], delete_mappings, embedder, notice_metadata=metadata
        )
        assert again.already_applied and not again.published
        assert again.notice_version == 2
        assert _notice_state(conn) == state
        assert published_chunk_versions(conn, NOTICE) == history

    # 검색: 삭제된 항목은 빠지고 나머지는 원공고 문구가 v2 기준으로 인용된다
    cited = _cited(factory)
    assert set(cited) == {ELIGIBILITY_ITEM, INCOME_ITEM}
    for item in (ELIGIBILITY_ITEM, INCOME_ITEM):
        c = cited[item]
        assert (c.document_id, c.document_kind, c.valid_from_version, c.notice_version) == (
            ORIG_DOC,
            DocumentKind.ORIGINAL,
            1,
            2,
        )
    assert "120%" in cited[INCOME_ITEM].quote
    assert (cited[ELIGIBILITY_ITEM].page, cited[ELIGIBILITY_ITEM].end_page) == (7, 8)

    # 다음 정정공고(교체)는 v3: 삭제로 닫힌 v2까지 보고 최신 버전을 안다
    replace_doc_id = "N-SJ-7-corr2"
    replacement = _source(
        replace_doc_id, DocumentKind.CORRECTION, datetime(2026, 11, 25, 9, 0, tzinfo=KST)
    )
    replace_blocks = [
        _block(replace_doc_id, 3, INCOME_ITEM, "소득 기준", "소득 기준: 월평균 소득 140% 이하"),
    ]
    with factory() as conn:
        # REPLACE가 있는데 청크가 없으면 여전히 '청크 0건'으로 게시하지 않는다
        missing = load_correction(
            conn,
            replacement,
            [],
            [CorrectionMapping(INCOME_ITEM, CorrectionAction.REPLACE)],
            embedder,
            notice_metadata=metadata,
        )
        assert not missing.published and missing.reason == "validation: zero_chunks"

        third = load_correction(
            conn,
            replacement,
            replace_blocks,
            [CorrectionMapping(INCOME_ITEM, CorrectionAction.REPLACE)],
            embedder,
            notice_metadata=metadata,
        )
        assert third.published, third.reason
        assert (third.notice_version, third.closed_chunks, third.deleted_chunks) == (3, 1, 0)
        assert _notice_state(conn)[1] == 3
    cited = _cited(factory)
    assert set(cited) == {ELIGIBILITY_ITEM, INCOME_ITEM}
    assert (cited[INCOME_ITEM].document_id, cited[INCOME_ITEM].valid_from_version) == (
        replace_doc_id,
        3,
    )
    assert (cited[ELIGIBILITY_ITEM].valid_from_version, cited[ELIGIBILITY_ITEM].notice_version) == (
        1,
        3,
    )


@pytest.mark.integration
def test_mixed_replace_and_delete_correction(pg_factory) -> None:
    from housing_rag.ingest.versioning import CorrectionAction, CorrectionMapping
    from housing_rag.store import repository as repo
    from housing_rag.store.embedding import HashingEmbedder
    from housing_rag.wiring import load_correction, load_original, published_chunk_versions

    embedder = HashingEmbedder(16)
    factory: Any = pg_factory
    metadata = {META_REGION: "세종특별자치시"}
    original, original_blocks = _three_item_original()
    correction = _source(
        CORR_DOC, DocumentKind.CORRECTION, datetime(2026, 11, 30, 9, 0, tzinfo=KST)
    )
    blocks = [
        _block(
            CORR_DOC, 2, INCOME_ITEM, "소득 기준", "소득 기준: 도시근로자 월평균 소득 140% 이하"
        ),
    ]
    mappings = [
        CorrectionMapping(INCOME_ITEM, CorrectionAction.REPLACE, "소득 기준 완화"),
        CorrectionMapping(BONUS_ITEM, CorrectionAction.DELETE, "가점 항목 삭제"),
    ]

    with factory() as conn:
        repo.apply_migrations(conn, embedder.dimension)
        assert load_original(
            conn, original, original_blocks, embedder, notice_metadata=metadata
        ).published
        corrected = load_correction(
            conn, correction, blocks, mappings, embedder, notice_metadata=metadata
        )
        assert corrected.published, corrected.reason
        assert (corrected.notice_version, corrected.chunks_written) == (2, 1)
        assert (corrected.closed_chunks, corrected.deleted_chunks) == (2, 1)
        assert repo.published_data_as_of(conn) == date(2026, 11, 30)

        history = published_chunk_versions(conn, NOTICE)
        closed = sorted(
            (v.chunk.item_no, v.valid_to_version, v.closed_by_document_id)
            for v in history
            if v.valid_to_version is not None
        )
        assert closed == [(INCOME_ITEM, 2, CORR_DOC), (BONUS_ITEM, 2, CORR_DOC)]
        state = _notice_state(conn)
        assert state == (4, 2, corrected.batch_id)

        again = load_correction(
            conn, correction, blocks, mappings, embedder, notice_metadata=metadata
        )
        assert again.already_applied and not again.published and again.notice_version == 2
        assert _notice_state(conn) == state

    cited = _cited(factory)
    assert set(cited) == {ELIGIBILITY_ITEM, INCOME_ITEM}
    income = cited[INCOME_ITEM]
    assert "140%" in income.quote
    assert (income.document_id, income.document_kind, income.valid_from_version) == (
        CORR_DOC,
        DocumentKind.CORRECTION,
        2,
    )
    eligibility = cited[ELIGIBILITY_ITEM]
    assert (eligibility.document_id, eligibility.valid_from_version) == (ORIG_DOC, 1)
    assert eligibility.notice_version == 2
