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
  upstage  Solar Embedding (llm.upstage_embedding, UPSTAGE_API_KEY). 말뭉치는 문서 모델
           (UPSTAGE_EMBEDDING_PASSAGE_MODEL, 기본 solar-embedding-2-passage), 질문은 질의 모델
           (UPSTAGE_EMBEDDING_QUERY_MODEL, 기본 solar-embedding-2-query)로 임베딩한다. 1024차원
           고정(dimensions 미지원)이라 --embed-dim은 1024만, --embedding-model은 받지 않는다
           (모델은 환경 변수로). 미리 정한 설정은 하나다:
             python -m housing_rag.eval.run --retriever hybrid,vector --embedder upstage
                 --storage halfvec --name emb-upstage2-1024-halfvec  (한 줄로)
           1024차원은 halfvec HNSW 한도(4000) 안이라 기존 스키마·검색을 그대로 쓴다. 크레딧이
           없으면 문서마다 요청 한 번씩 UpstageAccessDenied(HTTP 403)로 실패하고(재시도 없음),
           적재가 끝난 자리에서 결과 파일·장부를 쓰지 않고 끝난다. upstage는 문서가 하나라도
           빠지면(429 재시도 소진 등) 부분 색인으로 재지 않고 끝낸다(corpus_load_failure).
           성공한 묶음은 캐시에 남으므로 다시 돌리면 빠진 문서만 임베딩한다.
openai·upstage·local은 영속 캐시(store.embedding_cache, EMBEDDING_CACHE_PATH)를 거쳐 말뭉치를
임베딩하므로 다시 돌리면 돈·시간이 들지 않는다. 질의는 캐시를 거치지 않는 임베더(upstage는 질의
모델)로 임베딩해 실제 질의 임베딩 지연을 잰다(결과의 embed_ms).
embed_ms는 embed() 한 번의 벽시계 시간이라 429·5xx 재시도의 백오프 대기도 들어간다(upstage는
모델당 RPM 100인데 hybrid,vector 한 번 실행이 질의 모델을 약 151회 부른다). 그래서 질의 중
실패·재시도가 한 번이라도 있으면 경고를 찍고 config.embedding.query_latency에
embed_ms_contaminated=true와 재시도 횟수를 남긴다. 같은 자리의 ok_call_p50_ms/p95_ms는 성공한
API 호출만의 지연(대기·실패한 시도 제외)이므로, 표시가 붙은 실행의 질의 임베딩 지연은 이 값을
쓴다(.md에도 같은 줄이 붙는다).
--storage vector|halfvec는 chunks.embedding 열 형식이다.
결과 config.embedding에 캐시 적중, 말뭉치 적재·질의 임베딩의 실제 토큰·비용(UsageMeter),
config.corpus.storage_stats에 표·HNSW 인덱스 크기가 남는다. 말뭉치 임베딩 비용은 캐시 namespace별
누적 장부(<results-dir>/embedding-ledger.json, update_ledger)에 쌓고 그 값을
config.embedding.corpus_ledger로 남긴다(캐시 적중 재실행이 0원으로 보고되지 않게). 장부의
texts는 실제로 계산해 캐시에 쓴 벡터 수(CacheStats.writes)다. 실패한 묶음은 세지 않는다.
어떤 임베더든 적재된 문서가 하나도 없으면 결과 파일을 쓰지 않고 끝난다.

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
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from housing_rag.eval import corpus as corpus_mod
from housing_rag.eval.dataset import dataset_hash, load_dataset
from housing_rag.eval.metrics import percentile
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
EMBEDDERS = ("hashing", "openai", "local", "upstage")
DEFAULT_DIMS = {"hashing": 256, "openai": 1536, "local": 1024, "upstage": 1024}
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

    def query_latency_since(self, start: int) -> dict[str, Any] | None:
        """meter 기록 start번째 이후 질의 임베딩 호출의 지연 건전성. meter가 없으면 None.

        ItemOutcome.embed_ms(TimedEmbedder)는 재시도 사이의 백오프 대기까지 더한 값이다. 실패한
        시도가 하나라도 있으면 embed/latency 분위수가 그만큼 부풀었다는 뜻이므로 표시를 남긴다.
        ok_call_*는 성공한 API 호출 한 번의 지연만 모은 값이다(대기·실패한 시도 제외).
        """
        if self.meter is None:
            return None
        records = self.meter.records[start:]
        failed = [r for r in records if not r.ok]
        ok_ms = [r.latency_ms for r in records if r.ok]
        errors: dict[str, int] = {}
        for r in failed:
            key = r.error_type or "unknown"
            errors[key] = errors.get(key, 0) + 1
        p50, p95 = percentile(ok_ms, 50), percentile(ok_ms, 95)
        return {
            "embed_ms_contaminated": bool(failed),
            "failed_attempts": len(failed),
            "failed_error_types": dict(sorted(errors.items())),
            "ok_calls": len(ok_ms),
            "ok_call_p50_ms": None if p50 is None else round(p50, 1),
            "ok_call_p95_ms": None if p95 is None else round(p95, 1),
        }


def build_eval_embedders(
    kind: str,
    dim: int | None,
    model: str | None = None,
    *,
    env_file: str | Path | None = ".env",
    client: Any = None,
) -> EvalEmbedders:
    """평가용 임베더. openai·local·upstage는 llm.settings.build_embedder(캐시 포함)로 만든다.

    upstage는 말뭉치(문서 모델, 캐시)와 질의(질의 모델, 캐시 없음)를 따로 만든다.
    client는 테스트용 가짜 클라이언트(upstage만 쓴다).
    """
    from housing_rag.store.embedding import HashingEmbedder

    if kind == "upstage":
        return _upstage_eval_embedders(dim, model, env_file, client)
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
    settings = dataclasses.replace(LLMSettings.from_env(env_file=env_file), **changes)
    meter = build_usage_meter(settings)
    corpus = build_embedder(settings, meter=meter)
    query = getattr(corpus, "inner", corpus)  # CachedEmbedder.inner: 캐시 없이 실제 호출
    return EvalEmbedders(corpus, query, meter, repr(settings))


def _upstage_eval_embedders(
    dim: int | None, model: str | None, env_file: str | Path | None, client: Any
) -> EvalEmbedders:
    """말뭉치 = 문서 모델(캐시), 질의 = 질의 모델(캐시 없음). dim을 주지 않으면 설정
    (UPSTAGE_EMBEDDING_DIM, 기본 1024)을 따른다."""
    from housing_rag.llm.settings import LLMSettings, build_embedder, build_usage_meter, load_env

    if model:
        raise SystemExit(
            "--embedding-model: upstage는 문서·질의 모델이 따로다. "
            "UPSTAGE_EMBEDDING_PASSAGE_MODEL / UPSTAGE_EMBEDDING_QUERY_MODEL로 준다"
        )
    # .env의 EMBEDDING_PROVIDER(예: openai)와 무관하게 upstage 설정으로 읽는다.
    env = {**load_env(env_file), "EMBEDDING_PROVIDER": "upstage"}
    if dim:
        env["UPSTAGE_EMBEDDING_DIM"] = str(dim)
    try:
        settings = LLMSettings.from_env(env, env_file=None)
    except ValueError as exc:
        raise SystemExit(f"--embedder upstage: {exc}") from exc
    meter = build_usage_meter(settings)
    try:
        return EvalEmbedders(
            build_embedder(settings, client, meter=meter, role="passage"),
            build_embedder(settings, client, meter=meter, role="query"),
            meter,
            repr(settings),
        )
    except ValueError as exc:  # 예: UPSTAGE_API_KEY가 비어 있다
        raise SystemExit(f"--embedder upstage: {exc}") from exc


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
        # 문서·질의 모델이 다른 공급자(upstage)만 질의 모델을 따로 적는다.
        **(
            {"query_model": query.model}
            if getattr(query, "model", None) not in (None, getattr(corpus, "model", ""))
            else {}
        ),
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


def with_query_usage(
    embedding: dict[str, Any], embedders: EvalEmbedders, mark: int
) -> dict[str, Any]:
    """검색기 하나를 돌린 뒤 config.embedding에 질의 사용량과 지연 건전성을 붙인다."""
    out = {**embedding, "query_usage": embedders.usage_since(mark)}
    latency = embedders.query_latency_since(mark)
    if latency is not None:
        out["query_latency"] = latency
    return out


def embed_latency_warning(result_json: dict[str, Any]) -> str | None:
    """질의 임베딩 중 재시도가 있었던 실행의 경고 한 줄. 없으면 None."""
    embedding = (result_json.get("config") or {}).get("embedding") or {}
    info = embedding.get("query_latency") or {}
    if not info.get("embed_ms_contaminated"):
        return None
    kinds = ", ".join(f"{k} {v}" for k, v in info.get("failed_error_types", {}).items())
    return (
        f"경고: 질의 임베딩 중 실패한 시도 {info['failed_attempts']}회({kinds}). 재시도 전 백오프 "
        "대기가 embed/latency p50·p95에 섞였으므로 그 값을 질의 임베딩 지연으로 쓰지 않는다. "
        f"성공한 호출만의 지연: p50 {info['ok_call_p50_ms']} ms, p95 {info['ok_call_p95_ms']} ms "
        f"({info['ok_calls']}회, config.embedding.query_latency). MRR·R@k에는 영향이 없다."
    )


LEDGER_FILE = "embedding-ledger.json"


def update_ledger(
    path: Path, namespace: str, *, run: str, texts: int, usage: dict[str, Any], seconds: float
) -> dict[str, Any]:
    """임베딩 장부(캐시 namespace별 누적 실제 사용량)를 갱신하고 그 namespace 항목을 돌려준다.

    캐시가 있어 같은 텍스트는 한 번만 돈이 든다. 그래서 '이 말뭉치를 이 설정으로 임베딩하는
    비용'은 namespace별로 새로 계산한 텍스트 수(texts)·실제 토큰·비용을 실행마다 더한 값이다.
    캐시 적중 재실행(0원)이나 같은 벡터를 쓰는 다른 저장 형식(vector/halfvec)도 이 값을 본다.
    texts가 0이면 갱신하지 않는다(파일도 만들지 않는다).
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


def embedded_texts(cache_stats: dict[str, Any] | None) -> int:
    """장부에 올릴 텍스트 수 = 실제로 계산해 캐시에 쓴 벡터 수(CacheStats.writes).

    misses는 inner를 부르기 전에 올라가므로 실패한 묶음(403, 재시도 소진)까지 센다. 그 값을
    쓰면 임베딩하지 않은 텍스트가 장부에 남는다.
    """
    return int((cache_stats or {}).get("writes", 0))


def corpus_load_failure(
    kind: str, loaded: Sequence[str], skipped: dict[str, str]
) -> str | None:
    """이 적재 결과로 평가를 계속하면 안 되는 이유. 계속해도 되면 None.

    - 적재된 문서가 없으면 잴 것이 없다(모든 임베더).
    - upstage는 문서가 하나라도 빠지면 멈춘다. 속도 제한(RPM 100 / TPM 300,000)이나 크레딧
      소진으로 일부 문서만 실패하면 부분 색인의 MRR이 온전한 실행과 같은 이름으로 남기
      때문이다. 다른 임베더의 기존 동작(빠진 문서를 config.corpus.skipped에 남기고 계속)은
      그대로 둔다.
    """
    if not loaded:
        return f"적재된 문서가 없다(skipped {len(skipped)}). 결과 파일을 쓰지 않는다"
    if kind == "upstage" and skipped:
        return (
            f"upstage 적재에서 문서 {len(skipped)}건이 빠졌다(loaded {len(loaded)}). "
            "부분 색인으로는 재지 않는다. 성공한 묶음은 캐시에 있으니 원인을 없앤 뒤 같은 명령을 "
            "다시 돌린다"
        )
    return None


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


def _markdown(result_json: dict[str, Any]) -> str:
    warning = embed_latency_warning(result_json)
    return (
        "\n\n".join(
            [
                f"# {result_json['name']}",
                summary_table([result_json]),
                *([f"> {warning}"] if warning else []),
                "## By category",
                category_table(result_json),
                "## Blocked items",
                blocked_list(result_json),
            ]
        )
        + "\n"
    )


def _corpus_config(parsed: corpus_mod.ParsedCorpus) -> dict[str, Any]:
    return {
        "parser_fingerprint": corpus_mod.parser_fingerprint(),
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
        help="임베딩 차원 (기본: hashing 256, openai 1536, local 1024, upstage 1024)",
    )
    parser.add_argument(
        "--embedding-model", default=None, help="openai·local 모델 이름 (기본: 설정)"
    )
    parser.add_argument("--storage", choices=("vector", "halfvec"), default="vector")
    parser.add_argument(
        "--env-file", default=".env", help="키·모델 설정을 읽을 .env (환경 변수가 이긴다)"
    )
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
    documents = corpus_mod.read_manifest_documents(args.manifest)
    cache_dir = Path(args.cache_dir) if args.cache_dir else None
    parsed = corpus_mod.parse_documents(documents, cache_dir=cache_dir)
    print(
        f"parsed {len(parsed.blocks)}/{len(documents)} documents "
        f"({parsed.cache_hits} from cache, {parsed.parse_seconds:.1f}s)"
    )

    def finish(
        name: str, retriever: Any, extra: dict[str, Any], embedders: EvalEmbedders | None = None
    ) -> None:
        mark = embedders.mark() if embedders is not None else 0
        outcomes = run_items(items, retriever, run_config)
        describe = retriever.describe() if hasattr(retriever, "describe") else {}
        extra = dict(extra)
        if embedders is not None and "embedding" in extra:
            extra["embedding"] = with_query_usage(extra["embedding"], embedders, mark)
        result = build_result(
            name, outcomes, run_config, {**base_config, **extra, "retriever": describe}
        )
        path = write_result(result, args.results_dir)
        data = result.to_json()
        md = path.with_suffix(".md")
        md.write_text(_markdown(data), encoding="utf-8")
        print(f"\nwrote {path} and {md}")
        print(summary_table([data]))
        warning = embed_latency_warning(data)
        if warning:
            print(warning)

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

        embedders = build_eval_embedders(
            args.embedder, args.embed_dim, args.embedding_model, env_file=args.env_file
        )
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
                    texts=embedded_texts(cache_stats),
                    usage=load_usage,
                    seconds=float(local_stats.get("seconds") or 0.0)
                    or load_usage.get("latency_ms_total", 0.0) / 1000,
                )
            )
            failure = corpus_load_failure(args.embedder, report.loaded, report.skipped)
            if failure:
                raise SystemExit(f"--embedder {args.embedder}: {failure}")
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
