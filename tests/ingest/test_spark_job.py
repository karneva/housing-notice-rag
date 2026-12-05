"""spark_job은 pyspark 없이 import 되어야 하고, executor 함수는 순수하게 돈다."""

import sys
from datetime import date, datetime
from types import ModuleType

from housing_rag.domain import (
    META_REGION,
    META_SUPPLY_TYPES,
    BlockKind,
    DocumentKind,
    ParsedBlock,
    SourceDocument,
)
from housing_rag.ingest import spark_job
from housing_rag.ingest.chunking import chunk_blocks
from housing_rag.ingest.parse_pdf import ParseOutcome


def doc(document_id: str) -> SourceDocument:
    return SourceDocument(
        notice_id="N1",
        document_id=document_id,
        kind=DocumentKind.ORIGINAL,
        source_url="https://example.invalid",
        source_name="LH",
        base_date=date(2026, 1, 1),
        collected_at=datetime(2026, 1, 2, 9, 30),
        checksum="c",
        path=f"/snap/{document_id}.pdf",
    )


def fake_parser(path: str, document_id: str) -> ParseOutcome:
    if document_id == "bad":
        return ParseOutcome(document_id, [], "PDFSyntaxError: broken")
    block = ParsedBlock(document_id, 1, BlockKind.TEXT, "1", "1. 개요", "1. 개요 본문입니다.")
    return ParseOutcome(document_id, [block])


def test_row_round_trip():
    original = doc("d1")
    assert spark_job.row_to_document(spark_job.document_to_row(original)) == original


def test_process_partition_emits_chunks_and_quarantine_rows():
    rows = [spark_job.document_to_row(doc("good")), spark_job.document_to_row(doc("bad"))]
    out = list(spark_job.process_partition(rows, "b_test", parser=fake_parser))

    assert [(r["record_type"], r["document_id"]) for r in out] == [
        ("chunk", "good"),
        ("quarantine", "bad"),
    ]
    assert out[0]["chunk_key"] == "good:1:0"
    assert out[0]["batch_id"] == "b_test"
    assert out[1]["stage"] == "parse"
    assert out[1]["error"] == "PDFSyntaxError: broken"


# --- 청크 행 왕복과 메타데이터 ------------------------------------------------------


def two_page_parser(path: str, document_id: str) -> ParseOutcome:
    block = ParsedBlock(
        document_id,
        3,
        BlockKind.TEXT,
        "Ⅱ-1",
        "Ⅱ. 자격 > 1. 신혼부부 특별공급",
        "1. 신혼부부 특별공급\n혼인 기간 7년 이내입니다.",
        end_page=4,
    )
    return ParseOutcome(document_id, [block])


def test_process_partition_adds_region_supply_types_and_end_page():
    row = {**spark_job.document_to_row(doc("d1")), "region": "세종특별자치시"}
    names = ("생애최초 특별공급", "신혼부부 특별공급")
    (rec,) = spark_job.process_partition(
        [row], "b_m", parser=two_page_parser, supply_type_names=names
    )
    assert (rec["page"], rec["end_page"]) == (3, 4)
    assert rec["metadata"][META_REGION] == "세종특별자치시"
    assert rec["metadata"][META_SUPPLY_TYPES] == "신혼부부 특별공급"


def test_document_without_region_gets_no_region_key():
    (rec,) = spark_job.process_partition(
        [spark_job.document_to_row(doc("d1"))], "b_m", parser=two_page_parser
    )
    assert META_REGION not in rec["metadata"]
    assert META_SUPPLY_TYPES not in rec["metadata"]


def test_chunk_row_round_trip_through_output_tuple():
    row = {**spark_job.document_to_row(doc("d1")), "region": "세종특별자치시"}
    (rec,) = spark_job.process_partition(
        [row], "b_m", parser=two_page_parser, supply_type_names=("신혼부부 특별공급",)
    )
    expected = chunk_blocks(
        "N1",
        two_page_parser("", "d1").blocks,
        notice_metadata={META_REGION: "세종특별자치시"},
        supply_type_names=("신혼부부 특별공급",),
    ).chunks[0]
    # executor가 낸 행(metadata dict)과 Parquet에 쓴 튜플(metadata JSON) 모두 같은 Chunk로 돌아온다
    assert spark_job.row_to_chunk(rec) == expected
    names = [n for n, _ in spark_job.OUTPUT_COLUMNS["chunk"]]
    stored = dict(zip(names, spark_job.to_output_tuple(rec), strict=True))
    assert isinstance(stored["metadata"], str)
    assert spark_job.row_to_chunk(stored) == expected
    assert expected.end_page == 4


def test_row_to_chunk_single_page_null_end_page():
    rows = [spark_job.document_to_row(doc("good"))]
    (rec,) = spark_job.process_partition(rows, "b", parser=fake_parser)
    names = [n for n, _ in spark_job.OUTPUT_COLUMNS["chunk"]]
    stored = dict(zip(names, spark_job.to_output_tuple(rec), strict=True))
    chunk = spark_job.row_to_chunk(stored)
    assert (chunk.page, chunk.end_page, chunk.chunk_key) == (1, None, "good:1:0")


# --- 출력 계획 ------------------------------------------------------------------


def test_output_partitions_always_include_both_record_types():
    assert spark_job.output_partitions("hdfs://out/", "b_1") == [
        ("chunk", "hdfs://out/chunks/batch_id=b_1"),
        ("quarantine", "hdfs://out/quarantines/batch_id=b_1"),
    ]


def test_output_tuple_follows_declared_columns():
    rows = [spark_job.document_to_row(doc("good")), spark_job.document_to_row(doc("bad"))]
    chunk_rec, quarantine_rec = spark_job.process_partition(rows, "b_x", parser=fake_parser)

    chunk = spark_job.to_output_tuple(chunk_rec)
    names = [n for n, _ in spark_job.OUTPUT_COLUMNS["chunk"]]
    assert dict(zip(names, chunk, strict=True))["chunk_key"] == "good:1:0"
    assert dict(zip(names, chunk, strict=True))["metadata"].startswith('{"block_kind": "text"')
    # 행이 가진 열(record_type·batch_id 제외)과 선언한 열이 정확히 같아야 명시 스키마로 쓸 수 있다
    assert set(chunk_rec) - {"record_type", "batch_id"} == set(names)

    assert dict(zip(names, chunk, strict=True))["end_page"] is None  # 한 쪽짜리 청크

    q_names = [n for n, _ in spark_job.OUTPUT_COLUMNS["quarantine"]]
    assert set(quarantine_rec) - {"record_type", "batch_id"} == set(q_names)
    assert spark_job.to_output_tuple(quarantine_rec) == (
        "bad",
        "N1",
        "/snap/bad.pdf",
        "c",
        "parse",
        "PDFSyntaxError: broken",
    )


# --- run(): 가짜 Spark로 재실행 멱등성 확인 -------------------------------------------


class FakeRDD:
    def __init__(self, items):
        self.items = list(items)

    def mapPartitions(self, f):  # noqa: N802 - pyspark API 이름
        return FakeRDD(f(iter(self.items)))

    def cache(self):
        return self

    def unpersist(self):
        return self

    def filter(self, f):
        return FakeRDD(x for x in self.items if f(x))

    def map(self, f):
        return FakeRDD(f(x) for x in self.items)


class FakeStorage:
    """경로 → 행 목록. overwrite는 그 경로의 내용을 통째로 바꾼다."""

    def __init__(self, tables):
        self.tables = dict(tables)


class FakeWriter:
    def __init__(self, storage, rows):
        self.storage, self.rows, self.mode_name = storage, rows, None

    def mode(self, name):
        self.mode_name = name
        return self

    def parquet(self, path):
        assert self.mode_name == "overwrite"
        self.storage.tables[path] = list(self.rows)


class FakeDataFrame:
    def __init__(self, storage, rows):
        self.write = FakeWriter(storage, rows)


class FakeRecord(dict):
    def asDict(self):  # noqa: N802 - pyspark API 이름
        return dict(self)


class FakeReader:
    def __init__(self, storage):
        self.storage = storage

    def parquet(self, path):
        return FakeRDDCollect(self.storage.tables[path])


class FakeRDDCollect:
    def __init__(self, rows):
        self.rows = rows

    def collect(self):
        return [FakeRecord(r) for r in self.rows]


class FakeContext:
    def parallelize(self, rows, numSlices):  # noqa: N803 - pyspark API 이름
        return FakeRDD(rows)


class FakeSpark:
    def __init__(self, storage):
        self.storage = storage
        self.read = FakeReader(storage)
        self.sparkContext = FakeContext()

    def createDataFrame(self, rdd, schema):  # noqa: N802 - pyspark API 이름
        return FakeDataFrame(self.storage, rdd.items)


def fake_types_module():
    """pyspark가 없어도 run()의 'from pyspark.sql import types as T'가 되도록 하는 가짜."""
    types = ModuleType("pyspark.sql.types")
    types.StructType = list
    types.StructField = lambda name, dtype, nullable: name
    types.StringType = types.LongType = lambda: None
    sql = ModuleType("pyspark.sql")
    sql.types = types
    pyspark = ModuleType("pyspark")
    pyspark.sql = sql
    return {"pyspark": pyspark, "pyspark.sql": sql, "pyspark.sql.types": types}


def test_rerun_same_batch_clears_stale_quarantine_partition(monkeypatch):
    for name, module in fake_types_module().items():
        monkeypatch.setitem(sys.modules, name, module)

    docs = [spark_job.document_to_row(doc("A")), spark_job.document_to_row(doc("B"))]
    storage = FakeStorage({"in/docs": docs})
    spark = FakeSpark(storage)

    def flaky(path, document_id):  # 1회차: A 파싱 실패
        if document_id == "A":
            return ParseOutcome(document_id, [], "TimeoutError: 일시 장애")
        return fake_parser(path, document_id)

    batch_1 = spark_job.run(spark, "in/docs", None, "out", parser=flaky)
    chunks_path = f"out/chunks/batch_id={batch_1}"
    quarantine_path = f"out/quarantines/batch_id={batch_1}"
    assert [r[0] for r in storage.tables[chunks_path]] == ["B:1:0"]
    assert [r[0] for r in storage.tables[quarantine_path]] == ["A"]

    # 2회차: 같은 문서 → 같은 batch_id. A가 이번엔 성공한다.
    batch_2 = spark_job.run(spark, "in/docs", None, "out", parser=fake_parser)
    assert batch_2 == batch_1
    assert sorted(r[0] for r in storage.tables[chunks_path]) == ["A:1:0", "B:1:0"]
    # 0건이어도 덮어써야 한다: 1회차의 격리 행이 남으면 A가 청크·격리 양쪽에 보인다
    assert storage.tables[quarantine_path] == []


def test_rerun_same_batch_clears_stale_chunk_partition(monkeypatch):
    for name, module in fake_types_module().items():
        monkeypatch.setitem(sys.modules, name, module)

    storage = FakeStorage({"in/docs": [spark_job.document_to_row(doc("A"))]})
    spark = FakeSpark(storage)
    batch_id = spark_job.run(spark, "in/docs", None, "out", parser=fake_parser)
    assert len(storage.tables[f"out/chunks/batch_id={batch_id}"]) == 1

    def broken(path, document_id):
        return ParseOutcome(document_id, [], "PDFSyntaxError: broken")

    spark_job.run(spark, "in/docs", None, "out", parser=broken)
    assert storage.tables[f"out/chunks/batch_id={batch_id}"] == []
    assert len(storage.tables[f"out/quarantines/batch_id={batch_id}"]) == 1


def test_run_carries_region_column_and_supply_type_names(monkeypatch):
    for name, module in fake_types_module().items():
        monkeypatch.setitem(sys.modules, name, module)

    docs = [{**spark_job.document_to_row(doc("A")), "region": "세종특별자치시"}]
    storage = FakeStorage({"in/docs": docs})
    batch_id = spark_job.run(
        FakeSpark(storage),
        "in/docs",
        None,
        "out",
        parser=two_page_parser,
        supply_type_names=("신혼부부 특별공급",),
    )
    names = [n for n, _ in spark_job.OUTPUT_COLUMNS["chunk"]]
    (stored,) = storage.tables[f"out/chunks/batch_id={batch_id}"]
    chunk = spark_job.row_to_chunk(dict(zip(names, stored, strict=True)))
    assert chunk.metadata[META_REGION] == "세종특별자치시"
    assert chunk.metadata[META_SUPPLY_TYPES] == "신혼부부 특별공급"
    assert (chunk.page, chunk.end_page) == (3, 4)
