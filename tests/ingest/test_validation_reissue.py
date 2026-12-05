"""정정 대상 없는 정정공고(정정 반영본)를 공고의 첫 버전으로 받는 검증 규칙.

규칙 (ingest.validation 모듈 설명): 대상이 없는 정정공고는 그 공고의 첫 문서일 때만 통과한다.
- 그 공고에 이미 알려진 문서가 있으면(known_notice_ids) MISSING_CORRECTION_TARGET
- 같은 배치에 같은 공고의 다른 문서가 있으면 MISSING_CORRECTION_TARGET
- known_notice_ids를 주지 않으면(None) 첫 문서인지 모르므로 MISSING_CORRECTION_TARGET
- 대상을 적었는데 찾을 수 없으면 예외 없이 MISSING_CORRECTION_TARGET
"""

from __future__ import annotations

from datetime import date, datetime

import pytest

from housing_rag.domain import BlockKind, Chunk, DocumentKind, SourceDocument
from housing_rag.ingest.validation import IssueCode, is_first_version_reissue, validate_batch


def doc(
    document_id: str,
    kind: DocumentKind = DocumentKind.CORRECTION,
    corrects: str | None = None,
    notice_id: str = "N1",
) -> SourceDocument:
    return SourceDocument(
        notice_id=notice_id,
        document_id=document_id,
        kind=kind,
        source_url="https://example.invalid",
        source_name="청약홈",
        base_date=date(2026, 7, 31),
        collected_at=datetime(2026, 12, 4),
        checksum="c",
        path=f"/snap/{document_id}.pdf",
        corrects_document_id=corrects,
    )


def chunks(document_id: str) -> list[Chunk]:
    return [Chunk(f"{document_id}:p1:0", "N1", document_id, 1, "", BlockKind.TEXT, "", "본문", "h")]


def run(documents: list[SourceDocument], **kwargs):  # noqa: ANN003, ANN201
    return validate_batch(
        documents,
        {d.document_id: chunks(d.document_id) for d in documents},
        {d.document_id: [] for d in documents},
        **kwargs,
    )


REISSUE = doc("reissue")


def test_reissue_as_first_document_of_notice_passes() -> None:
    report = run([REISSUE], known_notice_ids=set())
    assert report.passed, report.issues


def test_reissue_passes_when_only_other_notices_are_known() -> None:
    other = doc("other-orig", DocumentKind.ORIGINAL, notice_id="N2")
    report = run([REISSUE, other], known_notice_ids={"N3"})
    assert report.passed, report.issues


def test_reissue_for_notice_with_known_documents_fails() -> None:
    report = run([REISSUE], known_notice_ids={"N1"})
    assert [(i.code, i.document_id) for i in report.issues] == [
        (IssueCode.MISSING_CORRECTION_TARGET, "reissue")
    ]
    assert "공고 N1에 다른 문서가 있어" in report.issues[0].message


def test_reissue_with_another_document_of_same_notice_in_batch_fails() -> None:
    original = doc("orig", DocumentKind.ORIGINAL)
    report = run([original, REISSUE], known_notice_ids=set())
    assert [(i.code, i.document_id) for i in report.issues] == [
        (IssueCode.MISSING_CORRECTION_TARGET, "reissue")
    ]


def test_two_reissues_of_same_notice_both_fail() -> None:
    report = run([REISSUE, doc("reissue-2")], known_notice_ids=set())
    assert [i.document_id for i in report.issues] == ["reissue", "reissue-2"]
    assert report.codes() == {IssueCode.MISSING_CORRECTION_TARGET}


def test_reissue_without_known_notice_information_fails() -> None:
    """known_notice_ids를 빠뜨려도 규칙이 느슨해지지 않는다."""
    report = run([REISSUE])
    assert report.codes() == {IssueCode.MISSING_CORRECTION_TARGET}
    assert "확인할 수 없어" in report.issues[0].message


def test_correction_with_unknown_target_still_fails_even_for_new_notice() -> None:
    report = run([doc("corr", corrects="nope")], known_notice_ids=set())
    assert report.codes() == {IssueCode.MISSING_CORRECTION_TARGET}
    assert "nope" in report.issues[0].message


def test_later_correction_targeting_reissue_passes() -> None:
    later = doc("corr-2", corrects="reissue")
    report = run([later], known_document_ids={"reissue"}, known_notice_ids={"N1"})
    assert report.passed


@pytest.mark.parametrize(
    ("document", "batch", "known", "expected"),
    [
        (REISSUE, [REISSUE], set(), True),
        (REISSUE, [REISSUE], {"N1"}, False),
        (REISSUE, [REISSUE, doc("orig", DocumentKind.ORIGINAL)], set(), False),
        (doc("orig", DocumentKind.ORIGINAL), [], set(), False),  # 원공고는 해당 없음
        (doc("corr", corrects="orig"), [], set(), False),  # 대상이 있는 정정공고도 해당 없음
    ],
)
def test_is_first_version_reissue(
    document: SourceDocument, batch: list[SourceDocument], known: set[str], expected: bool
) -> None:
    assert is_first_version_reissue(document, batch, known) is expected
