"""환경 변수 값의 BOM·공백 정리 (PowerShell 파이프로 vercel env add 한 값)."""

from __future__ import annotations

import logging

from housing_rag.composition import ServingConfig, create_serving_app, normalize_env_values


def test_strips_bom_and_whitespace_and_reports_names_only():
    env = {
        "HOUSING_RAG_DATABASE": "﻿neon\r\n",
        "NEO4J_TIMEOUT_S": "﻿5",
        "EMBEDDING_DIM": " 512 ",
        "LLM_PROVIDER": "openai",
    }
    clean, changed = normalize_env_values(env)
    assert clean == {
        "HOUSING_RAG_DATABASE": "neon",
        "NEO4J_TIMEOUT_S": "5",
        "EMBEDDING_DIM": "512",
        "LLM_PROVIDER": "openai",
    }
    assert changed == ["EMBEDDING_DIM", "HOUSING_RAG_DATABASE", "NEO4J_TIMEOUT_S"]
    assert env["NEO4J_TIMEOUT_S"] == "﻿5"  # 원본은 그대로


def test_bom_values_no_longer_break_serving_config():
    raw = {"HOUSING_RAG_DATABASE": "﻿local", "DATABASE_URL": "postgresql://u@127.0.0.1:1/x"}
    clean, _ = normalize_env_values(raw)
    ServingConfig.from_env(clean)


def test_serving_app_logs_normalized_names_without_values(caplog):
    env = {
        "HOUSING_RAG_DATABASE": "﻿local",
        "DATABASE_URL": "postgresql://u@127.0.0.1:1/x",
        "NEO4J_TIMEOUT_S": "﻿5",
        "LLM_PROVIDER": "rule",
        "EMBEDDING_PROVIDER": "hashing",
        "ALLOW_HASHING_EMBEDDER": "1",
    }
    with caplog.at_level(logging.WARNING, logger="housing_rag.composition"):
        create_serving_app(env, env_file=None, warm=False)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "HOUSING_RAG_DATABASE" in text and "NEO4J_TIMEOUT_S" in text
    # 이름만 남기고 값(BOM 포함, 주소)은 남기지 않는다
    assert "﻿" not in text and "127.0.0.1" not in text
