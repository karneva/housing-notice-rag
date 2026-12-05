"""Neon 적재 계획 (dry-run 전용): 최근 몇 달이 용량 예산 안에 드는지 로컬 실측으로 계산한다.

    python -m housing_rag.deploy.neon_plan --name neon-plan-1y [--budget-mb 717]

원본(로컬 DATABASE_URL, 게시본)만 읽는다. 원격(Neon)에는 연결하지 않는다. 로컬이 아닌 주소면
거부한다. 결과: eval/results/<name>.json / .md.

계산
- 후보 --since: 공고 기준월(공고의 문서 base_date 중 가장 늦은 날의 달) 첫날을 최근 달부터
  거꾸로, 그리고 말뭉치의 가장 이른 base_date(전체 창). deploy.publish는 base_date >= since인
  문서가 하나라도 있는 공고를 옮기므로 공고 단위로 같은 규칙을 쓴다.
- 청크: 실측 관계 크기를 행에 나눈다. heap + TOAST는 공고별 pg_column_size 합의 비율로,
  인덱스(HNSW, GIN, B-tree)는 행 수 비율로. GIN은 적재 경로(행마다 갱신)로 자란 크기다.
  새로 만든 GIN 크기를 --fresh-gin-bytes로 주면 REINDEX 뒤 절약분도 적는다.
- 작은 테이블(배치·공고·문서·버전·정정 박스·경쟁률·지역 지표): publish와 같은 원본 SELECT로
  옮길 행 수를 세고, 로컬 테이블의 행당 전체 바이트(인덱스 포함)를 곱한다.
- 검색 토큰 문서 빈도(search_token_df): 창 안의 검색 가능한 청크에 나오는 고유 토큰 수 x 토큰당
  바이트(로컬 표를 VACUUM FULL로 압축한 실측; 원격 첫 게시는 빈 표에 INSERT만 하므로 압축 상태와
  같다). 고유 토큰 수는 토큰마다 '나오는 가장 늦은 공고 기준일'을 한 번에 세어 얻는다.
- 고정분: 빈 DB(template1 크기), 한 행짜리 표(schema_meta·serving_pointer·search_token_stats·
  chunk_closures·publish_runs).
- publish 상한 검사: deploy.publish.estimate_target_bytes(dry-run과 같은 입력)도 함께 적는다.
  실제 게시는 이 값이 --max-target-mb를 넘으면 거부되므로 계획은 두 값이 모두 예산 안이어야 한다.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import psycopg

from housing_rag.deploy.connection import DeployError, redact, resolve_env_url
from housing_rag.store import repository as repo
from housing_rag.store import schema

MIB = 1024 * 1024
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
ONE_ROW_TABLES = (
    "schema_meta",
    "serving_pointer",
    schema.SEARCH_TOKEN_STATS_TABLE,
    "chunk_closures",
)
# publish_runs는 원본에 없다: 한 행짜리 표와 같은 크기로 본다 (힙·TOAST·기본키 각 1쪽 남짓).
PUBLISH_RUNS_BYTES = 65536

# 공고 기준일: 공고의 문서 base_date 중 가장 늦은 날 (publish의 범위 규칙과 같은 단위)
NOTICE_KEYS_SQL = """
SELECT n.notice_id, max(d.base_date) AS key_date
  FROM notices n JOIN documents d ON d.notice_id = n.notice_id
 WHERE n.published_version IS NOT NULL
 GROUP BY n.notice_id"""

# 공고별 청크 행 수와 행 바이트(pg_column_size, 압축 뒤 값) — 게시된 배치의 행 (publish가 옮기는 행)
NOTICE_CHUNK_WEIGHTS_SQL = """
SELECT c.notice_id, count(*) AS n, coalesce(sum(pg_column_size(c.*)), 0) AS w
  FROM chunks c
  JOIN ingest_batches b ON b.batch_id = c.batch_id
  JOIN serving_pointer sp ON sp.id = 1
 WHERE b.publish_seq <= sp.publish_seq
 GROUP BY c.notice_id"""


def token_latest_sql() -> str:
    """토큰마다 그 토큰이 나오는 검색 가능 청크의 가장 늦은 공고 기준일, 그 날짜별 토큰 수."""
    from housing_rag.store.repository import citable_section_sql

    return f"""
WITH keys AS ({NOTICE_KEYS_SQL}),
latest AS (
    SELECT tok.token, max(k.key_date) AS key_date
      FROM chunks c
      CROSS JOIN LATERAL unnest(tsvector_to_array({schema.keyword_tsvector_sql("c")})) AS tok(token)
      JOIN keys k ON k.notice_id = c.notice_id
      JOIN ingest_batches b ON b.batch_id = c.batch_id
      JOIN serving_pointer sp ON sp.id = 1
     WHERE b.publish_seq <= sp.publish_seq
       AND c.valid_to_version IS NULL
       AND {citable_section_sql("c")}
     GROUP BY tok.token)
SELECT key_date, count(*) FROM latest GROUP BY key_date"""


@dataclass
class Measured:
    """로컬 실측 (바이트)."""

    chunk_rows: int
    chunk_heap_toast: int
    chunk_indexes: dict[str, int]
    chunk_weight_total: int
    table_bytes: dict[str, int]
    table_rows: dict[str, int]
    token_df_bytes_per_token: float
    empty_db_bytes: int
    fresh_gin_bytes: int | None = None

    @property
    def chunk_total(self) -> int:
        return self.chunk_heap_toast + sum(self.chunk_indexes.values())

    @property
    def bytes_per_chunk(self) -> float:
        return self.chunk_total / self.chunk_rows if self.chunk_rows else 0.0

    def per_row(self, table: str) -> float:
        rows = self.table_rows.get(table, 0)
        return self.table_bytes.get(table, 0) / rows if rows else 0.0


@dataclass
class Candidate:
    since: str
    notices: int
    chunk_rows: int
    months: int
    breakdown_mib: dict[str, float] = field(default_factory=dict)
    measured_mib: float = 0.0
    publish_estimate_mib: float = 0.0
    fits_measured: bool = False
    fits_publish_guard: bool = False


def candidate_dates(key_dates: Sequence[date]) -> list[date]:
    """최근 달 첫날부터 거꾸로, 마지막은 가장 이른 기준일 (전체 창). 중복 없이 내림차순."""
    if not key_dates:
        return []
    months = sorted({d.replace(day=1) for d in key_dates}, reverse=True)
    earliest = min(key_dates)
    out = [m for m in months if m > earliest]
    out.append(earliest)
    return out


def allocate_chunks(
    measured: Measured, rows: int, weight: int, *, fresh_gin: bool = False
) -> dict[str, float]:
    """창의 청크 바이트: heap+TOAST는 행 바이트 비율, 인덱스는 행 수 비율."""
    share_w = weight / measured.chunk_weight_total if measured.chunk_weight_total else 0.0
    share_n = rows / measured.chunk_rows if measured.chunk_rows else 0.0
    out = {"chunks_heap_toast": measured.chunk_heap_toast * share_w}
    for name, size in measured.chunk_indexes.items():
        if fresh_gin and name == "gin" and measured.fresh_gin_bytes:
            size = measured.fresh_gin_bytes
        out[f"chunks_{name}"] = size * share_n
    return out


def _relation_bytes(conn: psycopg.Connection, table: str) -> tuple[int, int]:
    row = conn.execute(
        "SELECT pg_total_relation_size(c.oid), "
        "(SELECT count(*) FROM " + pg_ident(table) + ") "
        "FROM pg_class c WHERE c.oid = to_regclass(%s)",
        (table,),
    ).fetchone()
    return (int(row[0]), int(row[1])) if row else (0, 0)


def pg_ident(name: str) -> str:
    if not name.isidentifier():
        raise ValueError(f"식별자: {name!r}")
    return name


def measure_local(conn: psycopg.Connection, *, fresh_gin_bytes: int | None) -> Measured:
    from housing_rag.deploy.publish import SMALL_TABLES

    row = conn.execute(
        """
        SELECT pg_relation_size(c.oid)
               + coalesce(pg_relation_size(c.reltoastrelid), 0)
               + coalesce((SELECT sum(pg_relation_size(i.indexrelid)) FROM pg_index i
                            WHERE i.indrelid = c.reltoastrelid), 0)
          FROM pg_class c WHERE c.oid = to_regclass('chunks')"""
    ).fetchone()
    heap_toast = int(row[0]) if row else 0
    indexes: dict[str, int] = {}
    for name, size in conn.execute(
        """
        SELECT i.relname, pg_relation_size(i.oid)
          FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid
         WHERE x.indrelid = to_regclass('chunks')"""
    ).fetchall():
        key = (
            "hnsw"
            if name == schema.VECTOR_INDEX_NAME
            else "gin"
            if name == schema.KEYWORD_INDEX_NAME
            else "btree"
        )
        indexes[key] = indexes.get(key, 0) + int(size)
    weights = conn.execute(f"SELECT sum(n), sum(w) FROM ({NOTICE_CHUNK_WEIGHTS_SQL}) s").fetchone()
    table_bytes: dict[str, int] = {}
    table_rows: dict[str, int] = {}
    for table in [s.table for s in SMALL_TABLES] + list(ONE_ROW_TABLES):
        table_bytes[table], table_rows[table] = _relation_bytes(conn, table)
    df_bytes, df_rows = _relation_bytes(conn, schema.SEARCH_TOKEN_DF_TABLE)
    empty = conn.execute("SELECT pg_database_size('template1')").fetchone()
    return Measured(
        chunk_rows=int(weights[0] or 0) if weights else 0,
        chunk_heap_toast=heap_toast,
        chunk_indexes=indexes,
        chunk_weight_total=int(weights[1] or 0) if weights else 0,
        table_bytes=table_bytes,
        table_rows=table_rows,
        token_df_bytes_per_token=df_bytes / df_rows if df_rows else 0.0,
        empty_db_bytes=int(empty[0]) if empty else 0,
        fresh_gin_bytes=fresh_gin_bytes,
    )


def plan(
    conn: psycopg.Connection,
    measured: Measured,
    *,
    budget_bytes: int,
    storage: str,
    log: Any = print,
) -> tuple[list[Candidate], dict[str, Any]]:
    """후보 since마다 실측 예상 크기와 publish 상한 검사 값."""
    from housing_rag.deploy.publish import (
        SMALL_TABLES,
        _count_source,
        chunks_spec,
        estimate_target_bytes,
        read_source_snapshot,
    )

    keys = {str(nid): d for nid, d in conn.execute(NOTICE_KEYS_SQL).fetchall()}
    weights = {
        str(nid): (int(n), int(w))
        for nid, n, w in conn.execute(NOTICE_CHUNK_WEIGHTS_SQL).fetchall()
    }
    started = time.perf_counter()
    token_dates = [(d, int(n)) for d, n in conn.execute(token_latest_sql()).fetchall()]
    token_seconds = round(time.perf_counter() - started, 1)
    spec = repo.embedding_spec(conn)
    if spec is None:
        raise DeployError("원본에 chunks.embedding 열이 없다")
    out: list[Candidate] = []
    months_seen: set[date] = set()
    for since in candidate_dates(list(keys.values())):
        ids = [nid for nid, d in keys.items() if d >= since]
        months_seen = {keys[nid].replace(day=1) for nid in ids}
        rows = sum(weights.get(nid, (0, 0))[0] for nid in ids)
        weight = sum(weights.get(nid, (0, 0))[1] for nid in ids)
        snap = read_source_snapshot(conn, since)
        params = snap.params(since)
        small_rows: dict[str, int] = {}
        small_raw = 0
        for table_spec in SMALL_TABLES:
            n, nbytes = _count_source(conn, table_spec, params)
            small_rows[table_spec.table] = n
            small_raw += nbytes
        chunk_rows, _ = _count_source(conn, chunks_spec(snap.spec.storage), params)
        if chunk_rows != rows:  # pragma: no cover - 같은 범위 규칙이면 같다
            log(f"주의: since {since} 청크 행 {chunk_rows} != 공고별 합 {rows}")
        breakdown = allocate_chunks(measured, rows, weight)
        for table, n in small_rows.items():
            breakdown[table] = n * measured.per_row(table)
        vocab = sum(n for d, n in token_dates if d >= since)
        breakdown[schema.SEARCH_TOKEN_DF_TABLE] = vocab * measured.token_df_bytes_per_token
        breakdown["one_row_tables"] = (
            sum(measured.table_bytes.get(t, 0) for t in ONE_ROW_TABLES) + PUBLISH_RUNS_BYTES
        )
        breakdown["empty_database"] = measured.empty_db_bytes
        total = sum(breakdown.values())
        guard = estimate_target_bytes(chunk_rows, storage, spec.dim, small_raw)
        cand = Candidate(
            since=since.isoformat(),
            notices=len(ids),
            chunk_rows=chunk_rows,
            months=len(months_seen),
            breakdown_mib={k: round(v / MIB, 2) for k, v in breakdown.items()},
            measured_mib=round(total / MIB, 1),
            publish_estimate_mib=round(guard / MIB, 1),
            fits_measured=total <= budget_bytes,
            fits_publish_guard=guard <= budget_bytes,
        )
        cand.breakdown_mib["token_df_vocab"] = vocab
        out.append(cand)
        log(
            f"since {since}: notices {len(ids)}, chunks {chunk_rows:,}, "
            f"measured {cand.measured_mib} MiB, publish estimate {cand.publish_estimate_mib} MiB"
        )
    return out, {"token_latest_seconds": token_seconds}


def choose(candidates: Sequence[Candidate]) -> Candidate | None:
    """두 값(실측·publish 상한 검사)이 모두 예산 안인 후보 중 가장 넓은 창."""
    fitting = [c for c in candidates if c.fits_measured and c.fits_publish_guard]
    return min(fitting, key=lambda c: c.since) if fitting else None


def derived_notes(
    candidates: Sequence[Candidate], chosen: Candidate | None, measured: Measured, budget_mib: float
) -> list[str]:
    """계획에서 바로 나오는 메모: 여유, 달마다 느는 크기, GIN을 새로 만들 때 절약분."""
    notes: list[str] = []
    ordered = sorted(candidates, key=lambda c: c.since, reverse=True)
    deltas = sorted(
        later.measured_mib - earlier.measured_mib
        for earlier, later in zip(ordered, ordered[1:], strict=False)
    )
    if chosen and deltas:
        median = deltas[len(deltas) // 2]
        margin = budget_mib - chosen.measured_mib
        notes.append(
            f"margin {margin:.1f} MiB; one month adds {deltas[0]:.0f}-{deltas[-1]:.0f} MiB "
            f"(median {median:.0f}), so about {margin / median:.1f} median months of new notices "
            "fit before older months must be dropped (publish only removes data with --replace)"
        )
    if chosen and measured.fresh_gin_bytes and "gin" in measured.chunk_indexes:
        saved = (
            (measured.chunk_indexes["gin"] - measured.fresh_gin_bytes)
            * chosen.chunk_rows
            / measured.chunk_rows
            / MIB
        )
        notes.append(
            f"The first publish into an empty target drops the GIN and HNSW indexes and rebuilds "
            f"them after the merge, so its keyword GIN should be about {saved:.1f} MiB smaller "
            "than the locally grown one counted above (a conservative margin). REINDEX the "
            "keyword GIN only if later incremental publishes, which update it row by row, grow it"
        )
    return notes


def publish_command(since: str, *, storage: str, dry_run: bool = True) -> str:
    return (
        "python -m housing_rag.deploy.publish --source-env DATABASE_URL "
        f"--target-env NEON_DIRECT_URL --since {since} --storage {storage}"
        + (" --dry-run" if dry_run else "")
    )


def to_markdown(result: dict[str, Any]) -> str:
    m = result["measured"]
    lines = [
        f"# {result['name']}",
        "",
        f"Budget {result['budget_mib']} MiB (70% of the 1 GB Neon Free project cap). "
        f"Source: local `{result['source_schema']}` (read only). Storage {result['storage']}.",
        "",
        "## Local measurements",
        "",
        f"- chunks: {m['chunk_rows']:,} rows, {m['chunk_total_mib']} MiB "
        f"= {m['bytes_per_chunk']:,} B/chunk (heap+TOAST {m['chunk_heap_toast_mib']} MiB; "
        + ", ".join(f"{k} {v} MiB" for k, v in m["chunk_indexes_mib"].items())
        + ")",
    ]
    if m.get("fresh_gin_mib"):
        lines.append(
            f"- GIN rebuilt from scratch: {m['fresh_gin_mib']} MiB "
            f"(vs {m['chunk_indexes_mib'].get('gin')} MiB grown by the load path)"
        )
    lines += [
        f"- search_token_df: {m['token_df_bytes_per_token']} B/token (after VACUUM FULL)",
        f"- empty database (template1): {m['empty_db_mib']} MiB",
        "",
        "## Most recent months back from the newest",
        "",
        "| --since | months | notices | chunks | chunks MiB | df MiB | competition MiB "
        "| other MiB | measured MiB | publish guard MiB | fits |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for c in result["candidates"]:
        b = c["breakdown_mib"]
        chunk_mib = sum(v for k, v in b.items() if k.startswith("chunks_"))
        other = (
            c["measured_mib"]
            - chunk_mib
            - b[schema.SEARCH_TOKEN_DF_TABLE]
            - b.get("competition_records", 0)
        )
        fits = (
            "yes"
            if c["fits_measured"] and c["fits_publish_guard"]
            else "measured only"
            if c["fits_measured"]
            else "no"
        )
        lines.append(
            f"| {c['since']} | {c['months']} | {c['notices']} | {c['chunk_rows']:,} "
            f"| {chunk_mib:.1f} | {b[schema.SEARCH_TOKEN_DF_TABLE]:.1f} "
            f"| {b.get('competition_records', 0):.1f} | {other:.1f} | {c['measured_mib']} "
            f"| {c['publish_estimate_mib']} | {fits} |"
        )
    chosen = result.get("chosen")
    lines += ["", "## Plan", ""]
    if chosen:
        lines += [
            f"- since {chosen['since']}: {chosen['months']} months, {chosen['notices']} notices, "
            f"{chosen['chunk_rows']:,} chunks, measured {chosen['measured_mib']} MiB "
            f"(margin {round(result['budget_mib'] - chosen['measured_mib'], 1)} MiB), "
            f"publish guard {chosen['publish_estimate_mib']} MiB",
            "",
            "```",
            result["command_dry_run"],
            result["command"],
            "```",
        ]
    else:
        lines.append("- no window fits")
    for note in result.get("notes", []):
        lines.append(f"- {note}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Neon 적재 계획 (원본만 읽는다)")
    p.add_argument("--name", required=True)
    p.add_argument("--source-env", default="DATABASE_URL")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--source-schema", default="public")
    p.add_argument("--budget-mb", type=int, default=717, help="MiB (기본: 1 GB의 70%%)")
    p.add_argument("--storage", choices=schema.EMBEDDING_STORAGES, default="halfvec")
    p.add_argument("--fresh-gin-bytes", type=int, default=None, help="새로 만든 GIN 크기 실측")
    p.add_argument("--note", action="append", default=[], help="보고서에 덧붙일 메모")
    p.add_argument("--results-dir", default="eval/results")
    args = p.parse_args(argv)
    if not args.source_schema.isidentifier():
        p.error(f"--source-schema: {args.source_schema!r}")
    try:
        url = resolve_env_url(args.source_env, args.env_file)
        if urlparse(url).hostname not in LOCAL_HOSTS:
            raise DeployError(f"{args.source_env}가 로컬 DB가 아니다 (이 도구는 로컬만 읽는다)")
        conn = psycopg.connect(url, autocommit=False)
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        conn.read_only = True
        try:
            conn.execute(f"SET search_path TO {args.source_schema}")
            measured = measure_local(conn, fresh_gin_bytes=args.fresh_gin_bytes)
            budget = args.budget_mb * MIB
            candidates, timing = plan(conn, measured, budget_bytes=budget, storage=args.storage)
        finally:
            conn.rollback()
            conn.close()
    except (DeployError, psycopg.Error, ValueError) as exc:
        print(f"neon_plan 실패: {redact(exc)}", file=sys.stderr)
        return 1
    chosen = choose(candidates)
    result: dict[str, Any] = {
        "name": args.name,
        "budget_mib": args.budget_mb,
        "source_schema": args.source_schema,
        "storage": args.storage,
        "measured": {
            "chunk_rows": measured.chunk_rows,
            "chunk_total_mib": round(measured.chunk_total / MIB, 1),
            "bytes_per_chunk": round(measured.bytes_per_chunk, 1),
            "chunk_heap_toast_mib": round(measured.chunk_heap_toast / MIB, 1),
            "chunk_indexes_mib": {k: round(v / MIB, 1) for k, v in measured.chunk_indexes.items()},
            "fresh_gin_mib": (
                round(measured.fresh_gin_bytes / MIB, 1) if measured.fresh_gin_bytes else None
            ),
            "table_bytes": measured.table_bytes,
            "table_rows": measured.table_rows,
            "token_df_bytes_per_token": round(measured.token_df_bytes_per_token, 1),
            "empty_db_mib": round(measured.empty_db_bytes / MIB, 2),
            **timing,
        },
        "candidates": [asdict(c) for c in candidates],
        "chosen": asdict(chosen) if chosen else None,
        "command_dry_run": publish_command(chosen.since, storage=args.storage) if chosen else None,
        "command": (
            publish_command(chosen.since, storage=args.storage, dry_run=False) if chosen else None
        ),
        "notes": derived_notes(candidates, chosen, measured, args.budget_mb) + args.note,
    }
    out = Path(args.results_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{args.name}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    path.with_suffix(".md").write_text(to_markdown(result), encoding="utf-8")
    print(to_markdown(result))
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
