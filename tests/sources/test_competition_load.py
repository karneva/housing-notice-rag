"""competition_load 보고 문장 (DB 없이)."""

from __future__ import annotations

from datetime import date

from housing_rag.domain import Exclusion, NoticeCounts
from housing_rag.sources import competition_load as cl


def test_summary_lines_are_printable_on_a_cp949_console():
    # Windows 기본 콘솔(cp949)에서 --show 출력이 UnicodeEncodeError로 끝나지 않아야 한다
    report = cl.LoadReconcileReport(
        as_of=date(2026, 12, 5),
        notice_ids=("N1", "N2"),
        sql_counts={
            cl.GENERAL_SCOPE_LABEL: {"N1": NoticeCounts(137, 129)},
            cl.SPECIAL_TOTAL_LABEL: {"N1": NoticeCounts(101, 58)},
            "일반공급 2순위": {},
        },
        exclusions={
            cl.SPECIAL_TOTAL_LABEL: (Exclusion("N2", "접수 건수가 없는 행 1건"),),
            "일반공급 2순위": (Exclusion("N1", "공급 세대수가 없거나 0인 행 3건"),),
        },
        mismatches=["[신혼부부 특별공급] N1: 공급 30 ≠ 원값 35"],
        notes=["N1 일반공급 2순위: 공급 값이 없는 행이 있어 공급 합계 비교 생략"],
        checks=3,
    )
    lines = report.summary_lines(["N1", "N2"])
    text = "\n".join(lines)
    text.encode("cp949")
    assert "  N2: 제외 - 접수 건수가 없는 행 1건" in lines
    assert "  일반공급 2순위: 제외 - 공급 세대수가 없거나 0인 행 3건" in lines
