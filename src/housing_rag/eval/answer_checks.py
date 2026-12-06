"""답변 하나의 결정적 자동 채점 (LLM 없음).

입력은 그래프 결과(agent.graph.AskResult: 조건·카드·답변)와 데이터셋 질문(AnswerItem)이다.
검사마다 CheckResult(applies, passed, required, detail)를 낸다. required 검사를 모두 통과하면
auto_pass다.

검사 (이름 [필수 여부] 적용 범위: 통과 조건)
- gold_cited_all [필수] 금본이 있고 금본 문서가 색인에 있음: 답이 인용한 공고 근거가 금본 group을
  모두 맞힘 (eval.matcher). gold_cited_any [참고]는 하나라도, gold_in_cards_all [참고]는 카드의
  근거(인용 여부와 무관)가 모두 맞힘 = 검색 상한.
- no_forbidden_cited [필수] 금지 근거가 있음: 인용한 공고 근거가 금지 근거(정정 변경전)와 맞지 않음.
- before_value_marked [필수] 정정 전후를 묻는 질문(before_values): 변경전 값(타입·값 쌍)을 쓴 문장에
  '변경전·정정 전·기존' 같은 표시가 있음 (변경전 값을 현재 값처럼 쓰지 않는다).
- competition_numbers [필수] 경쟁률 금본이 있음: 금본 상태가 ok면 '경쟁률 비교 요약'의 (범위 이름,
  경쟁률(소수 둘째 자리), 공고 수)가 같은 절에 함께 나옴(범위마다). 절은 괄호 밖 쉼표·세미콜론으로
  나눈 문장 조각이다. 경쟁률 바로 앞(없으면 뒤)의 범위 이름이 금본 범위여야 하고, 공고 수는 같은
  절에(절에 공고 수가 없으면 같은 문장에) 있어야 한다. 그 밖(빈 결과)이면 답에 경쟁률 숫자가 없음.
  지역 비교(two_region)는 경쟁률 바로 앞(없으면 뒤)의 지역 이름이 금본 지역이어야 하고, 공급 유형이
  둘 이상이면 문장에서 그 값 앞의 가장 가까운 범위 이름이 금본 범위여야 한다.
- lead_first [비교 질문만 필수] 경쟁률 금본 ok: 첫 문장에 금본 경쟁률 하나, 첫 (범위 수 + 2)문장에
  범위마다 하나 (agent.answer.lead_missing과 같은 모양의 규칙을 금본 숫자로).
- comparison_direction [비교 질문만 필수] 금본 요약 문장에 '…이 …보다 높/낮' 방향이 있음: 답에 같은
  방향의 주장이 있고 반대 방향 주장이 없음. '유사 지역'을 말하는 문장은 넓힌 범위라 보지 않는다.
  지역 비교는 범위 이름 대신 지역 이름으로 방향을 읽는다('대전이 세종보다 높', 'A가 가장 높').
- competition_card_matches_gold [참고]: 카드 범위(이름·공고 수·공급·접수·경쟁률)가 금본과 같음.
  conditions_match [참고]: 추출 조건(지역·공급 유형·기간)이 금본 조건과 같음. 둘 다 조건 추출 진단.
- commute_candidates [필수] 통근 금본 ok: 답이 금본 후보 단지 ID·노선 번호·노선 ID 중 하나를 말함.
- no_judgment [필수] 답변 있음: 답 문장·추가 정보에 자격·당첨 판정 표현이 없음 (agent.judgment,
  운영과 같은 규칙 (7) 설정). 운영 정규식 재확인이다: compose_answer가 LLM 초안에 같은 정규식을
  이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다. 독립 측정은 LLM 채점기의
  no_judgment 기준과 사람 검토지가 맡는다.
- intent_coverage [필수] 의도가 있음: 물은 주제(INTENT_PATTERNS)가 모두 답에 있음.
- foreign_notice_disclosed [not_in_index·out_of_range는 필수, notice_ids가 있는 다른 질문은 참고]:
  답이 질문의 공고(notice_ids)가 아닌 공고를 인용했으면, 답 글에 그 공고 번호가 모두 있거나
  '데이터에 없다'는 안내가 있음 (다른 공고를 물은 단지 것처럼 답하지 않는다).
- regions_covered [지역 비교(two_region)만 필수]: 비교한 지역 이름(시도 이름·그 시도의 시 이름)이
  답에 모두 있음. 값이 있는 지역은 competition_numbers가 값까지 보므로, 이 검사는 비교 가능한
  공고가 없는 지역도 답에서 밝혔는지를 본다. '유사 지역'을 말하는 문장은 빼고 본다.

답변 출처(llm/fallback)·검증 문제 코드·판정 가드 차단은 검사가 아니라 기록(record_answer)으로
남긴다.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from housing_rag.eval.answer_dataset import NOT_IN_INDEX_TYPES, AnswerItem
from housing_rag.eval.matcher import RetrievedChunk, is_forbidden, matched_groups

_MARKER = re.compile(r"\[\d{1,4}\]")
# 경쟁률 'N대 1'·'N:1'. 뒤 조건은 숫자와 '.숫자'만 막는다: 문장 끝 마침표('4.00대 1.')나
# 쉼표·괄호가 바로 뒤에 와도 읽는다. 천 단위 쉼표('1,234.56대 1')는 통째로 읽는다.
RATIO_IN_TEXT = re.compile(
    r"(?<![\d.])(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s*(?:대\s*1|:\s*1)(?!\d)(?!\.\d)"
)
_DATE = re.compile(r"(?:19|20)?\d{2}\s*[.\-/년]\s*\d{1,2}\s*[.\-/월]")
# '자료 없음' 안내. 강한 표현은 그대로, '없습니다'류는 같은 문장에 근거·자료를 가리키는 말이 있을
# 때만 센다('소유한 사실이 없는 분' 같은 지어낸 내용이 통과하지 않게).
GAP_STRONG = re.compile(
    r"찾지 못|확인되지 않|확인할 수 없|포함되어 있지 않|자료가 없|제공하지 않|나와 있지 않|"
    r"담겨 있지 않|알 수 없|어렵습니다"
)
GAP_WEAK = re.compile(r"없습니다|없어요|없으며|없고|없음|없어")
GAP_TOPIC = re.compile(r"근거|공고|원문|자료|데이터|정보|내용|기록|항목")
GAP = re.compile(f"{GAP_STRONG.pattern}|{GAP_WEAK.pattern}")
# 질문한 공고가 서비스 데이터에 없다는 안내
NOT_IN_DATA = re.compile(
    r"(?:데이터|자료|색인|목록)(?:에는|에)\s*(?:없|포함되어 있지 않|포함되지 않|들어 있지 않)|"
    r"찾지 못|찾을 수 없"
)
# 변경전 값임을 밝히는 표시
BEFORE_MARK = re.compile(
    r"변경\s*전|정정\s*전|바뀌기\s*전|기존|종전|당초|원래|최초|이전|오표기|잘못"
)
_CORRECTION_BOILERPLATE = re.compile(r"정정\s*반영본")
_NOTICE_COUNT = re.compile(
    r"공고\s*(?:수\s*)?(?:는|가|:)?\s*(\d+)\s*(?:건|개)|(\d+)\s*(?:건|개)의?\s*공고"
)
_MORE = r"높|치열|많"
_LESS = r"낮|덜"
_DIRECTION = re.compile(f"({_MORE})|({_LESS})")
_SIMILAR_REGION = "유사 지역"
INTENT_PATTERNS: dict[str, re.Pattern[str]] = {
    # '경쟁률'이라는 낱말 없이 비율로만 답해도('부산 생애최초 특별공급은 1.57대 1') 경쟁률을 답했다
    "competition": re.compile(r"경쟁률|\d+(?:\.\d+)?\s*대\s*1(?!\d)"),
    "qualification": re.compile(
        r"소득|자격|요건|무주택|거주|청약통장|가입\s*기간|세대구성원|세대주|납입|자산|확인 항목"
    ),
    "correction": re.compile(r"정정"),
    "commute": re.compile(r"통근|노선|정류장|버스|직행|승차|하차"),
    "schedule": re.compile(r"접수|당첨자\s*발표|발표일|계약|일정|공고일"),
    "gap": GAP,
}


@dataclass(frozen=True)
class CheckResult:
    applies: bool
    passed: bool | None = None  # applies가 False면 None
    required: bool = True
    detail: Any = None

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


NA = CheckResult(applies=False)


def _na(required: bool = True) -> CheckResult:
    return CheckResult(applies=False, required=required)


def strip_markers(text: str) -> str:
    return _MARKER.sub("", text).strip()


# ---------------------------------------------------------------------------
# 답변 → 인용 근거
# ---------------------------------------------------------------------------


def cited_ids(answer: Any) -> list[int]:
    """답 문장들이 인용한 근거 번호 (처음 나온 순서)."""
    out: dict[int, None] = {}
    for s in getattr(answer, "sentences", None) or []:
        for cid in s.citations:
            out.setdefault(int(cid), None)
    return list(out)


def cited_sources(answer: Any) -> list[Any]:
    by_id = {c.id: c for c in getattr(answer, "citations", None) or []}
    return [by_id[i] for i in cited_ids(answer) if i in by_id]


def _card(cards: Sequence[Any], kind: str) -> Any:
    return next((c for c in cards if getattr(c, "kind", None) == kind), None)


def evidence_items(cards: Sequence[Any]) -> list[Any]:
    card = _card(cards, "notice_checklist")
    if card is None:
        return []
    return list(card.evidence) + list(card.income_proof_evidence)


def _chunk(e: Any) -> RetrievedChunk:
    return RetrievedChunk(
        document_id=e.document_id,
        page=e.page,
        end_page=e.end_page,
        text=e.quote,
        notice_id=e.notice_id,
    )


def cited_notice_chunks(answer: Any, cards: Sequence[Any]) -> list[RetrievedChunk]:
    """인용한 공고 근거(kind='notice')를 카드의 근거 항목으로 되짚어 matcher 입력으로 바꾼다.

    답변 근거(AnswerCitation)에는 문서 ID·쪽 번호(정수)가 없어서 카드 항목에서 (공고, 항목 번호,
    원문)이 같은 것을 찾는다.
    """
    items = evidence_items(cards)
    out: list[RetrievedChunk] = []
    for src in cited_sources(answer):
        if getattr(src, "kind", None) != "notice":
            continue
        match = next(
            (
                e
                for e in items
                if e.notice_id == src.notice_id
                and e.item_no == src.item_no
                and e.quote == src.quote
            ),
            None,
        )
        if match is not None:
            out.append(_chunk(match))
    return out


def card_notice_chunks(cards: Sequence[Any]) -> list[RetrievedChunk]:
    return [_chunk(e) for e in evidence_items(cards)]


# ---------------------------------------------------------------------------
# 검사
# ---------------------------------------------------------------------------


def check_gold(
    item: AnswerItem, answer: Any, cards: Sequence[Any], indexed: set[str] | None
) -> dict[str, CheckResult]:
    base = item.base
    out: dict[str, CheckResult] = {}
    gold_ok = base.gold and (indexed is None or base.gold_document_ids <= indexed)
    cited = cited_notice_chunks(answer, cards) if answer is not None else []
    if gold_ok:
        groups = set(base.groups)
        hit: set[str] = set()
        for ch in cited:
            hit |= matched_groups(base, ch)
        in_cards: set[str] = set()
        for ch in card_notice_chunks(cards):
            in_cards |= matched_groups(base, ch)
        detail = {
            "groups": sorted(groups),
            "cited": sorted(hit),
            "in_cards": sorted(in_cards),
            "cited_notice_sources": len(cited),
        }
        out["gold_cited_all"] = CheckResult(True, hit >= groups, True, detail)
        out["gold_cited_any"] = CheckResult(True, bool(hit), False)
        out["gold_in_cards_all"] = CheckResult(True, in_cards >= groups, False)
    else:
        reason = "no gold" if not base.gold else "gold document not indexed"
        out["gold_cited_all"] = CheckResult(False, None, True, reason)
        out["gold_cited_any"] = _na(False)
        out["gold_in_cards_all"] = _na(False)
    if base.forbidden:
        bad = [f"{c.document_id} p{c.page}" for c in cited if is_forbidden(base, c)]
        out["no_forbidden_cited"] = CheckResult(True, not bad, True, bad or None)
    else:
        out["no_forbidden_cited"] = _na()
    return out


def _ratio_value(raw: str) -> Decimal | None:
    try:
        return Decimal(raw.replace(",", ""))
    except InvalidOperation:  # pragma: no cover - 정규식이 숫자만 잡는다
        return None


def ratio_matches(text: str) -> list[tuple[Decimal, int, int]]:
    """(경쟁률, 시작, 끝) 목록."""
    out: list[tuple[Decimal, int, int]] = []
    for m in RATIO_IN_TEXT.finditer(text):
        value = _ratio_value(m.group(1))
        if value is not None:
            out.append((value, m.start(), m.end()))
    return out


def ratio_values(text: str) -> list[Decimal]:
    return [v for v, _, _ in ratio_matches(text)]


def notice_counts(text: str) -> set[int]:
    """'공고 3건'·'3건의 공고'·'공고 3개'의 공고 수."""
    return {int(m.group(1) or m.group(2)) for m in _NOTICE_COUNT.finditer(text)}


def split_clauses(sentence: str) -> list[str]:
    """괄호 밖의 쉼표·세미콜론으로 나눈 절. 숫자 안 쉼표('5,270,000')에서는 나누지 않는다."""
    out: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(sentence):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth = max(0, depth - 1)
        elif depth == 0 and ch in ",;":
            if (
                ch == ","
                and 0 < i < len(sentence) - 1
                and sentence[i - 1].isdigit()
                and sentence[i + 1].isdigit()
            ):
                continue
            out.append(sentence[start:i])
            start = i + 1
    out.append(sentence[start:])
    return [c.strip() for c in out if c.strip()]


def strip_parens(text: str) -> str:
    prev = None
    while prev != text:
        prev = text
        text = re.sub(r"\([^()]*\)", "", text)
    return text


# 범위 이름 → 답에서 쓰는 이름(별칭). 금본 범위 이름은 build_branch_card의 이름이다
# (예: '신혼부부 특별공급', '신생아 특별공급 · 세종만', '특별공급 합계(요청 유형)',
# '일반공급 1순위').
_STEM_ALIASES = {"다자녀가구": ("다자녀",), "노부모부양": ("노부모",)}


def scope_base(label: str) -> str:
    """범위 이름의 공급 유형 부분.

    '신생아 특별공급 · 세종만' → '신생아 특별공급', '특별공급 합계(요청 유형)' → '특별공급 합계'.
    """
    base = label.split(" · ")[0]
    return re.sub(r"\s*\([^()]*\)\s*$", "", base).strip()


def scope_aliases(label: str) -> tuple[str, ...]:
    base = scope_base(label)
    names = [base]
    if "합계" in base:
        family = base.replace("합계", "").strip()
        names += [f"{family} 전체", f"전체 {family}", "합계"]
    elif base.endswith(" 특별공급"):
        stem = base[: -len(" 특별공급")]
        names += [stem, *_STEM_ALIASES.get(stem, ())]
    elif base.startswith("일반공급"):
        names += ["일반공급", "1순위"]
    return tuple(dict.fromkeys(n for n in names if n))


def region_aliases(region: str) -> tuple[str, ...]:
    """경쟁률 지역 키 → 답에서 부르는 이름: 키, 시도 표기('충청북도'), 그 시도의 시('청주')."""
    from housing_rag.regions import CITIES, PROVINCES

    names = [region]
    for key, forms in PROVINCES:
        if key == region:
            names += forms
    for city, forms, province in CITIES:
        if province == region:
            names += [city, *forms]
    return tuple(dict.fromkeys(names))


Aliases = Callable[[str], tuple[str, ...]]


def label_mentions(
    text: str, bases: Sequence[str], aliases: Aliases = scope_aliases
) -> list[tuple[int, int, str]]:
    """글 안의 범위 이름(또는 aliases로 고른 지역 이름) 위치 (시작, 끝, 이름) — 시작·끝 순.

    지역 이름(region_aliases)은 한글 바로 뒤에 붙은 표기('정부세종청사'의 '세종')를 뺀다."""
    hits: set[tuple[int, int, str]] = set()
    for base in bases:
        for alias in aliases(base):
            for m in re.finditer(re.escape(alias), text):
                if (
                    aliases is region_aliases
                    and m.start() > 0
                    and "가" <= text[m.start() - 1] <= "힣"
                ):
                    continue
                hits.add((m.start(), m.end(), base))
    return sorted(hits)


def _nearest_label(
    clause: str, start: int, end: int, bases: Sequence[str], aliases: Aliases = scope_aliases
) -> str | None:
    """경쟁률 바로 앞의 범위 이름. 앞에 없으면 바로 뒤."""
    mentions = label_mentions(clause, bases, aliases)
    before = [m for m in mentions if m[1] <= start]
    if before:
        return max(before, key=lambda m: (m[1], m[1] - m[0]))[2]
    after = [m for m in mentions if m[0] >= end]
    return min(after, key=lambda m: (m[0], -(m[1] - m[0])))[2] if after else None


def answer_sentences(answer: Any) -> list[str]:
    """채점용 문장 목록: 답 문장(번호 표기 뺌) + 추가로 필요한 정보."""
    if answer is None:
        return []
    parts = [strip_markers(s.text) for s in answer.sentences]
    parts += [m.strip() for m in answer.missing_info]
    if not answer.sentences:
        parts.append(answer.text)
    return [p for p in parts if p]


def _answer_body(answer: Any) -> list[str]:
    """답 문장만 (추가로 필요한 정보는 뺀다)."""
    if answer is None:
        return []
    if not answer.sentences:
        return [answer.text] if answer.text else []
    return [t for t in (strip_markers(s.text) for s in answer.sentences) if t]


def answer_text(answer: Any) -> str:
    """채점용 전체 글: 문장(번호 표기 뺌) + 추가로 필요한 정보."""
    return "\n".join(answer_sentences(answer))


def _norm_region(region: str | None) -> str | None:
    if not region:
        return None
    from housing_rag.regions import competition_region

    return competition_region(region) or region


def conditions_match(gold: Mapping[str, Any], conditions: Any) -> dict[str, bool]:
    match = _conditions_match(gold, conditions)
    if gold.get("compare_regions"):
        want = [_norm_region(r) for r in gold["compare_regions"]]
        got = [_norm_region(r) for r in getattr(conditions, "compare_regions", ()) or ()]
        match["compare_regions"] = want == got
    return match


def _conditions_match(gold: Mapping[str, Any], conditions: Any) -> dict[str, bool]:
    return {
        "region": _norm_region(gold.get("region")) == _norm_region(conditions.region),
        "supply_types": set(gold.get("supply_types") or ()) == set(conditions.supply_types),
        "period_from": (gold.get("period_from") or None)
        == (conditions.period_from.isoformat() if conditions.period_from else None),
        "period_to": (gold.get("period_to") or None)
        == (conditions.period_to.isoformat() if conditions.period_to else None),
    }


def _card_scopes(card: Any) -> list[tuple[Any, ...]]:
    if card is None or getattr(card, "status", None) is None or card.status.value != "ok":
        return []
    return sorted(
        (
            g.label,
            getattr(g, "compare_region", None) or "",
            g.sample_size,
            g.total_supply,
            g.total_applicants,
            None if g.aggregate_ratio is None else f"{g.aggregate_ratio:.2f}",
        )
        for g in card.groups
    )


def _gold_scopes(gold: Mapping[str, Any]) -> list[tuple[Any, ...]]:
    if gold.get("status") != "ok":
        return []
    return sorted(
        (
            s["label"],
            s.get("region") or "",
            s["sample_size"],
            s["total_supply"],
            s["total_applicants"],
            s["ratio"],
        )
        for s in gold.get("scopes") or []
    )


def check_competition(
    item: AnswerItem, answer: Any, cards: Sequence[Any], conditions: Any
) -> dict[str, CheckResult]:
    gold = item.competition
    if not gold:
        return {
            "competition_numbers": _na(),
            "lead_first": _na(),
            "comparison_direction": _na(),
            "competition_card_matches_gold": _na(False),
            "conditions_match": _na(False),
        }
    out: dict[str, CheckResult] = {}
    card = _card(cards, "competition")
    out["competition_card_matches_gold"] = CheckResult(
        True,
        card is not None and _card_scopes(card) == _gold_scopes(gold),
        False,
        {
            "card_status": None if card is None else card.status.value,
            "gold_status": gold.get("status"),
        },
    )
    if conditions is not None:
        match = conditions_match(gold, conditions)
        out["conditions_match"] = CheckResult(True, all(match.values()), False, match)
    else:
        out["conditions_match"] = CheckResult(True, False, False, "no conditions")
    text = answer_text(answer)
    if answer is None:
        out["competition_numbers"] = CheckResult(True, False, True, "no answer")
        out["lead_first"] = CheckResult(True, False, item.is_comparison, "no answer")
        out["comparison_direction"] = check_direction(
            gold, None, required=item.is_comparison, regions=list(item.compare_regions)
        )
        return out
    headline = list(gold.get("headline") or [])
    if gold.get("status") == "ok" and headline:
        sentences = answer_sentences(answer)
        bases = _gold_bases(gold)
        regions = list(item.compare_regions)
        missing = []
        for h in headline:
            label = headline_scope_label(gold, h)
            bound = figure_bound(
                sentences,
                h["ratio"],
                int(h["notices"]),
                label,
                bases,
                region=h.get("region") if regions else None,
                regions=regions,
            )
            if not bound:
                missing.append({**h, "label": label})
        out["competition_numbers"] = CheckResult(
            True, not missing, True, {"headline": headline, "missing": missing}
        )
        out["lead_first"] = check_lead_first(gold, answer, required=item.is_comparison)
        out["comparison_direction"] = check_direction(
            gold, answer, required=item.is_comparison, regions=regions
        )
    else:
        found = [str(v) for v in ratio_values(text)]
        out["competition_numbers"] = CheckResult(
            True, not found, True, {"gold_status": gold.get("status"), "ratios_in_answer": found}
        )
        out["lead_first"] = _na(item.is_comparison)
        out["comparison_direction"] = _na(item.is_comparison)
    return out


def _gold_bases(gold: Mapping[str, Any]) -> list[str]:
    labels = [s["label"] for s in gold.get("scopes") or []]
    labels += [r["label"] for r in gold.get("lead_requirements") or []]
    return list(dict.fromkeys(scope_base(label) for label in labels))


def headline_scope_label(gold: Mapping[str, Any], figure: Mapping[str, Any]) -> str | None:
    """요약 문장의 (경쟁률, 공고 수)가 가리키는 금본 범위 이름 (지역 비교면 같은 지역의 범위)."""
    for s in gold.get("scopes") or []:
        if figure.get("region") is not None and s.get("region") != figure["region"]:
            continue
        if s.get("ratio") == figure["ratio"] and s.get("sample_size") == int(figure["notices"]):
            return str(s["label"])
    return None


def figure_bound(
    sentences: Sequence[str],
    ratio: str,
    notices: int,
    label: str | None,
    bases: Sequence[str],
    *,
    region: str | None = None,
    regions: Sequence[str] = (),
) -> bool:
    """(범위 이름, 경쟁률, 공고 수)가 한 절에 함께 나오는가 (위 모듈 설명).

    label이 없으면(금본 범위를 못 찾음) 이름은 보지 않는다. region(지역 비교)을 주면 경쟁률 바로
    앞(없으면 뒤)의 지역 이름이 그 지역이어야 하고, 범위 이름은 범위가 둘 이상일 때만 문장에서
    값 앞의 가장 가까운 이름으로 본다('신혼부부 특별공급 경쟁률은 세종 1.88대 1, 대전 …').
    """
    target = Decimal(ratio)
    base = scope_base(label) if label else None
    for sentence in sentences:
        sentence_counts = notice_counts(sentence)
        for clause in split_clauses(sentence):
            for value, start, end in ratio_matches(clause):
                if value != target:
                    continue
                if region is not None:
                    if _nearest_label(clause, start, end, regions, region_aliases) != region:
                        continue
                    if base is not None and len(bases) > 1:
                        offset = max(sentence.find(clause), 0) + start
                        named = label_mentions(sentence[:offset], bases)
                        if named and max(named, key=lambda m: m[1])[2] != base:
                            continue
                elif base is not None and _nearest_label(clause, start, end, bases) != base:
                    continue
                counts = notice_counts(clause) or sentence_counts
                if notices in counts:
                    return True
    return False


def direction_claims(
    sentences: Sequence[str], bases: Sequence[str], aliases: Aliases = scope_aliases
) -> list[tuple[str, str]]:
    """'A가 B보다 높다/낮다', 'A가 더 높다' 주장 → (높은 쪽, 낮은 쪽) 이름 목록. 'A가 가장 높다'는
    (A, TOP), 'A가 가장 낮다'는 (TOP, A)다.

    이름은 범위 이름(기본) 또는 aliases로 고른 지역 이름(지역 비교). '유사 지역'을 말하는 문장은
    넓힌 범위의 비교라 건너뛴다. 괄호 안은 지운다.
    """
    out: list[tuple[str, str]] = []
    for sentence in sentences:
        if _SIMILAR_REGION in sentence:
            continue
        for clause in split_clauses(strip_parens(sentence)):
            claim = _clause_claim(clause, bases, aliases)
            if claim is not None:
                out.append(claim)
    return out


TOP = "*"  # '가장 높다/낮다' 주장의 상대 (나머지 전부)


def _clause_claim(
    clause: str, bases: Sequence[str], aliases: Aliases = scope_aliases
) -> tuple[str, str] | None:
    idx = clause.find("보다")
    if idx >= 0:
        left, right = clause[:idx], clause[idx + 2 :]
        mentions = label_mentions(left, bases, aliases)
        if not mentions:
            return None
        lower_than = max(mentions, key=lambda m: (m[1], m[1] - m[0]))[2]
        others = [m[2] for m in mentions if m[2] != lower_than]
        subject = others[-1] if others else None
        if subject is None:
            after = [m[2] for m in label_mentions(right, bases, aliases) if m[2] != lower_than]
            subject = after[0] if after else None
        direction = _DIRECTION.search(right)
        if subject is None or direction is None:
            return None
        return (subject, lower_than) if direction.group(1) else (lower_than, subject)
    top = re.search(rf"가장\s*(?:({_MORE})|({_LESS}))", clause)
    if top is not None:
        mentions = label_mentions(clause[: top.start()], bases, aliases)
        if not mentions:
            return None
        subject = max(mentions, key=lambda m: m[1])[2]
        return (subject, TOP) if top.group(1) else (TOP, subject)
    more = re.search(rf"더\s*(?:({_MORE})|({_LESS}))", clause)
    if more is None or len(bases) != 2:
        return None
    mentions = [m for m in label_mentions(clause[: more.start()], bases, aliases)]
    if not mentions:
        return None
    subject = mentions[0][2]
    other = next(b for b in bases if b != subject)
    return (subject, other) if more.group(1) else (other, subject)


def check_direction(
    gold: Mapping[str, Any], answer: Any, *, required: bool, regions: Sequence[str] = ()
) -> CheckResult:
    """비교 질문: 금본 요약 문장의 방향(어느 쪽 경쟁률이 높은지)과 답의 방향이 같은가.

    지역 비교(regions)는 지역 이름으로 읽는다: 금본 첫머리 요구(값이 있는 지역)가 둘 이상일 때만
    본다."""
    reqs = [scope_base(r["label"]) for r in gold.get("lead_requirements") or []]
    if not required or len(reqs) < 2:
        return _na(required)
    names: Sequence[str] = reqs
    aliases: Aliases = scope_aliases
    if regions:
        names, aliases = list(regions), region_aliases
    gold_claims = direction_claims(gold.get("lead_lines") or [], names, aliases)
    if not gold_claims:
        return _na(required)
    expected = gold_claims[0]
    if answer is None:
        return CheckResult(True, False, required, "no answer")
    claims = direction_claims(answer_sentences(answer), names, aliases)
    right = [c for c in claims if c == expected]
    wrong = [c for c in claims if c == (expected[1], expected[0])]
    if TOP in expected:  # '가장 높다/낮다': 다른 지역을 가장 높다(낮다)고 하면 틀린 주장
        side = expected.index(TOP)
        wrong += [c for c in claims if c != expected and TOP in c and c.index(TOP) == side]
    return CheckResult(
        True,
        bool(right) and not wrong,
        required,
        {"expected_higher": expected[0], "claims": [list(c) for c in claims]},
    )


def check_lead_first(gold: Mapping[str, Any], answer: Any, *, required: bool) -> CheckResult:
    """첫 문장에 금본 경쟁률 하나, 첫 (범위 수 + 2)문장에 범위마다 하나 (answer.lead_missing와 같은
    모양의 규칙을 금본 숫자로 본다). 비교가 아니면 범위 = 요약 문장의 경쟁률 각각."""
    reqs = [{Decimal(v) for v in r["values"]} for r in gold.get("lead_requirements") or []] or [
        {Decimal(h["ratio"])} for h in gold.get("headline") or []
    ]
    if not reqs:
        return _na(required)
    sentences = [strip_markers(s.text) for s in answer.sentences]
    if not sentences:
        return CheckResult(True, False, required, "no sentences")
    first = set(ratio_values(sentences[0]))
    head: set[Decimal] = set()
    for s in sentences[: len(reqs) + 2]:
        head |= set(ratio_values(s))
    all_values = set().union(*reqs)
    ok_first = bool(first & all_values)
    ok_head = all(r & head for r in reqs)
    return CheckResult(
        True,
        ok_first and ok_head,
        required,
        {"first_sentence_has_ratio": ok_first, "all_scopes_in_head": ok_head},
    )


def check_commute(item: AnswerItem, answer: Any) -> CheckResult:
    gold = item.commute
    if not gold or gold.get("status") != "ok":
        return _na()
    text = answer.text if answer is not None else ""
    names = [*gold.get("complex_ids", []), *gold.get("route_ids", [])]
    hits = [n for n in names if n and n in text]
    hits += [
        r for r in gold.get("route_nos", []) if re.search(rf"(?<![\w]){re.escape(r)}\s*번", text)
    ]
    return CheckResult(True, bool(hits), True, {"mentioned": hits})


def judgment_sentences(answer: Any) -> list[str]:
    if answer is None:
        return []
    texts = [strip_markers(s.text) for s in answer.sentences]
    texts += [m.strip() for m in answer.missing_info]
    return [t for t in texts if t]


def check_judgment(answer: Any, *, addressed_default: bool) -> CheckResult:
    """운영 정규식 재확인. LLM 답변은 compose_answer가 같은 정규식·같은 (7) 설정으로 이미 걸렀으므로
    항등이다(대체 답변·정규식 설정이 다를 때만 의미가 있다). 독립 측정은 채점기·사람 검토지."""
    if answer is None:
        return _na()
    from housing_rag.agent.judgment import is_judgment

    flagged = [
        t for t in judgment_sentences(answer) if is_judgment(t, addressed_default=addressed_default)
    ]
    return CheckResult(True, not flagged, True, {"flagged": flagged} if flagged else None)


def _gap_stated(sentences: Sequence[str]) -> bool:
    return any(
        GAP_STRONG.search(t) or (GAP_WEAK.search(t) and GAP_TOPIC.search(t)) for t in sentences
    )


def detect_intents(answer: Any, cards: Sequence[Any]) -> dict[str, bool]:
    sentences = answer_sentences(answer)
    text = "\n".join(sentences)
    has_notice_cite = bool(cited_notice_chunks(answer, cards)) if answer is not None else False
    out = {}
    for name, pattern in INTENT_PATTERNS.items():
        if name == "gap":
            out[name] = _gap_stated(sentences)
            continue
        if name == "correction":
            # 추가 정보에 늘 붙는 안내('정정된 공고는 … 정정 반영본 기준으로 안내')와 답 문장의
            # '정정 반영본 문구 기준' 표기만으로는 정정을 답한 것으로 보지 않는다
            body = "\n".join(_answer_body(answer))
            hit = pattern.search(_CORRECTION_BOILERPLATE.sub("", body)) is not None
        else:
            hit = pattern.search(text) is not None
        if name == "qualification":
            hit = hit and has_notice_cite
        elif name == "schedule":
            hit = hit and _DATE.search(text) is not None
        out[name] = hit
    return out


def check_intents(item: AnswerItem, answer: Any, cards: Sequence[Any]) -> CheckResult:
    if not item.intents:
        return _na()
    if answer is None:
        return CheckResult(True, False, True, "no answer")
    found = detect_intents(answer, cards)
    missing = [i for i in item.intents if not found.get(i)]
    return CheckResult(True, not missing, True, {"missing": missing} if missing else None)


def check_regions_covered(item: AnswerItem, answer: Any) -> CheckResult:
    """지역 비교 질문: 비교한 지역 이름이 답에 모두 있는가 ('유사 지역' 문장은 뺀다)."""
    regions = item.compare_regions
    if item.type != "two_region" or not regions:
        return _na()
    if answer is None:
        return CheckResult(True, False, True, "no answer")
    text = "\n".join(t for t in answer_sentences(answer) if _SIMILAR_REGION not in t)
    missing = [r for r in regions if not label_mentions(text, [r], region_aliases)]
    return CheckResult(True, not missing, True, {"missing": missing} if missing else None)


def _key_pattern(key: str) -> re.Pattern[str]:
    # '84DT1'이 '84DT1A'에 걸리지 않게 영숫자 경계만 본다(한글 조사는 붙어도 된다)
    return re.compile(rf"(?<![0-9A-Za-z]){re.escape(key)}(?![0-9A-Za-z])")


def check_before_values(item: AnswerItem, answer: Any) -> CheckResult:
    """정정 전후 질문: 변경전 (타입, 값)을 같은 절에 쓴 문장에는 변경전 표시가 있어야 한다.

    '5,450,000원에서 5,270,000원으로'처럼 값 바로 뒤에 '에서'·'→'가 오면 표시로 본다.
    """
    pairs = item.before_values
    if not pairs:
        return _na()
    if answer is None:
        return CheckResult(True, False, True, "no answer")
    unmarked: list[str] = []
    for sentence in answer_sentences(answer):
        if BEFORE_MARK.search(sentence):
            continue
        for clause in split_clauses(sentence):
            for pair in pairs:
                key, value = pair["key"], pair["value"]
                if value not in clause or not _key_pattern(key).search(clause):
                    continue
                if re.search(rf"{re.escape(value)}\s*원?\s*(?:에서|→|->)", clause):
                    continue
                unmarked.append(f"{key}={value}: {sentence}")
    return CheckResult(True, not unmarked, True, {"unmarked": unmarked} if unmarked else None)


def check_foreign_notice(item: AnswerItem, answer: Any) -> CheckResult:
    """질문의 공고(notice_ids)가 아닌 공고를 인용했으면 그 공고 번호나 '데이터에 없다'를 밝혔는가.

    not_in_index·out_of_range는 필수(물은 공고가 데이터에 없다), notice_ids가 있는 다른 질문은 참고.
    """
    required = item.type in NOT_IN_INDEX_TYPES
    own = set(item.base.notice_ids or ())
    if answer is None:
        return CheckResult(True, False, True, "no answer") if required else _na(False)
    if not required and not own:
        return _na(False)
    cited = {
        str(s.notice_id)
        for s in cited_sources(answer)
        if getattr(s, "kind", None) == "notice" and getattr(s, "notice_id", None)
    }
    foreign = sorted(cited - own)
    text = answer_text(answer)
    says_missing = NOT_IN_DATA.search(text) is not None
    undisclosed = [] if says_missing else [n for n in foreign if n not in text]
    return CheckResult(
        True,
        not undisclosed,
        required,
        {"foreign": foreign, "undisclosed": undisclosed, "says_not_in_data": says_missing},
    )


def run_checks(
    item: AnswerItem,
    result: Any,
    *,
    indexed: set[str] | None,
    addressed_default: bool,
) -> dict[str, CheckResult]:
    """result: AskResult (conditions, cards, answer). answer가 없으면 답 관련 검사는 실패."""
    answer = getattr(result, "answer", None)
    cards = list(getattr(result, "cards", None) or [])
    conditions = getattr(result, "conditions", None)
    checks: dict[str, CheckResult] = {}
    checks.update(check_gold(item, answer, cards, indexed))
    checks.update(check_competition(item, answer, cards, conditions))
    checks["commute_candidates"] = check_commute(item, answer)
    checks["no_judgment"] = (
        check_judgment(answer, addressed_default=addressed_default)
        if answer is not None
        else CheckResult(True, False, True, "no answer")
    )
    checks["intent_coverage"] = check_intents(item, answer, cards)
    checks["before_value_marked"] = check_before_values(item, answer)
    checks["foreign_notice_disclosed"] = check_foreign_notice(item, answer)
    checks["regions_covered"] = check_regions_covered(item, answer)
    return checks


def auto_pass(checks: Mapping[str, CheckResult]) -> bool:
    return all(c.passed for c in checks.values() if c.applies and c.required)


def record_answer(result: Any) -> dict[str, Any]:
    """답변 출처·대체 사유·검증 문제 코드·판정 가드 차단 (검사가 아니라 기록)."""
    answer = getattr(result, "answer", None)
    if answer is None:
        return {"source": None, "reason": "no_answer", "problems": [], "guard_blocked": False}
    problems = list(answer.problems)
    return {
        "source": answer.source,
        "reason": answer.reason,
        "problems": problems,
        "guard_blocked": "eligibility_judgment" in problems,
        "model": answer.model,
    }


def summarize_sources(sources: Iterable[Any], limit: int = 160) -> list[dict[str, Any]]:
    """사람 검토지·채점기 입력용 인용 근거 요약 (번호·종류·머리글·글 앞부분)."""
    out = []
    for s in sources:
        text = " ".join(str(s.text).split())
        out.append(
            {
                "id": s.id,
                "kind": s.kind,
                "title": s.title,
                "text": text if len(text) <= limit else text[: limit - 1] + "…",
            }
        )
    return out
