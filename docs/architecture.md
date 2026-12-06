# 아키텍처 상세

[기술 문서](../src/housing_rag/README.md) 2장의 그림을 모듈 단위로 풀어 쓴 문서다. 모듈 경로는 `src/housing_rag/` 기준이다. 저장소 루트에 있는 `api/index.py`, `vercel.json`, `Dockerfile`, `.github/workflows/ci.yml`은 예외다. 설명은 각 모듈의 머리말(docstring)을 요약한 것이므로, 자세한 규칙은 해당 파일을 보면 된다.

## 1. 트랙과 계약

| 트랙 | 패키지 | 하는 일 |
|---|---|---|
| 계약 | `domain.py` | 트랙 사이의 공용 타입(Chunk, Citation, QueryConditions, CompetitionResult …)과 도구 Protocol(NoticeEvidenceTool, CompetitionTool, CommuteTool, DataVersionTool) |
| 적재 | `ingest/` | 수집, PDF 파싱, 정정 박스 분석, 청킹, 게시 전 검증, 정정공고 버전 관리. 모두 순수 함수이고 Spark 드라이버(`spark_job.py`)가 감싼다 |
| 저장 | `store/` | PostgreSQL+pgvector 스키마, 배치 게시, 하이브리드 검색, 임베딩·캐시 |
| 분석 | `analytics/`, `sources/` | 경쟁률 수집·적재·집계·교차 검증, TAGO 버스 노선 → Neo4j 통근 그래프 |
| 에이전트 | `agent/` | LangGraph 흐름, 카드, 답변 생성, 판정 가드 |
| 서빙 | `api/`, `composition.py`, `mcp/` | FastAPI(JSON·SSE), 조립 루트, MCP 서버 |
| 운영 | `llm/`, `deploy/`, `eval/` | 공급자 설정·단가·사용량, Neon 게시·용량 예측, 검색 평가 하네스 |

외부 서비스(DB, LLM, 임베딩, Neo4j)는 모두 Protocol 뒤에 있다. 단위 테스트는 가짜 구현(`agent/fakes.py`, `mcp/toolset.py`의 demo 도구)으로 돌고, 실제 DB가 필요한 테스트는 `-m integration`으로 분리했다.

## 2. 적재 파이프라인

```
collect_applyhome ─→ parse_pdf ─→ correction_notice ─→ chunking ─→ validation ─→ versioning ─→ store.repository
 (청약홈 PDF·manifest)  (블록·표)     (정정 박스 구역)     (조항·표 청크)  (게시 전 검사)   (valid_from/to)   (배치 → 게시 포인터)
```

연결은 `wiring.py`(`load_original`, `load_correction`)가 한다.

### 2.1 수집 `ingest/collect_applyhome.py`
- 청약홈 APT 입주자모집공고 목록에서 공고문 PDF를 받아 `manifest.jsonl`에 체크섬·종류(원공고/정정공고)·정정일 출처를 남긴다.
- 요청 간격에는 하한이 있다(`--interval`). `reclassify` 하위 명령은 이미 받은 PDF의 종류만 다시 판정한다.
- 변경 감지는 `ingest/change_detection.py`가 한다. (document_id, checksum)이 같으면 다시 처리하지 않는다.

### 2.2 PDF 파싱 `ingest/parse_pdf.py`
- pdfplumber로 글 블록과 표를 뽑는다. 실제 공고 15건에서 본 문제를 규칙으로 고쳤다. 예를 들면 셀 선이 빠진 칸, 쪽 테두리가 만든 60열 넘는 가짜 표, 여러 줄 머리, 표 맨 위에 붙은 장 제목 상자, 모든 칸이 빈 장식 표 같은 것들이다.
- 파싱 통계(`ParseStats`)는 버린 빈 표와 글 블록으로 바꾼 표의 수를 센다. 이 값은 검증 단계로 넘어간다.

### 2.3 정정 안내 박스 `ingest/correction_notice.py`
- 청약홈은 공고마다 최신 파일만 남긴다. 그래서 지난 공고는 처음 받는 문서가 대개 정정 반영본이다. 본문은 이미 고쳐져 있고, 1쪽 머리에 "무엇을 어떻게 고쳤는지" 박스가 붙어 있다.
- 박스 안의 청크에는 `metadata['section']`을 붙인다. `correction_before`와 `correction_mixed`는 검색에서 항상 빠진다(`store/retrieval.py`). `correction_after`와 `correction_notice`는 인용할 수 있지만, 화면에 "정정 안내 박스 문구"로 표시한다.
- 박스 표지는 전국 정정공고 351건의 1~3쪽에서 모은 모양이다(`◎ 기존`, `【당초】`, `(정정전)`, `기 존 변 경` 열 제목, `A → B` 등). 정정공고 문서에서는 안내 문장이 없어도 표지만으로 박스를 찾는다. 351건 중 118건이 안내 문장 없이 박스를 두었기 때문이다. 원공고에는 표지 규칙을 쓰지 않는다.
- **fail-closed.** 박스 구조를 믿을 수 없으면 그 문서는 게시하지 않는다(`CorrectionMarkingError`). 이유 코드는 `PROBLEM_NO_NONCITABLE`, `PROBLEM_BEFORE_CITABLE`, `PROBLEM_NO_MARKED_CHUNK`, `PROBLEM_UNMATCHED_PIECE`다. 조용히 넘어가면 변경전 문구가 표시 없이 인용 가능한 청크로 남기 때문이다.

### 2.4 청킹 `ingest/chunking.py`
- 조항 하나가 청크 하나다. `max_chars`(기본 800)를 넘으면 한국어 문장 끝에서 나누고 overlap을 둔다.
- 표는 행마다 `열: 값`으로 직렬화하고, 조각마다 캡션(150자 상한)과 열 제목(300자 상한)을 반복한다. 행 하나가 길면 `열: 값` 쌍 경계에서 나누고, 그래도 길면 글자 단위로 자른다.
- `chunk_key = {document_id}:{item_no 또는 p+page}:{seq}`. 정정공고의 항목 단위 교체가 이 키를 쓴다.
- 짧은 글 청크 합치기(`merge_short_text_chunks`)는 실험 옵션이고 기본으로 꺼져 있다. 평가 결과 바이트는 1.0%만 줄었다.

### 2.5 게시 전 검증 `ingest/validation.py`
- 검사 항목: 청크 0건 문서, 청크 수 이상치, 빈 표, 정정 대상 누락, 잘못된 쪽 범위.
- 이슈가 하나라도 있으면 그 배치는 게시하지 않는다. 서비스는 마지막 게시본을 계속 본다.
- 빈 표 하나하나는 경고로만 남긴다. 표가 3개 이상인데 모두 비었을 때만 이슈로 본다.

### 2.6 버전 관리 `ingest/versioning.py`, `store/schema.py`
- 공고 버전 1은 원공고이고, 정정공고가 반영될 때마다 1씩 오른다.
- 청크 한 행은 `(chunk_key, valid_from_version)`이다. 유효 범위는 `valid_from_version <= v < valid_to_version`이고, `NULL`이면 현재 유효하다.
- 정정공고의 REPLACE·DELETE 항목은 기존 청크를 닫는다. REPLACE·ADD 항목은 새 청크를 연다. 매핑에 없는 항목은 원공고 청크가 그대로 인용된다.
- 같은 정정공고를 두 번 반영해도 아무것도 바뀌지 않는다(`already_applied`). 문서 ID가 같은데 내용이 다르면 `CORRECTION_CONTENT_CHANGED`로 멈추고 사람 확인을 요구한다.
- 게시는 `serving_pointer` 한 행을 한 트랜잭션 안에서 바꾸는 일이다. 검색은 `publish_seq <= pointer`인 배치만 본다.

### 2.7 저장과 색인 `store/`
- 임베딩 열은 `vector` 또는 `halfvec`이다. 형식은 적재 명령에서 정하고 `schema_meta.embedding_storage`에 기록한다. 검색은 질의 벡터를 같은 형식으로 캐스팅해야 HNSW를 탄다.
- 키워드 색인은 저장 tsvector 열 없이, IMMUTABLE 함수 `chunk_search_tokens_v1(heading, text)` 위에 식 GIN 인덱스를 둔다. 예전 열은 행 크기의 약 45%를 차지했다.
- `schema_meta`에는 임베딩 공급자·모델·차원을 기록한다. 서빙 임베더가 다른 공간이면 근거 카드를 거절한다(`EmbeddingDimMismatch`, `EmbeddingModelMismatch`).
- 임베딩 캐시: `store/embedding_cache.py`(SQLite, 해시와 벡터만 저장). 서빙에서는 끈다.

### 2.8 Spark
- `ingest/spark_job.py`는 파싱·청킹 순수 함수를 문서 단위로 `mapPartitions` 하고, 결과를 batch_id 파티션 Parquet으로 쓴다. pyspark는 선택 설치(`.[spark]`)다.
- 지금 실제 적재는 로컬 단일 프로세스로 돌린다. 클러스터에서 돌려 본 적은 없다.

## 3. 경쟁률

```
공공데이터포털 15098905 (odcloud) ─→ sources/competition_api.py ─→ 원값 스냅샷 data/raw/competition/
                                    └→ sources/competition_load.py ─→ PostgreSQL competition_records (+ 교차 검증, 한 트랜잭션)
질의: analytics/tools.py CompetitionService → competition_sql.py (공고 요약 SQL) → competition.py (비교·유사 지역)
```

- 여러 공고를 합친 경쟁률은 **총접수 ÷ 총공급**으로 낸다. 개별 경쟁률을 평균하지 않는다.
- 집계 단위가 다르거나, 공급 세대수가 없거나 0이거나, 접수 건수가 없거나, 공급 유형을 원문 기준으로 매핑할 수 없는 공고는 공고 전체를 제외하고 사유를 남긴다.
- **일반공급과 특별공급은 한 분모로 합치지 않는다.** API의 일반공급 세대수에는 특별공급 미달분에서 넘어온 전환 세대가 들어 있다. 2022000696은 공고문상 190세대(일반 89 + 특별 101)인데, API 일반 1순위 137을 특별 101과 더하면 238이 된다. 그래서 비교 범위를 공급 계열마다 나눈다(`supply_types.DEFAULT_SUPPLY_FAMILIES`, `competition.plan_scopes`).
- `analytics/reconcile.py`는 집계 코드를 재사용하지 않고 API 원값에서 비교 가능성과 분모·분자를 독립적으로 다시 계산해 대조한다. 같은 코드를 쓰면 같은 버그가 양쪽에서 동시에 통과하기 때문이다.
- 표본이 적으면 유사 지역으로 넓힌다. 기준일 이후의 공고와 지역 지표는 쓰지 않는다(미래 정보 누설 방지).

## 4. 통근

```
TAGO 버스 노선·경유 정류소 API ─→ sources/tago.py (스냅샷) ─→ sources/commute_load.py ─→ Neo4j (로컬 또는 Aura)
질의: analytics/commute_cypher.py (Cypher) ↔ analytics/commute.py (메모리 기준 구현, 결과 검증용)
```

- 직행 조건: 같은 노선, **같은 방향**, 승차 순번 < 하차 순번. 순환 노선에서는 승차 지점마다 그 뒤에서 가장 가까운 하차 지점을 고른다.
- 방향: `updowncd`가 있으면(대전·청주) 그 값으로 나눈다. 없으면(세종) 노선 모양을 단방향, 왕복, 순환으로 판별한다.
- 걷기 반경은 300 m다. 정류장 사이와, 장소(단지·통근지)와 정류장 사이를 `NEAR` 관계로 잇는다.
- 적재는 노선망 전체를 한 트랜잭션으로 바꾼다. 적재 뒤에는 정류장, 노선 방향, `STOPS_AT`, `NEAR` 수를 스냅샷에서 계산한 값과 대조한다.
- 단지 위치는 단지 이름에 정류장 이름과 같은 마을·단지 번호가 있는 공고만 정한다. 공고문에서 주소를 안정적으로 뽑지 못했기 때문이다.
- 정류장 순서 데이터가 없으면 직선거리 후보로 대체한다(`StopOrderUnavailable`).
- Aura 인증서는 certifi 루트 묶음으로 검증한다(`analytics/neo4j_conn.py`).

## 5. 질의 처리 (LangGraph) `agent/graph.py`

```
START → extract_conditions ─┬─ evidence ────┐
                            ├─ competition ─┼─→ validate → compose → END
                            └─ commute ─────┘
→ (선택) answer.compose_answer → validate_draft(정규식) → JudgmentGuard(LLM) → 최종 답변 또는 대체 답변
```

1. **조건 추출** `agent/conditions.py`: OpenAI Responses API 구조화 출력(`OpenAIExtractor`)이나 Anthropic SDK 구조화 출력(`ClaudeExtractor`)으로 `QueryConditions`를 뽑는다. 거절, 파싱 실패, 마감 초과가 나면 규칙 기반 추출기로 돌아간다.
2. **도구 병렬 호출**: 공고 근거 분기는 항상 돈다. 경쟁률과 통근 분기는 조건이 요청한 경우에만 같은 superstep에서 병렬로 돈다. 가구 상황(육아휴직 등)이 있으면 소득·증빙 근거를 한 번 더 검색한다.
3. **격벽과 타임아웃**: 도구마다 전용 스레드 풀이 있다. 멈춘 Neo4j 호출이 다른 도구의 스레드를 잡아먹지 않는다. 기본값은 추출 4초, 도구 3초, 요청 9초이고, 답변 생성은 15초를 따로 둔다. 둘을 합친 24초가 Vercel `maxDuration` 30초 안에 든다. 타임아웃이나 예외가 나면 그 카드만 `TEMPORARY_FAILURE`가 된다.
4. **카드 검증(코드)**: 인용 버전과 쪽, 경쟁률 분자·분모 일관성, 경로 방향(승차 < 하차)을 확인한다. 통근지가 없으면 통근 카드만 `NEEDS_INFO`가 된다.
5. **답변 생성** `agent/answer.py`: 입력은 검증을 통과한 카드뿐이고 질문 원문은 보내지 않는다. 출력은 JSON 스키마(`AnswerDraft`)이고 문장마다 근거 번호가 붙는다. 검증 항목은 다음과 같다.
   - 근거 번호가 없는 문장, 목록에 없는 번호
   - 근거 글에 없는 숫자(새로 계산한 경쟁률 포함)
   - 공급 계열을 잘못 붙이거나 섞거나 합친 문장
   - 정정 표시가 빠진 문장
   - 빠진 정보 안내 누락
   - 자격 판정 문장
   하나라도 걸리면 LLM 글을 버리고 카드만으로 만든 대체 답변을 낸다.
6. **판정 가드**: 정규식(`agent/judgment.py`)을 통과한 초안만 LLM 분류기(`agent/guard.py`, 답변 하나에 호출 하나)가 다시 본다. 기본은 fail closed다. 시간 초과나 오류가 나면 대체 답변으로 간다.

## 6. 서빙

- `composition.py`가 환경 변수 → 도구 구현 → AskGraph → FastAPI 앱을 조립한다. Vercel(`api/index.py`)과 로컬 uvicorn이 같은 함수를 쓴다. import 시점에는 네트워크에 접속하지 않고, 그래프와 DB 풀은 첫 요청 때 만든다.
- DB 선택: `HOUSING_RAG_DATABASE=auto`이면 `NEON_DATABASE_URL`(풀링 주소)을 먼저 보고, 없으면 `DATABASE_URL`을 쓴다. 둘 다 없으면 demo 모드로 돌고, 이때 응답 헤더 `X-Data-Source: demo`가 붙는다. `NEON_DIRECT_URL`은 적재와 DDL에만 쓴다.
- 연결 풀은 서버리스에 맞췄다: `min_size=0`, 빌려줄 때 연결 확인, 풀 대기 2초(도구 타임아웃보다 짧다). 연결 실패 뒤에는 5초 동안 `DatabaseCoolingDown`으로 바로 끝낸다.
- 서빙 임베딩 기본값: 2.5초 timeout, 재시도 1회, 캐시 끔. 서버리스 파일시스템이 읽기 전용이고, 소득·증빙 검색어에 가구 상황이 들어가기 때문이다.
- `api/app.py`
  - `POST /api/ask`: JSON 응답. 카드, 도구 호출 기록, 답변, 사용량이 들어간다.
  - `POST /api/ask/stream`: SSE. 이벤트 순서는 `(notice) → conditions → card… → cards_done → answer_delta… → answer_final → usage → done`이고(`notice`는 하루 비용 상한으로 LLM을 건너뛸 때만 맨 앞에 온다), 오류가 나면 `error` 하나로 끝낸다. 10초 동안 보낼 것이 없으면 `: keep-alive`를 보낸다.
  - `GET /`: 정적 화면(`api/static`). 검증 전 초안은 흐리게 표시하고, `answer_final`이 오면 검증본으로 바꾼다.
  - `POST /api/feedback`: 답변 하나에 대한 👍/👎와 정해진 사유 코드. 질문·자유 입력·IP는 받지 않는다.
  - `GET /api/coverage`: 화면 안내용 데이터 범위(게시 공고 수·공고일 범위, 경쟁률 기간).
- `composition.py`(`api/app.py`가 아니라 조립 루트에서 붙인다)
  - `GET /api/health`: DB에 접속하지 않고 설정 요약만 돌려준다(`mode`, `answer_enabled`, `guard_enabled`, `guard_regex_addressed_default`, `guard_error`, `embedding_error` 등).
- `EventStreamResponse`는 `http.disconnect`를 따로 기다린다. 끊기면 본문 생성기를 취소하고 항상 `aclose()`로 닫는다. send가 15초 넘게 멈춰도 끊긴 것으로 본다.

## 7. MCP 서버 `mcp/server.py`

`housing-rag-mcp`(공식 Python SDK 2.x `MCPServer`, stdio 기본, `--transport streamable-http` 선택). 도구는 4개이고 모두 읽기 전용이며 structured output을 돌려준다.

| 도구 | 출력 |
|---|---|
| `search_notice_evidence` | 공고·문서 ID, 공고 버전, 쪽, 항목 번호, 문구, 문서 종류 |
| `get_competition_stats` | 공고별 모집·접수, 종합 경쟁률, 제외 공고와 이유, 공급 계열별 groups |
| `get_commute_options` | 통근지까지 직행 노선이 있는 단지 후보 |
| `get_data_version` | 마지막으로 게시된 데이터 기준일 |

오류 규칙은 그래프와 같다(`needs_info`, `timeout`, 예외 이름만 담는 `error_type`). 루프백이 아닌 `--host`에는 `--allow-remote`가 필요하다.

## 8. 배포

- **Vercel** (`vercel.json`): `regions`는 `sin1`(싱가포르, Neon과 같은 리전. 런타임 로그의 `icn1`은 요청이 들어온 엣지 리전이다. 함수에서 잰 웜 DB 시간 약 0.15초가 함수가 Neon 가까이 있다는 근거), `maxDuration` 30초, 진입점 `api/index.py`. 번들에는 기본 의존성만 들어간다. torch, sentence-transformers, pyspark, pdfplumber, pyarrow는 extras에만 있다.
- **Neon** (관리형 PostgreSQL+pgvector): `deploy/publish.py`가 로컬 게시본의 최근 N년치를 옮긴다.
  - 원본은 REPEATABLE READ 스냅숏으로 읽는다.
  - 원격 임시 테이블로 binary COPY 한 뒤, 병합 트랜잭션 하나 안에서 upsert, (필요하면) HNSW 생성, ANALYZE, 포인터 교체를 한다.
  - 공고별 지문을 비교해 달라진 공고만 옮긴다(증분).
  - 원격이 원본과 갈라졌으면 거부하고 `--replace`를 안내한다.
- **Neo4j Aura**: `sources/commute_load.py --target aura`로 적재한다. 적재는 `AURA_NEO4J_*` 변수를 읽고, 서빙은 `NEO4J_URI`/`NEO4J_USER`/`NEO4J_PASSWORD`를 읽는다.
- **게시 상한**: `deploy/publish.py`는 예상 크기가 `--max-target-mb`(기본 717 MB, Neon Free 1 GB의 70%)를 넘으면 원격에 쓰기 전에 거부한다. dry-run은 경고만 한다.
- **용량 예측**: `deploy/sizing.py`가 로컬 임시 스키마에 실제 적재 경로로 청크를 넣고 크기를 잰다. `deploy/corpus_stats.py`는 기간별 말뭉치의 청크 수, 토큰, 비용, 용량을 낸다.
- **Docker** (`Dockerfile`): 두 단계 빌드이고, 비root(uid 10001)로 돌며, `/api/health` HEALTHCHECK가 있다. 인증키는 이미지에 넣지 않는다.
- **CI** (`.github/workflows/ci.yml`)
  - ruff와 단위 테스트
  - pgvector·Neo4j 서비스 컨테이너를 띄운 통합 테스트. 로컬 데이터가 없어서 생긴 skip 말고는 skip을 실패로 본다.
  - API 이미지 빌드와 점검: 비root인지, 적재 전용 패키지가 없는지, 단가표가 있는지
  - 기본 CMD로 띄운 스모크: `/api/health`와 `/api/ask`를 부르고, 질문 원문이 컨테이너 로그에 남지 않는지 확인한다.
