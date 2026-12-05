"""공고 목록 파일과 PostgresNoticeResolver (가짜 연결, 네트워크 없음)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from housing_rag.domain import NoticeReferenceStatus
from housing_rag.store.notice_catalog import (
    CATALOG_PATH,
    PUBLISHED_NOTICES_SQL,
    CatalogRow,
    PostgresNoticeResolver,
    candidates,
    catalog_rows_from_records,
    main,
    missing_published,
    packaged_catalog,
    read_jsonl,
)

ROWS = (
    CatalogRow("570", "세종스마트시티 엘 수자인(5-1생활권 L6블록)", "세종", date(2026, 11, 27)),
    CatalogRow("731", "세종 번암리 리치빌 1차", "세종", date(2024, 12, 20)),
)


def test_rows_from_snapshot_and_manifest_records_first_wins_and_sorted() -> None:
    records = [
        {
            "house_manage_no": "731",
            "name": "세종  번암리 리치빌 1차",
            "region": "세종",
            "notice_date": "2024-12-20",
        },
        {"notice_id": "570", "name": "엘 수자인", "notice_date": "2026-11-27T00:00"},
        {"notice_id": "731", "name": "다른 이름"},  # 같은 ID는 처음 것
        {"notice_id": "999", "name": "  "},  # 이름 없는 행은 건너뛴다
        {"name": "ID 없음"},
    ]
    rows = catalog_rows_from_records(records)
    assert [r.notice_id for r in rows] == ["570", "731"]
    assert rows[1].name == "세종 번암리 리치빌 1차"  # 공백 묶음 정리
    assert rows[0].region is None and rows[0].notice_date == date(2026, 11, 27)


def test_cli_writes_jsonl_that_reads_back(tmp_path: Path) -> None:
    src = tmp_path / "manifest.jsonl"
    src.write_text(
        json.dumps({"notice_id": "1", "name": "가나 아파트", "notice_date": "bad"}) + "\n",
        encoding="utf-8",
    )
    out = tmp_path / "catalog.jsonl"
    assert main(["--out", str(out), str(src)]) == 0
    rows = catalog_rows_from_records(read_jsonl([out]))
    assert rows == [CatalogRow("1", "가나 아파트", None, None)]


def test_packaged_catalog_ships_with_the_code() -> None:
    assert CATALOG_PATH.exists()
    rows = packaged_catalog()
    assert len(rows) > 1000
    assert len({r.notice_id for r in rows}) == len(rows)


def test_missing_catalog_file_means_no_name_resolution(tmp_path: Path) -> None:
    assert packaged_catalog(tmp_path / "none.jsonl") == ()


def test_candidates_mark_published_notices() -> None:
    marked = candidates(ROWS, {"570"})
    assert [(c.notice_id, c.indexed) for c in marked] == [("570", True), ("731", False)]


class _Conn:
    def __init__(self, owner: _Factory) -> None:
        self.owner = owner

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def cursor(self) -> _Conn:
        return self

    def execute(self, sql: str, params: Any = None) -> None:
        assert sql == PUBLISHED_NOTICES_SQL  # 읽기 전용 질의 하나
        self.owner.calls += 1
        if self.owner.fail:
            raise RuntimeError("db down")

    def fetchall(self) -> list[Any]:
        return [{"notice_id": n} for n in self.owner.published]


class _Factory:
    def __init__(self, published: set[str]) -> None:
        self.published = published
        self.calls = 0
        self.fail = False

    def __call__(self) -> _Conn:
        return _Conn(self)


def test_resolver_reads_published_ids_once_per_refresh_window() -> None:
    factory = _Factory({"570"})
    now = [0.0]
    resolver = PostgresNoticeResolver(factory, rows=ROWS, refresh_s=60, clock=lambda: now[0])

    assert resolver.resolve("엘 수자인 L6블록 분양가").notice_ids == ("570",)
    assert resolver.resolve("번암리 리치빌 1차 분양권").status is NoticeReferenceStatus.NOT_INDEXED
    assert factory.calls == 1

    # 게시본이 바뀌면 다음 갱신 때 반영된다
    factory.published = {"570", "731"}
    now[0] = 61.0
    assert resolver.resolve("번암리 리치빌 1차 분양권").notice_ids == ("731",)
    assert factory.calls == 2


def test_resolver_keeps_previous_catalog_when_refresh_fails() -> None:
    factory = _Factory({"570"})
    now = [0.0]
    resolver = PostgresNoticeResolver(factory, rows=ROWS, refresh_s=60, clock=lambda: now[0])
    resolver.prewarm()
    factory.fail = True
    now[0] = 120.0
    assert resolver.resolve("엘 수자인 L6블록 분양가").notice_ids == ("570",)
    # 실패 뒤에도 refresh_s 동안은 다시 묻지 않는다
    calls = factory.calls
    resolver.resolve("엘 수자인 L6블록 분양가")
    assert factory.calls == calls


def test_resolver_first_load_failure_raises_and_prewarm_swallows() -> None:
    factory = _Factory(set())
    factory.fail = True
    resolver = PostgresNoticeResolver(factory, rows=ROWS)
    resolver.prewarm()  # 데우기 실패는 요청을 막지 않는다
    with pytest.raises(RuntimeError):
        resolver.resolve("엘 수자인 L6블록 분양가")


def test_resolver_without_catalog_rows_never_queries() -> None:
    factory = _Factory({"570"})
    resolver = PostgresNoticeResolver(factory, rows=())
    assert resolver.resolve("엘 수자인 L6블록").status is NoticeReferenceStatus.NONE
    assert factory.calls == 0


def test_refresh_interval_must_be_positive() -> None:
    with pytest.raises(ValueError):
        PostgresNoticeResolver(_Factory(set()), rows=ROWS, refresh_s=0)


def test_published_notices_missing_from_the_catalog_file_are_warned(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert missing_published(ROWS, {"570", "999", "998"}) == 2
    resolver = PostgresNoticeResolver(_Factory({"570", "999"}), rows=ROWS)
    with caplog.at_level("WARNING", logger="housing_rag.store.notice_catalog"):
        resolver.catalog()
    assert any("1 published notices are not in the catalog" in r.message for r in caplog.records)

    caplog.clear()
    fresh = PostgresNoticeResolver(_Factory({"570"}), rows=ROWS)
    with caplog.at_level("WARNING", logger="housing_rag.store.notice_catalog"):
        fresh.catalog()
    assert not caplog.records
