"""답변 의견(answer_feedback) 요약 CLI. 읽기만 한다.

    .venv\\Scripts\\python.exe -m housing_rag.feedback_report [--database auto|neon|local]
        [--days 30] [--json]

평가(up/down)·사유 코드·답변 출처(llm/fallback/none)별 건수를 보인다. 저장된 값에는 질문·자유
입력·IP가 없다(store.ops). 접속 주소는 출력하지 않는다.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

from housing_rag.store.ops import FeedbackSummary, PostgresOpsStore

REASON_LABELS = {
    "wrong_citation": "근거(인용)가 틀림",
    "missing_info": "필요한 내용이 빠짐",
    "outdated": "정보가 오래됨",
    "judged_eligibility": "자격을 판정하는 듯함",
    "other": "기타",
    "none": "사유 없음",
}


def _ratio(part: int, total: int) -> str:
    return f"{part / total * 100:.0f}%" if total else "-"


def format_summary(summary: FeedbackSummary, days: int | None) -> str:
    period = f"최근 {days}일" if days else "전체 기간"
    total = summary.total
    lines = [f"답변 의견 ({period}): {total}건"]
    if not total:
        return lines[0]
    lines.append("평가")
    for rating, label in (("up", "👍 도움이 됨"), ("down", "👎 도움이 안 됨")):
        n = summary.by_rating.get(rating, 0)
        lines.append(f"  {label}: {n} ({_ratio(n, total)})")
    lines.append("사유")
    for reason, n in sorted(summary.by_reason.items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"  {REASON_LABELS.get(reason, reason)} [{reason}]: {n}")
    lines.append("답변 출처별 (👍 / 👎)")
    for source, counts in sorted(summary.by_source_rating.items()):
        up, down = counts.get("up", 0), counts.get("down", 0)
        lines.append(f"  {source}: {up} / {down} (👎 비율 {_ratio(down, up + down)})")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="답변 의견 요약 (읽기 전용)")
    parser.add_argument("--database", choices=("auto", "neon", "local"), default=None)
    parser.add_argument("--days", type=int, default=30, help="최근 N일 (0 = 전체)")
    parser.add_argument("--json", action="store_true", help="JSON으로 출력")
    parser.add_argument("--env-file", default=".env")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    from housing_rag.composition import DATABASE_CHOICE_ENV, select_database
    from housing_rag.llm.settings import load_env

    env: dict[str, Any] = dict(load_env(args.env_file))
    if args.database:
        env[DATABASE_CHOICE_ENV] = args.database
    url, name = select_database(env)
    if url is None:
        print("DB 주소가 없습니다 (NEON_DATABASE_URL 또는 DATABASE_URL).", file=sys.stderr)
        return 2
    import psycopg

    @contextmanager
    def connection() -> Any:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=10)
        try:
            yield conn
        finally:
            conn.close()

    since = datetime.now(UTC) - timedelta(days=args.days) if args.days > 0 else None
    try:
        summary = PostgresOpsStore(connection, migrate=False).feedback_summary(since)
    except Exception as exc:  # 메시지에 주소가 섞일 수 있어 유형만
        print(f"의견을 읽지 못했습니다 ({name}): {type(exc).__name__}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"days": args.days or None, **asdict(summary)}, ensure_ascii=False))
    else:
        print(format_summary(summary, args.days or None))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
