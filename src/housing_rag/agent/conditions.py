"""질문에서 검색 조건(QueryConditions)을 뽑는다.

- RuleBasedExtractor: 결정적 규칙 기반. 테스트·LLM 장애 시 대체 경로.
  지역 비교도 의미 판단은 LLM이 하고, 규칙 경로는 질문 끝에 고정된 세 꼴만 받는다(놓침 허용,
  find_compare_regions).
- ClaudeExtractor: Anthropic SDK 구조화 출력. 거절·파싱 실패 시 규칙 기반으로 되돌아간다.
- OpenAIExtractor: OpenAI Responses API 구조화 출력. 같은 스키마·같은 표준화(to_conditions),
  같은 대체 규칙에 더해 벽시계 마감·대체 사유 기록.
- LLM 추출기는 extract_with_outcome(호출별 출처)과 extract_or_raise(대체면 ExtractorFellBack
  하위 예외)를 함께 제공한다. 그래프 연결은 reporting_extract 참고.

공급자 선택은 housing_rag.llm.settings.build_extractor가 환경 변수로 정한다.

어느 쪽이든 자격 판정은 하지 않는다. 질문에 드러난 조건만 옮긴다.
"""

from __future__ import annotations

import calendar
import itertools
import logging
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass, replace
from datetime import date
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal, Protocol

from pydantic import BaseModel, Field, ValidationError

from housing_rag.analytics.competition import WHOLE_HISTORY, compare_region_pairs, lookback_start
from housing_rag.domain import QueryConditions
from housing_rag.llm.openai_responses import final_text
from housing_rag.regions import CITIES, PROVINCES, competition_region

if TYPE_CHECKING:
    from housing_rag.llm.usage import UsageMeter

_log = logging.getLogger(__name__)

# ClaudeExtractor 기본 모델. 실제 값은 설정(ANTHROPIC_EXTRACT_MODEL)으로 바꾼다.
CLAUDE_MODEL = "claude-opus-5-5"


class ConditionExtractor(Protocol):
    def extract(self, question: str) -> QueryConditions: ...


# ---------------------------------------------------------------------------
# 규칙 기반
# ---------------------------------------------------------------------------

# (표준 지역명, 질문에 나올 수 있는 표기). 표는 housing_rag.regions가 소유한다.
# - 시도 17곳은 긴 이름·옛 이름·짧은 이름을 모두 받아 짧은 시도 키로 맞춘다
#   ('충청북도' → '충북', '강원도'·'강원특별자치도' → '강원', '전라북도' → '전북').
# - 시(청주·수원 등)는 시 이름 그대로 둔다. 통근 도구가 시 단위로 단지를 거르기 때문이다.
#   경쟁률 도구만 regions.competition_region으로 시도 키로 바꾼다.
# - 같은 위치에서 겹치면 표에서 앞선 항목이 이긴다. 시를 시도보다 먼저 둬서 "경기도 광주시"가
#   '경기'가 아니라 '경기 광주'로 잡히게 한다. "광주"(광역시)와 "경기 광주"는 다른 곳이다.
REGION_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    *((city, forms) for city, forms, _ in CITIES),
    *PROVINCES,
)

# 키워드 → 원문 기준 공급 유형명. 경쟁률 적재 데이터(sources.competition_api)에 있는 유형을
# 모두 받는다: 특별공급 8개 유형 + 일반공급(1순위·2순위는 아래 _GENERAL_RANK).
# 띄어 쓴 표기('생애 최초', '기관 추천')와 줄임말('신혼 특공')도 받는다. 키워드는 부분 문자열로
# 찾으므로 다른 낱말 속에 흔히 들어가는 줄임말('생초' 등)은 '특공'이 붙은 꼴만 넣는다.
SUPPLY_TYPE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("신혼부부", "신혼부부 특별공급"),
    ("신혼 특공", "신혼부부 특별공급"),
    ("신혼특공", "신혼부부 특별공급"),
    ("신혼 특별공급", "신혼부부 특별공급"),
    ("생애최초", "생애최초 특별공급"),
    ("생애 최초", "생애최초 특별공급"),
    ("생초 특공", "생애최초 특별공급"),
    ("생초특공", "생애최초 특별공급"),
    ("다자녀", "다자녀가구 특별공급"),
    ("노부모", "노부모부양 특별공급"),
    ("기관추천", "기관추천 특별공급"),
    ("기관 추천", "기관추천 특별공급"),
    ("이전기관", "이전기관 특별공급"),
    ("이전 기관", "이전기관 특별공급"),
    ("신생아", "신생아 특별공급"),
    ("청년", "청년 특별공급"),
    ("일반공급", "일반공급"),
    ("일반 공급", "일반공급"),
)
GENERAL_UMBRELLA = "일반공급"
GENERAL_SECOND_RANK = "일반공급 2순위"
# 일반공급 순위: '일반공급 2순위', '일반 2순위', '2순위'. 앞에 '일반(공급)'이 없는 'N순위'는
# 특별공급 이야기가 없을 때만 일반공급 순위로 본다(신혼부부 특별공급에도 1·2순위가 있다).
# 1순위는 상위 구분 '일반공급'으로 옮긴다(경쟁률 범위는 일반공급 1순위, 근거 검색은 일반공급
# 전체 조항). 2순위는 그 유형을 직접 가리킨다.
_GENERAL_RANK = re.compile(r"(일반\s*(?:공급)?\s*)?(?<!\d)([12])\s*순위")
_SPECIAL_SUPPLY_WORD = re.compile(r"특별\s*공급|특공")


def find_supply_types(text: str) -> tuple[str, ...]:
    """질문(또는 LLM이 낸 공급 유형 값)에 나온 공급 유형 (나온 순서, 중복 제거).

    - 특별공급 유형과 '일반공급'은 키워드(SUPPLY_TYPE_KEYWORDS).
    - '1순위'는 '일반공급', '2순위'는 '일반공급 2순위' (_GENERAL_RANK 설명).
      2순위만 물었으면(1순위 언급 없음) 상위 구분 '일반공급'은 뺀다: 경쟁률 범위가 1순위로
      넓어지지 않게.
    """
    found = [(text.find(k), name) for k, name in SUPPLY_TYPE_KEYWORDS if k in text]
    special = _SPECIAL_SUPPLY_WORD.search(text) is not None or any(
        name != GENERAL_UMBRELLA for _, name in found
    )
    ranks: set[str] = set()
    for m in _GENERAL_RANK.finditer(text):
        if m.group(1) is None and special:
            continue
        rank = m.group(2)
        ranks.add(rank)
        found.append((m.start(), GENERAL_UMBRELLA if rank == "1" else GENERAL_SECOND_RANK))
    if "2" in ranks and "1" not in ranks:
        found = [(pos, name) for pos, name in found if name != GENERAL_UMBRELLA]
    return _ordered_unique(found)


# (정규식, 표준 표기). "배우자가 육아휴직" → "배우자 육아휴직"처럼 주체를 살린다.
HOUSEHOLD_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"배우자\S{0,2}\s*육아\s*휴직", "배우자 육아휴직"),
    (r"육아\s*휴직", "육아휴직"),
    (r"배우자\S{0,2}\s*출산\s*휴가", "배우자 출산휴가"),
    (r"출산\s*휴가", "출산휴가"),
    (r"맞벌이", "맞벌이"),
    (r"외벌이", "외벌이"),
    (r"임신", "임신 중"),
    (r"한부모", "한부모 가구"),
    (r"자영업", "자영업 소득"),
    (r"프리랜서", "프리랜서 소득"),
)

COMPETITION_KEYWORDS = (
    "경쟁률",
    "경쟁율",
    "당첨 가능",
    "접수 건수",
    "접수건수",
    "청약 결과",
    "접수 결과",
    "청약 성적",
    "신청자 수",
    "신청자수",
    "지원자 수",
    "청약자 수",
    "치열",
)
# 경쟁률 의도를 드러내는 표현 (LLM 추출기가 시간 초과로 빠졌을 때도 경쟁률 카드가 나오도록).
# - '경쟁'('경쟁이 세', '경쟁 붙어')은 받되 '경쟁력'(가격 경쟁력 등)은 뺀다.
# - '몇 대 1', '몇대몇', '3대 1', '2.5:1'. '1대1 상담'·'1:1 문의'는 경쟁률이 아니다.
# - '몇 명이나 신청', '얼마나 몰렸', '사람 많이 몰려'
_COMPETITION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"경쟁(?!력)"),
    re.compile(r"몇\s*(?:대|:)\s*(?:1|일|몇)"),
    re.compile(
        r"(?<![\d.])\d+(?:\.\d+)?\s*(?:대|:)\s*1(?![\d.])"
        r"(?!\s*(?:상담|문의|코칭|과외|면담|매칭|관리|케어|맞춤|대화|채팅|수업|레슨))"
    ),
    re.compile(r"몇\s*(?:명|건|세대)\S{0,3}\s*(?:이나\s*)?(?:신청|지원|접수|넣|몰|청약)"),
    re.compile(r"얼마나\s*(?:몰|많이\s*(?:신청|지원|넣|접수|몰))"),
    # '몰렸다'는 청약·접수·신청한 사람이 몰렸다는 말일 때만 ('역세권에 몰려 있는 단지',
    # '청약홈 접속이 몰리는 시간'은 아니다).
    re.compile(
        r"(?:청약자|신청자|지원자|접수자|사람|청약|접수|신청)\S{0,2}\s*"
        r"(?:많이\s*)?(?:몰렸|몰려|몰리)"
    ),
    # '신혼부부 특공 미달 났어?'. '소득 기준 미달'은 경쟁률 이야기가 아니다.
    re.compile(r"(?:청약|접수|공급|특공|순위)\S{0,4}\s*미달"),
)
# 'A랑 B 비교', '어디가 더 높아'. 공급 유형이나 지역이 둘 이상일 때만 경쟁률 비교로 본다.
# 자격·요건·서류 같은 말이 함께 있으면 조건 비교라서 경쟁률 의도로 보지 않는다.
# '차이(점)'·'대비'는 자격·물량 차이를 묻는 말이 흔해 넣지 않는다(경쟁률 낱말이 함께 있으면
# 위 키워드로 잡힌다). '뭐가 더 나아/유리해', '어디가 더 살기 좋아'도 경쟁률 질문이 아니다.
# '더 세(다)'는 '더 세종…', '더 세대…'와 구별한다.
_COMPARE_WORDS = re.compile(r"비교|견줘|더\s*(?:높|낮|세(?![종대])|치열|빡|많이\s*몰|몰)")
_NOT_COMPETITION_COMPARE = re.compile(
    r"자격|요건|조건|기준|소득|자산|서류|배점|가점|청약\s*통장|통장|신청\s*방법|일정|혜택|대출|"
    r"금리|분양가|가격|면적|평형|물량|공급량|세대\s*수"
)
SIMILAR_REGION_KEYWORDS = ("비슷한 지역", "유사 지역", "유사한 지역", "다른 지역", "인근 지역")
# 통근 의도: "통근·출퇴근"은 그 자체로 경로 요청이다. "직장·회사·출근"은 소득 질문
# ("직장 소득", "회사 연봉")에도 흔히 나오므로 경로 단어와 함께 나올 때만 통근 요청으로 본다.
COMMUTE_INTENT_KEYWORDS = ("통근", "출퇴근")
COMMUTE_PLACE_KEYWORDS = ("출근", "직장", "회사", "근무지")
ROUTE_KEYWORDS = ("경로", "노선", "버스", "교통편", "가는 길")
CHILDCARE_KEYWORDS = ("어린이집", "유치원", "돌봄", "보육", "아이 맡길")

# "직장은 정부세종청사 근처야", "회사가 대전역 인근", "근무지는 오송역 쪽"
# "직장은 X야/입니다"는 직업·회사 규모 설명("공무원이야", "중소기업입니다")일 때가 많다.
# 서술격 조사로 끝나는 경우는 X가 장소 접미사로 끝날 때만 통근지로 본다.
_PLACE_SUFFIX = (
    r"(?:청사|역|시청|군청|구청|도청|청|센터|터미널|병원|대학교|학교|캠퍼스|"
    r"산단|산업단지|단지|타워|빌딩|공단|본사|사옥|공항|항|기지)"
)

_DESTINATION_PATTERNS = (
    re.compile(
        r"(?:직장|회사|근무지|출근지|일터)\s*(?:은|는|이|가)?\s+"
        r"(?P<dest>[0-9A-Za-z가-힣·]+(?:\s[0-9A-Za-z가-힣·]+)?)\s*"
        r"(?:근처|인근|부근|주변|쪽|에\s*있)"
    ),
    re.compile(
        r"(?:직장|회사|근무지|출근지|일터)\s*(?:은|는|이|가)?\s+"
        r"(?P<dest>[0-9A-Za-z가-힣·]*" + _PLACE_SUFFIX + r")\s*"
        r"(?:이에요|예요|이야|야|입니다|이고|고)"
    ),
    # "정부세종청사 근처에서 일해", "대전역 인근에서 근무"
    re.compile(r"(?P<dest>[0-9A-Za-z가-힣·]+)\s*(?:근처|인근|부근|주변)에서\s*(?:일|근무|출근)"),
    re.compile(r"(?P<dest>[0-9A-Za-z가-힣·]+?)(?:으로|로|까지)\s*(?:출퇴근|통근|출근)"),
)


def _find_destination(text: str) -> tuple[str | None, tuple[int, int] | None]:
    for pattern in _DESTINATION_PATTERNS:
        m = pattern.search(text)
        if m:
            return m.group("dest").strip(), m.span("dest")
    return None, None


# 짧은 시도 별칭 뒤에 이 패턴이 오면 지역이 아니라 다른 낱말이다.
# - "전남편" = 전 남편
# - "경기 침체", "경기가 안 좋아" = 경제 상황 (지역 '경기'가 아님)
# - "충남대"·"전남대"·"경북대" = 대학 이름. 각각 대전·광주·대구에 있어 시도 키로 바꾸면
#   다른 지역이 된다 ("충남대비"·"충남대상"처럼 '대비'·'대상'은 지역으로 둔다).
_ECONOMY_WORDS = (
    "침체|불황|부양|회복|둔화|악화|전망|변동|흐름|상황|하락|상승|과열|위축|호황|지표|부진|"
    "가\\s*(?:안\\s*좋|나쁘|좋|어렵|살아|풀리|죽|얼어)"
)
_ALIAS_NOT_FOLLOWED_BY: dict[str, re.Pattern[str]] = {
    "전남": re.compile(r"편|대(?!비|상)"),
    "경기": re.compile(rf"\s*(?:{_ECONOMY_WORDS})"),
    "충남": re.compile(r"대(?!비|상)"),
    "경북": re.compile(r"대(?!비|상)"),
}


def _alias_positions(text: str, alias: str) -> list[int]:
    """별칭이 단어 앞머리에 나오는 위치만 돌려준다.

    한글 바로 뒤에 붙은 경우("정부세종청사"의 "세종")는 더 긴 고유명사의 일부로 보고 뺀다.
    뒤쪽은 조사("세종에서")가 붙으므로 대개 검사하지 않는다. 다만 _ALIAS_NOT_FOLLOWED_BY의
    낱말("전남편", "경기 침체", "충남대")은 뺀다.
    """
    banned = _ALIAS_NOT_FOLLOWED_BY.get(alias)
    return [
        m.start()
        for m in re.finditer(re.escape(alias), text)
        if (m.start() == 0 or not ("가" <= text[m.start() - 1] <= "힣"))
        and (banned is None or banned.match(text, m.end()) is None)
    ]


def without_destination(text: str, destination: str | None = None) -> str:
    """지역 탐색용 글: 통근 목적지 구간을 지운다 ("정부세종청사"의 "세종" 오인 방지,
    "대전으로 통근"의 대전을 관심·비교 지역으로 넣지 않기).

    규칙(_find_destination)이 구간을 못 찾으면 destination(LLM이 뽑은 통근지) 표기 중 통근
    낱말에 붙은 것만 지운다('대전으로 통근', '직장은 대전'). 같은 표기가 비교 지역으로도 나오면
    ('세종이랑 대전 경쟁률 비교해줘. 직장은 세종') 그 출현은 남긴다.
    """
    _, span = _find_destination(text)
    if span is not None:
        return text[: span[0]] + " " + text[span[1] :]
    if destination and destination.strip():
        dest = re.escape(destination.strip())
        pattern = re.compile(
            rf"(?P<pre>(?:직장|회사|근무지|출근지|일터|사무실)\s*(?:은|는|이|가)?\s*){dest}"
            rf"|{dest}(?=\s*(?:으로|로|까지|에서|에)?\s*(?:출퇴근|통근|출근|근무))"
        )
        return pattern.sub(lambda m: (m.group("pre") or "") + " ", text)
    return text


def _find_region(text: str) -> str | None:
    """가장 먼저 등장한 지역을 고른다. 같은 위치면 표에서 앞선(더 긴) 표기가 이긴다."""
    best: tuple[int, str] | None = None
    for canonical, aliases in REGION_ALIASES:
        for alias in aliases:
            positions = _alias_positions(text, alias)
            if positions and (best is None or positions[0] < best[0]):
                best = (positions[0], canonical)
    return best[1] if best else None


def _region_hits(text: str) -> list[tuple[int, int, str]]:
    """질문에 나온 지역 표기 (시작, 끝, 표준명), 나온 순서. 같은 위치면 표에서 앞선 표기만 센다.

    "경기도 광주시"는 '경기 광주' 하나다(같은 위치의 '경기'는 더 긴 표기에 묻힌다).
    """
    hits: list[tuple[int, int, str]] = []  # (시작, -길이, 표준명)
    for canonical, aliases in REGION_ALIASES:
        for alias in aliases:
            hits.extend((pos, -len(alias), canonical) for pos in _alias_positions(text, alias))
    hits.sort()
    found: list[tuple[int, int, str]] = []
    covered_until = -1
    for pos, neg_len, canonical in hits:
        if pos < covered_until:
            continue
        covered_until = pos - neg_len
        found.append((pos, covered_until, canonical))
    return found


def _find_regions(text: str) -> tuple[str, ...]:
    """질문에 나온 지역 전부 (나온 순서, 중복 제거). 같은 위치면 표에서 앞선 표기만 센다."""
    return _ordered_unique([(pos, canonical) for pos, _, canonical in _region_hits(text)])


# ---------------------------------------------------------------------------
# 비교 지역 규칙 (LLM 추출이 실패했을 때만 쓰는 대체 경로)
#
# 의미 판단(부정·완료·전제·거주 고민)은 LLM이 한다. 규칙 경로는 비교 표현이 질문 맨 끝에 오는
# 세 꼴만 받는다 — 놓침은 허용하고 오탐(단일 지역 질문이 지역 비교로 바뀜)은 막는다.
#   (a) 'A랑 B (공급 유형·경쟁률) 비교(해 줘)' / 'A vs B (공급 유형·경쟁률)'
#   (a') 'A랑 B (…) (중) 어디가 (더) 높아?'
#   (b) 'A(이) (경쟁률이) B보다 (더) 높아?'
# 질문 끝: 비교 표현 뒤에 공백·문장부호·이모티콘만 남는다. 질문 전체에 비교 부정·완료 표지나
# 기간 비교가 있으면 어느 꼴이든 비교가 아니다(겹겹 안전).
# ---------------------------------------------------------------------------

_SUPPLY_WORD = (
    r"(?:신혼부부|신혼|생애\s*최초|신생아|다자녀(?:\s*가구)?|노부모(?:\s*부양)?|기관\s*추천|청년"
    r"|특별\s*공급|특공|일반\s*공급|[12]\s*순위)"
)
_TOPIC = rf"(?:\s|{_SUPPLY_WORD}|경쟁률(?:이|은)?)*"  # 공급 유형·'경쟁률' 낱말만
_MORE = rf"(?:\s|{_SUPPLY_WORD}|경쟁률(?:이|은)?|더|훨씬)*"  # … 에 '더·훨씬'까지

# 질문 끝: 남은 글이 공백·문장부호·이모티콘뿐.
_END_CHARS = r"\s?.!~…？！。\u2600-\u27bf\U0001f300-\U0001faff"
_TRAILING_ONLY = re.compile(rf"[{_END_CHARS}]*")

# (a) 두 지역 표기 사이 글 전체가 잇는 말이어야 한다('세종이랑 대전', '서울, 부산', '세종 vs 대전').
_REGION_JOIN = re.compile(r"\s*(?:이랑|랑|하고|과|와|,|·|/)\s*|\s*(?:vs|VS)\.?\s*|\s+대\s+")
_VERSUS = re.compile(r"\s*(?:vs|VS)\.?\s*")
# (a) 묶음 뒤 '(…) 비교(해 줘)'. 'A vs B'면 '비교'가 없어도 된다.
_RUN_COMPARE = re.compile(
    rf"(?:\s|{_SUPPLY_WORD}|경쟁률(?:이|은|을)?)*"
    r"(비교(?:\s*좀)?(?:\s*해\s*(?:줘|주세요|줄래|봐|볼래)?|\s*부탁(?:해|드려요))?)?"
)
# (a') 묶음 뒤 '(…) (중) 어디가 (더)' — 그다음은 방향어 어절.
_RUN_WHICH = re.compile(
    rf"{_TOPIC}(?:중(?:에서|에)?\s*)?"
    rf"(?:어디가|어느\s*쪽이|어느\s*곳이|어디){_MORE}"
)
# (b) A와 B 사이(조사·공급 유형·'경쟁률')와 'B보다 (더)' — 그다음은 방향어 어절.
_THAN_LEAD = re.compile(rf"(?:이|가|는|은)?{_TOPIC}")
_THAN = re.compile(rf"보다{_MORE}")

# 방향어 어절. '?'가 붙거나 의문 어미로 끝나야 묻는 말이다. '높아.'·'높아!'처럼 문장부호로
# 맺은 '-아/-어/-지'는 평서문이라 '?'나 의문 전용 어미('-니·-냐·-나요·-습니까·-ㄹ까')만 믿는다.
_DIRECTION_WORD = re.compile(rf"(?:높|낮|치열|빡세|몰리|몰려|몰렸)[^{_END_CHARS}]*")
_RIEUL_FINAL = "".join(chr(0xAC00 + 28 * i + 8) for i in range(19 * 21))  # ㄹ 받침 글자(을·할…)
_ASK_ONLY_ENDING = re.compile(rf"(?:니|냐|나|나요|습니까|[{_RIEUL_FINAL}]까요?)$")
_ASK_OR_SAY_ENDING = re.compile(r"(?:아|어|아요|어요|지|죠|지요)$")
_STATEMENT_MARK = re.compile(r"[.!…。！]")

# 비교하지 말라는 말, 이미 끝난 비교. 질문 전체에서 본다.
_NOT_COMPARING = re.compile(
    r"말고|하지\s*말|필요\s*없|안\s*해도|해\s*봤|해\s*보니|해\s*보고|했는데|정했|정함"
)
# 기간 비교('작년이랑 비교하면', '예전보다', '전년 대비', '2024년과 비교')면 지역 비교가 아니다.
_PERIOD_COMPARE = re.compile(
    r"(?:재작년|작년|지난\s*해|예전|이전|지난\s*번|전년|(?:19|20)\d{2}\s*년도?)\s*"
    r"(?:이랑|랑|과|와|하고|보다|(?:동기\s*)?대비|에\s*비(?:해|하면|교))"
)


# 묶음 첫 지역 바로 앞의 직장·거주 표기('직장은 대전, 세종 …'): 그 지역은 사용자의 사정이지
# 비교 대상이 아니다.
_ROLE_BEFORE = re.compile(
    r"(?:직장|회사|근무지|출근지|일터|사무실|거주지|사는\s*곳|집|본가|고향|친정|시댁)"
    r"\s*(?:은|는|이|가|:)?\s*$"
)


def _joined_runs(text: str, hits: list[tuple[int, int, str]]) -> list[list[tuple[int, int, str]]]:
    """잇는 말(_REGION_JOIN)로 바로 이어진 지역 표기 묶음들 (2곳 이상, 첫 지역 앞에 직장·거주
    표기가 붙은 묶음은 뺀다)."""
    runs: list[list[tuple[int, int, str]]] = []
    for hit in hits:
        if runs and _REGION_JOIN.fullmatch(text, runs[-1][-1][1], hit[0]):
            runs[-1].append(hit)
        else:
            runs.append([hit])
    return [run for run in runs if len(run) >= 2 and not _ROLE_BEFORE.search(text, 0, run[0][0])]


def _ends_question(text: str, pos: int) -> bool:
    """pos부터 질문 끝까지 공백·문장부호·이모티콘뿐인가."""
    return _TRAILING_ONLY.fullmatch(text, pos) is not None


def _asks_direction_at_end(text: str, pos: int) -> bool:
    """pos의 방향어 어절('높아?', '높습니까', '치열해?')이 묻는 말로 질문을 맺는가."""
    word = _DIRECTION_WORD.match(text, pos)
    if word is None or not _ends_question(text, word.end()):
        return False
    rest = text[word.end() :]
    if "?" in rest or "？" in rest or _ASK_ONLY_ENDING.search(word.group()):
        return True
    return bool(_ASK_OR_SAY_ENDING.search(word.group())) and not _STATEMENT_MARK.search(rest)


def _asks_run_comparison(text: str, run: list[tuple[int, int, str]]) -> bool:
    """묶음 뒤가 (a) '… 비교(해 줘)'·'A vs B …'나 (a') '… 어디가 더 높아?'로 질문을 맺는가."""
    after = run[-1][1]
    tail = _RUN_COMPARE.match(text, after)  # 모두 생략 가능해 항상 맞는다
    versus = any(_VERSUS.fullmatch(text, a[1], b[0]) for a, b in itertools.pairwise(run))
    if tail and (tail.group(1) or versus) and _ends_question(text, tail.end()):
        return True
    which = _RUN_WHICH.match(text, after)
    return which is not None and _asks_direction_at_end(text, which.end())


def _than_pair(text: str, hits: list[tuple[int, int, str]]) -> tuple[str, str] | None:
    """(b) 'A(이) (경쟁률이) B보다 (더) <방향어>?'로 끝나는 질문의 (A, B). 없으면 None."""
    for (_, a_end, a_name), (b_start, b_end, b_name) in itertools.pairwise(hits):
        if not _THAN_LEAD.fullmatch(text, a_end, b_start):
            continue
        than = _THAN.match(text, b_end)
        if than and _asks_direction_at_end(text, than.end()):
            return a_name, b_name
    return None


def find_compare_regions(text: str) -> tuple[str, ...]:
    """질문이 이름으로 나란히 비교하는 지역들 (표준 지역명, 나온 순서). 없으면 빈 튜플.

    LLM 추출이 실패했을 때의 대체 규칙이라 질문 끝에 고정된 세 꼴(위 (a)·(a')·(b))만 본다.
    그 밖의 꼴('세종보다 대전이 더 높아?', '세종이 대전보다 더 치열해? 신혼부부 특공')은 놓친다.
    경쟁률 지역 키(시도)로 겹치면 처음 것만 남기고('청주랑 충북' → '청주'), 2곳보다 적으면 빈
    튜플이다. 경쟁률 의도·'비슷한 지역' 여부는 부르는 쪽이 본다(compare_regions_for). 통근 목적지
    구간은 부르는 쪽이 지우고 넘긴다(without_destination).
    """
    if _NOT_COMPARING.search(text) or _PERIOD_COMPARE.search(text):
        return ()
    hits = _region_hits(text)
    run = next((r for r in _joined_runs(text, hits) if _asks_run_comparison(text, r)), None)
    if run is not None:
        names = [canonical for _, _, canonical in run]
    elif (than := _than_pair(text, hits)) is not None:
        names = list(than)
    else:
        return ()
    pairs = compare_region_pairs(names)
    return tuple(name for name, _ in pairs) if len(pairs) >= 2 else ()


def compare_regions_for(
    candidates: tuple[str, ...] | list[str],
    *,
    wants_competition: bool,
    wants_similar_regions: bool,
) -> tuple[str, ...]:
    """비교 지역 후보 → QueryConditions.compare_regions. 경쟁률 비교이고 '비슷한 지역' 비교가
    아닐 때만, 표준 지역명으로 맞추고 경쟁률 지역 키(시도)로 겹치면 처음 것만, 2곳 이상일 때만."""
    if not wants_competition or wants_similar_regions:
        return ()
    names = [r for r in (canonical_region(c) for c in candidates) if r]
    pairs = compare_region_pairs(names)
    return tuple(name for name, _ in pairs) if len(pairs) >= 2 else ()


def wants_competition_text(
    text: str, *, supply_types: tuple[str, ...] = (), regions: tuple[str, ...] = ()
) -> bool:
    """질문이 경쟁률(접수 실적)을 묻는가. 규칙 기반 추출기의 경쟁률 의도 판단.

    - 경쟁률 낱말(COMPETITION_KEYWORDS)이나 표현(_COMPETITION_PATTERNS: '몇 대 1', '경쟁 치열',
      '얼마나 몰렸어')이 있으면 참.
    - 'A랑 B 비교', '어디가 더 높아'처럼 비교하는 말은 공급 유형이나 지역이 둘 이상이고,
      자격·요건·서류처럼 다른 것을 비교하는 말이 없을 때만 참.
    """
    if _contains_any(text, COMPETITION_KEYWORDS):
        return True
    if any(p.search(text) for p in _COMPETITION_PATTERNS):
        return True
    if len(supply_types) < 2 and len(regions) < 2:
        return False
    return bool(_COMPARE_WORDS.search(text)) and not _NOT_COMPETITION_COMPARE.search(text)


# 정정·변경 내용을 묻는 말. '수정구'(성남시 수정구)는 지역 이름이라 뺀다.
_CORRECTION_WORDS = re.compile(
    r"정정|바뀌|바뀐|바뀔|바뀜|바꾸|바꾼|바꿨|바꿔|변경|달라진|달라졌|달라짐"
    r"|고친|고쳤|고쳐|수정(?!구)"
)


def wants_correction_text(text: str) -> bool:
    """질문이 정정공고·변경 내용을 묻는가. 답변 LLM에 정정 이력 근거를 보낼지 정한다
    (answer.trim_prompt_sources). 카드의 정정 이력과 정정 반영본 표시는 이 값과 상관없다."""
    return bool(_CORRECTION_WORDS.search(text))


ECO_HOUSING_TOPIC = "친환경주택 성능 수준(설비별 적용여부)"

# 공고 사실 질문이 무엇을 물었는가 (정해 둔 주제 이름만). 답변 LLM은 질문 원문을 받지 않으므로
# 질문한 공고의 근거 중 무엇으로 첫 문장을 답할지 이 이름으로 알려 준다(answer.AnswerInput.asked).
# 가구 상황·금액·나이 같은 질문 속 값은 싣지 않는다.
ASKED_TOPIC_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("공급 세대수", r"몇\s*세대|세대\s*수|물량|공급\s*규모|몇\s*가구|몇\s*채|총\s*세대"),
        ("당첨자 발표일", r"발표"),
        ("청약 접수 일정", r"접수|청약\s*일|신청\s*(?:일|기간|일정)"),
        ("계약 일정·장소", r"계약(?!금)"),
        ("분양가(공급금액)", r"분양\s*가|분양\s*금액|공급\s*금액"),
        ("계약금·중도금·잔금", r"계약금|중도금|잔금"),
        ("발코니 확장", r"발코니"),
        ("추가 선택 품목(옵션)", r"옵션|선택\s*품목|유상"),
        ("전매제한", r"전매"),
        ("재당첨 제한·부적격", r"재당첨|부적격"),
        # '우선공급'만으로는 넣지 않는다: 소득 기준의 '우선공급(50%)'과 겹친다.
        ("거주 요건·우선공급", r"거주|해당\s*지역|지역\s*우선|살고|살아|살았"),
        ("무주택·주택 소유 기준", r"무주택|주택\s*소유|집\s*있|분양권|세대\s*구성원"),
        ("소득 기준", r"소득(?!세)"),
        ("소득세 납부", r"소득세"),
        ("자산 기준", r"자산|부동산|자동차"),
        ("청약통장 요건", r"통장|예치금|납입"),
        ("배점", r"배점|점수|가점"),
        ("입주 시기", r"입주\s*(?:시기|예정|일|언제)|입주는|입주가"),
        ("위치", r"위치|주소"),
        ("정정 내용", _CORRECTION_WORDS.pattern),
        ("세금", r"취득세|세금|부가세|부가가치세"),
        ("중복 청약", r"중복|둘\s*다"),
        ("자녀 요건", r"자녀|임신|태아|출산"),
        ("혼인 기간", r"결혼|혼인"),
        ("부양 요건", r"부양|모시"),
        ("기관 추천", r"추천"),
        ("대출", r"대출|금리"),
        ("관리비", r"관리비"),
        ("거주의무기간", r"거주\s*의무"),
        ("납부 계좌", r"계좌|은행"),
        # 이름에 설비 하나('절수')를 넣지 않는다: 답변 LLM이 주제 이름에 끌려 보일러를 물은
        # 질문에 절수 행으로 답했다(q052). 어느 행을 물었는지는 ASKED_TERM_PATTERNS가 넘긴다.
        (ECO_HOUSING_TOPIC, r"절수|수도\s*꼭지|수전|친환경|에너지\s*절약|고효율|보일러"),
    )
)
# 주택형 표기 (예: '84A', '84DT2', '59C'). 질문 원문의 일부지만 공고 표의 열 이름이다.
_HOUSING_TYPE = re.compile(r"(?<![0-9A-Za-z])(\d{2,3}(?:\.\d+)?[A-Za-z]{1,3}\d?)(?![0-9A-Za-z])")


# 주제마다 공고 원문이 그 사실을 적을 때 쓰는 낱말. 질문 말투('몇 년 모시고', '언제부터 살고')와
# 원문 표기('직계존속을 3년 이상 계속하여 부양', '계속 거주자')가 달라 공고 안 검색이 놓치는 것을
# 메운다. 값(숫자·날짜)은 넣지 않는다: 답을 미리 정해 검색하지 않는다.
TOPIC_SEARCH_TERMS: Mapping[str, str] = MappingProxyType(
    {
        "공급 세대수": "공급세대수 일반공급 특별공급 세대수 합계",
        "당첨자 발표일": "당첨자 발표 일정",
        "청약 접수 일정": "청약접수 일정 특별공급 1순위 2순위 접수일",
        "계약 일정·장소": "계약체결 일정 장소",
        "분양가(공급금액)": "공급금액 주택형 층구분 대지비 건축비 계",
        "계약금·중도금·잔금": "공급대금 납부일정 계약금 중도금 잔금",
        "발코니 확장": "발코니 확장 공사비 공급금액 포함",
        "추가 선택 품목(옵션)": "추가선택품목 유상옵션",
        "전매제한": "전매제한 기간",
        "재당첨 제한·부적격": "재당첨제한 부적격 당첨자",
        "거주 요건·우선공급": "해당지역 계속 거주자 우선공급 기타지역",
        "무주택·주택 소유 기준": "무주택세대구성원 주택소유 분양권",
        "소득 기준": "월평균소득 도시근로자 가구원수별 소득기준",
        "소득세 납부": "소득세 납부 근로자 자영업자",
        "자산 기준": "자산기준 부동산가액 자동차가액 건물 토지",
        "청약통장 요건": "입주자저축 청약통장 가입기간 예치기준금액",
        "배점": "가점 배점 기준표",
        "입주 시기": "입주예정 시기",
        "위치": "공급위치 대지위치",
        "정정 내용": "정정 변경후 변경사항",
        "세금": "취득세 부가가치세",
        "중복 청약": "중복청약 중복신청 당첨자 발표일 동일 무효",
        "자녀 요건": "자녀 태아 입양 미성년",
        "혼인 기간": "혼인기간 혼인신고일",
        "부양 요건": "직계존속 계속하여 부양 주민등록표등본",
        "기관 추천": "기관추천 특별공급 추천기관",
        "대출": "중도금 대출 금융기관",
        "관리비": "관리비 관리주체",
        "거주의무기간": "거주의무기간",
        "납부 계좌": "분양대금 납부계좌 은행",
        # 설비 낱말은 넣지 않는다: 물은 행의 이름은 asked_term_search_terms가 더한다.
        ECO_HOUSING_TOPIC: "친환경주택 성능 수준 적용여부",
        # 가구 사정이 가리키는 항목 (SITUATION_TOPICS). 질문 주제 패턴은 두지 않는다.
        "1인 가구·혼인 여부": "1인 가구 단독세대 혼인 미혼 신청 불가",
    }
)


def asked_topics(text: str) -> tuple[str, ...]:
    """질문이 묻는 공고 사실 주제 (ASKED_TOPIC_PATTERNS 순서)."""
    return tuple(name for name, pattern in ASKED_TOPIC_PATTERNS if pattern.search(text))


# 질문이 물은 공고 표의 행(항목) 이름. 닫힌 목록이다: (라벨 = 공고 행 이름, 질문 정규식, 원문
# 정규식). 공고를 정한 예/아니요·값 질문(answer.AnswerInput.asked_terms)에서 첫 문장이 그 행으로
# 답했는지 본다(answer.validate_draft의 missing_answer_lead). 그 검사는 근거에 그 행이 '적용여부' 표
# 행(행 이름 칸 + 적용·미적용·해당없음 값)으로 있을 때만 건다: '분양권'·'발코니 확장'·'취득세'처럼
# 제목·주석·줄글에 흔한 낱말은 라벨로 넘겨 검색·지시문에 쓰지만, 그런 줄을 첫 문장으로 끌어오지
# 않는다. 질문 원문은 넘기지 않고 라벨만 넘긴다.
# 원문 정규식은 답변 문장에도 쓴다: 그 행을 말한 문장인지 보는 낱말이므로 표 행 이름 말고도 같은
# 뜻으로 흔히 쓰는 말('확장')을 넣어 바꿔 말한 문장을 놓치지 않게 한다(놓치면 문장 순서를 바꾸거나
# 근거 행을 덧붙일 뿐 답을 버리지 않는다). 라벨은 그 원문 정규식에 걸려야 한다(테스트가 본다).
ASKED_TERM_PATTERNS: tuple[tuple[str, re.Pattern[str], re.Pattern[str]], ...] = tuple(
    (label, re.compile(question), re.compile(source))
    for label, question, source in (
        ("고효율 가정용보일러", r"보일러", r"보일러"),
        ("절수형 설비", r"절수|수전|수도\s*꼭지", r"절수|수전"),
        ("고효율 펌프", r"펌프", r"펌프"),
        ("고효율 전동기", r"전동기|모터", r"전동기"),
        ("실별 온도조절장치", r"온도\s*조절", r"온도\s*조절"),
        ("대기전력자동차단장치", r"대기\s*전력", r"대기\s*전력"),
        ("단열", r"단열", r"단열"),
        ("발코니 확장", r"발코니", r"발코니|확장"),
        ("취득세", r"취득세", r"취득세"),
        ("분양권", r"분양권", r"분양권"),
        ("감리비", r"감리", r"감리"),
    )
)
ASKED_TERM_SOURCE: Mapping[str, re.Pattern[str]] = MappingProxyType(
    {label: source for label, _, source in ASKED_TERM_PATTERNS}
)


def asked_terms(text: str) -> tuple[str, ...]:
    """질문이 물은 공고 표 행의 라벨 (ASKED_TERM_PATTERNS 순서). 질문 글은 돌려주지 않는다."""
    return tuple(label for label, question, _ in ASKED_TERM_PATTERNS if question.search(text))


# 질문 꼴: 값을 묻는 의문사가 있으면 'value', 없이 묻기만 하면 'yes_no' (예: '포함돼요?',
# '둘 다 넣어도 되나요?'). 답변 첫 문장을 값으로 시작할지 결론으로 시작할지 정하는 표시다.
_VALUE_QUESTION = re.compile(
    r"얼마|언제|며칠|몇|어디|어느|누구|무엇|뭐|무슨|어떻게|어떤|어때|방법|기준|조건|요건|일정|"
    r"기간|금액|비율|%|퍼센트|알려|나와"
)
_QUESTION_END = re.compile(
    r"(?:\?|까요|나요|가요|래요|예요|에요|어요|아요|해요|돼요|되나요|죠|는지|지요)\s*\W*$"
)


# 자격·당첨을 묻는 말투. 값을 묻지 않고(yes_no) 이런 말투면 질문 꼴을 정하지 않는다(None): 답변
# 첫 문장을 '네/아니요' 결론으로 시작하라는 표시가 자격 판정처럼 읽히지 않게 한다 (판정 금지는
# guard·validate_draft가 따로 막는다). 값을 묻는 질문('부적격 당첨되면 얼마 동안 …')은 그대로
# value다. '당첨자 발표', '자격 조건'처럼 공고 사실을 묻는 말은 걸리지 않는다.
_JUDGMENT_ASK = re.compile(
    r"자격\s*(?:이|은|도)?\s*(?:돼|되|될|있|충족|맞)|당첨\s*(?:이|은|도)?\s*(?:될|되|돼|확률|가능)"
    r"|붙(?:을|나|어|겠|는)|가능(?:할까|한가|해요|할지|성|하나|할까요)|될까요"
)


# 자격·당첨 말투여도 값을 묻는 질문으로 보는 의문사 ('부적격 당첨되면 얼마 동안 …')
_AMOUNT_QUESTION = re.compile(r"얼마|언제|며칠|몇|어디|어느|누구|기간|금액|비율|%|퍼센트")


def asks_for_judgment(text: str) -> bool:
    """질문이 자격·당첨 여부를 묻는 말투인가 (_JUDGMENT_ASK)."""
    return _JUDGMENT_ASK.search(text) is not None


def asked_form(text: str) -> str | None:
    """'value' | 'yes_no' | None (질문 꼴을 모르거나, 값이 아니라 자격·당첨 여부를 물으면)."""
    stripped = text.strip()
    if not stripped:
        return None
    if asks_for_judgment(stripped) and not _AMOUNT_QUESTION.search(stripped):
        return None  # '이 조건이면 붙을까요?'의 '조건'은 값을 묻는 말이 아니다
    if _VALUE_QUESTION.search(stripped):
        return "value"
    if _QUESTION_END.search(stripped):
        return "yes_no"
    return None


def topic_search_terms(topics: tuple[str, ...] | list[str]) -> str:
    """주제들의 원문 낱말(TOPIC_SEARCH_TERMS)을 겹치지 않게 이은 글. 모르는 주제는 건너뛴다."""
    words: dict[str, None] = {}
    for topic in topics:
        for word in TOPIC_SEARCH_TERMS.get(topic, "").split():
            words.setdefault(word)
    return " ".join(words)


def asked_term_search_terms(text: str) -> str:
    """질문이 물은 표 행의 라벨 낱말(asked_terms)을 이은 글. 질문한 공고 안 검색어에 더한다."""
    return " ".join(asked_terms(text))


# ---------------------------------------------------------------------------
# 자격·당첨 여부 질문: 판정하지 않고, 그 공급 유형의 자격을 가르는 확인 항목을 먼저 안내한다
# ---------------------------------------------------------------------------

# '넣을 수 있어?', '신청해도 돼요?'. 가구 조건과 함께 나올 때만 자격 질문으로 본다
# ('두 단지에 중복 신청할 수 있나요?'는 공고 규칙을 묻는 질문이다).
_CAN_APPLY = re.compile(
    r"(?:넣|신청|청약|지원|접수)(?:할|을|해도|하면)?\s*수\s*(?:있|없)"
    r"|(?:넣어도|신청해도|넣으면|신청하면)\s*(?:돼|되|될)"
)


def asks_eligibility(text: str, *, household: bool = False) -> bool:
    """질문이 사용자 본인의 자격·당첨 여부를 묻는가 (답변 질문 꼴 'eligibility').

    자격·당첨 말투(asks_for_judgment)이고 값을 묻는 의문사가 없으면 참. 가구 조건을 말했으면
    '넣을 수 있어?'(_CAN_APPLY)도 참. 답변은 판정 대신 그 공급 유형의 확인 항목으로 시작한다.
    """
    stripped = text.strip()
    if not stripped:
        return False
    if asks_for_judgment(stripped) and not _AMOUNT_QUESTION.search(stripped):
        return True
    return household and _CAN_APPLY.search(stripped) is not None


# 공급 유형마다 공고 원문이 신청 자격을 적을 때 쓰는 낱말. 자격 질문의 공고 근거 검색에 붙인다
# (답을 미리 정하지 않도록 값·숫자는 넣지 않는다).
SUPPLY_QUALIFICATION_TERMS: Mapping[str, str] = MappingProxyType(
    {
        "생애최초 특별공급": "생애최초 신청자격 무주택세대구성원 주택을 소유한 사실 소득세 납부 "
        "혼인 자녀 1인 가구 소득기준",
        "신혼부부 특별공급": "신혼부부 신청자격 혼인기간 무주택세대구성원 월평균소득 자녀 자산",
        "신생아 특별공급": "신생아 신청자격 출생 자녀 무주택세대구성원 월평균소득 자산",
        "다자녀가구 특별공급": "다자녀 신청자격 미성년 자녀 무주택세대구성원 배점",
        "노부모부양 특별공급": "노부모부양 신청자격 직계존속 계속하여 부양 세대주 무주택",
        "기관추천 특별공급": "기관추천 신청자격 추천기관 대상자 무주택",
        "이전기관 특별공급": "이전기관 종사자 특별공급 신청자격 대상",
        "청년 특별공급": "청년 신청자격 혼인 중이 아닌 소득 자산 무주택",
        "일반공급": "일반공급 1순위 신청자격 입주자저축 청약통장 가입기간 예치기준금액 세대주 "
        "해당지역 거주",
        "일반공급 2순위": "일반공급 2순위 신청자격 입주자저축 청약통장",
    }
)

# 사용자가 말한 가구 사정 → 공고에서 확인할 항목(주제 이름, TOPIC_SEARCH_TERMS의 키).
# 앞에서부터 처음 맞는 것 하나. 사정과 기준을 견주지 않고 '어느 항목에서 확인할지'만 정한다.
SITUATION_TOPICS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), topic)
    for pattern, topic in (
        (r"당첨\s*(?:이력|사실|경력|된|됐|한\s*적)|재당첨", "재당첨 제한·부적격"),
        (r"부모|부양|모시|직계존속", "부양 요건"),
        (r"청약\s*통장|통장|납입|예치|가입\s*기간", "청약통장 요건"),
        (r"거주|살았|살고|사는|전입", "거주 요건·우선공급"),
        (r"무주택|유주택|\d\s*주택|주택\s*(?:보유|소유)|집|분양권|입주권", "무주택·주택 소유 기준"),
        (r"미혼|비혼|1인\s*가구|단독\s*세대|혼자", "1인 가구·혼인 여부"),
        (r"혼인|결혼|신혼|이혼", "혼인 기간"),
        (r"자녀|아이|태아|입양", "자녀 요건"),
        (r"자산|자동차|차량|부동산", "자산 기준"),
    )
)
# 소득 산정·증빙을 확인해야 하는 사정. 규칙 기반 추출기의 가구 상황(HOUSEHOLD_PATTERNS) 전부와
# 소득을 말하는 사정. 이 사정이 있을 때만 소득·증빙 근거를 한 번 더 찾는다.
_INCOME_SITUATION = re.compile(
    r"휴직|출산\s*휴가|소득|맞벌이|외벌이|자영업|프리랜서|연봉|월급|만\s*원|월\s*\d|근로|임신|한부모"
)


def is_income_situation(situation: str) -> bool:
    """소득 산정·증빙 항목에서 확인할 가구 사정인가 (육아휴직·맞벌이·월 소득 등)."""
    return _INCOME_SITUATION.search(situation) is not None


def situation_topic(situation: str) -> str | None:
    """소득과 무관한 가구 사정을 확인할 공고 항목(주제 이름). 소득 사정이거나 모르면 None."""
    if is_income_situation(situation):
        return None
    return next((topic for pattern, topic in SITUATION_TOPICS if pattern.search(situation)), None)


# 가구 사정의 화면·LLM 입력용 범주 라벨 (situation_label). 숫자와 질문 원문은 싣지 않는다:
# 사용자 금액('월 600만원')이 카드·LLM 입력에 남으면 표 금액과 견주는 판정 재료가 된다.
INCOME_AMOUNT_LABEL = "소득 금액"
HOUSEHOLD_SIZE_LABEL = "가구원수"
AGE_LABEL = "나이"
GENERIC_SITUATION_LABEL = "가구 사정"
_TOPIC_LABELS: Mapping[str, str] = MappingProxyType(
    {
        "재당첨 제한·부적격": "당첨 이력",
        "부양 요건": "부양 가족",
        "청약통장 요건": "청약통장",
        "거주 요건·우선공급": "거주 기간·지역",
        "무주택·주택 소유 기준": "주택 소유",
        "1인 가구·혼인 여부": "단독 세대·혼인 여부",
        "혼인 기간": "혼인 기간",
        "자녀 요건": "자녀",
        "자산 기준": "자산",
    }
)
_INCOME_AMOUNT = re.compile(r"소득|연봉|월급|급여|수입|만\s*원|월\s*\d|근로|벌[어이고는]|번다")
_HOUSEHOLD_SIZE = re.compile(r"\d\s*인\s*(?:가구|가족|세대)|가구원|식구|\d\s*명")
_AGE = re.compile(r"\d+\s*(?:세|살)|나이|연령")


def situation_label(situation: str) -> str:
    """가구 사정 → 정해 둔 범주 라벨. 숫자와 원문은 버린다 (화면 카드·LLM 입력용).

    순서: 규칙 기반 가구 상황 이름(HOUSEHOLD_PATTERNS: '맞벌이', '배우자 육아휴직' …) → 소득
    금액·소득 언급 → 사정이 가리키는 공고 항목(SITUATION_TOPICS)의 라벨 → 가구원수 → 나이 →
    '가구 사정'. 예: '맞벌이 월 600만원' → '맞벌이', '합산 월소득 900만원' → '소득 금액',
    '거주 2년' → '거주 기간·지역'. 라벨에는 숫자가 없고, 라벨의 소득 사정 여부(is_income_situation)
    와 확인 항목(situation_topic)은 원래 사정과 같다.
    """
    for pattern, label in HOUSEHOLD_PATTERNS:
        if re.search(pattern, situation):
            return label
    if _INCOME_AMOUNT.search(situation) or is_income_situation(situation):
        return INCOME_AMOUNT_LABEL
    topic = situation_topic(situation)
    if topic is not None:
        return _TOPIC_LABELS.get(topic, GENERIC_SITUATION_LABEL)
    if _HOUSEHOLD_SIZE.search(situation):
        return HOUSEHOLD_SIZE_LABEL
    if _AGE.search(situation):
        return AGE_LABEL
    return GENERIC_SITUATION_LABEL


# situation_label이 낼 수 있는 라벨 전부 (answer.validate_draft가 카드의 사정 줄을 알아본다).
SITUATION_LABELS: frozenset[str] = frozenset(
    {
        *(label for _, label in HOUSEHOLD_PATTERNS),
        INCOME_AMOUNT_LABEL,
        *_TOPIC_LABELS.values(),
        HOUSEHOLD_SIZE_LABEL,
        AGE_LABEL,
        GENERIC_SITUATION_LABEL,
    }
)


def is_situation_line(line: str) -> bool:
    """카드 to_confirm의 가구 사정 줄('<라벨>: …', agent.graph.checklist_to_confirm)인가."""
    head, sep, _ = line.partition(":")
    return bool(sep) and head.strip() in SITUATION_LABELS


def situation_labels(situations: Sequence[str]) -> tuple[str, ...]:
    """사정들의 라벨 (중복 제거, 처음 나온 순서)."""
    return tuple(dict.fromkeys(situation_label(s) for s in situations))


def qualification_query_terms(supply_types: tuple[str, ...], situations: tuple[str, ...]) -> str:
    """자격 질문의 근거 검색 낱말: 공급 유형별 자격 낱말 + 가구 사정이 가리키는 항목의 낱말."""
    words: dict[str, None] = {}
    for name in supply_types:
        for word in SUPPLY_QUALIFICATION_TERMS.get(name, f"{name} 신청자격").split():
            words.setdefault(word)
    topics = [t for s in situations if (t := situation_topic(s))]
    if any(is_income_situation(s) for s in situations):
        topics.append("소득 기준")
    for word in topic_search_terms(topics).split():
        words.setdefault(word)
    if not words:
        words.setdefault("신청자격")
    return " ".join(words)


# ---------------------------------------------------------------------------
# 공고에 없는 것을 묻는 주제: 근거 글에 그 주제의 낱말이 없으면 '찾지 못했다'로 먼저 답한다
# ---------------------------------------------------------------------------

FUTURE_SUPPLY_TOPIC = "향후 분양 계획"
OUT_OF_SCOPE_MAINTENANCE = "관리비 금액"
OUT_OF_SCOPE_PRICE = "시세·실거래가"
OUT_OF_SCOPE_RENT = "전월세 시세"
OUT_OF_SCOPE_OUTLOOK = "집값 전망·투자 가치"
OUT_OF_SCOPE_SCHOOL = "학군"
# '예정' 뒤에 오면 공고 안의 값(예정 세대수·가격·일정)을 묻는 말
_PLANNED_VALUE = r"세대|가구|물량|호수|가격|금액|분양가|공급가|주택형|타입|면적|일정|대상"
# '전세가·월세가·매매가'의 '가'가 값(價)일 때만: 뒤에 '율·격'·조사가 붙거나 '얼마·시세·수준·알려
# 줘·궁금'처럼 값을 묻는 말이 오거나 질문이 끝난다. '전세가 만료되는데', '월세가 부담돼서', '매매가
# 있으면'처럼 '가'가 주격 조사로 쓰여 뒤에 동사가 오는 말(가구 사정)은 걸리지 않는다.
_PRICE_GA = (
    r"가(?=(?:율|격|은|는|도|를|을|랑|와|과|가)"
    r"|\s*(?:얼마|시세|수준|정보|조회|비교|추이|동향|대비|기준|알려|궁금|확인(?!\s*되)|어떻|어때|몇)"
    r"|\s*[?？.]|\s*$)"
)
# 집값 전망: 앞으로 오를지·떨어질지를 묻는 꼴만. '집값이 올라서 걱정인데'처럼 사정을 말한
# 과거·현재형(올라서·올랐·오르고·떨어져서)은 걸리지 않는다. '오를까 봐'(걱정)도 뺀다.
# '떨어지겠지만·오르겠는데'처럼 양보·연결 어미가 붙은 '-겠'은 사정을 말한 것이라 뺀다.
_NOT_CONCESSIVE = r"(?!\s*(?:지만|는데|으나|고\s))"
_OUTLOOK_ASK = (
    rf"오를(?:까(?!\s*봐)|지|\s*(?:것|거|전망|가능))|오르(?:나|냐|겠{_NOT_CONCESSIVE})"
    r"|올라갈(?:까|지)"
    r"|떨어질(?:까(?!\s*봐)|지|\s*(?:것|거|가능))"
    rf"|떨어지(?:나|냐|겠{_NOT_CONCESSIVE})|내려갈(?:까|지)"
    r"|내릴(?:까(?!\s*봐)|지|\s*(?:것|거))|전망"
)

# (주제 이름, 질문 패턴, 근거에 있으면 다룬 것으로 보는 낱말 패턴 또는 None = 공고가 다루지 않음)
GAP_TOPIC_PATTERNS: tuple[tuple[str, re.Pattern[str], re.Pattern[str] | None], ...] = tuple(
    (name, re.compile(asked), None if covered is None else re.compile(covered))
    for name, asked, covered in (
        (
            "정책 대출(디딤돌·보금자리 등)",
            r"디딤돌|보금자리|버팀목|정책\s*(?:대출|모기지)|특례\s*대출",
            r"디딤돌|보금자리|버팀목|주택도시기금\s*(?:대출|융자)",
        ),
        ("대출 금리", r"금리|이율|이자율", r"금리|이율|이자율"),
        (
            FUTURE_SUPPLY_TOPIC,
            # '특별공급 예정 세대수', '분양 예정 가격', '공급 예정 주택형'처럼 공고 안의 값을 묻는
            # 말은 빼고, 앞으로 나올 분양·공고 자체를 묻는 말만 잡는다.
            rf"(?<!특별)(?<!일반)(?<!특별\s)(?<!일반\s)(?:분양|공급)\s*예정(?!\s*(?:{_PLANNED_VALUE}))"
            r"|예정(?:인|된)\s*(?:아파트|단지|분양|공고)|향후\s*(?:분양|공급)"
            rf"|앞으로\s*(?:분양|공급)(?!\s*(?:{_PLANNED_VALUE}))",
            None,
        ),
        # 관리비 예치금은 공고가 적는다(입주 시 납부 안내). 월 관리비 금액만 공고 밖 주제다.
        (
            OUT_OF_SCOPE_MAINTENANCE,
            r"관리비(?!\s*예치)",
            r"관리비\s*[:：]?\s*(?:약\s*)?[\d,]+\s*원|월\s*관리비",
        ),
        # 아래는 청약 공고가 아예 다루지 않는 주제(서비스 범위 밖, OUT_OF_SCOPE_TOPICS).
        # '분양가'·'분양 가격'은 공고 사실이라 넣지 않는다.
        (
            OUT_OF_SCOPE_PRICE,
            # '급매'는 값을 묻는 꼴만('급매 말고 …'처럼 지나가는 말은 아니다)
            # '전세 시세·월세 시세'는 전월세 시세 주제. '시세보다·시세 대비·시세에 비해 싼'은
            # 비교로 든 말, '시세 차익'은 전망 주제, '실거래 신고'는 제도 질문이라 값을 묻는 말이
            # 아니다.
            r"(?<!전세)(?<!월세)(?<!전세\s)(?<!월세\s)시세(?!\s*(?:보다|대비|에\s*비해|차익))"
            r"|실거래(?!\s*(?:신고|가\s*신고))"
            rf"|매매\s*(?:{_PRICE_GA}|가격|값)"
            rf"|급매\s*(?:{_PRICE_GA}|가격|시세|값|얼마|물건|매물)",
            None,
        ),
        # '전세 살고 있는데'(가구 사정)·'전세금도 자산에'(자산 기준)·'전세 가구'·'전세가 만료'·
        # '전월세 살면'은 걸리지 않게.
        (
            OUT_OF_SCOPE_RENT,
            rf"전세\s*(?:{_PRICE_GA}|가격|시세|값)|월세\s*(?:{_PRICE_GA}|가격|시세|얼마)"
            rf"|전월세\s*(?:{_PRICE_GA}|가격|시세|값|얼마|정보|동향|추이|수준)",
            None,
        ),
        # '집값이 높아서 고민인데 … 경쟁률'·'집값이 올라서 걱정인데'처럼 사정을 말한 것은 아니고,
        # 앞으로 오를지·투자 가치를 묻는 말.
        (
            OUT_OF_SCOPE_OUTLOOK,
            rf"(?:집값|가격|시세|값)\s*(?:이|은|는|가|도)?\s*(?:{_OUTLOOK_ASK})"
            r"|투자\s*(?:가치|해도|할\s*만|목적)|웃돈|시세\s*차익"
            r"|프리미엄\s*(?:이|은|는|가)?\s*(?:얼마|붙|높|낮|기대)",
            None,
        ),
        # '초등학교 배정'·'학교 부지'는 공고 유의사항에 나오기도 해서 넣지 않는다.
        (OUT_OF_SCOPE_SCHOOL, r"학군|학원가", None),
    )
)
# 청약 공고가 다루지 않아 이 서비스가 제공하지 않는 주제 (GAP_TOPIC_PATTERNS의 일부). 근거에 그
# 낱말이 없으면 '찾지 못했다'가 아니라 '공고가 다루지 않는 정보라 제공하지 않는다'로 먼저 답한다
# (answer.with_asked의 '서비스 범위' 근거). 정책 대출·대출 금리·향후 분양 계획은 공고가 일부
# 다루거나 다른 공고에 나올 수 있어 여기 넣지 않는다(찾지 못했다로 답한다).
OUT_OF_SCOPE_TOPICS: frozenset[str] = frozenset(
    {
        OUT_OF_SCOPE_MAINTENANCE,
        OUT_OF_SCOPE_PRICE,
        OUT_OF_SCOPE_RENT,
        OUT_OF_SCOPE_OUTLOOK,
        OUT_OF_SCOPE_SCHOOL,
    }
)
# 범위 밖 주제마다 답 문장이 그 주제를 말했다고 볼 낱말 (answer.validate_draft의 missing_scope_lead)
OUT_OF_SCOPE_WORDS: Mapping[str, re.Pattern[str]] = MappingProxyType(
    {
        OUT_OF_SCOPE_MAINTENANCE: re.compile(r"관리비"),
        OUT_OF_SCOPE_PRICE: re.compile(r"시세|실거래|매매"),
        OUT_OF_SCOPE_RENT: re.compile(r"전세|월세|전월세"),
        OUT_OF_SCOPE_OUTLOOK: re.compile(r"집값|가격|전망|투자|프리미엄|웃돈|시세"),
        OUT_OF_SCOPE_SCHOOL: re.compile(r"학군|학원"),
    }
)


# 주제 낱말 바로 뒤(몇 낱말 안)에 오는 부정·배제: '투자 목적 아니고', '급매 말고', '전세가는
# 상관없고', '시세 차익 노리는 거 아니고'. 이렇게 말한 주제는 묻지 않은 것으로 본다.
# 주제 낱말과 부정어 사이에는 조사 하나나 '노리는 거' 같은 꼴만 온다: 다른 명사에 붙은 부정
# ('관리비 얼마? 예치금 말고요', '시세 알려줘 분양가 말고')이나 문장 경계를 넘은 부정은 아니다.
_DISMISSED_AFTER = re.compile(
    r"\s*(?:은|는|이|가|도|을|를)?\s*(?:[가-힣]*는\s*거\s*)?"
    r"(?:아니(?:고|라(?!면)|구요)|아닌데|말고|상관\s*없|빼고|제외하고|관심\s*없)"
)


def _asks(pattern: re.Pattern[str], text: str) -> bool:
    """패턴이 부정·배제되지 않은 꼴로 한 번이라도 나오는가."""
    return any(_DISMISSED_AFTER.match(text, m.end()) is None for m in pattern.finditer(text))


def asked_gap_topics(text: str, *, notice_scoped: bool = False) -> tuple[str, ...]:
    """질문이 묻는, 공고가 흔히 다루지 않는 주제 (GAP_TOPIC_PATTERNS 순서).

    notice_scoped: 질문이 공고를 정했는가. 정한 공고의 '예정' 값(공급 예정 세대수·일정)은 그
    공고가 적으므로 '향후 분양 계획'으로 보지 않는다. 바로 뒤에서 부정·배제한 주제('투자 목적
    아니고', '급매 말고')는 묻지 않은 것으로 본다.
    """
    return tuple(
        name
        for name, asked, _ in GAP_TOPIC_PATTERNS
        if _asks(asked, text) and not (notice_scoped and name == FUTURE_SUPPLY_TOPIC)
    )


def asked_out_of_scope(text: str) -> tuple[str, ...]:
    """질문이 묻는, 청약 공고가 다루지 않는 주제 (OUT_OF_SCOPE_TOPICS, GAP_TOPIC_PATTERNS 순서).

    정해 둔 주제 이름만 돌려준다(질문 원문은 내보내지 않는다).
    """
    return tuple(t for t in asked_gap_topics(text) if t in OUT_OF_SCOPE_TOPICS)


# 질문 주제(ASKED_TOPIC_PATTERNS) 중 범위 밖 주제와 겹치는 이름: '관리비'는 범위 밖 '관리비 금액'과
# 같은 말이고, '대출'은 정책 대출·금리(근거에 없는 주제)와 같은 말이라 공고 사실 주제로 치지 않는다.
_NOT_IN_SCOPE_ASKED = frozenset({"관리비", "대출"})


# 공고 자체를 찾는 요청('세종 공고 있나요', '분양 일정 알려줘', '모집 단지'): 범위 안 요청이다.
_NOTICE_REQUEST = re.compile(r"공고|(?:분양|청약|접수)\s*일정|모집|분양\s*(?:단지|아파트)")


def asks_for_notices(text: str) -> bool:
    """질문이 공고 자체(공고 유무·일정·모집 단지)를 찾는가. 범위 밖 주제만 물었는지(scope_only)
    가릴 때 범위 안 요청 신호로 쓴다."""
    return _asks(_NOTICE_REQUEST, text)


# 지역에서 지금 나온 공고(단지) 목록·일정을 넓게 묻는 꼴 ('세종 청약 일정 알려줘', '요즘 세종에서
# 분양하는 아파트 뭐 있어?', '경기 공고 목록 보여줘'). '…공급하는 거예요?'(세대수 질문)가 걸리지
# 않게 '거'는 받지 않는다. 공고를 정한 질문('엘 수자인 L6 청약 일정')도 이 꼴에 걸리므로, 목록으로
# 답할지는 에이전트가 이름 해석·경쟁률·통근·자격·공급 유형 조건과 함께 정한다
# (graph.notice_list_mode).
_NOTICE_LIST_REQUEST = re.compile(
    r"(?:분양|청약|모집|공급|입주자\s*모집)\s*(?:하는|중인|중|하고\s*있는|나온|진행\s*중인|진행하는)"
    r"\s*(?:아파트|단지|곳|공고)"
    r"|(?:아파트|단지|공고|분양)\s*(?:은|는|이|가)?\s*(?:뭐|무엇|어떤\s*(?:게|것)|어디)\s*(?:가\s*)?"
    r"(?:있|나와)"
    r"|(?:청약|분양|모집)\s*일정\s*(?:좀\s*)?(?:알려|정리|보여|있|뭐|어떻게)"
    r"|공고\s*(?:목록|리스트)|어떤\s*(?:아파트|단지|공고)(?:가|들이)?\s*(?:있|나와)"
    # '청약 가능한 아파트 있어?', '분양 중인 단지 있나요?'
    r"|(?:청약|분양|신청|접수)\s*(?:가능한|할\s*수\s*있는|중인)\s*(?:아파트|단지|곳|공고)"
    r"(?:들)?\s*(?:이|가|은|는)?\s*(?:좀\s*)?(?:있|나와)"
)


def asks_notice_list(text: str) -> bool:
    """질문이 지역의 공고(단지) 목록·일정을 넓게 묻는 꼴인가 (정규식, 원문은 내보내지 않는다).

    꼴만 본다. 목록으로 답할지는 agent.graph.notice_list_mode가 다른 조건과 함께 정한다.
    """
    return _asks(_NOTICE_LIST_REQUEST, text)


# 사용자 본인('나·내가·제가·저·저희·우리')이 신청·청약할 수 있는지를 함께 묻는 말 ('내가 신청할 수
# 있는 세종 아파트 뭐 있어?', '세종에 나 청약 가능한 아파트'). 목록은 자격을 걸러 주지 못하므로
# 목록 모드에서만 뺀다(asks_eligibility는 바꾸지 않는다: 그 함수는 목록이 아닌 질문의 답변 꼴도
# 정한다). 앞뒤가 한글이면 다른 낱말의 일부다('하나', '저렴', '우리은행').
_FIRST_PERSON = re.compile(
    r"(?<![가-힣])(?:내가|제가|저희|우리|나|저)(?:는|도|가|한테|에게)?(?![가-힣])"
)
_SELF_APPLY = re.compile(r"신청|청약|넣(?:을|어도|으면)?\s*수\s*있|가능|자격")


# 신청자 조건 ('외국인도', '1주택자도 청약 가능한 곳'): 목록은 이 조건으로 거르지 못하는데, 목록을
# 주면 '이 공고들에 신청할 수 있다'로 읽힌다
_APPLICANT_TERM = re.compile(
    r"\d\s*주택자|[무유다]\s*주택자?|주택\s*소유자|외국인|미성년자?|세대주|세대원|본인"
    r"|자영업자|공무원|군인|대학생|직장인|고령자|장애인|유공자"
)
_APPLY_POSSIBLE = re.compile(r"(?:청약|신청|넣)[가-힣]*\s*(?:가능|수\s*있)|자격")


def asks_self_application(text: str) -> bool:
    """질문이 사용자 본인이나 조건이 붙은 신청자가 신청·청약할 수 있는 공고를 묻는가.

    1인칭 + 신청·청약·가능·자격('내가 신청할 수 있는'), 또는 신청자 조건 + 신청할 수 있음
    ('외국인도 청약 가능한 아파트', '1주택자도 넣을 수 있는 곳'). agent.graph.notice_list_mode가
    목록 모드에서 빼는 데만 쓴다(자격 판정을 하지 않는다).
    """
    if _FIRST_PERSON.search(text) is not None and _SELF_APPLY.search(text) is not None:
        return True
    return _APPLICANT_TERM.search(text) is not None and _APPLY_POSSIBLE.search(text) is not None


# 지역 공고 목록(graph.notice_list_mode)이 걸러 주지 못하는 조건. 목록은 시도와 게시 여부로만
# 고른다. 주택 크기·타입('84타입', '59㎡', '30평대'; '84A' 꼴은 asked_housing_types), 주택 유형
# ('임대'·'국민임대'·'행복주택'·'공공분양'·'민간'·'민영'), 상대 기간('이번 달', '다음 주', '12월':
# find_period가 기간으로 읽지 않는 말).
_LIST_UNFILTERED = re.compile(
    r"\d{2,3}(?:\.\d+)?\s*(?:타입|type|TYPE|형|㎡|m²|m2|제곱미터|평)|평형|평수|전용\s*면적"
    r"|임대|행복\s*주택|공공|민간|민영|오피스텔|도시형"
    r"|(?:이번|다음|다다음|지난|저번)\s*(?:달|주|분기)|이달|금월|내달|익월|상반기|하반기|연내|연말"
    r"|연초|오늘|내일|모레|(?<![\d.])\d{1,2}\s*월(?!\s*소득)"
)
# 걸리는 시간으로 단지를 고르는 말 ('버스로 30분 안에 가는 단지'): 통근 경로 질문이다
_TRAVEL_TIME = re.compile(r"\d+\s*분\s*(?:안|이내|내|거리|걸리|정도|만에)")


def asks_unlisted_filter(text: str) -> bool:
    """질문이 공고 목록이 걸러 주지 못하는 조건(주택 크기·타입, 임대·공공/민간 같은 주택 유형,
    상대 기간)을 말했는가."""
    return _LIST_UNFILTERED.search(text) is not None


def mentions_commute(text: str) -> bool:
    """질문에 통근·경로 낱말(통근·출퇴근·직장·회사·버스·노선 …)이나 통근지, 걸리는 시간
    ('30분 안에')이 있는가. 경로 요청 판정(_wants_commute)보다 넓다: 목록 모드에서 빼는 데만
    쓴다."""
    words = COMMUTE_INTENT_KEYWORDS + COMMUTE_PLACE_KEYWORDS + ROUTE_KEYWORDS
    return (
        _contains_any(text, words)
        or _find_destination(text)[0] is not None
        or _TRAVEL_TIME.search(text) is not None
    )


def mentioned_provinces(text: str) -> tuple[str, ...]:
    """질문에 나온 지역의 시도 키 (나온 순서, 중복 제거). 통근 목적지 구간은 뺀다
    ('정부세종청사'의 세종). 시는 그 시가 속한 시도다('충북 청주' → ('충북',))."""
    found: list[str] = []
    for region in _find_regions(without_destination(text)):
        key = competition_region(region)
        if key is not None and key not in found:
            found.append(key)
    return tuple(found)


# 공고 조항(신청 자격·요건·서류·신청 방법·당첨자 선정)을 묻는 낱말. 공고 사실 주제
# (ASKED_TOPIC_PATTERNS)에 넣지 않는다: 그 목록은 공고를 정한 질문의 첫 문장 규칙도 정한다.
# '경쟁률이랑 자격 조건'처럼 경쟁률과 함께 물으면 경쟁률만 물은 질문이 아니다(answer_focus).
_NOTICE_DETAIL_REQUEST = re.compile(
    r"자격|요건|조건|서류|구비|제출|(?:신청|접수)\s*(?:방법|절차)|절차|선정|추첨|예비\s*입주"
)


def asks_notice_details(text: str) -> bool:
    """질문이 공고 조항(신청 자격·요건·서류·신청 방법·당첨자 선정·예비입주자)을 묻는가."""
    return _asks(_NOTICE_DETAIL_REQUEST, text)


def in_scope_topics(text: str) -> tuple[str, ...]:
    """질문이 묻는 공고 사실 주제 중 범위 밖·근거에 없는 주제와 겹치지 않는 것 (asked_topics 순서).

    범위 밖 주제만 물었는지(answer.AnswerFocus.scope_only) 가리는 데 쓴다.
    """
    return tuple(t for t in asked_topics(text) if t not in _NOT_IN_SCOPE_ASKED)


def uncovered_topics(topics: tuple[str, ...], texts: list[str]) -> tuple[str, ...]:
    """주제 중 근거 글(texts)에 그 주제의 낱말이 없는 것. 낱말 패턴이 없는 주제는 늘 없음."""
    covered = {name: pattern for name, _, pattern in GAP_TOPIC_PATTERNS}
    out: list[str] = []
    for topic in topics:
        pattern = covered.get(topic)
        if pattern is None or not any(pattern.search(t) for t in texts):
            out.append(topic)
    return tuple(out)


def asked_housing_types(text: str) -> tuple[str, ...]:
    """질문에 나온 주택형 표기 (나온 순서, 대문자)."""
    return tuple(dict.fromkeys(m.group(1).upper() for m in _HOUSING_TYPE.finditer(text)))


def canonical_region(value: str | None) -> str | None:
    """LLM·화면 입력 지역명을 표준 지역명으로 맞춘다. 표에 없는 지역은 입력 그대로 둔다."""
    if not value or not value.strip():
        return None
    return _find_region(value.strip()) or value.strip()


def canonical_supply_types(values: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """공급 유형을 원문 기준 표기로 맞춘다 (규칙 기반 추출과 같은 find_supply_types).
    알아본 유형이 없는 값은 입력 그대로 둔다."""
    result: list[str] = []
    for value in values:
        value = value.strip()
        if not value:
            continue
        for name in find_supply_types(value) or (value,):
            if name not in result:
                result.append(name)
    return tuple(result)


def _wants_commute(text: str, destination: str | None) -> bool:
    """경로 추천 요청일 때만 참 (계획서 5장: 경로 추천을 요청한 경우에만 통근지를 되묻는다)."""
    if destination is not None or _contains_any(text, COMMUTE_INTENT_KEYWORDS):
        return True
    return _contains_any(text, COMMUTE_PLACE_KEYWORDS) and _contains_any(text, ROUTE_KEYWORDS)


def _ordered_unique(items: list[tuple[int, str]]) -> tuple[str, ...]:
    seen: list[str] = []
    for _, value in sorted(items):
        if value not in seen:
            seen.append(value)
    return tuple(seen)


def _contains_any(text: str, keywords: tuple[str, ...]) -> bool:
    return any(k in text for k in keywords)


class RuleBasedExtractor:
    """결정적 규칙 기반 추출기. 같은 질문이면 항상 같은 조건을 돌려준다."""

    def __init__(self, today: Callable[[], date] = date.today) -> None:
        self._today = today

    def extract(self, question: str) -> QueryConditions:
        text = question.strip()

        # 1) 통근지를 먼저 찾고, 그 구간은 지역 탐색에서 뺀다 ("정부세종청사"의 "세종" 오인 방지).
        destination, _ = _find_destination(text)
        region_text = without_destination(text)
        region = _find_region(region_text)

        supply = find_supply_types(text)

        # 2) 가구 상황: 구체적인 패턴("배우자 육아휴직")이 잡은 구간은
        #    일반 패턴("육아휴직")이 다시 잡지 않게 한다.
        situations: list[tuple[int, str]] = []
        taken: list[tuple[int, int]] = []
        for pattern, label in HOUSEHOLD_PATTERNS:
            for m in re.finditer(pattern, text):
                if any(s <= m.start() < e for s, e in taken):
                    continue
                taken.append(m.span())
                situations.append((m.start(), label))

        wants_similar = _contains_any(text, SIMILAR_REGION_KEYWORDS)
        wants_competition = wants_similar or wants_competition_text(
            text, supply_types=supply, regions=_find_regions(region_text)
        )
        wants_commute = _wants_commute(text, destination)
        wants_childcare = _contains_any(text, CHILDCARE_KEYWORDS)
        # 'A랑 B 경쟁률 비교'면 지역마다 따로 비교한다. region은 첫 비교 지역이다.
        compare = compare_regions_for(
            find_compare_regions(region_text),
            wants_competition=wants_competition,
            wants_similar_regions=wants_similar,
        )
        if compare:
            region = compare[0]

        period_from, period_to = self._find_period(text)

        return QueryConditions(
            region=region,
            supply_types=supply,
            period_from=period_from,
            period_to=period_to,
            household_situations=_ordered_unique(situations),
            commute_destination=destination,
            wants_childcare=wants_childcare,
            wants_competition=wants_competition,
            wants_commute=wants_commute,
            wants_similar_regions=wants_similar,
            compare_regions=compare,
        )

    def _find_period(self, text: str) -> tuple[date | None, date | None]:
        return find_period(text, self._today())


# 기간 표현 (find_period). 위에서부터 먼저 맞는 것을 쓴다.
_WHOLE_PERIOD = re.compile(
    r"전체\s*기간|모든\s*기간|(?<![가-힣])전\s*기간|기간\s*전체|기간\s*제한\s*없이"
)
_RANGE_SEP = r"(?:~|∼|〜|-|–|부터)"
# 'YYYY년 M월 ~ (YYYY년) M월'
_MONTH_RANGE = re.compile(
    r"(20\d{2})\s*년\s*(\d{1,2})\s*월\s*" + _RANGE_SEP + r"\s*(?:(20\d{2})\s*년\s*)?(\d{1,2})\s*월"
)
# 'YYYY~YYYY', 'YYYY년부터 YYYY년'. 뒤 연도에 월이 붙으면('2025년 6월까지') 여기서 받지 않는다.
_YEAR_RANGE = re.compile(
    r"(20\d{2})\s*년?\s*" + _RANGE_SEP + r"\s*(20\d{2})\s*년?(?!\s*(?:년|이후|부터|\d))"
)
_RECENT_YEARS = re.compile(r"(?:최근|지난)\s*(\d{1,2})\s*년(?!\s*생)")
_RECENT_MONTHS = re.compile(r"(?:최근|지난)\s*(\d{1,2})\s*개월")
_YEAR_FROM = re.compile(
    r"(20\d{2})\s*년?(?:\s*(\d{1,2})\s*월)?\s*(?:이후|부터|(?:~|∼|〜)\s*(?:현재|지금|오늘))"
)
_YEAR_TO = re.compile(r"(20\d{2})\s*년(?:\s*(\d{1,2})\s*월)?\s*(?:이전|까지)")
_RELATIVE_FROM = re.compile(r"(재작년|작년|지난해|올해|금년)\s*(?:부터|이후|~)")
_LAST_AND_THIS_YEAR = re.compile(r"(?:작년|지난해)\s*(?:과|와|이랑|하고|및|,|·)?\s*(?:올해|금년)")
# 그 밖에 'YYYY년 (M월)' 하나. 가구 사정의 연도('2025년에 결혼', '2024년 3월 출산')는 기간이 아니다.
_SINGLE_YEAR = re.compile(
    r"(20\d{2})\s*년(?:\s*(\d{1,2})\s*월)?"
    r"(?!\s*(?:\d|이후|부터|이전|까지|생|~|∼|〜|-|–))"
    r"(?!\s*(?:에\s*|도\s*|쯤\s*|초\s*|말\s*)?(?:결혼|혼인|출산|낳|태어|입주|이사|전입|입사|취업|졸업))"
)


def _months_back(today: date, months: int) -> date:
    index = today.year * 12 + today.month - 1 - months
    return date(index // 12, index % 12 + 1, 1)


def _month(value: str | None) -> int | None:
    """'3' → 3. 없거나 1~12가 아니면 None (연도 단위로 본다)."""
    if value is None:
        return None
    month = int(value)
    return month if 1 <= month <= 12 else None


def _month_start(year: int, month: int | None) -> date:
    return date(year, month or 1, 1)


def _month_end(year: int, month: int | None) -> date:
    if month is None:
        return date(year, 12, 31)
    return date(year, month, calendar.monthrange(year, month)[1])


def find_period(text: str, today: date) -> tuple[date | None, date | None]:
    """질문의 기간 표현 → (period_from, period_to). 양 끝 포함, 모르면 None.

    - '전체 기간'·'모든 기간'·'기간 제한 없이' → (WHOLE_HISTORY, None): 기본 조회 기간(최근 N년)도
      쓰지 않는다 (analytics.competition.resolve_window).
    - 'YYYY년 M월 ~ YYYY년 M월' → 앞 달 1일 ~ 뒤 달 말일.
    - 'YYYY~YYYY'·'YYYY년부터 YYYY년' → 앞 연도 1월 1일 ~ 뒤 연도 12월 31일.
    - '최근·지난 N년' → (올해-N)년 이번 달 1일부터 (lookback_start). '최근·지난 N개월' → N개월 전
      달 1일부터.
    - 'YYYY년 (M월) 이후/부터'·'YYYY년~현재' → 그해(그달) 1일부터, 'YYYY년 (M월) 이전/까지' →
      그해 12월 31일(그달 말일)까지 (둘을 함께 쓸 수 있다).
    - '작년부터'·'재작년 이후'·'올해부터' → 그해 1월 1일부터(끝 없음). '작년과 올해' → 작년
      1월 1일부터.
    - '작년'·'지난해' → 작년 한 해, '재작년' → 2년 전 한 해, '올해'·'금년' → 올해 1월 1일부터.
    - 그 밖에 'YYYY년 M월' 하나 → 그달, 'YYYY년' 하나 → 그해 한 해. 가구 사정의 연도('2025년에
      결혼')는 기간으로 보지 않는다.
    """
    if _WHOLE_PERIOD.search(text):
        return WHOLE_HISTORY, None
    if m := _MONTH_RANGE.search(text):
        y1, m1 = int(m.group(1)), _month(m.group(2))
        y2, m2 = int(m.group(3) or m.group(1)), _month(m.group(4))
        if m1 is not None and m2 is not None and (y1, m1) <= (y2, m2):
            return _month_start(y1, m1), _month_end(y2, m2)
    if m := _YEAR_RANGE.search(text):
        start, end = sorted((int(m.group(1)), int(m.group(2))))
        return date(start, 1, 1), date(end, 12, 31)
    period_from: date | None = None
    period_to: date | None = None
    if m := _RECENT_YEARS.search(text):
        period_from = lookback_start(today, int(m.group(1)))
    elif m := _RECENT_MONTHS.search(text):
        period_from = _months_back(today, int(m.group(1)))
    if m := _YEAR_FROM.search(text):
        period_from = _month_start(int(m.group(1)), _month(m.group(2)))
    if m := _YEAR_TO.search(text):
        period_to = _month_end(int(m.group(1)), _month(m.group(2)))
    if period_from is not None or period_to is not None:
        return period_from, period_to
    relative_years = {"재작년": 2, "작년": 1, "지난해": 1, "올해": 0, "금년": 0}
    if m := _RELATIVE_FROM.search(text):
        return date(today.year - relative_years[m.group(1)], 1, 1), None
    if _LAST_AND_THIS_YEAR.search(text):
        return date(today.year - 1, 1, 1), None
    if "재작년" in text:
        return date(today.year - 2, 1, 1), date(today.year - 2, 12, 31)
    if "작년" in text or "지난해" in text:
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if "올해" in text or "금년" in text:
        return date(today.year, 1, 1), None
    if m := _SINGLE_YEAR.search(text):
        year, month = int(m.group(1)), _month(m.group(2))
        return _month_start(year, month), _month_end(year, month)
    return None, None


# 연도 가까이 붙어 그 연도가 조회 기간이 아니라 다른 일(입주·전매·가구 사정)의 날짜임을 보이는 말.
# 앞: '입주가 2029년인 공고', '전매제한 2030년'. 뒤: '2019년에 집을 팔았는데', '2020년 통장 가입'.
# find_period의 _SINGLE_YEAR도 바로 뒤에 붙은 말('2025년에 결혼')을 거르지만 낱말 몇 개 건너는
# 꼴과 앞에 붙은 말은 보지 않는다.
_QUERY_YEAR = re.compile(r"(?:19|20)\d{2}\s*년")
_EVENT_WORDS = (
    r"입주|준공|완공|전매|거주|의무|잔금|중도금|계약|만기|결혼|혼인|출산|이사|전입|입사|졸업|태어|"
    r"출생|가입|소유|매도|매수|구입|구매|해지|당첨|팔았|팔고|팔아|샀|살았|넣었|청약했|신청했"
)
_EVENT_BEFORE_YEAR = re.compile(rf"(?:{_EVENT_WORDS})\S{{0,4}}\s*(?:예정\s*)?(?:일\s*|시기\s*)?$")
_EVENT_AFTER_YEAR = re.compile(
    rf"^\s*(?:\d{{1,2}}\s*월\s*)?(?:에는|에|도|쯤|초|말|부터)?\s*(?:\S+\s+){{0,2}}?\S*(?:{_EVENT_WORDS})"
)
# 연도가 조회 기간이 아니라 공고 안의 기준 연도(소득표 '2024년 기준 도시근로자 월평균소득')나
# 제도·법령이 바뀐 해('2024년 개정된 특별공급'), 물건의 연식('2019년식')임을 보이는 말. 그 연도로
# '데이터 기간 밖' 첫 문장을 세우면 범위 안 질문에 틀린 첫 문장이 붙는다(놓침이 낫다).
_BASIS_WORDS = (
    r"기준|개정|시행|도입|변경|바뀐|바뀌|신설|폐지|완화|강화|제도|법령|법률|규정|규칙|"
    r"도시근로자|월평균|소득|자산|공시|가액|물가|최저\s*임금|연식"
)
_BASIS_AFTER_YEAR = re.compile(
    rf"^(?:식|형|산|도\s*기준)"  # '2019년식', '2024년형', '2023년산', '2024년도 기준'
    rf"|^\s*(?:\d{{1,2}}\s*월\s*)?(?:에는|에|의|도|부터)?\s*(?:\S+\s+){{0,2}}?\S*(?:{_BASIS_WORDS})"
)
_BASIS_BEFORE_YEAR = re.compile(rf"(?:{_BASIS_WORDS})\s*(?:연도|년도)?\s*:?\s*$")
# 연도가 조회 기간이라는 양성 신호: 같은 절 안에 공고·경쟁률 같은 공고 맥락의 말이 있어야 한다.
# 제외어 목록만으로는 이혼·상속·사망·처분처럼 끝없이 나오는 생활 사건 연도를 다 막을 수 없다
# ('2019년에 이혼했는데 신혼부부 특공 돼요?').
# 절은 쉼표·물음표와 '는데·지만' 같은 연결 어미로 나눈다.
_PERIOD_CONTEXT = re.compile(r"공고|모집|경쟁률|(?:청약|분양|접수)\s*일정|분양\s*(?:단지|아파트)")
_CLAUSE_BREAK = re.compile(r"[,.?!\n]|[는은]데|지만|으니|니까|어서|아서|해서")
_EVENT_BEFORE_SPAN = 8  # 연도 앞에서 볼 글자 수
_EVENT_AFTER_SPAN = 16  # 연도 뒤에서 볼 글자 수


def _has_period_context(text: str) -> bool:
    """공고 맥락의 말이 연도와 같은 절에 있다(연도가 없으면 질문 어디든 있다)."""
    clauses = _CLAUSE_BREAK.split(text)
    if not _QUERY_YEAR.search(text):
        return any(_PERIOD_CONTEXT.search(c) for c in clauses)
    return any(_QUERY_YEAR.search(c) and _PERIOD_CONTEXT.search(c) for c in clauses)


def asked_query_period(
    text: str, period_from: date | None, period_to: date | None, today: date
) -> tuple[date | None, date | None] | None:
    """질문이 조회 기간으로 연도·기간을 말했으면 그 기간, 확신이 없으면 None.

    답변 첫 문장에 '데이터 기간 밖'을 밝힐지(answer.period_gap) 정하는 입력이라 놓침을 허용하고
    오탐을 피한다. 다음을 모두 만족할 때만 기간을 돌려준다.
    - 조건 추출 결과(LLM 또는 규칙)의 기간이 있고, 질문 글을 규칙(find_period, today 기준)으로
      다시 읽은 기간과 같다: 상대 표현('작년')을 두 추출기가 다르게 읽거나 조건을 덮어썼으면 걸지
      않는다.
    - '전체 기간'이 아니다.
    - 질문의 'YYYY년' 가까이(앞 8자·뒤 16자) 입주·전매·거주·결혼·가입·매도 같은 다른 일의 말이
      없다.
    - 연도와 같은 절에 공고·경쟁률 같은 공고 맥락의 말이 있다(양성 조건: 생활 사건 연도를 막는다).
    - 그 연도가 기준 연도·제도 연도·연식이 아니다: 가까이 '기준·개정·시행·도시근로자·소득' 같은 말이
      없고 '년식·년형'이 아니다('2024년 기준 도시근로자 월평균소득', '2024년 개정된 특별공급').
    """
    if period_from is None and period_to is None:
        return None
    if period_from == WHOLE_HISTORY:
        return None
    if find_period(text, today) != (period_from, period_to):
        return None
    if not _has_period_context(text):
        return None
    for m in _QUERY_YEAR.finditer(text):
        before = text[max(0, m.start() - _EVENT_BEFORE_SPAN) : m.start()]
        after = text[m.end() : m.end() + _EVENT_AFTER_SPAN]
        if _EVENT_BEFORE_YEAR.search(before) or _EVENT_AFTER_YEAR.search(after):
            return None
        if _BASIS_BEFORE_YEAR.search(before) or _BASIS_AFTER_YEAR.search(after):
            return None
    return period_from, period_to


# ---------------------------------------------------------------------------
# LLM 구조화 출력 스키마·프롬프트 (Claude·OpenAI 공용)
# ---------------------------------------------------------------------------


class ExtractedConditions(BaseModel):
    """LLM(Claude·OpenAI)이 채우는 스키마. 날짜는 ISO 문자열로 받아 로컬에서 파싱한다."""

    region: str | None = Field(None, description="질문의 주 관심 지역. 예: 세종")
    compare_regions: list[str] = Field(
        default_factory=list,
        description=(
            "사용자가 둘 이상의 지역끼리 경쟁률을 나란히 비교해 달라고 요청할 때만 그 지역들"
            "(질문에 나온 순서). 비교하지 말라는 말, 이미 해 본 비교, 거주지·직장·출신·통근지, "
            "기간 비교(작년 대비), 한 지역 안 단지끼리 비교에는 비운다. "
            "비슷한 지역을 찾아 달라는 요청은 wants_similar_regions. 채우면 region은 첫 지역. "
            "예: '세종이랑 대전 신혼부부 경쟁률 비교해줘' → [세종, 대전]; "
            "'대전에 사는데 세종 신혼부부 경쟁률 더 높아?' → []; "
            "'세종이랑 대전 비교해 보고 세종으로 정했어. 세종 경쟁률 알려줘' → []"
        ),
    )
    supply_types: list[str] = Field(
        default_factory=list, description="공고 원문 표기 공급 유형. 예: 신혼부부 특별공급"
    )
    period_from: str | None = Field(None, description="관심 기간 시작 YYYY-MM-DD")
    period_to: str | None = Field(None, description="관심 기간 끝 YYYY-MM-DD")
    whole_period: bool = Field(
        False, description="'전체 기간'처럼 기간 제한 없이 모든 공고를 원하면 참"
    )
    household_situations: list[str] = Field(
        default_factory=list, description="가구 상황. 예: 배우자 육아휴직, 맞벌이"
    )
    commute_destination: str | None = Field(None, description="직장 등 통근 목적지")
    wants_childcare: bool = False
    wants_competition: bool = False
    wants_commute: bool = False
    wants_similar_regions: bool = False


SYSTEM_PROMPT = (
    "청약 공고 질문에서 검색 조건만 추출한다. 질문에 없는 값은 비워 둔다. "
    "공급 유형은 공고 원문 표기(예: '신혼부부 특별공급')로 쓴다. "
    "가구 상황은 소득·증빙 확인이 필요한 사정(육아휴직, 맞벌이 등)을 짧게 쓴다. "
    "경쟁률 비교를 원하면 wants_competition, 비슷한 지역 비교를 원하면 wants_similar_regions, "
    "통근 경로·출퇴근 추천을 원하면 wants_commute(직장 소득 언급만으로는 거짓), "
    "어린이집 등 돌봄 시설을 원하면 wants_childcare를 참으로 둔다. "
    "compare_regions는 사용자가 둘 이상의 지역끼리 경쟁률을 나란히 비교해 달라고 요청할 때만 "
    "그 지역들을 질문에 나온 순서로 쓰고, 그때 region은 첫 지역이다. 비교하지 말라는 말, 이미 "
    "해 본 비교, 거주지·직장·출신·통근지, 기간 비교(작년 대비), 한 지역 안 단지끼리 비교에는 "
    "비운다. 비슷한 지역을 찾아 달라는 요청은 compare_regions가 아니라 wants_similar_regions다. "
    "예: '세종이랑 대전 신혼부부 경쟁률 비교해줘' → [세종, 대전]; "
    "'대전에 사는데 세종 신혼부부 경쟁률 더 높아?' → []; "
    "'세종이랑 대전 비교해 보고 세종으로 정했어. 세종 경쟁률 알려줘' → []. "
    "통근 목적지는 장소 이름만 쓴다(근처·인근 같은 말은 뺀다). "
    "자격 여부는 판단하지 않는다."
)


def date_instruction(today: date) -> str:
    """상대 기간('최근 3년', '작년')을 날짜로 바꾸려면 오늘 날짜가 필요하다. 규칙 기반
    (find_period)과 같은 계산."""
    y = today.year
    return (
        f"오늘은 {today.isoformat()}이다. '최근 N년'·'지난 N년'처럼 상대 기간이면 period_from을 "
        f"(올해-N)년 이번 달 1일(예: 최근 3년 → {y - 3}-{today.month:02d}-01)로 쓴다. "
        f"'작년'은 {y - 1}-01-01 ~ {y - 1}-12-31, '작년부터'는 period_from {y - 1}-01-01만, "
        f"'올해'는 period_from {y}-01-01, "
        "'2023~2025'는 2023-01-01 ~ 2025-12-31로 쓴다. '전체 기간'·'모든 기간'이면 "
        "whole_period를 참으로 두고 날짜는 비운다. 기간 말이 없으면 모두 비운다."
    )


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 추출 결과 출처 (호출별, 공유 상태 없음)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExtractionOutcome:
    """추출 한 건의 결과 출처. reason은 대체 경로로 간 이유(질문 원문은 담지 않는다).

    reason 값: refusal / incomplete:<사유> / no_output / parse_error / timeout /
    connection_error / rate_limited / server_error / busy
    """

    source: Literal["llm", "fallback"]
    reason: str | None = None
    attempts: int = 1


class ExtractorFellBack(Exception):  # error_type으로 그대로 보이는 이름
    """LLM 추출이 실패해 규칙 기반 결과로 대체했다(extract_or_raise 전용).

    그래프의 call_tool은 예외 클래스 이름을 tools_called.error_type에 남기므로, 사유별
    하위 클래스(ExtractorTimeout 등)로 던져 "condition_extractor ok=False error_type=..."이
    되게 한다. 대체 결과(conditions)와 outcome을 함께 싣는다. 메시지에 질문 원문은 없다.
    """

    def __init__(self, conditions: QueryConditions, outcome: ExtractionOutcome) -> None:
        super().__init__(f"fallback reason={outcome.reason} attempts={outcome.attempts}")
        self.conditions = conditions
        self.outcome = outcome


class ExtractorRefusal(ExtractorFellBack):
    pass


class ExtractorIncomplete(ExtractorFellBack):
    pass


class ExtractorNoOutput(ExtractorFellBack):
    pass


class ExtractorParseError(ExtractorFellBack):
    pass


class ExtractorTimeout(ExtractorFellBack):
    pass


class ExtractorConnectionError(ExtractorFellBack):
    pass


class ExtractorRateLimited(ExtractorFellBack):
    pass


class ExtractorServerError(ExtractorFellBack):
    pass


class ExtractorBusy(ExtractorFellBack):
    pass


_FELL_BACK_BY_REASON: dict[str, type[ExtractorFellBack]] = {
    "refusal": ExtractorRefusal,
    "incomplete": ExtractorIncomplete,
    "no_output": ExtractorNoOutput,
    "parse_error": ExtractorParseError,
    "timeout": ExtractorTimeout,
    "connection_error": ExtractorConnectionError,
    "rate_limited": ExtractorRateLimited,
    "server_error": ExtractorServerError,
    "busy": ExtractorBusy,
}


def fell_back_error(conditions: QueryConditions, outcome: ExtractionOutcome) -> ExtractorFellBack:
    """outcome.reason("incomplete:max_output_tokens" 등)에 맞는 예외 객체."""
    family = (outcome.reason or "").split(":", 1)[0]
    return _FELL_BACK_BY_REASON.get(family, ExtractorFellBack)(conditions, outcome)


def _raise_on_fallback(result: tuple[QueryConditions, ExtractionOutcome]) -> QueryConditions:
    conditions, outcome = result
    if outcome.source == "fallback":
        raise fell_back_error(conditions, outcome)
    return conditions


def reporting_extract(extractor: ConditionExtractor) -> Callable[[str], QueryConditions]:
    """대체 경로를 예외로 드러내는 추출 함수. 없으면(규칙 기반·가짜 구현) 그냥 extract.

    그래프(agent/graph.py `_extract_conditions`)가 이 함수로 추출 함수를 고른다. 그래서 LLM
    거절·타임아웃·파싱 실패가 tools_called에 ok=False, error_type="ExtractorTimeout" 등으로
    남고, 그래프는 규칙 기반으로 계속 진행한다.
    """
    return getattr(extractor, "extract_or_raise", extractor.extract)


# ---------------------------------------------------------------------------
# Claude 구조화 출력
# ---------------------------------------------------------------------------


class ClaudeExtractor:
    """Anthropic SDK `messages.parse`로 조건을 뽑는다. 클라이언트는 주입받는다.

    거절(stop_reason == "refusal")이나 파싱 실패면 규칙 기반 결과를 돌려준다.
    extract_with_outcome / extract_or_raise로 대체 여부를 호출별로 알 수 있다.
    질문 원문 외의 정보(키·내부 설정)는 보내지 않는다.
    """

    def __init__(
        self,
        client: Any,
        fallback: ConditionExtractor | None = None,
        *,
        model: str = CLAUDE_MODEL,
    ) -> None:
        self._client = client
        self._fallback = fallback or RuleBasedExtractor()
        self.model = model

    def extract(self, question: str) -> QueryConditions:
        return self.extract_with_outcome(question)[0]

    def extract_or_raise(self, question: str) -> QueryConditions:
        return _raise_on_fallback(self.extract_with_outcome(question))

    def extract_with_outcome(self, question: str) -> tuple[QueryConditions, ExtractionOutcome]:
        response = self._client.messages.parse(
            model=self.model,
            max_tokens=16000,
            output_config={"effort": "low"},
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": question}],
            output_format=ExtractedConditions,
        )
        if response.stop_reason == "refusal" or response.parsed_output is None:
            reason = "refusal" if response.stop_reason == "refusal" else "no_output"
            return self._fallback.extract(question), ExtractionOutcome("fallback", reason)
        return to_conditions(response.parsed_output), ExtractionOutcome("llm")


# ---------------------------------------------------------------------------
# OpenAI 구조화 출력 (Responses API)
# ---------------------------------------------------------------------------


class _WallClockTimeout(Exception):
    """시도 하나가 벽시계 마감을 넘겼다(내부 신호)."""


class _Busy(Exception):
    """마감을 넘긴 뒤에도 끝나지 않은 시도가 max_inflight개라 새 시도를 띄우지 않는다."""


class OpenAIExtractor:
    """OpenAI Responses API 구조화 출력으로 조건을 뽑는다. 클라이언트는 주입받는다.

    - `responses.parse(text_format=ExtractedConditions, parse_as=None)`: text_format이 요청에
      strict JSON 스키마를 싣고, parse_as=None이라 SDK는 파싱하지 않는다. 파싱은 여기서 한다.
      SDK 파싱 단계에서 예외가 나면 응답(usage·status)을 잃어 비용 기록과 실패 사유가
      사라지기 때문이다(openai/lib/_response_resources.py 확인).
    - 거절·미완료(max_output_tokens 등)·출력 없음·스키마 불일치 → 규칙 기반 결과 + 사유.
    - 일시적 오류(타임아웃·연결·429·5xx) → 남은 시간 안에서만 최대 max_retries번 재시도,
      그래도 실패하면 규칙 기반 결과.
    - 마감(timeout_s)은 벽시계 기준 전체 시간이다. SDK `timeout=`(httpx2.Timeout)은 connect·
      read·write·pool 단계별 한도라서, 바이트가 조금씩 계속 오면 전체 시간은 그보다 길어질 수
      있다. SDK(openai 3.63, httpx2 2.17)에는 전체 시간 옵션이 없다(_base_client.py·
      httpx2/_config.py 확인). 그래서 시도마다 전용 스레드에서 SDK를 부르고
      `future.result(timeout=남은 시간)`으로 기다린다. 마감을 넘긴 시도는 버리고 곧바로
      규칙 기반으로 돌아간다(파이썬 스레드는 강제로 멈출 수 없어 그 요청은 SDK 단계별
      타임아웃까지 뒤에서 돌다 끝난다. 끝나면 사용량은 error_type="DeadlineExceeded"로
      기록된다 — 늦게 끝나도 과금되기 때문). 버려진 시도가 max_inflight개 쌓이면 새 시도를
      띄우지 않고 reason="busy"로 대체한다.
      그래프의 extractor_timeout_s(4.0초) 안에 규칙 기반 대체까지 끝나도록 timeout_s 기본값은
      3.5초다. 클라이언트는 max_retries=0으로 만들어 SDK 자체 재시도가 마감을 넘기지 않게
      한다(llm.settings.build_extractor).
    - 결정적 오류(401·403·404·400 등 설정·요청 문제) → 예외를 그대로 던진다. 그래프가
      tools_called에 error_type을 남기고 규칙 기반으로 계속 진행한다.
    - 대체 여부는 호출별로 돌려준다(공유 상태 없음, 동시 호출 안전):
        extract()              → QueryConditions (Protocol, 대체여도 예외 없음)
        extract_with_outcome() → (QueryConditions, ExtractionOutcome)
        extract_or_raise()     → LLM 성공이면 QueryConditions, 대체면 ExtractorFellBack 하위
                                 예외(대체 결과·outcome 포함). 그래프 연결은 reporting_extract.
      outcomes(Counter)는 누적 집계일 뿐이다(잠금으로 보호).
    - instructions = SYSTEM_PROMPT + 오늘 날짜(date_instruction). 날짜가 없으면 모델이
      '최근 3년'을 비워 둔다(실측). 규칙 기반 _find_period와 같은 기준으로 계산하게 한다.
    - temperature는 보내지 않는다(추론 모델은 지원 여부가 모델마다 달라 SDK 타입에 보장이 없다).
    - 로그·사용량 기록에 질문 원문을 남기지 않는다.
    """

    provider = "openai"

    def __init__(
        self,
        client: Any,
        *,
        model: str,
        reasoning_effort: str | None = "low",
        timeout_s: float = 3.5,
        max_retries: int = 1,
        max_output_tokens: int = 1024,
        min_attempt_s: float = 0.5,
        max_inflight: int = 16,
        fallback: ConditionExtractor | None = None,
        meter: UsageMeter | None = None,
        today: Callable[[], date] = date.today,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if timeout_s <= 0 or max_retries < 0 or max_output_tokens <= 0 or max_inflight <= 0:
            raise ValueError(
                "timeout_s·max_output_tokens·max_inflight는 양수, max_retries는 0 이상"
            )
        self._client = client
        self.model = model
        self.reasoning_effort = reasoning_effort
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self.max_output_tokens = max_output_tokens
        self.min_attempt_s = min_attempt_s
        self.max_inflight = max_inflight
        self._fallback = fallback or RuleBasedExtractor()
        self._meter = meter
        self._today = today
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._inflight = 0
        self._pool = ThreadPoolExecutor(max_workers=max_inflight, thread_name_prefix="openai-ext")
        self.outcomes: Counter[str] = Counter()  # "llm" 또는 "fallback:<사유>" 별 누적 건수

    @property
    def inflight(self) -> int:
        """아직 끝나지 않은 시도 수(마감을 넘겨 버려진 시도 포함)."""
        with self._lock:
            return self._inflight

    def extract(self, question: str) -> QueryConditions:
        return self.extract_with_outcome(question)[0]

    def extract_or_raise(self, question: str) -> QueryConditions:
        return _raise_on_fallback(self.extract_with_outcome(question))

    def extract_with_outcome(self, question: str) -> tuple[QueryConditions, ExtractionOutcome]:
        from housing_rag.llm.openai_errors import TRANSIENT, classify, retry_after_seconds

        deadline = self._clock() + self.timeout_s
        attempt = 0
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                return self._fall_back(question, "timeout", attempt)
            attempt += 1
            started = self._clock()
            try:
                response = self._call_with_deadline(self._request(question, remaining), remaining)
            except _Busy:
                return self._fall_back(question, "busy", attempt - 1)
            except _WallClockTimeout:
                return self._fall_back(question, "timeout", attempt)
            except Exception as exc:
                kind = classify(exc)
                self._record(started, None, error_type=type(exc).__name__)
                if kind is None or kind == "fatal":
                    raise
                if kind in TRANSIENT and attempt <= self.max_retries:
                    wait = max(0.2 * 2 ** (attempt - 1), retry_after_seconds(exc) or 0.0)
                    if self._clock() + wait + self.min_attempt_s < deadline:
                        self._sleep(wait)
                        continue
                return self._fall_back(question, kind, attempt)

            self._record(started, response)
            parsed, reason = _read_parsed(response)
            if parsed is None:
                return self._fall_back(question, reason or "no_output", attempt)
            outcome = ExtractionOutcome("llm", None, attempt)
            self._note(outcome)
            return to_conditions(parsed), outcome

    def _call_with_deadline(self, request: dict[str, Any], remaining: float) -> Any:
        """SDK 호출을 전용 스레드에서 돌리고 벽시계 remaining초까지만 기다린다."""
        with self._lock:
            if self._inflight >= self.max_inflight:
                raise _Busy
            self._inflight += 1
        started = self._clock()
        try:
            future = self._pool.submit(self._client.responses.parse, **request)
        except BaseException:
            self._release()
            raise
        future.add_done_callback(lambda _f: self._release())
        try:
            return future.result(timeout=remaining)
        except FutureTimeoutError:
            # 늦게 끝나도 과금된다: 끝나는 시점에 사용량을 기록한다(결과는 쓰지 않는다).
            future.add_done_callback(lambda f: self._record_abandoned(f, started))
            raise _WallClockTimeout from None

    def _release(self) -> None:
        with self._lock:
            self._inflight -= 1

    def _record_abandoned(self, future: Future, started: float) -> None:
        exc = future.exception()
        if exc is not None:
            self._record(started, None, error_type=type(exc).__name__)
        else:
            self._record(started, future.result(), error_type="DeadlineExceeded")

    def _request(self, question: str, remaining: float) -> dict[str, Any]:
        request: dict[str, Any] = {
            "model": self.model,
            "instructions": f"{SYSTEM_PROMPT} {date_instruction(self._today())}",
            "input": question,
            "text_format": ExtractedConditions,
            "parse_as": None,
            "max_output_tokens": self.max_output_tokens,
            "store": False,
            # 단계별(httpx) 한도. 전체 시간은 _call_with_deadline이 지킨다.
            "timeout": remaining,
        }
        if self.reasoning_effort:
            request["reasoning"] = {"effort": self.reasoning_effort}
        return request

    def _fall_back(
        self, question: str, reason: str, attempts: int
    ) -> tuple[QueryConditions, ExtractionOutcome]:
        outcome = ExtractionOutcome("fallback", reason, attempts)
        self._note(outcome)
        _log.warning("조건 추출 LLM 대체 경로: reason=%s attempts=%d", reason, attempts)
        conditions = self._fallback.extract(question)
        # 대체 경로에서 카드가 빠졌을 때 원인을 가릴 수 있게 추출 결과 플래그만 남긴다
        # (질문 원문·지역 이름·가구 조건은 남기지 않는다).
        _log.info(
            "규칙 기반 조건: wants_competition=%s supply_types=%d region=%s period=%s "
            "wants_commute=%s compare_regions=%d",
            conditions.wants_competition,
            len(conditions.supply_types),
            conditions.region is not None,
            conditions.period_from is not None or conditions.period_to is not None,
            conditions.wants_commute,
            len(conditions.compare_regions),
        )
        return conditions, outcome

    def _note(self, outcome: ExtractionOutcome) -> None:
        key = "llm" if outcome.source == "llm" else f"fallback:{outcome.reason}"
        with self._lock:
            self.outcomes[key] += 1

    def _record(self, started: float, response: Any, error_type: str | None = None) -> None:
        if self._meter is None:
            return
        from housing_rag.llm.usage import response_usage_tokens

        tokens = response_usage_tokens(getattr(response, "usage", None))
        self._meter.record(
            provider=self.provider,
            model=self.model,
            operation="extract",
            latency_ms=(self._clock() - started) * 1000,
            ok=error_type is None,
            error_type=error_type,
            response_model=getattr(response, "model", None),
            **tokens,
        )


def _read_parsed(response: Any) -> tuple[ExtractedConditions | None, str | None]:
    """최종 답변 메시지의 JSON을 스키마로 검증한다. 실패하면 (None, 사유).

    거절은 미완료(incomplete)보다 먼저 본다. 최종 메시지 고르기는 llm.openai_responses.final_text
    (SDK parse_text와 같은 규칙: 단계가 명시됐는데 final_answer가 아니면 결과가 아니다).
    """
    text, refused = final_text(response)
    if refused:
        return None, "refusal"
    if getattr(response, "status", None) == "incomplete":
        detail = getattr(getattr(response, "incomplete_details", None), "reason", None)
        return None, f"incomplete:{detail or 'unknown'}"
    if text is None:
        return None, "no_output"
    try:
        return ExtractedConditions.model_validate_json(text), None
    except ValidationError:
        return None, "parse_error"


def _llm_compare_regions(
    candidates: list[str], region: str | None, *, wants_competition: bool, wants_similar: bool
) -> tuple[str, ...]:
    """LLM이 낸 비교 지역만 쓴다(질문 원문으로 규칙 보충하지 않는다). LLM 주 지역은 바꾸지 않는다.

    표준화·시도 키 중복 제거·2곳 미만이면 비움(compare_regions_for). 주 지역(region)이 있으면 그
    지역을 맨 앞에 LLM 표기 그대로 둔다(같은 시도 키 자리를 대신하고 나머지 순서는 유지). 주
    지역이 비교 지역에 없으면 서로 모순인 출력이므로 비교하지 않는다(단일 지역 질문으로).
    """
    compare = compare_regions_for(
        candidates, wants_competition=wants_competition, wants_similar_regions=wants_similar
    )
    if not compare or region is None:
        return compare
    key = competition_region(region)
    for i, name in enumerate(compare):
        if competition_region(name) == key:
            return (region, *compare[:i], *compare[i + 1 :])
    return ()


def to_conditions(parsed: ExtractedConditions) -> QueryConditions:
    """LLM 출력을 규칙 기반과 같은 표준 표기로 맞춘다(지역 별칭·원문 공급 유형).

    비교 지역은 LLM 값만 쓰고(_llm_compare_regions), region은 LLM 값 그대로다. 비교 지역이 있으면
    region이 첫 비교 지역이다(LLM이 region을 비웠으면 첫 비교 지역으로 채운다).
    """
    wants_competition = parsed.wants_competition or parsed.wants_similar_regions
    region = canonical_region(parsed.region)
    compare = _llm_compare_regions(
        parsed.compare_regions,
        region,
        wants_competition=wants_competition,
        wants_similar=parsed.wants_similar_regions,
    )
    return QueryConditions(
        region=compare[0] if compare else region,
        supply_types=canonical_supply_types(parsed.supply_types),
        period_from=WHOLE_HISTORY if parsed.whole_period else _parse_date(parsed.period_from),
        period_to=_parse_date(parsed.period_to),
        household_situations=tuple(parsed.household_situations),
        commute_destination=parsed.commute_destination or None,
        wants_childcare=parsed.wants_childcare,
        wants_competition=wants_competition,
        wants_commute=parsed.wants_commute or bool(parsed.commute_destination),
        wants_similar_regions=parsed.wants_similar_regions,
        compare_regions=compare,
    )


def apply_overrides(
    conditions: QueryConditions, overrides: dict[str, Any] | None
) -> QueryConditions:
    """API 요청의 overrides(값이 None이 아닌 항목)로 추출 결과를 덮어쓴다."""
    if not overrides:
        return conditions
    changes: dict[str, Any] = {}
    for key, value in overrides.items():
        if value is None or not hasattr(conditions, key):
            continue
        changes[key] = tuple(value) if isinstance(value, list) else value
    if "region" in changes:
        changes["region"] = canonical_region(changes["region"])
    if "supply_types" in changes:
        changes["supply_types"] = canonical_supply_types(changes["supply_types"])
    # 추출기와 같은 불변식: 통근지가 있으면 통근 분기, 유사 지역 비교는 경쟁률 비교를 뜻한다.
    if changes.get("commute_destination"):
        changes.setdefault("wants_commute", True)
    if changes.get("wants_similar_regions"):
        changes.setdefault("wants_competition", True)
    merged = replace(conditions, **changes)
    # 비교 지역은 경쟁률 비교일 때만, 표준화해서 둔다. 지역(region)만 고쳤으면 그 지역 하나로
    # 비교한다(예전 비교 지역을 남기면 고친 지역이 무시된다).
    if "compare_regions" in changes or "region" in changes:
        candidates = changes.get("compare_regions", () if "region" in changes else None)
        compare = compare_regions_for(
            candidates if candidates is not None else merged.compare_regions,
            wants_competition=merged.wants_competition,
            wants_similar_regions=merged.wants_similar_regions,
        )
        merged = replace(merged, compare_regions=compare)
        # 계약: 비교 지역이 있으면 region은 첫 비교 지역이다(region을 함께 줘도 맞춘다).
        if compare:
            merged = replace(merged, region=compare[0])
    elif merged.compare_regions and (merged.wants_similar_regions or not merged.wants_competition):
        merged = replace(merged, compare_regions=())
    return merged
