"""Vercel Python 함수 진입점: 최상위 `app`(ASGI)을 내보낸다.

pyproject.toml의 [tool.vercel] entrypoint = "api.index:app"이 이 파일을 가리킨다.
조립은 housing_rag.composition.create_serving_app이 한다. import 때 네트워크에 접속하지 않고,
그래프·DB 풀은 첫 요청 때 만든다.

src 레이아웃이라 패키지가 설치되지 않은 번들에서도 import 되도록 src를 경로에 넣는다
(Vercel이 프로젝트를 설치했다면 그 설치본을 그대로 쓴다).
"""

from __future__ import annotations

import sys
from pathlib import Path

try:
    import housing_rag  # noqa: F401
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from housing_rag.composition import configure_logging, create_serving_app  # noqa: E402

configure_logging()
app = create_serving_app()
