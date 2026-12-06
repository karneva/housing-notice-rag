"""화면(GET /의 static/app.js)이 카드 계약을 실제로 그리는가 (node로 app.js 실행).

- 경쟁률: basis("기준: 일반공급 1순위")를 대표 표의 제목으로, 다른 비교 범위(groups[1:])를
  범위마다 따로 그린다. 참고의 "유형별 값은 아래와 같습니다"가 가리키는 내용이 실제로 아래에
  있어야 하고, 일반공급과 특별공급을 더한 합계(120/310)는 어디에도 없어야 한다.
- 대표 범위에 비교 공고가 없어도(제외만) 특별공급 범위 수치는 보인다.
- 통근: TAGO ID 대신 summary(노선 번호·정류장 이름)를 보인다.
- 공고 카드: 넓은 질문의 지역 공고 목록(listed_notices)을 카드 안에 목록으로 그린다.

브라우저 대신 최소한의 가짜 DOM에서 app.js를 돌리고, /api/ask(JSON) 응답으로 실제 카드
(AskGraph 출력의 model_dump)를 넘긴다. node가 없으면 건너뛴다.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any

import pytest

import housing_rag.api as api_pkg
from housing_rag.agent.cards import (
    CommuteCard,
    CompetitionCard,
    ListedNotice,
    NoticeChecklistCard,
)
from housing_rag.agent.conditions import RuleBasedExtractor
from housing_rag.agent.fakes import FakeCommuteTool, FakeCompetitionTool, FakeEvidenceTool
from housing_rag.agent.graph import AgentSettings, AskGraph
from housing_rag.analytics.competition import CompetitionScope, combine_groups
from housing_rag.analytics.tools import CompetitionService, InMemoryCompetitionData
from housing_rag.domain import (
    CardStatus,
    CommuteOption,
    CommuteResult,
    CompetitionRecord,
    CompetitionResult,
    Exclusion,
    NoticeCounts,
)

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node가 없어 app.js를 실행할 수 없음")

APP_JS = Path(api_pkg.__file__).parent / "static" / "app.js"
AS_OF = date(2026, 1, 1)
GENERAL = "일반공급 1순위"
NEWLYWED = "신혼부부 특별공급"
FIRST_HOME = "생애최초 특별공급"

# 가짜 DOM: app.js가 쓰는 것만 (getElementById·createElement·append·textContent·이벤트).
HARNESS = r"""
const fs = require("fs");
const [appPath, bodyPath] = process.argv.slice(2);
class Node {
  constructor(tag) {
    this.tag = tag; this.children = []; this.attrs = {}; this.hidden = false;
    this.className = ""; this.disabled = false; this.value = ""; this.listeners = {};
    this._text = null;
  }
  append(...cs) { for (const c of cs) this.children.push(c); }
  replaceChildren(...cs) { this.children = []; this._text = null; this.append(...cs); }
  setAttribute(k, v) { this.attrs[k] = v; }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(t, f) { this.listeners[t] = f; }
  focus() {}
  get childElementCount() { return this.children.filter((c) => c instanceof Node).length; }
  set textContent(v) { this.children = []; this._text = String(v); }
  get textContent() {
    if (this._text !== null) return this._text;
    return this.children.map((c) => c.textContent).join("");
  }
}
class Text { constructor(t) { this.textContent = t; } }
const nodes = {};
global.Node = Node;
global.window = {};
global.document = {
  getElementById: (id) => (nodes[id] = nodes[id] || new Node("div")),
  createElement: (tag) => new Node(tag),
  createTextNode: (t) => new Text(t),
};
// 한 줄 = 하나의 블록 요소 텍스트 (표의 행·목록 항목·문단).
const BLOCK = new Set(["p", "li", "tr", "h2", "h3", "h4", "caption", "blockquote"]);
function lines(n, out) {
  if (!(n instanceof Node)) return out;
  if (BLOCK.has(n.tag)) {
    out.push(n.tag + ": " + n.children.map((c) => c.textContent).join(" "));
    return out;
  }
  for (const c of n.children) lines(c, out);
  return out;
}
const body = JSON.parse(fs.readFileSync(bodyPath, "utf-8"));
global.fetch = async () => ({ ok: true, status: 200, json: async () => body });
new Function(fs.readFileSync(appPath, "utf-8"))();
nodes["question"].value = "질문";
nodes["ask-form"].listeners.submit({ preventDefault() {} }).then(() => {
  const out = {};
  for (const kind of ["notice_checklist", "competition", "commute"]) {
    out[kind] = lines(nodes["card-" + kind], []);
  }
  process.stdout.write(JSON.stringify(out));
});
"""


def _render(tmp_path: Path, cards: list[Any]) -> dict[str, list[str]]:
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS, encoding="utf-8")
    body = tmp_path / "body.json"
    payload = {"cards": [c.model_dump(mode="json") for c in cards]}
    body.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    assert NODE is not None
    out = subprocess.run(
        [NODE, str(harness), str(APP_JS), str(body)],
        capture_output=True,
        timeout=30,
        check=True,
    )
    return json.loads(out.stdout.decode("utf-8"))


def _rec(notice_id: str, supply_type: str, supply: int, applicants: int) -> CompetitionRecord:
    return CompetitionRecord(
        notice_id, "세종", date(2024, 3, 4), supply_type, "084.0000A", supply, applicants
    )


def _graph(competition: object, commute: object | None = None) -> AskGraph:
    return AskGraph(
        extractor=RuleBasedExtractor(),
        evidence=FakeEvidenceTool(),
        competition=competition,  # type: ignore[arg-type]
        commute=commute or FakeCommuteTool(CommuteResult("정부세종청사", ())),  # type: ignore[arg-type]
        settings=AgentSettings(),
    )


async def _cards(competition: object, commute: object | None = None) -> list[Any]:
    graph = _graph(competition, commute)
    try:
        comp = await graph.run("세종 경쟁률 알려줘", overrides={"region": "세종"})
        route = await graph.run("세종 통근 단지", overrides={"commute_destination": "정부세종청사"})
    finally:
        graph.close()
    return [
        next(c for c in comp.cards if isinstance(c, CompetitionCard)),
        next(c for c in route.cards if isinstance(c, CommuteCard)),
    ]


def _service() -> CompetitionService:
    data = InMemoryCompetitionData(
        [
            _rec("N1", GENERAL, 50, 100),
            _rec("N1", NEWLYWED, 10, 30),
            _rec("N1", FIRST_HOME, 10, 50),
            _rec("N2", GENERAL, 30, 90),
            _rec("N2", NEWLYWED, 20, 40),
        ]
    )
    return CompetitionService(data, data, today=lambda: AS_OF, min_samples=1)


NAMED = CommuteOption(
    "C-101",
    "SJB293000204",
    "전구간",
    "SJB293011111",
    "SJB293022222",
    3,
    9,
    "route",
    route_no="661",
    board_stop_name="한솔동",
    alight_stop_name="정부세종청사남측",
)


async def test_page_draws_basis_and_every_group_without_cross_family_total(
    tmp_path: Path,
) -> None:
    cards = await _cards(_service())
    lines = _render(tmp_path, cards)["competition"]
    text = "\n".join(lines)

    assert f"caption: 기준: {GENERAL}" in lines  # 대표 표 제목 = basis
    assert "tr: 합계 80 190 2.38 : 1" in lines
    for label, total in [
        ("특별공급 합계", "tr: 합계 40 120 3.00 : 1"),
        (NEWLYWED, "tr: 합계 30 70 2.33 : 1"),
        (FIRST_HOME, "tr: 합계 10 50 5.00 : 1"),
    ]:
        assert f"h4: {label} (특별공급)" in lines
        assert total in lines
    # 일반+특별 한 분모(120세대·310건, 2.58)는 화면 어디에도 없다
    assert "310" not in text and "2.58" not in text
    # 참고가 '아래'라고 가리키는 범위별 수치가 참고 뒤에 실제로 있다
    notes_at = lines.index("h3: 참고")
    groups_at = next(i for i, x in enumerate(lines) if x.startswith("h3: 유형별 경쟁률"))
    assert notes_at < groups_at < lines.index("h4: 특별공급 합계 (특별공급)")


async def test_page_shows_special_groups_when_primary_has_no_comparable_notice(
    tmp_path: Path,
) -> None:
    def result(ids: tuple[str, ...], counts: dict[str, NoticeCounts], **kw: Any) -> Any:
        supply = sum(c.supply for c in counts.values())
        applicants = sum(c.applicants for c in counts.values())
        return CompetitionResult(
            regions=("세종",),
            expansion_reason=None,
            included_notice_ids=ids,
            total_supply=supply,
            total_applicants=applicants,
            aggregate_ratio=applicants / supply if supply else None,
            per_notice_ratios={n: c.applicants / c.supply for n, c in counts.items()},
            exclusions=kw.get("exclusions", ()),
            sample_size=len(ids),
            per_notice_counts=counts,
            as_of=AS_OF,
        )

    grouped = combine_groups(
        [
            (
                CompetitionScope(GENERAL, "일반공급", (GENERAL,)),
                result((), {}, exclusions=(Exclusion("N9", "집계 단위가 달라 제외"),)),
            ),
            (
                CompetitionScope(NEWLYWED, "특별공급", (NEWLYWED,)),
                result(("N1",), {"N1": NoticeCounts(10, 30)}),
            ),
        ]
    )
    cards = await _cards(FakeCompetitionTool(grouped))
    lines = _render(tmp_path, cards)["competition"]

    assert f"p: 기준: {GENERAL} · 비교 가능한 공고 없음" in lines
    assert not any(x.startswith("tr: 합계 0") for x in lines)  # 0세대 대표 합계 행 없음
    assert f"h4: {NEWLYWED} (특별공급)" in lines
    assert "tr: 합계 10 30 3.00 : 1" in lines
    assert "li: 공고 N9: 집계 단위가 달라 제외" in lines


async def test_page_shows_route_number_and_stop_names_not_tago_ids(tmp_path: Path) -> None:
    commute = FakeCommuteTool(CommuteResult("정부세종청사", (NAMED,)))
    cards = await _cards(_service(), commute)
    lines = _render(tmp_path, cards)["commute"]
    text = "\n".join(lines)
    assert "661번(전구간) 한솔동 승차 → 정부세종청사남측 하차, 6정류장" in text
    assert "SJB" not in text


async def test_page_shows_complex_name_instead_of_id(tmp_path: Path) -> None:
    named = replace(NAMED, complex_name="한솔마을 1단지")
    cards = await _cards(_service(), FakeCommuteTool(CommuteResult("정부세종청사", (named,))))
    lines = _render(tmp_path, cards)["commute"]
    text = "\n".join(lines)
    assert "한솔마을 1단지" in text and "공고 C-101" in text
    assert "단지 C-101" not in text
    # 이름이 없으면 ID로 대신한다
    plain = _render(
        tmp_path, await _cards(_service(), FakeCommuteTool(CommuteResult("정부세종청사", (NAMED,))))
    )["commute"]
    assert "단지 C-101" in "\n".join(plain)


async def test_page_falls_back_to_ids_for_candidates_without_summary(tmp_path: Path) -> None:
    cards = await _cards(_service(), FakeCommuteTool(CommuteResult("정부세종청사", (NAMED,))))
    commute = cards[1]
    old = commute.model_copy(
        update={"candidates": [c.model_copy(update={"summary": None}) for c in commute.candidates]}
    )
    text = "\n".join(_render(tmp_path, [cards[0], old])["commute"])
    assert "노선 SJB293000204 전구간 · 승차 SJB293011111(3) → 하차 SJB293022222(9)" in text


async def test_page_draws_region_comparison_side_by_side(tmp_path: Path) -> None:
    # '세종이랑 대전 신혼부부 경쟁률 비교': 지역마다 따로 계산한 값을 한 표에 나란히 그린다
    def rec(nid: str, region: str, supply: int, applicants: int) -> CompetitionRecord:
        return CompetitionRecord(
            nid, region, date(2025, 6, 1), NEWLYWED, "084A", supply, applicants
        )

    data = InMemoryCompetitionData(
        [
            rec("S1", "세종", 10, 30),
            rec("S2", "세종", 10, 10),
            rec("S3", "세종", 10, 20),
            rec("D1", "대전", 10, 50),
        ]
    )
    service = CompetitionService(data, data, today=lambda: AS_OF)
    graph = _graph(service)
    try:
        out = await graph.run(
            "세종이랑 대전 신혼부부 특별공급 경쟁률 비교해줘",
            overrides={"compare_regions": ["세종", "대전"], "supply_types": [NEWLYWED]},
        )
    finally:
        graph.close()
    card = next(c for c in out.cards if isinstance(c, CompetitionCard))
    assert card.compare_regions == ["세종", "대전"]
    lines = _render(tmp_path, [card])["competition"]

    assert "p: 비교 지역: 세종, 대전" in lines
    assert "caption: 지역별 경쟁률 (지역마다 따로 계산)" in lines
    assert f"tr: {NEWLYWED} 세종 3건 2.00 : 1 2025.06 (공고 3건)" in lines
    assert f"tr: {NEWLYWED} 대전 1건 (표본 적음) 5.00 : 1 2025.06 (공고 1건)" in lines
    assert f"caption: 기준: 세종 · {NEWLYWED}" in lines
    assert f"h4: 대전 · {NEWLYWED} (특별공급)" in lines
    # 두 지역을 한 분모로 더한 값(4건 110/40 = 2.75)은 어디에도 없다
    assert "2.75" not in "\n".join(lines)


def test_page_draws_the_region_notice_list_inside_the_checklist(tmp_path: Path) -> None:
    # '세종 청약 일정 알려줘': 공고 카드 안에 목록 안내 문장과 공고마다 한 줄
    card = NoticeChecklistCard(
        status=CardStatus.OK,
        listed_notices=[
            ListedNotice(
                notice_id="2026000570",
                name="세종스마트시티 엘 수자인(L6블록)",
                notice_date=date(2026, 11, 27),
                region="세종",
            ),
            ListedNotice(notice_id="2026000323", name="세종 우미 린 센터파크", region="세종"),
        ],
        listed_total=2,
        listed_summary=["세종에서 이 서비스 데이터에 있는 분양 공고는 2건입니다."],
    )
    lines = _render(tmp_path, [card])["notice_checklist"]
    assert "h3: 공고 목록" in lines
    assert "p: 세종에서 이 서비스 데이터에 있는 분양 공고는 2건입니다." in lines
    items = [" ".join(x.split()) for x in lines if x.startswith("li: ")]
    assert items == [
        "li: 세종스마트시티 엘 수자인(L6블록) · 공고 2026000570 · 모집공고일 2026.11.27",
        "li: 세종 우미 린 센터파크 · 공고 2026000323",
    ]


def test_page_draws_a_checklist_without_listing_keys(tmp_path: Path) -> None:
    # 예전 응답(목록 키 없음)도 그대로 그린다
    lines = _render(tmp_path, [NoticeChecklistCard(status=CardStatus.OK)])["notice_checklist"]
    assert "h3: 공고 목록" not in lines
