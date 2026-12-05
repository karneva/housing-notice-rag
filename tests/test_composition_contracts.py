"""조립 루트(composition)의 계약: 통근지 사전, MCP와 함께 쓰는 부품(풀 configure, 로그 필터).

- 운영 통근 도구(Neo4jCommuteTool)는 DEFAULT_GAZETTEER로 '세종청사' → 정부세종청사로 바꿔 묻고,
  사전에 없는 곳은 UnknownDestinationError(ToolNeedsInfo) → 통근 카드 NEEDS_INFO.
- composition import만으로는 langgraph(agent.graph)를 싣지 않는다 (MCP 서버가 부품만 쓴다).
- PostgresPool(configure=...)은 새 연결마다 configure를 부른다(풀 없이 직접 연결할 때도).
- guard_log_handlers는 수준·형식은 두고 비밀값 필터만 단다.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from typing import Any

import pytest

from housing_rag import composition as comp
from housing_rag.agent.cards import CommuteCard
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import FakeCompetitionTool, FakeEvidenceTool
from housing_rag.agent.graph import AgentSettings, AskGraph
from housing_rag.analytics.tools import (
    InMemoryCommuteGraph,
    MissingDestinationError,
    UnknownDestinationError,
)
from housing_rag.domain import CardStatus, CommuteOption, QueryConditions, RouteStop


class _RecordingGraph:
    """Neo4jCommuteRepository 대역. 받은 통근지 이름을 기록한다."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self._graph = InMemoryCommuteGraph(
            complex_stops={"C-1": ["S-1"]},
            destination_stops={"정부세종청사": ["S-9"]},
            route_stops=[RouteStop("R1", "상행", "S-1", 1), RouteStop("R1", "상행", "S-9", 5)],
            complex_regions={"C-1": "세종"},
        )

    def find_direct_options(self, destination: str, **kwargs: Any) -> list[CommuteOption]:
        self.asked.append(destination)
        return self._graph.find_direct_options(destination, **kwargs)


def _tool(graph: _RecordingGraph) -> comp.Neo4jCommuteTool:
    return comp.Neo4jCommuteTool(
        "bolt://unused", ("neo4j", ""), driver_factory=object, repository_factory=lambda d: graph
    )


def test_serving_commute_tool_resolves_destination_alias() -> None:
    graph = _RecordingGraph()
    result = _tool(graph).recommend(
        QueryConditions(region="세종", commute_destination="세종청사", wants_commute=True)
    )
    assert graph.asked == ["정부세종청사"]
    assert result.destination == "정부세종청사"
    assert [o.complex_id for o in result.options] == ["C-1"]


def test_serving_commute_tool_unknown_destination_needs_info_without_graph_call() -> None:
    graph = _RecordingGraph()
    with pytest.raises(UnknownDestinationError) as exc:
        _tool(graph).recommend(QueryConditions(commute_destination="없는곳", wants_commute=True))
    assert graph.asked == []
    assert "정부세종청사" in exc.value.user_message


async def test_unknown_destination_becomes_needs_info_card() -> None:
    graph = _RecordingGraph()
    ask = AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=FakeEvidenceTool(),
        competition=FakeCompetitionTool(None),  # type: ignore[arg-type]
        commute=_tool(graph),
        settings=AgentSettings(),
    )
    overrides = {"commute_destination": "없는곳", "wants_commute": True}
    try:
        result = await ask.run("세종 통근 단지 알려줘", overrides=overrides)
    finally:
        ask.close()
    card = next(c for c in result.cards if isinstance(c, CommuteCard))
    assert card.status is CardStatus.NEEDS_INFO
    assert card.message and "정부세종청사" in card.message
    assert graph.asked == []


def test_unknown_destination_needs_info_even_while_cooling_down() -> None:
    """모르는 통근지는 그래프가 필요 없으므로, Neo4j 쿨다운 중에도 되묻기(NEEDS_INFO)다."""
    now = [0.0]
    connects: list[int] = []

    def unreachable(driver: Any) -> Any:
        raise OSError("neo4j unreachable")

    tool = comp.Neo4jCommuteTool(
        "bolt://unused",
        ("neo4j", ""),
        clock=lambda: now[0],
        retry_after_s=30.0,
        driver_factory=lambda: connects.append(1) or object(),
        repository_factory=unreachable,
    )
    known = QueryConditions(commute_destination="정부세종청사", wants_commute=True)
    with pytest.raises(OSError):
        tool.recommend(known)
    with pytest.raises(comp.CommuteCoolingDown):
        tool.recommend(known)
    with pytest.raises(UnknownDestinationError):
        tool.recommend(QueryConditions(commute_destination="판교역", wants_commute=True))
    with pytest.raises(MissingDestinationError):
        tool.recommend(QueryConditions(wants_commute=True))
    assert connects == [1]


def test_unknown_destination_needs_info_without_creating_driver() -> None:
    def broken_driver() -> Any:
        raise OSError("cannot build driver")

    tool = comp.Neo4jCommuteTool("bolt://unused", ("neo4j", ""), driver_factory=broken_driver)
    with pytest.raises(UnknownDestinationError):
        tool.recommend(QueryConditions(commute_destination="판교역", wants_commute=True))
    with pytest.raises(OSError):  # 아는 통근지는 그래프가 필요하다
        tool.recommend(QueryConditions(commute_destination="정부세종청사", wants_commute=True))


def test_neo4j_commute_tool_builder_is_shared() -> None:
    assert comp.neo4j_commute_tool(comp.ServingConfig.from_env({})) is None
    config = comp.ServingConfig.from_env({"NEO4J_URI": "bolt://x", "NEO4J_TIMEOUT_S": "1.5"})
    tool = comp.neo4j_commute_tool(config)
    assert isinstance(tool, comp.Neo4jCommuteTool) and tool._timeout_s == 1.5
    api_tool, close = comp._commute_tool(config)
    assert isinstance(api_tool, comp.Neo4jCommuteTool) and close is not None


def test_composition_import_does_not_load_langgraph() -> None:
    """MCP 서버가 composition 부품(풀·통근 도구·DB 선택)을 쓸 때 langgraph를 싣지 않는다.
    그래프 모듈은 AgentSettings·AskGraph가 처음 필요할 때(설정 읽기·그래프 조립) 불러온다."""
    code = "import sys, housing_rag.composition; print('LOADED=' + str('langgraph' in sys.modules))"
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=True
    ).stdout
    assert "LOADED=False" in out


class _Conn:
    def __init__(self, fail: bool = False) -> None:
        self.closed = False
        self.fail = fail
        self.statements: list[str] = []

    def execute(self, sql: str) -> None:
        if self.fail:
            raise RuntimeError("configure failed")
        self.statements.append(sql)

    def close(self) -> None:
        self.closed = True


def test_pool_configure_is_passed_to_pool_factory() -> None:
    seen: dict[str, Any] = {}

    class Factory:
        def __init__(self, conninfo: str, **kwargs: Any) -> None:
            seen.update(kwargs)

        def open(self, wait: bool = False) -> None:
            return None

        def close(self, timeout: float = 0) -> None:
            return None

    def configure(conn: Any) -> None:
        return None

    config = comp.ServingConfig.from_env({"DATABASE_URL": "postgresql://x"})
    pool = comp.PostgresPool("postgresql://x", config, pool_factory=Factory, configure=configure)
    pool._get()
    assert seen["configure"] is configure
    pool.close()

    seen.clear()
    plain = comp.PostgresPool("postgresql://x", config, pool_factory=Factory)
    plain._get()
    assert "configure" not in seen  # 설정하지 않으면 API 풀 인자는 그대로
    plain.close()


@pytest.mark.parametrize("fail", [False, True])
def test_pool_configure_without_pool_package(monkeypatch: pytest.MonkeyPatch, fail: bool) -> None:
    psycopg = pytest.importorskip("psycopg")
    conn = _Conn(fail=fail)
    monkeypatch.setattr(psycopg, "connect", lambda url, **kwargs: conn)
    config = comp.ServingConfig.from_env({"DATABASE_URL": "postgresql://x"})
    pool = comp.PostgresPool(
        "postgresql://x",
        config,
        configure=lambda c: c.execute("SET statement_timeout = 1"),
    )
    pool._pool = False  # psycopg_pool 없음 → 호출마다 직접 연결
    if fail:
        with pytest.raises(RuntimeError):
            pool._acquire()
        assert conn.closed
    else:
        assert pool._acquire() is conn
        assert conn.statements == ["SET statement_timeout = 1"]


def test_guard_log_handlers_redacts_without_touching_levels() -> None:
    logger = logging.getLogger("housing_rag.test_guard")
    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record.getMessage())

    handler = Capture()
    logger.addHandler(handler)
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    try:
        comp.guard_log_handlers({"NEO4J_PASSWORD": "s3cr3t-value"})
        logger.debug("connect failed for s3cr3t-value at postgresql://u:pw@host/db")
    finally:
        logger.removeHandler(handler)
    assert logger.level == logging.DEBUG
    assert records and "s3cr3t-value" not in records[0] and "u:pw@" not in records[0]
