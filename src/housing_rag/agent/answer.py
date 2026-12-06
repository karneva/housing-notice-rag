"""답변 생성 계층: 검증된 카드 → 근거 번호가 달린 한국어 답변 (스트리밍·구조화 출력·검증).

흐름
    cards(검증 통과) ─ build_answer_input ─→ AnswerInput(번호 붙인 근거 sources + 카드 상태)
        ─ AnswerComposer.stream (LLM, 구조화 출력 JSON을 토막으로) ─→ DraftDelta… DraftDone
        ─ compose_answer: 토막을 화면용 글로 바꿔 흘려보내고(on_delta), 끝나면 파싱·검증
        ─→ ComposedAnswer(source="llm")  또는  카드만으로 만든 대체 답변(source="fallback", reason)

원칙
- LLM 입력은 검증을 통과한 카드뿐이다. 질문 원문은 보내지 않는다(카드에 이미 조건이 반영됨).
- LLM 입력 근거는 질문의 초점(AnswerFocus)에 맞춰 줄인다(trim_prompt_sources): 공고별 경쟁률 줄,
  정정을 묻지 않은 질문의 정정 이력, 경쟁률을 물은 질문의 일반 공고 근거 일부, 공고 내용을 묻지
  않은 질문(통근만·경쟁률만 물음)의 공고 근거 전부. 근거 번호와 화면 인용 칩·대체 답변은
  그대로다. 답변 길이가 지연의 거의 전부라(출력 토큰 비례) 지시문은 물은 것만 3~7문장으로 쓰게
  한다.
- 출력은 JSON 스키마(AnswerDraft)로 받는다: 문장마다 section·text·citations(근거 번호).
  화면용 글은 render_draft가 만든다: "■ 섹션" 줄 + "문장 [1][2]" 줄 + "■ 추가로 필요한 정보".
  스트리밍 중에도 같은 함수로 부분 JSON을 그려서 앞부분이 바뀌지 않는다(덧붙이기만 한다).
- 검증(validate_draft)을 통과하지 못하면 LLM 글을 버리고 카드만으로 만든 대체 답변을 낸다.
  스트리밍으로 이미 보낸 글은 '검증 전 초안'이고 answer_final이 그것을 바꾼다(화면이 교체).
  검증 항목:
    · 모든 문장에 근거 번호가 있고(uncited_sentence), 번호가 근거 목록에 있다(unknown_citation)
    · 숫자가 든 문장은 근거가 있고(uncited_number), 그 숫자가 인용한 근거 글에 그대로 있다
      (ungrounded_number). 새로 계산한 숫자(예: 일반공급과 특별공급을 더한 경쟁률)는 근거 글에
      없으므로 여기서 걸린다. 소수는 값이 같아야 하고, 조각 비교는 날짜 모양에만 허용한다.
    · 경쟁률 문장의 공급 계열·범위 이름이 인용한 근거와 맞고(family_mislabel), 여러 계열을
      함께 쓰면 각각 밝히며(unlabeled_family_mix), 합친·평균 값으로 서술하지 않는다
      (family_combined)
    · 범위 합계 근거(비교 기간이 있는 competition 근거)로 경쟁률을 말하는 문장은 그 범위의
      비교 기간 시작·끝 연월을 밝힌다(missing_period). 같은 근거를 인용한 다른 문장에 밝혀도
      된다. 대체 답변은 근거 글(비교 기간 포함)을 그대로 옮기므로 통과한다
    · 경쟁률 카드가 있으면 카드 수치로 만든 '경쟁률 비교 요약' 근거(_lead_lines,
      근거 목록 맨 끝)를 싣는다. 같은 계열에서 고른 유형을 둘 이상 비교한 질문이면(카드에
      '<계열> 합계(요청 유형)'이 있음) 첫 문장이 그중 한 범위의 경쟁률을, 첫 (범위 수 + 2)문장이
      범위마다의 경쟁률을 그 근거와 함께 말해야 한다(missing_competition_lead). 대체 답변은
      비교 요약 문장으로 시작한다
    · 자격·당첨 가능성 판정 표현이 없다(eligibility_judgment, agent.judgment가 절 단위로 판정).
      정규식 검사를 다 통과한 초안만 LLM 2차 검사(agent.guard.JudgmentGuard)를 한 번 더 받는다:
      판정 문장이 있으면 같은 코드 eligibility_judgment, 검사 실패는 fail mode에 따라
      judgment_guard_unavailable(closed, 기본) 또는 통과(open)
    · 정정 근거가 있으면 '정정' 표시가 있고, 정정공고 문구·정정 이력을 인용한 근거마다 그
      근거를 인용한 문장 하나는 '정정'을 밝힌다(missing_correction_label). 정정이 없다고 쓰지
      않는다(correction_denied). 공고 근거를 뺀 질문(통근만·경쟁률만)은 인용한 근거에 정정이
      있을 때만 '정정' 표시를 요구한다
    · 빠진 정보(needs_info·일시 실패·결과 없음 카드)가 있으면 missing_info가 비어 있지 않다
      (missing_info_absent)
    · 그 밖에 빈 답변·근거 없음, 비율 표기, 통근 내부 ID 노출, 변경전 값 표시, 정정으로 바뀐 값
      표시, 첫머리 문장(기간 밖·못 찾음·확인 항목·물은 값·통근·범위 밖) 범주의 코드가 있다.
      전체 코드 목록은 validate_draft docstring에 있다
  REPAIRABLE에 든 코드(정정 표시·첫머리 문장 누락)는 LLM 글을 버리지 않고 결정적으로 고쳐 쓴
  뒤(repair_*) 다시 검증한다. 나머지 코드는 대체 답변으로 간다.
- 프롬프트 캐시: 고정 지시문을 developer 메시지 맨 앞에 두고 그 끝에 명시적 캐시 지점을 둔다
  (gpt-5.6 이후 모델). GPT-6.2부터 top-level instructions는 input 뒤에 붙고 캐시되지 않는다
  (https://developers.openai.com/api/docs/guides/prompt-caching, 2026-12-05 확인).
  가변 부분(카드 JSON)은 그 뒤 user 메시지라 캐시 쓰기(입력 단가의 1.25배)를 만들지 않는다.
- 사용량(토큰·캐시·지연·$)은 llm.usage.UsageMeter에 operation="answer"로 기록한다.
  질문·프롬프트·답변 원문은 로그에 남기지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, Field, ValidationError

from housing_rag.agent.cards import (
    Card,
    CommuteCandidate,
    CommuteCard,
    CompetitionCard,
    EvidenceItem,
    ListedNotice,
    NoticeChecklistCard,
    direction_label,
)
from housing_rag.agent.conditions import (
    ASKED_TERM_SOURCE,
    OUT_OF_SCOPE_TOPICS,
    OUT_OF_SCOPE_WORDS,
    SUPPLY_TYPE_KEYWORDS,
    is_situation_line,
    uncovered_topics,
)
from housing_rag.agent.judgment import is_judgment
from housing_rag.analytics.competition import (
    REQUESTED_TOTAL_MARK,
    month_span,
    split_region_only_label,
)
from housing_rag.domain import CardStatus, DocumentKind
from housing_rag.llm.openai_responses import final_text as _final_text
from housing_rag.llm.openai_responses import supports_explicit_cache
from housing_rag.regions import CITIES, PROVINCES

if TYPE_CHECKING:
    from housing_rag.agent.guard import GuardReport, JudgmentGuard
    from housing_rag.llm.settings import LLMSettings
    from housing_rag.llm.usage import UsageMeter

_log = logging.getLogger(__name__)

GUARD_UNAVAILABLE_PROBLEM = "judgment_guard_unavailable"  # = agent.guard.UNAVAILABLE_PROBLEM

DISCLAIMER = (
    "자격 판정이 아니라 확인 항목 안내입니다. 최종 확인은 공고 원문과 사업주체 안내를 따르세요."
)

Section = Literal["요약", "확인 항목", "소득·증빙", "정정", "경쟁률", "통근", "기타"]
SECTION_ORDER: tuple[str, ...] = (
    "요약",
    "확인 항목",
    "소득·증빙",
    "정정",
    "경쟁률",
    "통근",
    "기타",
)
MISSING_HEADING = "추가로 필요한 정보"
# LLM에 넘기는 원문 인용 길이 상한(자). 화면 칩은 카드의 전체 인용을 쓴다. 질문한 공고 안 검색은
# 청크(최대 약 800자)를 거의 통째로 싣는다(store.retrieval scoped_quote_chars): 표의 값은 열 제목
# 뒤에 오기 때문이다. 일반 검색 인용은 400자라 이 상한에 닿지 않는다.
QUOTE_LIMIT = 1000
MAX_COMMUTE_SOURCES = 8
MAX_EXCLUSIONS_IN_SOURCE = 10
# 답변 출력 토큰 상한 기본값. 짧은 지시문(규칙 9)에서 관측 최대 약 490토큰의 2배쯤이다(gpt-6.2-sol
# low는 추론 토큰 0). 생성 시간 ≈ 0.6초 + 0.011초 × 출력 토큰이라 평균 지연은 지시문이 정하고,
# 이 값은 폭주한 생성의 비용·꼬리만 끊는다.
DEFAULT_ANSWER_MAX_OUTPUT_TOKENS = 1000

# 사용자 화면에 보일 대체 사유 문구 (사유 코드 → 문장). 코드는 로그·응답에 그대로 싣는다.
FALLBACK_MESSAGES: dict[str, str] = {
    "no_sources": "답변에 쓸 확인된 근거가 없어 카드 내용만 안내합니다.",
    "timeout": "답변 생성이 시간 안에 끝나지 않아 카드의 근거만 정리했습니다.",
    "overloaded": "답변 생성 요청이 몰려 카드의 근거만 정리했습니다.",
    "refusal": "답변 생성이 거절되어 카드의 근거만 정리했습니다.",
    "validation_failed": "생성된 답변이 근거 검증을 통과하지 못해 카드의 근거만 정리했습니다.",
    "daily_budget": "오늘 사용량 한도에 도달해 카드의 근거만 정리했습니다.",
    "budget_unavailable": "사용량을 확인하지 못해 카드의 근거만 정리했습니다.",
    # 범위 밖 주제만 물었고(AnswerInput.scope_only) 답할 근거(공고·경쟁률·통근)가 없다: LLM 없이
    # 서비스 범위를 안내한 결정적 답. 대체 답변의 일반 안내 줄로는 쓰지 않는다(그 답은 범위 밖
    # 문장으로 시작한다).
    "out_of_scope": "청약 공고가 다루지 않는 주제라 서비스 범위를 안내했습니다.",
}
SCOPE_ONLY_REASON = "out_of_scope"
DEFAULT_FALLBACK_MESSAGE = "답변을 생성하지 못해 카드의 근거만 정리했습니다."
# 공고 근거 카드의 error_type: 질문한 단지 공고가 서비스 데이터에 없다(agent.graph). 대체 답변은
# 일반 안내 대신 이 카드의 안내를 첫 줄로 쓴다.
NOTICE_NOT_INDEXED = "notice_not_indexed"
# 그 카드의 안내 = 사실 문장(not_indexed_fact) + 이 문장. 사실 문장은 '공고 목록 대조' 근거
# (kind=data)로 실려 답 문장이 인용한다: 이름 해석기가 청약홈 공고 목록과 게시본을 대조한 결과다.
NOT_INDEXED_POLICY = "그래서 원문 근거를 드릴 수 없고, 다른 공고의 문구로 대신 답하지 않습니다."
CATALOG_CHECK_TITLE = "공고 목록 대조"
# 공고를 정한 소득 질문에서 읽은 가구원수별 소득 금액표 근거의 주제 (agent.graph가 싣는다).
# 이 근거를 인용한 문장은 사용자 소득과 표 금액을 견주지 않는다(validate_draft의 income_compares).
INCOME_TABLE_TOPIC = "소득 기준표"
# 공고를 정하지 않은 자격·소득 질문의 다음 할 일 (카드 to_confirm). 예시 공고의 금액표는 싣지
# 않는다: 공고마다 비율·금액·기준 연도가 달라 '내 공고 기준'으로 오해하기 쉽다.
INCOME_TABLE_NEXT_STEP = (
    "공고(단지)를 알려 주시면 그 공고의 가구원수별 소득 금액표를 원문대로 안내합니다."
)
# 지역 공고 목록을 물은 넓은 질문(agent.graph.notice_list_mode, 카드 listed_notices). 목록은
# '공고 목록' data 근거(청약홈 모집공고 목록에서 나온 결정적 글)로 싣고, 공고별 주요 일정은 주제
# SCHEDULE_TOPIC의 공고 근거(원문 일정 표)다. 질문 꼴은 LIST_FORM(규칙 15, missing_list_lead).
NOTICE_LIST_TITLE = "공고 목록"
LIST_FORM = "list"
SCHEDULE_TOPIC = "청약 접수 일정"
# 목록 안내의 마지막 고정 문장 (notice_list_summary): 날짜로 접수 예정·마감·진행 중을 판단하지
# 않는다는 안내. 숫자가 없어 숫자 검증과 겹치지 않는다. 카드 listed_summary → '공고 목록' 근거
# 글(LLM 입력)과 대체 답변이 같은 문장을 쓴다.
LIST_STATUS_NOTE = (
    "이 목록은 지금 접수할 수 있는지를 판단하지 않으니, 공고별 접수일을 원문에서 확인해 주세요."
)
# 목록 질문에서 목록 공고 ID를 말한 문장이 다른 공고의 일정 근거를 인용했다 (repair_list_schedule)
LIST_SCHEDULE_MISMATCH = "list_schedule_mismatch"
# 목록 질문의 답변에 고정 안내 문장(LIST_STATUS_NOTE)이 없다 (repair_list_status_note)
LIST_STATUS_NOTE_MISSING = "list_status_note_missing"
# 공고 근거 카드가 결과 없음·되묻기일 때 그 안내를 옮긴 근거 (build_answer_input)
EVIDENCE_RESULT_TITLE = "공고 근거 검색 결과"
NOT_INDEXED_NEXT_STEP = (
    "이 공고의 내용은 청약홈(applyhome.co.kr)의 모집공고 원문에서 직접 확인하세요. 다른 단지를 "
    "물으신 거라면 단지 이름(블록·단지 번호 포함)을 다시 알려 주세요."
)


_MONTH_DAYS = 365.25 / 12


def window_span(start: date, end: date) -> str:
    """게시 공고의 공고일 범위 → '최근 1년(2025.12.05 ~ 2026.12.04)'.

    개월 수는 기간 길이에서 센다(코드에 박지 않는다). 12의 배수면 '년', 한 달이 안 되면 날짜만.
    """
    dates = f"{start:%Y.%m.%d} ~ {end:%Y.%m.%d}"
    months = round(((end - start).days + 1) / _MONTH_DAYS)
    if months < 1:
        return dates
    span = f"최근 {months // 12}년" if months % 12 == 0 else f"최근 {months}개월"
    return f"{span}({dates})"


def not_indexed_fact(
    labels: str,
    window: tuple[date, date] | None = None,
    notice_dates: Sequence[date | None] = (),
) -> str:
    """질문한 단지 공고가 게시본에 없다는 사실 문장 (labels: 공고 이름·ID·공고일 목록).

    window: 게시 공고의 공고일 범위(이름 해석기의 indexed_window). 있으면 왜 없는지를 그 기간으로
    밝힌다. 후보 공고일(notice_dates)이 모두 기간 앞이면 '그보다 앞선 공고', 모두 기간 안이면
    '기간 안이지만 수집·검증하지 못함', 모두 기간 뒤면 '아직 담지 못함', 섞였거나 모르면 기간만.
    공고일에서 모집 중인지 같은 추론은 하지 않는다. '데이터에 없습니다'는 늘 쓴다(평가가 본다).
    """
    subject = labels or "단지의 공고"
    if window is None:
        return (
            f"질문하신 {subject} 원문은 청약홈 모집공고 목록에는 있지만 이 서비스 데이터에 "
            "없습니다."
        )
    start, end = window
    head = f"질문하신 {subject} 원문은 이 서비스 데이터에 없습니다."
    span = window_span(start, end)
    known = [d for d in notice_dates if d is not None]
    whole = bool(known) and len(known) == len(notice_dates)
    if whole and all(d < start for d in known):
        return (
            f"{head} 이 서비스는 {span} 모집공고 원문만 담고 있어 그보다 앞선 공고는 원문 근거로 "
            "답할 수 없습니다."
        )
    if whole and all(start <= d <= end for d in known):
        return (
            f"{head} 공고일은 이 서비스의 데이터 기간인 {span} 안이지만 원문을 수집·검증하지 "
            "못했습니다."
        )
    if whole and all(d > end for d in known):
        return (
            f"{head} 이 서비스는 {span} 모집공고 원문을 담고 있어 그 뒤에 나온 공고는 아직 담지 "
            "못했습니다."
        )
    return f"{head} 이 서비스는 {span} 모집공고 원문을 담고 있습니다."


def not_indexed_message(
    labels: str,
    window: tuple[date, date] | None = None,
    notice_dates: Sequence[date | None] = (),
) -> str:
    """공고 근거 카드의 안내 (사실 문장 + 대신 답하지 않는다는 문장)."""
    return f"{not_indexed_fact(labels, window, notice_dates)} {NOT_INDEXED_POLICY}"


# 질문이 조회 기간으로 말한 연도·기간이 데이터 기간 밖일 때의 결정적 근거·첫 문장 (period_gap)
PERIOD_CHECK_TITLE = "데이터 기간 안내"
# 게시 공고의 공고일 범위(이름 해석기의 indexed_window)를 모를 때 쓰는 데이터 기간: 데이터
# 기준일부터 거슬러 이 개월 수 (deploy.retention.DEFAULT_WINDOW_MONTHS와 같은 값. agent가
# deploy를 들이지 않게 따로 둔다).
FALLBACK_DATA_WINDOW_MONTHS = 12
# 기간 밖 첫 문장으로 치는 말 ('데이터 기간 … 밖', '아직 데이터에 없습니다', '기록은 없습니다')
PERIOD_LEAD = re.compile(
    r"데이터\s*기간|데이터에\s*(?:는\s*)?(?:아직\s*)?없|아직\s*없|기록(?:은|이)?\s*(?:아직\s*)?없"
    r"|기간\s*밖|범위\s*밖"
)


@dataclass(frozen=True)
class PeriodGap:
    """질문이 물은 기간이 데이터 기간 밖이다. kind: 'future'(데이터 끝 뒤) | 'past'(데이터 시작 앞).

    line은 그 사실을 밝히는 결정적 문장이고, '데이터 기간 안내' 근거 글에 그대로 실린다(숫자 검증을
    통과한다)."""

    kind: Literal["future", "past"]
    line: str


def _months_before(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    month += 1
    last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)).day
    return date(year, month, min(day.day, last))


def fallback_data_window(as_of: date | None) -> tuple[date, date] | None:
    """데이터 기준일 기준 최근 FALLBACK_DATA_WINDOW_MONTHS개월 (기준일 포함).

    기준일을 모르면 None."""
    if as_of is None:
        return None
    return _months_before(as_of, FALLBACK_DATA_WINDOW_MONTHS) + timedelta(days=1), as_of


def period_label(start: date | None, end: date | None) -> str:
    """질문 기간 → 글에 쓰는 이름. 한 해 '2019년', 한 달 '2024년 3월', 여러 해 '2019~2020년',
    한쪽만 '2027.01.01 이후'·'2024.12.31 이전', 그 밖 '2024.03.01 ~ 2024.05.31'."""
    if start is not None and end is not None:
        whole_years = (start.month, start.day) == (1, 1) and (end.month, end.day) == (12, 31)
        if whole_years:
            if start.year == end.year:
                return f"{start.year}년"
            return f"{start.year}~{end.year}년"
        month_end = _months_before(date(end.year, end.month, 1), -1) - timedelta(days=1)
        one_month = (start.year, start.month) == (end.year, end.month)
        if one_month and start.day == 1 and end == month_end:
            return f"{start.year}년 {start.month}월"
        return f"{start:%Y.%m.%d} ~ {end:%Y.%m.%d}"
    if start is not None:
        return f"{start:%Y.%m.%d} 이후"
    if end is not None:
        return f"{end:%Y.%m.%d} 이전"
    return "질문하신 기간"


def period_gap(
    asked: tuple[date | None, date | None] | None,
    window: tuple[date, date] | None,
    as_of: date | None,
    *,
    competition: bool,
) -> PeriodGap | None:
    """질문이 조회 기간으로 말한 기간(conditions.asked_query_period)이 데이터 기간과 겹치지 않는가.

    - 경쟁률을 물었으면(competition): 기간이 데이터 기준일(없으면 공고 데이터 끝) 뒤일 때만.
      '2027년 경쟁률 기록은 아직 데이터에 없습니다(데이터는 2026.12.04까지).' 경쟁률 기록은 공고
      원문보다 오래전부터 있어(조회 기간이 따로 있다) 지난 기간은 경쟁률 카드의 '조회 기간 … 0건'
      사실에 맡기고 걸지 않는다.
    - 그 밖(공고를 물음): 데이터 기간은 게시 공고의 공고일 범위(window, 이름 해석기의
      indexed_window), 모르면 데이터 기준일 기준 최근 FALLBACK_DATA_WINDOW_MONTHS개월. 기간이
      그 뒤면 '아직 데이터에 없습니다', 그 앞이면 '데이터 기간 밖이라 원문 근거로 답할 수
      없습니다'.
    기간이 한쪽만 열려 있으면 닫힌 쪽으로만 본다. 데이터 기간을 모르거나 겹치면 None. 문장은 질문
    기간과 데이터 기간이 겹치지 않는다는 사실만 말하므로, 걸리지 말아야 할 질문에 걸려도 사실과
    어긋나지 않는다(맞지 않는 첫 문장이 하나 붙을 뿐 답은 버리지 않는다).
    """
    if asked is None:
        return None
    start_q, end_q = asked
    if start_q is None and end_q is None:
        return None
    label = period_label(start_q, end_q)
    if competition:
        end = as_of or (window[1] if window is not None else None)
        if end is None or start_q is None or start_q <= end:
            return None
        return PeriodGap(
            "future", f"{label} 경쟁률 기록은 아직 데이터에 없습니다(데이터는 {end:%Y.%m.%d}까지)."
        )
    bounds = window or fallback_data_window(as_of)
    if bounds is None:
        return None
    start, end = bounds
    span = window_span(start, end)
    if start_q is not None and start_q > end:
        return PeriodGap(
            "future",
            f"{label} 공고는 이 서비스의 데이터 기간인 {span} 뒤라 아직 데이터에 없습니다.",
        )
    if end_q is not None and end_q < start:
        return PeriodGap(
            "past",
            f"{label} 공고는 이 서비스의 데이터 기간인 {span} 밖이라 데이터에 없고, 원문 근거로 "
            "답할 수 없습니다.",
        )
    return None


def period_check_source(sid: int, gap: PeriodGap) -> AnswerCitation:
    """기간 밖 질문의 '데이터 기간 안내' 근거 (결정적, kind=data). 기간 밖 첫 문장이 인용한다."""
    return AnswerCitation(
        id=sid, kind="data", title=PERIOD_CHECK_TITLE, text=f"{PERIOD_CHECK_TITLE} | {gap.line}"
    )


# 청약 공고가 다루지 않는 주제(conditions.OUT_OF_SCOPE_TOPICS)를 물었을 때의 결정적 근거·문장
SCOPE_CHECK_TITLE = "서비스 범위"
SCOPE_SERVICE_TEXT = "이 서비스는 청약 모집·정정공고 원문, 경쟁률, 통근 경로를 안내합니다."
SCOPE_NEXT_STEP = (
    "청약 일정·신청 자격·공급 세대수·분양가처럼 공고에 적힌 내용을 물어 주시면 원문 근거로 "
    "안내합니다."
)
# 범위 밖 주제를 밝힌 문장 ('다루지 않·제공하지 않'). 주제 낱말(OUT_OF_SCOPE_WORDS)도 함께 본다.
SCOPE_LEAD = re.compile(r"다루지\s*않|제공하지\s*않|안내하지\s*않")


def scope_lead_sentence(topics: Sequence[str]) -> str:
    """'관리비 금액은 청약 공고가 다루지 않는 정보라 이 서비스에서는 제공하지 않습니다.'"""
    subject = _topic_subject(", ".join(topics))
    return f"{subject} 청약 공고가 다루지 않는 정보라 이 서비스에서는 제공하지 않습니다."


def scope_check_source(sid: int, topics: Sequence[str]) -> AnswerCitation:
    """범위 밖 주제의 '서비스 범위' 근거 (결정적, kind=data). 범위 밖 첫 문장이 인용한다."""
    return AnswerCitation(
        id=sid,
        kind="data",
        title=SCOPE_CHECK_TITLE,
        text=(
            f"{SCOPE_CHECK_TITLE} | {SCOPE_SERVICE_TEXT} 질문이 물은 "
            f"{_topic_subject(', '.join(topics))} 청약 공고가 다루지 않는 정보입니다."
        ),
    )


# --- 지역 공고 목록 (넓은 질문, 규칙 15) ---------------------------------------------------


def notice_list_summary(
    where: str,
    total: int,
    shown: int,
    window: tuple[date, date] | None = None,
    requested: str | None = None,
) -> list[str]:
    """목록 안내 문장들 (카드 listed_summary). 첫 문장이 답의 첫 문장이다(규칙 15).

    where: 목록 지역 표시(시도 키, 지역이 없으면 '전국'). window: 게시 공고의 공고일 범위(이름
    해석기의 indexed_window, 모르면 None). requested: 시 단위로 물었으면 그 시('청주'): 목록은
    시도 단위라 시도 전체임을 밝힌다. 공고일에서 접수 예정·마감 같은 추론은 하지 않는다.
    """
    span = f"(공고일 {window[0]:%Y.%m.%d} ~ {window[1]:%Y.%m.%d})" if window else ""
    lines = [f"{where}에서 이 서비스 데이터{span}에 있는 분양 공고는 {total}건입니다."]
    if requested:
        lines.append(
            f"공고 목록은 시도 단위로만 찾을 수 있어 {where} 전체 공고입니다"
            f"(요청 지역: {requested})."
        )
    if total > shown:
        lines.append(
            f"아래는 모집공고일이 최근인 {shown}건이고, 나머지 {total - shown}건은 단지 이름이나 "
            "공고번호로 물어 주시면 안내합니다."
        )
    lines.append(LIST_STATUS_NOTE)
    return lines


def _listed_label(n: ListedNotice) -> str:
    when = f", 모집공고일 {n.notice_date:%Y.%m.%d}" if n.notice_date is not None else ""
    return f"{n.name} (공고 {n.notice_id}{when})"


def listed_notice_line(n: ListedNotice) -> str:
    """목록 공고 하나의 결정적 문장 ('<주택명>: 공고 <ID>, 모집공고일 <날짜>.')."""
    when = f", 모집공고일 {n.notice_date:%Y.%m.%d}" if n.notice_date is not None else ""
    return f"{n.name}: 공고 {n.notice_id}{when}."


def notice_list_text(card: NoticeChecklistCard) -> str:
    """'공고 목록' data 근거 글: 목록 안내 문장 + 공고마다 주택명·공고번호·모집공고일."""
    listed = "; ".join(_listed_label(n) for n in card.listed_notices)
    return f"{NOTICE_LIST_TITLE} | {' '.join(card.listed_summary)} 목록: {listed}"


# 일정 표 칸 ('키: 값'). 값은 다음 칸 구분(' | ')까지다. 근거 글은 줄바꿈을 공백으로 편 글이다.
# 날짜 칸 값: 'YYYY.MM.DD' + 마침표·요일 괄호 ('2026.12.07.(월)')
_SCHEDULE_DATE = re.compile(
    r"20\d{2}\s*[.\-]\s*\d{1,2}\s*[.\-]\s*\d{1,2}\.?(?:\s*\([^()|]{1,8}\))?"
)
_SCHEDULE_VALUE_LIMIT = 40  # 이보다 긴 값(안내 글이 붙은 칸)은 날짜 부분만 옮긴다
# (칸 종류, 키 패턴) — 특별공급 접수일, 일반공급 1순위 접수일, 당첨자 발표일 순서로 옮긴다
_SCHEDULE_KEYS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("special", re.compile(r"특별\s*공급")),
    ("first", re.compile(r"1\s*순위")),
    ("announce", re.compile(r"당첨자\s*발표")),
)
# 특별공급·1순위 칸으로 치지 않는 키 (그 유형의 당첨자 발표·계약·서류 칸)
_NOT_RECEIPT_KEY = re.compile(r"당첨|계약|서류")


def schedule_cells(text: str) -> list[str]:
    """일정 표 글('키: 값 | 키: 값')에서 특별공급·1순위 접수·당첨자 발표 칸을 원문 그대로 뽑는다.

    칸마다 처음 나온, 값에 날짜(YYYY.MM.DD)가 있는 칸 하나씩 '키 값' 꼴로(콜론만 뺀다) 특별공급 →
    1순위 → 당첨자 발표 순서다. 값이 길면(안내 글이 붙은 칸) 날짜 부분만 옮긴다. 근거 글의 글자를
    바꾸지 않으므로 숫자 검증을 통과한다. 칸이 없으면 빈 목록. 열 이름('열: …')은 값에 날짜가 없어
    걸리지 않는다. 날짜에서 접수 예정·마감은 추론하지 않는다.
    """
    found: dict[str, str] = {}
    for cell in " ".join(text.split()).split(" | "):
        key, sep, value = cell.partition(":")
        key, value = key.strip(), value.strip()
        date_match = _SCHEDULE_DATE.search(value)
        if not sep or not key or date_match is None:
            continue
        if len(value) > _SCHEDULE_VALUE_LIMIT:
            value = date_match.group(0)
        for kind, pattern in _SCHEDULE_KEYS:
            if kind in found or not pattern.search(key):
                continue
            if kind != "announce" and _NOT_RECEIPT_KEY.search(key):
                continue
            found[kind] = f"{key} {value}"
            break
    return [found[kind] for kind, _ in _SCHEDULE_KEYS if kind in found]


# ---------------------------------------------------------------------------
# 근거(인용) 목록과 LLM 입력
# ---------------------------------------------------------------------------

SourceKind = Literal["notice", "correction", "competition", "competition_note", "commute", "data"]


class AnswerCitation(BaseModel):
    """답변의 [n]이 가리키는 근거 하나. 화면의 인용 칩이 펼쳐 보이는 내용이다."""

    id: int
    kind: SourceKind
    title: str  # 칩 펼침 머리글. 예: "공고 2025000123 · v2 · 7쪽 · Ⅲ-2"
    text: str  # LLM에 넘긴 근거 글 (숫자 검증 기준)
    # 공고 근거(kind="notice")일 때만
    topic: str | None = None
    notice_id: str | None = None
    notice_version: int | None = None
    page_label: str | None = None
    item_no: str | None = None
    quote: str | None = None  # 전체 원문 인용
    document_kind: DocumentKind | None = None
    applied_version_label: str | None = None
    section_label: str | None = None
    # 정정 안내 박스 구역 (ingest.correction_notice: 'correction_before' 등, 박스 밖이면 None).
    # 변경전·섞인 내용(is_before_source)을 인용한 문장은 '변경전·정정 전'을 밝혀야 한다.
    section: str | None = None
    # 정정으로 바뀐 값을 담은 문구면 그 표시 (cards.EvidenceItem.correction_change)
    correction_change: str | None = None
    # 경쟁률 근거(kind="competition")일 때: 비교 범위 이름과 공급 계열(일반공급·특별공급)
    scope: str | None = None
    supply_family: str | None = None
    # 지역 비교 질문의 경쟁률 근거면 그 근거의 지역 (cards.CompetitionGroupItem.compare_region).
    # 같은 범위 이름이 지역마다 있으므로 값과 지역을 이 필드로 맞춰 본다(ratio_mislabel).
    compare_region: str | None = None
    # 범위 합계 근거일 때: 실제 비교한 공고의 기간. 예: "비교 기간: 2023.12 ~ 2026.10 (공고 12건)".
    # 이 근거로 경쟁률을 말하는 문장은 이 기간을 함께 밝혀야 한다(missing_period).
    period_label: str | None = None


@dataclass(frozen=True)
class CardStatusNote:
    """LLM과 대체 답변에 넘기는 카드 상태 (근거가 아닌 안내)."""

    kind: str
    title: str
    status: CardStatus
    message: str | None
    to_confirm: tuple[str, ...] = ()
    error_type: str | None = None


@dataclass(frozen=True)
class LeadRequirement:
    """경쟁률을 물은 답변의 첫 문장들이 직접 밝혀야 하는 범위 하나 (missing_competition_lead).

    label: 범위 이름(넓힌 범위·유형 이름). 요청 지역만의 값도 이 이름으로 부른다.
    ids: 이 범위 수치를 담은 범위 합계 근거(범위, 그 범위의 요청 지역만 값). '경쟁률 비교 요약'
        근거는 숫자 근거가 아니라서 넣지 않는다.
    values: 이 범위의 종합 경쟁률(소수 둘째 자리 표기 값). 요청 지역만 값과 유사 지역까지 넓힌
        값이 둘 다 있으면 첫머리에서 둘 다 밝혀야 한다.
    region: 지역 비교면 이 값의 지역. 첫머리 문장은 이 값을 그 지역 이름으로(또는 이름 없이)
        말해야 한다. 지역 비교가 아니면 None.
    """

    label: str
    ids: frozenset[int]
    values: frozenset[Decimal]
    region: str | None = None


@dataclass(frozen=True)
class AnswerInput:
    """검증된 카드에서 만든 LLM 입력. 질문 원문은 없다.

    competition_lead: 경쟁률 카드(ok)가 있을 때 카드 수치로 만든 '경쟁률 비교 요약' 근거 번호.
        LLM이 무엇을 먼저 말할지 보여 주는 안내용 근거라서 숫자 근거로 치지 않는다(validate_draft).
        수치를 쓴 문장은 그 범위의 competition 근거를 함께 인용해야 통과한다.
    competition_lead_lines: 그 근거 글의 문장들 (LLM 답변이 없을 때 대체 답변의 첫 문장들).
    competition_lead_citations: 그 문장마다 달 근거 번호 (요약 근거 + 문장에 든 범위 합계 근거).
    lead_requirements: 그때 답변 첫머리에서 직접 밝혀야 하는 범위들 (경쟁률 질문의 직접 답).
    """

    sources: tuple[AnswerCitation, ...]
    cards: tuple[CardStatusNote, ...]
    data_as_of: date | None = None
    data_as_of_source: int | None = None
    competition_lead: int | None = None
    competition_lead_lines: tuple[str, ...] = ()  # 요약 근거 글의 문장들 (대체 답변용)
    competition_lead_citations: tuple[tuple[int, ...], ...] = ()
    lead_requirements: tuple[LeadRequirement, ...] = ()
    # LLM에 보내지 않는 근거 번호 (trim_prompt_sources). 화면 인용 칩과 대체 답변은 그대로 전체를
    # 쓰고, LLM 입력과 그 초안의 검증은 이 번호를 뺀 근거(for_prompt)로 한다.
    prompt_excluded: frozenset[int] = frozenset()
    # 화면 카드(전체 근거)에 정정이 있는가. for_prompt 사본이 정정 근거를 빼도 has_correction이
    # 전체 기준으로 남아, 정정 부정(correction_denied)·정정 표시(missing_correction_label) 검사가
    # 꺼지지 않게 한다.
    correction_on_cards: bool = False
    # 공고 내용을 묻지 않은 질문(통근만·경쟁률만 물음)이라 trim_prompt_sources가 공고 근거를 LLM
    # 입력에서 모두 뺐다. 그때 답변 어딘가의 '정정' 표시(missing_correction_label)는 답변이 인용한
    # 근거에 정정 표시 근거가 있을 때만 요구한다(correction_label_required). 정정 부정
    # (correction_denied)은 그대로 전체 기준(has_correction)이다.
    correction_label_if_cited: bool = False
    # for_prompt 사본에서 뺀 정정 이력 수 → prompt_payload에 '카드에 표시됨' 안내 한 줄을 싣는다.
    hidden_correction_history: int = 0
    # 질문이 특정 공고(단지)를 가리켰고 그 공고 안에서 근거를 찾았다(with_asked). 그때 질문이 묻는
    # 주제(정해 둔 이름, conditions.asked_topics)와 주택형 표기를 LLM에 싣는다. 질문 원문은 아니다.
    asked_notice: bool = False
    asked_topics: tuple[str, ...] = ()
    asked_housing_types: tuple[str, ...] = ()
    # 질문이 물은 공고 표 행의 라벨 (conditions.ASKED_TERM_PATTERNS, 닫힌 목록). 공고를 정한
    # 예/아니요·값 질문일 때만 싣는다. 있으면 첫 문장이 그 행의 값으로 답한다(missing_answer_lead).
    asked_terms: tuple[str, ...] = ()
    # 질문이 조회 기간으로 말한 기간이 데이터 기간 밖이다 ('future' | 'past', period_gap). 있으면
    # '데이터 기간 안내' 근거(PERIOD_CHECK_TITLE)가 실리고 첫 문장이 그것을 밝힌다
    # (missing_period_lead). 다른 첫 문장 규칙은 한 문장씩 뒤로 밀린다(lead_offset).
    period_gap: str | None = None
    period_line: str = ""
    # 질문 꼴('value' | 'yes_no' | 'eligibility' | None, conditions.asked_form·asks_eligibility)과
    # 추출한 공급 유형 표준명. 'eligibility'(자격·당첨 여부를 물음)는 공고를 정하지 않은
    # 질문도 싣는다.
    asked_form: str | None = None
    asked_supply_types: tuple[str, ...] = ()
    # 질문이 물었는데 근거 글에 그 주제의 낱말이 없는 주제 (conditions.uncovered_topics). 있으면
    # 답변 첫 문장이 '공고 근거에서 찾지 못했다'를 먼저 밝힌다(validate_draft의 missing_gap_lead).
    asked_uncovered: tuple[str, ...] = ()
    # 질문이 물은, 청약 공고가 다루지 않는 주제 중 근거 글에 그 낱말이 없는 것
    # (conditions.OUT_OF_SCOPE_TOPICS). 있으면 '서비스 범위' 근거(SCOPE_CHECK_TITLE)를 싣고 답변이
    # '공고가 다루지 않는 정보라 제공하지 않는다'를 밝힌다(validate_draft의 missing_scope_lead).
    # scope_only: 범위 밖 주제만 물었다 → 그 문장이 첫 줄이다(missing_scope_lead 창 1). 답할 근거가
    # 없을 때만 LLM 없이 결정적으로 답하고(compose_answer), 근거가 있으면 LLM이 첫 문장에 그것을
    # 밝힌 뒤 질문의 나머지에 답한다: 범위 밖 판정은 정규식이라 범위 안 질문을 잘못 잡을 수 있어
    # 근거가 있는 답을 버리지 않는다.
    asked_out_of_scope: tuple[str, ...] = ()
    scope_only: bool = False
    # 질문한 공고의 경쟁률을 물었을 때 그 공고의 공고별 경쟁률 줄이 근거에 있는가
    # ('found' | 'missing' | None = 묻지 않음·경쟁률 카드 없음, trim_prompt_sources)
    asked_notice_competition: str | None = None
    # 통근 카드 결과로 만든 첫머리 근거 (build_answer_input): 후보가 있으면 '통근 후보 요약'
    # (kind=commute), 결과 없음·일시 실패면 '통근 후보 조회 결과'(kind=data)의 번호.
    # commute_lead_lines: 그 근거 글의 문장들 (대체 답변·결정적 재작성이 그대로 옮긴다).
    # commute_lead_citations: 그 문장마다 달 근거 번호 (첫머리 근거 + 후보 근거).
    # commute_state: 'found' | 'empty' | 'failed' | None (통근 카드 없음·되묻기)
    commute_lead: int | None = None
    commute_lead_lines: tuple[str, ...] = ()
    commute_lead_citations: tuple[tuple[int, ...], ...] = ()
    commute_state: str | None = None
    # 질문이 통근을 물었는가(with_asked, AnswerFocus.wants_commute)와 통근이 첫 문장인가
    # (commute_first: 경쟁률·자격·공고 지정·근거에 없는 주제·정정 내용을 함께 묻지 않음).
    # commute_asked가 거짓이면(초점을 모름) 통근 첫머리 검사(missing_commute_lead)를 걸지 않는다.
    commute_asked: bool = False
    commute_first: bool = False
    # LLM 입력의 카드 to_confirm에서 뺄 줄 (trim_prompt_sources). 통근만 물은 질문에 '관심
    # 공급 유형을 알려 주시면…' 같은 공고 좁히기 요청이 missing_info로 번지지 않게 한다.
    # 화면 카드는 그대로.
    prompt_hidden_to_confirm: frozenset[str] = frozenset()
    # 지역 공고 목록을 물은 넓은 질문(카드 listed_notices, asked_form LIST_FORM): '공고 목록' data
    # 근거 번호, 그 근거의 안내 문장들(첫 문장이 답의 첫 문장), 공고마다 (공고 ID, 결정적 목록 줄).
    # 답변 첫머리는 목록 첫 문장과 공고마다 한 문장이다(missing_list_lead, 규칙 15).
    notice_list_source: int | None = None
    notice_list_lines: tuple[str, ...] = ()
    notice_list_items: tuple[tuple[str, str], ...] = ()

    def for_prompt(self) -> AnswerInput:
        """LLM이 보는 입력: 제외한 근거를 뺀 사본. 근거 번호는 바꾸지 않는다.

        정정 여부(has_correction)는 전체 근거 기준을 그대로 넘긴다.
        """
        if not self.prompt_excluded and not self.prompt_hidden_to_confirm:
            return self
        hidden = self.prompt_hidden_to_confirm
        return replace(
            self,
            sources=tuple(s for s in self.sources if s.id not in self.prompt_excluded),
            cards=tuple(
                replace(c, to_confirm=tuple(t for t in c.to_confirm if t not in hidden))
                for c in self.cards
            ),
            prompt_excluded=frozenset(),
            prompt_hidden_to_confirm=frozenset(),
            correction_on_cards=self.has_correction,
            hidden_correction_history=self._excluded_history(),
        )

    def _excluded_history(self) -> int:
        return self.hidden_correction_history + sum(
            1 for s in self.sources if s.kind == "correction" and s.id in self.prompt_excluded
        )

    @property
    def source_ids(self) -> frozenset[int]:
        return frozenset(s.id for s in self.sources)

    @property
    def has_asked(self) -> bool:
        """LLM 입력에 asked 블록을 싣는가: 공고를 정한 질문, 자격 질문, 공고 목록 질문, 근거에
        없는 주제."""
        return (
            self.asked_notice
            or self.asked_form in (ELIGIBILITY_FORM, LIST_FORM)
            or bool(self.asked_uncovered)
            or bool(self.asked_out_of_scope)
            or self.asked_notice_competition is not None
            or (self.commute_asked and self.commute_state is not None)
            or self.period_gap is not None
        )

    @property
    def has_evidence(self) -> bool:
        """답변할 근거(데이터 기준일 말고)가 하나라도 있는가. 없으면 LLM을 부르지 않는다."""
        return any(s.kind != "data" for s in self.sources)

    @property
    def has_correction(self) -> bool:
        """정정 반영본·정정공고 문구나 정정 이력이 근거에 있는가 → 답변에 '정정' 표시가 필요.

        for_prompt 사본은 뺀 근거까지 친 전체 기준이다(correction_on_cards).
        """
        return self.correction_on_cards or any(marks_correction(s) for s in self.sources)

    def correction_label_required(self, cited: Iterable[int]) -> bool:
        """답변 어딘가에 '정정'을 밝혀야 하는가. 보통은 전체 근거 기준(has_correction)이고,
        공고 근거를 뺀 질문(correction_label_if_cited)이면 인용한 근거에 정정 표시 근거가 있을
        때만이다."""
        if not self.correction_label_if_cited:
            return self.has_correction
        ids = set(cited)
        return any(marks_correction(s) for s in self.sources if s.id in ids)

    @property
    def missing(self) -> tuple[CardStatusNote, ...]:
        """사용자에게 알려야 할 빠진 정보가 있는 카드 (추가 정보 필요·일시 실패·결과 없음)."""
        return tuple(c for c in self.cards if c.status is not CardStatus.OK)

    def prompt_payload(self) -> str:
        """user 메시지 본문(JSON). 근거 번호·종류·글과 카드 상태만 싣는다."""
        payload = {
            "data_as_of_source": self.data_as_of_source,
            "sources": [
                {"id": s.id, "kind": s.kind, "text": s.text}
                for s in self.sources
                if s.id not in self.prompt_excluded
            ],
            "cards": [
                {
                    "kind": c.kind,
                    "title": c.title,
                    "status": c.status.value,
                    "message": c.message,
                    "to_confirm": [
                        t for t in c.to_confirm if t not in self.prompt_hidden_to_confirm
                    ],
                }
                for c in self.cards
            ],
        }
        if self._excluded_history() and not self.correction_label_if_cited:
            # 숫자를 싣지 않는다: missing_info의 숫자는 근거·카드 글에 있어야 통과한다.
            # 공고 내용을 묻지 않은 질문(correction_label_if_cited)에는 싣지 않는다: 정정 이력
            # 안내 자체가 묻지 않은 정정 안내를 missing_info로 끌어낸다(n012·n013).
            payload["note"] = HIDDEN_HISTORY_NOTE
        if self.has_asked:
            asked: dict[str, Any] = {
                "notice": self.asked_notice,
                "topics": list(self.asked_topics),
                "housing_types": list(self.asked_housing_types),
                "supply_types": list(self.asked_supply_types),
                "form": self.asked_form,
            }
            if self.asked_terms:
                asked["terms"] = list(self.asked_terms)
            if self.period_gap is not None:
                asked["out_of_period"] = self.period_gap
            if self.asked_uncovered:
                asked["uncovered_topics"] = list(self.asked_uncovered)
            if self.asked_out_of_scope:
                asked["out_of_scope_topics"] = list(self.asked_out_of_scope)
                asked["out_of_scope_first"] = self.scope_only
            if self.asked_notice_competition is not None:
                asked["notice_competition"] = self.asked_notice_competition
            if self.commute_asked and self.commute_state is not None:
                asked["commute"] = self.commute_state
                asked["commute_first"] = self.commute_first
            payload["asked"] = asked
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _ratio(value: float | None) -> str:
    return "계산하지 않음" if value is None else f"{value:.2f}대 1"


def _truncate(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _evidence_source(sid: int, item: EvidenceItem) -> AnswerCitation:
    head = [
        item.topic,
        f"공고 {item.notice_id}",
        *([f"주택명 {item.notice_name}"] if item.notice_name else []),
        item.applied_version_label,
        item.page_label,
        f"항목 {item.item_no}",
    ]
    if item.section_label:
        head.append(item.section_label)
    if item.correction_change:
        head.append(f"정정으로 바뀐 값: {item.correction_change}")
    kind_label = {DocumentKind.ORIGINAL: "원공고", DocumentKind.CORRECTION: "정정공고"}.get(
        item.document_kind  # type: ignore[arg-type]
    )
    if kind_label:
        head.append(f"문서 {kind_label}")
    text = " | ".join(head) + f"\n원문: {_truncate(item.quote, QUOTE_LIMIT)}"
    return AnswerCitation(
        id=sid,
        kind="notice",
        title=(
            f"공고 {item.notice_id} · v{item.notice_version} · {item.page_label} · {item.item_no}"
        ),
        text=text,
        topic=item.topic,
        notice_id=item.notice_id,
        notice_version=item.notice_version,
        page_label=item.page_label,
        item_no=item.item_no,
        quote=item.quote,
        document_kind=item.document_kind,
        applied_version_label=item.applied_version_label,
        section_label=item.section_label,
        section=item.section,
        correction_change=item.correction_change,
    )


# 정정 안내 박스의 변경전·섞인 내용 구역 (ingest.correction_notice.NON_CITABLE_SECTIONS와 같은 값).
# 정정 내용 자체를 물은 질문에서만 근거로 실린다(agent.graph CORRECTION_BOX_TOPIC).
BEFORE_SECTIONS = frozenset({"correction_before", "correction_mixed"})


def is_before_source(source: AnswerCitation) -> bool:
    """변경전(정정 전) 값이 든 근거인가. 이 근거를 인용한 문장은 변경전 표시가 있어야 한다."""
    return source.kind == "notice" and source.section in BEFORE_SECTIONS


_PRIMARY_SCOPE = re.compile(r"위 경쟁률은 '([^']+)' 값")
_BASIS_PREFIX = "기준: "


@dataclass(frozen=True)
class _Scope:
    """경쟁률 수치 한 묶음(한 분모). 카드의 groups 항목 또는 groups가 없을 때의 최상위 값."""

    label: str | None
    family: str | None
    regions: list[str]
    expansion_reason: str | None
    compared_notices: list[Any]
    total_supply: int | None
    total_applicants: int | None
    aggregate_ratio: float | None
    sample_size: int
    exclusions: list[Any]
    notes: list[str]
    period_label: str | None = None
    family_total: bool = False
    period_start: date | None = None
    period_end: date | None = None
    compare_region: str | None = None  # 지역 비교 범위면 그 지역
    small_sample: bool = False  # 지역 비교에서 표본이 기준보다 적다(넓히지 않음)

    @property
    def region_only(self) -> tuple[str, str] | None:
        """요청 지역만의 범위면 (넓힌 범위 이름, 지역). analytics.competition.region_only_label."""
        return split_region_only_label(self.label)


def _family_of(label: str | None) -> str | None:
    if not label:
        return None
    if "특별공급" in label:
        return "특별공급"
    if "일반공급" in label:
        return "일반공급"
    return None


def _scopes(card: CompetitionCard) -> list[_Scope]:
    groups = list(getattr(card, "groups", None) or [])
    if groups:
        return [
            _Scope(
                g.label,
                g.family,
                list(g.regions),
                g.expansion_reason,
                list(g.compared_notices),
                g.total_supply,
                g.total_applicants,
                g.aggregate_ratio,
                g.sample_size,
                list(g.exclusions),
                list(g.notes),
                getattr(g, "period_label", None),
                bool(getattr(g, "family_total", False)),
                getattr(g, "period_start", None),
                getattr(g, "period_end", None),
                getattr(g, "compare_region", None),
                bool(getattr(g, "small_sample", False)),
            )
            for g in groups
        ]
    basis = getattr(card, "basis", None)
    label = basis[len(_BASIS_PREFIX) :] if basis and basis.startswith(_BASIS_PREFIX) else basis
    label = label or next((m.group(1) for n in card.notes if (m := _PRIMARY_SCOPE.search(n))), None)
    return [
        _Scope(
            label,
            _family_of(label),
            list(card.regions),
            card.expansion_reason,
            list(card.compared_notices),
            card.total_supply,
            card.total_applicants,
            card.aggregate_ratio,
            card.sample_size,
            list(card.exclusions),
            [],
            getattr(card, "period_label", None),
            False,
            getattr(card, "period_start", None),
            getattr(card, "period_end", None),
        )
    ]


def _exclusion_source(
    sid: int, exclusions: Sequence[Any], label: str | None, region: str | None = None
) -> AnswerCitation:
    shown = exclusions[:MAX_EXCLUSIONS_IN_SOURCE]
    lines = "; ".join(f"공고 {e.notice_id}: {e.reason}" for e in shown)
    more = len(exclusions) - len(shown)
    if more > 0:
        lines += f"; 외 {more}건"
    scope = (f" | 지역 {region}" if region else "") + (f" | 범위 {label}" if label else "")
    shown_label = " · ".join(x for x in (region, label) if x)
    return AnswerCitation(
        id=sid,
        kind="competition_note",
        title="경쟁률 비교 제외" + (f" · {shown_label}" if shown_label else ""),
        text=f"경쟁률 비교 제외 공고 {len(exclusions)}건{scope} | {lines}",
        scope=label,
        compare_region=region,
    )


@dataclass(frozen=True)
class _CompetitionBlock:
    """경쟁률 카드 근거와, 경쟁률 비교 요약 문장·첫머리 요구 (요약 근거 번호는 아직 없음)."""

    sources: list[AnswerCitation]
    lead_lines: tuple[str, ...] = ()
    lead_ids: tuple[tuple[int, ...], ...] = ()  # 문장마다 그 수치의 범위 합계 근거 번호
    requirements: tuple[LeadRequirement, ...] = ()


def _competition_block(card: CompetitionCard, next_id: Callable[[], int]) -> _CompetitionBlock:
    """경쟁률 카드 → 근거 + 경쟁률 비교 요약 문장 + 첫머리에서 밝힐 범위들.

    상태가 ok이고 종합 경쟁률이 있는 범위가 있으면 '경쟁률 비교 요약' 문장
    (_lead_lines)을 만든다. build_answer_input이 근거 목록 끝에 요약 근거로
    싣는다(기존 근거 번호를 바꾸지 않게). 경쟁률을 물은 질문의 직접 답이고, LLM이 없을 때
    대체 답변의 첫 문장이 된다. 그 밖의 근거는 비교 범위(일반공급 1순위, 특별공급 합계 …)마다
    따로 만든다.

    범위마다 합계 근거 하나와 공고별 근거를 두고, 근거에 범위 이름·공급 계열을 붙인다. 한 분모로
    계산한 값만 근거 글에 있으므로 일반공급·특별공급을 섞은 숫자는 근거 검증(ungrounded_number)에서
    걸린다. 상태가 ok가 아니면 수치 근거는 만들지 않는다(참고·제외 사유만).

    기간: 범위 합계 근거 글에 그 범위의 비교 기간(period_label)을 넣고, 조회 기간(window_label)은
    참고 근거 하나로 싣는다. 제도 변화 안내(ERA_NOTE)는 카드 참고(notes)라 참고 근거로 실린다.
    """
    sources: list[AnswerCitation] = []
    as_of = f" | 비교 기준일 {card.as_of.isoformat()}" if card.as_of else ""
    scopes = _scopes(card) if card.status is CardStatus.OK else []
    lead = _lead_lines(scopes)
    lead_text = [text for text, _ in lead]
    total_ids: dict[int, int] = {}  # id(범위) → 범위 합계 근거 번호 (범위 이름이 없어도)
    for scope in scopes:
        regions = ", ".join(scope.regions) or "지역 미상"
        head = f"경쟁률 비교({regions})" + (f" | 범위 {scope.label}" if scope.label else "")
        if scope.family:
            head += f" | 공급 계열 {scope.family}"
        period_label = None
        if scope.compared_notices and scope.aggregate_ratio is not None:
            period_label = scope.period_label
            period = f" | {period_label}" if period_label else ""
            text = (
                f"{head} | 비교 공고 {scope.sample_size}건 | 총공급 {scope.total_supply}세대"
                f" | 총접수 {scope.total_applicants}건"
                f" | 종합 경쟁률 {_ratio(scope.aggregate_ratio)} (총접수÷총공급){period}{as_of}"
            )
        else:
            text = f"{head} | 비교 가능한 공고 없음{as_of}"
        if scope.expansion_reason:
            text += f" | 지역 확장 이유: {scope.expansion_reason}"
        for note in scope.notes:
            text += f" | 참고: {note}"
        total_id = next_id()
        total_ids[id(scope)] = total_id
        # 지역 비교면 같은 범위 이름이 지역마다 있다: 머리글에 지역을 붙인다.
        where = f" · {scope.compare_region}" if scope.compare_region else ""
        sources.append(
            AnswerCitation(
                id=total_id,
                kind="competition",
                title="경쟁률 비교"
                + where
                + (f" · {scope.label}" if scope.label else ("" if where else f" · {regions}")),
                text=text,
                scope=scope.label,
                supply_family=scope.family,
                period_label=period_label,
                compare_region=scope.compare_region,
            )
        )
        for n in scope.compared_notices:
            label = f" | 범위 {scope.label}" if scope.label else ""
            sources.append(
                AnswerCitation(
                    id=next_id(),
                    kind="competition",
                    title=f"경쟁률 · 공고 {n.notice_id}"
                    + where
                    + (f" · {scope.label}" if scope.label else ""),
                    text=(
                        f"경쟁률 공고 {n.notice_id}{label} | 공급 {n.supply_count}세대"
                        f" | 접수 {n.applicant_count}건 | 경쟁률 {_ratio(n.ratio)}"
                    ),
                    notice_id=n.notice_id,
                    scope=scope.label,
                    supply_family=scope.family,
                    compare_region=scope.compare_region,
                )
            )
        if scope.exclusions and getattr(card, "groups", None):
            sources.append(
                _exclusion_source(next_id(), scope.exclusions, scope.label, scope.compare_region)
            )
    window_label = getattr(card, "window_label", None)
    if window_label:
        sources.append(
            AnswerCitation(
                id=next_id(),
                kind="competition_note",
                title="경쟁률 조회 기간",
                text=f"경쟁률 조회 기간 | {window_label}",
            )
        )
    for note in card.notes:
        sources.append(
            AnswerCitation(
                id=next_id(),
                kind="competition_note",
                title="경쟁률 참고",
                text=f"경쟁률 참고 | {note}",
            )
        )
    if card.exclusions and not (card.status is CardStatus.OK and getattr(card, "groups", None)):
        sources.append(_exclusion_source(next_id(), card.exclusions, None))
    requirements: list[LeadRequirement] = []
    lead_pairs = _lead_scopes(scopes)
    # 사용자가 같은 계열의 유형을 둘 이상 골라 비교했을 때만 첫머리 검사를 건다(예: 신혼부부와
    # 신생아 특별공급). 그때 카드에는 '<계열> 합계(요청 유형)' 범위가 있다(analytics.competition.
    # plan_scopes). 공급 유형 조건이 없으면 합계 이름에 '(요청 유형)'이 없다(비교를 물은 것이 아님).
    # 지역을 이름으로 나란히 비교한 질문(범위마다 compare_region)도 첫머리 검사를 건다: 첫머리에서
    # 밝힐 범위의 지역별 값이 각각 요구가 된다.
    requested = {
        sc.family for sc in scopes if sc.family_total and REQUESTED_TOTAL_MARK in (sc.label or "")
    }
    per_family = Counter(base.family for base, _ in lead_pairs if not base.family_total)
    comparison = any(per_family[f] >= LEAD_CHECK_MIN_SCOPES for f in requested)
    if lead_text and _is_region_comparison(scopes):
        for sc in _region_lead_scopes(scopes):
            if sc.aggregate_ratio is None or not sc.compared_notices or id(sc) not in total_ids:
                continue
            requirements.append(
                LeadRequirement(
                    sc.label or "",
                    frozenset({total_ids[id(sc)]}),
                    frozenset({Decimal(f"{sc.aggregate_ratio:.2f}")}),
                    region=sc.compare_region,
                )
            )
    elif lead_text and comparison:
        for base, alone in lead_pairs:
            ids: set[int] = set()
            values: set[Decimal] = set()
            for sc in (base, alone):
                if sc is None or sc.aggregate_ratio is None or not sc.compared_notices:
                    continue
                if id(sc) in total_ids:
                    ids.add(total_ids[id(sc)])
                values.add(Decimal(f"{sc.aggregate_ratio:.2f}"))
            if values:
                requirements.append(
                    LeadRequirement(base.label or "", frozenset(ids), frozenset(values))
                )
    lead_ids = tuple(
        tuple(dict.fromkeys(total_ids[id(sc)] for sc in used if id(sc) in total_ids))
        for _, used in lead
    )
    return _CompetitionBlock(sources, tuple(lead_text), lead_ids, tuple(requirements))


LEAD_TITLE = "경쟁률 비교 요약"
# 첫머리 검사(missing_competition_lead)는 같은 계열에서 고른 유형이 둘 이상인 비교에만 건다.
# 그 밖(범위 하나, 기본 범위, 계열이 다른 두 범위)은 지시문(규칙 8)과 대체 답변의 첫 문장으로만
# 이끈다.
LEAD_CHECK_MIN_SCOPES = 2
MAX_LEAD_SCOPES = 4  # 첫머리에서 직접 밝힐 범위 수 상한 (나머지는 경쟁률 section에서)


def _lead_scopes(scopes: Sequence[_Scope]) -> list[tuple[_Scope, _Scope | None]]:
    """경쟁률 질문의 첫머리에서 직접 밝힐 범위들: (범위, 그 범위의 요청 지역만 값 또는 None).

    - 요청 지역만의 범위('<범위> · <지역>만')는 따로 세지 않고 넓힌 범위의 짝으로 붙인다.
    - 질문이 특정 유형들을 물었으면(합계 범위 이름이 '(요청 유형)') 유형별 범위를 비교한다.
    - 그 밖(조건 없음·계열 이름으로 물음)에는 계열마다 합계 범위, 합계가 없는 계열은 그 유형 범위.
    """
    alone_of: dict[str, _Scope] = {}
    main: list[_Scope] = []
    for sc in scopes:
        pair = sc.region_only
        if pair is not None:
            alone_of[pair[0]] = sc
        else:
            main.append(sc)
    requested_types = any(
        sc.family_total and REQUESTED_TOTAL_MARK in (sc.label or "") for sc in main
    )
    if requested_types:
        chosen = [sc for sc in main if not sc.family_total]
    else:
        total_families = {sc.family for sc in main if sc.family_total}
        chosen = [sc for sc in main if sc.family_total or sc.family not in total_families]
    chosen = chosen or main[:1]
    return [(sc, alone_of.get(sc.label or "")) for sc in chosen[:MAX_LEAD_SCOPES]]


def _figure(sc: _Scope, *, small: bool = False) -> str:
    """'1.88대 1(공고 3건, 2025.01 ~ 2026.07)'. 비교 기간은 카드 값 그대로."""
    parts = [f"공고 {sc.sample_size}건"]
    span = month_span(sc.period_start, sc.period_end)
    if span:
        parts.append(span)
    if small:
        parts.append("표본 적음")
    assert sc.aggregate_ratio is not None
    return f"{_ratio(sc.aggregate_ratio)}({', '.join(parts)})"


def _has_ratio(sc: _Scope | None) -> bool:
    return sc is not None and sc.aggregate_ratio is not None and bool(sc.compared_notices)


def _josa(word: str, batchim: str, plain: str) -> str:
    """받침 있으면 batchim, 없으면 plain을 붙인다 ('대전' → '대전이', '경기' → '경기가')."""
    last = word[-1] if word else ""
    if "가" <= last <= "힣" and (ord(last) - 0xAC00) % 28 == 0:
        return f"{word}{plain}"
    return f"{word}{batchim}"


def _subject(label: str) -> str:
    """'신혼부부 특별공급' → '신혼부부 특별공급은', 받침 없는 끝 글자면 '는'."""
    return _josa(label, "은", "는")


def _topic_subject(label: str) -> str:
    """'관리비 금액' → '관리비 금액은'. 괄호로 끝나면 괄호 앞 글자로 조사를 고른다."""
    core = label
    if label.endswith(")") and "(" in label:
        core = label[: label.rfind("(")].strip() or label
    particle = _subject(core)[len(core) :]
    return f"{label}{particle}"


def _lead_lines(scopes: Sequence[_Scope]) -> list[tuple[str, tuple[_Scope, ...]]]:
    """경쟁률 질문의 직접 답 (결정적, 카드 수치만): 범위별 경쟁률 → 넓힌 값 → 어느 쪽이 높은지.

    문장마다 그 문장의 수치가 나온 범위들을 함께 돌려준다(대체 답변이 문장마다 범위 합계
    근거를 인용하게).

    예: "세종 기준 경쟁률은 신혼부부 특별공급 1.88대 1(공고 3건, 2025.01 ~ 2026.07), 신생아
    특별공급 4.00대 1(공고 1건, 2026.07, 표본 적음)입니다." / "신생아 특별공급은 유사 지역
    (제주·울산·대전)까지 넣으면 1.16대 1(공고 10건, 2026.07 ~ 2026.11)입니다." / "세종 기준으로는
    신생아 특별공급 경쟁률이 신혼부부 특별공급보다 높습니다."
    새로 계산한 숫자는 없다(카드의 공고 수·경쟁률·비교 기간만). 경쟁률은 과거 접수 실적이며
    당첨 가능성 풀이를 하지 않는다. 비교 가능한 범위가 하나도 없으면 빈 목록.
    어느 쪽이 높은지 말하는 문장에 표본이 적은 값(요청 지역만)이 끼면 그 공고 수를 함께 밝힌다.
    """
    if _is_region_comparison(scopes):
        return _region_lead_lines(scopes)
    pairs = _lead_scopes(scopes)
    if not any(_has_ratio(base) or _has_ratio(alone) for base, alone in pairs):
        return []
    headline: list[_Headline] = []
    items: list[str] = []
    item_scopes: list[_Scope] = []
    expanded_lines: list[tuple[str, tuple[_Scope, ...]]] = []
    for base, alone in pairs:
        label = base.label or "경쟁률"
        expanded = bool(base.expansion_reason) and len(base.regions) > 1
        if _has_ratio(alone):
            assert alone is not None and alone.aggregate_ratio is not None
            items.append(f"{label} {_figure(alone, small=True)}")
            item_scopes.append(alone)
            headline.append(
                _Headline(
                    label,
                    base.family or "",
                    alone.aggregate_ratio,
                    tuple(alone.regions),
                    alone,
                    alone.sample_size,
                )
            )
            if _has_ratio(base):
                others = "·".join(r for r in base.regions if r not in alone.regions)
                expanded_lines.append(
                    (
                        f"{_subject(label)} 유사 지역({others})까지 넣으면 {_figure(base)}입니다.",
                        (base,),
                    )
                )
        elif _has_ratio(base):
            assert base.aggregate_ratio is not None
            if expanded:
                home = base.regions[0]
                others = "·".join(base.regions[1:])
                expanded_lines.append(
                    (
                        f"{_subject(label)} {home}만으로는 비교 가능한 공고가 없어 유사 지역"
                        f"({others})까지 넣은 값이 {_figure(base)}입니다.",
                        (base,),
                    )
                )
            else:
                items.append(f"{label} {_figure(base)}")
                item_scopes.append(base)
                headline.append(
                    _Headline(
                        label,
                        base.family or "",
                        base.aggregate_ratio,
                        tuple(base.regions),
                        base,
                    )
                )
        else:
            items.append(f"{label} 비교 가능한 공고 없음")
            item_scopes.append(base)
    region_sets = {h.regions for h in headline}
    where = _where(next(iter(region_sets))) if len(region_sets) == 1 else None
    lines: list[tuple[str, tuple[_Scope, ...]]] = []
    if items:
        prefix = f"{where} 기준 경쟁률은" if where else "경쟁률은"
        lines.append((f"{prefix} {', '.join(items)}입니다.", tuple(item_scopes)))
    lines.extend(expanded_lines)
    families = {h.family for h in headline}
    if len(headline) >= 2 and where and len(families) == 1:
        # 글에 쓰는 값(소수 둘째 자리)으로 견준다. 반올림하면 같아 보이는 두 값에 '더 높다'를
        # 쓰지 않는다.
        ranked = sorted(headline, key=lambda h: round(h.ratio, 2), reverse=True)
        if _ratio(ranked[0].ratio) != _ratio(ranked[1].ratio) and round(ranked[0].ratio, 2) > round(
            ranked[1].ratio, 2
        ):
            top = ranked[:2] if len(ranked) == 2 else ranked
            if len(ranked) == 2:
                text = f"{where} 기준으로는 {ranked[0].label} 경쟁률이 {ranked[1].label}보다 높"
            else:
                text = f"{where} 기준으로는 {ranked[0].label} 경쟁률이 가장 높"
            small = [h for h in top if h.small_sample is not None]
            if small:
                counts = ", ".join(f"{h.label} 공고 {h.small_sample}건" for h in small)
                text += f"지만, {counts} 기준이라 표본이 적어 참고용입니다."
            else:
                text += "습니다."
            lines.append((text, tuple(h.source for h in top)))
    return lines


def _is_region_comparison(scopes: Sequence[_Scope]) -> bool:
    """지역을 이름으로 나란히 비교한 카드인가 (범위마다 compare_region, 지역 2곳 이상)."""
    return len({sc.compare_region for sc in scopes if sc.compare_region}) >= 2


def _region_lead_scopes(scopes: Sequence[_Scope]) -> list[_Scope]:
    """지역 비교의 첫머리에서 밝힐 범위들 (범위 이름 순서 × 지역 순서).

    범위 고르기는 _lead_scopes와 같고(특정 유형들을 물었으면 유형별, 아니면 계열 합계), 밝힐 값
    수가 MAX_LEAD_SCOPES를 넘지 않게 범위 수를 줄인다(지역은 모두 남긴다)."""
    regions = list(dict.fromkeys(sc.compare_region for sc in scopes if sc.compare_region))
    first = [sc for sc in scopes if sc.compare_region == regions[0]]
    chosen = [base.label for base, _ in _lead_scopes(first)]
    chosen = chosen[: max(1, MAX_LEAD_SCOPES // len(regions))]
    return [sc for label in chosen for sc in scopes if sc.label == label and sc.compare_region]


def _region_lead_lines(scopes: Sequence[_Scope]) -> list[tuple[str, tuple[_Scope, ...]]]:
    """지역 비교 질문의 직접 답 (결정적, 카드 수치만): 범위마다 지역별 경쟁률 → 어느 지역이 높은지.

    예: "신혼부부 특별공급 경쟁률은 세종 1.88대 1(공고 3건, 2025.01 ~ 2026.07), 대전 2.10대
    1(공고 5건, 2024.03 ~ 2026.10)로 대전이 세종보다 높습니다." / "대전은 신생아 특별공급 비교
    가능한 공고가 없습니다."
    - 값은 지역 이름 바로 뒤에 쓴다(지역과 값을 맞춰 보는 검증·채점이 이 꼴을 읽는다).
    - 어느 지역이 높은지는 글에 쓰는 값(소수 둘째 자리)으로 견주고, 값이 있는 지역이 둘 이상일
      때만 쓴다. 같으면 같다고 쓴다. 표본이 적은 값이 끼면 그 공고 수를 밝혀 참고용이라고 쓴다.
    - 비교 가능한 공고가 없는 지역은 따로 밝히고 방향 문장에서 뺀다.
    새로 계산한 숫자는 없다. 경쟁률은 과거 접수 실적이며 당첨 가능성 풀이를 하지 않는다.
    """
    chosen = _region_lead_scopes(scopes)
    if not any(_has_ratio(sc) for sc in chosen):
        return []
    lines: list[tuple[str, tuple[_Scope, ...]]] = []
    for label in dict.fromkeys(sc.label for sc in chosen):
        row = [sc for sc in chosen if sc.label == label]
        name = label or "경쟁률"
        valued = [sc for sc in row if _has_ratio(sc)]
        empty = [sc.compare_region or "" for sc in row if not _has_ratio(sc)]
        if valued:
            items = ", ".join(
                f"{sc.compare_region} {_figure(sc, small=sc.small_sample)}" for sc in valued
            )
            lines.append((f"{name} 경쟁률은 {items}{_region_direction(valued)}", tuple(valued)))
        if empty:
            where = _josa("·".join(empty), "은", "는")
            lines.append((f"{where} {name} 비교 가능한 공고가 없습니다.", tuple(row)))
    return lines


def _region_direction(valued: Sequence[_Scope]) -> str:
    """'…로 대전이 세종보다 높습니다.' 같은 문장 끝. 값이 하나뿐이면 '입니다.'.

    글에 쓰는 값(소수 둘째 자리)으로 견준다: 반올림하면 같아 보이는 두 값에 '더 높다'를 쓰지
    않는다."""
    if len(valued) < 2:
        return "입니다."

    def shown(sc: _Scope) -> Decimal:
        return Decimal(f"{sc.aggregate_ratio or 0.0:.2f}")

    ranked = sorted(valued, key=shown, reverse=True)
    ties = [sc for sc in ranked if shown(sc) == shown(ranked[0])]
    names = [sc.compare_region or "" for sc in ranked]
    if len(ties) == len(ranked):
        head = f"로 {'·'.join(names)} 모두 같"
    elif len(ranked) == 2:
        head = f"로 {_josa(names[0], '이', '가')} {names[1]}보다 높"
    elif len(ties) == 1:
        head = f"로 {_josa(names[0], '이', '가')} 가장 높"
    else:
        tied = "·".join(sc.compare_region or "" for sc in ties)
        head = f"로 {_josa(tied, '이', '가')} 같은 값으로 가장 높"
    small = [sc for sc in valued if sc.small_sample]
    if small:
        counts = ", ".join(f"{sc.compare_region} 공고 {sc.sample_size}건" for sc in small)
        return f"{head}지만, {counts} 기준이라 표본이 적어 참고용입니다."
    return f"{head}습니다."


@dataclass(frozen=True)
class _Headline:
    """첫 문장에 나란히 쓰는 범위 값 하나 (어느 쪽이 높은지 비교용)."""

    label: str  # 글에 쓰는 이름 (넓힌 범위·유형 이름)
    family: str
    ratio: float
    regions: tuple[str, ...]
    source: _Scope  # 값이 나온 범위 (요청 지역만의 값이면 그 범위)
    small_sample: int | None = None  # 요청 지역만의 값이면 그 공고 수 (표본 적음)


def _where(regions: tuple[str, ...]) -> str:
    """경쟁률 기준 지역 표시. 지역 하나면 그 이름, 여럿(지역 조건 없음)이면 '전국'."""
    return regions[0] if len(regions) == 1 else "전국"


COMMUTE_LEAD_TITLE = "통근 후보 요약"
# 통근 카드가 결과 없음·일시 실패일 때 그 결과를 옮긴 근거 (kind=data). '찾지 못했습니다' 첫 문장이
# 인용한다(EVIDENCE_RESULT_TITLE과 같은 쓰임).
COMMUTE_RESULT_TITLE = "통근 후보 조회 결과"
MAX_COMMUTE_LEAD_GROUPS = 4  # 통근 요약 첫 문장에 직접 쓰는 후보 묶음 수 상한 (나머지는 '외 N곳')
# TAGO 노선·정류장 ID 꼴 (SJB293000188, CJB270000634). 답변 문장에 나오면 commute_id_leak.
TAGO_ID = re.compile(r"(?<![A-Za-z0-9])[A-Z]{3}\d{9}(?!\d)")


def _complex_label(c: CommuteCandidate) -> str:
    """단지 표시: 이름이 있으면 '<이름>(공고 <ID>)', 없으면(데모 그래프) '단지 <ID>'."""
    return f"{c.complex_name}(공고 {c.complex_id})" if c.complex_name else f"단지 {c.complex_id}"


def _route_body(c: CommuteCandidate) -> str:
    """후보 한 줄의 경로 부분. 노선 번호·정류장 이름으로 쓴 카드 요약(summary)을 그대로 쓴다.

    요약이 없으면(이전 카드) 이름, 그것도 없으면 ID로 만든다. 직선거리 후보는 거리만 쓴다.
    """
    if c.distance_kind == "straight_line":
        meters = "미상" if c.distance_m is None else f"{round(c.distance_m)}m"
        return f"직선거리 {meters} (정류소 순서 자료 없음, 직행 여부 미확인)"
    if c.summary:
        return c.summary
    route = f"{c.route_no}번" if c.route_no else f"노선 {c.route_id}"
    label = direction_label(c.direction)
    if label:
        route = f"{route}({label})"
    board = c.board_stop_name or c.board_stop_id
    alight = c.alight_stop_name or c.alight_stop_id
    return f"{route} {board} 승차 → {alight} 하차"


def _commute_sources(card: CommuteCard, next_id: Callable[[], int]) -> list[AnswerCitation]:
    """통근 후보마다 근거 하나. 단지 이름·노선 번호·정류장 이름으로 쓴다(TAGO ID는 이름이
    없을 때만).

    LLM은 근거 글을 그대로 옮기므로 글에 ID가 있으면 답변에도 ID가 나온다.
    """
    sources: list[AnswerCitation] = []
    if card.status is not CardStatus.OK:
        return sources
    for c in card.candidates[:MAX_COMMUTE_SOURCES]:
        text = (
            f"통근 후보 | {_complex_label(c)} | {_route_body(c)} | "
            f"통근지 {card.destination or '미상'}"
        )
        facilities = (card.childcare_facilities or {}).get(c.complex_id)
        if facilities:
            text += f" | 돌봄 시설: {', '.join(facilities)}"
        title = f"통근 · {c.complex_name}" if c.complex_name else f"통근 · 단지 {c.complex_id}"
        sources.append(AnswerCitation(id=next_id(), kind="commute", title=title, text=text))
    return sources


def _merge_names(names: Sequence[str]) -> str:
    """같은 경로 후보 단지 이름을 한 덩이로. 이름 앞뒤가 같고 가운데만 짧게 다르면 묶는다.

    ['세종 번암리 리치빌 1차', '… 2차', '… 3차'] → '세종 번암리 리치빌 1·2·3차'.
    가운데가 숫자(차수·단지 번호)일 때만 묶는다: '세종 리첸시아'·'세종 리더스'처럼 낱말 중간에서
    갈리는 이름을 '세종 리첸시아·더스'로 잘라 잇지 않는다. 같은 이름은 한 번만 쓴다. 아니면 쉼표로
    잇는다.
    """
    names = list(dict.fromkeys(names))
    if len(names) < 2:
        return names[0] if names else ""
    prefix = os.path.commonprefix(names)
    # 숫자 중간에서 갈리지 않게: '리치빌 1차'·'리치빌 10차'의 공통 접두 '리치빌 1'은 '리치빌 '로.
    prefix = prefix.rstrip("0123456789")
    rest = [n[len(prefix) :] for n in names]
    suffix = os.path.commonprefix([r[::-1] for r in rest])[::-1]
    suffix = suffix.lstrip("0123456789")
    middles = [r[: len(r) - len(suffix)] for r in rest]
    if prefix and all(_MERGEABLE_MIDDLE.fullmatch(m) for m in middles):
        return f"{prefix}{'·'.join(middles)}{suffix}"
    return ", ".join(names)


# 묶을 수 있는 이름 가운데: 차수·단지 번호 (예: '1', '12', '3-1')
_MERGEABLE_MIDDLE = re.compile(r"\d{1,3}(?:-\d{1,2})?")


def _lead_key(c: CommuteCandidate) -> tuple[str, ...]:
    """요약 문장에서 한 덩이로 묶는 열쇠: 같은 노선(번호)이면 같은 덩이. 직선거리 후보는 단지마다.

    승하차 정류장은 후보별 통근 근거에 있으므로 요약에는 노선 번호만 쓴다.
    """
    if c.distance_kind == "straight_line":
        return ("straight_line", c.complex_id)
    return ("route", c.route_no or c.route_id or "")


def commute_lead_lines(
    card: CommuteCard, ids: Sequence[int]
) -> tuple[tuple[str, ...], tuple[tuple[int, ...], ...]]:
    """통근 후보 요약 문장들과 문장마다 인용할 후보 근거 번호 (결정적, 카드 값만).

    ids: card.candidates 앞에서부터 _commute_sources가 매긴 근거 번호. 같은 노선 후보는 한 덩이로
    묶는다(리치빌 1·2·3차가 같은 경로라 세 번 쓰지 않는다).
    """
    destination = card.destination or "통근지"
    groups: dict[tuple[str, ...], list[tuple[CommuteCandidate, int]]] = {}
    for c, sid in zip(card.candidates, ids, strict=False):
        groups.setdefault(_lead_key(c), []).append((c, sid))
    routed: list[str] = []
    routed_ids: list[int] = []
    straight: list[str] = []
    straight_ids: list[int] = []
    for members in groups.values():
        first = members[0][0]
        names = _merge_names([c.complex_name or f"단지 {c.complex_id}" for c, _ in members])
        if first.distance_kind == "straight_line":
            meters = "거리 미상" if first.distance_m is None else f"{round(first.distance_m)}m"
            straight.append(f"{names}(직선거리 {meters})")
            straight_ids.extend(sid for _, sid in members)
            continue
        route = f"{first.route_no}번" if first.route_no else f"노선 {first.route_id}"
        routed.append(f"{names}({route})")
        routed_ids.extend(sid for _, sid in members)
    lines: list[str] = []
    cites: list[tuple[int, ...]] = []
    for items, sids, head in (
        (routed, routed_ids, f"{destination}까지 갈아타지 않고 가는 버스가 있는 후보 단지는 "),
        (
            straight,
            straight_ids,
            "정류소 순서 자료가 없어 직행 여부는 확인하지 못했고, 직선거리로 본 후보 단지는 ",
        ),
    ):
        if not items:
            continue
        shown = ", ".join(items[:MAX_COMMUTE_LEAD_GROUPS])
        more = len(items) - MAX_COMMUTE_LEAD_GROUPS
        if more > 0:
            shown += f" 외 {more}곳"
        lines.append(f"{head}{shown}입니다.")
        cites.append(tuple(dict.fromkeys(sids)))
    return tuple(lines), tuple(cites)


def commute_result_line(card: CommuteCard) -> str | None:
    """통근 카드가 결과 없음·일시 실패일 때의 결과 문장 (결정적). 그 밖이면 None.

    결과 없음은 찾아본 단지 범위를 함께 밝힌다: 통근 그래프에 있는 단지는 일부뿐이라 '없다'가
    '세종 전체에 없다'로 읽히지 않게 한다.
    """
    destination = card.destination or "통근지"
    if card.status is CardStatus.EMPTY:
        scope = (
            f"통근 노선 자료가 있는 단지 {card.complexes_checked}곳 중에서"
            if card.complexes_checked
            else "통근 노선 자료가 있는 단지 중에서"
        )
        return (
            f"{scope} {destination}까지 갈아타지 않고 가는 버스가 있는 후보 단지를 찾지 못했습니다."
        )
    if card.status is CardStatus.TEMPORARY_FAILURE:
        return f"{destination} 통근 경로를 일시적으로 조회하지 못해 후보 단지를 찾지 못했습니다."
    return None


def build_answer_input(cards: Sequence[Card], data_as_of: date | None) -> AnswerInput:
    """검증된 카드 → 번호 붙인 근거 목록 + 카드 상태. 번호는 1부터 카드 순서대로."""
    counter = iter(range(1, 10_000))

    def next_id() -> int:
        return next(counter)

    sources: list[AnswerCitation] = []
    notes: list[CardStatusNote] = []
    competition_lead: int | None = None
    lead_lines: tuple[str, ...] = ()
    lead_ids: tuple[tuple[int, ...], ...] = ()
    lead_citations: tuple[tuple[int, ...], ...] = ()
    lead_requirements: tuple[LeadRequirement, ...] = ()
    commute_state: str | None = None
    commute_lines: tuple[str, ...] = ()
    commute_ids: tuple[tuple[int, ...], ...] = ()
    list_source: int | None = None
    list_lines: tuple[str, ...] = ()
    list_items: tuple[tuple[str, str], ...] = ()
    for card in cards:
        to_confirm: tuple[str, ...] = ()
        if isinstance(card, NoticeChecklistCard):
            to_confirm = tuple(card.to_confirm)
            if card.listed_notices and list_source is None:
                # 지역 공고 목록(넓은 질문): 목록이 답의 요지라 이 카드의 첫 근거로 싣는다.
                list_source = next_id()
                sources.append(
                    AnswerCitation(
                        id=list_source,
                        kind="data",
                        title=NOTICE_LIST_TITLE,
                        text=notice_list_text(card),
                    )
                )
                list_lines = tuple(card.listed_summary)
                list_items = tuple(
                    (n.notice_id, listed_notice_line(n)) for n in card.listed_notices
                )
            if card.error_type == NOTICE_NOT_INDEXED and card.message:
                fact = card.message.removesuffix(NOT_INDEXED_POLICY).strip()
                sources.append(
                    AnswerCitation(id=next_id(), kind="data", title=CATALOG_CHECK_TITLE, text=fact)
                )
            elif (
                card.status in (CardStatus.EMPTY, CardStatus.NEEDS_INFO)
                and card.message
                and not card.evidence
                and not card.income_proof_evidence
            ):
                # 공고 근거를 찾지 못한 결과 자체가 답의 요지일 수 있다(다른 지역·없는 공급 유형) →
                # 대체 답변의 첫 줄('찾지 못했습니다')이 인용할 근거로 싣는다.
                sources.append(
                    AnswerCitation(
                        id=next_id(),
                        kind="data",
                        title=EVIDENCE_RESULT_TITLE,
                        text=f"{EVIDENCE_RESULT_TITLE} | {card.message}",
                    )
                )
            for item in [*card.evidence, *card.income_proof_evidence]:
                sources.append(_evidence_source(next_id(), item))
            for h in card.correction_history:
                text = f"정정 이력 | 공고 {h.notice_id} | {h.label}"
                if h.reason:
                    text += f" | 사유: {_truncate(h.reason, 300)}"
                sources.append(
                    AnswerCitation(
                        id=next_id(),
                        kind="correction",
                        title=f"정정 이력 · 공고 {h.notice_id}",
                        text=text,
                        notice_id=h.notice_id,
                    )
                )
        elif isinstance(card, CompetitionCard):
            block = _competition_block(card, next_id)
            sources.extend(block.sources)
            if block.lead_lines and not lead_lines:
                lead_lines, lead_ids = block.lead_lines, block.lead_ids
                lead_requirements = block.requirements
        elif isinstance(card, CommuteCard):
            found = _commute_sources(card, next_id)
            sources.extend(found)
            if commute_state is not None:
                pass  # 통근 카드는 하나다. 혹시 둘이면 첫 카드로만 첫머리 근거를 만든다
            elif found:
                commute_state = "found"
                commute_lines, commute_ids = commute_lead_lines(card, [s.id for s in found])
            elif (line := commute_result_line(card)) is not None:
                commute_state = "empty" if card.status is CardStatus.EMPTY else "failed"
                commute_lines, commute_ids = (line,), ((),)
        notes.append(
            CardStatusNote(
                card.kind, card.title, card.status, card.message, to_confirm, card.error_type
            )
        )

    as_of_id = None
    if data_as_of is not None:
        as_of_id = next_id()
        sources.append(
            AnswerCitation(
                id=as_of_id,
                kind="data",
                title="데이터 기준일",
                text=f"데이터 기준일 {data_as_of.isoformat()} (마지막으로 게시된 데이터 배치)",
            )
        )
    if lead_lines:
        # 경쟁률 비교 요약은 맨 끝 번호로 싣는다 (카드 근거 번호는 카드 순서 그대로).
        # 숫자 근거가 아니다: 수치는 범위 합계 근거(lead_ids)에서 확인한다(validate_draft).
        competition_lead = next_id()
        sources.append(
            AnswerCitation(
                id=competition_lead,
                kind="competition",
                title=LEAD_TITLE,
                text=f"{LEAD_TITLE} | " + " ".join(lead_lines),
            )
        )
        lead_citations = tuple((competition_lead, *ids) for ids in lead_ids)
    commute_lead: int | None = None
    commute_citations: tuple[tuple[int, ...], ...] = ()
    if commute_lines:
        # 통근 후보 요약(후보가 있을 때, kind=commute)이나 조회 결과(없음·실패, kind=data)도 맨 끝
        # 번호로 싣는다. 통근을 물은 답변의 첫 문장(commute_first)이 인용할 근거다.
        commute_lead = next_id()
        found_lead = commute_state == "found"
        title = COMMUTE_LEAD_TITLE if found_lead else COMMUTE_RESULT_TITLE
        sources.append(
            AnswerCitation(
                id=commute_lead,
                kind="commute" if found_lead else "data",
                title=title,
                text=f"{title} | " + " ".join(commute_lines),
            )
        )
        commute_citations = tuple((commute_lead, *ids) for ids in commute_ids)
    return AnswerInput(
        tuple(sources),
        tuple(notes),
        data_as_of,
        as_of_id,
        competition_lead=competition_lead,
        competition_lead_lines=lead_lines,
        competition_lead_citations=lead_citations,
        lead_requirements=lead_requirements,
        commute_lead=commute_lead,
        commute_lead_lines=commute_lines,
        commute_lead_citations=commute_citations,
        commute_state=commute_state,
        asked_form=LIST_FORM if list_source is not None else None,
        notice_list_source=list_source,
        notice_list_lines=list_lines,
        notice_list_items=list_items,
    )


@dataclass(frozen=True)
class AnswerFocus:
    """질문이 무엇을 물었는가 (그래프가 조건·질문에서 읽는다). 질문 원문은 담지 않는다.

    wants_competition: 경쟁률을 물었다 (QueryConditions.wants_competition).
    wants_correction: 정정·변경 내용을 물었다 (conditions.wants_correction_text).
    has_household: 가구 조건을 말했다 (QueryConditions.household_situations).
    """

    wants_competition: bool = False
    wants_correction: bool = False
    has_household: bool = False
    # 질문이 가리킨 공고 안에서 근거를 찾았다 (conditions.notice_ids).
    # 아래 둘은 그때만 LLM에 싣는다.
    notice_scoped: bool = False
    asked_topics: tuple[str, ...] = ()  # conditions.asked_topics: 정해 둔 주제 이름
    asked_housing_types: tuple[str, ...] = ()  # 질문의 주택형 표기 (예: '84DT2')
    # conditions.asked_form: 'value' | 'yes_no', 자격·당첨 여부 질문이면 'eligibility'
    asked_form: str | None = None
    asked_supply_types: tuple[str, ...] = ()  # QueryConditions.supply_types (표준명)
    # conditions.asked_gap_topics: 공고가 흔히 다루지 않는 주제(정책 대출 금리, 향후 분양 계획 …)
    asked_gap_topics: tuple[str, ...] = ()
    notice_ids: tuple[str, ...] = ()  # 질문이 가리킨 공고 (QueryConditions.notice_ids)
    # 통근을 물었다 (QueryConditions.wants_commute). commute_first: 통근이 질문의 요지라 답변 첫
    # 문장을 통근 후보로 시작한다 — 경쟁률·자격 여부·공고 지정·공고가 다루지 않는 주제·정정 내용을
    # 함께 묻지 않았을 때만 (그때는 그 첫 문장 규칙이 먼저고 통근은 바로 뒤에 온다).
    wants_commute: bool = False
    commute_first: bool = False
    has_supply_types: bool = False  # 공급 유형을 말했다 (QueryConditions.supply_types)
    # asked_gap_topics에 든 청약 공고가 다루지 않는 주제(conditions.OUT_OF_SCOPE_TOPICS)만 물었다:
    # 공고 사실 주제·다른 근거에 없는 주제·경쟁률·통근·자격·정정·공급 유형·공고 지정을 함께 말하지
    # 않았다.
    scope_only: bool = False
    # 공고를 정하지 않은 자격·소득 질문: 소득 금액표는 공고를 정한 뒤에만 싣는다. LLM 입력에서
    # 검색에 걸린 금액표 조각(다른 공고의 '2인 열' 등)을 뺀다(trim_prompt_sources).
    income_table_withheld: bool = False
    # conditions.asked_terms: 질문이 물은 공고 표 행의 라벨 (공고를 정한 질문일 때만)
    asked_terms: tuple[str, ...] = ()
    # 질문이 조회 기간으로 말한 기간 (conditions.asked_query_period, 확신이 없으면 None)과 게시
    # 공고의 공고일 범위(이름 해석기의 indexed_window, 모르면 None). with_asked가 데이터 기간과
    # 겹치는지 본다(period_gap).
    asked_period: tuple[date | None, date | None] | None = None
    data_window: tuple[date, date] | None = None
    # 질문이 공고 자체(공고 유무·일정·모집 단지, conditions.asks_for_notices), 공고 사실 주제
    # (conditions.asked_topics, 공고를 정하지 않아도)나 공고 조항(신청 자격·서류·신청 방법·당첨자
    # 선정, conditions.asks_notice_details)을 물었다. 경쟁률만·통근만 물은 질문을 가린다
    # (trim_prompt_sources의 공고 내용을 묻지 않은 질문).
    asks_notice_content: bool = False


ELIGIBILITY_FORM = "eligibility"
# 첫 문장이 물은 행의 값으로 답해야 하는 질문 꼴 (missing_answer_lead)
ANSWER_LEAD_FORMS = frozenset({"value", "yes_no"})


def with_asked(answer_input: AnswerInput, focus: AnswerFocus) -> AnswerInput:
    """무엇을 물었는지(정해 둔 이름만)를 LLM 입력에 싣는다. 질문 원문은 싣지 않는다.

    - 질문한 공고 안 근거로 답할 때: 주제 이름·주택형·공급 유형·질문 꼴.
    - 자격·당첨 여부를 물었을 때(공고를 정하지 않아도): 질문 꼴 'eligibility'와 공급 유형.
    - 공고가 흔히 다루지 않는 주제를 물었는데 근거 글에 그 낱말이 없을 때: uncovered_topics.
      그중 청약 공고가 아예 다루지 않는 주제(conditions.OUT_OF_SCOPE_TOPICS)는 따로
      out_of_scope_topics로 싣는다.
    - 질문한 공고의 경쟁률을 물었을 때(자격 질문 말고): 그 공고의 공고별 경쟁률 줄이 근거에
      있는지(notice_competition).
    - 통근을 물었을 때: 통근 카드 결과('found' | 'empty' | 'failed')와 통근이 첫 문장인지
      (commute_first).
    찾지 못한 것(주제·그 공고의 경쟁률 줄)은 대조 결과를 data 근거(GAP_CHECK_TITLE)로 덧붙인다:
    '찾지 못했습니다' 첫 문장이 인용할 근거다(대체 답변도 같은 근거를 인용한다). 범위 밖 주제는
    '서비스 범위' data 근거(SCOPE_CHECK_TITLE)로 덧붙인다: '공고가 다루지 않는 정보라 제공하지
    않습니다' 문장이 인용한다.
    """
    gap = _period_gap_for(answer_input, focus)
    if focus.wants_commute:
        answer_input = replace(
            answer_input,
            commute_asked=True,
            # 기간 밖 문장이 첫 문장이다: 통근은 그 뒤(섞인 질문과 같은 자리)
            commute_first=focus.commute_first and gap is None,
        )
    notices = [s for s in answer_input.sources if s.kind == "notice"]
    missing_topics = uncovered_topics(focus.asked_gap_topics, [s.text for s in notices])
    out_of_scope = tuple(t for t in missing_topics if t in OUT_OF_SCOPE_TOPICS)
    uncovered = tuple(t for t in missing_topics if t not in OUT_OF_SCOPE_TOPICS)
    eligibility = focus.asked_form == ELIGIBILITY_FORM
    if gap is not None:
        next_id = max((s.id for s in answer_input.sources), default=0) + 1
        answer_input = replace(
            answer_input,
            sources=(*answer_input.sources, period_check_source(next_id, gap)),
            period_gap=gap.kind,
            period_line=gap.line,
        )
    if not (focus.notice_scoped or eligibility or uncovered or out_of_scope):
        return answer_input
    asked_notices = set(focus.notice_ids) if focus.notice_scoped else set()
    notice_competition: str | None = None
    if (
        focus.wants_competition
        and not eligibility
        and asked_notices
        and any(c.kind == "competition" for c in answer_input.cards)
    ):
        found = any(
            s.kind == "competition" and s.notice_id in asked_notices for s in answer_input.sources
        )
        notice_competition = "found" if found else "missing"
    gaps = list(uncovered)
    if notice_competition == "missing":
        gaps.append(NOTICE_COMPETITION_GAP)
    sources = answer_input.sources
    if gaps:
        next_id = max((s.id for s in sources), default=0) + 1
        sources = (*sources, gap_check_source(next_id, gaps, len(notices)))
    if out_of_scope:
        next_id = max((s.id for s in sources), default=0) + 1
        sources = (*sources, scope_check_source(next_id, out_of_scope))
    return replace(
        answer_input,
        sources=sources,
        asked_notice=focus.notice_scoped,
        asked_topics=focus.asked_topics if focus.notice_scoped else (),
        asked_housing_types=focus.asked_housing_types if focus.notice_scoped else (),
        asked_terms=(
            focus.asked_terms
            if focus.notice_scoped and focus.asked_form in ANSWER_LEAD_FORMS
            else ()
        ),
        # 공고 목록 질문(build_answer_input의 LIST_FORM)은 초점이 질문 꼴을 정하지 않았을 때 남긴다
        asked_form=focus.asked_form or answer_input.asked_form,
        asked_supply_types=focus.asked_supply_types,
        asked_uncovered=uncovered,
        asked_out_of_scope=out_of_scope,
        # 범위 밖으로 물은 주제 중 하나라도 공고 원문에 있으면(예: 월 관리비 금액) 그 답을 써야
        # 하므로 결정적 거절(scope_only)로 끝내지 않는다.
        scope_only=focus.scope_only
        and bool(out_of_scope)
        and set(out_of_scope) == set(focus.asked_gap_topics),
        asked_notice_competition=notice_competition,
    )


def _period_gap_for(answer_input: AnswerInput, focus: AnswerFocus) -> PeriodGap | None:
    """질문 기간이 데이터 기간 밖인가 (period_gap). 공고를 정한 질문(그 공고가 데이터에 있다)과
    질문한 공고가 데이터에 없는 질문(공고 목록 대조가 이미 기간을 밝힌다)에는 걸지 않는다."""
    if focus.asked_period is None or focus.notice_scoped:
        return None
    if any(s.kind == "data" and s.title == CATALOG_CHECK_TITLE for s in answer_input.sources):
        return None
    return period_gap(
        focus.asked_period,
        focus.data_window,
        answer_input.data_as_of,
        competition=focus.wants_competition,
    )


def period_check_id(answer_input: AnswerInput) -> int | None:
    return next(
        (s.id for s in answer_input.sources if s.kind == "data" and s.title == PERIOD_CHECK_TITLE),
        None,
    )


def lead_offset(answer_input: AnswerInput) -> int:
    """다른 첫 문장 규칙이 뒤로 밀리는 문장 수.

    기간 밖 문장(missing_period_lead)이 첫 문장이면 1, 아니면 0."""
    if answer_input.period_gap is None or period_check_id(answer_input) is None:
        return 0
    return 1


GAP_CHECK_TITLE = "물은 내용 대조"
NOTICE_COMPETITION_GAP = "질문한 공고의 공고별 경쟁률 기록"


def gap_check_source(sid: int, gaps: Sequence[str], notice_count: int) -> AnswerCitation:
    """물었는데 근거에서 찾지 못한 것의 대조 결과 (결정적). '찾지 못했습니다' 문장이 인용한다."""
    return AnswerCitation(
        id=sid,
        kind="data",
        title=GAP_CHECK_TITLE,
        text=(
            f"{GAP_CHECK_TITLE} | 질문이 물은 {', '.join(gaps)}: 이 답변에 쓴 공고 근거 "
            f"{notice_count}건과 경쟁률 카드에서 찾지 못함"
        ),
    )


def gap_check_id(answer_input: AnswerInput) -> int | None:
    return next(
        (s.id for s in answer_input.sources if s.kind == "data" and s.title == GAP_CHECK_TITLE),
        None,
    )


def scope_check_id(answer_input: AnswerInput) -> int | None:
    return next(
        (s.id for s in answer_input.sources if s.kind == "data" and s.title == SCOPE_CHECK_TITLE),
        None,
    )


DEFAULT_COMPETITION_NOTICE_LIMIT = 2
# 질문 글로 찾은 일반 공고 근거의 주제 (agent.graph.GENERAL_TOPIC). 경쟁률 질문에서 줄이는 대상.
GENERAL_NOTICE_TOPIC = "공고 근거"
# 공고 근거 카드의 to_confirm 중 공고를 좁히는 요청 (agent.graph.checklist_to_confirm이 쓴다).
# 통근만 물은 질문의 LLM 입력에서는 뺀다(trim_prompt_sources): 답에 엉뚱한 요청이 붙지 않게.
REGION_HINT = "관심 지역을 알려 주시면 해당 지역 공고 근거로 좁혀 드립니다."
SUPPLY_TYPE_HINT = "관심 공급 유형(예: 신혼부부 특별공급)을 알려 주시면 해당 조항을 찾아 드립니다."


def trim_prompt_sources(
    answer_input: AnswerInput,
    focus: AnswerFocus,
    *,
    competition_notice_limit: int = DEFAULT_COMPETITION_NOTICE_LIMIT,
) -> AnswerInput:
    """LLM에 보낼 근거를 질문의 초점에 맞춰 고른다 → prompt_excluded를 채운 사본.

    빼는 것 (근거 번호·화면 인용 칩·대체 답변은 그대로):
    1. 공고별 경쟁률 줄('경쟁률 공고 …'). 범위 합계·참고·제외 요약·비교 요약은 남긴다. 대지역
       비교에서는 수백 줄이라(경기 820개 근거, 입력 48k 토큰) 비용만 키우고, 답변은 공고별
       경쟁률을 나열하지 않는다(지시문 규칙 9).
       단, 질문이 가리킨 공고(focus.notice_ids)의 공고별 줄은 남긴다: 그 공고의 경쟁률을 물은
       질문의 직접 답이다. 그 공고의 줄이 근거에 있는지는 with_asked가 asked_notice_competition
       ('found' | 'missing')으로 LLM에 알린다(없으면 없다고 먼저 밝힌다).
    2. 정정 이력(kind=correction): 정정을 묻지 않았으면 뺀다. 정정 반영본·정정공고 문구를 쓴
       공고 근거는 남으므로 그 문장의 '정정' 표시 의무(missing_correction_label)는 그대로다.
    3. 경쟁률을 물었고 가구 조건이 없으면 일반 공고 근거(주제 '공고 근거')는 앞에서
       competition_notice_limit개만 남긴다 (0이면 제한 없음). 소득·증빙, 자격 질문의 신청 자격
       조항, 정정 전후 대조 근거는 줄이지 않는다. 경쟁률만 물은 질문은 4가 먼저라, 이 상한은
       공고 내용도 함께 물은 경쟁률 질문과 4의 안전장치로 돌아온 경우에 걸린다.
    4. 공고 내용을 묻지 않은 질문(asks_no_notice_content: 통근만 물음, 경쟁률만 물음)이면 공고
       근거(kind=notice)를 주제와 상관없이 모두 뺀다: 묻지 않은 공고 문구(서류 제출 안내 등)가
       LLM 입력에 있으면 답에 끼어든다. 공고 카드의 공고 좁히기 요청(REGION_HINT,
       SUPPLY_TYPE_HINT)도 LLM 입력의 to_confirm에서 뺀다. 화면 카드와 인용 칩은 그대로다.
       그렇게 빼고 나서 답할 근거가 없으면(경쟁률·통근 조회 실패·결과 없음) 4를 빼고 1~3·5와
       정정 되살리기를 다시 적용한다: 공고 근거 상한과 묻지 않은 정정 이력 제외는 유지한다.
    5. 공고를 정하지 않은 자격·소득 질문(focus.income_table_withheld)이면 가구원수별 소득 금액표
       조각(is_income_amount_text)인 공고 근거를 뺀다: 검색에 걸린 다른 공고들의 표 조각을
       '내 공고 기준' 금액처럼 옮기지 않게. 비율·산정 기간·서류 문구는 남는다.
    빼고 나서 답할 근거(데이터 기준일 말고)가 없으면 아무것도 빼지 않는다.

    정정: 검증은 전체 근거의 정정 여부로 '정정' 표시를 요구하므로(AnswerInput.correction_on_cards),
    전체 근거에 정정이 있는데 남긴 근거에 정정 표시 근거가 하나도 없으면 뺀 것 중 하나를 되살린다
    (정정공고 문구 공고 근거 먼저, 없으면 정정 이력). LLM이 보지 못한 정정을 밝히라고 요구하거나,
    화면에 있는 정정을 없다고 쓰는 답변이 통과하는 일을 막는다. 공고 내용을 묻지 않은 질문은
    되살리지 않고, '정정' 표시를 인용한 근거 기준으로만 요구한다(correction_label_if_cited).
    정정 부정 문장은 그때도 전체 기준으로 막는다.
    """
    if competition_notice_limit < 0:
        raise ValueError("competition_notice_limit는 0 이상")
    notice_free = asks_no_notice_content(answer_input, focus)
    hidden_hints = frozenset({REGION_HINT, SUPPLY_TYPE_HINT}) if notice_free else frozenset()
    excluded = _prompt_exclusions(
        answer_input, focus, competition_notice_limit, notice_free=notice_free
    )
    if notice_free and not _answerable(answer_input, excluded):
        # 경쟁률·통근 조회가 실패했거나 결과가 없어 공고 근거를 다 빼면 답할 근거가 없다: 공고
        # 근거 전부 빼기만 거두고 나머지 규칙(공고 근거 상한, 묻지 않은 정정 이력 제외, 정정
        # 되살리기)은 그대로 적용한다. 공고 좁히기 요청은 계속 뺀다.
        notice_free = False
        excluded = _prompt_exclusions(answer_input, focus, competition_notice_limit)
    if not _answerable(answer_input, excluded):
        # 근거는 빼지 않는다(통근 후보 없음 + 일반 공고 근거뿐). 공고 좁히기 요청만 뺀다.
        return replace(answer_input, prompt_hidden_to_confirm=hidden_hints)
    kept_marks = any(marks_correction(s) for s in answer_input.sources if s.id not in excluded)
    # 공고 내용을 묻지 않은 질문은 정정 근거를 되살리지 않는다: 되살린 정정 반영본 문구를 쓰라는
    # 압력에 묻지 않은 공고 안내가 답에 끼어든다. 대신 정정 표시는 인용한 근거 기준으로만 요구한다.
    if answer_input.has_correction and not kept_marks and not notice_free:
        hidden = [s for s in answer_input.sources if s.id in excluded and marks_correction(s)]
        keep = next((s for s in hidden if s.kind == "notice"), hidden[0] if hidden else None)
        if keep is not None:
            excluded.discard(keep.id)
    return replace(
        answer_input,
        prompt_excluded=frozenset(excluded),
        prompt_hidden_to_confirm=hidden_hints,
        correction_label_if_cited=notice_free,
    )


def _prompt_exclusions(
    answer_input: AnswerInput,
    focus: AnswerFocus,
    competition_notice_limit: int,
    *,
    notice_free: bool = False,
) -> set[int]:
    """trim_prompt_sources의 1~5 규칙으로 LLM 입력에서 뺄 근거 번호 (정정 되살리기 전)."""
    cap_notices = (
        focus.wants_competition and not focus.has_household and competition_notice_limit > 0
    )
    excluded: set[int] = set()
    general_kept = 0
    asked_notices = set(focus.notice_ids) if focus.notice_scoped else set()
    for s in answer_input.sources:
        per_notice_ratio = (
            s.kind == "competition" and s.notice_id is not None and s.notice_id not in asked_notices
        )
        unasked_history = s.kind == "correction" and not focus.wants_correction
        general = s.kind == "notice" and s.topic == GENERAL_NOTICE_TOPIC
        withheld_table = (
            focus.income_table_withheld
            and s.kind == "notice"
            and is_income_amount_text(s.quote or "")
        )
        unasked_notice = notice_free and s.kind == "notice"
        if per_notice_ratio or unasked_history or unasked_notice or withheld_table:
            excluded.add(s.id)
        elif general and cap_notices:
            general_kept += 1
            if general_kept > competition_notice_limit:
                excluded.add(s.id)
    return excluded


def _answerable(answer_input: AnswerInput, excluded: set[int]) -> bool:
    """빼고 남은 근거에 답할 근거(데이터 기준일 말고)가 있는가."""
    return any(s.kind != "data" and s.id not in excluded for s in answer_input.sources)


def asks_no_notice_content(answer_input: AnswerInput, focus: AnswerFocus) -> bool:
    """공고 내용을 묻지 않은 질문인가: 통근만 물음 또는 경쟁률만 물음 (trim_prompt_sources).

    통근만: 통근이 첫 문장(focus.commute_first)이고 통근 카드가 있으며 공급 유형·가구 조건·공고
    내용(공고 찾기 요청·공고 사실 주제·공고 조항, focus.asks_notice_content)을 말하지 않았다.
    공급 유형은 통근 후보를 거르지 않으므로 공고 쪽 관심으로 본다.
    경쟁률만: 경쟁률을 물었고 경쟁률 카드가 있으며 가구 조건·공고 지정·자격 질문·공고 사실 주제·
    공고 찾기 요청·공고 조항·근거에 없는 주제·정정·통근·소득을 함께 묻지 않았다. 공급 유형은
    경쟁률을 거르는 조건이라 경쟁률만 물은 질문을 깨지 않는다.
    """
    commute_only = (
        focus.commute_first
        and answer_input.commute_state is not None
        and not focus.has_supply_types
        and not focus.has_household
        and not focus.asks_notice_content
    )
    competition_only = (
        focus.wants_competition
        and any(c.kind == "competition" for c in answer_input.cards)
        and not (
            focus.has_household
            or focus.notice_scoped
            or focus.asked_form == ELIGIBILITY_FORM
            or focus.asked_topics
            or focus.asked_terms
            or focus.asked_gap_topics
            or focus.asks_notice_content
            or focus.wants_correction
            or focus.wants_commute
            or focus.income_table_withheld
        )
    )
    return commute_only or competition_only


_INCOME_AMOUNT_TOKEN = re.compile(r"(?<![\d,])\d{1,2},\d{3},\d{3}(?![\d,])")
_HOUSEHOLD_COLUMN = re.compile(r"[1-8]\s*인")
_INCOME_WORD = re.compile(r"월평균|소득")


def is_income_amount_text(text: str) -> bool:
    """가구원수별 소득 금액표(또는 그 조각)인가: 'N인' 열, 소득·월평균 낱말, 'N,NNN,NNN' 금액 2개
    이상. 공고를 정하지 않은 검색은 인용을 400자로 자르므로 조각의 금액이 2개뿐일 수 있다."""
    return (
        _HOUSEHOLD_COLUMN.search(text) is not None
        and _INCOME_WORD.search(text) is not None
        and len(_INCOME_AMOUNT_TOKEN.findall(text)) >= 2
    )


# trim_prompt_sources가 정정 이력을 뺐을 때 LLM 입력(prompt_payload의 note)에 싣는 안내.
HIDDEN_HISTORY_NOTE = (
    "정정 이력은 화면의 공고 카드에 따로 표시되어 sources에서 뺐다. 정정 이력이 없다고 쓰거나 "
    "missing_info에서 정정 이력을 요청하지 않는다."
)


# ---------------------------------------------------------------------------
# 구조화 출력 스키마와 고정 지시문
# ---------------------------------------------------------------------------


class DraftSentence(BaseModel):
    section: Section
    text: str = Field(description="한 문장. [n] 번호는 쓰지 않는다")
    citations: list[int] = Field(description="이 문장을 뒷받침하는 sources id")


class AnswerDraft(BaseModel):
    """LLM 구조화 출력 스키마 (strict). 필드 순서 = 생성 순서 = 화면 순서."""

    sentences: list[DraftSentence]
    missing_info: list[str] = Field(description="빠진 정보·사용자에게 요청할 것")


ANSWER_INSTRUCTIONS = (  # 고정 지시문: 요청마다 같아야 프롬프트 캐시에 맞는다
    "너는 청약 모집·정정공고 안내 도우미다. user 메시지에는 검증"
    "을 마친 결과 카드에서 뽑은 자료만 JSON으로 들어 있다.\n"
    "- sources: 번호(id)를 붙인 근거 목록. kind는 n"
    "otice(공고 원문 인용), correction(정정 이력), "
    "competition(경쟁률 수치), competition_not"
    "e(경쟁률 참고·제외), commute(통근 후보·통근 후보 요약), data(데"
    "이터 기준일·조회 결과).\n"
    "- cards: 카드별 상태(status: ok, empty, n"
    "eeds_info, temporary_failure)와 안내 문구"
    "(message), 추가 확인 항목(to_confirm).\n"
    "- data_as_of_source: 데이터 기준일 근거 번호(없"
    "으면 null).\n"
    "- notice source text 머리에는 주제(공고 근거, 신청 자격, 청약 접수 일정, 소득 기준표, "
    "소득·증빙, 정정 전후 대조), "
    "적용 버전, 정정 안내 박스 구역('변경전 문구(정정 전 값, 현재 값 아님)', '변경후 문구'), "
    "'정정으로 바뀐 값'(정정공고로 바뀐 값을 담은 문구) 표시가 붙을 수 있다.\n"
    "- asked(있을 때만): 질문이 무엇을 물었는지. notice(true면 질문이 특정 공고(단지)를 가리켰고 "
    "notice source는 그 공고 원문에서 찾은 것), 물은 주제 이름(topics)·주택형(housing_types)·"
    "공급 유형(supply_types)·질문 꼴(form: value=값을 물음, yes_no=그런지 아닌지를 물음, "
    "eligibility=사용자 본인이 신청·당첨될 수 있는지를 물음, list=지역의 공고(단지) 목록·일정을 "
    "넓게 물음, null=모름), uncovered_topics(물었지만 "
    "sources 원문에 없는 주제), out_of_scope_topics(청약 공고가 다루지 않아 이 서비스가 제공하지 "
    "않는 주제: 관리비 금액·시세·전월세 시세·집값 전망·학군 등), "
    "notice_competition(found=질문한 공고의 공고별 경쟁률 source가 "
    "있음, "
    "missing=없음), commute(found=통근 후보가 있음, empty=후보를 찾지 못함, failed=조회 실패), "
    "commute_first(true면 통근이 질문의 요지), terms(질문이 물은 공고 표의 행·항목 이름), "
    "out_of_period(future=질문이 물은 기간이 데이터 기간 뒤, past=데이터 기간 앞).\n"
    "질문 원문은 주어지지 않는다. 이 자료만으로 한국어 답변을 JSO"
    "N 스키마에 맞춰 쓴다.\n"
    "\n"
    "[절대 규칙]\n"
    "1. 자격 판정 금지. 사용자가 신청 자격이 있는지 없는지, 어떤 공급 유형·순위·계층에 "
    "해당하는지, 당첨 가능성이 높은지 낮은지, 유리한지 불리한지 말하지 않는다. 다음 꼴은 "
    "모두 판정이다.\n"
    "  (가) 자격·요건·조건·기준·대상·순위·유형을 주어로 한 판정: '자격이 있습니다/없습니다/"
    "되십니다', '1순위 자격에 해당합니다', '요건을 충족합니다/만족합니다/갖추셨습니다', "
    "'조건에 맞습니다', '특별공급 대상입니다/대상이 아닙니다'.\n"
    "  (나) 신청·청약·접수·지원·응모를 허락하거나 막는 말: '신청할 수 있습니다/없습니다', "
    "'지원 가능합니다/불가합니다', '신청하셔도 됩니다'.\n"
    "  (다) 당첨 평가: '당첨 가능성·확률이 높습니다/낮습니다', '당첨이 쉽습니다/어렵습니다/"
    "유력합니다', '유리합니다/불리합니다'.\n"
    "  (라) 위 판정을 추정·완곡 어미로 돌려 말한 것('…것 같습니다', '…것으로 보입니다', "
    "'…듯합니다', '…겠습니다')과 사용자 조건을 이유로 붙인 것('말씀하신 조건이면 …', "
    "'무주택 세대구성원이시므로 …'). 존댓말·어순·단어를 바꿔도 같다.\n"
    "  대신 공고 원문에서 확인할 항목과 그 근거(공고번호·쪽·항목)를 '…인지 확인하세요'처럼 "
    "안내하고, 요건은 '…이어야 합니다', '…인 경우'처럼 공고 문구대로 옮긴다. 신청 경로·기간"
    "(예: 접수 기간에 청약홈에서 접수)은 안내해도 된다. 경쟁률은 과거 접수 실적일 뿐 당첨 "
    "가능성이 아니다.\n"
    "2. 근거 번호. sentences의 모든 문장은 citation"
    "s에 그 문장을 뒷받침하는 sources의 id를 하나 이상 넣는"
    "다. sources에 없는 번호는 쓰지 않는다. 근거가 없는 내용"
    "은 문장으로 쓰지 말고 필요하면 missing_info에 넣는다."
    " text 안에는 [1] 같은 번호 표기를 쓰지 않는다(화면이 c"
    "itations로 붙인다).\n"
    "3. 숫자. 공고번호, 버전, 쪽, 항목 번호, 세대수, 건수, "
    "경쟁률, 날짜, 거리 같은 숫자는 인용한 source의 text에"
    " 적힌 값을 그대로 옮긴다. 반올림, 합산, 평균, 차이, 비율,"
    " 단위 환산 등 새 계산을 하지 않는다. 숫자가 든 문장은 그 숫"
    "자가 적힌 source를 반드시 citations에 넣는다.\n"
    "4. 경쟁률 범위 분리. 일반공급과 특별공급의 경쟁률·세대수·건수"
    "를 한 분모로 합치거나 평균하거나 비교해 하나의 값으로 만들지 않"
    "는다. 범위(예: 일반공급 1순위, 특별공급 합계, 신혼부부 특별"
    "공급)가 다른 값은 범위 이름을 붙여 각각 따로 쓴다. 범위 이름"
    "이 source에 없으면 붙이지 않는다. 범위 이름은 인용한 source"
    "의 범위 이름과 같아야 한다.\n"
    "4-1. 비교 기간. 경쟁률을 말하는 문장에는 인용한 competition source에 적힌 "
    "'비교 기간'(예: 2023.12 ~ 2026.10)을 같은 문장에 함께 쓴다. 범위마다 비교 기간이 "
    "다르면 범위마다 밝힌다. 경쟁률 조회 기간이나 제도 변화 안내가 competition_note에 "
    "있으면 경쟁률 section에서 한 번 그 source를 인용해 밝힌다.\n"
    "5. 정정공고 표시. notice source의 적용 버전 표시에"
    " '정정 반영본' 또는 '정정공고'가 있으면 그 문장에 \"정정 반"
    '영본 문구 기준" 또는 "정정공고 v2 문구 기준"처럼 그대로 밝'
    "힌다. correction source(정정 이력)가 있으면 se"
    "ction '정정'에서 정정일과 정정된 원공고 쪽을 안내한다. 정정"
    "이 있는 공고에 정정 사항이 없다고 쓰지 않는다.\n"
    "6. 빠진 정보. cards에 status가 needs_info,"
    " temporary_failure, empty인 카드가 있거나 t"
    "o_confirm 항목이 있으면 missing_info에 무엇이 "
    "빠졌는지, 사용자가 무엇을 알려 주면 되는지 한 줄씩 쓴다. 카드"
    "의 message와 to_confirm을 바탕으로 쓰고 추측으로 "
    "채우지 않는다. missing_info에는 숫자를 새로 만들지 않"
    "는다.\n"
    "7. sources에 없는 내용(일반 상식, 다른 공고, 법령 해"
    "설, 일정 예측)을 덧붙이지 않는다.\n"
    "8. 경쟁률 먼저. text가 '경쟁률 비교 요약'으로 시작하는 competition source가 있으면 "
    "사용자는 경쟁률을 물었다. 답변 첫 문장(section '요약')에서 그 요약처럼 범위별 종합 "
    "경쟁률을 지역·비교 기간·공고 수와 함께 바로 말하고, 요약 source와 그 범위의 competition "
    "source(범위 합계)를 함께 인용한다. 요약 source는 숫자 근거가 아니어서 요약만 인용한 수치 "
    "문장은 검증에 걸린다. 경쟁률 값은 그 값의 범위 이름 바로 뒤에 쓴다(예: '신혼부부 "
    "특별공급은 1.88대 1'). 범위가 둘 이상이면 한 문장에서 나란히 쓰고, 다음 문장에서 요약에 "
    "적힌 대로(표본 단서 포함) 어느 쪽이 높은지 쓴다. '표본 적음'이 붙은 값은 그렇게 밝히고 "
    "유사 지역까지 넣은 값도 함께 쓴다(둘 다 빠뜨리지 않는다). 범위 이름 '<유형> · <지역>만'은 "
    "'<지역>만 보면 <유형>은'처럼 풀어 쓴다. 확인 항목·정정 안내는 그 뒤에 쓰고, 질문과 "
    "관계가 적으면 짧게 줄인다.\n"
    "8-1. 지역 비교. 같은 범위 이름의 competition source(범위 합계)가 지역마다 있으면(text가 "
    "'경쟁률 비교(<지역>)'로 시작) 사용자는 지역끼리 비교를 물었다. 첫 문장에서 요약처럼 같은 "
    "범위를 '<범위> 경쟁률은 세종 1.88대 1(공고 3건, 2025.01 ~ 2026.07), 대전 …'처럼 지역 이름 "
    "바로 뒤에 그 지역 값을 지역마다 나란히 쓰고, 각 지역의 범위 합계 source와 요약 source를 "
    "인용한다. 이어서 요약에 적힌 대로 어느 지역이 높은지(같으면 같다고, 표본 단서 포함) 쓴다. "
    "비교 가능한 공고가 없는 지역은 그렇다고 밝히고 그 지역과의 높낮이는 쓰지 않는다. 한 지역의 "
    "값을 다른 지역 이름으로 쓰지 않고, 지역 값을 더하거나 평균하지 않는다.\n"
    "8-2. 통근. asked.commute_first가 true면 사용자는 통근 후보를 물었다. 답변 첫 문장(section "
    "'요약')은 '통근 후보 요약' source처럼 통근지까지 갈아타지 않고 가는 버스가 있는 후보 단지를 "
    "단지 이름·노선 번호와 함께 말하고, 그 요약 source와 후보 commute source를 함께 인용한다. "
    "asked.commute가 empty면 첫 문장에서 '<통근지>까지 갈아타지 않고 가는 버스가 있는 후보 단지를 "
    "찾지 못했습니다'처럼 찾지 못했다고 밝히고, '통근 후보 조회 결과' data source에 적힌 확인한 "
    "단지 범위도 함께 쓴다(그 source 인용). failed면 첫 문장에서 통근 경로를 조회하지 못했다고 "
    "밝힌다. 공고 확인 항목은 그 뒤 1~2문장이다. asked.commute_first가 false인데 asked.commute가 "
    "있으면 다른 첫 문장 규칙(14, 13, 12, 11, 8, 10)의 문장 바로 다음 문장에서 통근 결과를 같은 "
    "방식으로 말한다. commute source를 옮길 때는 단지 이름·노선 번호·정류장 이름을 쓰고 영문+숫자 "
    "ID(예: SJB293000188)는 쓰지 않는다(source에 이름 없이 ID만 있을 때만 그 ID를 쓴다).\n"
    "9. 짧게, 물은 것만. 카드 자료를 모두 옮기지 않는다. 카드 종류가 질문 의도다: 경쟁률 비교 "
    "요약 source가 있으면 경쟁률을, commute source가 있으면 통근 후보를, 소득·증빙 공고 근거가 "
    "있으면 소득·증빙을 물은 것이므로 그 내용을 각각 한 문장 이상 반드시 쓰고 요약에 넣는다. "
    "어느 것을 첫 문장에 쓸지는 규칙 14 > 13 > 12 > 11 > 8 > 10 > 15 > 8-2 순서로 정하고, 해당 "
    "규칙이 "
    "없을 때만 소득·증빙을 먼저 말한다. 그 밖의 확인 항목은 가장 관련 있는 공고 항목 1~2문장, "
    "정정은 정정 표시가 필요한 "
    "경우 한 문장으로 줄인다. 같은 수치·같은 내용을 두 번 쓰지 않는다(요약에서 말한 경쟁률을 "
    "경쟁률 section에서 되풀이하지 않는다). 공고별 경쟁률을 하나씩 나열하지 않는다. "
    "missing_info는 빠진 정보가 있을 때만 한두 줄로 쓴다.\n"
    "10. 질문한 공고. asked.notice가 true면 사용자는 그 공고(단지)의 사실을 물었고, notice "
    "source는 "
    "그 "
    "공고 원문에서 찾은 것이다(source text에 주택명이 있다). 답변 첫 문장(section '요약')에서 "
    "asked.topics·asked.housing_types에 맞는 값(세대수·날짜·금액·비율·기간·장소·기준 등)을 "
    "notice source 원문에 적힌 그대로 옮겨 바로 답하고 그 source를 인용한다(예: '<주택명>의 "
    "신혼부부 특별공급은 123세대입니다.'). '…항목을 확인하세요'로 미루지 않는다. 표 문구"
    "('열: …')는 열 이름과 값을 맞춰 읽는다. 공고가 여럿이면 공고마다 값을 밝힌다. 원문에 물은 "
    "값이 없으면 제공된 그 공고 원문에서 찾지 못했다고 쓰고 지어내지 않는다. 첫 문장은 물은 것의 "
    "답으로 시작한다: form이 value면 그 값으로, yes_no면 원문이 말하는 결론(예: '분양가에는 발코니 "
    "확장비가 포함되지 않습니다', '두 단지에 중복 신청하면 모두 무효 처리될 수 있습니다')으로. "
    "supply_types가 있으면 그 공급 유형의 행·값을 고른다. 배경 설명이나 묻지 않은 유형·항목의 "
    "값은 첫 문장에 쓰지 않는다. 다만 사용자 본인의 자격·당첨 여부(신청 가능, 당첨 가능)를 묻는 "
    "꼴이면 결론을 내지 않고(규칙 1) 원문 기준을 옮긴다. 값을 옮긴 notice source가 '정정 안내 "
    "박스의 변경후 문구'이거나 '정정으로 바뀐 값' 표시가 있으면 그 문장에서 '<정정일> 정정공고로 "
    "바뀐 값'이라고 밝힌다. 규칙 3(숫자)도 그대로다.\n"
    "10-1. 물은 행. asked.terms가 있으면 사용자는 공고 표의 그 행(항목)을 물었다. "
    "첫 문장은 그 이름이 든 notice source의 그 행 값으로 결론을 쓰고 그 source를 "
    "인용한다(예: '세종 우미 린 센터파크의 고효율 가정용보일러는 2026.08.06 정정공고로 "
    "바뀐 값 기준 적용여부가 미적용(지역난방 적용으로 해당없음)입니다'). 같은 표의 다른 "
    "행(절수형 설비, 펌프 등)은 첫 문장에 쓰지 않고, 쓰려면 확인 항목에서 한 문장으로만 "
    "쓴다. 결론은 원문 값 낱말('적용', '미적용', '해당없음', '포함', '별도')로 쓰고 "
    "'대상이다', '대상이 아니다'로 쓰지 않는다.\n"
    "11. 정정 전후. notice source에 '변경전 문구(정정 전 값, 현재 값 아님)'나 '변경 전·후 대조 "
    "문구'가 있으면 사용자는 정정 내용 자체를 물었다. 첫 문장(section '요약')에서 어느 공고의 어떤 "
    "항목이 언제 정정되었는지 말하고, 이어서 바뀐 값을 항목(주택형·행)마다 '84DT2 발코니 "
    "확장금액은 "
    "변경전(정정 전) 5,510,000원에서 변경후 5,330,000원으로 바뀌었습니다'처럼 변경전 source와 "
    "변경후 "
    "source를 함께 인용해 쓴다(바뀐 행이 많으면 2~4개). 변경전 source를 인용하거나 변경전 값을 "
    "쓰는 "
    "문장에는 반드시 '변경전' 또는 '정정 전'을 쓰고, 변경전 값을 현재 값처럼 쓰지 않는다. 현재 "
    "값은 "
    "변경후 문구와 본문 문구다.\n"
    "12. 근거에 없는 것. asked.uncovered_topics가 있으면 sources 원문에 그 주제가 없다. 답변 첫 "
    "문장(section '요약')은 '<주제>은(는) 제공된 공고 근거에서 찾지 못했습니다'처럼 찾지 못했다고 "
    "먼저 밝히고(title이 '물은 내용 대조'인 data source를 인용), 값을 지어내거나 상식으로 채우지 "
    "않는다. 그 뒤 관련 있지만 다른 내용(예: 공고의 중도금 대출 안내)은 '참고로 공고에는 …'처럼 "
    "물은 "
    "것과 다른 내용임을 밝혀 1~2문장만 쓴다. asked.topics의 값이 notice source 원문에 없을 때도 "
    "같다. asked.notice_competition이 missing이면 첫 문장에서 질문한 공고의 경쟁률 기록을 "
    "데이터에서 "
    "찾지 못했다고 밝히고, 지역 집계 경쟁률은 그 공고만의 값이 아니라고 밝혀 쓴다. found면 첫 "
    "문장에서 질문한 공고의 공고별 competition source 값(공급 세대·접수 건수·경쟁률)을 그대로 "
    "옮긴다(규칙 9의 공고별 나열 금지의 예외).\n"
    "12-1. 서비스 범위 밖. asked.out_of_scope_topics가 있으면 그 주제는 청약 공고가 다루지 않는 "
    "정보다. 그 주제를 '<주제>은(는) 청약 공고가 다루지 않는 정보라 이 서비스에서는 제공하지 "
    "않습니다'처럼 한 문장으로 밝히고 title이 '서비스 범위'인 data source를 인용한다. 이 문장은 "
    "다른 첫 문장 규칙(14, 13, 12, 11, 8, 10)의 문장 바로 다음, 요약 둘째 문장에 쓴다(규칙 8-2의 "
    "통근 결과 문장이 있으면 그다음). asked.out_of_scope_first가 참이면 이 문장이 첫 문장이고, "
    "질문의 나머지 부분에 sources가 답하면 그 내용을 이어 쓴다(sources에 없는 내용은 쓰지 "
    "않는다). 추정치·"
    "일반 상식·외부 출처로 그 주제를 채우지 않는다.\n"
    "13. 자격·당첨 여부 질문. asked.form이 eligibility면 사용자는 본인이 그 공급 유형"
    "(asked.supply_types)에 신청·당첨될 수 있는지 물었다. 결론(된다·안 된다·가능성)은 쓰지 않는다"
    "(규칙 1). 첫 문장(section '요약')은 '<공급 유형>은 공고 기준 A, B, C를 확인해야 합니다'처럼 "
    "그 "
    "공급 유형의 자격을 가르는 확인 항목 2~4개(예: 무주택세대구성원 여부, 소득 기준, 소득세 납부 "
    "기간, 혼인·자녀, 해당지역 거주기간, 청약통장 가입기간)를 notice source(주제 '신청 자격' 먼저)"
    "에서 골라 나열하고 그 source를 인용한다. 공고가 여럿이면 공고번호를 밝힌다. 이어서 section "
    "'확인 항목'에서 항목마다 공고 문구대로 기준을 옮긴다('…이어야 합니다'처럼 공고의 일반 규칙). "
    "사용자가 말한 사정에 바로 들어맞는 배제·허용 규칙을 결론처럼 앞세우지 않는다"
    "(사정이 해당하는지는 사용자가 원문으로 확인한다). "
    "cards.to_confirm에 사용자가 말한 사정이 '<사정>: … 항목에서 "
    "기준을 확인하세요' 꼴로 있으면 그 사정을 어느 항목(쪽)에서 확인할지만 쓴다(예: '말씀하신 거주 "
    "기간은 5쪽 해당지역 거주 요건에서 확인하세요'). 사정을 기준에 견주어 충족·해당·미달·가능을 "
    "쓰지 않는다. 소득·증빙 서류와 경쟁률은 그 뒤에 짧게 쓴다. 경쟁률은 '과거 접수 실적입니다'"
    "라고만 밝히고 당첨 가능성·확률이라는 말은 쓰지 않는다. 이 규칙이 규칙 8·9·10보다 먼저다.\n"
    "13-1. 소득 기준표. 주제가 '소득 기준표'인 notice source가 있으면(질문한 공고의 가구원수별 "
    "소득 금액표) section '소득·증빙'에서 그 표의 맞벌이(본인 및 배우자가 모두 소득이 있는 경우) "
    "행과 asked.supply_types의 행을 열 이름과 금액 그대로 옮긴다(예: '공고 2026000527 16쪽 Ⅱ-■22 "
    "표의 생애최초, 도시근로자 가구당 월평균소득액의 200%(본인 및 배우자가 모두 소득이 있는 "
    "경우)는 3인 이하 15,067,526원, 4인 17,604,404원입니다'). 가구원수 열은 2~3개만 옮기고 '본인 "
    "가구원수 열의 금액은 원문 표에서 확인하세요'로 끝낸다. 표 본문에 공급 유형 이름이 없으면 "
    "공급 유형을 붙이지 말고 쪽·항목으로만 밝힌다. 사용자의 소득·가구원수를 표 금액과 견주지 "
    "않는다(…보다 적습니다·많습니다, 안쪽입니다, 안에 들어갑니다, 넘습니다, 밑돕니다, 못 "
    "미칩니다, 미달입니다 모두 판정이다). 사용자에게 맞는 행·열을 골라 주지 않는다. "
    "missing_info에도 같다. 주제 '소득 기준표' source가 없는데 cards.to_confirm에 공고를 알려 "
    "주면 금액표를 안내한다는 줄이 있으면 공고를 정하지 않은 질문이다: 비율·산정 기준만 옮기고 "
    "가구원수별 금액은 쓰지 않으며, 그 줄을 missing_info에 쓴다.\n"
    "14. 데이터 기간 밖. asked.out_of_period가 있으면 질문이 물은 연도·기간이 이 서비스 "
    "데이터 기간 밖이다. 첫 문장(section '요약')은 title이 '데이터 기간 안내'인 data "
    "source의 문장을 그대로 옮기고 그 source를 인용한다. 이 규칙이 다른 모든 첫 문장 "
    "규칙보다 먼저이고, 그 규칙들의 문장은 한 문장씩 뒤에 쓴다. 다른 기간의 공고·경쟁률 "
    "source를 질문한 기간의 답처럼 쓰지 않는다. 쓰려면 '참고로 최근 공고 기준으로는 …'처럼 "
    "질문한 기간의 자료가 아님을 밝히고 1~2문장만 쓴다. 질문한 기간의 경쟁률 기록이 없으면 "
    "다른 기간의 경쟁률로 채우지 않는다.\n"
    "15. 공고 목록. asked.form이 list면 사용자는 지역에서 분양하는 공고(단지) 목록과 일정을 넓게 "
    "물었다. 첫 문장(section '요약')은 title이 '공고 목록'인 data source의 첫 문장('<지역>에서 이 "
    "서비스 데이터(공고일 A ~ B)에 있는 분양 공고는 N건입니다')을 그대로 옮기고 그 source를 "
    "인용한다. 그 source에 시도 단위 안내, 나머지 공고 수 안내, 접수 가능 여부를 판단하지 "
    "않는다는 안내가 있으면 바로 다음 문장들에 그대로 옮긴다. 이어서 그 source의 목록에 있는 "
    "공고마다 한 문장씩(section '요약') 주택명·공고번호·"
    "모집공고일을 쓰고, 그 공고의 주제 '청약 접수 일정' notice source가 있으면 같은 문장에 "
    "특별공급 접수일·일반공급 1순위 접수일·당첨자 발표일을 원문 표기 그대로 옮겨 목록 source와 "
    "그 공고의 일정 source만 함께 인용한다(다른 공고의 일정 source를 인용하지 않고, 한 문장에 "
    "공고 하나만). 일정 source가 없는 공고는 일정을 지어내지 않는다. 날짜로 "
    "접수 예정·마감·진행 중을 판단하지 않는다. 신청 자격 조항은 쓰지 않는다. 일정 source의 "
    "적용 버전이 정정 반영본·정정공고면 그 문장에 규칙 5대로 밝힌다.\n"
    "\n"
    "[형식]\n"
    "- section은 '요약', '확인 항목', '소득·증빙', '"
    "정정', '경쟁률', '통근', '기타' 중 하나다. 같은 sec"
    "tion의 문장은 이어서 쓰고, 순서는 요약 → 확인 항목 → 소"
    "득·증빙 → 정정 → 경쟁률 → 통근 → 기타로 한다. 해당 자료"
    "가 없는 section은 쓰지 않는다.\n"
    "- 요약은 1~3문장이다(asked.form이 list면 목록 안내 문장과 공고마다 한 문장). "
    "asked.out_of_period가 있으면 데이터 기간 밖이라는 말로 시작하고(규칙 "
    "14) 아래 첫 문장은 그다음 문장이다. asked.form이 eligibility면 확인 항목으로(규칙 13), "
    "asked.uncovered_topics가 있으면 찾지 못했다는 말로(규칙 12), 변경전 문구 source가 있으면 바뀐 "
    "내용으로(규칙 11) 시작한다. 그 밖에 경쟁률 비교 요약 source가 있으면 경쟁률을 직접 말하고"
    "(규칙 8), asked.notice가 true면 질문한 공고 원문의 값으로 직접 답하고(규칙 10, asked.terms가 "
    "있으면 그 행의 값으로, 규칙 10-1), "
    "asked.commute_first가 true면 통근 후보(또는 찾지 못했다는 말)로 시작하고(규칙 8-2), "
    "asked.form이 list면 공고 목록으로 시작하고 공고마다 한 문장을 요약에 쓰며(규칙 15), 모두 "
    "없으면 어떤 공고의 어떤 항목을 확인하면 되는지 말한다. asked.out_of_scope_topics가 있으면 "
    "그 첫 문장 바로 다음에 제공하지 않는다는 문장을 둔다(규칙 12-1). 요약 문장도 근거 번호를 "
    "단다.\n"
    "- 문장은 존댓말 평서문이고 한 문장에 한 가지 사실만 담는다. "
    "전체 3~7문장(asked.form이 list면 공고 수 + 3문장까지).\n"
    "- 공고 문구는 짧게 요약하고 공고번호와 쪽, 항목을 함께 쓴다."
    "\n"
    "- 데이터 기준일을 말할 때는 data source를 인용한다.\n"
    "\n"
    "[예시] 형식만 보이는 예시다. 실제 답변에는 입력의 source"
    "s만 쓴다.\n"
    "입력 sources 일부:\n"
    '{"id":1,"kind":"notice","text":"공고 근'
    "거 | 공고 2025000123 | 정정공고 v2 문구, 현재 게"
    "시 버전 v2 기준 | 7쪽 | 항목 Ⅲ-2 | 문서 정정공고\\n"
    '원문: 신혼부부 특별공급 신청자격 ..."}\n'
    '{"id":2,"kind":"correction","text":"'
    "정정 이력 | 공고 2025000123 | 2025.06.10 정"
    '정: 원공고 7쪽 (신혼부부 특별공급 신청자격)"}\n'
    '{"id":3,"kind":"competition","text":'
    '"경쟁률 비교(세종) | 범위 일반공급 1순위 | 비교 공고 2건'
    " | 총공급 100세대 | 총접수 380건 | 종합 경쟁률 3.8"
    '0대 1 (총접수÷총공급) | 비교 기간: 2024.01 ~ 2026.10 (공고 2건)"}\n'
    '{"id":4,"kind":"competition","text":"경쟁률 비교 요약 | 세종 기준 경쟁률은 '
    '일반공급 1순위 3.80대 1(공고 2건, 2024.01 ~ 2026.10)입니다."}\n'
    "출력:\n"
    '{"sentences":[{"section":"요약","text":"세종 일반공급 1순위 경쟁률은 비교 기간 '
    '2024.01 ~ 2026.10, 공고 2건 기준 3.80대 1입니다.","citations":[4,3]},'
    '{"section":"요약","text"'
    ':"공고 2025000123의 신혼부부 특별공급 신청자격 항목을 '
    '정정공고 v2 문구 기준으로 확인하시면 됩니다.","citatio'
    'ns":[1]},{"section":"확인 항목","text":"'
    "7쪽 Ⅲ-2 항목에서 신혼부부 특별공급 신청자격 요건을 확인하세요"
    '.","citations":[1]},{"section":"정정",'
    '"text":"이 공고는 2025.06.10 정정으로 원공고 7쪽'
    '의 신혼부부 특별공급 신청자격이 바뀌었습니다.","citation'
    's":[2]},{"section":"경쟁률","text":"세종 '
    "일반공급 1순위는 비교 기간 2024.01 ~ 2026.10의 비교 공고 2건 기준 총공급 100세대, 총접수"
    ' 380건으로 종합 경쟁률 3.80대 1입니다.","citatio'
    'ns":[3]}],"missing_info":["통근 경로를 보려'
    '면 직장 등 통근지를 알려 주세요."]}\n'
)


def answer_text_format() -> dict[str, Any]:
    """Responses API text.format (strict JSON 스키마). SDK 헬퍼로 pydantic 모델에서 만든다."""
    from openai.lib._parsing._responses import type_to_text_format_param

    return dict(type_to_text_format_param(AnswerDraft))


# ---------------------------------------------------------------------------
# 화면용 글 (완성본·부분 JSON 공용)
# ---------------------------------------------------------------------------


def _markers(ids: Iterable[Any]) -> str:
    shown = [i for i in ids if isinstance(i, int) and not isinstance(i, bool)]
    return " " + "".join(f"[{i}]" for i in shown) if shown else ""


def render_draft(obj: Mapping[str, Any], *, complete: bool = True) -> str:
    """AnswerDraft 모양의 dict(부분 JSON 포함) → 화면용 글.

    부분 JSON이면 끝난 부분만 그린다: 마지막 문장은 글까지만(근거 번호는 문장 객체가 끝나야),
    섹션 이름은 다 받은 뒤에. 그래서 토막이 늘어날 때 앞서 그린 글은 바뀌지 않는다.
    """
    out: list[str] = []
    sentences = obj.get("sentences")
    sentences = sentences if isinstance(sentences, list) else []
    closed = complete or "missing_info" in obj  # sentences 배열이 닫혔는가
    prev: object = None
    stopped = False
    for i, s in enumerate(sentences):
        if not isinstance(s, Mapping) or "text" not in s:
            stopped = True
            break
        section = s.get("section")
        if section != prev:
            out.append(("\n" if out else "") + f"■ {section}\n")
            prev = section
        text = s.get("text")
        out.append(text if isinstance(text, str) else "")
        if i < len(sentences) - 1 or closed:
            citations = s.get("citations")
            out.append(_markers(citations if isinstance(citations, list) else []) + "\n")
        else:
            stopped = True
            break
    missing = obj.get("missing_info")
    if not stopped and isinstance(missing, list):
        items = [m for m in missing if isinstance(m, str)]
        if items:
            out.append(("\n" if out else "") + f"■ {MISSING_HEADING}\n")
            for j, item in enumerate(items):
                out.append(f"- {item}")
                if j < len(items) - 1 or complete:
                    out.append("\n")
    return "".join(out)


class PartialJsonScanner:
    """스트리밍되는 JSON 텍스트를 받아, 지금까지의 부분을 닫아 파싱할 수 있게 만든다.

    상태(괄호 스택·문자열 안인지·이스케이프)를 증분으로 유지해 토막마다 새 글자만 본다.
    """

    def __init__(self) -> None:
        self.raw = ""
        self._stack: list[str] = []
        self._in_str = False
        self._esc = False

    def feed(self, text: str) -> None:
        self.raw += text
        for ch in text:
            if self._in_str:
                if self._esc:
                    self._esc = False
                elif ch == "\\":
                    self._esc = True
                elif ch == '"':
                    self._in_str = False
                continue
            if ch == '"':
                self._in_str = True
            elif ch in "{[":
                self._stack.append("}" if ch == "{" else "]")
            elif ch in "}]" and self._stack:
                self._stack.pop()

    def snapshot(self) -> Any | None:
        """지금까지 받은 부분을 닫아 파싱한 값. 닫을 수 없는 지점이면 None."""
        body = self.raw
        if self._in_str:
            if self._esc:
                body = body[:-1]
            body = re.sub(r"\\u[0-9a-fA-F]{0,3}$", "", body) + '"'
        body = body.rstrip()
        if body.endswith(","):
            body = body[:-1]
        closers = "".join(reversed(self._stack))
        for candidate in (body + closers, body + ":null" + closers, body + "null" + closers):
            try:
                return json.loads(candidate)
            except ValueError:
                continue
        return None


class PartialDraftRenderer:
    """JSON 토막 → 새로 보여 줄 글(덧붙일 부분). 앞서 보낸 글과 어긋나면 이번엔 보내지 않는다."""

    def __init__(self) -> None:
        self.scanner = PartialJsonScanner()
        self.emitted = ""

    def feed(self, text: str) -> str:
        self.scanner.feed(text)
        obj = self.scanner.snapshot()
        if not isinstance(obj, dict):
            return ""
        rendered = render_draft(obj, complete=False)
        if not rendered.startswith(self.emitted) or len(rendered) == len(self.emitted):
            return ""
        delta = rendered[len(self.emitted) :]
        self.emitted = rendered
        return delta


# ---------------------------------------------------------------------------
# 검증
# ---------------------------------------------------------------------------

_MARKER = re.compile(r"\[(\d{1,4})\]")
# 숫자 토막. 점이 여러 번 든 날짜("2025.06.10")도 한 토막으로 본다.
_NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)*")
_DIGITS = re.compile(r"\d+")
_YEAR = re.compile(r"(?:19|20)\d{2}")


def _bare(text: str) -> str:
    """근거 번호 표시([1])를 뺀 문장 글."""
    return _MARKER.sub("", text)


def _numbers(text: str) -> list[str]:
    return _NUMBER.findall(text)


def _as_decimal(token: str) -> Decimal | None:
    try:
        return Decimal(token.replace(",", ""))
    except InvalidOperation:
        return None


def _date_parts(token: str) -> list[Decimal] | None:
    """날짜 모양 토막("2025.06.10", "2026.08")이면 연·월·일 조각, 아니면 None.

    세 조각(연 2·4자리, 월 1~12, 일 1~31) 또는 두 조각(19xx·20xx 연도 + 월 1~12)만 날짜로 본다.
    "3.80", "11.3" 같은 소수는 날짜가 아니다.
    """
    parts = token.replace(",", "").split(".")
    if len(parts) not in (2, 3) or not all(p.isdigit() for p in parts):
        return None
    year, month = parts[0], int(parts[1])
    if not 1 <= month <= 12 or len(parts[1]) > 2:
        return None
    if len(parts) == 2:
        if not _YEAR.fullmatch(year):
            return None
    elif len(year) not in (2, 4) or len(parts[2]) > 2 or not 1 <= int(parts[2]) <= 31:
        return None
    return [Decimal(p) for p in parts]


def source_numbers(text: str) -> set[Decimal]:
    """근거 글의 숫자 집합. 정수·소수는 값 그대로, 날짜 모양은 연·월·일 조각으로도 넣는다.

    "2026.08.06" → {2026, 8, 6}, "3.80" → {3.80} (조각 3·80은 넣지 않는다)
    """
    values: set[Decimal] = set()
    for token in _numbers(text):
        parts = _date_parts(token)
        if parts is not None:
            values.update(parts)
            if len(parts) == 2 and (value := _as_decimal(token)) is not None:
                values.add(value)
            continue
        value = _as_decimal(token)
        if value is not None:
            values.add(value)
        elif "." in token:  # 날짜가 아닌 여러 점 토막(예: 버전 1.2.3): 조각을 넣는다
            values.update(Decimal(p) for p in _DIGITS.findall(token))
    return values


def is_grounded(token: str, allowed: set[Decimal]) -> bool:
    """문장 속 숫자가 근거 숫자에 있는가.

    값으로 비교한다(3.8 = 3.80). 조각 비교는 날짜 모양 토막("2025.06.10", "2026.08")에만 허용해
    근거에 흩어진 숫자로 만든 경쟁률("1.3", "11.3")이 통과하지 않게 한다.
    """
    parts = _date_parts(token)
    if parts is not None:
        return all(p in allowed for p in parts)
    value = _as_decimal(token)
    return value is not None and value in allowed


_FAMILIES = ("일반공급", "특별공급")
# 여러 공급 계열 수치를 한 값으로 묶는 말 (부정형 "합치지 않고", "따로"는 통과)
_COMBINE = re.compile(
    r"합치|합친|합쳐|합산|합하|합한|더한|더하|더해|평균|통틀|전체\s*(?:경쟁률|공급|접수)"
)
_NO_COMBINE = re.compile(r"(?:합치|합산하|합하|더하|섞|평균하|통틀)지\s*(?:는\s*)?않|따로|각각")
# 정정이 있는데 없다고 하는 문장
_CORRECTION_DENIED = re.compile(
    r"정정\s*(?:사항|내용|이력|공고|된\s*(?:내용|사항|것|부분))?\s*(?:은|는|이|가|도)?\s*"
    r"(?:없습니다|없으며|없고|없어|없는|없음|없다)"
)


def needs_correction_label(source: AnswerCitation) -> bool:
    """이 근거를 인용한 문장 중 하나는 '정정' 표시를 해야 하는가 (정정 이력·정정공고 문구)."""
    if source.kind == "correction":
        return True
    return source.kind == "notice" and (
        source.document_kind is DocumentKind.CORRECTION
        or "정정" in (source.applied_version_label or "")
    )


def marks_correction(source: AnswerCitation) -> bool:
    """이 근거가 정정을 담는가 (정정 이력·정정공고 문구·버전 2 이상 공고 근거).

    하나라도 있으면 AnswerInput.has_correction이고 답변 어딘가에 '정정'을 밝혀야 한다.
    """
    return needs_correction_label(source) or (
        source.kind == "notice" and (source.notice_version or 1) > 1
    )


def _family_problems(bare: str, cited: Sequence[AnswerCitation], scopes: set[str]) -> list[str]:
    """숫자가 든 문장의 공급 계열 표시 검사. 인용한 경쟁률 근거의 계열·범위와 글이 맞아야 한다."""
    problems: list[str] = []
    families = {s.supply_family for s in cited if s.kind == "competition"} - {None}
    named = {f for f in _FAMILIES if f in bare}
    # 일반공급·특별공급 수치를 한 문장에 함께 쓰면 계열 이름을 각각 밝혀야 한다.
    if len(families) > 1 and not all(f in bare for f in families if f):
        problems.append("unlabeled_family_mix")
    # 글이 말하는 계열(또는 범위 이름)이 인용한 경쟁률 근거의 계열·범위와 다르다
    # (예: 일반공급 근거를 인용하고 '신혼부부 특별공급 경쟁률'이라고 쓴 문장).
    if families and named and not (named & families):
        problems.append("family_mislabel")
    cited_scopes = {s.scope for s in cited if s.kind == "competition" and s.scope}
    # 요청 지역만의 범위('신생아 특별공급 · 세종만')는 글에서 '신생아 특별공급'으로 불러도 맞다.
    cited_scopes |= {pair[0] for c in cited_scopes if (pair := split_region_only_label(c))}
    named_scopes = {label for label in scopes if label in bare}
    # 긴 범위 이름이 짧은 이름을 품으면(예: '특별공급 합계' ⊃ '특별공급') 긴 쪽만 본다.
    named_scopes = {a for a in named_scopes if not any(a != b and a in b for b in named_scopes)}
    if cited_scopes and named_scopes and not (named_scopes & cited_scopes):
        problems.append("family_mislabel")
    # 여러 계열을 한 값으로 묶는 서술 (합친·합산·평균·전체 경쟁률). 경쟁률 근거를 인용하거나
    # 경쟁률을 말하는 문장만 본다: 공고 문구의 '소득 합산' 같은 말은 계열을 묶는 서술이 아니다.
    if (
        (families or _RATIO_MENTION.search(bare))
        and (len(families) > 1 or len(named) > 1)
        and _COMBINE.search(bare)
        and not _NO_COMBINE.search(bare)
    ):
        problems.append("family_combined")
    return problems


# 경쟁률을 말하는 문장 ('경쟁률' 또는 'N대 1')
_RATIO_MENTION = re.compile(r"경쟁률|대\s*1(?!\d)")
# 비교 기간 표시의 연·월 ("비교 기간: 2023.12 ~ 2026.10 (공고 12건)" → (2023, 12), (2026, 10))
_PERIOD_MONTH = re.compile(r"((?:19|20)\d{2})\.(\d{1,2})(?!\d)")


def period_months(period_label: str) -> list[tuple[int, int]]:
    """비교 기간 표시의 (연, 월) 목록. 한 달이면 하나, 기간이면 시작·끝 둘."""
    return [(int(y), int(m)) for y, m in _PERIOD_MONTH.findall(period_label)]


def mentions_period(text: str, period_label: str) -> bool:
    """문장이 비교 기간의 시작·끝 연월을 모두 밝히는가.

    "2023.12", "2023-12", "2023/12", "2023년 12월" 꼴을 받는다. 연월을 못 읽는 표시면 참.
    """
    for year, month in period_months(period_label):
        pattern = rf"{year}\s*(?:[.\-/]\s*0?{month}(?!\d)|년\s*0?{month}\s*월)"
        if not re.search(pattern, text):
            return False
    return True


# 소득 금액을 기준표 금액과 견주는 말 (validate_draft의 income_compares).
# 단정형만 본다: 공고 규칙을 옮기는 조건·의문형('넘는 경우', '넘지 않아야 합니다', '넘는지
# 확인하세요', '미달하는 경우')은 판정이 아니라서 걸리지 않게 한다.
# STRONG: 사용자의 처지를 단정하는 말이라 혼자서도 판정이다('… 안쪽입니다', '못 미칩니다').
_INCOME_COMPARE_STRONG = re.compile(
    r"안쪽(?:입니다|이에요|예요|이므로|이니|이라서|에\s*(?:있습니다|듭니다|들어갑니다))"
    r"|안에\s*(?:듭니다|들어갑니다|들어가므로|들어가니|들어가요|들어옵니다|들어와요|들므로)"
    r"|이내(?:에|로)\s*(?:듭니다|들어갑니다|들어가므로|들어옵니다|들어가요|들므로)"
    r"|못\s*미칩니다|못\s*미치므로|못\s*미쳐(?![도야])"
    r"|미달(?:입니다|이므로|이라|합니다|하므로|됩니다|되므로)"
)
# WEAK: 표 설명에도 쓰이는 비교('200%는 120%보다 높습니다', '맞벌이 기준은 일반 기준을 웃돕니다',
# '120% 이하입니다')라 사용자를 가리키는 말(_USER_REFERENCE)이 함께 있을 때만 판정이다.
_INCOME_COMPARE_WEAK = re.compile(
    r"보다\s*(?:적|낮|많|높|작)(?:습니다|아요|어요|으므로|으니|기\s*때문|네요|군요)"
    r"|보다\s*(?:커요|커서|큽니다|작아서|적어서|낮아서|많아서|높아서)"
    r"|(?:적은|낮은|많은|높은|작은|큰)\s*(?:편|수준)(?:입니다|이에요|이므로|이라|이니)"
    r"|넘(?:습니다|어요|으므로|으니|어서(?!는)|기\s*때문|는다)"
    r"|넘었(?:습니다|어요|으므로|으니)"
    r"|넘지\s*않(?:습니다|아요|으므로|으니|기\s*때문)"
    r"|밑돕니다|밑돌(?:아(?![도야])|므로|고\s*있|기\s*때문)"
    r"|웃돕니다|웃돌(?:아(?![도야])|므로|고\s*있|기\s*때문)"
    r"|아래(?:입니다|이에요|예요|이므로|라서|이니)"
    r"|초과(?:합니다|하므로|해서|하니|됩니다|되므로)"
    r"|범위\s*(?:안|내|밖)(?:입니다|이에요|이므로|에\s*(?:있습니다|듭니다|들어갑니다))"
    r"|(?:구간|범위|기준)에\s*해당(?:합니다|돼요|됩니다|하므로|되므로)"
)
# 경계 말('이하입니다')은 공고 규칙을 옮기는 문장('맞벌이 소득은 140% 이하입니다')에 흔하다: 사용자
# 본인을 가리키는 말(_USER_PERSONAL)이 있을 때만 판정이다.
_INCOME_COMPARE_BOUND = re.compile(
    r"(?:이하|이내|미만|이상|초과)(?:입니다|이에요|예요|이므로|이라서|이니)"
)
# 사용자 본인을 가리키는 말. '이 금액은'처럼 표 금액을 가리킬 수 있는 지시어는 넣지 않는다.
_USER_PERSONAL = re.compile(
    r"말씀(?:하신|해\s*주신)|알려\s*주신|질문하신|문의하신|고객님|사용자|귀하|님(?:의|은|께서|이)"
    r"|본인의?\s*(?:월\s*)?(?:평균\s*)?소득|현재\s*소득|\d\s*만\s*원(?:은|이)"
)
# 사용자(의 소득)를 가리키는 말: 본인 지칭 + 가구 소득을 주어로 세운 말('합산 소득은', 문장 첫머리의
# '소득이'). '맞벌이 소득은'은 표의 행을 설명하는 문장('맞벌이 소득은 200% 범위 안입니다')에 흔해
# 넣지 않는다.
_USER_REFERENCE = re.compile(
    _USER_PERSONAL.pattern
    + r"|(?:합산|가구|세대|부부)\s*(?:월\s*)?소득(?:은|이)|월\s*소득(?:은|이)"
    + r"|^\s*(?:월\s*)?(?:평균\s*)?소득(?:은|이)\s"
)
# 조건절: '부부 소득이 모두 있는 경우 … 해당합니다'는 공고 규칙을 옮긴 문장이다(본인 지칭이 없으면
# WEAK 비교를 판정으로 보지 않는다).
_CONDITIONAL_CLAUSE = re.compile(r"경우|(?:이|라)면\s|일\s*때|인\s*때")


def income_compares(text: str) -> bool:
    """사용자 소득을 소득 기준표 금액과 견주는 단정인가 (판정, eligibility_judgment).

    표 금액을 옮기는 문장('… 3인 이하 15,067,526원입니다'), 표끼리 견주는 설명('맞벌이 기준은 일반
    기준을 웃돕니다'), 공고 규칙의 조건·의문형('… 넘는 경우', '넘는지 확인하세요')은 거짓. 걸리면
    대체 답변(카드 근거 그대로)으로 간다.
    """
    flat = " ".join(text.split())
    if _INCOME_COMPARE_STRONG.search(flat):
        return True
    if _INCOME_COMPARE_WEAK.search(flat):
        if _USER_PERSONAL.search(flat):
            return True
        if _USER_REFERENCE.search(flat) and not _CONDITIONAL_CLAUSE.search(flat):
            return True
    return bool(_INCOME_COMPARE_BOUND.search(flat) and _USER_PERSONAL.search(flat))


def validate_draft(
    draft: AnswerDraft, answer_input: AnswerInput, *, addressed_default: bool = True
) -> list[str]:
    """문제 코드 목록(중복 없음, 발견 순). 비어 있으면 통과. 코드에는 원문이 없다.

    addressed_default: 판정 정규식의 규칙 (7) 스위치 (judgment.is_judgment, 기본 켬).

    한계: 숫자가 없는 사실 문장이 엉뚱한 근거(예: 데이터 기준일)를 인용해도 내용이 그 근거에서
    나왔는지는 판단하지 못한다(의미 대조가 필요). 번호·숫자·판정 표현·계열·정정 표시만 본다.

    코드 (범주별, 순서는 발견 순서가 아니다):
    - 빈 답변·인용: empty_answer, empty_sentence, uncited_sentence, unknown_citation, no_citations
    - 숫자: uncited_number, ungrounded_number, ratio_mislabel
    - 경쟁률 계열·기간: family_mislabel, unlabeled_family_mix, family_combined, missing_period,
      missing_competition_lead
    - 판정·노출: eligibility_judgment, commute_id_leak
    - 정정·변경전 값: before_value_unmarked, before_value_swapped, correction_denied,
      missing_correction_label, missing_change_label
    - 빠진 정보: missing_info_absent
    - 첫머리 문장: missing_period_lead, missing_gap_lead, missing_checklist_lead,
      missing_answer_lead, missing_commute_lead, missing_scope_lead, missing_list_lead
    - 공고 목록의 일정 근거: list_schedule_mismatch (다른 공고의 일정 근거를 인용)
    - 공고 목록의 고정 안내: list_status_note_missing (LIST_STATUS_NOTE가 없다)
    REPAIRABLE에 든 코드만 고쳐 쓰기(repair_*) 대상이다.
    """
    problems: list[str] = []

    def add(code: str) -> None:
        if code not in problems:
            problems.append(code)

    by_id = {s.id: s for s in answer_input.sources}
    changed_labeled: set[int] = set()  # 정정 반영본 표기 말고 '정정'을 밝힌 문장이 인용한 근거
    numbers_by_id = {s.id: source_numbers(s.text) for s in answer_input.sources}
    # '경쟁률 비교 요약'은 여러 범위 수치를 한 글에 모은 안내용 근거라서 숫자 근거로 치지 않는다.
    # 수치 문장은 범위 합계 근거(범위·계열·비교 기간이 붙은 근거)를 인용해야 아래 범위·기간
    # 검사를 받는다.
    if answer_input.competition_lead is not None:
        numbers_by_id[answer_input.competition_lead] = set()
    scopes = {s.scope for s in answer_input.sources if s.kind == "competition" and s.scope}
    names = _ScopeNames.of(answer_input.sources)
    before_table = _BeforeValues.of(answer_input)  # 변경전 근거가 없으면 None
    if not draft.sentences:
        add("empty_answer")
    cited_any = False
    has_correction_label = False
    cited_ids: set[int] = set()
    labeled_ids: set[int] = set()  # '정정'을 밝힌 문장이 인용한 근거
    period_stated: set[int] = set()  # 비교 기간을 밝힌 문장이 인용한 범위 합계 근거
    period_needed: set[int] = set()  # 기간 없이 경쟁률을 말한 문장이 인용한 범위 합계 근거
    for sentence in draft.sentences:
        text = sentence.text.strip()
        if not text:
            add("empty_sentence")
            continue
        ids = set(sentence.citations) | {int(m) for m in _MARKER.findall(text)}
        if ids - by_id.keys():
            add("unknown_citation")
        known = ids & by_id.keys()
        cited_any = cited_any or bool(known)
        cited_ids |= known
        if not ids:
            add("uncited_sentence")
        bare = _bare(text)
        tokens = _numbers(bare)
        if tokens and not known:
            add("uncited_number")
        elif tokens:
            allowed = set().union(*(numbers_by_id[i] for i in known))
            if not all(is_grounded(t, allowed) for t in tokens):
                add("ungrounded_number")
            cited = [by_id[i] for i in sorted(known)]
            for code in _family_problems(bare, cited, scopes):
                add(code)
            if _ratio_mislabeled(bare, cited, names) or _region_mislabeled(bare, cited, names):
                add("ratio_mislabel")
            # 범위 합계 근거로 경쟁률을 말하면 그 범위의 비교 기간을 밝힌다. 지시문은 같은
            # 문장을 요구하지만, 같은 근거를 인용한 다른 문장("비교 기간은 …입니다 [3]. 이 기간
            # 경쟁률은 … [3]")에 밝혀도 통과시킨다(좋은 답변이 대체 답변으로 떨어지지 않게).
            ratio_sentence = _RATIO_MENTION.search(bare) is not None
            for i in known:
                label = by_id[i].period_label
                if by_id[i].kind != "competition" or not label:
                    continue
                if mentions_period(bare, label):
                    period_stated.add(i)
                elif ratio_sentence:
                    period_needed.add(i)
        if is_judgment(bare, addressed_default=addressed_default):
            add("eligibility_judgment")
        # 소득 기준표를 인용하고 사용자 소득을 표 금액과 견주면 판정이다.
        if any(by_id[i].topic == INCOME_TABLE_TOPIC for i in known) and income_compares(bare):
            add("eligibility_judgment")
        if _leaked_ids(bare, answer_input):
            add("commute_id_leak")
        # 변경전(정정 전) 값이 든 근거를 인용한 문장은 그 값이 변경전임을 밝힌다. 변경전에만 있는
        # 값(주택형 짝)은 값마다 바로 앞(또는 바로 뒤 괄호)에 변경전 표시가 있어야 한다.
        if any(is_before_source(by_id[i]) for i in known) and not has_before_mark(bare):
            add("before_value_unmarked")
        if before_table is not None:
            for code in before_value_problems(bare, before_table):
                add(code)
        if answer_input.has_correction and _CORRECTION_DENIED.search(" ".join(bare.split())):
            add("correction_denied")
        elif "정정" in bare:
            has_correction_label = True
            labeled_ids |= known
            if "정정" in _REISSUE_PHRASE.sub("", bare):
                changed_labeled |= known

    every_number: set[Decimal] = set().union(*numbers_by_id.values()) if numbers_by_id else set()
    for c in answer_input.cards:
        # 카드의 가구 사정 줄('<라벨>: …')은 숫자 근거가 아니다: 사용자 값(소득·기간)이 든 줄이면
        # missing_info가 그 값을 옮겨도 통과하던 길을 막는다(사정 줄은 라벨만 쓰므로 원래 숫자가
        # 없지만, 덮어쓴 조건 등으로 들어와도 근거로 치지 않는다).
        for line in (c.message or "", *(t for t in c.to_confirm if not is_situation_line(t))):
            every_number |= source_numbers(line)
    for item in draft.missing_info:
        if is_judgment(item, addressed_default=addressed_default) or income_compares(item):
            add("eligibility_judgment")
        if _leaked_ids(item, answer_input):
            add("commute_id_leak")
        if not all(is_grounded(t, every_number) for t in _numbers(item)):
            add("ungrounded_number")
        if before_table is not None:
            for code in before_value_problems(item, before_table):
                add(code)

    if answer_input.sources and draft.sentences and not cited_any:
        add("no_citations")
    if lead_missing(draft, answer_input):
        add("missing_competition_lead")
    if period_needed - period_stated:
        add("missing_period")
    # 정정 근거가 있으면 답변 어딘가에, 그리고 정정 근거를 인용했다면 그 근거를 인용한 문장 중
    # 하나에 '정정'을 밝힌다 (정정공고 문구를 표시 없이 옮기는 답변을 막는다).
    # 공고 근거를 뺀 질문(correction_label_if_cited)은 인용한 근거에 정정이 있을 때만 요구한다.
    unlabeled = {i for i in cited_ids - labeled_ids if needs_correction_label(by_id[i])}
    if answer_input.correction_label_required(cited_ids) and (
        not has_correction_label or unlabeled
    ):
        add("missing_correction_label")
    # 정정으로 바뀐 값을 담은 근거를 인용했으면, 그 근거를 인용한 문장 하나는 '정정 반영본' 표기
    # 말고도 정정을 밝힌다('2026.12.02 정정공고로 바뀐 값').
    if any(by_id[i].correction_change for i in cited_ids - changed_labeled):
        add("missing_change_label")
    if answer_input.missing and not [m for m in draft.missing_info if m.strip()]:
        add("missing_info_absent")
    # 질문 기간이 데이터 기간 밖이면 첫 문장이 그것을 밝힌다(missing_period_lead). 그때 아래 첫 문장
    # 규칙들은 한 문장 뒤(첫 1 + offset 문장 안)에서 본다.
    if period_lead_missing(draft, answer_input):
        add("missing_period_lead")
    offset = lead_offset(answer_input)
    head = draft.sentences[: 1 + offset]
    # 물은 주제가 근거에 없으면(asked_uncovered, 질문한 공고의 경쟁률 줄 없음) 첫 문장이 그것을
    # 찾지 못했다고 먼저 밝힌다.
    gap_asked = bool(answer_input.asked_uncovered) or (
        answer_input.asked_notice_competition == "missing"
    )
    # 기간 밖 문장('… 밖이라 데이터에 없고')도 GAP_LEAD에 걸리므로, 그 문장은 빼고 본다(물은
    # 주제를 찾지 못했다는 문장이 따로 있어야 한다). '물은 내용 대조' 근거도 인용한 문장은 둔다.
    period_id = period_check_id(answer_input) if answer_input.period_gap is not None else None
    gap_id = gap_check_id(answer_input)
    gap_head = [
        s
        for s in head
        if period_id is None or period_id not in s.citations or gap_id in s.citations
    ]
    if gap_asked and head and not any(GAP_LEAD.search(_bare(s.text)) for s in gap_head):
        add("missing_gap_lead")
    # 자격·당첨 여부 질문은 첫 문장이 공고 근거(확인 항목)를 인용한다(경쟁률·서류 안내로 시작하지
    # 않는다). 공고 근거가 없으면 걸지 않는다.
    if (
        answer_input.asked_form == ELIGIBILITY_FORM
        and head
        and any(s.kind == "notice" for s in answer_input.sources)
        and not any(
            by_id[i].kind == "notice" for s in head for i in set(s.citations) & by_id.keys()
        )
    ):
        add("missing_checklist_lead")
    if answer_lead_missing(draft, answer_input):
        add("missing_answer_lead")
    if commute_lead_missing(draft, answer_input):
        add("missing_commute_lead")
    if scope_lead_missing(draft, answer_input):
        add("missing_scope_lead")
    if list_lead_missing(draft, answer_input):
        add("missing_list_lead")
    if list_schedule_mismatches(draft, answer_input):
        add(LIST_SCHEDULE_MISMATCH)
    if list_status_note_missing(draft, answer_input):
        add(LIST_STATUS_NOTE_MISSING)
    return problems


def _leaked_ids(text: str, answer_input: AnswerInput) -> bool:
    """TAGO 노선·정류장 ID 꼴이 글에 있고, 그 ID가 근거 글에 없는가 (commute_id_leak).

    통근 근거 글은 단지 이름·노선 번호·정류장 이름으로 쓰고 ID는 이름이 없을 때만 싣는다. 그러니
    근거에 없는 ID는 답변이 이름 대신 ID를 지어 쓴 것이다.
    """
    found = TAGO_ID.findall(text)
    if not found:
        return False
    return any(not any(t in s.text for s in answer_input.sources) for t in found)


def commute_window(answer_input: AnswerInput) -> int:
    """섞인 질문에서 통근 문장이 와야 하는 첫 문장 수: 다른 첫머리가 차지하는 문장 수 + 1.

    경쟁률 비교 요약이 있으면 그 문장 수, 그 밖의 첫 문장 규칙(자격·근거에 없는 주제·정정 전후·
    공고 지정)은 한 문장으로 본다. 둘 다 걸리면(예: 근거에 없는 주제 + 경쟁률) 그 첫 문장이 경쟁률
    요약보다 먼저 온다(규칙 13 > 12 > 11 > 8 > 10, 대체 답변의 _fallback_front 줄도 같다).
    """
    lead_ids = answer_input.source_ids
    # 기간 밖 문장(규칙 14)이 맨 앞이면 모두 한 문장 뒤로 밀린다.
    offset = lead_offset(answer_input)
    if answer_input.competition_lead is not None and answer_input.competition_lead in lead_ids:
        other = 1 if _other_lead_asked(answer_input) else 0
        return offset + other + max(len(answer_input.competition_lead_lines), 1) + 1
    return offset + 2


def _other_lead_asked(answer_input: AnswerInput) -> bool:
    """경쟁률 말고 다른 첫 문장 규칙(자격 13·근거에 없는 주제 12·정정 전후 11·공고 지정 10)이
    걸리는가 (commute_window)."""
    return (
        bool(answer_input.asked_uncovered)
        or answer_input.asked_notice_competition == "missing"
        or answer_input.asked_form == ELIGIBILITY_FORM
        or answer_input.asked_notice
        or any(is_before_source(s) for s in answer_input.sources)
    )


def _commute_ids(answer_input: AnswerInput) -> frozenset[int]:
    """통근 첫머리로 치는 근거: 통근 후보 근거(kind=commute)와 통근 후보 조회 결과 근거."""
    return frozenset(
        s.id
        for s in answer_input.sources
        if s.kind == "commute" or s.id == answer_input.commute_lead
    )


def _states_commute(sentence: DraftSentence, ids: frozenset[int], state: str | None) -> bool:
    """이 문장이 통근 결과를 말하는가: 통근 근거를 인용하고, 결과 없음이면 '찾지 못했다'를
    밝힌다."""
    if not set(sentence.citations) & ids:
        return False
    return state != "empty" or GAP_LEAD.search(_bare(sentence.text)) is not None


def commute_lead_missing(draft: AnswerDraft, answer_input: AnswerInput) -> bool:
    """통근을 물은 답변이 첫머리에서 통근 결과를 말하지 않았는가 (missing_commute_lead).

    - commute_first(통근이 요지): 첫 문장이 통근 근거를 인용한다. 결과 없음이면 첫 문장이
      '찾지 못했다'를 밝힌다(GAP_LEAD).
    - 섞인 질문(경쟁률·자격 등이 먼저): 첫 commute_window 문장 안에 그런 문장이 있다.
    질문 초점을 모르거나(commute_asked 거짓) 통근 첫머리 근거가 없으면(되묻기) 걸지 않는다.
    """
    if not answer_input.commute_asked or not draft.sentences:
        return False
    if answer_input.commute_lead not in answer_input.source_ids:
        return False
    ids = _commute_ids(answer_input)
    state = answer_input.commute_state
    window = 1 if answer_input.commute_first else commute_window(answer_input)
    return not any(_states_commute(s, ids, state) for s in draft.sentences[:window])


def scope_window(answer_input: AnswerInput) -> int:
    """범위 밖 문장이 와야 하는 첫 문장 수. 범위 밖만 물었으면 1(첫 문장), 섞인 질문이면 다른
    첫머리(commute_window와 같은 셈) 바로 다음, 통근 결과 문장이 그 자리에 오면 그 뒤."""
    if answer_input.scope_only:
        return 1 + lead_offset(answer_input)
    window = commute_window(answer_input)
    if answer_input.commute_asked and answer_input.commute_lead in answer_input.source_ids:
        window += max(len(answer_input.commute_lead_lines), 1)
    return window


def _states_scope(sentence: DraftSentence, sid: int, topics: Sequence[str]) -> bool:
    """이 문장이 범위 밖 주제를 밝히는가: '서비스 범위' 근거를 인용하고, '다루지 않·제공하지
    않'과 그 주제 낱말이 있다."""
    if sid not in sentence.citations:
        return False
    bare = _bare(sentence.text)
    if SCOPE_LEAD.search(bare) is None:
        return False
    return any(w.search(bare) for t in topics if (w := OUT_OF_SCOPE_WORDS.get(t)) is not None)


def scope_lead_missing(draft: AnswerDraft, answer_input: AnswerInput) -> bool:
    """범위 밖 주제를 물은 답변이 첫머리에서 그것을 밝히지 않았는가 (missing_scope_lead).

    범위 밖만 물었으면(scope_only) 첫 문장, 섞인 질문이면 첫 scope_window 문장 안에 '서비스 범위'
    근거를 인용해 '<주제>은 청약 공고가 다루지 않는 정보라 제공하지 않습니다'를 밝힌 문장이 있다.
    """
    if not answer_input.asked_out_of_scope or not draft.sentences:
        return False
    sid = scope_check_id(answer_input)
    if sid is None:
        return False
    topics = answer_input.asked_out_of_scope
    window = scope_window(answer_input)
    return not any(_states_scope(s, sid, topics) for s in draft.sentences[:window])


def repair_scope_lead(draft: AnswerDraft, answer_input: AnswerInput) -> AnswerDraft:
    """범위 밖 문장을 제자리(scope_window의 끝)로 옮기거나, 없으면 결정적 문장을 넣는다.

    결과는 다시 validate_draft와 판정 검사를 받는다.
    """
    if not scope_lead_missing(draft, answer_input):
        return draft
    sid = scope_check_id(answer_input)
    assert sid is not None  # scope_lead_missing이 확인했다
    topics = answer_input.asked_out_of_scope
    sentences = list(draft.sentences)
    if answer_input.scope_only:
        at = lead_offset(answer_input)
    else:
        summary_end = next(
            (n for n, x in enumerate(sentences) if x.section != "요약"), len(sentences)
        )
        at = max(1, min(scope_window(answer_input) - 1, summary_end))
    moved = next(
        (n for n, x in enumerate(sentences) if n >= at and _states_scope(x, sid, topics)), None
    )
    if moved is not None:
        line = sentences.pop(moved).model_copy(update={"section": "요약"})
    else:
        line = DraftSentence(section="요약", text=scope_lead_sentence(topics), citations=[sid])
    at = min(at, len(sentences))
    return AnswerDraft(
        sentences=[*sentences[:at], line, *sentences[at:]], missing_info=list(draft.missing_info)
    )


# --- 공고 목록 질문의 첫머리 (규칙 15) ------------------------------------------------------


def list_window(answer_input: AnswerInput) -> int:
    """목록 공고가 모두 나와야 하는 첫 문장 수: (기간 밖 문장) + 목록 안내 문장 수 + 공고 수."""
    lines = max(len(answer_input.notice_list_lines), 1)
    return lead_offset(answer_input) + lines + len(answer_input.notice_list_items)


def _mentioned_ids(sentences: Sequence[DraftSentence], ids: Iterable[str]) -> set[str]:
    text = " ".join(_bare(s.text) for s in sentences)
    return {nid for nid in ids if nid in text}


def list_lead_missing(draft: AnswerDraft, answer_input: AnswerInput) -> bool:
    """공고 목록을 물은 답변이 첫머리에서 목록을 말하지 않았는가 (missing_list_lead).

    첫 문장(기간 밖 문장이 있으면 그다음까지)이 '공고 목록' 근거를 인용하고, 첫 list_window 문장
    안에 목록의 공고 ID가 모두 나와야 한다. 날짜는 숫자 검사(ungrounded_number)가 본다. 목록
    질문이 아니거나 목록 근거가 LLM 입력에 없으면 걸지 않는다.
    """
    sid = answer_input.notice_list_source
    if sid is None or sid not in answer_input.source_ids or not draft.sentences:
        return False
    head = draft.sentences[: 1 + lead_offset(answer_input)]
    if not any(sid in s.citations for s in head):
        return True
    ids = [nid for nid, _ in answer_input.notice_list_items]
    window = draft.sentences[: list_window(answer_input)]
    return _mentioned_ids(window, ids) != set(ids)


def repair_list_lead(draft: AnswerDraft, answer_input: AnswerInput) -> AnswerDraft:
    """목록 첫머리를 결정적으로 세운다 (missing_list_lead).

    맨 앞(기간 밖 문장 뒤)에 '공고 목록' 근거를 인용한 문장(있으면 그 문장을 옮기고, 없으면 근거의
    안내 문장들)을 두고, 공고마다 그 공고 ID를 말한 LLM 문장을 옮기거나 없으면 결정적 목록 줄
    (근거 글 그대로)을 넣는다. 나머지 문장은 그 뒤에 그대로 둔다. 결과는 다시 validate_draft와
    판정 검사를 받는다.
    """
    if not list_lead_missing(draft, answer_input):
        return draft
    sid = answer_input.notice_list_source
    assert sid is not None  # list_lead_missing이 확인했다
    offset = lead_offset(answer_input)
    sentences = list(draft.sentences)
    kept, rest = sentences[:offset], sentences[offset:]
    moved = next((n for n, x in enumerate(rest) if sid in x.citations), None)
    if moved is not None:
        head = [rest.pop(moved).model_copy(update={"section": "요약"})]
    else:
        head = [
            DraftSentence(section="요약", text=line, citations=[sid])
            for line in answer_input.notice_list_lines
        ]
    covered = _mentioned_ids(head, [nid for nid, _ in answer_input.notice_list_items])
    for nid, line in answer_input.notice_list_items:
        if nid in covered:
            continue
        at = next((n for n, x in enumerate(rest) if nid in _bare(x.text)), None)
        if at is not None:
            found = rest.pop(at).model_copy(update={"section": "요약"})
        else:
            found = DraftSentence(section="요약", text=line, citations=[sid])
        head.append(found)
        covered |= _mentioned_ids([found], [n for n, _ in answer_input.notice_list_items])
    return AnswerDraft(sentences=[*kept, *head, *rest], missing_info=list(draft.missing_info))


def _sentence_ids(sentence: DraftSentence) -> set[int]:
    """문장이 인용한 근거 번호 (citations + 글 안의 [n] 표시)."""
    return set(sentence.citations) | {int(m) for m in _MARKER.findall(sentence.text)}


def list_schedule_mismatches(
    draft: AnswerDraft, answer_input: AnswerInput
) -> list[tuple[int, tuple[str, ...]]]:
    """목록 질문에서 일정 근거를 엉뚱한 공고에 붙인 문장 (list_schedule_mismatch).

    목록 공고 ID를 말한 문장이 일정 근거(주제 SCHEDULE_TOPIC)를 인용하면, 그 근거의 공고가 문장이
    말한 공고 하나와 같아야 한다. 다른 공고의 일정 근거를 인용했거나(같은 꼴 표의 하루 다른
    날짜가 그 공고 값처럼 나간다) 목록 공고 둘 이상을 한 문장에서 말하며 일정 근거를 인용하고
    공고 ID 말고 숫자(날짜 등)를 말했으면(어느 날짜가 어느 공고 것인지 숫자 검사가 가리지 못한다)
    걸린다. 숫자 없이 여러 공고를 함께 말한 문장('공고 A와 B는 일정 표를 확인하세요')은 옮긴 값이
    없으니 걸지 않는다. 돌려주는 값: (문장 번호, 문장이 말한 목록 공고 ID들, 목록 순서). 목록
    질문이 아니면 빈 목록.
    """
    if not _lists_notices(answer_input):
        return []
    listed = [nid for nid, _ in answer_input.notice_list_items]
    by_id = {s.id: s for s in answer_input.sources}
    found: list[tuple[int, tuple[str, ...]]] = []
    for n, sentence in enumerate(draft.sentences):
        bare = _bare(sentence.text)
        named = tuple(nid for nid in listed if nid in bare)
        if not named:
            continue
        schedule = [
            by_id[i].notice_id
            for i in _sentence_ids(sentence) & by_id.keys()
            if by_id[i].kind == "notice" and by_id[i].topic == SCHEDULE_TOPIC
        ]
        if not schedule:
            continue
        if len(named) > 1:
            without_ids = bare
            for nid in named:
                without_ids = without_ids.replace(nid, " ")
            if _numbers(without_ids):
                found.append((n, named))
        elif any(nid != named[0] for nid in schedule):
            found.append((n, named))
    return found


def repair_list_schedule(draft: AnswerDraft, answer_input: AnswerInput) -> AnswerDraft:
    """일정 근거를 엉뚱한 공고에 붙인 문장(list_schedule_mismatch)을 그 문장이 말한 목록 공고마다
    결정적 문장(목록 줄 + 그 공고의 원문 일정 칸, listed_sentence)으로 바꾼다. 문장 자리와 section은
    그대로 둔다. 같은 결정적 문장이 답변에 이미 있으면(대체 답변 줄을 옮긴 초안) 다시 넣지 않고 그
    문장만 뺀다. 결과는 다시 validate_draft와 판정 검사를 받는다."""
    bad = dict(list_schedule_mismatches(draft, answer_input))
    if not bad:
        return draft
    schedules = _schedule_sources(answer_input)
    present = {_bare(s.text).strip() for n, s in enumerate(draft.sentences) if n not in bad}
    sentences: list[DraftSentence] = []
    for n, sentence in enumerate(draft.sentences):
        if n not in bad:
            sentences.append(sentence)
            continue
        for nid in bad[n]:
            text, citations = listed_sentence(answer_input, nid, schedules)
            if text in present:
                continue
            present.add(text)
            sentences.append(
                DraftSentence(section=sentence.section, text=text, citations=citations)
            )
    return AnswerDraft(sentences=sentences, missing_info=list(draft.missing_info))


def list_status_note_missing(draft: AnswerDraft, answer_input: AnswerInput) -> bool:
    """목록 질문의 답변에 고정 안내 문장(LIST_STATUS_NOTE)이 없는가 (list_status_note_missing).

    목록 안내 문장(notice_list_lines)에 그 문장이 있을 때만 본다. 목록 질문이 아니면 걸지 않는다.
    """
    if not _lists_notices(answer_input) or LIST_STATUS_NOTE not in answer_input.notice_list_lines:
        return False
    note = " ".join(LIST_STATUS_NOTE.split())
    return not any(note in " ".join(_bare(s.text).split()) for s in draft.sentences)


def repair_list_status_note(draft: AnswerDraft, answer_input: AnswerInput) -> AnswerDraft:
    """고정 안내 문장(LIST_STATUS_NOTE, '공고 목록' 근거 인용)을 결정적으로 넣는다.

    자리: 첫 list_window 문장 중 목록 공고 ID를 말한 마지막 문장(없으면 '공고 목록' 근거를 인용한
    첫 문장) 바로 뒤, 곧 목록 첫머리 끝(첫머리 검사의 창을 밀지 않는다). section은 그 문장의 것.
    그런 문장이 없으면 맨 끝('요약'). 결과는 다시 validate_draft와 판정 검사를 받는다.
    """
    if not list_status_note_missing(draft, answer_input):
        return draft
    sid = answer_input.notice_list_source
    assert sid is not None  # list_status_note_missing이 확인했다
    ids = [nid for nid, _ in answer_input.notice_list_items]
    sentences = list(draft.sentences)
    window = list(enumerate(sentences[: list_window(answer_input)]))
    named = [n for n, s in window if _mentioned_ids([s], ids)]
    cites = [n for n, s in window if sid in s.citations]
    after = named[-1] if named else (cites[0] if cites else None)
    at = after + 1 if after is not None else len(sentences)
    section = sentences[after].section if after is not None else "요약"
    note = DraftSentence(section=section, text=LIST_STATUS_NOTE, citations=[sid])
    return AnswerDraft(
        sentences=[*sentences[:at], note, *sentences[at:]], missing_info=list(draft.missing_info)
    )


# --- 데이터 기간 밖 질문의 첫 문장 (규칙 14) -------------------------------------------------


def _states_period(sentence: DraftSentence, sid: int) -> bool:
    """이 문장이 질문 기간이 데이터 기간 밖임을 밝히는가: '데이터 기간 안내' 근거를 인용하고
    '데이터 기간·아직 없·기간 밖' 또는 '찾지 못했다' 말이 있다."""
    if sid not in sentence.citations:
        return False
    bare = _bare(sentence.text)
    return PERIOD_LEAD.search(bare) is not None or GAP_LEAD.search(bare) is not None


def period_lead_missing(draft: AnswerDraft, answer_input: AnswerInput) -> bool:
    """질문 기간이 데이터 기간 밖인데 첫 문장이 그것을 밝히지 않았는가 (missing_period_lead)."""
    sid = period_check_id(answer_input)
    if answer_input.period_gap is None or sid is None or not draft.sentences:
        return False
    return not _states_period(draft.sentences[0], sid)


def repair_period_lead(draft: AnswerDraft, answer_input: AnswerInput) -> AnswerDraft:
    """기간 밖 문장을 맨 앞으로 옮기거나, 없으면 '데이터 기간 안내' 근거 글의 문장을 넣는다
    (결정적). 근거 글을 그대로 옮기므로 숫자 검증을 통과한다. 다른 문장은 버리지 않는다."""
    if not period_lead_missing(draft, answer_input):
        return draft
    sid = period_check_id(answer_input)
    assert sid is not None  # period_lead_missing이 확인했다
    sentences = list(draft.sentences)
    moved = next((n for n, x in enumerate(sentences) if _states_period(x, sid)), None)
    if moved is not None:
        line = sentences.pop(moved).model_copy(update={"section": "요약"})
    else:
        line = DraftSentence(section="요약", text=answer_input.period_line, citations=[sid])
    return AnswerDraft(sentences=[line, *sentences], missing_info=list(draft.missing_info))


# --- 물은 행의 값으로 답하는 첫 문장 (규칙 10-1) ---------------------------------------------

# 표의 '적용여부' 칸 값
_APPLY_VALUE = re.compile(r"적용\s*여부\s*:\s*(미적용|적용|해당\s*없음)")
_NEGATIVE_VALUES = frozenset({"미적용", "해당없음"})
# 적용되지 않는다는 말 (원문 값 '미적용'·'해당없음'을 옮긴 문장)
_NEGATIVE_WORDING = re.compile(
    r"미적용|적용(?:되|하)지\s*(?:는\s*)?않|적용\s*안\s*(?:됨|됩|돼|되)"
    r"|적용\s*(?:대상)?(?:이|은|는)?\s*아니|해당\s*(?:사항\s*)?(?:이\s*)?없|의무(?:가|는)?\s*없"
    r"|해당(?:되|하)지\s*(?:는\s*)?않|설치(?:하|되)지\s*(?:는\s*)?않|필요(?:가|하지)?\s*(?:없|않)"
)
# 행 이름이 든 절의 끝 (적용 값 극성은 그 절에서만 본다: '펌프는 적용되고 보일러는 미적용')
_CLAUSE_BOUNDARY = re.compile(r"[,，;]|(?:이며|이고|이지만|지만|으며|며|고|나)\s")
# 앞 문장에 기댄 말머리. 문장을 첫 자리로 옮길 때 뗀다('같은 항목의 고효율 …' → '고효율 …').
_DEPENDENT_PREFIX = re.compile(
    r"^(?:또한|그리고|또|한편|다만|아울러|이어서|참고로|"
    r"(?:같은|해당|이|위)\s*(?:항목|표|공고|문구)(?:에서는|에서|에는|에|의|는|도)?)\s*,?\s*"
)
_ROW_SENTENCE_LIMIT = 300  # 결정적 첫 문장에 옮기는 근거 행 길이 상한(자)


def _quote_body(source: AnswerCitation) -> str:
    """근거 글에서 머리글을 뺀 원문 부분 (LLM이 본 글)."""
    return source.text.split("\n원문: ", 1)[-1]


def _term_sources(answer_input: AnswerInput) -> dict[str, list[AnswerCitation]]:
    """물은 행 라벨마다 그 행이 '적용여부' 표 행(_table_rows)으로 든 공고 근거.

    표 행이 아닌 문구(제목 '■ …', 주석 '※ …', 줄글)에만 행 낱말이 든 근거는 넣지 않는다: 첫 문장
    검사(missing_answer_lead)는 값(적용·미적용·해당없음)을 읽을 수 있는 표 행에만 건다. '분양권'·
    '발코니 확장'처럼 줄글에 흔한 낱말이 엉뚱한 줄을 첫 문장으로 끌어오지 않게 한다.
    변경전(정정 전) 근거는 현재 값이 아니라서 뺀다."""
    found: dict[str, list[AnswerCitation]] = {}
    for label in answer_input.asked_terms:
        pattern = ASKED_TERM_SOURCE.get(label)
        if pattern is None:
            continue
        hits = [
            s
            for s in answer_input.sources
            if s.kind == "notice" and not is_before_source(s) and _table_rows(s, pattern)
        ]
        if hits:
            found[label] = hits
    return found


def answer_lead_applies(answer_input: AnswerInput) -> bool:
    """물은 행의 첫 문장 검사(missing_answer_lead)를 거는가.

    공고를 정한 예/아니요·값 질문이고, 물은 행 라벨이 있고, 그 행이 '적용여부' 표 행으로 든 공고
    근거가 있을 때만(_term_sources). 행 낱말이 제목·주석·줄글에만 있으면 걸지 않는다.
    더 앞선 첫 문장 규칙(근거에 없는 주제 12, 질문한 공고의 경쟁률 없음, 정정 전후 11, 경쟁률 8,
    범위 밖만 물음)이 걸리면 보지 않는다.
    """
    if (
        not answer_input.asked_notice
        or answer_input.asked_form not in ANSWER_LEAD_FORMS
        or not answer_input.asked_terms
    ):
        return False
    if (
        answer_input.asked_uncovered
        or answer_input.asked_notice_competition == "missing"
        or answer_input.scope_only
        or any(is_before_source(s) for s in answer_input.sources)
        or (
            answer_input.competition_lead is not None
            and answer_input.competition_lead in answer_input.source_ids
        )
    ):
        return False
    return bool(_term_sources(answer_input))


def _row_lines(source: AnswerCitation, pattern: re.Pattern[str]) -> list[str]:
    """근거 원문에서 그 행 낱말이 든 줄 (공백 정리). 표 문구는 행마다 한 줄이다."""
    body = source.quote or _quote_body(source)
    return [" ".join(line.split()) for line in body.splitlines() if pattern.search(line)]


@dataclass(frozen=True)
class _TableRow:
    """'적용여부' 표의 한 행: 행 이름 칸 값, 칸(머리 공백 제거 → 값), 원문 줄."""

    name: str
    cells: Mapping[str, str]
    line: str

    @property
    def apply(self) -> str:
        return self.cells["적용여부"]


# 행 이름으로 보지 않는 칸 (값·설명 칸)
_NON_NAME_CELLS = frozenset({"적용여부", "비고"})
# 표 행이 아닌 줄의 머리: 제목('■ …'), 주석('※ …'), 열 머리('열: …')
_NON_ROW_HEAD = ("■", "□", "※", "*", "열:")


def _table_rows(source: AnswerCitation, pattern: re.Pattern[str]) -> list[_TableRow]:
    """근거 원문에서 그 행을 가리키는 '적용여부' 표 행.

    행 이름 칸(적용여부·비고가 아닌 칸) 값에 행 낱말이 걸리고, '적용여부' 칸 값이 적용·미적용·
    해당없음 중 하나인 줄만. 제목·주석·열 머리 줄과 '칸: 값' 꼴이 아닌 줄은 표 행이 아니다.
    """
    rows: list[_TableRow] = []
    for line in _row_lines(source, pattern):
        if line.startswith(_NON_ROW_HEAD):
            continue
        cells: dict[str, str] = {}
        name = None
        for cell in line.split("|"):
            key, sep, value = cell.partition(":")
            if not sep:
                continue
            key, value = "".join(key.split()), value.strip()
            cells.setdefault(key, value)
            if name is None and key not in _NON_NAME_CELLS and pattern.search(value):
                name = value
        apply = "".join(cells.get("적용여부", "").split())
        if name and _APPLY_VALUE.fullmatch(f"적용여부:{apply}"):
            rows.append(_TableRow(name=name, cells={**cells, "적용여부": apply}, line=line))
    return rows


def _row_polarity(cited: Sequence[AnswerCitation], pattern: re.Pattern[str]) -> str | None:
    """인용한 근거에서 그 행의 '적용여부' 값 극성: 'negative'(미적용·해당없음) | 'positive'(적용).
    값이 없거나 근거끼리 다르면 None(극성을 보지 않는다)."""
    values = {row.apply for source in cited for row in _table_rows(source, pattern)}
    kinds = {"negative" if v in _NEGATIVE_VALUES else "positive" for v in values}
    return kinds.pop() if len(kinds) == 1 else None


def _clause_around(text: str, start: int, end: int) -> str:
    """text[start:end]가 든 절 (_CLAUSE_BOUNDARY 사이)."""
    begin = 0
    for m in _CLAUSE_BOUNDARY.finditer(text, 0, start):
        begin = m.end()
    stop = _CLAUSE_BOUNDARY.search(text, end)
    return text[begin : stop.start() if stop else len(text)]


def _term_verdict(
    sentence: DraftSentence, label: str, sources: Mapping[str, list[AnswerCitation]]
) -> str | None:
    """이 문장이 물은 행을 말하는가: 'ok' | 'contradicts'(행 이름은 있으나 '적용여부' 값과 반대)
    | None(그 행을 그 근거로 말하지 않음).

    행 낱말이 문장에 있고 그 낱말이 든 근거를 인용해야 한다. 극성은 '적용여부' 표만 보고, 행
    낱말이 든 절(쉼표·'…이고/이며/지만' 사이)에서만 본다: 값이 미적용·해당없음이면 그 절에
    '미적용·적용되지 않·해당 없' 말이 있어야 하고(다른 행의 '미적용'이 물은 행의 틀린 결론을 가리지
    않게), 값이 적용이면 행 낱말부터 절 끝까지 그런 말이 없어야 한다. 정규식이 못 읽는 말투에서
    'contradicts'가 나와도 그 문장을 빼고 근거 행을 그대로 옮긴 문장으로 바꿀 뿐이다.
    """
    pattern = ASKED_TERM_SOURCE[label]
    bare = _bare(sentence.text)
    matches = list(pattern.finditer(bare))
    if not matches:
        return None
    cited = [s for s in sources.get(label, []) if s.id in sentence.citations]
    if not cited:
        return None
    polarity = _row_polarity(cited, pattern)
    if polarity == "negative" and not any(
        _NEGATIVE_WORDING.search(_clause_around(bare, m.start(), m.end())) for m in matches
    ):
        return "contradicts"
    if polarity == "positive":
        match = matches[0]
        end = _CLAUSE_BOUNDARY.search(bare, match.end())
        clause = bare[match.start() : end.start() if end else len(bare)]
        if _NEGATIVE_WORDING.search(clause):
            return "contradicts"
    return "ok"


def answer_lead_missing(draft: AnswerDraft, answer_input: AnswerInput) -> bool:
    """물은 행을 물은 질문의 첫 문장(기간 밖 문장이 있으면 그다음)이 그 행의 값으로 답하지
    않았는가 (missing_answer_lead). 결정적으로 고칠 수 있을 때만 참이다."""
    if not draft.sentences or not answer_lead_applies(answer_input):
        return False
    at = lead_offset(answer_input)
    sources = _term_sources(answer_input)

    def states(sentence: DraftSentence) -> bool:
        return any(_term_verdict(sentence, label, sources) == "ok" for label in sources)

    if at < len(draft.sentences) and states(draft.sentences[at]):
        return False
    # 고칠 수 있을 때만 건다(repair_answer_lead): 그 행을 말한 뒤 문장이 있거나 근거 행을 옮길 수
    # 있어야 한다. 둘 다 없으면 결정적으로 고칠 길이 없으니 이 검사로 LLM 답을 버리지 않는다.
    return any(states(s) for s in draft.sentences[at + 1 :]) or _row_sentence(sources) is not None


def _row_sentence(sources: Mapping[str, list[AnswerCitation]]) -> DraftSentence | None:
    """물은 행을 근거 원문 그대로 옮긴 결정적 첫 문장. 옮길 행이 없으면 None.

    '공고 <ID>의 <쪽> <항목> 표에서 <행 이름>의 적용여부는 <값>입니다(비고: …)'. '적용여부' 표
    행(_table_rows)만 쓴다: 제목·주석·줄글 줄은 물은 행의 값이 아니라서 첫 문장으로 옮기지 않는다.
    근거 글(LLM이 본 글, 1000자 상한)에 그대로 있는 행만 쓰므로 숫자 검증을 통과한다. 정정으로
    바뀐 값이면 그 표시를 함께 밝힌다.
    """
    for label, hits in sources.items():
        pattern = ASKED_TERM_SOURCE[label]
        for source in hits:
            for row in _table_rows(source, pattern):
                if len(row.line) > _ROW_SENTENCE_LIMIT or row.line not in source.text:
                    continue
                where = f"공고 {source.notice_id}의 {source.page_label} {source.item_no}"
                notes = [f"비고: {row.cells['비고']}"] if row.cells.get("비고") else []
                if source.correction_change:
                    notes.append(f"{source.correction_change}의 값")
                tail = f"({', '.join(notes)})" if notes else ""
                text = f"{where} 표에서 {row.name}의 적용여부는 {row.apply}입니다{tail}."
                return DraftSentence(section="요약", text=text, citations=[source.id])
    return None


def _without_dependent_prefix(text: str) -> str:
    stripped = _DEPENDENT_PREFIX.sub("", text, count=1)
    return stripped if stripped.strip() else text


def repair_answer_lead(draft: AnswerDraft, answer_input: AnswerInput) -> AnswerDraft:
    """물은 행의 값으로 답한 문장을 첫 자리(기간 밖 문장이 있으면 그다음)로 옮긴다 (결정적).

    - 첫 자리 문장이 그 행을 말하면서 '적용여부' 값과 반대면 그 문장은 뺀다(원문과 어긋난 결론을
      남기지 않는다).
    - 그 행의 값으로 답한 문장이 뒤에 있으면 옮기고 section을 '요약'으로, 앞 문장에 기댄 말머리
      ('같은 항목의')는 뗀다.
    - 없으면 근거 행을 그대로 옮긴 문장(_row_sentence)을 넣는다. 옮길 행도 없으면 그대로 둔다.
    LLM 답을 대체 답변으로 버리지 않는다. 결과는 다시 validate_draft와 판정 검사를 받는다.
    """
    if not answer_lead_missing(draft, answer_input):
        return draft
    sources = _term_sources(answer_input)
    sentences = list(draft.sentences)
    at = min(lead_offset(answer_input), len(sentences))
    if at < len(sentences) and any(
        _term_verdict(sentences[at], label, sources) == "contradicts" for label in sources
    ):
        sentences.pop(at)
    moved = next(
        (
            n
            for n, x in enumerate(sentences)
            if n >= at and any(_term_verdict(x, label, sources) == "ok" for label in sources)
        ),
        None,
    )
    if moved is not None:
        found = sentences.pop(moved)
        line = found.model_copy(
            update={"section": "요약", "text": _without_dependent_prefix(found.text)}
        )
    else:
        row = _row_sentence(sources)
        if row is None:
            return draft
        line = row
    return AnswerDraft(
        sentences=[*sentences[:at], line, *sentences[at:]], missing_info=list(draft.missing_info)
    )


# 변경전 값임을 밝히는 표시 (eval.answer_checks.BEFORE_MARK와 같은 낱말에서 '최초·잘못'처럼 다른
# 뜻으로 흔한 말은 뺐다). 문장 단위 검사는 has_before_mark: '기존·원래'는 값 바로 앞에 붙을 때만.
BEFORE_MARK = re.compile(r"변경\s*전|정정\s*전|바뀌기\s*전|기존|종전|당초|이전\s*값|원래")
# 그것만으로 변경전을 밝히는 표시
_BEFORE_STRONG = re.compile(
    r"변경\s*전|정정\s*전|수정\s*전|바뀌기\s*전|정정되기\s*전|종전|당초|이전\s*값"
)
# 다른 뜻으로도 흔한 표시('기존 안내와 같습니다'): 값(숫자·따옴표 값) 바로 앞에 붙을 때만 인정
_BEFORE_WEAK = re.compile(r"기존|원래")
_WEAK_GAP = 10  # '기존' 끝과 값 사이 글자 수 상한 ('기존 금액은 5,510,000원')
# 변경후·현재 값을 가리키는 표시. 변경전 표시와 값 사이에 오면 그 값은 변경전이 아니다.
_AFTER_MARK = re.compile(
    r"변경\s*후|정정\s*후|수정\s*후|바뀐\s*(?:뒤|후)|현재|지금은|정정\s*반영본|정정된|변경된"
    r"|정정(?:공고)?\s*(?:으로|로)(?![가-힣])"
)
# 주택형 표기('84DT2', '84DT1A', '59C'). 숫자 검사에서는 값으로 보지 않는다.
_TYPE_TOKEN = re.compile(
    r"(?<![0-9A-Za-z])\d{2,3}(?:\.\d+)?[A-Za-z]{1,3}\d?[A-Za-z]?(?![0-9A-Za-z])"
)
# 숫자 뒤에 붙은 표시: '5,510,000원(변경전)'
_TRAILING_MARK = re.compile(r"\s*(?:만\s*)?(?:천\s*)?(?:원|%|㎡|세대|호|건)?\s*[\(（\[]\s*")
# 섞인 내용(변경 전·후가 한 줄)의 칸 머리·화살표
_BEFORE_CELL = re.compile(r"기존|변경\s*전|정정\s*전|수정\s*전|당초|종전")
_AFTER_CELL = re.compile(r"변경\s*후|정정\s*후|수정\s*후|정정|변경")
_ARROW = re.compile(r"→|->|⇒|▶")
_TYPE_JOIN = 8  # 주택형 표기 묶음('84DT1A와 84DT1B', '84DT2 / 84DT3') 사이 글자 수 상한


def has_before_mark(text: str) -> bool:
    """글에 변경전 표시가 있는가. '기존·원래'는 값 바로 앞에 붙을 때만 친다."""
    if _BEFORE_STRONG.search(text):
        return True
    for m in _BEFORE_WEAK.finditer(text):
        tail = text[m.end() : m.end() + _WEAK_GAP + 1]
        if re.match(rf"[^\d.]{{0,{_WEAK_GAP}}}?(?:\d|[‘'“\"「])", tail):
            return True
    return False


def _masked(text: str) -> str:
    """주택형 표기를 같은 길이의 공백으로 가린 글 (숫자 위치를 그대로 둔다)."""
    return _TYPE_TOKEN.sub(lambda m: " " * len(m.group(0)), text)


def _value_tokens(text: str) -> list[tuple[int, int, Decimal]]:
    """글 속 값 숫자 (시작, 끝, 값). 주택형 표기 속 숫자·날짜 모양 토막은 뺀다."""
    out: list[tuple[int, int, Decimal]] = []
    for m in _NUMBER.finditer(_masked(text)):
        token = m.group(0)
        if _date_parts(token) is not None:
            continue
        value = _as_decimal(token)
        if value is not None:
            out.append((m.start(), m.end(), value))
    return out


def _row_pairs(text: str) -> tuple[set[tuple[str, Decimal]], set[Decimal]]:
    """표 행(줄)마다 (주택형, 값) 짝과 값 집합."""
    pairs: set[tuple[str, Decimal]] = set()
    values: set[Decimal] = set()
    for line in text.splitlines():
        types = {t.upper() for t in _TYPE_TOKEN.findall(line)}
        nums = {v for _, _, v in _value_tokens(line)}
        values |= nums
        pairs |= {(t, v) for t in types for v in nums}
    return pairs, values


def _mixed_sides(text: str) -> tuple[str, str, str]:
    """섞인 내용 → (변경전 글, 변경후 글, 나누지 못한 글). 칸 머리('기존: …')와 화살표로 나눈다."""
    before: list[str] = []
    after: list[str] = []
    unknown: list[str] = []
    for line in text.splitlines():
        if _ARROW.search(line):
            left, right = _ARROW.split(line, maxsplit=1)
            before.append(left)
            after.append(right)
            continue
        for cell in line.split("|"):
            head, sep, _ = cell.partition(":")
            if sep and _BEFORE_CELL.search(head):
                before.append(cell)
            elif sep and _AFTER_CELL.search(head):
                after.append(cell)
            else:
                unknown.append(cell)
    return "\n".join(before), "\n".join(after), "\n".join(unknown)


@dataclass(frozen=True)
class _BeforeValues:
    """변경전 근거에만 있는 값을 가리는 표 (주택형 짝 우선, 없으면 값만).

    - before_pairs·before_values: 변경전 근거(섞인 내용은 변경전 칸·화살표 왼쪽)의 표 행 값
    - after_pairs·after_values: 변경후·박스 밖 근거(섞인 내용은 변경후 칸·화살표 오른쪽)의 값
    - other_values: 변경전 근거가 아닌 모든 글(근거 머리글·카드 글·섞인 내용의 나누지 못한 칸)
    """

    before_pairs: frozenset[tuple[str, Decimal]]
    before_values: frozenset[Decimal]
    after_pairs: frozenset[tuple[str, Decimal]]
    after_values: frozenset[Decimal]
    other_values: frozenset[Decimal]

    @classmethod
    def of(cls, answer_input: AnswerInput) -> _BeforeValues | None:
        before_pairs: set[tuple[str, Decimal]] = set()
        before_values: set[Decimal] = set()
        after_pairs: set[tuple[str, Decimal]] = set()
        after_values: set[Decimal] = set()
        other: set[Decimal] = set()
        any_before = False
        for s in answer_input.sources:
            body = s.quote or s.text
            if is_before_source(s):
                any_before = True
                if s.section == "correction_mixed":
                    b, a, unknown = _mixed_sides(body)
                    other |= source_numbers(unknown)
                else:
                    b, a = body, ""
                bp, bv = _row_pairs(b)
                ap, av = _row_pairs(a)
                before_pairs |= bp
                before_values |= bv
                after_pairs |= ap
                after_values |= av
                other |= av
            else:
                ap, av = _row_pairs(body)
                after_pairs |= ap
                after_values |= av
                other |= source_numbers(s.text) | av
        if not any_before:
            return None
        for c in answer_input.cards:
            for line in (c.message or "", *c.to_confirm):
                other |= source_numbers(line)
        return cls(
            frozenset(before_pairs),
            frozenset(before_values),
            frozenset(after_pairs),
            frozenset(after_values),
            frozenset(other),
        )

    def side(self, value: Decimal, types: set[str]) -> str | None:
        """'before'(변경전에만 있는 짝·값), 'after'(변경후에만 있는 짝·값), None(가릴 수 없음)."""
        if types:
            in_before = any((t, value) in self.before_pairs for t in types)
            in_after = any((t, value) in self.after_pairs for t in types)
            if in_before != in_after:
                return "before" if in_before else "after"
            if in_before:
                return None
        if value in self.before_values and value not in self.other_values:
            return "before"
        if value in self.after_values and value not in self.before_values:
            return "after"
        return None


def _type_group(text: str, at: int) -> set[str]:
    """at 앞에서 가장 가까운 주택형 표기 묶음('84DT1A와 84DT1B'는 둘 다)."""
    found = [m for m in _TYPE_TOKEN.finditer(text) if m.end() <= at]
    if not found:
        return set()
    group = [found[-1]]
    for m in reversed(found[:-1]):
        gap = text[m.end() : group[-1].start()]
        if len(gap) > _TYPE_JOIN or re.search(r"\d", gap):
            break
        group.append(m)
    return {m.group(0).upper() for m in group}


def _marks(text: str) -> list[tuple[int, int, str]]:
    """글 속 표시 (시작, 끝, 'before'|'after'), 위치 순. '기존·원래'는 'weak'."""
    marks: list[tuple[int, int, str]] = []
    taken: list[tuple[int, int]] = []
    for pattern, kind in (
        (_BEFORE_STRONG, "before"),
        (_AFTER_MARK, "after"),
        (_BEFORE_WEAK, "weak"),
    ):
        for m in pattern.finditer(text):
            if any(m.start() < e and s < m.end() for s, e in taken):
                continue
            taken.append((m.start(), m.end()))
            marks.append((m.start(), m.end(), kind))
    return sorted(marks)


def _mark_for(
    text: str, start: int, end: int, values: list[tuple[int, int, Decimal]]
) -> tuple[str | None, bool]:
    """값 하나에 걸린 표시와, 그 표시와 값 사이에 다른 값이 없는지(바로 붙었는지).

    값 바로 뒤 괄호 표시('5,510,000원(변경전)')가 먼저다. 없으면 값 앞에서 가장 가까운 표시를
    쓴다. '기존·원래'는 값 바로 앞(다른 값 없이 _WEAK_GAP 글자 안)일 때만 변경전 표시로 친다.
    """
    marks = _marks(text)
    trailing = _TRAILING_MARK.match(text, end)
    if trailing:
        for s, _, kind in marks:
            if s == trailing.end() and kind != "weak":
                return kind, True
    for _, e, kind in reversed(marks):
        if e > start:
            continue
        between = any(e <= vs and ve <= start for vs, ve, _ in values)
        if kind == "weak":
            if between or start - e > _WEAK_GAP:
                continue
            return "before", True
        return kind, not between
    return None, False


def before_value_problems(text: str, table: _BeforeValues) -> list[str]:
    """변경전에만 있는 값이 변경전 표시 없이 나오거나, 변경후 값에 변경전 표시가 붙었는가.

    - 변경전 값(그 주택형의 변경전 짝, 주택형이 없으면 변경전 근거에만 있는 값): 값에 걸린
      표시가 변경전이어야 한다. 표시가 없거나 '변경후·현재·정정으로'면 before_value_unmarked.
    - 변경후 값에 변경전 표시가 바로 붙으면(사이에 다른 값 없음) before_value_swapped.
    값만 같고 주택형으로도 가릴 수 없는 값(변경 전·후 표에 다 있는 값)은 보지 않는다.
    """
    problems: list[str] = []
    values = _value_tokens(text)
    for start, end, value in values:
        side = table.side(value, _type_group(text, start))
        if side is None:
            continue
        kind, adjacent = _mark_for(text, start, end, values)
        if side == "before" and kind != "before":
            problems.append("before_value_unmarked")
        elif side == "after" and kind == "before" and adjacent:
            problems.append("before_value_swapped")
    return problems


# '정정 반영본 문구 기준' 표기 (정정으로 바뀐 값을 밝힌 것으로 치지 않는다)
_REISSUE_PHRASE = re.compile(r"정정\s*반영본")
# 물은 것을 근거에서 찾지 못했다는 첫 문장. 맨 '없습니다'는 근거·공고·데이터를 가리킬 때만 친다
# ('디딤돌 금리는 … 별도 제한은 없습니다'처럼 지어낸 답이 '찾지 못했다'로 통과하지 않게).
GAP_LEAD = re.compile(
    r"찾지\s*못|찾을\s*수\s*없|확인되지\s*않|확인할\s*수\s*없|나와\s*있지\s*않|담겨\s*있지\s*않"
    r"|포함되어\s*있지\s*않|다루지\s*않|실려\s*있지\s*않|적혀\s*있지\s*않"
    r"|(?:근거|공고|원문|자료|데이터|정보|내용|문구)(?:에는|에서는|에|엔)\s*(?:\S+\s+){0,3}?"
    r"(?:없습니다|없어요|없으며|없고)"
)


# 대체 답변 대신 고칠 수 있는 문제: 정정 표시만 빠진 초안 (repair_correction_labels), 공고 목록
# 첫머리가 없는 초안 (repair_list_lead), 목록 공고 문장이 다른 공고의 일정 근거를 인용한 초안
# (repair_list_schedule: 그 문장을 결정적 목록 줄 + 원문 일정 칸으로 바꾼다), 목록 고정 안내
# 문장이 없는 초안 (repair_list_status_note: 목록 첫머리 끝에 그 문장을 넣는다),
# 통근 결과가 첫머리에 없는 초안 (repair_commute_lead), 범위 밖 문장이 제자리에 없는 초안
# (repair_scope_lead), 기간 밖 문장이 첫 문장이 아닌 초안 (repair_period_lead), 물은 행의 값이
# 첫 문장이 아닌 초안 (repair_answer_lead). 정규식 판단이 틀려도 문장 순서를 바꾸거나 근거 글을
# 옮긴 문장을 더할 뿐 LLM 답을 버리지 않는다.
REPAIRABLE = frozenset(
    {
        "missing_period_lead",
        "missing_answer_lead",
        "missing_correction_label",
        "missing_change_label",
        "missing_commute_lead",
        "missing_scope_lead",
        "missing_list_lead",
        LIST_SCHEDULE_MISMATCH,
        LIST_STATUS_NOTE_MISSING,
    }
)


def repair_commute_lead(draft: AnswerDraft, answer_input: AnswerInput) -> AnswerDraft:
    """통근 결과 문장을 첫머리 자리로 옮긴다 (결정적, missing_commute_lead).

    자리: commute_first면 맨 앞, 섞인 질문이면 다른 첫머리 문장들 바로 뒤(commute_window 안).
    - 통근 결과를 말한 문장(_states_commute)이 뒤에 있으면 그 문장을 옮기고 section을 '요약'으로.
    - 없으면 통근 첫머리 근거 글의 문장(commute_lead_lines)을 그대로 넣는다. 근거 글을 옮기므로
      숫자·번호 검증을 통과한다.
    결과는 다시 validate_draft와 판정 검사를 받는다.
    """
    if not commute_lead_missing(draft, answer_input):
        return draft
    ids = _commute_ids(answer_input)
    state = answer_input.commute_state
    sentences = list(draft.sentences)
    if answer_input.commute_first:
        at = 0
    else:
        # 다른 첫머리 문장들 바로 뒤. 요약이 그보다 일찍 끝나면 요약 끝(화면에서 요약이 한 번만
        # 나오게).
        window = commute_window(answer_input)
        summary_end = next(
            (n for n, x in enumerate(sentences) if x.section != "요약"), len(sentences)
        )
        at = max(1, min(window - 1, summary_end))
    moved = next(
        (n for n, x in enumerate(sentences) if n >= at and _states_commute(x, ids, state)), None
    )
    if moved is not None:
        lines = [sentences.pop(moved).model_copy(update={"section": "요약"})]
    else:
        cites = answer_input.commute_lead_citations
        lines = [
            DraftSentence(
                section="요약",
                text=line,
                citations=list(cites[i]) if i < len(cites) else [answer_input.commute_lead or 0],
            )
            for i, line in enumerate(answer_input.commute_lead_lines)
        ]
    at = min(at, len(sentences))
    return AnswerDraft(
        sentences=[*sentences[:at], *lines, *sentences[at:]], missing_info=list(draft.missing_info)
    )


def repair_correction_labels(draft: AnswerDraft, answer_input: AnswerInput) -> AnswerDraft:
    """정정 표시만 빠진 초안에 근거의 버전 표기를 옮긴 '정정' 문장을 덧붙인다 (결정적).

    LLM이 정정 반영본 문구를 옮기고 '정정 반영본 문구 기준'을 빠뜨리면 예전에는 답변 전체를
    대체 답변으로 바꿨다. 표시는 근거 머리글(적용 버전·정정으로 바뀐 값)에 이미 있으므로 그 글을
    그대로 옮긴 문장을 section '정정' 자리에 넣는다. 숫자는 근거 머리글에 있는 것만 쓴다. 결과는
    다시 validate_draft와 판정 검사를 받는다.
    """
    by_id = {s.id: s for s in answer_input.sources}
    cited: list[int] = []
    labeled: set[int] = set()
    changed: set[int] = set()
    for sentence in draft.sentences:
        bare = _bare(sentence.text)
        ids = [i for i in sentence.citations if i in by_id]
        cited.extend(i for i in ids if i not in cited)
        if "정정" in bare:
            labeled.update(ids)
            if "정정" in _REISSUE_PHRASE.sub("", bare):
                changed.update(ids)
    lines: list[DraftSentence] = []
    groups: dict[tuple[str, str], list[int]] = {}
    # 같은 공고·쪽·항목·정정 표시의 근거(한 표가 청크 여럿으로 나뉜 것)는 한 문장에 함께 인용한다.
    changes: dict[tuple[str, str, str, str], list[int]] = {}
    for i in cited:
        src = by_id[i]
        if src.kind == "notice" and src.correction_change and i not in changed:
            key = (
                src.notice_id or "",
                src.page_label or "",
                src.item_no or "",
                src.correction_change,
            )
            changes.setdefault(key, []).append(i)
            labeled.add(i)
        elif i not in labeled and needs_correction_label(src) and src.kind == "notice":
            groups.setdefault((src.notice_id or "", src.applied_version_label or ""), []).append(i)
    for (notice_id, page_label, item_no, change), ids in changes.items():
        lines.append(
            DraftSentence(
                section="정정",
                text=f"공고 {notice_id}의 {page_label} {item_no} 문구는 {change}의 값입니다.",
                citations=ids,
            )
        )
    for (notice_id, label), ids in groups.items():
        shown = label if "정정" in label else ", ".join(x for x in (label, "정정공고") if x)
        lines.append(
            DraftSentence(
                section="정정",
                text=f"공고 {notice_id}의 인용 문구는 {shown}입니다.",
                citations=ids,
            )
        )
    has_label = any("정정" in _bare(s.text) for s in [*draft.sentences, *lines])
    if answer_input.correction_label_required(cited) and not has_label:
        pool = (
            [by_id[i] for i in cited]
            if answer_input.correction_label_if_cited
            else answer_input.sources
        )
        src = next((s for s in pool if marks_correction(s)), None)
        if src is not None and src.kind == "notice":
            label = src.applied_version_label or "정정공고"
            shown = label if "정정" in label else f"{label}, 정정공고"
            lines.append(
                DraftSentence(
                    section="정정",
                    text=f"공고 {src.notice_id}의 인용 문구는 {shown}입니다.",
                    citations=[src.id],
                )
            )
    if not lines:
        return draft
    order = list(SECTION_ORDER)
    rank = {name: n for n, name in enumerate(order)}
    sentences = list(draft.sentences)
    at = next(
        (n for n, s in enumerate(sentences) if rank.get(s.section, 0) > rank["정정"]),
        len(sentences),
    )
    # 같은 section '정정' 문장들 뒤에 넣는다(화면에서 section이 한 번만 나오게)
    return AnswerDraft(
        sentences=[*sentences[:at], *lines, *sentences[at:]], missing_info=list(draft.missing_info)
    )


# 'N대 1' 꼴의 경쟁률 값 (범위 이름과 짝지어 보는 값)
_RATIO_VALUE = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)\s*대\s*1(?![\d.])")


@dataclass(frozen=True)
class _ScopeNames:
    """경쟁률 범위를 글에서 부르는 이름들 → 범위 이름(넓힌 범위·유형 이름).

    - 범위 이름 그대로('신혼부부 특별공급', '특별공급 합계(요청 유형)'), 꼬리 '(요청 유형)'을
      뗀 이름.
    - 요청 지역만의 범위('신생아 특별공급 · 세종만')는 그 넓힌 범위 이름으로 본다.
    - 질문 추출기의 공급 유형 낱말('신혼부부', '신생아', '신혼 특공' …) 중 범위 이름과 같은 유형.
    allowed: 범위 이름 → 그 이름으로 불러도 되는 근거 범위들(범위, 그 범위의 요청 지역만 범위).
    """

    aliases: tuple[tuple[str, str], ...]  # (글에 나오는 이름, 범위 이름), 긴 이름 먼저
    allowed: Mapping[str, frozenset[str]]
    # 지역 비교 근거의 지역을 글에서 부르는 이름 (표기, 지역), 긴 표기 먼저. 지역 비교가 아니면 빈
    # 튜플. 시도 공식·짧은 이름과 그 시도의 시 이름('청주' → 충북)을 받는다.
    region_aliases: tuple[tuple[str, str], ...] = ()

    @staticmethod
    def of(sources: Sequence[AnswerCitation]) -> _ScopeNames:
        allowed: dict[str, set[str]] = {}
        for s in sources:
            if s.kind != "competition" or not s.scope:
                continue
            pair = split_region_only_label(s.scope)
            base = pair[0] if pair else s.scope
            allowed.setdefault(base, set()).add(s.scope)
        aliases: dict[str, str] = {}
        for base in allowed:
            aliases.setdefault(base, base)
            short = base.replace(REQUESTED_TOTAL_MARK, "").strip()
            if short:
                aliases.setdefault(short, base)
            for region_only in allowed[base]:
                aliases.setdefault(region_only, base)
        for keyword, name in SUPPLY_TYPE_KEYWORDS:
            if name in allowed:
                aliases.setdefault(keyword, name)
        ordered = tuple(sorted(aliases.items(), key=lambda kv: -len(kv[0])))
        compared = {s.compare_region for s in sources if s.kind == "competition"} - {None}
        region_aliases: dict[str, str] = {}
        if len(compared) >= 2:
            for key, forms in PROVINCES:
                if key in compared:
                    for form in forms:
                        region_aliases.setdefault(form, key)
            for city, forms, province in CITIES:
                if province in compared:
                    for form in (city, *forms):
                        region_aliases.setdefault(form, province)
            for region in compared:  # 표에 없는 지역 이름은 그대로
                region_aliases.setdefault(str(region), str(region))
        return _ScopeNames(
            ordered,
            {k: frozenset(v) for k, v in allowed.items()},
            tuple(sorted(region_aliases.items(), key=lambda kv: -len(kv[0]))),
        )

    def find_regions(self, text: str) -> list[tuple[int, int, str]]:
        """글에 나온 비교 지역 이름들 (시작, 끝, 지역). 겹치면 긴 이름만. 한글 바로 뒤에 붙은
        표기('정부세종청사'의 '세종')는 다른 낱말의 일부라 뺀다."""
        hits: list[tuple[int, int, str]] = []
        for alias, region in self.region_aliases:
            for m in re.finditer(re.escape(alias), text):
                if m.start() > 0 and "가" <= text[m.start() - 1] <= "힣":
                    continue
                hits.append((m.start(), m.end(), region))
        return _non_overlapping(hits)

    def find(self, text: str) -> list[tuple[int, int, str]]:
        """글에 나온 범위 이름들 (시작, 끝, 범위 이름). 겹치면 긴 이름만."""
        hits: list[tuple[int, int, str]] = []
        for alias, base in self.aliases:
            start = text.find(alias)
            while start >= 0:
                hits.append((start, start + len(alias), base))
                start = text.find(alias, start + 1)
        return _non_overlapping(hits)


def _non_overlapping(hits: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """(시작, 끝, 값) 중 겹치지 않는 것만, 시작 순. 같은 위치면 긴 것."""
    hits.sort(key=lambda h: (h[0], -(h[1] - h[0])))
    found: list[tuple[int, int, str]] = []
    covered = -1
    for start, end, value in hits:
        if start < covered:
            continue
        covered = end
        found.append((start, end, value))
    return found


def _paired_ratios(bare: str, names: _ScopeNames) -> list[tuple[Decimal, str | None]]:
    """문장의 'N대 1' 값마다 그 값이 가리키는 범위 이름 (못 정하면 None).

    값 바로 앞의 범위 이름(사이에 다른 경쟁률 값이 없을 때)을 먼저 보고, 없으면 바로 뒤의 이름
    ('1.88대 1인 신혼부부 특별공급보다')을 본다.
    """
    found = names.find(bare)
    ratios = [(m.start(), m.end(), m.group(1)) for m in _RATIO_VALUE.finditer(bare)]
    paired: list[tuple[Decimal, str | None]] = []
    for idx, (start, end, token) in enumerate(ratios):
        value = _as_decimal(token)
        if value is None:
            continue
        prev_end = ratios[idx - 1][1] if idx > 0 else -1
        next_start = ratios[idx + 1][0] if idx + 1 < len(ratios) else len(bare) + 1
        before = [n for n in found if prev_end <= n[0] and n[1] <= start]
        after = [n for n in found if end <= n[0] and n[1] <= next_start]
        if before:
            paired.append((value, before[-1][2]))
        elif after:
            paired.append((value, after[0][2]))
        else:
            paired.append((value, None))
    return paired


# 값 뒤에 '인'·'의'로 붙은 지역 이름('2.17대 1(공고 3건)인 세종')은 그 값의 지역이다.
_TRAILING_REGION = re.compile(r"(?:\s*\([^()]*\))*\s*(?:인|의)\s+")


def _paired_regions(bare: str, names: _ScopeNames) -> list[tuple[Decimal, str | None]]:
    """지역 비교 답 문장의 'N대 1' 값마다 그 값이 가리키는 지역 (못 정하면 None).

    값 바로 앞(앞 경쟁률 값 뒤부터)에 나온 지역 이름을 보고, 없으면 바로 뒤(다음 경쟁률 값
    앞까지)를 본다. 그 구간에 서로 다른 지역이 둘 이상이면('세종과 대전은 각각 …') 정하지 않는다.
    앞 값 뒤에 '인'으로 붙은 지역('2.17대 1인 세종보다 3.67대 1인 대전이')은 앞 값의 것이라
    다음 값의 앞 구간에서 뺀다.
    """
    found = names.find_regions(bare)
    ratios = [(m.start(), m.end(), m.group(1)) for m in _RATIO_VALUE.finditer(bare)]
    paired: list[tuple[Decimal, str | None]] = []
    for idx, (start, end, token) in enumerate(ratios):
        value = _as_decimal(token)
        if value is None:
            continue
        prev_end = ratios[idx - 1][1] if idx > 0 else -1
        next_start = ratios[idx + 1][0] if idx + 1 < len(ratios) else len(bare) + 1
        before = {
            r
            for s, e, r in found
            if prev_end <= s
            and e <= start
            and not (idx > 0 and _TRAILING_REGION.fullmatch(bare, prev_end, s))
        }
        after = {r for s, e, r in found if end <= s and e <= next_start}
        side = before or after
        paired.append((value, next(iter(side)) if len(side) == 1 else None))
    return paired


def _region_mislabeled(bare: str, cited: Sequence[AnswerCitation], names: _ScopeNames) -> bool:
    """지역 비교 답에서 경쟁률 값이 그 앞(또는 뒤)에 쓴 지역의 근거에 없는가.

    예: '세종 2.10대 1, 대전 1.88대 1'처럼 지역끼리 값을 뒤바꾼 문장. 두 값 모두 인용한 근거에
    있어 ungrounded_number로는 걸리지 않는다. 지역을 못 정한 값은 보지 않는다."""
    if not names.region_aliases:
        return False
    for value, region in _paired_regions(bare, names):
        if region is None:
            continue
        if not any(
            s.kind == "competition"
            and s.compare_region == region
            and value in source_numbers(s.text)
            for s in cited
        ):
            return True
    return False


def _ratio_mislabeled(bare: str, cited: Sequence[AnswerCitation], names: _ScopeNames) -> bool:
    """경쟁률 값이 그 앞(또는 뒤)에 쓴 범위 이름의 근거에 없는가.

    예: 신혼부부·신생아 근거를 함께 인용하고 '신혼부부 특별공급은 4.00대 1, 신생아 특별공급은
    1.88대 1'처럼 값을 뒤바꾼 문장. 숫자는 인용한 근거 어딘가에 있어 ungrounded_number로는
    걸리지 않는다. 이름을 못 정한 값은 보지 않는다.
    """
    if not names.aliases:
        return False
    for value, base in _paired_ratios(bare, names):
        if base is None:
            continue
        scopes = names.allowed.get(base, frozenset())
        if not any(
            s.kind == "competition" and s.scope in scopes and value in source_numbers(s.text)
            for s in cited
        ):
            return True
    return False


def _stated_values(
    sentence: DraftSentence, requirement: LeadRequirement, names: _ScopeNames
) -> set[Decimal]:
    """문장이 그 범위 이름으로(또는 이름 없이) 밝히고 근거를 인용한 그 범위의 경쟁률 값들."""
    bare = _bare(sentence.text)
    ids = set(sentence.citations) | {int(m) for m in _MARKER.findall(sentence.text)}
    if not ids & requirement.ids:
        return set()
    stated = {
        value
        for value, base in _paired_ratios(bare, names)
        if value in requirement.values and base in (None, requirement.label)
    }
    if requirement.region is not None:
        # 지역 비교: 그 값을 다른 지역 이름으로 말한 것은 세지 않는다.
        stated &= {
            value
            for value, region in _paired_regions(bare, names)
            if region in (None, requirement.region)
        }
    return stated


def lead_missing(draft: AnswerDraft, answer_input: AnswerInput) -> bool:
    """경쟁률을 물은 답변(경쟁률 카드 ok)이 첫머리에서 경쟁률을 직접 말하지 않았는가.

    - 첫 문장은 밝혀야 할 범위 중 하나의 종합 경쟁률을 그 범위 이름·근거와 함께 말한다.
    - 첫 (밝힐 값 수 + 2)문장 안에서 범위마다 경쟁률을 말한다. 요청 지역만 값과 유사 지역까지
      넓힌 값이 둘 다 있으면 둘 다.
    정정·확인 항목 안내가 먼저 오고 경쟁률이 뒤로 밀린 답변을 걸러 낸다(카드 수치로 만든
    대체 답변은 첫 문장이 비교 요약이라 통과한다). 값과 범위 이름이 어긋난 문장은 세지 않는다.
    """
    requirements = answer_input.lead_requirements
    if len(requirements) < LEAD_CHECK_MIN_SCOPES or not draft.sentences:
        return False
    if answer_input.asked_form == ELIGIBILITY_FORM:
        return False  # 자격·당첨 여부 질문은 확인 항목이 먼저다 (missing_checklist_lead)
    names = _ScopeNames.of(answer_input.sources)
    # 기간 밖 문장(규칙 14)이 맨 앞이면 경쟁률 첫머리는 그다음 문장부터다.
    offset = lead_offset(answer_input)
    head = draft.sentences[: 1 + offset]
    if not any(_stated_values(s, r, names) for s in head for r in requirements):
        return True
    window = draft.sentences[: offset + sum(len(r.values) for r in requirements) + 2]
    for r in requirements:
        stated: set[Decimal] = set()
        for s in window:
            stated |= _stated_values(s, r, names)
        if stated != set(r.values):
            return True
    return False


def guard_texts(draft: AnswerDraft) -> list[str]:
    """LLM 판정 검사에 넘길 글: 문장(근거 번호 표기를 뺀 것)과 missing_info, 빈 것은 뺀다."""
    texts = [_bare(s.text).strip() for s in draft.sentences]
    texts += [m.strip() for m in draft.missing_info]
    return [t for t in texts if t]


# ---------------------------------------------------------------------------
# 결과
# ---------------------------------------------------------------------------


class AnswerSentence(BaseModel):
    section: str
    text: str
    citations: list[int] = Field(default_factory=list)


class ComposedAnswer(BaseModel):
    """최종 답변. source="llm"이면 검증 통과, "fallback"이면 카드만으로 만든 대체 답변."""

    source: Literal["llm", "fallback"]
    reason: str | None = None  # 대체 사유 코드 (예: "timeout", "validation_failed")
    problems: list[str] = Field(default_factory=list)  # 검증 실패 코드
    text: str  # 화면용 글 ("■ 섹션", "문장 [1]" 줄)
    sentences: list[AnswerSentence] = Field(default_factory=list)
    missing_info: list[str] = Field(default_factory=list)
    citations: list[AnswerCitation] = Field(default_factory=list)  # [n] → 근거
    data_as_of: date | None = None
    model: str | None = None
    disclaimer: str = DISCLAIMER


_SECTION_BY_TOPIC = {"소득·증빙": "소득·증빙", INCOME_TABLE_TOPIC: "소득·증빙"}


def fallback_answer(
    answer_input: AnswerInput, reason: str, problems: Sequence[str] = ()
) -> ComposedAnswer:
    """카드만으로 만든 결정적 대체 답변. 문장은 근거 글을 옮기므로 검증을 항상 통과한다.

    첫 문장(물은 것에 바로 답하는 줄)은 다음 순서로 고른다.
    1. 물은 주제가 근거에 없으면(asked_uncovered, 질문한 공고의 경쟁률 줄 없음): 찾지 못했다는 줄.
    2. 답할 근거가 하나도 없으면(공고 목록 대조 결과도 없음): 조건에 맞는 공고 근거를 찾지
       못했다는 줄 (데이터 기준일 근거 인용). 예전에는 데이터 기준일 줄이 첫 줄이었다.
    2-1. 공고 목록 질문(asked_form 'list', '공고 목록' 근거, 2보다 먼저 본다): 목록 안내 문장 →
       공고마다 목록 줄과 원문 일정 칸(schedule_clause)을 한 문장으로. 대체 사유 안내는 추가
       정보로 옮긴다.
    3. 자격·당첨 여부 질문(asked_form 'eligibility'): 판정 대신 아래 공고 항목에서 기준을 확인하라는
       줄 (신청 자격 근거 인용). 대체 사유 안내는 추가 정보로 옮긴다.
    4. 그 밖: 경쟁률 비교 요약(경쟁률을 물음) → 대체 사유 안내.
    통근 첫머리(통근 후보 요약·조회 결과 문장): commute_first면 맨 앞(위 1~4보다 먼저), 통근을
    함께 물었으면 위 첫 줄들과 경쟁률 비교 요약 바로 뒤, 질문 초점을 모르면 통근 section 첫 줄.
    범위 밖 주제(asked_out_of_scope): 그것만 물었고 답할 근거가 없으면 '제공하지 않습니다' 줄이
    첫 줄이고 공고 목록 대조(질문한 공고가 데이터에 없음) 줄이 둘째 줄이다(_scope_only_answer).
    그것만 물었는데 근거가 있으면 그 줄을 맨 앞에 두고 근거 줄을 그대로 싣는다. 섞인 질문이면
    위 첫 줄들(통근 첫머리 포함) 바로 뒤에 둔다.
    """
    if (
        answer_input.scope_only
        and not answer_input.has_evidence
        and scope_check_id(answer_input) is not None
    ):
        # 범위 밖만 물었고 답할 근거도 없다: 범위 밖 안내 한 줄(+공고 목록 대조). 근거가 있으면
        # (LLM 실패·한도·과부하) 아래 일반 대체 답변이 근거 줄을 싣고 범위 밖 줄을 맨 앞에 둔다.
        return _scope_only_answer(answer_input, reason, problems)
    family = reason.split(":", 1)[0]
    intro = FALLBACK_MESSAGES.get(family, DEFAULT_FALLBACK_MESSAGE)
    sentences: list[dict[str, Any]] = []
    first_notice = next((s for s in answer_input.sources if s.kind == "notice"), None)
    eligibility = answer_input.asked_form == ELIGIBILITY_FORM and first_notice is not None
    listing = _lists_notices(answer_input)
    for s in answer_input.sources:
        if s.kind == "notice":
            if listing and s.topic == SCHEDULE_TOPIC and schedule_clause(s) is not None:
                continue  # 공고 목록 질문의 일정 근거는 첫머리 목록 줄 바로 뒤에 싣는다
            shown = _fallback_label(s)
            label = f"({shown})" if shown else ""
            sentences.append(
                {
                    "section": _SECTION_BY_TOPIC.get(s.topic or "", "확인 항목"),
                    "text": (
                        f"공고 {s.notice_id}의 {s.page_label} {s.item_no} 항목{label}을 "
                        "원문에서 확인하세요."
                    ),
                    "citations": [s.id],
                }
            )
        elif s.kind == "correction":
            sentences.append({"section": "정정", "text": s.text, "citations": [s.id]})
        elif s.kind in ("competition", "competition_note"):
            sentences.append({"section": "경쟁률", "text": s.text, "citations": [s.id]})
        elif s.id == answer_input.commute_lead:
            continue  # 통근 첫머리 근거는 아래에서 문장(commute_lead_lines)으로 싣는다
        elif s.kind == "commute":
            sentences.append({"section": "통근", "text": s.text, "citations": [s.id]})
        elif s.kind == "data" and s.title == CATALOG_CHECK_TITLE:
            # 질문한 단지 공고가 데이터에 없다는 대조 결과가 이 답의 요지다 → 요약 첫 줄로.
            sentences.append({"section": "요약", "text": s.text, "citations": [s.id]})
        elif s.kind == "data" and s.title in (
            SCOPE_CHECK_TITLE,
            PERIOD_CHECK_TITLE,
            NOTICE_LIST_TITLE,
        ):
            continue  # 범위 밖·기간 밖·공고 목록 근거는 아래에서 첫머리 문장으로 싣는다
        elif s.kind == "data":
            sentences.append({"section": "기타", "text": s.text, "citations": [s.id]})
    order = list(SECTION_ORDER)
    sentences.sort(key=lambda d: order.index(d["section"]))
    if first_notice is not None and not eligibility and not listing:
        # 안내 문장은 변경전 근거를 인용하지 않는다(그 문장은 변경전 표시가 없다). 정정 전후 대조
        # 근거가 카드 앞에 오므로 변경전이 아닌 첫 공고 근거, 없으면 데이터 기준일을 인용한다.
        intro_cite = next(
            (s.id for s in answer_input.sources if s.kind == "notice" and not is_before_source(s)),
            answer_input.data_as_of_source or first_notice.id,
        )
        sentences.insert(0, {"section": "요약", "text": intro, "citations": [intro_cite]})
    # 경쟁률을 물었으면 카드 수치로 만든 비교 요약을 맨 앞에 둔다(LLM 없이도 직접 답).
    lead = next((s for s in answer_input.sources if s.id == answer_input.competition_lead), None)
    if lead is not None:
        sentences = [d for d in sentences if d["citations"] != [lead.id]]
        cites = answer_input.competition_lead_citations
        lead_lines = [
            {
                "section": "요약",
                "text": line,
                "citations": list(cites[i]) if i < len(cites) else [lead.id],
            }
            for i, line in enumerate(answer_input.competition_lead_lines)
        ]
        sentences = lead_lines + sentences
    front = _fallback_front(answer_input, first_notice)
    cites = answer_input.commute_lead_citations
    commute = [
        {
            "section": "요약",
            "text": line,
            "citations": list(cites[i]) if i < len(cites) else [answer_input.commute_lead],
        }
        for i, line in enumerate(answer_input.commute_lead_lines)
        if answer_input.commute_lead is not None
    ]
    # 첫 줄이 인용한 '물은 내용 대조' 근거는 '기타'에 원문 그대로 한 번 더 싣지 않는다.
    gap_id = gap_check_id(answer_input)
    if gap_id is not None and any(gap_id in d["citations"] for d in front):
        sentences = [d for d in sentences if d["citations"] != [gap_id]]
    lead_count = len(answer_input.competition_lead_lines) if lead is not None else 0
    if answer_input.commute_first:
        sentences = commute + front + sentences
        head = len(commute) + len(front)
    elif answer_input.commute_asked:
        sentences = front + sentences[:lead_count] + commute + sentences[lead_count:]
        head = len(front) + lead_count + len(commute)
    else:
        at = next((n for n, d in enumerate(sentences) if d["section"] == "통근"), None)
        if at is None:
            at = next(
                (n for n, d in enumerate(sentences) if d["section"] == "기타"), len(sentences)
            )
        for d in commute:
            d["section"] = "통근"
        sentences = front + sentences[:at] + commute + sentences[at:]
        head = len(front) + lead_count
    scope_id = scope_check_id(answer_input)
    if scope_id is not None and answer_input.asked_out_of_scope:
        # 범위 밖만 물었으면(scope_only, 근거는 있음) 맨 앞. 섞인 질문이면 범위 안 답(첫 줄들)
        # 바로 뒤에 '제공하지 않습니다' 줄, 첫 줄이 없으면 둘째 줄.
        at = 0 if answer_input.scope_only else min(max(head, 1), len(sentences))
        line = scope_lead_sentence(answer_input.asked_out_of_scope)
        sentences.insert(at, {"section": "요약", "text": line, "citations": [scope_id]})
    sentences = _with_period_line(answer_input, sentences)
    missing: list[str] = []
    not_indexed = False
    for c in answer_input.cards:
        if c.error_type == NOTICE_NOT_INDEXED and c.message:
            # 대조 결과는 위에서 요약 문장(공고 목록 대조 근거)으로 실었다 → 다음 할 일만 안내.
            not_indexed = True
        elif c.status is not CardStatus.OK and c.message:
            missing.append(f"{c.title}: {c.message}")
        missing.extend(c.to_confirm)
    if not_indexed:
        # 일반 안내('근거가 없어 카드 내용만…') 대신: 다른 공고로 대신 답하지 않는다 + 다음 할 일.
        missing = [NOT_INDEXED_POLICY, NOT_INDEXED_NEXT_STEP, *missing]
    elif first_notice is None or eligibility or listing:
        missing.insert(0, intro)
    draft = {"sentences": sentences, "missing_info": list(dict.fromkeys(missing))}
    return ComposedAnswer(
        source="fallback",
        reason=reason,
        problems=list(problems),
        text=render_draft(draft),
        sentences=[AnswerSentence(**s) for s in sentences],
        missing_info=draft["missing_info"],
        citations=list(answer_input.sources),
        data_as_of=answer_input.data_as_of,
    )


def _scope_only_answer(
    answer_input: AnswerInput, reason: str, problems: Sequence[str]
) -> ComposedAnswer:
    """범위 밖 주제만 물은 질문의 결정적 답 (LLM 없음).

    첫 줄: '<주제>은 청약 공고가 다루지 않는 정보라 이 서비스에서는 제공하지 않습니다.'('서비스
    범위' 근거 인용). 질문한 공고가 데이터에 없으면(공고 목록 대조) 그 사실 문장이 둘째 줄이다.
    공고 항목 안내·대체 사유·공고 좁히기 요청은 싣지 않는다(물은 것과 상관없다). 추가 정보는 다음
    할 일(SCOPE_NEXT_STEP) 한 줄. 외부 출처는 안내하지 않는다.
    """
    scope_id = scope_check_id(answer_input)
    assert scope_id is not None  # fallback_answer가 확인했다
    sentences: list[dict[str, Any]] = [
        {
            "section": "요약",
            "text": scope_lead_sentence(answer_input.asked_out_of_scope),
            "citations": [scope_id],
        }
    ]
    sentences.extend(
        {"section": "요약", "text": s.text, "citations": [s.id]}
        for s in answer_input.sources
        if s.kind == "data" and s.title == CATALOG_CHECK_TITLE
    )
    sentences = _with_period_line(answer_input, sentences)
    draft = {"sentences": sentences, "missing_info": [SCOPE_NEXT_STEP]}
    return ComposedAnswer(
        source="fallback",
        reason=reason,
        problems=list(problems),
        text=render_draft(draft),
        sentences=[AnswerSentence(**s) for s in sentences],
        missing_info=draft["missing_info"],
        citations=list(answer_input.sources),
        data_as_of=answer_input.data_as_of,
    )


def _with_period_line(
    answer_input: AnswerInput, sentences: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """질문 기간이 데이터 기간 밖이면 '데이터 기간 안내' 문장을 맨 앞에 둔다 (규칙 14)."""
    period_id = period_check_id(answer_input)
    if answer_input.period_gap is None or period_id is None:
        return sentences
    line = {"section": "요약", "text": answer_input.period_line, "citations": [period_id]}
    return [line, *sentences]


def _fallback_label(s: AnswerCitation) -> str:
    """대체 답변이 공고 근거 줄에 붙이는 표시: 적용 버전(정정이면 '정정' 포함) + 변경전 구역 또는
    정정으로 바뀐 값. 모두 근거 머리글에 있는 글이라 숫자 검증을 통과한다."""
    shown = s.applied_version_label or ""
    if needs_correction_label(s) and "정정" not in shown:
        shown = ", ".join(x for x in (shown, "정정공고") if x)
    if is_before_source(s) and s.section_label:
        shown = ", ".join(x for x in (shown, s.section_label) if x)
    elif s.correction_change:
        shown = ", ".join(x for x in (shown, s.correction_change) if x)
    return shown


def _lists_notices(answer_input: AnswerInput) -> bool:
    """공고 목록 질문이고 '공고 목록' 근거가 있는가 (대체 답변이 목록 줄로 시작한다)."""
    sid = answer_input.notice_list_source
    return sid is not None and sid in answer_input.source_ids


def schedule_clause(s: AnswerCitation) -> str | None:
    """일정 근거(주제 SCHEDULE_TOPIC)의 원문 칸만 옮긴 구절. 옮길 칸이 없으면 None.

    예: '주요 일정(1쪽 표, 원공고 문구, 현재 게시 버전 v1 기준): 특별공급 접수일 2026.12.07.(월);
    일반공급 1순위 접수일 2026.12.08.(화); 당첨자발표일 2026.12.17.(목)'. 칸끼리는 '; '로 잇는다
    (값 안의 쉼표 '2026.12.14.(월), 2026.12.15.(화)'와 구분). 적용 버전 표시(정정 반영본이면
    '정정')는 근거 머리글 그대로다.
    """
    cells = schedule_cells(_quote_body(s))
    if not cells:
        return None
    shown = ", ".join(x for x in (f"{s.page_label or ''} 표".strip(), _fallback_label(s)) if x)
    return f"주요 일정({shown}): {'; '.join(cells)}"


def _schedule_sources(answer_input: AnswerInput) -> dict[str, AnswerCitation]:
    """공고 ID → 그 공고의 (첫) 일정 근거 (주제 SCHEDULE_TOPIC의 공고 근거)."""
    found: dict[str, AnswerCitation] = {}
    for s in answer_input.sources:
        if s.kind == "notice" and s.topic == SCHEDULE_TOPIC and s.notice_id:
            found.setdefault(s.notice_id, s)
    return found


def listed_sentence(
    answer_input: AnswerInput, nid: str, schedules: Mapping[str, AnswerCitation] | None = None
) -> tuple[str, list[int]]:
    """목록 공고 하나의 결정적 문장과 인용: 목록 줄 + 그 공고의 원문 일정 칸(schedule_clause).
    일정 근거가 없거나 옮길 칸이 없으면 목록 줄만('공고 목록' 근거만 인용)."""
    sid = answer_input.notice_list_source
    assert sid is not None  # 목록 질문에서만 부른다
    line = dict(answer_input.notice_list_items)[nid]
    src = (schedules if schedules is not None else _schedule_sources(answer_input)).get(nid)
    clause = schedule_clause(src) if src is not None else None
    if src is None or clause is None:
        return line, [sid]
    return f"{line.removesuffix('.')}, {clause}.", [sid, src.id]


def _list_front(answer_input: AnswerInput) -> list[dict[str, Any]]:
    """공고 목록 질문의 대체 답변 첫머리: 목록 안내 문장들 → 공고마다 한 문장(목록 줄 + 그 공고의
    원문 일정 칸, '공고 목록' 근거와 일정 근거 인용). 일정 근거가 없거나 옮길 칸이 없는 공고는
    목록 줄만 쓴다(규칙 15와 같은 모양: 공고마다 한 문장)."""
    sid = answer_input.notice_list_source
    lines: list[dict[str, Any]] = [
        {"section": "요약", "text": t, "citations": [sid]} for t in answer_input.notice_list_lines
    ]
    schedules = _schedule_sources(answer_input)
    for nid, _ in answer_input.notice_list_items:
        text, citations = listed_sentence(answer_input, nid, schedules)
        lines.append({"section": "요약", "text": text, "citations": citations})
    return lines


NO_EVIDENCE_LEAD = (
    "질문하신 내용에 맞는 공고 근거를 이 서비스에 게시된 공고 데이터에서 찾지 못했습니다."
)


def _fallback_front(
    answer_input: AnswerInput, first_notice: AnswerCitation | None
) -> list[dict[str, Any]]:
    """대체 답변의 첫 줄 (fallback_answer 설명 1~4). 해당이 없으면 빈 목록."""
    sources = answer_input.sources
    as_of = answer_input.data_as_of_source
    catalog = any(s.kind == "data" and s.title == CATALOG_CHECK_TITLE for s in sources)
    gap_id = gap_check_id(answer_input)
    if gap_id is not None and not catalog:
        gaps = list(answer_input.asked_uncovered)
        if answer_input.asked_notice_competition == "missing":
            gaps.append(NOTICE_COMPETITION_GAP)
        return [
            {
                "section": "요약",
                "text": (
                    f"질문하신 {_topic_subject(', '.join(gaps))} 제공된 근거에서 찾지 못했습니다."
                ),
                "citations": [gap_id],
            }
        ]
    if _lists_notices(answer_input):
        # 지역 공고 목록을 물었다(규칙 15): 목록과 공고별 원문 일정이 첫머리다.
        return _list_front(answer_input)
    result = next((s.id for s in sources if s.title == EVIDENCE_RESULT_TITLE), as_of)
    if not catalog and not any(s.kind != "data" for s in sources) and result is not None:
        return [{"section": "요약", "text": NO_EVIDENCE_LEAD, "citations": [result]}]
    if answer_input.asked_form == ELIGIBILITY_FORM and first_notice is not None:
        qualification = [s.id for s in sources if s.kind == "notice" and s.topic == "신청 자격"]
        types = "·".join(answer_input.asked_supply_types) or "질문하신 공급 유형"
        return [
            {
                "section": "요약",
                "text": (
                    f"{types}의 신청 자격은 판정하지 않고, 아래 공고 항목에서 확인할 기준을 "
                    "안내합니다."
                ),
                "citations": qualification[:3] or [first_notice.id],
            }
        ]
    if answer_lead_applies(answer_input):
        # 공고를 정해 표의 한 행을 물었다(규칙 10-1): 그 행의 '적용여부' 값을 근거 행 그대로 옮긴
        # 문장이 첫 줄이다(대체 사유 안내는 그 뒤).
        row = _row_sentence(_term_sources(answer_input))
        if row is not None:
            return [row.model_dump()]
    return []


# ---------------------------------------------------------------------------
# 생성기 계약 (LLM 뒤의 Protocol)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DraftDelta:
    """구조화 출력 JSON 토막."""

    text: str


DraftStatus = Literal["completed", "refusal", "incomplete", "failed", "error"]


@dataclass(frozen=True)
class DraftDone:
    """생성 끝. text는 완성된 JSON 전체(없으면 받은 토막을 이어 쓴다)."""

    status: DraftStatus
    text: str | None = None
    reason: str | None = None  # 완료가 아니면 사유 코드 (예: "incomplete:max_output_tokens")
    model: str | None = None


ComposerEvent = DraftDelta | DraftDone


class AnswerComposer(Protocol):
    """답변 생성기. 구조화 출력(AnswerDraft) JSON을 토막으로 흘려보내고 DraftDone으로 끝낸다.

    취소(CancelledError)는 그대로 올린다. 그 밖의 오류는 DraftDone(status="error")로 알려도
    되고 예외로 올려도 된다(compose_answer가 대체 답변으로 바꾼다).
    """

    def stream(self, answer_input: AnswerInput) -> AsyncIterator[ComposerEvent]: ...


async def compose_answer(
    composer: AnswerComposer,
    answer_input: AnswerInput,
    *,
    timeout_s: float,
    on_delta: Callable[[str], Awaitable[None] | None] | None = None,
    guard: JudgmentGuard | None = None,
    on_guard: Callable[[GuardReport], None] | None = None,
) -> ComposedAnswer:
    """생성 → 화면용 토막 전달 → 파싱 → 검증. 실패는 모두 대체 답변으로 바꾼다(예외 없음).

    timeout_s는 생성 전체(첫 토막부터 끝까지)의 벽시계 한도다. 취소는 그대로 올린다.
    guard: 판정 검사 설정. 정규식 규칙 (7) 스위치를 주고, 분류기가 있으면 정규식을 포함한
    검증을 모두 통과한 최종 초안에 한 번 LLM 검사를 한다(자기 timeout, GUARD_TIMEOUT_S).
    on_guard: LLM 검사를 한 경우 그 결과(GuardReport, 원문 없음)를 받는다.
    가드 설정이 틀렸고 fail closed면(guard.blocks_answers) 생성기를 부르지 않고 대체 답변을 낸다
    (그래프는 그 전에 답변 단계를 건너뛴다. 여기는 다른 호출자를 위한 이중 안전장치).
    answer_input.prompt_excluded가 있으면 생성기와 검증은 그 근거를 뺀 입력(for_prompt)을 보고,
    대체 답변과 최종 답변의 인용 목록(citations)은 전체 근거를 쓴다.
    """
    if not answer_input.has_evidence:
        if answer_input.scope_only:
            # 범위 밖 주제만 물었고 답할 근거가 없다: 답은 '제공하지 않는다'로 정해져 있다.
            return fallback_answer(answer_input, SCOPE_ONLY_REASON)
        return fallback_answer(answer_input, "no_sources")
    if guard is not None and guard.blocks_answers:
        return fallback_answer(answer_input, "guard_unavailable", [GUARD_UNAVAILABLE_PROBLEM])
    prompt_input = answer_input.for_prompt()
    renderer = PartialDraftRenderer()
    done: DraftDone | None = None
    try:
        async with asyncio.timeout(timeout_s):
            async with aclosing(composer.stream(prompt_input)) as events:
                async for event in events:
                    if isinstance(event, DraftDone):
                        done = event
                        break
                    visible = renderer.feed(event.text)
                    if visible and on_delta is not None:
                        result = on_delta(visible)
                        if result is not None:
                            await result
    except TimeoutError:
        return fallback_answer(answer_input, "timeout")
    except Exception as exc:  # 생성기 오류는 유형만 남긴다
        return fallback_answer(answer_input, f"error:{type(exc).__name__}")

    if done is None:
        return fallback_answer(answer_input, "no_output")
    if done.status != "completed":
        return fallback_answer(answer_input, done.reason or done.status)
    raw = done.text if done.text is not None else renderer.scanner.raw
    try:
        draft = AnswerDraft.model_validate_json(raw)
    except ValidationError:
        return fallback_answer(answer_input, "parse_error")
    addressed_default = guard.regex_addressed_default if guard is not None else True
    problems = validate_draft(draft, prompt_input, addressed_default=addressed_default)
    if problems and set(problems) <= REPAIRABLE:
        # 통근 결과가 첫머리에 없으면 그 문장을 앞으로 옮기고(없으면 근거 글을 넣고), 정정 표시만
        # 빠졌으면 근거 머리글의 표기를 옮긴 문장을 덧붙인 뒤 다시 검증한다.
        # 순서: 기간 밖 문장(맨 앞) → 목록 공고 문장의 일정 근거 → 공고 목록 → 목록 고정 안내
        # → 물은 행의 답(그다음) → 통근 → 범위 밖 → 정정 표시.
        repaired = repair_period_lead(draft, prompt_input)
        repaired = repair_list_schedule(repaired, prompt_input)
        repaired = repair_list_lead(repaired, prompt_input)
        repaired = repair_list_status_note(repaired, prompt_input)
        repaired = repair_answer_lead(repaired, prompt_input)
        repaired = repair_commute_lead(repaired, prompt_input)
        repaired = repair_scope_lead(repaired, prompt_input)
        repaired = repair_correction_labels(repaired, prompt_input)
        again = validate_draft(repaired, prompt_input, addressed_default=addressed_default)
        if not again:
            draft, problems = repaired, again
    # 정규식이 아무것도 못 찾은 초안만 LLM이 본다. 다른 문제가 있으면 어차피 대체 답변이다.
    if not problems and guard is not None and guard.enabled:
        report = await guard.check(guard_texts(draft))
        if on_guard is not None:
            on_guard(report)
        if report.problem:
            problems.append(report.problem)
    if problems:
        return fallback_answer(answer_input, "validation_failed", problems)
    dumped = draft.model_dump()
    return ComposedAnswer(
        source="llm",
        text=render_draft(dumped),
        sentences=[AnswerSentence(**s) for s in dumped["sentences"]],
        missing_info=list(draft.missing_info),
        citations=list(answer_input.sources),
        data_as_of=answer_input.data_as_of,
        model=done.model,
    )


# ---------------------------------------------------------------------------
# OpenAI 구현 (Responses API 스트리밍 + 구조화 출력)
# ---------------------------------------------------------------------------


class OpenAIAnswerComposer:
    """AsyncOpenAI `responses.create(stream=True)`로 구조화 출력 답변을 생성한다.

    SDK 확인(openai 3.63, resources/responses/responses.py·types/responses/*_event.py):
    이벤트는 `.type`으로 구분한다.
      response.output_item.added      item.type == "message"면 item.phase를 본다
                                      (commentary 단계 메시지의 글은 답변이 아니다)
      response.output_text.delta      event.item_id, event.delta → DraftDelta
      response.refusal.delta          거절
      response.completed / response.incomplete / response.failed  event.response (usage 포함)
      error                           event.code
    SDK 파싱(responses.stream의 text_format)은 쓰지 않는다: 파싱 예외가 나면 usage를 잃는다.
    파싱·검증은 compose_answer가 한다.

    - 요청: developer 메시지(고정 지시문 + 명시적 캐시 지점) → user 메시지(카드 JSON).
      store=False, reasoning.effort, max_output_tokens, SDK 단계별 timeout.
    - 취소되면 스트림을 닫고(연결 종료 → 생성 중단) 사용량을 error_type="cancelled"로 기록한다.
      토큰 수는 받지 못했으므로 0이다(비용은 하한값).
    """

    provider = "openai"

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        reasoning_effort: str | None = "low",
        max_output_tokens: int = DEFAULT_ANSWER_MAX_OUTPUT_TOKENS,
        timeout_s: float = 20.0,
        explicit_cache: bool | None = None,
        meter: UsageMeter | None = None,
        clock: Callable[[], float] = time.perf_counter,
    ) -> None:
        if max_output_tokens <= 0 or timeout_s <= 0:
            raise ValueError("max_output_tokens·timeout_s는 양수")
        self._client = client
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.max_output_tokens = max_output_tokens
        self.timeout_s = timeout_s
        self.explicit_cache = (
            supports_explicit_cache(model) if explicit_cache is None else explicit_cache
        )
        self._meter = meter
        self._clock = clock
        self._text_format = answer_text_format()

    def request(self, answer_input: AnswerInput) -> dict[str, Any]:
        developer: dict[str, Any] = {"type": "input_text", "text": ANSWER_INSTRUCTIONS}
        request: dict[str, Any] = {
            "model": self.model,
            "input": [
                {"role": "developer", "content": [developer]},
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": answer_input.prompt_payload()}],
                },
            ],
            "text": {"format": self._text_format},
            "max_output_tokens": self.max_output_tokens,
            "store": False,
            "stream": True,
            "timeout": self.timeout_s,
        }
        if self.explicit_cache:
            # 고정 지시문 끝에서만 캐시를 쓴다. 가변 카드 JSON은 캐시 쓰기 대상이 아니다.
            developer["prompt_cache_breakpoint"] = {"mode": "explicit"}
            request["prompt_cache_options"] = {"mode": "explicit"}
        if self.reasoning_effort:
            request["reasoning"] = {"effort": self.reasoning_effort}
        return request

    async def stream(self, answer_input: AnswerInput) -> AsyncIterator[ComposerEvent]:
        from housing_rag.llm.openai_errors import classify

        started = self._clock()
        final: Any = None
        refused = False
        error_code: str | None = None
        skip_items: set[str] = set()
        recorded = False
        try:
            stream = await self._client.responses.create(**self.request(answer_input))
            try:
                async for event in stream:
                    etype = getattr(event, "type", None)
                    if etype == "response.output_item.added":
                        item = getattr(event, "item", None)
                        if getattr(item, "type", None) == "message" and getattr(
                            item, "phase", None
                        ) not in (None, "final_answer"):
                            skip_items.add(getattr(item, "id", ""))
                    elif etype == "response.output_text.delta":
                        if getattr(event, "item_id", None) not in skip_items and event.delta:
                            yield DraftDelta(event.delta)
                    elif etype == "response.refusal.delta":
                        refused = True
                    elif etype in ("response.completed", "response.incomplete", "response.failed"):
                        final = event.response
                    elif etype == "error":
                        error_code = getattr(event, "code", None) or "stream_error"
            finally:
                await stream.close()
        except Exception as exc:
            recorded = True
            self._record(started, None, error_type=type(exc).__name__)
            yield DraftDone("error", reason=classify(exc) or f"error:{type(exc).__name__}")
            return
        finally:
            # 취소(타임아웃·연결 끊김)나 소비자가 중간에 닫은 경우: 스트림은 위에서 닫혔다.
            # 토큰 수는 받지 못했으므로 0으로 남는다(비용은 하한값).
            if not recorded and final is None and error_code is None:
                recorded = True
                self._record(started, None, error_type="cancelled")

        status = getattr(final, "status", None)
        if not recorded:
            self._record(
                started, final, error_type=None if status == "completed" else (status or "no_final")
            )
        text, refused_final = _final_text(final) if final is not None else (None, False)
        model = getattr(final, "model", None)
        if refused or refused_final:
            yield DraftDone("refusal", reason="refusal", model=model)
        elif error_code is not None and final is None:
            yield DraftDone("error", reason=f"error:{error_code}", model=model)
        elif status == "incomplete":
            detail = getattr(getattr(final, "incomplete_details", None), "reason", None)
            yield DraftDone("incomplete", reason=f"incomplete:{detail or 'unknown'}", model=model)
        elif status != "completed":
            yield DraftDone("failed", reason=f"failed:{status or 'no_final'}", model=model)
        else:
            yield DraftDone("completed", text=text, model=model)

    def _record(self, started: float, response: Any, *, error_type: str | None) -> None:
        if self._meter is None:
            return
        from housing_rag.llm.usage import response_usage_tokens

        self._meter.record(
            provider=self.provider,
            model=self.model,
            operation="answer",
            latency_ms=(self._clock() - started) * 1000,
            ok=error_type is None,
            error_type=error_type,
            response_model=getattr(response, "model", None),
            **response_usage_tokens(getattr(response, "usage", None)),
        )


def build_answer_composer(
    settings: LLMSettings | None,
    *,
    env: Mapping[str, str] | None = None,
    meter: UsageMeter | None = None,
    client: Any = None,
) -> OpenAIAnswerComposer | None:
    """설정으로 답변 생성기를 만든다. OpenAI 키가 없거나 ANSWER_PROVIDER=off면 None(답변 없음).

    환경 변수 (env를 주면 거기서 읽는다)
      ANSWER_PROVIDER                 openai | off (기본: OPENAI_API_KEY가 있으면 openai)
      OPENAI_ANSWER_REASONING_EFFORT  기본 low (빈 값이면 보내지 않음)
      ANSWER_MAX_OUTPUT_TOKENS        기본 1000 (추론 토큰 포함). 지연 레버가 아니라 폭주한 생성의
                                      비용·꼬리를 끊는 상한이다. 닿으면 incomplete → 대체 답변.
      ANSWER_TIMEOUT_S                SDK 단계별 timeout (기본 20초). 전체 한도는 그래프의
                                      AgentSettings.answer_timeout_s가 지킨다.
      ANSWER_PROMPT_CACHE             explicit | implicit (기본: 모델이 gpt-5.6 이후면 explicit)
    모델은 LLMSettings.openai_answer_model(OPENAI_ANSWER_MODEL).
    """
    env = env or {}
    provider = (env.get("ANSWER_PROVIDER") or "").strip().lower()
    if settings is None or provider == "off":
        return None
    if provider not in ("", "openai"):
        raise ValueError(f"ANSWER_PROVIDER={provider!r}: openai, off 중 하나여야 한다")
    if client is None:
        if settings.openai_api_key is None:
            return None
        import openai

        # SDK 자체 재시도는 끈다: 스트리밍 도중 재시도는 이미 보낸 토막과 섞인다.
        client = openai.AsyncOpenAI(
            api_key=settings.openai_api_key.get_secret_value(), max_retries=0
        )
    if meter is None:
        from housing_rag.llm.settings import build_usage_meter

        meter = build_usage_meter(settings)
    effort_raw = env.get("OPENAI_ANSWER_REASONING_EFFORT")
    effort = "low" if effort_raw is None else (effort_raw.strip() or None)
    cache = (env.get("ANSWER_PROMPT_CACHE") or "").strip().lower()
    return OpenAIAnswerComposer(
        client,
        model=settings.openai_answer_model,
        reasoning_effort=effort,
        max_output_tokens=int(
            (env.get("ANSWER_MAX_OUTPUT_TOKENS") or "").strip() or DEFAULT_ANSWER_MAX_OUTPUT_TOKENS
        ),
        timeout_s=float((env.get("ANSWER_TIMEOUT_S") or "").strip() or 20.0),
        explicit_cache=None if not cache else cache == "explicit",
        meter=meter,
    )


class AnswerBulkhead:
    """답변 생성 동시 호출 상한. 가득 차면 기다리지 않고 바로 거절한다(카드 격벽과 같다)."""

    def __init__(self, max_in_flight: int) -> None:
        self.max_in_flight = max_in_flight
        self._in_flight = 0
        self._lock = threading.Lock()  # 앱 하나를 여러 이벤트 루프(테스트 포털 등)가 쓸 수 있다

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def try_acquire(self) -> bool:
        with self._lock:
            if self._in_flight >= self.max_in_flight:
                return False
            self._in_flight += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._in_flight -= 1
