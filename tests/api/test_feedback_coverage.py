"""POST /api/feedback, GET /api/coverage, 의견 요약 CLI, 운영 설정(조립 루트).

의견에는 정해진 코드만 저장한다: 질문·자유 입력·IP는 받지도 저장하지도 않는다.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient

from housing_rag.agent.graph import AskResult
from housing_rag.api.app import create_app
from housing_rag.api.ops import CoverageCache, OpsServices
from housing_rag.composition import ServingConfig, ServingConfigError, create_serving_app
from housing_rag.domain import QueryConditions
from housing_rag.feedback_report import format_summary
from housing_rag.store.ops import (
    FeedbackRecord,
    MemoryOpsStore,
    latency_bucket,
    ops_migration_statements,
    ops_size_estimate,
    summarize_feedback,
)


class Runner:
    async def run(self, question: str, overrides: dict[str, Any] | None = None) -> AskResult:
        return AskResult(
            conditions=QueryConditions(), cards=[], tools_called=[], status="ok", data_as_of=None
        )


def _client(store: MemoryOpsStore | None = None, **ops: Any) -> tuple[TestClient, MemoryOpsStore]:
    store = store or MemoryOpsStore()
    return TestClient(create_app(Runner, ops=OpsServices(store=store, **ops))), store


GOOD = {
    "request_id": "3f1c2b9e-1d1a-4f7e-9a51-6f0e1c2d3b4a",
    "rating": "down",
    "reason": "wrong_citation",
    "cards": {"notice_checklist": "ok", "competition": "empty", "commute": "temporary_failure"},
    "answer_source": "fallback",
    "models": ["gpt-6.2-sol", "gpt-6.2-sol", "text-embedding-3-small"],
    "latency_ms": 7300.5,
}


def test_feedback_is_stored_as_codes_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO)
    client, store = _client()
    resp = client.post("/api/feedback", json=GOOD, headers={"X-Request-ID": "fb-1"})
    assert resp.status_code == 200
    assert resp.json() == {"request_id": "fb-1", "stored": True}
    record, _at = store.feedback[GOOD["request_id"]]
    assert record == FeedbackRecord(
        request_id=GOOD["request_id"],
        rating="down",
        reason="wrong_citation",
        cards=GOOD["cards"],
        answer_source="fallback",
        models=("gpt-6.2-sol", "text-embedding-3-small"),
        latency_bucket="5to10s",  # 지연은 구간으로만
    )
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert '"rating": "down"' in logged and "gpt-6.2-sol" not in logged


def test_feedback_upserts_same_request() -> None:
    client, store = _client()
    client.post("/api/feedback", json={"request_id": "r-1", "rating": "up"})
    client.post("/api/feedback", json={"request_id": "r-1", "rating": "down", "reason": "other"})
    assert len(store.feedback) == 1
    record, _ = store.feedback["r-1"]
    assert (record.rating, record.reason, record.answer_source) == ("down", "other", None)


@pytest.mark.parametrize(
    "patch",
    [
        {"comment": "자유 입력"},  # 자유 입력 칸 없음
        {"question": "세종 신혼부부 육아휴직"},  # 질문 원문을 받지 않는다
        {"reason": "자격이 이상함"},  # 정해진 코드만
        {"rating": "meh"},
        {"cards": {"notice_checklist": "great"}},
        {"cards": {"unknown_card": "ok"}},
        {"answer_source": "human"},
        {"models": ["gpt 6 <script>"]},
        {"models": ["a", "b", "c", "d", "e"]},
        {"request_id": "../../etc"},
        {"latency_ms": -1},
    ],
)
def test_feedback_rejects_free_text_and_unknown_codes(patch: dict[str, Any]) -> None:
    client, store = _client()
    resp = client.post("/api/feedback", json={**GOOD, **patch})
    assert resp.status_code == 422
    assert store.feedback == {}
    for value in patch.values():  # 422 본문이 입력값을 되돌려 주지 않는다
        if isinstance(value, str):
            assert value not in resp.text


def _rejected_events(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "housing_rag.api"]
    return [e for e in events if e["event"].endswith("_rejected")]


def test_feedback_validation_error_is_logged_as_feedback_rejected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="housing_rag.api")
    client, _ = _client()
    resp = client.post(
        "/api/feedback", json={**GOOD, "rating": "meh"}, headers={"X-Request-ID": "fb-422"}
    )
    assert resp.status_code == 422
    assert _rejected_events(caplog) == [
        {
            "event": "feedback_rejected",
            "request_id": "fb-422",
            "status": 422,
            "error_type": "validation_error",
        }
    ]


@pytest.mark.parametrize("path", ["/api/ask", "/api/ask/stream"])
def test_ask_validation_error_is_still_logged_as_ask_rejected(
    caplog: pytest.LogCaptureFixture, path: str
) -> None:
    caplog.set_level(logging.INFO, logger="housing_rag.api")
    client, _ = _client()
    resp = client.post(path, json={"question": ""}, headers={"X-Request-ID": "ask-422"})
    assert resp.status_code == 422
    assert [(e["event"], e["status"]) for e in _rejected_events(caplog)] == [("ask_rejected", 422)]


class BrokenStore(MemoryOpsStore):
    def save_feedback(self, record: FeedbackRecord) -> None:
        raise ConnectionError("postgresql://user:pw@host/db down")


def test_feedback_store_failure_is_503_without_details() -> None:
    client, _ = _client(BrokenStore())
    resp = client.post("/api/feedback", json=GOOD)
    assert resp.status_code == 503
    assert resp.json()["error"] == "feedback_unavailable"
    assert "postgresql" not in resp.text


def test_feedback_is_rate_limited() -> None:
    client, _ = _client(feedback_per_minute=2)
    statuses = [client.post("/api/feedback", json=GOOD).status_code for _ in range(3)]
    assert statuses == [200, 200, 429]
    # 의견 제한은 질문 제한과 따로 센다
    assert client.post("/api/ask", json={"question": "세종"}).status_code == 200


def test_feedback_without_ops_uses_process_memory() -> None:
    client = TestClient(create_app(Runner))
    assert client.post("/api/feedback", json=GOOD).status_code == 200


@pytest.mark.parametrize(
    ("ms", "bucket"),
    [(None, None), (-1, None), (0, "lt5s"), (4999, "lt5s"), (5000, "5to10s"), (25000, "ge20s")],
)
def test_latency_bucket(ms: float | None, bucket: str | None) -> None:
    assert latency_bucket(ms) == bucket


# ---------------------------------------------------------------------------
# 데이터 범위
# ---------------------------------------------------------------------------


COVERAGE = {
    "notices": {"count": 120, "from": "2025-12-08", "to": "2026-11-30"},
    "competition": {"from": "2022-01-03", "to": "2026-11-28"},
}


def test_coverage_is_cached_and_health_reads_cache_only() -> None:
    calls = []

    def load() -> dict[str, Any]:
        calls.append(1)
        return COVERAGE

    cache = CoverageCache(load)
    ops = OpsServices(store=MemoryOpsStore(), coverage=cache)
    assert ops.health()["data_coverage"] is None  # 아직 아무도 묻지 않았다: DB에 가지 않는다
    client = TestClient(create_app(Runner, ops=ops))
    assert client.get("/api/coverage").json() == COVERAGE
    assert client.get("/api/coverage").json() == COVERAGE
    assert calls == [1]
    assert ops.health()["data_coverage"] == COVERAGE


def test_coverage_failure_returns_nulls_and_backs_off() -> None:
    now = [0.0]
    calls = []

    def load() -> dict[str, Any]:
        calls.append(1)
        raise ConnectionError("down")

    cache = CoverageCache(load, error_ttl_s=60, monotonic=lambda: now[0])
    client = TestClient(create_app(Runner, ops=OpsServices(coverage=cache)))
    assert client.get("/api/coverage").json() == {"notices": None, "competition": None}
    client.get("/api/coverage")
    assert calls == [1]
    now[0] = 61.0
    client.get("/api/coverage")
    assert calls == [1, 1]


# ---------------------------------------------------------------------------
# 요약 CLI·크기
# ---------------------------------------------------------------------------


def test_summary_counts_by_rating_reason_source() -> None:
    summary = summarize_feedback(
        [
            ("up", None, "llm"),
            ("down", "wrong_citation", "llm"),
            ("down", "missing_info", "fallback"),
            ("down", "wrong_citation", None),
        ]
    )
    assert summary.total == 4
    assert summary.by_rating == {"up": 1, "down": 3}
    assert summary.by_reason == {"none": 1, "wrong_citation": 2, "missing_info": 1}
    assert summary.by_source_rating == {
        "llm": {"up": 1, "down": 1},
        "fallback": {"down": 1},
        "unknown": {"down": 1},
    }
    text = format_summary(summary, 30)
    assert "최근 30일): 4건" in text and "[wrong_citation]: 2" in text
    assert "llm: 1 / 1 (👎 비율 50%)" in text


def test_memory_summary_filters_by_time() -> None:
    store = MemoryOpsStore()
    store.save_feedback(FeedbackRecord("r1", "up"))
    later = datetime.now(UTC).replace(year=2999)
    assert store.feedback_summary(later).total == 0
    assert store.feedback_summary().total == 1


def test_ops_tables_are_tiny_and_ddl_is_idempotent() -> None:
    assert ops_size_estimate() < 5 * 1024 * 1024
    assert all("IF NOT EXISTS" in s for s in ops_migration_statements())


# ---------------------------------------------------------------------------
# 조립 루트 설정
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "value"), [("", 3.0), ("0", 0.0), ("off", 0.0), ("0.5", 0.5), ("10", 10.0)]
)
def test_daily_budget_env(raw: str, value: float) -> None:
    assert ServingConfig.from_env({"DAILY_LLM_BUDGET_USD": raw}).daily_llm_budget_usd == value


@pytest.mark.parametrize("raw", ["-1", "abc", "inf", "nan"])
def test_daily_budget_env_rejects_bad_values(raw: str) -> None:
    with pytest.raises(ServingConfigError) as err:
        ServingConfig.from_env({"DAILY_LLM_BUDGET_USD": raw})
    assert raw not in str(err.value) or raw in ("inf", "nan")


def test_serving_health_shows_budget_state_without_money() -> None:
    app = create_serving_app({"DAILY_LLM_BUDGET_USD": "2.5", "LLM_PROVIDER": "rule"}, env_file=None)
    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["daily_llm_budget"] == "unknown"
        assert health["daily_llm_budget_enabled"] is True
        assert "2.5" not in str(health)
        client.post("/api/ask", json={"question": "세종 신혼부부 특별공급"})
        assert client.get("/api/health").json()["daily_llm_budget"] == "under"
        coverage = client.get("/api/coverage").json()  # demo: DB 없음
        assert coverage == {"notices": None, "competition": None}
        assert client.post("/api/feedback", json=GOOD).status_code == 200
    off = create_serving_app({"DAILY_LLM_BUDGET_USD": "off"}, env_file=None)
    with TestClient(off) as client:
        assert client.get("/api/health").json()["daily_llm_budget"] == "disabled"
