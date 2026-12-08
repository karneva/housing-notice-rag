"""Upstage 임베딩: 가짜 클라이언트(네트워크 없음). 응답·오류는 실제 SDK 타입으로 만든다."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import httpx2
import openai
import pytest
from openai.types import CreateEmbeddingResponse

from housing_rag.eval.retrievers import TimedEmbedder
from housing_rag.eval.run import (
    LEDGER_FILE,
    build_eval_embedders,
    corpus_load_failure,
    embed_latency_warning,
    embedded_texts,
    embedding_config,
    update_ledger,
    with_query_usage,
)
from housing_rag.llm.settings import LLMSettings, build_embedder, build_usage_meter
from housing_rag.llm.upstage_embedding import (
    INSUFFICIENT_CREDIT_CODE,
    UpstageAccessDenied,
    UpstageEmbedder,
)
from housing_rag.store.embedding import EmbeddingRequestError, OpenAIEmbedder, RateLimited
from housing_rag.store.embedding_cache import CachedEmbedder, namespace_of

SECRET = "up_test-DO-NOT-LEAK-123"
REQ = httpx2.Request("POST", "https://api.upstage.ai/v1/embeddings")
PASSAGE, QUERY = "solar-embedding-2-passage", "solar-embedding-2-query"
# 실제로 받은 본문 모양 (2026-12-08). 서버 메시지는 오류 메시지에 옮기지 않는다.
CREDIT_BODY = {
    "code": INSUFFICIENT_CREDIT_CODE,
    "message": "API key suspended due to insufficient credit. SERVER-TEXT",
}


class FakeEmbeddings:
    """모델마다 다른 축에 값을 둔다: 문서 모델 벡터와 질의 모델 벡터를 구별할 수 있다."""

    def __init__(self, dim: int, failures: list[BaseException] | None = None) -> None:
        self.dim = dim
        self.failures = list(failures or [])
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> CreateEmbeddingResponse:
        self.calls.append(kwargs)
        if self.failures:
            raise self.failures.pop(0)
        texts = kwargs["input"]
        axis = 0 if kwargs["model"].endswith("passage") else 1
        data = []
        for i, _ in enumerate(texts):
            vector = [0.0] * self.dim
            vector[axis] = 2.0  # 정규화 전
            data.append({"object": "embedding", "index": i, "embedding": vector})
        data.reverse()  # 순서 보장은 index로 해야 한다
        tokens = sum(len(t) for t in texts)
        return CreateEmbeddingResponse.model_validate(
            {
                "object": "list",
                "model": kwargs["model"],
                "data": data,
                "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
            }
        )


class FakeClient:
    def __init__(self, dim: int = 1024, failures: list[BaseException] | None = None) -> None:
        self.embeddings = FakeEmbeddings(dim, failures)


def upstage(**env: str) -> LLMSettings:
    base = {"EMBEDDING_PROVIDER": "upstage", "UPSTAGE_API_KEY": SECRET}
    base.update(env)
    return LLMSettings.from_env(base, env_file=None)


def status_error(cls: type[openai.APIStatusError], status: int, body: Any) -> openai.APIStatusError:
    return cls("denied", response=httpx2.Response(status, request=REQ), body=body)


# --- 설정 --------------------------------------------------------------------


def test_settings_defaults_come_from_documented_models() -> None:
    s = upstage(EMBEDDING_DIM="512", OPENAI_API_KEY="sk-other")  # OpenAI용 EMBEDDING_DIM은 무시
    assert s.embedding_provider == "upstage"
    assert s.upstage_base_url == "https://api.upstage.ai/v1"
    assert (s.upstage_embedding_passage_model, s.upstage_embedding_query_model) == (PASSAGE, QUERY)
    assert s.embedding_dim == 1024
    assert s.embedding_identity == ("upstage", PASSAGE)  # 색인에 들어가는 쪽
    assert (s.upstage_embedding_max_inputs, s.upstage_embedding_max_retries) == (100, 8)
    assert SECRET not in repr(s) and "upstage_api_key=<set>" in repr(s)


def test_provider_is_never_chosen_implicitly() -> None:
    s = LLMSettings.from_env({"UPSTAGE_API_KEY": SECRET}, env_file=None)
    assert s.embedding_provider == "hashing"


@pytest.mark.parametrize(
    ("env", "match"),
    [
        ({"UPSTAGE_EMBEDDING_DIM": "512"}, "1024로 고정"),  # dimensions(축소) 미지원
        ({"UPSTAGE_EMBEDDING_DIM": "4096"}, "1024로 고정"),
        ({"UPSTAGE_EMBEDDING_PASSAGE_MODEL": "solar-embedding-1-large-passage"}, "DIM이 필요"),
        (  # 문서 모델만 1세대(4096)로 바꾸면 질의 모델(1024)과 차원이 어긋난다
            {
                "UPSTAGE_EMBEDDING_PASSAGE_MODEL": "solar-embedding-1-large-passage",
                "UPSTAGE_EMBEDDING_DIM": "4096",
            },
            "1024로 고정",
        ),
        ({"UPSTAGE_BASE_URL": "https://user:pw@api.upstage.ai/v1"}, "UPSTAGE_BASE_URL"),
        ({"UPSTAGE_BASE_URL": "api.upstage.ai/v1"}, "UPSTAGE_BASE_URL"),
        ({"UPSTAGE_EMBEDDING_MAX_INPUTS": "101"}, "MAX_INPUTS"),
    ],
)
def test_settings_validation(env: dict[str, str], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        upstage(**env)


def test_undocumented_models_need_explicit_dim() -> None:
    s = upstage(
        UPSTAGE_EMBEDDING_PASSAGE_MODEL="solar-embedding-1-large-passage",
        UPSTAGE_EMBEDDING_QUERY_MODEL="solar-embedding-1-large-query",
        UPSTAGE_EMBEDDING_DIM="4096",
    )
    assert s.embedding_dim == 4096


# --- 역할(문서/질의) 연결 -----------------------------------------------------


def test_role_is_required_and_upstage_only() -> None:
    client = FakeClient()
    with pytest.raises(ValueError, match="role"):
        build_embedder(upstage(), client)  # 서빙·적재 경로처럼 role 없이는 만들 수 없다
    with pytest.raises(ValueError, match="role"):
        build_embedder(upstage(), client, role="document")
    hashing = LLMSettings.from_env({"EMBEDDING_PROVIDER": "hashing"}, env_file=None)
    with pytest.raises(ValueError, match="upstage 전용"):
        build_embedder(hashing, role="query")
    with pytest.raises(ValueError, match="UPSTAGE_API_KEY"):
        build_embedder(upstage(UPSTAGE_API_KEY=""), role="query")  # 실제 클라이언트엔 키가 필요


def test_passage_and_query_roles_use_their_own_model_and_request_shape() -> None:
    client = FakeClient()
    passage = build_embedder(upstage(), client, role="passage")
    query = build_embedder(upstage(), client, role="query")
    assert isinstance(passage, UpstageEmbedder) and isinstance(passage, OpenAIEmbedder)
    assert (passage.provider, passage.role, passage.model) == ("upstage", "passage", PASSAGE)
    assert (query.provider, query.role, query.model) == ("upstage", "query", QUERY)
    assert passage.max_inputs == 100 and passage.max_request_tokens < 204_800

    docs = passage.embed(["공고 본문 하나", "공고 본문 둘"])
    question = query.embed(["질문"])

    assert [v[:2] for v in docs] == [[1.0, 0.0], [1.0, 0.0]]  # 단위 길이로 정규화
    assert question[0][:2] == [0.0, 1.0] and len(question[0]) == 1024
    first, second = client.embeddings.calls
    assert first["model"] == PASSAGE and first["input"] == ["공고 본문 하나", "공고 본문 둘"]
    assert second["model"] == QUERY and second["input"] == ["질문"]
    for call in (first, second):
        # 문서화된 본문(model, input) + encoding_format=float. dimensions는 보내지 않는다.
        assert set(call) == {"model", "input", "encoding_format", "timeout"}
        assert call["encoding_format"] == "float"


def test_requests_are_split_at_100_inputs() -> None:
    client = FakeClient(8)
    emb = UpstageEmbedder(client, role="passage", model="some-model", dimension=8)
    assert len(emb.embed([f"t{i}" for i in range(205)])) == 205
    assert [len(c["input"]) for c in client.embeddings.calls] == [100, 100, 5]
    with pytest.raises(ValueError, match="100개"):
        UpstageEmbedder(client, role="passage", model="some-model", dimension=8, max_inputs=101)


def test_embedder_rejects_wrong_dimension_and_dimensions_param() -> None:
    client = FakeClient()
    with pytest.raises(ValueError, match="1024로 고정"):
        UpstageEmbedder(client, role="query", model=QUERY, dimension=512)
    with pytest.raises(ValueError, match="dimensions"):
        UpstageEmbedder(client, role="query", model=QUERY, dimension=1024, send_dimensions=True)
    with pytest.raises(ValueError, match="role"):
        UpstageEmbedder(client, role="both", model=QUERY, dimension=1024)  # type: ignore[arg-type]
    # 응답 차원이 설정과 다르면(모르는 모델에 잘못 준 차원) 벡터를 쓰지 않는다
    emb = UpstageEmbedder(FakeClient(4096), role="query", model="unknown-model", dimension=1024)
    with pytest.raises(EmbeddingRequestError, match="차원"):
        emb.embed(["질문"])


# --- 캐시 namespace -----------------------------------------------------------


def test_cache_namespace_separates_roles_models_and_hosts() -> None:
    client = FakeClient()
    passage = build_embedder(upstage(), client, role="passage")
    query = build_embedder(upstage(), client, role="query")
    assert namespace_of(passage) == f"upstage|api.upstage.ai|passage|{PASSAGE}|1024"
    assert namespace_of(query) == f"upstage|api.upstage.ai|query|{QUERY}|1024"
    # 두 역할에 같은 모델 id를 줘도 namespace는 갈린다
    same = upstage(UPSTAGE_EMBEDDING_QUERY_MODEL=PASSAGE)
    assert namespace_of(build_embedder(same, client, role="query")) != namespace_of(passage)
    other_host = upstage(UPSTAGE_BASE_URL="https://proxy.example.com/v1")
    assert namespace_of(build_embedder(other_host, client, role="passage")) != namespace_of(passage)
    # 같은 모델 이름을 openai_compatible로 부른 캐시와도 섞이지 않는다
    assert not namespace_of(passage).startswith("openai")


def test_passage_is_cached_and_query_is_not_and_vectors_never_mix(tmp_path: Path) -> None:
    client = FakeClient()
    s = upstage(EMBEDDING_CACHE_PATH=str(tmp_path / "emb.sqlite"))
    passage = build_embedder(s, client, role="passage")
    query = build_embedder(s, client, role="query")
    assert isinstance(passage, CachedEmbedder) and isinstance(query, UpstageEmbedder)

    text = "같은 문장"
    assert passage.embed([text])[0][:2] == [1.0, 0.0]
    assert passage.embed([text])[0][:2] == [1.0, 0.0]  # 캐시 적중: 요청 없음
    assert query.embed([text])[0][:2] == [0.0, 1.0]  # 문서 캐시의 벡터를 받지 않는다
    assert query.embed([text])[0][:2] == [0.0, 1.0]  # 질의는 매번 실제 호출(지연 측정)
    assert [c["model"] for c in client.embeddings.calls] == [PASSAGE, QUERY, QUERY]
    assert (passage.stats.hits, passage.stats.misses) == (1, 1)
    passage.cache.close()


# --- 오류 --------------------------------------------------------------------


def test_403_insufficient_credit_is_clear_and_not_retried() -> None:
    denied = status_error(openai.PermissionDeniedError, 403, CREDIT_BODY)
    client = FakeClient(failures=[denied])
    sleeps: list[float] = []
    meter = build_usage_meter(upstage())
    emb = UpstageEmbedder(
        client, role="query", model=QUERY, dimension=1024, sleep=sleeps.append, meter=meter
    )
    with pytest.raises(UpstageAccessDenied) as info:
        emb.embed(["가구 조건이 든 질문 원문"])
    message = str(info.value)
    assert "HTTP 403" in message and INSUFFICIENT_CREDIT_CODE in message and "크레딧" in message
    assert "재시도 안 함" in message and QUERY in message
    assert "가구 조건" not in message and "SERVER-TEXT" not in message and SECRET not in message
    assert info.value.code == INSUFFICIENT_CREDIT_CODE
    assert isinstance(info.value, EmbeddingRequestError)  # 기존 처리 경로(CachedEmbedder 등) 그대로
    assert sleeps == [] and len(client.embeddings.calls) == 1  # 재시도에 요청을 쓰지 않는다
    assert [(r.ok, r.error_type) for r in meter.records] == [(False, "PermissionDeniedError")]


def test_403_through_cache_keeps_type_and_writes_nothing(tmp_path: Path) -> None:
    denied = status_error(openai.PermissionDeniedError, 403, CREDIT_BODY)
    client = FakeClient(failures=[denied])
    s = upstage(EMBEDDING_CACHE_PATH=str(tmp_path / "emb.sqlite"))
    passage = build_embedder(s, client, role="passage")
    with pytest.raises(UpstageAccessDenied):
        passage.embed(["문서 하나", "문서 둘"])
    assert len(client.embeddings.calls) == 1
    assert (passage.stats.writes, passage.stats.failed_batches) == (0, 1)
    passage.cache.close()


def test_other_403_and_other_4xx() -> None:
    weird = status_error(openai.PermissionDeniedError, 403, {"code": "sk-looks/like secret"})
    emb = UpstageEmbedder(FakeClient(failures=[weird]), role="query", model=QUERY, dimension=1024)
    with pytest.raises(UpstageAccessDenied) as info:
        emb.embed(["질문"])
    assert "code=?" in str(info.value) and "secret" not in str(info.value)

    unauthorized = status_error(openai.AuthenticationError, 401, {"code": "invalid_api_key"})
    emb = UpstageEmbedder(
        FakeClient(failures=[unauthorized]), role="query", model=QUERY, dimension=1024
    )
    with pytest.raises(EmbeddingRequestError) as info2:
        emb.embed(["질문"])
    assert not isinstance(info2.value, UpstageAccessDenied) and "HTTP 401" in str(info2.value)


def test_429_is_retried_with_backoff_long_enough_for_a_minute_window() -> None:
    def limited() -> openai.RateLimitError:
        return openai.RateLimitError(
            "rl", response=httpx2.Response(429, request=REQ), body={"code": "too_many_requests"}
        )

    sleeps: list[float] = []
    client = FakeClient(failures=[limited() for _ in range(8)])
    emb = UpstageEmbedder(
        client, role="passage", model=PASSAGE, dimension=1024, sleep=sleeps.append
    )
    assert len(emb.embed(["문서"])) == 1
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0] and sum(sleeps) > 60

    client = FakeClient(failures=[limited() for _ in range(9)])
    emb = UpstageEmbedder(
        client, role="passage", model=PASSAGE, dimension=1024, sleep=lambda _: None
    )
    with pytest.raises(RateLimited):
        emb.embed(["문서"])


# --- 평가 연결 (eval.run --embedder upstage) -----------------------------------


def test_eval_embedders_route_corpus_to_passage_and_questions_to_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("EMBEDDING_PROVIDER", "UPSTAGE_EMBEDDING_DIM", "EMBEDDING_CACHE_PATH"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(  # .env는 OpenAI 512로 맞춰져 있어도 upstage 실행은 1024로 돈다
        f"UPSTAGE_API_KEY={SECRET}\nEMBEDDING_PROVIDER=openai\nEMBEDDING_DIM=512\n"
        f"EMBEDDING_CACHE_PATH={(tmp_path / 'emb.sqlite').as_posix()}\n",
        encoding="utf-8",
    )
    client = FakeClient()
    embedders = build_eval_embedders("upstage", None, env_file=env_file, client=client)

    assert isinstance(embedders.corpus, CachedEmbedder) and embedders.corpus.model == PASSAGE
    assert isinstance(embedders.query, UpstageEmbedder) and embedders.query.model == QUERY
    assert embedders.corpus.dimension == embedders.query.dimension == 1024
    assert SECRET not in embedders.settings_repr

    mark = embedders.mark()
    embedders.corpus.embed(["청크 하나", "청크 둘"])
    load_usage = embedders.usage_since(mark)
    embedders.query.embed(["질문"])
    assert [c["model"] for c in client.embeddings.calls] == [PASSAGE, QUERY]
    # 단가를 확인하지 못해 prices.toml에 없다 → 비용은 0이 아니라 '알 수 없음'
    assert load_usage["input_tokens"] == 9 and load_usage["cost_usd"] is None

    config = embedding_config(embedders, "halfvec", load_usage)
    assert (config["provider"], config["model"], config["query_model"]) == (
        "upstage",
        PASSAGE,
        QUERY,
    )
    assert config["dimension"] == 1024 and config["storage"] == "halfvec"
    assert config["cache_namespace"] == f"upstage|api.upstage.ai|passage|{PASSAGE}|1024"
    embedders.corpus.cache.close()

    with pytest.raises(SystemExit, match="1024로 고정"):
        build_eval_embedders("upstage", 512, env_file=env_file, client=client)
    with pytest.raises(SystemExit, match="embedding-model"):
        build_eval_embedders("upstage", None, "solar-x", env_file=env_file, client=client)


def test_existing_embedders_report_no_query_model() -> None:
    embedders = build_eval_embedders("hashing", 16)
    assert "query_model" not in embedding_config(embedders, "vector", {})


def _eval_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str = SECRET) -> Path:
    for name in ("EMBEDDING_PROVIDER", "UPSTAGE_EMBEDDING_DIM", "EMBEDDING_CACHE_PATH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UPSTAGE_API_KEY", key)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"EMBEDDING_CACHE_PATH={(tmp_path / 'emb.sqlite').as_posix()}\n", encoding="utf-8"
    )
    return env_file


def test_query_429_backoff_is_flagged_and_kept_out_of_ok_call_latency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """질의 중 429: 백오프 대기가 embed_ms에 섞인다. 결과에 표시와 깨끗한 지연이 따로 남는다."""
    client = FakeClient()
    embedders = build_eval_embedders(
        "upstage", None, env_file=_eval_env(tmp_path, monkeypatch), client=client
    )
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    embedders.query._clock = lambda: now[0]
    embedders.query._sleep = sleep
    timed = TimedEmbedder(embedders.query, clock=lambda: now[0])

    mark = embedders.mark()
    timed.embed(["질문 하나"])
    clean = with_query_usage({"provider": "upstage"}, embedders, mark)
    assert clean["query_latency"] == {
        "embed_ms_contaminated": False,
        "failed_attempts": 0,
        "failed_error_types": {},
        "ok_calls": 1,
        "ok_call_p50_ms": 0.0,
        "ok_call_p95_ms": 0.0,
    }
    assert embed_latency_warning({"config": {"embedding": clean}}) is None

    mark = embedders.mark()
    client.embeddings.failures.append(
        openai.RateLimitError(
            "rl", response=httpx2.Response(429, request=REQ), body={"code": "too_many_requests"}
        )
    )
    timed.reset()
    timed.embed(["질문 둘"])
    timed.embed(["질문 셋"])
    # 대기가 embed_ms에 들어갔다
    assert sleeps == [0.5] and timed.elapsed_ms == pytest.approx(500.0)

    flagged = with_query_usage({"provider": "upstage"}, embedders, mark)
    assert flagged["query_usage"]["failed"] == 1
    latency = flagged["query_latency"]
    assert latency["embed_ms_contaminated"] is True
    assert latency["failed_attempts"] == 1
    assert latency["failed_error_types"] == {"RateLimitError": 1}
    assert latency["ok_calls"] == 2
    assert latency["ok_call_p95_ms"] == 0.0  # 성공한 호출만: 0.5초 대기가 들어 있지 않다
    warning = embed_latency_warning({"config": {"embedding": flagged}})
    assert warning is not None and "1회" in warning and "RateLimitError 1" in warning
    assert "질문" not in warning and SECRET not in warning
    embedders.corpus.cache.close()


def test_unmetered_embedders_get_no_query_latency_block() -> None:
    embedders = build_eval_embedders("hashing", 16)
    out = with_query_usage({}, embedders, embedders.mark())
    assert "query_latency" not in out
    assert embed_latency_warning({"config": {"embedding": out}}) is None
    assert embed_latency_warning({"config": {}}) is None


def test_missing_key_ends_with_a_message_not_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = _eval_env(tmp_path, monkeypatch, key="")
    with pytest.raises(SystemExit, match="--embedder upstage: .*UPSTAGE_API_KEY"):
        build_eval_embedders("upstage", None, env_file=env_file, client=None)


# --- 실패한 적재와 임베딩 장부 --------------------------------------------------


def _ledger_after_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: FakeClient, documents: list[list[str]]
) -> tuple[dict[str, Any], dict[str, Any], Path]:
    """eval.run.main이 적재 뒤에 하는 장부 갱신을 그대로 따라 한다(문서 단위 실패는 삼킨다)."""
    embedders = build_eval_embedders(
        "upstage", None, env_file=_eval_env(tmp_path, monkeypatch), client=client
    )
    embedders.query._sleep = lambda _seconds: None
    embedders.corpus.inner._sleep = lambda _seconds: None
    mark = embedders.mark()
    for texts in documents:
        # retrievers._load_each처럼 실패한 문서는 skipped로 넘기고 계속한다
        with contextlib.suppress(EmbeddingRequestError):
            embedders.corpus.embed(texts)
    load_usage = embedders.usage_since(mark)
    config = embedding_config(embedders, "halfvec", load_usage)
    path = tmp_path / "results" / LEDGER_FILE
    entry = update_ledger(
        path,
        config["cache_namespace"],
        run="emb-upstage2-1024-halfvec",
        texts=embedded_texts(config["cache_stats"]),
        usage=load_usage,
        seconds=load_usage["latency_ms_total"] / 1000,
    )
    embedders.corpus.cache.close()
    return entry, config, path


def test_all_documents_denied_leaves_no_ledger_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    documents = [["청크 가", "청크 나"], ["청크 다"], ["청크 라", "청크 마", "청크 바"]]
    denied = [status_error(openai.PermissionDeniedError, 403, CREDIT_BODY) for _ in documents]
    client = FakeClient(failures=denied)
    entry, config, path = _ledger_after_load(tmp_path, monkeypatch, client, documents)

    assert len(client.embeddings.calls) == 3  # 문서당 한 번, 재시도 없음
    # misses는 호출 전에 올라가므로 실패한 묶음도 센다. 장부는 그 값을 쓰지 않는다.
    assert config["cache_stats"]["misses"] == 6 and config["cache_stats"]["writes"] == 0
    assert embedded_texts(config["cache_stats"]) == 0
    assert (entry["texts_embedded"], entry["input_tokens"], entry["ledger_runs"]) == (0, 0, 0)
    assert not path.exists()  # 크레딧을 채운 뒤의 실제 실행에 얹힐 유령 기록이 없다
    assert "적재된 문서가 없다" in corpus_load_failure("upstage", [], {"d1": "UpstageAccessDenied"})


def test_partial_failure_records_only_vectors_that_were_computed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    documents = [["청크 가", "청크 나"], ["청크 다"]]
    denied = status_error(openai.PermissionDeniedError, 403, CREDIT_BODY)
    client = FakeClient()
    create = client.embeddings.create

    def second_document_denied(**kwargs: Any) -> CreateEmbeddingResponse:
        if kwargs["input"] == ["청크 다"]:
            client.embeddings.failures.append(denied)
        return create(**kwargs)

    client.embeddings.create = second_document_denied  # type: ignore[method-assign]
    entry, config, path = _ledger_after_load(tmp_path, monkeypatch, client, documents)

    assert config["cache_stats"]["misses"] == 3
    assert (entry["texts_embedded"], entry["ledger_runs"]) == (2, 1)  # 실제로 돈을 낸 것만
    assert entry["input_tokens"] == len("청크 가") + len("청크 나")
    assert path.exists()


def test_empty_cache_stats_count_as_nothing_embedded() -> None:
    assert embedded_texts(None) == 0 and embedded_texts({}) == 0
    assert embedded_texts({"misses": 9, "writes": 4}) == 4


def test_upstage_refuses_a_partial_index_and_others_keep_going() -> None:
    skipped = {"applyhome-1-1-1": "RateLimited: 429"}
    message = corpus_load_failure("upstage", ["a", "b"], skipped)
    assert message is not None and "1건" in message and "부분 색인" in message
    assert corpus_load_failure("upstage", ["a", "b"], {}) is None
    # 다른 임베더는 기존 동작 그대로: 빠진 문서를 기록하고 계속한다.
    assert corpus_load_failure("openai", ["a"], skipped) is None
    assert corpus_load_failure("hashing", ["a"], skipped) is None
    # 적재된 것이 없으면 어떤 임베더든 멈춘다.
    assert corpus_load_failure("openai", [], skipped) is not None
    assert corpus_load_failure("hashing", [], {}) is not None
