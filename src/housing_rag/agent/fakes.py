"""메모리 기반 가짜 도구. 단위 테스트와 DB 없이 돌리는 로컬 데모에서 쓴다.

domain의 NoticeEvidenceTool / CompetitionTool / CommuteTool / DataVersionTool Protocol을
그대로 따른다. 가짜 경쟁률 결과도 실제 도구와 같은 계약(공고별 모집·접수 건수 per_notice_counts,
비교 기준일 as_of)을 채워야 검증 단계를 통과한다.
- error: 지정하면 호출 시 그 예외를 던진다.
- block: 지정하면 이벤트가 set될 때까지(최대 max_block_s) 멈춘다 → 타임아웃 재현용.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from datetime import date

from housing_rag.domain import Citation, CommuteResult, CompetitionResult, QueryConditions


class _Behavior:
    def __init__(
        self,
        error: Exception | None = None,
        block: threading.Event | None = None,
        max_block_s: float = 5.0,
    ) -> None:
        self.error = error
        self.block = block
        self.max_block_s = max_block_s
        self.calls = 0
        self._lock = threading.Lock()

    def before_call(self) -> None:
        with self._lock:
            self.calls += 1
        if self.block is not None:
            self.block.wait(self.max_block_s)
        if self.error is not None:
            raise self.error


class FakeEvidenceTool(_Behavior):
    """질의 문자열에 키워드가 있으면 해당 인용 목록을, 없으면 default를 돌려준다."""

    def __init__(
        self,
        by_keyword: dict[str, Sequence[Citation]] | None = None,
        default: Sequence[Citation] = (),
        **behavior: object,
    ) -> None:
        super().__init__(**behavior)  # type: ignore[arg-type]
        self.by_keyword = dict(by_keyword or {})
        self.default = list(default)
        self.queries: list[str] = []

    def search(self, query: str, conditions: QueryConditions, k: int = 5) -> list[Citation]:
        self.queries.append(query)
        self.before_call()
        for keyword, citations in self.by_keyword.items():
            if keyword in query:
                return list(citations)[:k]
        return self.default[:k]


class FakeCompetitionTool(_Behavior):
    def __init__(self, result: CompetitionResult, **behavior: object) -> None:
        super().__init__(**behavior)  # type: ignore[arg-type]
        self.result = result

    def compare(self, conditions: QueryConditions) -> CompetitionResult:
        self.before_call()
        return self.result


class FakeCommuteTool(_Behavior):
    def __init__(self, result: CommuteResult, **behavior: object) -> None:
        super().__init__(**behavior)  # type: ignore[arg-type]
        self.result = result

    def recommend(self, conditions: QueryConditions) -> CommuteResult:
        self.before_call()
        return self.result


class FakeDataVersionTool(_Behavior):
    """마지막 게시 배치의 데이터 기준일을 돌려준다. 게시본이 없으면 None."""

    def __init__(self, as_of: date | None, **behavior: object) -> None:
        super().__init__(**behavior)  # type: ignore[arg-type]
        self.as_of = as_of

    def data_as_of(self) -> date | None:
        self.before_call()
        return self.as_of
