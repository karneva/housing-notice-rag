"""변경 감지: 체크섬과 문서 ID로 신규·변경·동일 문서를 나눈다 (계획서 3장 2단계).

동일(UNCHANGED) 문서는 파싱·청킹·임베딩을 모두 건너뛴다.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from os import PathLike

from housing_rag.domain import ChangeKind, SourceDocument

_READ_BLOCK = 1 << 20  # 1 MiB씩 읽어 큰 PDF도 메모리에 다 올리지 않는다


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str | PathLike[str], block_size: int = _READ_BLOCK) -> str:
    """파일을 스트리밍으로 읽어 sha256 hex를 만든다."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while block := f.read(block_size):
            digest.update(block)
    return digest.hexdigest()


def classify_documents(
    incoming: Sequence[SourceDocument], known: Mapping[str, str]
) -> dict[str, ChangeKind]:
    """수집된 문서를 이미 적재된 체크섬(document_id -> checksum)과 비교한다.

    같은 document_id가 한 번 더 들어오면 체크섬이 같을 때만 허용한다.
    체크섬이 다르면 어느 쪽이 맞는지 알 수 없으므로 ValueError.
    """
    seen: dict[str, str] = {}
    result: dict[str, ChangeKind] = {}
    for doc in incoming:
        previous = seen.get(doc.document_id)
        if previous is not None:
            if previous != doc.checksum:
                raise ValueError(
                    f"같은 문서 ID에 서로 다른 체크섬이 들어왔습니다: {doc.document_id}"
                )
            continue
        seen[doc.document_id] = doc.checksum

        known_checksum = known.get(doc.document_id)
        if known_checksum is None:
            result[doc.document_id] = ChangeKind.NEW
        elif known_checksum != doc.checksum:
            result[doc.document_id] = ChangeKind.CHANGED
        else:
            result[doc.document_id] = ChangeKind.UNCHANGED
    return result
