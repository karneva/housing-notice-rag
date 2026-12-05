"""운영 조립(composition)이 답변 생성기를 붙이는지, 화면 정적 파일이 패키지에 들어가는지.

- OPENAI_API_KEY가 있으면 그래프에 OpenAI 답변 생성기가 붙는다(네트워크 접속 없이 클라이언트만).
- 키가 없거나 ANSWER_PROVIDER=off면 붙지 않는다(카드만 응답, answer=null).
- 붙은 생성기는 POST /api/ask의 answer와 /api/ask/stream의 answer_delta·answer_final로 나온다.
- AGENT_ANSWER_TIMEOUT_S·AGENT_ANSWER_MAX_CONCURRENCY·AGENT_ANSWER_PROMPT_TRIM·
  AGENT_ANSWER_COMPETITION_NOTICE_LIMIT를 읽고 health에 보인다.
- 비편집 설치(wheel, Docker)에 api/static/*이 들어간다 (GET /, /static/*).
"""

from __future__ import annotations

import fnmatch
import json
import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from housing_rag import composition as comp
from housing_rag.agent import answer as answer_mod
from housing_rag.agent.answer import AnswerInput, DraftDelta, DraftDone, OpenAIAnswerComposer

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "housing_rag" / "api" / "static"
QUESTION = "세종 신혼부부 특별공급 확인 항목과 경쟁률 알려줘. 직장은 정부세종청사야. 통근도 봐줘."
FAKE_KEY = "sk-test-not-used-0000"


class EchoComposer:
    """첫 근거를 인용하는 한 문장 초안을 흘려보내는 가짜 생성기."""

    def __init__(self) -> None:
        self.calls = 0

    async def stream(self, answer_input: AnswerInput):  # noqa: ANN201
        self.calls += 1
        first = answer_input.sources[0].id
        draft = {
            "sentences": [
                {"section": "요약", "text": "공고 원문에서 확인하세요.", "citations": [first]}
            ],
            "missing_info": ["추가 정보를 알려 주세요."],
        }
        raw = json.dumps(draft, ensure_ascii=False)
        for i in range(0, len(raw), 8):
            yield DraftDelta(raw[i : i + 8])
        yield DraftDone("completed", text=raw, model="fake")


def _components(env: dict[str, str]) -> comp.ServingComponents:
    return comp.build_components(env, warm=False)


def test_openai_key_attaches_answer_composer_without_network() -> None:
    built = _components({"OPENAI_API_KEY": FAKE_KEY, "LLM_PROVIDER": "rule"})
    try:
        assert isinstance(built.graph.composer, OpenAIAnswerComposer)
    finally:
        built.close()


@pytest.mark.parametrize(
    "env",
    [
        {"LLM_PROVIDER": "rule"},  # 키 없음
        {"OPENAI_API_KEY": FAKE_KEY, "LLM_PROVIDER": "rule", "ANSWER_PROVIDER": "off"},
    ],
)
def test_no_key_or_answer_off_leaves_composer_unset(env: dict[str, str]) -> None:
    built = _components(env)
    try:
        assert built.graph.composer is None
    finally:
        built.close()


def test_invalid_answer_setting_disables_composer_and_hides_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("ERROR", logger="housing_rag.composition")
    env = {"OPENAI_API_KEY": FAKE_KEY, "LLM_PROVIDER": "rule", "ANSWER_PROVIDER": "claude"}
    built = _components(env)
    try:
        assert built.graph.composer is None
    finally:
        built.close()
    assert any("answer composer disabled" in r.getMessage() for r in caplog.records)
    assert FAKE_KEY not in caplog.text


def test_agent_answer_settings_from_env() -> None:
    settings = comp.agent_settings_from_env(
        {"AGENT_ANSWER_TIMEOUT_S": "12.5", "AGENT_ANSWER_MAX_CONCURRENCY": "3"}
    )
    assert settings.answer_timeout_s == 12.5 and settings.answer_max_concurrency == 3
    defaults = comp.agent_settings_from_env({})
    assert defaults.answer_timeout_s == 12.0
    assert defaults.answer_prompt_trim is True and defaults.answer_competition_notice_limit == 2
    tuned = comp.agent_settings_from_env(
        {"AGENT_ANSWER_PROMPT_TRIM": "0", "AGENT_ANSWER_COMPETITION_NOTICE_LIMIT": "0"}
    )
    assert tuned.answer_prompt_trim is False and tuned.answer_competition_notice_limit == 0
    with pytest.raises(comp.ServingConfigError):
        comp.agent_settings_from_env({"AGENT_ANSWER_COMPETITION_NOTICE_LIMIT": "-1"})


def test_health_reports_answer_enabled_without_secret() -> None:
    env = {"OPENAI_API_KEY": FAKE_KEY, "LLM_PROVIDER": "rule"}
    info = comp.describe(comp.ServingConfig.from_env(env), env)
    assert info["answer_enabled"] is True and info["answer_model"]
    assert info["answer_max_output_tokens"] == 1000
    assert info["answer_timeout_s"] == 12.0 and info["answer_prompt_trim"] is True
    assert info["answer_competition_notice_limit"] == 2
    assert FAKE_KEY not in json.dumps(info, ensure_ascii=False)
    assert comp.describe(comp.ServingConfig.from_env({}), {})["answer_enabled"] is False


@pytest.mark.parametrize(
    "extra",
    [
        {"ANSWER_PROVIDER": "claude"},  # 잘못된 공급자: 키가 있어도 생성기를 못 만든다
        {"ANSWER_PROVIDER": "off"},
        {"ANSWER_MAX_OUTPUT_TOKENS": "0"},  # 생성기 조립 실패
    ],
)
def test_describe_reports_answer_disabled_when_composer_not_built(extra: dict[str, str]) -> None:
    env = {"OPENAI_API_KEY": FAKE_KEY, "LLM_PROVIDER": "rule", **extra}
    info = comp.describe(comp.ServingConfig.from_env(env), env)
    assert info["answer_enabled"] is False
    assert "answer_model" not in info
    assert FAKE_KEY not in json.dumps(info, ensure_ascii=False)


def test_health_answer_enabled_follows_built_composer(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[Any] = []

    def fake_builder(settings: Any, *, env: Any = None, **_: Any) -> Any:
        built.append(None)
        return None  # 키가 있어도 생성기를 만들지 못한 경우

    monkeypatch.setattr(answer_mod, "build_answer_composer", fake_builder)
    env = {"OPENAI_API_KEY": FAKE_KEY, "LLM_PROVIDER": "rule"}
    app = comp.create_serving_app(env, warm=False)
    with TestClient(app) as client:
        before = client.get("/api/health").json()
        client.post("/api/ask", json={"question": QUESTION})
        after = client.get("/api/health").json()
    assert before["answer_enabled"] is False and "answer_model" not in before
    assert after["graph_built"] is True and after["answer_enabled"] is False
    assert len(built) == 1  # 설명과 그래프가 같은 조립 결과를 쓴다


def test_health_reports_model_of_built_composer(monkeypatch: pytest.MonkeyPatch) -> None:
    composer = EchoComposer()
    composer.model = "configured-answer-model"  # type: ignore[attr-defined]
    monkeypatch.setattr(answer_mod, "build_answer_composer", lambda *a, **k: composer)
    app = comp.create_serving_app({"LLM_PROVIDER": "rule"}, warm=False)  # 키 없음
    with TestClient(app) as client:
        body = client.get("/api/health").json()
        client.post("/api/ask", json={"question": QUESTION})
        built = app.state.serving_components[-1]
        after = client.get("/api/health").json()
    assert built.graph.composer is composer
    assert body["answer_enabled"] is True and body["answer_model"] == "configured-answer-model"
    assert after["answer_enabled"] is True


def test_serving_app_returns_answer_and_streams_it(monkeypatch: pytest.MonkeyPatch) -> None:
    composer = EchoComposer()
    seen: list[Any] = []

    def fake_builder(settings: Any, *, env: Any = None, **_: Any) -> EchoComposer:
        seen.append(settings)
        return composer

    monkeypatch.setattr(answer_mod, "build_answer_composer", fake_builder)
    app = comp.create_serving_app({"LLM_PROVIDER": "rule"}, warm=False)
    with TestClient(app) as client:
        body = client.post("/api/ask", json={"question": QUESTION}).json()
        stream = client.post("/api/ask/stream", json={"question": QUESTION}).text
    assert seen and seen[0] is not None
    assert body["answer"] is not None
    assert body["answer"]["source"] in ("llm", "fallback")
    assert "event: answer_delta" in stream and "event: answer_final" in stream
    assert composer.calls == 2


# --- 정적 파일 패키징 -------------------------------------------------------------


def _package_data_patterns() -> list[str]:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    return pyproject["tool"]["setuptools"]["package-data"]["housing_rag"]


def test_static_files_are_declared_as_package_data() -> None:
    patterns = _package_data_patterns()
    files = sorted(p.name for p in STATIC.iterdir() if p.is_file())
    assert {"index.html", "app.js", "app.css"} <= set(files)
    for name in files:
        rel = f"api/static/{name}"
        assert any(fnmatch.fnmatch(rel, pat) for pat in patterns), rel


@pytest.mark.integration  # wheel 빌드(수 초)라 기본 실행에서 뺀다
def test_built_wheel_contains_static_files(tmp_path: Path) -> None:
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            str(ROOT),
            "--no-deps",
            "--no-build-isolation",
            "-q",
            "-w",
            str(tmp_path),
        ],
        check=True,
        timeout=300,
    )
    wheel = next(tmp_path.glob("housing_rag-*.whl"))
    names = set(zipfile.ZipFile(wheel).namelist())
    for name in ("index.html", "app.js", "app.css"):
        assert f"housing_rag/api/static/{name}" in names
    assert "housing_rag/llm/prices.toml" in names
