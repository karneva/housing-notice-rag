"""결과 카드 모델 (계획서 1장 결과 카드 표).

| 카드 | kind | 내용 |
| 신청 전 확인 항목 | notice_checklist | 소득·증빙 항목, 적용 공고 버전·원문 페이지, 추가 확인 |
| 경쟁률 비교 | competition | 비교 공고, 모집·접수 건수, 표본, 제외 사유, 확장 이유, 기준일 |
| 함께 볼 단지 | commute | 직행 후보와 승·하차 정류장(또는 직선거리), 요청 시 돌봄 시설 |

카드는 자격을 판정하지 않는다. 원문 근거와 "확인할 항목"만 보여 준다.
모든 카드는 domain.CardStatus 네 가지 상태 중 하나를 가진다.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from pydantic import BaseModel, Field

from housing_rag.domain import CardStatus, DocumentKind


class CardBase(BaseModel):
    status: CardStatus
    error_type: str | None = None  # 예: "timeout", "validation_error", "ConnectionError"
    message: str | None = None  # 사용자에게 보여 줄 짧은 안내


# --- 신청 전 확인 항목 -------------------------------------------------------


class EvidenceItem(BaseModel):
    topic: str  # "공고 근거" | "소득·증빙"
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
    # 적용 공고 버전. 예: "정정공고 v2 문구, 현재 게시 버전 v2 기준"
    applied_version_label: str


class AppliedNoticeVersion(BaseModel):
    notice_id: str
    notice_version: int


class NoticeChecklistCard(CardBase):
    kind: Literal["notice_checklist"] = "notice_checklist"
    title: str = "신청 전 확인 항목"
    applied_versions: list[AppliedNoticeVersion] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(default_factory=list)
    income_proof_evidence: list[EvidenceItem] = Field(default_factory=list)
    to_confirm: list[str] = Field(default_factory=list)  # 추가로 확인할 정보
    disclaimer: str = (
        "자격 여부는 판정하지 않습니다. 최종 확인은 공고 원문과 사업주체 안내를 따르세요."
    )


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


class CompetitionCard(CardBase):
    kind: Literal["competition"] = "competition"
    title: str = "경쟁률 비교"
    regions: list[str] = Field(default_factory=list)
    expansion_reason: str | None = None
    compared_notices: list[ComparedNotice] = Field(default_factory=list)
    total_supply: int | None = None
    total_applicants: int | None = None
    aggregate_ratio: float | None = None  # 총접수 ÷ 총공급 (공고별 경쟁률 평균이 아님)
    sample_size: int = 0
    exclusions: list[ExcludedNotice] = Field(default_factory=list)
    as_of: date | None = None  # 비교 기준일: 이 날짜 이전 공고·지표만 썼다
    notes: list[str] = Field(default_factory=list)  # 참고 (예: 유사 지역 확장을 못 한 이유)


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
    route_id: str | None = None
    direction: str | None = None
    board_stop_id: str | None = None
    alight_stop_id: str | None = None
    board_seq: int | None = None
    alight_seq: int | None = None
    distance_m: float | None = None  # 직선거리 후보만. 단위 m


class CommuteCard(CardBase):
    kind: Literal["commute"] = "commute"
    title: str = "함께 볼 단지"
    destination: str | None = None
    candidates: list[CommuteCandidate] = Field(default_factory=list)
    dropped_invalid: int = 0  # 검증에서 뺀 후보 수 (승차 순서 ≥ 하차 순서 등)
    childcare_facilities: dict[str, list[str]] | None = None  # 요청한 경우에만


Card = Annotated[
    NoticeChecklistCard | CompetitionCard | CommuteCard,
    Field(discriminator="kind"),
]
