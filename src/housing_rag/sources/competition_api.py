"""청약홈 청약접수 경쟁률·특별공급 신청현황 수집 (공공데이터포털 15098905).

서비스: https://api.odcloud.kr/api/ApplyhomeInfoCmpetRtSvc/v1/
- getAPTLttotPblancCmpet  APT 일반공급 경쟁률 (주택형 × 순위 × 거주지역 한 행)
- getAPTSpsplyReqstStus   APT 특별공급 신청현황 (주택형 한 행, 유형별 열)

HOUSE_MANAGE_NO(주택관리번호)는 청약홈 공고번호와 같아서 수집한 공고(manifest의 notice_id)와
그대로 조인된다. 지역·공고일은 이 API에 없으므로 manifest(또는 주입한 조회 함수)에서 가져오고,
없는 공고는 지어내지 않고 보고한다.

원값 스냅샷: data/raw/competition/{general,special}/{notice/<번호>,all}/<수집시각>.json
(fetched_at, 요청 조건(인증키 제외), 응답 건수, 원본 행 그대로). 교차 검증은 이 파일을 다시
읽어 계산한다. 일반공급·특별공급은 한 묶음이다: 둘 다 받은 뒤에 같은 fetched_at(같은 파일
이름)으로 함께 쓰고, --from-snapshots는 이름이 같은 짝만 읽는다(한쪽만 새로 받은 섞인 묶음을
적재하지 않는다).

매핑 규칙 (필드 뜻은 OpenAPI 명세의 설명을 따른다)

일반공급 (getAPTLttotPblancCmpet)
- 한 (주택형, 순위)에 거주지역 행이 여러 개다: RESIDE_SECD 01 해당지역, 02 기타지역,
  03 기타경기(명세 기준. 2026-12-04 전체 56,540행 중 03은 1,766행).
- SUPLY_HSHLDCO(공급세대수)는 같은 (주택형, 순위)의 거주지역 행마다 **반복**된다. 그래서
  공급은 (주택형, 순위)당 한 번만 세고, 접수(REQ_CNT, 문자열)는 거주지역 행을 모두 더한다.
  거주지역 행끼리 공급이 다르면 하나를 고르지 않고 supply_count=None으로 두고 보고한다
  (경쟁률 집계가 그 공고를 '공급 세대수 없음'으로 제외한다). 2026-12-04 전수 확인 결과 그런
  행은 없었다.
- 순위 1 → '일반공급 1순위', 2 → '일반공급 2순위' (supply_types 별칭표의 표준명).
- **2순위 공급은 API에 없다.** 2순위 행의 SUPLY_HSHLDCO는 1순위 행과 같은 값(그 주택형의
  일반공급 세대수)이다. 실제 2순위 물량은 1순위가 채우고 남은 세대(대개 0이나 소수)라서 이 값을
  분모로 쓰면 '2순위 경쟁률'이 틀린 단위로 계산된다(예: 2026000323은 240세대에 접수 0 → 0.00).
  그래서 2순위 레코드는 supply_count=None으로 적재하고 접수만 남긴다. 경쟁률 집계는 그 공고를
  '공급 세대수 없음'으로 제외한다. 원값은 스냅샷에 그대로 있다. 2순위 카드를 보일지(남은 물량을
  다른 출처에서 구할지)는 사람이 정한다. 기본 대상에서도 2순위는 빠진다
  (supply_types.DEFAULT_RESIDUAL_TYPES).
- **일반공급 SUPLY_HSHLDCO에는 특별공급 미달분에서 전환된 세대가 들어갈 수 있다.**
  2022000696 공고문 공급표: 일반공급 65/14/10(계 89), 특별공급 36/31/34(계 101), 총 190.
  API 일반공급은 65/33/39(계 137)로 065 두 주택형이 19·29세대 늘었다(특별공급 미달분 전환).
  2026000323은 공고문 일반공급 240과 API가 같다. 그래서 1순위 레코드의 공급은 '1순위 접수가
  실제로 경쟁한 세대수'로 맞다. 일반공급과 특별공급은 어떤 집계에서도 한 분모로 합치지 않는다
  (analytics 규칙, 옵션 (a)). 그래서 전환분이 두 번 세어질 일은 없고 값도 바꾸지 않는다.
  특별공급 배정보다 접수가 적은 공고에는 안내(MappedSnapshots.notes, 문제 아님)만 남긴다:
  '일반공급 세대수에는 특별공급 잔여 전환분이 포함될 수 있음'. 공고문 일반공급 세대수와
  API 값이 다를 때 이유를 알려 주는 용도다.
- 같은 (주택형, 순위)에 같은 거주코드가 두 번 나오거나, 명세에 없는 거주코드가 있거나,
  REQ_CNT가 숫자가 아니면 접수를 None으로 두고 보고한다(두 번 세거나 합계 행을 더할 위험).
- CMPET_RATE(경쟁률 원값, '-' 가능)는 쓰지 않는다. 해당지역 경쟁률은 해당지역 배정 물량
  기준이라 공급 전체 기준 경쟁률과 다르다. 원값은 스냅샷에 남는다.

특별공급 (getAPTSpsplyReqstStus) — 주택형 한 행에서 유형마다 레코드 하나
- 공급 = 그 유형의 *_HSHLDCO(배정세대수), 접수 = 그 유형의 지역별 접수건수 합.
  지역 접두어: CRSPAREA_ 해당지역, CTPRVN_ 기타경기, ETC_AREA_ 기타지역 (명세 설명).
  노부모 접수 열의 약어는 OPS다(공급 열은 OLD_PARNTS_SUPORT_HSHLDCO).
- 기관추천: 공급 INSTT_RECOMEND_HSHLDCO, 접수 INSTT_RECOMEND_DCSN_CNT(명세: '기관추천
  접수건수'). INSTT_RECOMEND_PREPAR_CNT('기관추천 예비자 접수건수')는 배정세대를 두고 경쟁하는
  접수가 아니라 예비 순번 접수라 접수에서 뺀다(전수 확인: DCSN이 배정세대수를 넘는 행 없음).
- 이전기관: 공급 TRANSR_INSTT_ENFSN_HSHLDCO, 접수 TRANSR_INSTT_ENFSN_CNT (지역 구분 없음).
- 배정세대수와 접수가 모두 0인 유형은 레코드를 만들지 않는다(그 주택형에 그 유형 공급이
  없음). 합계에 영향이 없다. 배정 0인데 접수가 있거나 접수 값이 오류면 공급 0으로 레코드를
  만들고 보고한다(집계가 그 공고를 제외한다). 일반공급도 같은 규칙이다.
- 같은 (공고, 주택형) 행이 두 번 오는 등 같은 키의 레코드가 여러 개 생기면 하나로 합치고
  공급·접수를 None으로 둔다(어느 행을 믿을지 고르지 않는다). 보고한다.
- SPSPLY_HSHLDCO(특별공급 공급세대수)와 유형별 배정세대수 합이 다르면 보고한다.
- 명세에 없는 *_HSHLDCO / *_CNT 열이 생기면 보고하고, 배정이 있으면 표준명이 아닌 이름
  ('미확인 특별공급 항목 <열>')으로 레코드를 만든다. 별칭표에 없는 이름이라 집계가 그 공고를
  '매핑 불가'로 제외한다 (새 유형을 조용히 빠뜨리지 않는다).
- SUBSCRPT_RESULT_NM(청약결과)이 '청약접수 종료'가 아니면 접수가 확정되지 않은 것으로 보고
  접수를 None으로 두고 보고한다.

CLI
    python -m housing_rag.sources.competition_api --notices-from data/raw/applyhome/manifest.jsonl
    python -m housing_rag.sources.competition_api \
        --notices-from data/raw/applyhome-national/list-snapshot-202512-202612.jsonl \
        --since 2025-12-05 --until 2026-12-05   # 공고일 범위(양 끝 포함)의 공고만
    python -m housing_rag.sources.competition_api --all
    ... --load            # Postgres competition_records에 적재하고 교차 검증
    ... --from-snapshots  # API를 부르지 않고 저장된 최신 스냅샷 짝으로 (적재 재실행용)
    --notices-from·--manifest는 collect_applyhome의 manifest.jsonl(notice_id)과 청약홈 목록
    스냅샷 list-snapshot-*.jsonl(house_manage_no) 둘 다 읽는다(region·notice_date 필드는 같다).
    --since/--until을 주면 공고일(그 메타의 notice_date)이 범위 안인 공고만 조회·적재한다.
    공고일을 모르는 공고는 범위를 판단할 수 없어 빼고 보고한다.
    종료 코드: 0 성공, 1 교차 검증 불일치(적재 취소), 2 적재 불가(테이블·스키마·키 중복),
    3 API 오류
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from housing_rag.domain import CompetitionRecord
from housing_rag.sources.odcloud import OdcloudClient, OdcloudError

SERVICE_PATH = "ApplyhomeInfoCmpetRtSvc/v1/"
GENERAL_ENDPOINT = SERVICE_PATH + "getAPTLttotPblancCmpet"
SPECIAL_ENDPOINT = SERVICE_PATH + "getAPTSpsplyReqstStus"
GENERAL = "general"
SPECIAL = "special"
ENDPOINTS: Mapping[str, str] = {GENERAL: GENERAL_ENDPOINT, SPECIAL: SPECIAL_ENDPOINT}

DEFAULT_RAW_DIR = Path("data/raw/competition")
DEFAULT_MANIFEST = Path("data/raw/applyhome/manifest.jsonl")
AGGREGATION_UNIT = "housing_type"

# ---------------------------------------------------------------------------
# 매핑 표 (명세의 필드 설명 기준)
# ---------------------------------------------------------------------------

GENERAL_RANK_TYPES: Mapping[int, str] = {1: "일반공급 1순위", 2: "일반공급 2순위"}
# SUPLY_HSHLDCO가 그 순위의 물량이 아닌 순위 (2순위: 1순위 남은 세대, API에 없음) → 공급 None
RANKS_WITHOUT_SUPPLY: frozenset[int] = frozenset({2})
RESIDE_CODES: Mapping[str, str] = {"01": "해당지역", "02": "기타지역", "03": "기타경기"}

SPECIAL_AREA_PREFIXES: Mapping[str, str] = {
    "CRSPAREA_": "해당지역",
    "CTPRVN_": "기타경기",
    "ETC_AREA_": "기타지역",
}
SPECIAL_CLOSED_RESULT = "청약접수 종료"


@dataclass(frozen=True)
class SpecialType:
    supply_type: str  # supply_types 별칭표의 표준명
    supply_field: str  # 배정세대수
    applicant_fields: tuple[str, ...]  # 더해서 접수 건수가 되는 열


def _area_fields(code: str) -> tuple[str, ...]:
    return tuple(f"{prefix}{code}_CNT" for prefix in SPECIAL_AREA_PREFIXES)


SPECIAL_TYPES: tuple[SpecialType, ...] = (
    SpecialType("다자녀가구 특별공급", "MNYCH_HSHLDCO", _area_fields("MNYCH")),
    SpecialType("신혼부부 특별공급", "NWWDS_NMTW_HSHLDCO", _area_fields("NWWDS_NMTW")),
    SpecialType("생애최초 특별공급", "LFE_FRST_HSHLDCO", _area_fields("LFE_FRST")),
    SpecialType("청년 특별공급", "YGMN_HSHLDCO", _area_fields("YGMN")),
    SpecialType("노부모부양 특별공급", "OLD_PARNTS_SUPORT_HSHLDCO", _area_fields("OPS")),
    SpecialType("신생아 특별공급", "NWBB_NWBBSHR_HSHLDCO", _area_fields("NWBB_NWBBSHR")),
    SpecialType("기관추천 특별공급", "INSTT_RECOMEND_HSHLDCO", ("INSTT_RECOMEND_DCSN_CNT",)),
    SpecialType("이전기관 특별공급", "TRANSR_INSTT_ENFSN_HSHLDCO", ("TRANSR_INSTT_ENFSN_CNT",)),
)
SPECIAL_TOTAL_FIELD = "SPSPLY_HSHLDCO"
# 알고 있지만 접수에 넣지 않는 열 (이유는 모듈 설명)
SPECIAL_EXCLUDED_FIELDS: Mapping[str, str] = {
    "INSTT_RECOMEND_PREPAR_CNT": "기관추천 예비자 접수건수: 배정세대를 두고 경쟁하는 접수가 아님",
}
_SPECIAL_KNOWN_FIELDS = frozenset(
    {SPECIAL_TOTAL_FIELD, *SPECIAL_EXCLUDED_FIELDS}
    | {t.supply_field for t in SPECIAL_TYPES}
    | {f for t in SPECIAL_TYPES for f in t.applicant_fields}
)
UNKNOWN_SPECIAL_PREFIX = "미확인 특별공급 항목 "

_NOTICE_ID_RE = re.compile(r"[0-9A-Za-z_-]{1,40}")

# ---------------------------------------------------------------------------
# 매핑 결과 타입
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TypeCount:
    """(공고, 공급 유형, 주택형) 한 줄. 지역·공고일을 붙이면 CompetitionRecord가 된다."""

    notice_id: str
    supply_type: str
    housing_type: str
    supply_count: int | None
    applicant_count: int | None


# map_rows 안내(notes) 종류. 문제가 아니라 공고문과 API 값이 다를 수 있는 이유를 알린다.
NOTE_GENERAL_INCLUDES_CONVERSION = "general_includes_special_conversion"


@dataclass(frozen=True)
class MappingIssue:
    notice_id: str
    kind: str  # 예: 'supply_differs', 'bad_count', 'unknown_reside_code'
    detail: str

    def __str__(self) -> str:
        return f"{self.notice_id}: [{self.kind}] {self.detail}"


@dataclass(frozen=True)
class NoticeMeta:
    region: str
    notice_date: date


NoticeMetaLookup = Callable[[str], NoticeMeta | None]


def parse_count(value: Any) -> int | None:
    """API 건수 값 → 0 이상의 정수. 숫자가 아니면 None ('-', 빈 값, 음수, bool)."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if text.isdigit():
            return int(text)
    return None


def _notice_id(row: Mapping[str, Any]) -> str:
    return str(row.get("HOUSE_MANAGE_NO") or "").strip()


# ---------------------------------------------------------------------------
# 일반공급
# ---------------------------------------------------------------------------


def general_counts(
    rows: Iterable[Mapping[str, Any]],
) -> tuple[list[TypeCount], list[MappingIssue]]:
    """일반공급 원값 행 → (공고, 순위, 주택형) 단위 공급·접수."""
    groups: dict[tuple[str, str, Any], list[Mapping[str, Any]]] = {}
    issues: list[MappingIssue] = []
    for row in rows:
        nid = _notice_id(row)
        if not nid:
            issues.append(MappingIssue("?", "missing_notice_id", f"주택관리번호 없음: {row!r}"))
            continue
        key = (nid, str(row.get("HOUSE_TY") or "").strip(), row.get("SUBSCRPT_RANK_CODE"))
        groups.setdefault(key, []).append(row)

    counts: list[TypeCount] = []
    for (nid, housing_type, rank_raw), members in groups.items():
        where = f"주택형 {housing_type!r} 순위 {rank_raw!r}"
        rank = parse_count(rank_raw)
        supply_type = GENERAL_RANK_TYPES.get(rank) if rank is not None else None
        if supply_type is None:
            # 표준명이 아닌 이름으로 남긴다 → 집계가 '매핑 불가'로 공고를 제외한다
            supply_type = f"일반공급 {rank_raw}순위"
            issues.append(MappingIssue(nid, "unknown_rank", f"{where}: 명세에 없는 순위"))

        supplies = [parse_count(r.get("SUPLY_HSHLDCO")) for r in members]
        supply: int | None
        if None in supplies:
            supply = None
            issues.append(MappingIssue(nid, "bad_supply", f"{where}: 공급세대수 값 오류"))
        elif len(set(supplies)) > 1:
            supply = None
            detail = ", ".join(f"{r.get('RESIDE_SECD')}={r.get('SUPLY_HSHLDCO')}" for r in members)
            issues.append(
                MappingIssue(
                    nid, "supply_differs", f"{where}: 거주지역 행마다 공급이 다름 ({detail})"
                )
            )
        else:
            supply = supplies[0]

        codes = [str(r.get("RESIDE_SECD") or "").strip() for r in members]
        applicants: int | None = 0
        unknown = sorted({c for c in codes if c not in RESIDE_CODES})
        if unknown:
            applicants = None
            issues.append(
                MappingIssue(nid, "unknown_reside_code", f"{where}: 명세에 없는 거주코드 {unknown}")
            )
        if len(set(codes)) != len(codes):
            applicants = None
            issues.append(
                MappingIssue(nid, "duplicate_reside_row", f"{where}: 거주코드 중복 {codes}")
            )
        if applicants is not None:
            values = [parse_count(r.get("REQ_CNT")) for r in members]
            if None in values:
                applicants = None
                issues.append(MappingIssue(nid, "bad_count", f"{where}: 접수건수 값 오류"))
            else:
                applicants = sum(v for v in values if v is not None)

        if supply == 0 and applicants == 0:
            continue  # 공급 없음
        if supply == 0:
            state = "접수 있음" if applicants else "접수 값 오류"
            issues.append(
                MappingIssue(nid, "applicants_without_supply", f"{where}: 공급 0, {state}")
            )
        if rank in RANKS_WITHOUT_SUPPLY:
            supply = None  # 2순위 물량은 API에 없다 (모듈 설명)
        counts.append(TypeCount(nid, supply_type, housing_type, supply, applicants))
    return merge_duplicate_counts(counts, issues)


def merge_duplicate_counts(
    counts: Sequence[TypeCount], issues: list[MappingIssue]
) -> tuple[list[TypeCount], list[MappingIssue]]:
    """같은 (공고, 유형, 주택형) 키가 여러 개면 하나로 합치고 공급·접수를 None으로 둔다."""
    groups: dict[tuple[str, str, str], list[TypeCount]] = {}
    for c in counts:
        groups.setdefault((c.notice_id, c.supply_type, c.housing_type), []).append(c)
    merged: list[TypeCount] = []
    for (nid, supply_type, housing_type), members in groups.items():
        if len(members) == 1:
            merged.append(members[0])
            continue
        issues.append(
            MappingIssue(
                nid,
                "duplicate_record",
                f"{supply_type} 주택형 {housing_type!r}: 같은 키 레코드 {len(members)}개 "
                "(공급·접수 None)",
            )
        )
        merged.append(TypeCount(nid, supply_type, housing_type, None, None))
    return merged, issues


# ---------------------------------------------------------------------------
# 특별공급
# ---------------------------------------------------------------------------


def special_counts(
    rows: Iterable[Mapping[str, Any]],
) -> tuple[list[TypeCount], list[MappingIssue]]:
    """특별공급 원값 행 → (공고, 유형, 주택형) 단위 공급·접수."""
    counts: list[TypeCount] = []
    issues: list[MappingIssue] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        nid = _notice_id(row)
        if not nid:
            issues.append(MappingIssue("?", "missing_notice_id", f"주택관리번호 없음: {row!r}"))
            continue
        housing_type = str(row.get("HOUSE_TY") or "").strip()
        where = f"특별공급 주택형 {housing_type!r}"
        if (nid, housing_type) in seen:
            issues.append(
                MappingIssue(nid, "duplicate_special_row", f"{where}: 같은 주택형 행 중복")
            )
        seen.add((nid, housing_type))

        closed = True
        if "SUBSCRPT_RESULT_NM" in row and row["SUBSCRPT_RESULT_NM"] != SPECIAL_CLOSED_RESULT:
            closed = False
            issues.append(
                MappingIssue(
                    nid,
                    "not_closed",
                    f"{where}: 청약결과 {row['SUBSCRPT_RESULT_NM']!r} (접수 미확정, 접수 None)",
                )
            )

        allotted_sum = 0
        for spec in SPECIAL_TYPES:
            supply = parse_count(row.get(spec.supply_field))
            values = [parse_count(row.get(f)) for f in spec.applicant_fields]
            applicants = None if None in values else sum(v for v in values if v is not None)
            if supply is None:
                issues.append(
                    MappingIssue(
                        nid, "bad_supply", f"{where} {spec.supply_type}: 배정세대수 값 오류"
                    )
                )
            else:
                allotted_sum += supply
            if applicants is None:
                issues.append(
                    MappingIssue(nid, "bad_count", f"{where} {spec.supply_type}: 접수건수 값 오류")
                )
            if supply == 0 and applicants == 0:
                continue  # 그 주택형에 이 유형 공급 없음
            if supply == 0:
                issues.append(
                    MappingIssue(
                        nid,
                        "applicants_without_supply",
                        f"{where} {spec.supply_type}: 배정 0, 접수 있음",
                    )
                )
            counts.append(
                TypeCount(
                    nid,
                    spec.supply_type,
                    housing_type,
                    supply,
                    applicants if closed else None,
                )
            )

        for key in sorted(row):
            if key in _SPECIAL_KNOWN_FIELDS or not key.endswith(("_HSHLDCO", "_CNT")):
                continue
            issues.append(MappingIssue(nid, "unknown_field", f"{where}: 명세에 없는 열 {key}"))
            value = parse_count(row.get(key))
            if key.endswith("_HSHLDCO") and value:
                allotted_sum += value
                counts.append(
                    TypeCount(nid, UNKNOWN_SPECIAL_PREFIX + key, housing_type, value, None)
                )

        total = parse_count(row.get(SPECIAL_TOTAL_FIELD))
        if total is not None and total != allotted_sum:
            issues.append(
                MappingIssue(
                    nid,
                    "special_total_mismatch",
                    f"{where}: 특별공급 공급세대수 {total} ≠ 유형별 배정 합 {allotted_sum}",
                )
            )
    return merge_duplicate_counts(counts, issues)


def special_shortfall(special_rows: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """공고 → 유형별 (배정 - 접수)의 양수 합. 특별공급 잔여 세대의 대략적인 추정.

    잔여분은 일반공급으로 전환될 수 있고, 그러면 일반공급 SUPLY_HSHLDCO가 공고문보다 크다(모듈
    설명). 안내 문구(map_rows의 notes)에만 쓴다. 일반·특별은 합산하지 않으므로 경쟁률 값에는
    영향이 없다. 접수는 자격 심사 전 건수라 실제 잔여는 이보다 클 수도, 유형 간 재배정으로
    작을 수도 있다.
    """
    result: dict[str, int] = {}
    for row in special_rows:
        nid = _notice_id(row)
        for spec in SPECIAL_TYPES:
            supply = parse_count(row.get(spec.supply_field))
            values = [parse_count(row.get(f)) for f in spec.applicant_fields]
            if supply is None or None in values:
                continue
            gap = supply - sum(v for v in values if v is not None)
            if gap > 0:
                result[nid] = result.get(nid, 0) + gap
    return result


# ---------------------------------------------------------------------------
# 지역·공고일 붙이기
# ---------------------------------------------------------------------------


@dataclass
class RecordBuild:
    records: list[CompetitionRecord] = field(default_factory=list)
    missing_meta: list[str] = field(default_factory=list)  # 지역·공고일이 없어 뺀 공고


def to_records(counts: Iterable[TypeCount], lookup: NoticeMetaLookup) -> RecordBuild:
    """TypeCount에 지역·공고일을 붙인다. 정보가 없는 공고는 빼고 missing_meta에 적는다."""
    build = RecordBuild()
    missing: set[str] = set()
    for c in counts:
        meta = lookup(c.notice_id)
        if meta is None:
            missing.add(c.notice_id)
            continue
        build.records.append(
            CompetitionRecord(
                notice_id=c.notice_id,
                region=meta.region,
                notice_date=meta.notice_date,
                supply_type=c.supply_type,
                housing_type=c.housing_type,
                supply_count=c.supply_count,
                applicant_count=c.applicant_count,
                aggregation_unit=AGGREGATION_UNIT,
            )
        )
    build.missing_meta = sorted(missing)
    return build


def _manifest_notice_id(item: Mapping[str, Any]) -> str:
    """manifest 줄(notice_id) 또는 청약홈 목록 스냅샷 줄(house_manage_no)의 공고 번호."""
    return str(item.get("notice_id") or item.get("house_manage_no") or "").strip()


def load_notice_meta(manifest_path: Path) -> tuple[dict[str, NoticeMeta], list[str]]:
    """manifest.jsonl의 notice_id → (region, notice_date). 두 번째 값은 문제 목록.

    collect_applyhome.ManifestRecord의 region·notice_date 필드를 쓴다(필요한 필드만 읽어 다른
    필드 변경에 영향받지 않게 한다). 청약홈 목록 스냅샷(list-snapshot-*.jsonl, 공고 번호가
    house_manage_no)도 같은 필드라 그대로 읽는다. 같은 공고의 줄끼리 값이 다르면 그 공고는
    빼고 보고한다.
    """
    seen: dict[str, set[tuple[str, str]]] = {}
    problems: list[str] = []
    with manifest_path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                problems.append(f"{manifest_path}:{lineno}: JSON 오류")
                continue
            nid = _manifest_notice_id(item)
            region = str(item.get("region") or "").strip()
            notice_date = str(item.get("notice_date") or "").strip()
            if not nid:
                continue
            seen.setdefault(nid, set())
            if region and notice_date:
                seen[nid].add((region, notice_date))
    metas: dict[str, NoticeMeta] = {}
    for nid, values in seen.items():
        if not values:
            problems.append(f"{nid}: manifest에 지역·공고일 없음")
        elif len(values) > 1:
            problems.append(f"{nid}: manifest 줄마다 지역·공고일이 다름 {sorted(values)}")
        else:
            region, raw_date = next(iter(values))
            try:
                metas[nid] = NoticeMeta(region, date.fromisoformat(raw_date))
            except ValueError:
                problems.append(f"{nid}: 공고일 형식 오류 {raw_date!r}")
    return metas, problems


def manifest_notice_ids(manifest_path: Path) -> list[str]:
    ids: list[str] = []
    with manifest_path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            nid = _manifest_notice_id(json.loads(line))
            if nid and nid not in ids:
                ids.append(nid)
    return ids


def select_by_notice_date(
    notice_ids: Iterable[str],
    metas: Mapping[str, NoticeMeta],
    *,
    since: date | None,
    until: date | None,
) -> tuple[list[str], list[str]]:
    """(공고일이 [since, until] 안인 공고, 문제). 범위가 없으면 그대로 돌려준다.

    공고일을 모르는 공고는 범위 안인지 알 수 없으니 빼고 문제로 남긴다(지어내지 않는다).
    """
    ids = list(notice_ids)
    if since is None and until is None:
        return ids, []
    kept: list[str] = []
    unknown: list[str] = []
    for nid in ids:
        meta = metas.get(nid)
        if meta is None:
            unknown.append(nid)
        elif (since is None or meta.notice_date >= since) and (
            until is None or meta.notice_date <= until
        ):
            kept.append(nid)
    problems = [f"{nid}: 공고일을 몰라 기간 범위에서 뺌" for nid in unknown]
    return kept, problems


# ---------------------------------------------------------------------------
# 원값 스냅샷
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Snapshot:
    kind: str  # GENERAL | SPECIAL
    scope: str  # "notice" | "all"
    house_manage_no: str | None
    fetched_at: str  # ISO 8601 UTC
    endpoint: str
    total_count: int
    match_count: int
    pages: int
    per_page: int
    rows: list[dict[str, Any]]
    path: Path | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "source": "odcloud",
            "endpoint": self.endpoint,
            "kind": self.kind,
            "scope": self.scope,
            "house_manage_no": self.house_manage_no,
            "fetched_at": self.fetched_at,
            "request": {
                "perPage": self.per_page,
                "cond": (
                    {"HOUSE_MANAGE_NO::EQ": self.house_manage_no} if self.house_manage_no else {}
                ),
            },
            "total_count": self.total_count,
            "match_count": self.match_count,
            "pages": self.pages,
            "rows": self.rows,
        }


def _check_notice_id(notice_id: str) -> str:
    if not _NOTICE_ID_RE.fullmatch(notice_id):
        raise ValueError(f"주택관리번호 형식 오류: {notice_id!r}")
    return notice_id


def snapshot_dir(raw_dir: Path, kind: str, notice_id: str | None) -> Path:
    if notice_id is None:
        return raw_dir / kind / "all"
    return raw_dir / kind / "notice" / _check_notice_id(notice_id)


def write_snapshot(snapshot: Snapshot, raw_dir: Path) -> Snapshot:
    directory = snapshot_dir(raw_dir, snapshot.kind, snapshot.house_manage_no)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.fromisoformat(snapshot.fetched_at).strftime("%Y%m%dT%H%M%S%fZ")
    path = directory / f"{stamp}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(snapshot.to_json(), ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)
    return replace(snapshot, path=path)


def read_snapshot(path: Path) -> Snapshot:
    data = json.loads(path.read_text(encoding="utf-8"))
    return Snapshot(
        kind=data["kind"],
        scope=data["scope"],
        house_manage_no=data.get("house_manage_no"),
        fetched_at=data["fetched_at"],
        endpoint=data["endpoint"],
        total_count=int(data["total_count"]),
        match_count=int(data["match_count"]),
        pages=int(data["pages"]),
        per_page=int(data["request"]["perPage"]),
        rows=list(data["rows"]),
        path=path,
    )


def latest_snapshot(raw_dir: Path, kind: str, notice_id: str | None) -> Snapshot | None:
    directory = snapshot_dir(raw_dir, kind, notice_id)
    files = sorted(directory.glob("*.json")) if directory.exists() else []
    return read_snapshot(files[-1]) if files else None


@dataclass(frozen=True)
class NoticeSnapshots:
    general: Snapshot
    special: Snapshot


def latest_pair(raw_dir: Path, notice_id: str | None) -> NoticeSnapshots | None:
    """같은 수집 묶음(같은 파일 이름 = 같은 fetched_at)인 일반·특별 스냅샷 중 최신.

    한쪽만 새로 받은 경우(부분 실패) 섞어 읽지 않는다. 짝이 없으면 None.
    """
    names: list[set[str]] = []
    for kind in (GENERAL, SPECIAL):
        directory = snapshot_dir(raw_dir, kind, notice_id)
        names.append({p.name for p in directory.glob("*.json")} if directory.exists() else set())
    common = sorted(names[0] & names[1])
    if not common:
        return None
    name = common[-1]
    return NoticeSnapshots(
        general=read_snapshot(snapshot_dir(raw_dir, GENERAL, notice_id) / name),
        special=read_snapshot(snapshot_dir(raw_dir, SPECIAL, notice_id) / name),
    )


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _fetch(
    client: OdcloudClient,
    kind: str,
    notice_id: str | None,
    raw_dir: Path,
    now: Callable[[], datetime],
    *,
    fetched_at: str | None = None,
    write: bool = True,
) -> Snapshot:
    cond = {"HOUSE_MANAGE_NO::EQ": _check_notice_id(notice_id)} if notice_id else None
    fetched_at = fetched_at or now().astimezone(UTC).isoformat()
    result = client.fetch_all(ENDPOINTS[kind], cond=cond)
    snapshot = Snapshot(
        kind=kind,
        scope="notice" if notice_id else "all",
        house_manage_no=notice_id,
        fetched_at=fetched_at,
        endpoint=ENDPOINTS[kind],
        total_count=result.total_count,
        match_count=result.match_count,
        pages=result.pages,
        per_page=result.per_page,
        rows=result.rows,
    )
    return write_snapshot(snapshot, raw_dir) if write else snapshot


def _fetch_pair(
    client: OdcloudClient,
    notice_id: str | None,
    raw_dir: Path,
    now: Callable[[], datetime],
) -> NoticeSnapshots:
    """일반·특별을 둘 다 받은 뒤에 같은 fetched_at으로 함께 쓴다. 한쪽이 실패하면 아무것도
    쓰지 않는다."""
    fetched_at = now().astimezone(UTC).isoformat()
    general = _fetch(client, GENERAL, notice_id, raw_dir, now, fetched_at=fetched_at, write=False)
    special = _fetch(client, SPECIAL, notice_id, raw_dir, now, fetched_at=fetched_at, write=False)
    return NoticeSnapshots(
        general=write_snapshot(general, raw_dir), special=write_snapshot(special, raw_dir)
    )


def fetch_all_pair(
    client: OdcloudClient, raw_dir: Path = DEFAULT_RAW_DIR, *, now: Callable[[], datetime] = _utcnow
) -> NoticeSnapshots:
    """일반공급·특별공급 전체를 한 묶음으로 (--from-snapshots가 짝으로 읽는다)."""
    return _fetch_pair(client, None, raw_dir, now)


def fetch_all_general(
    client: OdcloudClient, raw_dir: Path = DEFAULT_RAW_DIR, *, now: Callable[[], datetime] = _utcnow
) -> Snapshot:
    """일반공급 경쟁률 전체 (페이지를 넘겨 전부)."""
    return _fetch(client, GENERAL, None, raw_dir, now)


def fetch_all_special(
    client: OdcloudClient, raw_dir: Path = DEFAULT_RAW_DIR, *, now: Callable[[], datetime] = _utcnow
) -> Snapshot:
    """특별공급 신청현황 전체."""
    return _fetch(client, SPECIAL, None, raw_dir, now)


def fetch_by_notice(
    client: OdcloudClient,
    house_manage_no: str,
    raw_dir: Path = DEFAULT_RAW_DIR,
    *,
    now: Callable[[], datetime] = _utcnow,
) -> NoticeSnapshots:
    """공고 하나의 일반공급·특별공급 원값 (한 묶음: 둘 다 성공해야 저장)."""
    return _fetch_pair(client, house_manage_no, raw_dir, now)


# ---------------------------------------------------------------------------
# 원값 → 레코드 (스냅샷 묶음 단위)
# ---------------------------------------------------------------------------


@dataclass
class MappedSnapshots:
    general_rows: list[dict[str, Any]]
    special_rows: list[dict[str, Any]]
    counts: list[TypeCount]
    issues: list[MappingIssue]
    build: RecordBuild
    # 안내(문제 아님). 예: 'general_includes_special_conversion'
    notes: list[MappingIssue] = field(default_factory=list)

    @property
    def records(self) -> list[CompetitionRecord]:
        return self.build.records


def map_rows(
    general_rows: Sequence[dict[str, Any]],
    special_rows: Sequence[dict[str, Any]],
    lookup: NoticeMetaLookup,
) -> MappedSnapshots:
    g_counts, g_issues = general_counts(general_rows)
    s_counts, s_issues = special_counts(special_rows)
    counts, issues = merge_duplicate_counts(g_counts + s_counts, g_issues + s_issues)
    with_general = {_notice_id(r) for r in general_rows}
    notes = [
        MappingIssue(
            nid,
            NOTE_GENERAL_INCLUDES_CONVERSION,
            "일반공급 세대수에는 특별공급 잔여 전환분이 포함될 수 있음 "
            f"(특별공급 배정보다 접수가 적은 세대 약 {gap})",
        )
        for nid, gap in sorted(special_shortfall(special_rows).items())
        if nid in with_general
    ]
    return MappedSnapshots(
        general_rows=list(general_rows),
        special_rows=list(special_rows),
        counts=counts,
        issues=issues,
        build=to_records(counts, lookup),
        notes=notes,
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print(*parts: object) -> None:
    print(*parts, flush=True)  # noqa: T201 - CLI 출력


def _notice_table(records: Sequence[CompetitionRecord], notice_id: str) -> list[str]:
    by_type: dict[str, list[CompetitionRecord]] = {}
    for r in records:
        if r.notice_id == notice_id:
            by_type.setdefault(r.supply_type, []).append(r)
    lines = []
    for supply_type in sorted(by_type):
        rows = by_type[supply_type]
        supply: int | None = sum(r.supply_count or 0 for r in rows)
        if any(r.supply_count is None for r in rows):
            supply = None  # 일부라도 없으면 합계를 내지 않는다 (2순위 등)
        applicants: int | None = sum(r.applicant_count or 0 for r in rows)
        if any(r.applicant_count is None for r in rows):
            applicants = None  # 접수 건수가 없으면 경쟁률을 계산하지 않는다
        ratio = f"{applicants / supply:.2f}" if supply and applicants is not None else "-"
        shown = "없음" if supply is None else supply
        shown_applicants = "없음" if applicants is None else applicants
        lines.append(f"  {supply_type}: 공급 {shown}, 접수 {shown_applicants}, 경쟁률 {ratio}")
        for r in sorted(rows, key=lambda x: x.housing_type):
            lines.append(f"      {r.housing_type}: 공급 {r.supply_count}, 접수 {r.applicant_count}")
    return lines


def _collect(
    args: argparse.Namespace, metas: Mapping[str, NoticeMeta] | None = None
) -> tuple[list[dict], list[dict], list[str], list[str]]:
    """(일반 행, 특별 행, 대상 공고, 보고할 문제). API 또는 저장된 스냅샷에서.

    args.since/args.until이 있으면 metas의 공고일로 대상 공고를 거른다(--all이면 행을 거른다).
    """
    metas = metas or {}
    since: date | None = getattr(args, "since", None)
    until: date | None = getattr(args, "until", None)
    raw_dir: Path = args.raw_dir
    general: list[dict] = []
    special: list[dict] = []
    problems: list[str] = []
    if args.all:
        if args.from_snapshots:
            found = latest_pair(raw_dir, None)
            if found is None:
                raise SystemExit(
                    f"{raw_dir}에 짝이 맞는 전체 스냅샷이 없습니다. "
                    "--from-snapshots 없이 실행하세요."
                )
        else:
            with OdcloudClient.from_env(args.env_file) as client:
                found = fetch_all_pair(client, raw_dir)
                _print(f"API 요청 {client.requests_made}회")
        g, s = found.general, found.special
        _print(f"일반공급 {len(g.rows)}행 ({g.path}), 특별공급 {len(s.rows)}행 ({s.path})")
        general, special = g.rows, s.rows
        notice_ids = sorted({_notice_id(r) for r in general + special})
        if since is not None or until is not None:
            notice_ids, problems = select_by_notice_date(
                notice_ids, metas, since=since, until=until
            )
            wanted = set(notice_ids)
            general = [r for r in general if _notice_id(r) in wanted]
            special = [r for r in special if _notice_id(r) in wanted]
            _print(f"공고일 범위 {since or '처음'} ~ {until or '끝'}: 공고 {len(notice_ids)}건")
        return general, special, notice_ids, problems

    notice_ids, problems = select_by_notice_date(
        manifest_notice_ids(args.notices_from), metas, since=since, until=until
    )
    if since is not None or until is not None:
        _print(f"공고일 범위 {since or '처음'} ~ {until or '끝'}: 공고 {len(notice_ids)}건")
    client = None if args.from_snapshots else OdcloudClient.from_env(args.env_file)
    try:
        for nid in notice_ids:
            if client is None:
                stored = latest_pair(raw_dir, nid)
                if stored is None:
                    problems.append(f"{nid}: 짝이 맞는 저장된 스냅샷 없음")
                    continue
                g, s = stored.general, stored.special
            else:
                pair = fetch_by_notice(client, nid, raw_dir)
                g, s = pair.general, pair.special
            general.extend(g.rows)
            special.extend(s.rows)
            if not g.rows and not s.rows:
                problems.append(f"{nid}: API에 경쟁률·특별공급 행 없음 (접수 전이거나 미제공)")
        if client is not None:
            _print(f"API 요청 {client.requests_made}회, 공고 {len(notice_ids)}건")
    finally:
        if client is not None:
            client.close()
    return general, special, notice_ids, problems


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m housing_rag.sources.competition_api",
        description=(
            "청약홈 경쟁률·특별공급 신청현황 수집 (원값 스냅샷 저장, 선택적으로 적재·교차 검증)"
        ),
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--notices-from", type=Path, help="이 manifest.jsonl의 공고만 조회")
    target.add_argument("--all", action="store_true", help="전체 데이터셋 조회")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=None,
        help=(
            "지역·공고일 조회용 manifest"
            " (기본: --notices-from 또는 data/raw/applyhome/manifest.jsonl)"
        ),
    )
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument(
        "--since", type=date.fromisoformat, default=None, help="공고일 하한 YYYY-MM-DD (포함)"
    )
    parser.add_argument(
        "--until", type=date.fromisoformat, default=None, help="공고일 상한 YYYY-MM-DD (포함)"
    )
    parser.add_argument("--env-file", default=".env")
    parser.add_argument(
        "--from-snapshots", action="store_true", help="API 대신 저장된 최신 스냅샷 사용"
    )
    parser.add_argument("--load", action="store_true", help="Postgres에 적재하고 교차 검증")
    parser.add_argument("--database-url", default=None, help="기본: 환경 변수 DATABASE_URL")
    parser.add_argument("--db-schema", default=None, help="적재할 스키마 (search_path 앞에 둔다)")
    parser.add_argument(
        "--show", action="append", default=[], help="공급 유형·주택형별 값을 출력할 공고 번호"
    )
    args = parser.parse_args(argv)
    if args.since is not None and args.until is not None and args.since > args.until:
        parser.error(f"--since {args.since}가 --until {args.until}보다 늦습니다")

    manifest = args.manifest or args.notices_from or DEFAULT_MANIFEST
    metas, meta_problems = load_notice_meta(manifest) if manifest.exists() else ({}, [])
    if not manifest.exists():
        meta_problems.append(f"manifest 없음: {manifest}")

    try:
        general, special, notice_ids, problems = _collect(args, metas)
    except OdcloudError as exc:
        _print(f"API 오류: {exc}")
        return 3

    mapped = map_rows(general, special, metas.get)
    loaded_notices = {r.notice_id for r in mapped.records}
    _print(f"매핑: 레코드 {len(mapped.records)}건 (공고 {len(loaded_notices)}건)")
    for problem in meta_problems + problems:
        _print(f"  - {problem}")
    if mapped.build.missing_meta:
        shown = mapped.build.missing_meta[:20]
        more = len(mapped.build.missing_meta) - len(shown)
        _print(
            f"  - 지역·공고일이 없어 적재하지 않은 공고 {len(mapped.build.missing_meta)}건: "
            + ", ".join(shown)
            + (f" 외 {more}건" if more > 0 else "")
        )
    for issue in mapped.issues:
        _print(f"  ! {issue}")
    for note in mapped.notes:
        _print(f"  i {note}")

    for nid in args.show:
        _print(f"[{nid}]")
        lines = _notice_table(mapped.records, nid)
        _print("\n".join(lines) if lines else "  (레코드 없음)")

    if not args.load:
        return 0

    from housing_rag.sources import competition_load as cl

    url = args.database_url or os.environ.get("DATABASE_URL") or cl.DEFAULT_DATABASE_URL
    try:
        with cl.connect(url, schema=args.db_schema) as conn:
            outcome = cl.load_and_reconcile(conn, mapped, schema=args.db_schema)
    except cl.CompetitionTableError as exc:
        _print(f"적재 불가: {exc}")
        return 2
    except cl.CompetitionLoadReconcileError as exc:
        _print(f"교차 검증 실패: {exc}")
        return 1
    except ValueError as exc:  # 레코드 키 중복 등 적재 전 검사 실패
        _print(f"적재 불가: {exc}")
        return 2
    _print(
        f"적재: upsert {outcome.load.upserted}행, 이전 행 삭제 {outcome.load.deleted}행, "
        f"공고 {len(outcome.load.notice_ids)}건"
    )
    for line in outcome.report.summary_lines(args.show):
        _print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
