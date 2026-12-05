"""MCP 출력 계약: 경쟁률 범위(groups)와 통근 후보 이름. MCP SDK 없이 돈다.

- competition_fields는 계열별 범위를 groups로 싣고 basis로 대표 범위를 밝힌다. 참고(notes)에서는
  groups와 같은 수치 문장을 빼고 계열 분리·전환분 안내는 남긴다(에이전트 카드와 같은 규칙).
- 대표 범위에 비교 공고가 없어도 다른 범위에 있으면 ok로 본다.
- commute_option_out은 노선 번호·정류장 이름·방향 표시·요약을 싣는다.
"""

from __future__ import annotations

from datetime import date

from housing_rag.analytics.competition import TRANSFER_NOTE, CompetitionScope, combine_groups
from housing_rag.analytics.tools import CompetitionService, InMemoryCompetitionData
from housing_rag.domain import (
    CommuteOption,
    CompetitionRecord,
    CompetitionResult,
    Exclusion,
    NoticeCounts,
    QueryConditions,
)
from housing_rag.mcp.models import (
    CompetitionOutput,
    commute_option_out,
    competition_fields,
    has_comparable_notices,
)

GENERAL = "일반공급 1순위"
NEWLYWED = "신혼부부 특별공급"


def _rec(notice_id: str, supply_type: str, supply: int, applicants: int) -> CompetitionRecord:
    return CompetitionRecord(
        notice_id, "세종", date(2024, 3, 4), supply_type, "084.0000A", supply, applicants
    )


def test_competition_fields_carry_groups_and_basis() -> None:
    records = [
        _rec("N1", GENERAL, 50, 100),
        _rec("N1", NEWLYWED, 10, 30),
        _rec("N2", GENERAL, 30, 90),
        _rec("N2", NEWLYWED, 20, 40),
    ]
    data = InMemoryCompetitionData(records)
    service = CompetitionService(data, data, today=lambda: date(2026, 1, 1), min_samples=1)
    result = service.compare(QueryConditions(region="세종", wants_competition=True))

    fields = competition_fields(result)
    out = CompetitionOutput(status="ok", data_source="postgres", **fields)  # type: ignore[arg-type]
    assert out.basis == f"기준: {GENERAL}"
    assert [g.label for g in out.groups] == [GENERAL, NEWLYWED]
    general, newlywed = out.groups
    # 일반공급 80/190, 신혼부부 30/70 — 둘을 더한 110/260은 어디에도 없다
    assert (general.total_supply, general.total_applicants) == (80, 190)
    assert (newlywed.total_supply, newlywed.total_applicants) == (30, 70)
    assert general.family == "일반공급" and newlywed.family == "특별공급"
    assert [n.notice_id for n in newlywed.notices] == ["N1", "N2"]
    assert all(x.total_supply != 110 for x in (out, *out.groups))
    assert out.total_supply == 80  # 최상위 = 대표 범위
    assert TRANSFER_NOTE in out.notes
    assert any("한 분모로 합치지 않고" in n for n in out.notes)
    assert not any(n.startswith(f"{NEWLYWED}: ") for n in out.notes)


def _result(
    ids: tuple[str, ...], counts: dict[str, NoticeCounts], **kw: object
) -> CompetitionResult:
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
        exclusions=kw.get("exclusions", ()),  # type: ignore[arg-type]
        sample_size=len(ids),
        per_notice_counts=counts,
    )


def test_has_comparable_notices_looks_at_every_group() -> None:
    excluded = _result((), {}, exclusions=(Exclusion("N9", "접수 건수 없음"),))
    special = _result(("N1",), {"N1": NoticeCounts(10, 30)})
    grouped = combine_groups(
        [
            (CompetitionScope(GENERAL, "일반공급", (GENERAL,)), excluded),
            (CompetitionScope(NEWLYWED, "특별공급", (NEWLYWED,)), special),
        ]
    )
    assert not grouped.included_notice_ids
    assert has_comparable_notices(grouped)
    assert not has_comparable_notices(excluded)
    plain = competition_fields(special)
    assert plain["groups"] == [] and plain["basis"] is None


def test_commute_option_out_shows_route_number_and_stop_names() -> None:
    option = CommuteOption(
        "C-101",
        "SJB293000204",
        "순환",
        "SJB1",
        "SJB2",
        2,
        7,
        "route",
        route_no="B2",
        board_stop_name="한솔동",
        alight_stop_name="정부세종청사북측",
    )
    out = commute_option_out(option)
    assert out.route_no == "B2" and out.direction_label == "순환"
    assert out.summary == "B2번(순환) 한솔동 승차 → 정부세종청사북측 하차, 5정류장"

    plain = commute_option_out(CommuteOption("C-1", "B1", "up", "S-1", "S-2", 1, 3, "route"))
    assert plain.direction_label is None
    assert plain.summary == "노선 B1 S-1 승차 → S-2 하차, 2정류장"

    straight = commute_option_out(
        CommuteOption("C-2", "", "", "", "", 0, 0, "straight_line", distance_m=820.0)
    )
    assert straight.route_id is None and straight.summary == "직선거리 820m (직행 여부 미확인)"
