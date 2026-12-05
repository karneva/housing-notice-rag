"""MCP 도구 묶음 팩토리(housing_rag.mcp.toolset). MCP SDK 없이 돈다.

- 통근지 사전: 데모·Neo4j 경로 모두 DEFAULT_GAZETTEER로 별칭을 표준 이름으로 바꾸고, 모르는
  곳은 needs_info(아는 통근지 목록)로 되묻는다.
- postgres 백엔드는 API(composition)의 조립 부품을 그대로 쓴다: DB 주소 선택, 연결 풀(쿨다운),
  경쟁률 도구, Neo4j 통근 도구(통근지 사전·쿨다운), 비밀값을 지운 로그.
- 임베딩 제한 시간·재시도는 도구 제한 시간 안으로, 상대 캐시 경로는 .env 위치 기준.
- 새 연결마다 statement_timeout을 건다.
"""

from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
from typing import Any

import pytest

from housing_rag import composition as comp
from housing_rag.analytics.tools import UnknownDestinationError
from housing_rag.domain import QueryConditions, ToolNeedsInfo
from housing_rag.mcp import toolset as ts
from housing_rag.mcp.models import DEMO_NOTE, DEMO_NOTE_FORCED


def _commute(destination: str | None, region: str | None = None) -> QueryConditions:
    return QueryConditions(region=region, commute_destination=destination, wants_commute=True)


# ---------------------------------------------------------------------------
# 통근지 사전
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "alias", ["정부세종청사", "세종청사", "정부세종청사 근처", "세종 정부청사"]
)
def test_demo_commute_resolves_destination_aliases(alias: str) -> None:
    commute = ts.demo_toolset().commute
    result = commute.recommend(_commute(alias))
    assert result.destination == "정부세종청사"
    assert {o.complex_id for o in result.options} == {"DEMO-C-101", "DEMO-C-102", "DEMO-C-201"}


def test_demo_commute_unknown_destination_needs_info_with_known_names() -> None:
    with pytest.raises(UnknownDestinationError) as exc:
        ts.demo_toolset().commute.recommend(_commute("없는곳"))
    assert isinstance(exc.value, ToolNeedsInfo)
    for name in ("정부세종청사", "대전역", "오송역"):
        assert name in exc.value.user_message


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


NEO4J_ENV = {
    "DATABASE_URL": "postgresql://u:p@127.0.0.1:1/none",
    "NEO4J_URI": "bolt://unused",
    "NEO4J_PASSWORD": "pw",
}


def _neo4j_commute(**kwargs: Any) -> comp.Neo4jCommuteTool:
    """MCP가 쓰는 통근 도구 = API의 composition.Neo4jCommuteTool (그래프만 바꿔 끼운다)."""
    kwargs.setdefault("driver_factory", object)
    return comp.Neo4jCommuteTool("bolt://unused", ("neo4j", ""), **kwargs)


def test_postgres_toolset_reuses_composition_neo4j_tool() -> None:
    toolset = ts.build_toolset(NEO4J_ENV)
    try:
        assert isinstance(toolset.commute, comp.Neo4jCommuteTool)
    finally:
        toolset.close()


def test_neo4j_commute_uses_gazetteer() -> None:
    """Neo4j 질의는 Destination.name 정확 일치라, 별칭은 표준 이름으로 바꿔서 묻는다."""
    asked: list[str] = []
    graph = ts.demo_commute_graph()

    class RecordingGraph:
        def find_direct_options(self, destination: str, **kwargs: Any) -> Any:
            asked.append(destination)
            return graph.find_direct_options(destination, **kwargs)

    commute = _neo4j_commute(repository_factory=lambda driver: RecordingGraph())
    result = commute.recommend(_commute("세종청사", region="세종"))
    assert asked == ["정부세종청사"]
    assert {o.complex_id for o in result.options} == {"DEMO-C-101", "DEMO-C-102"}

    with pytest.raises(UnknownDestinationError):
        commute.recommend(_commute("없는곳"))
    assert asked == ["정부세종청사"]  # 모르는 곳은 그래프에 묻지 않는다


def test_neo4j_commute_cools_down_after_connectivity_failure() -> None:
    clock = _Clock()
    calls: list[int] = []

    def failing_graph(driver: Any) -> Any:
        calls.append(1)
        raise OSError("neo4j unreachable")

    commute = _neo4j_commute(retry_after_s=30.0, clock=clock, repository_factory=failing_graph)
    with pytest.raises(OSError):
        commute.recommend(_commute("정부세종청사"))
    with pytest.raises(ts.CommuteCoolingDown):
        commute.recommend(_commute("정부세종청사"))
    assert len(calls) == 1
    clock.now += 31
    with pytest.raises(OSError):
        commute.recommend(_commute("정부세종청사"))
    assert len(calls) == 2


def test_neo4j_commute_needs_info_does_not_cool_down() -> None:
    commute = _neo4j_commute(
        clock=_Clock(), repository_factory=lambda driver: ts.demo_commute_graph()
    )
    with pytest.raises(UnknownDestinationError):
        commute.recommend(_commute("없는곳"))
    assert commute.recommend(_commute("정부세종청사")).options


def test_neo4j_commute_takes_timeouts_from_serving_config() -> None:
    env = {**NEO4J_ENV, "NEO4J_TIMEOUT_S": "1.5", "NEO4J_RETRY_AFTER_S": "7"}
    tool = ts.neo4j_commute(comp.ServingConfig.from_env(env))
    assert tool._timeout_s == 1.5 and tool._retry_after_s == 7.0


def test_neo4j_commute_delegates_to_composition_builder(monkeypatch: pytest.MonkeyPatch) -> None:
    """MCP와 API는 같은 조립 함수(composition.neo4j_commute_tool)로 통근 도구를 만든다."""
    built: list[Any] = []

    def builder(config: comp.ServingConfig) -> Any:
        built.append(config)
        return comp.neo4j_commute_tool(config)

    monkeypatch.setattr(ts, "neo4j_commute_tool", builder)
    toolset = ts.build_toolset(NEO4J_ENV)
    try:
        assert isinstance(toolset.commute, comp.Neo4jCommuteTool) and len(built) == 1
    finally:
        toolset.close()
    with pytest.raises(ValueError, match="NEO4J_URI"):
        ts.neo4j_commute(comp.ServingConfig.from_env({}))


# ---------------------------------------------------------------------------
# 데모 안내·게시 버전
# ---------------------------------------------------------------------------


def test_demo_note_and_published_versions() -> None:
    assert ts.build_toolset({}, "demo").demo_note == DEMO_NOTE_FORCED
    auto = ts.build_toolset({}, "auto")
    assert auto.demo_note == DEMO_NOTE
    assert auto.notice_version is not None
    assert auto.notice_version(ts.DEMO_NOTICE_ID) == 2
    assert auto.notice_version("없는공고") is None
    assert auto.childcare_available is False


# ---------------------------------------------------------------------------
# DB 주소·연결
# ---------------------------------------------------------------------------


def test_select_database_url_matches_api_rules() -> None:
    """composition.select_database와 같은 함수다 (규칙이 따로 갈라지지 않는다)."""
    both = {"NEON_DATABASE_URL": "postgresql://neon", "DATABASE_URL": "postgresql://local"}
    assert ts.select_database_url(both) == "postgresql://neon"
    assert ts.select_database_url({"DATABASE_URL": "postgresql://local"}) == "postgresql://local"
    assert ts.select_database_url({**both, "HOUSING_RAG_DATABASE": "local"}) == (
        "postgresql://local"
    )
    assert ts.select_database_url({"DATABASE_URL": "x", "HOUSING_RAG_DATABASE": "neon"}) is None
    assert ts.select_database_url({}) is None
    with pytest.raises(ValueError):
        ts.select_database_url({"HOUSING_RAG_DATABASE": "cloud"})


def test_postgres_toolset_uses_neon_url_and_has_version_lookup() -> None:
    toolset = ts.build_toolset({"NEON_DATABASE_URL": "postgresql://u:p@127.0.0.1:1/none"})
    assert toolset.data_source == "postgres"
    assert toolset.notice_version is not None
    toolset.close()


class _FakeConn:
    def __init__(self, row: Any = None, fail_on_set: bool = False) -> None:
        self.statements: list[tuple[str, Any]] = []
        self.closed = False
        self._row = row
        self._fail_on_set = fail_on_set

    def execute(self, sql: str, params: Any = None) -> _FakeConn:
        if self._fail_on_set and sql.startswith("SET"):
            raise RuntimeError("set failed")
        self.statements.append((sql, params))
        return self

    def fetchone(self) -> Any:
        return self._row

    def close(self) -> None:
        self.closed = True

    def __enter__(self) -> _FakeConn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_statement_timeout_setter() -> None:
    conn = _FakeConn()
    ts.statement_timeout_setter(1234)(conn)
    assert conn.statements == [("SET statement_timeout = 1234", None)]


class _FakePool:
    """psycopg_pool.ConnectionPool 대역: 받은 인자를 기록하고 configure를 새 연결에 부른다."""

    created: list[dict[str, Any]] = []

    def __init__(self, conninfo: str, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.conn = _FakeConn()
        _FakePool.created.append(kwargs)

    def open(self, wait: bool = False) -> None:
        return None

    def connection(self, timeout: float | None = None) -> _FakeConn:
        self.kwargs["configure"](self.conn)
        return self.conn

    def close(self, timeout: float = 0) -> None:
        return None


def test_mcp_pool_is_composition_pool_with_statement_timeout() -> None:
    _FakePool.created.clear()
    config = comp.ServingConfig.from_env({"DATABASE_URL": "postgresql://x"})
    pool = ts.mcp_pool("postgresql://x", config, statement_timeout_ms=1234, pool_factory=_FakePool)
    assert isinstance(pool, comp.PostgresPool)
    with pool.connection() as conn:
        assert conn.statements == [("SET statement_timeout = 1234", None)]
    kwargs = _FakePool.created[0]
    assert kwargs["min_size"] == 0 and kwargs["max_size"] == config.pool_max_size
    assert kwargs["kwargs"]["autocommit"] is True
    pool.close()


def test_postgres_toolset_shares_one_pool_and_closes_it() -> None:
    _FakePool.created.clear()
    toolset = ts.postgres_toolset({"DATABASE_URL": "postgresql://x"}, pool_factory=_FakePool)
    assert isinstance(toolset.competition, comp.PostgresCompetitionTool)
    assert isinstance(toolset.evidence, comp.LazyEvidenceTool)
    assert toolset.notice_version is not None
    toolset.notice_version("N1")
    toolset.notice_version("N2")
    assert len(_FakePool.created) == 1  # 호출마다 연결을 새로 열지 않고 풀 하나를 쓴다
    toolset.close()
    with pytest.raises(RuntimeError):
        toolset.notice_version("N3")  # 닫힌 풀


def test_postgres_toolset_rejects_invalid_serving_settings() -> None:
    with pytest.raises(comp.ServingConfigError):
        ts.build_toolset({"DATABASE_URL": "postgresql://x", "PG_POOL_MAX_SIZE": "many"})


def test_notice_version_lookup() -> None:
    conns = {"N1": _FakeConn(row=(2,)), "N2": _FakeConn(row=(None,)), "N3": _FakeConn(row=None)}
    current: list[str] = []

    def factory() -> Any:
        return nullcontext(conns[current[-1]])

    lookup = ts.notice_version_lookup(factory)
    for notice_id, expected in (("N1", 2), ("N2", None), ("N3", None)):
        current.append(notice_id)
        assert lookup(notice_id) == expected
    assert conns["N1"].statements[0][1] == ("N1",)


# ---------------------------------------------------------------------------
# 임베딩 설정
# ---------------------------------------------------------------------------


def test_mcp_llm_settings_caps_timeouts_and_resolves_cache_path(tmp_path: Path) -> None:
    base = {"EMBEDDING_PROVIDER": "hashing"}
    settings = ts.mcp_llm_settings(base, tmp_path)
    assert settings.embedding_timeout_s <= ts.MCP_EMBEDDING_TIMEOUT_S
    assert settings.embedding_max_retries <= ts.MCP_EMBEDDING_MAX_RETRIES
    assert settings.embedding_cache_path == tmp_path / "data" / "cache" / "embeddings.sqlite"

    fast = ts.mcp_llm_settings({**base, "EMBEDDING_TIMEOUT_S": "2", "EMBEDDING_MAX_RETRIES": "0"})
    assert fast.embedding_timeout_s == 2.0 and fast.embedding_max_retries == 0

    relative = ts.mcp_llm_settings({**base, "EMBEDDING_CACHE_PATH": "c/e.sqlite"}, tmp_path)
    assert relative.embedding_cache_path == tmp_path / "c" / "e.sqlite"

    absolute = tmp_path / "abs.sqlite"
    kept = ts.mcp_llm_settings({**base, "EMBEDDING_CACHE_PATH": str(absolute)}, tmp_path)
    assert kept.embedding_cache_path == absolute

    off = ts.mcp_llm_settings({**base, "EMBEDDING_CACHE_PATH": "off"}, tmp_path)
    assert off.embedding_cache_enabled is False and off.embedding_cache_path is None

    no_base = ts.mcp_llm_settings(base)
    assert no_base.embedding_cache_path is None  # base_dir가 없으면 build_embedder 기본값
