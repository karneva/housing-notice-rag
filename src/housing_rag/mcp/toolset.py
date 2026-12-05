"""MCP 서버가 부르는 도구 묶음 팩토리. MCP SDK 없이 import 된다.

도구는 domain의 Protocol(NoticeEvidenceTool / CompetitionTool / CommuteTool / DataVersionTool)만
따르면 된다. 에이전트(agent.graph)와 같은 구현을 쓴다.

- demo: DATABASE_URL이 없을 때. agent.fakes의 가짜 근거·기준일 도구와, 메모리 데모 기록 위의
  analytics 서비스(경쟁률 집계·유사 지역 확장·직행 노선 탐색 로직은 실제와 같다). 모든 출력에
  data_source='demo'가 붙는다.
- postgres: DB 주소가 있을 때. API와 같은 조립 부품(composition)을 쓴다.
  - DB 주소: composition.select_database (HOUSING_RAG_DATABASE=auto면 NEON_DATABASE_URL →
    DATABASE_URL, neon/local이면 그 하나). 설정 값 검사도 composition.ServingConfig 그대로.
  - 연결: composition.PostgresPool (작은 풀, 연결 실패 뒤 PG_RETRY_AFTER_S 동안 바로 실패) +
    새 연결마다 statement_timeout (MCP 도구 제한 시간 안).
  - 경쟁률: composition.PostgresCompetitionTool (PostgreSQL 공고 요약 + 지역 지표).
  - 근거: store.retrieval.HybridNoticeSearch, 만들기 실패는 composition.LazyEvidenceTool이 비밀값을
    지운 뒤에만 로그에 남긴다. 기준일: store.repository.PublishedDataVersion.
  - 통근: NEO4J_URI가 있으면 composition.Neo4jCommuteTool (통근지 사전, 연결·인증 실패 쿨다운),
    없으면 not_configured.
- 통근지는 두 백엔드 모두 analytics.commute.DEFAULT_GAZETTEER(에이전트·적재와 같은 사전)로
  표준 이름으로 바꾼다('세종청사' → 정부세종청사). 사전에 없는 곳은 아는 통근지 목록과 함께
  needs_info로 되묻는다.

연결·임베더·Neo4j 드라이버는 첫 호출 때 만든다. 그래야 키가 없거나 Neo4j가 꺼져 있어도 다른 도구는
뜨고, 그 도구만 temporary_failure로 답한다. 임베딩 API의 제한 시간·재시도는 MCP 도구 제한 시간
안으로 줄인다(시간 초과로 버려진 워커 스레드가 유료 호출을 오래 붙잡지 않게). 비밀값(DB 비밀번호,
API 키)은 로그·출력에 남기지 않는다(서버 main이 composition.guard_log_handlers로 로그 필터를 단다).
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Any, Literal

from housing_rag.agent.fakes import FakeDataVersionTool, FakeEvidenceTool
from housing_rag.analytics.commute import DEFAULT_GAZETTEER
from housing_rag.analytics.tools import (
    CommuteService,
    CompetitionService,
    InMemoryCommuteGraph,
    InMemoryCompetitionData,
)
from housing_rag.composition import (  # API와 같은 조립 부품
    CommuteCoolingDown as CommuteCoolingDown,  # 이 모듈 이름으로도 쓰던 쿨다운 예외 (재노출)
)
from housing_rag.composition import (
    LazyEvidenceTool,
    Neo4jCommuteTool,
    PostgresCompetitionTool,
    PostgresPool,
    ServingConfig,
    neo4j_commute_tool,
    select_database,
)
from housing_rag.domain import (
    Citation,
    CommuteResult,
    CommuteTool,
    CompetitionRecord,
    CompetitionTool,
    DataVersionTool,
    DocumentKind,
    NoticeEvidenceTool,
    QueryConditions,
    RegionStats,
    RouteStop,
)
from housing_rag.mcp.models import DEMO_NOTE, DEMO_NOTE_FORCED

Backend = Literal["auto", "demo", "postgres"]


class ToolNotConfigured(RuntimeError):
    """이 도구의 데이터 소스가 설정되지 않았다 (예: NEO4J_URI 없음). 출력은 not_configured."""


NoticeVersionLookup = Callable[[str], int | None]


@dataclass
class ToolSet:
    """MCP 도구가 부르는 구현 묶음.

    evidence_history: as_of_version 질의용. 닫힌 청크 버전까지 찾는 검색기
        (HybridNoticeSearch current_only=False). 없으면 evidence 결과를 버전으로 거른다.
    notice_version: 공고 ID → 게시된 최신 공고 버전 (없는 공고면 None). as_of_version이 게시
        버전을 넘는지 확인하는 데 쓴다. 없으면 확인을 건너뛴다.
    childcare_available: 통근 도구에 돌봄 시설 소스가 연결되어 있는가. 아니면 돌봄 요청에
        '자료 없음' 안내를 붙인다.
    demo_note: data_source='demo'일 때 출력 message에 붙이는 안내.
    """

    evidence: NoticeEvidenceTool
    competition: CompetitionTool
    commute: CommuteTool
    data_version: DataVersionTool
    data_source: Literal["demo", "postgres"]
    evidence_history: NoticeEvidenceTool | None = None
    notice_version: NoticeVersionLookup | None = None
    childcare_available: bool = False
    demo_note: str = DEMO_NOTE
    closers: list[Callable[[], None]] = field(default_factory=list)

    def close(self) -> None:
        for closer in reversed(self.closers):
            with suppress(Exception):  # 종료 정리 실패는 무시한다
                closer()


# ---------------------------------------------------------------------------
# 데모 (DB 없음)
# ---------------------------------------------------------------------------

DEMO_NOTICE_ID = "DEMO-2025-0001"
DEMO_ORIGINAL_DOC = f"{DEMO_NOTICE_ID}-original"
DEMO_CORRECTION_DOC = f"{DEMO_NOTICE_ID}-correction-1"
DEMO_DATA_AS_OF = date(2026, 12, 1)


def demo_citations() -> list[Citation]:
    """현재 게시 버전(v2) 기준 데모 인용: 원공고 문구 2건 + 정정공고 문구 1건."""
    return [
        Citation(
            notice_id=DEMO_NOTICE_ID,
            document_id=DEMO_CORRECTION_DOC,
            notice_version=2,
            page=7,
            item_no="Ⅲ-2",
            quote="[데모] 신혼부부 특별공급 신청자격: 입주자모집공고일 현재 혼인기간 7년 이내"
            "(정정: 소득 기준표의 맞벌이 기준을 정정함)",
            valid_from_version=2,
            document_kind=DocumentKind.CORRECTION,
        ),
        Citation(
            notice_id=DEMO_NOTICE_ID,
            document_id=DEMO_ORIGINAL_DOC,
            notice_version=2,
            page=12,
            end_page=13,
            item_no="Ⅳ-1",
            quote="[데모] 휴직자는 휴직 전 소득을 기준으로 산정하며 휴직 사실을 증명하는 "
            "서류를 제출하여야 합니다.",
            valid_from_version=1,
            document_kind=DocumentKind.ORIGINAL,
        ),
        Citation(
            notice_id=DEMO_NOTICE_ID,
            document_id=DEMO_ORIGINAL_DOC,
            notice_version=2,
            page=3,
            item_no="Ⅰ-1",
            quote="[데모] 청약 접수는 청약홈에서 하며, 특별공급과 일반공급은 접수일이 다릅니다.",
            valid_from_version=1,
            document_kind=DocumentKind.ORIGINAL,
        ),
    ]


def demo_history_citations() -> list[Citation]:
    """닫힌 버전까지 포함한 데모 인용: v1에서만 유효했던 원공고 문구(정정으로 대체됨)."""
    replaced = Citation(
        notice_id=DEMO_NOTICE_ID,
        document_id=DEMO_ORIGINAL_DOC,
        notice_version=1,  # 닫힌 청크: 마지막으로 유효했던 버전
        page=7,
        item_no="Ⅲ-2",
        quote="[데모] 신혼부부 특별공급 신청자격: 입주자모집공고일 현재 혼인기간 7년 이내"
        "(원공고 문구, v2 정정으로 대체됨)",
        valid_from_version=1,
        document_kind=DocumentKind.ORIGINAL,
    )
    return [replaced, *demo_citations()]


def _record(
    notice_id: str,
    region: str,
    notice_date: date,
    supply: int | None,
    applicants: int | None,
    *,
    unit: str = "housing_type",
    supply_type: str = "신혼부부 특별공급",
) -> CompetitionRecord:
    return CompetitionRecord(
        notice_id=notice_id,
        region=region,
        notice_date=notice_date,
        supply_type=supply_type,
        housing_type="084.0000A",
        supply_count=supply,
        applicant_count=applicants,
        aggregation_unit=unit,
    )


def demo_competition_records() -> list[CompetitionRecord]:
    """세종 비교 가능 2건(기준 3건 미만 → 유사 지역 확장), 비교 불가 2건, 대전·부산 후보."""
    return [
        _record("DEMO-C-SJ-01", "세종", date(2024, 3, 4), 40, 200),
        _record("DEMO-C-SJ-02", "세종", date(2024, 9, 2), 60, 180),
        _record("DEMO-C-SJ-03", "세종", date(2025, 2, 3), 50, 150, unit="supply_type"),
        _record("DEMO-C-SJ-04", "세종", date(2025, 5, 7), 30, None),
        _record("DEMO-C-DJ-01", "대전", date(2024, 6, 10), 80, 240),
        _record("DEMO-C-DJ-02", "대전", date(2025, 4, 1), 50, 100),
        _record("DEMO-C-BS-01", "부산", date(2024, 11, 5), 120, 360),
        _record("DEMO-C-BS-02", "부산", date(2025, 1, 20), 70, 140),
        _record("DEMO-C-BS-03", "부산", date(2025, 8, 11), 90, 450),
    ]


def demo_region_stats() -> list[RegionStats]:
    ref = date(2024, 12, 31)
    return [
        RegionStats("세종", ref, population=390_000, households=160_000, net_migration=5_000),
        RegionStats("대전", ref, population=1_440_000, households=650_000, net_migration=-3_000),
        RegionStats("부산", ref, population=3_290_000, households=1_500_000, net_migration=-15_000),
    ]


def demo_commute_graph() -> InMemoryCommuteGraph:
    stops = [
        RouteStop("DEMO-B1", "상행", "S-01", 1),
        RouteStop("DEMO-B1", "상행", "S-05", 5),
        RouteStop("DEMO-B1", "상행", "S-09", 9),
        RouteStop("DEMO-B2", "하행", "S-21", 2),
        RouteStop("DEMO-B2", "하행", "S-09", 6),
    ]
    return InMemoryCommuteGraph(
        complex_stops={"DEMO-C-101": ["S-01"], "DEMO-C-102": ["S-05"], "DEMO-C-201": ["S-21"]},
        destination_stops={"정부세종청사": ["S-09"]},
        route_stops=stops,
        complex_regions={"DEMO-C-101": "세종", "DEMO-C-102": "세종", "DEMO-C-201": "대전"},
    )


DEMO_PUBLISHED_VERSIONS = {DEMO_NOTICE_ID: 2}


def demo_toolset(*, today: Callable[[], date] = date.today, forced: bool = False) -> ToolSet:
    """forced: --backend demo로 고른 경우 (DB 미설정과 안내 문구를 구분한다)."""
    data = InMemoryCompetitionData(demo_competition_records(), demo_region_stats())
    return ToolSet(
        evidence=FakeEvidenceTool(default=demo_citations()),
        evidence_history=FakeEvidenceTool(default=demo_history_citations()),
        competition=CompetitionService(data, data, raw_source=data, today=today),
        commute=CommuteService(demo_commute_graph(), destinations=DEFAULT_GAZETTEER),
        data_version=FakeDataVersionTool(DEMO_DATA_AS_OF),
        data_source="demo",
        notice_version=DEMO_PUBLISHED_VERSIONS.get,
        demo_note=DEMO_NOTE_FORCED if forced else DEMO_NOTE,
    )


# ---------------------------------------------------------------------------
# PostgreSQL (+ Neo4j)
# ---------------------------------------------------------------------------

ConnFactory = Callable[[], AbstractContextManager[Any]]

# MCP 도구 제한 시간(server.ToolTimeouts) 안에 끝나도록 줄인 값.
STATEMENT_TIMEOUT_MS = 4_000
MCP_EMBEDDING_TIMEOUT_S = 6.0
MCP_EMBEDDING_MAX_RETRIES = 1


def select_database_url(env: Mapping[str, str]) -> str | None:
    """API와 같은 함수(composition.select_database)로 DB 주소를 고른다. 없으면 None(demo).

    HOUSING_RAG_DATABASE=auto(기본): NEON_DATABASE_URL → DATABASE_URL. neon/local: 그 하나만.
    잘못된 값은 composition.ServingConfigError(ValueError).
    """
    return select_database(env)[0]


def statement_timeout_setter(
    statement_timeout_ms: int = STATEMENT_TIMEOUT_MS,
) -> Callable[[Any], None]:
    """새 연결마다 statement_timeout을 건다 (composition.PostgresPool의 configure).

    시간 초과로 버려진 워커 스레드의 질의가 계속 돌지 않게 한다. startup options가 아니라 SET으로
    거는 이유: 풀링 주소(Neon pgbouncer)는 startup options를 받지 않는다.
    """
    timeout_ms = int(statement_timeout_ms)

    def configure(conn: Any) -> None:
        conn.execute(f"SET statement_timeout = {timeout_ms}")

    return configure


def mcp_pool(
    url: str,
    config: ServingConfig,
    *,
    statement_timeout_ms: int = STATEMENT_TIMEOUT_MS,
    pool_factory: Any = None,
) -> PostgresPool:
    """API와 같은 연결 풀(composition.PostgresPool: 작은 풀, 연결 실패 뒤 쿨다운)에
    statement_timeout만 더한다. 첫 사용 때 연다."""
    return PostgresPool(
        url,
        config,
        pool_factory=pool_factory,
        configure=statement_timeout_setter(statement_timeout_ms),
    )


def notice_version_lookup(conn_factory: ConnFactory) -> NoticeVersionLookup:
    """공고 ID → notices.published_version (없는 공고·미게시면 None)."""

    def lookup(notice_id: str) -> int | None:
        with conn_factory() as conn:
            row = conn.execute(
                "SELECT published_version FROM notices WHERE notice_id = %s", (notice_id,)
            ).fetchone()
        return None if row is None or row[0] is None else int(row[0])

    return lookup


def mcp_llm_settings(env: Mapping[str, str], base_dir: Path | None = None) -> Any:
    """임베딩 설정을 MCP용으로 고친다: 제한 시간·재시도를 도구 제한 시간 안으로 줄이고,
    상대 캐시 경로를 base_dir(.env가 있는 곳) 기준으로 바꾼다 (cwd에 캐시가 생기지 않게)."""
    from housing_rag.llm.settings import LLMSettings
    from housing_rag.store.embedding_cache import DEFAULT_CACHE_PATH

    settings = LLMSettings.from_env(env)
    changes: dict[str, Any] = {
        "embedding_timeout_s": min(settings.embedding_timeout_s, MCP_EMBEDDING_TIMEOUT_S),
        "embedding_max_retries": min(settings.embedding_max_retries, MCP_EMBEDDING_MAX_RETRIES),
    }
    if base_dir is not None and settings.embedding_cache_enabled:
        path = settings.embedding_cache_path or DEFAULT_CACHE_PATH
        if not path.is_absolute():
            changes["embedding_cache_path"] = base_dir / path
    return replace(settings, **changes)


class _Lazy:
    """처음 쓸 때 한 번 만든다. 만들다 실패하면 다음 호출에서 다시 시도한다."""

    def __init__(self, build: Callable[[], Any]) -> None:
        self._build = build
        self._value: Any = None
        self._lock = threading.Lock()

    def get(self) -> Any:
        with self._lock:
            if self._value is None:
                self._value = self._build()
            return self._value


class NotConfiguredCommute:
    """NEO4J_URI가 없을 때의 통근 도구. MCP 출력은 error_type='not_configured'."""

    def recommend(self, conditions: QueryConditions) -> CommuteResult:
        raise ToolNotConfigured("commute graph (NEO4J_URI) is not configured")


def neo4j_commute(config: ServingConfig) -> Neo4jCommuteTool:
    """API와 같은 통근 도구: composition.neo4j_commute_tool을 그대로 부른다(통근지 사전
    DEFAULT_GAZETTEER, 연결 실패·인증 실패 뒤 쿨다운, 드라이버 지연 생성, NEO4J_* 설정).
    NEO4J_URI가 있어야 한다(없으면 postgres_toolset이 NotConfiguredCommute를 쓴다)."""
    tool = neo4j_commute_tool(config)
    if tool is None:
        raise ValueError("NEO4J_URI is not configured")
    return tool


def postgres_toolset(
    env: Mapping[str, str], *, base_dir: Path | None = None, pool_factory: Any = None
) -> ToolSet:
    """DB 주소(필수)·임베딩 설정·NEO4J_*로 실제 도구를 만든다. 연결은 아직 열지 않는다.

    DB 주소 선택·연결 풀·경쟁률 도구·Neo4j 통근 도구는 API(composition)의 조립 부품을 그대로
    쓴다. MCP만 다른 점: 연결마다 statement_timeout, 임베딩 제한 시간·캐시 경로(mcp_llm_settings),
    통근 그래프가 없으면 not_configured.
    base_dir: 상대 경로(임베딩 캐시)를 풀 기준 디렉터리 (보통 .env가 있는 곳).
    """
    config = ServingConfig.from_env(env)
    if config.database_url is None:
        raise ValueError("NEON_DATABASE_URL or DATABASE_URL is required for the postgres backend")
    pool = mcp_pool(config.database_url, config, pool_factory=pool_factory)
    closers: list[Callable[[], None]] = [pool.close]

    def build_embedder() -> Any:
        from housing_rag.llm.settings import build_embedder as build

        return build(mcp_llm_settings(env, base_dir))

    embedder = _Lazy(build_embedder)

    def build_search(*, current_only: bool) -> Callable[[], NoticeEvidenceTool]:
        def build() -> NoticeEvidenceTool:
            from housing_rag.store.retrieval import HybridNoticeSearch

            return HybridNoticeSearch(pool.connection, embedder.get(), current_only=current_only)

        return build

    from housing_rag.store.repository import PublishedDataVersion

    commute: CommuteTool
    if config.neo4j_uri:
        neo4j = neo4j_commute(config)
        commute = neo4j
        closers.append(neo4j.close)
    else:
        commute = NotConfiguredCommute()

    secrets = config.secrets()
    return ToolSet(
        evidence=LazyEvidenceTool(build_search(current_only=True), secrets=secrets),
        evidence_history=LazyEvidenceTool(build_search(current_only=False), secrets=secrets),
        competition=PostgresCompetitionTool(pool.connection),
        commute=commute,
        data_version=PublishedDataVersion(pool.connection),
        data_source="postgres",
        notice_version=notice_version_lookup(pool.connection),
        closers=closers,
    )


def resolve_backend(backend: Backend, env: Mapping[str, str]) -> Literal["demo", "postgres"]:
    if backend == "auto":
        return "postgres" if select_database_url(env) else "demo"
    if backend not in ("demo", "postgres"):
        raise ValueError(f"backend: {backend!r}")
    return backend


def build_toolset(
    env: Mapping[str, str], backend: Backend = "auto", *, base_dir: Path | None = None
) -> ToolSet:
    """auto: DB 주소(NEON_DATABASE_URL·DATABASE_URL)가 있으면 postgres, 없으면 demo."""
    if resolve_backend(backend, env) == "postgres":
        return postgres_toolset(env, base_dir=base_dir)
    return demo_toolset(forced=backend == "demo")
