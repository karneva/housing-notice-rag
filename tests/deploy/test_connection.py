"""비밀값 가리기·주소 읽기 단위 테스트."""

import pytest

from housing_rag.deploy.connection import (
    DeployError,
    check_identifier,
    connect,
    redact,
    resolve_env_url,
)


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        (
            "postgresql://neondb_owner:npg_S3cr3t@ep-x-pooler.ap-southeast-1.aws.neon.tech/housing",
            "npg_S3cr3t",
        ),
        ("connection to postgres://u:p%40ss@host:5432/db failed", "p%40ss"),
        ("host=localhost password=hunter2 dbname=x", "hunter2"),
        ("host=localhost password='a b c' dbname=x", "a b c"),
        ("postgresql://host/db?user=u&password=topsecret&sslmode=require", "topsecret"),
        # 인코딩되지 않은 '/'·'@'가 든 비밀번호, 접두어가 붙은 키
        ("could not connect: postgresql://user:Pa/ss@host/db", "Pa/ss"),
        ("postgresql://user:p@ss@host/db", "ss@host"),
        ("PGPASSWORD=abc123 psql -h host", "abc123"),
        ("sslpassword=keypass host=x", "keypass"),
    ],
)
def test_redact_hides_credentials(raw, secret):
    out = redact(raw)
    assert secret not in out
    assert "***" in out


def test_redact_keeps_harmless_text():
    assert redact("relation chunks does not exist") == "relation chunks does not exist"
    assert redact("postgresql://host/db") == "postgresql://host/db"  # 비밀값 없음


def test_resolve_env_url_prefers_environment_then_file(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "FILE_ONLY=postgresql://f/db\nBOTH=postgresql://file/db\n", encoding="utf-8"
    )
    monkeypatch.setenv("BOTH", "postgresql://env/db")
    monkeypatch.delenv("FILE_ONLY", raising=False)
    assert resolve_env_url("BOTH", env_file) == "postgresql://env/db"
    assert resolve_env_url("FILE_ONLY", env_file) == "postgresql://f/db"
    with pytest.raises(DeployError, match="MISSING_URL"):
        resolve_env_url("MISSING_URL", env_file)
    with pytest.raises(DeployError):
        resolve_env_url("lower-case", env_file)


@pytest.mark.parametrize("name", ["public", "smoke_1a2b", "_x"])
def test_identifier_accepts_simple_names(name):
    assert check_identifier(name) == name


@pytest.mark.parametrize("name", ["", "Public", "a-b", "x; DROP SCHEMA public", "1abc"])
def test_identifier_rejects_unsafe_names(name):
    with pytest.raises(DeployError):
        check_identifier(name)


def test_connect_failure_message_is_redacted():
    url = "postgresql://someone:VerySecretPw@127.0.0.1:1/nodb"
    with pytest.raises(DeployError) as info:
        connect(url, connect_timeout=2)
    assert "VerySecretPw" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_redact_hides_neon_endpoint_host():
    raw = 'connection to server at "ep-cool-name-a1b2.ap-southeast-1.aws.neon.tech" failed'
    out = redact(raw)
    assert "ep-cool-name" not in out and "***.neon.tech" in out
