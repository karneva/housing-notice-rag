from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from housing_rag.llm.usage import (
    DEFAULT_PRICES_PATH,
    ModelPrice,
    PriceTable,
    UsageMeter,
    embedding_usage_tokens,
    estimate_cost,
    response_usage_tokens,
)

FIXTURE = {
    "meta": {"source": "https://example.test/pricing", "retrieved": "2026-01-01"},
    "openai": {
        "chat-a": {"input": 2.0, "cached_input": 0.5, "output": 8.0},
        "chat-long": {
            "input": 1.0,
            "cached_input": 0.1,
            "output": 4.0,
            "long_context_threshold": 1000,
            "long_context_input": 2.0,
            "long_context_cached_input": 0.2,
            "long_context_output": 6.0,
        },
        "embed-a": {"input": 0.02},
        "no-cache-price": {"input": 1.0, "output": 1.0},
        # 가이드 예시 단가: 입력 $1, 읽기 0.1배, 쓰기 30m 1.25배 / 12h 2.5배
        "guide": {
            "input": 1.0,
            "cached_input": 0.1,
            "output": 4.0,
            "cache_write_30m": 1.25,
            "cache_write_12h": 2.5,
            "long_context_threshold": 20000,
            "long_context_input": 2.0,
            "long_context_cached_input": 0.2,
            "long_context_output": 6.0,
            "long_context_cache_write_30m": 2.5,
            "long_context_cache_write_12h": 5.0,
        },
        "write-30m-only": {"input": 1.0, "cached_input": 0.1, "cache_write_30m": 1.25},
    },
}


@pytest.fixture
def table() -> PriceTable:
    return PriceTable.from_dict(FIXTURE)


def test_cost_math_splits_cached_input(table: PriceTable) -> None:
    price = table.lookup("openai", "chat-a")
    # 미적중 800*2 + 캐시 200*0.5 + 출력 100*8 = 2500 / 1e6
    assert estimate_cost(price, 1000, 200, 100) == pytest.approx(0.0025)


def test_long_context_rates_apply_above_threshold(table: PriceTable) -> None:
    price = table.lookup("openai", "chat-long")
    assert estimate_cost(price, 1000, 0, 10) == pytest.approx((1000 * 1.0 + 10 * 4.0) / 1e6)
    assert estimate_cost(price, 1001, 1, 10) == pytest.approx(
        (1000 * 2.0 + 1 * 0.2 + 10 * 6.0) / 1e6
    )


def test_unknown_price_gives_none_never_a_guess(table: PriceTable) -> None:
    assert estimate_cost(None, 10, 0, 10) is None
    assert estimate_cost(table.lookup("openai", "embed-a"), 10, 0, 5) is None  # 출력 단가 없음
    assert estimate_cost(table.lookup("openai", "embed-a"), 10, 0, 0) == pytest.approx(2e-7)
    assert estimate_cost(table.lookup("openai", "no-cache-price"), 10, 3, 0) is None
    assert estimate_cost(ModelPrice(), 0, 0, 0) == 0.0


def test_cache_write_cost_matches_guide_worked_example(table: PriceTable) -> None:
    """가이드 예시: input 12000 = 일반 1000 + 읽기 4000 + 쓰기 7000(30m 3000, 12h 4000).

    (1000*1 + 4000*0.1 + 3000*1.25 + 4000*2.5) / 1e6 = 15150 / 1e6 = $0.01515
    """
    price = table.lookup("openai", "guide")
    cost = estimate_cost(
        price, 12000, 4000, 0, 7000, cache_write_30m_tokens=3000, cache_write_12h_tokens=4000
    )
    assert cost == pytest.approx(0.01515)


def test_cache_write_with_output_and_30m_only(table: PriceTable) -> None:
    price = table.lookup("openai", "guide")
    # 일반 2000-0-1500=500*1 + 쓰기 1500*1.25 + 출력 100*4 = 500 + 1875 + 400 = 2775
    cost = estimate_cost(
        price, 2000, 0, 100, 1500, cache_write_30m_tokens=1500, cache_write_12h_tokens=0
    )
    assert cost == pytest.approx(2775 / 1e6)


def test_cache_write_long_context_rates(table: PriceTable) -> None:
    price = table.lookup("openai", "guide")
    # 30000 > 20000: 일반 30000-10000-15000=5000*2 + 읽기 10000*0.2 + 쓰기 15000*5(12h)
    #                + 출력 10*6 = 10000 + 2000 + 75000 + 60 = 87060
    cost = estimate_cost(
        price, 30000, 10000, 10, 15000, cache_write_30m_tokens=0, cache_write_12h_tokens=15000
    )
    assert cost == pytest.approx(87060 / 1e6)


def test_cache_write_unknowns_give_none(table: PriceTable) -> None:
    guide = table.lookup("openai", "guide")
    # TTL 분할이 없다 → 어떤 쓰기 단가인지 모른다
    assert estimate_cost(guide, 1000, 0, 10, 500) is None
    # 분할 합 != cache_write_tokens
    assert (
        estimate_cost(guide, 1000, 0, 10, 500, cache_write_30m_tokens=100, cache_write_12h_tokens=0)
        is None
    )
    # 범주 합이 전체 입력보다 크다
    assert (
        estimate_cost(guide, 100, 60, 0, 50, cache_write_30m_tokens=50, cache_write_12h_tokens=0)
        is None
    )
    # 12h 단가가 없는 모델에 12h 쓰기
    only30 = table.lookup("openai", "write-30m-only")
    assert (
        estimate_cost(only30, 100, 0, 0, 50, cache_write_30m_tokens=0, cache_write_12h_tokens=50)
        is None
    )
    assert estimate_cost(
        only30, 100, 0, 0, 50, cache_write_30m_tokens=50, cache_write_12h_tokens=0
    ) == pytest.approx((50 * 1.0 + 50 * 1.25) / 1e6)
    # 쓰기 단가가 아예 없는 모델
    assert (
        estimate_cost(
            table.lookup("openai", "chat-a"),
            100,
            0,
            0,
            50,
            cache_write_30m_tokens=50,
            cache_write_12h_tokens=0,
        )
        is None
    )


def test_meter_records_cache_write_split_and_cost(table: PriceTable) -> None:
    meter = UsageMeter(table)
    usage = {
        "input_tokens": 12000,
        "output_tokens": 0,
        "input_tokens_details": {
            "cached_tokens": 4000,
            "cache_write_tokens": 7000,
            "cache_write_tokens_details": {"ttl_30m_tokens": 3000, "ttl_12h_tokens": 4000},
        },
        "output_tokens_details": {"reasoning_tokens": 0},
    }
    rec = meter.record(
        provider="openai", model="guide", operation="answer", **response_usage_tokens(usage)
    )
    assert (rec.cache_write_30m_tokens, rec.cache_write_12h_tokens) == (3000, 4000)
    assert rec.cost_usd == pytest.approx(0.01515)
    (group,) = meter.summary()
    assert group["cache_write_tokens"] == 7000
    assert (group["cache_write_30m_tokens"], group["cache_write_12h_tokens"]) == (3000, 4000)
    assert meter.total_cost() == pytest.approx(0.01515)


def test_shipped_gpt_6_2_sol_cache_write_cost() -> None:
    """출하 단가표로 계산: 입력 2.00 / 읽기 0.10 / 쓰기 30m 2.50 / 출력 10.00 (USD per 1M).

    input 3000 = 일반 500 + 읽기 1000 + 쓰기 1500(30m), 출력 200
    = 500*2 + 1000*0.1 + 1500*2.5 + 200*10 = 1000 + 100 + 3750 + 2000 = 6850 → $0.00685
    """
    price = PriceTable.load(DEFAULT_PRICES_PATH).lookup("openai", "gpt-6.2-sol")
    cost = estimate_cost(
        price, 3000, 1000, 200, 1500, cache_write_30m_tokens=1500, cache_write_12h_tokens=0
    )
    assert cost == pytest.approx(0.00685)


def test_lookup_strips_snapshot_suffix(table: PriceTable) -> None:
    assert table.lookup("openai", "chat-a-2026-03-17") == table.lookup("openai", "chat-a")
    assert table.lookup("anthropic", "chat-a") is None


def test_meter_falls_back_to_response_model_for_price(table: PriceTable) -> None:
    meter = UsageMeter(table)
    rec = meter.record(
        provider="openai",
        model="alias",
        operation="answer",
        input_tokens=10,
        response_model="chat-a-2026-01-01",
    )
    assert rec.cost_usd == pytest.approx(20 / 1e6)


def test_summary_groups_and_unknown_cost(table: PriceTable) -> None:
    meter = UsageMeter(table)
    meter.record(
        provider="openai",
        model="chat-a",
        operation="extract",
        input_tokens=100,
        output_tokens=10,
        latency_ms=12.34,
    )
    meter.record(
        provider="openai",
        model="chat-a",
        operation="extract",
        input_tokens=100,
        output_tokens=10,
        latency_ms=10,
    )
    meter.record(provider="openai", model="mystery", operation="answer", input_tokens=5)
    meter.record(
        provider="openai",
        model="chat-a",
        operation="extract",
        ok=False,
        error_type="APITimeoutError",
    )

    groups = {(g["model"], g["operation"]): g for g in meter.summary()}
    extract = groups[("chat-a", "extract")]
    assert extract["calls"] == 3 and extract["failed"] == 1
    assert extract["input_tokens"] == 200
    assert extract["cost_usd"] == pytest.approx(2 * (100 * 2 + 10 * 8) / 1e6)
    assert groups[("mystery", "answer")]["cost_usd"] is None
    assert meter.total_cost() is None  # 하나라도 모르면 합계도 모른다
    assert meter.records[0].latency_ms == 12.3


def test_records_have_no_text_fields() -> None:
    meter = UsageMeter()
    rec = meter.record(provider="openai", model="m", operation="extract")
    assert set(meter.as_dicts()[0]) == set(rec.__dataclass_fields__)
    assert not {"question", "prompt", "input", "text", "output"} & set(rec.__dataclass_fields__)


def test_usage_field_extraction() -> None:
    usage = SimpleNamespace(
        input_tokens=50,
        output_tokens=7,
        input_tokens_details=SimpleNamespace(cached_tokens=20),
        output_tokens_details=SimpleNamespace(reasoning_tokens=3),
    )
    assert response_usage_tokens(usage) == {
        "input_tokens": 50,
        "output_tokens": 7,
        "cached_tokens": 20,
        "cache_write_tokens": 0,
        "cache_write_30m_tokens": None,
        "cache_write_12h_tokens": None,
        "reasoning_tokens": 3,
    }
    assert response_usage_tokens(None)["input_tokens"] == 0
    assert embedding_usage_tokens({"prompt_tokens": 9, "total_tokens": 9}) == {"input_tokens": 9}


def test_meter_is_thread_safe(table: PriceTable) -> None:
    meter = UsageMeter(table)

    def work() -> None:
        for _ in range(200):
            meter.record(provider="openai", model="chat-a", operation="embed", input_tokens=1)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(meter.records) == 1600


def test_unknown_price_key_rejected() -> None:
    with pytest.raises(ValueError, match="모르는 키"):
        PriceTable.from_dict({"openai": {"m": {"inptu": 1.0}}})


def test_shipped_price_table_loads_with_source() -> None:
    table = PriceTable.load(DEFAULT_PRICES_PATH)
    assert table.source == "https://developers.openai.com/api/docs/pricing"
    assert table.retrieved
    for model in ("gpt-5.4-mini", "gpt-5.5", "text-embedding-3-small"):
        assert table.lookup("openai", model) is not None
