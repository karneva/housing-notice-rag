"""MCP 서버: 메모리 내 클라이언트 세션으로 네 도구를 가짜 도구 위에서 부른다.

- 출력 스키마(outputSchema)와 structured content가 일치하는지 jsonschema로 확인한다.
- 오류 매핑: 입력 누락·ToolNeedsInfo → needs_info, 시간 초과 → timeout, 예외 → 예외 이름만,
  설정 없음 → not_configured. 인자 검증 실패만 is_error.
- 로그에 질문 원문·조건·예외 메시지가 남지 않는다.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import pytest

# mcp extra가 없으면(pip install -e ".[dev]") 모듈 전체를 건너뛴다. jsonschema는 mcp가 끌어오는
# 의존성이라 mcp 확인 뒤에 가져온다.
pytest.importorskip("mcp")
jsonschema = pytest.importorskip("jsonschema")

from mcp.client.client import Client  # noqa: E402
from mcp.server.mcpserver import MCPServer  # noqa: E402

from housing_rag.agent.fakes import (  # noqa: E402
    FakeCommuteTool,
    FakeCompetitionTool,
    FakeDataVersionTool,
    FakeEvidenceTool,
)
from housing_rag.domain import (  # noqa: E402
    CardStatus,
    Citation,
    CommuteOption,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
    Exclusion,
    NoticeCounts,
    QueryConditions,
    ToolNeedsInfo,
)
from housing_rag.mcp import models  # noqa: E402
from housing_rag.mcp.server import (  # noqa: E402
    ToolTimeouts,
    create_server,
    is_loopback,
    main,
    resolve_env_file,
)
from housing_rag.mcp.toolset import (  # noqa: E402
    NotConfiguredCommute,
    ToolSet,
    build_toolset,
    demo_toolset,
    resolve_backend,
)

TOOL_NAMES = {
    "search_notice_evidence",
    "get_competition_stats",
    "get_commute_options",
    "get_data_version",
}
SECRET_QUESTION = "배우자 육아휴직 중이고 연소득 7200만원인데 세종 신혼부부 특공 되나요"


@dataclass(frozen=True)
class SectionCitation(Citation):
    """store.retrieval의 CorrectionAwareCitation처럼 section을 붙인 인용."""

    section: str | None = None


def _current_citations() -> list[Citation]:
    return [
        SectionCitation(
            notice_id="N1",
            document_id="N1-correction-1",
            notice_version=2,
            page=1,
            item_no="정정",
            quote="변경후: 소득 기준 140%",
            valid_from_version=2,
            document_kind=DocumentKind.CORRECTION,
            section="correction_after",
        ),
        Citation(
            notice_id="N1",
            document_id="N1-original",
            notice_version=2,
            page=12,
            end_page=13,
            item_no="Ⅳ-1",
            quote="휴직자는 휴직 전 소득 증빙",
            valid_from_version=1,
            document_kind=DocumentKind.ORIGINAL,
        ),
    ]


def _history_citations() -> list[Citation]:
    closed = Citation(
        notice_id="N1",
        document_id="N1-original",
        notice_version=1,  # v2 정정으로 닫힌 문구
        page=7,
        item_no="Ⅲ-2",
        quote="소득 기준 130%",
        valid_from_version=1,
        document_kind=DocumentKind.ORIGINAL,
    )
    return [closed, *_current_citations()]


def _competition_result() -> CompetitionResult:
    return CompetitionResult(
        regions=("세종", "대전"),
        expansion_reason="세종 비교 가능 공고가 2건뿐이라 대전으로 넓힘",
        included_notice_ids=("N1", "N2"),
        total_supply=100,
        total_applicants=380,
        aggregate_ratio=3.8,
        per_notice_ratios={"N1": 5.0, "N2": 3.0},
        exclusions=(Exclusion("N3", "집계 단위가 달라 제외"),),
        sample_size=2,
        per_notice_counts={"N1": NoticeCounts(40, 200), "N2": NoticeCounts(60, 180)},
        as_of=date(2026, 12, 1),
        notes=("유사 지역은 1곳뿐입니다.",),
    )


def _commute_result() -> CommuteResult:
    return CommuteResult(
        destination="정부세종청사",
        options=(
            CommuteOption("C-101", "B1", "상행", "S-12", "S-20", 3, 9, "route"),
            CommuteOption("C-205", "", "", "", "", 0, 0, "straight_line", distance_m=1850.0),
        ),
        childcare_facilities={"C-101": ("어린이집 A",)},
    )


@pytest.fixture
def fakes() -> dict[str, Any]:
    return {
        "evidence": FakeEvidenceTool(default=_current_citations()),
        "history": FakeEvidenceTool(default=_history_citations()),
        "competition": FakeCompetitionTool(_competition_result()),
        "commute": FakeCommuteTool(_commute_result()),
        "data_version": FakeDataVersionTool(date(2026, 12, 1)),
    }


def _toolset(fakes: dict[str, Any], **overrides: Any) -> ToolSet:
    values = {
        "evidence": fakes["evidence"],
        "evidence_history": fakes["history"],
        "competition": fakes["competition"],
        "commute": fakes["commute"],
        "data_version": fakes["data_version"],
        "data_source": "postgres",
        "childcare_available": True,
        **overrides,
    }
    return ToolSet(**values)


@pytest.fixture
def server(fakes: dict[str, Any]) -> MCPServer:
    """테스트마다 `async with Client(server) as client`로 연다.

    (비동기 제너레이터 fixture는 setup/teardown이 다른 태스크에서 돌아 anyio 취소 범위가 깨진다.)
    """
    return create_server(_toolset(fakes))


async def _call(session: Client, name: str, args: dict[str, Any]) -> dict[str, Any]:
    result = await session.call_tool(name, args)
    assert not result.is_error, result.content
    assert result.structured_content is not None
    return result.structured_content


@pytest.fixture
def released() -> Iterator[threading.Event]:
    """블록된 가짜 도구 스레드를 테스트 끝에 풀어 준다."""
    event = threading.Event()
    yield event
    event.set()


# ---------------------------------------------------------------------------
# 도구 목록·스키마
# ---------------------------------------------------------------------------


async def test_lists_four_read_only_tools_with_schemas(server: MCPServer) -> None:
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == TOOL_NAMES
        for tool in tools.values():
            assert tool.annotations is not None and tool.annotations.read_only_hint is True
            assert tool.output_schema is not None
            assert tool.output_schema["properties"]["status"]["enum"] == list(models.STATUS_VALUES)
            assert tool.description and "/" not in tool.name
            # 한국어와 영어 설명이 모두 있다
            assert any("가" <= ch <= "힣" for ch in tool.description)
            assert any("a" <= ch <= "z" for ch in tool.description)

        evidence = tools["search_notice_evidence"].input_schema["properties"]
        assert set(evidence) == {
            "question",
            "region",
            "supply_types",
            "notice_id",
            "as_of_version",
            "max_results",
        }
        assert evidence["supply_types"]["anyOf"][0]["maxItems"] == 10
        assert evidence["as_of_version"]["anyOf"][0]["minimum"] == 1
        citation_props = tools["search_notice_evidence"].output_schema["$defs"]["CitationOut"][
            "properties"
        ]
        for key in ("notice_id", "document_id", "notice_version", "page", "item_no", "quote"):
            assert key in citation_props
        assert {"document_kind", "section", "version_label"} <= set(citation_props)

        competition = tools["get_competition_stats"].input_schema["properties"]
        assert set(competition) == {
            "region",
            "supply_types",
            "period_from",
            "period_to",
            "whole_period",
        }
        assert competition["period_from"]["anyOf"][0]["format"] == "date"
        assert competition["whole_period"]["type"] == "boolean"
        assert competition["whole_period"]["default"] is False
        assert set(tools["get_commute_options"].input_schema["properties"]) == {
            "origin",
            "destination",
            "include_childcare",
        }
        assert tools["get_data_version"].input_schema.get("properties", {}) == {}


def test_status_values_match_card_status() -> None:
    assert set(models.STATUS_VALUES) == {s.value for s in CardStatus}


async def test_structured_content_matches_output_schema(server: MCPServer) -> None:
    async with Client(server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        calls = {
            "search_notice_evidence": {"question": "소득 기준", "region": "세종"},
            "get_competition_stats": {"region": "세종", "period_from": "2024-01-01"},
            "get_commute_options": {"origin": "세종", "destination": "정부세종청사"},
            "get_data_version": {},
        }
        for name, args in calls.items():
            content = await _call(client, name, args)
            jsonschema.validate(content, tools[name].output_schema)
        # needs_info 출력도 같은 스키마를 따른다
        content = await _call(client, "get_commute_options", {})
        jsonschema.validate(content, tools["get_commute_options"].output_schema)


async def test_legacy_jsonrpc_session_round_trip(fakes: dict[str, Any]) -> None:
    """initialize 핸드셰이크 + JSON-RPC 프레이밍(stdio와 같은 경로)으로도 동작한다."""
    async with Client(create_server(_toolset(fakes)), mode="legacy") as session:
        assert session.server_info is not None and session.server_info.name == "housing-rag"
        assert "자격 판정" in (session.instructions or "")
        content = await _call(session, "get_data_version", {})
    assert content["status"] == "ok" and content["data_as_of"] == "2026-12-01"


# ---------------------------------------------------------------------------
# search_notice_evidence
# ---------------------------------------------------------------------------


async def test_evidence_returns_citations(server: MCPServer, fakes: dict[str, Any]) -> None:
    async with Client(server) as client:
        content = await _call(
            client,
            "search_notice_evidence",
            {"question": "소득 기준", "region": "세종", "supply_types": ["신혼부부 특별공급"]},
        )
        assert content["status"] == "ok"
        assert content["data_source"] == "postgres"
        assert content["question_received"] is True
        assert SECRET_QUESTION not in str(content)
        assert "자격 판정이 아닙니다" in content["disclaimer"]
        first, second = content["citations"]
        assert first == {
            "notice_id": "N1",
            "document_id": "N1-correction-1",
            "notice_version": 2,
            "valid_from_version": 2,
            "document_kind": "correction",
            "page": 1,
            "end_page": None,
            "page_label": "1쪽",
            "item_no": "정정",
            "section": "correction_after",
            "quote": "변경후: 소득 기준 140%",
            "version_label": "정정공고 v2 문구, 공고 버전 v2 기준",
        }
        assert second["page_label"] == "12~13쪽"
        assert second["version_label"] == "원공고 문구, 공고 버전 v2 기준"
        assert fakes["evidence"].calls == 1 and fakes["history"].calls == 0


async def test_evidence_passes_conditions_and_limit(fakes: dict[str, Any]) -> None:
    seen: list[tuple[QueryConditions, int]] = []

    class Recording:
        def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
            seen.append((conditions, k))
            return _current_citations()

    async with Client(create_server(_toolset(fakes, evidence=Recording()))) as session:
        content = await _call(
            session,
            "search_notice_evidence",
            {
                "question": "q",
                "region": " 세종 ",
                "supply_types": ["신혼부부 특별공급", "신혼부부 특별공급"],
                "max_results": 1,
            },
        )
    conditions, k = seen[0]
    assert conditions.region == "세종"
    assert conditions.supply_types == ("신혼부부 특별공급",)
    assert k == 1
    assert len(content["citations"]) == 1


async def test_evidence_without_question_needs_info(
    server: MCPServer, fakes: dict[str, Any]
) -> None:
    async with Client(server) as client:
        for args in ({}, {"question": "   "}):
            content = await _call(client, "search_notice_evidence", args)
            assert content["status"] == "needs_info"
            assert content["error_type"] == "needs_info"
            assert content["message"]
            assert content["citations"] == []
        assert fakes["evidence"].calls == 0


async def test_evidence_as_of_version_filters_history(
    server: MCPServer, fakes: dict[str, Any]
) -> None:
    async with Client(server) as client:
        v1 = await _call(
            client,
            "search_notice_evidence",
            {"question": "소득", "notice_id": "N1", "as_of_version": 1},
        )
        assert v1["status"] == "ok" and v1["as_of_version"] == 1 and v1["notice_id"] == "N1"
        assert [(c["page"], c["quote"]) for c in v1["citations"]] == [
            (7, "소득 기준 130%"),
            (12, "휴직자는 휴직 전 소득 증빙"),
        ]
        assert all(c["version_label"].endswith("공고 버전 v1 기준") for c in v1["citations"])

        v2 = await _call(
            client,
            "search_notice_evidence",
            {"question": "소득", "notice_id": "N1", "as_of_version": 2},
        )
        assert [c["page"] for c in v2["citations"]] == [1, 12]
        assert fakes["history"].calls == 2 and fakes["evidence"].calls == 0

        # 게시 버전 조회가 없는 도구 묶음이면 넘는 버전은 그냥 결과 없음
        v9 = await _call(
            client,
            "search_notice_evidence",
            {"question": "소득", "notice_id": "N1", "as_of_version": 9},
        )
        assert v9["status"] == "empty" and "v9" in v9["message"]


async def test_evidence_as_of_version_requires_notice_id(
    server: MCPServer, fakes: dict[str, Any]
) -> None:
    """as_of_version은 공고별 번호라 공고 ID 없이 모든 공고에 같은 번호를 적용하지 않는다."""
    async with Client(server) as client:
        content = await _call(
            client, "search_notice_evidence", {"question": "소득", "as_of_version": 2}
        )
    assert content["status"] == "needs_info" and "notice_id" in content["message"]
    assert fakes["history"].calls == 0 and fakes["evidence"].calls == 0


async def test_evidence_as_of_version_above_published_needs_info(fakes: dict[str, Any]) -> None:
    published = {"N1": 2}
    toolset = _toolset(fakes, notice_version=published.get)
    async with Client(create_server(toolset)) as session:
        too_new = await _call(
            session,
            "search_notice_evidence",
            {"question": "소득", "notice_id": "N1", "as_of_version": 3},
        )
        unknown = await _call(
            session,
            "search_notice_evidence",
            {"question": "소득", "notice_id": "N404", "as_of_version": 1},
        )
        ok = await _call(
            session,
            "search_notice_evidence",
            {"question": "소득", "notice_id": "N1", "as_of_version": 2},
        )
    assert too_new["status"] == "needs_info"
    assert "v2까지" in too_new["message"] and too_new["published_version"] == 2
    assert unknown["status"] == "needs_info" and "N404" in unknown["message"]
    assert ok["status"] == "ok" and ok["published_version"] == 2
    assert fakes["history"].calls == 1


async def test_evidence_notice_filter_drops_other_notices_and_fetches_more(
    fakes: dict[str, Any],
) -> None:
    seen: list[int] = []
    other = Citation(
        notice_id="N2",
        document_id="N2-original",
        notice_version=1,
        page=3,
        item_no="Ⅰ-1",
        quote="다른 공고 문구",
        valid_from_version=1,
        document_kind=DocumentKind.ORIGINAL,
    )

    class Recording:
        def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
            seen.append(k)
            return [other, *_history_citations()]

    toolset = _toolset(fakes, evidence=Recording(), evidence_history=Recording())
    async with Client(create_server(toolset)) as session:
        current = await _call(
            session, "search_notice_evidence", {"question": "q", "notice_id": "N1"}
        )
        # 정정이 없는 공고(N2, 게시 v1)도 자기 버전으로는 인용된다
        n2 = await _call(
            session,
            "search_notice_evidence",
            {"question": "q", "notice_id": "N2", "as_of_version": 1, "max_results": 1},
        )
    assert {c["notice_id"] for c in current["citations"]} == {"N1"}
    assert [c["quote"] for c in n2["citations"]] == ["다른 공고 문구"]
    assert seen == [20, 20]  # 거르기 전에 넉넉히 받는다


async def test_evidence_unknown_supply_type_needs_info_before_search(
    server: MCPServer, fakes: dict[str, Any]
) -> None:
    """가짜(데모) 검색기도 모르는 공급 유형은 검색 전에 되묻는다 (postgres 검색기와 같은 규칙)."""
    async with Client(server) as client:
        content = await _call(
            client, "search_notice_evidence", {"question": "q", "supply_types": ["없는유형"]}
        )
        known = await _call(
            client, "search_notice_evidence", {"question": "q", "supply_types": ["신혼부부"]}
        )
    assert content["status"] == "needs_info" and "없는유형" in content["message"]
    assert known["status"] == "ok"
    assert fakes["evidence"].calls == 1


async def test_evidence_as_of_version_without_history_tool(fakes: dict[str, Any]) -> None:
    async with Client(create_server(_toolset(fakes, evidence_history=None))) as session:
        content = await _call(
            session,
            "search_notice_evidence",
            {"question": "소득", "notice_id": "N1", "as_of_version": 1},
        )
    # 현재 검색기의 결과 중 v1에서 유효했던 원공고 문구만 남는다
    assert [c["document_id"] for c in content["citations"]] == ["N1-original"]


async def test_evidence_tool_needs_info_is_passed_through(fakes: dict[str, Any]) -> None:
    asking = FakeEvidenceTool(error=ToolNeedsInfo("공급 유형 이름을 공고 원문대로 알려 주세요."))
    async with Client(create_server(_toolset(fakes, evidence=asking))) as session:
        content = await _call(
            session,
            "search_notice_evidence",
            {"question": "q", "supply_types": ["신혼부부 특별공급"]},
        )
    assert content["status"] == "needs_info"
    assert content["message"] == "공급 유형 이름을 공고 원문대로 알려 주세요."


async def test_evidence_empty(fakes: dict[str, Any]) -> None:
    async with Client(create_server(_toolset(fakes, evidence=FakeEvidenceTool()))) as session:
        content = await _call(session, "search_notice_evidence", {"question": "q"})
    assert content["status"] == "empty" and content["citations"] == []
    assert content["message"]


async def test_invalid_arguments_are_tool_errors(server: MCPServer) -> None:
    async with Client(server) as client:
        result = await client.call_tool(
            "search_notice_evidence", {"question": "q", "max_results": 50}
        )
        assert result.is_error
        result = await client.call_tool("search_notice_evidence", {"question": "x" * 1001})
        assert result.is_error
        result = await client.call_tool(
            "get_competition_stats", {"region": "세종", "period_from": "x"}
        )
        assert result.is_error


# ---------------------------------------------------------------------------
# get_competition_stats
# ---------------------------------------------------------------------------


async def test_competition_result_with_exclusions_and_notes(
    server: MCPServer, fakes: dict[str, Any]
) -> None:
    async with Client(server) as client:
        content = await _call(
            client,
            "get_competition_stats",
            {
                "region": "세종",
                "supply_types": ["신혼부부 특별공급"],
                "period_from": "2024-01-01",
                "period_to": "2025-12-31",
            },
        )
        assert content["status"] == "ok"
        assert content["requested_region"] == "세종"
        assert content["regions"] == ["세종", "대전"]
        assert content["expansion_reason"]
        assert content["notices"] == [
            {"notice_id": "N1", "supply_count": 40, "applicant_count": 200, "ratio": 5.0},
            {"notice_id": "N2", "supply_count": 60, "applicant_count": 180, "ratio": 3.0},
        ]
        assert content["total_supply"] == 100 and content["total_applicants"] == 380
        assert content["aggregate_ratio"] == 3.8
        assert content["exclusions"] == [{"notice_id": "N3", "reason": "집계 단위가 달라 제외"}]
        assert content["notes"] == ["유사 지역은 1곳뿐입니다."]
        assert content["as_of"] == "2026-12-01"
        assert content["period_from"] == "2024-01-01"
        assert "총접수 ÷ 총공급" in content["method"]
        assert fakes["competition"].calls == 1


async def test_competition_passes_conditions(fakes: dict[str, Any]) -> None:
    seen: list[QueryConditions] = []

    class Recording:
        def compare(self, conditions: QueryConditions) -> CompetitionResult:
            seen.append(conditions)
            return _competition_result()

    async with Client(create_server(_toolset(fakes, competition=Recording()))) as session:
        await _call(
            session,
            "get_competition_stats",
            {"region": "세종", "supply_types": ["신혼부부"], "period_to": "2025-06-30"},
        )
    assert seen == [
        QueryConditions(
            region="세종",
            supply_types=("신혼부부",),
            period_to=date(2025, 6, 30),
            wants_competition=True,
            wants_similar_regions=True,
        )
    ]


async def test_competition_whole_period_maps_to_whole_history(fakes: dict[str, Any]) -> None:
    """whole_period=true는 에이전트의 '전체 기간'과 같은 표시(WHOLE_HISTORY)로 넘긴다."""
    from housing_rag.analytics.competition import WHOLE_HISTORY

    seen: list[QueryConditions] = []

    class Recording:
        def compare(self, conditions: QueryConditions) -> CompetitionResult:
            seen.append(conditions)
            return _competition_result()

    async with Client(create_server(_toolset(fakes, competition=Recording()))) as session:
        content = await _call(
            session,
            "get_competition_stats",
            {"region": "세종", "whole_period": True, "period_to": "2024-12-31"},
        )
        plain = await _call(session, "get_competition_stats", {"region": "세종"})
    assert [(c.period_from, c.period_to) for c in seen] == [
        (WHOLE_HISTORY, date(2024, 12, 31)),
        (None, None),
    ]
    # 출력에는 date.min을 싣지 않고 요청 그대로 (whole_period 플래그) 보여 준다
    assert content["whole_period"] is True and content["period_from"] is None
    assert plain["whole_period"] is False


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"region": ""},
        {"region": "세종", "period_from": "2025-01-01", "period_to": "2024-01-01"},
        {"region": "세종", "period_from": "2024-01-01", "whole_period": True},
    ],
)
async def test_competition_missing_inputs_need_info(
    server: MCPServer, fakes: dict[str, Any], args: dict[str, Any]
) -> None:
    async with Client(server) as client:
        content = await _call(client, "get_competition_stats", args)
        assert content["status"] == "needs_info" and content["message"]
        assert content["aggregate_ratio"] is None
        assert fakes["competition"].calls == 0


async def test_competition_without_comparable_notices_is_empty(fakes: dict[str, Any]) -> None:
    empty = CompetitionResult(
        regions=("세종",),
        expansion_reason=None,
        included_notice_ids=(),
        total_supply=0,
        total_applicants=0,
        aggregate_ratio=None,
        per_notice_ratios={},
        exclusions=(Exclusion("N9", "접수 건수가 없는 행 1건 (경쟁률 계산 안 함)"),),
        sample_size=0,
    )
    competition = FakeCompetitionTool(empty)
    async with Client(create_server(_toolset(fakes, competition=competition))) as session:
        content = await _call(session, "get_competition_stats", {"region": "세종"})
    assert content["status"] == "empty"
    assert content["aggregate_ratio"] is None
    assert content["exclusions"][0]["notice_id"] == "N9"


async def test_competition_exception_maps_to_type_only(
    fakes: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    failing = FakeCompetitionTool(
        _competition_result(), error=RuntimeError(f"db failed for {SECRET_QUESTION}")
    )
    caplog.set_level(logging.DEBUG)
    async with Client(create_server(_toolset(fakes, competition=failing))) as session:
        content = await _call(session, "get_competition_stats", {"region": "세종"})
    assert content["status"] == "temporary_failure"
    assert content["error_type"] == "RuntimeError"
    assert SECRET_QUESTION not in str(content)
    assert SECRET_QUESTION not in caplog.text
    assert '"error_type": "RuntimeError"' in caplog.text


# ---------------------------------------------------------------------------
# get_commute_options
# ---------------------------------------------------------------------------


async def test_commute_options(server: MCPServer, fakes: dict[str, Any]) -> None:
    async with Client(server) as client:
        content = await _call(
            client,
            "get_commute_options",
            {"origin": "세종", "destination": "정부세종청사", "include_childcare": True},
        )
        assert content["status"] == "ok"
        assert content["origin"] == "세종" and content["destination"] == "정부세종청사"
        route, straight = content["options"]
        assert route["distance_label"] == "노선 경로" and route["board_seq"] == 3
        assert straight["distance_kind"] == "straight_line"
        assert straight["distance_label"] == "직선거리"
        assert straight["route_id"] is None and straight["distance_m"] == 1850.0
        assert "직선거리" in content["message"]
        assert content["childcare_facilities"] == {"C-101": ["어린이집 A"]}


async def test_commute_passes_conditions(fakes: dict[str, Any]) -> None:
    seen: list[QueryConditions] = []

    class Recording:
        def recommend(self, conditions: QueryConditions) -> CommuteResult:
            seen.append(conditions)
            return CommuteResult(destination="정부세종청사", options=())

    async with Client(create_server(_toolset(fakes, commute=Recording()))) as session:
        content = await _call(
            session,
            "get_commute_options",
            {"destination": "정부세종청사", "include_childcare": True},
        )
    assert content["status"] == "empty" and content["options"] == []
    assert seen == [
        QueryConditions(
            region=None,
            commute_destination="정부세종청사",
            wants_commute=True,
            wants_childcare=True,
        )
    ]


async def test_commute_childcare_without_source_is_noted(fakes: dict[str, Any]) -> None:
    toolset = _toolset(fakes, childcare_available=False)
    async with Client(create_server(toolset)) as session:
        asked = await _call(
            session,
            "get_commute_options",
            {"destination": "정부세종청사", "include_childcare": True},
        )
        not_asked = await _call(session, "get_commute_options", {"destination": "정부세종청사"})
    assert "돌봄 시설 자료가 연결되어 있지 않아" in asked["message"]
    assert "돌봄" not in (not_asked["message"] or "")


async def test_commute_without_destination_needs_info(
    server: MCPServer, fakes: dict[str, Any]
) -> None:
    async with Client(server) as client:
        content = await _call(client, "get_commute_options", {"origin": "세종"})
        assert content["status"] == "needs_info"
        assert "통근지" in content["message"]
        assert fakes["commute"].calls == 0


async def test_commute_timeout(fakes: dict[str, Any], released: threading.Event) -> None:
    slow = FakeCommuteTool(_commute_result(), block=released, max_block_s=5.0)
    server = create_server(_toolset(fakes, commute=slow), timeouts=ToolTimeouts(commute_s=0.05))
    async with Client(server) as session:
        content = await _call(session, "get_commute_options", {"destination": "정부세종청사"})
    assert content["status"] == "temporary_failure"
    assert content["error_type"] == "timeout"


async def test_commute_tool_timeout_error_maps_to_timeout(fakes: dict[str, Any]) -> None:
    from housing_rag.analytics.commute_cypher import CommuteUnavailable

    down = FakeCommuteTool(_commute_result(), error=CommuteUnavailable("neo4j down"))
    async with Client(create_server(_toolset(fakes, commute=down))) as session:
        content = await _call(session, "get_commute_options", {"destination": "정부세종청사"})
    assert content["status"] == "temporary_failure" and content["error_type"] == "timeout"


async def test_commute_without_stop_order_is_empty(fakes: dict[str, Any]) -> None:
    from housing_rag.analytics.commute import StopOrderUnavailable

    missing = FakeCommuteTool(_commute_result(), error=StopOrderUnavailable("no STOPS_AT"))
    async with Client(create_server(_toolset(fakes, commute=missing))) as session:
        content = await _call(session, "get_commute_options", {"destination": "정부세종청사"})
    assert content["status"] == "empty"
    assert content["error_type"] == "stop_order_unavailable"
    assert "정류장 순서" in content["message"]


async def test_commute_not_configured(fakes: dict[str, Any]) -> None:
    toolset = _toolset(fakes, commute=NotConfiguredCommute())
    async with Client(create_server(toolset)) as session:
        content = await _call(session, "get_commute_options", {"destination": "정부세종청사"})
    assert content["status"] == "temporary_failure"
    assert content["error_type"] == "not_configured"


# ---------------------------------------------------------------------------
# get_data_version
# ---------------------------------------------------------------------------


async def test_data_version_none_is_empty(fakes: dict[str, Any]) -> None:
    toolset = _toolset(fakes, data_version=FakeDataVersionTool(None))
    async with Client(create_server(toolset)) as session:
        content = await _call(session, "get_data_version", {})
    assert content["status"] == "empty" and content["data_as_of"] is None


async def test_data_version_failure(fakes: dict[str, Any]) -> None:
    toolset = _toolset(fakes, data_version=FakeDataVersionTool(None, error=OSError("x")))
    async with Client(create_server(toolset)) as session:
        content = await _call(session, "get_data_version", {})
    assert content["status"] == "temporary_failure" and content["error_type"] == "OSError"


# ---------------------------------------------------------------------------
# 로그
# ---------------------------------------------------------------------------


async def test_logs_never_contain_question_or_conditions(
    server: MCPServer, caplog: pytest.LogCaptureFixture
) -> None:
    async with Client(server) as client:
        caplog.set_level(logging.DEBUG)
        await _call(
            client,
            "search_notice_evidence",
            {"question": SECRET_QUESTION, "region": "세종시청앞", "supply_types": ["신혼부부"]},
        )
        await client.call_tool("search_notice_evidence", {"question": SECRET_QUESTION * 30})
        assert SECRET_QUESTION not in caplog.text
        assert "세종시청앞" not in caplog.text
        assert '"tool": "search_notice_evidence"' in caplog.text


# ---------------------------------------------------------------------------
# 도구 묶음 팩토리
# ---------------------------------------------------------------------------


def test_backend_resolution() -> None:
    assert resolve_backend("auto", {}) == "demo"
    assert resolve_backend("auto", {"DATABASE_URL": " "}) == "demo"
    assert resolve_backend("auto", {"DATABASE_URL": "postgresql://x"}) == "postgres"
    assert resolve_backend("auto", {"NEON_DATABASE_URL": "postgresql://n"}) == "postgres"
    assert resolve_backend("demo", {"DATABASE_URL": "postgresql://x"}) == "demo"
    with pytest.raises(ValueError):
        build_toolset({}, "postgres")


def test_postgres_toolset_is_lazy() -> None:
    """DB·Neo4j·임베딩 키가 없어도 만들어진다 (연결은 첫 호출 때)."""
    toolset = build_toolset({"DATABASE_URL": "postgresql://u:p@127.0.0.1:1/none"})
    assert toolset.data_source == "postgres"
    assert isinstance(toolset.commute, NotConfiguredCommute)
    assert toolset.evidence_history is not None
    toolset.close()

    with_neo4j = build_toolset(
        {"DATABASE_URL": "postgresql://u:p@127.0.0.1:1/none", "NEO4J_URI": "bolt://127.0.0.1:1"}
    )
    assert not isinstance(with_neo4j.commute, NotConfiguredCommute)
    with_neo4j.close()


async def test_postgres_unreachable_maps_to_temporary_failure() -> None:
    toolset = build_toolset({"DATABASE_URL": "postgresql://u:p@127.0.0.1:1/none"})
    async with Client(create_server(toolset)) as session:
        content = await _call(session, "get_data_version", {})
        commute = await _call(session, "get_commute_options", {"destination": "정부세종청사"})
    assert content["status"] == "temporary_failure"
    assert content["error_type"] and "u:p" not in str(content)
    assert commute["error_type"] == "not_configured"


async def test_demo_toolset_end_to_end() -> None:
    fixed = date(2026, 12, 5)
    async with Client(create_server(demo_toolset(today=lambda: fixed))) as session:
        evidence = await _call(session, "search_notice_evidence", {"question": "신혼부부 소득"})
        competition = await _call(
            session,
            "get_competition_stats",
            {"region": "세종", "supply_types": ["신혼부부 특별공급"]},
        )
        commute = await _call(
            session, "get_commute_options", {"origin": "세종", "destination": "정부세종청사"}
        )
        version = await _call(session, "get_data_version", {})
        unknown = await _call(
            session, "get_competition_stats", {"region": "세종", "supply_types": ["없는유형"]}
        )
    for content in (evidence, competition, commute, version):
        assert content["data_source"] == "demo"
        assert "데모" in content["message"]
    assert evidence["status"] == "ok" and evidence["citations"]
    assert competition["status"] == "ok"
    assert competition["regions"][0] == "세종" and competition["expansion_reason"]
    assert {e["notice_id"] for e in competition["exclusions"]} == {"DEMO-C-SJ-03", "DEMO-C-SJ-04"}
    assert competition["as_of"] == "2026-12-05"
    assert {o["complex_id"] for o in commute["options"]} == {"DEMO-C-101", "DEMO-C-102"}
    assert version["data_as_of"] == "2026-12-01"
    # 되묻는 문장에는 데모 안내를 붙이지 않는다
    assert unknown["status"] == "needs_info" and "데모" not in unknown["message"]


async def test_demo_commute_resolves_aliases_and_asks_for_unknown_destination() -> None:
    """데모도 에이전트·적재와 같은 통근지 사전(DEFAULT_GAZETTEER)을 쓴다."""
    async with Client(create_server(demo_toolset())) as session:
        results = {
            name: await _call(session, "get_commute_options", {"destination": name})
            for name in ("정부세종청사", "세종청사", "정부세종청사 근처")
        }
        unknown = await _call(session, "get_commute_options", {"destination": "없는곳"})
    expected = {o["complex_id"] for o in results["정부세종청사"]["options"]}
    assert len(expected) == 3
    for content in results.values():
        assert content["status"] == "ok" and content["destination"] == "정부세종청사"
        assert {o["complex_id"] for o in content["options"]} == expected
    assert unknown["status"] == "needs_info" and unknown["error_type"] == "needs_info"
    assert "정부세종청사" in unknown["message"] and "대전역" in unknown["message"]
    assert "데모" not in unknown["message"]


async def test_demo_note_distinguishes_forced_backend() -> None:
    async with Client(create_server(build_toolset({}, "demo"))) as session:
        forced = await _call(session, "get_data_version", {})
    async with Client(create_server(build_toolset({}, "auto"))) as session:
        unset = await _call(session, "get_data_version", {})
    assert "--backend demo" in forced["message"] and "미설정" not in forced["message"]
    assert "미설정" in unset["message"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def test_resolve_env_file_falls_back_to_repo_root_and_warns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cwd = tmp_path / "cwd"
    root = tmp_path / "repo"
    cwd.mkdir()
    root.mkdir()
    assert resolve_env_file(None, cwd=cwd, repo_root=root) is None
    assert ".env를 찾지 못했습니다" in capsys.readouterr().err

    (root / "pyproject.toml").write_text("", encoding="utf-8")
    (root / ".env").write_text("X=1", encoding="utf-8")
    assert resolve_env_file(None, cwd=cwd, repo_root=root) == (root / ".env").resolve()
    (cwd / ".env").write_text("X=2", encoding="utf-8")
    assert resolve_env_file(None, cwd=cwd, repo_root=root) == (cwd / ".env").resolve()
    assert capsys.readouterr().err == ""

    missing = tmp_path / "missing.env"
    assert resolve_env_file(str(missing), cwd=cwd, repo_root=root) == missing
    assert "--env-file을 찾지 못했습니다" in capsys.readouterr().err


def test_loopback_detection() -> None:
    for host in ("127.0.0.1", "localhost", "::1", "[::1]", "127.0.0.2"):
        assert is_loopback(host)
    for host in ("0.0.0.0", "192.168.0.10", "example.com", "::"):
        assert not is_loopback(host)


def test_non_loopback_host_requires_allow_remote(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["--transport", "streamable-http", "--host", "0.0.0.0", "--backend", "demo"])
    assert exc.value.code == 2
    assert "--allow-remote" in capsys.readouterr().err
