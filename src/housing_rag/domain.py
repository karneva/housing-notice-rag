"""모든 모듈이 공유하는 도메인 타입과 도구 인터페이스.

이 파일은 적재(ingest), 저장·검색(store/retrieval), 분석(analytics), 에이전트(agent)
트랙 사이의 계약이다. 필드를 바꾸면 모든 트랙의 테스트를 다시 돌린다.

용어
- 공고(Notice): 하나의 분양 공고. 원공고와 정정공고는 같은 notice_id를 공유한다.
- 문서(Document): 공고에 딸린 PDF 한 건. 원공고 PDF와 정정공고 PDF는 별개 문서다.
- 공고 버전(notice version): 1 = 원공고, 정정공고가 게시될 때마다 1씩 증가.
- 청크 유효 범위: valid_from_version <= v < valid_to_version (valid_to_version=None이면 현재 유효).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol

# ---------------------------------------------------------------------------
# 적재: 수집·변경 감지
# ---------------------------------------------------------------------------


class DocumentKind(StrEnum):
    ORIGINAL = "original"  # 원공고
    CORRECTION = "correction"  # 정정공고


@dataclass(frozen=True)
class SourceDocument:
    """수집된 원본 PDF 한 건의 스냅샷 메타데이터."""

    notice_id: str
    document_id: str
    kind: DocumentKind
    source_url: str
    source_name: str  # 예: "청약홈", "LH"
    base_date: date  # 공고 기준일(공고일)
    collected_at: datetime
    checksum: str  # 원본 바이트의 sha256 hex
    path: str  # 스냅샷 저장 경로 (로컬 또는 hdfs://)
    corrects_document_id: str | None = None  # 정정공고일 때 정정 대상 문서


class ChangeKind(StrEnum):
    NEW = "new"
    CHANGED = "changed"
    UNCHANGED = "unchanged"


# ---------------------------------------------------------------------------
# 적재: 파싱·청킹
# ---------------------------------------------------------------------------


class BlockKind(StrEnum):
    TEXT = "text"
    TABLE = "table"


@dataclass(frozen=True)
class TableData:
    """행·열 제목이 붙은 표. cells[r][c]는 rows[r], columns[c]에 해당한다."""

    columns: tuple[str, ...]
    rows: tuple[str, ...]
    cells: tuple[tuple[str, ...], ...]
    caption: str = ""
    row_header_label: str = ""  # 왼쪽 위 모서리 칸 (예: "구분"). 행 제목 열의 이름


@dataclass(frozen=True)
class ParsedBlock:
    """파서가 PDF에서 뽑아낸 조항 또는 표 하나."""

    document_id: str
    page: int  # 1부터 시작하는 원문 페이지
    kind: BlockKind
    item_no: str  # 조항·항목 번호. 예: "3.2", "Ⅳ-1". 없으면 ""
    heading: str
    text: str  # 표는 검색용으로 직렬화한 텍스트
    table: TableData | None = None
    end_page: int | None = None  # 여러 페이지에 걸친 블록의 마지막 페이지. 한 페이지면 None


# Chunk.metadata 표준 키. 검색 필터(store)와 청킹(ingest)이 같은 키를 쓴다.
META_REGION = "region"  # 공고 지역 원문 (예: "세종특별자치시"). 검색은 앞부분 일치
META_SUPPLY_TYPES = "supply_types"  # 청크가 다루는 공급 유형 원문명, "|"로 구분. 모르면 키 없음


@dataclass(frozen=True)
class Chunk:
    """검색 단위. chunk_key는 (document_id, item_no, 순번)에서 결정적으로 만든다."""

    chunk_key: str
    notice_id: str
    document_id: str
    page: int
    item_no: str
    kind: BlockKind
    heading: str
    text: str
    content_hash: str  # 정규화한 text의 sha256 hex (중복 제거·변경 감지용)
    metadata: dict[str, str] = field(default_factory=dict)
    end_page: int | None = None  # 여러 페이지에 걸친 청크의 마지막 페이지


@dataclass(frozen=True)
class ChunkVersion:
    """유효 버전 범위가 붙은 청크. 정정공고는 바뀐 항목만 새 ChunkVersion을 만든다."""

    chunk: Chunk
    valid_from_version: int
    valid_to_version: int | None = None  # None = 현재 유효
    # 이 버전을 닫은 정정공고 문서. 삭제만 있는 정정공고도 재적용을 알아보게 한다.
    closed_by_document_id: str | None = None

    def is_valid_at(self, version: int) -> bool:
        if version < self.valid_from_version:
            return False
        return self.valid_to_version is None or version < self.valid_to_version


# ---------------------------------------------------------------------------
# 검색 결과·인용
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Citation:
    notice_id: str
    document_id: str
    notice_version: int  # 이 인용을 확인한 공고 버전 (보통 현재 게시된 최신 버전)
    page: int
    item_no: str
    quote: str
    end_page: int | None = None
    valid_from_version: int | None = None  # 이 문구가 유효해진 버전 (1=원공고, 2=첫 정정)
    document_kind: DocumentKind | None = None  # 인용 문구가 실린 문서가 원공고인지 정정공고인지


@dataclass(frozen=True)
class ScoredChunk:
    chunk: Chunk
    valid_from_version: int
    score: float
    source: str  # "vector" | "keyword" | "rrf"


# ---------------------------------------------------------------------------
# 에이전트: 질문 조건과 카드
# ---------------------------------------------------------------------------


class CardStatus(StrEnum):
    """계획서 5장의 카드별 상태 네 가지."""

    OK = "ok"  # 결과 있음
    EMPTY = "empty"  # 결과 없음
    NEEDS_INFO = "needs_info"  # 추가 정보 필요
    TEMPORARY_FAILURE = "temporary_failure"  # 일시적 조회 실패


@dataclass(frozen=True)
class QueryConditions:
    """질문에서 뽑은 조건. 비어 있는 값은 None/빈 튜플."""

    region: str | None = None  # 예: "세종"
    supply_types: tuple[str, ...] = ()  # 예: ("신혼부부 특별공급",)
    period_from: date | None = None
    period_to: date | None = None
    household_situations: tuple[str, ...] = ()  # 예: ("배우자 육아휴직",)
    commute_destination: str | None = None  # 예: "정부세종청사"
    wants_childcare: bool = False
    wants_competition: bool = False
    wants_commute: bool = False
    wants_similar_regions: bool = False
    # 질문이 가리킨 공고(단지)의 ID. 공고 이름 해석(NoticeResolver)이 게시본에서 찾은 것만 넣는다.
    # 값이 있으면 공고 근거 검색은 이 공고들 안에서만 찾는다.
    notice_ids: tuple[str, ...] = ()
    # 사용자가 이름으로 나란히 비교해 달라고 한 지역들 (예: ("세종", "대전")). 경쟁률 비교 질문에서
    # 경쟁률 단위(시도)로 서로 다른 지역이 2곳 이상일 때만 채운다. 질문에 나온 순서, 표준 지역명.
    # region은 호환을 위해 첫 지역이다. '비슷한 지역' 비교(wants_similar_regions)와는 다르다:
    # 이 지역들은 각각 따로 계산하고 유사 지역으로 넓히지 않는다.
    compare_regions: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# 공고 이름 해석: 질문의 단지·공고 이름 → 공고 ID
# ---------------------------------------------------------------------------


MATCHED_BY_NAME = "name"
MATCHED_BY_BLOCK = "block"
MATCHED_BY_ID = "notice_id"


class NoticeReferenceStatus(StrEnum):
    NONE = "none"  # 질문에 알아볼 수 있는 단지·공고 이름이 없다
    RESOLVED = "resolved"  # 게시본(서비스 데이터)에 있는 공고로 정했다
    NOT_INDEXED = "not_indexed"  # 이름은 알지만 그 공고가 서비스 데이터에 없다
    AMBIGUOUS = "ambiguous"  # 맞는 공고가 여럿이라 하나로 정하지 못했다


@dataclass(frozen=True)
class NoticeCandidate:
    """공고 목록(청약홈 모집공고 목록)의 공고 하나."""

    notice_id: str
    name: str  # 주택명 원문. 예: "세종스마트시티 엘 수자인(… L6블록, 꽃나루마을 16단지)"
    region: str | None = None  # 시도 키. 예: "세종"
    notice_date: date | None = None  # 모집공고일
    indexed: bool = False  # 서비스 게시본에 원문이 있는 공고인가


@dataclass(frozen=True)
class NoticeReference:
    """질문의 단지·공고 이름을 공고 목록에서 찾은 결과.

    candidates: RESOLVED면 검색할 게시 공고들, NOT_INDEXED면 이름이 맞은(게시본에 없는) 공고들,
        AMBIGUOUS면 게시본에 있는 후보들. NONE이면 비어 있다.
    search_text: 질문에서 단지 이름·블록 표기를 지운 글 (공고 안 근거 검색 질의). 질문 원문의
        일부이므로 로그·LLM 입력에 싣지 않는다.
    matched_by: 무엇으로 찾았나. MATCHED_BY_NAME(단지 이름), MATCHED_BY_BLOCK(이름 없이 'L11'
        같은 블록 표기만), MATCHED_BY_ID(공고번호). 블록 표기만으로 찾은 것은 약한 근거라서,
        에이전트는 조건 추출의 지역이 그 공고의 시도와 어긋나면 범위를 걸지 않는다.
    """

    status: NoticeReferenceStatus = NoticeReferenceStatus.NONE
    candidates: tuple[NoticeCandidate, ...] = ()
    search_text: str = ""
    matched_by: str = ""
    # NONE일 때 질문에 공고 이름 조각이나 영문 블록 표기가 하나라도 맞았는가('부산 에코델타시티
    # 청약 일정': 장소 낱말뿐이라 공고를 정하지 못했지만 단지를 말한 질문). 참이면 에이전트는 이
    # 질문을 지역 공고 목록 질문으로 보지 않는다(agent.graph.notice_list_mode). 결과의 정체성이
    # 아니라 같음 비교에서 뺀다.
    name_hint: bool = field(default=False, compare=False)

    @property
    def notice_ids(self) -> tuple[str, ...]:
        if self.status is not NoticeReferenceStatus.RESOLVED:
            return ()
        return tuple(c.notice_id for c in self.candidates)


# ---------------------------------------------------------------------------
# 경쟁률
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CompetitionRecord:
    """공급 유형·주택형 단위 접수 실적 한 줄 (API 원값)."""

    notice_id: str
    region: str
    notice_date: date
    supply_type: str  # 원문 기준 공급 유형명
    housing_type: str  # 주택형. 예: "084.9800A"
    supply_count: int | None  # 공급(모집) 세대수
    applicant_count: int | None  # 접수 건수
    aggregation_unit: str = "housing_type"  # 집계 단위. 다르면 비교에서 제외


@dataclass(frozen=True)
class NoticeCounts:
    """비교에 포함된 공고 하나의 공급·접수 합계 (카드 표시와 원값 대조용)."""

    supply: int
    applicants: int


@dataclass(frozen=True)
class RegionStats:
    """지역 지표 한 시점. 같은 지역에 기준일이 다른 여러 행이 있을 수 있다."""

    region: str
    ref_date: date  # 지표 기준일. 비교 기준일(as_of) 이전 것만 쓴다
    population: float | None = None
    households: float | None = None
    net_migration: float | None = None
    commute_accessibility: float | None = None


@dataclass(frozen=True)
class Exclusion:
    notice_id: str
    reason: str


@dataclass(frozen=True)
class CompetitionResult:
    regions: tuple[str, ...]  # 실제로 비교에 쓴 지역들
    expansion_reason: str | None  # 타 지역으로 넓힌 이유 (없으면 None)
    included_notice_ids: tuple[str, ...]
    total_supply: int
    total_applicants: int
    aggregate_ratio: float | None  # 총접수 ÷ 총공급. 계산 불가면 None
    per_notice_ratios: dict[str, float]
    exclusions: tuple[Exclusion, ...]
    sample_size: int  # 비교 가능 공고 수
    per_notice_counts: dict[str, NoticeCounts] = field(default_factory=dict)
    as_of: date | None = None  # 비교 기준일: 이 날짜 이전 공고·지표만 썼다
    notes: tuple[str, ...] = ()  # 화면에 보일 참고 (예: 유사 지역 확장을 못 한 이유)


# ---------------------------------------------------------------------------
# 통근
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RouteStop:
    route_id: str
    direction: str  # 방향 구분 (상행/하행 등)
    stop_id: str
    seq: int  # 노선 내 방문 순서. 순환 노선의 중복 정류장도 seq로 구분


@dataclass(frozen=True)
class CommuteOption:
    complex_id: str  # 단지 ID
    route_id: str
    direction: str
    board_stop_id: str
    alight_stop_id: str
    board_seq: int
    alight_seq: int
    distance_kind: str  # "route" (노선 경로) | "straight_line" (직선거리)
    distance_m: float | None = None  # 직선거리 후보의 거리(m). 화면에 "직선거리"로 표시
    # 화면 표시용 이름 (모르면 None). 경로의 정체성이 아니라서 같음 비교·해시에서 뺀다:
    # 이름이 없는 기준 구현(analytics.commute)과 이름을 채운 그래프 결과를 그대로 대조할 수 있다.
    route_no: str | None = field(default=None, compare=False)  # 노선 번호. 예: "B2", "661"
    board_stop_name: str | None = field(default=None, compare=False)  # 승차 정류장 이름
    alight_stop_name: str | None = field(default=None, compare=False)  # 하차 정류장 이름
    complex_name: str | None = field(default=None, compare=False)  # 단지 이름 (공고의 주택명)


@dataclass(frozen=True)
class CommuteResult:
    destination: str
    options: tuple[CommuteOption, ...]
    childcare_facilities: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # 직행 후보를 찾아본 단지 수 (통근 그래프에 있는 범위 안 단지). 후보가 없을 때 "몇 곳 중에서
    # 찾지 못했는지"를 밝히는 데 쓴다. 모르면 None. 결과의 정체성이 아니라 같음 비교에서 뺀다.
    complexes_checked: int | None = field(default=None, compare=False)


# ---------------------------------------------------------------------------
# 도구 인터페이스: 에이전트 트랙은 이 Protocol에만 의존한다
# ---------------------------------------------------------------------------


class ToolNeedsInfo(Exception):  # 오류가 아니라 '되물어야 함' 신호
    """질문만으로는 도구가 답할 수 없어 사용자에게 되물어야 할 때 도구가 올린다.

    에이전트는 이 예외를 일시적 실패가 아니라 CardStatus.NEEDS_INFO로 바꾼다.
    user_message는 화면에 그대로 보여도 되는 문장이어야 하고, 로그에는 남기지 않는다.
    """

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


class Embedder(Protocol):
    dimension: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class NoticeEvidenceTool(Protocol):
    """유효 버전 범위의 공고 근거를 찾는다."""

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]: ...


@dataclass(frozen=True)
class EvidenceQuery:
    """근거 검색 한 건 (search_evidence_batch).

    per_notice: 참이고 conditions.notice_ids가 여럿이면 공고마다 따로 순위를 매겨 공고당 k개씩
    notice_ids 순서(중복 제거)로 이어 붙인다. 결과는
        [c for n in notice_ids for c in search(query, replace(conditions, notice_ids=(n,)), k)]
    와 같다(한 공고가 근거를 독차지하지 않게). 거짓이거나 공고가 하나 이하면 search(query,
    conditions, k)와 같다.

    correction_box: 참이면 순위 검색이 아니라 conditions.notice_ids 공고들의 정정 안내 박스
    청크(변경전·변경후·섞인 내용, ingest.correction_notice.BOX_SECTIONS 중 안내 문구 말고)를
    공고·쪽·순서대로 k개까지 돌려준다. 정정 내용 자체를 물은 질문에만 쓴다: 변경전 문구는 평소
    검색에서 빠지고, 받은 쪽(agent.graph)이 '변경전(정정 전)'으로 표시해 싣는다. query는 쓰지 않고,
    notice_ids가 없으면 빈 결과다. 도구에 correction_box(notice_ids, k)가 없으면 빈 결과다.

    income_table: 참이면 순위 검색이 아니라 conditions.notice_ids 공고들의 가구원수별 소득 금액표
    청크(표 청크 중 소득 제목·월평균 문구, 'N인' 열, 금액 3개 이상)를 공고·쪽·순서대로 공고마다
    k개까지 돌려준다(현재 버전, 정정 박스의 변경전·섞인 내용 제외). 공고를 정한 소득 질문에만 쓴다:
    숫자뿐인 표 청크는 순위 검색에서 낱말 많은 비고 글에 밀린다. 받은 쪽(agent.graph)이 공급 유형·
    맞벌이 행으로 몇 개를 고른다. query는 쓰지 않고, notice_ids가 없으면 빈 결과다. 도구에
    income_table(notice_ids, k)가 없으면 빈 결과다. correction_box와 함께 참이면 안 된다.

    schedule: 참이면 순위 검색이 아니라 conditions.notice_ids 공고들의 청약 일정 표 청크(표 청크 중
    '접수'가 있고 '당첨자 발표' 바로 뒤에 날짜가 적힌 것)를 공고마다 가장 앞쪽(쪽·순서) k개까지
    공고·쪽·순서대로 돌려준다(현재 버전, 정정 박스의 변경전·섞인 내용 제외). 지역 공고 목록을 물은
    넓은 질문에만 쓴다(agent.graph.notice_list_mode): 공고마다 주요 일정을 임베딩 없이 결정적으로
    고른다. query는 쓰지 않고, notice_ids가 없으면 빈 결과다. 도구에 schedule(notice_ids, k)가
    없으면 빈 결과다. correction_box·income_table과 함께 참이면 안 된다.
    """

    query: str
    conditions: QueryConditions
    k: int = 5
    per_notice: bool = False
    correction_box: bool = False
    income_table: bool = False
    schedule: bool = False

    def __post_init__(self) -> None:
        if self.correction_box + self.income_table + self.schedule > 1:
            raise ValueError("correction_box·income_table·schedule은 함께 쓸 수 없다")

    @property
    def read_kind(self) -> str | None:
        """순위 검색이 아닌 읽기면 그 이름('correction_box' | 'income_table' | 'schedule')."""
        if self.correction_box:
            return "correction_box"
        if self.income_table:
            return "income_table"
        if self.schedule:
            return "schedule"
        return None


class BatchNoticeEvidenceTool(NoticeEvidenceTool, Protocol):
    """여러 검색을 한 번에: 질의 임베딩 요청 한 번, DB 연결 하나
    (store.retrieval.HybridNoticeSearch).

    결과는 queries와 같은 순서이고, 각 결과는 EvidenceQuery 설명의 search 결과와 같다.
    """

    def search_batch(self, queries: Sequence[EvidenceQuery]) -> list[list[Citation]]: ...


def search_evidence_batch(
    tool: NoticeEvidenceTool, queries: Sequence[EvidenceQuery]
) -> list[list[Citation]]:
    """도구에 search_batch가 있으면 그것을, 없으면(가짜 도구 등) search를 차례로 불러 같은 결과를
    만든다 (EvidenceQuery 설명의 정의 그대로)."""
    batch = getattr(tool, "search_batch", None)
    if callable(batch):
        return batch(queries)
    results: list[list[Citation]] = []
    for q in queries:
        notices = tuple(dict.fromkeys(q.conditions.notice_ids))
        if (name := q.read_kind) is not None:
            read = getattr(tool, name, None)
            results.append(list(read(notices, q.k)) if callable(read) and notices else [])
        elif q.per_notice and len(notices) > 1:
            results.append(
                [
                    c
                    for n in notices
                    for c in tool.search(q.query, replace(q.conditions, notice_ids=(n,)), q.k)
                ]
            )
        else:
            results.append(tool.search(q.query, q.conditions, q.k))
    return results


class NoticeResolver(Protocol):
    """질문의 단지·공고 이름을 공고 목록에서 결정적으로 찾는다 (LLM 없음).

    질문 원문은 로그에 남기지 않는다. 목록을 읽지 못하면 예외를 올린다(에이전트는 이름 해석
    없이 계속한다).
    """

    def resolve(self, question: str) -> NoticeReference: ...


class CompetitionTool(Protocol):
    def compare(self, conditions: QueryConditions) -> CompetitionResult: ...


class CommuteTool(Protocol):
    def recommend(self, conditions: QueryConditions) -> CommuteResult: ...


class DataVersionTool(Protocol):
    """응답에 표시할 데이터 기준일 (마지막으로 게시된 배치의 기준). 게시본이 없으면 None."""

    def data_as_of(self) -> date | None: ...
