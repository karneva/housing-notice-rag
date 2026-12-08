"""임베딩 차원·저장 형식을 바꿨을 때 전국(1년 창) 색인 크기 예측. DB·API를 쓰지 않는다.

    python -m housing_rag.deploy.dimension_sizing
    python -m housing_rag.deploy.dimension_sizing --target <eval.run 결과 JSON> [...]

방법 (실측 두 가지를 잇는다)
  1. 전국 기준점: halfvec 512로 실제 적재한 1년 창. 166,952청크, 청크당 3,977 B, 그중 HNSW 901 B,
     청크 밖(문서 빈도 표·경쟁률·빈 DB) 19.7 MiB (eval/results/neon-plan-1y.md).
  2. 같은 세종 색인(6,103청크)을 저장 형식·차원만 바꿔 잰 평가 결과(eval/results/emb-*.json의
     config.corpus.storage_stats). 기준(halfvec 512)과 대상의 청크당 바이트 차이를 구한다.
  전국 청크당 바이트(대상) = 3,977 + [세종 청크당(대상) - 세종 청크당(halfvec 512)].
  HNSW도 같은 식(901 + 차이)이고, 'HNSW 없음'은 전체에서 HNSW 몫을 뺀 값이다.

가정
  - 저장 형식·차원이 바꾸는 것은 임베딩 열(힙/TOAST)과 HNSW뿐이다. 본문·GIN·B-tree는 그대로다.
  - 그 둘의 청크당 크기는 색인 규모와 무관하다. 근거: HNSW 청크당 크기가 세종 903 B, 전국
    901 B로 같다(halfvec 512). pgvector HNSW는 같은 벡터를 한 원소로 합치는데, 두 색인 모두
    고유 벡터가 청크의 약 66%다(세종: 4,026/6,103).
  - 크기는 벡터 값이 아니라 바이트 수로 정해진다. 근거: 3-small 512 vector와 bge-m3 1024
    halfvec(둘 다 임베딩 열 2,052 B)의 표·HNSW 크기가 바이트까지 같다. 그래서 bge-m3 1024로 잰
    값을 다른 1,024차원 모델(Upstage solar-embedding-2)의 크기로 쓴다.
  - 고유 벡터 비율이 모델마다 조금 다를 수 있다(다른 텍스트가 같은 벡터가 되는 일은 드물다).
  - Neon 쪽 페이지 오버헤드·WAL은 넣지 않았다(neon-plan-1y.md와 같은 단서).
같이 적는 값: deploy.sizing.estimated_bytes_per_chunk의 맞춤 계수(임의 벡터 8,000개 표본, 벡터
합치기 없음)로 낸 크기. publish의 크기 상한 검사는 실측값이 없는 조합에 이 값을 쓴다. halfvec
512에서 실측보다 약 25% 컸으므로 상한으로 읽는다.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from housing_rag.deploy.sizing import MIB, estimated_bytes_per_chunk
from housing_rag.store.schema import MAX_HNSW_DIM, check_storage

DEFAULT_BASE = "eval/results/emb-openai3s-512-halfvec-hybrid.json"
DEFAULT_TARGETS = (
    "eval/results/emb-bgem3-1024-halfvec-hybrid.json",
    "eval/results/emb-bgem3-1024-vector-hybrid.json",
)
NEON_FREE_LIMIT_MB = 1024.0  # 프로젝트당 1 GB (neon-plan-1y.md, 2026-12-05 확인)
DEFAULT_BUDGET_RATIO = 0.7  # publish 크기 상한(717 MiB)과 같은 여유
# 한도 대비 여유가 이보다 작으면 '들어간다'가 아니라 '경계'로 적는다. 이 추정은 세종의 청크당
# 차이를 행 구성이 다른 전국 색인에 그대로 더한 값이고 Neon 오버헤드·WAL이 빠져 있어, 몇 %의
# 여유는 오차 안이다.
BORDERLINE_MARGIN_RATIO = 0.05


@dataclass(frozen=True)
class NationalAnchor:
    """실제로 적재해 잰 전국 색인 (eval/results/neon-plan-1y.md, halfvec 512)."""

    chunks: int = 166_952
    bytes_per_chunk: float = 3977.0
    hnsw_bytes_per_chunk: float = 901.0  # 143.5 MiB / 166,952
    other_mb: float = 19.7  # 문서 빈도 표 8.8 + 경쟁률 2.3 + 그 밖 8.6
    storage: str = "halfvec"
    dim: int = 512


@dataclass(frozen=True)
class IndexSample:
    """작은 색인 하나의 실측 (평가 결과의 storage_stats)."""

    storage: str
    dim: int
    chunks: int
    total_bytes: int  # 힙 + TOAST + 모든 인덱스
    hnsw_bytes: int
    source: str = ""

    def __post_init__(self) -> None:
        check_storage(self.storage)
        if self.chunks <= 0 or self.dim <= 0:
            raise ValueError("chunks·dim은 양수")
        if not 0 <= self.hnsw_bytes <= self.total_bytes:
            raise ValueError("hnsw_bytes는 0 이상 total_bytes 이하")

    @property
    def per_chunk(self) -> float:
        return self.total_bytes / self.chunks

    @property
    def hnsw_per_chunk(self) -> float:
        return self.hnsw_bytes / self.chunks


@dataclass(frozen=True)
class NationalEstimate:
    storage: str
    dim: int
    hnsw_indexable: bool  # 이 저장 형식의 HNSW 차원 한도 안인가
    bytes_per_chunk: float  # HNSW 포함
    bytes_per_chunk_no_hnsw: float
    total_mb: float  # 청크 + 청크 밖 고정분
    total_mb_no_hnsw: float
    fit_bytes_per_chunk: float  # deploy.sizing 맞춤 계수 (상한)
    fit_total_mb: float
    limit_mb: float
    budget_mb: float
    source: str = ""

    @property
    def fits_limit(self) -> bool:
        return self.total_mb <= self.limit_mb

    @property
    def fits_budget(self) -> bool:
        return self.total_mb <= self.budget_mb

    @property
    def fits_limit_no_hnsw(self) -> bool:
        return self.total_mb_no_hnsw <= self.limit_mb

    @property
    def limit_margin_ratio(self) -> float:
        """한도 대비 남는 비율 (음수면 초과)."""
        return (self.limit_mb - self.total_mb) / self.limit_mb

    @property
    def limit_margin_ratio_no_hnsw(self) -> float:
        return (self.limit_mb - self.total_mb_no_hnsw) / self.limit_mb

    @property
    def borderline(self) -> bool:
        """한도 안이지만 여유가 BORDERLINE_MARGIN_RATIO 미만: 들어간다고 볼 수 없다."""
        return 0 <= self.limit_margin_ratio < BORDERLINE_MARGIN_RATIO

    @property
    def borderline_no_hnsw(self) -> bool:
        return 0 <= self.limit_margin_ratio_no_hnsw < BORDERLINE_MARGIN_RATIO

    def as_dict(self) -> dict[str, Any]:
        return asdict(self) | {
            "fits_limit": self.fits_limit,
            "fits_budget": self.fits_budget,
            "fits_limit_no_hnsw": self.fits_limit_no_hnsw,
            "limit_margin_ratio": round(self.limit_margin_ratio, 4),
            "borderline": self.borderline,
            "borderline_no_hnsw": self.borderline_no_hnsw,
        }


def scale_to_national(
    base: IndexSample,
    target: IndexSample,
    anchor: NationalAnchor | None = None,
    *,
    limit_mb: float = NEON_FREE_LIMIT_MB,
    budget_ratio: float = DEFAULT_BUDGET_RATIO,
) -> NationalEstimate:
    """기준(base)과 대상(target)의 청크당 차이를 전국 기준점에 더한다 (모듈 docstring의 식).

    base는 전국 기준점과 같은 (저장 형식, 차원)이고 target과 같은 색인(청크 수)이어야 한다.
    """
    anchor = anchor or NationalAnchor()
    if (base.storage, base.dim) != (anchor.storage, anchor.dim):
        raise ValueError(
            f"기준 색인은 전국 기준점과 같은 {anchor.storage} {anchor.dim}이어야 한다: "
            f"{base.storage} {base.dim}"
        )
    if base.chunks != target.chunks:
        raise ValueError(f"기준과 대상의 청크 수가 다르다: {base.chunks} != {target.chunks}")
    if not 0 < budget_ratio <= 1:
        raise ValueError("budget_ratio는 0 초과 1 이하")
    per_chunk = anchor.bytes_per_chunk + (target.per_chunk - base.per_chunk)
    hnsw = anchor.hnsw_bytes_per_chunk + (target.hnsw_per_chunk - base.hnsw_per_chunk)
    no_hnsw = per_chunk - hnsw
    fit = estimated_bytes_per_chunk(target.storage, target.dim)
    return NationalEstimate(
        storage=target.storage,
        dim=target.dim,
        hnsw_indexable=target.dim <= MAX_HNSW_DIM[target.storage],
        bytes_per_chunk=round(per_chunk, 1),
        bytes_per_chunk_no_hnsw=round(no_hnsw, 1),
        total_mb=round(anchor.chunks * per_chunk / MIB + anchor.other_mb, 1),
        total_mb_no_hnsw=round(anchor.chunks * no_hnsw / MIB + anchor.other_mb, 1),
        fit_bytes_per_chunk=round(fit, 1),
        fit_total_mb=round(anchor.chunks * fit / MIB + anchor.other_mb, 1),
        limit_mb=limit_mb,
        budget_mb=round(limit_mb * budget_ratio, 1),
        source=target.source,
    )


def sample_from_result(path: str | Path) -> IndexSample:
    """eval.run 결과 JSON에서 저장 형식·차원·크기를 읽는다."""
    config = json.loads(Path(path).read_text(encoding="utf-8"))["config"]
    stats = config["corpus"]["storage_stats"]
    embedding = config["embedding"]
    return IndexSample(
        storage=embedding["storage"],
        dim=int(embedding["dimension"]),
        chunks=int(stats["chunks"]),
        total_bytes=int(stats["table_total_bytes"]),
        hnsw_bytes=int(stats["vector_index_bytes"]),
        source=Path(path).name,
    )


def format_table(anchor: NationalAnchor, estimates: Sequence[NationalEstimate]) -> str:
    def yes(flag: bool) -> str:
        return "yes" if flag else "no"

    def within(fits: bool, borderline: bool) -> str:
        return "경계" if borderline else yes(fits)

    base_total = anchor.chunks * anchor.bytes_per_chunk / MIB + anchor.other_mb
    lines = [
        f"전국 {anchor.chunks:,}청크, 청크 밖 고정분 {anchor.other_mb} MiB. "
        f"기준점 {anchor.storage} {anchor.dim}: {anchor.bytes_per_chunk:,.0f} B/청크, "
        f"{base_total:,.1f} MiB (실측)",
        "",
        "| 저장 | 차원 | HNSW 가능 | B/청크 | 합계 MiB | 한도 안 | 70% 예산 안 "
        "| B/청크 (HNSW 없음) | 합계 MiB (HNSW 없음) | 한도 안 | 맞춤 계수 MiB (상한) "
        "| 세종 실측 |",
        "|---|---:|---|---:|---:|---|---|---:|---:|---|---:|---|",
    ]
    for e in estimates:
        lines.append(
            f"| {e.storage} | {e.dim} | {yes(e.hnsw_indexable)} | {e.bytes_per_chunk:,.0f} "
            f"| {e.total_mb:,.1f} | {within(e.fits_limit, e.borderline)} | {yes(e.fits_budget)} "
            f"| {e.bytes_per_chunk_no_hnsw:,.0f} | {e.total_mb_no_hnsw:,.1f} "
            f"| {within(e.fits_limit_no_hnsw, e.borderline_no_hnsw)} | {e.fit_total_mb:,.1f} "
            f"| {e.source} |"
        )
    if estimates:
        lines += [
            "",
            f"한도 {estimates[0].limit_mb:,.0f} MiB (Neon Free), "
            f"예산 {estimates[0].budget_mb:,.0f} MiB (publish 크기 상한과 같은 여유).",
            f"'경계'는 한도 안이지만 여유가 {BORDERLINE_MARGIN_RATIO:.0%} 미만이라는 뜻이다. 추정 "
            "오차(행 구성 차이, Neon 오버헤드·WAL 제외) 안이므로 들어간다고 보지 않는다.",
            "'세종 실측' 열은 B/청크를 가져온 평가 결과 파일이다. 그 파일의 임베딩 모델이 예측 "
            "대상 모델(예: Upstage)과 다르면 같은 차원·저장 형식의 실측을 대신 쓴 추정이지 대상 "
            "모델로 잰 값이 아니다.",
        ]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="임베딩 차원·저장 형식별 전국 색인 크기 예측")
    parser.add_argument("--base", default=DEFAULT_BASE, help="halfvec 512 평가 결과 JSON")
    parser.add_argument(
        "--target", nargs="+", default=list(DEFAULT_TARGETS), help="대상 평가 결과 JSON (여러 개)"
    )
    parser.add_argument("--chunks", type=int, default=NationalAnchor.chunks)
    parser.add_argument(
        "--other-mb",
        type=float,
        default=NationalAnchor.other_mb,
        help="청크 밖 고정분 MiB (문서 빈도 표·경쟁률 등). --chunks를 바꾸면 이 값도 다시 잰다",
    )
    parser.add_argument("--limit-mb", type=float, default=NEON_FREE_LIMIT_MB)
    parser.add_argument("--budget-ratio", type=float, default=DEFAULT_BUDGET_RATIO)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    anchor = NationalAnchor(chunks=args.chunks, other_mb=args.other_mb)
    base = sample_from_result(args.base)
    estimates = [
        scale_to_national(
            base,
            sample_from_result(path),
            anchor,
            limit_mb=args.limit_mb,
            budget_ratio=args.budget_ratio,
        )
        for path in args.target
    ]
    if args.json:
        payload = {"anchor": asdict(anchor), "estimates": [e.as_dict() for e in estimates]}
        print(json.dumps(payload, ensure_ascii=False, indent=1))
    else:
        print(format_table(anchor, estimates))
    return 0


if __name__ == "__main__":
    sys.exit(main())
