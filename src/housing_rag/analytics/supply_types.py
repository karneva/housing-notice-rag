"""예전 import 경로용 재노출. 공급 유형 별칭표와 정규화는 ``housing_rag.supply_types``에 있다.

경쟁률 집계(analytics)와 공고 근거 검색(store.retrieval)이 같은 표를 쓰도록 공용 모듈로 옮겼다.
"""

from housing_rag.supply_types import (
    DEFAULT_ALIASES,
    DEFAULT_NON_TARGET_LABELS,
    DEFAULT_RESIDUAL_TYPES,
    WHITESPACE_CHARS,
    WHITESPACE_RUN_PATTERN,
    SupplyTypeMapper,
    UnknownSupplyTypeError,
    match_aliases,
    normalize_name,
    resolve_canonical_names,
)

__all__ = [
    "DEFAULT_ALIASES",
    "DEFAULT_NON_TARGET_LABELS",
    "DEFAULT_RESIDUAL_TYPES",
    "WHITESPACE_CHARS",
    "WHITESPACE_RUN_PATTERN",
    "SupplyTypeMapper",
    "UnknownSupplyTypeError",
    "match_aliases",
    "normalize_name",
    "resolve_canonical_names",
]
