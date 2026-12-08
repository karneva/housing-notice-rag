"""운영 조립 루트(composition root): 환경 변수 → 도구 구현 → AskGraph → FastAPI 앱.

배포(Vercel, api/index.py)와 로컬 실행(uvicorn)이 같은 함수를 쓴다.

    app = create_serving_app()          # .env + 환경 변수. 네트워크 접속 없음
    uvicorn housing_rag.composition:create_serving_app --factory

도구 구성 (데이터 소스 mode)
- postgres: DB 주소가 있을 때.
    NoticeEvidenceTool  store.retrieval.HybridNoticeSearch (게시본 하이브리드 검색)
    CompetitionTool     analytics.tools.CompetitionService + PostgreSQL 공고 요약·지역 지표
    DataVersionTool     store.repository.PublishedDataVersion
    CommuteTool         NEO4J_URI가 있으면 Neo4j 직행 경로(analytics), 없으면 '설정 없음' 도구.
                        어느 쪽이든 실패는 통근 카드만 temporary_failure가 된다(계획서 데모 기준).
- demo: DB 주소가 없을 때. mcp.toolset.demo_toolset(가짜 근거 + 메모리 분석 서비스).
  시작 로그에 mode=demo로 남고(VERCEL_ENV=production이면 ERROR), 응답 헤더 X-Data-Source: demo.

DB 주소 고르기 (HOUSING_RAG_DATABASE)
- auto(기본): NEON_DATABASE_URL(서비스용 풀링 주소) → 없으면 DATABASE_URL(로컬 docker)
- neon / local: 그 주소만 쓴다. 로컬 .env에는 둘 다 있으므로 로컬 DB로 돌릴 때는 local.
- NEON_DIRECT_URL(직접 연결)은 적재·DDL·인덱스용이라 서비스에서는 쓰지 않는다.

연결 풀 (서버리스용)
- psycopg_pool.ConnectionPool, min_size=0 · 작은 max_size · 짧은 max_idle. 함수 인스턴스가
  잠들었다 깨면 끊긴 연결이 남을 수 있어 빌려줄 때 확인(check_connection)한다.
- Neon 풀러(PgBouncer, transaction 모드)는 프로토콜 수준 prepared statement를 지원하므로
  psycopg 기본값(prepare_threshold=5)을 둔다. PG_PREPARE_THRESHOLD=none으로 끌 수 있다.
- autocommit 연결이다. 검색은 conn.transaction() 안에서 SET LOCAL을 쓴다(트랜잭션 풀링 안전).
- 풀 대기(PG_POOL_TIMEOUT_S, 기본 2초)는 도구 타임아웃보다 짧다 → 카드에 원인(PoolTimeout)이 남는다.
  연결을 못 만들면 PG_RETRY_AFTER_S(기본 5초) 동안 빌리기를 바로 DatabaseCoolingDown으로 끝낸다.

임베딩 (postgres mode)
- 키가 없어 hashing으로 떨어지면 근거 카드를 실패시킨다(해시 벡터로 실제 청크를 검색하지 않는다).
  테스트·실험에서만 ALLOW_HASHING_EMBEDDER=1로 허용한다. 시작 로그에 ERROR로 남는다.
- schema_meta의 embedding_dim과 임베딩 출처(embedding_provider·embedding_model, 적재·게시 쪽이
  store.repository.set_embedding_identity로 기록)를 서빙 임베더와 비교해, 다른 공간이면
  EmbeddingDimMismatch / EmbeddingModelMismatch로 근거 카드를 거절한다. 같은 공개 모델의
  local ↔ openai_compatible만 같은 공간으로 본다(store.schema.same_embedding_space).
  출처 기록이 없는 옛 DB는 차원만 비교하고 경고를 남긴다.

지연 생성과 캐시
- import와 create_serving_app()은 네트워크에 접속하지 않는다. 그래프는 첫 요청 때
  api.app.create_app이 한 번 만들고(프로세스 단위 캐시), 그때 풀을 연다.
- 임베더·검색기는 첫 검색 때 만든다. 만들다 실패하면 그 카드만 실패하고 다음 요청에서 다시 시도한다.

첫 검색 (콜드 스타트, 2026-12-05 배포 사이트 실측)
- 새 인스턴스의 첫 질문에서 공고 근거가 3초 도구 제한에 걸렸다. 질의 임베딩이 3.72초 걸렸고(웜은
  0.3초), Neon compute가 막 깨어난 뒤의 빈 캐시 검색은 0.85초였다(웜은 0.15초).
- 질의 임베딩은 HedgedEmbedder로 마감(EMBEDDING_DEADLINE_S, 기본 2초)을 두고, 첫 요청이
  EMBEDDING_HEDGE_AFTER_S(기본 0.8초) 안에 답하지 않으면 하나를 더 보내 먼저 온 답을 쓴다.
- 공고 근거 도구가 차가우면(LazyEvidenceTool.cold: 이 인스턴스의 첫 검색이거나
  EVIDENCE_COLD_AFTER_IDLE_S 동안 성공한 검색이 없음) 그 분기만 남은 요청 예산 안에서 제한 시간을
  늘린다(AGENT_EVIDENCE_COLD_TIMEOUT_S, agent.graph.AgentSettings).
- 차가운 도구는 요청이 시작될 때 뒤 스레드에서 데운다(조건 추출 LLM 호출과 겹친다): 검색기 만들기
  (풀 연결, schema_meta 확인) + 고정 질의 검색 한 번(EVIDENCE_WARMUP_SEARCH, 임베딩 연결과
  인덱스 상위 페이지). 데우기 실패는 로그만 남고, 검색은 데우기 검색을 기다리지 않는다. 공고 근거
  분기는 모든 질문에서 돌므로(agent.graph.route_branches) 요청 시작에 데워도 헛일이 아니다. 데우기가
  성공하면 cold_after_idle_s 동안 다시 데우지 않는다(검색이 계속 실패해도).
- 쉰 시간은 벽시계(time.time)로 잰다. 얼려진 서버리스 인스턴스에서 time.monotonic이 흐르지 않을
  수 있다.
- 주기적으로 깨우는 핑은 두지 않는다: Neon Free compute 시간 한도를 빨리 쓰고, 질문마다 다른
  인덱스 페이지의 빈 캐시는 핑으로 없어지지 않는다.

운영 장치 (api.ops, store.ops)
- 하루 LLM 비용 상한(DAILY_LLM_BUDGET_USD, 기본 3.00, 0·off = 끔), 인스턴스 사이에 나누는 호출
  횟수 제한(RATE_LIMIT_PER_MINUTE, FEEDBACK_RATE_LIMIT_PER_MINUTE), 답변 의견, 데이터 범위.
- postgres mode: 운영 테이블은 같은 DB에 두고 작은 별도 풀(최대 2연결)로 쓴다. 테이블은 첫 사용 때
  store.ops.apply_ops_migrations가 만든다(게시도 같은 함수를 부른다).
- demo mode: DB가 없으므로 인스턴스 메모리(MemoryOpsStore)에 둔다(인스턴스 사이에 나뉘지 않는다).
- /api/health는 DB에 묻지 않는다: 비용 상한은 마지막으로 본 상태(under/over/unknown, 금액 없음),
  데이터 범위는 캐시에 있을 때만 싣는다. 헬스 체크가 Neon을 깨우지 않게 하려는 것이다.

비밀값
- DB 주소·키는 로그·응답·repr에 나오지 않는다. 오류 문장은 redact_secrets로 지운 뒤에만 남긴다
  (postgresql://user:pw@host → postgresql://***@host).
- 질문 원문은 이 모듈에서 다루지 않는다(로그는 api.app의 화이트리스트 로그만).
"""

from __future__ import annotations

import atexit
import logging
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any, Literal

from housing_rag.domain import (
    Citation,
    CommuteResult,
    CommuteTool,
    CompetitionResult,
    CompetitionTool,
    DataVersionTool,
    EvidenceQuery,
    NoticeEvidenceTool,
    QueryConditions,
    ToolNeedsInfo,
    search_evidence_batch,
)
from housing_rag.store.schema import (
    META_EMBEDDING_DIM,
    META_EMBEDDING_MODEL,
    META_EMBEDDING_PROVIDER,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

    from housing_rag.agent.graph import AgentSettings, AskGraph
    from housing_rag.analytics.tools import CompetitionSettings
    from housing_rag.llm.settings import LLMSettings

logger = logging.getLogger("housing_rag.composition")

Mode = Literal["postgres", "demo"]
ConnFactory = Callable[[], AbstractContextManager[Any]]

DATABASE_CHOICE_ENV = "HOUSING_RAG_DATABASE"
_DATABASE_ENVS = {"neon": "NEON_DATABASE_URL", "local": "DATABASE_URL"}
ALLOW_HASHING_ENV = "ALLOW_HASHING_EMBEDDER"
DATA_SOURCE_HEADER = "X-Data-Source"


# ---------------------------------------------------------------------------
# 비밀값 지우기
# ---------------------------------------------------------------------------

_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s'\"]+@")
_KV_SECRET = re.compile(r"(?i)\b(password|passwd|pwd|api[_-]?key|token|secret)(\s*[=:]\s*)\S+")
_OPENAI_KEY = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")


def redact_secrets(text: str, secrets: Iterable[str] = ()) -> str:
    """URL 안 자격 증명, key=value 비밀값, OpenAI 키 형태, 그리고 주어진 비밀값 원문을 지운다."""
    out = str(text)
    for secret in secrets:
        if secret and len(secret) >= 4:
            out = out.replace(secret, "***")
    out = _URL_CREDENTIALS.sub(r"\1***@", out)
    out = _KV_SECRET.sub(r"\1\2***", out)
    return _OPENAI_KEY.sub("sk-***", out)


class RedactingFilter(logging.Filter):
    """로그 레코드의 최종 문장·트레이스백·stack_info에서 비밀값을 지운다 (라이브러리 로그 포함).

    예외 트레이스백(exc_info)은 여기서 문자열로 만들어 지운 뒤 exc_text에 넣고 exc_info를
    비운다. 그래야 어떤 Formatter도 원본 예외 문장(DB 주소 등)을 다시 꺼내 쓰지 못한다.
    """

    _formatter = logging.Formatter()

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if s)

    def filter(self, record: logging.LogRecord) -> bool:
        with suppress(Exception):
            message = record.getMessage()
            cleaned = redact_secrets(message, self._secrets)
            if cleaned != message:
                record.msg, record.args = cleaned, None
        with suppress(Exception):
            if record.exc_info:
                text = record.exc_text or self._formatter.formatException(record.exc_info)
                record.exc_text = redact_secrets(text, self._secrets)
                record.exc_info = None
            elif record.exc_text:
                record.exc_text = redact_secrets(record.exc_text, self._secrets)
        with suppress(Exception):
            if record.stack_info:
                record.stack_info = redact_secrets(record.stack_info, self._secrets)
        return True


SECRET_ENV_NAMES = (
    "NEON_DATABASE_URL",
    "NEON_DIRECT_URL",
    "DATABASE_URL",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "UPSTAGE_API_KEY",
    "NEO4J_PASSWORD",
    "DATA_GO_KR_SERVICE_KEY",
)


def secret_values(env: Mapping[str, str]) -> tuple[str, ...]:
    """로그에서 원문 그대로 지울 비밀값들 (환경 변수 값)."""
    return tuple(v.strip() for n in SECRET_ENV_NAMES if (v := env.get(n)) and v.strip())


def _handlers_to_guard() -> list[logging.Handler]:
    """루트와, 이미 핸들러를 가진 모든 로거(uvicorn.error처럼 propagate=False인 것 포함)."""
    handlers = list(logging.getLogger().handlers)
    for candidate in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(candidate, logging.Logger):
            handlers.extend(candidate.handlers)
    return handlers


def guard_log_handlers(env: Mapping[str, str] | None = None) -> None:
    """지금 있는 모든 로그 핸들러에 비밀값 필터(RedactingFilter)를 단다. 이미 단 핸들러는 건너뛴다.

    루트뿐 아니라 propagate=False인 로거(uvicorn.error 등)의 핸들러에도 단다. 로그 수준·형식은
    건드리지 않는다(MCP 서버처럼 스스로 로깅을 설정하는 진입점도 그대로 쓴다).
    env: 원문으로 지울 비밀값을 읽을 곳 (기본 os.environ).
    """
    import os

    redactor = RedactingFilter(secret_values(os.environ if env is None else env))
    for handler in _handlers_to_guard():
        if not any(isinstance(f, RedactingFilter) for f in handler.filters):
            handler.addFilter(redactor)


def configure_logging(env: Mapping[str, str] | None = None) -> None:
    """서버리스 진입점용: 루트 핸들러가 없으면 만들고, 지금 있는 모든 핸들러에 비밀값 필터를 단다.

    루트뿐 아니라 propagate=False인 로거(uvicorn.error·uvicorn.access 등)의 핸들러에도 단다.
    이 함수를 부른 뒤에 새로 붙는 핸들러는 다시 부르면 덮인다(이미 단 핸들러는 건너뛴다).
    housing_rag.* 로그는 INFO, 나머지 라이브러리는 WARNING 이상만 남긴다.
    env: 원문으로 지울 비밀값을 읽을 곳 (기본 os.environ).
    """
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    logging.getLogger("housing_rag").setLevel(logging.INFO)
    guard_log_handlers(env)


# ---------------------------------------------------------------------------
# 설정
# ---------------------------------------------------------------------------


class ServingConfigError(ValueError):
    """서빙 설정이 잘못됐다 (메시지에 비밀값 없음)."""


def _text(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def _parse_number(name: str, raw: str, kind: type[int] | type[float]) -> Any:
    # 값은 메시지에 넣지 않는다 (비밀값이 잘못 들어간 경우 대비). 변수 이름만.
    try:
        return kind(raw)
    except ValueError:
        what = "정수" if kind is int else "숫자"
        raise ServingConfigError(f"{name}는 {what}여야 합니다") from None


def _int_env(env: Mapping[str, str], name: str, default: int, *, minimum: int = 0) -> int:
    raw = _text(env, name)
    value = _parse_number(name, raw, int) if raw else default
    if value < minimum:
        raise ServingConfigError(f"{name}는 {minimum} 이상이어야 합니다")
    return value


def _float_env(env: Mapping[str, str], name: str, default: float) -> float:
    raw = _text(env, name)
    value = _parse_number(name, raw, float) if raw else default
    if not value > 0 or value == float("inf"):  # nan·inf도 거절
        raise ServingConfigError(f"{name}는 0보다 큰 유한한 값이어야 합니다")
    return value


def _budget_env(env: Mapping[str, str], name: str, default: float) -> float:
    """비용 상한(USD). 비우면 default, 0·off·none·disabled는 0(끔). 음수·nan·inf는 설정 오류."""
    raw = _text(env, name).lower()
    if raw in ("off", "none", "disabled"):
        return 0.0
    value = _parse_number(name, raw, float) if raw else default
    if not (value >= 0) or value == float("inf"):
        raise ServingConfigError(f"{name}는 0 이상의 유한한 값이어야 합니다 (0·off = 끔)")
    return value


DEFAULT_DAILY_LLM_BUDGET_USD = 3.0


def _flag_env(env: Mapping[str, str], name: str) -> bool:
    return _text(env, name).lower() in ("1", "true", "yes", "on")


def _prepare_threshold(env: Mapping[str, str]) -> int | None:
    raw = _text(env, "PG_PREPARE_THRESHOLD").lower()
    if raw in ("none", "off", "disable", "disabled"):
        return None
    return _int_env(env, "PG_PREPARE_THRESHOLD", 5)


def _pool_timeout(env: Mapping[str, str], tool_timeout_s: float) -> float:
    """풀 대기 시간은 도구 타임아웃보다 확실히 짧아야 카드에 원인(PoolTimeout)이 남는다.

    비우면 min(2초, 도구 타임아웃의 70%). 명시한 값이 도구 타임아웃 이상이면 설정 오류.
    """
    if not _text(env, "PG_POOL_TIMEOUT_S"):
        return min(DEFAULT_POOL_TIMEOUT_S, round(tool_timeout_s * 0.7, 3))
    value = _float_env(env, "PG_POOL_TIMEOUT_S", DEFAULT_POOL_TIMEOUT_S)
    if value >= tool_timeout_s:
        raise ServingConfigError(
            "PG_POOL_TIMEOUT_S는 AGENT_TOOL_TIMEOUT_S보다 짧아야 합니다 "
            "(같거나 길면 DB 연결 실패가 원인 없이 'timeout'으로만 보입니다)"
        )
    return value


# 질의 임베딩 마감·겹쳐 보내기 (store.embedding.HedgedEmbedder). 실측(2026-12-05): 웜 0.31~0.34초,
# 새 인스턴스 첫 호출 0.54·0.56·1.8·3.72초, 로컬 p95 2.2초. 마감 2초면 3초 도구 제한에서 DB에
# 1초(웜 0.15초, 막 깨어난 compute 0.85초)가 남는다. 0.8초는 웜 꼬리(가끔 0.47~0.85초)보다 길게
# 잡아 겹쳐 보내기가 드물게만 일어나게 한 값이다.
DEFAULT_EMBEDDING_DEADLINE_S = 2.0
DEFAULT_EMBEDDING_HEDGE_AFTER_S = 0.8
# 이만큼 성공한 검색이 없으면 다시 '차갑다'고 본다. Neon Free는 약 5분 쉬면 compute를 멈추고
# (깨우기 약 1초, 버퍼 캐시는 빈 상태로 시작), OpenAI 연결(keep-alive 5초)도 그 전에 닫힌다.
DEFAULT_EVIDENCE_COLD_AFTER_IDLE_S = 300.0


def _embedding_deadline(env: Mapping[str, str], tool_timeout_s: float) -> float:
    """질의 임베딩 마감. 도구 제한 시간보다 짧아야 DB 검색할 시간이 남는다.

    비우면 min(2초, 도구 제한 시간의 2/3). 명시한 값이 도구 제한 시간 이상이면 설정 오류.
    """
    if not _text(env, "EMBEDDING_DEADLINE_S"):
        return min(DEFAULT_EMBEDDING_DEADLINE_S, round(tool_timeout_s * 2 / 3, 3))
    value = _float_env(env, "EMBEDDING_DEADLINE_S", DEFAULT_EMBEDDING_DEADLINE_S)
    if value >= tool_timeout_s:
        raise ServingConfigError(
            "EMBEDDING_DEADLINE_S는 AGENT_TOOL_TIMEOUT_S보다 짧아야 합니다 "
            "(같거나 길면 임베딩만으로 공고 근거 제한 시간을 다 씁니다)"
        )
    return value


def _hedge_after(env: Mapping[str, str]) -> float:
    """겹쳐 보내기까지 기다릴 시간. 0·off = 끔(한 번만 보내고 마감만 지킨다)."""
    raw = _text(env, "EMBEDDING_HEDGE_AFTER_S").lower()
    if raw in ("0", "off", "none", "disabled"):
        return 0.0
    return _float_env(env, "EMBEDDING_HEDGE_AFTER_S", DEFAULT_EMBEDDING_HEDGE_AFTER_S)


def _on_flag_env(env: Mapping[str, str], name: str) -> bool:
    """기본이 켜짐인 스위치. 0·false·no·off만 끈다."""
    return _text(env, name).lower() not in ("0", "false", "no", "off")


def select_database(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """(DB 주소, 그 환경 변수 이름). 주소가 없으면 (None, None) → demo."""
    choice = _text(env, DATABASE_CHOICE_ENV).lower() or "auto"
    if choice == "auto":
        names = ["NEON_DATABASE_URL", "DATABASE_URL"]
    elif choice in _DATABASE_ENVS:
        names = [_DATABASE_ENVS[choice]]
    else:
        raise ServingConfigError(f"{DATABASE_CHOICE_ENV}: auto | neon | local 중 하나")
    for name in names:
        url = _text(env, name)
        if url:
            return url, name
    return None, None


def is_serverless(env: Mapping[str, str]) -> bool:
    """Vercel 함수 안인지 (Vercel이 VERCEL=1을 넣는다)."""
    return _text(env, "VERCEL") == "1" or bool(_text(env, "VERCEL_ENV"))


DEFAULT_POOL_TIMEOUT_S = 2.0


def _default_agent_settings() -> AgentSettings:
    # agent.graph(langgraph)는 여기서 처음 불러온다. MCP 서버처럼 그래프 없이 조립 함수만 쓰는
    # 쪽이 import만으로 langgraph를 싣지 않게 한다.
    from housing_rag.agent.graph import AgentSettings

    return AgentSettings()


def agent_settings_from_env(env: Mapping[str, str]) -> AgentSettings:
    """AGENT_* 로 그래프 타임아웃 예산을 바꾼다. 비우면 AgentSettings 기본값(4 + 3 + 1 ≤ 9초)."""
    from housing_rag.agent.graph import AgentSettings

    defaults = AgentSettings()
    return AgentSettings(
        tool_timeout_s=_float_env(env, "AGENT_TOOL_TIMEOUT_S", defaults.tool_timeout_s),
        extractor_timeout_s=_float_env(
            env, "AGENT_EXTRACTOR_TIMEOUT_S", defaults.extractor_timeout_s
        ),
        request_budget_s=_float_env(env, "AGENT_REQUEST_BUDGET_S", defaults.request_budget_s),
        budget_margin_s=defaults.budget_margin_s,
        evidence_cold_timeout_s=_float_env(
            env, "AGENT_EVIDENCE_COLD_TIMEOUT_S", defaults.evidence_cold_timeout_s
        ),
        tool_max_concurrency=_int_env(
            env, "AGENT_TOOL_MAX_CONCURRENCY", defaults.tool_max_concurrency, minimum=1
        ),
        evidence_k=defaults.evidence_k,
        answer_timeout_s=_float_env(env, "AGENT_ANSWER_TIMEOUT_S", defaults.answer_timeout_s),
        answer_max_concurrency=_int_env(
            env, "AGENT_ANSWER_MAX_CONCURRENCY", defaults.answer_max_concurrency, minimum=1
        ),
        answer_prompt_trim=_on_flag_env(env, "AGENT_ANSWER_PROMPT_TRIM"),
        answer_competition_notice_limit=_int_env(
            env,
            "AGENT_ANSWER_COMPETITION_NOTICE_LIMIT",
            defaults.answer_competition_notice_limit,
        ),
    )


def _default_competition_settings() -> CompetitionSettings:
    from housing_rag.analytics.tools import CompetitionSettings

    return CompetitionSettings()


def competition_settings_from_env(env: Mapping[str, str]) -> CompetitionSettings:
    """경쟁률 비교 정책 (analytics.tools.CompetitionSettings). 비우면 기본값.

    - COMPETITION_LOOKBACK_YEARS (기본 3, 0 = 기간 제한 없음): 질문에 기간이 없을 때 최근 N년.
    - SIMILAR_REGION_MAX_DISTANCE (기본 1.5, 'none'·'off' = 상한 없음): 유사 지역 지표 거리 상한.
    - PUBLICATION_LAG_DAYS (기본 45): 지표 기준일 + N일 < 비교 기준일인 값만 쓴다.
    """
    from housing_rag.analytics.tools import CompetitionSettings

    defaults = CompetitionSettings()
    raw_distance = _text(env, "SIMILAR_REGION_MAX_DISTANCE").lower()
    distance: float | None
    if raw_distance in ("none", "off"):
        distance = None
    else:
        distance = _float_env(
            env, "SIMILAR_REGION_MAX_DISTANCE", defaults.similar_region_max_distance or 1.5
        )
    return CompetitionSettings(
        lookback_years=_int_env(env, "COMPETITION_LOOKBACK_YEARS", defaults.lookback_years or 0),
        similar_region_max_distance=distance,
        publication_lag_days=_int_env(env, "PUBLICATION_LAG_DAYS", defaults.publication_lag_days),
        min_samples=defaults.min_samples,
        max_expansion_regions=defaults.max_expansion_regions,
    )


@dataclass(frozen=True)
class ServingConfig:
    """서빙 프로세스 설정. 비밀값 필드는 repr에 나오지 않는다(summary()가 로그용)."""

    database_url: str | None = field(default=None, repr=False)
    database_env: str | None = None  # 고른 주소의 환경 변수 이름 (로그용)
    neo4j_uri: str | None = field(default=None, repr=False)
    neo4j_user: str = field(default="neo4j", repr=False)
    neo4j_password: str = field(default="", repr=False)
    serverless: bool = False
    pool_max_size: int = 4
    pool_max_idle_s: float = 60.0
    pool_timeout_s: float = DEFAULT_POOL_TIMEOUT_S
    pool_max_waiting: int = 32
    connect_timeout_s: int = 5
    prepare_threshold: int | None = 5
    pg_retry_after_s: float = 5.0
    neo4j_timeout_s: float = 2.0
    neo4j_retry_after_s: float = 30.0
    neo4j_auth_retry_after_s: float = 300.0
    rate_limit_per_minute: int = 10
    feedback_rate_limit_per_minute: int = 20
    # 하루(Asia/Seoul) LLM 추정 비용 상한(USD). 0 = 끔. api.ops.DailyBudget
    daily_llm_budget_usd: float = DEFAULT_DAILY_LLM_BUDGET_USD
    # 운영 장치의 DB 호출 한도(초). 넘으면 비용 상한은 카드만(fail-closed), 호출 제한은 메모리만.
    ops_timeout_s: float = 3.0
    # postgres mode에서 HashingEmbedder(키 없는 기본값)를 허용할지. 테스트·로컬 실험 전용.
    allow_hashing_embedder: bool = False
    # 질의 임베딩 마감과 겹쳐 보내기(0 = 끔). 위 DEFAULT_* 설명 참고.
    embedding_deadline_s: float = DEFAULT_EMBEDDING_DEADLINE_S
    embedding_hedge_after_s: float = DEFAULT_EMBEDDING_HEDGE_AFTER_S
    # 공고 근거 도구가 다시 '차가워지는' 무검색 시간, 데우기 때 고정 질의 검색을 할지.
    evidence_cold_after_idle_s: float = DEFAULT_EVIDENCE_COLD_AFTER_IDLE_S
    evidence_warmup_search: bool = True
    agent: AgentSettings = field(default_factory=_default_agent_settings)
    competition: CompetitionSettings = field(default_factory=_default_competition_settings)

    @property
    def mode(self) -> Mode:
        return "postgres" if self.database_url else "demo"

    @property
    def pooled(self) -> bool:
        """Neon 풀링 주소(호스트에 -pooler)인지. 호스트는 로그에 남기지 않는다."""
        return bool(self.database_url) and "-pooler." in (self.database_url or "")

    def secrets(self) -> tuple[str, ...]:
        return tuple(s for s in (self.database_url, self.neo4j_password) if s)

    def __repr__(self) -> str:  # 주소·비밀번호는 설정 여부만 보인다
        return f"ServingConfig({self.summary()})"

    __str__ = __repr__

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> ServingConfig:
        url, url_env = select_database(env)
        agent = agent_settings_from_env(env)
        return cls(
            database_url=url,
            database_env=url_env,
            neo4j_uri=_text(env, "NEO4J_URI") or None,
            neo4j_user=_text(env, "NEO4J_USER") or "neo4j",
            neo4j_password=env.get("NEO4J_PASSWORD") or "",
            serverless=is_serverless(env),
            pool_max_size=_int_env(env, "PG_POOL_MAX_SIZE", 4, minimum=1),
            pool_max_idle_s=_float_env(env, "PG_POOL_MAX_IDLE_S", 60.0),
            pool_timeout_s=_pool_timeout(env, agent.tool_timeout_s),
            pool_max_waiting=_int_env(env, "PG_POOL_MAX_WAITING", 32),
            connect_timeout_s=_int_env(env, "PG_CONNECT_TIMEOUT_S", 5, minimum=1),
            prepare_threshold=_prepare_threshold(env),
            pg_retry_after_s=_float_env(env, "PG_RETRY_AFTER_S", 5.0),
            neo4j_timeout_s=_float_env(env, "NEO4J_TIMEOUT_S", 2.0),
            neo4j_retry_after_s=_float_env(env, "NEO4J_RETRY_AFTER_S", 30.0),
            neo4j_auth_retry_after_s=_float_env(env, "NEO4J_AUTH_RETRY_AFTER_S", 300.0),
            rate_limit_per_minute=_int_env(env, "RATE_LIMIT_PER_MINUTE", 10, minimum=1),
            feedback_rate_limit_per_minute=_int_env(
                env, "FEEDBACK_RATE_LIMIT_PER_MINUTE", 20, minimum=1
            ),
            daily_llm_budget_usd=_budget_env(
                env, "DAILY_LLM_BUDGET_USD", DEFAULT_DAILY_LLM_BUDGET_USD
            ),
            ops_timeout_s=_float_env(env, "OPS_DB_TIMEOUT_S", 3.0),
            allow_hashing_embedder=_flag_env(env, ALLOW_HASHING_ENV),
            embedding_deadline_s=_embedding_deadline(env, agent.tool_timeout_s),
            embedding_hedge_after_s=_hedge_after(env),
            evidence_cold_after_idle_s=_float_env(
                env, "EVIDENCE_COLD_AFTER_IDLE_S", DEFAULT_EVIDENCE_COLD_AFTER_IDLE_S
            ),
            evidence_warmup_search=_on_flag_env(env, "EVIDENCE_WARMUP_SEARCH"),
            agent=agent,
            competition=competition_settings_from_env(env),
        )

    def summary(self) -> dict[str, Any]:
        """시작 로그용 요약. 주소·호스트·사용자·비밀번호는 넣지 않는다."""
        return {
            "mode": self.mode,
            "database": self.database_env,
            "pooled": self.pooled,
            "commute": "neo4j" if self.neo4j_uri else "not_configured",
            "serverless": self.serverless,
            "pool_max_size": self.pool_max_size,
            "pool_timeout_s": self.pool_timeout_s,
            "prepare_threshold": self.prepare_threshold,
            "tool_timeout_s": self.agent.tool_timeout_s,
            "evidence_cold_timeout_s": self.agent.evidence_cold_timeout_s,
            "evidence_cold_after_idle_s": self.evidence_cold_after_idle_s,
            "evidence_warmup_search": self.evidence_warmup_search,
            "embedding_deadline_s": self.embedding_deadline_s,
            "embedding_hedge_after_s": self.embedding_hedge_after_s,
            "request_budget_s": self.agent.request_budget_s,
            "answer_timeout_s": self.agent.answer_timeout_s,
            "answer_prompt_trim": self.agent.answer_prompt_trim,
            "answer_competition_notice_limit": self.agent.answer_competition_notice_limit,
            "competition_lookback_years": self.competition.lookback_years,
            "similar_region_max_distance": self.competition.similar_region_max_distance,
            "publication_lag_days": self.competition.publication_lag_days,
            "rate_limit_per_minute": self.rate_limit_per_minute,
            "daily_llm_budget_enabled": self.daily_llm_budget_usd > 0,
        }


# 서빙에서 임베딩은 질문 하나(쿼리 1개)다. 적재용 기본값(60초·5회 재시도)을 그대로 두면 멈춘
# 호출이 공고 근거 격벽 스레드를 오래 붙잡는다. 캐시는 끈다: 서버리스 파일시스템은 읽기 전용이고,
# 소득·증빙 검색어에는 가구 상황이 들어가므로 디스크에 남기지 않는다. 명시한 값이 이긴다.
# 재시도는 어댑터 안에서 하지 않는다(백오프 0.5초를 기다리면 3초 예산 안에서 끝날 수 없다, 실측
# 3.72초). 대신 HedgedEmbedder가 마감(EMBEDDING_DEADLINE_S) 안에서 겹쳐 보낸다. 요청 타임아웃
# (EMBEDDING_TIMEOUT_S)은 비우면 그 마감과 같게 둔다(serving_llm_env가 ServingConfig와 같은 규칙으로
# 계산한다). HedgedEmbedder는 시도마다 남은 마감으로 더 줄여 보낸다.
SERVING_LLM_DEFAULTS = {
    "EMBEDDING_MAX_RETRIES": "0",
    "EMBEDDING_MAX_CONCURRENCY": "1",
    "EMBEDDING_CACHE_PATH": "off",
}


def serving_embedding_deadline(env: Mapping[str, str]) -> float:
    """ServingConfig.embedding_deadline_s와 같은 값. 설정 오류면 기본 마감(오류는 ServingConfig가
    따로 올린다)."""
    try:
        return _embedding_deadline(env, agent_settings_from_env(env).tool_timeout_s)
    except ValueError:  # ServingConfigError 포함
        return DEFAULT_EMBEDDING_DEADLINE_S


def serving_llm_env(env: Mapping[str, str]) -> dict[str, str]:
    out = dict(env)
    defaults = {"EMBEDDING_TIMEOUT_S": str(serving_embedding_deadline(env)), **SERVING_LLM_DEFAULTS}
    for name, value in defaults.items():
        if not _text(env, name):
            out[name] = value
    return out


# ---------------------------------------------------------------------------
# PostgreSQL 연결 풀
# ---------------------------------------------------------------------------


class DatabaseCoolingDown(RuntimeError):
    """직전 DB 연결 실패 뒤 잠시 바로 실패한다 (요청마다 풀 대기 시간을 다 쓰지 않게)."""


def _is_db_connect_failure(exc: BaseException, *, in_use: int) -> bool:
    """빌리기 실패가 '연결할 수 없음'인지. 포화(남이 다 쓰는 중)는 쿨다운하지 않는다.

    - TooManyRequests(대기열 초과): 포화 → 아니다.
    - PoolTimeout: 이 풀에서 빌려 간 연결이 하나도 없는데 시간 안에 못 받았다면 새 연결을 못
      만든 것이다 → 연결 실패. 빌려 간 연결이 있으면 포화일 수 있다 → 아니다.
    - 그 밖의 OperationalError·OSError(풀 없이 직접 연결할 때): 연결 실패.
    """
    try:
        import psycopg
        from psycopg_pool import PoolTimeout, TooManyRequests
    except ImportError:  # pragma: no cover - psycopg 미설치
        return isinstance(exc, OSError)
    if isinstance(exc, TooManyRequests):
        return False
    if isinstance(exc, PoolTimeout):
        return in_use == 0
    return isinstance(exc, (psycopg.OperationalError, OSError))


class PostgresPool:
    """서버리스용 작은 풀. 첫 사용 때 연다. psycopg_pool이 없으면 호출마다 연결한다.

    connection(): with 블록 동안 autocommit 연결 하나를 빌려준다 (HybridNoticeSearch 등의
    conn_factory로 그대로 넘긴다).

    연결을 못 만들면(_is_db_connect_failure) retry_after_s 동안 빌리기를 바로
    DatabaseCoolingDown으로 끝낸다. DB가 죽었을 때 요청마다 세 카드가 각각 풀 대기 시간을
    다 쓰고 격벽 스레드를 붙잡지 않게 한다. 빌린 뒤 본문에서 난 오류는 쿨다운과 무관하다.

    configure: 새 연결마다 한 번 부른다(psycopg_pool의 configure). 예: MCP 서버의
    statement_timeout (mcp.toolset). 풀 없이 직접 연결할 때도 연결마다 부르고, 실패하면 연결을
    닫는다.
    """

    def __init__(
        self,
        url: str,
        config: ServingConfig,
        *,
        pool_factory: Any = None,
        clock: Callable[[], float] = time.monotonic,
        configure: Callable[[Any], None] | None = None,
    ) -> None:
        self._url = url
        self._config = config
        self._configure = configure
        self._pool_factory = pool_factory
        self._pool: Any = None
        self._lock = threading.Lock()
        self._closed = False
        self._clock = clock
        self._down_until = 0.0
        self._in_use = 0

    def _kwargs(self) -> dict[str, Any]:
        return {
            "autocommit": True,
            "connect_timeout": self._config.connect_timeout_s,
            "prepare_threshold": self._config.prepare_threshold,
        }

    def _get(self) -> Any:
        with self._lock:
            if self._closed:
                raise RuntimeError("pool is closed")
            if self._pool is None:
                factory = self._pool_factory
                if factory is None:
                    try:
                        from psycopg_pool import ConnectionPool
                    except ImportError:  # 풀 패키지가 없으면 호출마다 연결 (기능은 같다)
                        logger.warning("psycopg_pool 없음: 호출마다 연결합니다")
                        self._pool = False
                        return self._pool
                    factory = ConnectionPool
                cfg = self._config
                extra: dict[str, Any] = {}
                if self._configure is not None:
                    extra["configure"] = self._configure
                pool = factory(
                    self._url,
                    min_size=0,
                    max_size=cfg.pool_max_size,
                    max_idle=cfg.pool_max_idle_s,
                    timeout=cfg.pool_timeout_s,
                    max_waiting=cfg.pool_max_waiting,
                    kwargs=self._kwargs(),
                    check=getattr(factory, "check_connection", None),
                    open=False,
                    name="housing-rag-serving",
                    **extra,
                )
                pool.open(wait=False)
                self._pool = pool
            return self._pool

    def _acquire(self) -> AbstractContextManager[Any]:
        pool = self._get()
        if pool is False:
            import psycopg

            conn = psycopg.connect(self._url, **self._kwargs())
            if self._configure is not None:
                try:
                    self._configure(conn)
                except BaseException:
                    conn.close()
                    raise
            return conn
        return pool.connection(timeout=self._config.pool_timeout_s)

    def connection(self) -> AbstractContextManager[Any]:
        """닫힌 풀·쿨다운 중이면 여기서 바로 실패한다. 아니면 빌리기 컨텍스트를 돌려준다."""
        with self._lock:
            if self._closed:
                raise RuntimeError("pool is closed")
            if self._clock() < self._down_until:
                raise DatabaseCoolingDown("database recently unreachable")
        return self._borrow()

    @contextmanager
    def _borrow(self) -> Iterator[Any]:
        with ExitStack() as stack:
            try:
                conn = stack.enter_context(self._acquire())
            except Exception as exc:
                with self._lock:
                    if _is_db_connect_failure(exc, in_use=self._in_use):
                        self._down_until = self._clock() + self._config.pg_retry_after_s
                raise
            with self._lock:
                self._in_use += 1
                self._down_until = 0.0
            try:
                yield conn
            finally:
                with self._lock:
                    self._in_use -= 1

    def close(self) -> None:
        with self._lock:
            self._closed = True
            pool, self._pool = self._pool, None
        if pool:
            with suppress(Exception):
                pool.close(timeout=0.5)


# ---------------------------------------------------------------------------
# 도구 구현 (postgres mode)
# ---------------------------------------------------------------------------


class EmbeddingDimMismatch(RuntimeError):
    """DB의 임베딩 차원(schema_meta)과 서빙 임베더 차원이 다르다."""


class EmbeddingModelMismatch(RuntimeError):
    """DB에 기록된 임베딩 출처(schema_meta.embedding_provider·embedding_model)와 서빙 임베더가
    다른 벡터 공간이다."""


def embedding_identity(settings: LLMSettings) -> str:
    """임베딩 공간을 가리키는 이름 "<provider>:<model>" (로그·오류 문장용). 차원은 따로 비교한다.

    같은 차원이라도 모델이 다르면 벡터 공간이 달라 검색 순위가 무의미하다.
    """
    provider, model = settings.embedding_identity
    return f"{provider}:{model}"


def _stored_identity(meta: Mapping[str, str]) -> tuple[str | None, str | None]:
    """schema_meta → (공급자, 모델). 공급자 키가 없는 옛 기록 "<provider>:<model>"은 모델만 쓴다."""
    model = (meta.get(META_EMBEDDING_MODEL) or "").strip() or None
    provider = (meta.get(META_EMBEDDING_PROVIDER) or "").strip() or None
    if model is not None and provider is None and ":" in model:
        model = model.split(":", 1)[1].strip() or None
    return provider, model


def stored_embedding_dim(conn_factory: ConnFactory) -> int | None:
    """적재 때 기록한 임베딩 차원 (schema_meta.embedding_dim). 없으면 None."""
    with conn_factory() as conn:
        row = conn.execute(
            f"SELECT value FROM schema_meta WHERE key = '{META_EMBEDDING_DIM}'"
        ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def stored_embedding_meta(conn_factory: ConnFactory) -> dict[str, str]:
    """schema_meta의 embedding_dim·embedding_provider·embedding_model (있는 것만)."""
    with conn_factory() as conn:
        rows = conn.execute(
            "SELECT key, value FROM schema_meta "
            f"WHERE key IN ('{META_EMBEDDING_DIM}', '{META_EMBEDDING_PROVIDER}', "
            f"'{META_EMBEDDING_MODEL}')"
        ).fetchall()
    return {str(k): str(v) for k, v in rows if v is not None}


def check_stored_embedding(meta: Mapping[str, str], settings: LLMSettings) -> None:
    """DB 벡터와 서빙 임베더가 같은 공간인지 확인한다. 다르면 예외(근거 카드만 실패)."""
    stored_dim = meta.get(META_EMBEDDING_DIM)
    if stored_dim is not None and int(stored_dim) != settings.embedding_dim:
        raise EmbeddingDimMismatch(
            f"DB embedding_dim={stored_dim} but serving EMBEDDING_DIM={settings.embedding_dim} "
            f"({settings.embedding_provider})"
        )
    from housing_rag.store.schema import same_embedding_space

    serving_provider, serving_model = settings.embedding_identity
    serving = f"{serving_provider}:{serving_model}"
    stored_provider, stored_model = _stored_identity(meta)
    if stored_model is None:
        logger.warning(
            "schema_meta has no %s: only embedding_dim was checked (serving %s)",
            META_EMBEDDING_MODEL,
            serving,
        )
        return
    if not same_embedding_space(stored_provider, stored_model, serving_provider, serving_model):
        stored = f"{stored_provider}:{stored_model}" if stored_provider else stored_model
        raise EmbeddingModelMismatch(
            f"DB embedding provider/model={stored!r} but serving embedder is {serving!r} "
            "(different vector space; re-embed the chunks or serve with the loading embedder)"
        )


def embedding_config_error(settings: LLMSettings | None, config: ServingConfig) -> str | None:
    """postgres mode에서 근거 검색을 할 수 없는 임베딩 설정이면 이유 (없으면 None).

    OPENAI_API_KEY·EMBEDDING_PROVIDER가 빠지면 LLMSettings는 hashing으로 떨어진다. 해시 벡터로
    실제 청크를 검색하면 벡터 순위가 무작위인데도 근거 카드가 ok로 나가므로 거절한다.
    """
    if config.mode != "postgres" or settings is None:
        return None
    if settings.embedding_provider == "hashing" and not config.allow_hashing_embedder:
        return (
            "embedding provider resolved to 'hashing' (OPENAI_API_KEY/EMBEDDING_PROVIDER "
            f"missing?); real chunks cannot be searched with hash vectors. Set the hosted "
            f"embedding provider, or {ALLOW_HASHING_ENV}=1 for tests"
        )
    if settings.embedding_provider == "local" and config.serverless:
        return (
            "EMBEDDING_PROVIDER=local needs torch/sentence-transformers, which the "
            "serverless bundle excludes; use a hosted embedding provider"
        )
    return None


WarmSearch = Callable[[NoticeEvidenceTool], object]

# 데우기 사이 최소 간격. DB·임베딩이 죽어 있을 때 요청마다 데우기 스레드를 새로 띄우지 않게 한다
# (DB 연결 실패는 PostgresPool 쿨다운 5초가 따로 막는다). 콜드 상태는 몇 분 단위로 생기므로
# 30초에 한 번이면 충분하다.
WARM_MIN_INTERVAL_S = 30.0


def _wall_clock() -> float:
    return time.time()


class LazyEvidenceTool:
    """NoticeEvidenceTool. 실제 검색기를 첫 검색(또는 prepare·warm) 때 한 번 만든다.

    만들다 실패하면 예외를 올린다(그 카드만 temporary_failure) → 다음 호출에서 다시 만든다.
    만드는 동안은 잠금을 쥔다: 데우기가 만들고 있으면 검색은 그것을 기다려 같은 결과를 쓴다(연결을
    두 번 만들지 않는다). 데우기의 고정 질의 검색은 잠금 밖에서 돌아 검색을 막지 않는다.

    cold: 이 인스턴스에서 성공한 검색이 아직 없거나, 마지막 성공 뒤 cold_after_idle_s가 지났으면
    참. AskGraph가 이 값을 보고 공고 근거 분기의 제한 시간을 남은 요청 예산 안에서 늘린다. 데우기
    검색은 cold를 끄지 않는다: 데운 뒤에도 처음 보는 질의는 빈 캐시를 0.3~0.9초 더 읽는다(실측.
    로컬에서 데운 뒤 첫 질문 근거 검색 2.5~2.9초, 로컬→싱가포르 왕복 포함이라 3초 제한 바로 아래).
    늘린 제한 시간은 남은 예산 안이고 빨리 끝나는 검색에는 비용이 없으므로, 사용자 검색이 한 번
    성공할 때까지 유지한다.

    prewarm(): 뒤 스레드로 warm()(검색기 만들기 + warm_search)을 돌리고 바로 돌아온다. 다음이 모두
    참일 때만 띄운다.
    - 데워진 흔적이 없다: 성공한 데우기나 검색이 cold_after_idle_s 안에 없다. 데우기 성공은 cold는
      끄지 않지만 다시 데우는 것은 막는다. 그래서 사용자 검색이 계속 실패하는 동안에도(예: 제한
      시간 초과) 30초마다 데우기 검색이 0.25 CU compute에서 경쟁률 질의와 겨루지 않는다.
    - 진행 중인 데우기가 없고, 마지막으로 띄운 뒤 warm_min_interval_s가 지났다(데우기가 실패할 때
      요청마다 다시 띄우지 않게).
    prewarm_enabled=False면 아무것도 하지 않는다(build_components(warm=False), 테스트).

    시각: '쉰 시간'(cold·데우기 간격)은 벽시계(time.time)로 잰다. 서버리스 인스턴스는 요청 사이에
    얼려지는데, 그동안 time.monotonic이 흐르지 않을 수 있다(플랫폼이 보장하지 않는다). 그러면
    5분 넘게 쉰 인스턴스가 따뜻하다고 잘못 볼 수 있다. 벽시계가 뒤로 가면(음수 경과) 차갑다고 본다.
    걸린 시간(로그)은 time.perf_counter로 잰다.
    """

    def __init__(
        self,
        build: Callable[[], NoticeEvidenceTool],
        *,
        secrets: Iterable[str] = (),
        warm_search: WarmSearch | None = None,
        cold_after_idle_s: float = DEFAULT_EVIDENCE_COLD_AFTER_IDLE_S,
        warm_min_interval_s: float = WARM_MIN_INTERVAL_S,
        prewarm_enabled: bool = True,
        clock: Callable[[], float] | None = None,  # 기본 벽시계 time.time (아래 '시각')
    ):
        self._build = build
        self._tool: NoticeEvidenceTool | None = None
        self._lock = threading.Lock()
        self._secrets = tuple(secrets)
        self._warm_search = warm_search
        self._cold_after_idle_s = cold_after_idle_s
        self._warm_min_interval_s = warm_min_interval_s
        self._prewarm_enabled = prewarm_enabled
        self._clock = clock if clock is not None else _wall_clock
        self._last_ok: float | None = None  # 마지막으로 성공한 검색 시각 (벽시계)
        self._last_warm: float | None = None  # 마지막으로 성공한 데우기 또는 검색 시각 (벽시계)
        self._warm_lock = threading.Lock()
        self._warming: threading.Thread | None = None
        self._warm_started: float | None = None

    def _get(self) -> NoticeEvidenceTool:
        with self._lock:
            if self._tool is None:
                try:
                    self._tool = self._build()
                except Exception as exc:
                    logger.warning(
                        "evidence tool build failed: %s: %s",
                        type(exc).__name__,
                        redact_secrets(str(exc), self._secrets)[:300],
                    )
                    raise
            return self._tool

    def _idle(self, since: float | None) -> bool:
        """since(벽시계) 뒤로 cold_after_idle_s가 지났는가. 없거나 시계가 뒤로 갔으면 참."""
        if since is None:
            return True
        elapsed = self._clock() - since
        return elapsed < 0 or elapsed > self._cold_after_idle_s

    @property
    def cold(self) -> bool:
        return self._idle(self._last_ok)

    def prepare(self) -> None:
        self._get()

    def warm(self) -> None:
        """검색기를 만들고(풀 연결·schema_meta 확인) 고정 질의로 한 번 검색한다. 예외는 올린다."""
        started = time.perf_counter()
        tool = self._get()
        built = time.perf_counter()
        if self._warm_search is not None:
            self._warm_search(tool)
        self._last_warm = self._clock()
        logger.info(
            "evidence warmup ok: build %.0f ms, search %s",
            (built - started) * 1000,
            f"{(time.perf_counter() - built) * 1000:.0f} ms"
            if self._warm_search is not None
            else "skipped",
        )

    def _warm_quietly(self) -> None:
        try:
            self.warm()
        except Exception as exc:  # 만들기 실패는 _get이 이미 남겼다. 검색 때 다시 시도한다
            logger.warning(
                "evidence warmup failed: %s: %s",
                type(exc).__name__,
                redact_secrets(str(exc), self._secrets)[:200],
            )

    def prewarm(self) -> threading.Thread | None:
        """데운 흔적이 없으면 뒤 스레드로 데운다(클래스 설명). 띄운 스레드 또는 None."""
        if not self._prewarm_enabled or not self._idle(self._last_warm):
            return None
        with self._warm_lock:
            running = self._warming
            if running is not None and running.is_alive():
                return None
            now = self._clock()
            last = self._warm_started
            if last is not None and 0 <= now - last < self._warm_min_interval_s:
                return None
            self._warm_started = now
            thread = threading.Thread(
                target=self._warm_quietly, name="evidence-warmup", daemon=True
            )
            self._warming = thread
        thread.start()
        return thread

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        cold = self.cold
        started = time.perf_counter()
        result = self._get().search(query, conditions, k)
        self._last_ok = self._last_warm = self._clock()
        if cold:  # 질문 문구는 남기지 않는다
            took_ms = (time.perf_counter() - started) * 1000
            logger.info("notice evidence search (cold) ok in %.0f ms", took_ms)
        return result

    def search_batch(self, queries: Sequence[EvidenceQuery]) -> list[list[Citation]]:
        """domain.BatchNoticeEvidenceTool: 검색 여럿을 한 번에(임베딩 요청 한 번, 연결 하나).
        실제 검색기에 search_batch가 없으면 search를 차례로 부른다(domain.search_evidence_batch).
        cold·데우기 기록은 search와 같다."""
        cold = self.cold
        started = time.perf_counter()
        result = search_evidence_batch(self._get(), queries)
        self._last_ok = self._last_warm = self._clock()
        if cold:  # 질문 문구는 남기지 않는다
            took_ms = (time.perf_counter() - started) * 1000
            logger.info(
                "notice evidence search batch (cold, %d queries) ok in %.0f ms",
                len(queries),
                took_ms,
            )
        return result


class PostgresCompetitionTool:
    """CompetitionTool: 호출마다 풀에서 연결 하나를 빌려 공고 요약(SQL)과 지역 지표를 읽는다.

    settings를 주지 않으면 환경 변수(competition_settings_from_env(os.environ))로 정한다.
    """

    def __init__(
        self,
        conn_factory: ConnFactory,
        *,
        today: Callable[[], date] = date.today,
        settings: CompetitionSettings | None = None,
    ):
        import os

        self._conn_factory = conn_factory
        self._today = today
        self._settings = settings or competition_settings_from_env(os.environ)

    def compare(self, conditions: QueryConditions) -> CompetitionResult:
        from housing_rag.analytics.competition_sql import PostgresNoticeSummarySource
        from housing_rag.analytics.tools import CompetitionService
        from housing_rag.store.repository import PostgresRegionStats

        with self._conn_factory() as conn:
            service = CompetitionService(
                PostgresNoticeSummarySource(conn),
                PostgresRegionStats(lambda: nullcontext(conn)),
                today=self._today,
                settings=self._settings,
            )
            return service.compare(conditions)


class CommuteNotConfigured(RuntimeError):
    """통근 그래프(NEO4J_URI)가 설정되지 않았다. 통근 카드만 temporary_failure가 된다."""


class CommuteCoolingDown(RuntimeError):
    """직전 Neo4j 연결 실패 뒤 잠시 바로 실패한다 (요청마다 연결 타임아웃을 기다리지 않게)."""


class NotConfiguredCommuteTool:
    def recommend(self, conditions: QueryConditions) -> CommuteResult:
        raise CommuteNotConfigured("commute graph is not configured")


class _DestinationResolved(Exception):
    """통근지 해석이 끝나 그래프에 물으려는 순간 (Neo4jCommuteTool._check_destination 전용)."""


class _DestinationProbe:
    def find_direct_options(self, destination: str, **kwargs: Any) -> Any:
        raise _DestinationResolved(destination)


class Neo4jCommuteTool:
    """CommuteTool: Neo4j 직행 경로. 드라이버는 첫 호출 때 만든다.

    repository_factory(driver): 직행 경로 조회 저장소 (기본 Neo4jCommuteRepository). 테스트에서
    그래프를 바꿔 끼울 때 쓴다. 통근지 사전과 쿨다운은 그대로 거친다.

    연결 실패·타임아웃(analytics.commute_cypher.CommuteTimeout, 연결 실패 포함)이 나면
    retry_after_s 동안, 인증 실패(AuthError·Security.* ClientError)면 auth_retry_after_s 동안
    다음 호출을 바로 CommuteCoolingDown으로 끝낸다. 인증 실패를 요청마다 되풀이하면 서버의
    인증 실패 제한에 걸린다. 되묻기(ToolNeedsInfo: 통근지 없음·모르는 곳)는 그대로 올린다.
    """

    def __init__(
        self,
        uri: str,
        auth: tuple[str, str],
        *,
        timeout_s: float = 2.0,
        retry_after_s: float = 30.0,
        auth_retry_after_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
        driver_factory: Callable[[], Any] | None = None,
        service_factory: Callable[[Any], CommuteTool] | None = None,
        repository_factory: Callable[[Any], Any] | None = None,
    ) -> None:
        self._timeout_s = timeout_s
        self._repository_factory = repository_factory or self._repository
        self._retry_after_s = retry_after_s
        self._auth_retry_after_s = auth_retry_after_s
        self._clock = clock
        self._driver_factory = driver_factory or (lambda: self._connect(uri, auth))
        # 기본 서비스(통근지 사전)를 쓸 때만 그래프 연결 전에 통근지를 먼저 확인한다.
        # service_factory를 바꿔 끼우면 통근지 해석도 그 서비스의 몫이다.
        self._precheck_destination = service_factory is None
        self._service_factory = service_factory or self._service
        self._driver: Any = None
        self._down_until = 0.0
        self._lock = threading.Lock()

    def _connect(self, uri: str, auth: tuple[str, str]) -> Any:
        from housing_rag.analytics.commute_cypher import connect_commute_driver

        return connect_commute_driver(uri, auth, timeout_s=self._timeout_s)

    def _repository(self, driver: Any) -> Any:
        from housing_rag.analytics.commute_cypher import Neo4jCommuteRepository

        return Neo4jCommuteRepository(driver, timeout_s=self._timeout_s)

    def _service(self, driver: Any) -> CommuteTool:
        """통근지 사전(DEFAULT_GAZETTEER)으로 질문 표현을 표준 이름으로 바꾼다('세종청사' →
        정부세종청사). 사전에 없는 곳은 UnknownDestinationError(ToolNeedsInfo) → NEEDS_INFO 카드."""
        from housing_rag.analytics.commute import DEFAULT_GAZETTEER
        from housing_rag.analytics.tools import CommuteService

        return CommuteService(self._repository_factory(driver), destinations=DEFAULT_GAZETTEER)

    def _is_connectivity_error(self, exc: BaseException) -> bool:
        try:
            from housing_rag.analytics.commute_cypher import CommuteTimeout
        except ImportError:  # pragma: no cover - neo4j 미설치
            return isinstance(exc, (TimeoutError, OSError))
        return isinstance(exc, (CommuteTimeout, OSError))

    @staticmethod
    def _is_auth_error(exc: BaseException) -> bool:
        """잘못된 NEO4J 자격 증명(AuthError)과 그 뒤 서버의 인증 실패 제한(Security.*)."""
        try:
            from neo4j.exceptions import AuthError, ClientError
        except ImportError:  # pragma: no cover - neo4j 미설치
            return False
        if isinstance(exc, AuthError):
            return True
        code = getattr(exc, "code", None) or ""
        return isinstance(exc, ClientError) and code.startswith("Neo.ClientError.Security.")

    def _cooldown_for(self, exc: BaseException) -> float | None:
        if self._is_auth_error(exc):  # 설정을 바꾸기 전에는 낫지 않는다 → 더 길게
            return self._auth_retry_after_s
        if self._is_connectivity_error(exc):
            return self._retry_after_s
        return None

    @staticmethod
    def _check_destination(conditions: QueryConditions) -> None:
        """통근지 없음·사전에 없는 곳은 그래프 없이 바로 되묻는다(ToolNeedsInfo → NEEDS_INFO).

        CommuteService의 해석을 그대로 쓰려고 그래프 자리에 탐침을 넣는다: 해석이 끝나 그래프에
        묻는 순간 _DestinationResolved로 멈춘다. 그래서 쿨다운 중이거나 드라이버를 만들 수 없어도
        모르는 통근지는 temporary_failure가 아니라 되묻기가 된다.
        """
        from housing_rag.analytics.commute import DEFAULT_GAZETTEER
        from housing_rag.analytics.tools import CommuteService

        try:
            CommuteService(_DestinationProbe(), destinations=DEFAULT_GAZETTEER).recommend(
                conditions
            )
        except _DestinationResolved:
            return

    def recommend(self, conditions: QueryConditions) -> CommuteResult:
        if self._precheck_destination:
            self._check_destination(conditions)
        with self._lock:
            if self._clock() < self._down_until:
                raise CommuteCoolingDown("commute graph recently unreachable")
            if self._driver is None:
                self._driver = self._driver_factory()
            driver = self._driver
        try:
            return self._service_factory(driver).recommend(conditions)
        except ToolNeedsInfo:
            raise
        except Exception as exc:
            cooldown = self._cooldown_for(exc)
            if cooldown is not None:
                with self._lock:
                    self._down_until = self._clock() + cooldown
            raise

    def close(self) -> None:
        with self._lock:
            driver, self._driver = self._driver, None
        if driver is not None:
            with suppress(Exception):
                driver.close()


# ---------------------------------------------------------------------------
# 조립
# ---------------------------------------------------------------------------


@dataclass
class ServingComponents:
    graph: AskGraph
    mode: Mode
    closers: list[Callable[[], None]] = field(default_factory=list)
    warmup: threading.Thread | None = None

    def close(self) -> None:
        for closer in reversed(self.closers):
            with suppress(Exception):
                closer()


def _llm_settings(env: Mapping[str, str]) -> tuple[LLMSettings | None, str | None]:
    from housing_rag.llm.settings import LLMSettings

    try:
        return LLMSettings.from_env(serving_llm_env(env)), None
    except (ValueError, TypeError) as exc:
        return None, f"{type(exc).__name__}: {redact_secrets(str(exc))[:200]}"


def _build_extractor(settings: LLMSettings | None) -> Any:
    from housing_rag.agent.conditions import RuleBasedExtractor

    if settings is None:
        return RuleBasedExtractor()
    from housing_rag.llm.settings import build_extractor, build_usage_meter

    try:
        # 계측기를 넘겨야 추출 호출도 요청 사용량(usage)과 하루 비용 상한 집계에 들어간다.
        return build_extractor(settings, meter=build_usage_meter(settings))
    except Exception as exc:
        logger.warning(
            "condition extractor fallback to rule-based: %s: %s",
            type(exc).__name__,
            redact_secrets(str(exc))[:200],
        )
        return RuleBasedExtractor()


def _build_composer(settings: LLMSettings | None, env: Mapping[str, str]) -> Any:
    """답변 생성기 (agent.answer). OpenAI 키가 없거나 ANSWER_PROVIDER=off면 None → 카드만 응답.

    네트워크 접속은 하지 않는다(클라이언트만 만든다). 설정 오류는 로그만 남기고 None.
    """
    from housing_rag.agent.answer import build_answer_composer

    try:
        composer = build_answer_composer(settings, env=env)
    except Exception as exc:
        logger.error(
            "answer composer disabled: %s: %s",
            type(exc).__name__,
            redact_secrets(str(exc), secret_values(env))[:200],
        )
        return None
    if composer is None:
        logger.info("answer composer disabled (no OPENAI_API_KEY or ANSWER_PROVIDER=off)")
    return composer


def _build_guard(settings: LLMSettings | None, env: Mapping[str, str]) -> Any:
    """답변 초안의 자격·당첨 판정 검사 (agent.guard). 답변 생성기 옆에서 한 번 만든다.

    GUARD_PROVIDER=off·키 없음(기본 공급자)이면 정규식만 쓰는 가드다. GUARD_* 값 오류·분류기
    조립 실패는 조용히 정규식만으로 내려가지 않는다(fail safe): 오류 코드를 든 가드
    (agent.guard.misconfigured_guard)를 돌려주고, GUARD_FAIL_MODE가 closed(기본)이거나 읽을 수
    없으면 그 가드의 blocks_answers가 참이라 답변 생성기를 붙이지 않는다(_gate_composer: 카드만,
    answer_enabled=false, health의 guard_error). 로그는 여기서 한 번, 비밀값을 가리고 남긴다.
    네트워크 접속 없음.
    """
    from housing_rag.agent.guard import build_judgment_guard, guard_error_kind, misconfigured_guard

    try:
        guard = build_judgment_guard(settings, env=env)
    except Exception as exc:
        guard = misconfigured_guard(env, guard_error_kind(exc))
        logger.error(
            "judgment guard misconfigured (%s): %s: %s; GUARD_FAIL_MODE=%s → %s",
            guard.error,
            type(exc).__name__,
            redact_secrets(str(exc), secret_values(env))[:200],
            guard.fail_mode,
            "answer composer NOT attached (cards only)"
            if guard.blocks_answers
            else "regex-only guard",
        )
        return guard
    if not guard.enabled:
        logger.info("judgment guard LLM pass disabled (GUARD_PROVIDER=off or no key)")
    return guard


def _gate_composer(composer: Any, guard: Any) -> Any:
    """가드 설정 오류 + fail closed면 답변 생성기를 붙이지 않는다 (None → 카드만)."""
    if composer is not None and guard is not None and getattr(guard, "blocks_answers", False):
        return None
    return composer


def _guard_info(guard: Any, composer: Any) -> dict[str, Any]:
    """LLM 판정 검사가 실제로 도는가: 가드에 분류기가 있고 답변 생성기도 붙었을 때만.

    guard_regex_addressed_default는 가드가 실제로 쓰는 규칙 (7) 값(auto를 푼 값)이다.
    guard_error는 설정 오류 종류 코드다(값·비밀값 없음).
    """
    info: dict[str, Any] = {"guard_enabled": False}
    if guard is not None:
        info.update(guard.info())
    if composer is None or guard is None or not guard.enabled:
        info["guard_enabled"] = False
        info.pop("guard_model", None)
        info.pop("guard_provider", None)
    if guard is not None and getattr(guard, "blocks_answers", False):
        info["answer_disabled_reason"] = "guard_error"
    return info


def _evidence_builder(
    settings: LLMSettings | None,
    settings_error: str | None,
    pool: PostgresPool,
    config: ServingConfig,
    closers: list[Callable[[], None]] | None = None,
) -> Callable[[], NoticeEvidenceTool]:
    """검색기를 만드는 함수. closers를 주면 만든 임베더의 close(HTTP 연결 풀)를 거기 더한다."""

    def build() -> NoticeEvidenceTool:
        if settings is None:
            raise ServingConfigError(f"LLM/embedding settings invalid ({settings_error})")
        problem = embedding_config_error(settings, config)
        if problem:
            raise ServingConfigError(problem)
        from housing_rag.llm.settings import build_embedder
        from housing_rag.store.retrieval import HybridNoticeSearch

        # DB 확인을 먼저 한다: 실패하면 임베더(HTTP 클라이언트)를 만들지 않는다.
        check_stored_embedding(stored_embedding_meta(pool.connection), settings)
        embedder = serving_query_embedder(build_embedder(settings), settings, config)
        close = getattr(embedder, "close", None)
        if closers is not None and callable(close):
            closers.append(close)
        return HybridNoticeSearch(pool.connection, embedder)

    return build


def serving_query_embedder(embedder: Any, settings: LLMSettings, config: ServingConfig) -> Any:
    """원격 임베딩(openai·openai_compatible)이면 질의 임베딩에 마감과 겹쳐 보내기를 건다
    (store.embedding.HedgedEmbedder). 해시·로컬 임베더는 네트워크가 없어 그대로 둔다."""
    if settings.embedding_provider not in ("openai", "openai_compatible"):
        return embedder
    from housing_rag.store.embedding import HedgedEmbedder

    hedge = config.embedding_hedge_after_s
    return HedgedEmbedder(
        embedder,
        hedge_after_s=hedge if hedge > 0 else config.embedding_deadline_s,
        deadline_s=config.embedding_deadline_s,
        max_attempts=2 if hedge > 0 else 1,
    )


def _close_all(closers: list[Callable[[], None]]) -> None:
    for closer in reversed(closers):
        with suppress(Exception):
            closer()


def neo4j_commute_tool(config: ServingConfig) -> Neo4jCommuteTool | None:
    """API와 MCP가 함께 쓰는 Neo4j 통근 도구 조립 (NEO4J_* 제한 시간·쿨다운). NEO4J_URI가
    없으면 None: 호출하는 쪽이 자기 '설정 안 됨' 도구로 바꾼다."""
    if not config.neo4j_uri:
        return None
    return Neo4jCommuteTool(
        config.neo4j_uri,
        (config.neo4j_user, config.neo4j_password),
        timeout_s=config.neo4j_timeout_s,
        retry_after_s=config.neo4j_retry_after_s,
        auth_retry_after_s=config.neo4j_auth_retry_after_s,
    )


def _commute_tool(config: ServingConfig) -> tuple[CommuteTool, Callable[[], None] | None]:
    tool = neo4j_commute_tool(config)
    if tool is None:
        return NotConfiguredCommuteTool(), None
    return tool, tool.close


def warmup_search(tool: NoticeEvidenceTool) -> object:
    """데우기용 고정 질의 검색 (사용자 질문이 아니다). 조건 없는 일반 질의와 같은 꼴이라
    임베딩 연결, 카탈로그·문서 빈도 표, 계획, HNSW·GIN 인덱스의 공통 상위 페이지를 데운다.
    비용은 짧은 질의 임베딩 한 번이다."""
    from housing_rag.agent.graph import general_query

    return tool.search(general_query(QueryConditions()), QueryConditions(), 1)


def _start_warmup(evidence: LazyEvidenceTool) -> threading.Thread | None:
    """첫 요청의 조건 추출(LLM)과 겹쳐서 데운다(LazyEvidenceTool.prewarm). 실패는 로그만."""
    return evidence.prewarm()


_BUILD = object()  # build_components(composer=...) 기본값: 설정으로 새로 만든다


def build_components(
    env: Mapping[str, str],
    config: ServingConfig | None = None,
    *,
    warm: bool = True,
    composer: Any = _BUILD,
    guard: Any = _BUILD,
) -> ServingComponents:
    """도구와 그래프를 만든다. 네트워크 접속은 하지 않는다(warm=True면 뒤 스레드에서 시작).

    composer를 주면(None 포함) 그것을 그래프에 붙인다. 운영 앱은 시작할 때 한 번 만든 생성기를
    넘겨서 /api/health의 answer_enabled와 실제 그래프가 같은 객체를 보게 한다. guard(판정 검사)도
    같다.
    """
    config = config or ServingConfig.from_env(env)
    settings, settings_error = _llm_settings(env)
    if settings_error:
        logger.error("LLM settings invalid, using rule-based extractor: %s", settings_error)
    extractor = _build_extractor(settings)
    if composer is _BUILD:
        composer = _build_composer(settings, env)
    if guard is _BUILD:
        guard = _build_guard(settings, env)
    composer = _gate_composer(composer, guard)

    evidence: NoticeEvidenceTool
    competition: CompetitionTool
    commute: CommuteTool
    data_version: DataVersionTool
    closers: list[Callable[[], None]] = []
    warmup = None
    resolver = None
    if config.mode == "postgres":
        from housing_rag.store.notice_catalog import PostgresNoticeResolver
        from housing_rag.store.repository import PublishedDataVersion

        assert config.database_url is not None
        pool = PostgresPool(config.database_url, config)
        closers.append(pool.close)
        # 검색기는 첫 검색 때 만들어진다 → 그때 생긴 임베더 close를 여기 모았다가 앱 종료 때 닫는다.
        built: list[Callable[[], None]] = []
        closers.append(lambda: _close_all(built))
        lazy = LazyEvidenceTool(
            _evidence_builder(settings, settings_error, pool, config, built),
            secrets=config.secrets(),
            warm_search=warmup_search if config.evidence_warmup_search else None,
            cold_after_idle_s=config.evidence_cold_after_idle_s,
            prewarm_enabled=warm,
        )
        evidence = lazy
        competition = PostgresCompetitionTool(pool.connection, settings=config.competition)
        data_version = PublishedDataVersion(pool.connection)
        # 질문의 단지·공고 이름 → 게시 공고 ID (공고 목록 파일 + 게시 여부 질의 한 번).
        resolver = PostgresNoticeResolver(pool.connection)
        commute, close_commute = _commute_tool(config)
        if close_commute is not None:
            closers.append(close_commute)
        if warm:
            warmup = _start_warmup(lazy)
            threading.Thread(
                target=resolver.prewarm, name="notice-resolver-warmup", daemon=True
            ).start()
    else:
        from housing_rag.mcp.toolset import demo_toolset

        demo = demo_toolset()
        evidence, competition = demo.evidence, demo.competition
        commute, data_version = demo.commute, demo.data_version

    from housing_rag.agent.graph import AskGraph

    graph = AskGraph(
        extractor=extractor,
        evidence=evidence,
        competition=competition,
        commute=commute,
        settings=config.agent,
        data_version=data_version,
        composer=composer,
        guard=guard,
        resolver=resolver,
    )
    closers.append(graph.close)
    return ServingComponents(graph=graph, mode=config.mode, closers=closers, warmup=warmup)


def _answer_info(composer: Any) -> dict[str, Any]:
    """답변 생성기가 실제로 만들어졌는가 (키 유무가 아니라 조립 결과로 본다)."""
    info: dict[str, Any] = {"answer_enabled": composer is not None}
    model = getattr(composer, "model", None)
    if composer is not None and isinstance(model, str) and model:
        info["answer_model"] = model
    max_out = getattr(composer, "max_output_tokens", None)
    if composer is not None and isinstance(max_out, int):
        info["answer_max_output_tokens"] = max_out
    return info


def describe(
    config: ServingConfig,
    env: Mapping[str, str],
    *,
    composer: Any = _BUILD,
    guard: Any = _BUILD,
) -> dict[str, Any]:
    """시작 로그·/api/health용 설명. 비밀값·호스트 없음.

    answer_enabled는 답변 생성기를 실제로 만들 수 있었는지다(ANSWER_PROVIDER 오류·off, 키 없음,
    생성기 조립 실패면 False). composer를 주면 그것으로 보고, 주지 않으면 여기서 만들어 본다
    (클라이언트만 만들고 네트워크에는 접속하지 않는다). guard_enabled·guard_model도 같다
    (LLM 판정 검사는 답변 생성기가 있을 때만 돈다).
    """
    info = config.summary()
    settings, error = _llm_settings(env)
    if composer is _BUILD:
        composer = _build_composer(settings, env)
    if guard is _BUILD:
        guard = _build_guard(settings, env)
    composer = _gate_composer(composer, guard)
    if settings is None:
        info["llm_settings_error"] = error
        info.update(_answer_info(composer))
        info.update(_guard_info(guard, composer))
        return info
    info["llm_provider"] = settings.llm_provider
    if settings.llm_provider == "openai":
        info["extract_model"] = settings.openai_extract_model
    info["embedding_provider"] = settings.embedding_provider
    if settings.embedding_provider != "hashing":
        info["embedding_model"] = settings.embedding_model_name
    info["embedding_dim"] = settings.embedding_dim
    info.update(_answer_info(composer))
    info.update(_guard_info(guard, composer))
    problem = embedding_config_error(settings, config)
    if problem:
        info["embedding_error"] = problem
    return info


def build_ops(config: ServingConfig) -> tuple[Any, Callable[[], None] | None]:
    """운영 장치 묶음(api.ops.OpsServices)과 닫기 함수. 네트워크 접속 없음(풀은 첫 사용 때 연다)."""
    from dataclasses import replace

    from housing_rag.api.ops import CoverageCache, DailyBudget, OpsServices, SharedRateLimiter
    from housing_rag.store.ops import MemoryOpsStore, PostgresOpsStore

    store: Any
    closer: Callable[[], None] | None = None
    if config.mode == "postgres":
        assert config.database_url is not None
        # 게시본 검색 풀과 따로 둔다(작게): 운영 질의가 카드 검색의 연결을 빼앗지 않게.
        pool = PostgresPool(config.database_url, replace(config, pool_max_size=2))
        store = PostgresOpsStore(pool.connection)
        closer = pool.close
    else:
        store = MemoryOpsStore(coverage={"notices": None, "competition": None})
    timeout = config.ops_timeout_s
    limits = {
        "ask": config.rate_limit_per_minute,
        "feedback": config.feedback_rate_limit_per_minute,
    }
    return (
        OpsServices(
            store=store,
            budget=DailyBudget(store, config.daily_llm_budget_usd, timeout_s=timeout),
            shared_limiter=SharedRateLimiter(
                store,
                limits,
                window_s=60,
                timeout_s=timeout,
            )
            if config.mode == "postgres"
            else None,
            coverage=CoverageCache(store.coverage, timeout_s=timeout),
            feedback_per_minute=config.feedback_rate_limit_per_minute,
            timeout_s=timeout,
        ),
        closer,
    )


_BOM = "﻿"


def normalize_env_values(env: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """값 앞뒤의 BOM(U+FEFF)·공백을 걷어낸 사본과, 바뀐 변수 이름 목록을 돌려준다.

    Windows PowerShell에서 `'값' | vercel env add ...`처럼 파이프로 넣으면 값 앞에 BOM이
    붙는다. str.strip()은 BOM을 지우지 않아 숫자·선택지 검사가 실패하고, 모델 이름·주소는
    그대로 외부로 나간다. 값은 로그에 남기지 않는다(비밀값일 수 있다).
    """
    out: dict[str, str] = {}
    changed: list[str] = []
    for name, value in env.items():
        clean = value.strip().strip(_BOM).strip() if isinstance(value, str) else value
        if clean != value:
            changed.append(name)
        out[name] = clean
    return out, sorted(changed)


def create_serving_app(
    env: Mapping[str, str] | None = None,
    *,
    env_file: str | None = ".env",
    warm: bool = True,
) -> FastAPI:
    """운영 앱. env를 주지 않으면 .env + 환경 변수(환경 변수가 이긴다)를 읽는다.

    그래프는 첫 요청 때 만든다(api.app.create_app). 이 함수는 네트워크에 접속하지 않는다.
    """
    from housing_rag.api.app import RateLimiter, create_app

    if env is None:
        from housing_rag.llm.settings import load_env

        env = load_env(env_file)
    env, normalized = normalize_env_values(env)
    if normalized:
        logger.warning(
            "환경 변수 값 앞뒤의 BOM·공백을 걷어냈다 (값을 다시 저장할 것): %s",
            ", ".join(normalized),
        )
    config = ServingConfig.from_env(env)
    # 답변 생성기는 여기서 한 번 만들어(네트워크 접속 없음) 설명과 그래프가 함께 쓴다.
    settings = _llm_settings(env)[0]
    guard = _build_guard(settings, env)
    composer = _gate_composer(_build_composer(settings, env), guard)
    info = describe(config, env, composer=composer, guard=guard)
    logger.info("serving config %s", info)
    if info.get("llm_settings_error"):
        logger.error("LLM/embedding settings invalid: %s", info["llm_settings_error"])
    if info.get("embedding_error"):
        logger.error("notice evidence card will fail: %s", info["embedding_error"])
    elif config.mode == "postgres" and info.get("embedding_provider") == "hashing":
        logger.warning(
            "HashingEmbedder on real data (%s=1): vector ranking is not semantic", ALLOW_HASHING_ENV
        )
    if config.mode == "demo":
        production = _text(env, "VERCEL_ENV") == "production"
        (logger.error if production else logger.warning)(
            "no database URL configured: serving DEMO data (mode=demo%s)",
            ", VERCEL_ENV=production" if production else "",
        )

    components: list[ServingComponents] = []

    def graph_factory() -> AskGraph:
        built = build_components(env, config, warm=warm, composer=composer, guard=guard)
        components.append(built)
        atexit.register(built.close)
        return built.graph

    ops, close_ops = build_ops(config)
    if close_ops is not None:
        atexit.register(close_ops)
    app = create_app(
        graph_factory,
        rate_limiter=RateLimiter(max_requests=config.rate_limit_per_minute, window_s=60.0),
        trust_forwarded_for=config.serverless,
        ops=ops,
    )
    app.state.serving_config = config
    app.state.serving_components = components
    app.state.ops = ops
    app.state.close_ops = close_ops  # 테스트·로컬 종료용 (운영은 atexit)

    @app.middleware("http")
    async def data_source_header(request: Any, call_next: Any) -> Any:
        # 응답 본문 계약(AskResponse)은 그대로 두고, 데모 데이터인지 헤더로 밝힌다.
        response = await call_next(request)
        response.headers[DATA_SOURCE_HEADER] = config.mode
        return response

    @app.get("/api/health", include_in_schema=False)
    async def health() -> dict[str, Any]:
        # 네트워크 접속 없이 설정만 보인다 (배포 확인용). 그래프가 만들어졌으면 답변 생성기가
        # 실제로 붙었는지를 그래프에서 다시 읽는다.
        body = {"status": "ok", "graph_built": bool(components), **info, **ops.health()}
        if components:
            graph = components[-1].graph
            body.update(_answer_info(graph.composer))
            body.update(_guard_info(graph.guard, graph.composer))
        return body

    return app


def local_app() -> FastAPI:
    """로컬 uvicorn용 팩토리: .env를 읽고 로그 필터를 단 뒤 운영 앱을 만든다.

    .venv/Scripts/python.exe -m uvicorn housing_rag.composition:local_app --factory
    로컬 docker DB로 돌리려면 HOUSING_RAG_DATABASE=local (.env에 Neon 주소도 있으므로).
    """
    from housing_rag.llm.settings import load_env

    env = load_env(".env")
    configure_logging(env)
    return create_serving_app(env)
