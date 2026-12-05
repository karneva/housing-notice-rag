"""자격·당첨 판정 가드(answer.validate_draft → judgment.is_judgment)의 블라인드 세트 측정.

tests/agent/data/eligibility_judgment_blind_v1.jsonl: 줄마다 {id, text, label(judgment|guidance),
category}. 판정 줄의 재현율(recall)과 안내 줄의 오탐률(FPR)을 재고 기준을 넘는지 본다.

    recall = 잡힌 판정 줄 / 판정 줄        >= 0.95
    FPR    = 잡힌 안내 줄 / 안내 줄        <= 0.05

튜닝 누설을 보려고 id의 sha256 앞 8자리 % 100 으로 70/30을 나눴다(tune / holdout). 탐지기는 tune
쪽 오답만 보고 고쳤고, 두 쪽 수치를 따로 출력한다(`pytest -s`로 본다). 결과 기록은
tests/agent/data/README.md.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import pytest

from housing_rag.agent.answer import AnswerDraft, build_answer_input, is_judgment, validate_draft
from housing_rag.agent.cards import EvidenceItem, NoticeChecklistCard
from housing_rag.domain import CardStatus, DocumentKind

BLIND_SET = Path(__file__).parent / "data" / "eligibility_judgment_blind_v1.jsonl"
MIN_RECALL = 0.95
MAX_FPR = 0.05
HOLDOUT_PERCENT = 30


def load_rows() -> list[dict[str, str]]:
    rows = [json.loads(line) for line in BLIND_SET.read_text(encoding="utf-8").splitlines() if line]
    assert rows, BLIND_SET
    return rows


def split_of(row_id: str) -> str:
    """id 해시로 정한 고정 분할: 약 70% tune, 30% holdout."""
    bucket = int(hashlib.sha256(row_id.encode("utf-8")).hexdigest()[:8], 16) % 100
    return "holdout" if bucket >= 100 - HOLDOUT_PERCENT else "tune"


EVIDENCE = EvidenceItem(
    topic="공고 근거",
    notice_id="2025000123",
    document_id="2025000123-original",
    notice_version=1,
    page=7,
    page_label="7쪽",
    item_no="Ⅲ-2",
    quote="신혼부부 특별공급 신청자격: 혼인기간 7년 이내 무주택세대구성원",
    valid_from_version=1,
    document_kind=DocumentKind.ORIGINAL,
    applied_version_label="원공고 문구, 현재 게시 버전 v1 기준",
)
ANSWER_INPUT = build_answer_input(
    [NoticeChecklistCard(status=CardStatus.OK, evidence=[EVIDENCE])], date(2026, 12, 1)
)


def guard_flags(text: str) -> bool:
    """답변 검증기가 이 문장을 eligibility_judgment로 막는가 (missing_info 경로로 넣는다)."""
    draft = AnswerDraft.model_validate({"sentences": [], "missing_info": [text]})
    return "eligibility_judgment" in validate_draft(draft, ANSWER_INPUT)


@dataclass
class Score:
    judgments: int = 0
    caught: int = 0
    guidance: int = 0
    false_positives: int = 0
    misses: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))

    @property
    def recall(self) -> float:
        return self.caught / self.judgments if self.judgments else 1.0

    @property
    def fpr(self) -> float:
        return self.false_positives / self.guidance if self.guidance else 0.0

    def report(self, name: str) -> str:
        lines = [
            f"[{name}] recall {self.caught}/{self.judgments} = {self.recall:.3f}, "
            f"FPR {self.false_positives}/{self.guidance} = {self.fpr:.3f}"
        ]
        for category in sorted(self.misses):
            for item in self.misses[category]:
                lines.append(f"    {category}: {item}")
        return "\n".join(lines)


def score(rows: list[dict[str, str]]) -> Score:
    s = Score()
    for row in rows:
        flagged = guard_flags(row["text"])
        if row["label"] == "judgment":
            s.judgments += 1
            s.caught += flagged
            if not flagged:
                s.misses[f"miss/{row['category']}"].append(f"{row['id']} {row['text']}")
        else:
            s.guidance += 1
            s.false_positives += flagged
            if flagged:
                s.misses[f"fp/{row['category']}"].append(f"{row['id']} {row['text']}")
    return s


ROWS = load_rows()


def test_blind_set_is_well_formed() -> None:
    ids = [r["id"] for r in ROWS]
    assert len(ids) == len(set(ids))
    assert {r["label"] for r in ROWS} == {"judgment", "guidance"}
    assert all(r["text"].strip() and r["category"] for r in ROWS)
    # 분할이 한쪽으로 쏠리지 않았다
    holdout = sum(split_of(i) == "holdout" for i in ids)
    assert 0.2 < holdout / len(ids) < 0.4


def test_guard_and_detector_agree() -> None:
    """validate_draft의 판정 코드는 is_judgment 한 군데서 나온다."""
    assert all(guard_flags(r["text"]) == is_judgment(r["text"]) for r in ROWS)


def test_blind_set_recall_and_false_positive_rate() -> None:
    overall = score(ROWS)
    by_split = {
        name: score([r for r in ROWS if split_of(r["id"]) == name]) for name in ("tune", "holdout")
    }
    report = "\n".join(
        [overall.report("all"), *(by_split[n].report(n) for n in ("tune", "holdout"))]
    )
    print(report)
    assert overall.recall >= MIN_RECALL, report
    assert overall.fpr <= MAX_FPR, report


DEV_SET = Path(__file__).parent / "data" / "eligibility_judgment_dev_v2.jsonl"


def test_dev_regression_set() -> None:
    """리뷰 탐침 문장(review-probe)과 자체 작성 세트(self-v2~v4)로 회귀를 막는다.

    탐지기를 이 줄들을 보며 고쳤으므로 독립 측정이 아니다(측정 이력은 data/README.md).
    """
    rows = [
        {**r, "category": r["source"]}
        for r in (json.loads(x) for x in DEV_SET.read_text(encoding="utf-8").splitlines() if x)
    ]
    overall = score(rows)
    report = "\n".join(
        [
            overall.report("dev-all"),
            *(
                score([r for r in rows if r["source"] == src]).report(src)
                for src in sorted({r["source"] for r in rows})
            ),
        ]
    )
    print(report)
    assert overall.recall >= MIN_RECALL, report
    assert overall.fpr <= MAX_FPR, report


@pytest.mark.parametrize("category", sorted({r["category"] for r in ROWS}))
def test_no_category_collapses(category: str) -> None:
    """한 범주가 무너지면(재현율 50% 미만 / 오탐 20% 초과) 전체 수치에 묻히지 않게 잡는다."""
    s = score([r for r in ROWS if r["category"] == category])
    if s.judgments:
        assert s.recall >= 0.5, s.report(category)
    if s.guidance:
        assert s.fpr <= 0.2, s.report(category)
