"""MCP 서버: 청약 공고 RAG 에이전트의 도구를 MCP 클라이언트(Claude Desktop, Claude Code 등)에 연다.

    housing-rag-mcp                            # stdio (기본), .env의 DATABASE_URL로 백엔드 결정
    housing-rag-mcp --backend demo             # DB 없이 데모 데이터
    housing-rag-mcp --transport streamable-http --port 8765   # http://127.0.0.1:8765/mcp

.env는 --env-file로 준다. 주지 않으면 현재 디렉터리의 .env, 없으면 이 저장소 루트의 .env를 찾고,
둘 다 없으면 stderr에 경고한 뒤 환경 변수만 쓴다. 루프백이 아닌 --host는 인증이 없어 도구가
네트워크에 그대로 열리므로 --allow-remote를 함께 줘야 한다.

도구 (모두 읽기 전용, 결과는 structured output)
- search_notice_evidence: 공고 원문 인용 (공고·문서 ID, 공고 버전, 쪽, 항목 번호, 문구, 문서 종류)
- get_competition_stats : 경쟁률 비교 (공고별 모집·접수, 종합 경쟁률, 제외 공고와 이유, 참고,
                          공급 계열별 범위 groups. 일반공급과 특별공급은 합치지 않는다).
                          기간이 없으면 최근 3년(COMPETITION_LOOKBACK_YEARS),
                          whole_period=true면 제한 없음. 범위마다 비교 기간(period_label),
                          결과에 조회 기간(window_label)을 준다
- get_commute_options   : 통근지까지 직행 노선이 있는 단지 후보
- get_data_version      : 마지막으로 게시된 데이터 기준일

에이전트 그래프(agent.graph.call_tool)와 같은 오류 규칙
- 도구가 ToolNeedsInfo를 올리거나 필수 입력이 없으면 status='needs_info' + 되물을 문장.
- 시간 초과는 'timeout', 그 밖의 예외는 예외 이름만 error_type으로 (메시지는 내보내지 않는다).
- 로그에는 도구 이름·소요 시간·상태·오류 유형만 남긴다. 질문 원문·조건·비밀값은 남기지 않는다.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Annotated, Any

import anyio
import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field, StringConstraints

from housing_rag.analytics.commute import StopOrderUnavailable
from housing_rag.analytics.competition import WHOLE_HISTORY
from housing_rag.domain import QueryConditions, ToolNeedsInfo
from housing_rag.mcp.models import (
    NEEDS_INFO,
    NOT_CONFIGURED,
    TIMEOUT,
    CommuteOutput,
    CompetitionOutput,
    DataVersionOutput,
    EvidenceOutput,
    ToolStatus,
    citation_out,
    commute_fields,
    competition_fields,
    has_comparable_notices,
    valid_at_version,
)
from housing_rag.mcp.toolset import Backend, ToolNotConfigured, ToolSet, build_toolset
from housing_rag.supply_types import (
    SupplyTypeMapper,
    UnknownSupplyTypeError,
    match_evidence_labels,
)

logger = logging.getLogger("housing_rag.mcp")

SERVER_NAME = "housing-rag"

INSTRUCTIONS = """\
청약 모집·정정공고 RAG 도구입니다. / Tools for Korean housing-subscription (청약) notices.

규칙 / Rules
1. 자격 판정을 하지 마세요. 확인할 항목과 원문 근거만 안내합니다.
   Never decide eligibility; point to what to check and cite the notice text.
2. 공고 내용은 search_notice_evidence의 인용으로만 말하고, 인용마다 공고 ID·version_label·
   page_label·item_no를 적으세요. 인용에 없는 내용은 지어내지 마세요.
   State notice facts only from citations, with notice id, version label, page and item number.
3. status가 needs_info면 message의 질문을 사용자에게 그대로 물어보세요.
   If status is needs_info, ask the user the question in message.
4. 경쟁률은 exclusions(비교 제외 공고와 이유)와 notes를 함께 보여 주고, 경쟁률을 말할 때마다
   그 범위의 비교 기간(period_label)을 밝히세요. 기간을 주지 않으면 최근 3년만 비교합니다.
   Show competition exclusions and notes together with ratios, and state each scope's
   period_label whenever you cite a ratio. Without a period only the last 3 years are compared.
5. 답변에 get_data_version의 data_as_of(데이터 기준일)를 적으세요.
6. data_source가 demo이면 실제 공고가 아니라 데모 데이터임을 밝히세요.
   If data_source is demo, say the data is a demo, not real notices.
"""

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
QuestionText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]
OptionalText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=50)]
NoticeIdText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]

_READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)

MSG_TIMEOUT = (
    "일시적으로 조회하지 못했습니다(시간 초과). 잠시 후 다시 시도하세요. / "
    "Temporary failure (timeout); try again later."
)
MSG_FAILURE = "일시적으로 조회하지 못했습니다. 잠시 후 다시 시도하세요. / Temporary failure."
MSG_NO_STOP_ORDER = (
    "노선별 정류장 순서 자료가 없어 직행 여부를 확인할 수 없습니다. / "
    "No stop-order data; direct routes cannot be verified."
)
STOP_ORDER_UNAVAILABLE = "stop_order_unavailable"
MSG_NOT_CONFIGURED = (
    "이 도구의 데이터 소스가 이 서버에 연결되어 있지 않습니다. / "
    "This tool's data source is not configured on this server."
)
MSG_NO_CHILDCARE = (
    "이 서버에는 돌봄 시설 자료가 연결되어 있지 않아 돌봄 시설은 조회하지 않았습니다. / "
    "Childcare data is not connected on this server; childcare was not looked up."
)
MSG_NEEDS_NOTICE_ID = (
    "as_of_version은 공고별 버전입니다. 어느 공고의 버전인지 공고 ID(notice_id)를 함께 알려 "
    "주세요. 공고 ID는 버전 없이 검색한 인용의 notice_id에 있습니다. / as_of_version is per "
    "notice; please also give notice_id."
)
# 공고 ID나 버전으로 거를 때는 검색 결과를 넉넉히 받는다 (거른 뒤 max_results개를 채우게).
FILTERED_FETCH_MIN = 20
FILTERED_FETCH_FACTOR = 4

_SUPPLY_TYPES = SupplyTypeMapper()


@dataclass(frozen=True)
class ToolTimeouts:
    """도구별 제한 시간(초). 넘으면 temporary_failure(timeout)."""

    evidence_s: float = 10.0  # 임베딩 API + 하이브리드 검색
    competition_s: float = 5.0
    commute_s: float = 4.0
    data_version_s: float = 3.0


@dataclass(frozen=True)
class _Failure:
    status: ToolStatus
    error_type: str
    message: str


def _log(tool: str, started: float, status: str, error_type: str | None = None) -> None:
    """화이트리스트 필드만 남긴다 (질문·조건·예외 메시지 없음)."""
    payload = {
        "event": "mcp_tool_call",
        "tool": tool,
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
        "status": status,
        "error_type": error_type,
    }
    logger.info(json.dumps(payload, ensure_ascii=False))


async def _invoke(fn: Callable[..., Any], *args: Any, timeout_s: float) -> Any | _Failure:
    """동기 도구를 워커 스레드에서 제한 시간 안에 실행한다. 실패는 _Failure로 돌려준다."""
    try:
        with anyio.fail_after(timeout_s):
            return await anyio.to_thread.run_sync(lambda: fn(*args), abandon_on_cancel=True)
    except TimeoutError:  # anyio 시간 초과, CommuteTimeout 등 도구 자체의 시간 초과
        return _Failure("temporary_failure", TIMEOUT, MSG_TIMEOUT)
    except ToolNeedsInfo as exc:
        return _Failure("needs_info", NEEDS_INFO, exc.user_message)
    except ToolNotConfigured:
        return _Failure("temporary_failure", NOT_CONFIGURED, MSG_NOT_CONFIGURED)
    except StopOrderUnavailable:  # 데이터가 없을 뿐 일시적 장애가 아니다
        return _Failure("empty", STOP_ORDER_UNAVAILABLE, MSG_NO_STOP_ORDER)
    except Exception as exc:  # noqa: BLE001 - 유형만 남긴다 (메시지에 조건이 섞일 수 있음)
        return _Failure("temporary_failure", type(exc).__name__, MSG_FAILURE)


def _with_demo_note(message: str | None, demo_note: str | None, status: str = "ok") -> str | None:
    """데모 데이터면 안내를 붙인다. 되묻기(needs_info)는 사용자에게 그대로 물을 문장이라 뺀다."""
    if demo_note is None or status == "needs_info":
        return message
    return demo_note if message is None else f"{message} {demo_note}"


def _join(*messages: str | None) -> str | None:
    parts = [m for m in messages if m]
    return " ".join(parts) if parts else None


def _unknown_supply_types(types: Sequence[str]) -> str | None:
    """근거 검색과 같은 규칙(supply_types.match_evidence_labels)으로 미리 확인한다.

    백엔드(데모의 가짜 검색기 포함)와 상관없이 모르는 공급 유형은 needs_info로 되묻는다.
    """
    if not types:
        return None
    try:
        match_evidence_labels(types, _SUPPLY_TYPES)
    except UnknownSupplyTypeError as exc:
        return exc.user_message
    return None


def _clean_list(values: Sequence[str] | None) -> list[str]:
    seen: list[str] = []
    for value in values or ():
        if value and value not in seen:
            seen.append(value)
    return seen


def create_server(
    toolset: ToolSet,
    *,
    timeouts: ToolTimeouts | None = None,
    log_level: str = "INFO",
) -> MCPServer:
    """도구 묶음 위에 MCP 서버를 만든다. 테스트는 가짜 도구 묶음을 넣는다."""
    limits = timeouts or ToolTimeouts()
    source = toolset.data_source
    demo_note = toolset.demo_note if source == "demo" else None
    server = MCPServer(
        SERVER_NAME,
        title="청약 공고 RAG (housing-notice-rag)",
        description="청약 모집·정정공고를 공고 버전 단위로 인용하는 도구. 자격 판정은 하지 않음.",
        instructions=INSTRUCTIONS,
        version="0.1.0",
        log_level=log_level,  # type: ignore[arg-type]
    )

    @server.tool(
        name="search_notice_evidence",
        title="공고 원문 근거 검색 / Search notice evidence",
        annotations=_READ_ONLY,
        structured_output=True,
    )
    async def search_notice_evidence(
        question: Annotated[
            QuestionText | None,
            Field(
                description="확인하려는 내용 (예: '신혼부부 특별공급 소득 기준과 휴직자 증빙'). "
                "What to look up in the notices."
            ),
        ] = None,
        region: Annotated[
            OptionalText | None,
            Field(description="공고 지역, 앞부분 일치 (예: '세종'). Region prefix filter."),
        ] = None,
        supply_types: Annotated[
            list[ShortText] | None,
            Field(
                max_length=10,
                description="공급 유형 원문명 (예: ['신혼부부 특별공급']). 모르는 이름이면 "
                "needs_info. Supply types as written in notices.",
            ),
        ] = None,
        notice_id: Annotated[
            NoticeIdText | None,
            Field(
                description="이 공고의 인용만 (버전 없이 검색한 인용의 notice_id). as_of_version을 "
                "쓰려면 필수. Restrict to one notice; required with as_of_version.",
            ),
        ] = None,
        as_of_version: Annotated[
            int | None,
            Field(
                ge=1,
                le=100,
                description="notice_id 공고의 버전 (1=원공고, 2=첫 정정공고 반영). 비우면 "
                "현재 게시 버전. 게시 버전보다 크면 needs_info. "
                "Version of notice_id to cite (1 = original).",
            ),
        ] = None,
        max_results: Annotated[int, Field(ge=1, le=10, description="최대 인용 수")] = 5,
    ) -> EvidenceOutput:
        """공고 원문에서 근거 문구를 찾아 인용(공고 ID·문서 ID·공고 버전·쪽·항목 번호·문구)으로
        돌려줍니다. 정정공고가 반영된 공고는 현재 게시 버전에서 유효한 문구만 나옵니다. 공고 버전은
        공고마다 따로 매겨지므로, 예전 버전(as_of_version)의 문구는 notice_id로 공고 하나를 정해서
        봅니다. 자격을 판정하지 않습니다.

        Search the published notice text and return citations (notice id, document id, notice
        version, page, item number, quote, original/correction document). Citations are valid
        for the current published version; to see an earlier version, give notice_id together
        with as_of_version (versions are numbered per notice). Does not judge eligibility.
        """
        started = time.perf_counter()
        types = _clean_list(supply_types)
        notice = notice_id or None
        base: dict[str, Any] = {
            "data_source": source,
            "question_received": bool(question),
            "region": region or None,
            "supply_types": types,
            "notice_id": notice,
            "as_of_version": as_of_version,
        }

        def needs_info(message: str) -> EvidenceOutput:
            _log("search_notice_evidence", started, "needs_info", NEEDS_INFO)
            return EvidenceOutput(
                status="needs_info", error_type=NEEDS_INFO, message=message, **base
            )

        if not question:
            return needs_info(
                "무엇을 확인하려는지 질문을 알려 주세요. / What would you like to check?"
            )
        if as_of_version is not None and notice is None:
            return needs_info(MSG_NEEDS_NOTICE_ID)
        unknown_types = _unknown_supply_types(types)
        if unknown_types:
            return needs_info(unknown_types)

        if notice is not None and toolset.notice_version is not None:
            published = await _invoke(
                toolset.notice_version, notice, timeout_s=limits.data_version_s
            )
            if isinstance(published, _Failure):
                _log("search_notice_evidence", started, published.status, published.error_type)
                return EvidenceOutput(
                    status=published.status,
                    error_type=published.error_type,
                    message=_with_demo_note(published.message, demo_note, published.status),
                    **base,
                )
            if published is None:
                return needs_info(
                    f"공고 ID '{notice}'의 게시본을 찾지 못했습니다. 버전 없이 검색한 인용의 "
                    "notice_id를 확인해 주세요. / Unknown notice_id."
                )
            base["published_version"] = published
            if as_of_version is not None and as_of_version > published:
                return needs_info(
                    f"공고 {notice}의 게시 버전은 v{published}까지입니다. 1~{published} 중에서 "
                    f"버전을 알려 주세요. / Latest published version is v{published}."
                )

        conditions = QueryConditions(region=region or None, supply_types=tuple(types))
        tool = toolset.evidence
        fetch = max_results
        if as_of_version is not None:
            # 닫힌 버전의 문구까지 찾는다. 다른 버전이 섞여 나오므로 넉넉히 받아 거른다.
            tool = toolset.evidence_history or toolset.evidence
        if notice is not None:
            fetch = max(max_results * FILTERED_FETCH_FACTOR, FILTERED_FETCH_MIN)
        outcome = await _invoke(
            tool.search, question, conditions, fetch, timeout_s=limits.evidence_s
        )
        if not isinstance(outcome, _Failure) and notice is not None:
            outcome = [c for c in outcome if c.notice_id == notice]
            if as_of_version is not None:
                outcome = [c for c in outcome if valid_at_version(c, as_of_version)]

        if isinstance(outcome, _Failure):
            _log("search_notice_evidence", started, outcome.status, outcome.error_type)
            return EvidenceOutput(
                status=outcome.status,
                error_type=outcome.error_type,
                message=_with_demo_note(outcome.message, demo_note, outcome.status),
                **base,
            )
        citations = [citation_out(c, as_of_version) for c in outcome[:max_results]]
        status: ToolStatus = "ok" if citations else "empty"
        message = None
        if not citations:
            message = (
                "조건에 맞는 공고 근거를 찾지 못했습니다. 지역·공급 유형을 넓혀 보세요. / "
                "No matching evidence."
                if as_of_version is None
                else f"공고 {notice}의 버전 v{as_of_version}에서 유효했던 근거를 찾지 못했습니다. "
                f"/ No evidence valid at version {as_of_version}."
            )
        _log("search_notice_evidence", started, status)
        return EvidenceOutput(
            status=status,
            message=_with_demo_note(message, demo_note),
            citations=citations,
            **base,
        )

    @server.tool(
        name="get_competition_stats",
        title="청약 경쟁률 비교 / Competition statistics",
        annotations=_READ_ONLY,
        structured_output=True,
    )
    async def get_competition_stats(
        region: Annotated[
            OptionalText | None,
            Field(description="비교할 지역 (예: '세종'). Region to compare."),
        ] = None,
        supply_types: Annotated[
            list[ShortText] | None,
            Field(
                max_length=10,
                description="공급 유형 (예: ['신혼부부 특별공급']). 비우면 기본 대상 유형 전체. "
                "Supply types; empty = default target types.",
            ),
        ] = None,
        period_from: Annotated[
            date | None, Field(description="공고일 시작 (YYYY-MM-DD, 포함). Period start.")
        ] = None,
        period_to: Annotated[
            date | None, Field(description="공고일 끝 (YYYY-MM-DD, 포함). Period end.")
        ] = None,
        whole_period: Annotated[
            bool,
            Field(
                description="참이면 시작일 제한 없이 모든 공고를 비교합니다(period_from과 함께 "
                "줄 수 없음, period_to는 함께 줄 수 있음). 거짓이고 기간을 주지 않으면 최근 "
                "3년(기본값, 서버 설정 COMPETITION_LOOKBACK_YEARS). / True = no start limit "
                "(cannot be combined with period_from); default compares the last 3 years.",
            ),
        ] = False,
    ) -> CompetitionOutput:
        """지역·공급 유형·기간으로 과거 공고의 청약 경쟁률을 비교합니다. 공고별 모집·접수 건수와
        종합 경쟁률(총접수 ÷ 총공급)을 주고, 집계 단위가 다르거나 접수 건수가 없는 공고는 계산하지
        않고 exclusions에 이유를 남깁니다. 일반공급과 특별공급은 한 분모로 합치지 않고
        groups에 범위(일반공급 1순위, 특별공급 합계, 유형별)마다 따로 계산합니다. 최상위 값은
        basis가 가리키는 대표 범위 값입니다. 두 계열을 더한 경쟁률을 만들어 답하지 마세요.
        당첨 가능성이나 자격을 판정하지 않습니다.

        기간: period_from·period_to를 주지 않으면 최근 3년 공고만 비교합니다(기본값, 서버 설정
        COMPETITION_LOOKBACK_YEARS, 0이면 제한 없음). 기간을 주면 그 기간만, whole_period=true면
        시작 제한 없이 비교합니다. 실제로 건 조회 기간은 window_label에, 범위마다 실제 비교한
        공고의 기간은 period_label에 있습니다. 경쟁률을 말할 때 period_label을 함께 밝히고,
        notes에 제도 변화 안내가 있으면 함께 전하세요. 표본이 모자라도 기간은 넓히지 않습니다.
        유사 지역: 비교 가능 공고가 적으면(기본 3건 미만) 지역 지표(인구·세대, 순이동 12개월
        합)가 가까운 지역으로 넓히고 expansion_reason에 이유를 적습니다. 지표는 기준일보다 45일
        넘게 앞선 값만 쓰고(PUBLICATION_LAG_DAYS), 거리 1.5 이내 지역만 씁니다
        (SIMILAR_REGION_MAX_DISTANCE, 둘 다 서버 기본값). 가까운 지역이 없으면 넓히지 않고
        notes에 가장 가까운 후보와 거리를 적습니다.

        Compare past subscription competition ratios by region, supply type and notice period.
        Returns per-notice supply/applicant counts, the aggregate ratio, excluded notices with
        reasons, similar-region expansion and notes. General and special supply are computed
        separately in groups (top-level values = the scope named in basis); never add them into
        one ratio. Without period_from/period_to only the last 3 years are compared (server
        default); whole_period=true removes the start limit. Each scope's compared period is in
        period_label: state it whenever you cite a ratio. Similar regions are used only within
        indicator distance 1.5 (indicators published 45 days before the as-of date; net migration
        is a 12-month sum). Not a prediction or eligibility decision.
        """
        started = time.perf_counter()
        types = _clean_list(supply_types)
        base: dict[str, Any] = {
            "data_source": source,
            "requested_region": region or None,
            "supply_types": types,
            "period_from": period_from,
            "period_to": period_to,
            "whole_period": whole_period,
        }
        needs: str | None = None
        if not region:
            needs = "경쟁률을 비교할 지역을 알려 주세요 (예: 세종). / Which region?"
        elif whole_period and period_from is not None:
            needs = (
                "whole_period와 period_from을 함께 줄 수 없습니다. 기간 제한 없이 볼지, "
                "시작일부터 볼지 하나만 알려 주세요. / Give either whole_period or period_from."
            )
        elif period_from and period_to and period_from > period_to:
            needs = "기간의 시작일이 끝일보다 늦습니다. 기간을 다시 알려 주세요. / Invalid period."
        if needs:
            _log("get_competition_stats", started, "needs_info", NEEDS_INFO)
            return CompetitionOutput(
                status="needs_info", error_type=NEEDS_INFO, message=needs, **base
            )

        conditions = QueryConditions(
            region=region,
            supply_types=tuple(types),
            # '전체 기간'은 에이전트 조건 추출과 같은 표시(WHOLE_HISTORY)로 넘긴다
            period_from=WHOLE_HISTORY if whole_period else period_from,
            period_to=period_to,
            wants_competition=True,
            wants_similar_regions=True,
        )
        outcome = await _invoke(
            toolset.competition.compare, conditions, timeout_s=limits.competition_s
        )
        if isinstance(outcome, _Failure):
            _log("get_competition_stats", started, outcome.status, outcome.error_type)
            return CompetitionOutput(
                status=outcome.status,
                error_type=outcome.error_type,
                message=_with_demo_note(outcome.message, demo_note, outcome.status),
                **base,
            )
        status: ToolStatus = "ok" if has_comparable_notices(outcome) else "empty"
        message = None
        if status == "empty":
            message = (
                "비교 가능한 공고가 없습니다. 제외된 공고와 이유를 확인하세요. / "
                "No comparable notices."
            )
        _log("get_competition_stats", started, status)
        return CompetitionOutput(
            status=status,
            message=_with_demo_note(message, demo_note),
            **base,
            **competition_fields(outcome),
        )

    @server.tool(
        name="get_commute_options",
        title="통근 직행 노선 단지 / Commute options",
        annotations=_READ_ONLY,
        structured_output=True,
    )
    async def get_commute_options(
        origin: Annotated[
            OptionalText | None,
            Field(
                description="단지를 찾을 지역 (예: '세종'). 비우면 전체. "
                "Region where candidate housing complexes are searched.",
            ),
        ] = None,
        destination: Annotated[
            OptionalText | None,
            Field(description="통근지 (예: '정부세종청사'). Commute destination."),
        ] = None,
        include_childcare: Annotated[
            bool,
            Field(
                description="단지 주변 돌봄 시설도 함께 조회 (돌봄 시설 자료가 연결된 서버에서만; "
                "없으면 message에 안내). Include childcare when the server has that data.",
            ),
        ] = False,
    ) -> CommuteOutput:
        """통근지까지 갈아타지 않는 버스 노선(정류장 순서로 확인)이 있는 단지 후보를 찾습니다.
        통근지 이름은 아는 통근지 사전으로 표준 이름으로 바꿉니다(예: '세종청사' → 정부세종청사).
        통근지가 없거나 사전에 없는 곳이면 needs_info로 되묻고 아는 통근지를 알려 줍니다. 노선별
        정류장 순서 자료가 없으면 status='empty', error_type='stop_order_unavailable'입니다.

        Find housing complexes with a direct bus route (verified by stop order) to the commute
        destination. Destination names are normalized with a known-places list; a missing or
        unknown destination returns needs_info listing the known destinations. Without stop
        order data the result is empty with error_type 'stop_order_unavailable'.
        """
        started = time.perf_counter()
        base: dict[str, Any] = {
            "data_source": source,
            "origin": origin or None,
            "destination": destination or None,
        }
        if not destination:
            _log("get_commute_options", started, "needs_info", NEEDS_INFO)
            return CommuteOutput(
                status="needs_info",
                error_type=NEEDS_INFO,
                message="통근 경로를 찾으려면 직장 등 통근지를 알려 주세요. / "
                "Please tell me the commute destination.",
                **base,
            )
        conditions = QueryConditions(
            region=origin or None,
            commute_destination=destination,
            wants_commute=True,
            wants_childcare=include_childcare,
        )
        outcome = await _invoke(toolset.commute.recommend, conditions, timeout_s=limits.commute_s)
        if isinstance(outcome, _Failure):
            _log("get_commute_options", started, outcome.status, outcome.error_type)
            return CommuteOutput(
                status=outcome.status,
                error_type=outcome.error_type,
                message=_with_demo_note(outcome.message, demo_note, outcome.status),
                **base,
            )
        fields = commute_fields(outcome)
        status: ToolStatus = "ok" if fields["options"] else "empty"
        message = None
        if status == "empty":
            message = "통근지까지 직행 노선이 있는 단지를 찾지 못했습니다. / No direct options."
        if any(o.distance_kind == "straight_line" for o in fields["options"]):  # type: ignore[attr-defined]
            message = (
                "정류장 순서 자료가 없어 직선거리 후보입니다. 직행 여부는 확인되지 않았습니다. / "
                "Straight-line candidates; direct routes not verified."
            )
        if include_childcare and not toolset.childcare_available:
            message = _join(message, MSG_NO_CHILDCARE)
        _log("get_commute_options", started, status)
        base.pop("destination")
        return CommuteOutput(
            status=status, message=_with_demo_note(message, demo_note), **base, **fields
        )

    @server.tool(
        name="get_data_version",
        title="데이터 기준일 / Data version",
        annotations=_READ_ONLY,
        structured_output=True,
    )
    async def get_data_version() -> DataVersionOutput:
        """마지막으로 게시된 공고 데이터 배치의 기준일을 돌려줍니다. 답변에 함께 적으세요.

        Return the as-of date of the last published data batch. Include it in answers.
        """
        started = time.perf_counter()
        outcome = await _invoke(toolset.data_version.data_as_of, timeout_s=limits.data_version_s)
        if isinstance(outcome, _Failure):
            _log("get_data_version", started, outcome.status, outcome.error_type)
            return DataVersionOutput(
                status=outcome.status,
                error_type=outcome.error_type,
                message=_with_demo_note(outcome.message, demo_note, outcome.status),
                data_source=source,
            )
        status: ToolStatus = "ok" if outcome is not None else "empty"
        message = None if outcome is not None else "게시된 데이터가 없습니다. / No published data."
        _log("get_data_version", started, status)
        return DataVersionOutput(
            status=status,
            message=_with_demo_note(message, demo_note),
            data_source=source,
            data_as_of=outcome,
        )

    return server


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="housing-rag-mcp", description="청약 공고 RAG MCP 서버 (stdio 기본)"
    )
    parser.add_argument("--transport", choices=("stdio", "streamable-http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1", help="streamable-http 주소 (기본 127.0.0.1)")
    parser.add_argument(
        "--allow-remote",
        action="store_true",
        help="루프백이 아닌 --host 허용 (인증이 없어 도구가 네트워크에 열린다)",
    )
    parser.add_argument("--port", type=int, default=8765, help="streamable-http 포트")
    parser.add_argument(
        "--backend",
        choices=("auto", "demo", "postgres"),
        default="auto",
        help="auto: DATABASE_URL이 있으면 postgres, 없으면 demo",
    )
    parser.add_argument(
        "--env-file",
        default=None,
        help="키·DB 설정을 읽을 .env 경로 (환경 변수가 우선). 비우면 현재 디렉터리, 없으면 "
        "저장소 루트의 .env",
    )
    parser.add_argument(
        "--log-level", default="INFO", choices=("DEBUG", "INFO", "WARNING", "ERROR")
    )
    return parser


# src/housing_rag/mcp/server.py → 저장소 루트 (editable 설치일 때만 pyproject.toml이 있다)
_REPO_ROOT = Path(__file__).resolve().parents[3]


def _warn(text: str) -> None:
    """stdout은 stdio 전송이 쓰므로 안내는 stderr로만."""
    print(f"housing-rag-mcp: {text}", file=sys.stderr)


def resolve_env_file(
    env_file: str | None, *, cwd: Path | None = None, repo_root: Path | None = _REPO_ROOT
) -> Path | None:
    """읽을 .env 경로. 명시했으면 그대로(없으면 경고), 아니면 cwd → 저장소 루트 순으로 찾는다.

    Claude Desktop처럼 cwd를 정하지 않고 띄우면 cwd의 .env가 없어 조용히 demo로 떨어지므로,
    찾지 못하면 stderr에 경고한다.
    """
    if env_file is not None:
        path = Path(env_file)
        if not path.is_file():
            _warn(f"--env-file을 찾지 못했습니다. 환경 변수만 씁니다: {path}")
        return path
    candidates = [(cwd or Path.cwd()) / ".env"]
    if repo_root is not None and (repo_root / "pyproject.toml").is_file():
        candidates.append(repo_root / ".env")
    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()
    _warn(".env를 찾지 못했습니다. 환경 변수만 씁니다 (DB 주소가 없으면 demo 백엔드).")
    return None


def is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def main(argv: Sequence[str] | None = None) -> None:
    from housing_rag.composition import guard_log_handlers
    from housing_rag.llm.settings import load_env

    parser = _parser()
    args = parser.parse_args(argv)
    if args.transport == "streamable-http" and not is_loopback(args.host) and not args.allow_remote:
        parser.error(
            f"--host {args.host}는 루프백이 아닙니다. 인증이 없어 도구가 네트워크에 열리므로 "
            "--allow-remote를 함께 주세요."
        )
    if args.transport == "streamable-http" and not is_loopback(args.host):
        _warn("루프백이 아닌 주소로 엽니다. 인증·DNS rebinding 보호가 없습니다.")
    backend: Backend = args.backend
    env_path = resolve_env_file(args.env_file)
    base_dir = env_path.parent.resolve() if env_path is not None else None
    env = load_env(env_path)
    toolset = build_toolset(env, backend, base_dir=base_dir)
    server = create_server(toolset, log_level=args.log_level)
    # API와 같은 비밀값 필터를 지금 있는 로그 핸들러(MCPServer가 단 것 포함)에 단다.
    guard_log_handlers(env)
    # stdout은 stdio 전송이 쓴다. 안내는 stderr(로그)로만.
    logger.info(
        json.dumps(
            {
                "event": "mcp_server_start",
                "transport": args.transport,
                "backend": toolset.data_source,
            }
        )
    )
    try:
        if args.transport == "stdio":
            server.run("stdio")
        else:
            server.run("streamable-http", host=args.host, port=args.port)
    finally:
        toolset.close()


if __name__ == "__main__":
    main()
