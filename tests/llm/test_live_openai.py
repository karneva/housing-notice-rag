"""실제 OpenAI API 연기 테스트. 기본 실행에서 빠진다: `pytest -m live -s tests/llm`.

비용을 아주 작게 유지한다: 임베딩 1회(짧은 문장 3개, 512차원) + 조건 추출 3회(짧은 합성 질문).
질문은 실제 사용자 질문이 아닌 합성 문장이다. 출력에는 토큰·비용·지연만 찍는다.
"""

from __future__ import annotations

import math

import pytest

from housing_rag.agent.conditions import OpenAIExtractor
from housing_rag.llm.settings import (
    LLMSettings,
    _openai_client,
    build_embedder,
    build_extractor,
)
from housing_rag.llm.usage import PriceTable, UsageMeter
from housing_rag.store.embedding import OpenAIEmbedder

pytestmark = pytest.mark.live

SETTINGS = LLMSettings.from_env()
needs_key = pytest.mark.skipif(SETTINGS.openai_api_key is None, reason="OPENAI_API_KEY 없음")

QUESTIONS = (
    "세종 신혼부부 특별공급 최근 3년 경쟁률 알려줘",
    "대전 생애최초 특별공급인데 배우자가 육아휴직 중이야",
    "직장은 정부세종청사 근처야. 청주에서 출퇴근 경로랑 어린이집도 보고 싶어",
)


@pytest.fixture(scope="module")
def meter() -> UsageMeter:
    m = UsageMeter(PriceTable.load(SETTINGS.prices_file))
    yield m
    print("\n[live usage summary]")
    for group in m.summary():
        print(group)
    print("total_cost_usd:", m.total_cost())


@needs_key
def test_live_embedding_512(meter: UsageMeter) -> None:
    settings = LLMSettings(
        **{**SETTINGS.__dict__, "embedding_provider": "openai", "embedding_dim": 512}
    )
    client = _openai_client(settings, "live")
    raw: list[object] = []
    create = client.embeddings.create

    class Capturing:  # 정규화 전 원본 벡터 길이를 보려고 응답을 잡아 둔다
        def create(self, **kwargs: object) -> object:
            raw.append(response := create(**kwargs))
            return response

    capturing = type("C", (), {"embeddings": Capturing()})()
    embedder = build_embedder(settings, client=capturing, meter=meter)
    assert isinstance(embedder, OpenAIEmbedder)

    texts = ["신혼부부 특별공급 소득 기준", "육아휴직 중 소득 산정", "버스 노선 정류장"]
    vectors = embedder.embed(texts)

    assert len(vectors) == 3 and all(len(v) == 512 for v in vectors)
    (rec,) = meter.records[-1:]
    raw_chars = sum(len(t) for t in texts)
    print(f"\n[embed] {rec}")
    print(f"[embed] chars={raw_chars} prompt_tokens={rec.input_tokens}")
    raw_norms = [math.sqrt(sum(x * x for x in d.embedding)) for d in raw[0].data]
    print(f"[embed] raw API vector norms (dimensions=512): {raw_norms}")
    assert all(abs(math.sqrt(sum(x * x for x in v)) - 1.0) < 1e-6 for v in vectors)


@needs_key
def test_live_extract_conditions(meter: UsageMeter) -> None:
    settings = LLMSettings(**{**SETTINGS.__dict__, "llm_provider": "openai"})
    extractor = build_extractor(settings, meter=meter)
    assert isinstance(extractor, OpenAIExtractor)

    for question in QUESTIONS:
        conditions, outcome = extractor.extract_with_outcome(question)
        print(f"\n[extract] outcome={outcome} conditions={conditions}")
        print(f"[extract] usage={meter.records[-1]}")

    assert extractor.outcomes["llm"] >= 1, extractor.outcomes
