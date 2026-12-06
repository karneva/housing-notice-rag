"""공고 목록(주택명) 파일과 공고 이름 해석(domain.NoticeResolver 구현).

    python -m housing_rag.store.notice_catalog [--out PATH] FILE.jsonl [FILE.jsonl ...]

공고 목록 파일 (CATALOG_PATH, 패키지 데이터)
- 청약홈 모집공고 목록의 (공고 ID, 주택명, 시도, 모집공고일)이다. 수집 단계가 남긴 JSONL에서
  만든다: 목록 스냅숏(list-snapshot-*.jsonl: house_manage_no, name, region, notice_date)과 수집
  기록(manifest.jsonl: notice_id, name, region, notice_date). 공고 ID마다 처음 나온 행을 쓴다
  (파일 순서 = 우선순위). 공개된 목록 정보라 코드와 함께 배포한다(Vercel 번들에 들어간다).
- 게시본에 없는 공고(수집 기간 밖·미적재)도 담는다: "그 단지 공고는 서비스 데이터에 없다"를
  다른 공고를 가리키지 않고 말하려면 이름을 알아야 한다.
- 적재 단계가 이 파일을 자동으로 다시 만들지는 않는다. 말뭉치를 다시 적재하면 위 명령으로
  다시 만든다. 파일에 없는 게시 공고는 이름으로 찾지 못할 뿐(예전처럼 일반 근거 검색) 틀린
  공고로 가지 않는다. 다만 같은 이름의 예전 공고만 파일에 있으면 "데이터에 없다"고 답할 수
  있으므로, 색인을 만들 때 파일에 없는 게시 공고 수를 경고로 남긴다(missing_published).

공고 목록 테이블 (CATALOG_TABLE, 게시본 DB)
- 패키지 파일은 배포(Vercel 번들)할 때만 바뀐다. 자동 갱신(deploy.refresh)이 새 공고를 게시해도
  다시 배포하기 전에는 이름으로 찾지 못한다. 그래서 갱신은 같은 행을 게시본 DB의 notice_catalog
  테이블에도 넣는다(upsert_catalog). 서빙(PostgresNoticeResolver, rows를 주지 않은 기본값)은 이
  테이블이 있으면 그 행을 먼저 쓰고, 테이블에 없는 공고는 패키지 파일 행으로 채운다. 테이블이
  없으면(옛 게시본, 로컬 평가 DB) 예전처럼 파일만 쓴다. 테이블은 게시(deploy.publish)가 옮기지
  않고 롤링 창(deploy.retention)도 지우지 않는다.

해석 (PostgresNoticeResolver)
- 이름은 파일에서, 게시 여부(indexed)는 게시본 DB에서 읽는다(notices.published_version이 있는
  공고, 읽기 전용 질의 한 번). 둘로 이름 색인(notice_names.NoticeCatalog)을 만들어 refresh_s
  동안 쓴다.
- 다시 읽다 실패하면 이전 색인을 계속 쓴다. 처음 읽기부터 실패하면 예외를 올린다(그래프가 그
  요청만 이름 해석 없이 진행한다). 질문 원문은 로그에 남기지 않는다.
"""

from __future__ import annotations

import argparse
import json
import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import date
from functools import cache
from pathlib import Path
from typing import Any

from housing_rag.domain import NoticeCandidate, NoticeReference
from housing_rag.notice_names import MAX_LIST, NoticeCatalog

_log = logging.getLogger(__name__)

CATALOG_PATH = Path(__file__).with_name("notice_catalog.jsonl")
DEFAULT_REFRESH_S = 600.0

PUBLISHED_NOTICES_SQL = "SELECT notice_id FROM notices WHERE published_version IS NOT NULL"

CATALOG_TABLE = "notice_catalog"
CATALOG_DDL = f"""
CREATE TABLE IF NOT EXISTS {CATALOG_TABLE} (
    notice_id   text PRIMARY KEY,
    name        text NOT NULL,
    region      text,
    notice_date date,
    updated_at  timestamptz NOT NULL DEFAULT now()
)"""
# 서빙 search_path에서 테이블을 찾는다 (없으면 NULL → 파일만 쓴다)
CATALOG_PRESENT_SQL = f"SELECT to_regclass('{CATALOG_TABLE}') IS NOT NULL AS present"
CATALOG_ROWS_SQL = f"SELECT notice_id, name, region, notice_date FROM {CATALOG_TABLE}"
_CATALOG_STAGE = "_stage_notice_catalog"
_CATALOG_UPSERT_SQL = f"""
INSERT INTO {CATALOG_TABLE} AS t (notice_id, name, region, notice_date)
SELECT notice_id, name, region, notice_date FROM {_CATALOG_STAGE}
ON CONFLICT (notice_id) DO UPDATE
   SET name = EXCLUDED.name, region = EXCLUDED.region, notice_date = EXCLUDED.notice_date,
       updated_at = now()
 WHERE (t.name, t.region, t.notice_date)
       IS DISTINCT FROM (EXCLUDED.name, EXCLUDED.region, EXCLUDED.notice_date)"""


@dataclass(frozen=True)
class CatalogRow:
    notice_id: str
    name: str
    region: str | None = None
    notice_date: date | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "notice_id": self.notice_id,
            "name": self.name,
            "region": self.region,
            "notice_date": None if self.notice_date is None else self.notice_date.isoformat(),
        }


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def catalog_rows_from_records(records: Iterable[Mapping[str, Any]]) -> list[CatalogRow]:
    """목록 스냅숏·수집 기록·목록 파일 행 → 공고 목록 행 (공고 ID마다 처음 것, ID 순)."""
    rows: dict[str, CatalogRow] = {}
    for rec in records:
        notice_id = rec.get("notice_id") or rec.get("house_manage_no")
        name = rec.get("name")
        if not notice_id or not isinstance(name, str) or not name.strip():
            continue
        region = rec.get("region")
        rows.setdefault(
            str(notice_id),
            CatalogRow(
                notice_id=str(notice_id),
                name=" ".join(name.split()),
                region=str(region) if region else None,
                notice_date=_parse_date(rec.get("notice_date")),
            ),
        )
    return [rows[k] for k in sorted(rows)]


def read_jsonl(paths: Sequence[str | Path]) -> Iterable[Mapping[str, Any]]:
    for path in paths:
        with Path(path).open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    yield json.loads(line)


@cache
def packaged_catalog(path: Path = CATALOG_PATH) -> tuple[CatalogRow, ...]:
    """패키지에 든 공고 목록 파일. 파일이 없으면 빈 목록(이름 해석을 하지 않는다)."""
    if not path.exists():
        _log.info("notice catalog file missing; notice names are not resolved")
        return ()
    return tuple(catalog_rows_from_records(read_jsonl([path])))


def merge_rows(primary: Iterable[CatalogRow], fallback: Iterable[CatalogRow]) -> list[CatalogRow]:
    """공고 ID마다 primary 행을 먼저, 없으면 fallback 행 (ID 순)."""
    rows: dict[str, CatalogRow] = {}
    for row in (*primary, *fallback):
        rows.setdefault(row.notice_id, row)
    return [rows[k] for k in sorted(rows)]


def _row_value(row: Any, key: str, index: int) -> Any:
    return row[key] if isinstance(row, Mapping) else row[index]


def catalog_rows_from_db(rows: Iterable[Any]) -> list[CatalogRow]:
    """CATALOG_ROWS_SQL 결과 (튜플 또는 dict 행) → 공고 목록 행."""
    out = []
    for row in rows:
        notice_date = _row_value(row, "notice_date", 3)
        out.append(
            CatalogRow(
                notice_id=str(_row_value(row, "notice_id", 0)),
                name=str(_row_value(row, "name", 1)),
                region=_row_value(row, "region", 2),
                notice_date=notice_date
                if isinstance(notice_date, date) or notice_date is None
                else _parse_date(notice_date),
            )
        )
    return out


def upsert_catalog(conn: Any, rows: Sequence[CatalogRow]) -> int:
    """게시본 DB의 공고 목록 테이블에 넣는다 (없으면 만든다). 새로 넣거나 바뀐 행 수.

    한 트랜잭션이다(행은 임시 표에 COPY로 한 번에 보낸 뒤 한 문장으로 합친다: 원격 왕복이
    행 수와 상관없다). 지우지는 않는다(창 밖·미적재 공고 이름도 남아야 한다).
    """
    with conn.transaction():
        conn.execute(CATALOG_DDL)
        if not rows:
            return 0
        conn.execute(
            f"CREATE TEMP TABLE IF NOT EXISTS {_CATALOG_STAGE} "
            "(notice_id text, name text, region text, notice_date date) ON COMMIT DROP"
        )
        with conn.cursor() as cur:
            with cur.copy(
                f"COPY {_CATALOG_STAGE} (notice_id, name, region, notice_date) FROM STDIN"
            ) as copy:
                for r in rows:
                    copy.write_row((r.notice_id, r.name, r.region, r.notice_date))
            cur.execute(_CATALOG_UPSERT_SQL)
            return max(cur.rowcount, 0)


def candidates(rows: Iterable[CatalogRow], published: set[str]) -> list[NoticeCandidate]:
    return [
        NoticeCandidate(
            notice_id=r.notice_id,
            name=r.name,
            region=r.region,
            notice_date=r.notice_date,
            indexed=r.notice_id in published,
        )
        for r in rows
    ]


def missing_published(rows: Iterable[CatalogRow], published: set[str]) -> int:
    """게시 공고 중 공고 목록 파일에 없는 수 (목록 파일이 오래됐다는 신호)."""
    return len(published - {r.notice_id for r in rows})


class PostgresNoticeResolver:
    """domain.NoticeResolver. 공고 목록(파일) + 게시 여부(DB)로 질문의 단지 이름을 찾는다.

    conn_factory: 호출마다 psycopg 연결(또는 풀의 pool.connection())을 주는 컨텍스트 매니저.
    rows: 공고 목록 (기본: 패키지의 파일).
    db_catalog: 게시본 DB의 공고 목록 테이블(CATALOG_TABLE)도 읽을지. None이면 rows를 주지 않았을
        때만 읽는다(서빙 기본값). 테이블 행이 파일 행보다 앞선다(모듈 설명).
    """

    def __init__(
        self,
        conn_factory: Callable[[], AbstractContextManager[Any]],
        *,
        rows: Sequence[CatalogRow] | None = None,
        db_catalog: bool | None = None,
        refresh_s: float = DEFAULT_REFRESH_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if refresh_s <= 0:
            raise ValueError("refresh_s는 0보다 커야 합니다")
        self._conn_factory = conn_factory
        self._rows = tuple(packaged_catalog() if rows is None else rows)
        self._db_catalog = rows is None if db_catalog is None else db_catalog
        self._refresh_s = refresh_s
        self._clock = clock
        self._lock = threading.Lock()
        self._catalog: NoticeCatalog | None = None
        self._loaded_at = 0.0

    def resolve(self, question: str) -> NoticeReference:
        return self.catalog().resolve(question)

    def indexed_window(self) -> tuple[date, date] | None:
        """게시 공고의 모집공고일 범위 (선택 메서드: 에이전트가 getattr로 부른다, prewarm처럼).

        NoticeResolver 계약 밖이다. 목록을 읽지 못하면 예외를 올린다(에이전트는 기간 없이 안내).
        """
        return self.catalog().indexed_window

    def list_published(
        self, region: str | None, limit: int = MAX_LIST
    ) -> tuple[tuple[NoticeCandidate, ...], int]:
        """시도(region, None이면 전국)의 게시 공고를 최근 공고 먼저 limit개까지와 총 건수
        (선택 메서드: 에이전트가 getattr로 부른다, indexed_window처럼). 목록 캐시를 읽는다.

        NoticeResolver 계약 밖이다. 목록을 읽지 못하면 예외를 올린다(에이전트는 목록 없이 예전처럼
        답한다).
        """
        return self.catalog().list_published(region, limit)

    def prewarm(self) -> None:
        """게시 여부를 미리 읽는다 (실패는 다음 resolve가 다시 시도)."""
        try:
            self.catalog()
        except Exception as exc:  # 데우기 실패는 요청을 막지 않는다
            _log.info("notice catalog prewarm failed: %s", type(exc).__name__)

    def catalog(self) -> NoticeCatalog:
        with self._lock:
            now = self._clock()
            if self._catalog is not None and now - self._loaded_at < self._refresh_s:
                return self._catalog
            if not self._rows and not self._db_catalog:
                self._catalog, self._loaded_at = NoticeCatalog(()), now
                return self._catalog
            try:
                published, db_rows = self._read_db()
                rows = merge_rows(db_rows, self._rows) if db_rows else list(self._rows)
                catalog = NoticeCatalog(candidates(rows, published))
            except Exception:
                if self._catalog is None:
                    raise
                _log.warning("published notice refresh failed; keeping the previous catalog")
                self._loaded_at = now
                return self._catalog
            self._catalog, self._loaded_at = catalog, now
            missing = missing_published(rows, published)
            if missing:
                _log.warning(
                    "notice catalog is stale: %d published notices are not in the catalog file",
                    missing,
                )
            return catalog

    def _read_db(self) -> tuple[set[str], list[CatalogRow]]:
        """(게시 공고 ID, DB 공고 목록 행). 한 연결에서 읽기 전용 질의 1~3번."""
        with self._conn_factory() as conn, conn.cursor() as cur:
            cur.execute(PUBLISHED_NOTICES_SQL)
            published = {str(_row_value(row, "notice_id", 0)) for row in cur.fetchall()}
            if not self._db_catalog:
                return published, []
            cur.execute(CATALOG_PRESENT_SQL)
            present = cur.fetchall()
            if not present or not _row_value(present[0], "present", 0):
                return published, []
            cur.execute(CATALOG_ROWS_SQL)
            return published, catalog_rows_from_db(cur.fetchall())


def write_catalog(rows: Sequence[CatalogRow], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="\n") as fh:
        for r in rows:
            fh.write(json.dumps(r.to_json(), ensure_ascii=False, separators=(",", ":")) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="청약홈 공고 목록(주택명) 파일을 만든다")
    parser.add_argument(
        "files", nargs="+", help="list-snapshot-*.jsonl, manifest.jsonl (우선순위 순)"
    )
    parser.add_argument("--out", type=Path, default=CATALOG_PATH, help="출력 JSONL 경로")
    args = parser.parse_args(argv)
    rows = catalog_rows_from_records(read_jsonl(args.files))
    write_catalog(rows, args.out)
    print(f"notice catalog: {len(rows)}건 -> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
