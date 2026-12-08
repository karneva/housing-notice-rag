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


# --- Upstage Solar (--provider upstage) ----------------------------------------------


def _credit_error() -> Exception:
    import httpx
    import openai

    body = {"code": "api_key_is_not_allowed", "message": "API key suspended"}
    request = httpx.Request("POST", "https://api.upstage.ai/v1/chat/completions")
    return openai.PermissionDeniedError(
        "Error code: 403", response=httpx.Response(403, request=request, json=body), body=body
    )


class _ChatClient:
    def __init__(self, result: Any) -> None:
        from types import SimpleNamespace

        self.result = result
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=self)

    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result(request) if callable(self.result) else self.result


def test_fatal_http_error_stops_after_first_call_without_retry(dataset: Path) -> None:
    """403 크레딧 부족: 한 번 부르고 멈춘다. 오류는 상태·코드와 함께 errors에 남는다."""
    from housing_rag.agent.guard import UpstageJudgmentClassifier

    rows, _ = guard_eval.load_rows([dataset])
    client = _ChatClient(_credit_error())
    meter = UsageMeter(PriceTable.load())
    clf = UpstageJudgmentClassifier(client, model="solar-pro-4", meter=meter)
    run = guard_eval.run_llm(rows, clf, meter=meter, batch_size=1)
    assert len(client.requests) == 1 and run.calls == 1 and run.failed_calls == 1
    assert run.stopped == "fatal_error"
    assert run.errors == {"PermissionDeniedError:403:api_key_is_not_allowed": 1}
    assert run.cost_usd == 0.0 and run.input_tokens == 0
    report = guard_eval.build_report(rows, 0, run, meta={"provider": "upstage"})
    assert report["llm"]["stopped"] == "fatal_error" and report["llm"]["unknown_verdicts"] == 1
    assert "PermissionDeniedError:403:api_key_is_not_allowed" in guard_eval.render_markdown(report)


def test_cli_upstage_builds_classifier_and_reports_mistakes(
    dataset: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """--provider upstage: 설정 두 개(추론 끔/켬 low), 미탐·오탐 목록, 알려진 단가로 비용."""
    from types import SimpleNamespace

    from housing_rag.agent import guard as guard_module

    def answer(request: dict[str, Any]) -> Any:  # 모두 ok로 답한다 → 판정 두 줄은 LLM 미탐
        n = len(json.loads(request["messages"][1]["content"])["sentences"])
        verdicts = [{"index": i, "verdict": "ok", "reason_code": "other"} for i in range(n)]
        message = SimpleNamespace(content=json.dumps({"verdicts": verdicts}))
        return SimpleNamespace(
            model="solar-pro-4-260806",
            choices=[SimpleNamespace(message=message, finish_reason="stop")],
            usage={"prompt_tokens": 2000, "completion_tokens": 100},
        )

    client = _ChatClient(answer)
    real_build = guard_module.build_classifier
    monkeypatch.setattr(
        guard_module, "build_classifier", lambda s, g, **kw: real_build(s, g, client=client, **kw)
    )
    for name in ("GUARD_PROVIDER", "UPSTAGE_GUARD_MODEL", "UPSTAGE_BASE_URL", "LLM_PRICES_FILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("UPSTAGE_GUARD_TEMPERATURE", raising=False)
    monkeypatch.delenv("UPSTAGE_GUARD_FREQUENCY_PENALTY", raising=False)
    monkeypatch.setenv("UPSTAGE_GUARD_REASONING_EFFORT", "high")  # 명령줄이 이긴다
    base = [str(dataset), "--provider", "upstage", "--live", "--env-file", str(tmp_path / "none")]

    assert guard_eval.main([*base, "--out", str(tmp_path / "off")]) == 0
    assert guard_eval.main([*base, "--out", str(tmp_path / "on"), "--reasoning-effort", "low"]) == 0
    first, second = client.requests
    assert "reasoning_effort" not in first and second["reasoning_effort"] == "low"
    assert first["model"] == second["model"] == "solar-pro-4"
    assert len(json.loads(first["messages"][1]["content"])["sentences"]) == 4  # 한 묶음(≤12)

    off = json.loads((tmp_path / "off.json").read_text(encoding="utf-8"))
    on = json.loads((tmp_path / "on.json").read_text(encoding="utf-8"))
    assert off["meta"]["provider"] == "upstage" and off["meta"]["model"] == "solar-pro-4"
    assert off["meta"]["reasoning_effort"] is None and on["meta"]["reasoning_effort"] == "low"
    assert off["meta"]["base_url_host"] == "api.upstage.ai"
    assert (off["meta"]["temperature"], off["meta"]["frequency_penalty"]) == (0.0, 0.0)
    assert off["llm"]["stopped"] is None and off["llm"]["calls"] == 1
    assert off["llm"]["cost_usd"] == pytest.approx((2000 * 0.15 + 100 * 0.60) / 1e6)
    assert {m["id"] for m in off["mistakes"]["llm_only"]["fn"]} == {"t-j1", "t-j2"}
    assert off["mistakes"]["llm_only"]["fp"] == []
    assert set(off["mistakes"]) == {"llm_only", "regex_off+llm"}
    md = (tmp_path / "off.md").read_text(encoding="utf-8")
    assert "upstage / solar-pro-4 (reasoning 보내지 않음" in md and "미탐 `t-j1`" in md
    assert "(reasoning low" in (tmp_path / "on.md").read_text(encoding="utf-8")
    assert "regex_off+llm" in capsys.readouterr().out


def test_cli_exits_nonzero_on_fatal_error(
    dataset: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    from housing_rag.agent.guard import UpstageJudgmentClassifier

    client = _ChatClient(_credit_error())
    clf = UpstageJudgmentClassifier(client, model="solar-pro-4")
    monkeypatch.setattr(
        guard_eval, "_live_classifier", lambda args: (clf, None, {"provider": "upstage"})
    )
    code = guard_eval.main([str(dataset), "--out", str(tmp_path / "r"), "--live"])
    out = capsys.readouterr().out
    assert code == 1 and len(client.requests) == 1
    assert "stopped=fatal_error" in out and "403:api_key_is_not_allowed" in out
