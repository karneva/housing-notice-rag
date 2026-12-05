"""화면(api/static)의 이용 안내·데이터 범위·사용량 한도 안내·👍/👎 의견 동작.

Node로 가짜 DOM·fetch를 두고 실제 app.js를 돌린다. Node가 없으면 건너뛴다.
- 페이지를 열면 GET /api/coverage로 데이터 범위를 채운다(실패하면 기본 문구).
- 스트림의 notice 이벤트(하루 비용 상한)는 답변 위에 안내 문구로 보인다.
- 답변이 끝나면 의견 칸이 보이고, 👍/👎·사유를 POST /api/feedback으로 보낸다. 보낸 본문에
  질문 글은 없다.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "housing_rag" / "api" / "static"
NODE = shutil.which("node")

HARNESS = r"""
const fs = require("fs");
const [appPath, scenario] = process.argv.slice(2);

class FakeEl {
  constructor(id) { this.id = id; this.textContent = ""; this.hidden = false; this.className = "";
    this.children = []; this.listeners = {}; this.value = ""; this.disabled = false;
    this.attrs = {}; }
  get childElementCount() { return this.children.length; }
  replaceChildren(...c) { this.children = c; if (!c.length) this.textContent = ""; }
  append(...c) { this.children.push(...c); }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  focus() {}
}
const els = {};
globalThis.Node = FakeEl;
globalThis.document = {
  getElementById: (id) => (els[id] ||= new FakeEl(id)),
  createElement: (tag) => new FakeEl(tag),
  createTextNode: (t) => ({ text: t }),
};
globalThis.window = globalThis;

const enc = new TextEncoder();
const frame = (event, data) =>
  enc.encode("event: " + event + "\ndata: " + JSON.stringify(data) + "\n\n");
const CARD = { kind: "competition", title: "경쟁률 비교", status: "empty", message: null,
  regions: [], groups: [], compared_notices: [], exclusions: [], notes: [] };
const FINAL = { source: "fallback", reason: "daily_budget", sentences: [], missing_info: [],
  citations: [], disclaimer: "d" };
const USAGE = { llm_calls: [{ model: "gpt-x" }, { model: "gpt-x" }, { model: "emb-y" }],
  input_tokens: 1, cached_tokens: 0, output_tokens: 1, cost_usd: 0, cost_is_lower_bound: false,
  timings: { total_ms: 6400 } };
const sent = [];
const COVERAGE = {
  ok: { notices: { count: 120, from: "2025-12-08", to: "2026-11-30" },
        competition: { from: "2022-01-03", to: "2026-11-28" } },
  empty: { notices: null, competition: null },
}[scenario === "coverage_fail" ? "none" : scenario === "coverage_empty" ? "empty" : "ok"];

globalThis.fetch = async (url, opts) => {
  opts = opts || {};
  if (url === "/api/coverage") {
    if (!COVERAGE) throw new TypeError("network");
    return { ok: true, status: 200, json: async () => COVERAGE };
  }
  if (url === "/api/feedback") {
    sent.push(JSON.parse(opts.body));
    return { ok: scenario !== "fb429", status: scenario === "fb429" ? 429 : 200,
      json: async () => ({}) };
  }
  const frames = [
    frame("notice", { code: "daily_budget",
      message: "오늘 사용량 한도에 도달해 근거 카드만 보여 드립니다" }),
    frame("conditions", {}),
    frame("card", CARD),
    frame("answer_final", FINAL),
    frame("usage", USAGE),
    frame("done", { request_id: "rid-42", status: "ok", data_as_of: null }),
  ];
  let i = 0;
  const body = new ReadableStream({
    pull(ctrl) { if (i < frames.length) ctrl.enqueue(frames[i++]); else ctrl.close(); },
  });
  return { ok: true, status: 200, body, headers: { get: () => "text/event-stream" } };
};

const tick = () => new Promise((r) => setTimeout(r, 0));
const $ = (id) => document.getElementById(id);
// index.html의 처음 상태 (가짜 DOM은 HTML을 읽지 않는다)
$("coverage-notices").textContent = "확인 중";
$("coverage-competition").textContent = "2022년~";
for (const id of ["feedback", "feedback-reason-wrap", "limit-notice"]) $(id).hidden = true;
(async () => {
  eval(fs.readFileSync(appPath, "utf8"));
  await tick(); await tick();
  const coverage = { notices: els["coverage-notices"].textContent,
    competition: els["coverage-competition"].textContent };
  const before = { feedbackHidden: els["feedback"].hidden };
  if (scenario.startsWith("coverage")) { console.log(JSON.stringify({ coverage })); return; }
  els["question"].value = "세종 신혼부부 육아휴직 질문";
  await els["ask-form"].listeners.submit({ preventDefault() {} });
  const afterAsk = { limitHidden: els["limit-notice"].hidden,
    limit: els["limit-notice"].textContent, feedbackHidden: els["feedback"].hidden,
    reasonHidden: els["feedback-reason-wrap"].hidden };
  await els["feedback-down"].listeners.click();
  const pressed = [els["feedback-up"].attrs["aria-pressed"],
    els["feedback-down"].attrs["aria-pressed"]];
  els["feedback-reason"].value = "wrong_citation";
  await els["feedback-reason"].listeners.change();
  console.log(JSON.stringify({ coverage, before, afterAsk, pressed, sent,
    reasonHidden: els["feedback-reason-wrap"].hidden,
    fbStatus: els["feedback-status"].textContent }));
})();
"""


def run(scenario: str, tmp_path: Path) -> dict[str, object]:
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    out = subprocess.run(
        [NODE or "node", str(harness), str(STATIC / "app.js"), scenario],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


needs_node = pytest.mark.skipif(NODE is None, reason="node가 없다")


@needs_node
def test_coverage_is_filled_from_api(tmp_path: Path) -> None:
    state = run("coverage_ok", tmp_path)
    assert state["coverage"] == {"notices": "2025.12~2026.11 공고 120건", "competition": "2022년~"}


@needs_node
@pytest.mark.parametrize(
    ("scenario", "notices"),
    [("coverage_empty", "정보 없음"), ("coverage_fail", "정보를 불러오지 못함")],
)
def test_coverage_fallback_text(scenario: str, notices: str, tmp_path: Path) -> None:
    state = run(scenario, tmp_path)
    assert state["coverage"] == {"notices": notices, "competition": "2022년~"}


@needs_node
def test_limit_notice_and_feedback_flow(tmp_path: Path) -> None:
    state = run("flow", tmp_path)
    assert state["before"] == {"feedbackHidden": True}
    after = state["afterAsk"]
    assert after["limitHidden"] is False
    assert after["limit"] == "오늘 사용량 한도에 도달해 근거 카드만 보여 드립니다"
    assert after["feedbackHidden"] is False and after["reasonHidden"] is True
    assert state["pressed"] == ["false", "true"]
    first, second = state["sent"]
    assert first == {
        "request_id": "rid-42",
        "rating": "down",
        "cards": {"competition": "empty"},
        "answer_source": "fallback",
        "models": ["gpt-x", "emb-y"],
        "latency_ms": 6400,
    }
    assert second == {**first, "reason": "wrong_citation"}
    assert "질문" not in json.dumps(state["sent"], ensure_ascii=False)  # 질문 글은 보내지 않는다
    assert state["reasonHidden"] is False
    assert state["fbStatus"] == "의견을 보냈습니다. 고맙습니다."


@needs_node
def test_feedback_rate_limited_message(tmp_path: Path) -> None:
    assert run("fb429", tmp_path)["fbStatus"] == "잠시 후 다시 보내 주세요."


def test_page_has_compact_accessible_notice_block() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for text in (
        "자격 판정이 아니라 공고 원문 근거 안내입니다",
        "정확한 내용은 원문 공고와",
        "청약홈(www.applyhome.co.kr)",
        "질문 내용은 저장하지 않습니다",
        'id="coverage-notices"',
        'id="coverage-competition">2022년~',
    ):
        assert text in html
    assert 'aria-labelledby="notice-title"' in html
    assert 'rel="noopener noreferrer"' in html
    # 의견 칸: 버튼마다 읽을 수 있는 이름과 눌림 상태, 사유는 정해진 코드만
    assert 'aria-label="도움이 됨"' in html and 'aria-label="도움이 안 됨"' in html
    assert html.count('aria-pressed="false"') == 2
    reasons = re.findall(r'<option value="([a-z_]*)"', html)
    assert reasons == [
        "",
        "wrong_citation",
        "missing_info",
        "outdated",
        "judged_eligibility",
        "other",
    ]
    assert '<label for="feedback-reason">' in html
    assert 'id="limit-notice"' in html and 'role="status"' in html
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js
