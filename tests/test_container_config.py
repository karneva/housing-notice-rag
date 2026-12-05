"""컨테이너 설정(Dockerfile ENV, docker-compose app)이 실제 코드와 맞는지 확인한다.

이미지를 빌드하지 않고도 진입점 오타(없는 모듈, 팩토리 플래그 누락, 없는 헬스 경로)를
단위 테스트에서 잡는다. CI docker-build 잡은 같은 설정으로 컨테이너를 실제로 띄워 본다.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from uvicorn.importer import import_from_string

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
COMPOSE = ROOT / "docker-compose.yml"

DB_ENVS = ("NEON_DATABASE_URL", "NEON_DIRECT_URL", "DATABASE_URL", "HOUSING_RAG_DATABASE")


def runtime_env() -> dict[str, str]:
    """runtime 스테이지(마지막 FROM 이후)의 ENV 키=값. 줄 이음(\\)을 합쳐서 읽는다."""
    text = DOCKERFILE.read_text(encoding="utf-8")
    text = re.sub(r"\\\n", " ", text)
    stage = text.split("\nFROM ")[-1]
    env: dict[str, str] = {}
    for line in stage.splitlines():
        if line.startswith("ENV "):
            for key, value in re.findall(r"([A-Z_][A-Z0-9_]*)=(\S+)", line):
                env[key] = value.strip('"')
    return env


def test_runtime_env_names_entrypoint_and_health_path() -> None:
    env = runtime_env()
    assert env.get("APP_MODULE"), env
    assert env.get("HEALTHCHECK_PATH", "").startswith("/"), env
    assert env.get("UVICORN_FACTORY", "false").lower() in ("true", "false"), env


@pytest.fixture
def serving_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """이미지 안과 같은 조건: 작업 디렉터리에 .env 없음, DB 주소 없음(→ demo)."""
    import housing_rag.composition as composition

    monkeypatch.chdir(tmp_path)
    for name in DB_ENVS:
        monkeypatch.delenv(name, raising=False)
    # 루트 로거에 핸들러·필터를 다는 부작용은 pytest 로그 캡처와 섞이지 않게 막는다.
    monkeypatch.setattr(composition, "configure_logging", lambda env=None: None)


def test_app_module_starts_and_health_path_answers(serving_env: None) -> None:
    env = runtime_env()
    target = import_from_string(env["APP_MODULE"])  # uvicorn과 같은 방식으로 찾는다
    if env.get("UVICORN_FACTORY", "false").lower() == "true":
        assert callable(target) and not isinstance(target, FastAPI), "팩토리가 아니다"
        app = target()
    else:
        app = target
    assert isinstance(app, FastAPI)

    with TestClient(app) as client:
        response = client.get(env["HEALTHCHECK_PATH"])
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["mode"] == "demo"


def test_compose_app_defaults_to_in_network_database() -> None:
    """.env에 NEON_DATABASE_URL이 있어도 compose app은 항상 compose postgres를 쓴다."""
    from housing_rag.composition import DATABASE_CHOICE_ENV, select_database

    text = COMPOSE.read_text(encoding="utf-8")
    app_block = text.split("\n  app:\n", 1)[1].split("\nvolumes:", 1)[0]
    # 덮어쓸 수 없는 고정값 (${...} 치환 없음)
    assert re.search(rf"^\s+{DATABASE_CHOICE_ENV}: local\s*$", app_block, re.M)
    assert re.search(r'^\s+NEON_DATABASE_URL: ""\s*$', app_block, re.M)
    assert "@postgres:5432/" in app_block
    # compose가 만드는 환경: env_file(.env)의 Neon 주소 위에 environment 값이 덮인다
    env = {
        "NEON_DATABASE_URL": "postgresql://u:p@neon.example/db",
        "DATABASE_URL": "postgresql://housing:housing@postgres:5432/housing",
        DATABASE_CHOICE_ENV: "local",
    }
    assert select_database(env) == (env["DATABASE_URL"], "DATABASE_URL")
    env["NEON_DATABASE_URL"] = ""  # auto여도 빈 Neon 주소는 건너뛴다
    env[DATABASE_CHOICE_ENV] = "auto"
    assert select_database(env)[1] == "DATABASE_URL"
