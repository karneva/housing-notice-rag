"""사람 검토지(CSV)를 채운 뒤 LLM 채점기와 사람 판정의 일치율을 낸다.

    python -m housing_rag.eval.answer_agreement \\
        eval/results/answer-eval-v1-human-review-blind.csv \\
        [--judge-csv eval/results/answer-eval-v1-human-review.csv] \\
        [--out eval/results/answer-eval-v1-human-agreement.md]

- 사람은 채점기 판정이 없는 블라인드 CSV(...-human-review-blind.csv)를 채운다. 채점기 판정은 같은
  id의 전체 CSV(--judge-csv, 없으면 '-blind'를 뗀 옆 파일)에서 가져온다. 전체 CSV에 바로 채워도
  된다(judge_* 열이 있으면 그대로 쓴다).
- 기준(directness·helpfulness·faithfulness·no_judgment)마다 사람 칸(human_<기준>)이 채워진 행만
  센다.
- 사람 칸 값: pass/fail (p/f, o/x, y/n, 1/0, 통과/실패도 받는다). 그 밖의 값은 빈칸으로 본다.
- 지표: 일치율, Cohen's kappa(우연 일치 보정), 혼동표(채점기 × 사람). 20건이라 구간이 넓다:
  일치율에 95% 부트스트랩 구간을 함께 낸다.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from housing_rag.eval.answer_judge import CRITERIA

_PASS = {"pass", "p", "o", "y", "yes", "1", "true", "통과", "합격"}
_FAIL = {"fail", "f", "x", "n", "no", "0", "false", "실패", "불합격"}


def parse_verdict(value: str | None) -> bool | None:
    v = (value or "").strip().lower()
    if v in _PASS:
        return True
    if v in _FAIL:
        return False
    return None


def cohen_kappa(pairs: Sequence[tuple[bool, bool]]) -> float | None:
    """두 평가자(이진) 판정 쌍의 Cohen's kappa. 기대 일치가 1이면(한쪽만 나옴) None."""
    n = len(pairs)
    if n == 0:
        return None
    observed = sum(1 for a, b in pairs if a == b) / n
    pa = sum(1 for a, _ in pairs if a) / n
    pb = sum(1 for _, b in pairs if b) / n
    expected = pa * pb + (1 - pa) * (1 - pb)
    if expected >= 1:
        return None
    return (observed - expected) / (1 - expected)


def agreement(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    from housing_rag.eval.answer_eval import bootstrap_ci

    out: dict[str, dict[str, Any]] = {}
    for c in CRITERIA:
        pairs: list[tuple[bool, bool]] = []
        for r in rows:
            human = parse_verdict(r.get(f"human_{c}"))
            judge = parse_verdict(r.get(f"judge_{c}"))
            if human is None or judge is None:
                continue
            pairs.append((judge, human))
        agree = [1.0 if a == b else 0.0 for a, b in pairs]
        ci = bootstrap_ci(agree)
        kappa = cohen_kappa(pairs)
        out[c] = {
            "n": len(pairs),
            "agreement": round(sum(agree) / len(agree), 4) if agree else None,
            "agreement_ci95": [round(ci[0], 4), round(ci[1], 4)] if ci else None,
            "kappa": None if kappa is None else round(kappa, 4),
            "judge_pass_human_pass": sum(1 for a, b in pairs if a and b),
            "judge_pass_human_fail": sum(1 for a, b in pairs if a and not b),
            "judge_fail_human_pass": sum(1 for a, b in pairs if not a and b),
            "judge_fail_human_fail": sum(1 for a, b in pairs if not a and not b),
        }
    return out


def read_review_csv(path: str | Path) -> list[dict[str, str]]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def default_judge_csv(path: str | Path) -> Path | None:
    p = Path(path)
    if p.stem.endswith("-blind"):
        return p.with_name(p.stem[: -len("-blind")] + p.suffix)
    return None


def merge_judge(
    human_rows: Sequence[Mapping[str, str]], judge_rows: Sequence[Mapping[str, str]]
) -> list[dict[str, str]]:
    """사람 행에 같은 id의 채점기 판정(judge_* 열)을 붙인다. 사람 행의 judge_* 값은 쓰지 않는다."""
    by_id = {r.get("id"): r for r in judge_rows}
    out = []
    for r in human_rows:
        merged = {k: v for k, v in r.items() if not (k or "").startswith("judge_")}
        judge = by_id.get(r.get("id")) or {}
        merged.update({k: v for k, v in judge.items() if (k or "").startswith("judge_")})
        out.append(merged)
    return out


def load_rows(path: str | Path, judge_csv: str | Path | None = None) -> list[dict[str, str]]:
    """사람 CSV를 읽고, judge_* 열이 없으면 채점기 CSV에서 붙인다."""
    rows = read_review_csv(path)
    has_judge = bool(rows) and any(k.startswith("judge_") for k in rows[0])
    source = Path(judge_csv) if judge_csv else (None if has_judge else default_judge_csv(path))
    if source is None:
        if not has_judge:
            raise SystemExit("채점기 판정이 없다: --judge-csv로 전체 검토지 CSV를 준다")
        return rows
    return merge_judge(rows, read_review_csv(source))


def render(result: Mapping[str, Mapping[str, Any]], *, source: str) -> str:
    lines = [
        f"# 채점기·사람 일치 ({source})",
        "",
        "| 기준 | n | 일치율 [95% 구간] | kappa | 채점기 pass·사람 fail | 채점기 fail·사람 pass |",
        "|---|---|---|---|---|---|",
    ]
    for c, r in result.items():
        if not r["n"]:
            lines.append(f"| {c} | 0 | - | - | - | - |")
            continue
        ci = r["agreement_ci95"]
        lines.append(
            f"| {c} | {r['n']} | {r['agreement']:.2f} [{ci[0]:.2f}, {ci[1]:.2f}] | "
            f"{'-' if r['kappa'] is None else f'{r["kappa"]:.2f}'} | "
            f"{r['judge_pass_human_fail']} | {r['judge_fail_human_pass']} |"
        )
    lines += [
        "",
        "채점기 pass·사람 fail이 많으면 채점기가 후하다(자기 선호 의심). "
        "kappa가 0.6 미만이면 그 기준의 채점기 통과율은 참고로만 읽는다.",
    ]
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="사람 검토지와 LLM 채점기의 일치율")
    p.add_argument("csv", help="채운 사람 검토지 CSV (블라인드 또는 전체)")
    p.add_argument(
        "--judge-csv",
        default=None,
        help="채점기 판정이 있는 전체 검토지 CSV (기본: 블라인드 CSV 이름에서 '-blind'를 뗀 파일)",
    )
    p.add_argument("--out", default=None, help="마크다운 결과 경로 (없으면 출력만)")
    args = p.parse_args(argv)
    result = agreement(load_rows(args.csv, args.judge_csv))
    text = render(result, source=Path(args.csv).as_posix())
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    print(text)
    return 0 if any(r["n"] for r in result.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
