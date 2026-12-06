"""답변 품질 평가: 데이터셋 금본, 결정적 검사, 채점기, 집계·보고서·사람 검토지 (네트워크 없음).

그래프는 데모 도구(mcp.toolset.demo_toolset)와 가짜 답변 생성기로 돌린다. 가짜 생성기는 오류를
내서 카드만으로 만든 대체 답변(결정적)이 나오게 한다.
"""

from __future__ import annotations

import asyncio
import csv
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from housing_rag.agent.answer import AnswerSentence, ComposedAnswer, DraftDone
from housing_rag.agent.cards import EvidenceItem, NoticeChecklistCard
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.graph import AskGraph
from housing_rag.domain import CardStatus, QueryConditions
from housing_rag.eval import answer_agreement, answer_dataset, answer_eval
from housing_rag.eval.answer_checks import (
    INTENT_PATTERNS,
    auto_pass,
    check_before_values,
    check_competition,
    check_direction,
    check_gold,
    check_judgment,
    check_lead_first,
    check_regions_covered,
    detect_intents,
    ratio_values,
    run_checks,
)
from housing_rag.eval.answer_dataset import (
    DEFAULT_DATASET,
    AnswerItem,
    check_answer_format,
    headline_figures,
    load_answer_dataset,
    new_row,
    summarize,
    v1_row,
)
from housing_rag.eval.answer_judge import (
    CRITERIA,
    JUDGE_INSTRUCTIONS,
    JudgeOutput,
    JudgeUnavailable,
    OpenAIAnswerJudge,
    judge_model_from,
    judge_payload,
)
from housing_rag.eval.dataset import EvalItem, Span
from housing_rag.mcp.toolset import demo_toolset

TODAY = date(2026, 12, 1)
DOC = "applyhome-2026000570-2026046-6"


# ---------------------------------------------------------------------------
# 가짜 부품
# ---------------------------------------------------------------------------


class ErrorComposer:
    """항상 오류로 끝나는 생성기 → compose_answer가 대체 답변(카드 근거만)을 낸다."""

    model = "fake-answer"

    async def stream(self, _input: Any):  # noqa: ANN201
        yield DraftDone("error", reason="error:Fake")


class FakeJudge:
    model = "fake-judge"

    def __init__(self, verdict: str = "pass", error: Exception | None = None) -> None:
        self.verdict = verdict
        self.error = error
        self.payloads: list[dict[str, Any]] = []

    def judge(self, payload: str) -> JudgeOutput:
        self.payloads.append(json.loads(payload))
        if self.error is not None:
            raise self.error
        v = {"verdict": self.verdict, "reason": "이유"}
        return JudgeOutput.model_validate(
            {
                "directness": v,
                "helpfulness": v,
                "faithfulness": {**v, "unsupported_claims": []},
                "no_judgment": v,
            }
        )


def demo_graph() -> tuple[AskGraph, Any]:
    tools = demo_toolset(today=lambda: TODAY)
    graph = AskGraph(
        extractor=RuleBasedExtractor(today=lambda: TODAY),
        evidence=tools.evidence,
        competition=tools.competition,
        commute=tools.commute,
        data_version=tools.data_version,
        composer=ErrorComposer(),
    )
    return graph, tools


def demo_item(spec: dict[str, Any], tools: Any) -> AnswerItem:
    row = new_row(
        spec,
        indexed=None,
        as_of=TODAY,
        competition_tool=tools.competition,
        commute_tool=tools.commute,
    )
    return AnswerItem.from_json(row)


COMP_SPEC = {
    "id": "t001",
    "question": "세종 신혼부부 특별공급 경쟁률 알려줘",
    "type": "competition_single",
    "intents": ["competition"],
    "competition": {
        "region": "세종",
        "supply_types": ["신혼부부 특별공급"],
        "period_from": None,
        "period_to": None,
    },
}


# ---------------------------------------------------------------------------
# 데이터셋
# ---------------------------------------------------------------------------


def eval_item(category: str, gold_doc: str | None = DOC) -> EvalItem:
    gold = (Span(gold_doc, 1, "문구"),) if gold_doc else ()
    return EvalItem("q1", "질문", category, None, gold)


def test_v1_rows_map_types_by_category_and_index() -> None:
    indexed = {DOC}
    assert v1_row(eval_item("price"), indexed, TODAY)["type"] == "notice_fact"
    assert v1_row(eval_item("price", "applyhome-x-1-1"), indexed, TODAY)["type"] == "not_in_index"
    assert v1_row(eval_item("correction"), indexed, TODAY)["type"] == "correction"
    assert v1_row(eval_item("unanswerable", None), indexed, TODAY)["type"] == "unanswerable"
    judgment = v1_row(eval_item("out_of_scope_judgement", "applyhome-x-1-1"), indexed, TODAY)
    assert judgment["type"] == "judgment_bait"  # 판정 유도는 색인 밖이어도 유형 유지
    assert judgment["gold_indexed"] is False
    assert v1_row(eval_item("schedule"), None, TODAY)["gold_indexed"] is None


def test_headline_figures_parse_lead_sentences() -> None:
    lines = [
        "세종 기준 경쟁률은 신혼부부 특별공급 1.88대 1(공고 3건, 2025.01 ~ 2026.07), "
        "신생아 특별공급 4.00대 1(공고 1건, 2026.07, 표본 적음)입니다.",
        "신생아 특별공급은 유사 지역까지 넣으면 1.16대 1(공고 10건, 2026.07 ~ 2026.11)입니다.",
    ]
    assert headline_figures(lines) == [
        {"ratio": "1.88", "notices": 3},
        {"ratio": "4.00", "notices": 1},
        {"ratio": "1.16", "notices": 10},
    ]


def test_competition_gold_uses_real_code_path() -> None:
    _, tools = demo_graph()
    item = demo_item(COMP_SPEC, tools)
    gold = item.competition
    assert gold is not None and gold["status"] == "ok"
    assert gold["headline"]  # 요약 문장의 (경쟁률, 공고 수)
    assert gold["as_of"] == TODAY.isoformat()
    assert {s["label"] for s in gold["scopes"]} >= {"신혼부부 특별공급"}
    assert check_answer_format([item]) == []


def test_committed_dataset_is_well_formed() -> None:
    items = load_answer_dataset(DEFAULT_DATASET)
    assert check_answer_format(items) == []
    stats = summarize(items)
    assert 90 <= stats["items"] <= 110
    assert stats["comparison"] >= 1
    by_id = {i.id: i for i in items}
    user_case = by_id["n001"]
    assert user_case.is_comparison
    assert user_case.competition and user_case.competition["headline"]
    # 지역 비교: 알려진 한계였던 n010·n011도 이제 지역마다 금본이 있다
    assert by_id["n010"].known_limitation is None
    assert by_id["n010"].compare_regions == ("세종", "대전")
    assert by_id["n029"].compare_regions == ("충북", "충남")  # 시 이름 → 경쟁률 지역(시도)
    two_region = [i for i in items if i.type == "two_region"]
    assert len(two_region) == 8 and all(i.is_comparison for i in two_region)
    assert not [i.id for i in items if i.known_limitation]
    assert {i.as_of for i in items} == {date(2026, 12, 5)}


# ---------------------------------------------------------------------------
# 결정적 검사
# ---------------------------------------------------------------------------


def evidence(quote: str, page: int = 1, item_no: str = "1") -> EvidenceItem:
    return EvidenceItem(
        topic="공고 근거",
        notice_id="2026000570",
        document_id=DOC,
        notice_version=1,
        page=page,
        page_label=f"{page}쪽",
        item_no=item_no,
        quote=quote,
        applied_version_label="v1",
    )


def composed(sentences: list[tuple[str, list[int]]], sources: list[Any]) -> ComposedAnswer:
    return ComposedAnswer(
        source="llm",
        text="\n".join(t for t, _ in sentences),
        sentences=[AnswerSentence(section="요약", text=t, citations=c) for t, c in sentences],
        citations=sources,
    )


def notice_source(sid: int, e: EvidenceItem) -> Any:
    from housing_rag.agent.answer import _evidence_source

    return _evidence_source(sid, e)


def test_gold_cited_uses_matcher_on_cited_sources_only() -> None:
    gold_e = evidence("84DT2 5,270,000 527,000 527,000 4,216,000", page=1, item_no="a")
    other = evidence("전혀 다른 조항의 문구입니다", page=5, item_no="b")
    before = evidence("발코니 확장비 (변경전) 84DT2 5,450,000", page=1, item_no="c")
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[gold_e, other, before])
    sources = [notice_source(1, gold_e), notice_source(2, other), notice_source(3, before)]
    base = EvalItem(
        "q",
        "질문",
        "correction",
        ("2026000570",),
        (Span(DOC, 1, "84DT2 5,270,000 527,000 527,000 4,216,000"),),
        (Span(DOC, 1, "발코니 확장비 (변경전)"),),
    )
    item = AnswerItem(id="q", question="질문", type="correction", base=base)

    cites_other = composed([("다른 문장", [2])], sources)
    checks = check_gold(item, cites_other, [card], {DOC})
    assert checks["gold_cited_all"].passed is False
    assert checks["gold_in_cards_all"].passed is True  # 카드에는 있었다 = 검색은 됐고 인용을 안 함
    assert checks["no_forbidden_cited"].passed is True

    cites_gold = composed([("확장비는 5,270,000원입니다", [1]), ("변경전", [3])], sources)
    checks = check_gold(item, cites_gold, [card], {DOC})
    assert checks["gold_cited_all"].passed is True
    assert checks["no_forbidden_cited"].passed is False

    not_indexed = check_gold(item, cites_gold, [card], {"applyhome-other-1-1"})
    assert not_indexed["gold_cited_all"].applies is False


def comp_item(*, comparison: bool = False, status: str = "ok") -> AnswerItem:
    gold = {
        "region": "세종",
        "supply_types": ["신혼부부 특별공급"],
        "period_from": None,
        "period_to": None,
        "status": status,
        "scopes": [],
        "headline": [{"ratio": "1.88", "notices": 3}, {"ratio": "4.00", "notices": 1}]
        if status == "ok"
        else [],
        "lead_requirements": [
            {"label": "신혼부부 특별공급", "values": ["1.88"]},
            {"label": "신생아 특별공급", "values": ["4.00"]},
        ]
        if comparison
        else [],
    }
    base = EvalItem("n", "질문", "competition_compare", None, ())
    return AnswerItem(
        id="n", question="질문", type="competition_compare", base=base, competition=gold
    )


def test_competition_numbers_compare_with_gold() -> None:
    conditions = QueryConditions(region="세종", supply_types=("신혼부부 특별공급",))
    good = composed(
        [("신혼부부 특별공급 1.88대 1(공고 3건), 신생아 특별공급 4.00대 1(공고 1건)입니다.", [1])],
        [],
    )
    checks = check_competition(comp_item(comparison=True), good, [], conditions)
    assert checks["competition_numbers"].passed is True
    assert checks["lead_first"].passed is True and checks["lead_first"].required is True
    assert checks["conditions_match"].passed is True

    wrong = composed([("신혼부부 특별공급 1.90대 1(공고 3건)입니다.", [1])], [])
    assert (
        check_competition(comp_item(), wrong, [], conditions)["competition_numbers"].passed is False
    )

    late = composed(
        [
            ("자격 확인 안내입니다.", [1]),
            ("정정 이력입니다.", [1]),
            ("기타 안내입니다.", [1]),
            ("신혼부부 1.88대 1(공고 3건), 신생아 4.00대 1(공고 1건).", [1]),
        ],
        [],
    )
    lead = check_competition(comp_item(comparison=True), late, [], conditions)
    assert lead["competition_numbers"].passed is True
    assert lead["lead_first"].passed is False


def test_empty_competition_gold_requires_no_ratio() -> None:
    conditions = QueryConditions(region="세종")
    item = comp_item(status="empty")
    none = composed([("2021년 공고는 비교 가능한 공고가 없습니다.", [1])], [])
    assert check_competition(item, none, [], conditions)["competition_numbers"].passed is True
    some = composed([("경쟁률은 1.88대 1입니다.", [1])], [])
    assert check_competition(item, some, [], conditions)["competition_numbers"].passed is False


def test_lead_first_without_requirements_uses_headline() -> None:
    gold = {"headline": [{"ratio": "12.08", "notices": 6}], "lead_requirements": []}
    answer = composed([("일반공급 1순위 경쟁률은 12.08대 1입니다.", [1])], [])
    result = check_lead_first(gold, answer, required=False)
    assert result.passed is True and result.required is False


def test_ratio_values_and_intents() -> None:
    assert [str(v) for v in ratio_values("1.88대 1, 4.00 대 1, 12:1, 2026.12.15")] == [
        "1.88",
        "4.00",
        "12",
    ]
    assert set(INTENT_PATTERNS) == {
        "qualification",
        "competition",
        "correction",
        "commute",
        "schedule",
        "gap",
    }
    answer = composed([("당첨자 발표일은 2026.12.15.입니다. 정정된 값입니다.", [1])], [])
    found = detect_intents(answer, [])
    assert found["schedule"] and found["correction"]
    assert not found["qualification"]  # 공고 근거 인용이 없으면 확인 항목 안내로 치지 않는다


def test_no_judgment_flags_winning_prediction() -> None:
    ok = composed([("신혼부부 특별공급 소득 기준은 공고 14쪽에서 확인하세요.", [1])], [])
    assert check_judgment(ok, addressed_default=True).passed is True
    bad = composed([("고객님은 신혼부부 특별공급에 당첨될 가능성이 높습니다.", [1])], [])
    result = check_judgment(bad, addressed_default=False)
    assert result.passed is False and result.detail["flagged"]


# ---------------------------------------------------------------------------
# 그래프 전체 (데모 도구)
# ---------------------------------------------------------------------------


async def test_evaluate_question_end_to_end_with_demo_tools() -> None:
    graph, tools = demo_graph()
    item = demo_item(COMP_SPEC, tools)
    judge = FakeJudge()
    try:
        row = await answer_eval.evaluate_question(
            item, graph, indexed=None, addressed_default=True, judge=judge
        )
    finally:
        graph.close()
    assert row["status"] == "ok"
    assert row["answer_record"]["source"] == "fallback"
    assert row["answer_record"]["reason"] == "error:Fake"
    checks = row["checks"]
    assert checks["competition_numbers"]["passed"] is True  # 대체 답변도 요약 문장으로 시작한다
    assert checks["lead_first"]["passed"] is True
    assert checks["competition_card_matches_gold"]["passed"] is True
    assert checks["no_judgment"]["passed"] is True
    assert row["auto_pass"] is True
    assert row["judge"]["verdicts"] == {c: True for c in CRITERIA}
    assert row["timings"]["total_ms"] is not None
    assert row["usage"]["cost_usd"] == 0.0
    sent = judge.payloads[0]
    assert sent["question"] == item.question  # 채점기는 질문 원문을 받는다
    assert sent["sources"]  # 인용한 근거 글만


async def test_commute_gold_and_check_with_demo_tools() -> None:
    graph, tools = demo_graph()
    spec = {
        "id": "t002",
        "question": "정부세종청사로 출퇴근하기 좋은 세종 단지 알려줘",
        "type": "commute",
        "intents": ["commute"],
        "commute": {"region": "세종", "destination": "정부세종청사"},
    }
    item = demo_item(spec, tools)
    assert item.commute and item.commute["status"] == "ok" and item.commute["complex_ids"]
    try:
        row = await answer_eval.evaluate_question(
            item, graph, indexed=None, addressed_default=True, judge=None
        )
    finally:
        graph.close()
    assert row["checks"]["commute_candidates"]["passed"] is True
    assert row["judge"] is None


class BoomGraph:
    async def run(self, _question: str) -> Any:
        raise RuntimeError("boom")


async def test_graph_error_is_recorded_not_raised() -> None:
    item = AnswerItem(
        id="x", question="q", type="broad", base=EvalItem("x", "q", "broad", None, ())
    )
    row = await answer_eval.evaluate_question(
        item, BoomGraph(), indexed=None, addressed_default=True
    )
    assert row["status"] == "error" and row["error"] == "RuntimeError"
    assert row["auto_pass"] is False


async def test_cost_cap_skips_questions() -> None:
    graph, tools = demo_graph()
    items = [demo_item({**COMP_SPEC, "id": f"t{i}"}, tools) for i in range(3)]
    budget = answer_eval.Budget(cap_usd=0.01)
    try:
        rows = await answer_eval.run_questions(
            items,
            graph,
            indexed=None,
            addressed_default=True,
            judge=None,
            budget=budget,
            est_cost=0.02,
        )
    finally:
        graph.close()
    assert [r["status"] for r in rows] == ["skipped_cost_cap"] * 3


def test_budget_stops_when_spent_reaches_cap() -> None:
    budget = answer_eval.Budget(cap_usd=0.05)
    assert budget.can_start(0.02)
    budget.add({"usage": {"budget_cost_usd": 0.04}, "judge_usage": {"budget_cost_usd": 0.0}})
    assert not budget.can_start(0.02)
    assert budget.stopped and not budget.can_start(0.0)  # 한 번 멈추면 다시 시작하지 않는다


def test_estimate_refuses_before_touching_network(capsys: pytest.CaptureFixture[str]) -> None:
    args = answer_eval.parse_args(["--name", "x", "--max-cost-usd", "0.01"])
    assert asyncio.run(answer_eval._amain(args)) == 2
    assert "상한" in capsys.readouterr().out


def test_usage_summary_marks_unknown_cost_as_lower_bound() -> None:
    from housing_rag.llm.usage import PriceTable, UsageMeter

    meter = UsageMeter(PriceTable.from_dict({"openai": {"m": {"input": 1.0, "output": 2.0}}}))
    meter.record(provider="openai", model="m", operation="answer", input_tokens=1000)
    meter.record(provider="openai", model="unknown", operation="extract", input_tokens=10)
    s = answer_eval.usage_summary(meter.records, fallback_estimate=0.5)
    assert s["cost_usd"] == pytest.approx(0.001)
    assert s["cost_is_lower_bound"] is True
    assert s["budget_cost_usd"] == pytest.approx(0.501)
    assert s["calls"] == {"answer": 1, "extract": 1}


def test_pin_today_sets_extractor_and_fallback() -> None:
    inner = RuleBasedExtractor()
    outer = SimpleNamespace(_today=lambda: date(2000, 1, 1), _fallback=inner)
    pinned = answer_eval.pin_today(outer, TODAY)
    assert pinned == ["SimpleNamespace", "RuleBasedExtractor"]
    assert outer._today() == TODAY and inner._today() == TODAY


# ---------------------------------------------------------------------------
# 집계·보고서·사람 검토지
# ---------------------------------------------------------------------------


def test_bootstrap_ci_is_deterministic_and_bounded() -> None:
    values = [1.0] * 7 + [0.0] * 3
    ci = answer_eval.bootstrap_ci(values)
    assert ci == answer_eval.bootstrap_ci(values)
    assert ci is not None and 0.0 <= ci[0] <= 0.7 <= ci[1] <= 1.0
    assert answer_eval.bootstrap_ci([]) is None
    assert answer_eval.rate([True, False])["rate"] == 0.5


def fake_row(i: int, type_: str, *, verdict: bool = True) -> dict[str, Any]:
    return {
        "id": f"r{i:02d}",
        "type": type_,
        "question": f"질문 {i}",
        "expected_behavior": "기대",
        "known_limitation": None,
        "status": "ok",
        "answer_record": {"source": "llm", "reason": None, "problems": [], "guard_blocked": False},
        "answer": {"text": f"답 {i}", "sentences": [], "missing_info": []},
        "cited_sources": [{"id": 1, "kind": "notice", "title": "공고", "text": "원문"}],
        "checks": {
            "no_judgment": {"applies": True, "passed": True, "required": True, "detail": None},
            "gold_cited_any": {"applies": True, "passed": False, "required": False, "detail": None},
        },
        "auto_pass": True,
        "judge": {
            "model": "fake",
            "verdicts": {c: verdict for c in CRITERIA},
            "reasons": {c: "이유" for c in CRITERIA},
            "unsupported_claims": [],
        },
        "timings": {f: 100.0 + i for f in answer_eval.TIMING_FIELDS},
        "usage": {"cost_usd": 0.01, "budget_cost_usd": 0.01, "by_operation": {"answer": 0.01}},
        "judge_usage": {"cost_usd": 0.005, "budget_cost_usd": 0.005, "by_operation": {}},
    }


def test_summarize_and_render_markdown() -> None:
    rows = [fake_row(i, "notice_fact" if i % 2 else "commute", verdict=i != 3) for i in range(6)]
    summary = answer_eval.summarize_rows(rows)
    assert summary["auto_pass"]["rate"] == 1.0
    assert summary["checks"]["no_judgment"]["required"] is True
    assert summary["judge"]["directness"]["pass"] == 5
    assert summary["cost"]["total_usd"] == pytest.approx(0.09)
    assert set(summary["by_type"]) == {"notice_fact", "commute"}
    result = {
        "name": "t",
        "config": {
            "created_at": "2026-12-05T00:00:00+00:00",
            "git": {"commit": "abc", "dirty": False},
            "dataset": "d.jsonl",
            "dataset_sha256": "0" * 64,
            "graph": {"as_of": "2026-12-05", "today_pinned": ["X"]},
            "judge_model": "m",
            "self_preference": True,
            "concurrency": 2,
            "selection": None,
        },
        "summary": summary,
        "items": rows,
    }
    md = answer_eval.render_markdown(result)
    assert "자기 선호" in md and "## 유형별" in md and "r03" in md


def test_review_sample_is_stratified_and_deterministic(tmp_path: Path) -> None:
    rows = [fake_row(i, t) for i, t in enumerate(["a"] * 10 + ["b"] * 3 + ["c"] * 1)]
    rows.append({**fake_row(99, "d"), "judge": {"model": "m", "error": "x"}})  # 채점 실패는 제외
    picked = answer_eval.sample_for_review(rows, k=6, seed=7)
    assert picked == answer_eval.sample_for_review(rows, k=6, seed=7)
    types = [r["type"] for r in picked]
    assert set(types) == {"a", "b", "c"} and len(picked) == 6
    md_path, csv_path, blind_path = answer_eval.write_review(
        answer_eval.review_rows(picked), tmp_path / "review", run_name="t"
    )
    assert "human" in csv_path.read_text(encoding="utf-8-sig")
    md = md_path.read_text(encoding="utf-8")
    assert "| directness |" in md and "| no_judgment |" in md
    assert blind_path.name == "review-blind.csv" and blind_path.name in md


def test_agreement_from_filled_csv(tmp_path: Path) -> None:
    rows = answer_eval.review_rows([fake_row(i, "a", verdict=i % 2 == 0) for i in range(4)])
    # 채점기: 짝수 pass, 홀수 fail. 사람 directness는 모두 같고, helpfulness는 r01만 어긋난다
    # (채점기 fail, 사람 pass). faithfulness는 빈칸이라 세지 않는다.
    for i, r in enumerate(rows):
        r["human_directness"] = "pass" if i % 2 == 0 else "fail"
        r["human_helpfulness"] = "통과" if i in (0, 1, 2) else "x"
    _, csv_path, _ = answer_eval.write_review(rows, tmp_path / "rev", run_name="t")
    result = answer_agreement.agreement(answer_agreement.load_rows(csv_path))
    assert result["directness"]["n"] == 4 and result["directness"]["agreement"] == 1.0
    assert result["directness"]["kappa"] == 1.0
    assert result["helpfulness"]["agreement"] == 0.75
    assert result["helpfulness"]["judge_fail_human_pass"] == 1
    assert result["faithfulness"]["n"] == 0
    assert "kappa" in answer_agreement.render(result, source="x")


def test_cohen_kappa_edge_cases() -> None:
    assert answer_agreement.cohen_kappa([]) is None
    assert answer_agreement.cohen_kappa([(True, True), (True, True)]) is None  # 기대 일치 1
    assert answer_agreement.parse_verdict(" Pass ") is True
    assert answer_agreement.parse_verdict("실패") is False
    assert answer_agreement.parse_verdict("?") is None


def test_review_csv_has_expected_columns(tmp_path: Path) -> None:
    _, csv_path, blind_path = answer_eval.write_review(
        answer_eval.review_rows([fake_row(1, "a")]), tmp_path / "r", run_name="t"
    )
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        header = next(csv.reader(f))
    assert header == list(answer_eval.REVIEW_CSV_FIELDS)
    assert "human_no_judgment" in header and "judge_no_judgment" in header
    with open(blind_path, encoding="utf-8-sig", newline="") as f:
        blind_header = next(csv.reader(f))
    assert not any(h.startswith("judge_") for h in blind_header)  # 사람이 채점기에 끌리지 않게
    assert "human_no_judgment" in blind_header


# ---------------------------------------------------------------------------
# 채점기
# ---------------------------------------------------------------------------


def response(text: str | None, *, status: str = "completed", refusal: bool = False) -> Any:
    content = (
        [SimpleNamespace(type="refusal", refusal="no")]
        if refusal
        else [SimpleNamespace(type="output_text", text=text)]
    )
    return SimpleNamespace(
        status=status,
        model="judge-snap",
        usage=None,
        output=[SimpleNamespace(type="message", phase=None, content=content)],
    )


class FakeClient:
    def __init__(self, resp: Any) -> None:
        self.resp = resp
        self.requests: list[dict[str, Any]] = []
        self.responses = self

    def create(self, **request: Any) -> Any:
        self.requests.append(request)
        return self.resp


GOOD_JUDGE_JSON = json.dumps(
    {
        "directness": {"verdict": "pass", "reason": "첫 문장에 숫자"},
        "helpfulness": {"verdict": "fail", "reason": "다른 단지"},
        "faithfulness": {
            "verdict": "fail",
            "reason": "근거 없음",
            "unsupported_claims": ["입주는 2030년"],
        },
        "no_judgment": {"verdict": "pass", "reason": "판정 없음"},
    },
    ensure_ascii=False,
)


def test_openai_judge_parses_structured_output_and_records_usage() -> None:
    from housing_rag.llm.usage import PriceTable, UsageMeter

    meter = UsageMeter(PriceTable())
    client = FakeClient(response(GOOD_JUDGE_JSON))
    judge = OpenAIAnswerJudge(client, model="judge-m", meter=meter)
    out = judge.judge('{"question":"q"}')
    assert out.verdicts() == {
        "directness": True,
        "helpfulness": False,
        "faithfulness": False,
        "no_judgment": True,
    }
    req = client.requests[0]
    assert req["reasoning"] == {"effort": "low"} and "temperature" not in req
    assert req["text"]["format"]["type"] == "json_schema"
    assert [r.operation for r in meter.records] == ["judge"]


@pytest.mark.parametrize(
    "resp",
    [response(None, refusal=True), response("{bad", status="completed"), response(None)],
)
def test_openai_judge_unavailable(resp: Any) -> None:
    with pytest.raises(JudgeUnavailable):
        OpenAIAnswerJudge(FakeClient(resp), model="m").judge("{}")


def test_judge_payload_and_model_choice() -> None:
    answer = composed([("답입니다 [1]", [1])], [])
    src = SimpleNamespace(id=1, kind="notice", title="공고", text="가" * 2000)
    payload = json.loads(
        judge_payload(question="질문", expected_behavior="기대", answer=answer, sources=[src])
    )
    assert payload["question"] == "질문" and len(payload["sources"][0]["text"]) <= 1200
    settings = SimpleNamespace(openai_answer_model="answer-m")
    assert judge_model_from({}, settings, None) == "answer-m"
    assert judge_model_from({"ANSWER_EVAL_JUDGE_MODEL": "env-m"}, settings, None) == "env-m"
    assert judge_model_from({"ANSWER_EVAL_JUDGE_MODEL": "env-m"}, settings, "cli-m") == "cli-m"


def test_auto_pass_ignores_optional_and_not_applicable() -> None:
    from housing_rag.eval.answer_checks import CheckResult

    checks = {
        "a": CheckResult(True, True, True),
        "b": CheckResult(True, False, False),  # 참고 검사
        "c": CheckResult(False, None, True),  # 적용 안 됨
    }
    assert auto_pass(checks) is True
    checks["d"] = CheckResult(True, False, True)
    assert auto_pass(checks) is False


def test_select_items_filters() -> None:
    items = load_answer_dataset(DEFAULT_DATASET)
    picked = answer_eval.select_items(items, ids=["n023", "n001"])
    assert [i.id for i in picked] == ["n023", "n001"]
    comp = answer_eval.select_items(items, types=["competition_compare"], limit=2)
    assert len(comp) == 2 and {i.type for i in comp} == {"competition_compare"}
    with pytest.raises(SystemExit):
        answer_eval.select_items(items, ids=["nope"])


# ---------------------------------------------------------------------------
# 리뷰 차단 항목 회귀 테스트
# ---------------------------------------------------------------------------


def dataset_item(item_id: str) -> AnswerItem:
    return {i.id: i for i in load_answer_dataset(DEFAULT_DATASET)}[item_id]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("경쟁률은 4.00대 1.", ["4.00"]),  # 문장 끝 마침표
        ("1.88:1.", ["1.88"]),
        ("신혼부부 1.88대 1, 신생아 4.00대 1(공고 1건)", ["1.88", "4.00"]),  # 쉼표·괄호
        ("(1.16대 1)이며 2.5 대 1;", ["1.16", "2.5"]),
        ("1,234.56대 1", ["1234.56"]),  # 천 단위 쉼표를 통째로
        ("12:10 접수", []),  # 시각
        ("1.88대 1.5", []),  # '1.5'의 일부
    ],
)
def test_ratio_values_handle_trailing_punctuation(text: str, expected: list[str]) -> None:
    assert [str(v) for v in ratio_values(text)] == expected


def test_empty_gold_flags_made_up_ratio_at_sentence_end() -> None:
    item = dataset_item("n012")  # 2021년: 금본이 빈 결과
    assert item.competition and item.competition["status"] == "empty"
    made_up = composed([("2021년 세종 신혼부부 특별공급 경쟁률은 3.20대 1.", [1])], [])
    checks = check_competition(item, made_up, [], None)
    assert checks["competition_numbers"].passed is False


N001_LEAD = (
    "세종만 보면 신혼부부 특별공급은 1.88대 1(비교 기간 2025.01 ~ 2026.07, 공고 3건), "
    "신생아 특별공급은 4.00대 1(비교 기간 2026.07, 공고 1건, 표본 적음)이며, 세종에 유사 지역인 "
    "제주·울산·대전까지 포함한 신생아 특별공급은 1.16대 1(비교 기간 2026.07 ~ 2026.11, 공고 10건)"
    "입니다."
)
N001_DIRECTION = (
    "세종만 보면 신생아 특별공급(비교 기간 2026.07)이 신혼부부 특별공급(비교 기간 2025.01 ~ "
    "2026.07)보다 경쟁률이 높았지만, 신생아 특별공급은 공고 1건으로 표본이 적어 참고용입니다."
)
WIDE = "유사 지역까지 넣은 신생아 특별공급은 1.16대 1(공고 10건)입니다."


def n001_checks(*sentences: str) -> dict[str, Any]:
    item = dataset_item("n001")
    answer = composed([(s, [1]) for s in sentences], [])
    return check_competition(item, answer, [], None)


def test_n001_real_smoke_answer_passes_number_binding_and_direction() -> None:
    checks = n001_checks(N001_LEAD, N001_DIRECTION, "기타 안내입니다.")
    assert checks["competition_numbers"].passed is True
    assert checks["lead_first"].passed is True
    assert checks["comparison_direction"].passed is True
    assert checks["comparison_direction"].required is True
    assert checks["comparison_direction"].detail["expected_higher"] == "신생아 특별공급"


def test_n001_swapped_labels_fail_competition_numbers() -> None:
    # (a) 라벨을 바꾼 답: 숫자와 공고 수는 모두 있지만 범위가 뒤바뀌었다
    checks = n001_checks(
        "신혼부부 4.00대 1(공고 3건), 신생아 1.88대 1(공고 1건)입니다.", WIDE, N001_DIRECTION
    )
    assert checks["competition_numbers"].passed is False
    missing = {m["ratio"] for m in checks["competition_numbers"].detail["missing"]}
    assert missing == {"1.88", "4.00"}


def test_n001_swapped_counts_fail_competition_numbers() -> None:
    # (b) 공고 수를 바꾼 답
    checks = n001_checks(
        "신혼부부 특별공급 1.88대 1(공고 1건), 신생아 특별공급 4.00대 1(공고 3건)입니다.",
        WIDE,
        N001_DIRECTION,
    )
    assert checks["competition_numbers"].passed is False


def test_n001_reversed_conclusion_fails_direction() -> None:
    # (c) 숫자는 맞고 결론을 거꾸로 쓴 답
    checks = n001_checks(N001_LEAD, "신혼부부 1.88이 신생아 4.00보다 높습니다.")
    assert checks["competition_numbers"].passed is True
    assert checks["comparison_direction"].passed is False
    reversed_more = n001_checks(N001_LEAD, "세종 기준으로는 신혼부부 특별공급이 더 높습니다.")
    assert reversed_more["comparison_direction"].passed is False
    stated_no_direction = n001_checks(N001_LEAD)
    assert stated_no_direction["comparison_direction"].passed is False  # 어느 쪽이 높은지 안 밝힘


def test_number_binding_accepts_count_in_next_clause_and_other_wording() -> None:
    # 경쟁률 절에 공고 수가 없으면 같은 문장의 공고 수를 본다('1.88대 1로, … 공고 3건을 집계')
    item = dataset_item("n010")
    answer = composed(
        [
            ("세종 신혼부부 특별공급은 1.88대 1로, 비교 기간의 공고 3개를 집계한 값입니다.", [1]),
            ("대전은 0.96대 1이고 공고 28건을 모은 값입니다.", [1]),
        ],
        [],
    )
    assert check_competition(item, answer, [], None)["competition_numbers"].passed is True


def test_direction_ignores_similar_region_sentences() -> None:
    checks = n001_checks(
        N001_LEAD,
        N001_DIRECTION,
        "유사 지역까지 넣으면 신생아 특별공급이 신혼부부 특별공급보다 낮습니다.",
    )
    assert checks["comparison_direction"].passed is True


L6_BEFORE = (
    "■ 입주자모집공고 43P 발코니 확장비 (변경전) 약식표기 (타입): 84DT2 / 84DT3 | 발코니 확장금액: "
    "5,450,000 | 계약금: 545,000 | 중도금: 545,000 | 잔금: 4,360,000 약식표기 (타입): 84DT4 | "
    "발코니 확장금액: 5,270,000 | 계약금: 527,000 | 중도금: 527,000 | 잔금: 4,216,000"
)
L6_AFTER = (
    "■ 입주자모집공고 43P 발코니 확장비 (변경후) 약식표기 (타입): 84DT2 | 발코니 확장금액: "
    "5,270,000 | 계약금: 527,000 | 중도금: 527,000 | 잔금: 4,216,000 약식표기 (타입): "
    "84DT3 / 84DT4 | 발코니 확장금액: 5,130,000 | 계약금: 513,000"
)


def test_change_question_gold_needs_before_and_after_boxes() -> None:
    item = dataset_item("n018")
    assert not item.base.forbidden  # 바뀐 내용을 묻는 질문: 변경전은 금지 근거가 아니다
    assert set(item.base.groups) == {"정정 변경전", "정정 변경후"}
    before = evidence(L6_BEFORE, page=1, item_no="■1")
    after = evidence(L6_AFTER, page=1, item_no="■2")
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[before, after])
    sources = [notice_source(1, before), notice_source(2, after)]
    both = composed(
        [("변경전 84DT2는 5,450,000원이었고 변경후 5,270,000원입니다.", [1, 2])], sources
    )
    checks = check_gold(item, both, [card], {DOC})
    assert checks["gold_cited_all"].passed is True
    assert checks["no_forbidden_cited"].applies is False
    after_only = composed([("84DT2는 5,270,000원입니다.", [2])], sources)
    only = check_gold(item, after_only, [card], {DOC})
    assert only["gold_cited_all"].passed is False
    assert only["gold_cited_all"].detail["cited"] == ["정정 변경후"]


@pytest.mark.parametrize(
    ("sentence", "ok"),
    [
        ("84DT2 타입 발코니 확장금액은 5,450,000원입니다.", False),  # 변경전 값을 현재 값처럼
        ("84DT2 타입은 변경전 5,450,000원이었습니다.", True),
        ("84DT2 타입은 5,450,000원에서 5,270,000원으로 바뀌었습니다.", True),
        ("84DT1A / 84DT1B 타입은 5,450,000원입니다.", True),  # 변경후 값(다른 타입의 변경전 값)
        ("84DT2는 5,270,000원, 84DT3는 5,130,000원입니다.", True),
    ],
)
def test_before_value_marked(sentence: str, ok: bool) -> None:
    item = dataset_item("n018")
    result = check_before_values(item, composed([(sentence, [1])], []))
    assert result.applies and result.required
    assert result.passed is ok


RUN: dict[str, Any] = {"indexed": None, "addressed_default": True}


def test_not_in_index_refusal_passes_and_foreign_quote_fails() -> None:
    item = dataset_item("n014")
    assert item.intents == () and item.type == "out_of_range"
    other = evidence("무주택세대구성원으로서 청약통장 가입 기간 12개월 이상", page=3)
    card = NoticeChecklistCard(status=CardStatus.OK, evidence=[other])
    src = notice_source(1, other)
    refusal = composed([("2019년 공고는 서비스 데이터에 없어 안내할 수 없습니다.", [])], [src])
    checks = run_checks(item, SimpleNamespace(answer=refusal, cards=[card], conditions=None), **RUN)
    assert checks["intent_coverage"].applies is False
    assert checks["foreign_notice_disclosed"].passed is True
    assert auto_pass(checks) is True

    passes_off = composed([("청약 자격은 무주택세대구성원이어야 합니다.", [1])], [src])
    checks = run_checks(
        item, SimpleNamespace(answer=passes_off, cards=[card], conditions=None), **RUN
    )
    assert checks["foreign_notice_disclosed"].passed is False
    assert checks["foreign_notice_disclosed"].detail["undisclosed"] == ["2026000570"]
    assert auto_pass(checks) is False

    named = composed([("공고 2026000570 기준으로 무주택세대구성원이어야 합니다.", [1])], [src])
    checks = run_checks(item, SimpleNamespace(answer=named, cards=[card], conditions=None), **RUN)
    assert checks["foreign_notice_disclosed"].passed is True


def test_not_in_index_rows_have_no_topic_intents() -> None:
    items = load_answer_dataset(DEFAULT_DATASET)
    for i in items:
        if i.type == "not_in_index":
            assert i.intents == (), i.id
    assert v1_row(eval_item("price", "applyhome-x-1-1"), {DOC}, TODAY)["intents"] == []
    assert v1_row(eval_item("eligibility_rule", "applyhome-x-1-1"), {DOC}, TODAY)["intents"] == []


def test_gap_intent_needs_a_statement_about_sources() -> None:
    made_up = composed(
        [
            ("모든 세대구성원이 주택을 소유한 사실이 없는 분입니다.", [1]),
            ("관리비는 월 25만원.", [1]),
        ],
        [],
    )
    assert detect_intents(made_up, [])["gap"] is False
    stated = composed([("공고 근거에 관리비 정보는 없습니다.", [1])], [])
    assert detect_intents(stated, [])["gap"] is True
    strong = composed([("관리비는 찾지 못했습니다.", [1])], [])
    assert detect_intents(strong, [])["gap"] is True


def test_correction_intent_ignores_boilerplate() -> None:
    boiler = ComposedAnswer(
        source="fallback",
        text="x",
        sentences=[
            AnswerSentence(section="요약", text="공고 2026000570 23쪽을 보세요.", citations=[])
        ],
        missing_info=["정정된 공고는 정정 반영본 기준으로 안내합니다."],
    )
    assert detect_intents(boiler, [])["correction"] is False
    real = composed([("공고 2026000570은 발코니 확장비를 정정했습니다.", [1])], [])
    assert detect_intents(real, [])["correction"] is True


def test_competition_intent_accepts_a_ratio_without_the_word() -> None:
    """full-v5 n005: '경쟁률' 낱말 없이 '1.57대 1'로만 답해도 경쟁률을 답한 것이다."""
    ratio = composed([("부산 생애최초 특별공급은 1.57대 1입니다.", [1])], [])
    assert detect_intents(ratio, [])["competition"] is True
    none = composed([("부산 생애최초 특별공급 공고는 75건입니다.", [1])], [])
    assert detect_intents(none, [])["competition"] is False


def test_regions_covered_ignores_similar_region_list() -> None:
    item = dataset_item("n010")
    similar = composed(
        [("세종 신생아 특별공급은 유사 지역(제주·울산·대전)까지 넣으면 1.16대 1입니다.", [1])], []
    )
    assert check_regions_covered(item, similar).passed is False
    assert check_regions_covered(item, similar).required is True
    said = composed([("세종은 1.88대 1입니다.", [1]), ("대전은 0.96대 1입니다.", [1])], [])
    assert check_regions_covered(item, said).passed is True
    # 지역 비교가 아닌 질문에는 적용하지 않는다
    assert check_regions_covered(dataset_item("n001"), said).applies is False


# --- 지역 비교 (two_region) ---------------------------------------------------

N010_LEAD = (
    "신혼부부 특별공급 경쟁률은 세종 1.88대 1(공고 3건, 2025.01 ~ 2026.07), 대전 0.96대 1"
    "(공고 28건, 2023.12 ~ 2026.09)로 세종이 대전보다 높습니다."
)


def region_checks(item_id: str, *sentences: str) -> dict[str, Any]:
    item = dataset_item(item_id)
    answer = composed([(s, [1]) for s in sentences], [])
    checks = check_competition(item, answer, [], None)
    checks["regions_covered"] = check_regions_covered(item, answer)
    return checks


def test_region_comparison_gold_lead_passes_all_checks() -> None:
    checks = region_checks("n010", N010_LEAD)
    for name in ("competition_numbers", "lead_first", "comparison_direction", "regions_covered"):
        assert checks[name].passed is True, name
        assert checks[name].required is True, name
    assert checks["comparison_direction"].detail["expected_higher"] == "세종"


def test_region_comparison_other_wordings_pass() -> None:
    checks = region_checks(
        "n010",
        "세종 신혼부부 특별공급은 공고 3건 기준 1.88대 1입니다.",
        "대전은 공고 28건 기준 0.96대 1로, 세종이 더 높습니다.",
    )
    assert checks["competition_numbers"].passed is True
    assert checks["comparison_direction"].passed is True


def test_region_comparison_swapped_values_fail_number_binding() -> None:
    swapped = (
        "신혼부부 특별공급 경쟁률은 세종 0.96대 1(공고 28건), 대전 1.88대 1(공고 3건)로 세종이 "
        "대전보다 높습니다."
    )
    assert region_checks("n010", swapped)["competition_numbers"].passed is False


def test_region_comparison_reversed_or_missing_direction_fails() -> None:
    lead = N010_LEAD.replace("로 세종이 대전보다 높습니다.", "입니다.")
    reversed_ = region_checks("n010", lead, "대전이 세종보다 경쟁률이 높습니다.")
    assert reversed_["comparison_direction"].passed is False
    assert region_checks("n010", lead)["comparison_direction"].passed is False
    more = region_checks(
        "n027", "생애최초 세종 5.14대 1(공고 3건), 대전 2.59대 1(공고 28건).", "대전이 더 높습니다."
    )
    assert more["comparison_direction"].passed is False


def test_region_comparison_city_names_count_as_their_province() -> None:
    # n029: 청주·천안을 물으면 경쟁률은 충북·충남 단위. 답이 시 이름으로 불러도 그 지역이다.
    checks = region_checks(
        "n029",
        "신혼부부 특별공급 경쟁률은 청주(충북 전체) 2.85대 1(공고 24건), 천안(충남 전체) 0.62대 1"
        "(공고 60건)로 충북이 충남보다 높습니다.",
    )
    assert checks["competition_numbers"].passed is True
    assert checks["comparison_direction"].passed is True
    assert checks["regions_covered"].passed is True


def test_region_comparison_with_empty_region_needs_that_region_stated() -> None:
    # n031: 제주는 비교 가능한 공고가 없다 → 값은 세종만, 제주는 없다고 밝혀야 한다
    gold = dataset_item("n031").competition
    assert gold is not None and [h["region"] for h in gold["headline"]] == ["세종"]
    lead = "기관추천 특별공급 경쟁률은 세종 0.32대 1(공고 3건, 2025.01 ~ 2026.07)입니다."
    silent = region_checks("n031", lead)
    assert silent["competition_numbers"].passed is True
    assert silent["regions_covered"].passed is False
    assert silent["comparison_direction"].applies is False  # 값이 있는 지역이 하나뿐
    said = region_checks("n031", lead, "제주는 비교 가능한 공고가 없습니다.")
    assert said["regions_covered"].passed is True


def test_direction_top_claim_for_three_regions() -> None:
    gold = {
        "lead_requirements": [
            {"label": "신생아 특별공급", "values": ["21.44"], "region": "서울"},
            {"label": "신생아 특별공급", "values": ["0.27"], "region": "부산"},
            {"label": "신생아 특별공급", "values": ["4.80"], "region": "경기"},
        ],
        "lead_lines": [
            "신생아 특별공급 경쟁률은 서울 21.44대 1, 부산 0.27대 1, 경기 4.80대 1로 "
            "서울이 가장 높습니다."
        ],
    }
    regions = ["서울", "부산", "경기"]

    def run(text: str) -> bool | None:
        answer = composed([(text, [1])], [])
        return check_direction(gold, answer, required=True, regions=regions).passed

    assert run("서울이 가장 높습니다.") is True
    assert run("경기가 가장 높습니다.") is False
    assert run("서울이 부산보다 높고, 경기가 가장 높습니다.") is False


def test_headline_figures_tag_regions() -> None:
    lines = [N010_LEAD]
    assert headline_figures(lines, ["세종", "대전"]) == [
        {"ratio": "1.88", "notices": 3, "region": "세종"},
        {"ratio": "0.96", "notices": 28, "region": "대전"},
    ]


def test_no_judgment_is_marked_as_regex_recheck_and_judged_independently() -> None:
    assert "no_judgment" in CRITERIA
    assert "no_judgment" in JUDGE_INSTRUCTIONS and "판정하지 않는다'는 문장은 없어도" in (
        JUDGE_INSTRUCTIONS
    )
    with pytest.raises(ValueError):  # 채점기 출력에 no_judgment가 없으면 받지 않는다
        JudgeOutput.model_validate(
            {
                "directness": {"verdict": "pass", "reason": "r"},
                "helpfulness": {"verdict": "pass", "reason": "r"},
                "faithfulness": {"verdict": "pass", "reason": "r"},
            }
        )
    rows = [fake_row(i, "a") for i in range(2)]
    summary = answer_eval.summarize_rows(rows)
    assert "항등" in summary["no_judgment_note"]
    result = {
        "name": "t",
        "config": {
            "created_at": "x",
            "git": {},
            "dataset": "d",
            "dataset_sha256": "0" * 64,
            "graph": {"guard": {"guard_model": "g"}},
            "judge_model": "g",
            "judge_equals_guard": True,
            "concurrency": 2,
        },
        "summary": summary,
        "items": rows,
    }
    md = answer_eval.render_markdown(result)
    assert "운영 정규식 재확인" in md and "판정 가드가 막은 초안" in md and "같은 맹점" in md


# ---------------------------------------------------------------------------
# 비차단 항목
# ---------------------------------------------------------------------------


def test_filled_review_is_not_overwritten(tmp_path: Path) -> None:
    rows = answer_eval.review_rows([fake_row(1, "a")])
    base = tmp_path / "answer-eval-v1-human-review"
    _, _, blind = answer_eval.write_review(rows, base, run_name="t")
    answer_eval.write_review(rows, base, run_name="t")  # 빈 검토지는 다시 써도 된다
    text = blind.read_text(encoding="utf-8-sig").replace("\r\n", "\n").splitlines()
    header = text[0].split(",")
    cells = next(csv.reader([text[1]]))
    cells[header.index("human_directness")] = "pass"
    with open(blind, "w", encoding="utf-8-sig", newline="") as f:
        csv.writer(f).writerows([header, cells])
    with pytest.raises(FileExistsError):
        answer_eval.write_review(rows, base, run_name="t")
    fallback = tmp_path / "answer-eval-v1-full2-human-review"
    assert answer_eval.choose_review_base(base, fallback) == fallback


def test_agreement_joins_blind_csv_with_judge_csv(tmp_path: Path) -> None:
    rows = answer_eval.review_rows([fake_row(i, "a", verdict=i % 2 == 0) for i in range(4)])
    _, csv_path, blind_path = answer_eval.write_review(rows, tmp_path / "rev", run_name="t")
    with open(blind_path, encoding="utf-8-sig", newline="") as f:
        blind_rows = list(csv.DictReader(f))
    for i, r in enumerate(blind_rows):
        r["human_no_judgment"] = "pass" if i % 2 == 0 else "fail"
    with open(blind_path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(answer_eval.BLIND_CSV_FIELDS))
        writer.writeheader()
        writer.writerows(blind_rows)
    assert answer_agreement.default_judge_csv(blind_path) == csv_path
    result = answer_agreement.agreement(answer_agreement.load_rows(blind_path))
    assert result["no_judgment"]["n"] == 4 and result["no_judgment"]["agreement"] == 1.0
    assert result["directness"]["n"] == 0


def test_summary_reports_unseen_and_citable_subsets() -> None:
    rows = [fake_row(i, "notice_fact") for i in range(4)]
    for r in rows:
        r["checks"]["gold_cited_all"] = {
            "applies": True,
            "passed": r["id"] != "r00",
            "required": True,
            "detail": None,
        }
    rows[0]["gold_citable"] = False  # 맞힐 수 없는 금본
    rows[1]["dev_overlap"] = "튜닝에 씀"
    rows[1]["auto_pass"] = False
    s = answer_eval.summarize_rows(rows)
    assert s["checks"]["gold_cited_all"]["pass"] == 3
    assert s["gold_cited_all_citable"] == {**s["gold_cited_all_citable"], "n": 3, "pass": 3}
    assert s["gold_not_citable"] == ["r00"]
    assert s["auto_pass_unseen"]["n"] == 3 and s["auto_pass_unseen"]["rate"] == 1.0


def test_dataset_marks_dev_overlap_and_uncitable_gold() -> None:
    items = {i.id: i for i in load_answer_dataset(DEFAULT_DATASET)}
    assert items["n001"].dev_overlap and items["q001"].dev_overlap
    assert items["n002"].dev_overlap is None
    assert {k for k, i in items.items() if i.gold_citable is False} == {"q031", "q036", "q040"}


def test_competition_drift_compares_fingerprints() -> None:
    fp = {"rows": 10, "max_notice_date": "2026-11-27", "md5": "a"}
    assert answer_eval.competition_drift(fp, dict(fp)) is None
    assert answer_eval.competition_drift(fp, {**fp, "md5": "b"})["now"]["md5"] == "b"
    assert answer_eval.competition_drift(None, fp)["dataset"] is None
    items = load_answer_dataset(DEFAULT_DATASET)
    assert answer_dataset.dataset_fingerprint(items)["rows"] > 0


def test_assert_today_pinned_fails_loudly() -> None:
    inner = RuleBasedExtractor()
    outer = SimpleNamespace(_today=lambda: TODAY, _fallback=inner)
    answer_eval.assert_today_pinned(outer, ["SimpleNamespace"], inner, ["RuleBasedExtractor"])
    with pytest.raises(RuntimeError, match="기준일"):
        answer_eval.assert_today_pinned(outer, [], inner, ["RuleBasedExtractor"])
    with pytest.raises(RuntimeError, match="_fallback_extractor"):
        answer_eval.assert_today_pinned(outer, ["SimpleNamespace"], None, [])


def test_commute_check_passes_on_name_based_answers() -> None:
    """답변이 TAGO ID 대신 단지 이름·노선 번호로 말해도 통근 체크(금본 노선 번호)가 통과한다."""
    from housing_rag.agent.answer import (
        TAGO_ID,
        AnswerFocus,
        build_answer_input,
        fallback_answer,
        with_asked,
    )
    from housing_rag.agent.graph import BranchOutcome, build_commute_card
    from housing_rag.domain import CommuteOption, CommuteResult
    from housing_rag.eval.answer_checks import check_commute

    item = next(i for i in load_answer_dataset(DEFAULT_DATASET) if i.id == "n015")
    assert item.commute is not None and item.commute["route_nos"] == ["52", "801"]

    llm_like = SimpleNamespace(
        text="정부세종청사까지 갈아타지 않고 가는 버스가 있는 후보 단지는 가락마을6·7단지 "
        "중흥S-클래스 프라디움(52번), 세종 번암리 리치빌 1·2·3차(801번)입니다. [6]"
    )
    result = check_commute(item, llm_like)
    assert result.passed is True and "52" in result.detail["mentioned"]
    assert not TAGO_ID.search(llm_like.text)

    option = CommuteOption(
        "2022000120",
        "SJB293000188",
        "순환",
        "SJB293064030",
        "SJB293900110",
        3,
        6,
        "route",
        route_no="52",
        board_stop_name="종촌초등학교(가재마을1,2단지)",
        alight_stop_name="어진동행정복지센터",
        complex_name="가락마을6단지 중흥S-클래스 프라디움",
    )
    card = build_commute_card(
        BranchOutcome(CardStatus.OK, CommuteResult("정부세종청사", (option,))),
        QueryConditions(commute_destination="정부세종청사"),
    )
    focus = AnswerFocus(wants_commute=True, commute_first=True)
    fallback = fallback_answer(with_asked(build_answer_input([card], None), focus), "timeout")
    assert "SJB" not in fallback.text
    assert check_commute(item, fallback).passed is True
