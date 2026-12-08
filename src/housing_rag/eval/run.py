"""평가 실행 CLI.

    python -m housing_rag.eval.run --retriever keyword --name baseline-keyword
    python -m housing_rag.eval.run --retriever hybrid,vector,pg-keyword --name baseline-pg

--retriever (쉼표로 여러 개, PostgreSQL 검색기는 한 번 적재해 함께 쓴다)
  keyword     메모리 BM25 (외부 서비스 없음)
  hybrid      PostgreSQL HybridNoticeSearch mode=hybrid (벡터 + 키워드 RRF)
  vector      같은 검색기 mode=vector
  pg-keyword  같은 검색기 mode=keyword (ts_rank_cd)
PostgreSQL 검색기는 임시 스키마(eval_xxxx)를 만들어 manifest의 PDF를 현재 적재 경로
(parse_pdf → wiring.load_original, HashingEmbedder)로 게시한 뒤 검색하고, 끝나면 스키마를
지운다(--keep-schema로 남김). 결과는 eval/results/<name>.json 과 .md.

임베더 (--embedder, 기본 hashing)
  hashing  HashingEmbedder(--embed-dim, 기본 256). 의미가 없는 바닥값
  openai   llm.settings.build_embedder (OPENAI_EMBEDDING_MODEL, 기본 text-embedding-3-small).
           --embed-dim으로 API dimensions를 준다(기본 1536)
  local    sentence-transformers (LOCAL_EMBEDDING_MODEL, 기본 BAAI/bge-m3, 1024). HF_HUB_OFFLINE이
           비어 있으면 1로 둔다(로컬 캐시의 모델만 쓴다)
openai·local은 영속 캐시(store.embedding_cache, EMBEDDING_CACHE_PATH)를 거쳐 말뭉치를 임베딩하므로
다시 돌리면 돈·시간이 들지 않는다. 질의는 캐시를 거치지 않는 inner 임베더로 임베딩해 실제 질의
임베딩 지연을 잰다(결과의 embed_ms). --storage vector|halfvec는 chunks.embedding 열 형식이다.
결과 config.embedding에 캐시 적중, 말뭉치 적재·질의 임베딩의 실제 토큰·비용(UsageMeter),
config.corpus.storage_stats에 표·HNSW 인덱스 크기가 남는다. 말뭉치 임베딩 비용은 캐시 namespace별
누적 장부(<results-dir>/embedding-ledger.json, update_ledger)에 쌓고 그 값을
config.embedding.corpus_ledger로 남긴다(캐시 적중 재실행이 0원으로 보고되지 않게).

--parser pdfplumber|upstage (기본 pdfplumber = 현재 파서): PDF → 블록 파서만 바꾼다
(ingest.pdf_parsers). 청킹·정정 박스 표시·적재·검색·채점은 같은 코드다. 결과 config.corpus에
parser(이름·지문·요청 설정), parse_documents(문서별 파싱 시간·usage 쪽 수·응답 모델)가 남고,
블록 캐시 키에도 파서 종류가 들어가 두 색인이 섞이지 않는다. 과금 쪽 수는 두 값으로 남긴다.
parse_pages_usage·parse_cost_usd는 말뭉치를 한 번 파싱하는 데 드는 쪽 수(응답 usage.pages 합)와
비용(설정 단가 기준 추정)이고 캐시 적중 여부와 무관하다. parse_pages_billed_this_run은 이번
실행이 실제로 새로 호출해 과금된 쪽 수다(응답·블록 캐시에서 읽은 문서는 0).
upstage는 UPSTAGE_API_KEY가 필요하다(--env-file로 다른 위치의 .env를 읽을 수 있다). 응답 원본을
--upstage-cache-dir(기본 data/cache/upstage_parse)에 저장해 다시 돌릴 때는 호출하지 않는다.
--upstage-offline이면 캐시만 쓴다. 401/403(크레딧 부족 등)은 재시도 없이 종료 코드 2로 멈춘다.
기본 파서가 아닐 때 문서가 하나라도 파싱에 실패하면 결과 파일을 쓰지 않고 종료 코드 3으로
멈춘다(빠진 문서의 질문이 blocked로 빠져 분모가 기준선과 달라지기 때문). 그래도 돌리려면
--allow-parse-errors를 준다. 시간 초과·5xx 뒤 재시도는 서버가 앞 요청을 이미 처리했다면 같은
쪽이 두 번 과금될 수 있다(확인 못 함). 피하려면 UPSTAGE_PARSE_MAX_RETRIES=0으로 돌린다. 재시도한
요청 수는 parse_documents의 retried_requests에 남는다.

    # 기준선과 같은 설정에서 파서만 바꾼 실행 (세종 15건 856쪽, 표준 모드 쪽당 단가는 설정 참고)
    python -m housing_rag.eval.run --parser upstage --retriever hybrid --embedder openai \
        --embed-dim 512 --storage halfvec --name upstage-parse-openai3s-512-halfvec-hybrid \
        --results-dir eval/results/upstage
    # 떨어진 질문의 원인 분류, 표·쪽 번호·정정 박스 점검: python -m housing_rag.eval.parser_diag -h

--merge-short-chunks (실험): 정정 박스 표시 뒤 이웃한 짧은 글 청크(200자 미만)를 800자 안에서
합친다(ingest.chunking.merge_short_text_chunks). 서비스 적재 경로의 기본값은 꺼짐이다. 결과 설정의
corpus.merge_short_text에 남는다.

--bypass-validation (진단용): 적재 경로는 그대로 두고 게시 전 검증(validate_batch)만 통과시킨다.
검증이 실제 PDF 대부분을 막는 동안에도 검색기끼리 비교(hybrid/vector/keyword)를 하려는 것이다.
서비스가 실제로 게시하는 말뭉치가 아니므로 결과 설정에 validation_bypassed로 남고, 이름에도
표시해야 한다(예: -novalidate).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from housing_rag.eval import corpus as corpus_mod
from housing_rag.eval.dataset import dataset_hash, load_dataset
from housing_rag.eval.report import blocked_list, category_table, summary_table
from housing_rag.eval.retrievers import (
    KeywordBM25Retriever,
    PostgresRetriever,
    connect,
    create_temp_schema,
    drop_schema,
    load_corpus_into_postgres,
)
from housing_rag.eval.runner import RunConfig, build_result, run_items, write_result
from housing_rag.ingest.pdf_parsers import DEFAULT_PARSER, PARSER_KINDS, build_pdf_parser
from housing_rag.ingest.upstage_client import UpstageAccessError

PG_MODES = {"hybrid": "hybrid", "vector": "vector", "pg-keyword": "keyword"}
RETRIEVERS = ("keyword", *PG_MODES)
# 여러 검색기를 한 번에 돌릴 때 결과 이름 뒤에 붙는 말
NAME_SUFFIX = {
    "keyword": "keyword-mem",
    "hybrid": "hybrid",
    "vector": "vector",
    "pg-keyword": "keyword",
}
DEFAULT_DATABASE_URL = "postgresql://housing:housing@localhost:5432/housing"
EMBEDDERS = ("hashing", "openai", "local")
DEFAULT_DIMS = {"hashing": 256, "openai": 1536, "local": 1024}
WARMUP_QUERY = "청약 공고 평가 워밍업"


@dataclasses.dataclass
class EvalEmbedders:
    """말뭉치 적재용(캐시 거침)과 질의용(캐시 없음) 임베더, 실제 사용량 기록기."""

    corpus: Any
    query: Any
    meter: Any = None
    settings_repr: str = ""

    def usage_since(self, start: int) -> dict[str, Any]:
        """meter 기록 start번째 이후의 합계 (호출 수·실제 입력 토큰·비용 USD)."""
        if self.meter is None:
            return {"calls": 0, "input_tokens": 0, "cost_usd": 0.0}
        records = self.meter.records[start:]
        costs = [r.cost_usd for r in records]
        return {
            "calls": len(records),
            "failed": sum(1 for r in records if not r.ok),
            "input_tokens": sum(r.input_tokens for r in records),
            "cost_usd": None if any(c is None for c in costs) else round(sum(costs), 6),
            "response_models": sorted({r.response_model for r in records if r.response_model}),
            "latency_ms_total": round(sum(r.latency_ms for r in records), 1),
        }

    def mark(self) -> int:
        return 0 if self.meter is None else len(self.meter.records)


def build_eval_embedders(kind: str, dim: int | None, model: str | None = None) -> EvalEmbedders:
    """평가용 임베더. openai·local은 llm.settings.build_embedder(캐시 포함)로 만든다."""
    from housing_rag.store.embedding import HashingEmbedder

    dim = dim or DEFAULT_DIMS[kind]
    if kind == "hashing":
        embedder = HashingEmbedder(dimension=dim)
        return EvalEmbedders(embedder, embedder, None, f"HashingEmbedder(dimension={dim})")
    from housing_rag.llm.settings import LLMSettings, build_embedder, build_usage_meter

    if kind == "local":
        os.environ.setdefault("HF_HUB_OFFLINE", "1")
    changes: dict[str, Any] = {"embedding_provider": kind, "embedding_dim": dim}
    if model:
        changes["openai_embedding_model" if kind == "openai" else "local_embedding_model"] = model
    settings = dataclasses.replace(LLMSettings.from_env(), **changes)
    meter = build_usage_meter(settings)
    corpus = build_embedder(settings, meter=meter)
    query = getattr(corpus, "inner", corpus)  # CachedEmbedder.inner: 캐시 없이 실제 호출
    return EvalEmbedders(corpus, query, meter, repr(settings))


def embedding_config(
    embedders: EvalEmbedders, storage: str, load_usage: dict[str, Any]
) -> dict[str, Any]:
    from housing_rag.store.embedding_cache import namespace_of

    corpus = embedders.corpus
    cache = getattr(corpus, "cache", None)
    stats = getattr(corpus, "stats", None)
    query = embedders.query
    local_stats = getattr(query, "stats", None)
    return {
        "provider": getattr(corpus, "provider", type(corpus).__name__),
        "model": getattr(corpus, "model", ""),
        "dimension": corpus.dimension,
        "storage": storage,
        "corpus_embedder": type(corpus).__name__,
        "query_embedder": type(query).__name__ + " (no cache)",
        "cache_path": None if cache is None else str(cache.path),
        # CachedEmbedder.namespace가 실제 캐시 키 접두어다(로컬 모델은 잘림 길이까지 들어간다).
        "cache_namespace": getattr(corpus, "namespace", None) or namespace_of(corpus),
        "cache_stats": stats.as_dict() if hasattr(stats, "as_dict") else None,
        "local_stats": dataclasses.asdict(local_stats)
        if dataclasses.is_dataclass(local_stats)
        else None,
        "corpus_load_usage": load_usage,
    }


LEDGER_FILE = "embedding-ledger.json"


def update_ledger(
    path: Path, namespace: str, *, run: str, texts: int, usage: dict[str, Any], seconds: float
) -> dict[str, Any]:
    """임베딩 장부(캐시 namespace별 누적 실제 사용량)를 갱신하고 그 namespace 항목을 돌려준다.

    캐시가 있어 같은 텍스트는 한 번만 돈이 든다. 그래서 '이 말뭉치를 이 설정으로 임베딩하는
    비용'은 namespace별로 캐시 미적중(texts)·실제 토큰·비용을 실행마다 더한 값이다. 캐시
    적중 재실행(0원)이나 같은 벡터를 쓰는 다른 저장 형식(vector/halfvec)도 이 값을 본다.
    texts가 0이면 갱신하지 않는다.
    """
    ledger: dict[str, Any] = {}
    if path.exists():
        ledger = json.loads(path.read_text(encoding="utf-8"))
    entry = ledger.setdefault(
        namespace,
        {"texts_embedded": 0, "input_tokens": 0, "cost_usd": 0.0, "embed_seconds": 0.0, "runs": []},
    )
    if texts > 0:
        cost = usage.get("cost_usd")
        entry["texts_embedded"] += texts
        entry["input_tokens"] += int(usage.get("input_tokens") or 0)
        entry["cost_usd"] = (
            None
            if cost is None or entry["cost_usd"] is None
            else round(entry["cost_usd"] + cost, 6)
        )
        entry["embed_seconds"] = round(entry["embed_seconds"] + seconds, 1)
        entry["runs"].append(
            {
                "run": run,
                "at": datetime.now(UTC).isoformat(timespec="seconds"),
                "texts": texts,
                "input_tokens": int(usage.get("input_tokens") or 0),
                "cost_usd": cost,
                "seconds": round(seconds, 1),
            }
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(ledger, ensure_ascii=False, indent=1), encoding="utf-8")
    return {k: v for k, v in entry.items() if k != "runs"} | {"ledger_runs": len(entry["runs"])}


def parse_keyword_options(strategy: str, items: Sequence[str]) -> Any:
    """--keyword-strategy와 --keyword-option NAME=VALUE를 KeywordOptions로 만든다."""
    from housing_rag.store.retrieval import KeywordOptions

    types = {f.name: f.type for f in dataclasses.fields(KeywordOptions)}
    values: dict[str, Any] = {"strategy": strategy}
    for item in items:
        name, sep, raw = item.partition("=")
        name = name.strip()
        if not sep or name not in types or name == "strategy":
            raise SystemExit(f"--keyword-option: {item!r} (손잡이: {sorted(types)})")
        kind = str(types[name])
        values[name] = float(raw) if kind == "float" else int(raw) if kind == "int" else raw.strip()
    try:
        return KeywordOptions(**values)
    except ValueError as exc:
        raise SystemExit(f"--keyword-option: {exc}") from exc


def _load_env_file(env_file: str | None) -> None:
    """env_file 값을 os.environ에 채운다(이미 있는 환경 변수는 그대로: 환경 변수가 이긴다).

    기본값(./.env)이면 아무것도 하지 않는다: 각 설정이 예전처럼 스스로 ./.env를 읽는다.
    다른 위치의 .env(작업 트리 밖)를 쓸 때 임베더·파서 설정이 모두 같은 파일을 보게 한다.
    """
    if not env_file or Path(env_file) == Path(".env") or not Path(env_file).is_file():
        return
    from dotenv import dotenv_values

    for key, value in dotenv_values(env_file).items():
        if value is not None:
            os.environ.setdefault(key, value)


def _markdown(result_json: dict[str, Any]) -> str:
    return (
        "\n\n".join(
            [
                f"# {result_json['name']}",
                summary_table([result_json]),
                "## By category",
                category_table(result_json),
                "## Blocked items",
                blocked_list(result_json),
            ]
        )
        + "\n"
    )


def _parse_usage(reports: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """문서별 기록 → 과금 쪽 수 합계.

    parse_pages_usage / parse_cost_usd: 말뭉치를 한 번 파싱하는 데 드는 쪽 수와 비용. 응답의
    usage.pages에서 온 값이라 응답 캐시·블록 캐시 적중과 무관하게 같다. 쪽이 있는데 비용을
    모르는 문서가 하나라도 있으면 비용은 None(모름)이다.
    parse_pages_billed_this_run: 이번 실행이 새로 호출해 과금된 쪽 수. 블록 캐시에서 읽은
    문서는 파서를 부르지 않았으므로 세지 않는다.
    """
    pages = 0
    cost: float | None = 0.0
    this_run = 0
    for report in reports.values():
        usage = int(report.get("usage_pages") or 0)
        pages += usage
        if usage and report.get("cost_usd") is None:
            cost = None
        elif cost is not None:
            cost += float(report.get("cost_usd") or 0.0)
        if not report.get("from_cache"):
            this_run += int(report.get("pages_billed") or 0)
    return {
        "parse_pages_usage": pages,
        "parse_cost_usd": None if cost is None else round(cost, 4),
        "parse_pages_billed_this_run": this_run,
    }


def _corpus_config(parsed: corpus_mod.ParsedCorpus) -> dict[str, Any]:
    reports = parsed.document_reports
    return {
        "parser": parsed.parser_config,
        "parser_fingerprint": parsed.parser_fingerprint,
        "parse_documents": reports,
        **_parse_usage(reports),
        "chunking_fingerprint": corpus_mod.chunking_fingerprint(),
        "documents": len(parsed.documents),
        "parse_errors": parsed.parse_errors,
        "parse_seconds": round(parsed.parse_seconds, 1),
        "parse_cache_hits": parsed.cache_hits,
    }


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="공고 근거 검색 평가")
    parser.add_argument("--dataset", default="eval/datasets/notice_qa_v1.jsonl")
    parser.add_argument("--manifest", default="data/raw/applyhome/manifest.jsonl")
    parser.add_argument(
        "--pdf-root", default=".", help="manifest의 path가 상대 경로일 때 기준 폴더"
    )
    parser.add_argument(
        "--retriever", default="keyword", help=f"쉼표 구분: {', '.join(RETRIEVERS)}"
    )
    parser.add_argument("--name", required=True, help="결과 파일 이름 (여러 검색기면 뒤에 -검색기)")
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--no-scope", action="store_true", help="질문의 공고 범위를 쓰지 않는다")
    parser.add_argument("--abstain-threshold", type=float, default=None)
    parser.add_argument("--results-dir", default="eval/results")
    parser.add_argument("--cache-dir", default=str(corpus_mod.DEFAULT_CACHE_DIR))
    parser.add_argument(
        "--database-url", default=os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
    )
    parser.add_argument("--embedder", choices=EMBEDDERS, default="hashing")
    parser.add_argument(
        "--embed-dim",
        type=int,
        default=None,
        help="임베딩 차원 (기본: hashing 256, openai 1536, local 1024)",
    )
    parser.add_argument(
        "--embedding-model", default=None, help="openai·local 모델 이름 (기본: 설정)"
    )
    parser.add_argument("--storage", choices=("vector", "halfvec"), default="vector")
    parser.add_argument(
        "--scope-strategy",
        choices=("prefilter", "postfilter"),
        default="prefilter",
        help="PostgreSQL에서 질문의 공고 범위를 거는 방법 (retrievers.PostgresRetriever)",
    )
    parser.add_argument("--scoped-fetch-k", type=int, default=100, help="postfilter 후보 수")
    parser.add_argument(
        "--keyword-strategy",
        choices=("selective", "all"),
        default="selective",
        help="키워드 질의 (store.retrieval.KeywordOptions.strategy). all = 옛 질의(모든 토큰 OR)",
    )
    parser.add_argument(
        "--keyword-option",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="KeywordOptions 손잡이 (예: max_tokens=12, max_df_ratio=0.05). 여러 번 줄 수 있다",
    )
    parser.add_argument("--keep-schema", action="store_true")
    parser.add_argument(
        "--parser",
        choices=PARSER_KINDS,
        default=DEFAULT_PARSER,
        help="PDF → 블록 파서 (기본: 현재 파서 pdfplumber)",
    )
    parser.add_argument(
        "--env-file", default=".env", help="설정을 읽을 .env (환경 변수가 이긴다. 기본 ./.env)"
    )
    parser.add_argument(
        "--upstage-cache-dir", default=None, help="Document Parse 응답 캐시 (기본: 설정값)"
    )
    parser.add_argument(
        "--upstage-offline", action="store_true", help="Document Parse를 부르지 않고 캐시만 쓴다"
    )
    parser.add_argument(
        "--allow-parse-errors",
        action="store_true",
        help="기본 파서가 아닐 때 파싱에 실패한 문서가 있어도 평가를 계속한다 (분모가 달라진다)",
    )
    parser.add_argument(
        "--merge-short-chunks",
        action="store_true",
        help="실험: 이웃한 짧은 글 청크를 합쳐 적재 (ingest.chunking.merge_short_text_chunks)",
    )
    parser.add_argument(
        "--bypass-validation",
        action="store_true",
        help="진단용: 게시 전 검증 실패를 무시하고 적재 (결과에 기록)",
    )
    args = parser.parse_args(argv)

    names = [r.strip() for r in args.retriever.split(",") if r.strip()]
    unknown = [r for r in names if r not in RETRIEVERS]
    if unknown:
        parser.error(f"모르는 검색기: {unknown}")

    _load_env_file(args.env_file)
    items = load_dataset(args.dataset)
    base_config = {
        "dataset": args.dataset,
        "dataset_sha256": dataset_hash(args.dataset),
        "dataset_items": len(items),
        "manifest": args.manifest,
    }
    run_config = RunConfig(
        k=args.k, scope=not args.no_scope, abstain_threshold=args.abstain_threshold
    )
    documents = corpus_mod.read_manifest_documents(args.manifest, args.pdf_root)
    cache_dir = Path(args.cache_dir) if args.cache_dir else None
    pdf_parser = build_pdf_parser(
        args.parser,
        env_file=args.env_file,
        cache_dir=args.upstage_cache_dir,
        offline=True if args.upstage_offline else None,
    )
    try:
        parsed = corpus_mod.parse_documents(documents, cache_dir=cache_dir, parser=pdf_parser)
    except UpstageAccessError as exc:  # 401/403: 모든 문서가 같은 이유로 실패한다. 멈춘다
        print(f"parser {args.parser}: {exc}", file=sys.stderr)
        return 2
    print(
        f"parser {parsed.parser_name} {parsed.parser_fingerprint}: "
        f"parsed {len(parsed.blocks)}/{len(documents)} documents "
        f"({parsed.cache_hits} from cache, {parsed.parse_seconds:.1f}s)"
    )
    for document_id, reason in parsed.parse_errors.items():
        print(f"  parse failed {document_id}: {reason}")
    if parsed.parse_errors and args.parser != DEFAULT_PARSER and not args.allow_parse_errors:
        print(
            f"parser {args.parser}: {len(parsed.parse_errors)}/{len(documents)} documents failed; "
            "기준선과 분모가 달라지므로 결과를 쓰지 않는다 (--allow-parse-errors로 계속)",
            file=sys.stderr,
        )
        return 3

    def finish(
        name: str, retriever: Any, extra: dict[str, Any], embedders: EvalEmbedders | None = None
    ) -> None:
        mark = embedders.mark() if embedders is not None else 0
        outcomes = run_items(items, retriever, run_config)
        describe = retriever.describe() if hasattr(retriever, "describe") else {}
        extra = dict(extra)
        if embedders is not None and "embedding" in extra:
            extra["embedding"] = {**extra["embedding"], "query_usage": embedders.usage_since(mark)}
        result = build_result(
            name, outcomes, run_config, {**base_config, **extra, "retriever": describe}
        )
        path = write_result(result, args.results_dir)
        data = result.to_json()
        md = path.with_suffix(".md")
        md.write_text(_markdown(data), encoding="utf-8")
        print(f"\nwrote {path} and {md}")
        print(summary_table([data]))

    def run_name(retriever_name: str) -> str:
        return args.name if len(names) == 1 else f"{args.name}-{NAME_SUFFIX[retriever_name]}"

    if "keyword" in names:
        chunks = []
        by_id = corpus_mod.documents_by_id(documents)
        for document_id, blocks in parsed.blocks.items():
            chunks.extend(
                corpus_mod.chunk_document(
                    by_id[document_id], blocks, merge_short_text=args.merge_short_chunks
                )
            )
        retriever = KeywordBM25Retriever(chunks)
        corpus_info = {
            **_corpus_config(parsed),
            "chunking": "eval.corpus.chunk_document",
            "merge_short_text": args.merge_short_chunks,
        }
        finish(run_name("keyword"), retriever, {"corpus": corpus_info})

    pg_names = [n for n in names if n in PG_MODES]
    if pg_names:
        from housing_rag.eval.retrievers import vector_storage_stats

        embedders = build_eval_embedders(args.embedder, args.embed_dim, args.embedding_model)
        embedder = embedders.corpus
        conn = connect(args.database_url)
        schema = create_temp_schema(conn)
        try:
            load_mark = embedders.mark()
            report = load_corpus_into_postgres(
                conn,
                documents,
                parsed.blocks,
                embedder,
                parse_errors=parsed.parse_errors,
                bypass_validation=args.bypass_validation,
                storage=args.storage,
                merge_short_text=args.merge_short_chunks,
            )
            load_usage = embedders.usage_since(load_mark)
            storage_stats = vector_storage_stats(conn)
            print(
                f"postgres schema {schema}: "
                f"loaded {len(report.loaded)}, skipped {len(report.skipped)}"
            )
            for document_id, reason in report.skipped.items():
                print(f"  skipped {document_id}: {reason}")
            for document_id, reason in report.validation_bypassed.items():
                print(f"  validation bypassed {document_id}: {reason}")
            corpus_info = {
                **_corpus_config(parsed),
                "loader": "wiring.load_original",
                "schema": schema,
                "loaded": report.loaded,
                "skipped": report.skipped,
                "load_seconds": round(report.seconds, 1),
                "bypass_validation": args.bypass_validation,
                "merge_short_text": args.merge_short_chunks,
                "validation_bypassed": report.validation_bypassed,
                "storage_stats": storage_stats,
            }
            print(
                f"storage {args.storage}: table {storage_stats['table_total_mb']} MB, "
                f"hnsw {storage_stats['vector_index_mb']} MB, "
                f"{storage_stats['bytes_per_chunk_total']} B/chunk; "
                f"load usage {load_usage}"
            )
            embedding_info = embedding_config(embedders, args.storage, load_usage)
            cache_stats = embedding_info.get("cache_stats") or {}
            local_stats = embedding_info.get("local_stats") or {}
            embedding_info["corpus_ledger"] = (
                None
                if args.embedder == "hashing"
                else update_ledger(
                    Path(args.results_dir) / LEDGER_FILE,
                    embedding_info["cache_namespace"],
                    run=args.name,
                    texts=int(cache_stats.get("misses", 0)),
                    usage=load_usage,
                    seconds=float(local_stats.get("seconds") or 0.0)
                    or load_usage.get("latency_ms_total", 0.0) / 1000,
                )
            )
            if args.embedder != "hashing":
                embedders.query.embed([WARMUP_QUERY])  # 모델 로드·연결 수립은 지연에서 뺀다
            keyword_options = parse_keyword_options(args.keyword_strategy, args.keyword_option)
            for name in pg_names:
                retriever = PostgresRetriever(
                    conn,
                    embedders.query,
                    mode=PG_MODES[name],
                    scope_strategy=args.scope_strategy,
                    scoped_fetch_k=args.scoped_fetch_k,
                    storage=args.storage,
                    search_options={"keyword_options": keyword_options},
                )
                extra = {"corpus": corpus_info, "embedding": embedding_info}
                finish(run_name(name), retriever, extra, embedders)
        finally:
            if not args.keep_schema:
                drop_schema(conn, schema)
            conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
