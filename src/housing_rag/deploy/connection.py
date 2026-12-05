"""접속 주소 읽기·연결·비밀값 가리기.

- 주소는 환경 변수 이름으로만 받는다 (os.environ 먼저, 없으면 .env). 값은 출력하지 않는다.
- redact: 'postgresql://user:pw@host' -> 'postgresql://***@host', 'password=...' -> 'password=***',
  Neon 엔드포인트 호스트('ep-….neon.tech') -> '***.neon.tech'.
  예외 메시지를 사용자에게 보이기 전에 항상 거친다.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import psycopg

# scheme://userinfo@ 의 userinfo (사용자·비밀번호)를 가린다. 같은 토큰 안의 마지막 '@'까지
# 탐욕적으로 잡아, 인코딩되지 않은 '@'나 '/'가 든 비밀번호도 통째로 가린다.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^\s'\"]*@")
# libpq 키-값 형식의 비밀번호. PGPASSWORD=, sslpassword= 처럼 접두어가 붙은 키도 잡는다.
_PASSWORD_KV = re.compile(r"(?i)\b(\w*(?:password|passwd|pwd))\s*=\s*('[^']*'|\"[^\"]*\"|[^\s&]+)")
# URL 질의 문자열의 비밀번호 (?password=...)
_PASSWORD_QUERY = re.compile(r"(?i)([?&](?:password|sslpassword)=)[^&\s]+")

# Neon 엔드포인트 호스트 이름: 연결 오류 문구에 나오므로 공개 보고서·아티팩트에 남기지 않는다.
_NEON_HOST = re.compile(r"(?i)\b[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*\.neon\.tech\b")

_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")


class DeployError(RuntimeError):
    """배포 도구의 사용자 오류 (메시지는 이미 redact된 상태)."""


def redact(text: object) -> str:
    """문자열에서 접속 비밀값을 가린다."""
    value = str(text)
    value = _URL_USERINFO.sub(r"\1***@", value)
    value = _PASSWORD_QUERY.sub(r"\1***", value)
    value = _NEON_HOST.sub("***.neon.tech", value)
    return _PASSWORD_KV.sub(r"\1=***", value)


def check_identifier(name: str, what: str = "스키마") -> str:
    """SQL에 직접 넣는 이름(스키마 등)은 소문자·숫자·밑줄만 허용한다."""
    if not _IDENTIFIER.fullmatch(name):
        raise DeployError(f"{what} 이름은 소문자·숫자·밑줄만: {name!r}")
    return name


def _read_env_file(path: Path) -> dict[str, str]:
    if not path.exists():
        return {}
    from dotenv import dotenv_values

    return {k: v for k, v in dotenv_values(path).items() if v is not None}


def resolve_env_url(name: str, env_file: str | Path | None = ".env") -> str:
    """환경 변수(없으면 .env 파일)에서 접속 주소를 읽는다. 값은 어디에도 출력하지 않는다."""
    if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", name):
        raise DeployError(f"환경 변수 이름 형식이 아니다: {name!r}")
    value = os.environ.get(name)
    if not value and env_file is not None:
        value = _read_env_file(Path(env_file)).get(name)
    if not value:
        raise DeployError(f"{name}가 설정되지 않았다 (환경 변수 또는 .env)")
    return value


def connect(
    url: str,
    *,
    schema: str | None = None,
    autocommit: bool = True,
    connect_timeout: int = 15,
    application_name: str = "housing-rag-deploy",
) -> psycopg.Connection:
    """psycopg 연결. schema를 주면 search_path를 '<schema>, public'으로 둔다.

    연결 실패 메시지는 redact해서 DeployError로 바꾼다 (원래 예외는 연결 문자열을 담을 수 있어
    체인에 남기지 않는다).
    """
    kwargs: dict[str, object] = {
        "autocommit": autocommit,
        "connect_timeout": connect_timeout,
        "application_name": application_name,
    }
    if schema is not None:
        kwargs["options"] = f"-c search_path={check_identifier(schema)},public"
    try:
        return psycopg.connect(url, **kwargs)  # type: ignore[arg-type]
    except psycopg.Error as exc:
        raise DeployError(f"연결 실패: {redact(exc)}") from None
