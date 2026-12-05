"""화면 스크립트(api/static/app.js) 동작: 검증 전 초안이 표시되고, 화면에 남지 않는가.

answer_delta는 검증 전 초안이다. 스트리밍 중에는 "검증 전 초안" 라벨과 흐린 스타일
(class "draft unverified")로 보이고, answer_final이 오면 검증본으로 바뀐다. 그 전에 중지·끊김·
오류·final 없이 끝난 스트림이면 초안을 지워야 한다(검증하지 않은 답변을 남기지 않는다).
Node로 가짜 DOM·fetch를 두고 실제 app.js를 돌린다. Node가 없으면 건너뛴다.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[2] / "src" / "housing_rag" / "api" / "static" / "app.js"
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
  appendChild(c) { this.children.push(c); return c; }
  setAttribute(k, v) { this.attrs[k] = v; }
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
const FINAL = { source: "llm", sentences: [], missing_info: [], citations: [], disclaimer: "d" };
const textOf = (n) => (n === undefined ? "" : n.text !== undefined ? n.text
  : (n.textContent || "") + (n.children || []).map(textOf).join(""));
const draftState = () => {
  const d = els["answer-draft"];
  return { hidden: d.hidden, className: d.className, label: textOf(d.children[0]),
    labelClass: d.children[0] ? d.children[0].className : null,
    text: d.children[1] ? d.children[1].textContent : "", ariaLabel: d.attrs["aria-label"] || "" };
};
const snaps = [];

globalThis.fetch = async (_url, opts) => {
  const signal = opts.signal;
  let step = 0;
  const plan = {
    ended: [
      frame("answer_delta", { text: "모두 합친 경쟁률은 " }),
      frame("answer_delta", { text: "7.25대 1" }),
    ],
    error: [frame("answer_delta", { text: "초안" }), frame("error", { detail: "오류" })],
    aborted: [frame("answer_delta", { text: "초안" }), "wait"],
    final: [frame("answer_delta", { text: "초안" }), frame("answer_final", FINAL)],
    midstream: [
      frame("answer_delta", { text: "모두 합친 " }),
      "snap",
      frame("answer_delta", { text: "경쟁률" }),
      "snap",
      frame("answer_final", FINAL),
    ],
  }[scenario];
  const body = new ReadableStream({
    async pull(ctrl) {
      let next = plan[step++];
      // "snap": 앞 프레임까지 처리된 뒤의 초안 상태를 적는다 (pull은 앞 청크를 다 읽은 뒤 불린다)
      while (next === "snap") {
        await new Promise((resolve) => setTimeout(resolve, 0));
        snaps.push(draftState());
        next = plan[step++];
      }
      if (next === undefined) { ctrl.close(); return; }
      if (next === "wait") {
        await new Promise((resolve) => signal.addEventListener("abort", resolve));
        ctrl.error(new DOMException("aborted", "AbortError"));
        return;
      }
      ctrl.enqueue(next);
    },
  });
  return { ok: true, status: 200, body, headers: { get: () => "text/event-stream" } };
};

eval(fs.readFileSync(appPath, "utf8"));
els["question"].value = "질문";
const done = els["ask-form"].listeners.submit({ preventDefault() {} });
if (scenario === "aborted") setTimeout(() => els["stop"].listeners.click(), 50);
Promise.resolve(done).then(() => {
  const d = els["answer-draft"], n = els["answer-note"];
  console.log(JSON.stringify({ draftHidden: d.hidden, draftText: d.textContent,
    draftClass: d.className, draftChildren: d.children.length, snaps,
    noteHidden: n.hidden, note: n.textContent, status: els["status"].textContent }));
});
"""


def run(scenario: str, tmp_path: Path) -> dict[str, object]:
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    out = subprocess.run(
        [NODE or "node", str(harness), str(APP_JS), scenario],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=True,
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


pytestmark = pytest.mark.skipif(NODE is None, reason="node가 없다")


@pytest.mark.parametrize("scenario", ["ended", "error", "aborted"])
def test_unverified_draft_is_removed_without_answer_final(scenario: str, tmp_path: Path) -> None:
    state = run(scenario, tmp_path)
    assert state["draftHidden"] is True and state["draftText"] == ""
    assert state["noteHidden"] is False and "초안" in str(state["note"])
    if scenario == "aborted":
        assert state["status"] == "중지했습니다."


def test_answer_final_replaces_draft(tmp_path: Path) -> None:
    state = run("final", tmp_path)
    assert state["draftHidden"] is True and state["draftText"] == ""
    assert state["draftChildren"] == 0 and state["draftClass"] == "draft"  # 표시도 지운다
    assert state["noteHidden"] is True  # 검증 통과 답변: 초안 안내 문구 없음


def test_streaming_draft_is_marked_unverified_until_final(tmp_path: Path) -> None:
    state = run("midstream", tmp_path)
    first, second = state["snaps"]
    for snap in (first, second):
        assert snap["hidden"] is False
        assert "unverified" in snap["className"].split()  # 흐린 스타일 (app.css .draft)
        assert snap["label"] == "검증 전 초안" and snap["labelClass"] == "draft-label"
        assert "검증 전 초안" in snap["ariaLabel"]
    assert first["text"] == "모두 합친 "
    assert second["text"] == "모두 합친 경쟁률"  # 토막은 라벨이 아니라 글 칸에만 붙는다
    # answer_final 뒤: 초안 칸·라벨이 사라지고 검증본만 남는다
    assert state["draftHidden"] is True and state["draftChildren"] == 0
    assert "unverified" not in state["draftClass"].split()


def test_css_styles_unverified_draft() -> None:
    css = (APP_JS.parent / "app.css").read_text(encoding="utf-8")
    assert ".draft-label" in css and ".draft {" in css and "opacity" in css
