"""deploy.load_corpus: 비용 상한, 장부 이어 세기, 로컬 전용, 월별 예산 계산, 실제 적재(통합)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from housing_rag.deploy import load_corpus as lc
from housing_rag.deploy.connection import DeployError
from housing_rag.domain import BlockKind, DocumentKind, ParsedBlock, SourceDocument
from housing_rag.eval.corpus import ManifestDocument
from housing_rag.llm.usage import PriceTable, UsageMeter

PRICES = PriceTable.from_dict({"openai": {"text-embedding-3-small": {"input": 0.02}}})


class FakeApi:
    """OpenAIEmbedder 흉내: 요청마다 meter에 실제 토큰(글자 수)을 기록한다."""

    provider = "openai"
    model = "text-embedding-3-small"
    dimension = 4
    cache_namespace = "openai|text-embedding-3-small|4"

    def __init__(self, meter: UsageMeter) -> None:
        self.meter = meter
        self.calls: list[list[str]] = []

    def plan_batches(self, items):  # noqa: ANN001, ANN201
        return [list(items)]

    def embed(self, texts):  # noqa: ANN001, ANN201
        self.calls.append(list(texts))
        self.meter.record(
            provider="openai",
            model=self.model,
            operation="embedding",
            input_tokens=sum(len(t) for t in texts),
        )
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]


def test_budget_guard_refuses_a_request_that_would_cross_the_cap_before_sending_it() -> None:
    meter = UsageMeter(PRICES)
    api = FakeApi(meter)
    # 1M 글자 = $0.02. 상한 $0.03, 앞선 실행 $0.01
    guard = lc.BudgetGuard(api, meter, cap_usd=0.03, price_per_million=0.02, prior_spent_usd=0.01)
    guard.embed(["가" * 500_000])  # 예상 $0.01 → 합계 $0.02
    assert guard.spent_usd() == pytest.approx(0.02)
    with pytest.raises(lc.BudgetExceeded):
        guard.embed(["가" * 600_000])  # 예상 $0.012 → $0.032 > $0.03
    assert len(api.calls) == 1  # 넘는 요청은 보내지 않았다
    # 캐시가 쓰는 속성은 inner 것을 보여 준다
    assert guard.cache_namespace == api.cache_namespace
    assert guard.plan_batches([(0, "a")]) == [[(0, "a")]]
    assert (guard.provider, guard.model, guard.dimension) == ("openai", api.model, 4)


def test_budget_guard_paces_requests_under_the_tokens_per_minute_limit() -> None:
    meter = UsageMeter(PRICES)
    api = FakeApi(meter)
    now = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    guard = lc.BudgetGuard(
        api,
        meter,
        cap_usd=10.0,
        price_per_million=0.02,
        tokens_per_minute=1000,
        sleep=sleep,
        clock=lambda: now[0],
    )
    guard.embed(["가" * 600])
    now[0] += 10
    guard.embed(["가" * 400])  # 합계 1000: 기다리지 않는다
    assert slept == []
    guard.embed(["가" * 300])
    assert slept == [pytest.approx(50.0)]  # 0초 요청이 60초에 창을 벗어난다
    assert guard.paced_seconds == pytest.approx(50.0)
    guard.embed(["가" * 5000])  # 한도보다 큰 요청 하나: 창이 빌 때까지 기다린 뒤 보낸다
    assert len(api.calls) == 4


def test_budget_guard_with_cache_pays_once_per_text(tmp_path: Path) -> None:
    from housing_rag.store.embedding_cache import CachedEmbedder, SqliteEmbeddingCache

    meter = UsageMeter(PRICES)
    api = FakeApi(meter)
    guard = lc.BudgetGuard(api, meter, cap_usd=1.0, price_per_million=0.02)
    with SqliteEmbeddingCache(tmp_path / "c.sqlite") as cache:
        cached = CachedEmbedder(guard, cache, namespace=guard.cache_namespace)
        loader = lc.LoadEmbedder(cached, meter, cached, guard)
        info = lc.warm_cache(loader, ["공고 A", "공고  A", "공고 B"], log=lambda _m: None)
        assert info["missing_before"] == 2  # 공백만 다른 텍스트는 같은 캐시 키
        again = lc.warm_cache(loader, ["공고 A", "공고 B"], log=lambda _m: None)
        assert again["missing_before"] == 0
        assert len(api.calls) == 1


def test_warm_cache_stops_before_sending_anything_when_the_estimate_is_over_the_cap(
    tmp_path: Path,
) -> None:
    from housing_rag.store.embedding_cache import CachedEmbedder, SqliteEmbeddingCache

    meter = UsageMeter(PRICES)
    api = FakeApi(meter)
    guard = lc.BudgetGuard(api, meter, cap_usd=0.001, price_per_million=0.02)
    with SqliteEmbeddingCache(tmp_path / "c.sqlite") as cache:
        cached = CachedEmbedder(guard, cache, namespace=guard.cache_namespace)
        loader = lc.LoadEmbedder(cached, meter, cached, guard)
        with pytest.raises(lc.BudgetExceeded):
            lc.warm_cache(loader, ["가" * 100_000], log=lambda _m: None)
    assert api.calls == []


def test_prior_run_spend_sums_only_the_same_run_and_namespace(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.json"
    assert lc.prior_run_spend(ledger, "ns", "load-1y") == 0.0
    ledger.write_text(
        json.dumps(
            {
                "ns": {
                    "runs": [
                        {"run": "load-1y", "cost_usd": 0.4},
                        {"run": "other", "cost_usd": 5.0},
                        {"run": "load-1y", "cost_usd": 0.25},
                    ]
                },
                "other-ns": {"runs": [{"run": "load-1y", "cost_usd": 9.0}]},
            }
        ),
        encoding="utf-8",
    )
    assert lc.prior_run_spend(ledger, "ns", "load-1y") == pytest.approx(0.65)


def test_check_local_refuses_neon_and_remote_hosts() -> None:
    lc.check_local("DATABASE_URL", "postgresql://u:p@localhost:5432/db")
    lc.check_local("DATABASE_URL", "postgresql://u:p@127.0.0.1/db")
    with pytest.raises(DeployError):
        lc.check_local("NEON_DATABASE_URL", "postgresql://u:p@localhost/db")
    with pytest.raises(DeployError) as info:
        lc.check_local("DATABASE_URL", "postgresql://u:secret@ep-x.neon.tech/db")
    assert "secret" not in str(info.value)


def test_months_fit_accumulates_from_the_newest_month() -> None:
    by_month = [
        {"month": "2026-01", "chunks": 100},
        {"month": "2026-03", "chunks": 300},
        {"month": "2026-02", "chunks": 200},
    ]
    rows = lc.months_fit(by_month, bytes_per_chunk=lc.MIB, fixed_bytes=10 * lc.MIB, budget_mb=520)
    assert [(r["months"], r["from_month"], r["chunks"]) for r in rows] == [
        (1, "2026-03", 300),
        (2, "2026-02", 500),
        (3, "2026-01", 600),
    ]
    assert [r["projected_mb"] for r in rows] == [310.0, 510.0, 610.0]
    assert [r["fits"] for r in rows] == [True, True, False]


def test_reason_code_groups_quarantine_reasons() -> None:
    assert lc._reason_code("validation: zero_chunks") == "validation: zero_chunks"
    assert (
        lc._reason_code("correction box: d1: [unmatched_piece] 조각 3개가 ...")
        == "correction box: [unmatched_piece]"
    )


# ---------------------------------------------------------------------------
# 통합: 실제 PostgreSQL 임시 스키마에 적재 경로로 싣는다
# ---------------------------------------------------------------------------


def _manifest_doc(notice_id: str, base: date, kind: DocumentKind = DocumentKind.ORIGINAL):
    document = SourceDocument(
        notice_id=notice_id,
        document_id=f"doc-{notice_id}",
        kind=kind,
        source_url="https://example.invalid",
        source_name="청약홈",
        base_date=base,
        collected_at=datetime(2026, 12, 1, tzinfo=UTC),
        checksum=f"sum-{notice_id}",
        path=f"pdf/{notice_id}.pdf",
    )
    return ManifestDocument(document, Path(document.path), "세종", notice_id)


def _blocks(document_id: str, text: str) -> list[ParsedBlock]:
    return [
        ParsedBlock(document_id, 1, BlockKind.TEXT, "1", "신청 자격", text),
        ParsedBlock(
            document_id, 2, BlockKind.TEXT, "2", "공급 일정", "청약 접수는 3일간 진행합니다."
        ),
    ]


@pytest.fixture
def temp_schema_conn():
    psycopg = pytest.importorskip("psycopg")
    import os

    url = os.environ.get("DATABASE_URL", "postgresql://housing:housing@localhost:5432/housing")
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL 연결 실패 ({exc.__class__.__name__})")
    name = f"test_load_{uuid.uuid4().hex[:10]}"
    conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    conn.execute(f"CREATE SCHEMA {name}")
    conn.execute(f"SET search_path TO {name}, public")
    try:
        yield conn
    finally:
        conn.execute(f"DROP SCHEMA IF EXISTS {name} CASCADE")
        conn.close()


@pytest.mark.integration
def test_load_documents_is_idempotent_and_stores_text_that_had_nul(temp_schema_conn) -> None:
    from housing_rag.store import repository as repo
    from housing_rag.store.embedding import HashingEmbedder

    conn = temp_schema_conn
    embedder = HashingEmbedder(dimension=16)
    repo.apply_migrations(conn, 16, storage="halfvec", create_vector_index=False)
    docs = [
        _manifest_doc("N1", date(2026, 1, 10)),
        _manifest_doc("N2", date(2026, 2, 3)),
        _manifest_doc("N3", date(2026, 2, 20), DocumentKind.CORRECTION),  # 정정 반영본 → v1
        _manifest_doc("N4", date(2026, 3, 1)),  # 블록 없음 → 청크 0건 격리
    ]
    blocks = {
        "doc-N1": _blocks("doc-N1", "• 단지\x00주변으로\x00소공원1호가 있습니다."),
        "doc-N2": _blocks("doc-N2", "•\x07금회 공급되는 주택은 토지임대부 분양주택입니다."),
        "doc-N3": _blocks("doc-N3", "무주택세대구성원만 신청할 수 있습니다."),
        "doc-N4": [],
    }
    first = lc.load_documents(conn, docs, blocks, embedder, log=lambda _m: None)
    assert set(first.loaded) == {"doc-N1", "doc-N2", "doc-N3"}
    assert first.loaded["doc-N3"]["reissue"] is True
    assert first.quarantined == {"doc-N4": "validation: zero_chunks"}

    stored = [r[0] for r in conn.execute("SELECT text FROM chunks ORDER BY chunk_key").fetchall()]
    assert "• 단지 주변으로 소공원1호가 있습니다." in stored  # NUL이 공백이 되어 저장됐다
    assert not any("\x00" in t or "\x07" in t for t in stored)
    kind = conn.execute(
        "SELECT d.kind, min(c.valid_from_version) FROM chunks c "
        "JOIN documents d USING (document_id) WHERE d.document_id = 'doc-N3' GROUP BY 1"
    ).fetchone()
    assert tuple(kind) == ("correction", 1)

    rows_before = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
    second = lc.load_documents(conn, docs, blocks, embedder, log=lambda _m: None)
    assert second.loaded == {}
    assert sorted(second.already) == ["doc-N1", "doc-N2", "doc-N3"]
    assert conn.execute("SELECT count(*) FROM chunks").fetchone()[0] == rows_before

    assert lc.ensure_vector_index(conn, log=lambda _m: None) is not None
    assert lc.ensure_vector_index(conn, log=lambda _m: None) is None  # 이미 있으면 건너뛴다
    lc.vacuum_analyze(conn, log=lambda _m: None)
    report = lc.storage_report(conn)
    assert report["counts"]["rows"] == rows_before
    assert report["counts"]["published_notices"] == 3
    assert [m["month"] for m in report["counts"]["by_month"]] == ["2026-01", "2026-02"]
    assert report["chunks"]["hnsw_bytes"] > 0 and report["chunks"]["gin_keyword_bytes"] > 0
    assert report["neon_projection"]["months"][0]["from_month"] == "2026-02"
    assert (
        "competition_records" not in report["tables"]
        or "competition_records" in (report["external_tables"])
    )
    assert lc.format_markdown(
        {
            "generated_at": "t",
            "window": {"since": "2026-01-01", "until": "2026-04-01"},
            "run_name": "r",
            "embedder": "hashing",
            "storage": "halfvec",
            "cost_cap_usd": 2.0,
            "selection": {},
            "storage_report": report,
            "embedding_usage": {"calls": 0, "input_tokens": 0, "cost_usd": 0.0},
        }
    ).startswith("# 말뭉치 적재")
