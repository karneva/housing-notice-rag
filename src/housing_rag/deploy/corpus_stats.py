"""배포용 말뭉치(최근 1년치 공고) 준비 통계: 임베딩 없이 parse → chunk → validate → 정정 박스 분석.

    python -m housing_rag.deploy.corpus_stats --since 2025-12-05 --until 2026-12-05 \\
        [--manifest data/raw/applyhome-national/manifest.jsonl] [--jobs 6] \\
        [--list-snapshot data/raw/applyhome-national/list-snapshot-202512-202612.jsonl] \\
        [--bge-m3-tokenizer] [--measure-storage] \\
        [--json-out eval/results/corpus-1y-stats.json] [--md-out eval/results/corpus-1y-stats.md]

무엇을 하나
- 선택: manifest의 모집공고일(notice_date)이 since 이상 until 미만인 문서 (until은 제외: 하루가
  두 번 세지지 않게). 원공고·정정공고(정정 대상 없는 정정 반영본 포함)·파일 없음 수를 센다.
  LH청약플러스 공고(no_attachment_lh.txt: 청약홈에 공고문 파일이 없음)는 날짜가 manifest에
  없으므로, 목록 스냅숏(--list-snapshot: collect_applyhome.iter_notices가 읽은 목록 행 JSONL)이
  있으면 그 날짜로 창 안인지 가른다. 스냅숏에 없는 번호는 '날짜 모름'이다.
- 파싱: eval.corpus.parse_documents와 같은 캐시(eval/.cache/blocks, 키 = 체크섬 + 파서 소스 해시)를
  쓴다. --jobs > 1이면 문서마다 별도 프로세스에서 같은 함수를 부른다.
- 청킹·박스·검증: 적재 경로(wiring._chunk, wiring._validation_failure)와 같은 순수 함수를 같은
  인자로 부른다 (analyze_correction_box(is_correction=정정공고) → chunk_blocks(wiring의 크기,
  지역 메타데이터) → mark_correction_chunks → validate_batch). DB 대신 앞에서 통과한 문서들을
  '이미 알려진 문서·공고'로 넘긴다 (기준일 순). wiring.py는 import하지 않는다(DB 의존 없이 돈다):
  청킹 크기는 아래 상수로 맞추고, 테스트가 wiring 값과 같은지 확인한다.
- 격리 이유 코드: missing_file, parse_error, correction_box:<correction_notice.PROBLEM_*>,
  validation:<validation.IssueCode>, store:nul_byte_in_text (청크에 NUL 문자가 있어 PostgreSQL이
  행을 거부한다). 지금은 청킹 입구(chunking.sanitize_blocks)가 NUL 등 C0 제어 문자를 공백으로
  바꾸고 검증(validation:control_characters)이 남은 것을 막으므로, 이 이유는 안전망으로만 남는다.
- 통계 (통과 문서의 청크 = 적재될 행): 종류별(text/table, 캡션 머리가 붙은 표 조각), 정정 박스
  구역별, 길이 분포, 같은 공고 안·공고 사이 완전 중복 비율(임베딩 캐시와 같은 정규화:
  store.embedding_cache.normalise_text), 임베딩할 고유 텍스트 수와 토큰 추정.
- 토큰: tiktoken(cl100k_base)이 있으면 그것으로, 없으면 글자 수 / 1.6 추정 (어느 쪽인지 기록).
  --bge-m3-tokenizer면 로컬 캐시의 BAAI/bge-m3 토크나이저로 정확히 센다(내려받지 않는다).
- 비용·시간: text-embedding-3-small은 llm/prices.toml 단가로, 호스팅 bge-m3는 단가를 모르므로
  None(가입할 때 확인할 것), 로컬 bge-m3 CPU는 측정 속도(초당 텍스트 수)로 낸다.
- 저장 용량: deploy.sizing의 실측 계수(BYTES_PER_CHUNK_FIT)로 행 수 x 청크당 바이트를 낸다.
  --measure-storage면 로컬 DB(DATABASE_URL)의 임시 스키마에 이 말뭉치 청크를 실제 적재 경로로
  넣어 잰다(sizing.measure_storage, 끝나면 스키마를 지운다). '식 인덱스' 모양(저장 tsvector 열
  없이 GIN을 식으로 만듦)은 잰 행 크기에서 search_tokens 열의 평균 저장 크기를 뺀 값이다.
  GIN 크기는 같다고 본다 (같은 tsvector 값을 색인하므로).

출력에는 공고 번호·문서 ID·통계만 남긴다. 접속 주소는 deploy.connection.redact로 가린다.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from housing_rag.domain import META_REGION, BlockKind, Chunk, DocumentKind, ParsedBlock
from housing_rag.ingest.chunking import CHUNK_MAX_CHARS, CHUNK_OVERLAP_CHARS
from housing_rag.llm.settings import DEFAULT_OPENAI_EMBEDDING_MODEL

DEFAULT_MANIFEST = Path("data/raw/applyhome-national/manifest.jsonl")
NO_ATTACHMENT_NAME = "no_attachment_lh.txt"
DEFAULT_CACHE_DIR = Path("eval/.cache")
CHARS_PER_TOKEN = 1.6  # tiktoken이 없을 때 쓰는 기본 추정치 (작업 지시의 규칙)
# 실측 보정: eval/results/embedding-ledger.json의 text-embedding-3-small 사용량 1,742,037토큰 /
# 같은 세종 평가 말뭉치 고유 텍스트 4,013개(지금 청킹으로 4,014개)의 글자 수 1,839,809자.
# 한국어 공고문은 글자당 토큰이 1.6자보다 훨씬 많다 (청구 기준은 이쪽이 더 가깝다).
MEASURED_OPENAI_CHARS_PER_TOKEN = 1.056
OPENAI_CALIBRATION_SOURCE = (
    "embedding-ledger.json text-embedding-3-small: 1,742,037 billed tokens for the Sejong eval "
    "corpus (4,013 texts, 1,839,809 chars) = 1.056 chars/token"
)
OPENAI_MAX_INPUT_TOKENS = 8192
LOCAL_BGE_M3_TEXTS_PER_SECOND = 1.46  # 측정: 4,013개 / 2,744.6초 (CPU 8스레드, batch 8)
LOCAL_REFERENCE_MEAN_CHARS = 458.4  # 그 측정 텍스트의 평균 글자 수 (길이 보정용)
LENGTH_BUCKETS = (100, 200, 400, 600, 800, 1000, 1500, 2000)
BODY = "body"  # 정정 박스 밖 청크의 구역 이름 (metadata에 section 키가 없음)


@dataclass(frozen=True)
class StorageConfig:
    label: str
    storage: str
    dim: int


DEFAULT_STORAGE_CONFIGS = (
    StorageConfig("hashing-256-vector", "vector", 256),
    StorageConfig("openai-3-small-512-halfvec", "halfvec", 512),
    StorageConfig("bge-m3-1024-halfvec", "halfvec", 1024),
)


# ---------------------------------------------------------------------------
# 선택
# ---------------------------------------------------------------------------


@dataclass
class Selection:
    records: list[dict[str, Any]]
    counts: dict[str, int]
    missing_files: list[str]
    no_attachment: dict[str, Any]


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def in_window(value: str | None, since: date, until: date) -> bool:
    if not value:
        return False
    return since <= date.fromisoformat(value) < until


def read_notice_ids(path: Path) -> list[str]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [t.strip() for t in lines if t.strip() and not t.startswith("#")]


def select_records(
    rows: Sequence[Mapping[str, Any]],
    since: date,
    until: date,
    root: Path,
    *,
    no_attachment_ids: Sequence[str] = (),
    list_snapshot: Sequence[Mapping[str, Any]] = (),
) -> Selection:
    """모집공고일이 [since, until)인 manifest 행과 종류·파일 없음·LH 공고 수."""
    records = [dict(r) for r in rows if in_window(r.get("notice_date"), since, until)]
    records.sort(key=lambda r: (r["notice_date"], r["notice_id"], r["document_id"]))
    kinds = Counter(r.get("kind", "original") for r in records)
    reissues = sum(
        1 for r in records if r.get("kind") == "correction" and not r.get("corrects_document_id")
    )
    missing = [r["document_id"] for r in records if not (root / str(r["path"])).exists()]
    listed = {str(r.get("house_manage_no")): r.get("notice_date") for r in list_snapshot}
    manifest_notices = {str(r["notice_id"]) for r in rows}
    lh_in, lh_out, lh_unknown = [], [], []
    for notice_id in no_attachment_ids:
        when = listed.get(notice_id)
        if when is None:
            lh_unknown.append(notice_id)
        elif in_window(when, since, until):
            lh_in.append(notice_id)
        else:
            lh_out.append(notice_id)
    unlisted = sorted(
        str(r.get("house_manage_no"))
        for r in list_snapshot
        if in_window(r.get("notice_date"), since, until)
        and str(r.get("house_manage_no")) not in manifest_notices
        and str(r.get("house_manage_no")) not in set(no_attachment_ids)
    )
    snapshot_in = sum(1 for r in list_snapshot if in_window(r.get("notice_date"), since, until))
    return Selection(
        records=records,
        counts={
            "documents": len(records),
            "notices": len({r["notice_id"] for r in records}),
            "originals": kinds.get("original", 0),
            "corrections": kinds.get("correction", 0),
            "corrections_without_target": reissues,
            "missing_files": len(missing),
        },
        missing_files=missing,
        no_attachment={
            "listed_total": len(no_attachment_ids),
            "in_window": len(lh_in),
            "outside_window": len(lh_out),
            "date_unknown": len(lh_unknown),
            "in_window_ids": sorted(lh_in),
            "list_snapshot_rows_in_window": snapshot_in if list_snapshot else None,
            "list_snapshot_in_window_without_file_or_lh_mark": unlisted if list_snapshot else None,
        },
    )


# ---------------------------------------------------------------------------
# 파싱 (캐시 공유)
# ---------------------------------------------------------------------------


@dataclass
class ParseResult:
    document_id: str
    blocks: list[ParsedBlock] | None
    error: str | None
    cache_hit: bool
    seconds: float


def parse_one(doc: Any, cache_dir: Path | None) -> ParseResult:
    """eval.corpus.parse_documents를 문서 하나로 부른다 (같은 캐시 키·같은 파서)."""
    from housing_rag.eval.corpus import parse_documents

    started = time.perf_counter()
    corpus = parse_documents([doc], cache_dir=cache_dir)
    document_id = doc.document.document_id
    return ParseResult(
        document_id=document_id,
        blocks=corpus.blocks.get(document_id),
        error=corpus.parse_errors.get(document_id),
        cache_hit=corpus.cache_hits > 0,
        seconds=time.perf_counter() - started,
    )


def parse_all(
    docs: Sequence[Any],
    cache_dir: Path | None,
    *,
    jobs: int = 1,
    log: Callable[[str], None] = print,
) -> dict[str, ParseResult]:
    results: dict[str, ParseResult] = {}
    total = len(docs)
    started = time.perf_counter()

    def note(result: ParseResult) -> None:
        results[result.document_id] = result
        state = "cache" if result.cache_hit else ("error" if result.error else "parsed")
        log(
            f"[{len(results)}/{total}] {result.document_id} {state} "
            f"{result.seconds:.1f}s (elapsed {time.perf_counter() - started:.0f}s)"
        )

    if jobs <= 1:
        for doc in docs:
            note(parse_one(doc, cache_dir))
        return results
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(parse_one, doc, cache_dir): doc for doc in docs}
        for future in as_completed(futures):
            doc = futures[future]
            try:
                note(future.result())
            except Exception as exc:  # 작업자 하나의 실패를 기록하고 계속한다
                note(
                    ParseResult(
                        doc.document.document_id, None, f"{type(exc).__name__}: {exc}", False, 0.0
                    )
                )
    return results


# ---------------------------------------------------------------------------
# 청킹·박스·검증 (적재 경로와 같은 함수)
# ---------------------------------------------------------------------------


@dataclass
class DocumentOutcome:
    document_id: str
    notice_id: str
    kind: str
    passed: bool
    reasons: list[str] = field(default_factory=list)
    chunks: list[Chunk] = field(default_factory=list)
    box_found: bool = False
    box_entries: int = 0
    box_date_from_box: bool = False
    box_problem: str | None = None


def process_document(
    doc: Any,
    blocks: Sequence[ParsedBlock],
    *,
    known_document_ids: Iterable[str] = (),
    known_notice_ids: Iterable[str] = (),
) -> DocumentOutcome:
    """wiring._chunk + wiring._validation_failure와 같은 순서·인자 (DB 대신 known_* 집합)."""
    from housing_rag.ingest.chunking import chunk_blocks
    from housing_rag.ingest.correction_notice import (
        CorrectionMarkingError,
        analyze_correction_box,
        mark_correction_chunks,
    )
    from housing_rag.ingest.validation import validate_batch

    document = doc.document
    outcome = DocumentOutcome(
        document.document_id, document.notice_id, document.kind.value, passed=False
    )
    box = analyze_correction_box(blocks, is_correction=document.kind is DocumentKind.CORRECTION)
    outcome.box_found = any(s is not None for s in box.sections)
    if box.note is not None:
        outcome.box_entries = len(box.note.entries)
        outcome.box_date_from_box = box.note.correction_date is not None
    outcome.box_problem = box.problem[0] if box.problem else None
    chunks = chunk_blocks(
        document.notice_id,
        box.blocks,
        max_chars=CHUNK_MAX_CHARS,
        overlap_chars=CHUNK_OVERLAP_CHARS,
        notice_metadata={META_REGION: doc.region} if doc.region else None,
    ).chunks
    try:
        chunks = list(
            mark_correction_chunks(
                chunks, box, max_chars=CHUNK_MAX_CHARS, overlap_chars=CHUNK_OVERLAP_CHARS
            )
        )
    except CorrectionMarkingError as exc:
        outcome.reasons.append(f"correction_box:{exc.code or 'unknown'}")
        outcome.chunks = list(chunks)
        return outcome
    outcome.chunks = chunks
    report = validate_batch(
        [document],
        {document.document_id: chunks},
        {document.document_id: box.blocks},
        known_document_ids=set(known_document_ids),
        known_notice_ids=set(known_notice_ids),
    )
    outcome.reasons.extend(sorted(f"validation:{c}" for c in report.codes()))
    if any(has_nul(c) for c in chunks):
        outcome.reasons.append(STORE_NUL_REASON)
    outcome.passed = not outcome.reasons
    return outcome


STORE_NUL_REASON = "store:nul_byte_in_text"


def has_nul(chunk: Chunk) -> bool:
    """PostgreSQL text/jsonb는 NUL(0x00)을 받지 않는다: 적재(upsert)가 DataError로 실패한다."""
    return (
        "\x00" in chunk.text
        or "\x00" in chunk.heading
        or any("\x00" in v for v in chunk.metadata.values())
    )


def process_selection(
    docs: Sequence[Any],
    parsed: Mapping[str, ParseResult],
    missing: Iterable[str] = (),
    *,
    known_document_ids: Iterable[str] = (),
    known_notice_ids: Iterable[str] = (),
) -> list[DocumentOutcome]:
    """기준일 순으로 문서를 처리한다. 통과한 문서는 뒤 문서의 '알려진 문서·공고'가 된다.

    known_*: 이미 적재된 문서·공고 (증분 적재: 정정 대상 문서가 DB에 있는 정정공고를 검증한다).
    """
    missing_ids = set(missing)
    known_docs: set[str] = set(known_document_ids)
    known_notices: set[str] = set(known_notice_ids)
    outcomes = []
    ordered = sorted(docs, key=lambda d: (d.document.base_date, d.document.document_id))
    for doc in ordered:
        document = doc.document
        result = parsed.get(document.document_id)
        if document.document_id in missing_ids:
            outcome = DocumentOutcome(
                document.document_id, document.notice_id, document.kind.value, False
            )
            outcome.reasons.append("missing_file")
        elif result is None or result.blocks is None:
            outcome = DocumentOutcome(
                document.document_id, document.notice_id, document.kind.value, False
            )
            outcome.reasons.append("parse_error")
        else:
            outcome = process_document(
                doc,
                result.blocks,
                known_document_ids=known_docs,
                known_notice_ids=known_notices,
            )
        if outcome.passed:
            known_docs.add(document.document_id)
            known_notices.add(document.notice_id)
        outcomes.append(outcome)
    return outcomes


# ---------------------------------------------------------------------------
# 통계
# ---------------------------------------------------------------------------


def percentile(sorted_values: Sequence[int], q: float) -> float:
    """선형 보간 백분위 (q는 0~100)."""
    if not sorted_values:
        return 0.0
    pos = (len(sorted_values) - 1) * q / 100
    lo, hi = math.floor(pos), math.ceil(pos)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def length_distribution(lengths: Sequence[int]) -> dict[str, Any]:
    values = sorted(lengths)
    if not values:
        return {"count": 0}
    buckets: dict[str, int] = {}
    lower = 0
    for upper in LENGTH_BUCKETS:
        buckets[f"{lower}-{upper - 1}"] = sum(1 for v in values if lower <= v < upper)
        lower = upper
    buckets[f">={lower}"] = sum(1 for v in values if v >= lower)
    return {
        "count": len(values),
        "min": values[0],
        "p10": round(percentile(values, 10), 1),
        "p25": round(percentile(values, 25), 1),
        "median": round(percentile(values, 50), 1),
        "mean": round(statistics.mean(values), 1),
        "p75": round(percentile(values, 75), 1),
        "p90": round(percentile(values, 90), 1),
        "p99": round(percentile(values, 99), 1),
        "max": values[-1],
        "sum": sum(values),
        "buckets": buckets,
    }


def chunk_section(chunk: Chunk) -> str:
    from housing_rag.ingest.correction_notice import META_SECTION

    return chunk.metadata.get(META_SECTION) or BODY


def chunk_statistics(chunks: Sequence[Chunk]) -> dict[str, Any]:
    """종류·구역·길이·완전 중복 (중복 판단은 임베딩 캐시 키와 같은 정규화)."""
    from housing_rag.ingest.correction_notice import NON_CITABLE_SECTIONS
    from housing_rag.store.embedding_cache import normalise_text

    by_kind = Counter(str(c.kind) for c in chunks)
    with_caption = sum(
        1 for c in chunks if c.kind is BlockKind.TABLE and c.metadata.get("table_caption")
    )
    sections = Counter(chunk_section(c) for c in chunks)
    non_citable = sum(n for s, n in sections.items() if s in NON_CITABLE_SECTIONS)

    keys = [normalise_text(c.text) for c in chunks]
    notices_of: dict[str, set[str]] = defaultdict(set)
    within_dup = 0
    seen_in_notice: set[tuple[str, str]] = set()
    for chunk, key in zip(chunks, keys, strict=True):
        pair = (chunk.notice_id, key)
        if pair in seen_in_notice:
            within_dup += 1
        seen_in_notice.add(pair)
        notices_of[key].add(chunk.notice_id)
    cross_rows = sum(1 for key in keys if len(notices_of[key]) > 1)
    cross_texts = sum(1 for notices in notices_of.values() if len(notices) > 1)
    total = len(chunks)
    distinct = len(notices_of)

    def ratio(n: int) -> float:
        return round(n / total, 4) if total else 0.0

    return {
        "chunks": total,
        "by_kind": dict(sorted(by_kind.items())),
        "table_chunks_with_caption_header": with_caption,
        "by_section": dict(sorted(sections.items())),
        "non_citable_box_chunks": non_citable,
        "length_chars": length_distribution([len(c.text) for c in chunks]),
        "duplicates": {
            "within_notice_duplicate_rows": within_dup,
            "within_notice_duplicate_ratio": ratio(within_dup),
            "rows_whose_text_appears_in_other_notices": cross_rows,
            "cross_notice_row_ratio": ratio(cross_rows),
            "texts_shared_by_two_or_more_notices": cross_texts,
            "redundant_rows_total": total - distinct,
            "redundant_row_ratio": ratio(total - distinct),
        },
        "distinct_texts": distinct,
    }


def distinct_texts(chunks: Sequence[Chunk]) -> list[str]:
    """임베딩 캐시(CachedEmbedder)가 실제로 보낼 텍스트: 정규화 키별 첫 원문."""
    from housing_rag.store.embedding_cache import normalise_text

    first: dict[str, str] = {}
    for chunk in chunks:
        first.setdefault(normalise_text(chunk.text), chunk.text)
    return list(first.values())


def _tiktoken_counter() -> Callable[[str], int] | None:
    try:
        import tiktoken  # type: ignore[import-not-found]
    except ImportError:
        return None
    encoding = tiktoken.get_encoding("cl100k_base")
    return lambda text: len(encoding.encode(text))


def token_estimate(
    texts: Sequence[str], counter: Callable[[str], int] | None = None
) -> dict[str, Any]:
    """임베딩 입력 토큰. counter(tiktoken 등)가 없으면 글자 수 / CHARS_PER_TOKEN."""
    if counter is None:
        counter = _tiktoken_counter()
    calibrated: list[int] | None = None
    if counter is None:
        method = f"chars/{CHARS_PER_TOKEN} estimate (tiktoken not installed)"
        per_text = [math.ceil(len(t) / CHARS_PER_TOKEN) for t in texts]
        calibrated = [math.ceil(len(t) / MEASURED_OPENAI_CHARS_PER_TOKEN) for t in texts]
    else:
        method = "tiktoken cl100k_base"
        per_text = [counter(t) for t in texts]
    return {
        "method": method,
        "texts": len(texts),
        "chars": sum(len(t) for t in texts),
        "tokens": sum(per_text),
        "mean_tokens": round(statistics.mean(per_text), 1) if per_text else 0.0,
        "max_tokens": max(per_text, default=0),
        "texts_over_openai_input_limit": sum(1 for n in per_text if n > OPENAI_MAX_INPUT_TOKENS),
        # tiktoken이 없을 때만: 실측 청구량으로 보정한 글자/토큰 비율로 본 값
        "calibrated_tokens": None if calibrated is None else sum(calibrated),
        "calibrated_texts_over_openai_input_limit": None
        if calibrated is None
        else sum(1 for n in calibrated if n > OPENAI_MAX_INPUT_TOKENS),
        "calibration": None
        if calibrated is None
        else f"chars/{MEASURED_OPENAI_CHARS_PER_TOKEN} ({OPENAI_CALIBRATION_SOURCE})",
    }


def bge_m3_token_count(texts: Sequence[str], model: str = "BAAI/bge-m3") -> dict[str, Any]:
    """로컬 HF 캐시의 bge-m3 토크나이저로 센 토큰 (특수 토큰 포함). 내려받지 않는다."""
    from transformers import AutoTokenizer  # type: ignore[import-not-found]

    tokenizer = AutoTokenizer.from_pretrained(model, local_files_only=True)
    lengths: list[int] = []
    for start in range(0, len(texts), 256):
        encoded = tokenizer(list(texts[start : start + 256]), add_special_tokens=True)
        lengths.extend(len(ids) for ids in encoded["input_ids"])
    return {
        "method": f"{model} tokenizer (local cache, special tokens included)",
        "texts": len(lengths),
        "tokens": sum(lengths),
        "mean_tokens": round(statistics.mean(lengths), 1) if lengths else 0.0,
        "max_tokens": max(lengths, default=0),
        "texts_over_8192": sum(1 for n in lengths if n > 8192),
    }


def embedding_costs(
    texts: int,
    openai_tokens: int,
    bge_tokens: int | None,
    *,
    price_per_million: float | None,
    openai_tokens_calibrated: int | None = None,
    mean_chars: float | None = None,
    local_texts_per_second: float = LOCAL_BGE_M3_TEXTS_PER_SECOND,
    local_reference_mean_chars: float = LOCAL_REFERENCE_MEAN_CHARS,
) -> dict[str, Any]:
    def usd(tokens: int | None) -> float | None:
        if tokens is None or price_per_million is None:
            return None
        return round(tokens * price_per_million / 1_000_000, 4)

    seconds = texts / local_texts_per_second if local_texts_per_second > 0 else None
    adjusted = (
        None
        if seconds is None or mean_chars is None or local_reference_mean_chars <= 0
        else seconds * mean_chars / local_reference_mean_chars
    )
    return {
        "openai_text_embedding_3_small": {
            "input_tokens": openai_tokens,
            "usd_per_million": price_per_million,
            "usd": usd(openai_tokens),
            "input_tokens_calibrated": openai_tokens_calibrated,
            "usd_calibrated": usd(openai_tokens_calibrated),
            "note": "prices.toml standard tier; no cached-input price for embeddings",
        },
        "hosted_bge_m3": {
            "input_tokens": bge_tokens if bge_tokens is not None else openai_tokens,
            "usd_per_million": None,
            "usd": None,
            "note": "price unknown: the user must check it at signup; cost = tokens x price / 1e6",
        },
        "local_bge_m3_cpu": {
            "texts": texts,
            "texts_per_second": local_texts_per_second,
            "seconds": None if seconds is None else round(seconds),
            "hours": None if seconds is None else round(seconds / 3600, 2),
            "hours_length_adjusted": None if adjusted is None else round(adjusted / 3600, 2),
            "usd": 0.0,
            "note": (
                "measured rate on this machine (8 CPU threads, batch 8) on texts averaging "
                f"{local_reference_mean_chars} chars; length-adjusted = scaled by mean chars"
            ),
        },
    }


def openai_embedding_price(model: str = DEFAULT_OPENAI_EMBEDDING_MODEL) -> float | None:
    from housing_rag.llm.usage import PriceTable

    price = PriceTable.load().lookup("openai", model)
    return None if price is None else price.input


# ---------------------------------------------------------------------------
# 저장 용량
# ---------------------------------------------------------------------------


def storage_projection(
    rows: int,
    configs: Sequence[StorageConfig] = DEFAULT_STORAGE_CONFIGS,
    measured: Mapping[str, Any] | None = None,
    *,
    fixed_mb: float | None = None,
    stored_baseline: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """행 수 x 청크당 바이트 + 고정분. measured(label → SizeMeasurement)가 있으면 실측을 쓴다.

    측정 스키마의 모양은 search_tokens 열이 있는지로 안다.
    - 저장 tsvector 스키마: 잰 값이 저장 모양이고, 식 인덱스 모양은 그 열의 평균 저장 크기를 뺀
      추정이다 (GIN은 같은 tsvector 값을 색인하므로 크기가 같다고 본다).
    - 식 인덱스 스키마(열 없음): 잰 값이 식 인덱스 모양이다. 저장 모양은 stored_baseline(앞선
      실행 JSON의 storage 항목, label → 항목)에 실측이 있으면 그것을 쓰고, 없으면 None.
    실측이 없으면 sizing의 맞춤 계수를 쓴다: 저장 모양은 BYTES_PER_CHUNK_FIT_STORED_TSVECTOR,
    식 인덱스 모양은 BYTES_PER_CHUNK_FIT.
    """
    from housing_rag.deploy import sizing

    fixed = sizing.DEFAULT_FIXED_MB if fixed_mb is None else fixed_mb

    def mb(per_chunk: float | None) -> float | None:
        return None if per_chunk is None else round(rows * per_chunk / sizing.MIB + fixed, 1)

    out = []
    for config in configs:
        m = (measured or {}).get(config.label)
        base = (stored_baseline or {}).get(config.label) or {}
        fit = sizing.estimated_bytes_per_chunk(config.storage, config.dim)
        tsvector: float | None = None
        if m is None:
            stored = sizing.estimated_bytes_per_chunk(
                config.storage, config.dim, stored_tsvector=True
            )
            expr, source = fit, "sizing.BYTES_PER_CHUNK_FIT"
            shape = None
        elif "search_tokens" in m.column_bytes:
            tsvector = m.column_bytes["search_tokens"]
            stored, expr, source = m.bytes_per_chunk, m.bytes_per_chunk - tsvector, "measured"
            shape = "stored_tsvector"
        else:
            expr, source, shape = m.bytes_per_chunk, "measured", "expression_index"
            stored = base.get("bytes_per_chunk_stored_tsvector")
            if stored is not None and str(base.get("source", "")).startswith("measured"):
                source = "measured (stored shape from baseline run)"
                tsvector = base.get("tsvector_column_bytes_per_chunk")
            else:
                stored = None
        out.append(
            {
                "label": config.label,
                "storage": config.storage,
                "dim": config.dim,
                "rows": rows,
                "source": source,
                "measured_schema_shape": shape,
                "bytes_per_chunk_stored_tsvector": None if stored is None else round(stored, 1),
                "mb_stored_tsvector": mb(stored),
                "tsvector_column_bytes_per_chunk": tsvector,
                "bytes_per_chunk_expression_index": None if expr is None else round(expr, 1),
                "mb_expression_index": mb(expr),
                "fixed_mb": fixed,
                "fit_bytes_per_chunk": round(fit, 1),
                "measurement": None if m is None else asdict(m),
                "baseline_measurement": base.get("measurement")
                if shape == "expression_index"
                else None,
            }
        )
    return out


def measure_storage_configs(
    env: str,
    env_file: str,
    documents: Sequence[Any],
    chunks: Sequence[Chunk],
    configs: Sequence[StorageConfig] = DEFAULT_STORAGE_CONFIGS,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    """로컬 DB 임시 스키마에서 형식별로 잰다 (sizing.measure_storage; 스키마는 지운다)."""
    from housing_rag.deploy import sizing
    from housing_rag.deploy.connection import connect, resolve_env_url

    if "NEON" in env.upper():
        raise ValueError("저장 용량 측정은 로컬 DB에서만 한다 (Neon 금지)")
    conn = connect(resolve_env_url(env, env_file), autocommit=True)
    measured: dict[str, Any] = {}
    try:
        conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        conn.execute("SET max_parallel_maintenance_workers = 0")
        for config in configs:
            m = sizing.measure_storage(conn, config.storage, config.dim, documents, chunks)
            log(f"{config.label}: {m.bytes_per_chunk:,.0f} B/chunk, columns {m.column_bytes}")
            measured[config.label] = m
    finally:
        conn.close()
    return measured


# ---------------------------------------------------------------------------
# 보고
# ---------------------------------------------------------------------------


def outcome_summary(outcomes: Sequence[DocumentOutcome]) -> dict[str, Any]:
    reasons = Counter(r for o in outcomes for r in o.reasons)
    passed = [o for o in outcomes if o.passed]
    boxes = [o for o in outcomes if o.box_found]
    return {
        "processed": len(outcomes),
        "passed": len(passed),
        "quarantined": len(outcomes) - len(passed),
        "passed_by_kind": dict(Counter(o.kind for o in passed)),
        "quarantine_reasons": dict(sorted(reasons.items())),
        "quarantined_documents": [
            {"document_id": o.document_id, "kind": o.kind, "reasons": o.reasons}
            for o in outcomes
            if not o.passed
        ],
        "correction_box": {
            "documents_with_box": len(boxes),
            "by_kind": dict(Counter(o.kind for o in boxes)),
            "corrections_without_box": sum(
                1
                for o in outcomes
                if o.kind == "correction"
                and not o.box_found
                and not {"parse_error", "missing_file"} & set(o.reasons)
            ),
            "with_entries": sum(1 for o in boxes if o.box_entries),
            "entries_total": sum(o.box_entries for o in boxes),
            "date_in_box": sum(1 for o in boxes if o.box_date_from_box),
            "problems": dict(Counter(o.box_problem for o in outcomes if o.box_problem)),
        },
    }


def _fmt_mb(value: float | None) -> str:
    return "-" if value is None else f"{value:,.0f}"


def format_markdown(stats: Mapping[str, Any]) -> str:
    sel = stats["selection"]
    out = stats["outcomes"]
    ch = stats["chunks_passed"]
    tok = stats["tokens"]
    cost = stats["embedding_cost"]
    lines = [
        f"# 1년치 말뭉치 준비 통계 ({stats['window']['since']} ~ {stats['window']['until']} 미만)",
        "",
        f"생성: {stats['generated_at']} · 파서 {stats['parser_fingerprint']} · "
        f"청킹 {stats['chunking_fingerprint']} · 임베딩 없음",
        "",
        "## 선택",
        "",
        f"- 공고 {sel['counts']['notices']}건 / 문서 {sel['counts']['documents']}건: "
        f"원공고 {sel['counts']['originals']}, 정정공고 {sel['counts']['corrections']} "
        f"(정정 대상 없는 정정 반영본 {sel['counts']['corrections_without_target']}), "
        f"파일 없음 {sel['counts']['missing_files']}",
        f"- LH청약플러스(청약홈에 공고문 파일 없음): 창 안 {sel['no_attachment']['in_window']}건, "
        f"창 밖 {sel['no_attachment']['outside_window']}건, "
        f"날짜 모름 {sel['no_attachment']['date_unknown']}건 "
        f"(전체 {sel['no_attachment']['listed_total']}건)",
    ]
    if sel["no_attachment"].get("list_snapshot_rows_in_window") is not None:
        lines.append(
            "- 목록 스냅숏의 창 안 공고 "
            f"{sel['no_attachment']['list_snapshot_rows_in_window']}건 = "
            f"PDF {sel['counts']['notices']} + LH {sel['no_attachment']['in_window']}; "
            "파일도 LH 표시도 없는 공고 "
            f"{len(sel['no_attachment']['list_snapshot_in_window_without_file_or_lh_mark'])}건"
        )
    for note in stats.get("notes", []):
        lines.append(f"- {note}")
    lines += [
        "",
        "## 처리 결과 (parse → chunk → validate → 정정 박스)",
        "",
        f"- 처리 {out['processed']} / 통과 {out['passed']} / 격리 {out['quarantined']}",
        f"- 격리 이유: {out['quarantine_reasons'] or '없음'}",
        f"- 정정 박스: 찾은 문서 {out['correction_box']['documents_with_box']} "
        f"({out['correction_box']['by_kind']}), 항목 있는 박스 "
        f"{out['correction_box']['with_entries']}, 박스 안 정정일 "
        f"{out['correction_box']['date_in_box']}, "
        f"박스 없는 정정공고 {out['correction_box']['corrections_without_box']}",
        f"- 파싱: 캐시 적중 {stats['parse']['cache_hits']}, 새로 파싱 {stats['parse']['parsed']}, "
        f"오류 {stats['parse']['errors']}, 파싱 시간 합 {stats['parse']['seconds_sum']:,.0f}초",
        "",
        "## 청크 (통과 문서 = 적재될 행)",
        "",
        f"- 청크 {ch['chunks']:,}개 (공고당 평균 {stats['chunks_per_notice']:.1f})",
        f"- 종류: {ch['by_kind']}; 캡션 머리가 붙은 표 조각 "
        f"{ch['table_chunks_with_caption_header']:,} (별도 caption 종류는 없다)",
        f"- 구역: {ch['by_section']} (검색 제외 {ch['non_citable_box_chunks']})",
    ]
    ln = ch["length_chars"]
    lines += [
        f"- 길이(글자): 중앙 {ln['median']:.0f}, 평균 {ln['mean']:.0f}, p90 {ln['p90']:.0f}, "
        f"p99 {ln['p99']:.0f}, 최대 {ln['max']:,}",
        f"- 길이 구간: {ln['buckets']}",
    ]
    dup = ch["duplicates"]
    lines += [
        f"- 완전 중복: 같은 공고 안 {dup['within_notice_duplicate_rows']:,}행 "
        f"({dup['within_notice_duplicate_ratio']:.1%}), 다른 공고에도 있는 행 "
        f"{dup['rows_whose_text_appears_in_other_notices']:,} "
        f"({dup['cross_notice_row_ratio']:.1%}), 전체 중복 행 {dup['redundant_rows_total']:,} "
        f"({dup['redundant_row_ratio']:.1%})",
        f"- 임베딩할 고유 텍스트(캐시 키 정규화): {ch['distinct_texts']:,}",
        "",
        "## 토큰·비용·시간",
        "",
        f"- OpenAI 토큰: {tok['openai']['tokens']:,} ({tok['openai']['method']}); "
        f"8,192 초과 {tok['openai']['texts_over_openai_input_limit']}",
    ]
    if tok["openai"].get("calibrated_tokens") is not None:
        lines.append(
            f"- OpenAI 토큰 (실측 보정): {tok['openai']['calibrated_tokens']:,} "
            f"({tok['openai']['calibration']}); 8,192 초과 "
            f"{tok['openai']['calibrated_texts_over_openai_input_limit']}"
        )
    if tok.get("bge_m3"):
        lines.append(
            f"- bge-m3 토큰: {tok['bge_m3']['tokens']:,} ({tok['bge_m3']['method']}); "
            f"최대 {tok['bge_m3']['max_tokens']:,}"
        )
    o = cost["openai_text_embedding_3_small"]
    h = cost["hosted_bge_m3"]
    loc = cost["local_bge_m3_cpu"]
    lines += [
        f"- text-embedding-3-small: ${o['usd']} ({o['usd_per_million']}/1M 토큰)"
        + (
            f", 실측 보정 토큰 기준 ${o['usd_calibrated']}"
            if o.get("usd_calibrated") is not None
            else ""
        ),
        f"- 호스팅 bge-m3: 단가 미확인 → 가입할 때 확인 ({h['input_tokens']:,} 토큰 x 단가 / 1M)",
        f"- 로컬 bge-m3 CPU: {loc['texts']:,}개 / {loc['texts_per_second']}개/초 = 약 "
        f"{loc['hours']}시간 (평균 길이 보정 {loc['hours_length_adjusted']}시간)",
        "",
        "## 저장 용량 예측",
        "",
        "| 조합 | 출처 | B/청크 (저장 tsvector) | MB | B/청크 (식 인덱스) | MB |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for p in stats["storage"]:
        lines.append(
            f"| {p['label']} | {p['source']} | {_fmt_mb(p['bytes_per_chunk_stored_tsvector'])} "
            f"| {_fmt_mb(p['mb_stored_tsvector'])} "
            f"| {_fmt_mb(p['bytes_per_chunk_expression_index'])} "
            f"| {_fmt_mb(p['mb_expression_index'])} |"
        )
    shapes = {p.get("measured_schema_shape") for p in stats["storage"]}
    if "expression_index" in shapes:
        how = (
            "식 인덱스 = 이번 실행에서 저장 tsvector 열이 없는 현재 스키마(SQL 토큰 함수 + 식 "
            "GIN)로 "
            "잰 값. 저장 tsvector = 앞선 실행(같은 청크·같은 표본 크기)에서 그 열이 있던 스키마로 "
            "잰 값."
        )
    else:
        how = (
            "식 인덱스 = 저장 tsvector 열 평균 크기를 뺀 행 (GIN 크기는 같다고 봄, 추정). "
            "식 인덱스를 쓰려면 같은 토큰화를 SQL 함수로 옮겨야 한다."
        )
    lines += [
        "",
        f"MB = 행 {stats['storage'][0]['rows']:,} x B/청크 + 고정분 "
        f"{stats['storage'][0]['fixed_mb']:.0f}MB. {how}",
    ]
    sampled = [p["measurement"]["rows"] for p in stats["storage"] if p.get("measurement")]
    if sampled:
        lines.append(
            f"실측: 로컬 PostgreSQL 임시 스키마에 통과 청크 {min(sampled):,}행(무작위 표본)을 실제 "
            "적재 경로로 넣고 HNSW·GIN을 만든 뒤 잰 청크당 바이트 (스키마는 지움, 벡터는 임의 단위 "
            "벡터). 표본이 전체보다 작으면 GIN 압축이 덜 되어 조금 크게 나올 수 있다."
        )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m housing_rag.deploy.corpus_stats")
    p.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    p.add_argument("--root", type=Path, default=None, help="기본: manifest가 있는 폴더")
    p.add_argument("--since", type=date.fromisoformat, required=True, help="모집공고일 하한(포함)")
    p.add_argument("--until", type=date.fromisoformat, required=True, help="상한(제외)")
    p.add_argument(
        "--no-attachment", type=Path, default=None, help="기본: root/no_attachment_lh.txt"
    )
    p.add_argument("--list-snapshot", type=Path, default=None, help="목록 행 JSONL (LH 날짜용)")
    p.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    p.add_argument("--jobs", type=int, default=1)
    p.add_argument("--bge-m3-tokenizer", action="store_true", help="로컬 bge-m3 토크나이저로 셈")
    p.add_argument("--measure-storage", action="store_true", help="로컬 DB에서 실제 크기를 잰다")
    p.add_argument(
        "--measure-rows",
        type=int,
        default=0,
        help="잴 청크 수 (0 = 전부). 무작위 표본(seed 7)의 청크당 바이트를 전체 행 수에 곱한다",
    )
    p.add_argument(
        "--stored-baseline",
        type=Path,
        default=None,
        help="앞선 실행 JSON: 지금 스키마에 저장 tsvector 열이 없을 때 그 모양의 실측을 가져온다",
    )
    p.add_argument("--env", default="DATABASE_URL")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--json-out", type=Path, default=None)
    p.add_argument("--md-out", type=Path, default=None)
    p.add_argument("--note", action="append", default=[], help="요약에 덧붙일 메모")
    return p


def run(args: argparse.Namespace, log: Callable[[str], None] = print) -> dict[str, Any]:
    from housing_rag.eval.corpus import (
        chunking_fingerprint,
        parser_fingerprint,
        read_manifest_documents,
    )

    root = args.root or args.manifest.parent
    rows = read_jsonl(args.manifest)
    no_attachment = read_notice_ids(args.no_attachment or root / NO_ATTACHMENT_NAME)
    snapshot = read_jsonl(args.list_snapshot) if args.list_snapshot else []
    selection = select_records(
        rows,
        args.since,
        args.until,
        root,
        no_attachment_ids=no_attachment,
        list_snapshot=snapshot,
    )
    log(f"selected {selection.counts}")
    wanted = {r["document_id"] for r in selection.records}
    docs = [
        d for d in read_manifest_documents(args.manifest, root) if d.document.document_id in wanted
    ]
    present = [d for d in docs if d.document.document_id not in set(selection.missing_files)]
    parsed = parse_all(present, args.cache_dir, jobs=max(1, args.jobs), log=log)
    outcomes = process_selection(docs, parsed, selection.missing_files)
    passed_chunks = [c for o in outcomes if o.passed for c in o.chunks]
    all_chunks = [c for o in outcomes if o.chunks for c in o.chunks]
    texts = distinct_texts(passed_chunks)
    tokens: dict[str, Any] = {"openai": token_estimate(texts)}
    if args.bge_m3_tokenizer:
        tokens["bge_m3"] = bge_m3_token_count(texts)
    measured = None
    if args.measure_storage:
        passed_ids = {o.document_id for o in outcomes if o.passed}
        documents = [d.document for d in docs if d.document.document_id in passed_ids]
        sample = passed_chunks
        if 0 < args.measure_rows < len(passed_chunks):
            sample = random.Random(7).sample(passed_chunks, args.measure_rows)
        measured = measure_storage_configs(args.env, args.env_file, documents, sample, log=log)
    passed_notices = len({o.notice_id for o in outcomes if o.passed})
    baseline = None
    if args.stored_baseline:
        previous = json.loads(args.stored_baseline.read_text(encoding="utf-8"))
        baseline = {e["label"]: e for e in previous.get("storage", [])}
    stats = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "window": {"since": args.since.isoformat(), "until": args.until.isoformat()},
        "manifest": str(args.manifest).replace("\\", "/"),
        "parser_fingerprint": parser_fingerprint(),
        "chunking_fingerprint": chunking_fingerprint(),
        "chunking": {"max_chars": CHUNK_MAX_CHARS, "overlap_chars": CHUNK_OVERLAP_CHARS},
        "selection": {
            "counts": selection.counts,
            "missing_files": selection.missing_files,
            "no_attachment": selection.no_attachment,
        },
        "parse": {
            "cache_hits": sum(1 for r in parsed.values() if r.cache_hit),
            "parsed": sum(1 for r in parsed.values() if not r.cache_hit and r.blocks is not None),
            "errors": {k: r.error for k, r in parsed.items() if r.error},
            "seconds_sum": round(sum(r.seconds for r in parsed.values()), 1),
        },
        "outcomes": outcome_summary(outcomes),
        "chunks_passed": chunk_statistics(passed_chunks),
        "chunks_all_processed": {
            "chunks": len(all_chunks),
            "by_section": dict(Counter(chunk_section(c) for c in all_chunks)),
        },
        "chunks_per_notice": len(passed_chunks) / passed_notices if passed_notices else 0.0,
        "tokens": tokens,
        "embedding_cost": embedding_costs(
            len(texts),
            tokens["openai"]["tokens"],
            tokens["bge_m3"]["tokens"] if "bge_m3" in tokens else None,
            price_per_million=openai_embedding_price(),
            openai_tokens_calibrated=tokens["openai"]["calibrated_tokens"],
            mean_chars=tokens["openai"]["chars"] / len(texts) if texts else None,
        ),
        "storage": storage_projection(
            len(passed_chunks), measured=measured, stored_baseline=baseline
        ),
        "notes": list(args.note),
    }
    stats["parse"]["errors_count"] = len(stats["parse"]["errors"])
    return stats


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if "NEON" in args.env.upper():
        print("corpus_stats는 로컬 DB에서만 잰다 (Neon 금지)", file=sys.stderr)
        return 2

    # Windows 콘솔(cp949)에 없는 글자가 있어도 결과 파일 쓰기·출력이 멈추지 않게 한다
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(errors="replace")

    def log(message: str) -> None:
        print(message, flush=True)

    try:
        stats = run(args, log)
    except Exception as exc:  # 접속 주소가 든 오류를 가려서 보고한다
        from housing_rag.deploy.connection import redact

        print(f"corpus_stats 실패: {type(exc).__name__}: {redact(exc)}", file=sys.stderr)
        return 1
    text = json.dumps(stats, ensure_ascii=False, indent=2, default=str)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(text + "\n", encoding="utf-8")
    if args.md_out:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(format_markdown(stats), encoding="utf-8")
    print(format_markdown(stats))
    return 0


if __name__ == "__main__":
    sys.exit(main())
