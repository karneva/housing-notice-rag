"""확장 없이 쓰는 한국어 키워드 토큰화 (BM25 스타일 검색용).

PostgreSQL 기본 텍스트 검색은 한국어 형태소를 모른다. 그래서 "신혼부부특별공급은"처럼
붙여 쓴 말이나 조사가 붙은 말이 질의 "특별공급"과 맞지 않는다. 형태소 분석기 확장
(예: pg_bigm, mecab) 없이 이를 보완하려고 다음 두 가지 토큰을 함께 쓴다.

1. 단어 토큰: 한글·영문·숫자 연속 구간 (정규화 후)
2. 한글 문자 bigram: 3글자 이상 한글 단어를 두 글자씩 겹쳐 자른 조각

같은 함수를 적재(search_tokens = to_tsvector('simple', ...))와 질의(to_tsquery) 양쪽에서
써야 토큰이 일치한다.
"""

from __future__ import annotations

import re
import unicodedata

# 한글 음절, 영문 소문자, 숫자 연속 구간. 서로 다른 문자 종류는 다른 토큰으로 나눈다.
_TOKEN_RE = re.compile(r"[가-힣]+|[a-z]+|[0-9]+")
_HANGUL_RE = re.compile(r"[가-힣]+")

# 공백 없이 매우 길게 이어진 한글 구간은 단어 토큰으로는 쓸모가 없고
# tsvector 단어 길이 한도에도 걸릴 수 있어 bigram만 남긴다.
MAX_WORD_LEN = 30


def normalize(text: str) -> str:
    """NFKC 정규화(전각·호환 문자 통일, ㎡ -> m2 등) 후 소문자화."""
    return unicodedata.normalize("NFKC", text).lower()


def tokenize(text: str) -> list[str]:
    """문서·질의 공통 토큰 목록. 순서를 유지하고 중복도 남긴다 (문서 쪽 빈도 반영)."""
    tokens: list[str] = []
    for match in _TOKEN_RE.finditer(normalize(text)):
        word = match.group()
        if len(word) <= MAX_WORD_LEN:
            tokens.append(word)
        if len(word) >= 3 and _HANGUL_RE.fullmatch(word):
            tokens.extend(word[i : i + 2] for i in range(len(word) - 1))
    return tokens


def to_document_text(text: str) -> str:
    """to_tsvector('simple', ...)에 넣을 공백 구분 토큰 문자열."""
    return " ".join(tokenize(text))


def to_tsquery_text(text: str) -> str:
    """to_tsquery('simple', ...)에 넣을 OR 질의. 토큰이 없으면 빈 문자열.

    토큰은 [가-힣a-z0-9]만 담으므로 tsquery 연산자 문자가 섞일 수 없다.
    """
    unique = dict.fromkeys(tokenize(text))
    return " | ".join(unique)
