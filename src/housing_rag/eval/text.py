"""평가용 문자열 정규화와 인용 문구 겹침(coverage) 계산.

두 가지 비교를 쓴다.

- compact(text): NFKC → 소문자 → 공백 문자를 모두 지운다. 금본(gold) 문구가 PDF 쪽 텍스트에
  그대로 있는지 확인할 때 쓴다(데이터셋 검증). pdfplumber는 줄바꿈 위치에 따라 단어 사이
  공백을 넣거나 빼므로 공백만 무시하고 나머지 글자는 정확히 같아야 한다.
- coverage(quote, text): 검색 결과 청크와 금본 문구를 맞출 때 쓴다.
  1. normalize: NFKC → 소문자 → 표 직렬화 구분자 '|'를 공백으로 → 공백 묶음을 한 칸으로.
  2. 숫자 묶음(숫자로 시작·끝나고 사이에 ',' '.'이 낄 수 있는 구간, 예 '674,800,000',
     '2026.12.15')을 각각 기호 하나로 바꾼다. 같은 숫자 문자열은 같은 기호다.
  3. 두 기호열을 순서를 지켜 정렬하고(difflib, autojunk 끔) 일치 블록이 덮는 quote 글자
     비율을 낸다. 숫자 기호는 원래 글자 수만큼 센다. 원래 글자 수로 MIN_BLOCK(3) 미만인
     블록(한두 글자 우연 일치)은 세지 않는다. 블록 길이를 기호 수로 세면 경계의 공백이
     옆 블록에 붙어 '⟨숫자⟩ '처럼 기호 2개짜리 블록이 버려지므로 글자 수로 센다.

  왜 이렇게 하나
  - 글자 단위라서 한국어 조사가 붙거나('발표일(…)로부터') 쉼표가 붙어도('123세대,') 덮인다.
  - 표 청크는 '행제목 | 열: 값 | 열: 값'으로 직렬화되어 PDF 쪽 텍스트의 '값 값 값' 사이에 열
    이름이 끼지만 값의 순서는 같으므로 덮인다(' 59 '처럼 짧은 칸도 앞뒤 공백과 함께 3칸).
  - 숫자는 통째로만 맞는다. 글자 단위로만 정렬하면 '674,800,000'과 '668,100,000'이
    ',000' 같은 조각으로 맞아, 같은 쪽의 다른 행이 0.8 넘게 덮였다.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher

MIN_BLOCK = 3
_WS_RE = re.compile(r"\s+")
_NUMBER_RE = re.compile(r"\d[\d,.]*\d|\d")
_SYMBOL_BASE = 0xF0000  # 보충 사설 영역: 원문에 나오지 않는 기호


def compact(text: str) -> str:
    """NFKC·소문자·공백 제거. 금본 문구 존재 확인용."""
    return _WS_RE.sub("", unicodedata.normalize("NFKC", text).lower())


def normalize(text: str) -> str:
    """NFKC·소문자·'|'→공백·공백 묶음 한 칸."""
    text = unicodedata.normalize("NFKC", text).lower().replace("|", " ")
    return _WS_RE.sub(" ", text).strip()


def _encode(text: str, numbers: dict[str, str]) -> tuple[str, list[int]]:
    """숫자 묶음을 기호 하나로 바꾼 문자열과 위치별 가중치(원래 글자 수)."""
    out: list[str] = []
    weights: list[int] = []
    pos = 0
    for match in _NUMBER_RE.finditer(text):
        for ch in text[pos : match.start()]:
            out.append(ch)
            weights.append(1)
        number = match.group()
        symbol = numbers.setdefault(number, chr(_SYMBOL_BASE + len(numbers)))
        out.append(symbol)
        weights.append(len(number))
        pos = match.end()
    for ch in text[pos:]:
        out.append(ch)
        weights.append(1)
    return "".join(out), weights


def coverage(quote: str, text: str, *, min_block: int = MIN_BLOCK) -> float:
    """정규화한 quote 글자 중 text와 순서대로 맞는(블록 글자 수 >= min_block) 글자 비율."""
    q_norm = normalize(quote)
    if not q_norm:
        return 0.0
    numbers: dict[str, str] = {}
    q, q_weights = _encode(q_norm, numbers)
    t, _ = _encode(normalize(text), numbers)
    total = sum(q_weights)
    if q in t:
        return 1.0
    matcher = SequenceMatcher(None, q, t, autojunk=False)
    covered = 0
    for block in matcher.get_matching_blocks():
        weight = sum(q_weights[block.a : block.a + block.size])
        if weight >= min_block:
            covered += weight
    return covered / total
