"""Upstage Solar Embedding 어댑터 (OpenAI Embeddings 호환 엔드포인트, 문서·질의 비대칭 모델).

    python -m housing_rag.eval.run --retriever hybrid,vector --embedder upstage
        --storage halfvec --name emb-upstage2-1024-halfvec  (한 줄로)

공식 문서에서 확인한 것 (2026-12-08, console.upstage.ai/docs/capabilities/embeddings,
console.upstage.ai/api/embeddings, console.upstage.ai/docs/models/history):
  - POST https://api.upstage.ai/v1/embeddings, Authorization: Bearer <키>, OpenAI SDK 호환
    (공식 예제가 openai.OpenAI(base_url="https://api.upstage.ai/v1")).
  - 문서는 solar-embedding-2-passage, 질문은 solar-embedding-2-query로 임베딩한다(모델 id가
    역할마다 다르다). 둘 다 1,024차원. 별칭(embedding-passage/-query)은 2026-12-31(UTC)에 끝나는
    1세대를 가리키므로 쓰지 않는다.
  - 문서화된 요청 파라미터는 model, input뿐이다. dimensions(차원 축소)는 문서에 없어 보내지
    않는다 → 차원을 줄인 설정(기준선의 '512 halfvec'과 같은 차원)은 만들지 않는다.
  - 요청당 입력 100개 이하, 요청 전체 204,800 토큰 미만, 빈 문자열 불가.
  - 벡터는 단위 길이(내적 = 코사인). OpenAIEmbedder가 어차피 L2 정규화한다.
  - 한도 RPM 100 / TPM 300,000 (조직 단위, 초과 시 429. 추가 벌칙 기간은 없다).
확인하지 못한 것 (기본값을 보수적으로 잡았다):
  - 입력 1개당 토큰 한도: API 레퍼런스 4,000, 모델 이력 8,000. 4,000으로 둔다
    (토큰 상한이 이를 넘을 수 있는 입력은 혼자 요청 → 400이면 어느 입력인지 안다).
  - 토크나이저 비공개: 요청 나누기는 UTF-8 바이트 상한으로, 실제 토큰 수는 응답 usage로 센다.
  - encoding_format: 문서에 없다. OpenAIEmbedder는 "float"를 명시한다(SDK 기본은 base64).
  - 단가의 통화 단위: upstage.ai/pricing은 'Embed 2 0.02 / 1M tokens'만 적고 통화 기호가 없다.
    그래서 llm/prices.toml(USD 표)에 적지 않았고 비용은 '알 수 없음'으로 보고된다.

OpenAIEmbedder와 다른 동작
  - 캐시 namespace에 역할(passage|query)이 들어간다: 문서 벡터와 질의 벡터가 섞이지 않는다.
  - HTTP 403은 UpstageAccessDenied(EmbeddingRequestError)로 바꾼다. 재시도하지 않는다.
    크레딧이 없으면 403 {"code":"api_key_is_not_allowed", "message":"... insufficient credit"}가
    온다. 메시지에는 응답의 code만 넣는다(서버 메시지 원문·키·입력 원문은 넣지 않는다).
  - 429의 X-Upstage-RateLimit-Retry-After-* 헤더(Unix 초)는 읽지 않는다. 지수 백오프로
    기다린다. 기본 재시도 8회(0.5→30초, 합 약 90초)는 분당 한도 창 하나를 넘긴다.
    그래도 넘치면 RateLimited가 나고, 성공한 묶음은 캐시에 남아 다시 돌리면 이어진다.
"""

from __future__ import annotations

from typing import Any, Literal

from housing_rag.llm.settings import (
    DEFAULT_UPSTAGE_BASE_URL,
    DEFAULT_UPSTAGE_MAX_RETRIES,
    OpenAICompatibleEmbedder,
)
from housing_rag.store.embedding import EmbeddingRequestError

UpstageRole = Literal["passage", "query"]
UPSTAGE_ROLES: tuple[UpstageRole, ...] = ("passage", "query")
# 공식 문서에 차원이 적힌 모델만. 여기 없는 모델은 UPSTAGE_EMBEDDING_DIM을 반드시 준다.
UPSTAGE_EMBEDDING_DIMS: dict[str, int] = {
    "solar-embedding-2-passage": 1024,
    "solar-embedding-2-query": 1024,
}
UPSTAGE_MAX_INPUTS = 100
UPSTAGE_MAX_REQUEST_TOKENS = 204_799  # '204,800 미만'
UPSTAGE_MAX_INPUT_TOKENS = 4000
INSUFFICIENT_CREDIT_CODE = "api_key_is_not_allowed"


class UpstageAccessDenied(EmbeddingRequestError):
    """Upstage가 HTTP 403으로 거절했다(크레딧 부족으로 키 정지 등). 재시도 대상이 아니다."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


def upstage_fixed_dim(model: str) -> int | None:
    return UPSTAGE_EMBEDDING_DIMS.get(model.strip().lower())


def _error_code(exc: BaseException | None) -> str | None:
    """openai.APIStatusError의 응답 code (문자열일 때만). 서버 메시지 원문은 쓰지 않는다."""
    code = getattr(exc, "code", None)
    if not isinstance(code, str):
        body = getattr(exc, "body", None)
        code = body.get("code") if isinstance(body, dict) else None
    return code if isinstance(code, str) and code.replace("_", "").isalnum() else None


class UpstageEmbedder(OpenAICompatibleEmbedder):
    """Upstage 임베딩 한 역할(문서 또는 질의)용 임베더. 요청 본문: model, input, encoding_format."""

    provider = "upstage"

    def __init__(
        self,
        client: Any,
        *,
        role: UpstageRole,
        model: str,
        dimension: int,
        base_url: str = DEFAULT_UPSTAGE_BASE_URL,
        **kwargs: Any,
    ) -> None:
        if role not in UPSTAGE_ROLES:
            raise ValueError(f"role={role!r}: {', '.join(UPSTAGE_ROLES)} 중 하나여야 한다")
        fixed = upstage_fixed_dim(model)
        if fixed is not None and dimension != fixed:
            raise ValueError(f"{model}의 출력 차원은 {fixed}로 고정이다 (설정 {dimension})")
        if kwargs.pop("send_dimensions", False):
            raise ValueError("Upstage 임베딩은 dimensions 파라미터가 문서에 없다 (보내지 않는다)")
        kwargs.setdefault("max_inputs", UPSTAGE_MAX_INPUTS)
        kwargs.setdefault("max_request_tokens", UPSTAGE_MAX_REQUEST_TOKENS)
        kwargs.setdefault("max_input_tokens", UPSTAGE_MAX_INPUT_TOKENS)
        kwargs.setdefault("max_retries", DEFAULT_UPSTAGE_MAX_RETRIES)
        if kwargs["max_inputs"] > UPSTAGE_MAX_INPUTS:
            raise ValueError(f"Upstage 임베딩은 요청당 입력 {UPSTAGE_MAX_INPUTS}개까지다")
        super().__init__(
            client,
            base_url=base_url,
            model=model,
            dimension=dimension,
            send_dimensions=False,
            **kwargs,
        )
        self.role: UpstageRole = role

    @property
    def cache_namespace(self) -> str:
        return f"{self.provider}|{self.host}|{self.role}|{self.model}|{self.dimension}"

    def _embed_request(
        self, items: list[tuple[int, str]], timeout_s: float | None
    ) -> list[list[float]]:
        try:
            return super()._embed_request(items, timeout_s)
        except EmbeddingRequestError as exc:
            cause = exc.__cause__
            if getattr(cause, "status_code", None) != 403:
                raise
            code = _error_code(cause)
            hint = (
                "크레딧 부족으로 키가 정지된 응답이다. 콘솔에서 크레딧을 채운 뒤 다시 돌린다"
                if code == INSUFFICIENT_CREDIT_CODE
                else "키 권한·크레딧을 콘솔에서 확인한다"
            )
            raise UpstageAccessDenied(
                f"Upstage 임베딩 거절(HTTP 403, code={code or '?'}, model={self.model}, "
                f"입력 {len(items)}건, 재시도 안 함): {hint}",
                code=code,
            ) from cause
