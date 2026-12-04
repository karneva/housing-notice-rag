"""FastAPI 엔드포인트 테스트. 실행기는 가짜 도구를 넣은 실제 그래프 또는 가짜 실행기다."""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import replace
from datetime import date

import pytest
from fastapi.testclient import TestClient

from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import (
    FakeCommuteTool,
    FakeCompetitionTool,
    FakeDataVersionTool,
    FakeEvidenceTool,
)
from housing_rag.agent.graph import (
    AgentSettings,
    AskGraph,
    AskResult,
    Bulkhead,
    RequestBudgetExceeded,
    call_tool,
)
from housing_rag.api.app import RESPONSE_EXAMPLES, AskResponse, RateLimiter, create_app
from housing_rag.domain import (
    Citation,
    CommuteOption,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    NoticeCounts,
    QueryConditions,
)

REPRESENTATIVE = (
    "세종에서 신혼부부 특별공급을 알아보고 있어. 배우자가 육아휴직 중인데 무엇을 확인해야 해? "
    "세종의 경쟁률 자료가 적으면 비슷한 지역도 비교해줘. 직장은 정부세종청사 근처야."
)

CITATION = Citation(
    "N-SJ-1",
    "N-SJ-1-corr1",
    2,
    7,
    "Ⅲ-2",
    "신혼부부 특별공급 신청자격",
    end_page=8,
    valid_from_version=2,
    document_kind=DocumentKind.CORRECTION,
)
COMPETITION = CompetitionResult(
    regions=("세종",),
    expansion_reason=None,
    included_notice_ids=("N-SJ-1",),
    total_supply=40,
    total_applicants=200,
    aggregate_ratio=5.0,  # 200 ÷ 40
    per_notice_ratios={"N-SJ-1": 5.0},
    exclusions=(),
    sample_size=1,
    per_notice_counts={"N-SJ-1": NoticeCounts(40, 200)},
    as_of=date(2026, 11, 30),
)
COMMUTE = CommuteResult(
    "정부세종청사",
    (
        CommuteOption("C-101", "B1", "상행", "S-12", "S-20", 3, 9, "route"),
        CommuteOption("C-205", "", "", "", "", 0, 0, "straight_line", distance_m=1850.0),
    ),
)
DATA_AS_OF = date(2026, 12, 1)
FAST = AgentSettings(tool_timeout_s=0.3, extractor_timeout_s=0.3, request_budget_s=3.0)


def graph_factory(  # noqa: ANN201
    commute: FakeCommuteTool | None = None,
    data_version: FakeDataVersionTool | None = None,
    competition: FakeCompetitionTool | None = None,
):
    def factory() -> AskGraph:
        return AskGraph(
            extractor=RuleBasedExtractor(),
            evidence=FakeEvidenceTool(default=[CITATION]),
            competition=competition or FakeCompetitionTool(COMPETITION),
            commute=commute or FakeCommuteTool(COMMUTE),
            settings=FAST,
            data_version=data_version or FakeDataVersionTool(DATA_AS_OF),
        )

    return factory


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(graph_factory()))


def test_ask_returns_cards_and_echoes_request_id(client: TestClient) -> None:
    resp = client.post(
        "/api/ask", json={"question": REPRESENTATIVE}, headers={"X-Request-ID": "demo-123"}
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["request_id"] == "demo-123"
    assert resp.headers["X-Request-ID"] == "demo-123"
    assert body["status"] == "ok"
    assert [c["kind"] for c in body["cards"]] == ["notice_checklist", "competition", "commute"]
    assert {c["status"] for c in body["cards"]} == {"ok"}
    assert {t["tool"] for t in body["tools_called"]} >= {"notice_evidence", "commute"}
    assert body["data_as_of"] == "2026-12-01"  # DataVersionTool → 응답 머리글


def test_response_exposes_new_card_fields(client: TestClient) -> None:
    resp = client.post("/api/ask", json={"question": REPRESENTATIVE})
    cards = {c["kind"]: c for c in resp.json()["cards"]}

    (evidence,) = cards["notice_checklist"]["evidence"]
    assert (evidence["page"], evidence["end_page"], evidence["page_label"]) == (7, 8, "7~8쪽")
    assert (evidence["valid_from_version"], evidence["document_kind"]) == (2, "correction")
    assert evidence["applied_version_label"] == "정정공고 v2 문구, 현재 게시 버전 v2 기준"

    competition = cards["competition"]
    assert competition["compared_notices"] == [
        {"notice_id": "N-SJ-1", "supply_count": 40, "applicant_count": 200, "ratio": 5.0}
    ]
    assert competition["as_of"] == "2026-11-30"
    assert competition["notes"] == []

    route, straight = cards["commute"]["candidates"]
    assert (route["distance_label"], route["board_seq"], route["alight_seq"]) == (
        "노선 경로",
        3,
        9,
    )
    assert (straight["distance_label"], straight["distance_m"]) == ("직선거리", 1850.0)
    assert straight["route_id"] is None and straight["board_seq"] is None


def test_data_as_of_is_null_when_lookup_fails() -> None:
    broken = FakeDataVersionTool(DATA_AS_OF, error=ConnectionError("pg down"))
    client = TestClient(create_app(graph_factory(data_version=broken)))
    body = client.post("/api/ask", json={"question": REPRESENTATIVE}).json()
    assert body["data_as_of"] is None
    assert body["status"] == "ok"  # 카드는 영향받지 않는다


def test_request_id_generated_when_missing_or_malformed(client: TestClient) -> None:
    first = client.post("/api/ask", json={"question": "세종 신혼부부 특별공급"})
    bad = client.post(
        "/api/ask", json={"question": "세종 신혼부부 특별공급"}, headers={"X-Request-ID": "a b<c>"}
    )
    assert len(first.json()["request_id"]) == 36  # uuid4 문자열
    assert bad.json()["request_id"] != "a b<c>"
    assert bad.headers["X-Request-ID"] == bad.json()["request_id"]


@pytest.mark.parametrize("question", ["", "   ", "가" * 1001])
def test_invalid_question_is_422_without_echoing_input(client: TestClient, question: str) -> None:
    resp = client.post("/api/ask", json={"question": question}, headers={"X-Request-ID": "v-1"})
    assert resp.status_code == 422
    body = resp.json()
    assert body["request_id"] == "v-1"
    assert body["error"] == "validation_error"
    if question.strip():
        assert question not in resp.text


def test_question_of_exactly_1000_chars_is_accepted(client: TestClient) -> None:
    resp = client.post("/api/ask", json={"question": "세" * 1000})
    assert resp.status_code == 200


def test_rate_limit_returns_429_then_recovers() -> None:
    clock = FakeClock()
    limiter = RateLimiter(max_requests=2, window_s=60, clock=clock)
    client = TestClient(create_app(graph_factory(), rate_limiter=limiter))
    payload = {"question": "세종 신혼부부 특별공급"}

    assert client.post("/api/ask", json=payload).status_code == 200
    assert client.post("/api/ask", json=payload).status_code == 200
    limited = client.post("/api/ask", json=payload, headers={"X-Request-ID": "rl-1"})
    assert limited.status_code == 429
    assert limited.json()["request_id"] == "rl-1"
    assert limited.headers["Retry-After"] == "60"  # 첫 요청 이후 경과 0초 → 60초 남음

    clock.now += 60  # 창이 지나면 다시 허용
    assert client.post("/api/ask", json=payload).status_code == 200


def test_partial_failure_when_commute_times_out() -> None:
    release = threading.Event()
    commute = FakeCommuteTool(COMMUTE, block=release, max_block_s=5.0)
    # with 블록: 이벤트 루프를 요청 사이에 유지한다 (운영 서버와 같은 조건).
    with TestClient(create_app(graph_factory(commute))) as client:
        try:
            started = time.perf_counter()
            resp = client.post(
                "/api/ask",
                json={"question": REPRESENTATIVE},
                headers={"X-Request-ID": "neo4j-down"},
            )
            elapsed = time.perf_counter() - started
        finally:
            release.set()

    assert elapsed < 2.0  # 통근 도구는 5초까지 멈추지만 0.3초 타임아웃 뒤 응답한다
    assert resp.status_code == 200
    body = resp.json()
    assert body["request_id"] == "neo4j-down"
    assert body["status"] == "partial"
    statuses = {c["kind"]: c["status"] for c in body["cards"]}
    assert statuses == {
        "notice_checklist": "ok",
        "competition": "ok",
        "commute": "temporary_failure",
    }
    commute_call = next(t for t in body["tools_called"] if t["tool"] == "commute")
    assert commute_call["ok"] is False and commute_call["error_type"] == "timeout"


def test_logs_have_request_id_and_tools_but_no_question(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="housing_rag.api"):
        client.post(
            "/api/ask", json={"question": REPRESENTATIVE}, headers={"X-Request-ID": "log-1"}
        )
        client.post("/api/ask", json={"question": ""})

    records = [r for r in caplog.records if r.name == "housing_rag.api"]
    assert records
    events = [json.loads(r.getMessage()) for r in records]
    tool_events = [e for e in events if e["event"] == "tool_call"]
    assert tool_events and all(e["request_id"] == "log-1" for e in tool_events)
    assert all({"tool", "duration_ms", "ok", "error_type"} <= e.keys() for e in tool_events)

    all_text = "\n".join(r.getMessage() for r in records)
    for sensitive in (REPRESENTATIVE, "육아휴직", "정부세종청사", "신혼부부"):
        assert sensitive not in all_text
    # 카드에 새로 실린 값(인용 문구, 적용 버전 표시, 기준일)도 로그로 새지 않는다.
    for card_text in (CITATION.quote, "현재 게시 버전", "직선거리", "2026-11-30"):
        assert card_text not in all_text


class _RaisingRunner:
    def __init__(self, exc: Exception) -> None:
        self.exc = exc

    async def run(self, question: str, overrides: dict | None = None) -> AskResult:
        raise self.exc


def test_request_budget_exceeded_is_504() -> None:
    client = TestClient(create_app(lambda: _RaisingRunner(RequestBudgetExceeded())))
    resp = client.post("/api/ask", json={"question": "세종"})
    assert resp.status_code == 504
    assert resp.json()["error"] == "request_timeout"


def test_internal_error_hides_exception_message(caplog: pytest.LogCaptureFixture) -> None:
    client = TestClient(create_app(lambda: _RaisingRunner(ValueError("세종 육아휴직 비밀"))))
    with caplog.at_level(logging.INFO, logger="housing_rag.api"):
        resp = client.post("/api/ask", json={"question": "세종"})
    assert resp.status_code == 500
    assert "육아휴직" not in resp.text
    assert "육아휴직" not in caplog.text
    assert '"error_type": "ValueError"' in caplog.text


def test_overrides_are_passed_to_runner() -> None:
    seen: dict = {}

    class RecordingRunner:
        async def run(self, question: str, overrides: dict | None = None) -> AskResult:
            seen["overrides"] = overrides
            return AskResult(QueryConditions(), [], [], "ok")

    client = TestClient(create_app(RecordingRunner))
    resp = client.post(
        "/api/ask",
        json={"question": "세종", "overrides": {"commute_destination": "정부세종청사"}},
    )
    assert resp.status_code == 200
    assert seen["overrides"] == {"commute_destination": "정부세종청사"}


def test_unknown_override_field_is_rejected(client: TestClient) -> None:
    resp = client.post("/api/ask", json={"question": "세종", "overrides": {"income": 5000}})
    assert resp.status_code == 422


def test_openapi_has_normal_and_partial_failure_examples(client: TestClient) -> None:
    spec = client.get("/openapi.json").json()
    op = spec["paths"]["/api/ask"]["post"]
    examples = op["responses"]["200"]["content"]["application/json"]["examples"]
    assert set(examples) == {"normal", "partial_failure"}
    partial = examples["partial_failure"]["value"]
    commute = next(c for c in partial["cards"] if c["kind"] == "commute")
    assert commute["status"] == "temporary_failure" and commute["error_type"] == "timeout"
    assert "429" in op["responses"]


@pytest.mark.parametrize("name", ["normal", "partial_failure"])
def test_openapi_examples_match_response_model(name: str) -> None:
    """예시가 실제 응답 모델로 그대로 읽혀야 한다 (새 카드 필드 누락·오타 방지)."""
    example = RESPONSE_EXAMPLES[name]["value"]
    parsed = AskResponse.model_validate(example)
    assert parsed.model_dump(mode="json") == example

    cards = {c.kind: c for c in parsed.cards}
    competition = cards["competition"]
    # 예시 숫자도 검증 규칙을 지킨다: 공고별 접수 ÷ 모집, 총계 = 합, 종합 = 총접수 ÷ 총공급
    for n in competition.compared_notices:
        assert n.ratio == pytest.approx(n.applicant_count / n.supply_count)
    assert competition.total_supply == sum(n.supply_count for n in competition.compared_notices)
    assert competition.total_applicants == sum(
        n.applicant_count for n in competition.compared_notices
    )
    assert competition.aggregate_ratio == pytest.approx(
        competition.total_applicants / competition.total_supply
    )
    assert competition.as_of is not None
    checklist = cards["notice_checklist"]
    assert all(e.applied_version_label for e in checklist.evidence)


def test_normal_example_labels_straight_line_candidate() -> None:
    example = RESPONSE_EXAMPLES["normal"]["value"]
    commute = next(c for c in example["cards"] if c["kind"] == "commute")
    straight = [c for c in commute["candidates"] if c["distance_kind"] == "straight_line"]
    assert straight and all(
        c["distance_label"] == "직선거리" and c["distance_m"] is not None for c in straight
    )


class _TimesOutAfterToolCalls:
    """도구 두 개를 실제 call_tool로 부른 뒤(하나는 타임아웃) 전체 한도 초과로 끝나는 실행기."""

    def __init__(self) -> None:
        self.bulkhead = Bulkhead("fake", 2)
        self.release = threading.Event()

    async def run(self, question: str, overrides: dict | None = None) -> AskResult:
        await call_tool("notice_evidence", self.bulkhead, lambda: [], timeout_s=0.5)
        await call_tool("commute", self.bulkhead, self.release.wait, 5.0, timeout_s=0.05)
        raise RequestBudgetExceeded


def test_tool_calls_are_logged_with_request_id_even_on_504(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """계획서 9장: 같은 요청 ID로 도구별 소요 시간을 확인할 수 있어야 한다 (실패 요청 포함)."""
    runner = _TimesOutAfterToolCalls()
    client = TestClient(create_app(lambda: runner))
    try:
        with caplog.at_level(logging.INFO, logger="housing_rag.api"):
            resp = client.post(
                "/api/ask", json={"question": "세종"}, headers={"X-Request-ID": "budget-1"}
            )
    finally:
        runner.release.set()

    assert resp.status_code == 504
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "housing_rag.api"]
    tool_events = [e for e in events if e["event"] == "tool_call"]
    assert [(e["tool"], e["ok"], e["error_type"]) for e in tool_events] == [
        ("notice_evidence", True, None),
        ("commute", False, "timeout"),
    ]
    assert all(e["request_id"] == "budget-1" and e["duration_ms"] >= 0 for e in tool_events)
    assert events[-1]["event"] == "ask_failed"


def test_tool_calls_are_logged_once_per_call_on_success(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="housing_rag.api"):
        resp = client.post("/api/ask", json={"question": REPRESENTATIVE})
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "housing_rag.api"]
    logged = sorted(e["tool"] for e in events if e["event"] == "tool_call")
    returned = sorted(t["tool"] for t in resp.json()["tools_called"])
    assert logged == returned  # 즉시 로그 + 응답 후 보충 로그가 겹치지 않는다


def test_rate_limiter_forgets_idle_clients() -> None:
    clock = FakeClock()
    limiter = RateLimiter(max_requests=2, window_s=60, clock=clock)
    for i in range(1000):
        assert limiter.check(f"client-{i}") is None
    assert limiter.tracked_keys == 1000

    clock.now += 60  # 창이 지나면 다음 호출에서 빈 키를 쓸어 낸다
    assert limiter.check("new-client") is None
    assert limiter.tracked_keys == 1


def test_rate_limiter_sweep_keeps_active_clients_limited() -> None:
    clock = FakeClock()
    limiter = RateLimiter(max_requests=2, window_s=60, clock=clock)
    limiter.check("idle")
    clock.now += 30
    assert limiter.check("busy") is None
    assert limiter.check("busy") is None
    clock.now += 30  # 1060: 첫 기록(1000)은 창 밖, busy 기록(1030)은 창 안
    assert limiter.check("busy") == 30.0  # 1030 + 60 - 1060 = 30초 남음
    assert limiter.tracked_keys == 1  # idle은 지워지고 busy만 남는다


@pytest.mark.parametrize(
    "changes",
    [
        # 키는 있는데 경쟁률 값이 None
        {"per_notice_ratios": {"N-SJ-1": None}},
        # 합(40)·경쟁률(200 ÷ 40 = 5)은 맞지만 건수가 정수가 아님
        {"per_notice_counts": {"N-SJ-1": NoticeCounts(40.0, 200)}},
        {"per_notice_counts": {"N-SJ-1": NoticeCounts(39.5, 200)}, "total_supply": 39.5},
        # 공고 ID가 문자열이 아니어서 카드 모델에 맞지 않음
        {
            "included_notice_ids": (1,),
            "per_notice_ratios": {1: 5.0},
            "per_notice_counts": {1: NoticeCounts(40, 200)},
        },
    ],
    ids=["none_ratio", "float_count", "fractional_total", "non_str_notice_id"],
)
def test_badly_typed_competition_is_card_failure_not_500(changes: dict) -> None:
    bad = FakeCompetitionTool(replace(COMPETITION, **changes))
    client = TestClient(create_app(graph_factory(competition=bad)))
    resp = client.post(
        "/api/ask",
        json={
            "question": REPRESENTATIVE,
            "overrides": {"wants_competition": True, "region": "세종"},
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "partial"
    cards = {c["kind"]: c for c in body["cards"]}
    assert cards["competition"]["status"] == "temporary_failure"
    assert cards["competition"]["error_type"] == "validation_error"
    assert cards["competition"]["compared_notices"] == []
    assert cards["competition"]["total_supply"] is None
    assert cards["notice_checklist"]["status"] == "ok"
    assert cards["commute"]["status"] == "ok"
