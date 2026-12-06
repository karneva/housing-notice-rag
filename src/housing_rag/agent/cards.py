"""결과 카드 모델 (계획서 1장 결과 카드 표).

| 카드 | kind | 내용 |
| 신청 전 확인 항목 | notice_checklist | 소득·증빙, 적용 공고 버전·원문 쪽, 정정 이력, 추가 확인,
|                  |                  | (넓은 질문만) 지역 공고 목록 |
| 경쟁률 비교 | competition | 비교 공고, 모집·접수 건수, 표본, 제외 사유, 확장 이유, 기준일 |
| 함께 볼 단지 | commute | 직행 후보와 승·하차 정류장(또는 직선거리), 요청 시 돌봄 시설 |

경쟁률 카드는 공급 계열(일반공급·특별공급)마다 따로 계산한 비교 범위(groups)를 모두 싣는다.
지역을 이름으로 나란히 비교한 질문('세종이랑 대전')이면 범위를 지역마다 따로 싣고(compare_region),
최상위 compare_regions에 비교한 지역을 밝힌다.
최상위 수치는 대표 범위(groups[0], 보통 일반공급 1순위) 값이고 basis에 그 이름을 밝힌다
("기준: 일반공급 1순위"). 일반공급과 특별공급을 한 분모로 더한 경쟁률은 어디에도 싣지 않는다.
범위마다 실제 비교한 공고의 기간(period_label: "비교 기간: 2023.12 ~ 2026.10 (공고 N건)")을,
카드에는 조회 기간(window_label: 기본 최근 3년 또는 질문의 기간)을 싣는다. 비교 공고가 2개
연도 넘게 걸치면 제도 변화 안내가 참고에 한 번 붙는다(analytics.competition.ERA_NOTE).

통근 카드는 TAGO ID 대신 노선 번호와 승·하차 정류장 이름을 보여 준다(summary). 이름을 모르는
후보(데모 그래프)만 ID로 대신한다. ID 필드는 원값 대조용으로 남긴다.

카드는 자격을 판정하지 않는다. 원문 근거와 "확인할 항목"만 보여 준다.
모든 카드는 domain.CardStatus 네 가지 상태 중 하나를 가진다.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer

from housing_rag.analytics.competition import PERIOD_CHANGE_HINT, compared_period_label
from housing_rag.domain import CardStatus, DocumentKind


class CardBase(BaseModel):
    status: CardStatus
    error_type: str | None = None  # 예: "timeout", "validation_error", "ConnectionError"
    message: str | None = None  # 사용자에게 보여 줄 짧은 안내


# --- 신청 전 확인 항목 -------------------------------------------------------


class EvidenceItem(BaseModel):
    # "공고 근거" | "신청 자격" | "정정 전후 대조" | "소득 기준표" | "소득·증빙" (agent.graph)
    topic: str
    notice_id: str
    document_id: str
    notice_version: int  # 이 인용을 확인한 공고 버전 (현재 게시 버전)
    page: int  # 원문 첫 페이지
    end_page: int | None = None  # 여러 페이지에 걸친 근거의 마지막 페이지. 한 페이지면 None
    page_label: str  # 화면 표시용. 예: "7쪽", "7~8쪽"
    item_no: str
    quote: str
    valid_from_version: int | None = None  # 이 문구가 유효해진 버전 (1=원공고, 2=첫 정정)
    document_kind: DocumentKind | None = None  # 문구가 실린 문서가 원공고인지 정정공고인지
    # 적용 공고 버전. 예: "정정공고 v2 문구, 현재 게시 버전 v2 기준",
    # 정정 반영본(원공고 없이 v1로 적재한 정정공고): "정정 반영본 문구(2026.08.06 정정), 원공고
    # 미보관, 현재 게시 버전 v1 기준"
    applied_version_label: str
    # 정정 안내 박스에서 나온 문구의 구역 (ingest.correction_notice: 'correction_after' 등).
    # 박스 밖 문구는 None. 변경전·섞인 내용('correction_before'·'correction_mixed')은 평소 검색에서
    # 빠지고, 정정 내용 자체를 물은 질문에서만 '정정 전후 대조' 주제로 실린다. 그때 section_label이
    # '변경전 문구(정정 전 값, 현재 값 아님)'를 밝힌다.
    section: str | None = None
    section_label: str | None = None  # 예: "정정 안내 박스의 변경후 문구"
    # 질문이 단지·공고를 가리켰을 때 그 공고의 주택명 (공고 목록 원문). 모르면 None.
    notice_name: str | None = None
    # 이 문구가 정정으로 바뀐 값을 담으면 그 표시. 예: "2026.12.02 정정으로 바뀐 항목(발코니
    # 확장비)" (agent.graph.correction_change_label). 모르거나 바뀌지 않았으면 None.
    correction_change: str | None = None


class CorrectionHistoryItem(BaseModel):
    """정정 이력 한 줄: 문서 하나의 정정 안내 박스 (모르는 값은 None)."""

    notice_id: str
    document_id: str
    correction_date: date | None = None
    # 정정일 출처. 없음(None) 또는 "box" = 박스 문장, 그 밖("filename_date" 등)은 박스에 날짜가
    # 없어 수집 기록에서 채운 날짜 (ingest.correction_notice.DATE_SOURCE_LABELS). label에도 출처가
    # 붙는다. None이면 응답 JSON에서 뺀다(박스 날짜인 기존 응답 모양 그대로, _drop_unknown_source).
    correction_date_source: str | None = None
    reason: str | None = None
    original_pages: list[int] = Field(default_factory=list)  # 정정된 원공고 쪽
    titles: list[str] = Field(default_factory=list)  # 정정 항목 제목 (원문에 있는 것만)
    # 화면 표시용. 예: "2026.08.06 정정: 원공고 71쪽 (친환경주택의 성능 수준)",
    # 수집 기록의 정정일이면 "2022.12.16 정정(파일명 기준): 원공고 45쪽, 60쪽 (…)"
    label: str

    # Field(exclude_if=...)는 pydantic 2.12부터라 pyproject의 pydantic>=2.8에서 쓸 수 없다.
    # 반환 타입을 적지 않는다: 적으면 응답 JSON 스키마(OpenAPI)가 그 타입으로 바뀌어
    # 필드가 사라진다.
    @model_serializer(mode="wrap")
    def _drop_unknown_source(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if self.correction_date_source is None and isinstance(data, dict):
            data.pop("correction_date_source", None)
        return data


class AppliedNoticeVersion(BaseModel):
    notice_id: str
    notice_version: int


class ListedNotice(BaseModel):
    """지역 공고 목록의 공고 하나 (청약홈 모집공고 목록 원문 값, 게시본에 원문이 있는 공고)."""

    notice_id: str
    name: str  # 주택명 원문
    notice_date: date | None = None  # 모집공고일
    region: str | None = None  # 시도 키. 예: "세종"


# 목록 칸 (지역 공고 목록을 물은 넓은 질문에만 채운다). 비어 있으면 응답 JSON에서 뺀다: 다른 질문의
# 카드 응답은 예전 모양 그대로다(NoticeChecklistCard._drop_empty_listing).
LISTING_FIELDS = ("listed_notices", "listed_total", "listed_summary")


class NoticeChecklistCard(CardBase):
    kind: Literal["notice_checklist"] = "notice_checklist"
    title: str = "신청 전 확인 항목"
    applied_versions: list[AppliedNoticeVersion] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    # 소득 칸: 질문한 공고의 가구원수별 소득 금액표('소득 기준표') → 소득 산정·증빙('소득·증빙')
    income_proof_evidence: list[EvidenceItem] = Field(default_factory=list)
    # 추가로 확인할 정보. 가구 사정은 범주 라벨로만 쓴다(사용자 금액·원문을 되풀이하지 않는다).
    to_confirm: list[str] = Field(default_factory=list)
    correction_history_title: str = "정정 이력"
    correction_history: list[CorrectionHistoryItem] = Field(default_factory=list)
    disclaimer: str = (
        "자격 여부는 판정하지 않습니다. 최종 확인은 공고 원문과 사업주체 안내를 따르세요."
    )
    # 지역 공고 목록 (넓은 질문 '세종 청약 일정 알려줘'만, agent.graph.notice_list_mode). 최근 공고
    # 먼저 상한(notice_names.MAX_LIST)개, listed_total은 그 지역의 게시 공고 총 건수,
    # listed_summary는 목록 안내 문장들(첫 문장: '<지역>에서 이 서비스 데이터(공고일 A ~ B)에
    # 있는 분양 공고는 N건입니다'). 공고별 주요 일정은 evidence의 '청약 접수 일정' 근거(원문
    # 일정 표)다.
    listed_notices: list[ListedNotice] = Field(default_factory=list)
    listed_total: int | None = None
    listed_summary: list[str] = Field(default_factory=list)

    # 반환 타입을 적지 않는다 (CorrectionHistoryItem._drop_unknown_source와 같은 이유).
    @model_serializer(mode="wrap")
    def _drop_empty_listing(self, handler: SerializerFunctionWrapHandler):
        data = handler(self)
        if not self.listed_notices and isinstance(data, dict):
            for name in LISTING_FIELDS:
                data.pop(name, None)
        return data


# --- 경쟁률 비교 -------------------------------------------------------------


class ComparedNotice(BaseModel):
    """비교에 포함된 공고 하나. 검증(접수 ÷ 공급 = 경쟁률)을 통과한 값만 싣는다."""

    notice_id: str
    supply_count: int  # 모집(공급) 세대수
    applicant_count: int  # 접수 건수
    ratio: float  # 접수 ÷ 모집


class ExcludedNotice(BaseModel):
    notice_id: str
    reason: str


class CompetitionGroupItem(BaseModel):
    """비교 범위 하나의 결과 (한 분모로 계산하는 범위. 한 범위의 유형은 모두 같은 공급 계열).

    상태가 ok가 아닌 카드에서는 검증하지 않은 숫자(공고별 건수·총계·경쟁률)를 비운다.
    """

    label: str  # 예: "일반공급 1순위", "특별공급 합계", "신혼부부 특별공급"
    family: str  # 공급 계열. 예: "일반공급", "특별공급"
    family_total: bool = False  # 같은 계열 여러 유형의 합계 범위인가
    supply_types: list[str] = Field(default_factory=list)  # 이 범위에서 더한 공급 유형 (표준명)
    regions: list[str] = Field(default_factory=list)
    # 지역 비교(카드 compare_regions)에서 이 범위를 계산한 지역. 같은 label이 지역마다 되풀이되므로
    # 화면·답변은 이 값으로 지역을 구별한다. 지역 비교가 아니면 None.
    compare_region: str | None = None
    # 지역 비교에서 비교 가능 공고가 표본 기준보다 적다(유사 지역으로 넓히지 않았다, 참고용)
    small_sample: bool = False
    # 카드 최상위 expansion_reason과 같으면 비운다 (확장 이유는 카드에 한 번만 보인다)
    expansion_reason: str | None = None
    compared_notices: list[ComparedNotice] = Field(default_factory=list)
    total_supply: int | None = None
    total_applicants: int | None = None
    aggregate_ratio: float | None = None  # 이 범위의 총접수 ÷ 총공급
    sample_size: int = 0
    exclusions: list[ExcludedNotice] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    # 이 범위에서 실제 비교한 공고의 공고일 최소·최대. 비교 공고가 없거나 검증 전이면 None
    period_start: date | None = None
    period_end: date | None = None
    period_label: str | None = None  # 예: "비교 기간: 2023.12 ~ 2026.10 (공고 12건)"


# 카드(자연어 질문)용 기간 변경 안내. '기간을 넓히지 않았다' 참고와 같은 예시를 쓴다.
WINDOW_CHANGE_HINT = PERIOD_CHANGE_HINT


def competition_window_label(window: Any, *, hint: str = WINDOW_CHANGE_HINT) -> str | None:
    """조회 기간 표시 (analytics.competition.ComparisonWindow, 덕 타이핑). 없으면 None.

    기본값(질문에 기간 없음)이면 바꾸는 방법(hint)을 덧붙인다. 카드는 자연어 예시
    (WINDOW_CHANGE_HINT), MCP 출력은 도구 인자 안내(PERIOD_CHANGE_HINT_MCP)를 준다. 예:
    "조회 기간: 최근 3년(2023.12.01 이후 공고, 기본값). '최근 1년'·... 바꿀 수 있습니다."
    """
    if window is None:
        return None
    text = f"조회 기간: {window.label()}"
    if getattr(window, "source", None) == "default" and hint:
        text += f". {hint}"
    return text


def competition_period_fields(source: Any, sample_size: int) -> dict[str, Any]:
    """범위·카드의 비교 기간 필드 (period_start·period_end·period_label). 덕 타이핑."""
    start = getattr(source, "period_start", None)
    end = getattr(source, "period_end", None)
    return {
        "period_start": start,
        "period_end": end,
        "period_label": compared_period_label(start, end, sample_size),
    }


def competition_basis(label: str, region: str | None = None) -> str:
    """최상위 수치가 어느 비교 범위 값인지 밝히는 문구. 예: "기준: 일반공급 1순위",
    지역 비교면 "기준: 세종 · 신혼부부 특별공급"."""
    return f"기준: {region} · {label}" if region else f"기준: {label}"


def is_group_line(note: str, labels: Iterable[str]) -> bool:
    """analytics.competition.combine_groups가 참고에 넣은 '다른 범위 수치' 문장인가.

    그 문장은 "<범위 이름>: ..." 또는 "<범위 이름> (지역: ...): ..."로 시작한다. 카드는 같은
    값을 groups로 보여 주므로 참고에서는 뺀다. 일반공급 전환분 안내("일반공급 1순위 공급
    세대수는 ...")처럼 범위 이름 뒤에 ':'·' (지역:'가 오지 않는 문장은 남는다.
    """
    return any(note.startswith((f"{label}: ", f"{label} (지역: ")) for label in labels)


def without_group_lines(notes: Sequence[str], labels: Sequence[str]) -> list[str]:
    """참고에서 범위별 수치 문장만 뺀다 (계열 분리 안내·전환분 안내·대표 범위 참고는 남긴다)."""
    return [n for n in notes if not is_group_line(n, labels)]


def group_only_extras(
    group_reason: str | None,
    group_notes: Sequence[str],
    *,
    card_reason: str | None,
    card_notes: Sequence[str],
) -> tuple[str | None, list[str]]:
    """범위 항목에 보일 (확장 이유, 참고): 카드 최상위에 이미 있는 것은 뺀다.

    대표 범위의 확장 이유는 카드 expansion_reason에, 확장 못 한 이유 같은 참고는 카드 notes에
    이미 있다. 범위마다 같은 문장을 되풀이하지 않고 그 범위만의 이유만 남긴다(카드와 MCP 출력이
    같은 규칙을 쓴다. analytics.competition.group_extras와 같은 규칙).
    """
    reason = group_reason if group_reason != card_reason else None
    return reason, [n for n in group_notes if n not in card_notes]


class CompetitionCard(CardBase):
    kind: Literal["competition"] = "competition"
    title: str = "경쟁률 비교"
    # 최상위 수치가 어느 비교 범위 값인지. 예: "기준: 일반공급 1순위". 범위 정보가 없으면 None
    basis: str | None = None
    regions: list[str] = Field(default_factory=list)
    # 이름으로 나란히 비교한 지역들 (지역 비교 질문만). 그때 groups는 (범위 × 지역) 순서이고
    # 각 범위의 compare_region이 그 지역이다. 최상위 수치는 첫 지역의 첫 범위 값이다.
    compare_regions: list[str] = Field(default_factory=list)
    expansion_reason: str | None = None
    compared_notices: list[ComparedNotice] = Field(default_factory=list)
    total_supply: int | None = None
    total_applicants: int | None = None
    aggregate_ratio: float | None = None  # 총접수 ÷ 총공급 (공고별 경쟁률 평균이 아님)
    sample_size: int = 0
    exclusions: list[ExcludedNotice] = Field(default_factory=list)
    as_of: date | None = None  # 비교 기준일: 이 날짜 이전 공고·지표만 썼다
    notes: list[str] = Field(default_factory=list)  # 참고 (예: 유사 지역 확장을 못 한 이유)
    # 계열·유형별 비교 범위 (표시 순서, groups[0] = 대표). 일반+특별 합산 범위는 없다.
    groups: list[CompetitionGroupItem] = Field(default_factory=list)
    # 대표 범위의 비교 기간 (실제 비교한 공고의 공고일 최소·최대). 비교 공고가 없으면 None
    period_start: date | None = None
    period_end: date | None = None
    period_label: str | None = None  # 예: "비교 기간: 2023.12 ~ 2026.10 (공고 12건)"
    # 실제로 건 조회 기간. 예: "조회 기간: 최근 3년(2023.12.01 이후 공고, 기본값)"
    window_label: str | None = None
    window_from: date | None = None  # 조회 기간 시작 (None = 제한 없음)
    window_to: date | None = None  # 조회 기간 끝 (None = 기준일 전날까지)


# --- 함께 볼 단지(통근) --------------------------------------------------------

DistanceLabel = Literal["노선 경로", "직선거리"]


class CommuteCandidate(BaseModel):
    """직행 후보 하나.

    - 노선 경로(distance_kind="route"): 노선·방향·승하차 정류장과 순서가 있고 승차 < 하차.
    - 직선거리(distance_kind="straight_line"): 정류소 순서 자료가 없을 때의 대체 후보.
      노선 필드는 비우고(None) 좌표 사이 직선거리(distance_m)만 보여 준다.
    """

    complex_id: str
    distance_kind: str  # "route" | "straight_line"
    distance_label: DistanceLabel  # 화면 표시용
    complex_name: str | None = None  # 단지 이름 (공고의 주택명). 모르면 None → 화면은 ID로 대신
    route_id: str | None = None
    direction: str | None = None
    board_stop_id: str | None = None
    alight_stop_id: str | None = None
    board_seq: int | None = None
    alight_seq: int | None = None
    distance_m: float | None = None  # 직선거리 후보만. 단위 m
    # 화면 표시용 (노선 경로만). 이름을 모르면 None
    route_no: str | None = None  # 노선 번호. 예: "B2", "661"
    direction_label: str | None = None  # 상행 | 하행 | 전구간 | 순환 (그 밖의 값은 None)
    board_stop_name: str | None = None
    alight_stop_name: str | None = None
    stop_count: int | None = None  # 승차에서 하차까지 정류장 수 (하차 순번 - 승차 순번)
    # 한 줄 요약. 예: "B2번(상행) 한솔동 승차 → 정부세종청사남측 하차, 7정류장",
    # 직선거리 후보: "직선거리 1,850m (직행 여부 미확인)"
    summary: str | None = None


# TAGO 적재가 쓰는 방향 값 (analytics.commute.DIRECTION_*). 그 밖의 값은 화면에 싣지 않는다.
DIRECTION_LABELS: tuple[str, ...] = ("상행", "하행", "전구간", "순환")


def direction_label(direction: str | None) -> str | None:
    """방향 표시: 상행·하행·전구간·순환만. 모르는 코드는 원값을 보이지 않고 None."""
    return direction if direction in DIRECTION_LABELS else None


def route_summary(
    *,
    route_no: str | None,
    route_id: str,
    direction: str | None,
    board: str,
    alight: str,
    stop_count: int,
) -> str:
    """노선 후보 한 줄. 예: "B2번(상행) 한솔동 승차 → 정부세종청사남측 하차, 7정류장".

    노선 번호가 없으면(데모 그래프) "노선 <ID>", 방향을 모르면 괄호를 뺀다. board·alight에는
    정류장 이름을, 이름이 없을 때만 정류장 ID를 넘긴다.
    """
    route = f"{route_no}번" if route_no else f"노선 {route_id}"
    label = direction_label(direction)
    if label:
        route = f"{route}({label})"
    return f"{route} {board} 승차 → {alight} 하차, {stop_count}정류장"


def straight_line_summary(distance_m: float | None) -> str | None:
    """직선거리 후보 한 줄. 예: "직선거리 1,850m (직행 여부 미확인)"."""
    if distance_m is None:
        return None
    return f"직선거리 {distance_m:,.0f}m (직행 여부 미확인)"


class CommuteCard(CardBase):
    kind: Literal["commute"] = "commute"
    title: str = "함께 볼 단지"
    destination: str | None = None
    candidates: list[CommuteCandidate] = Field(default_factory=list)
    dropped_invalid: int = 0  # 검증에서 뺀 후보 수 (승차 순서 ≥ 하차 순서 등)
    # 직행 후보를 찾아본 단지 수 (CommuteResult.complexes_checked). 후보가 없을 때 답변이 "몇 곳
    # 중에서 찾지 못했는지"를 밝힌다. 모르면 None
    complexes_checked: int | None = None
    childcare_facilities: dict[str, list[str]] | None = None  # 요청한 경우에만


Card = Annotated[
    NoticeChecklistCard | CompetitionCard | CommuteCard,
    Field(discriminator="kind"),
]
