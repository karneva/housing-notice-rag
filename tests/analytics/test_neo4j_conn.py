"""neo4j_conn: URI 스킴 → 드라이버 TLS 설정 (네트워크 없음), commute_load --target 선택."""

from __future__ import annotations

from pathlib import Path

import certifi
import pytest

import housing_rag.analytics.neo4j_conn as nc
from housing_rag.analytics.neo4j_conn import (
    DriverTarget,
    InsecureNeo4jUri,
    build_driver,
    driver_kwargs,
    driver_target,
)


@pytest.mark.parametrize(
    ("uri", "plain"),
    [
        ("neo4j+s://abcd1234.databases.neo4j.io", "neo4j://abcd1234.databases.neo4j.io"),
        ("bolt+s://abcd1234.databases.neo4j.io:7687", "bolt://abcd1234.databases.neo4j.io:7687"),
        ("NEO4J+S://abcd1234.databases.neo4j.io", "neo4j://abcd1234.databases.neo4j.io"),
    ],
)
def test_secure_schemes_become_plain_scheme_with_certifi_ca(uri: str, plain: str) -> None:
    target = driver_target(uri)
    assert target == DriverTarget(plain, encrypted=True, ca_file=certifi.where())


def test_custom_ca_file_overrides_certifi() -> None:
    target = driver_target("neo4j+s://h.example", ca_file="/etc/ca.pem")
    assert target.ca_file == "/etc/ca.pem"


@pytest.mark.parametrize("uri", ["bolt://localhost:7687", "neo4j://neo4j:7687", " bolt://x:1 "])
def test_plain_schemes_unchanged_and_unencrypted(uri: str) -> None:
    target = driver_target(uri)
    assert target == DriverTarget(uri.strip(), encrypted=False)
    assert driver_kwargs(target) == {}


@pytest.mark.parametrize("uri", ["neo4j+ssc://h.example", "bolt+ssc://h.example:7687"])
def test_unverified_schemes_rejected(uri: str) -> None:
    with pytest.raises(InsecureNeo4jUri, match="검증"):
        driver_target(uri)


@pytest.mark.parametrize("uri", ["http://h.example", "h.example:7687", ""])
def test_unknown_schemes_rejected(uri: str) -> None:
    with pytest.raises(InsecureNeo4jUri):
        driver_target(uri)


def test_encrypted_kwargs_trust_custom_ca_only() -> None:
    from neo4j import TrustCustomCAs

    kwargs = driver_kwargs(DriverTarget("neo4j://h", encrypted=True, ca_file=certifi.where()))
    assert kwargs["encrypted"] is True
    trust = kwargs["trusted_certificates"]
    assert isinstance(trust, TrustCustomCAs)
    assert list(trust.certs) == [certifi.where()]


def test_build_driver_passes_rewritten_uri_tls_and_options(monkeypatch: pytest.MonkeyPatch):
    import neo4j

    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        neo4j.GraphDatabase, "driver", lambda uri, **kw: calls.append((uri, kw)) or "drv"
    )
    assert build_driver("neo4j+s://h.example", "u", "p", connection_timeout=2.0) == "drv"
    ((uri, kw),) = calls
    assert uri == "neo4j://h.example"
    assert kw["auth"] == ("u", "p")
    assert kw["encrypted"] is True
    assert kw["connection_timeout"] == 2.0


def test_build_driver_real_driver_accepts_config() -> None:
    # 실제 드라이버가 설정 조합(스킴 + encrypted + trusted_certificates)을 받아들이는지.
    # 드라이버 생성은 연결하지 않는다.
    driver = build_driver("neo4j+s://h.invalid", "u", "p", connection_timeout=1.0)
    driver.close()
    driver = build_driver("bolt://127.0.0.1:1", "u", "p")
    driver.close()


def test_build_driver_rejects_ssc_before_creating_driver(monkeypatch: pytest.MonkeyPatch):
    import neo4j

    def boom(*a, **k):
        raise AssertionError("+ssc면 드라이버를 만들면 안 됨")

    monkeypatch.setattr(neo4j.GraphDatabase, "driver", boom)
    with pytest.raises(InsecureNeo4jUri):
        build_driver("neo4j+ssc://h.example", "u", "p")


def test_connect_commute_driver_uses_build_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    from housing_rag.analytics.commute_cypher import connect_commute_driver, driver_options

    seen: list[tuple] = []
    monkeypatch.setattr(nc, "build_driver", lambda *a, **k: seen.append((a, k)) or "drv")
    assert connect_commute_driver("neo4j+s://h", ("u", "p"), timeout_s=1.5) == "drv"
    assert seen == [(("neo4j+s://h", "u", "p"), driver_options(1.5))]


# ---------------------------------------------------------------------------
# commute_load --target
# ---------------------------------------------------------------------------

_ENV_NAMES = (
    "NEO4J_URI",
    "NEO4J_USER",
    "NEO4J_PASSWORD",
    "AURA_NEO4J_URI",
    "AURA_NEO4J_USERNAME",
    "AURA_NEO4J_PASSWORD",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _env_file(tmp_path: Path, text: str) -> Path:
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    return path


def test_settings_local_and_aura_read_separate_names(tmp_path: Path, clean_env: None) -> None:
    from housing_rag.sources.commute_load import neo4j_settings

    env = _env_file(
        tmp_path,
        "NEO4J_URI=bolt://localhost:7687\nNEO4J_USER=neo4j\nNEO4J_PASSWORD=local-pw\n"
        "AURA_NEO4J_URI=neo4j+s://abc.databases.neo4j.io\nAURA_NEO4J_USERNAME=neo4j\n"
        "AURA_NEO4J_PASSWORD=aura-pw\n",
    )
    assert neo4j_settings(env, target="local") == ("bolt://localhost:7687", ("neo4j", "local-pw"))
    assert neo4j_settings(env, target="aura") == (
        "neo4j+s://abc.databases.neo4j.io",
        ("neo4j", "aura-pw"),
    )


def test_settings_aura_has_no_local_defaults(tmp_path: Path, clean_env: None) -> None:
    from housing_rag.sources.commute_load import neo4j_settings

    env = _env_file(tmp_path, "NEO4J_PASSWORD=local-pw\nAURA_NEO4J_URI=neo4j+s://abc.x\n")
    with pytest.raises(ValueError, match="AURA_NEO4J_PASSWORD") as info:
        neo4j_settings(env, target="aura")
    assert "local-pw" not in str(info.value)
    with pytest.raises(ValueError):
        neo4j_settings(env, target="cloud")


def test_mask_uri_keeps_three_host_chars() -> None:
    from housing_rag.sources.commute_load import mask_uri

    assert mask_uri("neo4j+s://abcd1234.databases.neo4j.io") == "neo4j+s://abc***"
    assert mask_uri("bolt://user:pw@localhost:7687") == "bolt://loc***"


def test_cli_aura_without_settings_exits_2_before_reading_snapshots(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import housing_rag.sources.commute_load as cl

    def missing(*a, **k):
        raise ValueError("Aura 접속 정보가 없습니다: AURA_NEO4J_URI (.env)")

    def boom(*a, **k):
        raise AssertionError("설정이 없으면 스냅샷을 읽지 않음")

    targets: list[str] = []
    monkeypatch.setattr(cl, "neo4j_settings", lambda **k: targets.append(k["target"]) or missing())
    monkeypatch.setattr(cl, "build_network", boom)
    assert cl.main(["--target", "aura"]) == 2
    assert targets == ["aura"]
    assert "AURA_NEO4J_URI" in capsys.readouterr().out


def test_redact_host_masks_host_in_driver_error_text() -> None:
    from housing_rag.sources.commute_load import redact_host

    uri = "neo4j+s://abcd1234.databases.neo4j.io"
    text = "Failed to DNS resolve address ABCD1234.databases.neo4j.io:7687: getaddrinfo failed"
    out = redact_host(text, uri)
    assert "abcd1234" not in out.lower()
    assert "abc***:7687" in out
    assert redact_host("no host here", uri) == "no host here"


def test_cli_demo_failure_masks_host(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import housing_rag.analytics.commute_cypher as cc
    import housing_rag.sources.commute_load as cl

    uri = "neo4j+s://abcd1234.databases.neo4j.io"
    closed: list[bool] = []

    class FakeDriver:
        def close(self) -> None:
            closed.append(True)

    def unreachable(*a, **k):
        raise OSError(f"Couldn't connect to abcd1234.databases.neo4j.io:7687 ({uri})")

    monkeypatch.setattr(cl, "neo4j_settings", lambda **k: (uri, ("neo4j", "pw")))
    monkeypatch.setattr(cc, "connect_commute_driver", lambda *a, **k: FakeDriver())
    monkeypatch.setattr(cl, "run_demo", unreachable)
    assert cl.main(["--target", "aura", "--demo", "2022000121"]) == 2
    out = capsys.readouterr().out
    assert "abcd1234" not in out
    assert "abc***" in out
    assert closed == [True]
