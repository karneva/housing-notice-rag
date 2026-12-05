# syntax=docker/dockerfile:1.7
# 청약 공고 RAG API 이미지 (FastAPI + uvicorn).
#
# - 기본 의존성만 설치한다. 적재 전용(.[ingest]: pdfplumber·pyarrow), Spark, 로컬 임베딩
#   (sentence-transformers/torch)은 넣지 않는다. 코드가 그 모듈을 함수 안에서만 import한다.
# - 인증키는 이미지에 넣지 않는다(.dockerignore가 .env를 뺀다). 실행할 때 --env-file .env나
#   compose env_file로 넘긴다.
# - APP_MODULE: uvicorn이 띄울 "모듈:속성". 기본은 조립 루트의 팩토리
#   housing_rag.composition:local_app (로그 비밀값 필터를 단 뒤 create_serving_app을 부른다).
#   팩토리라서 UVICORN_FACTORY=true를 함께 준다 (uvicorn CLI는 UVICORN_* 환경 변수를 옵션으로
#   읽는다). 일반 ASGI 객체로 바꾸면 UVICORN_FACTORY=false로 덮는다.
#   tests/test_container_config.py가 이 설정이 실제로 import되는지 확인한다.
# - DB: NEON_DATABASE_URL → DATABASE_URL 순서(composition.select_database). 둘 다 없으면 demo.
#
# 빌드: docker build -t housing-rag-api:local .
# 실행: docker run --rm -p 8000:8000 --env-file .env housing-rag-api:local

ARG PYTHON_VERSION=3.13

# ---------------------------------------------------------------------------
# builder: 가상환경에 의존성과 패키지를 설치한다
# ---------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

RUN python -m venv /opt/venv

WORKDIR /build

# 의존성 층: pyproject.toml의 [project].dependencies만 먼저 설치한다 → 소스만 바뀌면 이 층을 재사용.
COPY pyproject.toml ./
RUN --mount=type=cache,target=/root/.cache/pip \
    python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']))" \
        > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt

# 패키지 층: 의존성은 위에서 끝났으므로 --no-deps
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-deps . \
    && python -c "import housing_rag.api.app, housing_rag.composition" \
    && find /opt/venv -name '__pycache__' -prune -exec rm -rf {} + \
    && rm -rf /opt/venv/lib/python*/site-packages/pip \
              /opt/venv/lib/python*/site-packages/pip-*.dist-info \
              /opt/venv/bin/pip*

# ---------------------------------------------------------------------------
# runtime: 가상환경만 복사하고 비root 사용자로 실행한다
# ---------------------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim AS runtime

LABEL org.opencontainers.image.title="housing-rag-api" \
      org.opencontainers.image.description="청약 모집·정정공고 RAG 에이전트 API (POST /api/ask)"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PORT=8000 \
    APP_MODULE=housing_rag.composition:local_app \
    UVICORN_FACTORY=true \
    HEALTHCHECK_PATH=/api/health

RUN groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app

COPY --from=builder /opt/venv /opt/venv

# 작업 디렉터리에 .env가 없으므로 설정은 환경 변수로만 들어온다.
WORKDIR /app
USER app

EXPOSE 8000

# curl 없이 표준 라이브러리로 확인한다. /api/health는 DB에 접속하지 않고 설정 요약만 돌려준다.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, sys, urllib.request; url = 'http://127.0.0.1:%s%s' % (os.environ.get('PORT', '8000'), os.environ.get('HEALTHCHECK_PATH', '/api/health')); sys.exit(0 if urllib.request.urlopen(url, timeout=4).status == 200 else 1)"]

# exec → uvicorn이 PID 1이 되어 SIGTERM을 받고 정상 종료한다.
CMD ["sh", "-c", "exec uvicorn \"$APP_MODULE\" --host 0.0.0.0 --port \"$PORT\" --no-server-header"]
