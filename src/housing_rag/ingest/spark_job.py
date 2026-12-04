"""Spark 드라이버: 순수 함수(파싱·청킹)를 문서 단위로 mapPartitions 한다.

pyspark는 기본 의존성이 아니다(pip install -e ".[spark]"). 이 모듈은 pyspark 없이도
import 되도록 pyspark를 함수 안에서만 불러온다.

흐름
    문서 목록(Parquet) + 적재된 체크섬(Parquet)
      → plan_batch (드라이버, 변경 감지·배치 ID)
      → mapPartitions(process_partition) (executor, 파싱·청킹)
      → chunks/ 와 quarantines/ 에 batch_id 파티션으로 기록 (0건이어도 덮어써 비움)
임베딩·검증·게시는 이 출력 위에서 다음 단계가 이어 받는다 (row_to_chunk로 Chunk를 되살린다).

청크 메타데이터
- 문서 행에 'region' 열이 있으면 그 공고의 청크마다 metadata[META_REGION]으로 붙인다.
- supply_type_names(공고에 쓰이는 공급 유형 원문명·별칭)를 주면 청크마다 찾은 이름을
  metadata[META_SUPPLY_TYPES]에 붙인다. 목록은 analytics의 공급 유형 표에서 호출하는 쪽이
  만들어 넘긴다 (ingest는 analytics를 import하지 않는다).
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from housing_rag.domain import META_REGION, BlockKind, Chunk, DocumentKind, SourceDocument
from housing_rag.ingest.batch import plan_batch
from housing_rag.ingest.chunking import chunk_blocks
from housing_rag.ingest.parse_pdf import ParseOutcome, parse_pdf

Row = dict[str, Any]
Parser = Callable[[str, str], ParseOutcome]


def document_to_row(doc: SourceDocument) -> Row:
    row = asdict(doc)
    row["kind"] = doc.kind.value
    return row


def row_to_document(row: Row) -> SourceDocument:
    base_date = row["base_date"]
    collected_at = row["collected_at"]
    return SourceDocument(
        notice_id=row["notice_id"],
        document_id=row["document_id"],
        kind=DocumentKind(row["kind"]),
        source_url=row["source_url"],
        source_name=row["source_name"],
        base_date=base_date if isinstance(base_date, date) else date.fromisoformat(base_date),
        collected_at=(
            collected_at
            if isinstance(collected_at, datetime)
            else datetime.fromisoformat(collected_at)
        ),
        checksum=row["checksum"],
        path=row["path"],
        corrects_document_id=row.get("corrects_document_id"),
    )


def _chunk_row(batch_id: str, chunk: Chunk) -> Row:
    return {
        "record_type": "chunk",
        "batch_id": batch_id,
        "chunk_key": chunk.chunk_key,
        "notice_id": chunk.notice_id,
        "document_id": chunk.document_id,
        "page": chunk.page,
        "end_page": chunk.end_page,
        "item_no": chunk.item_no,
        "kind": chunk.kind.value,
        "heading": chunk.heading,
        "text": chunk.text,
        "content_hash": chunk.content_hash,
        "metadata": dict(chunk.metadata),
    }


def row_to_chunk(row: Row) -> Chunk:
    """청크 출력 행(process_partition 행 또는 Parquet에서 읽은 행) → Chunk.

    metadata는 dict이거나 to_output_tuple이 쓴 JSON 문자열이다. end_page는 없거나 null이면 None.
    """
    metadata = row.get("metadata") or {}
    if isinstance(metadata, str):
        metadata = json.loads(metadata)
    end_page = row.get("end_page")
    return Chunk(
        chunk_key=row["chunk_key"],
        notice_id=row["notice_id"],
        document_id=row["document_id"],
        page=int(row["page"]),
        item_no=row["item_no"],
        kind=BlockKind(row["kind"]),
        heading=row["heading"],
        text=row["text"],
        content_hash=row["content_hash"],
        metadata={str(k): str(v) for k, v in metadata.items()},
        end_page=None if end_page is None else int(end_page),
    )


def _quarantine_row(batch_id: str, doc: SourceDocument, stage: str, error: str) -> Row:
    return {
        "record_type": "quarantine",
        "batch_id": batch_id,
        "document_id": doc.document_id,
        "notice_id": doc.notice_id,
        "path": doc.path,
        "checksum": doc.checksum,
        "stage": stage,
        "error": error,
    }


# ---------------------------------------------------------------------------
# 출력 계획 (순수 함수): 어떤 경로에 어떤 열로 쓰는지
# ---------------------------------------------------------------------------

# 파일에 쓰는 열. batch_id는 경로(batch_id=...)에 있으므로 파일 열에서는 뺀다
# (Spark가 파티션 디렉터리와 같은 이름의 열을 읽을 때 충돌하지 않게).
# 타입 이름은 pyspark.sql.types의 클래스 이름이다.
OUTPUT_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "chunk": (
        ("chunk_key", "StringType"),
        ("notice_id", "StringType"),
        ("document_id", "StringType"),
        ("page", "LongType"),
        ("end_page", "LongType"),  # 한 쪽짜리 청크는 null
        ("item_no", "StringType"),
        ("kind", "StringType"),
        ("heading", "StringType"),
        ("text", "StringType"),
        ("content_hash", "StringType"),
        ("metadata", "StringType"),  # JSON 문자열
    ),
    "quarantine": (
        ("document_id", "StringType"),
        ("notice_id", "StringType"),
        ("path", "StringType"),
        ("checksum", "StringType"),
        ("stage", "StringType"),
        ("error", "StringType"),
    ),
}


def output_partitions(output_path: str, batch_id: str) -> list[tuple[str, str]]:
    """이 배치가 덮어써야 할 (record_type, 경로) 전부.

    결과가 0건인 종류도 반드시 포함한다. 빈 결과를 건너뛰면 같은 batch_id의 이전 실행이
    남긴 파티션(예: 일시적 파싱 실패로 생긴 격리 행)이 지워지지 않고 남아, 한 문서가
    '청크도 있고 격리도 된' 상태로 보이게 된다.
    """
    root = output_path.rstrip("/")
    return [(t, f"{root}/{t}s/batch_id={batch_id}") for t in OUTPUT_COLUMNS]


def to_output_tuple(record: Row) -> tuple[Any, ...]:
    """process_partition이 낸 행 → OUTPUT_COLUMNS 순서의 튜플 (명시 스키마로 쓰기 위해)."""
    columns = OUTPUT_COLUMNS[record["record_type"]]
    values: list[Any] = []
    for name, _ in columns:
        value = record[name]
        if name == "metadata":  # Parquet 스키마를 단순하게: JSON 문자열로 저장
            value = json.dumps(value, ensure_ascii=False, sort_keys=True)
        values.append(value)
    return tuple(values)


def notice_metadata_of(row: Row) -> dict[str, str]:
    """문서 행의 선택 열에서 청크에 붙일 공고 메타데이터를 만든다 (지금은 region만)."""
    region = row.get("region")
    return {META_REGION: str(region)} if region else {}


def process_partition(
    rows: Iterable[Row],
    batch_id: str,
    max_chars: int = 800,
    overlap_chars: int = 100,
    parser: Parser = parse_pdf,
    supply_type_names: Sequence[str] = (),
) -> Iterator[Row]:
    """executor에서 도는 함수. 문서마다 파싱 → 청킹하고, 실패하면 격리 행을 낸다."""
    for row in rows:
        doc = row_to_document(row)
        outcome = parser(doc.path, doc.document_id)
        if outcome.error is not None:
            yield _quarantine_row(batch_id, doc, "parse", outcome.error)
            continue
        try:
            result = chunk_blocks(
                doc.notice_id,
                outcome.blocks,
                max_chars,
                overlap_chars,
                notice_metadata=notice_metadata_of(row),
                supply_type_names=supply_type_names,
            )
        except Exception as exc:  # noqa: BLE001 - 문서 하나의 실패를 격리한다
            yield _quarantine_row(batch_id, doc, "chunk", f"{type(exc).__name__}: {exc}")
            continue
        for chunk in result.chunks:
            yield _chunk_row(batch_id, chunk)


def run(
    spark: Any,
    documents_path: str,
    known_checksums_path: str | None,
    output_path: str,
    max_chars: int = 800,
    overlap_chars: int = 100,
    parser: Parser = parse_pdf,
    supply_type_names: Sequence[str] = (),
) -> str:
    """배치 하나를 돌리고 batch_id를 돌려준다. parser는 테스트에서 가짜로 바꿔 끼운다.

    같은 입력을 다시 돌리면 같은 batch_id 경로를 덮어쓴다(mode=overwrite). 청크·격리 두
    파티션을 결과가 0건이어도 항상 (빈 DataFrame으로) 덮어써서, 이전 실행의 결과가
    중복되지도, 낡은 채로 남지도 않는다.
    """
    document_rows = [r.asDict() for r in spark.read.parquet(documents_path).collect()]
    documents = [row_to_document(r) for r in document_rows]
    # 문서 행의 선택 열(region 등)은 SourceDocument에 없으므로 원래 행에서 그대로 가져온다
    raw_rows = {r["document_id"]: r for r in document_rows}
    known: dict[str, str] = {}
    if known_checksums_path:
        for r in spark.read.parquet(known_checksums_path).collect():
            known[r["document_id"]] = r["checksum"]

    plan = plan_batch(documents, known)
    if plan.is_empty:
        return plan.batch_id

    from pyspark.sql import types as T

    rows = [
        {**raw_rows[d.document_id], **document_to_row(d)} for d in plan.to_process
    ]
    batch_id = plan.batch_id
    names = tuple(supply_type_names)
    rdd = (
        spark.sparkContext.parallelize(rows, numSlices=max(1, min(len(rows), 64)))
        .mapPartitions(
            lambda part: process_partition(
                part, batch_id, max_chars, overlap_chars, parser, names
            )
        )
        .cache()
    )

    for record_type, path in output_partitions(output_path, batch_id):
        schema = T.StructType(
            [T.StructField(name, getattr(T, type_name)(), True)
             for name, type_name in OUTPUT_COLUMNS[record_type]]
        )
        subset = rdd.filter(lambda r, t=record_type: r["record_type"] == t).map(to_output_tuple)
        # 0건이어도 쓴다: 명시 스키마의 빈 DataFrame으로 덮어써 이전 실행의 파티션을 비운다
        spark.createDataFrame(subset, schema).write.mode("overwrite").parquet(path)
    rdd.unpersist()
    return batch_id


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="공고 PDF 파싱·청킹 Spark 작업")
    parser.add_argument("--documents", required=True, help="SourceDocument Parquet 경로")
    parser.add_argument("--known", default=None, help="적재된 (document_id, checksum) Parquet")
    parser.add_argument("--output", required=True, help="출력 루트 (로컬 또는 hdfs://)")
    parser.add_argument("--max-chars", type=int, default=800)
    parser.add_argument("--overlap-chars", type=int, default=100)
    parser.add_argument(
        "--supply-type",
        action="append",
        default=[],
        help="청크에서 찾을 공급 유형 원문명 (여러 번 지정)",
    )
    args = parser.parse_args(argv)

    from pyspark.sql import SparkSession

    spark = SparkSession.builder.appName("housing-notice-ingest").getOrCreate()
    try:
        batch_id = run(
            spark,
            args.documents,
            args.known,
            args.output,
            args.max_chars,
            args.overlap_chars,
            supply_type_names=args.supply_type,
        )
        print(f"batch_id={batch_id}")
    finally:
        spark.stop()


if __name__ == "__main__":
    main()
