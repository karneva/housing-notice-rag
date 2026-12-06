// 청약 공고 확인 도우미 화면 (빌드 단계·외부 라이브러리 없음).
// POST /api/ask/stream(Server-Sent Events)을 fetch 스트림으로 읽는다. 스트리밍을 쓸 수 없으면
// POST /api/ask(JSON)로 한 번에 받는다. 서버 데이터는 모두 textContent로만 넣는다(HTML 해석 없음).
// 페이지를 열면 GET /api/coverage로 데이터 범위를 안내한다. 답변이 끝나면 👍/👎 의견을
// POST /api/feedback으로 보낸다: request_id·평가·정해진 사유 코드·카드 상태·답변 출처·모델 이름·
// 지연만 보낸다(질문 글은 보내지 않는다).
"use strict";

(function () {
  const $ = (id) => document.getElementById(id);
  const form = $("ask-form");
  const question = $("question");
  const submitBtn = $("submit");
  const stopBtn = $("stop");
  const statusEl = $("status");
  const errorEl = $("error");
  const draftEl = $("answer-draft");
  const bodyEl = $("answer-body");
  const badgeEl = $("answer-badge");
  const noteEl = $("answer-note");
  const asOfEl = $("data-as-of");
  const usageEl = $("usage");
  const condSection = $("conditions-section");
  const condList = $("conditions");
  const limitEl = $("limit-notice");
  const fbBox = $("feedback");
  const fbUp = $("feedback-up");
  const fbDown = $("feedback-down");
  const fbReasonWrap = $("feedback-reason-wrap");
  const fbReason = $("feedback-reason");
  const fbStatus = $("feedback-status");

  const CARD_KINDS = ["notice_checklist", "competition", "commute"];
  const STATUS_LABELS = {
    ok: "결과 있음",
    empty: "결과 없음",
    needs_info: "추가 정보 필요",
    temporary_failure: "일시적 조회 실패",
  };
  const REASON_LABELS = {
    no_sources: "확인된 근거가 없음",
    timeout: "답변 생성 시간 초과",
    overloaded: "요청이 몰림",
    refusal: "생성 거절",
    validation_failed: "근거 검증 실패",
    parse_error: "형식 오류",
    no_output: "출력 없음",
    guard_unavailable: "판정 검사 설정 오류",
    daily_budget: "오늘 사용량 한도 도달",
    budget_unavailable: "사용량 확인 실패",
    out_of_scope: "청약 공고가 다루지 않는 주제",
  };
  const DOC_KIND = { original: "원공고", correction: "정정공고" };

  let controller = null;
  let cardCount = 0;
  let answerFinal = false; // answer_final(검증본·대체 답변)을 받았는가
  let draftText = null; // 검증 전 초안 글자를 담는 요소 (라벨과 따로 둔다)
  const DRAFT_LABEL = "검증 전 초안";
  let citeSeq = 0;
  // 의견에 실을 값 (이번 답변의 응답에서 옮긴다). 질문 글은 담지 않는다.
  let meta = null;
  let fbRating = null;

  function newMeta() {
    return { request_id: null, cards: {}, answer_source: "none", models: [], latency_ms: null };
  }

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else node.setAttribute(k, v === true ? "" : String(v));
    }
    for (const c of children.flat()) {
      if (c === null || c === undefined || c === "") continue;
      node.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return node;
  }

  function setStatus(text) { statusEl.textContent = text; }
  function showError(text) { errorEl.textContent = text; errorEl.hidden = !text; }

  function reset() {
    showError("");
    setStatus("");
    cardCount = 0;
    answerFinal = false;
    condList.replaceChildren();
    condSection.hidden = true;
    clearDraft();
    bodyEl.replaceChildren();
    badgeEl.hidden = true;
    noteEl.hidden = true;
    asOfEl.hidden = true;
    usageEl.hidden = true;
    limitEl.hidden = true;
    limitEl.textContent = "";
    meta = newMeta();
    resetFeedback();
    fbBox.hidden = true;
    for (const kind of CARD_KINDS) {
      const node = $("card-" + kind);
      node.replaceChildren();
      node.hidden = true;
    }
  }

  // --- 조건 --------------------------------------------------------------
  function renderConditions(c) {
    const tags = [];
    if (c.compare_regions && c.compare_regions.length > 1) tags.push("비교 지역: " + c.compare_regions.join(", "));
    else if (c.region) tags.push("지역: " + c.region);
    for (const t of c.supply_types || []) tags.push("공급 유형: " + t);
    for (const h of c.household_situations || []) tags.push("가구 상황: " + h);
    if (c.period_from || c.period_to) tags.push("기간: " + (c.period_from || "") + " ~ " + (c.period_to || ""));
    if (c.wants_competition) tags.push(c.wants_similar_regions ? "경쟁률(유사 지역 포함)" : "경쟁률");
    if (c.wants_commute) tags.push("통근" + (c.commute_destination ? ": " + c.commute_destination : ""));
    if (c.wants_childcare) tags.push("돌봄 시설");
    condList.replaceChildren(...tags.map((t) => el("li", {}, t)));
    condSection.hidden = tags.length === 0;
  }

  // --- 카드 --------------------------------------------------------------
  function cardHeader(card) {
    return [
      el("h2", { id: "card-" + card.kind + "-title" }, card.title),
      el("p", { class: "state " + card.status }, STATUS_LABELS[card.status] || card.status),
      card.message ? el("p", {}, card.message) : null,
    ];
  }

  function evidenceItem(e) {
    const where = [
      "공고 " + e.notice_id,
      "v" + e.notice_version,
      e.page_label,
      "항목 " + e.item_no,
    ].join(" · ");
    return el("li", {},
      el("div", { class: "meta" }, where),
      el("div", { class: "meta" }, e.applied_version_label + (e.section_label ? " · " + e.section_label : "")
        + (e.correction_change ? " · " + e.correction_change : "")),
      el("blockquote", {}, e.quote));
  }

  function renderChecklist(card) {
    const parts = cardHeader(card);
    // 넓은 질문('세종 청약 일정 알려줘')의 지역 공고 목록. 예전 응답에는 이 키가 없다.
    const listed = card.listed_notices || [];
    if (listed.length) {
      parts.push(el("h3", {}, "공고 목록"));
      for (const s of card.listed_summary || []) parts.push(el("p", { class: "meta" }, s));
      parts.push(el("ul", {}, listed.map((n) => el("li", {}, el("strong", {}, n.name),
        " · 공고 " + n.notice_id + (n.notice_date ? " · 모집공고일 " + n.notice_date.replaceAll("-", ".") : "")))));
    }
    if (card.evidence.length) parts.push(el("h3", {}, "공고 근거"), el("ul", {}, card.evidence.map(evidenceItem)));
    if (card.income_proof_evidence.length) {
      parts.push(el("h3", {}, "소득·증빙"), el("ul", {}, card.income_proof_evidence.map(evidenceItem)));
    }
    if (card.correction_history.length) {
      parts.push(el("h3", {}, card.correction_history_title || "정정 이력"),
        el("ul", {}, card.correction_history.map((h) => el("li", {}, h.label))));
    }
    if (card.to_confirm.length) {
      parts.push(el("h3", {}, "추가로 확인할 것"), el("ul", {}, card.to_confirm.map((t) => el("li", {}, t))));
    }
    if (card.disclaimer) parts.push(el("p", { class: "small" }, card.disclaimer));
    return parts;
  }

  function ratio(v) { return v === null || v === undefined ? "-" : Number(v).toFixed(2) + " : 1"; }

  // 비교 범위 하나(한 분모)의 공고별 표. 합계 행은 이 범위 값만 쓴다(범위끼리 더하지 않는다).
  function competitionTable(caption, notices, total) {
    const rows = notices.map((n) =>
      el("tr", {}, el("td", {}, n.notice_id), el("td", {}, n.supply_count), el("td", {}, n.applicant_count), el("td", {}, ratio(n.ratio))));
    rows.push(el("tr", {}, el("th", { scope: "row" }, "합계"), el("td", {}, total.total_supply),
      el("td", {}, total.total_applicants), el("td", {}, ratio(total.aggregate_ratio))));
    return el("div", { class: "table-wrap" }, el("table", {},
      el("caption", {}, caption),
      el("thead", {}, el("tr", {}, el("th", { scope: "col" }, "공고"), el("th", { scope: "col" }, "모집"),
        el("th", { scope: "col" }, "접수"), el("th", { scope: "col" }, "경쟁률"))),
      el("tbody", {}, rows)));
  }

  function sampleNote(size) {
    return el("p", { class: "small" }, "종합 경쟁률 = 총접수 ÷ 총공급 (공고별 경쟁률의 평균이 아님). 표본 " + size + "건");
  }

  function exclusionList(exclusions) {
    return el("ul", {}, exclusions.map((x) => el("li", {}, "공고 " + x.notice_id + ": " + x.reason)));
  }

  // 범위 이름. 지역 비교 카드는 같은 범위가 지역마다 있어 지역을 앞에 붙인다 ("세종 · 신혼부부 특별공급").
  function groupName(g) { return g.compare_region ? g.compare_region + " · " + g.label : g.label; }

  // 대표 범위가 아닌 비교 범위 하나 (예: 특별공급 합계, 신혼부부 특별공급).
  function competitionGroup(g, topRegions) {
    const name = groupName(g);
    const parts = [el("h4", {}, name + " (" + g.family + ")")];
    const regions = (g.regions || []).join(", ");
    if (regions && regions !== topRegions && !g.compare_region) parts.push(el("p", { class: "meta" }, "지역: " + regions));
    if (g.expansion_reason) parts.push(el("p", { class: "meta" }, "지역 확장 이유: " + g.expansion_reason));
    if (g.period_label) parts.push(el("p", { class: "meta" }, g.period_label));
    if (g.compared_notices.length) {
      parts.push(competitionTable(name + " 공고별 모집·접수·경쟁률", g.compared_notices, g), sampleNote(g.sample_size));
    } else {
      parts.push(el("p", { class: "small" }, "비교 가능한 공고 없음"));
    }
    if (g.exclusions.length) parts.push(el("p", { class: "meta" }, "비교에서 제외"), exclusionList(g.exclusions));
    if (g.notes.length) parts.push(el("ul", {}, g.notes.map((n) => el("li", {}, n))));
    return el("section", { class: "competition-group" }, parts);
  }

  // 지역 비교 카드의 한눈 표: 범위마다 지역별 경쟁률을 나란히 (범위끼리·지역끼리 더하지 않는다).
  function regionCompareTable(groups) {
    const rows = groups.map((g) => el("tr", {},
      el("td", {}, g.label), el("th", { scope: "row" }, g.compare_region || "-"),
      el("td", {}, g.sample_size ? g.sample_size + "건" + (g.small_sample ? " (표본 적음)" : "") : "비교 가능한 공고 없음"),
      el("td", {}, ratio(g.aggregate_ratio)),
      el("td", {}, g.period_label ? g.period_label.replace("비교 기간: ", "") : "-")));
    return el("div", { class: "table-wrap" }, el("table", {},
      el("caption", {}, "지역별 경쟁률 (지역마다 따로 계산)"),
      el("thead", {}, el("tr", {}, el("th", { scope: "col" }, "범위"), el("th", { scope: "col" }, "지역"),
        el("th", { scope: "col" }, "비교 공고"), el("th", { scope: "col" }, "경쟁률"), el("th", { scope: "col" }, "비교 기간"))),
      el("tbody", {}, rows)));
  }

  function renderCompetition(card) {
    const parts = cardHeader(card);
    const groups = card.groups || [];
    const regions = card.regions.join(", ");
    const compared = (card.compare_regions || []).length > 1;
    if (compared) parts.push(el("p", { class: "meta" }, "비교 지역: " + card.compare_regions.join(", ")));
    else if (regions) parts.push(el("p", { class: "meta" }, "지역: " + regions));
    if (compared && groups.length) parts.push(regionCompareTable(groups));
    if (card.expansion_reason) parts.push(el("p", { class: "meta" }, "지역 확장 이유: " + card.expansion_reason));
    // 조회 기간(기본 최근 3년 또는 질문의 기간)과 실제 비교한 공고의 기간
    if (card.window_label) parts.push(el("p", { class: "meta" }, card.window_label));
    if (card.period_label) parts.push(el("p", { class: "meta" }, card.period_label));
    // 최상위 수치는 대표 범위(groups[0]) 값이다. basis("기준: 일반공급 1순위")로 밝힌다.
    if (card.compared_notices.length) {
      parts.push(competitionTable(card.basis || "비교 공고별 모집·접수·경쟁률", card.compared_notices, card),
        sampleNote(card.sample_size));
    } else if (card.basis) {
      parts.push(el("p", { class: "meta" }, card.basis + " · 비교 가능한 공고 없음"));
    }
    if (card.exclusions.length) parts.push(el("h3", {}, "비교에서 제외"), exclusionList(card.exclusions));
    if (card.notes.length) parts.push(el("h3", {}, "참고"), el("ul", {}, card.notes.map((n) => el("li", {}, n))));
    // 다른 비교 범위는 범위마다 따로 그린다. 일반공급과 특별공급을 더한 합계는 만들지 않는다.
    if (groups.length > 1) {
      parts.push(el("h3", {}, compared ? "지역·유형별 경쟁률 (지역·범위마다 따로 계산)" : "유형별 경쟁률 (범위마다 따로 계산)"),
        ...groups.slice(1).map((g) => competitionGroup(g, regions)));
    }
    if (card.as_of) parts.push(el("p", { class: "meta" }, "비교 기준일: " + card.as_of));
    return parts;
  }

  function commuteText(c) {
    // 노선 번호·정류장 이름으로 만든 요약(summary)을 쓴다. 없을 때(이전 응답)만 ID로 대신한다.
    if (c.summary) return c.summary;
    return c.distance_kind === "straight_line"
      ? "직선거리 " + (c.distance_m === null ? "-" : Math.round(c.distance_m) + "m") + " (직행 여부 미확인)"
      : "노선 " + c.route_id + " " + (c.direction_label || c.direction || "") + " · 승차 " + c.board_stop_id + "(" + c.board_seq + ") → 하차 " + c.alight_stop_id + "(" + c.alight_seq + ")";
  }

  function renderCommute(card) {
    const parts = cardHeader(card);
    if (card.destination) parts.push(el("p", { class: "meta" }, "통근지: " + card.destination));
    if (card.candidates.length) {
      parts.push(el("ul", {}, card.candidates.map((c) => {
        const care = card.childcare_facilities && card.childcare_facilities[c.complex_id];
        // 단지 이름(공고의 주택명)을 보이고 공고번호는 덧붙인다. 이름이 없을 때(이전 응답·데모 그래프)만 ID로.
        const name = c.complex_name
          ? [el("strong", {}, c.complex_name), el("span", { class: "meta" }, " (공고 " + c.complex_id + ")")]
          : [el("strong", {}, "단지 " + c.complex_id)];
        return el("li", {}, ...name, " · " + commuteText(c),
          care && care.length ? el("div", { class: "meta" }, "돌봄 시설: " + care.join(", ")) : null);
      })));
    }
    if (card.dropped_invalid) parts.push(el("p", { class: "small" }, "방향·순서 검증에서 뺀 후보 " + card.dropped_invalid + "건"));
    return parts;
  }

  function renderCard(card) {
    const node = $("card-" + card.kind);
    if (!node) return;
    const parts = card.kind === "notice_checklist" ? renderChecklist(card)
      : card.kind === "competition" ? renderCompetition(card) : renderCommute(card);
    node.replaceChildren(...parts.filter(Boolean));
    node.hidden = false;
    if (meta) meta.cards[card.kind] = card.status;
  }

  // --- 답변 --------------------------------------------------------------
  function citationPanel(c, panelId) {
    const rows = [];
    const add = (k, v) => { if (v !== null && v !== undefined && v !== "") rows.push(el("dt", {}, k), el("dd", {}, v)); };
    if (c.kind === "notice") {
      add("공고번호", c.notice_id);
      add("버전", "v" + c.notice_version);
      add("쪽", c.page_label);
      add("항목", c.item_no);
      add("문서", DOC_KIND[c.document_kind] || null);
      add("적용 버전", c.applied_version_label);
      add("구역", c.section_label);
      add("정정", c.correction_change);
    }
    return el("div", { class: "cite-panel", id: panelId, hidden: true },
      el("strong", {}, "[" + c.id + "] " + c.title),
      el("blockquote", {}, c.kind === "notice" ? (c.quote || c.text) : c.text),
      rows.length ? el("dl", {}, rows) : null);
  }

  function sentenceNode(s, byId) {
    const p = el("p", {}, s.text);
    const panels = [];
    for (const id of s.citations) {
      const c = byId.get(id);
      if (!c) continue;
      const panelId = "cite-" + (++citeSeq);
      const btn = el("button", {
        type: "button", class: "cite", "aria-expanded": "false", "aria-controls": panelId,
        "aria-label": "근거 " + id + " 펼치기: " + c.title,
      }, "[" + id + "]");
      const panel = citationPanel(c, panelId);
      btn.addEventListener("click", () => {
        const open = btn.getAttribute("aria-expanded") === "true";
        btn.setAttribute("aria-expanded", String(!open));
        panel.hidden = open;
      });
      p.append(" ", btn);
      panels.push(panel);
    }
    return [p, ...panels];
  }

  function renderAnswer(a) {
    const byId = new Map((a.citations || []).map((c) => [c.id, c]));
    const nodes = [];
    let section = null;
    for (const s of a.sentences || []) {
      if (s.section !== section) { section = s.section; nodes.push(el("h3", {}, section)); }
      nodes.push(...sentenceNode(s, byId));
    }
    if ((a.missing_info || []).length) {
      nodes.push(el("h3", {}, "추가로 필요한 정보"), el("ul", {}, a.missing_info.map((m) => el("li", {}, m))));
    }
    if (a.disclaimer) nodes.push(el("p", { class: "small" }, a.disclaimer));
    bodyEl.replaceChildren(...nodes);
    clearDraft();
    if (meta) meta.answer_source = a.source === "llm" ? "llm" : "fallback";
    badgeEl.hidden = false;
    if (a.source === "llm") {
      badgeEl.className = "badge ok";
      badgeEl.textContent = "근거 검증 통과";
      noteEl.hidden = true;
    } else {
      badgeEl.className = "badge fallback";
      badgeEl.textContent = "카드 근거만 표시";
      const code = (a.reason || "").split(":")[0];
      noteEl.textContent = "생성 답변 대신 카드 근거로 정리했습니다 (사유: " + (REASON_LABELS[code] || a.reason || "알 수 없음") + ").";
      noteEl.hidden = false;
    }
    if (a.data_as_of) showAsOf(a.data_as_of);
  }

  // 검증 전 초안(answer_delta)은 "검증 전 초안" 라벨을 달고 흐리게 보인다(app.css .draft).
  // answer_final이 바꿔야만 답변이 남는다. 중지·끊김·오류·final 없이 끝난 스트림에서는 검증되지
  // 않은 글을 화면에 두지 않는다.
  function appendDraft(text) {
    if (!draftText) {
      draftText = el("span", { class: "draft-text" });
      draftEl.replaceChildren(el("span", { class: "draft-label" }, DRAFT_LABEL), draftText);
      draftEl.className = "draft unverified";
      draftEl.setAttribute("aria-label", DRAFT_LABEL + " (근거 검증 전, 바뀔 수 있음)");
      draftEl.hidden = false;
    }
    draftText.textContent += text;
  }

  function clearDraft() {
    draftText = null;
    draftEl.replaceChildren();
    draftEl.className = "draft";
    draftEl.hidden = true;
  }

  function discardDraft() {
    if (answerFinal || draftEl.hidden) return;
    clearDraft();
    noteEl.textContent = "검증을 마치지 못한 답변 초안은 표시하지 않습니다. 카드의 근거를 확인하세요.";
    noteEl.hidden = false;
  }

  function showAsOf(value) {
    asOfEl.textContent = "데이터 기준일: " + value;
    asOfEl.hidden = false;
  }

  function renderUsage(u) {
    const ms = (v) => (v === null || v === undefined ? "-" : (v / 1000).toFixed(1) + "초");
    const cost = u.cost_usd === null ? "알 수 없음" : "$" + Number(u.cost_usd).toFixed(4) + (u.cost_is_lower_bound ? " 이상" : "");
    const t = u.timings || {};
    usageEl.textContent = "첫 카드 " + ms(t.first_card_ms) + " · 첫 토큰 " + ms(t.first_token_ms) + " · 전체 " + ms(t.total_ms)
      + " · 토큰 입력 " + u.input_tokens + "(캐시 " + u.cached_tokens + ") / 출력 " + u.output_tokens + " · 추정 비용 " + cost;
    usageEl.hidden = false;
    if (meta) {
      const names = (u.llm_calls || []).map((c) => c.model).filter((m) => typeof m === "string" && m);
      meta.models = Array.from(new Set(names)).slice(0, 4);
      meta.latency_ms = t.total_ms === null || t.total_ms === undefined ? null : t.total_ms;
    }
  }

  // --- 사용량 한도 안내 ------------------------------------------------------
  function showLimitNotice(text) {
    if (!text) return;
    limitEl.textContent = text;
    limitEl.hidden = false;
  }

  // --- 데이터 범위 ------------------------------------------------------------
  function month(iso) { return iso ? iso.slice(0, 7).replace("-", ".") : ""; }

  function renderCoverage(c) {
    const n = c && c.notices;
    const noticesEl = $("coverage-notices");
    if (n && n.count) {
      const range = n.from && n.to ? month(n.from) + "~" + month(n.to) + " " : "";
      noticesEl.textContent = range + "공고 " + n.count + "건";
    } else {
      noticesEl.textContent = "정보 없음";
    }
    const comp = c && c.competition;
    if (comp && comp.from) $("coverage-competition").textContent = comp.from.slice(0, 4) + "년~";
  }

  async function loadCoverage() {
    try {
      const resp = await fetch("/api/coverage", { headers: { Accept: "application/json" } });
      const body = resp && resp.ok && typeof resp.json === "function" ? await resp.json() : null;
      if (body) { renderCoverage(body); return; }
    } catch (_err) { /* 안내만 기본 문구로 둔다 */ }
    $("coverage-notices").textContent = "정보를 불러오지 못함";
  }

  // --- 의견 (👍/👎) -----------------------------------------------------------
  function resetFeedback() {
    fbRating = null;
    fbUp.setAttribute("aria-pressed", "false");
    fbDown.setAttribute("aria-pressed", "false");
    fbUp.disabled = false;
    fbDown.disabled = false;
    fbReason.value = "";
    fbReasonWrap.hidden = true;
    fbStatus.textContent = "";
  }

  function showFeedback(requestId) {
    if (!meta || !requestId) return;
    meta.request_id = requestId;
    resetFeedback();
    fbBox.hidden = false;
  }

  function feedbackPayload() {
    const payload = {
      request_id: meta.request_id,
      rating: fbRating,
      cards: meta.cards,
      answer_source: meta.answer_source,
      models: meta.models,
    };
    if (fbReason.value) payload.reason = fbReason.value;
    if (meta.latency_ms !== null) payload.latency_ms = meta.latency_ms;
    return payload;
  }

  async function sendFeedback() {
    if (!meta || !meta.request_id || !fbRating) return;
    fbStatus.textContent = "보내는 중…";
    try {
      const resp = await fetch("/api/feedback", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(feedbackPayload()),
      });
      if (resp.ok) fbStatus.textContent = "의견을 보냈습니다. 고맙습니다.";
      else if (resp.status === 429) fbStatus.textContent = "잠시 후 다시 보내 주세요.";
      else fbStatus.textContent = "의견을 보내지 못했습니다.";
    } catch (_err) {
      fbStatus.textContent = "의견을 보내지 못했습니다.";
    }
  }

  function rate(value) {
    fbRating = value;
    fbUp.setAttribute("aria-pressed", String(value === "up"));
    fbDown.setAttribute("aria-pressed", String(value === "down"));
    fbReasonWrap.hidden = false;
    return sendFeedback();
  }

  // --- 이벤트 처리 ----------------------------------------------------------
  function handle(event, data) {
    switch (event) {
      case "notice": showLimitNotice(data && data.message); break;
      case "conditions": renderConditions(data); setStatus("근거를 찾는 중…"); break;
      case "card": renderCard(data); cardCount += 1; setStatus("카드 " + cardCount + "개 준비됨"); break;
      case "cards_done":
        if (data.data_as_of) showAsOf(data.data_as_of);
        setStatus("카드 준비 완료 · 답변 작성 중…");
        break;
      case "answer_delta": appendDraft(data.text); break;
      case "answer_final": answerFinal = true; renderAnswer(data); setStatus("답변 완료"); break;
      case "usage": renderUsage(data); break;
      case "done":
        if (data.data_as_of) showAsOf(data.data_as_of);
        if (!bodyEl.childElementCount) setStatus("완료 (답변 생성 없이 카드만 표시)");
        showFeedback(data.request_id);
        break;
      case "error": discardDraft(); showError((data && data.detail) || "일시적인 오류입니다."); setStatus(""); break;
      default: break;
    }
  }

  function parseFrames(buffer, onFrame) {
    // 빈 줄로 나뉜 SSE 프레임을 처리하고 남은(아직 끝나지 않은) 부분을 돌려준다.
    let m;
    while ((m = buffer.match(/\r?\n\r?\n/)) !== null) {
      const frame = buffer.slice(0, m.index);
      buffer = buffer.slice(m.index + m[0].length);
      let event = "message";
      const data = [];
      for (const line of frame.split(/\r?\n/)) {
        if (line.startsWith(":")) continue; // keep-alive 주석
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
      }
      if (data.length) onFrame(event, JSON.parse(data.join("\n")));
    }
    return buffer;
  }

  async function askStream(payload, signal) {
    const resp = await fetch("/api/ask/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify(payload),
      signal,
    });
    if (!resp.ok || !resp.body || !(resp.headers.get("content-type") || "").includes("text/event-stream")) {
      return resp;
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer = parseFrames(buffer + decoder.decode(value, { stream: true }), handle);
    }
    parseFrames(buffer + decoder.decode() + "\n\n", handle);
    discardDraft(); // answer_final 없이 끝난 스트림
    return null;
  }

  async function askJson(payload, signal) {
    setStatus("답변을 기다리는 중…");
    const resp = await fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal,
    });
    const body = await resp.json().catch(() => null);
    if (!resp.ok || !body) { errorFromResponse(resp, body); return; }
    if (body.notice) showLimitNotice(body.notice);
    for (const card of body.cards) renderCard(card);
    if (body.data_as_of) showAsOf(body.data_as_of);
    if (body.answer) renderAnswer(body.answer);
    if (body.usage) renderUsage(body.usage);
    setStatus("완료");
    showFeedback(body.request_id);
  }

  function errorFromResponse(resp, body) {
    if (resp.status === 429) showError("요청이 너무 많습니다. 잠시 후 다시 시도하세요.");
    else if (resp.status === 422) showError("질문은 1~1000자로 입력하세요.");
    else showError((body && body.detail && typeof body.detail === "string" && body.detail) || "일시적인 오류입니다.");
    setStatus("");
  }

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const text = question.value.trim();
    if (!text) { showError("질문을 입력하세요."); question.focus(); return; }
    reset();
    controller = new AbortController();
    submitBtn.disabled = true;
    stopBtn.disabled = false;
    setStatus("질문을 읽는 중…");
    const payload = { question: text };
    try {
      let resp = null;
      if (window.ReadableStream && window.TextDecoder) resp = await askStream(payload, controller.signal);
      else await askJson(payload, controller.signal);
      if (resp) {
        if (resp.status === 404 || resp.status === 405 || (resp.ok && !resp.body)) {
          await askJson(payload, controller.signal); // 스트리밍을 쓸 수 없는 배포 → JSON
        } else {
          errorFromResponse(resp, await resp.json().catch(() => null));
        }
      }
    } catch (err) {
      discardDraft(); // 중지·연결 끊김: 검증 전 초안을 남기지 않는다
      if (err && err.name === "AbortError") setStatus("중지했습니다.");
      else { showError("연결이 끊겼습니다. 다시 시도하세요."); setStatus(""); }
    } finally {
      submitBtn.disabled = false;
      stopBtn.disabled = true;
      controller = null;
    }
  });

  stopBtn.addEventListener("click", () => { if (controller) controller.abort(); });
  fbUp.addEventListener("click", () => rate("up"));
  fbDown.addEventListener("click", () => rate("down"));
  fbReason.addEventListener("change", () => sendFeedback());
  meta = newMeta();
  loadCoverage();
})();
