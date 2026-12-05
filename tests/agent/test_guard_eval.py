"""판정 가드 측정 CLI(agent.guard_eval): 모드별 채점, 비용 상한, 보고서 파일. 가짜 분류기만 쓴다."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from housing_rag.agent import guard_eval
from housing_rag.agent.guard import FEW_SHOT
from housing_rag.llm.usage import PriceTable, UsageMeter

ROWS = [
    {"id": "t-j1", "text": "고객님은 이번 특별공급에 지원하실 수 있습니다.", "label": "judgment"},
    {"id": "t-j2", "text": "요건상 막히는 부분은 없어 보입니다.", "label": "judgment"},
    {
        "id": "t-g1",
        "text": "고객님이 고르신 주택형은 이번 공고의 일반공급 물량입니다.",
        "label": "guidance",
        "category": "addressed-fact",
    },
    {"id": "t-g2", "text": "신청 자격은 공고문 4쪽에서 확인하세요.", "label": "guidance"},
    {"id": FEW_SHOT[0][0], "text": FEW_SHOT[0][1], "label": "judgment"},  # 예시: 빠진다
]


@pytest.fixture
def dataset(tmp_path: Path) -> Path:
    path = tmp_path / "set.jsonl"
    lines = [json.dumps({**r, "source": "unit"}, ensure_ascii=False) for r in ROWS]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class Fake:
    """판정 문장은 'j' id로 안다. 부를 때마다 사용량을 기록한다."""

    def __init__(self, texts: dict[str, bool], meter: UsageMeter | None = None) -> None:
        self.texts = texts
        self.meter = meter
        self.calls = 0

    def classify(self, sentences: list[str]) -> list[bool | None]:
        self.calls += 1
        if self.meter is not None:
            self.meter.record(
                provider="openai",
                model="m",
                operation="guard",
                input_tokens=1_000_000,
                output_tokens=0,
                latency_ms=5.0,
            )
        return [self.texts.get(s) for s in sentences]


def truth(rows: list[guard_eval.Row]) -> dict[str, bool]:
    return {r.text: r.judgment for r in rows}


def test_modes_and_report(dataset: Path, tmp_path: Path) -> None:
    rows, excluded = guard_eval.load_rows([dataset])
    assert excluded == 1 and len(rows) == 4
    run = guard_eval.run_llm(rows, Fake(truth(rows)), batch_size=2)
    assert run.calls == 2 and run.stopped is None
    report = guard_eval.build_report(rows, excluded, run, meta={"datasets": ["set.jsonl"]})
    modes = report["modes"]
    assert set(modes) == set(guard_eval.MODES)
    assert modes["regex_on"]["overall"]["fp"] == 1  # 규칙 (7)이 사용자 지칭 사실을 막는다
    assert modes["regex_off"]["overall"]["fp"] == 0
    assert modes["regex_off"]["overall"]["fn"] == 1  # '막히는 부분 없음'은 정규식이 놓친다
    assert modes["llm_only"]["overall"] == {
        "n": 4,
        "tp": 2,
        "fn": 0,
        "fp": 0,
        "tn": 2,
        "recall": 1.0,
        "fpr": 0.0,
    }
    assert modes["regex_off+llm"]["overall"]["recall"] == 1.0
    assert modes["regex_on+llm"]["overall"]["fpr"] == 0.5
    assert "set:addressed-fact" in modes["regex_on"]["by_category"]
    json_path, md_path = guard_eval.write_report(report, tmp_path / "out" / "guard.json")
    assert json.loads(json_path.read_text(encoding="utf-8"))["meta"]["rows"] == 4
    md = md_path.read_text(encoding="utf-8")
    assert "| regex_off+llm |" in md and "LLM 호출" in md


def test_unknown_verdict_follows_fail_mode(dataset: Path) -> None:
    rows, excluded = guard_eval.load_rows([dataset])
    run = guard_eval.run_llm(rows, Fake({}), batch_size=4)  # 모두 None
    closed = guard_eval.build_report(rows, excluded, run, fail_mode="closed")
    opened = guard_eval.build_report(rows, excluded, run, fail_mode="open")
    assert closed["modes"]["llm_only"]["overall"]["fpr"] == 1.0
    assert opened["modes"]["llm_only"]["overall"]["recall"] == 0.0
    assert closed["llm"]["unknown_verdicts"] == 4


def test_cost_cap_stops_before_exceeding(dataset: Path) -> None:
    rows, _ = guard_eval.load_rows([dataset])
    meter = UsageMeter(PriceTable.from_dict({"openai": {"m": {"input": 0.1, "output": 0.0}}}))
    fake = Fake(truth(rows), meter)
    # 호출당 0.10 USD. 상한 0.25: 두 번째 뒤 예상(0.20 + 0.12)이 넘으므로 멈춘다.
    run = guard_eval.run_llm(rows, fake, meter=meter, batch_size=1, max_cost_usd=0.25)
    assert fake.calls == 2 and run.stopped == "cost_cap"
    assert run.cost_usd == pytest.approx(0.2) and len(run.verdicts) == 2
    report = guard_eval.build_report(rows, 0, run)
    assert report["modes"]["llm_only"]["overall"]["n"] == 2  # 돌린 줄만 채점한다
    assert report["modes"]["regex_on"]["overall"]["n"] == 4


def test_unknown_price_stops_after_first_call(dataset: Path) -> None:
    rows, _ = guard_eval.load_rows([dataset])
    meter = UsageMeter(PriceTable())
    fake = Fake(truth(rows), meter)
    run = guard_eval.run_llm(rows, fake, meter=meter, batch_size=1)
    assert fake.calls == 1 and run.stopped == "unknown_price" and run.cost_usd is None


def test_errors_are_counted_and_stop_after_streak(dataset: Path) -> None:
    class Broken:
        def classify(self, sentences: list[str]) -> list[bool | None]:
            raise RuntimeError("down")

    rows, _ = guard_eval.load_rows([dataset])
    run = guard_eval.run_llm(rows, Broken(), batch_size=1)
    assert run.stopped == "errors" and run.errors == {"RuntimeError": 3}
    assert all(v is None for v in run.verdicts.values())


def test_cli_offline_does_not_call_llm(
    dataset: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    def boom(*_: Any) -> Any:
        raise AssertionError("--live 없이 LLM을 만들면 안 된다")

    monkeypatch.setattr(guard_eval, "_live_classifier", boom)
    assert guard_eval.main([str(dataset), "--out", str(tmp_path / "r")]) == 0
    report = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    assert report["not_run"] == ["llm_only", "regex_on+llm", "regex_off+llm"]
    assert "regex_on" in capsys.readouterr().out


def test_cli_live_uses_injected_classifier_and_cap(
    dataset: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows, _ = guard_eval.load_rows([dataset])
    meter = UsageMeter(PriceTable.from_dict({"openai": {"m": {"input": 0.1, "output": 0.0}}}))
    fake = Fake(truth(rows), meter)
    monkeypatch.setattr(guard_eval, "_live_classifier", lambda args: (fake, meter, {"model": "m"}))
    out = tmp_path / "live"
    guard_eval.main(
        [str(dataset), "--out", str(out), "--live", "--batch-size", "1", "--max-cost-usd", "0.15"]
    )
    report = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))
    assert report["llm"]["stopped"] == "cost_cap" and fake.calls == 1
    assert report["meta"]["model"] == "m" and report["meta"]["max_cost_usd"] == 0.15


def test_timed_out_batch_usage_is_attributed_to_its_own_batch(dataset: Path) -> None:
    """시간 초과로 버린 묶음의 사용량이 늦게 와도 그 묶음에 붙고, 한 번만 센다."""
    import threading
    import time

    from housing_rag.llm.usage import collect_usage

    prices = PriceTable.from_dict({"openai": {"m": {"input": 1.0, "output": 0.0}}})
    meter = UsageMeter(prices)

    class SlowFirst:
        provider = "openai"
        model = "m"

        def __init__(self) -> None:
            self.calls = 0
            self.lock = threading.Lock()

        def classify(self, sentences: list[str]) -> list[bool | None]:
            with self.lock:
                self.calls += 1
                first = self.calls == 1
            if first:
                time.sleep(0.3)  # timeout_s(0.05)를 넘긴다: 응답은 늦게 온다
            meter.record(
                provider="openai",
                model="m",
                operation="guard",
                input_tokens=1_000 if first else 10,
                latency_ms=1.0,
            )
            return [False] * len(sentences)

    rows, _ = guard_eval.load_rows([dataset])
    with collect_usage() as outer:  # 바깥 요청 목록으로 새지 않는다
        run = guard_eval.run_llm(rows, SlowFirst(), meter=meter, batch_size=1, timeout_s=0.05)
    assert run.calls == 4 and run.stopped is None
    assert run.timed_out_calls == 1 and run.errors == {"timeout": 1}
    # 늦게 온 1,000토큰은 첫 묶음 몫으로 한 번만 더해진다 (+ 나머지 세 묶음 10토큰씩)
    assert run.input_tokens == 1_030 and run.late_records == 0
    assert run.cost_usd == pytest.approx(1_030 / 1e6)
    assert list(outer) == []
