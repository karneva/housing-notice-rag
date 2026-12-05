"""공고 근거 첫 검색(콜드 스타트) 회귀 테스트. 네트워크를 쓰지 않는다(가짜 임베더·검색기·풀).

배포 사이트에서 새 인스턴스의 첫 질문이 공고 근거 3초 제한에 걸렸다(질의 임베딩 3.72초, 막 깨어난
Neon의 빈 캐시 검색 0.85초). 고친 것:
- HedgedEmbedder: 질의 임베딩에 마감을 두고, 늦으면 하나를 더 보내 먼저 온 답을 쓴다.
- LazyEvidenceTool.cold + AskGraph.evidence_timeout: 차가울 때만 남은 요청 예산 안에서 늘린다.
- LazyEvidenceTool.prewarm: 요청 시작 때 뒤 스레드로 데운다. 실패해도 검색을 막지 않는다.
- DB에 닿지 않으면 여전히 빨리 실패하고 쿨다운한다.

시간 값은 실제 초의 1/10 수준으로 줄였다(예: 도구 제한 0.3초, 차가울 때 상한 1.0초).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any

import pytest
from psycopg_pool import PoolTimeout

from housing_rag import composition as comp
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import FakeCommuteTool, FakeCompetitionTool, FakeEvidenceTool
from housing_rag.agent.graph import AgentSettings, AskGraph
from housing_rag.domain import (
    CardStatus,
    Citation,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    EvidenceQuery,
    QueryConditions,
)
from housing_rag.store.embedding import (
    EmbeddingDeadlineExceeded,
    EmbeddingRequestError,
    HedgedEmbedder,
    RateLimited,
)

LOCAL = "postgresql://housing:local-Secret-pw@localhost:5432/housing"
QUESTION = "세종 신혼부부 특별공급 신청 자격이 궁금해"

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


# ---------------------------------------------------------------------------
# 1. HedgedEmbedder
# ---------------------------------------------------------------------------


class _ScriptedEmbedder:
    """호출 순서마다 (지연 초, 예외)를 정해 둔 가짜 원격 임베더."""

    dimension = 4
    provider = "openai"
    model = "fake"

    def __init__(self, script: Sequence[tuple[float, BaseException | None]]) -> None:
        self.script = list(script)
        self.calls = 0
        self._lock = threading.Lock()

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        with self._lock:
            index = self.calls
            self.calls += 1
        delay, error = self.script[min(index, len(self.script) - 1)]
        time.sleep(delay)
        if error is not None:
            raise error
        return [[float(index), 0.0, 0.0, 1.0] for _ in texts]


def _hedged(inner: _ScriptedEmbedder, **kwargs: Any) -> HedgedEmbedder:
    options: dict[str, Any] = {"hedge_after_s": 0.05, "deadline_s": 0.4}
    options.update(kwargs)
    return HedgedEmbedder(inner, **options)


def test_hedged_embedder_returns_fast_answer_without_extra_request() -> None:
    inner = _ScriptedEmbedder([(0.0, None)])
    embedder = _hedged(inner)
    assert embedder.embed(["q"]) == [[0.0, 0.0, 0.0, 1.0]]
    assert inner.calls == 1 and embedder.extra_requests == 0
    assert embedder.dimension == 4 and embedder.model == "fake"


def test_slow_first_request_is_hedged_and_the_faster_answer_wins() -> None:
    # 사고 재현: 첫 요청이 멈춘 듯 늦다(실측 3.72초) → 겹쳐 보낸 두 번째가 먼저 온다
    inner = _ScriptedEmbedder([(2.0, None), (0.0, None)])
    embedder = _hedged(inner)
    started = time.monotonic()
    vectors = embedder.embed(["q"])
    took = time.monotonic() - started
    assert vectors == [[1.0, 0.0, 0.0, 1.0]]  # 두 번째 시도의 벡터
    assert inner.calls == 2 and embedder.extra_requests == 1
    assert 0.04 <= took < 0.3  # 첫 요청(2초)을 기다리지 않는다


def test_fast_retryable_failure_is_retried_at_once() -> None:
    inner = _ScriptedEmbedder([(0.0, ConnectionError("reset")), (0.0, None)])
    embedder = _hedged(inner, hedge_after_s=1.0, deadline_s=2.0)
    started = time.monotonic()
    assert embedder.embed(["q"]) == [[1.0, 0.0, 0.0, 1.0]]
    assert time.monotonic() - started < 0.5  # 겹쳐 보내기 대기(1초)를 기다리지 않는다


def test_deadline_bounds_total_time_when_every_attempt_is_slow() -> None:
    inner = _ScriptedEmbedder([(1.5, None)])
    embedder = _hedged(inner, hedge_after_s=0.05, deadline_s=0.2)
    started = time.monotonic()
    with pytest.raises(EmbeddingDeadlineExceeded):
        embedder.embed(["q"])
    assert time.monotonic() - started < 0.5
    assert inner.calls == 2  # max_attempts 기본 2: 셋째는 보내지 않는다


def test_hedge_off_still_keeps_the_deadline() -> None:
    inner = _ScriptedEmbedder([(1.5, None)])
    embedder = HedgedEmbedder(inner, hedge_after_s=0.2, deadline_s=0.2, max_attempts=1)
    with pytest.raises(EmbeddingDeadlineExceeded):
        embedder.embed(["q"])
    assert inner.calls == 1


@pytest.mark.parametrize(
    "error", [EmbeddingRequestError("HTTP 401"), RateLimited("429", retry_after=30.0)]
)
def test_non_retryable_errors_are_raised_without_hedging(error: BaseException) -> None:
    inner = _ScriptedEmbedder([(0.0, error), (0.0, None)])
    with pytest.raises(type(error)):
        _hedged(inner).embed(["q"])
    assert inner.calls == 1


class _HungThenFast(_ScriptedEmbedder):
    """처음 hung개 호출은 release가 올 때까지 멈춘다(요청 타임아웃을 지키지 않는 최악의 경우).
    그 뒤 호출은 바로 답한다."""

    def __init__(self, hung: int) -> None:
        super().__init__([(0.0, None)])
        self.hung = hung
        self.release = threading.Event()

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        with self._lock:
            index = self.calls
            self.calls += 1
        if index < self.hung:
            self.release.wait(10.0)
        return [[float(index), 0.0, 0.0, 1.0] for _ in texts]


@pytest.mark.parametrize("slow_calls", [4, 12])
def test_abandoned_attempts_never_starve_a_new_call(slow_calls: int) -> None:
    # 리뷰 재현: 공유 풀(워커 8개)에서 느린 동시 검색 4개가 시도 2개씩 버리면 워커가 다 찬다 →
    # 다음 호출은 첫 시도조차 보내지 못하고 마감에 실패했다. 이제 시도마다 스레드를 띄운다.
    inner = _HungThenFast(hung=slow_calls * 2)
    embedder = _hedged(inner, hedge_after_s=0.05, deadline_s=0.2)
    errors: list[BaseException] = []

    def slow() -> None:
        try:
            embedder.embed(["q"])
        except BaseException as exc:  # noqa: BLE001 - 테스트에서 결과로 모은다
            errors.append(exc)

    threads = [threading.Thread(target=slow) for _ in range(slow_calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(2.0)
    try:
        assert len(errors) == slow_calls
        assert all(isinstance(e, EmbeddingDeadlineExceeded) for e in errors)
        assert inner.calls == slow_calls * 2  # 버려진 시도가 아직 멈춰 있다
        started = time.monotonic()
        assert embedder.embed(["q"]) == [[float(slow_calls * 2), 0.0, 0.0, 1.0]]
        assert time.monotonic() - started < 0.1  # 바로 보내고 바로 받는다
    finally:
        inner.release.set()


class _TimeoutAware(_ScriptedEmbedder):
    """embed_within(texts, timeout_s)를 받는 inner (OpenAIEmbedder와 같은 꼴)."""

    def __init__(self, script: Sequence[tuple[float, BaseException | None]]) -> None:
        super().__init__(script)
        self.timeouts: list[float] = []

    def embed_within(self, texts: Sequence[str], timeout_s: float | None) -> list[list[float]]:
        assert timeout_s is not None
        with self._lock:
            self.timeouts.append(timeout_s)
        return self.embed(texts)


def test_each_attempt_gets_the_remaining_deadline_as_its_request_timeout() -> None:
    inner = _TimeoutAware([(1.0, None), (0.0, None)])
    embedder = _hedged(inner, hedge_after_s=0.1, deadline_s=0.5)
    assert embedder.embed(["q"]) == [[1.0, 0.0, 0.0, 1.0]]
    first, second = inner.timeouts
    assert 0.45 <= first <= 0.5  # 첫 시도: 마감 전체
    assert second <= 0.5 - 0.1 + 0.02  # 겹쳐 보낸 시도: 남은 시간만 (버려져도 그 안에 끝난다)


def test_openai_embedder_caps_the_request_timeout_per_call() -> None:
    from types import SimpleNamespace

    from housing_rag.store.embedding import OpenAIEmbedder

    seen: list[float] = []

    class _Embeddings:
        def create(self, **kwargs: Any) -> Any:
            seen.append(kwargs["timeout"])
            data = [SimpleNamespace(index=0, embedding=[1.0, 0.0, 0.0, 0.0])]
            return SimpleNamespace(data=data, usage=None, model="fake")

    client = SimpleNamespace(embeddings=_Embeddings())
    embedder = OpenAIEmbedder(client, model="fake", dimension=4, timeout_s=2.0, max_retries=0)
    embedder.embed(["q"])
    embedder.embed_within(["q"], 0.7)
    embedder.embed_within(["q"], 9.0)  # 설정 타임아웃보다 길게는 늘리지 않는다
    assert seen == [2.0, 0.7, 2.0]


def test_a_success_wins_over_a_non_retryable_error_finishing_at_the_same_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 두 시도가 같은 wait()에서 함께 끝나게 한다: 성공과 EmbeddingRequestError가 한 done 집합에
    # 있으면 집합 순서와 관계없이 성공을 쓴다. 집합 순서가 매번 달라지도록 여러 번 돌린다.
    from concurrent.futures import ALL_COMPLETED
    from concurrent.futures import wait as real_wait

    from housing_rag.store import embedding as emb

    def wait_all(fs: Any, timeout: float | None = None, return_when: str = "") -> Any:
        return real_wait(fs, timeout=timeout, return_when=ALL_COMPLETED)

    monkeypatch.setattr(emb, "wait", wait_all)
    for _ in range(10):
        inner = _ScriptedEmbedder([(0.15, None), (0.0, EmbeddingRequestError("HTTP 400"))])
        embedder = _hedged(inner, hedge_after_s=0.03, deadline_s=1.0)
        assert embedder.embed(["q"]) == [[0.0, 0.0, 0.0, 1.0]]
        assert inner.calls == 2


def test_a_pending_attempt_can_still_succeed_after_a_non_retryable_error() -> None:
    # 겹쳐 보낸 시도가 먼저 429로 끝나도 이미 보낸 첫 시도를 마감까지 기다린다(새 시도는 없다)
    inner = _ScriptedEmbedder([(0.15, None), (0.0, RateLimited("429", retry_after=30.0))])
    embedder = _hedged(inner, hedge_after_s=0.03, deadline_s=1.0)
    assert embedder.embed(["q"]) == [[0.0, 0.0, 0.0, 1.0]]
    assert inner.calls == 2

    stuck = _ScriptedEmbedder([(1.0, None), (0.0, RateLimited("429", retry_after=30.0))])
    with pytest.raises(RateLimited):  # 첫 시도가 마감 안에 못 오면 그 오류를 올린다
        _hedged(stuck, hedge_after_s=0.03, deadline_s=0.2).embed(["q"])
    assert stuck.calls == 2


def test_close_closes_the_inner_client_and_refuses_new_calls() -> None:
    closed: list[int] = []

    class _Closable(_ScriptedEmbedder):
        def close(self) -> None:
            closed.append(1)

    embedder = _hedged(_Closable([(0.0, None)]))
    embedder.close()
    assert closed == [1]
    with pytest.raises(RuntimeError, match="closed"):
        embedder.embed(["q"])


def test_every_attempt_failing_raises_the_last_error() -> None:
    inner = _ScriptedEmbedder([(0.0, ConnectionError("a")), (0.0, TimeoutError("b"))])
    with pytest.raises(TimeoutError, match="b"):
        _hedged(inner, deadline_s=1.0).embed(["q"])
    assert inner.calls == 2


def test_serving_wraps_only_remote_embedders() -> None:
    from housing_rag.llm.settings import LLMSettings

    config = comp.ServingConfig.from_env({})
    inner = _ScriptedEmbedder([(0.0, None)])
    hedged = comp.serving_query_embedder(inner, LLMSettings(embedding_provider="openai"), config)
    assert isinstance(hedged, HedgedEmbedder)
    assert (hedged.deadline_s, hedged.hedge_after_s, hedged.max_attempts) == (2.0, 0.8, 2)

    off = comp.ServingConfig.from_env({"EMBEDDING_HEDGE_AFTER_S": "off"})
    single = comp.serving_query_embedder(inner, LLMSettings(embedding_provider="openai"), off)
    assert isinstance(single, HedgedEmbedder) and single.max_attempts == 1

    hashing = LLMSettings(embedding_provider="hashing", embedding_dim=4)
    assert comp.serving_query_embedder(inner, hashing, config) is inner


# ---------------------------------------------------------------------------
# 2. 설정
# ---------------------------------------------------------------------------


def test_cold_start_settings_from_env_and_health_summary() -> None:
    config = comp.ServingConfig.from_env({})
    assert config.embedding_deadline_s == 2.0 and config.embedding_hedge_after_s == 0.8
    assert config.agent.evidence_cold_timeout_s == 4.5
    assert config.evidence_cold_after_idle_s == 300.0 and config.evidence_warmup_search
    summary = config.summary()
    for key in (
        "embedding_deadline_s",
        "embedding_hedge_after_s",
        "evidence_cold_timeout_s",
        "evidence_cold_after_idle_s",
        "evidence_warmup_search",
    ):
        assert key in summary

    custom = comp.ServingConfig.from_env(
        {
            "EMBEDDING_DEADLINE_S": "1.5",
            "EMBEDDING_HEDGE_AFTER_S": "0",
            "AGENT_EVIDENCE_COLD_TIMEOUT_S": "4",
            "EVIDENCE_COLD_AFTER_IDLE_S": "120",
            "EVIDENCE_WARMUP_SEARCH": "0",
        }
    )
    assert custom.embedding_deadline_s == 1.5 and custom.embedding_hedge_after_s == 0.0
    assert custom.agent.evidence_cold_timeout_s == 4.0
    assert custom.evidence_cold_after_idle_s == 120.0 and not custom.evidence_warmup_search

    # 임베딩 마감이 도구 제한 이상이면 DB 검색할 시간이 없다 → 설정 오류
    with pytest.raises(comp.ServingConfigError, match="EMBEDDING_DEADLINE_S"):
        comp.ServingConfig.from_env({"EMBEDDING_DEADLINE_S": "3"})
    # 도구 제한을 줄이면 기본 마감도 따라 줄어든다 (2/3)
    short = comp.ServingConfig.from_env({"AGENT_TOOL_TIMEOUT_S": "1.5"})
    assert short.embedding_deadline_s == 1.0


def test_serving_embedding_defaults_do_not_retry_inside_the_adapter() -> None:
    env = comp.serving_llm_env({})
    assert env["EMBEDDING_TIMEOUT_S"] == "2.0" and env["EMBEDDING_MAX_RETRIES"] == "0"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"EMBEDDING_DEADLINE_S": "1.5"}, 1.5),  # 마감을 바꾸면 요청 타임아웃도 따라간다
        ({"AGENT_TOOL_TIMEOUT_S": "1.5"}, 1.0),  # 도구 제한의 2/3
        ({"EMBEDDING_DEADLINE_S": "3"}, 2.0),  # 설정 오류(도구 제한 이상) → 기본값, 오류는 Config가
        ({"EMBEDDING_DEADLINE_S": "1.5", "EMBEDDING_TIMEOUT_S": "5"}, 5.0),  # 명시한 값이 이긴다
    ],
)
def test_serving_embedding_timeout_follows_the_computed_deadline(
    env: dict[str, str], expected: float
) -> None:
    from housing_rag.llm.settings import LLMSettings

    assert float(comp.serving_llm_env(env)["EMBEDDING_TIMEOUT_S"]) == expected
    if "EMBEDDING_TIMEOUT_S" not in env and expected != 2.0:
        assert comp.ServingConfig.from_env(env).embedding_deadline_s == expected
    settings = LLMSettings.from_env(comp.serving_llm_env(env))
    assert settings.embedding_timeout_s == expected


# ---------------------------------------------------------------------------
# 3. LazyEvidenceTool: cold · prewarm
# ---------------------------------------------------------------------------


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_tool_is_cold_until_a_search_succeeds_and_again_after_idle() -> None:
    clock = _Clock()
    fail = [True]

    class _Tool:
        def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list:
            if fail[0]:
                raise TimeoutError("slow")
            return [GENERAL]

    lazy = comp.LazyEvidenceTool(lambda: _Tool(), cold_after_idle_s=300.0, clock=clock)
    assert lazy.cold
    with pytest.raises(TimeoutError):
        lazy.search("q", QueryConditions())
    assert lazy.cold  # 실패한 검색은 데운 것으로 치지 않는다
    fail[0] = False
    assert lazy.search("q", QueryConditions()) == [GENERAL]
    assert not lazy.cold
    clock.now += 299.0
    assert not lazy.cold
    clock.now += 2.0  # 300초 넘게 성공한 검색이 없다: Neon compute가 멈췄을 수 있다
    assert lazy.cold


def test_search_batch_goes_to_the_real_tool_once_and_warms_it() -> None:
    clock = _Clock()
    batches: list[int] = []

    class _BatchTool:
        def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list:
            raise AssertionError("search_batch가 있으면 search를 부르지 않는다")

        def search_batch(self, queries: Sequence[EvidenceQuery]) -> list[list]:
            batches.append(len(queries))
            return [[GENERAL] for _ in queries]

    lazy = comp.LazyEvidenceTool(lambda: _BatchTool(), cold_after_idle_s=300.0, clock=clock)
    two = QueryConditions(notice_ids=("1", "2"))
    queries = [EvidenceQuery("q", two, 4, per_notice=True), EvidenceQuery("소득", two, 5)]
    assert lazy.search_batch(queries) == [[GENERAL], [GENERAL]]
    assert batches == [2] and not lazy.cold

    # 실제 검색기에 search_batch가 없으면 공고마다 search (domain.search_evidence_batch)
    calls: list[tuple[str, ...]] = []

    class _Plain:
        def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list:
            calls.append(conditions.notice_ids)
            return [GENERAL]

    plain = comp.LazyEvidenceTool(lambda: _Plain(), clock=clock)
    assert plain.search_batch(queries) == [[GENERAL, GENERAL], [GENERAL]]
    assert calls == [("1",), ("2",), ("1", "2")]


def test_prewarm_builds_and_runs_the_warm_search_once_while_in_flight() -> None:
    release = threading.Event()
    warm_queries: list[str] = []
    builds: list[int] = []

    class _Tool:
        def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list:
            return [GENERAL]

    def build() -> Any:
        builds.append(1)
        return _Tool()

    def warm_search(tool: Any) -> None:
        warm_queries.append("warm")
        release.wait(2.0)

    clock = _Clock()
    lazy = comp.LazyEvidenceTool(build, warm_search=warm_search, clock=clock)
    thread = lazy.prewarm()
    assert thread is not None
    assert lazy.prewarm() is None  # 진행 중이면 또 띄우지 않는다
    release.set()
    thread.join(2.0)
    assert warm_queries == ["warm"] and builds == [1]
    assert lazy.cold  # 데우기 검색은 cold를 끄지 않는다(처음 보는 질의는 여전히 캐시가 비었다)

    assert lazy.prewarm() is None  # 마지막 데우기 30초 안: 다시 하지 않는다
    clock.now += comp.WARM_MIN_INTERVAL_S + 1
    # 데우기가 성공했으면 30초가 지나도 다시 데우지 않는다(사용자 검색이 아직 없어 cold여도).
    # 예전에는 cold가 참인 동안 30초마다 데우기 검색이 경쟁률 질의와 compute를 나눠 썼다.
    assert lazy.cold and lazy.prewarm() is None
    clock.now += 300.0  # 데운 뒤로도 cold_after_idle_s가 지났다 → 다시 데운다
    again = lazy.prewarm()
    assert again is not None
    again.join(2.0)
    assert warm_queries == ["warm", "warm"] and builds == [1]  # 검색기는 다시 만들지 않는다

    assert lazy.search("q", QueryConditions()) == [GENERAL]
    clock.now += comp.WARM_MIN_INTERVAL_S + 1
    assert lazy.prewarm() is None  # 따뜻하면 데우지 않는다


def test_failing_searches_do_not_trigger_a_warmup_every_30_seconds() -> None:
    # 사용자 검색이 계속 실패(예: 제한 시간 초과)해 cold가 계속 참이어도, 성공한 데우기가 있으면
    # cold_after_idle_s 동안 다시 데우지 않는다.
    clock = _Clock()
    warms: list[int] = []

    class _Tool:
        def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list:
            raise TimeoutError("slow")

    lazy = comp.LazyEvidenceTool(
        lambda: _Tool(), warm_search=lambda tool: warms.append(1), clock=clock
    )
    first = lazy.prewarm()
    assert first is not None
    first.join(2.0)
    for _ in range(9):  # 30초 간격 요청 9번 = 270초 (< 300초)
        clock.now += comp.WARM_MIN_INTERVAL_S
        with pytest.raises(TimeoutError):
            lazy.search("q", QueryConditions())
        assert lazy.cold
        assert lazy.prewarm() is None
    assert warms == [1]


def test_failed_warmup_is_retried_after_the_throttle_interval() -> None:
    clock = _Clock()
    attempts: list[int] = []

    def warm_search(tool: Any) -> None:
        attempts.append(1)
        raise ConnectionError("db asleep")

    lazy = comp.LazyEvidenceTool(
        lambda: FakeEvidenceTool(default=[GENERAL]), warm_search=warm_search, clock=clock
    )
    first = lazy.prewarm()
    assert first is not None
    first.join(2.0)
    assert lazy.prewarm() is None  # 30초 안: 실패해도 요청마다 다시 띄우지 않는다
    clock.now += comp.WARM_MIN_INTERVAL_S + 1
    retry = lazy.prewarm()  # 실패한 데우기는 데운 것으로 치지 않는다 → 30초 뒤 다시
    assert retry is not None
    retry.join(2.0)
    assert len(attempts) == 2


def test_idle_is_measured_on_the_wall_clock_not_monotonic(monkeypatch: pytest.MonkeyPatch) -> None:
    # 얼려진 서버리스 인스턴스: 요청 사이 5분 동안 monotonic은 멈췄고 벽시계만 흘렀다.
    wall = [1_000_000.0]
    frozen = 500.0
    monkeypatch.setattr(time, "time", lambda: wall[0])
    monkeypatch.setattr(time, "monotonic", lambda: frozen)
    lazy = comp.LazyEvidenceTool(lambda: FakeEvidenceTool(default=[GENERAL]), prewarm_enabled=False)
    assert lazy.search("q", QueryConditions()) == [GENERAL]
    assert not lazy.cold
    wall[0] += 301.0
    assert lazy.cold  # monotonic만 봤다면 따뜻하다고 잘못 봤다
    wall[0] -= 3600.0  # 벽시계가 뒤로 갔다(NTP 보정): 확실하지 않으니 차갑다고 본다
    assert lazy.cold


def test_prewarm_is_off_when_disabled() -> None:
    lazy = comp.LazyEvidenceTool(lambda: FakeEvidenceTool(), prewarm_enabled=False)
    assert lazy.prewarm() is None


def test_warmup_build_failure_does_not_block_later_searches() -> None:
    attempts: list[int] = []

    def build() -> Any:
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError(f"cannot reach {LOCAL}")
        return FakeEvidenceTool(default=[GENERAL])

    lazy = comp.LazyEvidenceTool(build, secrets=[LOCAL], warm_search=lambda tool: None)
    thread = lazy.prewarm()
    assert thread is not None
    thread.join(2.0)
    assert not thread.is_alive()
    assert lazy.search("q", QueryConditions()) == [GENERAL]  # 검색이 다시 만든다
    assert len(attempts) == 2


def test_hanging_warm_search_does_not_block_user_search() -> None:
    hang = threading.Event()

    lazy = comp.LazyEvidenceTool(
        lambda: FakeEvidenceTool(default=[GENERAL]), warm_search=lambda tool: hang.wait(5.0)
    )
    thread = lazy.prewarm()
    assert thread is not None
    time.sleep(0.05)  # 데우기가 검색기를 만들고 고정 질의 검색에서 멈춘 상태
    started = time.monotonic()
    assert lazy.search("q", QueryConditions()) == [GENERAL]
    assert time.monotonic() - started < 0.5
    hang.set()
    thread.join(2.0)


def test_search_waits_for_in_flight_warmup_build_and_reuses_it() -> None:
    building = threading.Event()
    finish = threading.Event()
    builds: list[int] = []

    def build() -> Any:
        builds.append(1)
        building.set()
        finish.wait(2.0)
        return FakeEvidenceTool(default=[GENERAL])

    lazy = comp.LazyEvidenceTool(build)
    thread = lazy.prewarm()
    assert thread is not None and building.wait(1.0)
    result: list[Any] = []
    searcher = threading.Thread(target=lambda: result.append(lazy.search("q", QueryConditions())))
    searcher.start()
    time.sleep(0.05)
    finish.set()
    searcher.join(2.0)
    thread.join(2.0)
    assert result == [[GENERAL]] and builds == [1]  # 연결을 두 번 만들지 않는다


# ---------------------------------------------------------------------------
# 4. 그래프: 차가울 때만 남은 예산 안에서 늘린다
# ---------------------------------------------------------------------------

FAST = AgentSettings(
    tool_timeout_s=0.3,
    extractor_timeout_s=0.3,
    budget_margin_s=0.2,
    request_budget_s=3.0,
    evidence_cold_timeout_s=1.0,
)


class _SlowEvidence(FakeEvidenceTool):
    def __init__(self, delay_s: float, *, cold: bool | None = None, **kwargs: Any) -> None:
        super().__init__(default=[GENERAL], **kwargs)
        self.delay_s = delay_s
        if cold is not None:
            self.cold = cold
        self.prewarms = 0

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        time.sleep(self.delay_s)
        return super().search(query, conditions, k)

    def prewarm(self) -> None:
        self.prewarms += 1


def _graph(evidence: Any, settings: AgentSettings = FAST) -> AskGraph:
    competition = CompetitionResult(
        regions=(),
        expansion_reason=None,
        included_notice_ids=(),
        total_supply=0,
        total_applicants=0,
        aggregate_ratio=None,
        per_notice_ratios={},
        exclusions=(),
        sample_size=0,
    )
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=evidence,
        competition=FakeCompetitionTool(competition),
        commute=FakeCommuteTool(CommuteResult("x", ())),
        settings=settings,
    )


def _checklist(result: Any) -> Any:
    return next(c for c in result.cards if c.kind == "notice_checklist")


def _evidence_record(result: Any) -> Any:
    return next(r for r in result.tools_called if r.tool == "notice_evidence")


async def test_cold_first_search_gets_the_extended_deadline_and_succeeds() -> None:
    # 도구 제한 0.3초보다 느린 첫 검색(0.6초) → 차가우면 최대 1.0초까지 기다린다
    evidence = _SlowEvidence(0.6, cold=True)
    graph = _graph(evidence)
    result = await graph.run(QUESTION)
    assert _checklist(result).status is CardStatus.OK
    record = _evidence_record(result)
    assert record.ok and record.duration_ms >= 550
    assert evidence.prewarms == 1  # 요청 시작 때 데우기 알림
    graph.close()


async def test_warm_search_keeps_the_normal_tool_timeout() -> None:
    evidence = _SlowEvidence(0.6, cold=False)
    graph = _graph(evidence)
    result = await graph.run(QUESTION)
    card = _checklist(result)
    assert card.status is CardStatus.TEMPORARY_FAILURE and card.error_type == "timeout"
    assert _evidence_record(result).duration_ms < 450  # 0.3초 제한 그대로
    graph.close()


async def test_tool_without_cold_attribute_keeps_the_normal_timeout() -> None:
    evidence = _SlowEvidence(0.6)  # cold 속성 없음 (기존 도구·가짜 구현)
    graph = _graph(evidence)
    result = await graph.run(QUESTION)
    assert _checklist(result).error_type == "timeout"
    graph.close()


async def test_cold_deadline_never_exceeds_the_remaining_request_budget() -> None:
    # 예산 1.0초 - 여유 0.2초 → 상한(5초)이 아니라 남은 약 0.8초에서 끊는다. 504 없이 부분 응답.
    settings = AgentSettings(
        tool_timeout_s=0.3,
        extractor_timeout_s=0.3,
        budget_margin_s=0.2,
        request_budget_s=1.0,
        evidence_cold_timeout_s=5.0,
    )
    evidence = _SlowEvidence(3.0, cold=True)
    graph = _graph(evidence, settings)
    started = time.monotonic()
    result = await graph.run(QUESTION)
    took = time.monotonic() - started
    assert _checklist(result).error_type == "timeout"
    assert 0.6 <= _evidence_record(result).duration_ms / 1000 <= 0.85
    assert took < 1.0
    graph.close()


def test_evidence_timeout_without_deadline_or_when_warm_is_the_tool_timeout() -> None:
    graph = _graph(_SlowEvidence(0.0, cold=True))
    assert graph.evidence_timeout({}) == FAST.tool_timeout_s  # 예산 시각을 모르면 늘리지 않는다
    far = time.monotonic() + 100.0
    assert graph.evidence_timeout({"budget_deadline": far}) == FAST.evidence_cold_timeout_s
    near = time.monotonic() + 0.1  # 남은 예산이 도구 제한보다 짧아도 줄이지는 않는다
    assert graph.evidence_timeout({"budget_deadline": near}) == FAST.tool_timeout_s
    warm = _graph(_SlowEvidence(0.0, cold=False))
    assert warm.evidence_timeout({"budget_deadline": far}) == FAST.tool_timeout_s
    graph.close()
    warm.close()


async def test_real_lazy_tool_extends_only_until_the_first_successful_search() -> None:
    # 실제 LazyEvidenceTool을 그래프에 꽂는다: 첫 요청은 차가워 1.0초까지 기다려 성공하고,
    # 성공한 뒤의 요청은 0.3초(tool_timeout_s)로 돌아간다.
    class _Tool:
        def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
            time.sleep(0.6)
            return [GENERAL]

    lazy = comp.LazyEvidenceTool(lambda: _Tool())
    graph = _graph(lazy)
    first = await graph.run(QUESTION)
    assert _checklist(first).status is CardStatus.OK
    assert _evidence_record(first).duration_ms >= 550
    assert not lazy.cold

    second = await graph.run(QUESTION)
    assert _checklist(second).error_type == "timeout"
    assert _evidence_record(second).duration_ms < 450
    graph.close()


# ---------------------------------------------------------------------------
# 5. 조립: openai 임베딩이면 HedgedEmbedder로 감싸고, 앱 종료 때 닫는다
# ---------------------------------------------------------------------------


class _FakeOpenAIClient:
    """openai.OpenAI 대신 쓰는 가짜 (네트워크 없음). embeddings.create와 close만 있다."""

    def __init__(self, dimension: int) -> None:
        self.dimension = dimension
        self.timeouts: list[float] = []
        self.closed = False
        self.embeddings = self

    def create(self, **kwargs: Any) -> Any:
        from types import SimpleNamespace

        self.timeouts.append(kwargs["timeout"])
        vector = [1.0] + [0.0] * (self.dimension - 1)
        data = [SimpleNamespace(index=i, embedding=vector) for i in range(len(kwargs["input"]))]
        return SimpleNamespace(data=data, usage=None, model=kwargs["model"])

    def close(self) -> None:
        self.closed = True


def test_build_components_wraps_the_openai_query_embedder_and_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from housing_rag.llm import settings as llm_settings

    clients: list[_FakeOpenAIClient] = []

    def fake_client(settings: Any, purpose: str) -> _FakeOpenAIClient:
        clients.append(_FakeOpenAIClient(settings.embedding_dim))
        return clients[-1]

    monkeypatch.setattr(llm_settings, "_openai_client", fake_client)
    monkeypatch.setattr(comp, "stored_embedding_meta", lambda conn_factory: {})
    env = {
        "DATABASE_URL": LOCAL,
        "HOUSING_RAG_DATABASE": "local",
        "LLM_PROVIDER": "rule",
        "EMBEDDING_PROVIDER": "openai",
        "OPENAI_API_KEY": "sk-test-not-a-real-key",
        "EMBEDDING_DIM": "8",
    }
    built = comp.build_components(env, warm=False, composer=None, guard=None)
    try:
        lazy = built.graph._evidence
        assert isinstance(lazy, comp.LazyEvidenceTool)
        lazy.prepare()  # 검색기 만들기 (DB 확인은 가짜, 임베딩 클라이언트는 가짜)
        embedder = lazy._tool._embedder  # type: ignore[union-attr]
        assert isinstance(embedder, HedgedEmbedder)
        assert (embedder.deadline_s, embedder.hedge_after_s, embedder.max_attempts) == (2.0, 0.8, 2)
        assert len(clients) == 1
        assert embedder.embed(["q"])[0][0] == pytest.approx(1.0)
        # 요청 타임아웃 = min(EMBEDDING_TIMEOUT_S 기본 2.0, 남은 마감) ≤ 2.0
        assert 0 < clients[0].timeouts[0] <= 2.0
    finally:
        built.close()
    assert clients[0].closed  # 앱 종료 때 임베더(HTTP 연결 풀)를 닫는다


# ---------------------------------------------------------------------------
# 6. DB에 닿지 않으면 여전히 빨리 실패하고 쿨다운한다
# ---------------------------------------------------------------------------


class _UnreachablePool:
    attempts = 0

    def __init__(self, conninfo: str, **kwargs: Any) -> None:
        pass

    def open(self, wait: bool = True) -> None:
        pass

    @contextmanager
    def connection(self, timeout: float | None = None) -> Iterator[Any]:
        type(self).attempts += 1
        raise PoolTimeout("couldn't get a connection after 2.00 sec")
        yield  # pragma: no cover

    def close(self, timeout: float = 5.0) -> None:
        pass


async def test_unreachable_db_fails_fast_and_cools_down_even_when_cold() -> None:
    env = {
        "DATABASE_URL": LOCAL,
        "HOUSING_RAG_DATABASE": "local",
        "ALLOW_HASHING_EMBEDDER": "1",
        "EMBEDDING_DIM": "32",
        "LLM_PROVIDER": "rule",
    }
    config = comp.ServingConfig.from_env(env)
    settings, _ = comp._llm_settings(env)
    _UnreachablePool.attempts = 0
    pool = comp.PostgresPool(LOCAL, config, pool_factory=_UnreachablePool)
    lazy = comp.LazyEvidenceTool(
        comp._evidence_builder(settings, None, pool, config),
        secrets=config.secrets(),
        warm_search=comp.warmup_search,
    )

    # 요청 시작의 데우기가 연결 실패를 먼저 겪는다 → 풀 쿨다운
    thread = lazy.prewarm()
    assert thread is not None
    thread.join(2.0)
    assert _UnreachablePool.attempts == 1

    # 차가워서 제한 시간을 늘려도, 검색은 쿨다운으로 바로 실패한다(풀 대기 없음)
    graph = _graph(lazy, replace_settings(FAST, evidence_cold_timeout_s=2.0))
    started = time.monotonic()
    result = await graph.run(QUESTION)
    card = _checklist(result)
    assert card.status is CardStatus.TEMPORARY_FAILURE
    assert card.error_type == "DatabaseCoolingDown"
    assert time.monotonic() - started < 1.0
    assert _UnreachablePool.attempts == 1  # 쿨다운 동안 새 연결을 시도하지 않는다
    assert lazy.cold
    graph.close()


def replace_settings(settings: AgentSettings, **changes: Any) -> AgentSettings:
    from dataclasses import replace

    return replace(settings, **changes)
