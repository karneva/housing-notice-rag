"""composition 리뷰 지적 회귀 테스트: 해시 임베더 거절, 모델 비교, 로그 비밀값, 쿨다운, 설정 오류.

네트워크를 쓰지 않는다 (마지막 서브프로세스 테스트는 소켓 접속 자체를 막고 센다).
"""

from __future__ import annotations

import logging
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from psycopg_pool import PoolTimeout, TooManyRequests

from housing_rag import composition as comp
from housing_rag.domain import CommuteResult, QueryConditions
from housing_rag.llm.settings import LLMSettings

ROOT = Path(__file__).resolve().parents[1]
NEON = "postgresql://neon_user:neon-Secret-pw@ep-x-pooler.ap-southeast-1.aws.neon.tech/housing"
LOCAL = "postgresql://housing:local-Secret-pw@localhost:5432/housing"


# ---------------------------------------------------------------------------
# 가짜 풀: schema_meta를 돌려주거나, 빌리기에서 실패한다
# ---------------------------------------------------------------------------


class _MetaConn:
    def __init__(self, meta: dict[str, str]) -> None:
        self.meta = meta

    def execute(self, sql: str, *args: Any) -> Any:
        rows = list(self.meta.items())
        return type("R", (), {"fetchall": lambda _s: rows, "fetchone": lambda _s: None})()


def _meta_pool_factory(meta: dict[str, str]) -> Any:
    class _Pool:
        def __init__(self, conninfo: str, **kwargs: Any) -> None:
            pass

        def open(self, wait: bool = True) -> None:
            pass

        @contextmanager
        def connection(self, timeout: float | None = None) -> Iterator[_MetaConn]:
            yield _MetaConn(meta)

        def close(self, timeout: float = 5.0) -> None:
            pass

    return _Pool


class _FailingPool:
    """connection()이 정해진 예외를 내거나(빌리기 실패) 연결을 준다."""

    attempts = 0
    error: BaseException | None = PoolTimeout("couldn't get a connection")

    def __init__(self, conninfo: str, **kwargs: Any) -> None:
        pass

    def open(self, wait: bool = True) -> None:
        pass

    @contextmanager
    def connection(self, timeout: float | None = None) -> Iterator[str]:
        type(self).attempts += 1
        if type(self).error is not None:
            raise type(self).error
        yield "conn"

    def close(self, timeout: float = 5.0) -> None:
        pass


# ---------------------------------------------------------------------------
# 1. postgres mode + 해시 임베더 (blocking)
# ---------------------------------------------------------------------------


def test_missing_embedding_key_falls_to_hashing_and_evidence_build_is_refused() -> None:
    env = {"NEON_DATABASE_URL": NEON, "VERCEL": "1"}  # OPENAI_API_KEY 없음
    config = comp.ServingConfig.from_env(env)
    settings, error = comp._llm_settings(env)
    assert error is None and settings is not None
    assert settings.embedding_provider == "hashing" and settings.embedding_dim == 1536

    pool = comp.PostgresPool(
        NEON, config, pool_factory=_meta_pool_factory({"embedding_dim": "1536"})
    )
    with pytest.raises(comp.ServingConfigError, match="hashing"):
        comp._evidence_builder(settings, None, pool, config)()

    info = comp.describe(config, env)
    assert "hashing" in info["embedding_error"]
    assert "neon-Secret-pw" not in str(info)


def test_hashing_refusal_fails_only_the_evidence_card_and_logs_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="housing_rag")
    env = {"DATABASE_URL": LOCAL, "HOUSING_RAG_DATABASE": "local", "LLM_PROVIDER": "rule"}
    app = comp.create_serving_app(env, warm=False)
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("notice evidence card will fail" in r.getMessage() for r in errors)
    assert "local-Secret-pw" not in "\n".join(r.getMessage() for r in caplog.records)
    with TestClient(app) as client:
        assert "hashing" in client.get("/api/health").json()["embedding_error"]

    # 근거 도구는 접속하기 전에 설정 오류로 끝난다 (다른 카드는 영향 없음, 다음 요청에서 다시 확인)
    config = comp.ServingConfig.from_env(env)
    settings, _ = comp._llm_settings(env)
    pool = comp.PostgresPool(LOCAL, config, pool_factory=_FailingPool)
    _FailingPool.attempts = 0
    lazy = comp.LazyEvidenceTool(comp._evidence_builder(settings, None, pool, config))
    for _ in range(2):
        with pytest.raises(comp.ServingConfigError):
            lazy.search("q", QueryConditions())
    assert _FailingPool.attempts == 0


def test_hashing_is_allowed_only_with_explicit_flag() -> None:
    env = {"DATABASE_URL": LOCAL, "ALLOW_HASHING_EMBEDDER": "1", "EMBEDDING_DIM": "32"}
    config = comp.ServingConfig.from_env(env)
    settings, _ = comp._llm_settings(env)
    assert settings is not None and comp.embedding_config_error(settings, config) is None
    pool = comp.PostgresPool(
        LOCAL,
        config,
        pool_factory=_meta_pool_factory({"embedding_dim": "32", "embedding_model": "hashing"}),
    )
    tool = comp._evidence_builder(settings, None, pool, config)()
    assert type(tool).__name__ == "HybridNoticeSearch"


def test_demo_mode_does_not_need_embedding_check() -> None:
    config = comp.ServingConfig.from_env({})
    settings, _ = comp._llm_settings({})
    assert comp.embedding_config_error(settings, config) is None


# ---------------------------------------------------------------------------
# 1b. 같은 차원 · 다른 모델
# ---------------------------------------------------------------------------


def test_same_dim_different_model_is_rejected() -> None:
    serving = LLMSettings(embedding_provider="openai", embedding_dim=1024)
    meta = {"embedding_dim": "1024", "embedding_model": "local:BAAI/bge-m3"}
    with pytest.raises(comp.EmbeddingModelMismatch):
        comp.check_stored_embedding(meta, serving)


def test_same_model_through_other_provider_is_accepted() -> None:
    serving = LLMSettings(embedding_provider="local", embedding_dim=1024)
    comp.check_stored_embedding(
        {"embedding_dim": "1024", "embedding_model": "hosted:baai/bge-m3"}, serving
    )
    openai = LLMSettings(embedding_provider="openai", embedding_dim=512)
    assert comp.embedding_identity(openai) == "openai:text-embedding-3-small"
    comp.check_stored_embedding(
        {"embedding_dim": "512", "embedding_model": "openai:text-embedding-3-small"}, openai
    )


def test_dim_mismatch_still_detected_and_missing_model_is_warned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    serving = LLMSettings(embedding_provider="openai", embedding_dim=1536)
    with pytest.raises(comp.EmbeddingDimMismatch):
        comp.check_stored_embedding({"embedding_dim": "512"}, serving)
    caplog.set_level(logging.WARNING, logger="housing_rag")
    comp.check_stored_embedding({"embedding_dim": "1536"}, serving)
    assert any("no embedding_model" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------------------
# 2. 로그 비밀값: 트레이스백·propagate=False 핸들러
# ---------------------------------------------------------------------------


def _emit_exception(logger: logging.Logger) -> None:
    try:
        raise OSError("cannot reach postgresql://u:TopSecret77@h/db")
    except OSError:
        logger.exception("failed")


def test_redacting_filter_cleans_traceback_text() -> None:
    record_holder: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            record_holder.append(record)

    handler = _Keep()
    handler.addFilter(comp.RedactingFilter(["TopSecret77"]))
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("test.redact.traceback")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        _emit_exception(logger)
    finally:
        logger.removeHandler(handler)
    formatted = handler.format(record_holder[0])
    assert "TopSecret77" not in formatted
    assert "OSError" in formatted and "Traceback" in formatted


def test_configure_logging_guards_non_propagating_logger_handlers() -> None:
    import io

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger = logging.getLogger("uvicorn.error.test-guard")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        comp.configure_logging({"DATABASE_URL": "postgresql://u:TopSecret77@h/db"})
        assert any(isinstance(f, comp.RedactingFilter) for f in handler.filters)
        _emit_exception(logger)
        logger.error("dsn %s", "postgresql://u:TopSecret77@h/db")
    finally:
        logger.removeHandler(handler)
    assert "TopSecret77" not in stream.getvalue()
    assert "Traceback" in stream.getvalue()


# ---------------------------------------------------------------------------
# 3. Neo4j 인증 실패 쿨다운
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["auth", "rate_limit"])
def test_neo4j_auth_failure_cools_down_longer(kind: str) -> None:
    from neo4j.exceptions import AuthError, ClientError, Neo4jError

    if kind == "auth":
        error: Exception = AuthError("The client is unauthorized due to authentication failure.")
    else:
        error = Neo4jError._hydrate_neo4j(
            code="Neo.ClientError.Security.AuthenticationRateLimit", message="too many"
        )
        assert isinstance(error, ClientError)
    now = [0.0]
    calls: list[int] = []

    class _Service:
        def recommend(self, conditions: QueryConditions) -> CommuteResult:
            calls.append(1)
            raise error

    tool = comp.Neo4jCommuteTool(
        "bolt://x",
        ("neo4j", "wrong"),
        retry_after_s=30,
        auth_retry_after_s=300,
        clock=lambda: now[0],
        driver_factory=lambda: object(),
        service_factory=lambda driver: _Service(),
    )
    conditions = QueryConditions(commute_destination="정부세종청사")
    with pytest.raises(type(error)):
        tool.recommend(conditions)
    now[0] = 100.0  # 일반 쿨다운(30초)은 지났어도 인증 실패는 더 기다린다
    with pytest.raises(comp.CommuteCoolingDown):
        tool.recommend(conditions)
    now[0] = 301.0
    with pytest.raises(type(error)):
        tool.recommend(conditions)
    assert len(calls) == 2


def test_neo4j_other_client_errors_do_not_cool_down() -> None:
    from neo4j.exceptions import Neo4jError

    error = Neo4jError._hydrate_neo4j(code="Neo.ClientError.Statement.SyntaxError", message="x")

    class _Service:
        def recommend(self, conditions: QueryConditions) -> CommuteResult:
            raise error

    tool = comp.Neo4jCommuteTool(
        "bolt://x",
        ("neo4j", "pw"),
        driver_factory=lambda: object(),
        service_factory=lambda driver: _Service(),
    )
    for _ in range(2):
        with pytest.raises(type(error)):
            tool.recommend(QueryConditions(commute_destination="오송역"))


def test_config_passes_auth_cooldown_to_tool() -> None:
    config = comp.ServingConfig.from_env(
        {"NEO4J_URI": "bolt://x", "NEO4J_AUTH_RETRY_AFTER_S": "120"}
    )
    tool, close = comp._commute_tool(config)
    assert isinstance(tool, comp.Neo4jCommuteTool) and close is not None
    assert tool._auth_retry_after_s == 120.0


# ---------------------------------------------------------------------------
# 4. Postgres 풀 대기 시간 < 도구 타임아웃, 연결 실패 쿨다운
# ---------------------------------------------------------------------------


def test_pool_timeout_default_is_shorter_than_tool_timeout() -> None:
    config = comp.ServingConfig.from_env({})
    assert config.pool_timeout_s == 2.0 < config.agent.tool_timeout_s
    tight = comp.ServingConfig.from_env({"AGENT_TOOL_TIMEOUT_S": "2"})
    assert tight.pool_timeout_s == pytest.approx(1.4)
    with pytest.raises(comp.ServingConfigError, match="PG_POOL_TIMEOUT_S"):
        comp.ServingConfig.from_env({"PG_POOL_TIMEOUT_S": "3"})  # 도구 타임아웃(3초)과 같다


def _failing_pool(error: BaseException | None, clock: list[float]) -> comp.PostgresPool:
    _FailingPool.attempts = 0
    _FailingPool.error = error
    config = comp.ServingConfig.from_env({"DATABASE_URL": LOCAL, "PG_RETRY_AFTER_S": "5"})
    return comp.PostgresPool(LOCAL, config, pool_factory=_FailingPool, clock=lambda: clock[0])


def test_unreachable_database_cools_down_then_retries() -> None:
    clock = [0.0]
    pool = _failing_pool(PoolTimeout("couldn't get a connection after 2.00 sec"), clock)
    with pytest.raises(PoolTimeout), pool.connection():
        pass
    with pytest.raises(comp.DatabaseCoolingDown), pool.connection():
        pass
    assert _FailingPool.attempts == 1  # 쿨다운 중에는 풀 대기를 하지 않는다
    clock[0] = 6.0
    _FailingPool.error = None
    with pool.connection() as conn:
        assert conn == "conn"
    assert _FailingPool.attempts == 2


def test_saturation_and_body_errors_do_not_cool_down() -> None:
    clock = [0.0]
    pool = _failing_pool(None, clock)
    with pool.connection():  # 하나를 빌려 둔 채로 (포화 상황)
        _FailingPool.error = PoolTimeout("busy")
        with pytest.raises(PoolTimeout), pool.connection():
            pass
    _FailingPool.error = TooManyRequests("queue full")
    with pytest.raises(TooManyRequests), pool.connection():
        pass
    _FailingPool.error = None
    with pytest.raises(ValueError), pool.connection():
        raise ValueError("query failed")  # 빌린 뒤 본문 오류
    with pool.connection() as conn:  # 어느 것도 쿨다운을 걸지 않았다
        assert conn == "conn"


# ---------------------------------------------------------------------------
# 6. 데모 응답 표시
# ---------------------------------------------------------------------------


def test_demo_responses_carry_data_source_header(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="housing_rag")
    app = comp.create_serving_app({"VERCEL": "1", "VERCEL_ENV": "production"}, warm=False)
    assert any(r.levelno == logging.ERROR and "DEMO" in r.getMessage() for r in caplog.records)
    with TestClient(app) as client:
        response = client.post("/api/ask", json={"question": "세종 신혼부부 특별공급 경쟁률"})
        health = client.get("/api/health")
    assert response.status_code == 200
    assert response.headers[comp.DATA_SOURCE_HEADER] == "demo"
    assert health.headers[comp.DATA_SOURCE_HEADER] == "demo"


# ---------------------------------------------------------------------------
# 7. 숫자 설정 오류
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["PG_POOL_MAX_SIZE", "PG_POOL_TIMEOUT_S", "PG_PREPARE_THRESHOLD", "AGENT_TOOL_TIMEOUT_S"],
)
def test_non_numeric_settings_raise_config_error_without_value(name: str) -> None:
    with pytest.raises(comp.ServingConfigError) as info:
        comp.ServingConfig.from_env({name: "abc-secretish"})
    assert name in str(info.value) and "abc-secretish" not in str(info.value)


def test_non_finite_float_is_rejected() -> None:
    with pytest.raises(comp.ServingConfigError):
        comp.ServingConfig.from_env({"NEO4J_TIMEOUT_S": "nan"})


# ---------------------------------------------------------------------------
# 5. postgres + Neo4j 진입점 import·조립: 소켓 접속 0회
# ---------------------------------------------------------------------------

_GUARD = r"""
import os, runpy, socket, sys
attempts = []
def _blocked(*args, **kwargs):
    attempts.append(args[:1])
    raise OSError("network blocked by test")
socket.socket.connect = lambda self, *a, **k: _blocked(*a)
socket.socket.connect_ex = lambda self, *a, **k: _blocked(*a)
socket.getaddrinfo = _blocked
socket.create_connection = _blocked
for name in list(os.environ):
    if name.endswith(('DATABASE_URL', 'DIRECT_URL')) or name.startswith(('NEO4J', 'OPENAI')):
        del os.environ[name]
os.environ.update({
    'NEON_DATABASE_URL': 'postgresql://u:p@ep-x-pooler.invalid/h',
    'NEO4J_URI': 'bolt://neo4j.invalid:7687',
    'NEO4J_PASSWORD': 'pw',
    'VERCEL': '1',
    'LLM_PROVIDER': 'rule',
    'EMBEDDING_PROVIDER': 'openai',
    'OPENAI_API_KEY': 'sk-test-not-used-0000',
})
os.chdir(sys.argv[1])
ns = runpy.run_path(sys.argv[2])
app = ns['app']
from housing_rag import composition
built = composition.build_components(dict(os.environ), warm=False)
built.close()
print('ATTEMPTS=%d' % len(attempts))
print('MODE=' + built.mode)
print('LOADED=' + ','.join(m for m in sys.argv[3].split(',') if m in sys.modules))
"""


def test_postgres_entrypoint_import_and_assembly_make_no_network_calls() -> None:
    heavy = "torch,sentence_transformers,pyspark,pdfplumber,pdfminer,pyarrow,numpy,neo4j"
    result = subprocess.run(
        [sys.executable, "-c", _GUARD, str(ROOT / "tests"), str(ROOT / "api" / "index.py"), heavy],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        cwd=str(ROOT / "tests"),
    )
    assert result.returncode == 0, result.stderr[-2000:]
    lines = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    assert lines["ATTEMPTS"] == "0"
    assert lines["MODE"] == "postgres"
    # 조립까지는 neo4j 드라이버(→ 로컬 .venv에서는 pyarrow·numpy)도 불러오지 않는다
    assert lines["LOADED"] == ""
