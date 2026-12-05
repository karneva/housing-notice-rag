"""Neo4j 드라이버 생성: 로컬(docker, bolt://)과 Aura(neo4j+s://)를 같은 함수로 만든다.

왜 URI를 바꾸는가
- neo4j+s:// · bolt+s://는 드라이버가 TLS를 켜고 **시스템 신뢰 저장소**로 인증서를 검증한다.
  이 개발 머신(Windows)의 기본 저장소는 Aura 인증서 체인(루트: SSL.com)을 'self-signed
  certificate in certificate chain'으로 거부한다. 인증서 자체는 유효하고 certifi(Mozilla 루트
  묶음)로는 검증된다.
- 그래서 +s 스킴은 같은 호스트의 평문 스킴(neo4j:// · bolt://)으로 바꾸고 encrypted=True,
  trusted_certificates=TrustCustomCAs(certifi.where())를 준다. 드라이버는 URI 스킴에 +s가
  있으면 암호화·신뢰 설정을 따로 받지 않으므로(ConfigurationError) 스킴을 바꿔야 한다.
  검증은 그대로 켜져 있다: 체인 검증 + 호스트 이름 확인(드라이버 기본).
- +ssc(자체 서명 허용, 검증 끔)는 거부한다. 운영 그래프에 검증 없는 연결을 쓰지 않는다.
- 평문 neo4j:// · bolt://(로컬 docker)는 그대로 둔다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

SECURE_SCHEMES: dict[str, str] = {"neo4j+s": "neo4j", "bolt+s": "bolt"}
PLAIN_SCHEMES: frozenset[str] = frozenset({"neo4j", "bolt"})
UNVERIFIED_SCHEMES: frozenset[str] = frozenset({"neo4j+ssc", "bolt+ssc"})


class InsecureNeo4jUri(ValueError):
    """인증서 검증을 끄는 스킴(+ssc)이거나 모르는 스킴이다."""


@dataclass(frozen=True)
class DriverTarget:
    """GraphDatabase.driver에 넘길 URI와 TLS 설정. ca_file이 있으면 그 CA 묶음으로 검증한다."""

    uri: str
    encrypted: bool
    ca_file: str | None = field(default=None, repr=False)


def default_ca_file() -> str:
    import certifi

    return certifi.where()


def driver_target(uri: str, *, ca_file: str | None = None) -> DriverTarget:
    """URI 스킴 → 드라이버 설정 (네트워크 없음).

    neo4j+s://h:p → neo4j://h:p + 암호화 + certifi CA(또는 ca_file). bolt+s도 같다.
    neo4j://, bolt:// → 그대로(암호화 안 함). +ssc와 그 밖의 스킴 → InsecureNeo4jUri.
    """
    parts = urlsplit(uri.strip())
    scheme = parts.scheme.lower()
    if scheme in UNVERIFIED_SCHEMES:
        raise InsecureNeo4jUri(
            f"{scheme}:// 는 인증서 검증을 끕니다. {scheme.removesuffix('sc')}:// 를 쓰세요 "
            "(검증은 certifi CA 묶음으로 합니다)."
        )
    if scheme in SECURE_SCHEMES:
        plain = urlunsplit(parts._replace(scheme=SECURE_SCHEMES[scheme]))
        return DriverTarget(plain, encrypted=True, ca_file=ca_file or default_ca_file())
    if scheme in PLAIN_SCHEMES:
        return DriverTarget(uri.strip(), encrypted=False)
    raise InsecureNeo4jUri(f"지원하지 않는 Neo4j URI 스킴: {scheme or '(없음)'}://")


def driver_kwargs(target: DriverTarget) -> dict[str, Any]:
    """DriverTarget → GraphDatabase.driver 키워드 (암호화할 때만 TLS 설정을 넣는다)."""
    if not target.encrypted:
        return {}
    from neo4j import TrustCustomCAs

    return {"encrypted": True, "trusted_certificates": TrustCustomCAs(target.ca_file)}


def build_driver(
    uri: str,
    user: str,
    password: str,
    *,
    ca_file: str | None = None,
    **options: Any,
) -> Any:
    """neo4j.Driver. options는 그대로 넘긴다(connection_timeout 등 제한 시간)."""
    from neo4j import GraphDatabase

    target = driver_target(uri, ca_file=ca_file)
    return GraphDatabase.driver(
        target.uri, auth=(user, password), **driver_kwargs(target), **options
    )
