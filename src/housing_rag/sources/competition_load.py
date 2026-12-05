"""경쟁률 레코드를 PostgreSQL competition_records에 적재하고 교차 검증한다.

- 테이블은 store 트랙 소유다(store.schema의 마이그레이션). 여기서는 만들지 않는다. 테이블이
  없거나 열·키가 analytics.competition_sql이 기대하는 것과 다르면 CompetitionTableError로
  멈추고, store.repository.apply_migrations를 먼저 돌리라고 알린다.
- 적재는 (notice_id, supply_type, housing_type, aggregation_unit) 키 upsert다
  (store.repository.upsert_competition_records를 같은 트랜잭션 안에서 부른다). 같은 원값으로
  다시 돌려도 결과가 같다. 이번에 적재한 공고에서 원값에 더는 없는 키(예: 정정으로 사라진
  주택형)는 지운다. 지우는 대상은 이 적재기가 만드는 집계 단위(aggregation_unit='housing_type')
  행뿐이다. 다른 경로(PDF 등)가 같은 공고에 다른 단위로 넣은 행은 건드리지 않는다.
- --db-schema로 스키마를 지정하면 그 스키마에 테이블이 있어야 한다. 스키마가 없거나 그
  스키마에 테이블이 없으면 search_path 뒤의 public으로 새지 않고 CompetitionTableError로 멈춘다.
- 교차 검증(계획서 6장: SQL 집계 ↔ API 원값, 총합 불일치 시 실패)
  1. 공급 유형별 원값 합계: 원본 행에서 바로 더한 (공고, 유형) 합계 ↔ DB에 들어간 행의 합.
     매핑(거주지역 행마다 반복되는 공급을 한 번만 세기 등)과 적재가 값을 바꾸지 않았는지 본다.
     원본 행을 읽는 열 이름 표(_CHECK_SPECIAL 등)는 매핑 모듈의 표를 import하지 않고 명세의
     열 이름을 문자열로 다시 적은 독립 표다. 두 표가 다르면 단위 테스트가 실패한다(한쪽 표의
     오타가 교차 검증을 그대로 통과하지 않게). 공급과 접수는 따로 비교한다: 2순위는 공급이
     규칙상 없음(DB도 전부 NULL이어야 함)이고 접수만 비교한다.
  2. 분석 SQL 집계: analytics.competition_sql의 NOTICE_SUMMARY_QUERY로 낸 공고별 공급·접수와
     비교 가능 판정을 analytics.reconcile로 원값 레코드와 대조한다. 공급 계열마다 따로 한다
     (일반공급과 특별공급은 한 분모로 합치지 않는다, 사용자 결정 a안): 원값에 있는 특별공급
     유형이 2개 이상이면 '특별공급 합계' 한 번 + 원값에 있는 표준 공급 유형마다 한 번.
     일반공급 1순위 공급세대수에는 특별공급 잔여 세대 전환분이 들어 있다(보고서에 표시).
  적재와 검증은 한 트랜잭션이다. 하나라도 어긋나면 CompetitionLoadReconcileError를 던지고
  적재를 되돌린다.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from housing_rag.analytics.competition import GENERAL_FAMILY, compare_notice_summaries
from housing_rag.analytics.competition_sql import (
    COMPETITION_RECORDS_COLUMNS,
    PostgresNoticeSummarySource,
)
from housing_rag.analytics.reconcile import reconcile
from housing_rag.domain import CompetitionRecord, Exclusion, NoticeCounts, QueryConditions
from housing_rag.sources.competition_api import (
    AGGREGATION_UNIT,
    MappedSnapshots,
    parse_count,
)
from housing_rag.supply_types import SupplyTypeMapper

DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"
KEY_COLUMNS: tuple[str, ...] = ("notice_id", "supply_type", "housing_type", "aggregation_unit")
EXPECTED_COLUMNS: tuple[str, ...] = tuple(
    line.split()[0] for line in COMPETITION_RECORDS_COLUMNS.strip().splitlines() if line.strip()
)
GENERAL_SCOPE_LABEL = "일반공급 1순위"
SPECIAL_TOTAL_LABEL = "특별공급 합계"
# 보고서 첫머리에 공고별로 보이는 계열 대표 범위 (계열마다 따로, 한 분모로 합치지 않음)
FAMILY_SCOPE_LABELS: tuple[str, ...] = (GENERAL_SCOPE_LABEL, SPECIAL_TOTAL_LABEL)
GENERAL_TRANSFER_NOTE = (
    "공급 세대수에 특별공급 잔여 세대 전환분 포함 (공고문 최초 배정보다 클 수 있음)"
)

_IDENT_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")


class CompetitionTableError(RuntimeError):
    """competition_records 테이블이 없거나 기대와 다름 (store 마이그레이션 필요)."""


class CompetitionLoadReconcileError(RuntimeError):
    def __init__(self, report: LoadReconcileReport) -> None:
        super().__init__(
            f"경쟁률 교차 검증 불일치 {len(report.mismatches)}건 (적재 취소): "
            + " / ".join(report.mismatches[:10])
        )
        self.report = report


@contextmanager
def connect(url: str = DEFAULT_DATABASE_URL, *, schema: str | None = None) -> Iterator[Any]:
    """autocommit 연결. schema를 주면 search_path를 'schema, public'으로 둔다.

    스키마가 없으면 CompetitionTableError (오타가 public으로 새지 않게).
    """
    import psycopg

    kwargs: dict[str, Any] = {}
    if schema is not None:
        if not _IDENT_RE.fullmatch(schema):
            raise ValueError(f"스키마 이름 형식 오류: {schema!r}")
        kwargs["options"] = f"-c search_path={schema},public"
    conn = psycopg.connect(url, autocommit=True, connect_timeout=5, **kwargs)
    try:
        if schema is not None:
            found = conn.execute(
                "SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,)
            ).fetchone()
            if found is None:
                raise CompetitionTableError(f"스키마 {schema!r}가 없습니다.")
        yield conn
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 테이블 확인
# ---------------------------------------------------------------------------


def check_table(conn: Any, *, schema: str | None = None) -> None:
    """테이블·열·키 확인. schema를 주면 이름 없이 찾은 테이블이 그 스키마의 것이어야 한다."""
    row = conn.execute("SELECT to_regclass('competition_records')::text").fetchone()
    if row is None or row[0] is None:
        search_path = conn.execute("SHOW search_path").fetchone()[0]
        raise CompetitionTableError(
            f"competition_records 테이블이 없습니다 (search_path={search_path}). "
            "store.repository.apply_migrations(conn, dim)로 store 마이그레이션을 먼저 적용하세요. "
            "이 적재기는 테이블을 만들지 않습니다."
        )
    if schema is not None:
        in_schema = conn.execute(
            "SELECT to_regclass(format('%%I.competition_records', %s::text)) "
            "= to_regclass('competition_records')",
            (schema,),
        ).fetchone()
        if in_schema is None or not in_schema[0]:
            raise CompetitionTableError(
                f"스키마 {schema!r}에 competition_records가 없습니다 (이름 없이 찾으면 "
                f"{row[0]}). 그 스키마에 store 마이그레이션을 먼저 적용하세요. "
                "다른 스키마에 적재하지 않습니다."
            )
    cur = conn.execute("SELECT * FROM competition_records LIMIT 0")
    actual = tuple(d.name for d in cur.description)
    if set(actual) != set(EXPECTED_COLUMNS):
        raise CompetitionTableError(
            f"competition_records 열이 기대와 다름: {sorted(actual)} ≠ {sorted(EXPECTED_COLUMNS)}"
        )
    unique = conn.execute(
        """
        SELECT 1 FROM pg_index AS i
        WHERE i.indrelid = 'competition_records'::regclass AND i.indisunique
          AND (SELECT array_agg(a.attname::text ORDER BY a.attname::text)
               FROM pg_attribute AS a
               WHERE a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)) = %s::text[]
        """,
        (sorted(KEY_COLUMNS),),
    ).fetchone()
    if unique is None:
        raise CompetitionTableError(
            f"competition_records에 UNIQUE({', '.join(KEY_COLUMNS)}) 제약이 없습니다. "
            "store 마이그레이션을 적용하세요."
        )


# ---------------------------------------------------------------------------
# 적재
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LoadStats:
    upserted: int
    deleted: int
    notice_ids: tuple[str, ...]


def _key(r: CompetitionRecord) -> tuple[str, str, str, str]:
    return (r.notice_id, r.supply_type, r.housing_type, r.aggregation_unit)


def load_records(
    conn: Any,
    records: Sequence[CompetitionRecord],
    *,
    notice_ids: Iterable[str] | None = None,
    aggregation_unit: str = AGGREGATION_UNIT,
) -> LoadStats:
    """records를 upsert하고, notice_ids(기본: records의 공고) 중 원값에 없는 키를 지운다.

    지우는 대상은 aggregation_unit 행뿐이다(다른 경로가 넣은 다른 단위 행은 그대로).
    """
    from housing_rag.store.repository import upsert_competition_records

    keys = [_key(r) for r in records]
    duplicates = sorted(k for k, n in Counter(keys).items() if n > 1)
    if duplicates:
        raise ValueError(f"같은 키의 레코드가 여러 개: {duplicates[:5]}")
    other_units = sorted({r.aggregation_unit for r in records} - {aggregation_unit})
    if other_units:
        raise ValueError(f"집계 단위가 {aggregation_unit!r}가 아닌 레코드: {other_units}")
    scope = sorted(set(notice_ids) if notice_ids is not None else {r.notice_id for r in records})
    new_keys = set(keys)
    with conn.transaction():
        existing = conn.execute(
            "SELECT notice_id, supply_type, housing_type, aggregation_unit "
            "FROM competition_records WHERE notice_id = ANY(%s) AND aggregation_unit = %s",
            (scope, aggregation_unit),
        ).fetchall()
        stale = [tuple(row) for row in existing if tuple(row) not in new_keys]
        if stale:
            with conn.cursor() as cur:
                cur.executemany(
                    "DELETE FROM competition_records WHERE notice_id = %s AND supply_type = %s "
                    "AND housing_type = %s AND aggregation_unit = %s",
                    stale,
                )
        upsert_competition_records(conn, records)
    return LoadStats(upserted=len(records), deleted=len(stale), notice_ids=tuple(scope))


# ---------------------------------------------------------------------------
# 교차 검증 1: 원본 행 합계 ↔ DB 행 합계
# ---------------------------------------------------------------------------

TypeKey = tuple[str, str]  # (notice_id, supply_type)

# --- 교차 검증용 독립 표 -------------------------------------------------------
# 명세(cmpet_spec.json)의 열 이름을 문자열 그대로 다시 적는다. competition_api의 매핑 표를
# import하지 않는다(한쪽 표의 오류가 양쪽에 같이 들어가 교차 검증을 통과하지 않게).
# 두 표가 같은지는 단위 테스트(test_check_tables_agree_with_mapping_tables)가 본다.

# 순위 코드 → (표준명, SUPLY_HSHLDCO를 공급으로 쓰는가). 2순위는 공급 없음(1순위 남은 세대).
_CHECK_GENERAL_RANKS: Mapping[int, tuple[str, bool]] = {
    1: ("일반공급 1순위", True),
    2: ("일반공급 2순위", False),
}
_CHECK_SPECIAL: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "다자녀가구 특별공급": (
        "MNYCH_HSHLDCO",
        ("CRSPAREA_MNYCH_CNT", "CTPRVN_MNYCH_CNT", "ETC_AREA_MNYCH_CNT"),
    ),
    "신혼부부 특별공급": (
        "NWWDS_NMTW_HSHLDCO",
        ("CRSPAREA_NWWDS_NMTW_CNT", "CTPRVN_NWWDS_NMTW_CNT", "ETC_AREA_NWWDS_NMTW_CNT"),
    ),
    "생애최초 특별공급": (
        "LFE_FRST_HSHLDCO",
        ("CRSPAREA_LFE_FRST_CNT", "CTPRVN_LFE_FRST_CNT", "ETC_AREA_LFE_FRST_CNT"),
    ),
    "청년 특별공급": (
        "YGMN_HSHLDCO",
        ("CRSPAREA_YGMN_CNT", "CTPRVN_YGMN_CNT", "ETC_AREA_YGMN_CNT"),
    ),
    "노부모부양 특별공급": (
        "OLD_PARNTS_SUPORT_HSHLDCO",
        ("CRSPAREA_OPS_CNT", "CTPRVN_OPS_CNT", "ETC_AREA_OPS_CNT"),
    ),
    "신생아 특별공급": (
        "NWBB_NWBBSHR_HSHLDCO",
        ("CRSPAREA_NWBB_NWBBSHR_CNT", "CTPRVN_NWBB_NWBBSHR_CNT", "ETC_AREA_NWBB_NWBBSHR_CNT"),
    ),
    "기관추천 특별공급": ("INSTT_RECOMEND_HSHLDCO", ("INSTT_RECOMEND_DCSN_CNT",)),
    "이전기관 특별공급": ("TRANSR_INSTT_ENFSN_HSHLDCO", ("TRANSR_INSTT_ENFSN_CNT",)),
}
# 규칙상 공급이 없는 유형: DB의 그 유형 행은 공급이 전부 NULL이어야 한다
SUPPLY_ABSENT_TYPES: frozenset[str] = frozenset(
    name for name, use_supply in _CHECK_GENERAL_RANKS.values() if not use_supply
)


def _add(a: int | None, b: int | None) -> int | None:
    return None if a is None or b is None else a + b


def raw_type_totals(
    general_rows: Iterable[Mapping[str, Any]], special_rows: Iterable[Mapping[str, Any]]
) -> dict[TypeKey, tuple[int | None, int | None]]:
    """원본 행에서 바로 계산한 (공고, 표준 공급 유형) → (공급 합, 접수 합).

    매핑 코드(general_counts/special_counts)와 매핑 표를 거치지 않고 다시 센다. 공급은
    (주택형, 순위)마다 서로 다른 값 하나여야 하며, 여러 값이거나 값 오류면 None(비교하지
    않음)이다. 2순위 공급은 규칙상 None이다.
    """
    supply_by_type: dict[tuple[str, int, str], set[int | None]] = defaultdict(set)
    applicants: dict[TypeKey, list[int | None]] = defaultdict(list)
    for row in general_rows:
        rank = parse_count(row.get("SUBSCRPT_RANK_CODE"))
        if rank not in _CHECK_GENERAL_RANKS:
            continue
        name = _CHECK_GENERAL_RANKS[rank][0]
        nid = str(row.get("HOUSE_MANAGE_NO") or "").strip()
        supply_by_type[(nid, rank, str(row.get("HOUSE_TY") or "").strip())].add(
            parse_count(row.get("SUPLY_HSHLDCO"))
        )
        applicants[(nid, name)].append(parse_count(row.get("REQ_CNT")))

    totals: dict[TypeKey, tuple[int | None, int | None]] = {}
    supply_sum: dict[TypeKey, int | None] = defaultdict(int)
    for (nid, rank, _ty), values in supply_by_type.items():
        name, use_supply = _CHECK_GENERAL_RANKS[rank]
        value = next(iter(values)) if len(values) == 1 and use_supply else None
        supply_sum[(nid, name)] = _add(supply_sum[(nid, name)], value)
    for key, values in applicants.items():
        applicant_total = None if None in values else sum(v for v in values if v is not None)
        totals[key] = (supply_sum[key], applicant_total)

    for row in special_rows:
        nid = str(row.get("HOUSE_MANAGE_NO") or "").strip()
        for name, (supply_field, applicant_fields) in _CHECK_SPECIAL.items():
            key = (nid, name)
            s = parse_count(row.get(supply_field))
            a_values = [parse_count(row.get(f)) for f in applicant_fields]
            a = None if None in a_values else sum(v for v in a_values if v is not None)
            prev_s, prev_a = totals.get(key, (0, 0))
            totals[key] = (_add(prev_s, s), _add(prev_a, a))
    return totals


@dataclass(frozen=True)
class DbTypeTotals:
    supply: int
    applicants: int
    rows: int
    null_supply_rows: int
    null_applicant_rows: int


def db_type_totals(
    conn: Any, notice_ids: Sequence[str], aggregation_unit: str = AGGREGATION_UNIT
) -> dict[TypeKey, DbTypeTotals]:
    """이 적재기가 만드는 집계 단위 행만 (공고, 유형)으로 더한다."""
    rows = conn.execute(
        """
        SELECT notice_id, supply_type,
               COALESCE(sum(supply_count), 0), COALESCE(sum(applicant_count), 0), count(*),
               count(*) FILTER (WHERE supply_count IS NULL),
               count(*) FILTER (WHERE applicant_count IS NULL)
        FROM competition_records
        WHERE notice_id = ANY(%s) AND aggregation_unit = %s
        GROUP BY notice_id, supply_type
        """,
        (list(notice_ids), aggregation_unit),
    ).fetchall()
    return {
        (r[0], r[1]): DbTypeTotals(int(r[2]), int(r[3]), int(r[4]), int(r[5]), int(r[6]))
        for r in rows
    }


def compare_type_totals(
    raw: Mapping[TypeKey, tuple[int | None, int | None]],
    db: Mapping[TypeKey, DbTypeTotals],
    notice_ids: Iterable[str],
    mapper: SupplyTypeMapper,
) -> tuple[list[str], list[str]]:
    """(불일치, 참고). 공급과 접수를 따로 비교한다.

    - 규칙상 공급이 없는 유형(SUPPLY_ABSENT_TYPES, 2순위)은 DB 공급이 전부 NULL이어야 한다.
    - 그 밖에 원값이나 DB에 값이 없는 행이 있으면(매핑 단계에서 보고된 값 오류) 그 항목만
      비교를 건너뛰고 참고로 남긴다.
    """
    scope = set(notice_ids)
    mismatches: list[str] = []
    notes: list[str] = []
    keys = {k for k in raw if k[0] in scope} | {k for k in db if k[0] in scope}
    for key in sorted(keys):
        nid, supply_type = key
        if mapper.canonical(supply_type) is None:
            notes.append(f"{nid} {supply_type}: 표준명이 아닌 유형 (집계에서 제외됨)")
            continue
        got = db.get(key)
        want = raw.get(key)
        if got is None:
            if want is not None and any(v not in (0, None) for v in want):
                mismatches.append(f"{nid} {supply_type}: 원값 {want}이 DB에 없음")
            continue
        if want is None:
            mismatches.append(f"{nid} {supply_type}: 원값에 없는 행이 DB에 있음")
            continue
        want_supply, want_applicants = want
        bad = False
        if supply_type in SUPPLY_ABSENT_TYPES:
            if got.null_supply_rows != got.rows:
                mismatches.append(
                    f"{nid} {supply_type}: 공급은 API에 없어 NULL이어야 하는데 DB에 값 "
                    f"{got.rows - got.null_supply_rows}행"
                )
        elif want_supply is None or got.null_supply_rows:
            notes.append(f"{nid} {supply_type}: 공급 값이 없는 행이 있어 공급 합계 비교 생략")
        elif got.supply != want_supply:
            bad = True
        if want_applicants is None or got.null_applicant_rows:
            notes.append(f"{nid} {supply_type}: 접수 값이 없는 행이 있어 접수 합계 비교 생략")
        elif got.applicants != want_applicants:
            bad = True
        if bad:
            mismatches.append(
                f"{nid} {supply_type}: DB 공급·접수 ({got.supply}, {got.applicants}) ≠ 원값 {want}"
            )
    return mismatches, notes


# ---------------------------------------------------------------------------
# 교차 검증 2: 분석 SQL 집계 ↔ 원값 레코드 (analytics.reconcile)
# ---------------------------------------------------------------------------


@dataclass
class LoadReconcileReport:
    as_of: date
    notice_ids: tuple[str, ...]
    # 범위 라벨(기본 대상 또는 공급 유형) → 공고 → SQL 집계의 공급·접수
    sql_counts: dict[str, dict[str, NoticeCounts]] = field(default_factory=dict)
    exclusions: dict[str, tuple[Exclusion, ...]] = field(default_factory=dict)
    mismatches: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    checks: int = 0  # 실행한 대조 범위 수

    @property
    def passed(self) -> bool:
        return not self.mismatches

    def summary_lines(self, show: Iterable[str] = ()) -> list[str]:
        lines = [
            f"교차 검증 통과: 범위 {self.checks}개, 공고 {len(self.notice_ids)}건, "
            f"기준일 {self.as_of} 이전"
            if self.passed
            else f"교차 검증 불일치 {len(self.mismatches)}건"
        ]
        lines.append("  일반공급과 특별공급은 한 분모로 합치지 않고 계열마다 따로 집계한다.")
        for label in FAMILY_SCOPE_LABELS:
            if label not in self.sql_counts:
                continue
            per_notice = self.sql_counts[label]
            excluded = {e.notice_id: e.reason for e in self.exclusions.get(label, ())}
            lines.append(f"[{label}] SQL 집계")
            if label == GENERAL_SCOPE_LABEL:
                lines.append(f"  참고: {GENERAL_TRANSFER_NOTE}")
            for nid in self.notice_ids:
                if nid in per_notice:
                    lines.append(f"  {nid}: {_counts_text(per_notice[nid])}")
                elif nid in excluded:
                    lines.append(f"  {nid}: 제외 - {excluded[nid]}")
        for nid in show:
            lines.append(f"[{nid}] 공급 유형별 SQL 집계 (계열별)")
            for label, per_notice in self.sql_counts.items():
                c = per_notice.get(nid)
                if c is not None:
                    lines.append(f"  {label}: {_counts_text(c)}")
                for e in self.exclusions.get(label, ()):
                    if e.notice_id == nid:
                        lines.append(f"  {label}: 제외 - {e.reason}")
        lines.extend(f"  참고: {n}" for n in self.notes)
        lines.extend(f"  불일치: {m}" for m in self.mismatches)
        return lines


def _counts_text(c: NoticeCounts) -> str:
    return f"공급 {c.supply}, 접수 {c.applicants}, 경쟁률 {c.applicants / c.supply:.2f}"


def _load_scopes(
    present: Iterable[str], mapper: SupplyTypeMapper
) -> list[tuple[str, tuple[str, ...]]]:
    """대조 범위 (라벨, 표준명들). 계열마다 따로: 합계(잔여 물량 아닌 유형이 2개 이상) + 유형별.

    일반공급과 특별공급을 한 범위에 넣지 않는다(reconcile이 섞인 범위를 불일치로 본다).
    """
    scopes: list[tuple[str, tuple[str, ...]]] = []
    for family, members in mapper.split_by_family(present):
        summable = tuple(m for m in members if not mapper.is_residual(m))
        if len(summable) > 1 and family != GENERAL_FAMILY:
            scopes.append((f"{family} 합계", summable))
        scopes.extend((m, (m,)) for m in members)
    return scopes


def reconcile_loaded(
    conn: Any,
    records: Sequence[CompetitionRecord],
    raw_totals: Mapping[TypeKey, tuple[int | None, int | None]],
    *,
    notice_ids: Sequence[str] | None = None,
    mapper: SupplyTypeMapper | None = None,
) -> LoadReconcileReport:
    """적재한 공고를 DB(SQL 집계)와 원값으로 대조한다. 불일치는 보고서에 담는다."""
    mapper = mapper or SupplyTypeMapper()
    scope = tuple(
        sorted(set(notice_ids) if notice_ids is not None else {r.notice_id for r in records})
    )
    scoped_records = [r for r in records if r.notice_id in set(scope)]
    as_of = (
        max(r.notice_date for r in scoped_records) + timedelta(days=1)
        if scoped_records
        else date.today()
    )
    report = LoadReconcileReport(as_of=as_of, notice_ids=scope)
    if not scope:
        return report

    mismatches, notes = compare_type_totals(raw_totals, db_type_totals(conn, scope), scope, mapper)
    report.mismatches.extend(mismatches)
    report.notes.extend(notes)
    report.checks += 1

    regions = sorted({r.region for r in scoped_records})
    source = PostgresNoticeSummarySource(conn, mapper=mapper, regions=regions)
    present = sorted(
        {c for r in scoped_records if (c := mapper.canonical(r.supply_type)) is not None}
    )
    in_scope = set(scope)
    for label, names in _load_scopes(present, mapper):
        wanted = frozenset(names)
        summaries = [
            s
            for s in source.notice_summaries(wanted, QueryConditions(), as_of=as_of)
            if s.notice_id in in_scope
        ]
        result = compare_notice_summaries(
            summaries, (), target_region=None, as_of=as_of, max_expansion_regions=0
        )
        checked = reconcile(
            result,
            scoped_records,
            as_of=as_of,
            supply_types=names,
            nationwide=True,
            mapper=mapper,
        )
        report.checks += 1
        report.sql_counts[label] = dict(result.per_notice_counts)
        report.exclusions[label] = result.exclusions
        report.mismatches.extend(f"[{label}] {m}" for m in checked.mismatches)
    return report


@dataclass(frozen=True)
class LoadOutcome:
    load: LoadStats
    report: LoadReconcileReport


def load_and_reconcile(
    conn: Any,
    mapped: MappedSnapshots,
    *,
    mapper: SupplyTypeMapper | None = None,
    schema: str | None = None,
) -> LoadOutcome:
    """적재 + 교차 검증을 한 트랜잭션으로. 불일치면 되돌리고 CompetitionLoadReconcileError.

    schema: connect(schema=...)로 연 연결이면 같은 값을 준다(그 스키마의 테이블만 쓴다).
    """
    check_table(conn, schema=schema)
    raw_totals = raw_type_totals(mapped.general_rows, mapped.special_rows)
    with conn.transaction():
        stats = load_records(conn, mapped.records)
        report = reconcile_loaded(
            conn, mapped.records, raw_totals, notice_ids=stats.notice_ids, mapper=mapper
        )
        if not report.passed:
            raise CompetitionLoadReconcileError(report)
    return LoadOutcome(load=stats, report=report)
