"""MCP 도구 출력 스키마 (structured output). MCP SDK 없이 import 된다.

규칙 (CLAUDE.md, 계획서 5장)
- 자격 판정은 하지 않는다. 모든 출력에 판정이 아니라는 안내(disclaimer)를 싣는다.
- 공고 근거는 인용(공고 ID·문서 ID·공고 버전·쪽·항목 번호·원문 문구)으로만 준다.
- 입력이 모자라면 오류 대신 status='needs_info'와 되물을 문장(message)을 돌려준다.
- 도구가 실패하면 status='temporary_failure'와 오류 유형(error_type)만 준다. 예외 메시지에는
  질문 조건이 섞일 수 있어 내보내지 않는다.

상태 값은 domain.CardStatus와 같다 (ok / empty / needs_info / temporary_failure).
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from housing_rag.agent.cards import (
    WINDOW_CHANGE_HINT,
    competition_basis,
    competition_period_fields,
    competition_window_label,
    direction_label,
    group_only_extras,
    route_summary,
    straight_line_summary,
    without_group_lines,
)
from housing_rag.analytics.competition import PERIOD_CHANGE_HINT_MCP
from housing_rag.domain import (
    Citation,
    CommuteResult,
    CompetitionResult,
    DocumentKind,
)

ToolStatus = Literal["ok", "empty", "needs_info", "temporary_failure"]
DataSource = Literal["demo", "postgres"]

# domain.CardStatus와 값이 같아야 한다 (테스트가 확인).
STATUS_VALUES: tuple[str, ...] = ("ok", "empty", "needs_info", "temporary_failure")

NOT_ELIGIBILITY_DECISION = (
    "자격 판정이 아닙니다. 신청 자격·소득·자산 기준은 인용한 공고 원문과 사업주체에 직접 "
    "확인하세요. / This is not an eligibility decision; verify every requirement against the "
    "cited notice text."
)
COMPETITION_METHOD = (
    "종합 경쟁률 = 비교에 포함된 공고의 총접수 ÷ 총공급. 집계 단위가 다르거나 접수 건수가 없는 "
    "공고는 계산하지 않고 exclusions에 이유를 남깁니다. 일반공급과 특별공급은 한 분모로 합치지 "
    "않고 groups에 범위마다 따로 계산합니다(최상위 값은 basis가 가리키는 대표 범위). 기간을 "
    "주지 않으면 최근 N년(기본 3년) 공고만 비교하고(window_label), whole_period=true면 기간 "
    "제한 없이 비교합니다. 실제 비교한 공고의 기간은 범위마다 period_label에 있으니 경쟁률을 "
    "말할 때 함께 밝히세요. / "
    "aggregate_ratio = total applicants ÷ total supply over included notices; incomparable "
    "notices are listed in exclusions. General and special supply are never combined: each "
    "scope is in groups, and the top-level values are the scope named in basis. Without "
    "period_from/period_to only the last N years (default 3) are compared (window_*); "
    "whole_period=true removes the window. The compared notice period of each scope is in "
    "period_label; state it whenever you cite a ratio."
)
DEMO_NOTE = (
    "데모 데이터입니다(DB 주소 미설정). 실제 공고가 아닙니다. / Demo data: no database "
    "configured; these are not real notices."
)
DEMO_NOTE_FORCED = (
    "데모 데이터입니다(--backend demo). 실제 공고가 아닙니다. / Demo data (demo backend "
    "selected); these are not real notices."
)

NEEDS_INFO = "needs_info"  # error_type: 도구가 되물은 경우
TIMEOUT = "timeout"
NOT_CONFIGURED = "not_configured"


class ToolOutput(BaseModel):
    """모든 도구 출력의 공통 필드."""

    model_config = ConfigDict(extra="forbid")

    status: ToolStatus = Field(
        description="ok=결과 있음, empty=결과 없음, needs_info=추가 정보 필요(message를 사용자에게 "
        "물어보세요), temporary_failure=일시적 조회 실패"
    )
    message: str | None = Field(
        None, description="사용자에게 보여도 되는 안내·되묻기 문장 / user-facing note"
    )
    error_type: str | None = Field(
        None, description="실패·되묻기 유형 (needs_info, timeout, not_configured, 예외 이름)"
    )
    data_source: DataSource = Field(description="demo=가짜 데모 데이터, postgres=게시된 데이터")


# ---------------------------------------------------------------------------
# 공고 근거
# ---------------------------------------------------------------------------


class CitationOut(BaseModel):
    """공고 원문 인용 하나. 답변에는 version_label·page_label·item_no를 함께 적는다."""

    notice_id: str = Field(description="공고 ID (원공고·정정공고가 공유)")
    document_id: str = Field(description="인용 문구가 실린 PDF 문서 ID")
    notice_version: int = Field(description="이 인용을 확인한 공고 버전 (1=원공고, 2=첫 정정)")
    valid_from_version: int | None = Field(None, description="이 문구가 유효해진 공고 버전")
    document_kind: Literal["original", "correction"] | None = Field(
        None, description="original=원공고, correction=정정공고(정정 반영본 포함)"
    )
    page: int = Field(description="원문 시작 쪽 (1부터)")
    end_page: int | None = Field(None, description="여러 쪽에 걸친 인용의 마지막 쪽")
    page_label: str = Field(description="표시용 쪽 (예: '12~13쪽')")
    item_no: str = Field(description="조항·항목 번호 (없으면 빈 문자열)")
    section: str | None = Field(
        None, description="정정 안내 박스 구역 (correction_after 등). 박스 밖이면 null"
    )
    quote: str = Field(description="원문 문구 (길면 잘림)")
    version_label: str = Field(
        description="표시용 버전 설명 (예: '정정공고 v2 문구, 공고 v2 기준')"
    )


class EvidenceOutput(ToolOutput):
    question_received: bool = Field(description="질문을 받았는지 (원문은 되돌려 주지 않는다)")
    region: str | None = None
    supply_types: list[str] = Field(default_factory=list)
    notice_id: str | None = Field(None, description="요청한 공고 ID. null이면 모든 공고")
    as_of_version: int | None = Field(
        None,
        description="요청한 공고 버전(notice_id 공고의 버전). null이면 현재 게시 버전의 유효 문구",
    )
    published_version: int | None = Field(
        None, description="notice_id 공고의 게시된 최신 버전 (확인한 경우만)"
    )
    citations: list[CitationOut] = Field(default_factory=list)
    disclaimer: str = NOT_ELIGIBILITY_DECISION


def page_label(page: int, end_page: int | None) -> str:
    if end_page is None or end_page == page:
        return f"{page}쪽"
    return f"{page}~{end_page}쪽"


def version_label(citation: Citation, as_of_version: int | None = None) -> str:
    """원공고 문구인지, 몇 번째 정정으로 바뀐 문구인지, 어느 버전 기준인지."""
    basis = as_of_version if as_of_version is not None else citation.notice_version
    kind = citation.document_kind
    since = citation.valid_from_version
    if kind is DocumentKind.CORRECTION and since == 1:
        wording = "정정 반영본 문구(원공고 미보관)"
    elif kind is DocumentKind.CORRECTION:
        wording = f"정정공고 v{since} 문구" if since is not None else "정정공고 문구"
    elif kind is DocumentKind.ORIGINAL:
        wording = "원공고 문구"
    else:
        wording = "공고 문구"
    return f"{wording}, 공고 버전 v{basis} 기준"


def citation_out(citation: Citation, as_of_version: int | None = None) -> CitationOut:
    kind = citation.document_kind
    section = getattr(citation, "section", None)  # store.retrieval의 CorrectionAwareCitation
    return CitationOut(
        notice_id=citation.notice_id,
        document_id=citation.document_id,
        notice_version=citation.notice_version,
        valid_from_version=citation.valid_from_version,
        document_kind=None if kind is None else DocumentKind(kind).value,
        page=citation.page,
        end_page=citation.end_page,
        page_label=page_label(citation.page, citation.end_page),
        item_no=citation.item_no,
        section=None if section is None else str(section),
        quote=citation.quote,
        version_label=version_label(citation, as_of_version),
    )


def valid_at_version(citation: Citation, version: int) -> bool:
    """인용 문구가 공고 버전 version에서 유효했는가.

    store.retrieval의 인용 버전 규칙: 닫힌 청크는 notice_version = 마지막 유효 버전,
    현재 청크는 notice_version = 게시 버전. 그래서 두 경우 모두
    valid_from_version <= version <= notice_version 이면 그 버전에서 유효했다.
    valid_from_version이 없으면(가짜 도구 등) 1로 본다.
    """
    since = citation.valid_from_version or 1
    return since <= version <= citation.notice_version


# ---------------------------------------------------------------------------
# 경쟁률
# ---------------------------------------------------------------------------


class ExclusionOut(BaseModel):
    notice_id: str
    reason: str = Field(description="비교에서 뺀 이유 (집계 단위 불일치, 접수 건수 없음 등)")


class NoticeRatioOut(BaseModel):
    notice_id: str
    supply_count: int | None = Field(None, description="공급(모집) 세대수 합계")
    applicant_count: int | None = Field(None, description="접수 건수 합계")
    ratio: float | None = Field(None, description="접수 ÷ 공급")


class CompetitionGroupOut(BaseModel):
    """비교 범위 하나 (한 분모로 계산하는 범위. 한 범위의 유형은 모두 같은 공급 계열)."""

    label: str = Field(description="범위 이름 (예: '일반공급 1순위', '특별공급 합계')")
    family: str = Field(description="공급 계열 ('일반공급' | '특별공급' 등)")
    family_total: bool = Field(False, description="같은 계열 여러 유형의 합계 범위인가")
    supply_types: list[str] = Field(default_factory=list, description="이 범위에서 더한 유형")
    regions: list[str] = Field(default_factory=list)
    expansion_reason: str | None = Field(
        None, description="이 범위만의 확장 이유. 최상위 expansion_reason과 같으면 비운다"
    )
    notices: list[NoticeRatioOut] = Field(default_factory=list)
    total_supply: int | None = None
    total_applicants: int | None = None
    aggregate_ratio: float | None = Field(None, description="이 범위의 총접수 ÷ 총공급")
    sample_size: int = 0
    exclusions: list[ExclusionOut] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    period_start: date | None = Field(None, description="이 범위에서 비교한 공고의 첫 공고일")
    period_end: date | None = Field(None, description="이 범위에서 비교한 공고의 마지막 공고일")
    period_label: str | None = Field(
        None, description="예: '비교 기간: 2023.12 ~ 2026.10 (공고 12건)'"
    )


class CompetitionOutput(ToolOutput):
    requested_region: str | None = None
    supply_types: list[str] = Field(default_factory=list)
    period_from: date | None = None
    period_to: date | None = None
    whole_period: bool = Field(
        False, description="요청에서 기간 제한 없이 비교하도록 했는가 (whole_period 인자)"
    )
    regions: list[str] = Field(default_factory=list, description="실제로 비교에 쓴 지역")
    expansion_reason: str | None = Field(None, description="유사 지역으로 넓힌 이유")
    included_notice_ids: list[str] = Field(default_factory=list)
    notices: list[NoticeRatioOut] = Field(default_factory=list)
    total_supply: int | None = None
    total_applicants: int | None = None
    aggregate_ratio: float | None = Field(None, description="총접수 ÷ 총공급. 계산 불가면 null")
    sample_size: int = Field(0, description="비교 가능 공고 수")
    exclusions: list[ExclusionOut] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    as_of: date | None = Field(None, description="비교 기준일: 이 날짜 이전 공고·지표만 썼다")
    basis: str | None = Field(
        None, description="최상위 수치가 어느 비교 범위 값인지 (예: '기준: 일반공급 1순위')"
    )
    groups: list[CompetitionGroupOut] = Field(
        default_factory=list,
        description="공급 계열·유형별 비교 범위 (첫 항목 = 대표). 일반+특별 합산 범위는 없다",
    )
    period_start: date | None = Field(None, description="대표 범위에서 비교한 공고의 첫 공고일")
    period_end: date | None = Field(None, description="대표 범위에서 비교한 공고의 마지막 공고일")
    period_label: str | None = Field(
        None,
        description="비교 기간 표시. 답할 때 함께 보여 준다 "
        "(예: '비교 기간: 2023.12 ~ 2026.10 (공고 12건)')",
    )
    window_from: date | None = Field(
        None,
        description="실제로 건 조회 기간 시작. period_from·whole_period를 비우면 최근 N년"
        "(기본 3년) 기본값, null이면 시작 제한 없음",
    )
    window_to: date | None = Field(None, description="실제로 건 조회 기간 끝 (null = 기준일 전날)")
    window_label: str | None = Field(
        None,
        description="조회 기간 표시. 기간을 좁히거나 넓히려면 period_from·period_to를 주거나 "
        "whole_period=true로 다시 호출한다",
    )
    method: str = COMPETITION_METHOD
    disclaimer: str = NOT_ELIGIBILITY_DECISION


def _notice_ratios(result: CompetitionResult) -> list[NoticeRatioOut]:
    notices = []
    for notice_id in result.included_notice_ids:
        counts = result.per_notice_counts.get(notice_id)
        notices.append(
            NoticeRatioOut(
                notice_id=notice_id,
                supply_count=None if counts is None else counts.supply,
                applicant_count=None if counts is None else counts.applicants,
                ratio=result.per_notice_ratios.get(notice_id),
            )
        )
    return notices


def _exclusions(result: CompetitionResult) -> list[ExclusionOut]:
    return [ExclusionOut(notice_id=e.notice_id, reason=e.reason) for e in result.exclusions]


def competition_groups(result: CompetitionResult) -> tuple[Any, ...]:
    """analytics.competition.GroupedCompetitionResult.groups (없으면 빈 튜플, 덕 타이핑)."""
    return tuple(getattr(result, "groups", None) or ())


def has_comparable_notices(result: CompetitionResult) -> bool:
    """어느 비교 범위든 비교 공고가 있는가 (대표 범위가 비어도 특별공급 범위에 있을 수 있다)."""
    if result.included_notice_ids:
        return True
    return any(g.result.included_notice_ids for g in competition_groups(result))


def competition_group_out(group: Any, card: CompetitionResult | None = None) -> CompetitionGroupOut:
    """비교 범위 하나. card(최상위 결과)를 주면 최상위에 이미 있는 확장 이유·참고는 뺀다
    (에이전트 카드와 같은 규칙: cards.group_only_extras)."""
    scope, r = group.scope, group.result
    reason, notes = (
        group_only_extras(
            r.expansion_reason, r.notes, card_reason=card.expansion_reason, card_notes=card.notes
        )
        if card is not None
        else (r.expansion_reason, list(r.notes))
    )
    return CompetitionGroupOut(
        label=scope.label,
        family=scope.family,
        family_total=scope.family_total,
        supply_types=list(scope.supply_types),
        regions=list(r.regions),
        expansion_reason=reason,
        notices=_notice_ratios(r),
        total_supply=r.total_supply,
        total_applicants=r.total_applicants,
        aggregate_ratio=r.aggregate_ratio,
        sample_size=r.sample_size,
        exclusions=_exclusions(r),
        notes=notes,
        **competition_period_fields(r, r.sample_size),
    )


def competition_fields(result: CompetitionResult) -> dict[str, object]:
    """CompetitionResult → CompetitionOutput 필드 (공고별 모집·접수·경쟁률, 범위별 결과 포함).

    범위별 수치는 groups에 싣고, 참고(notes)에서는 같은 수치 문장을 뺀다(에이전트 카드와 같다).
    """
    groups = [competition_group_out(g, result) for g in competition_groups(result)]
    return {
        "regions": list(result.regions),
        "expansion_reason": result.expansion_reason,
        "included_notice_ids": list(result.included_notice_ids),
        "notices": _notice_ratios(result),
        "total_supply": result.total_supply,
        "total_applicants": result.total_applicants,
        "aggregate_ratio": result.aggregate_ratio,
        "sample_size": result.sample_size,
        "exclusions": _exclusions(result),
        "notes": [
            mcp_period_hint(n)
            for n in without_group_lines(result.notes, [g.label for g in groups[1:]])
        ],
        "as_of": result.as_of,
        "basis": competition_basis(groups[0].label) if groups else None,
        "groups": groups,
        **competition_period_fields(result, result.sample_size),
        **_window_fields(getattr(result, "window", None)),
    }


def mcp_period_hint(note: str) -> str:
    """참고 문장의 자연어 기간 변경 안내('최근 1년'처럼 물으면 …)를 MCP 인자 안내로 바꾼다.

    MCP 클라이언트는 질문이 아니라 도구 인자(period_from·period_to·whole_period)로 기간을
    바꾼다. 나머지 문장은 카드 참고와 같다.
    """
    return note.replace(WINDOW_CHANGE_HINT, PERIOD_CHANGE_HINT_MCP)


def _window_fields(window: Any) -> dict[str, object]:
    """조회 기간 (analytics.competition.ComparisonWindow, 덕 타이핑). 없으면 빈 dict.

    기본 조회 기간이면 window_label에 기간을 바꾸는 도구 인자를 안내한다(카드는 자연어 예시).
    """
    if window is None:
        return {}
    return {
        "window_from": window.start,
        "window_to": window.end,
        "window_label": competition_window_label(window, hint=PERIOD_CHANGE_HINT_MCP),
    }


# ---------------------------------------------------------------------------
# 통근
# ---------------------------------------------------------------------------

DISTANCE_LABELS = {"route": "노선 경로", "straight_line": "직선거리"}


class CommuteOptionOut(BaseModel):
    complex_id: str = Field(description="단지 ID")
    distance_kind: str = Field(description="route=노선 경로(직행), straight_line=직선거리 후보")
    distance_label: str
    route_id: str | None = None
    direction: str | None = None
    board_stop_id: str | None = None
    alight_stop_id: str | None = None
    board_seq: int | None = None
    alight_seq: int | None = None
    distance_m: float | None = Field(None, description="직선거리(m). 노선 경로면 null")
    route_no: str | None = Field(None, description="노선 번호 (예: 'B2', '661'). 모르면 null")
    direction_label: str | None = Field(None, description="상행 | 하행 | 전구간 | 순환")
    board_stop_name: str | None = Field(None, description="승차 정류장 이름")
    alight_stop_name: str | None = Field(None, description="하차 정류장 이름")
    summary: str | None = Field(
        None,
        description="표시용 한 줄 (노선 번호·승하차 정류장 이름. 이름이 없으면 ID로 대신)",
    )


class CommuteOutput(ToolOutput):
    origin: str | None = Field(None, description="단지를 찾은 지역 (null이면 전체)")
    destination: str | None = None
    options: list[CommuteOptionOut] = Field(default_factory=list)
    childcare_facilities: dict[str, list[str]] = Field(
        default_factory=dict, description="단지 ID별 주변 돌봄 시설 (요청했을 때만)"
    )


def commute_option_out(option: object) -> CommuteOptionOut:
    kind = str(getattr(option, "distance_kind", "route"))
    straight = kind == "straight_line"
    distance_m = getattr(option, "distance_m", None)
    if straight:
        return CommuteOptionOut(
            complex_id=str(getattr(option, "complex_id", "")),
            distance_kind=kind,
            distance_label=DISTANCE_LABELS.get(kind, kind),
            distance_m=distance_m,
            summary=straight_line_summary(distance_m),
        )
    route_id = getattr(option, "route_id", None)
    direction = getattr(option, "direction", None)
    board_id = getattr(option, "board_stop_id", None)
    alight_id = getattr(option, "alight_stop_id", None)
    board_seq = getattr(option, "board_seq", None)
    alight_seq = getattr(option, "alight_seq", None)
    route_no = getattr(option, "route_no", None)
    board_name = getattr(option, "board_stop_name", None)
    alight_name = getattr(option, "alight_stop_name", None)
    summary = None
    if kind == "route" and route_id and board_seq is not None and alight_seq is not None:
        summary = route_summary(
            route_no=route_no,
            route_id=route_id,
            direction=direction,
            board=board_name or board_id or "",
            alight=alight_name or alight_id or "",
            stop_count=alight_seq - board_seq,
        )
    return CommuteOptionOut(
        complex_id=str(getattr(option, "complex_id", "")),
        distance_kind=kind,
        distance_label=DISTANCE_LABELS.get(kind, kind),
        route_id=route_id,
        direction=direction,
        board_stop_id=board_id,
        alight_stop_id=alight_id,
        board_seq=board_seq,
        alight_seq=alight_seq,
        distance_m=distance_m,
        route_no=route_no,
        direction_label=direction_label(direction),
        board_stop_name=board_name,
        alight_stop_name=alight_name,
        summary=summary,
    )


def commute_fields(result: CommuteResult) -> dict[str, object]:
    return {
        "destination": result.destination,
        "options": [commute_option_out(o) for o in result.options],
        "childcare_facilities": {k: list(v) for k, v in result.childcare_facilities.items()},
    }


# ---------------------------------------------------------------------------
# 데이터 기준일
# ---------------------------------------------------------------------------


class DataVersionOutput(ToolOutput):
    data_as_of: date | None = Field(
        None, description="마지막으로 게시된 데이터 배치의 기준일. 게시본이 없으면 null"
    )
