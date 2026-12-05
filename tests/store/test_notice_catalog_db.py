"""공고 목록 테이블 경로 (재배포 없이 갱신): DB 행이 패키지 파일 행보다 앞선다."""

from __future__ import annotations

from datetime import date
from typing import Any

from housing_rag.domain import NoticeReferenceStatus
from housing_rag.store.notice_catalog import (
    CATALOG_PRESENT_SQL,
    CATALOG_ROWS_SQL,
    PUBLISHED_NOTICES_SQL,
    CatalogRow,
    PostgresNoticeResolver,
    catalog_rows_from_db,
    merge_rows,
)

FILE_ROWS = (CatalogRow("570", "세종 번암리 리치빌 1차", "세종", date(2024, 12, 20)),)


class _Cursor:
    def __init__(self, db: _Db) -> None:
        self.db = db
        self.last = ""

    def __enter__(self) -> _Cursor:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def cursor(self) -> _Cursor:
        return self

    def execute(self, sql: str, params: Any = None) -> None:
        self.db.queries.append(sql)
        self.last = sql

    def fetchall(self) -> list[Any]:
        if self.last == PUBLISHED_NOTICES_SQL:
            return [{"notice_id": n} for n in self.db.published]
        if self.last == CATALOG_PRESENT_SQL:
            return [{"present": self.db.table is not None}]
        if self.last == CATALOG_ROWS_SQL:
            return list(self.db.table or [])
        raise AssertionError(self.last)


class _Db:
    def __init__(self, published: set[str], table: list[dict[str, Any]] | None) -> None:
        self.published = published
        self.table = table
        self.queries: list[str] = []

    def __call__(self) -> _Cursor:
        return _Cursor(self)


NEW_ROW = {
    "notice_id": "2026000900",
    "name": "청주 테크노폴리스 새단지",
    "region": "충북",
    "notice_date": date(2026, 12, 5),
}


def test_db_catalog_rows_resolve_new_notices_without_a_redeploy() -> None:
    db = _Db({"570", "2026000900"}, [NEW_ROW])
    resolver = PostgresNoticeResolver(db, rows=FILE_ROWS, db_catalog=True)
    assert resolver.resolve("청주 테크노폴리스 새단지 분양가").notice_ids == ("2026000900",)
    assert resolver.resolve("번암리 리치빌 1차 분양권").notice_ids == ("570",)  # 파일 행도 쓴다
    assert db.queries == [PUBLISHED_NOTICES_SQL, CATALOG_PRESENT_SQL, CATALOG_ROWS_SQL]


def test_missing_table_falls_back_to_the_packaged_file() -> None:
    db = _Db({"570"}, None)
    resolver = PostgresNoticeResolver(db, rows=FILE_ROWS, db_catalog=True)
    assert resolver.resolve("번암리 리치빌 1차").notice_ids == ("570",)
    assert resolver.resolve("청주 테크노폴리스 새단지").status is NoticeReferenceStatus.NONE
    assert db.queries == [PUBLISHED_NOTICES_SQL, CATALOG_PRESENT_SQL]


def test_explicit_rows_skip_the_table_by_default() -> None:
    db = _Db({"570"}, [NEW_ROW])
    PostgresNoticeResolver(db, rows=FILE_ROWS).catalog()
    assert db.queries == [PUBLISHED_NOTICES_SQL]


def test_db_rows_win_over_file_rows_for_the_same_notice() -> None:
    renamed = {**NEW_ROW, "notice_id": "570", "name": "세종 번암리 리치빌 1차(정정)"}
    merged = merge_rows(catalog_rows_from_db([renamed]), FILE_ROWS)
    assert [(r.notice_id, r.name) for r in merged] == [("570", "세종 번암리 리치빌 1차(정정)")]


def test_rows_from_db_accept_tuples_and_iso_dates() -> None:
    rows = catalog_rows_from_db([("1", "가", None, "2026-01-02"), ("2", "나", "서울", None)])
    assert rows == [
        CatalogRow("1", "가", None, date(2026, 1, 2)),
        CatalogRow("2", "나", "서울", None),
    ]
