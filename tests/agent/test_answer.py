"""답변 계층 단위 테스트 (agent/answer.py).

LLM은 가짜 생성기·가짜 AsyncOpenAI 클라이언트로 대신한다.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from housing_rag.agent.answer import (
    ANSWER_INSTRUCTIONS,
    LEAD_TITLE,
    AnswerDraft,
    AnswerInput,
    DraftDelta,
    DraftDone,
    OpenAIAnswerComposer,
    PartialDraftRenderer,
    build_answer_composer,
    build_answer_input,
    compose_answer,
    fallback_answer,
    is_judgment,
    render_draft,
    supports_explicit_cache,
    validate_draft,
)
from housing_rag.agent.cards import (
    CommuteCandidate,
    CommuteCard,
    ComparedNotice,
    CompetitionCard,
    CorrectionHistoryItem,
    EvidenceItem,
    ExcludedNotice,
    NoticeChecklistCard,
)
from housing_rag.domain import CardStatus, DocumentKind
from housing_rag.llm.settings import LLMSettings
from housing_rag.llm.usage import PriceTable, UsageMeter

AS_OF = date(2026, 12, 1)

EVIDENCE = EvidenceItem(
    topic="공고 근거",
    notice_id="2025000123",
    document_id="2025000123-correction-1",
    notice_version=2,
    page=7,
    page_label="7쪽",
    item_no="Ⅲ-2",
    quote="신혼부부 특별공급 신청자격: 혼인기간 7년 이내 무주택세대구성원",
    valid_from_version=2,
    document_kind=DocumentKind.CORRECTION,
    applied_version_label="정정공고 v2 문구, 현재 게시 버전 v2 기준",
)
INCOME = EvidenceItem(
    topic="소득·증빙",
    notice_id="2025000123",
    document_id="2025000123-original",
    notice_version=2,
    page=12,
    end_page=13,
    page_label="12~13쪽",
    item_no="Ⅳ-1",
    quote="휴직자는 휴직 전 소득으로 산정하며 증빙서류를 제출",
    valid_from_version=1,
    document_kind=DocumentKind.ORIGINAL,
    applied_version_label="원공고 문구, 현재 게시 버전 v2 기준",
)
HISTORY = CorrectionHistoryItem(
    notice_id="2025000123",
    document_id="2025000123-correction-1",
    correction_date=date(2025, 6, 10),
    original_pages=[7],
    titles=["신혼부부 특별공급 신청자격"],
    label="2025.06.10 정정: 원공고 7쪽 (신혼부부 특별공급 신청자격)",
)
CHECKLIST = NoticeChecklistCard(
    status=CardStatus.OK,
    evidence=[EVIDENCE],
    income_proof_evidence=[INCOME],
    to_confirm=["배우자 육아휴직: 소득 산정 기간과 제출할 증빙 서류를 확인하세요."],
    correction_history=[HISTORY],
)
COMPETITION = CompetitionCard(
    status=CardStatus.OK,
    regions=["세종"],
    compared_notices=[
        ComparedNotice(notice_id="2025000123", supply_count=40, applicant_count=200, ratio=5.0),
        ComparedNotice(notice_id="2024000456", supply_count=60, applicant_count=180, ratio=3.0),
    ],
    total_supply=100,
    total_applicants=380,
    aggregate_ratio=3.8,
    sample_size=2,
    exclusions=[ExcludedNotice(notice_id="2023000789", reason="집계 단위가 달라 제외")],
    as_of=date(2026, 11, 30),
)
COMMUTE_NEEDS_INFO = CommuteCard(
    status=CardStatus.NEEDS_INFO, message="통근 경로를 찾으려면 직장 등 통근지를 알려 주세요."
)
COMMUTE_OK = CommuteCard(
    status=CardStatus.OK,
    destination="정부세종청사",
    candidates=[
        CommuteCandidate(
            complex_id="C-101",
            distance_kind="route",
            distance_label="노선 경로",
            route_id="B1",
            direction="상행",
            board_stop_id="S-12",
            alight_stop_id="S-20",
            board_seq=3,
            alight_seq=9,
        )
    ],
)


def answer_input(*cards: Any) -> AnswerInput:
    return build_answer_input(list(cards) or [CHECKLIST, COMPETITION, COMMUTE_NEEDS_INFO], AS_OF)


GOOD_DRAFT = {
    "sentences": [
        {
            "section": "요약",
            "text": "공고 2025000123의 신혼부부 특별공급 신청자격을 정정공고 v2 문구 기준으로 "
            "확인하세요.",
            "citations": [1],
        },
        {
            "section": "확인 항목",
            "text": "7쪽 Ⅲ-2 항목에서 혼인기간과 무주택 요건을 확인하세요.",
            "citations": [1],
        },
        {
            "section": "소득·증빙",
            "text": "휴직자 소득 산정과 증빙서류는 12~13쪽 Ⅳ-1 항목에 있습니다.",
            "citations": [2],
        },
        {
            "section": "정정",
            "text": "2025년 6월 10일 정정으로 원공고 7쪽이 바뀌었습니다.",
            "citations": [3],
        },
        {
            "section": "경쟁률",
            "text": "세종 비교 공고 2건의 종합 경쟁률은 3.80대 1입니다.",
            "citations": [4],
        },
    ],
    "missing_info": ["통근 경로를 보려면 직장 등 통근지를 알려 주세요."],
}


def draft_with(**changes: Any) -> AnswerDraft:
    data = json.loads(json.dumps(GOOD_DRAFT))
    data.update(changes)
    return AnswerDraft.model_validate(data)


def sentence(text: str, citations: list[int], section: str = "경쟁률") -> dict[str, Any]:
    return {"section": section, "text": text, "citations": citations}


class FakeComposer:
    """구조화 출력 JSON을 chunk 글자씩 흘려보내는 가짜 생성기."""

    def __init__(
        self,
        draft: dict[str, Any] | str = GOOD_DRAFT,
        *,
        chunk: int = 5,
        status: str = "completed",
        reason: str | None = None,
        error: Exception | None = None,
        block: bool = False,
    ) -> None:
        self.raw = draft if isinstance(draft, str) else json.dumps(draft, ensure_ascii=False)
        self.chunk = chunk
        self.status = status
        self.reason = reason
        self.error = error
        self.block = block
        self.calls = 0
        self.cancelled = False

    async def stream(self, _input: AnswerInput):  # noqa: ANN201
        self.calls += 1
        try:
            for i in range(0, len(self.raw), self.chunk):
                yield DraftDelta(self.raw[i : i + self.chunk])
                await asyncio.sleep(0)
            if self.error is not None:
                raise self.error
            if self.block:
                await asyncio.Event().wait()
            yield DraftDone(self.status, text=self.raw, reason=self.reason, model="fake")  # type: ignore[arg-type]
        except asyncio.CancelledError:
            self.cancelled = True
            raise


# --- 근거 목록 -----------------------------------------------------------------


def test_build_answer_input_numbers_sources_in_card_order() -> None:
    ai = answer_input()
    kinds = [(s.id, s.kind) for s in ai.sources]
    assert kinds[:3] == [(1, "notice"), (2, "notice"), (3, "correction")]
    assert [k for _, k in kinds[3:]] == [
        "competition",
        "competition",
        "competition",
        "competition_note",
        "data",
        "competition",  # 경쟁률 비교 요약: 카드 근거 번호를 바꾸지 않게 맨 끝
    ]
    assert ai.data_as_of_source == kinds[-2][0]
    lead = ai.sources[-1]
    assert ai.competition_lead == lead.id and lead.title == LEAD_TITLE
    assert lead.text.startswith(f"{LEAD_TITLE} | ") and "3.80대 1" in lead.text
    first = ai.sources[0]
    assert (first.notice_id, first.notice_version, first.page_label, first.item_no) == (
        "2025000123",
        2,
        "7쪽",
        "Ⅲ-2",
    )
    assert "정정공고 v2 문구" in first.text and first.quote == EVIDENCE.quote
    aggregate = ai.sources[3]
    assert "3.80대 1" in aggregate.text and "총접수÷총공급" in aggregate.text
    assert ai.has_correction
    assert [c.kind for c in ai.missing] == ["commute"]


def test_prompt_payload_has_cards_only() -> None:
    payload = json.loads(answer_input().prompt_payload())
    assert set(payload) == {"data_as_of_source", "sources", "cards"}
    assert {c["status"] for c in payload["cards"]} == {"ok", "needs_info"}
    assert all(set(s) == {"id", "kind", "text"} for s in payload["sources"])


def test_competition_groups_become_separate_scoped_sources() -> None:
    from housing_rag.agent.cards import CompetitionGroupItem

    general = CompetitionGroupItem(
        label="일반공급 1순위",
        family="일반공급",
        regions=["세종"],
        compared_notices=[
            ComparedNotice(notice_id="A", supply_count=40, applicant_count=200, ratio=5.0)
        ],
        total_supply=40,
        total_applicants=200,
        aggregate_ratio=5.0,
        sample_size=1,
    )
    special = CompetitionGroupItem(
        label="특별공급 합계",
        family="특별공급",
        family_total=True,
        regions=["세종"],
        compared_notices=[
            ComparedNotice(notice_id="A", supply_count=60, applicant_count=90, ratio=1.5)
        ],
        total_supply=60,
        total_applicants=90,
        aggregate_ratio=1.5,
        sample_size=1,
    )
    card = COMPETITION.model_copy(
        update={"groups": [general, special], "basis": "기준: 일반공급 1순위", "exclusions": []}
    )
    ai = build_answer_input([card], None)
    families = [
        (s.scope, s.supply_family)
        for s in ai.sources
        if s.kind == "competition" and s.id != ai.competition_lead
    ]
    assert families == [
        ("일반공급 1순위", "일반공급"),
        ("일반공급 1순위", "일반공급"),
        ("특별공급 합계", "특별공급"),
        ("특별공급 합계", "특별공급"),
    ]
    # 일반공급과 특별공급을 더한 값(100세대, 290건, 2.90)은 어떤 근거 글에도 없다.
    texts = " ".join(s.text for s in ai.sources)
    assert "100세대" not in texts and "290건" not in texts and "2.90" not in texts

    mixed = AnswerDraft.model_validate(
        {
            "sentences": [
                sentence("세종의 전체 경쟁률은 2.90대 1입니다.", [1, 3]),
            ],
            "missing_info": [],
        }
    )
    assert "ungrounded_number" in validate_draft(mixed, ai)
    unlabeled = AnswerDraft.model_validate(
        {"sentences": [sentence("세종은 5.00대 1과 1.50대 1입니다.", [1, 3])], "missing_info": []}
    )
    assert validate_draft(unlabeled, ai) == ["unlabeled_family_mix"]
    labeled = AnswerDraft.model_validate(
        {
            "sentences": [
                sentence("세종 일반공급 1순위는 5.00대 1, 특별공급 합계는 1.50대 1입니다.", [1, 3])
            ],
            "missing_info": [],
        }
    )
    assert validate_draft(labeled, ai) == []


# --- 화면용 글·부분 JSON ------------------------------------------------------


def test_render_draft_sections_markers_and_missing() -> None:
    text = render_draft(GOOD_DRAFT)
    assert text.startswith("■ 요약\n공고 2025000123의")
    assert "확인하세요. [1]\n" in text
    assert "■ 추가로 필요한 정보\n- 통근 경로를" in text


@pytest.mark.parametrize("ensure_ascii", [False, True])
@pytest.mark.parametrize("chunk", [1, 3, 17])
def test_partial_renderer_is_append_only_and_matches_final(ensure_ascii: bool, chunk: int) -> None:
    raw = json.dumps(GOOD_DRAFT, ensure_ascii=ensure_ascii, indent=None)
    renderer = PartialDraftRenderer()
    streamed = ""
    for i in range(0, len(raw), chunk):
        streamed += renderer.feed(raw[i : i + chunk])
    final = render_draft(json.loads(raw))
    assert final.startswith(streamed)
    assert final.rstrip("\n") == streamed.rstrip("\n")
    assert "\\u" not in streamed  # 끊긴 유니코드 이스케이프를 그대로 내보내지 않는다


def test_partial_renderer_holds_citations_until_sentence_closes() -> None:
    renderer = PartialDraftRenderer()
    shown = renderer.feed(
        '{"sentences":[{"section":"요약","text":"공고를 확인하세요.","citations":[1'
    )
    assert shown.endswith("공고를 확인하세요.")
    assert "[1]" not in shown
    assert renderer.feed("2]}") == ""  # 배열이 닫혔는지 아직 모른다
    assert renderer.feed(',{"section":"요약"') == " [12]\n"


# --- 검증 ----------------------------------------------------------------------


def test_good_draft_passes() -> None:
    assert validate_draft(draft_with(), answer_input()) == []


@pytest.mark.parametrize(
    ("sentences", "code"),
    [
        ([sentence("경쟁률을 확인하세요.", [99])], "unknown_citation"),
        ([sentence("경쟁률은 3.80대 1입니다.", [])], "uncited_number"),
        ([sentence("일반 안내 문장입니다.", [])], "uncited_sentence"),
        ([sentence("종합 경쟁률은 3.83대 1입니다.", [4])], "ungrounded_number"),
        ([sentence("두 공고를 합치면 480세대입니다.", [4])], "ungrounded_number"),
        ([sentence("7쪽 항목을 보면 신청 자격이 있습니다.", [1])], "eligibility_judgment"),
        ([sentence("이 조건이면 당첨 가능성이 높습니다.", [4])], "eligibility_judgment"),
        ([sentence("신청하실 수 있습니다.", [1])], "eligibility_judgment"),
        ([sentence("경쟁률은 3.80대 1이라 유리합니다.", [4])], "eligibility_judgment"),
        ([sentence("경쟁률 근거 [7]을 보세요.", [4])], None),  # 글 안의 [n]도 검사
    ],
)
def test_validation_problems(sentences: list[dict[str, Any]], code: str | None) -> None:
    sentences = [*GOOD_DRAFT["sentences"], *sentences]
    problems = validate_draft(draft_with(sentences=sentences), answer_input())
    if code is None:
        assert problems == []
    else:
        assert code in problems


def test_inline_marker_to_unknown_source_is_rejected() -> None:
    sentences = [*GOOD_DRAFT["sentences"], sentence("근거 [42]를 보세요.", [4])]
    assert "unknown_citation" in validate_draft(draft_with(sentences=sentences), answer_input())


def test_refusing_to_judge_win_chance_is_allowed() -> None:
    assert not is_judgment("경쟁률은 과거 실적이며 당첨 가능성은 판단하지 않습니다.")
    assert not is_judgment("신청 자격 요건을 공고 원문에서 확인하세요.")
    assert is_judgment("당첨 확률이 높아 보입니다.")
    assert is_judgment("자격이 없습니다.")


def test_correction_label_and_missing_info_are_required() -> None:
    no_correction = [s for s in GOOD_DRAFT["sentences"] if "정정" not in s["text"]]
    problems = validate_draft(draft_with(sentences=no_correction), answer_input())
    assert "missing_correction_label" in problems
    assert validate_draft(draft_with(missing_info=[]), answer_input()) == ["missing_info_absent"]


def test_missing_info_numbers_must_come_from_cards() -> None:
    problems = validate_draft(
        draft_with(missing_info=["15년 이내 소득을 알려 주세요."]), answer_input()
    )
    assert problems == ["ungrounded_number"]


def test_fallback_answer_passes_its_own_validation() -> None:
    for cards in (
        [CHECKLIST, COMPETITION, COMMUTE_NEEDS_INFO],
        [CHECKLIST, COMMUTE_OK],
        [NoticeChecklistCard(status=CardStatus.EMPTY, message="근거 없음"), COMPETITION],
    ):
        ai = build_answer_input(cards, AS_OF)
        fb = fallback_answer(ai, "validation_failed", ["ungrounded_number"])
        draft = AnswerDraft.model_validate(
            {"sentences": [s.model_dump() for s in fb.sentences], "missing_info": fb.missing_info}
        )
        assert validate_draft(draft, ai) == [], cards
        assert fb.source == "fallback" and fb.reason == "validation_failed"
        assert fb.problems == ["ungrounded_number"]
        assert "검증" in fb.text or "근거" in fb.text


# --- compose_answer ------------------------------------------------------------


async def test_compose_answer_streams_then_returns_validated_answer() -> None:
    deltas: list[str] = []
    answer = await compose_answer(
        FakeComposer(), answer_input(), timeout_s=1.0, on_delta=deltas.append
    )
    assert answer.source == "llm" and answer.reason is None and answer.model == "fake"
    assert len(deltas) > 3
    assert answer.text.startswith("".join(deltas))
    assert [s.citations for s in answer.sentences][:2] == [[1], [1]]
    assert answer.citations[0].notice_id == "2025000123"
    assert answer.data_as_of == AS_OF


async def test_validation_failure_returns_fallback_not_llm_text() -> None:
    bad = json.loads(json.dumps(GOOD_DRAFT))
    bad["sentences"].append(sentence("일반공급과 특별공급을 합친 경쟁률은 4.20대 1입니다.", [4]))
    deltas: list[str] = []
    answer = await compose_answer(
        FakeComposer(bad), answer_input(), timeout_s=1.0, on_delta=deltas.append
    )
    assert answer.source == "fallback"
    assert answer.reason == "validation_failed"
    assert answer.problems == ["ungrounded_number", "family_combined"]
    assert "4.20" in "".join(deltas)  # 초안으로는 나갔지만
    assert "4.20" not in answer.text  # 최종 답변에는 없다


@pytest.mark.parametrize(
    ("composer", "reason"),
    [
        (FakeComposer(status="refusal", reason="refusal"), "refusal"),
        (
            FakeComposer(status="incomplete", reason="incomplete:max_output_tokens"),
            "incomplete:max_output_tokens",
        ),
        (FakeComposer('{"sentences": [}'), "parse_error"),
        (FakeComposer(error=RuntimeError("boom")), "error:RuntimeError"),
    ],
)
async def test_failures_become_fallback(composer: FakeComposer, reason: str) -> None:
    answer = await compose_answer(composer, answer_input(), timeout_s=1.0)
    assert answer.source == "fallback" and answer.reason == reason
    assert answer.citations  # 대체 답변도 근거 칩을 가진다


async def test_timeout_cancels_composer_and_falls_back() -> None:
    composer = FakeComposer(block=True)
    answer = await compose_answer(composer, answer_input(), timeout_s=0.05)
    assert answer.reason == "timeout"
    assert composer.cancelled


async def test_no_sources_skips_llm() -> None:
    composer = FakeComposer()
    ai = build_answer_input([COMMUTE_NEEDS_INFO], None)
    answer = await compose_answer(composer, ai, timeout_s=1.0)
    assert composer.calls == 0
    assert answer.reason == "no_sources"
    assert answer.missing_info


# --- 비교 기간·조회 기간·제도 변화 안내 -----------------------------------------

ERA = "청약 제도는 해마다 바뀌어 기간이 길수록 다른 기준의 공고가 섞입니다."
WINDOW = (
    "조회 기간: 최근 3년(2023.12.01 이후 공고, 기본값). "
    "'최근 1년'·'2024년 이후'·'전체 기간'처럼 물으면 기간을 바꿀 수 있습니다."
)


def _period_card() -> CompetitionCard:
    from housing_rag.agent.cards import CompetitionGroupItem

    general = CompetitionGroupItem(
        label="일반공급 1순위",
        family="일반공급",
        regions=["세종"],
        compared_notices=[
            ComparedNotice(notice_id="A", supply_count=40, applicant_count=200, ratio=5.0)
        ],
        total_supply=40,
        total_applicants=200,
        aggregate_ratio=5.0,
        sample_size=1,
        period_start=date(2024, 1, 15),
        period_end=date(2024, 1, 15),
        period_label="비교 기간: 2024.01 (공고 1건)",
    )
    special = CompetitionGroupItem(
        label="특별공급 합계",
        family="특별공급",
        family_total=True,
        regions=["세종"],
        compared_notices=[
            ComparedNotice(notice_id="B", supply_count=60, applicant_count=90, ratio=1.5)
        ],
        total_supply=60,
        total_applicants=90,
        aggregate_ratio=1.5,
        sample_size=1,
        period_start=date(2023, 12, 20),
        period_end=date(2026, 10, 20),
        period_label="비교 기간: 2023.12 ~ 2026.10 (공고 1건)",
    )
    return COMPETITION.model_copy(
        update={
            "groups": [general, special],
            "basis": "기준: 일반공급 1순위",
            "exclusions": [],
            "notes": [ERA],
            "period_label": general.period_label,
            "window_label": WINDOW,
        }
    )


def test_competition_sources_carry_period_window_and_era_note() -> None:
    ai = build_answer_input([_period_card()], None)
    by_kind = [(s.id, s.kind, s.scope, s.period_label) for s in ai.sources]
    assert by_kind == [
        (1, "competition", "일반공급 1순위", "비교 기간: 2024.01 (공고 1건)"),
        (2, "competition", "일반공급 1순위", None),  # 공고별 근거
        (3, "competition", "특별공급 합계", "비교 기간: 2023.12 ~ 2026.10 (공고 1건)"),
        (4, "competition", "특별공급 합계", None),
        (5, "competition_note", None, None),  # 조회 기간
        (6, "competition_note", None, None),  # 제도 변화 안내
        (7, "competition", None, None),  # 경쟁률 비교 요약 (범위 이름 없음, 맨 끝)
    ]
    assert "비교 기간: 2024.01 (공고 1건)" in ai.sources[0].text
    assert "비교 기간: 2023.12 ~ 2026.10 (공고 1건)" in ai.sources[2].text
    assert ai.sources[4].text == f"경쟁률 조회 기간 | {WINDOW}"
    assert ai.sources[5].text == f"경쟁률 참고 | {ERA}"
    # 지시문도 경쟁률을 말할 때 비교 기간을 밝히라고 한다
    assert "비교 기간" in ANSWER_INSTRUCTIONS and "같은 문장에 함께 쓴다" in ANSWER_INSTRUCTIONS


@pytest.mark.parametrize(
    ("text", "citations", "ok"),
    [
        ("세종 일반공급 1순위 종합 경쟁률은 5.00대 1입니다.", [1], False),
        ("세종 일반공급 1순위는 비교 기간 2024.01 기준 종합 경쟁률 5.00대 1입니다.", [1], True),
        ("세종 일반공급 1순위는 2024년 1월 공고 기준 경쟁률 5.00대 1입니다.", [1], True),
        # 기간이 여러 달이면 시작·끝을 모두 밝힌다
        ("세종 특별공급 합계는 2023.12부터 경쟁률 1.50대 1입니다.", [3], False),
        ("세종 특별공급 합계는 2023.12 ~ 2026.10 공고의 경쟁률 1.50대 1입니다.", [3], True),
        (
            "세종 특별공급 합계는 2023년 12월부터 2026년 10월까지 경쟁률 1.50대 1입니다.",
            [3],
            True,
        ),
        # 두 범위를 함께 쓰면 각 범위의 기간을 모두 밝힌다
        (
            "세종 일반공급 1순위는 5.00대 1, 특별공급 합계는 2023.12 ~ 2026.10 기준 "
            "1.50대 1입니다.",
            [1, 3],
            False,
        ),
        # 경쟁률이 아닌 수치(공급 세대수)만 말하면 기간을 요구하지 않는다
        ("세종 일반공급 1순위 비교 공고의 총공급은 40세대입니다.", [1], True),
        # 공고별 근거만 인용한 공고 하나의 경쟁률은 범위 비교 기간과 무관하다
        ("공고 A의 일반공급 1순위 경쟁률은 5.00대 1입니다.", [2], True),
    ],
)
def test_ratio_sentence_must_state_compared_period(
    text: str, citations: list[int], ok: bool
) -> None:
    ai = build_answer_input([_period_card()], None)
    draft = AnswerDraft.model_validate(
        {"sentences": [sentence(text, citations)], "missing_info": []}
    )
    problems = validate_draft(draft, ai)
    assert ("missing_period" not in problems) is ok, problems
    if ok:
        assert problems == []


@pytest.mark.parametrize(
    ("sentences", "ok"),
    [
        # 같은 범위 합계 근거를 인용한 앞 문장에 기간을 밝혔으면 통과
        (
            [
                ("세종 특별공급 합계의 비교 기간은 2023.12 ~ 2026.10입니다.", [3]),
                ("이 기간 특별공급 합계 경쟁률은 1.50대 1입니다.", [3]),
            ],
            True,
        ),
        # 다른 범위의 기간만 밝혔으면 실패
        (
            [
                ("세종 특별공급 합계의 비교 기간은 2023.12 ~ 2026.10입니다.", [3]),
                ("세종 일반공급 1순위 경쟁률은 5.00대 1입니다.", [1]),
            ],
            False,
        ),
    ],
)
def test_period_may_be_stated_in_another_sentence_citing_same_source(
    sentences: list[tuple[str, list[int]]], ok: bool
) -> None:
    ai = build_answer_input([_period_card()], None)
    draft = AnswerDraft.model_validate(
        {"sentences": [sentence(t, c) for t, c in sentences], "missing_info": []}
    )
    problems = validate_draft(draft, ai)
    assert (problems == []) is ok, problems
    if not ok:
        assert problems == ["missing_period"]


def test_fallback_with_periods_passes_validation() -> None:
    ai = build_answer_input([_period_card()], AS_OF)
    fb = fallback_answer(ai, "validation_failed", ["missing_period"])
    draft = AnswerDraft.model_validate(
        {"sentences": [s.model_dump() for s in fb.sentences], "missing_info": fb.missing_info}
    )
    assert validate_draft(draft, ai) == []
    assert "비교 기간: 2023.12 ~ 2026.10" in fb.text and ERA in fb.text and WINDOW in fb.text


async def test_llm_answer_without_period_falls_back() -> None:
    ai = build_answer_input([_period_card()], None)
    bad = {
        "sentences": [sentence("세종 일반공급 1순위 경쟁률은 5.00대 1입니다.", [1])],
        "missing_info": [],
    }
    answer = await compose_answer(FakeComposer(bad), ai, timeout_s=1.0)
    assert answer.source == "fallback" and answer.problems == ["missing_period"]


# --- OpenAI 구현 (가짜 AsyncOpenAI) ---------------------------------------------


def ev(type_: str, **fields: Any) -> SimpleNamespace:
    return SimpleNamespace(type=type_, **fields)


def response(status: str = "completed", text: str | None = None, **extra: Any) -> SimpleNamespace:
    content = [SimpleNamespace(type="output_text", text=text)] if text is not None else []
    usage = SimpleNamespace(
        input_tokens=3000,
        output_tokens=700,
        input_tokens_details=SimpleNamespace(cached_tokens=2048, cache_write_tokens=0),
        output_tokens_details=SimpleNamespace(reasoning_tokens=200),
    )
    return SimpleNamespace(
        status=status,
        model="gpt-6.2-sol-2026-11-01",
        usage=usage,
        output=[SimpleNamespace(type="message", phase="final_answer", content=content)],
        **extra,
    )


class FakeStream:
    def __init__(self, events: list[Any], *, block_after: int | None = None) -> None:
        self.events = events
        self.block_after = block_after
        self.closed = False

    def __aiter__(self) -> FakeStream:
        self._i = 0
        return self

    async def __anext__(self) -> Any:
        if self.block_after is not None and self._i >= self.block_after:
            await asyncio.Event().wait()
        if self._i >= len(self.events):
            raise StopAsyncIteration
        self._i += 1
        return self.events[self._i - 1]

    async def close(self) -> None:
        self.closed = True


class FakeResponses:
    def __init__(self, stream: FakeStream | None = None, error: Exception | None = None) -> None:
        self.stream = stream
        self.error = error
        self.requests: list[dict[str, Any]] = []

    async def create(self, **request: Any) -> FakeStream:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        assert self.stream is not None
        return self.stream


def fake_client(**kwargs: Any) -> SimpleNamespace:
    return SimpleNamespace(responses=FakeResponses(**kwargs))


def meter() -> UsageMeter:
    return UsageMeter(PriceTable.load())


def stream_events(raw: str) -> list[Any]:
    half = len(raw) // 2
    return [
        ev("response.created"),
        ev(
            "response.output_item.added",
            item=SimpleNamespace(type="message", id="c1", phase="commentary"),
        ),
        ev("response.output_text.delta", item_id="c1", delta="생각 중"),
        ev(
            "response.output_item.added",
            item=SimpleNamespace(type="message", id="m1", phase="final_answer"),
        ),
        ev("response.output_text.delta", item_id="m1", delta=raw[:half]),
        ev("response.output_text.delta", item_id="m1", delta=raw[half:]),
        ev("response.completed", response=response(text=raw)),
    ]


async def collect(composer: OpenAIAnswerComposer, ai: AnswerInput) -> list[Any]:
    return [e async for e in composer.stream(ai)]


async def test_openai_composer_request_shape_and_events() -> None:
    raw = json.dumps(GOOD_DRAFT, ensure_ascii=False)
    client = fake_client(stream=FakeStream(stream_events(raw)))
    m = meter()
    composer = OpenAIAnswerComposer(client, model="gpt-6.2-sol", meter=m)
    events = await collect(composer, answer_input())

    request = client.responses.requests[0]
    assert request["stream"] is True and request["store"] is False
    developer, user = request["input"]
    # 고정 지시문이 맨 앞(캐시 접두부), 그 끝에 명시적 캐시 지점. 가변 카드 JSON은 뒤.
    assert developer["role"] == "developer"
    assert developer["content"][0]["text"] == ANSWER_INSTRUCTIONS
    assert developer["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert request["prompt_cache_options"] == {"mode": "explicit"}
    assert user["role"] == "user" and "prompt_cache_breakpoint" not in user["content"][0]
    assert "instructions" not in request
    fmt = request["text"]["format"]
    assert fmt["type"] == "json_schema" and fmt["strict"] is True
    assert request["reasoning"] == {"effort": "low"}

    deltas = [e.text for e in events if isinstance(e, DraftDelta)]
    assert "".join(deltas) == raw  # commentary 단계 글은 빠진다
    done = events[-1]
    assert isinstance(done, DraftDone) and done.status == "completed" and done.text == raw
    assert client.responses.stream.closed

    (rec,) = m.records
    assert (rec.operation, rec.ok, rec.input_tokens, rec.cached_tokens) == (
        "answer",
        True,
        3000,
        2048,
    )
    # (3000 - 2048) × 2.00 + 2048 × 0.10 + 700 × 10.00 (USD / 100만 토큰)
    assert rec.cost_usd == pytest.approx((952 * 2.0 + 2048 * 0.1 + 700 * 10.0) / 1e6)


def test_explicit_cache_only_for_supported_models() -> None:
    assert supports_explicit_cache("gpt-6.2-sol") and supports_explicit_cache("gpt-5.6")
    assert not supports_explicit_cache("gpt-5.5") and not supports_explicit_cache("o3")
    composer = OpenAIAnswerComposer(fake_client(), model="gpt-5.5")
    request = composer.request(answer_input())
    assert "prompt_cache_options" not in request
    assert "prompt_cache_breakpoint" not in request["input"][0]["content"][0]


@pytest.mark.parametrize(
    ("final_events", "status", "reason"),
    [
        ([ev("response.refusal.delta", delta="no")], "refusal", "refusal"),
        (
            [
                ev(
                    "response.incomplete",
                    response=response(
                        "incomplete",
                        text='{"sent',
                        incomplete_details=SimpleNamespace(reason="max_output_tokens"),
                    ),
                )
            ],
            "incomplete",
            "incomplete:max_output_tokens",
        ),
        ([ev("error", code="server_error", message="x")], "error", "error:server_error"),
    ],
)
async def test_openai_composer_non_completed(
    final_events: list[Any], status: str, reason: str
) -> None:
    m = meter()
    composer = OpenAIAnswerComposer(
        fake_client(stream=FakeStream(final_events)), model="gpt-6.2-sol", meter=m
    )
    done = (await collect(composer, answer_input()))[-1]
    assert (done.status, done.reason) == (status, reason)
    assert len(m.records) == 1 and not m.records[0].ok


async def test_openai_composer_exception_is_recorded_by_type_only() -> None:
    import httpx
    import openai

    request = httpx.Request("POST", "https://api.openai.com/v1/responses")
    m = meter()
    composer = OpenAIAnswerComposer(
        fake_client(error=openai.APITimeoutError(request=request)), model="gpt-6.2-sol", meter=m
    )
    done = (await collect(composer, answer_input()))[-1]
    assert (done.status, done.reason) == ("error", "timeout")
    assert m.records[0].error_type == "APITimeoutError"


async def test_openai_composer_cancel_closes_stream_and_records() -> None:
    raw = json.dumps(GOOD_DRAFT, ensure_ascii=False)
    stream = FakeStream(stream_events(raw), block_after=5)
    m = meter()
    composer = OpenAIAnswerComposer(fake_client(stream=stream), model="gpt-6.2-sol", meter=m)
    answer = await compose_answer(composer, answer_input(), timeout_s=0.1)
    assert answer.reason == "timeout"
    assert stream.closed
    (rec,) = m.records
    assert rec.error_type == "cancelled" and not rec.ok


def test_build_answer_composer_from_settings() -> None:
    settings = LLMSettings.from_env(
        {"OPENAI_API_KEY": "sk-test", "OPENAI_ANSWER_MODEL": "gpt-6.2-sol"}
    )
    composer = build_answer_composer(settings, client=fake_client(), meter=meter())
    assert composer is not None and composer.model == "gpt-6.2-sol" and composer.explicit_cache
    assert build_answer_composer(settings, env={"ANSWER_PROVIDER": "off"}) is None
    assert build_answer_composer(LLMSettings.from_env({})) is None  # 키 없음 → 답변 없이 카드만
    assert build_answer_composer(None) is None
    tuned = build_answer_composer(
        settings,
        env={"OPENAI_ANSWER_REASONING_EFFORT": "", "ANSWER_PROMPT_CACHE": "implicit"},
        client=fake_client(),
        meter=meter(),
    )
    assert tuned is not None and tuned.reasoning_effort is None and not tuned.explicit_cache
    with pytest.raises(ValueError):
        build_answer_composer(settings, env={"ANSWER_PROVIDER": "anthropic"})
