from __future__ import annotations

import pytest

from housing_rag.agent.conditions import (
    CLAUDE_MODEL,
    ClaudeExtractor,
    OpenAIExtractor,
    RuleBasedExtractor,
)
from housing_rag.llm.settings import LLMSettings, build_embedder, build_extractor, load_env
from housing_rag.store.embedding import BatchingEmbedder, HashingEmbedder, OpenAIEmbedder

SECRET = "sk-test-DO-NOT-LEAK-123"


def settings(**env: str) -> LLMSettings:
    return LLMSettings.from_env(env, env_file=None)


@pytest.mark.parametrize(
    ("env", "llm", "emb"),
    [
        ({}, "rule", "hashing"),
        ({"OPENAI_API_KEY": SECRET}, "openai", "openai"),
        ({"ANTHROPIC_API_KEY": SECRET}, "anthropic", "hashing"),
        ({"OPENAI_API_KEY": SECRET, "ANTHROPIC_API_KEY": SECRET}, "openai", "openai"),
        ({"OPENAI_API_KEY": "  ", "ANTHROPIC_API_KEY": ""}, "rule", "hashing"),
        (
            {"OPENAI_API_KEY": SECRET, "LLM_PROVIDER": "Rule", "EMBEDDING_PROVIDER": "hashing"},
            "rule",
            "hashing",
        ),
    ],
)
def test_default_provider_selection(env: dict[str, str], llm: str, emb: str) -> None:
    s = settings(**env)
    assert (s.llm_provider, s.embedding_provider) == (llm, emb)


def test_defaults_and_overrides() -> None:
    s = settings(OPENAI_API_KEY=SECRET)
    assert s.openai_extract_model == "gpt-5.4-mini"
    assert s.openai_answer_model == "gpt-5.5"
    assert s.openai_embedding_model == "text-embedding-3-small"
    assert s.embedding_dim == 1536
    assert s.openai_extract_reasoning_effort == "low"

    s = settings(
        OPENAI_API_KEY=SECRET,
        OPENAI_EXTRACT_MODEL="gpt-5.4-nano",
        OPENAI_EMBEDDING_MODEL="text-embedding-3-large",
        EMBEDDING_DIM="512",
        OPENAI_EXTRACT_REASONING_EFFORT="",
        LLM_PRICES_FILE="custom.toml",
    )
    assert s.openai_extract_model == "gpt-5.4-nano"
    assert s.openai_embedding_model == "text-embedding-3-large"
    assert s.embedding_dim == 512
    assert s.openai_extract_reasoning_effort is None  # 빈 값 → reasoning 파라미터 생략
    assert str(s.prices_file) == "custom.toml"


def test_invalid_values_rejected() -> None:
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        settings(LLM_PROVIDER="gemini")
    with pytest.raises(ValueError, match="EMBEDDING_DIM"):
        settings(EMBEDDING_DIM="0")


def test_keys_are_redacted_everywhere() -> None:
    s = settings(OPENAI_API_KEY=SECRET, ANTHROPIC_API_KEY=SECRET)
    for text in (repr(s), str(s), f"{s}", repr(s.openai_api_key), str(s.anthropic_api_key)):
        assert SECRET not in text
    assert "openai_api_key=<set>" in repr(s)
    assert s.openai_api_key is not None
    assert s.openai_api_key.get_secret_value() == SECRET


def test_load_env_prefers_process_env(tmp_path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("OPENAI_API_KEY=from-file\nEMBEDDING_DIM=256\n", encoding="utf-8")
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "LLM_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EMBEDDING_DIM", "512")
    env = load_env(env_file)
    assert env["OPENAI_API_KEY"] == "from-file"
    assert env["EMBEDDING_DIM"] == "512"
    s = LLMSettings.from_env(env_file=env_file)
    assert s.embedding_dim == 512 and s.llm_provider == "openai"


# --- 팩토리 ----------------------------------------------------------------------


def test_build_extractor_per_provider() -> None:
    fake = object()
    assert isinstance(build_extractor(settings()), RuleBasedExtractor)

    ex = build_extractor(settings(OPENAI_API_KEY=SECRET, LLM_EXTRACT_TIMEOUT_S="2"), fake)
    assert isinstance(ex, OpenAIExtractor)
    assert ex.model == "gpt-5.4-mini" and ex.timeout_s == 2.0

    claude = build_extractor(settings(ANTHROPIC_API_KEY=SECRET), fake)
    assert isinstance(claude, ClaudeExtractor) and claude.model == CLAUDE_MODEL
    claude = build_extractor(
        settings(ANTHROPIC_API_KEY=SECRET, ANTHROPIC_EXTRACT_MODEL="claude-x"), fake
    )
    assert claude.model == "claude-x"


def test_build_without_key_is_a_clear_config_error() -> None:
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        build_extractor(settings(LLM_PROVIDER="openai"))
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        build_embedder(settings(EMBEDDING_PROVIDER="openai"))


def test_build_openai_client_from_key_disables_sdk_retries() -> None:
    ex = build_extractor(settings(OPENAI_API_KEY=SECRET))
    assert ex._client.max_retries == 0  # 재시도·마감은 어댑터가 맡는다
    assert SECRET not in repr(ex.__dict__)  # 클라이언트 repr에도 키가 나오지 않는다


def test_build_embedder_per_provider() -> None:
    fake = object()
    hashing = build_embedder(settings(EMBEDDING_DIM="64"))
    assert isinstance(hashing, HashingEmbedder) and hashing.dimension == 64

    emb = build_embedder(settings(OPENAI_API_KEY=SECRET, EMBEDDING_DIM="512"), fake)
    assert isinstance(emb, OpenAIEmbedder)
    assert emb.dimension == 512 and emb.model == "text-embedding-3-small"

    wrapped = build_embedder(settings(OPENAI_API_KEY=SECRET, EMBEDDING_MAX_CONCURRENCY="4"), fake)
    assert isinstance(wrapped, BatchingEmbedder)
    assert wrapped.max_concurrency == 4 and wrapped.max_retries == 0
    assert wrapped.dimension == 1536


def test_embedding_cache_path_rules(tmp_path) -> None:
    from housing_rag.llm.settings import embedding_cache_path
    from housing_rag.store.embedding_cache import DEFAULT_CACHE_PATH, CachedEmbedder

    auto = settings(OPENAI_API_KEY=SECRET)
    assert embedding_cache_path(auto, injected=False) == DEFAULT_CACHE_PATH
    assert embedding_cache_path(auto, injected=True) is None  # 가짜 클라이언트 → 실제 캐시 안 씀
    off = settings(OPENAI_API_KEY=SECRET, EMBEDDING_CACHE_PATH="off")
    assert embedding_cache_path(off, injected=False) is None
    path = tmp_path / "x.sqlite"
    explicit = settings(OPENAI_API_KEY=SECRET, EMBEDDING_CACHE_PATH=str(path))
    assert embedding_cache_path(explicit, injected=True) == path

    emb = build_embedder(
        settings(
            OPENAI_API_KEY=SECRET,
            EMBEDDING_CACHE_PATH=str(path),
            EMBEDDING_MAX_CONCURRENCY="3",
            EMBEDDING_DIM="512",
        ),
        object(),
    )
    assert isinstance(emb, CachedEmbedder)  # 캐시가 동시성을 맡는다(BatchingEmbedder 없음)
    assert emb.max_concurrency == 3 and isinstance(emb.inner, OpenAIEmbedder)
    assert emb.namespace == "openai|text-embedding-3-small|512"
    assert path.is_file()


def test_unopenable_cache_falls_back_to_no_cache(tmp_path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    s = settings(OPENAI_API_KEY=SECRET, EMBEDDING_CACHE_PATH=str(blocker / "sub" / "e.sqlite"))
    assert isinstance(build_embedder(s, object()), OpenAIEmbedder)


def test_local_provider_settings_validation() -> None:
    s = settings(EMBEDDING_PROVIDER="local", EMBEDDING_DIM="1024", LOCAL_EMBEDDING_DEVICE="cpu")
    assert s.embedding_provider == "local" and s.local_embedding_max_seq_length is None
    with pytest.raises(ValueError):
        settings(EMBEDDING_PROVIDER="local", LOCAL_EMBEDDING_BATCH_SIZE="0")
    with pytest.raises(ValueError):
        settings(EMBEDDING_PROVIDER="locl")


# ---------------------------------------------------------------------------
# openai_compatible (DeepInfra·Cloudflare Workers AI 등 OpenAI Embeddings 호환 호스팅)
# ---------------------------------------------------------------------------

DEEPINFRA = "https://api.deepinfra.com/v1/openai"
CLOUDFLARE = "https://api.cloudflare.com/client/v4/accounts/acct123/ai/v1"


def compatible(**env: str) -> LLMSettings:
    base = {
        "EMBEDDING_PROVIDER": "openai_compatible",
        "EMBEDDING_BASE_URL": DEEPINFRA,
        "EMBEDDING_MODEL": "BAAI/bge-m3",
        "EMBEDDING_API_KEY": SECRET,
    }
    base.update(env)
    return settings(**base)


class FakeEmbeddings:
    def __init__(self, dim: int) -> None:
        self.dim = dim
        self.calls: list[dict] = []

    def create(self, **kwargs):
        from types import SimpleNamespace

        self.calls.append(kwargs)
        data = [
            SimpleNamespace(index=i, embedding=[1.0] + [0.0] * (self.dim - 1))
            for i in range(len(kwargs["input"]))
        ]
        return SimpleNamespace(data=data, usage=None, model=kwargs["model"])


class FakeClient:
    def __init__(self, dim: int) -> None:
        self.embeddings = FakeEmbeddings(dim)


def test_compatible_settings_defaults_and_fixed_dim() -> None:
    s = compatible()
    assert s.embedding_provider == "openai_compatible"
    assert s.embedding_dim == 1024  # bge-m3 고정 차원이 기본값
    assert s.embedding_send_dimensions is False
    assert s.embedding_identity == ("openai_compatible", "BAAI/bge-m3")
    assert s.embedding_base_url == DEEPINFRA
    assert compatible(EMBEDDING_BASE_URL=DEEPINFRA + "/").embedding_base_url == DEEPINFRA
    # Cloudflare 모델 이름도 고정 차원 모델로 알아본다
    assert compatible(EMBEDDING_MODEL="@cf/baai/bge-m3").embedding_dim == 1024
    with pytest.raises(ValueError, match="1024"):
        compatible(EMBEDDING_DIM="512")  # bge-m3는 줄일 수 없다
    with pytest.raises(ValueError, match="dimensions"):
        compatible(EMBEDDING_SEND_DIMENSIONS="1")
    # 모르는 모델은 차원을 명시해야 한다
    with pytest.raises(ValueError, match="EMBEDDING_DIM"):
        compatible(EMBEDDING_MODEL="intfloat/multilingual-e5-large")
    s = compatible(EMBEDDING_MODEL="intfloat/multilingual-e5-large", EMBEDDING_DIM="1024")
    assert s.embedding_dim == 1024


@pytest.mark.parametrize(
    ("env", "match"),
    [
        ({"EMBEDDING_BASE_URL": ""}, "EMBEDDING_BASE_URL"),
        ({"EMBEDDING_BASE_URL": "api.deepinfra.com/v1/openai"}, "http"),
        ({"EMBEDDING_BASE_URL": "https://user:pw@api.deepinfra.com/v1"}, "사용자 정보"),
        ({"EMBEDDING_BASE_URL": DEEPINFRA + "?key=abc"}, "쿼리"),
        ({"EMBEDDING_MODEL": ""}, "EMBEDDING_MODEL"),
        ({"EMBEDDING_API_KEY_ENV": "not a name"}, "EMBEDDING_API_KEY_ENV"),
        ({"EMBEDDING_SEND_DIMENSIONS": "maybe"}, "EMBEDDING_SEND_DIMENSIONS"),
        ({"EMBEDDING_MAX_INPUTS": "0"}, "EMBEDDING_MAX_INPUTS"),
    ],
)
def test_compatible_settings_validation(env: dict[str, str], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        compatible(**env)


def test_compatible_api_key_env_name_is_configurable_and_redacted() -> None:
    s = settings(
        EMBEDDING_PROVIDER="openai_compatible",
        EMBEDDING_BASE_URL=DEEPINFRA,
        EMBEDDING_MODEL="BAAI/bge-m3",
        EMBEDDING_API_KEY_ENV="DEEPINFRA_API_KEY",
        DEEPINFRA_API_KEY=SECRET,
        EMBEDDING_API_KEY="wrong-one",
    )
    assert s.embedding_api_key is not None
    assert s.embedding_api_key.get_secret_value() == SECRET
    assert SECRET not in repr(s) and SECRET not in str(s)
    assert "embedding_api_key=<set>" in repr(s)
    missing = compatible(EMBEDDING_API_KEY="")
    with pytest.raises(ValueError, match="EMBEDDING_API_KEY"):
        build_embedder(missing)  # 실제 클라이언트를 만들 때 키가 없으면 설정 오류


def test_compatible_embedder_reuses_openai_embedder_without_dimensions() -> None:
    from housing_rag.llm.settings import OpenAICompatibleEmbedder

    client = FakeClient(1024)
    emb = build_embedder(compatible(EMBEDDING_MAX_INPUTS="2"), client)
    assert isinstance(emb, OpenAICompatibleEmbedder) and isinstance(emb, OpenAIEmbedder)
    assert emb.provider == "openai_compatible" and emb.model == "BAAI/bge-m3"
    assert emb.max_inputs == 2 and emb.dimension == 1024

    vectors = emb.embed(["가", "나", "다"])

    assert len(vectors) == 3 and all(len(v) == 1024 for v in vectors)
    calls = client.embeddings.calls
    assert [len(c["input"]) for c in calls] == [2, 1]  # EMBEDDING_MAX_INPUTS로 나눈다
    for call in calls:
        # OpenAI Embeddings 본문 그대로: model, input(배열), encoding_format=float. dimensions 없음
        assert call["model"] == "BAAI/bge-m3"
        assert call["encoding_format"] == "float"
        assert "dimensions" not in call


def test_compatible_embedder_sends_dimensions_only_when_enabled() -> None:
    client = FakeClient(256)
    s = compatible(
        EMBEDDING_MODEL="some/mrl-model", EMBEDDING_DIM="256", EMBEDDING_SEND_DIMENSIONS="1"
    )
    build_embedder(s, client).embed(["가"])
    assert client.embeddings.calls[0]["dimensions"] == 256


def test_compatible_cache_namespace_includes_base_url_host(tmp_path) -> None:
    from housing_rag.store.embedding_cache import CachedEmbedder

    path = str(tmp_path / "c.sqlite")
    deep = build_embedder(compatible(EMBEDDING_CACHE_PATH=path), FakeClient(1024))
    cf = build_embedder(
        compatible(
            EMBEDDING_CACHE_PATH=path,
            EMBEDDING_BASE_URL=CLOUDFLARE,
            EMBEDDING_MODEL="@cf/baai/bge-m3",
        ),
        FakeClient(1024),
    )
    assert isinstance(deep, CachedEmbedder) and isinstance(cf, CachedEmbedder)
    assert deep.namespace == "openai_compatible|api.deepinfra.com|BAAI/bge-m3|1024"
    assert cf.namespace == "openai_compatible|api.cloudflare.com|@cf/baai/bge-m3|1024"
    local_port = build_embedder(
        compatible(EMBEDDING_CACHE_PATH=path, EMBEDDING_BASE_URL="http://LocalHost:8080/v1"),
        FakeClient(1024),
    )
    assert local_port.namespace.startswith("openai_compatible|localhost:8080|")
    # 같은 모델·차원이어도 OpenAI 공식 엔드포인트 캐시와 섞이지 않는다
    assert not deep.namespace.startswith("openai|")


def test_compatible_real_client_uses_base_url_and_no_sdk_retries() -> None:
    emb = build_embedder(compatible(EMBEDDING_CACHE_PATH="off"))
    client = emb._client
    assert str(client.base_url).rstrip("/") == DEEPINFRA
    assert client.max_retries == 0
    assert SECRET not in repr(emb.__dict__)


def test_embedding_model_name_per_provider() -> None:
    assert settings(OPENAI_API_KEY=SECRET).embedding_identity == (
        "openai",
        "text-embedding-3-small",
    )
    assert settings(EMBEDDING_PROVIDER="local").embedding_identity == ("local", "BAAI/bge-m3")
    assert settings(EMBEDDING_DIM="64").embedding_identity == ("hashing", "hashing")
