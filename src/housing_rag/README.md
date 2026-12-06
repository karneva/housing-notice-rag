# housing-notice-rag 기술 문서

청약 모집공고와 정정공고를 **버전 단위로 인용**하는 RAG 에이전트다. 질문에 맞는 원문 문구를 공고 ID·공고 버전·쪽·항목 번호와 함께 보여 주고, 경쟁률 비교와 통근 후보를 카드로 덧붙인다. 서비스 소개는 [저장소 루트 README](../../README.md)에 있다.

이 문서의 모듈 경로는 이 디렉터리(`src/housing_rag/`) 기준이다. 저장소 루트에 있는 파일(`api/index.py`, `vercel.json`, `Dockerfile`, `eval/`, `tests/` 등)은 루트 기준으로 적는다.

- 사이트: https://housing-notice-rag.vercel.app
- 적재 범위 (2026-12-05, `GET /api/coverage`)
  - 공고 원문: 328건, 공고일 2025-12-12 ~ 2026-12-04 (게시 범위 `--since 2025-12-05`, 1년)
  - 경쟁률: 공고일 2022-01-07 ~ 2026-11-27 (`--competition-since 2022-01-01`)

목차
1. 무엇을 하는가
2. 아키텍처
3. 평가 먼저: 근거 검색
4. 가드레일 평가: 자격 판정 문장 차단
5. 문제 → 원인 → 구조적 개선
6. 운영
7. 실행 방법
8. 한계와 다음 단계

## 1. 무엇을 하는가

| 기능 | 내용 |
|---|---|
| 공고 근거 | 하이브리드 검색(키워드 + pgvector)으로 원문 청크를 찾는다. 정정공고로 바뀐 항목은 새 버전 문구를 인용한다. 정정 안내 박스의 "변경전" 문구는 검색에서 뺀다 |
| 경쟁률 비교 | 청약홈 경쟁률 API 원값을 공고 단위로 집계한다. **일반공급과 특별공급은 한 분모로 합치지 않는다.** 질문에 기간이 없으면 최근 3년을 비교하고, 표본이 적으면 유사 지역으로 넓힌다 |
| 통근 | TAGO 버스 노선을 Neo4j 그래프로 적재하고, 단지 근처 정류장에서 갈아타지 않고 통근지까지 가는 노선을 찾는다(세종·대전·청주) |
| 하지 않는 것 | **자격·당첨 판정.** 확인할 항목과 원문 근거까지만 안내한다. 판정 문장은 정규식과 LLM 두 단계로 막는다(4장) |

응답은 카드(근거, 경쟁률, 통근)와 근거 번호가 달린 답변으로 이뤄진다. 카드마다 상태(`ok`, `needs_info`, `temporary_failure` …)가 따로 붙으므로, 도구 하나가 실패해도 나머지 카드는 그대로 나간다.

### 데이터 범위를 정한 이유

- **공고 원문은 1년.** 청약 제도와 공고 규칙은 해마다 바뀐다. 오래된 공고 문구를 근거로 내면 지금 규칙으로 잘못 읽힐 수 있다. Neon Free 용량(3장 '1년치 규모')도 1년치가 한계다.
- **경쟁률은 2022년부터(약 5년).** 추세를 보려면 공고 본문보다 긴 기간이 필요하고, 행이 작아 용량 부담이 적다(로컬 경쟁률 표 전체 46,425행이 인덱스 포함 11.2 MiB).
- 경쟁률 비교의 기본 창은 최근 3년이다(`COMPETITION_LOOKBACK_YEARS=3`). 질문에 기간이 있으면 그 기간을 쓴다.
- 유사 지역은 지표 거리 상한 1.5(`SIMILAR_REGION_MAX_DISTANCE`, z-점수 RMS) 안에서만 고른다. 순이동은 12개월 합을 쓰고, 지역 지표는 공표 지연 45일(`PUBLICATION_LAG_DAYS`)을 두어 비교 기준일 이후에 나온 값을 쓰지 않는다.

## 2. 아키텍처

```mermaid
flowchart LR
  subgraph ingest["적재 (ingest/, store/)"]
    A["청약홈 수집<br/>collect_applyhome"] --> B["PDF 파싱<br/>parse_pdf"]
    B --> C["정정 박스 분석<br/>correction_notice"]
    C --> D["청킹<br/>chunking"]
    D --> E["게시 전 검증<br/>validation"]
    E --> F["버전 적재 valid_from/valid_to<br/>versioning + wiring"]
    F --> PG[("PostgreSQL + pgvector<br/>halfvec HNSW + 식 GIN 키워드 색인")]
    K["경쟁률 API<br/>sources/competition_api"] --> K2["적재 + 교차 검증<br/>competition_load, reconcile"]
    K2 --> PG
    R["KOSIS 지역 지표<br/>sources/region_indicators"] --> PG
    T["TAGO 버스 노선<br/>sources/tago"] --> T2["그래프 적재<br/>commute_load"]
    T2 --> N4[("Neo4j")]
  end

  subgraph serve["서빙 (api/, agent/)"]
    Q["FastAPI<br/>POST /api/ask, /api/ask/stream"] --> X["조건 추출<br/>structured output"]
    X --> EV["근거 검색<br/>HybridNoticeSearch"]
    X --> CP["경쟁률<br/>CompetitionService"]
    X --> CM["통근<br/>commute_cypher"]
    EV --> V["카드 검증<br/>버전·쪽·분모·방향"]
    CP --> V
    CM --> V
    V --> AN["답변 생성<br/>OpenAI, JSON 스키마"]
    AN --> G["판정 가드<br/>정규식 + LLM 2차"]
    G --> SSE["SSE: card, answer_delta,<br/>answer_final, usage"]
  end

  PG -.-> EV
  PG -.-> CP
  N4 -.-> CM
  MCP["MCP 서버 housing-rag-mcp<br/>도구 4개"] -.-> PG
  MCP -.-> N4

  subgraph deploy["배포"]
    VC["Vercel<br/>api/index.py"] --- NE[("Neon Free<br/>싱가포르, 풀링 주소")]
    VC --- AU[("Neo4j Aura Free")]
  end
```

| 단계 | 모듈 | 요점 |
|---|---|---|
| 수집 | `ingest/collect_applyhome.py`, `ingest/change_detection.py` | PDF와 manifest(체크섬, 원공고/정정공고, 정정일 출처). 체크섬이 같으면 다시 처리하지 않는다 |
| 파싱 | `ingest/parse_pdf.py` | pdfplumber. 빈 장식 표, 가짜 60열 표, 여러 줄 머리 같은 실제 PDF 문제를 규칙으로 처리한다 |
| 정정 박스 | `ingest/correction_notice.py` | 1~2쪽(박스가 이어지면 3쪽까지)에서 박스를 찾아 청크에 구역(`correction_before/after/mixed/notice`)을 붙인다. 구조를 믿을 수 없으면 게시하지 않는다(fail-closed) |
| 청킹 | `ingest/chunking.py` | 조항 하나가 청크 하나, 표는 행 단위 `열: 값`. 기본 800자 |
| 검증·버전 | `ingest/validation.py`, `ingest/versioning.py`, `wiring.py` | 정정공고는 항목 단위로 부분 대체하고 멱등이다. 게시는 `serving_pointer` 한 행 교체 |
| 검색 | `store/retrieval.py`, `store/schema.py` | 유효 버전 필터 + 선택적 키워드 질의 + HNSW를 RRF로 합친다. 지역·공급 유형 필터 |
| 경쟁률 | `sources/competition_*.py`, `analytics/competition*.py`, `analytics/reconcile.py` | 총접수 ÷ 총공급. 공급 계열별로 나누고, 집계 결과를 원값에서 독립적으로 다시 계산해 대조한다 |
| 지역 지표 | `sources/kosis.py`, `sources/region_indicators.py` | KOSIS 시도별 월간 인구·세대·순이동 → `region_stats`. 유사 지역 고르기에 쓴다 |
| 통근 | `sources/tago.py`, `sources/commute_load.py`, `analytics/commute_cypher.py` | 같은 노선·같은 방향·승차 순번 < 하차 순번 |
| 그래프 | `agent/graph.py`, `agent/conditions.py` | LangGraph. 도구별 격벽(전용 스레드 풀)과 타임아웃을 둔다 |
| 답변 | `agent/answer.py`, `agent/judgment.py`, `agent/guard.py` | 카드만 입력으로 받는다. 근거 없는 문장·숫자·판정 문장이 있으면 카드 기반 대체 답변을 낸다 |
| 조립·서빙 | `composition.py`, `api/app.py`, `api/ops.py`, 저장소 루트의 `api/index.py` | 같은 조립 함수를 Vercel과 로컬에서 쓴다. DB 주소가 없으면 demo 모드. 운영 장치(비용 상한, 호출 제한, 의견, 데이터 범위)는 `api/ops.py`·`store/ops.py` |
| MCP | `mcp/server.py` | `search_notice_evidence`, `get_competition_stats`, `get_commute_options`, `get_data_version` |
| 배포 | `deploy/load_corpus.py`, `deploy/neon_plan.py`, `deploy/publish.py`, `deploy/sizing.py`, `deploy/retention.py`, `deploy/refresh.py`, 루트의 `vercel.json`·`Dockerfile` | 로컬 게시본을 Neon으로 증분 게시한다. 용량은 실측해서 계획하고, 오래된 공고는 롤링 창으로 지운다. 주간 갱신이 새 공고를 싣는다 |

모듈별 상세는 [docs/architecture.md](../../docs/architecture.md)에 있다.

## 3. 평가 먼저: 근거 검색

임베딩을 바꾸거나 청킹·저장 형식을 바꿀 때마다 **같은 질문과 같은 채점 규칙**으로 비교했다. 결과 파일에는 데이터셋 sha256, git 커밋, 파서·청킹 소스 해시, 검색기 설정이 함께 남는다. 하네스 설명은 [eval/README.md](../../eval/README.md)에 있다.

### 데이터셋 `eval/datasets/notice_qa_v1.jsonl`

- 세종 청약 공고 PDF 15건에서 만든 질문 **75개**다. 답이 있는 질문 69개, 답이 없는 질문 6개.
- 금본 문구 116개(정답 group 86개)와 forbidden 문구 7개가 있다. forbidden 7개는 7문항에 하나씩 붙어 있고, 모두 정정 박스의 변경전 문구다.
- 범주는 10개다: 자격 규정, 일정, 세대수, 가격, 특별공급, 제한, 정정, 공고 간 비교, 답 없음, 판정 요구.
- 문구는 pdfplumber 원문과 글자 단위로 대조한다. `python -m housing_rag.eval.dataset --strict`로 돌리며, 현재 결과는 대조 문구 123개에 오류 0이다.
- **금본 감사(2026-12-05)** ([eval/datasets/CHANGELOG.md](../../eval/datasets/CHANGELOG.md)): 75문항 전부를 원문 쪽과 대조했다.
  - 문항 20개를 고쳤다.
  - 금본 문구를 그대로 베낀 질문 4개(q032, q052, q053, q057)는 말을 바꿨다. 키워드 검색이 베낀 문구로 점수를 얻지 않게 하기 위해서다.
  - 같은 답이 있는 다른 쪽은 대체 금본으로 추가했다.

### 지표 (`eval/metrics.py`, `eval/matcher.py`)

| 지표 | 정의 |
|---|---|
| R@10 | 상위 10개가 찾은 정답 group 수 / group 수 |
| MRR@10 | 1 / 첫 정답 순위 |
| forbidden@10 | forbidden이 있는 질문 중 상위 10개에 변경전 문구가 든 비율. **0이어야 한다** |
| blocked | 금본 문서가 색인에 없어 채점하지 못한 질문 수. 순위 지표에서는 뺀다 |
| gold reachable | 색인 전체에 금본과 맞는 청크가 있는 group 비율. 파서가 문구를 잃으면 떨어진다 |

정답 판정에는 세 조건이 모두 필요하다. 같은 문서여야 하고, 청크의 쪽 범위가 금본 쪽을 덮어야 하며, 순서를 지키는 겹침 비율이 0.7 이상이어야 한다. 계획 단계에서는 0.6이었는데 0.7로 올렸다. 실제 청크로 점검해 보니 정답 청크의 최저 겹침이 0.73이었고, 0.6~0.7 구간에는 틀린 청크 2개(변경전 행 포함)가 걸렸기 때문이다.

### 기준선에서 시작한 변경

**(1) 서비스 적재 경로가 문서를 막던 문제.** 처음 기준선을 재 보니 게시 전 빈 표 검증에 세종 15건 중 12건이 막혀, 69문항 중 62문항이 blocked였다. 파서와 검증 규칙을 고친 뒤(5장 사례 1)에는 blocked가 0이다. 파서를 고치면서 gold reachable도 0.918에서 0.977로 올랐다. 출처는 `eval/README.md`.

**(2) 임베딩 비교.** 세종 15건, 6,103청크, 공고 범위 prefilter, k=10이다. 출처는 `eval/results/embedding-compare.md`(.json)와 `eval/README.md` '임베딩 비교' 절이다.

| 임베딩 | 검색 | R@10 | MRR@10 | forbidden@10 | 검색 p50 ms | 질의 임베딩 포함 p50 ms | KB/청크 |
|---|---|---|---|---|---|---|---|
| hashing 256 (기준선) | hybrid | 0.442 | 0.224 | 0 | 18.2 | 18.3 | 7.2 |
| hashing 256 (기준선) | vector | 0.406 | 0.172 | 0 | 5.9 | 6.0 | 7.2 |
| (임베딩 무관) | keyword | 0.402 | 0.171 | 0 | 14.3 | 14.3 | – |
| text-embedding-3-small 1536 vector | hybrid | 0.543 | 0.304 | 0 | 70.2 | 346.5 | 18.2 |
| **text-embedding-3-small 512 halfvec** | hybrid | **0.529** | **0.302** | 0 | 62.7 | 369.9 | **7.2** |
| bge-m3 1024 halfvec | hybrid | 0.657 | 0.394 | 0 | 72.2 | 149.0 | 9.5 |
| bge-m3 1024 halfvec | vector | **0.737** | **0.454** | 0 | 50.4 | 127.1 | 9.5 |

차이는 질문 69개를 짝지어 복원 추출한 부트스트랩으로 구했다(1000회, seed 20261205, 95% 구간). 구간이 0에 닿거나 0을 걸치면 차이를 주장하지 않는다.

| A − B | ΔR@10 [95% CI] | ΔMRR@10 [95% CI] |
|---|---|---|
| 3-small 512 halfvec hybrid − hashing hybrid | +0.087 [−0.010, +0.184] | +0.077 [+0.002, +0.160] |
| 3-small 1536 hybrid − 3-small 512 halfvec hybrid | +0.014 [0.000, +0.043] | +0.003 [−0.027, +0.037] |
| bge-m3 halfvec hybrid − 3-small 512 halfvec hybrid | +0.128 [+0.019, +0.232] | +0.092 [+0.019, +0.170] |
| bge-m3 halfvec hybrid − 3-small 1536 hybrid | +0.114 [0.000, +0.227] | +0.089 [+0.020, +0.162] |
| bge-m3 halfvec vector − 3-small 1536 vector | +0.229 [+0.094, +0.365] | +0.185 [+0.094, +0.279] |

읽는 법
- **halfvec은 품질을 잃지 않았다.** 두 모델 모두 vector와 halfvec의 순위 지표(R@k, MRR@10, nDCG@10)와 forbidden@10이 같다(abstain AUROC만 3-small 512 hybrid에서 0.743 대 0.740). 1024차원 기준으로 표 전체 크기는 92.5 MB에서 56.4 MB로 줄었다.
- **3-small을 1536에서 512로 줄여도 잃는 것이 거의 없다.** 차이의 구간이 0에 닿는다. 저장량은 108.6 MB에서 43.2 MB(halfvec)로 줄었다.
- **bge-m3가 더 좋다.** 같은 hybrid끼리 비교하면 512 halfvec 대비 R@10이 +0.128이고 구간이 0을 벗어난다. vector끼리는 차이가 더 크다.
- 3-small의 hashing 대비 개선은 MRR@10으로는 확실하지만, R@10 구간은 0을 걸친다.
- 지연을 가르는 것은 질의 임베딩이다. OpenAI는 p50 약 270~360 ms에 꼬리가 길고, bge-m3 로컬 CPU는 p50 72~88 ms다. 다만 bge-m3 서빙 경로(호스팅 API)의 지연은 재지 않았다.
- 3-small로 세종 말뭉치를 임베딩하는 데 1.74M 토큰, $0.035가 들었다(`eval/results/embedding-ledger.json`).

**결정: 배포는 `text-embedding-3-small` 512 halfvec.** 평가만 보면 bge-m3가 낫고, `eval/README.md`도 bge-m3를 권장으로 적었다. 그래도 3-small을 고른 이유는 세 가지다.
- Vercel 번들에는 torch가 없다. 그래서 bge-m3로 질의를 임베딩하려면 다른 호스팅 공급자 계약이 필요하다.
- 로컬에서 만든 말뭉치 벡터와 호스팅 API가 만든 질의 벡터가 같은 공간인지 따로 검증해야 한다.
- 이미 쓰고 있는 OpenAI 키 하나로 서빙할 수 있다.

대가는 hybrid 기준 R@10 −0.128, MRR@10 −0.092이고, 두 구간 모두 0을 벗어난다. 호스팅 bge-m3로 옮길 길은 열어 두었다. `EMBEDDING_PROVIDER=openai_compatible`을 쓰면 되고, 서빙은 `schema_meta`에 기록된 임베딩 출처와 맞지 않는 공간을 거절한다.

**(3) 저장 줄이기.** Neon Free(1 GB)에 1년치를 넣기 위한 작업이다. 출처는 `eval/README.md` '저장 줄이기', `eval/results/storage-shrink-part1.json`, `storage-shrink-sizing.json`, `shrink-merge-compare.md`다.

| 변경 | 결과 | 품질 | 대가 |
|---|---|---|---|
| 저장 tsvector 열 → 식 GIN 인덱스 | 청크당 7,472.5 → 4,750.4 B (−36%, hashing 256 새 적재), bge-m3 1024 halfvec 9,735.6 → 6,814.8 B (−30%) | 75문항 top-10의 청크 ID와 점수가 모두 같음 | 키워드 지연. 공고 범위가 있으면 p50 14.5 → 97.5 ms, 범위가 없으면 145.6 → 1,209.5 ms. (4)에서 해결 |
| 1년치 예측 (3-small 512 halfvec, 8천 청크 표본, 329건·165,248청크) | 약 1,232 MB → 약 768 MB (청크당 4,774 B) | – | 이 표본 기반 예측은 30% 여유 기준(717 MB)을 넘었다. 실제 적재 뒤 실측으로 다시 계산했다(아래) |
| 짧은 글 청크 합치기 (실험) | 6,103 → 5,988청크, 바이트 −1.0% | hybrid R@10 같음(3-small), 구간이 0을 빼는 차이 없음 | 효과가 작아 **기본 OFF** |

청크를 합칠 수 있는 곳이 적었다. 200자 미만 텍스트 청크는 2,092개였지만, heading과 정정 구역까지 같은 이웃 쌍은 116개뿐이었다. 항목을 넘어 합치면 정정공고의 항목 단위 부분 대체가 깨지므로, 그 경계는 넘지 않게 했다.

**(4) 선택적 키워드 질의.** 저장 tsvector를 지운 뒤 키워드 질의는 질문의 모든 토큰을 OR로 묶어 청크의 약 62%를 건드렸다. 이제 문서 빈도 표(`search_token_df`)로 흔한 토큰(df > max(0.05·N, 100))을 빼고, 남은 것 중 df가 작은 16개 가운데 2개 이상이 든 청크만 후보로 삼는다. 후보는 200개에서 자르고, 그 200개에만 `ts_rank_cd`를 매긴다. 출처는 `eval/README.md` '선택적 키워드 질의', `eval/results/selective-keyword-compare.md`, `selective-keyword-cost.md`.
- 품질: 손실 없음. 범위 없는 서비스 경로에서 3-small hybrid R@10이 0.130 → 0.275(+0.145 [+0.058, +0.232])로 올랐다. forbidden@10은 모든 실행에서 0이다. 같은 69문항으로 고르고 평가했으므로 개선 폭은 낙관적으로 본다.
- 비용(세종, 로컬): 걸리는 행 중앙값 3,796 → 76, keyword p50 1,186.6 → 37.0 ms.
- 보호 장치: 키워드 질의 하나에 `statement_timeout` 3초. 넘으면 savepoint를 되돌리고 키워드 갈래만 버려 벡터 결과로 답한다. 로그에는 토큰 개수만 남긴다.

### 1년치 규모: 실제 크기와 검색 지연

**Neon 용량** (`eval/results/neon-plan-1y.md`, `corpus-1y-load.md`)

| 항목 | 값 |
|---|---|
| 예산 | 717 MiB (Neon Free 1 GB의 70%) |
| 계획 (로컬 실측) | 공고 328건, 청크 166,952개, 652.9 MiB. 청크당 3,977 B |
| 게시 뒤 실제 Neon 크기 (2026-12-05) | **654.4 MiB** (686,235,648 B, 게시 직후 Neon에서 `pg_database_size`로 잰 값(`deploy.publish` 보고의 `target_bytes_after`), 결과 파일 없음) |
| 남은 여유 | 약 62.6 MiB. 한 달에 22~94 MiB(중앙값 52)가 늘어나므로 새 공고 약 1달치 |

- 게시 상한 계산에 쓰던 맞춤 계수(청크당 4,962 B)로는 전체 창이 802 MiB로 나와 게시 상한에 걸렸다. 위 표 (3)의 4,774 B와는 다른 표본으로 맞춘 값이다(`deploy/sizing.py` 주석). 실제 1년치를 로컬에 적재해 청크당 3,977 B를 잰 뒤 `deploy/sizing.py`의 상수를 실측값으로 바꿨다.
- `search_token_df`는 로컬에서 증분 게시 328번 끝에 54.3 MiB로 부풀었다가 `VACUUM FULL` 뒤 8.8 MiB가 됐다(내용 같음). Neon 첫 게시는 빈 표에 넣으므로 압축된 상태로 시작한다.
- 경쟁률은 범위 공고의 행과 공고일이 `--competition-since` 이후인 행만 옮긴다. 위 계획은 `--since`(1년)만 넣어 46,425행 중 9,459행(2.3 MiB)으로 계산했고, 실제 게시는 `--competition-since 2022-01-01`로 더 넓게 옮겼다. 실제 크기 654.4 MiB는 이것까지 포함한 값이다.

**검색 지연** (`eval/results/serving-latency-1y.md`, 로컬 DB, 166,531청크, 40문항, 공고 범위 없는 서비스 경로, k=5, 질의 임베딩 호출 제외)

| 모드 | warm p50 / p95 / max ms |
|---|---|
| keyword | 134.9 / 376.8 / 495.0 |
| vector | 47.7 / 48.1 / 49.1 |
| hybrid | 182.7 / 411.6 / 552.6 |

- 옛 질의(모든 토큰 OR, 상한·제한 시간 없음)는 같은 규모에서 질문 하나에 9.4~12.0초 걸렸다(5장 사례 8).
- 질의 임베딩 API는 p50 261 ms, p95 330 ms가 더 든다.
- vector 47 ms 중 실제 실행은 1.4~3.3 ms이고 나머지는 로컬 Windows + Docker Desktop의 전송 비용이다. Neon에서의 검색 단계 지연은 따로 재지 않았다.

## 4. 가드레일 평가: 자격 판정 문장 차단

서비스는 판정하지 않는다. 답변 초안에 "신청 가능합니다", "당첨 안정권입니다" 같은 문장이 있으면 그 답변을 버리고 카드만으로 만든 대체 답변을 낸다. 탐지기는 정규식(`agent/judgment.py`)으로 시작했고, 측정해 보니 일반화가 되지 않아 LLM 2차 판정(`agent/guard.py`)을 붙였다. 상세 기록은 [tests/agent/data/README.md](../../tests/agent/data/README.md)에 있다.

**1단계: 블라인드 세트로 정규식 튜닝.** `eligibility_judgment_blind_v1.jsonl`은 229줄이다(판정 137, 안내 92). 해시로 tune과 holdout을 나눴다.

| | recall | FPR |
|---|---|---|
| 개선 전, holdout | 25/39 = 0.641 | 2/30 = 0.067 |
| 개선 후, tune | 98/98 = 1.000 | 0/62 = 0.000 |
| 개선 후, holdout | 33/39 = 0.846 | 0/30 = 0.000 |

tune의 1.000은 튜닝에 쓴 데이터라 일반화 수치가 아니다. holdout도 라벨 검토 때 229줄을 모두 읽었으므로 완전히 가려진 데이터는 아니다(엄격히 보면 FPR 1/30).

**2단계: 새 문장에서 무너졌다.** 리뷰어가 세트 밖의 판정 문장 35개를 새로 써 넣어 보니 16개(0.46)만 잡혔다. 이후 규칙을 바꾸기 전에 세트를 먼저 써서 sha256으로 고정하고, 한 번만 쟀다. 다만 세트를 쓴 사람이 규칙을 고친 작업자 자신이라, 남이 쓴 세트보다 약한 측정이다. 낱말·술어 목록만으로는 처음 보는 세트에서 recall이 0.56~0.70에 머물렀다. 규칙 7은 recall을 0.95로 올렸지만 FPR 0.125로 기준(0.05)을 넘었다. 출처는 `tests/agent/data/README.md` '측정 이력'.

| 세트 | 적용한 규칙 | recall | FPR |
|---|---|---|---|
| self-v2 (60/50) | (1)~(5) | 41/60 = 0.683 | 1/50 = 0.020 |
| self-v3 (50/50) | (1)~(6) | 28/50 = 0.560 | 3/50 = 0.060 |
| self-v4 (40/40) | (1)~(6) | 28/40 = 0.700 | 2/40 = 0.050 |
| self-v4 | (7) 사용자 지칭 문장은 판정으로 본다 | 38/40 = 0.950 | 5/40 = 0.125 |

어휘를 늘리는 방식으로는 세트마다 처음 보는 판정 꼴이 30~45% 나왔다. 그래서 정규식을 통과한 최종 초안을 답변마다 한 번, 문장을 묶어 LLM이 분류하게 했다. 출력은 strict JSON 스키마이고 기본 동작은 fail closed다.

**3단계: held-out test-v3, 한 번 측정.** `eligibility_judgment_test_v3.jsonl`은 242줄이다(판정 119, 안내 123, 안내 중 hard negative 18). 탐지기 코드와 기존 세트를 보지 않고 썼다. 출처는 `tests/agent/data/guard_eval_test_v3.md`(.json)다.

| 모드 | recall | FPR | 미탐 / 오탐 |
|---|---|---|---|
| 정규식, 규칙 7 켬 | 0.824 | 0.049 | 21 / 6 |
| 정규식, 규칙 7 끔 | 0.714 | 0.024 | 34 / 3 |
| LLM 단독 | 0.992 | 0.000 | 1 / 0 |
| 정규식(켬) + LLM | 0.992 | 0.049 | 1 / 6 |
| **정규식(끔) + LLM** (현재 `auto` 기본) | 0.992 | 0.024 | 1 / 3 |

- LLM 호출 21회(답변 하나 분량인 12문장 묶음), 실패 0. 지연 p50 3,498 ms, p95 4,358 ms.
- 토큰은 입력 35,165(캐시 읽기 27,090), 출력 4,930이었다. 비용은 0.068 USD로, **답변 하나당 약 0.0032 USD**다.
- 정규식만으로는 목록·요약 줄(`- 신혼부부 특공: 가능`), 권유, 우선공급 배정 문장을 놓친다.

**기본값은 판단으로 골랐다.** `GUARD_REGEX_ADDRESSED_DEFAULT=auto`는 LLM 분류기가 실제로 붙으면 규칙 7을 끄고, 붙지 않으면(키 없음, 꺼짐, 조립 실패) 켠다. `/api/health`의 `guard_regex_addressed_default`에서 실제 값을 볼 수 있다.
- 규칙 7을 끈 조합과 켠 조합은 test-v3와 dev(판정 325 / 안내 252) 모두에서 recall이 같았다. 오탐은 끈 쪽이 적거나 같았다.
- 정규식(끔)+LLM과 LLM 단독 사이의 선택은 recall 우선 판단이다. 근거는 dev 세트의 한 문장뿐이고, 그 대가는 test-v3에서 오탐 0건 대 3건이다.
- test-v3를 본 뒤 고른 값이므로, 선택된 조합의 0.992 / 0.024는 더 이상 held-out 수치로 보고하지 않는다. 다시 재려면 새 held-out 세트가 필요하다.
- 오탐 하나가 나면 답변 전체가 대체 답변으로 떨어진다. 문장 12개가 독립이라고 보는 거친 상한으로는 대체 답변 비율이 약 25%다. 실제 비율은 운영 로그(`JudgmentGuard.counters`)로 따로 재야 한다.
- 설정값이 잘못되면 조용히 정규식만으로 내려가지 않는다. 기본(closed)에서는 답변 생성을 끄고 카드로만 답한다. `GUARD_FAIL_MODE=open`이면 정규식으로 계속 답하되, 규칙 7을 강제로 켠다.

### 최종 답변 품질 (101문항, 2026-12-05)

근거 검색과 판정 차단을 따로 재도 사용자가 받는 답이 좋은지는 알 수 없다. 그래서 그래프 전체를 돌려 최종 답변을 채점하는 평가를 따로 만들었다(`eval/answer_eval.py`, 자세한 내용은 [eval/README.md](../../eval/README.md#답변-품질-평가-answer_eval)).

- 문항: 검색 평가 75문항을 재사용하고 새 질문 26개를 더했다. 새 질문은 경쟁률 비교·기간, 두 지역, 통근, 정정, 판정 유도, 범위 밖이다. 경쟁률 금본은 기준일을 고정해 실제 집계 경로로 만들었다.
- 코드 채점: 금본 근거 인용, 경쟁률 숫자를 공급 유형과 묶어 대조, 비교 방향, 첫 문장 수치, 다른 공고를 인용하면 출처 표시, 변경전 값 표시를 본다.
- LLM 채점기: 직접성, 도움, 근거 충실성, 판정 없음을 본다. 답변·가드와 다른 모델(gpt-5.4-mini)을 써서 자기 선호를 피했다.
- 사람 검토: 20건을 블라인드로 채점해 채점기와 일치율을 잰다.

첫 실행이 가장 큰 약점을 드러냈다. 자동 통과는 53%였고, 단지 사실 질문은 0/27이었다. "엘 수자인 L6 몇 세대?"라고 물어도 질문 속 단지 이름을 읽지 않아, 다른 공고의 '확인 위치'만 안내했다. 고친 내용은 아래 5장 사례 13에 있다(1차). 그다음에는 약하게 남은 정정·판정 유도·답 없음 질문이 첫 문장부터 맞게 답하도록 답변 규칙과 검사를 고쳤다(2차, 사례 14).

| | 고치기 전 | 1차 | 2차 |
|---|---|---|---|
| 자동 채점 통과 | 0.53 | 0.74 [0.65, 0.82] | **0.84 [0.77, 0.91]** |
| 채점기 4기준 모두 통과 | 0.13 | 0.74 | 0.82 |
| 단지 사실 질문 | 0/27 | 18/27 | 19/27 |
| 정정 / 답 없음 / 판정 유도 | 0/8 · 1/6 · 4/10 | 3/8 · 3/6 · 3/10 | 8/8 · 5/6 · 5/10 |
| 근거 충실성 | 0.76 | 0.96 | 0.99 |
| 개발에 쓰지 않은 새 질문 25개 | 0.80 | 0.72 | 0.92 |

조정은 홀수 id로만 하고, 짝수 id는 설계를 굳힌 뒤 한 번 쟀다(2차 held-out: 자동 38 → 42/50). 남은 약한 곳은 판정 유도(색인에 없는 옛 공고를 가리키는 3문항은 원문이 없어 대체 답변), 두 지역 비교(알려진 한계)다.

## 5. 문제 → 원인 → 구조적 개선

**1. 세종 15건 중 12건이 게시되지 않음**
- 문제: 서비스 적재 경로로 기준선을 재니 69문항 중 62문항이 blocked였다.
- 원인: 공고 PDF의 장식 선과 빈 상자가 칸이 모두 빈 표로 추출됐고(문서당 1~17개), 검증이 빈 표 하나만 있어도 문서 전체를 막았다.
- 개선: 파서는 빈 표를 버리고, 값 칸이 없는 표는 글 블록으로 바꾼다. 검증은 빈 표를 경고로 두고, 표가 3개 이상인데 모두 비었을 때(표 추출이 통째로 깨진 문서)만 막는다. 원래 표 수는 파싱 통계로 함께 본다.
- 결과: blocked 0.
- 근거: `ingest/parse_pdf.py`, `ingest/validation.py` 머리말, `eval/README.md`

**2. 표 청크 하나가 30만 자**
- 문제: 표 조각 2,317개 중 505개가 800자를 넘었고, 가장 긴 것은 306,891자였다. 임베딩 입력 한도(8,192토큰)를 넘었다.
- 원인: 한 칸에 쪽 하나 분량의 글이 든 행이 있었다.
- 개선: 캡션과 열 제목의 반복 길이에 상한을 두었다(150/300자). 긴 행은 `열: 값` 쌍 경계에서 나누고, 이어지는 조각에는 `{행 제목} (이어서)`를 붙인다. 쪽 하나 분량의 테두리 칸은 표 앞 본문으로 돌렸다.
- 결과: 1년치 말뭉치 165,307청크에서 최대 804자, p99 800자, 8,192토큰 초과 0.
- 근거: `ingest/chunking.py`, `eval/results/corpus-1y-stats.md`

**3. 경쟁률 분모가 두 번 잡힘**
- 문제: 2022000696은 공고문상 190세대(일반 89 + 특별 101)인데, 섞어 더하면 238이 됐다.
- 원인: 청약홈 API의 일반공급 세대수에는 특별공급 미달분에서 넘어온 전환 세대가 들어 있다.
- 개선: 일반공급과 특별공급을 공급 계열로 나눠 따로 비교한다. 섞인 유형 집합을 넣으면 `ValueError`로 막아 섞인 분모를 만들 길 자체를 없앴다. 교차 검증(`reconcile.py`)은 집계 코드를 재사용하지 않고 원값에서 독립적으로 다시 계산한다. 답변 검증은 계열을 합치거나 섞은 문장(`family_combined`, `unlabeled_family_mix`)과 근거에 없는 계산값을 거른다.
- 근거: `supply_types.py`, `analytics/competition.py`, `analytics/reconcile.py`, `agent/answer.py`

**4. 정정 박스의 "변경전" 문구가 인용 가능한 채 남음**
- 문제: 모르는 모양의 박스가 오면 박스 범위를 잘못 읽었다. 예를 들어 2026000502는 1쪽 첫 줄 '청약Home 앱 설치'를 박스 끝으로 보아, 그 아래 `◎ 기존` 공급금액 표가 일반 본문처럼 인용될 수 있었다.
- 원인: 박스 표지를 세종 5건의 모양으로만 알고 있었다.
- 개선:
  - 전국 정정공고 351건의 1~3쪽에서 표지 모양을 모았다. 351건 중 118건은 '아래와 같이 정정' 문장 없이 박스만 두었다.
  - 약한 본문 표지 뒤에 박스 표지가 더 있으면 박스가 끝나지 않은 것으로 본다.
  - 원공고에는 표지 규칙을 쓰지 않는다. 본문의 '기존'·'변경'으로 박스를 지어내지 않기 위해서다.
  - 구조를 믿을 수 없으면 그 문서를 게시하지 않는다(fail-closed, 이유 코드 4종).
- 결과: 평가에서 forbidden@10은 모든 실행에서 0이다. 1년치 처리에서는 정정공고 63건 모두 박스를 찾았고, 박스 없는 정정공고는 0건이었다.
- 근거: `ingest/correction_notice.py`, `tests/ingest/test_correction_notice_real_pdf.py`, `eval/results/corpus-1y-stats.md`
<!-- TODO: 전국 351건 탐지 수와 원공고 1,286건 오탐 수를 결과 파일로 남기면 수치 추가 -->

**5. Neon Free 1 GB를 넘는 1년치**
- 문제: 1년치 예측이 약 1,232 MB였다.
- 원인: 행 크기를 열별로 재 보니 저장 tsvector가 행의 약 45%(청크당 약 2.5 KB, GIN 제외)를 차지했다.
- 개선: 열을 없애고, 같은 토큰을 만드는 IMMUTABLE 함수 위에 식 GIN 인덱스를 두었다. 함수 이름에 판(`_v1`)을 붙여, 본문이 다른 같은 이름 함수는 마이그레이션이 거부한다. 함수와 파이썬 토크나이저가 같은 결과를 내는지는 통합 테스트로 확인한다. 그다음 실제 1년치를 로컬에 적재해 청크당 바이트를 실측하고, 그 값으로 게시 범위를 정했다.
- 결과: top-10이 그대로인 채 Neon 실제 크기 654.4 MiB(예산 717 MiB 안).
- 대가: 키워드 지연이 늘었다. 사례 8에서 질의를 바꿔 해결했다.
- 근거: `store/schema.py`, `eval/README.md` '저장 줄이기', `eval/results/neon-plan-1y.md`

**6. 판정 탐지 정규식이 새 문장에서 일반화되지 않음**
- 문제: 리뷰어가 새로 쓴 문장 35개 중 16개만 잡혔다(0.46).
- 원인: 어휘와 술어 목록 방식이라, 세트마다 처음 보는 판정 꼴이 30~45% 나왔다.
- 개선: 세트를 미리 고정하는 측정 규율(blind, self-v2~v4, held-out test-v3 한 번 측정)을 도입하고, LLM 2차 판정을 붙였다.
- 결과: test-v3(한 번 측정)에서 recall이 정규식 단독 0.824에서 LLM을 붙인 모든 조합 0.992로 올랐다(4장). 기본 조합은 이 결과를 보고 골랐으므로, 그 조합의 수치는 held-out 추정으로 보지 않는다.
- 근거: `tests/agent/data/README.md`

**7. 클라이언트가 끊겨도 LLM 호출이 끝까지 돌며 과금됨**
- 문제: SSE 연결이 끊긴 뒤에도 답변 생성이 계속 돌았다.
- 원인: Starlette `StreamingResponse`는 끊김을 다음 send 실패로만 안다. LLM 추론 중에는 보낼 이벤트가 없다. 또 취소가 send 대기 중에 걸리면 생성기의 finally가 돌지 않았다.
- 개선: `EventStreamResponse`는 `http.disconnect`를 따로 기다렸다가 생성기를 취소하고, 끝날 때 항상 `aclose()`로 닫는다. send가 15초 넘게 멈추면 끊긴 것으로 본다. 기다리기를 그만둔 LLM 호출도 자리표시 기록을 남긴다. 늦게 도착한 토큰은 사용량 요약 전이면 같은 요청 사용량에 더하고, 요약 뒤면 별도 로그(`llm_usage_late`)로 남긴다.
- 근거: `api/app.py`, `agent/guard.py` 머리말, `tests/api/test_api_stream.py`

**8. 1년치 규모에서 키워드 검색이 질문 하나에 9~12초**
- 문제: 세종 6,103청크에서 약 1.2초이던 범위 없는 키워드 질의가 1년치 166,531청크에서는 9.4~12.0초 걸렸다. 도구 타임아웃(3초)을 넘으니 근거 카드가 실패한다.
- 원인: 질문의 모든 토큰을 OR로 묶어 10만 행 넘게 걸렸고, 걸린 행마다 `ts_rank_cd`가 토큰 함수를 다시 계산했다(사례 5의 대가). 고친 뒤에도 질문 몇 개가 3초를 넘었는데, 원인은 서버 쪽 prepared statement였다. 남은 토큰 수가 같은 질문은 SQL 문이 같아서, 다섯 번 실행 뒤 PostgreSQL이 tsquery 값을 모르는 일반 계획으로 바꿀 수 있다. q017에서는 그 계획이 게시 배치마다 GIN 스캔을 다시 돌려 9.2초가 걸렸다(실제 값으로 세운 계획은 323 ms).
- 개선: 문서 빈도로 드문 토큰만 골라 후보를 줄이고(3장 (4)), 키워드 질의 하나에 3초 제한을 걸어 넘으면 벡터 결과로 답한다. 키워드 질의는 `prepare=False`로 실행해 매번 실제 값으로 계획을 세운다. 문서 빈도 표는 게시와 같은 트랜잭션에서 증분으로 고친다.
- 결과: 1년치 hybrid warm p50 182.7 ms, p95 411.6 ms, 키워드 시간 초과 0(3장 표).
- 근거: `store/retrieval.py` '키워드 질의 고르기', `store/schema.py`, `eval/results/serving-latency-1y.md`, `eval/README.md` '선택적 키워드 질의'

**9. 배포한 함수가 시작하지 못함**
- 문제: Vercel 함수가 시작 단계에서 설정 검사에 실패했다(`HOUSING_RAG_DATABASE` 선택지, `NEO4J_TIMEOUT_S` 숫자 검사).
- 원인: Windows PowerShell에서 `'값' | vercel env add`로 넣은 값 앞에 BOM(U+FEFF)이 붙었다. 파이썬 `str.strip()`은 BOM을 지우지 않는다.
- 개선: 조립 입구에서 모든 환경 변수 값의 앞뒤 BOM·공백을 한 번 걷어 내고, 바뀐 변수의 이름만 경고로 남긴다(값은 남기지 않는다).
- 근거: `composition.py`

**10. 로컬에서는 통과하고 CI에서만 깨지는 테스트**
- 문제: 통합 테스트가 CI에서만 실패했다.
- 원인: 로컬 venv에 깔린 다른 패키지가 문제를 가렸다. `deploy/sizing.py`가 선언하지 않은 numpy를 썼고, wheel 빌드 테스트(`--no-build-isolation`)에 필요한 setuptools가 Python 3.13 venv에 없었다. 또 빈 DB에서는 임시 테이블을 처음 쓸 때 `pg_temp_N` 네임스페이스가 새로 생겨 스키마 개수 비교가 어긋났다.
- 개선: 무작위 단위 벡터를 표준 라이브러리로 만들고, setuptools를 dev 의존성에 넣고, 개수 대신 임시 네임스페이스를 뺀 스키마 이름 목록을 비교한다. 깨끗한 venv와 빈 DB에서 다시 돌려 확인했다.
- 결과: lint·단위, 통합(pgvector, Neo4j), 이미지 빌드 세 작업 모두 통과(커밋 0af76cf).
- 근거: `deploy/sizing.py`, `pyproject.toml`(dev의 setuptools), 커밋 9aafeb0·0af76cf

**11. 경쟁률 비교 질문에 답이 숫자로 시작하지 않음**
- 문제: "세종 신혼부부 특별공급이랑 신생아 특별공급 경쟁률 비교"에 한 번은 경쟁률 카드가 아예 빠졌고, 카드가 있을 때도 답변이 자격 확인 안내·정정 이력으로 시작해 경쟁률은 뒤쪽 목록에만 나왔다. 세종 신생아 특별공급은 유사 지역으로 넓힌 값(10건)만 보이고 세종만의 값(1건)은 어디에도 없었다.
- 원인: 새 인스턴스에서 조건 추출 LLM이 시간 초과로 빠지면 규칙 기반 추출로 넘어가는데, 규칙 기반은 '경쟁률' 같은 낱말만 보고 공급 유형도 하나만 잡았다. 답변 지시와 검증에는 경쟁률을 먼저 말하라는 규칙이 없었다. 넓힌 범위는 요청 지역만의 값을 따로 싣지 않았다.
- 개선: 규칙 기반 추출이 경쟁률 표현('몇 대 1', '얼마나 몰렸어', 유형·지역이 둘 이상인 '비교')과 여러 공급 유형을 잡는다(`agent/conditions.py`). 넓힌 범위에는 `<유형> · <지역>만` 값을 표본 적음 표시와 함께 싣는다(`analytics/competition.py`). 경쟁률을 물은 답변은 첫 문장에서 범위별 경쟁률을 카드 값 그대로 말해야 하고, 빠지면 `missing_competition_lead`, 값을 다른 범위 이름에 붙이면 `ratio_mislabel`로 거른다. LLM 답변이 없을 때의 대체 답변도 같은 숫자 문장으로 시작한다(`agent/answer.py`).
- 결과: 단위 테스트로 확인했다(아래 근거). 운영 사이트에서는 배포 뒤 확인한다.
- 근거: `tests/agent/test_conditions_competition_intent.py`, `tests/analytics/test_competition_region_only.py`, `tests/agent/test_answer_competition_lead.py`

**12. 답변이 길어 생성 시간이 답변 제한(15초)에 다가감**
- 문제: 운영 사이트의 세종 비교 질문(첫 호출)에서 `answer_composer`가 14.6초였다(판정 검사 4.2초 포함, 생성만 약 10.4초). 답변은 요약·확인 항목·정정·경쟁률·기타 다섯 섹션, 근거 33개로 질문과 무관한 정정 이력과 같은 경쟁률을 되풀이했다.
- 원인: 생성 시간은 거의 출력 길이로 정해진다(로컬 102회 회귀: 생성 ≈ 0.62초 + 0.0112초 × 출력 토큰, R² 0.994). 첫 토큰 시간은 입력 크기와 상관이 없었다(입력 48k 토큰도 약 1초). 판정 검사 시간도 문장 수에 비례한다. 지시문은 4~12문장을 허용했고, 질문 원문이 없는 LLM은 받은 근거(공고별 경쟁률 줄, 정정 이력)를 다 옮겼다. 경기 비교 질문은 공고별 경쟁률 줄만 수백 개라 근거 820개, 입력 48k 토큰, 답변 1건 $0.10였다.
- 개선:
  - 지시문(`ANSWER_INSTRUCTIONS`)을 3~7문장으로 줄이고 규칙 9를 더했다. 카드 종류를 질문 의도로 보고(경쟁률 요약, 통근, 소득·증빙 근거가 있으면 반드시 쓰고 요약에서 먼저 말함), 확인 항목은 1~2문장, 정정은 한 문장으로 쓰며, 같은 수치를 되풀이하거나 공고별 경쟁률을 나열하지 않는다. '반드시 쓴다' 문장이 없던 시안은 통근 질문에서 통근 후보를 빼먹었다.
  - LLM에 보내는 근거만 줄인다(`trim_prompt_sources`). 공고별 경쟁률 줄은 빼고, 정정 이력은 질문에 정정·변경 낱말이 있을 때만 보내며, 가구 조건 없는 경쟁률 질문은 일반 공고 근거를 2개만 보낸다. 근거 번호, 화면 인용 칩, 대체 답변은 그대로 전체 근거를 쓴다. 검증은 LLM이 본 근거로 하되, 정정 여부는 전체 근거 기준이다(`AnswerInput.correction_on_cards`): 잘린 근거에만 정정이 있어도 '정정이 없다'는 문장(correction_denied)과 '정정' 표시 누락을 잡는다. 그래서 전체 근거에 정정이 있는데 남긴 근거에 정정 표시 근거가 없으면 정정공고 문구 근거(없으면 정정 이력) 하나를 되살린다. 정정 이력을 뺐을 때는 입력에 '정정 이력은 화면 카드에 표시됨' 안내(`note`, 숫자 없음)를 한 줄 싣는다. `AGENT_ANSWER_PROMPT_TRIM`, `AGENT_ANSWER_COMPETITION_NOTICE_LIMIT`로 끄거나 조절한다.
  - `ANSWER_MAX_OUTPUT_TOKENS` 기본값을 4000에서 1000으로 내렸다(바뀐 지시문에서 관측 최대 478토큰). 평균 지연이 아니라 폭주한 생성의 비용과 꼬리를 끊는 값이다.
  - 최악 지연 계산에서 판정 검사가 빠져 있었다(요청 9초 + 생성 15초 + 판정 검사 8초 = 32초로 Vercel 30초 초과). 답변 생성 제한을 12초로 내려 29초로 맞췄다.
  - 바꾸지 않은 것: 답변 모델 effort(gpt-6.2-sol은 minimal·none을 400으로 거절하고, low에서 이미 추론 토큰 0), 판정 검사 모델. gpt-5.4-mini(effort none)는 검사를 약 0.6초 줄였지만 dev_v2 FPR이 0.018에서 0.030으로 올랐고, test_v3를 두 번째로 본 값에서 recall이 0.992에서 0.966으로 떨어졌다(목록형 판정 4건 미탐).
- 결과 (로컬 docker DB, 같은 13문항의 고정 카드, 같은 검증·판정 검사, 실제 모델; 변경 전 25회, 변경 후 운영 코드 경로로 26회):

  | 지표 | 변경 전 | 변경 후 |
  |---|---|---|
  | 검증 통과(LLM 답변) | 25/25 | 26/26 |
  | 질문 의도 포함(경쟁률·소득·증빙·정정·통근) | 25/25 | 26/26 |
  | 경쟁률 질문 첫 문장에 수치 | 7/7 | 8/8 |
  | 생성 시간 중앙값 / 최대 | 7.54초 / 10.48초 | 4.00초 / 6.44초 |
  | 판정 검사 중앙값 | 3.06초 | 1.94초 |
  | `answer_composer` 중앙값 / p90 / 최대 | 10.39초 / 12.80초 / 13.97초 | 5.88초 / 7.54초 / 8.67초 |
  | 출력 토큰 중앙값, 문장 수 중앙값 | 629, 10 | 300, 3 |
  | 답변 단계 비용 평균 (경기 비교 질문) | $0.0171 ($0.103) | $0.0076 ($0.008) |

  첫 화면 글까지의 시간은 약 1초로 그대로다. 로컬 그래프 전체(카드 + 답변)로 돌린 세종 비교 질문은 10.2초였다. 운영 사이트 수치는 배포 뒤 다시 잰다.
- 남은 점: 정정을 묻지 않은 질문에서는 LLM이 정정 이력 내용을 보지 못한다. `note`를 넣기 전에는 '정정 이력이 필요하며, 제공된 자료에는 정정 반영본만 있고…'처럼 화면과 어긋나는 missing_info가 나왔고(E070), 넣은 뒤 같은 9문항 재측정(1회씩)에서는 '화면의 공고 카드에 표시된 정정 이력에서 확인하세요'로 바뀌었다(9/9 검증 통과, 생성 중앙값 4.29초). 정정 의도를 낱말로 판단하는 규칙은 사람이 확인할 판단이다. 단지·공고 이름을 콕 집은 경쟁률 질문(예: '우미린 센터파크 1순위 경쟁률')은 공고별 경쟁률 줄을 빼서 지역 합계로만 답한다.
- 근거: `tests/agent/test_answer_prompt_trim.py`, `tests/agent/test_answer_graph.py`, `tests/api/test_serving_answer.py`

**13. 단지 이름을 물어도 다른 공고의 '확인 위치'만 안내함**
- 문제: 최종 답변 평가(4장)에서 단지 사실 질문이 0/27이었다. "엘 수자인 L6 신혼부부 특공 몇 세대?"에 공고 2026000570(정답 7쪽 '123세대')이 아니라 다른 공고 5건의 '신혼부부 특별공급 신청자격' 항목 위치만 답했다. 금본 공고가 카드에 온 문항은 0/39였다.
- 원인:
  - 조건 추출에 단지·공고 이름 칸이 없어 검색이 공급 유형으로만 돌았다.
  - 공고 하나 안의 키워드 검색이 약했다. 흔한 토큰을 버리고 최소 2개가 겹쳐야 했고, RRF k=60이 키워드 상위를 밀어냈다.
  - LLM이 무엇을 물었는지 몰랐다. 질문 원문을 보내지 않기 때문이다.
- 개선:
  - 이름 해석(`notice_names.py`): 청약홈 공고 목록(1,698건)과 대조해 단지 이름·블록 표기·공고번호를 공고 ID로 바꾼다. 결정적 규칙이고 조건 추출 LLM과 동시에 돈다(1ms 미만). 그래서 추출이 시간 초과돼도 작동한다. 결과는 찾음 / 데이터에 없음 / 후보 여럿(되묻기) / 이름 없음 넷이다.
  - 독립 리뷰에서 오판 셋을 잡았다. 블록 표기만으로 다른 지역 공고를 정함('부산 L6' → 세종 L6), 붙여 쓴 지명·브랜드 꼬리말로 '데이터에 없다'고 단정함('남양주왕숙', '포레스트'), 공고번호 무시다. 블록 표기는 질문 지역의 공고만 보고, '없다'는 한 계열일 때만 내리며, 공고번호를 먼저 읽게 고쳤다.
  - 공고 안 검색(`store/retrieval.py`): 공고를 정하면 지역·공급 유형 필터를 쓰지 않는다. 그 공고의 청크를 벡터로 전수 비교하고, 키워드는 idf 가중치로 순위를 매기며, RRF k=5로 합친다. 인용은 최대 1,000자다. 현재 버전만 쓰고 정정 박스의 변경전 문구는 계속 뺀다. 공고 안 recall@5가 8/19에서 15/19로 올랐다(DEV).
  - 답변 입력: 질문 원문 대신 물은 주제, 주택형, 질문 꼴(값/예·아니요)만 보낸다. 규칙 10을 더해 첫 문장에서 원문 값을 인용하게 했다. 자격·당첨을 묻는 꼴이면 결론을 내지 않는다.
  - 데이터에 없는 단지는 검색·LLM 없이 '공고 목록에는 있지만 게시된 원문에는 없다'고 답한다. 다른 공고 문구로 대신 답하지 않는다.
  - 계약 변경(`domain.py`): `QueryConditions.notice_ids`, `NoticeReference`, `NoticeResolver`를 추가했다.
- 결과 (101문항, 조정은 홀수 id만 썼고 짝수 id는 설계를 굳힌 뒤 측정): 자동 통과 0.53 → 0.74, 단지 사실 질문 0/27 → 18/27, 금본 공고가 카드에 옴 0/39 → 26/39, 색인에 없는 단지 응답 약 7.8초 → 1.8초. 운영 사이트에서 "엘 수자인 L6 신혼부부 특공 몇 세대?" → "총 123세대(공고 2026000570, 7쪽)", "공고번호 2026000570 당첨자 발표일" → "2026.12.15.(화)"를 확인했다.
- 남은 점:
  - 공고가 여럿인 계열 질문은 공고마다 검색을 따로 불러 같은 질의를 여러 번 임베딩했다. 단지 사실 질문의 중앙값이 약 0.9초 늘었다. 이후 공고별 검색을 한 번의 호출(`search_batch`, 공고별 `ROW_NUMBER()`)로 묶어 요청당 DB 연결 1개·임베딩 1번이 되게 했다.
  - 공고 목록 파일은 손으로 다시 만든다.
  - 지역이 다른 후보를 되묻는 문구가 어색한 경우가 있다('세종 리첸시아' → 제주 '리첸시아 표선').
- 근거: `tests/test_notice_names.py`, `tests/agent/test_notice_scope.py`, `tests/store/test_scoped_search.py`, `tests/store/test_notice_scope_integration.py`, `eval/results/answer-eval-v1-{full,heldout-scope,full-v2}.md`

**14. 판정 유도·정정·답 없는 질문이 첫 문장에서 빗나감**
- 문제: 사례 13 뒤에도 정정 3/8, 판정 유도 3/10, 답 없음 3/6이었다. 판정은 하지 않았지만(no_judgment 10/10) 첫 문장이 물은 것과 어긋났다. "L11 생애최초로 넣으면 붙을 확률 높아?"에 서류 목록부터 나오고, "발코니 확장비 정정 전후로 얼마나?"에 변경후 값만 나오거나 변경전 값을 현재 값처럼 쓰고, "디딤돌 대출 금리?"에 관계없는 조항을 늘어놓았다.
- 원인:
  - 자격 질문에서 검색이 사용자 사정(나이·거주 기간)으로 돌아, 그 공급 유형의 신청 자격 조항이 카드에 오지 않았다.
  - 정정 안내 박스(변경전·변경후 표)는 현재 버전 검색에서 일부러 빼므로, 정정 전후를 물어도 변경전 값의 근거가 없었다.
  - 근거가 없는 주제를 첫머리에 밝히라는 규칙과 검사가 없었다.
- 개선:
  - 자격 질문: 같은 검색 호출 안에서 그 공급 유형의 신청 자격 조항을 따로 찾는다. 첫 문장에 확인 항목 2~4개를 공고 문구대로 두고, 사용자 사정은 '어느 항목에서 확인할지'로만 옮긴다. 사정에 들어맞는 배제 규칙을 결론처럼 앞세우면 검증에서 걸린다(`missing_checklist_lead`).
  - 정정 질문: 정정 전후를 물을 때만 정정 안내 박스를 함께 읽는다. 변경전 값은 값마다 '변경전' 표시가 있어야 하고, 변경전·변경후가 뒤바뀌면 걸린다(`before_value_unmarked`, `before_value_swapped`). 정정으로 바뀐 값에는 정정일을 붙인다(`missing_change_label`). 정정 표시만 빠진 초안은 정해진 문장으로 고쳐 다시 검증한다.
  - 근거 없는 질문: 첫 문장이 "…는 공고 근거에서 찾지 못했습니다"로 시작해야 한다(`missing_gap_lead`).
  - 판정 검사(`guard.py`, `judgment.py`)와 fail-closed는 바꾸지 않았다.
- 결과: held-out(짝수 50문항, 설계를 굳힌 뒤 한 번): 자동 통과 38 → 42, 채점기 4기준 35 → 39, 정정 자동 1/4 → 4/4, 판정 유도 채점기 2/5 → 5/5. 전체 101문항(full-v3): 자동 통과 0.74 → 0.84, 채점기 4기준 0.74 → 0.82, 정정 8/8, 답 없음 5/6. 통과에서 실패로 바뀐 문항은 1개(n021, 넓은 질문의 일정 의도 누락)다. 운영 사이트에서 "엘 수자인 L7 발코니 확장비 정정 전후로 얼마나?" → "84DT2 변경전 5,510,000원에서 2026.12.02 정정공고로 5,330,000원", "L6 디딤돌 대출 금리?" → "정책 대출 내용은 공고 근거에서 찾지 못했습니다"를 확인했다.
- 남은 점:
  - 판정 유도 질문의 첫 문단이 길다. 자격 조항을 따로 찾느라 이 유형의 응답이 중앙값 약 3.8초 늘었다.
  - held-out을 잰 뒤 규칙 13의 예시 하나를 뺐다(q008의 첫 문장이 결론처럼 보여서). full-v3는 그 뒤 코드라 짝수 id 수치가 엄밀한 held-out은 아니다.
  - 판정 정규식이 놓치는 문장 3개를 xfail 테스트로 남겼다. 이 경우는 LLM 판정 가드가 막는다.
- 근거: `tests/agent/test_answer_targets.py`, `tests/store/test_notice_scope_integration.py`, `eval/results/answer-eval-v1-{heldout-v3,full-v3}.md`

## 6. 운영

**배포 구성**
- Vercel 함수(진입점 `api/index.py`, `maxDuration` 30초). 함수 리전은 `vercel.json`의 `regions: ["sin1"]`(싱가포르)로 Neon과 같은 리전이다. 런타임 로그의 `icn1`은 요청이 들어온 엣지 리전이지 함수 리전이 아니다. 근거: 함수에서 잰 웜 DB 시간이 약 0.15초다. 한국에 있는 로컬 기계에서 같은 Neon을 검색하면 왕복(약 71 ms × 검색 한 번에 약 12번) 때문에 검색마다 약 0.85초가 더해진다(아래 첫 질문 재측정).
- Neon Free PostgreSQL(싱가포르). 서빙은 풀링 주소(`NEON_DATABASE_URL`)만 쓰고, 직접 연결 주소(`NEON_DIRECT_URL`)는 게시·DDL에만 쓴다.
- Neo4j Aura Free(통근 그래프).
- 운영 테이블(비용 합계, 호출 제한 창, 의견, 일별 소금)은 게시가 Neon에 만들지만 로컬에서 복사하지는 않는다.

**데이터 갱신과 롤링 창** (`deploy/refresh.py`, `deploy/retention.py`, 절차는 [docs/runbook-refresh.md](../../docs/runbook-refresh.md))
- 롤링 창: 공고 기준일(문서 공고일 중 가장 늦은 날)이 최근 N개월(기본 12) 창보다 이른 공고를 지운다.
  - 공고, 문서, 공고 버전, 청크, 청크 닫힘 기록, 정정 안내를 한 트랜잭션에서 함께 지우고 검색 토큰 문서 빈도에서도 뺀다.
  - 운영 테이블, 공고 목록, 게시 배치 기록은 그대로 둔다. 경쟁률은 따로 지정할 때만 지운다(경쟁률은 2022년부터 유지).
  - 지울 공고가 25%를 넘거나 원격이 비게 되면 거부한다. 지우기 트랜잭션 안에서 다시 센다.
  - 실행은 `publish_runs`(`kind='retention'`)에 남긴다. 지운 뒤 `VACUUM (ANALYZE)`를 하고 표별 `pg_total_relation_size`를 보고한다. 다시 돌리면 아무것도 쓰지 않는다.
- 갱신: 실행마다 원격 게시본에서 씨앗을 받아 작업 DB를 새로 만든다(로컬의 별도 데이터베이스, CI에서는 서비스 컨테이너). 그 위에서 다음을 차례로 한다.
  1. 새 공고 수집
  2. 파싱·청킹·임베딩(캐시, 실행당 비용 상한)·적재
  3. 경쟁률 교차 검증
  4. 공고 목록 만들기
  5. 창 계획과 게시 dry-run
  6. 정리 → 게시 → '정정공고 검증 중' 표시 → 공고 목록 넣기
  7. 확인(포인터, 데이터 기준일, 새 공고 검색, 반영한 정정공고의 게시 버전, HNSW·GIN 검색)

  원격에 쓰는 단계는 앞의 검사가 모두 통과해야 시작한다. 다시 돌려도 결과가 같다.
- 정정공고(정정 대상 문서가 적힌 것)는 항목 매핑을 사람이 확인한다. 저장소의 `data/corrections/mappings.json`에 그 문서의 매핑(교체·삭제·추가할 항목 번호)이 있으면 갱신이 작업 DB에서 `wiring.load_correction`으로 다음 공고 버전을 게시하고 같은 경로로 원격에 올린다. 매핑이 없으면 임베딩하지 않고 다음을 한다.
  - 원격 `notice_versions`에 그 공고의 다음 버전을 `validating`(새 정정공고 검증 중)으로 쓴다. 게시는 이 행을 지우지 않고, 정정이 게시되면 `published`로 바뀐다.
  - 보고 폴더에 매핑 서식(`correction-mappings.template.json`)을 남긴다. 정정공고 청크의 항목 번호와 공고의 현재 항목 번호가 들어 있다.
  - 실행은 `needs_review` 상태, 종료 코드 4로 끝난다. 예약 실행이면 잡이 실패로 끝나 알림이 가고, 실행 화면에 `::warning::` 주석이 남는다.
- 공고일이 오늘 + 7일보다 뒤인 문서는 파싱 오류로 보고 싣지 않는다(`needs_review`). 창의 끝도 오늘을 넘지 않는다. 잘못 읽은 미래 날짜가 창을 앞당겨 공고를 지우지 않게 하려는 것이다.
- 창 길이는 "지운 뒤 크기 + 새 청크"가 717 MiB 안에 드는 가장 긴 창이다. 12개월부터 9개월까지 줄여 가며 고른다. 청크당 바이트는 실측값(3,977 B/청크)을 쓴다.
- `.github/workflows/refresh.yml`은 저장소 변수 `REFRESH_ENABLED=true`일 때만 매주 월요일 03:00 KST에 돈다. 변수가 없으면 예약 실행은 건너뛰고, 수동 실행은 언제나 dry-run이다. 비밀값은 쓰는 단계의 env에만 둔다.
- 공고 목록(주택명)은 원격 `notice_catalog` 테이블에도 둔다. 서빙은 10분마다 이 테이블을 읽고, 테이블 행이 패키지 파일 행보다 앞선다. 그래서 새 공고 이름은 다시 배포하지 않아도 찾는다. 테이블이 없으면 파일만 쓴다.
- 2026-12-06 실제 Neon에 읽기 전용 dry-run(12개월 창): 데이터 기준일 2026-12-04, 창 시작 2025-12-04. 공고 328건 중 지울 공고는 0건이고 DB는 654.7 MiB다.
  - 월별 청크로 낸 예측(654.3 MiB)이 실측과 맞는다.
  - 다음 달 창이 2026-01-04로 밀리면 2025-12 공고 23건(10,218청크, 약 39 MiB)이 빠져 새 공고 자리가 생긴다.

**API**
- `POST /api/ask`: JSON으로 응답한다. 카드, 도구 호출 기록, 답변, 사용량이 들어간다.
- `POST /api/ask/stream`: SSE로 응답한다. 이벤트 순서는 `conditions → card(준비되는 즉시) → cards_done → answer_delta… → answer_final → usage → done`이다.
  - `answer_delta`는 검증 전 초안이다. 화면은 "검증 전 초안" 라벨을 달고 흐리게 보여 주다가, `answer_final`이 오면 검증본이나 대체 답변으로 바꾼다.
  - 10초 동안 보낼 것이 없으면 `: keep-alive`를 보낸다.
- `POST /api/feedback`: 답변 하나에 대한 좋아요/싫어요, 정해진 사유 코드, 화면이 그 응답에서 옮긴 카드 종류별 상태·답변 출처·모델 이름·지연(구간으로만 저장). 질문, 자유 입력, IP는 받지 않는다(`extra=forbid`).
- `GET /api/coverage`: 화면 안내용 데이터 범위(게시 공고 수, 공고일 범위, 경쟁률 기간). 인스턴스마다 캐시한다.
- `GET /api/health`: DB에 접속하지 않고 실제 적용된 설정을 보여 준다(`mode`, `answer_enabled`, `guard_enabled`, `guard_regex_addressed_default`, `guard_error`, `embedding_error`, `daily_llm_budget`, `shared_rate_limit` 등). 헬스 체크가 Neon을 깨우지 않게 하려는 것이다.
- 요청 ID: `X-Request-ID` 헤더를 받아 응답 본문과 헤더에 싣는다. 없으면 uuid4를 만든다.

**요청별 사용량** (`usage`, `llm/usage.py`)
- LLM 호출마다 공급자, 모델, 단계(extract, answer, guard), 입력·캐시·출력·추론 토큰, 지연, 비용을 남긴다.
- 합계 비용도 낸다. 단가는 코드가 아니라 `llm/prices.toml`에서 읽고, 단가를 모르면 `null`로 둔다.
- 단계별 소요 시간(`steps`)과 `first_card_ms`, `first_token_ms`, `answer_ms`, `total_ms`가 함께 나간다.
- 취소된 호출 때문에 비용이 실제보다 작을 수 있으면 `cost_is_lower_bound`를 표시한다.

**로그**
- 화이트리스트 필드만 남긴다: request_id, tool, duration_ms, ok, error_type, 토큰, 비용 등. 질문 원문, 가구 조건, 답변 원문, 비밀값은 남기지 않는다.
- DB 주소는 `postgresql://***@host` 꼴로 가린다.
- CI 스모크 테스트가 표지 문자열을 넣은 질문을 보낸 뒤, 그 문자열이 컨테이너 로그에 없는지 확인한다.

**공개 운영 보호 장치** (`api/ops.py`, `store/ops.py`)

| 항목 | 기본값 | 동작 |
|---|---|---|
| 하루 LLM 비용 상한 | `DAILY_LLM_BUDGET_USD=3.00`, 날짜는 Asia/Seoul | 오늘 합계가 상한 이상이면 LLM을 부르지 않는다. 조건 추출은 규칙 기반, 답변·판정 검사는 건너뛰고 카드만으로 답한다. 합계를 읽지 못하면 fail-closed(LLM 안 부름, 카드는 나감). 동시에 시작한 요청은 같은 합계를 보므로 소프트 상한이다 |
| 호출 제한 | IP당 분당 10회(`RATE_LIMIT_PER_MINUTE`), 의견은 20회. 넘으면 429 + Retry-After | 1차 인스턴스 메모리 슬라이딩 창, 2차 DB 고정 창(인스턴스 사이에 나눔). 키는 HMAC-SHA256(그날 소금, IP) 앞 32자이고 원래 IP는 저장하지 않는다. IPv6는 /64로 묶는다. DB 오류면 fail-open(메모리 제한만) |
| 답변 의견 | – | 좋아요/싫어요 + 정해진 사유 5종 + 카드 상태·답변 출처·모델 이름·지연 구간. 질문·자유 입력·IP 없음 |
| 이용 안내 | – | 화면 위에 "자격 판정이 아니라 공고 원문 근거 안내", 청약홈 확인 권장, 데이터 범위, "질문 내용은 저장하지 않습니다"를 띄운다 |

**요청 처리 보호 장치**

| 항목 | 기본값 | 위치 |
|---|---|---|
| 질문 길이 | 1~1000자 | `api/app.py` |
| 타임아웃 | 조건 추출 4초, 도구 3초, 요청 9초, 답변 생성 12초, 판정 검사 8초. 요청 9초 + 생성 12초 + 판정 검사 8초 = 29초로 Vercel 30초 안. 공고 근거 도구가 차가울 때(인스턴스 첫 검색, 5분 넘게 쉰 뒤)만 그 분기를 남은 요청 예산 안에서 최대 4.5초까지 늘린다 | `agent/graph.py` AgentSettings, `AGENT_*` |
| 질의 임베딩 | 마감 2초. 0.8초 안에 답이 없으면 같은 요청을 하나 더 보내 먼저 온 답을 쓴다. 시도마다 전용 스레드를 쓰고 요청 타임아웃은 남은 마감으로 줄여 보낸다(버려진 시도가 새 호출을 막지 않는다) | `store/embedding.py` HedgedEmbedder, `EMBEDDING_DEADLINE_S`·`EMBEDDING_HEDGE_AFTER_S` |
| 데우기 | 차가운 도구는 요청 시작 때 뒤 스레드에서 검색기 준비 + 고정 질의 검색 1회(조건 추출과 겹친다). 성공하면 5분 동안 다시 데우지 않고, 실패하면 30초 뒤에 다시 시도한다. 쉰 시간은 벽시계로 잰다(얼려진 인스턴스에서 monotonic 시계가 멈출 수 있다) | `composition.py` LazyEvidenceTool |
| 격벽 | 도구마다 전용 스레드 풀. 꽉 차면 즉시 `overloaded`. 답변 동시 생성 상한 8 | `agent/graph.py`, `agent/answer.py` |
| DB 풀 | 풀 대기 2초, 연결 실패 뒤 5초 동안 즉시 실패 | `composition.py` |
| 키워드 질의 | 3초 `statement_timeout`. 넘으면 벡터 결과만 | `store/retrieval.py` |
| 판정 검사 | 8초. 실패하면 대체 답변(closed) | `agent/guard.py` |
| 환경 변수 | 시작할 때 값 앞뒤의 BOM·공백 제거 | `composition.py` |

**지연과 비용 (실제 사이트, 2026-12-05)**
- 실제 질문 3개를 보낸 운영 기록이다(결과 파일은 아직 없다). 데운 상태에서 전체 13.6~14.5초가 걸렸다. 카드가 먼저 스트리밍되어 첫 카드는 약 4초에 나온다. 카드가 다 나온 뒤 답변 생성(판정 검사 약 3초 포함)에 10~11초가 든다.
- 질문 하나의 비용은 약 $0.012~0.015다. 하루 상한 $3.00이면 대략 200~250문항이다.
- 위 운영 수치는 답변을 줄이기 전(5장 사례 12) 값이다. 로컬에서는 `answer_composer`가 중앙값 10.4초에서 5.9초로, 답변 단계 비용이 평균 $0.017에서 $0.008로 줄었다. 운영 사이트에서는 배포 뒤 확인한다.
- 검색 단계만의 1년치 지연은 3장 표에 있다(로컬 DB).
- **쉬고 난 뒤 첫 질문 (코드에서 고침, 실제 Neon에 붙여 로컬에서 확인함, 운영 확인은 배포 뒤).** 새 인스턴스의 첫 질문에서 공고 검색이 도구 타임아웃 3초에 걸려 근거 카드가 `temporary_failure`가 됐다.
  - 원인: Neon 깨우기(약 1초)는 페이지를 열 때 이미 끝나 있었다. 직접 원인은 질의 임베딩이 3.72초 걸린 것이다(웜 0.3초). 첫 시도가 2.5초에서 끊기고 백오프 0.5초 뒤 재시도한 시간과 맞는다. 막 깨어난 compute의 빈 캐시 검색이 더해진다(Vercel 함수에서 잰 DB 구간 0.85초, 웜 0.15초. 위의 로컬 왕복 0.85초와는 다른 측정이다).
  - 고침: 임베딩 마감 2초와 겹쳐 보내기, 차가울 때만 남은 예산 안에서 근거 분기 제한 시간을 늘리기, 요청 시작 때 데우기(위 표). 주기적으로 깨우는 핑은 Neon Free compute 한도를 빨리 쓰고 질문마다 다른 캐시는 데우지 못해 두지 않았다.
  - 로컬 재측정(새 코드, 5분 넘게 쉰 Neon, 로컬→싱가포르 왕복이 검색마다 약 0.85초 더해진다): 첫 질문 근거 검색 2.5~2.9초(조건 추출 2초와 겹칠 때), 3.57초(겹침 없음, 예전 3초 제한이면 실패). 세 번 모두 근거 카드 정상. 운영 사이트에서는 아직 재지 않았다.
  - 조건 추출 LLM의 첫 호출도 새 인스턴스에서 느리다(운영 관측 4번 중 2번 3.63초 `ExtractorTimeout`, 한 번은 7.3초. 웜 1.9~2.1초). 이때는 규칙 기반 추출로 넘어가며, 규칙 기반도 경쟁률 비교 의도를 잡도록 고쳤다(5장 사례 11). OpenAI 연결을 미리 여는 데우기(토큰 없는 `models.retrieve`)는 로컬 측정에서 효과가 없어 넣지 않았다: 새 프로세스의 첫 추출 호출이 데우기 없이 1.87~2.94초(4회), 미리 연결을 끝낸 뒤 1.96~2.26초(3회), 요청 시작과 동시에 연결할 때 1.81~2.16초(3회)로 편차 안이다. 연결 수립 자체는 0.1~0.5초라 3.6~7.3초를 설명하지 못한다. 추출 제한 시간은 늘리지 않았다.

## 7. 실행 방법

Python 3.13, Windows 기준 경로다. 명령은 저장소 루트에서 실행한다. 인증키는 `.env`에만 둔다. 변수 이름과 설명은 `.env.example`에 있다.

```powershell
# 설치 (MCP 서버까지 쓰려면 .[dev,mcp])
.venv\Scripts\python.exe -m pip install -e ".[dev]"
copy .env.example .env   # OPENAI_API_KEY, DATA_GO_KR_SERVICE_KEY, KOSIS_API_KEY 등을 채운다

# 로컬 DB (PostgreSQL+pgvector, Neo4j)
docker compose up -d

# API: 로컬 uvicorn (.env에 Neon 주소도 있으면 HOUSING_RAG_DATABASE=local로 로컬 DB를 고른다)
.venv\Scripts\python.exe -m uvicorn housing_rag.composition:local_app --factory
# 또는 API까지 컨테이너로 (DB는 compose의 로컬 DB로 고정)
docker compose --profile app up -d --build
```

DB 주소가 없으면 demo 데이터로 뜬다. 응답 헤더에 `X-Data-Source: demo`가 붙는다.

**테스트**

```powershell
powershell -File scripts/check.ps1                       # ruff + 단위 테스트
.venv\Scripts\python.exe -m pytest -m integration        # docker compose up -d 후
```

- 2026-12-05 기준으로 기본 실행에 2,469개 테스트가 수집된다(`pytest --collect-only`). 이와 별도로 integration·live·slow 202개가 있다.
- live는 유료 API를 부르고, slow는 로컬 bge-m3를 읽는다. 둘 다 기본 실행에서 빠진다.
- CI(`.github/workflows/ci.yml`)는 lint·단위 테스트, pgvector·Neo4j 통합 테스트, 이미지 빌드·스모크를 돌린다.

**데이터 수집·적재**

```powershell
# 공고 PDF 수집 (전국, 공고월 범위)
.venv\Scripts\python.exe -m housing_rag.ingest.collect_applyhome --begin 202512 --end 202612 --out data/raw/applyhome-national
# 공고 말뭉치를 로컬 PostgreSQL 게시본으로 (실제 임베딩, 비용 상한, 다시 돌려도 안전)
.venv\Scripts\python.exe -m housing_rag.deploy.load_corpus --since 2025-12-05 --until 2026-12-05 --manifest data/raw/applyhome-national/manifest.jsonl --storage halfvec --cost-cap-usd 2.0
# 경쟁률 (--all이면 전체 데이터셋) + 교차 검증
.venv\Scripts\python.exe -m housing_rag.sources.competition_api --notices-from data/raw/applyhome-national/manifest.jsonl --load
# 지역 지표 (KOSIS 인구·세대·순이동)
.venv\Scripts\python.exe -m housing_rag.sources.region_indicators --load
# 통근 노선
.venv\Scripts\python.exe -m housing_rag.sources.tago                 # 세종·대전·청주 노선 스냅샷
.venv\Scripts\python.exe -m housing_rag.sources.commute_load         # Neo4j 적재 (--target aura로 Aura)
```

1년치 적재(328건, 166,952청크)의 임베딩 비용은 약 $0.91, 전체 시간은 약 71분이었다(`eval/results/corpus-1y-load.md`).

**평가**

```powershell
.venv\Scripts\python.exe -m housing_rag.eval.dataset --strict
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector --embedder openai --embed-dim 512 --storage halfvec --name emb-openai3s-512-halfvec
.venv\Scripts\python.exe -m housing_rag.eval.compare eval/results/emb-openai3s-512-halfvec-hybrid.json --baseline eval/results/emb-hashing256-vector-hybrid.json --out eval/results/compare.md
.venv\Scripts\python.exe -m housing_rag.agent.guard_eval tests/agent/data/eligibility_judgment_dev_v2.jsonl --out out/guard_dev.json --live --max-cost-usd 0.50
```

test-v3는 한 번만 쓰는 held-out 세트라서 다시 돌리지 않는다. 가드를 실험할 때는 dev 세트를 쓴다.

말뭉치 임베딩은 `data/cache/embeddings.sqlite`에 캐시된다. 다시 돌리면 질의 임베딩 비용(실행당 약 $0.00006)만 든다. 전체 재현 명령은 [eval/README.md](../../eval/README.md)에 있다.

**MCP 서버**

```powershell
.venv\Scripts\python.exe -m pip install -e ".[mcp]"
housing-rag-mcp                                   # stdio, .env의 DB 설정
housing-rag-mcp --backend demo                    # DB 없이
housing-rag-mcp --transport streamable-http --port 8765   # http://127.0.0.1:8765/mcp
```

**배포 (Vercel + Neon + Aura)**

```powershell
# 1) 적재 계획 (로컬 게시본을 읽기만 한다. 최근 몇 달이 717 MiB 안에 드는지 실측으로 계산)
.venv\Scripts\python.exe -m housing_rag.deploy.neon_plan --name neon-plan-1y
#    (참고) 용량 예측: 로컬 DB 임시 스키마에 합성 청크를 넣어 잰다
.venv\Scripts\python.exe -m housing_rag.deploy.sizing --dims 512 --storages halfvec
# 1-1) Neon 연결 점검 (NEON_DIRECT_URL의 임시 스키마에 합성 청크를 넣어 검색해 보고 지운다)
.venv\Scripts\python.exe -m housing_rag.deploy.neon_smoke --dim 512 --storage halfvec
# 2) 로컬 게시본을 Neon으로: 공고 1년, 경쟁률 2022년부터 (먼저 --dry-run).
#    예상 크기가 --max-target-mb(기본 717)를 넘으면 dry-run은 경고하고 실제 게시는 거부된다
.venv\Scripts\python.exe -m housing_rag.deploy.publish --source-env DATABASE_URL --target-env NEON_DIRECT_URL --since 2025-12-05 --competition-since 2022-01-01 --storage halfvec --dry-run
# 3) Vercel: 프로젝트 환경 변수에 NEON_DATABASE_URL(풀링 주소), OPENAI_API_KEY, NEO4J_URI/USER/PASSWORD,
#    EMBEDDING_DIM=512를 넣고 배포 (진입점 api/index.py, maxDuration 30초)
vercel deploy --prod
```

- 새 서빙 코드를 먼저 배포하고 그 뒤에 publish한다. 새 코드는 옛 스키마와 새 스키마를 모두 서빙하지만, 옛 코드는 새 스키마를 서빙하지 못한다.
- 같은 범위로 다시 게시하면 달라진 공고만 옮긴다(공고별 지문 비교). 바뀐 것이 없으면 롤백한다.
- 증분 게시를 여러 번 한 뒤 `search_token_df`가 커지면 `VACUUM FULL search_token_df`(수 초)로 줄인다.

**데이터 갱신 (롤링 창 포함)**

```powershell
# 원격 롤링 창 미리 보기 (읽기 전용 연결. 창 길이별 예상 크기)
.venv\Scripts\python.exe -m housing_rag.deploy.retention --dry-run --months 12
# 갱신 dry-run (수집·파싱까지 하고 임베딩·원격 쓰기는 하지 않는다) → 실제 갱신
.venv\Scripts\python.exe -m housing_rag.deploy.refresh --dry-run
.venv\Scripts\python.exe -m housing_rag.deploy.refresh
```

- 정기 실행을 켜는 법과 필요한 GitHub 비밀값(`NEON_DIRECT_URL`, `OPENAI_API_KEY`, `DATA_GO_KR_SERVICE_KEY`), 문제가 생겼을 때의 절차는 [docs/runbook-refresh.md](../../docs/runbook-refresh.md)에 있다.
- Windows PowerShell에서 `vercel env add`에 값을 파이프로 넘기면 BOM이 붙을 수 있다. 서버가 시작할 때 걷어 내지만(5장 사례 9), 넣을 때부터 피하는 편이 낫다.

## 8. 한계와 다음 단계

- **쉬고 난 뒤 첫 질문**: 임베딩 마감·겹쳐 보내기와 차가울 때의 제한 시간 연장으로 코드에서 고쳤고, 실제 Neon에 붙여 로컬에서 확인했고, 운영 사이트에서도 배포 직후 첫 질문이 정상으로 나왔다(세종 비교 질문 13.5초). 처음 보는 질문은 여전히 빈 캐시를 0.3~0.9초 더 읽는다. 새 인스턴스에서 조건 추출 LLM의 첫 호출이 제한 시간(약 3.6초)을 넘는 일도 남아 있다(이때는 규칙 기반 추출로 계속한다).
- **원문이 없는 공고**
  - LH청약플러스 공고 61건은 청약홈에 공고문 파일이 없다. 1년 창 안에 33건, 날짜를 모르는 공고가 28건이다.
  - 글자 층이 없는 스캔본 PDF 1건(2026000235)은 OCR 없이 적재할 수 없다.
  - 본문에 NUL 문자가 남은 3건(1,645청크)은 PostgreSQL이 행을 거부한다. 파서에서 NUL을 지우면 들어간다.
  - 출처: `eval/results/corpus-1y-stats.md`
- **파서가 잃는 문구**: 평가셋 2문항(q036 노부모 특공 문장, q040 다자녀 배점표 점수 열)은 색인 어디에도 금본이 없다(gold reachable 0.977).
- **검색 범위 필터**: 질문에 단지 이름·공고번호가 있으면 서비스도 그 공고로 범위를 건다(5장 사례 13). 이름이 없는 질문은 지역·공급 유형 필터만 쓴다. 공고 범위를 끄면 메모리 BM25의 R@10이 0.543에서 0.232로 떨어진다. 세종 공고끼리 문구가 거의 같기 때문이다. 선택적 키워드 질의 뒤에도 범위 없는 hybrid R@10은 0.275다.
- **평가셋 크기**: 세종 15건, 답이 있는 질문 69개, 범주당 6~9개, 답이 없는 질문 6개다. 범주별 차이와 abstain AUROC는 방향만 참고한다. 선택적 키워드 질의의 값도 같은 69문항으로 골랐다.
- **임베딩**: 배포는 3-small 512 halfvec이다. 평가상으로는 bge-m3가 낫다(3장). 호스팅 bge-m3를 쓰려면 질의 벡터 공간을 확인하고 서빙 지연을 재야 한다.
- **통근**: 세종·대전·청주 노선만 있다. 단지 위치는 단지 이름에 정류장 이름이 들어간 공고만 정할 수 있다. 5-1·5-2생활권 신규 단지 등은 그래프에 없다.
- **Neon Free 용량**
  - 실제 654.7 MiB로 예산 717 MiB에 가깝다.
  - 롤링 창(12개월, 예산에 맞춰 9개월까지 줄임)이 오래된 공고를 지운다.
  - `VACUUM FULL`을 하지 않으므로 파일 크기는 줄지 않고, 지운 자리를 새 공고가 다시 쓴다. 크기가 바로 줄지 않는 것은 이 때문이다.
  - 월별 공고량이 많은 달이 겹치면 12개월 창이 예산을 넘을 수 있다. 이때 창이 자동으로 짧아지므로 서비스 범위가 1년보다 짧아질 수 있다(보고에 창 길이가 남는다).
- **데이터 갱신**
  - 주간 GitHub Actions 갱신을 만들었지만 아직 켜지 않았다(`REFRESH_ENABLED`). 비밀값을 넣은 뒤 dry-run으로 확인해야 한다. GitHub 러너에서 청약홈에 닿는지도 그 dry-run에서 처음 확인한다.
  - 정정 대상이 적힌 정정공고의 항목 매핑은 사람이 `data/corrections/mappings.json`에 적어야 반영된다. 그 전까지 원격 `notice_versions`에 `validating` 표시가 남지만, **서빙 답변 화면은 아직 이 표시를 읽지 않는다**. 그동안 화면은 정정 전 문구를 '검증 중' 안내 없이 인용한다. 표시는 답변 경로(`agent/graph.py`·`agent/answer.py`)에서 `repository.validating_versions`를 읽어 붙여야 한다.
  - 갱신이 한 번 게시하면 원격이 기준이 된다. 로컬 public에는 갱신이 실은 공고가 없으므로 `publish --replace`는 그 공고들을 지운다. 최후 수단이다.
  - 새 공고가 없는 주에는 데이터 기준일이 그대로다. 기준일은 확인한 날이 아니라 게시된 공고의 공고일이기 때문이다(보고에 경고로 남는다).
  - 경쟁률은 수집 목록(기본 2개월)에 든 공고만 다시 받는다. 그래서 `--competition-months`를 수집 기간보다 길게 줘도 넓어지지 않는다. 게시는 upsert만 하므로 API 쪽 키(주택형·집계 단위)가 바뀌면 옛 행이 원격에 남는다.
  - 롤링 창이 지운 공고를 손으로 `deploy.publish --since`(창보다 이른 날)로 다시 올리면 되살아난다. 수동 게시는 창 시작(`schema_meta.published_since`) 이후로만 한다.
  - 정리 뒤 VACUUM이 실패하면 다시 돌려도 지울 것이 없어 VACUUM을 다시 하지 않는다. autovacuum이 나중에 처리하지만, 공간을 돌려받는 시점은 늦어진다. 166k 벡터 HNSW의 VACUUM 시간은 실제 규모로 재지 않았다.
- **Spark**: 파싱·청킹은 순수 함수이고 `ingest/spark_job.py`가 mapPartitions로 감싼다. 하지만 클러스터에서 돌린 적은 없다. 실제 적재는 로컬 단일 프로세스다.
- **비용 상한**: 소프트 상한이다. 동시에 시작한 요청 수만큼 넘을 수 있고, 서버리스 함수가 응답 뒤 멈추면 늦게 도착한 사용량이 빠질 수 있다(합계는 하한).
- **지연 측정**: 실제 사이트의 요청 단위 지연은 질문 3개뿐이고 결과 파일로 남기지 않았다. Neon에서의 검색 단계 지연도 따로 재지 않았다.
- **답변 평가**: 101문항 자동 통과 0.84, 채점기 4기준 0.82. 판정 유도는 5/10이다(나머지 중 3문항은 색인에 없는 옛 공고라 원문이 없다). 두 지역 비교는 이 측정 때 첫 지역만 답했다(지역 비교를 더한 뒤 107문항으로 다시 재지 않았다). 사람 검토 20건으로 채점기 일치율을 아직 재지 않았다(검토지 `eval/results/answer-eval-v1-full-v3-human-review-blind.csv`).
- **판정 가드**: 대체 답변 비율의 상한 추정은 약 25%다. 실제 비율은 운영 로그로 재야 하고, 비율이 높으면 LLM 단독으로 바꾸는 것을 검토한다. 현재 기본값의 일반화 수치는 새 held-out 세트로 다시 재야 한다.
- **5년 확장**
  - 수집 manifest에는 이미 공고 1,637건(원공고 1,286, 정정공고 351)이 있다(로컬 `data/raw/applyhome-national/manifest.jsonl`, 저장소에는 올리지 않음).
  - 3-small 512 halfvec으로 5년치 공고 본문을 담으면 약 3,759 MB로 예측한다(`eval/results/storage-shrink-sizing.json`, 표본 적합 기준. 실측 계수(3,977 B/청크)로 다시 내면 이보다 약 20% 작다). halfvec 256으로 줄여도 약 2,879 MB라 Neon Free(1 GB)로는 안 되고, 유료 등급이 필요하다.
  - `deploy/publish`는 옮길 청크가 원격 기존 청크 수 이상이면 HNSW를 적재 뒤에 다시 만드는 경로를 자동으로 탄다.
  - 경쟁률은 이미 2022년부터 서비스에 있다. 지역 지표는 KOSIS 인구·세대·순이동을 쓴다.
