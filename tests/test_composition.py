"""운영 조립 루트(housing_rag.composition)와 Vercel 배포 설정 테스트. 네트워크를 쓰지 않는다."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import threading
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from housing_rag import composition as comp
from housing_rag.agent.graph import AgentSettings
from housing_rag.analytics.commute_cypher import CommuteUnavailable
from housing_rag.domain import CommuteResult, QueryConditions, ToolNeedsInfo

ROOT = Path(__file__).resolve().parents[1]
NEON = "postgresql://neon_user:neon-Secret-pw@ep-x-pooler.ap-southeast-1.aws.neon.tech/housing"
LOCAL = "postgresql://housing:local-Secret-pw@localhost:5432/housing"
# 닫힌 포트: 연결을 시도하면 바로 실패한다 (테스트는 시도 자체가 없어야 하는 곳에 쓴다)
UNREACHABLE = "postgresql://u:unreach-Secret-pw@127.0.0.1:1/x?connect_timeout=1"
QUESTION = "세종 신혼부부 특별공급 확인 항목과 경쟁률 알려줘. 직장은 정부세종청사야. 통근도 봐줘."
HEAVY_MODULES = ("torch", "sentence_transformers", "pyspark", "pdfplumber", "pyarrow", "pdfminer")


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------


def test_auto_prefers_neon_pooled_url() -> None:
    config = comp.ServingConfig.from_env({"NEON_DATABASE_URL": NEON, "DATABASE_URL": LOCAL})
    assert config.database_url == NEON
    assert config.database_env == "NEON_DATABASE_URL"
    assert config.mode == "postgres" and config.pooled


def test_local_choice_uses_database_url() -> None:
    env = {"NEON_DATABASE_URL": NEON, "DATABASE_URL": LOCAL, "HOUSING_RAG_DATABASE": "local"}
    config = comp.ServingConfig.from_env(env)
    assert config.database_url == LOCAL and config.database_env == "DATABASE_URL"
    assert not config.pooled


def test_direct_url_is_never_used_for_serving() -> None:
    config = comp.ServingConfig.from_env({"NEON_DIRECT_URL": NEON})
    assert config.mode == "demo" and config.database_url is None


def test_no_database_means_demo_mode() -> None:
    assert comp.ServingConfig.from_env({}).mode == "demo"
    explicit = comp.ServingConfig.from_env({"HOUSING_RAG_DATABASE": "neon", "DATABASE_URL": LOCAL})
    assert explicit.mode == "demo"  # neon을 골랐는데 주소가 없으면 로컬로 몰래 넘어가지 않는다


def test_invalid_database_choice_is_rejected() -> None:
    with pytest.raises(comp.ServingConfigError):
        comp.ServingConfig.from_env({"HOUSING_RAG_DATABASE": "prod"})


def test_config_repr_and_summary_hide_secrets() -> None:
    env = {"NEON_DATABASE_URL": NEON, "NEO4J_URI": "bolt://h:7687", "NEO4J_PASSWORD": "neo-pw-123"}
    config = comp.ServingConfig.from_env(env)
    text = repr(config) + str(config) + json.dumps(config.summary())
    for secret in ("neon-Secret-pw", "neon_user", "ep-x-pooler", "neo-pw-123", "bolt://h"):
        assert secret not in text
    assert config.summary()["commute"] == "neo4j"


def test_serverless_detection_and_pool_settings() -> None:
    env = {"VERCEL": "1", "PG_POOL_MAX_SIZE": "2", "PG_PREPARE_THRESHOLD": "none"}
    config = comp.ServingConfig.from_env(env)
    assert config.serverless
    assert config.pool_max_size == 2 and config.prepare_threshold is None
    assert comp.ServingConfig.from_env({}).prepare_threshold == 5


def test_agent_settings_from_env_validates_budget() -> None:
    settings = comp.agent_settings_from_env({"AGENT_TOOL_TIMEOUT_S": "2.5"})
    assert settings.tool_timeout_s == 2.5
    assert settings.request_budget_s == AgentSettings().request_budget_s
    with pytest.raises(ValueError):  # 4 + 8 + 1 > 9: 도구 하나가 멈추면 504가 되는 설정
        comp.agent_settings_from_env({"AGENT_TOOL_TIMEOUT_S": "8"})


def test_serving_llm_env_defaults_do_not_override_explicit_values() -> None:
    env = comp.serving_llm_env({"EMBEDDING_TIMEOUT_S": "5"})
    assert env["EMBEDDING_TIMEOUT_S"] == "5"
    assert env["EMBEDDING_MAX_RETRIES"] == "0"  # 재시도 대신 HedgedEmbedder가 겹쳐 보낸다
    assert env["EMBEDDING_CACHE_PATH"] == "off"  # 서빙은 디스크 캐시를 쓰지 않는다


# ---------------------------------------------------------------------------
# 비밀값 지우기
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "leak"),
    [
        (f"connection failed: {NEON}", "neon-Secret-pw"),
        ("dsn: postgres://admin:hunter22@db:5432/x", "hunter22"),
        ("neo4j+s://neo4j:pw-neo@abc.databases.neo4j.io", "pw-neo"),
        ("password=hunter22 host=x", "hunter22"),
        ("bad key sk-proj-ABCDEFGHIJKLMNOP123", "ABCDEFGHIJKLMNOP123"),
    ],
)
def test_redact_secrets(raw: str, leak: str) -> None:
    cleaned = comp.redact_secrets(raw)
    assert leak not in cleaned
    assert "***" in cleaned


def test_redact_known_secret_values() -> None:
    assert "plain-token-value" not in comp.redact_secrets(
        "oops plain-token-value", ["plain-token-value"]
    )


def test_redacting_filter_cleans_library_logs() -> None:
    record = logging.LogRecord(
        "psycopg.pool", logging.WARNING, __file__, 1, "dsn %s", (NEON,), None
    )
    assert comp.RedactingFilter([]).filter(record)
    assert "neon-Secret-pw" not in record.getMessage()


def test_secret_values_reads_known_env_names() -> None:
    values = comp.secret_values({"OPENAI_API_KEY": " sk-x ", "UNRELATED": "v", "DATABASE_URL": ""})
    assert values == ("sk-x",)


# ---------------------------------------------------------------------------
# 앱 (demo / postgres 연결 없음)
# ---------------------------------------------------------------------------


def test_demo_app_answers_all_cards_without_network() -> None:
    app = comp.create_serving_app({}, warm=False)
    with TestClient(app) as client:
        assert client.get("/api/health").json()["graph_built"] is False
        response = client.post("/api/ask", json={"question": QUESTION})
        health = client.get("/api/health").json()
    body = response.json()
    assert response.status_code == 200
    assert {c["kind"]: c["status"] for c in body["cards"]} == {
        "notice_checklist": "ok",
        "competition": "ok",
        "commute": "ok",
    }
    assert health["mode"] == "demo" and health["graph_built"] is True
    assert health["llm_provider"] == "rule"


def test_create_app_does_not_connect_and_health_hides_secrets() -> None:
    env = {
        "NEON_DATABASE_URL": UNREACHABLE,
        "EMBEDDING_PROVIDER": "hashing",
        "LLM_PROVIDER": "rule",
    }
    started = time.perf_counter()
    app = comp.create_serving_app(env, warm=False)
    assert time.perf_counter() - started < 2.0
    with TestClient(app) as client:
        health = client.get("/api/health")
    assert health.json()["mode"] == "postgres"
    assert health.json()["database"] == "NEON_DATABASE_URL"
    assert "unreach-Secret-pw" not in health.text and "127.0.0.1" not in health.text
    assert not app.state.serving_components  # 그래프는 첫 질문 때 만든다


def test_unreachable_db_fails_cards_not_request(caplog: pytest.LogCaptureFixture) -> None:
    env = {
        "DATABASE_URL": UNREACHABLE,
        "EMBEDDING_PROVIDER": "hashing",
        "ALLOW_HASHING_EMBEDDER": "1",  # 연결 실패 경로를 본다 (임베딩 거절이 먼저 나지 않게)
        "LLM_PROVIDER": "rule",
        "PG_POOL_TIMEOUT_S": "1",
        "PG_CONNECT_TIMEOUT_S": "1",
        "AGENT_TOOL_TIMEOUT_S": "2",
        "AGENT_EXTRACTOR_TIMEOUT_S": "2",
    }
    caplog.set_level(logging.INFO)
    app = comp.create_serving_app(env, warm=False)
    with TestClient(app) as client:
        response = client.post("/api/ask", json={"question": QUESTION})
    body = response.json()
    assert response.status_code == 200
    statuses = {c["kind"]: c["status"] for c in body["cards"]}
    assert statuses == {
        "notice_checklist": "temporary_failure",
        "competition": "temporary_failure",
        "commute": "temporary_failure",
    }
    assert body["data_as_of"] is None
    commute = next(c for c in body["cards"] if c["kind"] == "commute")
    assert commute["error_type"] == "CommuteNotConfigured"
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "unreach-Secret-pw" not in logged
    assert "정부세종청사" not in logged and "신혼부부" not in logged  # 질문 원문 없음
    for built in app.state.serving_components:
        built.close()


# ---------------------------------------------------------------------------
# 풀
# ---------------------------------------------------------------------------


class _FakePool:
    created: list[dict[str, Any]] = []

    def __init__(self, conninfo: str, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.opened: bool | None = None
        self.closed = False
        _FakePool.created.append(kwargs)

    @staticmethod
    def check_connection(conn: Any) -> None:  # pragma: no cover - 표식용
        return None

    def open(self, wait: bool = True) -> None:
        self.opened = wait

    @contextmanager
    def connection(self, timeout: float | None = None):
        yield ("conn", timeout)

    def close(self, timeout: float = 5.0) -> None:
        self.closed = True


def test_pool_is_lazy_small_and_serverless_friendly() -> None:
    _FakePool.created.clear()
    config = comp.ServingConfig.from_env({"DATABASE_URL": LOCAL, "PG_POOL_TIMEOUT_S": "2"})
    pool = comp.PostgresPool(LOCAL, config, pool_factory=_FakePool)
    assert _FakePool.created == []  # 만들기만 해서는 열지 않는다
    with pool.connection() as conn:
        assert conn == ("conn", 2.0)
    with pool.connection():
        pass
    assert len(_FakePool.created) == 1
    kwargs = _FakePool.created[0]
    assert kwargs["min_size"] == 0 and kwargs["max_size"] == 4
    assert kwargs["max_idle"] == 60.0 and kwargs["open"] is False
    assert kwargs["kwargs"]["autocommit"] is True
    assert kwargs["kwargs"]["prepare_threshold"] == 5
    assert kwargs["check"] is _FakePool.check_connection
    pool.close()
    with pytest.raises(RuntimeError):
        pool.connection()


def test_stored_embedding_dim_mismatch_is_detected() -> None:
    class _Conn:
        def __init__(self, value: str | None) -> None:
            self.value = value

        def execute(self, sql: str) -> Any:
            row = None if self.value is None else (self.value,)
            return type("R", (), {"fetchone": lambda _self: row})()

    @contextmanager
    def factory_for(value: str | None):
        yield _Conn(value)

    assert comp.stored_embedding_dim(lambda: factory_for("512")) == 512
    assert comp.stored_embedding_dim(lambda: factory_for(None)) is None


def test_lazy_evidence_retries_build_after_failure() -> None:
    attempts: list[int] = []

    class _Tool:
        def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list:
            return ["hit"]

    def build() -> Any:
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError(f"cannot reach {NEON}")
        return _Tool()

    lazy = comp.LazyEvidenceTool(build, secrets=[NEON])
    with pytest.raises(OSError):
        lazy.search("q", QueryConditions())
    assert lazy.search("q", QueryConditions()) == ["hit"]
    assert len(attempts) == 2


def test_local_embedding_is_refused_on_serverless() -> None:
    from housing_rag.llm.settings import LLMSettings

    config = comp.ServingConfig.from_env({"VERCEL": "1", "DATABASE_URL": LOCAL})
    settings = LLMSettings(embedding_provider="local", embedding_dim=1024)
    build = comp._evidence_builder(settings, None, comp.PostgresPool(LOCAL, config), config)
    with pytest.raises(comp.ServingConfigError, match="serverless"):
        build()


# ---------------------------------------------------------------------------
# 통근
# ---------------------------------------------------------------------------


def test_not_configured_commute_raises_plain_error() -> None:
    with pytest.raises(comp.CommuteNotConfigured):
        comp.NotConfiguredCommuteTool().recommend(QueryConditions(commute_destination="오송역"))


def test_neo4j_commute_cools_down_after_connectivity_failure() -> None:
    now = [100.0]
    calls: list[str] = []

    class _Service:
        def recommend(self, conditions: QueryConditions) -> CommuteResult:
            calls.append("query")
            raise CommuteUnavailable("down")

    tool = comp.Neo4jCommuteTool(
        "bolt://x",
        ("neo4j", "pw"),
        retry_after_s=30,
        clock=lambda: now[0],
        driver_factory=lambda: object(),
        service_factory=lambda driver: _Service(),
    )
    conditions = QueryConditions(commute_destination="정부세종청사")
    with pytest.raises(CommuteUnavailable):
        tool.recommend(conditions)
    with pytest.raises(comp.CommuteCoolingDown):  # 30초 안에는 연결을 다시 기다리지 않는다
        tool.recommend(conditions)
    now[0] += 31
    with pytest.raises(CommuteUnavailable):
        tool.recommend(conditions)
    assert calls == ["query", "query"]


def test_neo4j_commute_passes_needs_info_through_without_cooldown() -> None:
    class _Service:
        def recommend(self, conditions: QueryConditions) -> CommuteResult:
            raise ToolNeedsInfo("통근지를 알려 주세요")

    tool = comp.Neo4jCommuteTool(
        "bolt://x",
        ("neo4j", "pw"),
        driver_factory=lambda: object(),
        service_factory=lambda driver: _Service(),
    )
    for _ in range(2):
        with pytest.raises(ToolNeedsInfo):
            tool.recommend(QueryConditions(commute_destination="어딘가"))


def test_neo4j_driver_is_created_once_under_concurrency() -> None:
    created: list[int] = []

    class _Service:
        def recommend(self, conditions: QueryConditions) -> CommuteResult:
            return CommuteResult("정부세종청사", ())

    def driver_factory() -> object:
        created.append(1)
        time.sleep(0.05)
        return object()

    tool = comp.Neo4jCommuteTool(
        "bolt://x",
        ("neo4j", "pw"),
        driver_factory=driver_factory,
        service_factory=lambda driver: _Service(),
    )
    threads = [
        threading.Thread(
            target=tool.recommend, args=(QueryConditions(commute_destination="오송역"),)
        )
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(created) == 1


# ---------------------------------------------------------------------------
# Vercel 배포 설정과 번들
# ---------------------------------------------------------------------------


def test_vercel_json_pins_region_duration_and_entrypoint() -> None:
    config = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))
    assert config["regions"] == ["sin1"]  # Neon ap-southeast-1(싱가포르)와 같은 곳
    assert config["framework"] == "fastapi"
    function = config["functions"]["api/index.py"]
    budget = AgentSettings().request_budget_s
    assert budget < function["maxDuration"] <= 300  # Hobby 최대 300초
    excluded = function["excludeFiles"]
    for folder in ("tests/**", "data/**", "eval/**", ".venv/**"):
        assert folder in excluded
    assert len(excluded) <= 256  # vercel.json 스키마 상한

    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["tool"]["vercel"]["entrypoint"] == "api.index:app"
    assert (ROOT / "api" / "index.py").is_file()
    assert (ROOT / ".python-version").read_text(encoding="utf-8").strip() == "3.13"


def test_serving_dependencies_exclude_heavy_packages() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    base = " ".join(pyproject["project"]["dependencies"]).lower()
    for heavy in ("torch", "sentence-transformers", "pyspark", "pdfplumber", "pyarrow"):
        assert heavy not in base
    assert "pool" in base  # psycopg[binary,pool]


def test_vercelignore_keeps_secrets_and_raw_data_out_of_upload() -> None:
    lines = (ROOT / ".vercelignore").read_text(encoding="utf-8").splitlines()
    assert "/*" in lines  # 허용 목록 방식
    allowed = {line[1:] for line in lines if line.startswith("!")}
    assert {"api", "src", "pyproject.toml", "vercel.json"} <= allowed
    assert not {".env", "data", "tests", "eval", ".venv"} & allowed


def test_entrypoint_import_is_offline_and_skips_ingest_dependencies() -> None:
    """api/index.py import + 그래프 조립까지 무거운 적재 의존성을 불러오지 않는다."""
    script = f"""
import runpy, sys, os
for name in list(os.environ):
    if name.endswith('DATABASE_URL') or name.endswith('DIRECT_URL') or name.startswith('NEO4J'):
        del os.environ[name]
os.environ['LLM_PROVIDER'] = 'rule'
os.environ['EMBEDDING_PROVIDER'] = 'hashing'
os.chdir(sys.argv[1])  # .env 없는 곳에서 (배포 번들과 같음)
ns = runpy.run_path({str(ROOT / "api" / "index.py")!r})
app = ns['app']
from fastapi.testclient import TestClient
with TestClient(app) as client:
    r = client.post('/api/ask', json={{'question': '세종 신혼부부 특별공급 경쟁률'}})
    assert r.status_code == 200, r.text
heavy = [m for m in {HEAVY_MODULES!r} if m in sys.modules]
print('HEAVY=' + ','.join(heavy))
"""
    empty_dir = ROOT / "tests"  # .env가 없는 디렉터리
    result = subprocess.run(
        [sys.executable, "-c", script, str(empty_dir)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        cwd=str(ROOT / "tests"),
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "HEAVY=\n" in result.stdout or result.stdout.strip().endswith("HEAVY=")
