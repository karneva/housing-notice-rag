"""OpenAI SDK 예외를 재시도 판단용 종류로 나눈다.

SDK(openai 3.x) 예외 계층 (openai/_exceptions.py에서 확인):
  APIError ─ APIConnectionError ─ APITimeoutError
           └ APIStatusError ─ BadRequestError(400) / AuthenticationError(401) /
                              PermissionDeniedError(403) / NotFoundError(404) /
                              UnprocessableEntityError(422) / RateLimitError(429) /
                              InternalServerError(>=500)

일시적(재시도 대상): timeout, connection_error, rate_limited, server_error(5xx), conflict(409).
결정적(재시도 무의미, 설정·요청을 고쳐야 함): 그 밖의 4xx → "fatal".
"""

from __future__ import annotations

from typing import Literal

import openai

ErrorKind = Literal["timeout", "connection_error", "rate_limited", "server_error", "fatal"]
TRANSIENT: frozenset[str] = frozenset(
    {"timeout", "connection_error", "rate_limited", "server_error"}
)


def classify(exc: BaseException) -> ErrorKind | None:
    """OpenAI SDK 예외면 종류를, 아니면 None을 돌려준다."""
    if isinstance(exc, openai.APITimeoutError):
        return "timeout"
    if isinstance(exc, openai.APIConnectionError):
        return "connection_error"
    if isinstance(exc, openai.RateLimitError):
        return "rate_limited"
    if isinstance(exc, openai.APIStatusError):
        if exc.status_code >= 500 or exc.status_code in (408, 409):
            return "server_error"
        return "fatal"
    return None


def retry_after_seconds(exc: BaseException) -> float | None:
    """`retry-after-ms` 또는 `retry-after`(초) 헤더. HTTP 날짜 형식·없음·잘못된 값은 None."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    for name, divisor in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        raw = headers.get(name)
        if raw is None:
            continue
        try:
            value = float(raw) / divisor
        except (TypeError, ValueError):
            continue
        if value >= 0:
            return value
    return None
