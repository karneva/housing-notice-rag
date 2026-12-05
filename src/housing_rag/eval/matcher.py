"""검색 결과 청크가 금본/금지 근거와 맞는지 판정한다.

판정 규칙 (span = 금본 또는 금지 근거 한 곳)
1. 같은 문서: chunk.document_id == span.document_id
2. 쪽 범위: chunk.page <= span.page <= (chunk.end_page or chunk.page)
3. 문구 겹침: text.coverage(span.quote, chunk.text) >= 임계값
   - 금본  GOLD_THRESHOLD      = 0.7 : 표 직렬화('열: 값 | ...')나 줄바꿈 차이로 글자가 일부
     어긋나도 같은 내용이면 맞는 것으로 본다. 실제 청크로 점검한 결과(eval/README.md) 정답 청크의
     최저 겹침은 0.73이었고, 0.6~0.7에는 짧은 금본 문구와 일부 낱말만 같은 다른 조항(0.69)이나
     정정 박스 변경전 행(0.65)이 걸렸다. 그래서 처음 계획한 0.6 대신 0.7을 쓴다.
   - 금지  FORBIDDEN_THRESHOLD = 0.9 : 정정 박스의 변경전/변경후 머리 줄처럼 한두 글자만
     다른 문구('(변경전)' vs '(변경후)')를 구분해야 하므로 거의 그대로 들어 있어야 한다.
   비교 대상은 청크 본문(chunk.text)뿐이다. 화면 인용(Citation.quote)이 본문이기 때문이다.
4. 금지 근거와 맞는 청크는 금본과도 맞더라도 정답으로 세지 않는다 (정정 박스의 변경전·후가
   한 청크에 섞여 있으면 그 청크를 인용하는 것 자체가 틀린 인용이다).

item_no는 쓰지 않는다. 파서를 바꾸면 항목 번호가 바뀌지만 원문 쪽 번호와 문구는 그대로다.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from housing_rag.eval.dataset import EvalItem, Span
from housing_rag.eval.text import coverage

GOLD_THRESHOLD = 0.7
FORBIDDEN_THRESHOLD = 0.9


@dataclass(frozen=True)
class RetrievedChunk:
    """검색기가 돌려준 결과 한 건 (순위 순서대로)."""

    document_id: str
    page: int
    text: str
    score: float = 0.0
    end_page: int | None = None
    notice_id: str = ""
    chunk_id: str = ""
    heading: str = ""

    @property
    def last_page(self) -> int:
        return self.end_page if self.end_page is not None else self.page


def covers_page(chunk: RetrievedChunk, page: int) -> bool:
    return chunk.page <= page <= max(chunk.page, chunk.last_page)


def span_matches(span: Span, chunk: RetrievedChunk, threshold: float = GOLD_THRESHOLD) -> bool:
    if chunk.document_id != span.document_id or not covers_page(chunk, span.page):
        return False
    return coverage(span.quote, chunk.text) >= threshold


def matched_groups(item: EvalItem, chunk: RetrievedChunk) -> set[str]:
    """이 청크가 맞힌 금본 group들. 금지 근거와 맞는 청크는 아무 group도 맞히지 않는다."""
    if is_forbidden(item, chunk):
        return set()
    return {s.group_key for s in item.gold if span_matches(s, chunk, GOLD_THRESHOLD)}


def is_forbidden(item: EvalItem, chunk: RetrievedChunk) -> bool:
    return any(span_matches(s, chunk, FORBIDDEN_THRESHOLD) for s in item.forbidden)


def reachable_groups(item: EvalItem, corpus: Iterable[RetrievedChunk]) -> set[str]:
    """색인 전체에서 금본 group을 맞히는 청크가 하나라도 있는 group들 (검색 상한 진단).

    여기서 빠진 group은 검색 순위와 무관하게 찾을 수 없다: 파서·청킹이 문구를 잃었거나
    쪽 번호가 어긋났다는 뜻이다.
    """
    found: set[str] = set()
    pending = list(item.gold)
    for chunk in corpus:
        if item.forbidden and is_forbidden(item, chunk):
            continue
        for span in pending:
            if span.group_key not in found and span_matches(span, chunk, GOLD_THRESHOLD):
                found.add(span.group_key)
        if len(found) == len(item.groups):
            break
    return found
