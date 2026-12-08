"""LLM·임베딩 공급자 설정과 팩토리.

공급자·모델 이름·단가 파일은 환경 변수(설정)로 정한다. 코드에는 기본값만 둔다.
키는 환경 변수(와 선택적으로 .env)에서만 읽고, repr/str·로그에 나오지 않게 SecretStr로 감싼다.

환경 변수
  LLM_PROVIDER              openai | anthropic | rule
                            (미지정: OPENAI_API_KEY 있으면 openai, ANTHROPIC_API_KEY 있으면
                            anthropic, 둘 다 없으면 rule)
  OPENAI_EXTRACT_MODEL      조건 추출 모델 (기본 gpt-5.4-mini)
  OPENAI_EXTRACT_REASONING_EFFORT  none | low | ... (기본 low, 빈 값이면 보내지 않음.
                            지원 값은 모델마다 다르다: gpt-5.4-mini는 none부터, gpt-6.2-sol은
                            low부터. 추론 모델이 아니면 비워 둔다)
  OPENAI_ANSWER_MODEL       답변 생성 모델 (기본 gpt-5.5, 답변 단계에서 사용)
  ANTHROPIC_EXTRACT_MODEL   ClaudeExtractor 모델 (기본 agent.conditions.CLAUDE_MODEL)
  LLM_EXTRACT_TIMEOUT_S     조건 추출 전체 마감 시간 (기본 3.5초, 그래프 extractor_timeout_s 4초 안)
  LLM_EXTRACT_MAX_RETRIES   조건 추출 일시 오류 재시도 횟수 (기본 1, 마감 안에서만)
  EMBEDDING_PROVIDER        openai | openai_compatible | upstage | local | hashing
                            (미지정: OPENAI_API_KEY 있으면 openai, 없으면 hashing.
                            openai_compatible·upstage·local은 명시만)
  OPENAI_EMBEDDING_MODEL    기본 text-embedding-3-small
  EMBEDDING_DIM             기본 1536(local은 1024). openai에서 더 작게(예: 512) 주면 API
                            dimensions로 줄여 받는다. local은 모델 차원과 같아야 한다.
  LOCAL_EMBEDDING_MODEL     기본 BAAI/bge-m3 (선택 설치 .[local-embed], torch는 처음 쓸 때 로드)
  LOCAL_EMBEDDING_BATCH_SIZE    기본 16
  LOCAL_EMBEDDING_MAX_SEQ_LENGTH 기본 비움 = 모델 기본값(bge-m3 8192)
  LOCAL_EMBEDDING_DEVICE    기본 cpu
  -- openai_compatible: OpenAI Embeddings API와 같은 본문을 받는 호스팅
     (DeepInfra https://api.deepinfra.com/v1/openai, Cloudflare Workers AI
      https://api.cloudflare.com/client/v4/accounts/<계정>/ai/v1 등). OpenAIEmbedder를
      base_url만 바꿔 그대로 쓴다(재시도·배치·정규화·사용량 기록이 같다).
  EMBEDDING_BASE_URL        필수. http(s)://호스트[/경로]. 사용자 정보·쿼리는 거절(비밀값 자리 아님)
  EMBEDDING_API_KEY_ENV     키를 읽을 환경 변수 이름 (기본 EMBEDDING_API_KEY. 예: DEEPINFRA_API_KEY)
  EMBEDDING_API_KEY         (기본 이름일 때) 키. 임베더를 만들 때 없으면 설정 오류
  EMBEDDING_MODEL           필수. 공급자 쪽 모델 이름 (예: BAAI/bge-m3, @cf/baai/bge-m3)
  EMBEDDING_DIM             알려진 고정 차원 모델(FIXED_DIM_EMBEDDING_MODELS, bge-m3=1024)은
                            생략 가능하고 다른 값이면 거절. 그 밖의 모델은 필수
  EMBEDDING_SEND_DIMENSIONS 1이면 요청에 dimensions를 보낸다 (기본 0). 고정 차원 모델에는
                            켤 수 없다(bge-m3는 MRL 학습이 아니라 잘라 받으면 품질이 무너지고,
                            더 크게 주면 DeepInfra는 0으로 채운다)
  EMBEDDING_MAX_INPUTS      요청당 입력 수 (기본 64. 공급자 배치 한도에 맞춘다)
  -- upstage: Solar Embedding (llm.upstage_embedding). 문서와 질의의 모델 id가 달라
     build_embedder(..., role="passage"|"query")로 역할을 정해야 한다. 지금은 평가
     (eval.run --embedder upstage)만 두 역할을 연결한다. 서빙·적재 경로는 연결하지 않았다.
  UPSTAGE_API_KEY           키. 임베더를 만들 때 없으면 설정 오류
  UPSTAGE_BASE_URL          기본 https://api.upstage.ai/v1
  UPSTAGE_EMBEDDING_PASSAGE_MODEL  문서(적재)용. 기본 solar-embedding-2-passage
  UPSTAGE_EMBEDDING_QUERY_MODEL    질의(검색)용. 기본 solar-embedding-2-query
  UPSTAGE_EMBEDDING_DIM     기본 1024. 이 공급자는 EMBEDDING_DIM을 읽지 않는다(.env의 OpenAI용
                            값과 섞이지 않게). 차원이 문서화된 모델은 다른 값이면 거절하고,
                            두 모델의 차원이 서로 다르면 거절한다. dimensions는 보내지 않는다
  UPSTAGE_EMBEDDING_MAX_INPUTS   요청당 입력 수 (기본 100 = API 한도)
  UPSTAGE_EMBEDDING_MAX_RETRIES  429·5xx·연결 오류 재시도 (기본 8: 분당 한도 창 하나를 넘긴다)
  EMBEDDING_CACHE_PATH      영속 임베딩 캐시(SQLite). openai·openai_compatible·upstage·local에만
                            쓴다. upstage 캐시 namespace에는 역할(passage|query)이 들어간다.
                            openai_compatible 캐시 namespace에는 base_url 호스트가 들어간다
                            (같은 모델 이름이라도 호스팅마다 수치가 조금 다를 수 있다).
                            비움: 실제 클라이언트로 만들 때 data/cache/embeddings.sqlite,
                            build_embedder에 client를 주입하면(테스트) 캐시 없음.
                            off: 끔. 경로: 그 파일(주입 client여도 사용).
  EMBEDDING_TIMEOUT_S       요청당 타임아웃 (기본 60초)
  EMBEDDING_MAX_RETRIES     429·5xx·연결 오류 재시도 횟수 (기본 5)
  EMBEDDING_MAX_CONCURRENCY 동시 요청 수 (기본 1. 2 이상이면 BatchingEmbedder로 감싼다)
  LLM_PRICES_FILE           단가표 TOML 경로 (기본 housing_rag/llm/prices.toml)

기본 추출 모델 근거: 조건 추출은 짧은 질문에서 고정 스키마를 채우는 일이라 큰 모델이 필요
없고, 그래프가 추출에 4초만 준다. gpt-5.4-mini는 structured outputs를 지원하고 reasoning
effort를 낮게 둘 수 있어 지연이 짧다(모델 문서). 단가는 prices.toml 참고. nano는 더 싸지만
한국어 가구 상황 표현의 정규화 품질을 평가셋으로 확인한 뒤에 바꾼다.
.env에 OPENAI_EXTRACT_MODEL을 주면 그 값이 이긴다(현재 .env는 사용자 선택 gpt-6.2-sol).
effort 기본값 low는 두 모델이 모두 받는 가장 낮은 값이다(gpt-6.2-sol은 none을 400으로 거절).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import SecretStr

from housing_rag.domain import Embedder
from housing_rag.store.embedding import OpenAIEmbedder
from housing_rag.store.schema import canonical_embedding_model

LLMProvider = Literal["openai", "anthropic", "rule"]
EmbeddingProvider = Literal["openai", "openai_compatible", "upstage", "local", "hashing"]
EMBEDDING_PROVIDERS: tuple[str, ...] = (
    "openai",
    "openai_compatible",
    "upstage",
    "local",
    "hashing",
)

DEFAULT_OPENAI_EXTRACT_MODEL = "gpt-5.4-mini"
DEFAULT_OPENAI_ANSWER_MODEL = "gpt-5.5"
DEFAULT_OPENAI_EMBEDDING_MODEL = "text-embedding-3-small"
DEFAULT_EMBEDDING_DIM = 1536
DEFAULT_LOCAL_EMBEDDING_MODEL = "BAAI/bge-m3"
DEFAULT_LOCAL_EMBEDDING_DIM = 1024
DEFAULT_EMBEDDING_API_KEY_ENV = "EMBEDDING_API_KEY"
DEFAULT_COMPATIBLE_MAX_INPUTS = 64
# upstage 기본값 (llm.upstage_embedding이 이 모듈을 import하므로 여기 둔다)
DEFAULT_UPSTAGE_BASE_URL = "https://api.upstage.ai/v1"
DEFAULT_UPSTAGE_PASSAGE_MODEL = "solar-embedding-2-passage"
DEFAULT_UPSTAGE_QUERY_MODEL = "solar-embedding-2-query"
DEFAULT_UPSTAGE_EMBEDDING_DIM = 1024
DEFAULT_UPSTAGE_MAX_INPUTS = 100
DEFAULT_UPSTAGE_MAX_RETRIES = 8
# 출력 차원이 고정이고 dimensions(차원 축소)를 지원하지 않는 공개 모델. 키는
# store.schema.canonical_embedding_model 형식 (소문자, '@cf/' 같은 호스팅 접두어 없음).
FIXED_DIM_EMBEDDING_MODELS: dict[str, int] = {"baai/bge-m3": 1024}
_CACHE_OFF = frozenset({"off", "none", "false", "0", "no"})
_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"", "0", "false", "no", "off"})
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _secret(value: str | None) -> SecretStr | None:
    value = (value or "").strip()
    return SecretStr(value) if value else None


def _choice(env: Mapping[str, str], name: str, allowed: tuple[str, ...]) -> str | None:
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return None
    if raw not in allowed:
        raise ValueError(f"{name}={raw!r}: {', '.join(allowed)} 중 하나여야 한다")
    return raw


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    return int(raw) if raw else default


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    raw = (env.get(name) or "").strip()
    return float(raw) if raw else default


def _str(env: Mapping[str, str], name: str, default: str) -> str:
    return (env.get(name) or "").strip() or default


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise ValueError(f"{name}={raw!r}: 1/0 (true/false) 중 하나여야 한다")


def base_url_host(base_url: str) -> str:
    """'https://api.deepinfra.com/v1/openai' → 'api.deepinfra.com' (포트가 있으면 포함, 소문자)."""
    parts = urlsplit(base_url.strip())
    host = (parts.hostname or "").lower()
    return f"{host}:{parts.port}" if parts.port else host


def check_base_url(base_url: str, name: str = "EMBEDDING_BASE_URL") -> str:
    """OpenAI 호환 base_url 검사. 사용자 정보·쿼리·조각은 거절한다(키는 API 키 변수로만)."""
    url = base_url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"{name}은 http(s)://호스트[/경로] 형식이어야 한다")
    if parts.username or parts.password or parts.query or parts.fragment:
        key_hint = (
            "EMBEDDING_API_KEY_ENV가 가리키는 변수에"
            if name == "EMBEDDING_BASE_URL"
            else "API 키 변수에"
        )
        raise ValueError(f"{name}에 사용자 정보·쿼리·조각을 넣지 않는다 (키는 {key_hint})")
    return url.rstrip("/")


def fixed_embedding_dim(model: str) -> int | None:
    """출력 차원이 고정된 알려진 모델이면 그 차원 (dimensions를 보내면 안 되는 모델)."""
    return FIXED_DIM_EMBEDDING_MODELS.get(canonical_embedding_model(model))


class OpenAICompatibleEmbedder(OpenAIEmbedder):
    """OpenAI Embeddings API와 같은 본문을 받는 호스팅(DeepInfra·Cloudflare 등)용 OpenAIEmbedder.

    요청 본문은 OpenAIEmbedder와 같다: model, input(문자열 배열), encoding_format="float",
    (send_dimensions일 때만) dimensions. encoding_format을 명시하는 이유: openai SDK는 값이
    없으면 base64로 요청하는데, float만 받는 호환 엔드포인트가 있다.
    차이는 공급자 이름(사용량 기록·schema_meta)과 캐시 namespace(base_url 호스트 포함)뿐이다.
    """

    provider = "openai_compatible"

    def __init__(self, client: Any, *, base_url: str, **kwargs: Any) -> None:
        super().__init__(client, **kwargs)
        self.base_url = base_url
        self.host = base_url_host(base_url)

    @property
    def cache_namespace(self) -> str:
        return f"{self.provider}|{self.host}|{self.model}|{self.dimension}"


def load_env(env_file: str | Path | None = ".env") -> dict[str, str]:
    """.env 값 위에 프로세스 환경 변수를 덮는다(환경 변수가 이긴다). os.environ은 바꾸지 않는다."""
    merged: dict[str, str] = {}
    if env_file is not None and Path(env_file).is_file():
        from dotenv import dotenv_values

        merged.update({k: v for k, v in dotenv_values(env_file).items() if v is not None})
    merged.update(os.environ)
    return merged


@dataclass(frozen=True)
class LLMSettings:
    llm_provider: LLMProvider = "rule"
    embedding_provider: EmbeddingProvider = "hashing"
    openai_api_key: SecretStr | None = field(default=None, repr=False)
    anthropic_api_key: SecretStr | None = field(default=None, repr=False)
    openai_extract_model: str = DEFAULT_OPENAI_EXTRACT_MODEL
    openai_extract_reasoning_effort: str | None = "low"
    openai_answer_model: str = DEFAULT_OPENAI_ANSWER_MODEL
    anthropic_extract_model: str | None = None  # None → agent.conditions.CLAUDE_MODEL
    extract_timeout_s: float = 3.5
    extract_max_retries: int = 1
    openai_embedding_model: str = DEFAULT_OPENAI_EMBEDDING_MODEL
    embedding_dim: int = DEFAULT_EMBEDDING_DIM
    # openai_compatible 전용
    embedding_base_url: str | None = None
    embedding_api_key: SecretStr | None = field(default=None, repr=False)
    embedding_api_key_env: str = DEFAULT_EMBEDDING_API_KEY_ENV
    compatible_embedding_model: str | None = None
    embedding_send_dimensions: bool = False
    embedding_max_inputs: int = DEFAULT_COMPATIBLE_MAX_INPUTS
    # upstage 전용 (차원은 embedding_dim을 쓴다: from_env가 UPSTAGE_EMBEDDING_DIM에서 채운다)
    upstage_api_key: SecretStr | None = field(default=None, repr=False)
    upstage_base_url: str = DEFAULT_UPSTAGE_BASE_URL
    upstage_embedding_passage_model: str = DEFAULT_UPSTAGE_PASSAGE_MODEL
    upstage_embedding_query_model: str = DEFAULT_UPSTAGE_QUERY_MODEL
    upstage_embedding_max_inputs: int = DEFAULT_UPSTAGE_MAX_INPUTS
    upstage_embedding_max_retries: int = DEFAULT_UPSTAGE_MAX_RETRIES
    embedding_timeout_s: float = 60.0
    embedding_max_retries: int = 5
    embedding_max_concurrency: int = 1
    local_embedding_model: str = DEFAULT_LOCAL_EMBEDDING_MODEL
    local_embedding_batch_size: int = 16
    local_embedding_max_seq_length: int | None = None
    local_embedding_device: str = "cpu"
    embedding_cache_enabled: bool = True
    embedding_cache_path: Path | None = None  # None = 자동(build_embedder 참고)
    prices_file: Path | None = None

    def __post_init__(self) -> None:
        if self.embedding_dim <= 0:
            raise ValueError("EMBEDDING_DIM은 양수")
        if self.extract_timeout_s <= 0 or self.embedding_timeout_s <= 0:
            raise ValueError("타임아웃은 양수")
        if min(self.extract_max_retries, self.embedding_max_retries) < 0:
            raise ValueError("재시도 횟수는 0 이상")
        if self.embedding_max_concurrency <= 0:
            raise ValueError("EMBEDDING_MAX_CONCURRENCY는 양수")
        if self.local_embedding_batch_size <= 0:
            raise ValueError("LOCAL_EMBEDDING_BATCH_SIZE는 양수")
        if self.local_embedding_max_seq_length is not None and (
            self.local_embedding_max_seq_length <= 0
        ):
            raise ValueError("LOCAL_EMBEDDING_MAX_SEQ_LENGTH는 양수")
        if self.embedding_max_inputs <= 0:
            raise ValueError("EMBEDDING_MAX_INPUTS는 양수")
        if self.embedding_provider == "openai_compatible":
            self._check_compatible()
        if self.embedding_provider == "upstage":
            self._check_upstage()

    def _check_upstage(self) -> None:
        from housing_rag.llm.upstage_embedding import UPSTAGE_MAX_INPUTS, upstage_fixed_dim

        object.__setattr__(
            self, "upstage_base_url", check_base_url(self.upstage_base_url, "UPSTAGE_BASE_URL")
        )
        if not 0 < self.upstage_embedding_max_inputs <= UPSTAGE_MAX_INPUTS:
            raise ValueError(f"UPSTAGE_EMBEDDING_MAX_INPUTS는 1~{UPSTAGE_MAX_INPUTS}")
        if self.upstage_embedding_max_retries < 0:
            raise ValueError("UPSTAGE_EMBEDDING_MAX_RETRIES는 0 이상")
        for name, model in (
            ("UPSTAGE_EMBEDDING_PASSAGE_MODEL", self.upstage_embedding_passage_model),
            ("UPSTAGE_EMBEDDING_QUERY_MODEL", self.upstage_embedding_query_model),
        ):
            if not model.strip():
                raise ValueError(f"EMBEDDING_PROVIDER=upstage: {name}이 비어 있다")
            fixed = upstage_fixed_dim(model)
            if fixed is not None and fixed != self.embedding_dim:
                raise ValueError(
                    f"{model}의 출력 차원은 {fixed}로 고정이다 "
                    f"(UPSTAGE_EMBEDDING_DIM={self.embedding_dim}). Upstage 임베딩은 "
                    "dimensions(차원 축소)를 문서화하지 않았다"
                )

    def _check_compatible(self) -> None:
        if not self.embedding_base_url:
            raise ValueError("EMBEDDING_PROVIDER=openai_compatible: EMBEDDING_BASE_URL이 필요하다")
        object.__setattr__(self, "embedding_base_url", check_base_url(self.embedding_base_url))
        if not (self.compatible_embedding_model or "").strip():
            raise ValueError("EMBEDDING_PROVIDER=openai_compatible: EMBEDDING_MODEL이 필요하다")
        if not _ENV_NAME.fullmatch(self.embedding_api_key_env):
            raise ValueError("EMBEDDING_API_KEY_ENV는 환경 변수 이름이어야 한다")
        fixed = fixed_embedding_dim(self.compatible_embedding_model or "")
        if fixed is not None:
            if self.embedding_dim != fixed:
                raise ValueError(
                    f"{self.compatible_embedding_model}의 출력 차원은 {fixed}로 고정이다 "
                    f"(EMBEDDING_DIM={self.embedding_dim})"
                )
            if self.embedding_send_dimensions:
                raise ValueError(
                    f"{self.compatible_embedding_model}는 dimensions를 지원하지 않는다 "
                    "(EMBEDDING_SEND_DIMENSIONS=0)"
                )

    @property
    def embedding_model_name(self) -> str:
        """서빙·적재 임베더의 모델 이름 (schema_meta.embedding_model과 비교하는 값)."""
        if self.embedding_provider == "openai":
            return self.openai_embedding_model
        if self.embedding_provider == "openai_compatible":
            return (self.compatible_embedding_model or "").strip()
        if self.embedding_provider == "upstage":
            return self.upstage_embedding_passage_model  # 색인에 들어가는 쪽(문서 모델)
        if self.embedding_provider == "local":
            return self.local_embedding_model
        # store.repository.embedding_identity_of(HashingEmbedder(d))와 같은 규칙 (차원은 따로 비교)
        return str(self.embedding_provider)

    @property
    def embedding_identity(self) -> tuple[str, str]:
        """(공급자, 모델). repository.set_embedding_identity / 서빙 검사에 쓴다."""
        return str(self.embedding_provider), self.embedding_model_name

    def __repr__(self) -> str:  # 키는 설정 여부만 보인다
        shown = ", ".join(
            f"{name}={getattr(self, name)!r}"
            for name in self.__dataclass_fields__
            if not name.endswith("_api_key")
        )
        keys = (
            f"openai_api_key={'<set>' if self.openai_api_key else None}, "
            f"anthropic_api_key={'<set>' if self.anthropic_api_key else None}, "
            f"embedding_api_key={'<set>' if self.embedding_api_key else None}, "
            f"upstage_api_key={'<set>' if self.upstage_api_key else None}"
        )
        return f"LLMSettings({shown}, {keys})"

    __str__ = __repr__

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None, *, env_file: str | Path | None = ".env"
    ) -> LLMSettings:
        """environ을 주면 그것만 읽는다. 없으면 .env + os.environ (load_env)."""
        env = dict(environ) if environ is not None else load_env(env_file)
        openai_key = _secret(env.get("OPENAI_API_KEY"))
        anthropic_key = _secret(env.get("ANTHROPIC_API_KEY"))

        llm = _choice(env, "LLM_PROVIDER", ("openai", "anthropic", "rule"))
        if llm is None:
            llm = "openai" if openai_key else "anthropic" if anthropic_key else "rule"
        emb = _choice(env, "EMBEDDING_PROVIDER", EMBEDDING_PROVIDERS)
        if emb is None:
            emb = "openai" if openai_key else "hashing"
        default_dim = DEFAULT_LOCAL_EMBEDDING_DIM if emb == "local" else DEFAULT_EMBEDDING_DIM
        compatible_model = (env.get("EMBEDDING_MODEL") or "").strip() or None
        key_env = _str(env, "EMBEDDING_API_KEY_ENV", DEFAULT_EMBEDDING_API_KEY_ENV)
        if emb == "openai_compatible":
            fixed = fixed_embedding_dim(compatible_model or "")
            if fixed is not None:
                default_dim = fixed
            elif compatible_model and not (env.get("EMBEDDING_DIM") or "").strip():
                raise ValueError(
                    "EMBEDDING_PROVIDER=openai_compatible: 이 모델은 EMBEDDING_DIM이 필요하다"
                )
        dim_name = "EMBEDDING_DIM"
        if emb == "upstage":
            from housing_rag.llm.upstage_embedding import upstage_fixed_dim

            dim_name = "UPSTAGE_EMBEDDING_DIM"
            passage = _str(env, "UPSTAGE_EMBEDDING_PASSAGE_MODEL", DEFAULT_UPSTAGE_PASSAGE_MODEL)
            fixed = upstage_fixed_dim(passage)
            if fixed is not None:
                default_dim = fixed
            elif not (env.get(dim_name) or "").strip():
                raise ValueError(
                    f"EMBEDDING_PROVIDER=upstage: {passage}는 차원이 문서화되지 않은 모델이라 "
                    "UPSTAGE_EMBEDDING_DIM이 필요하다"
                )
        cache_raw = (env.get("EMBEDDING_CACHE_PATH") or "").strip()
        seq_raw = (env.get("LOCAL_EMBEDDING_MAX_SEQ_LENGTH") or "").strip()

        effort_raw = env.get("OPENAI_EXTRACT_REASONING_EFFORT")
        effort = "low" if effort_raw is None else (effort_raw.strip() or None)
        prices = (env.get("LLM_PRICES_FILE") or "").strip()

        return cls(
            llm_provider=llm,  # type: ignore[arg-type]
            embedding_provider=emb,  # type: ignore[arg-type]
            openai_api_key=openai_key,
            anthropic_api_key=anthropic_key,
            openai_extract_model=_str(env, "OPENAI_EXTRACT_MODEL", DEFAULT_OPENAI_EXTRACT_MODEL),
            openai_extract_reasoning_effort=effort,
            openai_answer_model=_str(env, "OPENAI_ANSWER_MODEL", DEFAULT_OPENAI_ANSWER_MODEL),
            anthropic_extract_model=(env.get("ANTHROPIC_EXTRACT_MODEL") or "").strip() or None,
            extract_timeout_s=_float(env, "LLM_EXTRACT_TIMEOUT_S", 3.5),
            extract_max_retries=_int(env, "LLM_EXTRACT_MAX_RETRIES", 1),
            openai_embedding_model=_str(
                env, "OPENAI_EMBEDDING_MODEL", DEFAULT_OPENAI_EMBEDDING_MODEL
            ),
            embedding_dim=_int(env, dim_name, default_dim),
            embedding_base_url=(env.get("EMBEDDING_BASE_URL") or "").strip() or None,
            embedding_api_key=(_secret(env.get(key_env)) if _ENV_NAME.fullmatch(key_env) else None),
            embedding_api_key_env=key_env,
            compatible_embedding_model=compatible_model,
            embedding_send_dimensions=_bool(env, "EMBEDDING_SEND_DIMENSIONS", False),
            embedding_max_inputs=_int(env, "EMBEDDING_MAX_INPUTS", DEFAULT_COMPATIBLE_MAX_INPUTS),
            upstage_api_key=_secret(env.get("UPSTAGE_API_KEY")),
            upstage_base_url=_str(env, "UPSTAGE_BASE_URL", DEFAULT_UPSTAGE_BASE_URL),
            upstage_embedding_passage_model=_str(
                env, "UPSTAGE_EMBEDDING_PASSAGE_MODEL", DEFAULT_UPSTAGE_PASSAGE_MODEL
            ),
            upstage_embedding_query_model=_str(
                env, "UPSTAGE_EMBEDDING_QUERY_MODEL", DEFAULT_UPSTAGE_QUERY_MODEL
            ),
            upstage_embedding_max_inputs=_int(
                env, "UPSTAGE_EMBEDDING_MAX_INPUTS", DEFAULT_UPSTAGE_MAX_INPUTS
            ),
            upstage_embedding_max_retries=_int(
                env, "UPSTAGE_EMBEDDING_MAX_RETRIES", DEFAULT_UPSTAGE_MAX_RETRIES
            ),
            embedding_timeout_s=_float(env, "EMBEDDING_TIMEOUT_S", 60.0),
            embedding_max_retries=_int(env, "EMBEDDING_MAX_RETRIES", 5),
            embedding_max_concurrency=_int(env, "EMBEDDING_MAX_CONCURRENCY", 1),
            local_embedding_model=_str(env, "LOCAL_EMBEDDING_MODEL", DEFAULT_LOCAL_EMBEDDING_MODEL),
            local_embedding_batch_size=_int(env, "LOCAL_EMBEDDING_BATCH_SIZE", 16),
            local_embedding_max_seq_length=int(seq_raw) if seq_raw else None,
            local_embedding_device=_str(env, "LOCAL_EMBEDDING_DEVICE", "cpu"),
            embedding_cache_enabled=cache_raw.lower() not in _CACHE_OFF,
            embedding_cache_path=(
                Path(cache_raw) if cache_raw and cache_raw.lower() not in _CACHE_OFF else None
            ),
            prices_file=Path(prices) if prices else None,
        )


# ---------------------------------------------------------------------------
# 팩토리
# ---------------------------------------------------------------------------


def build_usage_meter(settings: LLMSettings):  # -> UsageMeter
    from housing_rag.llm.usage import PriceTable, UsageMeter

    return UsageMeter(PriceTable.load(settings.prices_file))


def _openai_client(settings: LLMSettings, purpose: str) -> Any:
    if settings.openai_api_key is None:
        raise ValueError(f"{purpose}: OPENAI_API_KEY가 비어 있다 (.env 또는 환경 변수)")
    import openai

    # SDK 자체 재시도는 끈다. 재시도·마감은 어댑터가 맡는다(테스트 가능·마감 준수).
    return openai.OpenAI(api_key=settings.openai_api_key.get_secret_value(), max_retries=0)


def _compatible_client(settings: LLMSettings) -> Any:
    if settings.embedding_api_key is None:
        raise ValueError(
            f"EMBEDDING_PROVIDER=openai_compatible: {settings.embedding_api_key_env}가 비어 있다 "
            "(.env 또는 환경 변수)"
        )
    import openai

    return openai.OpenAI(
        api_key=settings.embedding_api_key.get_secret_value(),
        base_url=settings.embedding_base_url,
        max_retries=0,
    )


def _upstage_client(settings: LLMSettings) -> Any:
    if settings.upstage_api_key is None:
        raise ValueError(
            "EMBEDDING_PROVIDER=upstage: UPSTAGE_API_KEY가 비어 있다 (.env 또는 환경 변수)"
        )
    import openai

    return openai.OpenAI(
        api_key=settings.upstage_api_key.get_secret_value(),
        base_url=settings.upstage_base_url,
        max_retries=0,
    )


def build_extractor(settings: LLMSettings, client: Any = None, meter: Any = None):
    """설정의 LLM 공급자로 ConditionExtractor를 만든다. client를 주면 그것을 쓴다(테스트)."""
    from housing_rag.agent import conditions

    if settings.llm_provider == "rule":
        return conditions.RuleBasedExtractor()
    if settings.llm_provider == "openai":
        return conditions.OpenAIExtractor(
            client if client is not None else _openai_client(settings, "LLM_PROVIDER=openai"),
            model=settings.openai_extract_model,
            reasoning_effort=settings.openai_extract_reasoning_effort,
            timeout_s=settings.extract_timeout_s,
            max_retries=settings.extract_max_retries,
            meter=meter,
        )
    if settings.llm_provider == "anthropic":
        if client is None:
            if settings.anthropic_api_key is None:
                raise ValueError("LLM_PROVIDER=anthropic: ANTHROPIC_API_KEY가 비어 있다")
            import anthropic

            client = anthropic.Anthropic(
                api_key=settings.anthropic_api_key.get_secret_value(),
                timeout=settings.extract_timeout_s,
                max_retries=0,
            )
        return conditions.ClaudeExtractor(
            client, model=settings.anthropic_extract_model or conditions.CLAUDE_MODEL
        )
    raise ValueError(f"알 수 없는 LLM_PROVIDER: {settings.llm_provider}")


def build_embedder(
    settings: LLMSettings, client: Any = None, meter: Any = None, *, role: str | None = None
) -> Embedder:
    """설정의 임베딩 공급자로 Embedder를 만든다. client를 주면 그것을 쓴다(테스트).

    role은 upstage 전용이고 필수다: "passage"(문서 모델, 캐시로 감싼다) | "query"(질의 모델,
    캐시 없음 — 질의는 매번 실제로 호출해 지연을 잰다). 다른 공급자에 role을 주면 거절한다.
    role 없이 upstage를 만들 수 없으므로, 문서 모델로 질문을 임베딩하는 실수가 조용히 지나가지
    않는다(서빙·적재 경로는 role을 주지 않는다 = 아직 upstage를 쓸 수 없다).

    openai·local은 영속 캐시(store.embedding_cache.CachedEmbedder)로 감싼다. 캐시 경로 규칙:
    EMBEDDING_CACHE_PATH=off → 없음 / 경로 → 그 파일 / 비움 → client를 주입하지 않았으면
    data/cache/embeddings.sqlite, 주입했으면 없음(가짜 벡터가 실제 캐시에 섞이지 않게).
    캐시 파일을 열 수 없으면(읽기 전용 배포 파일시스템 등) 경고만 남기고 캐시 없이 쓴다.
    """
    from housing_rag.store import embedding

    if settings.embedding_provider == "upstage":
        return _build_upstage_embedder(settings, client, meter, role)
    if role is not None:
        raise ValueError(
            f"role은 upstage 전용이다 (EMBEDDING_PROVIDER={settings.embedding_provider})"
        )
    if settings.embedding_provider == "hashing":
        return embedding.HashingEmbedder(dimension=settings.embedding_dim)
    if settings.embedding_provider == "local":
        local = embedding.SentenceTransformerEmbedder(
            settings.local_embedding_model,
            dimension=settings.embedding_dim,
            batch_size=settings.local_embedding_batch_size,
            max_seq_length=settings.local_embedding_max_seq_length,
            device=settings.local_embedding_device,
            model_factory=client,  # 테스트: 가짜 모델 팩토리
        )
        return _with_cache(settings, local, injected=client is not None)
    if settings.embedding_provider in ("openai", "openai_compatible"):
        common: dict[str, Any] = {
            "dimension": settings.embedding_dim,
            "timeout_s": settings.embedding_timeout_s,
            "max_retries": settings.embedding_max_retries,
            "meter": meter,
        }
        if settings.embedding_provider == "openai":
            inner: embedding.OpenAIEmbedder = embedding.OpenAIEmbedder(
                client
                if client is not None
                else _openai_client(settings, "EMBEDDING_PROVIDER=openai"),
                model=settings.openai_embedding_model,
                **common,
            )
        else:
            assert settings.embedding_base_url is not None
            inner = OpenAICompatibleEmbedder(
                client if client is not None else _compatible_client(settings),
                base_url=settings.embedding_base_url,
                model=settings.embedding_model_name,
                send_dimensions=settings.embedding_send_dimensions,
                max_inputs=settings.embedding_max_inputs,
                **common,
            )
        cached = _with_cache(settings, inner, injected=client is not None)
        if cached is not inner or settings.embedding_max_concurrency == 1:
            return cached
        # 동시성만 BatchingEmbedder에 맡기고 재시도는 OpenAIEmbedder 한 곳에서 한다.
        return embedding.BatchingEmbedder(
            inner,
            batch_size=inner.max_inputs,
            max_concurrency=settings.embedding_max_concurrency,
            max_retries=0,
        )
    raise ValueError(f"알 수 없는 EMBEDDING_PROVIDER: {settings.embedding_provider}")


def _build_upstage_embedder(
    settings: LLMSettings, client: Any, meter: Any, role: str | None
) -> Embedder:
    from housing_rag.llm.upstage_embedding import UPSTAGE_ROLES, UpstageEmbedder

    if role not in UPSTAGE_ROLES:
        raise ValueError(
            "EMBEDDING_PROVIDER=upstage: 문서와 질의의 모델이 달라 build_embedder(..., role=) "
            f"({', '.join(UPSTAGE_ROLES)})이 필요하다. 서빙·적재 경로에는 아직 연결하지 않았다"
        )
    inner = UpstageEmbedder(
        client if client is not None else _upstage_client(settings),
        role=role,  # type: ignore[arg-type]
        base_url=settings.upstage_base_url,
        model=(
            settings.upstage_embedding_passage_model
            if role == "passage"
            else settings.upstage_embedding_query_model
        ),
        dimension=settings.embedding_dim,
        max_inputs=settings.upstage_embedding_max_inputs,
        max_retries=settings.upstage_embedding_max_retries,
        timeout_s=settings.embedding_timeout_s,
        meter=meter,
    )
    if role == "query":
        return inner
    return _with_cache(settings, inner, injected=client is not None)


def embedding_cache_path(settings: LLMSettings, *, injected: bool) -> Path | None:
    """build_embedder가 쓸 캐시 파일 경로(없으면 None). 규칙은 build_embedder docstring."""
    from housing_rag.store.embedding_cache import DEFAULT_CACHE_PATH

    if not settings.embedding_cache_enabled:
        return None
    if settings.embedding_cache_path is not None:
        return settings.embedding_cache_path
    return None if injected else DEFAULT_CACHE_PATH


def _with_cache(settings: LLMSettings, inner: Embedder, *, injected: bool) -> Embedder:
    path = embedding_cache_path(settings, injected=injected)
    if path is None:
        return inner
    import logging
    import sqlite3

    from housing_rag.store.embedding_cache import CachedEmbedder, SqliteEmbeddingCache

    try:
        cache = SqliteEmbeddingCache(path)
    except (OSError, sqlite3.Error) as exc:
        logging.getLogger(__name__).warning(
            "임베딩 캐시를 열 수 없어 캐시 없이 진행: %s (%s)", path, type(exc).__name__
        )
        return inner
    return CachedEmbedder(inner, cache, max_concurrency=settings.embedding_max_concurrency)
