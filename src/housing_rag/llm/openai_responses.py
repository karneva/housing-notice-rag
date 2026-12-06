"""OpenAI Responses API 응답 읽기 공용 함수 (답변·판정 검사·조건 추출·평가 채점이 함께 쓴다).

- final_text: 최종 답변 메시지의 글과 거절 여부. 단계(phase)가 명시됐는데 final_answer가 아닌
  메시지는 뺀다(SDK parse_text와 같은 규칙).
- supports_explicit_cache: prompt_cache_options·명시적 캐시 지점을 받는 모델인가(gpt-5.6 이후).

SDK를 import하지 않는다(응답 객체는 속성만 읽는다). 그래서 가볍고 순환 import가 없다.
"""

from __future__ import annotations

import re
from typing import Any

_MODEL_VERSION = re.compile(r"^gpt-(\d+)(?:\.(\d+))?")


def supports_explicit_cache(model: str) -> bool:
    """prompt_cache_options·명시적 캐시 지점은 gpt-5.6 이후 모델만 받는다(SDK 타입 설명)."""
    m = _MODEL_VERSION.match(model)
    if not m:
        return False
    return (int(m.group(1)), int(m.group(2) or 0)) >= (5, 6)


def final_text(response: Any) -> tuple[str | None, bool]:
    """(최종 답변 메시지의 글, 거절 여부). 단계가 final_answer가 아닌 메시지는 뺀다."""
    texts: list[str] = []
    refused = False
    for item in getattr(response, "output", None) or []:
        if getattr(item, "type", None) != "message":
            continue
        if getattr(item, "phase", None) not in (None, "final_answer"):
            continue
        for content in getattr(item, "content", None) or []:
            ctype = getattr(content, "type", None)
            if ctype == "refusal":
                refused = True
            elif ctype == "output_text" and getattr(content, "text", None):
                texts.append(content.text)
    return ("".join(texts) if texts else None), refused
