"""영속 임베딩 캐시: 유료·느린 임베딩을 한 번만 계산한다.

- CachedEmbedder(inner, cache)는 어떤 domain.Embedder든 감싼다. 캐시에 없는 텍스트만 inner로
  보내고, inner 요청 단위(배치)가 성공할 때마다 곧바로 디스크에 쓴다. 그래서 1년·5년치 적재
  중 뒤 배치가 실패해도 앞에서 이미 돈을 낸 배치는 남는다. 다시 돌리면 실패한 곳부터 이어진다.
- 키 = sha256(namespace | 정규화한 텍스트). namespace는 "공급자|모델|차원"(로컬 모델은 잘림
  길이까지)이다. inner.cache_namespace가 있으면 그것을, 없으면 provider|model|dimension을 쓴다.
- 저장소 = 로컬 SQLite 파일(기본 data/cache/embeddings.sqlite, git에 넣지 않음). 텍스트 원문은
  저장하지 않는다: 키(해시 32바이트)·차원·float32 벡터(리틀 엔디언 바이트)만 있다.
- WAL 모드라 다른 프로세스의 동시 읽기가 쓰기와 막히지 않는다. 한 프로세스 안에서는 연결
  하나를 잠금으로 보호한다.
- 벡터는 float32로 저장하므로, 캐시 적중과 미적중이 같은 값을 돌려주도록 미적중 결과도
  float32로 반올림해서 돌려준다(평가 재현성).
"""

from __future__ import annotations

import hashlib
import sqlite3
import sys
import threading
import unicodedata
from array import array
from collections.abc import Iterable, Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from housing_rag.domain import Embedder
from housing_rag.store.embedding import EmbeddingRequestError

DEFAULT_CACHE_PATH = Path("data/cache/embeddings.sqlite")
_SQLITE_MAX_VARS = 900  # 오래된 SQLite의 변수 한도(999) 아래로 IN 목록을 나눈다
_SCHEMA_VERSION = 1


def normalise_text(text: str) -> str:
    """캐시 키용 정규화: 유니코드 NFC, 공백 연속은 한 칸, 앞뒤 공백 제거.

    공백만 다른 청크(PDF 줄바꿈 차이)는 같은 벡터를 쓴다. inner에는 원래 텍스트를 보낸다.
    """
    return " ".join(unicodedata.normalize("NFC", text).split())


def cache_key(namespace: str, text: str) -> bytes:
    return hashlib.sha256(f"{namespace}|{normalise_text(text)}".encode()).digest()


def namespace_of(embedder: Any) -> str:
    explicit = getattr(embedder, "cache_namespace", None)
    if explicit:
        return str(explicit)
    provider = getattr(embedder, "provider", type(embedder).__name__)
    return f"{provider}|{getattr(embedder, 'model', '')}|{embedder.dimension}"


def _to_bytes(vector: Sequence[float]) -> bytes:
    packed = array("f", vector)
    if sys.byteorder == "big":
        packed.byteswap()
    return packed.tobytes()


def _from_bytes(blob: bytes) -> list[float]:
    packed = array("f")
    packed.frombytes(blob)
    if sys.byteorder == "big":
        packed.byteswap()
    return packed.tolist()


def as_float32(vector: Sequence[float]) -> list[float]:
    return _from_bytes(_to_bytes(vector))


class SqliteEmbeddingCache:
    """키(sha256) → float32 벡터. 텍스트는 저장하지 않는다."""

    def __init__(self, path: str | Path = DEFAULT_CACHE_PATH, *, timeout_s: float = 30.0) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(
            self.path, timeout=timeout_s, check_same_thread=False, isolation_level=None
        )
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS embeddings ("
                " key BLOB PRIMARY KEY, dim INTEGER NOT NULL, vec BLOB NOT NULL"
                ") WITHOUT ROWID"
            )
            version = self._conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self._conn.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            elif version != _SCHEMA_VERSION:
                raise ValueError(f"임베딩 캐시 스키마 {version} != {_SCHEMA_VERSION}: {self.path}")

    def get_many(self, keys: Iterable[bytes]) -> dict[bytes, list[float]]:
        keys = list(dict.fromkeys(keys))
        found: dict[bytes, list[float]] = {}
        with self._lock:
            for i in range(0, len(keys), _SQLITE_MAX_VARS):
                part = keys[i : i + _SQLITE_MAX_VARS]
                marks = ",".join("?" * len(part))
                rows = self._conn.execute(
                    f"SELECT key, dim, vec FROM embeddings WHERE key IN ({marks})", part
                ).fetchall()
                for key, dim, blob in rows:
                    vector = _from_bytes(blob)
                    if len(vector) == dim:  # 깨진 행은 없는 것으로 본다(다시 계산해 덮어쓴다)
                        found[bytes(key)] = vector
        return found

    def put_many(self, items: Iterable[tuple[bytes, Sequence[float]]]) -> int:
        rows = [(key, len(vec), _to_bytes(vec)) for key, vec in items]
        if not rows:
            return 0
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO embeddings (key, dim, vec) VALUES (?, ?, ?)", rows
                )
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")
        return len(rows)

    def __len__(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> SqliteEmbeddingCache:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


@dataclass
class CacheStats:
    hits: int = 0  # 캐시에서 돌려준 텍스트 수(한 호출 안 중복 포함)
    misses: int = 0  # inner로 계산한 고유 텍스트 수
    writes: int = 0  # 캐시에 쓴 벡터 수
    batches: int = 0  # inner.embed 호출 수(성공)
    failed_batches: int = 0

    def as_dict(self) -> dict[str, int]:
        return asdict(self)


class CachedEmbedder:
    """inner Embedder 앞에 영속 캐시를 둔다. 결과 순서는 입력 순서와 같다.

    미적중 텍스트는 inner의 요청 단위로 나눠 보낸다: inner에 plan_batches가 있으면
    (OpenAIEmbedder) 그 계획 그대로 한 묶음 = API 요청 한 번, 없으면 batch_size개씩.
    묶음이 성공하는 즉시 캐시에 쓰므로, 뒤 묶음이 실패해도 앞 묶음은 남는다.
    max_concurrency>1이면 묶음을 동시에 보낸다. 한 묶음이 실패하면 아직 시작하지 않은 묶음은
    취소하고, 이미 도는 묶음은 끝까지 기다려 캐시에 쓴 뒤 첫 예외를 던진다.
    inner가 input_index가 있는 EmbeddingRequestError를 던지면 이 embed() 입력 기준 위치로
    바꿔 다시 던진다(원문은 넣지 않는다).
    """

    def __init__(
        self,
        inner: Embedder,
        cache: SqliteEmbeddingCache,
        *,
        batch_size: int = 256,
        max_concurrency: int = 1,
        namespace: str | None = None,
    ) -> None:
        if batch_size <= 0 or max_concurrency <= 0:
            raise ValueError("batch_size·max_concurrency는 양수")
        self._inner = inner
        self.cache = cache
        self.batch_size = batch_size
        self.max_concurrency = max_concurrency
        self.namespace = namespace or namespace_of(inner)
        self._lock = threading.Lock()
        self.stats = CacheStats()

    @property
    def dimension(self) -> int:
        return self._inner.dimension

    @property
    def provider(self) -> str:
        return getattr(self._inner, "provider", type(self._inner).__name__)

    @property
    def model(self) -> str:
        return getattr(self._inner, "model", "")

    @property
    def inner(self) -> Embedder:
        return self._inner

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        keys = [cache_key(self.namespace, t) for t in texts]
        found = self.cache.get_many(keys)

        # 미적중 고유 키 → 처음 나온 입력 위치 (같은 텍스트는 한 번만 계산)
        first_pos: dict[bytes, int] = {}
        for pos, key in enumerate(keys):
            if key not in found and key not in first_pos:
                first_pos[key] = pos
        hits = sum(1 for k in keys if k in found)
        with self._lock:
            self.stats.hits += hits
            self.stats.misses += len(first_pos)

        if first_pos:
            missing = [(pos, texts[pos]) for pos in first_pos.values()]
            for pos, vector in self._compute(missing).items():
                found[keys[pos]] = vector
        return [found[k] for k in keys]

    # --- 내부 ----------------------------------------------------------------

    def _plan(self, missing: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
        plan = getattr(self._inner, "plan_batches", None)
        if callable(plan):
            return plan(missing)
        return [missing[i : i + self.batch_size] for i in range(0, len(missing), self.batch_size)]

    def _compute(self, missing: list[tuple[int, str]]) -> dict[int, list[float]]:
        """입력 위치 → float32 벡터. 묶음마다 성공 즉시 캐시에 쓴다."""
        batches = self._plan(missing)
        results: dict[int, list[float]] = {}
        if self.max_concurrency == 1 or len(batches) <= 1:
            for batch in batches:
                results.update(self._run_batch(batch))
            return results

        with ThreadPoolExecutor(max_workers=min(self.max_concurrency, len(batches))) as pool:
            futures = [pool.submit(self._run_batch, b) for b in batches]
            done, pending = wait(futures, return_when=FIRST_EXCEPTION)
            for f in pending:
                f.cancel()
            wait(futures)  # 이미 도는 묶음은 끝까지(캐시에 쓰도록)
        errors = [f.exception() for f in futures if not f.cancelled() and f.exception()]
        if errors:
            raise errors[0]
        for f in futures:
            results.update(f.result())
        return results

    def _run_batch(self, batch: list[tuple[int, str]]) -> dict[int, list[float]]:
        try:
            vectors = self._inner.embed([t for _, t in batch])
        except EmbeddingRequestError as exc:
            with self._lock:
                self.stats.failed_batches += 1
            if exc.input_index is not None and 0 <= exc.input_index < len(batch):
                position = batch[exc.input_index][0]
                raise EmbeddingRequestError(
                    str(exc).replace(f"#{exc.input_index}", f"#{position}", 1),
                    input_index=position,
                ) from exc
            raise
        except Exception:
            with self._lock:
                self.stats.failed_batches += 1
            raise
        if len(vectors) != len(batch):
            raise ValueError(f"임베딩 {len(vectors)}건 != 입력 {len(batch)}건")
        rounded = [as_float32(v) for v in vectors]
        written = self.cache.put_many(
            (cache_key(self.namespace, text), vec)
            for (_, text), vec in zip(batch, rounded, strict=True)
        )
        with self._lock:
            self.stats.batches += 1
            self.stats.writes += written
        return {pos: vec for (pos, _), vec in zip(batch, rounded, strict=True)}
