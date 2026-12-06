"""재실행 안전성: 배치 ID와 체크섬으로 멱등성을 보장한다 (계획서 3장).

- 배치 ID는 처리할 문서들의 (document_id, checksum) 집합에서 결정적으로 만든다.
  입력 순서가 달라도, 같은 문서를 다시 돌려도 같은 ID가 나온다.
  저장 계층은 chunks의 (chunk_key, valid_from_version) 고유 키로 upsert 하므로
  (store.repository.upsert_chunk_versions) 재실행해도 청크가 중복되지 않는다.
- 임베딩은 (content_hash, model_name)으로 캐시해 같은 청크 텍스트를 다시 임베딩하지 않는다.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from housing_rag.domain import ChangeKind, Chunk, Embedder, SourceDocument
from housing_rag.ingest.change_detection import classify_documents

BATCH_ID_PREFIX = "b_"


def compute_batch_id(pairs: Iterable[tuple[str, str]]) -> str:
    """(document_id, checksum) 집합 → 결정적 배치 ID.

    정렬한 집합을 해시하므로 순서·중복과 무관하다.
    """
    canonical = "\n".join(f"{doc_id}\t{checksum}" for doc_id, checksum in sorted(set(pairs)))
    return BATCH_ID_PREFIX + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class BatchPlan:
    """이번 배치에서 처리할 문서와 건너뛴 문서 수."""

    batch_id: str
    to_process: tuple[SourceDocument, ...]  # document_id 순으로 정렬
    changes: Mapping[str, ChangeKind]

    @property
    def new_count(self) -> int:
        return sum(1 for kind in self.changes.values() if kind is ChangeKind.NEW)

    @property
    def changed_count(self) -> int:
        return sum(1 for kind in self.changes.values() if kind is ChangeKind.CHANGED)

    @property
    def skipped_count(self) -> int:
        return sum(1 for kind in self.changes.values() if kind is ChangeKind.UNCHANGED)

    @property
    def is_empty(self) -> bool:
        return not self.to_process


def plan_batch(incoming: Sequence[SourceDocument], known: Mapping[str, str]) -> BatchPlan:
    """변경 감지 결과로 배치를 계획한다. UNCHANGED 문서는 이후 단계를 모두 건너뛴다."""
    changes = classify_documents(incoming, known)
    unique: dict[str, SourceDocument] = {}
    for doc in incoming:
        if changes[doc.document_id] is not ChangeKind.UNCHANGED:
            unique.setdefault(doc.document_id, doc)
    to_process = tuple(unique[doc_id] for doc_id in sorted(unique))
    batch_id = compute_batch_id((d.document_id, d.checksum) for d in to_process)
    return BatchPlan(batch_id=batch_id, to_process=to_process, changes=changes)


# ---------------------------------------------------------------------------
# 임베딩 캐시
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EmbeddingStats:
    """고유 content_hash 기준 통계. 처리량·비용 기록용."""

    unique_texts: int  # 이번 호출의 고유 청크 텍스트 수
    reused: int  # 캐시에서 가져온 수
    embedded: int  # 임베딩 API로 보낸 수
    requests: int  # API 호출 횟수 (batch_size 단위)
    chars_sent: int  # API로 보낸 글자 수 (비용 추정)


@dataclass(frozen=True)
class EmbeddingOutcome:
    vectors: dict[str, list[float]]  # content_hash -> vector
    stats: EmbeddingStats


@dataclass
class EmbeddingCache:
    """(content_hash, model_name) → 벡터 (프로세스 메모리).

    운영 적재의 영속 캐시는 이것이 아니라 store.embedding_cache(CachedEmbedder, 로컬 SQLite)다.
    """

    _store: dict[tuple[str, str], list[float]] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self._store)

    def get(self, content_hash: str, model_name: str) -> list[float] | None:
        return self._store.get((content_hash, model_name))

    def put(self, content_hash: str, model_name: str, vector: list[float]) -> None:
        self._store[(content_hash, model_name)] = vector

    def embed_chunks(
        self,
        chunks: Sequence[Chunk],
        embedder: Embedder,
        model_name: str,
        batch_size: int = 64,
    ) -> EmbeddingOutcome:
        """캐시에 없는 고유 텍스트만 batch_size 단위로 임베딩한다.

        batch_size는 임베딩 API의 요청당 입력 한도에 맞춘다.
        """
        if batch_size <= 0:
            raise ValueError("batch_size는 1 이상이어야 합니다")

        # 같은 내용 해시는 한 번만 본다 (첫 등장 순서 유지 → 결정적)
        texts_by_hash: dict[str, str] = {}
        for chunk in chunks:
            texts_by_hash.setdefault(chunk.content_hash, chunk.text)

        vectors: dict[str, list[float]] = {}
        missing: list[str] = []
        for content_hash in texts_by_hash:
            cached = self.get(content_hash, model_name)
            if cached is None:
                missing.append(content_hash)
            else:
                vectors[content_hash] = cached

        requests = 0
        chars_sent = 0
        for start in range(0, len(missing), batch_size):
            hashes = missing[start : start + batch_size]
            texts = [texts_by_hash[h] for h in hashes]
            result = embedder.embed(texts)
            requests += 1
            chars_sent += sum(len(t) for t in texts)
            if len(result) != len(texts):
                raise ValueError(
                    f"임베딩 결과 수가 입력과 다릅니다: 입력 {len(texts)}, 결과 {len(result)}"
                )
            for content_hash, vector in zip(hashes, result, strict=True):
                self.put(content_hash, model_name, vector)
                vectors[content_hash] = vector

        stats = EmbeddingStats(
            unique_texts=len(texts_by_hash),
            reused=len(texts_by_hash) - len(missing),
            embedded=len(missing),
            requests=requests,
            chars_sent=chars_sent,
        )
        return EmbeddingOutcome(vectors=vectors, stats=stats)
