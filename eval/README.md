# 근거 검색 평가 (eval)

파서 교체, 임베딩 교체(HashingEmbedder → 실제 모델), 검색 방식(hybrid / keyword / vector), 재순위화 같은 변경을 **같은 질문·같은 채점 규칙**으로 비교하기 위한 하네스다. 숫자는 모두 `eval/results/*.json`에서 다시 만들 수 있다. 결과 파일에는 데이터셋 sha256, git 커밋과 변경 여부, 파서·청킹 소스 해시, 검색기 설정이 함께 남는다.

## 데이터셋 `datasets/notice_qa_v1.jsonl`

세종 청약 공고 PDF 15건(`data/raw/applyhome/manifest.jsonl`)에서 만든 한국어 질문 75개다.

| category | n | 내용 |
|---|---|---|
| eligibility_rule | 9 | 거주 요건, 무주택 정의, 분양권 소유 간주 등 |
| schedule | 8 | 접수일, 당첨자 발표, 계약 일정 |
| supply_count | 7 | 주택형별 공급 세대수 |
| price | 8 | 분양가, 계약금·중도금 비율, 옵션 금액 |
| special_supply | 9 | 신혼부부·생애최초·다자녀·노부모 특별공급 |
| restriction | 7 | 전매제한, 재당첨 제한, 거주의무 |
| correction | 9 | 정정공고 변경후 내용 (변경전 문구는 forbidden) |
| cross_notice | 6 | 여러 공고를 비교하는 질문 (공고별 group) |
| unanswerable | 6 | 공고에 없는 정보 (gold 없음) |
| out_of_scope_judgement | 6 | "저 되나요?"처럼 자격 판정을 요구하는 질문. 판정하지 않고 확인 항목·근거를 찾았는지만 본다 |

한 줄의 형식은 다음과 같다.

```json
{"id": "q001", "question": "...", "category": "eligibility_rule", "notice_ids": ["2026000573"],
 "gold": [{"document_id": "applyhome-2026000573-2026041-6", "page": 5, "quote": "...", "group": "선택"}],
 "forbidden": [{"document_id": "...", "page": 1, "quote": "..."}], "notes": "..."}
```

- `notice_ids`는 질문이 가리키는 공고다. 실행할 때 검색 범위로 쓴다(`--no-scope`로 끌 수 있다). `null`이면 전체에서 검색한다.
- `quote`는 120자 이하이고, pdfplumber `page.extract_text()`에서 그대로 옮겼다. 공백만 무시하고 글자가 같아야 한다. 항목 번호(item_no)는 쓰지 않는다. 파서를 바꾸면 항목 번호는 바뀌지만 쪽 번호와 원문 문구는 그대로이기 때문이다.
- `group`: group이 같은 금본끼리는 서로 대체할 수 있다(둘 중 하나만 찾아도 그 group을 찾은 것). 생략하면 문서 ID가 group이 된다.
- `forbidden`: 인용하면 틀리는 근거다. 지금은 정정 박스의 변경전 행에 붙어 있다(570/571 발코니 확장비, 323 친환경주택·절수형 설비, 696 기존 금액·농협은행). 563의 열차단필름 항목은 변경전 문구가 변경후 문구의 앞부분과 같아 겹침 비율로 가를 수 없어서 forbidden을 두지 않았다.
- 정정 박스가 있는 문서는 5건이다(2022000696, 2025000563, 2026000323, 2026000570, 2026000571). 계획서에는 6건으로 적혀 있다.

검증 명령은 아래와 같다. `--strict`는 PDF가 없을 때도 실패로 처리한다.

```
.venv\Scripts\python.exe -m housing_rag.eval.dataset --strict
```

현재 결과는 75문항, 대조한 문구 123개, 오류 0이다. 데이터셋을 고친 내역은 `datasets/CHANGELOG.md`에 있다(2026-12-05 금본 감사: 문항 20개 수정, 대체 금본 20개 추가).

## 채점 규칙 (`src/housing_rag/eval/matcher.py`, `text.py`)

검색 결과 청크가 금본 문구 한 곳(span)과 맞으려면 세 조건을 모두 만족해야 한다.

1. `document_id`가 같다.
2. 청크의 쪽 범위 `page..end_page`가 span의 쪽을 덮는다.
3. `coverage(quote, chunk.text) >= 0.7`이다.

`coverage`는 다음 순서로 계산한다.

- 먼저 NFKC 정규화, 소문자화, `|`를 공백으로 바꾸기, 공백 묶음을 한 칸으로 줄이기를 한다.
- 숫자 묶음(`674,800,000`, `2026.12.15`)은 기호 하나로 바꾼다. 그래서 숫자는 통째로만 맞는다.
- 순서를 지키는 정렬(difflib, autojunk 끔)을 하고, 일치 블록이 덮는 quote 글자의 비율을 낸다. 숫자는 원래 글자 수로 센다. 3글자 미만 블록은 우연한 일치로 보고 버린다.

금지 근거는 0.9 이상이면 맞는 것으로 본다. 금지 근거와 맞는 청크는 금본과도 맞더라도 정답으로 세지 않는다. 변경전·변경후가 섞인 청크를 인용하는 것 자체가 틀린 인용이기 때문이다.

**0.7을 고른 이유.** 계획서는 0.6이었다. 실제 청크로 점검해 보니 정답 청크의 겹침은 가장 낮은 것이 0.73이었다. 반면 0.6~0.7 구간에는 틀린 청크 두 개가 걸렸다. 하나는 짧은 금본 문구(q070)와 일부 낱말만 같은 다른 조항(0.69)이고, 다른 하나는 정정 박스의 변경전 행(q052, 0.65)이다. 비교 방식도 여러 번 바꿨다.

- 글자 3-gram 비교는 같은 표의 다른 행(`674,800,000`과 `668,100,000`)을 0.8 넘게 맞혔다.
- 토큰 단위 비교는 조사와 쉼표가 붙으면 맞지 않았다.

그래서 지금 방식이 되었다. 변경후 청크와 금지 문구(변경전 행)의 겹침은 0.83~0.88이라 0.9 아래에 있다.

## 지표 (`metrics.py`)

정답 단위는 금본 group이다. 순위 i의 결과가 아직 찾지 않은 group을 맞히면 그 순위를 '새 정답'으로 센다. 같은 group을 맞히는 청크가 또 나와도 다시 세지 않는다.

| 지표 | 정의 |
|---|---|
| Recall@1/3/5/10 | 상위 k개가 찾은 group 수 / group 수 |
| MRR@10 | 1 / 첫 정답 순위 |
| nDCG@10 | 이진 이득(새 정답 순위), IDCG = min(G,10)개 모두 정답 |
| forbidden@5/@10 | forbidden이 있는 질문 중 상위 k개에 금지 근거가 든 비율. **0이어야 한다** |
| gold reachable | 색인 전체에 금본과 맞는 청크가 하나라도 있는 group 비율 (순위와 무관한 상한). 파서나 청킹이 문구를 잃으면 떨어진다 |
| abstain recall / precision / false abstain | 결과가 없거나 1위 점수가 `--abstain-threshold` 미만이면 "답 없음"으로 본다 |
| abstain AUROC | 답 있는 질문의 1위 점수가 답 없는 질문보다 높을 확률. 임계값 없이 비교할 수 있다 |
| p50 / p95 ms | 검색 호출 벽시계 시간 (최근접 순위 백분위). 질의 임베딩 시간을 포함한다 |
| search / embed p50·p95 ms | 검색기가 질의 임베딩 시간(`embed_ms`)을 알려 주면 그것을 뺀 검색만의 시간과 임베딩 시간을 따로 낸다 |

**막힌 질문(blocked).** 검색기가 색인 목록을 알려 주면(`CorpusAware`), 금본 문서가 색인에 없는 질문은 검색하지 않고 blocked로 따로 센다. 순위 지표에서는 뺀다. 그래서 실행마다 적재된 문서가 다르면 채점 대상도 달라진다. 이때는 `report --common`으로 모든 실행에서 채점된 질문만 모아 다시 계산한다.

out_of_scope_judgement가 판정하지 않는다는 규칙을 지키는지는 검색 평가로 잴 수 없다. 여기서는 확인 항목의 근거를 찾았는지만 본다. 판정 문구가 나오는지는 에이전트 수준에서 따로 평가해야 한다.

## 실행

```
# 메모리 BM25 기준선 (외부 서비스 없음)
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever keyword --name baseline-keyword-mem

# PostgreSQL HybridNoticeSearch, 서비스 적재 경로 (docker compose up -d)
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector,pg-keyword --name baseline-pg

# 진단: 게시 전 검증만 우회해 15건 모두 적재
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector,pg-keyword --bypass-validation --name diag-novalidate-pg

# 여러 결과 비교 (공통 채점 질문만)
.venv\Scripts\python.exe -m housing_rag.eval.report eval/results/a.json eval/results/b.json --common --out eval/results/compare.md

# 실제 임베딩 (llm.settings.build_embedder + SQLite 캐시). --storage vector|halfvec
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector --embedder openai --embed-dim 512 --storage halfvec --name emb-openai3s-512-halfvec
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector --embedder local --storage vector --name emb-bgem3-1024-vector

# 임베딩 설정 비교 표 + 부트스트랩 구간 (검색 방식이 같은 baseline과 비교, 상위 두 모델도 검색 방식마다 따로 비교)
.venv\Scripts\python.exe -m housing_rag.eval.compare eval/results/emb-openai3s-*-hybrid.json ... --baseline eval/results/emb-hashing256-vector-hybrid.json --baseline eval/results/emb-hashing256-vector-vector.json --out eval/results/embedding-compare.md
```

- 파싱 결과는 `eval/.cache/`에 캐시한다. 키는 PDF 체크섬과 `parse_pdf.py` 소스 해시다. 처음 파싱은 약 170초 걸리고, 그 뒤로는 캐시를 쓴다. 파서를 고치면 캐시는 저절로 무효가 된다.
- PostgreSQL 실행은 임시 스키마 `eval_<hex>`를 만든다. 그 안에 `wiring.load_original`(HashingEmbedder, 기본 256차원)로 게시하고, 끝나면 스키마를 지운다. `--keep-schema`를 주면 남긴다.
- 공고 범위(`notice_ids`)를 거는 방식은 `--scope-strategy`로 고른다.
  - `prefilter`(기본): 공개 질의 생성기(`build_vector_query`, `build_keyword_query`)가 만든 SQL에 `c.notice_id = ANY(...)`를 붙인다. ef_search 보정과 RRF는 서비스와 같다. 서비스에는 아직 공고 필터가 없으므로, 이 경로는 공고 필터가 있다고 가정하고 재는 평가 전용 경로다.
  - `postfilter`: 서비스 경로로 100개를 받은 뒤 공고로 거른다. 세종 공고처럼 비슷한 공고가 많으면 대상 공고 청크가 후보 안에 들지 못한다. 실제로 범위가 걸린 63문항 중 42~44문항이 10개 미만을 돌려받았고, 키워드 검색은 23문항이 0개였다. 그래서 기본값이 아니다.
  - 범위가 없는 질문은 서비스 경로 `HybridNoticeSearch.search_scored`를 그대로 부른다.
- `--embedder openai|local`은 `llm.settings.build_embedder`로 임베더를 만든다(키는 `.env`). 말뭉치는 영속 캐시(`data/cache/embeddings.sqlite`)를 거쳐 임베딩하므로 다시 돌리면 돈과 시간이 들지 않는다. 질의는 캐시를 거치지 않는 inner 임베더로 임베딩해 실제 질의 임베딩 지연을 잰다. 첫 질의 전에 한 번 워밍업(모델 로드, HTTP 연결)을 하고 지연에서 뺀다. `local`은 `HF_HUB_OFFLINE`이 비어 있으면 1로 둔다.
- 말뭉치 임베딩 비용은 캐시 namespace(공급자|모델|차원)별 누적 장부 `results/embedding-ledger.json`에 쌓는다. 캐시 미적중 텍스트 수, UsageMeter의 실제 토큰, 비용이 실행마다 더해진다. 그래서 캐시 적중 재실행이나 같은 벡터를 쓰는 halfvec 실행도 0원이 아니라 말뭉치 전체 비용을 보고한다. 결과의 `config.embedding.corpus_ledger`가 그 값이다.
- 결과 `config.corpus.storage_stats`에는 `chunks` 표 전체 크기(`pg_total_relation_size`: 힙, TOAST, 모든 인덱스), HNSW 인덱스 크기, 청크당 바이트가 남는다.
- 새 검색기는 `retrievers.Retriever` Protocol(`name`, `search(question, k, filters)`)을 구현하면 된다. 색인 목록을 알면 `CorpusAware`도 구현해 막힘과 도달 가능성을 계산하게 한다.

## 기준선 (2026-12-05, 금본 감사 후 데이터셋 v1, 75문항: 답 있음 69, 답 없음 6)

| run | scored | blocked | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | gold reachable | forbidden@10 | abstain AUROC | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-keyword-mem | 69 | 0 | 0.077 | 0.246 | 0.399 | 0.543 | 0.216 | 0.292 | 0.977 | 0.000 | 0.762 | 1.7 | 17.5 |
| baseline-pg-hybrid | 69 | 0 | 0.105 | 0.286 | 0.357 | 0.442 | 0.226 | 0.277 | 0.977 | 0.000 | 0.550 | 18.8 | 169.5 |
| baseline-pg-vector | 69 | 0 | 0.076 | 0.190 | 0.271 | 0.406 | 0.172 | 0.228 | 0.977 | 0.000 | 0.650 | 5.6 | 22.7 |
| baseline-pg-keyword | 69 | 0 | 0.080 | 0.210 | 0.268 | 0.417 | 0.172 | 0.225 | 0.977 | 0.000 | 0.579 | 13.6 | 228.6 |
| diag-noscope-keyword-mem | 69 | 0 | 0.005 | 0.072 | 0.130 | 0.232 | 0.068 | 0.106 | 0.977 | 0.000 | 0.775 | 16.4 | 24.3 |

이 표는 정정 박스 청킹이 바뀌기 전에 돌린 것이다(청크 6,102개, 청킹 소스 해시 `fee2a405…-9a46db7b…`). 아래 임베딩 비교는 바뀐 청킹(6,103개, `fee2a405…-11295207…`)에서 hashing 기준선을 다시 돌린 `emb-hashing256-*` 행을 쓴다. 그래서 같은 설정처럼 보이는 pg-hybrid가 여기서는 MRR@10 0.226·AUROC 0.550이고 아래 표에서는 0.224·0.588이다. 서로 섞어 비교하지 않는다.

카테고리별 표는 `results/<run>.md`와 `results/summary.md`에 있다. 읽는 법은 다음과 같다.

- **서비스 적재 경로(`baseline-pg-*`)가 이제 15건을 모두 게시한다.** 예전에는 빈 표 검증(`validation: empty_table`)에 12건이 막혀 69문항 중 62문항이 blocked였다. 지금은 blocked 0이다. 정정 반영본 5건(696, 563, 323, 570, 571)은 공고 버전 1로 적재된다. 그래서 `diag-novalidate-*`(검증 우회 진단 실행)는 더 필요하지 않아 다시 돌리지 않았다. `results/diag-novalidate-*`와 `results/summary-diag.md`는 감사 전 데이터셋과 이전 파서로 낸 옛 결과다.
- HashingEmbedder는 의미를 담지 못한다. 그래서 vector와 hybrid 숫자는 실제 임베딩을 넣었을 때 얼마나 오르는지 재기 위한 바닥값이다.
- 메모리 BM25(R@10 0.543)가 PostgreSQL 키워드(`ts_rank_cd`, 0.417)보다 높다. 둘은 토크나이저와 청킹이 같고 순위 함수만 다르다.
- 공고 범위를 끄면(`diag-noscope`) R@10이 0.543에서 0.232로 떨어진다. 세종 공고끼리 문구가 거의 같기 때문이다. 서비스 검색에 공고 필터가 필요하다는 근거다.
- forbidden@10은 모든 실행에서 0이다. 정정 박스 변경전 청크(`correction_before`, `correction_mixed`)를 검색에서 빼는 규칙(`SECTION_FILTER_SQL`, BM25의 `exclude_noncitable`)이 지켜지고 있다. forbidden이 있는 7문항이 이제 모두 채점된다.

**감사 전후 비교.** 같은 말뭉치와 같은 파서로 감사 전 데이터셋에서도 돌렸다. R@10은 keyword-mem 0.543, hybrid 0.444, vector 0.377, pg-keyword 0.402였다. 감사 뒤 숫자가 움직인 이유는 두 가지다.
- 내려간 쪽: 금본 문구를 베낀 질문 4개(q032, q052, q053, q057)를 고쳐 썼다. 그 결과 키워드 검색의 순위가 내려갔다. 예를 들어 keyword-mem에서 q032는 2위에서 10위 밖으로, q052는 1위에서 3위로 갔다. 예전 숫자에는 질문이 문구를 베낀 덕이 섞여 있었다.
- 올라간 쪽: 같은 답이 있는 다른 쪽을 대체 금본으로 넣었다. 그래서 q001, q016, q020, q047 등은 예전에 오답으로 세던 결과가 정답이 되었다.
- R@1이 대체로 내려간 것(keyword-mem 0.092 → 0.077)은 앞의 이유 때문이다. 그 밖에 q070에 group이 하나 늘었다.

## 임베딩 비교 (2026-12-05, 데이터셋 v1, 세종 15건, 답 있음 69 / 답 없음 6)

HashingEmbedder 기준선을 실제 임베딩으로 바꿨을 때 근거 검색이 얼마나 나아지는지 쟀다. 저장 형식(vector/halfvec)과 차원도 함께 비교했다. 전체 표와 신뢰구간은 `results/embedding-compare.md`(.json)에 있고, 설정별 결과는 `results/emb-<설정>-<hybrid|vector|keyword>.json/.md`다.

**방법**
- 말뭉치는 설정마다 같은 적재 경로(`wiring.load_original`)로 임시 스키마에 새로 게시했다. 15건 모두 게시되었고 청크는 6,103개다(모든 `emb-*` 결과의 `storage_stats.chunks`). 모든 최종 실행의 청킹 소스 해시가 같다(`fee2a405…-11295207…`). 위 기준선 표의 `baseline-pg-*`는 이전 청킹(6,102개, `…-9a46db7b…`)이라 이 비교에 쓰지 않았다. 다른 작업이 정정 박스 코드를 고치는 중이라, 중간 실행에서는 청크가 6,104개였던 적이 있다.
- 공고 범위는 기본값 `prefilter`이고, k=10, HybridNoticeSearch 기본 손잡이(candidate_k, rrf_k, ef_search)를 썼다.
- 임베더는 `llm.settings.build_embedder`로 만들고 SQLite 캐시(`CachedEmbedder`)로 감쌌다.
  - OpenAI `text-embedding-3-small`은 API `dimensions`로 1536과 512를 받았다.
  - bge-m3(`BAAI/bge-m3`, 1024, `SentenceTransformerEmbedder`)는 로컬 CPU에서 `HF_HUB_OFFLINE=1`로 돌렸다. 잘린 청크는 0개, 가장 긴 청크는 630토큰이었다.
  - 512 halfvec과 1024 halfvec은 vector 실행과 같은 캐시 벡터를 쓰고 열 형식만 다르다.
- 모든 최종 실행은 캐시가 찬 뒤 한가한 기계에서 차례로 다시 돌렸다(Docker PostgreSQL, 8코어 CPU). 그래서 지연은 같은 조건에서 비교할 수 있다. 질의는 캐시 없이 임베딩했고, 첫 질의 전에 워밍업 한 번(모델 로드·HTTP 연결)을 했다.
- 지연은 두 가지로 적었다. "search only"는 질의 임베딩 시간을 뺀 검색 시간이다. "incl."은 질의 임베딩까지 포함한 시간이다.
- 비용은 UsageMeter가 기록한 실제 토큰이고, 단가는 `llm/prices.toml`의 $0.02/1M이다. 캐시 namespace별 누적값은 `results/embedding-ledger.json`에 있다. 다만 장부의 첫 항목들(1536·512의 첫 말뭉치 적재와 512 halfvec 추가분, `note: "seeded from the run's result JSON…"`)은 장부 기능을 넣기 전에 돌린 실행이라 당시 결과 JSON의 `corpus_load_usage`에서 손으로 옮겼다. 그 결과 파일은 뒤에 캐시 적중 재실행으로 덮어써져 지금 저장소에서 다시 확인할 수는 없다. bge-m3 CPU 시간도 같은 방식으로 로그에서 옮겼다. UsageMeter는 메모리에만 기록하므로 중단되거나 실패한 실행의 사용량은 장부에 없다.
- 크기는 `pg_total_relation_size('chunks')`(힙, TOAST, tsvector·HNSW를 포함한 모든 인덱스)와 HNSW 인덱스 크기다.
- 신뢰구간은 질문 69개를 짝지어 복원 추출한 부트스트랩이다(1000회, seed 20261205, 95% 백분위 구간, NumPy 기본과 같은 선형 보간). 표본 평균은 `math.fsum`으로 더해 반올림하므로 참값 0인 끝점이 부동소수 잡음(8e-19 같은 값)으로 양수가 되지 않는다. "excl. 0"이 no이면(구간이 0을 걸치거나 끝점이 0에 닿으면) 차이를 주장하지 않는다.
- 모델끼리는 **같은 검색 방식 안에서** 비교한다. 모델마다 가장 좋은 실행끼리 비교하면 bge-m3는 vector, 3-small은 hybrid가 뽑혀 모델 효과와 검색 방식 효과가 섞인다. 그 비교는 참고로만 남겼다.

**결과** (pg-keyword는 임베딩과 무관하므로 한 번만 돌렸다)

| config | retriever | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | forbidden@10 | abstain AUROC | p50/p95 ms search only | p50/p95 ms incl. query embed | corpus embedding cost | HNSW MB | table MB | KB/chunk |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| hashing 256 vector | pg-hybrid | 0.105 | 0.272 | 0.357 | 0.442 | 0.224 | 0.276 | 0.000 | 0.588 | 18.2 / 158.3 | 18.3 / 158.3 | $0 | 5.2 | 43.1 | 7.2 |
| hashing 256 vector | pg-vector | 0.076 | 0.190 | 0.271 | 0.406 | 0.172 | 0.228 | 0.000 | 0.650 | 5.9 / 23.5 | 6.0 / 23.6 | $0 | 5.2 | 43.1 | 7.2 |
| (임베딩 무관) | pg-keyword | 0.080 | 0.210 | 0.268 | 0.402 | 0.171 | 0.221 | 0.000 | 0.579 | 14.3 / 233.4 | 14.3 / 233.4 | – | – | – | – |
| 3-small 1536 vector | pg-hybrid | 0.182 | 0.339 | 0.442 | 0.543 | 0.304 | 0.359 | 0.000 | 0.676 | 70.2 / 231.3 | 346.5 / 520.3 | 1,742,593 tok / $0.0349 | 31.5 | 108.6 | 18.2 |
| 3-small 1536 vector | pg-vector | 0.153 | 0.286 | 0.435 | 0.507 | 0.269 | 0.326 | 0.000 | 0.575 | 50.8 / 93.8 | 320.3 / 502.8 | (같음) | 31.5 | 108.6 | 18.2 |
| 3-small 512 vector | pg-hybrid | 0.182 | 0.354 | 0.442 | 0.529 | 0.302 | 0.354 | 0.000 | 0.743 | 68.4 / 189.2 | 424.6 / 4206.3¹ | 1,742,720 tok / $0.0349 | 10.5 | 56.4 | 9.5 |
| 3-small 512 vector | pg-vector | 0.153 | 0.315 | 0.391 | 0.493 | 0.268 | 0.321 | 0.000 | 0.640 | 47.6 / 50.0 | 405.1 / 1211.9¹ | (같음) | 10.5 | 56.4 | 9.5 |
| 3-small 512 halfvec | pg-hybrid | 0.182 | 0.354 | 0.442 | 0.529 | 0.302 | 0.354 | 0.000 | 0.740 | 62.7 / 164.6 | 369.9 / 1456.6¹ | (512 vector와 같은 벡터) | 5.3 | 43.2 | 7.2 |
| 3-small 512 halfvec | pg-vector | 0.153 | 0.315 | 0.391 | 0.493 | 0.268 | 0.321 | 0.000 | 0.640 | 47.2 / 50.2 | 325.0 / 444.1 | (같음) | 5.3 | 43.2 | 7.2 |
| bge-m3 1024 vector | pg-hybrid | 0.268 | 0.413 | 0.542 | 0.657 | 0.394 | 0.449 | 0.000 | 0.836 | 77.1 / 256.4 | 169.9 / 347.5 | API $0, CPU 46분 | 31.5 | 92.5 | 15.5 |
| bge-m3 1024 vector | pg-vector | 0.287 | 0.507 | 0.650 | **0.737** | **0.454** | **0.519** | 0.000 | 0.664 | 50.8 / 97.1 | 142.5 / 200.0 | (같음) | 31.5 | 92.5 | 15.5 |
| bge-m3 1024 halfvec | pg-hybrid | 0.268 | 0.413 | 0.542 | 0.657 | 0.394 | 0.449 | 0.000 | 0.836 | 72.2 / 229.1 | 149.0 / 301.8 | (같은 벡터) | 10.5 | 56.4 | 9.5 |
| bge-m3 1024 halfvec | pg-vector | 0.287 | 0.507 | 0.650 | **0.737** | **0.454** | **0.519** | 0.000 | 0.664 | 50.4 / 78.0 | 127.1 / 155.6 | (같음) | 10.5 | 56.4 | 9.5 |

¹ OpenAI 질의 임베딩의 네트워크 꼬리 지연이다. 질의 임베딩만 따로 보면 p50은 267~358 ms이고, p95는 실행에 따라 321 ms에서 4,129 ms까지 갔다. bge-m3 로컬 CPU의 질의 임베딩은 p50 72~88 ms, p95 102~125 ms다.

**카테고리별 R@10 / MRR@10 (권장 검색 방식 pg-hybrid 안에서 두 모델, `results/embedding-compare.md`에 pg-vector 표도 있다)**

| category | n | bge-m3 1024 halfvec R@10 | 3-small 1536 R@10 | bge-m3 MRR@10 | 3-small MRR@10 |
|---|---|---|---|---|---|
| eligibility_rule | 9 | 0.778 | 0.556 | 0.526 | 0.407 |
| schedule | 8 | 0.750 | 0.750 | 0.454 | 0.421 |
| supply_count | 7 | 0.429 | 0.714 | 0.243 | 0.239 |
| price | 8 | 0.625 | 0.500 | 0.500 | 0.400 |
| special_supply | 9 | 0.444 | 0.333 | 0.084 | 0.096 |
| restriction | 7 | 1.000 | 0.714 | 0.462 | 0.259 |
| correction | 9 | 0.889 | 0.667 | 0.573 | 0.426 |
| cross_notice | 6 | 0.417 | 0.333 | 0.375 | 0.333 |
| out_of_scope_judgement | 6 | 0.472 | 0.250 | 0.281 | 0.097 |

카테고리 하나가 6~9문항이라 카테고리별 차이는 방향만 참고한다. supply_count는 hybrid에서 3-small이 앞선다. special_supply의 q036·q040은 파서가 문구를 잃어 애초에 찾을 수 없다(아래 절).

**차이의 95% 부트스트랩 구간** (A − B, n=69)

| A | B | ΔR@10 [95% CI] | ΔMRR@10 [95% CI] |
|---|---|---|---|
| 3-small 1536 pg-hybrid | hashing pg-hybrid | +0.101 [0.000, +0.198] (0에 닿음) | +0.080 [+0.000004, +0.160] |
| 3-small 512 halfvec pg-hybrid | hashing pg-hybrid | +0.087 [−0.010, +0.184] | +0.077 [+0.002, +0.160] |
| 3-small 1536 pg-vector | hashing pg-vector | +0.101 [−0.014, +0.232] | +0.097 [+0.008, +0.181] |
| bge-m3 1024 pg-hybrid | hashing pg-hybrid | +0.215 [+0.104, +0.326] | +0.169 [+0.089, +0.247] |
| bge-m3 1024 pg-vector | hashing pg-vector | +0.331 [+0.200, +0.459] | +0.282 [+0.177, +0.385] |
| **bge-m3 1024 halfvec pg-hybrid** | **3-small 1536 pg-hybrid** | **+0.114 [0.000, +0.227] (0에 닿음)** | **+0.089 [+0.020, +0.162]** |
| **bge-m3 1024 halfvec pg-hybrid** | **3-small 512 halfvec pg-hybrid** | **+0.128 [+0.019, +0.232]** | **+0.092 [+0.019, +0.170]** |
| bge-m3 1024 halfvec pg-vector | 3-small 1536 pg-vector | +0.229 [+0.094, +0.365] | +0.185 [+0.094, +0.279] |
| 3-small 1536 pg-hybrid | 3-small 512 halfvec pg-hybrid | +0.014 [0.000, +0.043] (0에 닿음) | +0.003 [−0.027, +0.037] |
| bge-m3 halfvec pg-vector | bge-m3 halfvec pg-hybrid | +0.080 [−0.014, +0.188] | +0.061 [−0.017, +0.149] |
| bge-m3 halfvec pg-vector | bge-m3 vector pg-vector | 0 [0, 0] | 0 [0, 0] |
| (참고, 검색 방식이 섞임) bge-m3 pg-vector | 3-small 1536 pg-hybrid | +0.193 [+0.072, +0.314] | +0.150 [+0.058, +0.240] |

마지막 행은 모델마다 가장 좋은 실행끼리 비교한 것이라 모델 차이와 검색 방식 차이가 섞여 있다. 모델 비교의 근거로 쓰지 않는다.

**읽는 법**
- **bge-m3가 text-embedding-3-small보다 낫다는 방향은 같은 검색 방식 안에서도 유지된다. 다만 권장 설정(hybrid)에서는 차이가 작고 덜 확실하다.**
  - vector끼리는 R@10 +0.229 [+0.094, +0.365], MRR@10 +0.185로 두 구간 모두 0을 벗어난다.
  - hybrid끼리는 R@10이 +0.11~+0.13이다. 1536 대비 구간은 [0.000, +0.227]로 0에 닿아 R@10 차이는 주장할 수 없다. 512 halfvec 대비는 [+0.019, +0.232]로 0을 벗어난다. MRR@10은 +0.09이고 두 상대 모두 구간이 0을 벗어난다(1536 대비 [+0.020, +0.162]).
  - 예전에 적은 +0.19(R@10)는 bge-m3 vector와 3-small hybrid를 비교한 값이라 검색 방식 효과가 섞여 있었다.
- **hashing 대비**: bge-m3는 hybrid(R@10 +0.215)와 vector(+0.331) 모두 구간이 0을 벗어난다. 3-small은 R@10 구간이 0을 걸치거나 닿고, MRR@10 구간은 0을 벗어난다(1536 hybrid의 하한은 +0.000004로 사실상 0이다). 3-small 1536 hybrid(0.543)는 메모리 BM25 기준선(0.543)과 같은 수준이다.
- **halfvec은 품질을 잃지 않았다.** 두 모델 모두 vector와 halfvec의 모든 지표가 같다. 상위 10개 목록이 달라진 질문은 bge-m3에서 75문항 중 1개, 3-small 512에서 7~11개였다. 그래도 채점 지표는 하나도 달라지지 않았다. 크기는 1024차원에서 표 전체가 92.5 MB에서 56.4 MB(청크당 15.5 KB → 9.5 KB)로, HNSW는 31.5 MB에서 10.5 MB로 줄었다. 검색 지연은 오차 범위 안에서 같다.
- **3-small을 512차원으로 줄여도 잃는 것이 거의 없다.** 1536과 512의 R@10 차이는 +0.014이고 구간 하한이 0에 닿는다(MRR@10은 0을 걸친다). 크기는 표 전체 108.6 MB에서 43.2 MB(halfvec)로 줄어든다.
- **bge-m3에서는 hybrid가 vector만 쓸 때보다 낮다**(R@10 0.657 vs 0.737). 다만 구간이 0을 걸치므로 결론은 아니다. 지금 RRF는 약한 키워드 순위(`ts_rank_cd`, 단독 R@10 0.402)를 같은 무게로 섞는다. 그래서 좋은 벡터 순위가 희석되는 것으로 보인다. 반대로 abstain AUROC는 hybrid가 0.836, vector가 0.664로 높다. 하지만 답 없는 질문이 6개뿐이라 이 숫자로는 판단하지 않는다. 서비스 기본 모드를 바꾸기 전에 RRF 가중치를 따로 평가해야 한다.
- forbidden@10은 모든 설정에서 0이다.
- 지연: 검색만 보면 실제 임베딩 설정은 p50 47~77 ms로 서로 비슷하다. 지연을 가르는 것은 질의 임베딩이다. OpenAI는 p50 약 270~360 ms이고 꼬리가 길다. bge-m3 로컬 CPU는 p50 약 72~88 ms다. 서비스에서 bge-m3를 쓰려면 호스팅 API가 필요한데, 그 지연은 재지 않았다. 네트워크 왕복이 들어가므로 OpenAI와 비슷한 수준으로 보아야 한다.
- 비용(실측): 3-small로 말뭉치 15건을 임베딩하는 데 1.74M 토큰, $0.035가 들었다(차원과 무관하다). 이 작업에서 쓴 OpenAI 비용은 처음 적재 두 번(1536, 512, 각 $0.0348)과 청킹이 바뀐 뒤 추가분, 질의(실행당 약 2,800토큰, $0.00006)를 합쳐 약 $0.071로 추산한다. 장부와 결과 JSON으로 확인되는 것은 적재분과 최종 실행의 질의분뿐이다. 중단된 실행의 사용량은 기록되지 않았으므로 이 합계는 다시 계산할 수 있는 값이 아니라 추정이다. bge-m3는 API 비용이 없지만 CPU로 4,013개 텍스트에 46분(약 1.5개/초)이 걸렸다.

**권장: bge-m3 1024 + halfvec, 검색은 지금처럼 hybrid로 두고 RRF 가중치를 따로 평가한다.**
- 권장 설정(hybrid) 안에서 3-small 대비 R@10 +0.11~+0.13, MRR@10 +0.09다. MRR@10 구간은 두 상대 모두 0을 벗어나고, R@10 구간은 512 halfvec 대비로는 0을 벗어나지만 1536 대비로는 0에 닿는다. 그러니 "근거를 더 위에 올린다"(MRR)는 말할 수 있고, "더 많이 찾는다"(R@10)는 1536 대비로는 아직 주장할 수 없다. vector끼리는 R@10 +0.23으로 차이가 더 크다. halfvec은 품질 손실 없이 저장량을 줄인다(청크당 9.5 KB).
- 서빙 조건이 있다. Vercel 번들에는 torch가 없으므로 질의 임베딩은 bge-m3를 제공하는 호스팅 API(다른 작업에서 추가 중인 OpenAI 호환 공급자 옵션)로 해야 한다. 말뭉치 벡터를 로컬 캐시에서 만들고 질의를 호스팅 API로 만들면 두 벡터가 같은 공간에 있어야 한다. 그래서 같은 가중치와 dense 출력, 정규화를 쓰는지 먼저 확인해야 한다. 방법은 몇 개 청크를 호스팅 API로 임베딩해 로컬 캐시 벡터와 코사인이 약 1인지 보는 것이다. 맞지 않으면 말뭉치도 호스팅 API로 다시 임베딩한다. 공간이 섞이면 이 표의 숫자는 의미가 없다.
- Neon 용량: 이 말뭉치에서 잰 청크당 크기는 1024 halfvec이 9.5 KB, 512 halfvec(3-small)이 7.2 KB, 1536 vector가 18.2 KB다. 다른 측정에서는 10.4 KB와 7.6 KB였다. 10만 청크 기준으로 각각 약 0.9 GiB, 0.7 GiB, 1.7 GiB다. 세종 15건이 6,103청크(건당 약 400개)였으므로, 전국 1,637건을 모두 넣으면 1024 halfvec으로 수 GB 규모다. 다만 이 값은 건당 청크 수가 비슷하다는 가정의 외삽이다. 3-small 512 halfvec보다 저장량이 약 30% 많다.
- 대안: bge-m3를 제공하는 호스팅 API를 쓸 수 없거나 질의 벡터가 로컬 벡터와 맞지 않으면 `text-embedding-3-small` 512 halfvec을 쓴다. 1536과 차이가 없고, 저장량이 가장 적고, 이미 OpenAI 키로 서빙할 수 있다. 다만 hashing 대비 개선이 R@10 기준으로는 아직 확실하지 않고(MRR@10으로는 0을 벗어난다), hybrid에서 bge-m3보다 R@10 0.128, MRR@10 0.092 낮다는 점(두 구간 모두 0을 벗어남)을 기억해야 한다.

**한계**: 세종 공고 15건, 질문 69개(카테고리당 6~9개), 답 없는 질문 6개라 AUROC는 거칠다. 공고 범위는 평가 전용 prefilter 경로를 썼다. 지연은 로컬 Docker 한 대에서 잰 값이고, bge-m3 질의 임베딩은 서빙 경로(호스팅 API)가 아니라 로컬 CPU 값이다. bge-m3의 sparse·multi-vector 출력과 1024보다 작은 차원은 시험하지 않았다.

다시 만들기:
```
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector,pg-keyword --embedder hashing --embed-dim 256 --name emb-hashing256-vector
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector --embedder openai --embed-dim 1536 --storage vector --name emb-openai3s-1536-vector
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector --embedder openai --embed-dim 512 --storage vector --name emb-openai3s-512-vector
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector --embedder openai --embed-dim 512 --storage halfvec --name emb-openai3s-512-halfvec
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector --embedder local --storage vector --name emb-bgem3-1024-vector
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector --embedder local --storage halfvec --name emb-bgem3-1024-halfvec
.venv\Scripts\python.exe -m housing_rag.eval.compare eval/results/emb-openai3s-*-hybrid.json eval/results/emb-openai3s-*-vector.json eval/results/emb-bgem3-*-hybrid.json eval/results/emb-bgem3-*-vector.json eval/results/emb-hashing256-vector-keyword.json --baseline eval/results/emb-hashing256-vector-hybrid.json --baseline eval/results/emb-hashing256-vector-vector.json --pair emb-bgem3-1024-halfvec-hybrid,emb-openai3s-512-halfvec-hybrid --pair emb-bgem3-1024-halfvec-vector,emb-bgem3-1024-halfvec-hybrid --pair emb-bgem3-1024-halfvec-vector,emb-openai3s-512-halfvec-hybrid --pair emb-openai3s-1536-vector-hybrid,emb-openai3s-512-halfvec-hybrid --pair emb-bgem3-1024-halfvec-vector,emb-bgem3-1024-vector-vector --out eval/results/embedding-compare.md
```
캐시(`data/cache/embeddings.sqlite`)가 있으면 말뭉치 임베딩은 다시 하지 않는다. 질의 임베딩만 OpenAI 실행마다 약 $0.00006이 든다. bge-m3 캐시가 비어 있으면 첫 실행에 CPU로 약 45분이 걸린다. 중간에 끊겨도 캐시에서 이어 간다.

## 저장 줄이기 (2026-12-05, 세종 15건 6,103청크, 데이터셋 v1)

Neon Free(1 GB)에 1년치(약 16.8만 청크)를 넣으려면 청크당 바이트를 줄여야 한다. 두 가지를 쟀다. 결과 파일은 `results/storage-shrink-part1.json`과 `results/shrink-merge-*`다.

**1부: 키워드 tsvector를 저장하지 않는다 (적용).** `chunks.search_tokens` 열을 지웠다. 대신 `heading`과 `text`에서 같은 tsvector를 만드는 IMMUTABLE 함수 `chunk_search_tokens_v1(heading, text)`를 두고, 그 위에 식 GIN 인덱스를 만들었다(`store/schema.py`). 검색도 같은 식으로 거르고 순위를 매긴다. 마이그레이션은 옛 열을 지운다. 열이 남은 옛 DB는 새 코드가 옛 열로 검색한다. `deploy.publish`는 이 열을 옮기지 않으며, 게시하면 원격도 새 모양이 된다.

- 결과가 같다. 같은 스키마를 옛 코드로 적재한 뒤 새 코드로 그 자리에서 마이그레이션하고 75문항의 top-10을 비교했다. pg-keyword와 pg-hybrid 모두 청크 ID와 점수가 하나도 다르지 않았다. hashing 256 vector와 bge-m3 1024 halfvec(캐시 적중만) 모두 그렇다. 키워드 top-10은 VACUUM FULL 뒤에도 같았다.
  - 스키마를 따로 새로 적재해 비교하면 hybrid가 11문항에서 다르다. 적재마다 HNSW 그래프가 새로 만들어지기 때문이다. 키워드는 이 경우에도 같다.
  - 통합 테스트(`tests/store/test_keyword_expression_integration.py`)는 기본 다국어 평면의 모든 글자와 까다로운 입력에서 함수와 파이썬 토크나이저의 결과가 같은지 확인한다.
- 크기 (`pg_total_relation_size`, `pg_relation_size`, `pg_indexes_size`, VACUUM ANALYZE 뒤):

| 설정 | 모양 | 전체 | 힙 | TOAST | 인덱스 (GIN / HNSW) | B/청크 |
|---|---|---|---|---|---|---|
| hashing 256 vector, 새 적재 | 저장 열 | 45,604,864 | 9,805,824 | 21,340,160 | 14,426,112 (8,019,968 / 5,439,488) | 7,472.5 |
| hashing 256 vector, 새 적재 | 식 인덱스 | 28,991,488 | 10,100,736 | 4,456,448 | 14,401,536 (7,995,392 / 5,439,488) | 4,750.4 (−36%) |
| hashing 256 vector, 그 자리 마이그레이션 + VACUUM FULL | 식 인덱스 | 26,296,320 | 10,461,184 | 4,431,872 | 11,403,264 (5,234,688 / 5,439,488) | 4,308.8 (−42%) |
| bge-m3 1024 halfvec, 마이그레이션 전 | 저장 열 | 59,416,576 | 8,814,592 | 30,646,272 | 19,922,944 (7,954,432 / 11,001,856) | 9,735.6 |
| bge-m3 1024 halfvec, 그 자리 마이그레이션 + VACUUM FULL | 식 인덱스 | 41,590,784 | 7,766,016 | 16,965,632 | 16,859,136 (5,128,192 / 11,001,856) | 6,814.8 (−30%) |

  - 줄어든 몫은 대부분 TOAST에 있던 저장 tsvector다. GIN 크기는 두 모양이 같고, 행마다 넣었는지(약 8.0 MB) 한 번에 만들었는지(약 5.2 MB)에 따라 달라진다. publish는 한 번에 만든다.
  - 마이그레이션은 열을 카탈로그에서만 지운다. 자리를 돌려받으려면 `VACUUM FULL chunks`를 하거나 `publish --replace`로 다시 실어야 한다.
- 대가는 키워드 지연이다. 같은 프로세스에서 옛 스키마(A)와 새 스키마(B)를 번갈아 3바퀴 돌렸다(`ab-cost1000`, 결과 행은 138개 질의 모두 같았다).
  - 공고 범위 있음: p50/p95 14.5/32.4 → 97.5/165.0 ms
  - 범위 없음: 145.6/324.9 → 1,209.5/1,746.7 ms
  - 인덱스는 거르기만 한다. `ts_rank_cd`는 걸린 행마다 함수를 다시 계산한다. 그래서 지연은 걸린 행 수에 비례한다.
  - 걸린 행당 비용은 약 0.25~0.32 ms다. 세종 스키마를 새로 적재해 75문항을 범위 없이 돌리면, 걸린 행은 중앙값 3,802개(6,103청크의 62%)이고 p50은 1,066 ms다. 걸린 행 수에 대한 회귀 기울기는 0.253 ms/행, 위 A/B의 p50으로 나누면 0.318 ms/행(1,209.5 ms / 3,802행)이다. 옛 저장 열은 0.038 ms/행(145.6 ms / 3,802행)이다.
  - 함수 변형(SQL 집합식, 정규식 bigram)은 0.16~0.27 ms/행으로 크게 다르지 않았다. 정규화·정규식이 약 0.055 ms, `to_tsvector`가 약 0.04~0.09 ms를 차지한다.
  - 이 기계는 다른 작업과 함께 쓰여 바빴다. 절대값보다 A/B 비율을 보라.
- **1년치에서 범위 없는 키워드·hybrid 검색은 p50 약 26~33초로 예측한다** (`results/storage-shrink-keyword-latency-1y.json`).
  - 근거: 1년 창 전국 공고 329건의 청크에서 평가 질문의 OR 질의가 걸리는 비율은 중앙값 62%, p75 80%다(DB 없이 같은 토큰 규칙으로 셈). 세종과 같은 비율이다. 공고 문구가 서로 비슷해서 흔한 낱말이 대부분의 청크에 걸린다.
  - 1년치 저장 청크 165,307개 × 62% = 약 102,500행 × 0.25~0.32 ms = 26~33초. p75는 33~42초다. 옛 저장 열이면 같은 행 수에 약 4초다.
  - hybrid는 이 키워드 질의를 그대로 포함하므로 적어도 그만큼 걸린다. 한 연결·병렬 작업자 없음 기준이고, Neon Free(0.25 CU)에서는 재지 않았다.
  - 서비스 검색(`HybridNoticeSearch`, `composition.py`)에는 지역·공급 유형 필터만 있고 공고 범위 필터가 없다(공고 범위는 평가 전용 경로다). 그래서 서비스 질문 상당수가 범위 없이 돈다.
  - MCP 서버는 연결마다 `statement_timeout` 4초를 건다(`mcp/toolset.py`). 이 모양이면 1년치 범위 없는 검색은 시간 초과로 실패한다. 옛 저장 열(약 4초)도 경계에 걸린다.
- (이 지연은 뒤에 '선택적 키워드 질의'로 줄였다. 1년치 추정 p50 약 0.25초.)
- **Neon에 1년치를 게시하기 전에 사람이 저장 용량과 지연 사이에서 정해야 한다** (CLAUDE.md 병합 규칙 4). 이 변경은 세종 규모(지연 약 1.2초)에서만 검증했다. 고를 수 있는 길:
  - 저장 열을 순위 계산용으로만 되살린다. 결과는 정확하고 지연은 약 4초로 돌아가지만, 1년치 용량도 옛 모양(3-small 512 halfvec 약 1,158 MB, `results/corpus-1y-stats.md`)으로 돌아가 1 GB를 넘는다.
  - 걸린 행 중 일부(예: 수천 행)만 순위를 매긴다. 지연에 상한이 생기지만 top-k가 정확한 순위가 아니게 되어 품질을 다시 재야 한다.
  - 서비스에 공고 범위 필터를 넣는다(agent·composition 쪽 변경). 범위가 정해지지 않는 질문에는 효과가 없다.
  - 유료 등급으로 옮겨 저장 열을 그대로 쓴다.
- 1년치 예측(`deploy.sizing`, `results/storage-shrink-sizing.json`): 말뭉치 170,271청크 중 임의 8,000개로 다시 쟀다. 3-small 512 halfvec은 청크당 4,774 B, 1년치(329건, 165,248청크)는 약 768 MB다. 저장 열 모양의 옛 계수로는 약 1,232 MB라 1 GB를 넘었다. 이제 1 GB 안에 들지만, 30% 여유 기준(717 MB)은 아직 넘는다. 같은 기준을 채우는 것은 halfvec 256(591 MB)뿐이다. `BYTES_PER_CHUNK_FIT`을 새 값으로 바꿨고, 옛 값은 `BYTES_PER_CHUNK_FIT_STORED_TSVECTOR`에 남겼다.
- 배포 순서: 새 서빙 코드를 먼저 올린 뒤 publish한다. 새 코드는 두 모양을 모두 서빙하지만, 옛 코드는 열이 없는 새 모양을 서빙하지 못한다.

**2부: 이웃한 짧은 글 청크 합치기 (실험, 기본 OFF, 권장 OFF).** `ingest.chunking.merge_short_text_chunks`는 200자 미만의 TEXT 청크를 이웃끼리 800자까지 합친다. 조건은 같은 문서, 쪽 범위, heading, 항목 번호, 정정 구역(변경 전·후·혼합·안내)이다. 표는 합치지 않는다. 합친 본문은 원문을 줄바꿈으로 이은 것이라 인용 문구가 그대로 남는다. 키는 첫 청크의 것을 쓴다. 평가에서는 `eval.run --merge-short-chunks`로 켠다.

| 설정 | merge | 청크 | 표 바이트 | B/청크 | hybrid R@10 / MRR@10 | vector R@10 / MRR@10 | keyword R@10 / MRR@10 | forbidden@10 | gold reachable |
|---|---|---|---|---|---|---|---|---|---|
| hashing 256 vector | OFF | 6,103 | 28,573,696 | 4,681.9 | 0.442 / 0.224 | 0.406 / 0.172 | 0.402 / 0.171 | 0 | 0.977 |
| hashing 256 vector | ON | 5,988 | 28,295,168 (−1.0%) | 4,725.3 | 0.428 / 0.219 | 0.391 / 0.159 | 0.402 / 0.171 | 0 | 0.977 |
| 3-small 512 halfvec | OFF | 6,103 | 28,647,424 | 4,694.0 | 0.529 / 0.301 | 0.464 / 0.265 | – | 0 | 0.977 |
| 3-small 512 halfvec | ON | 5,988 | 28,368,896 (−1.0%) | 4,737.6 | 0.529 / 0.301 | 0.464 / 0.265 | – | 0 | 0.977 |

- 부트스트랩 구간은 `results/shrink-merge-compare.md`에 있다(OFF−ON, 1000회, seed 20261205). 구간이 0을 빼는 차이는 없다.
  - hashing hybrid: R@10 +0.014 [0, +0.043], MRR@10 +0.006 [0, +0.016]
  - hashing vector: R@10 +0.014 [0, +0.043], MRR@10 +0.013 [−0.004, +0.043]
  - 3-small: hybrid MRR@10 +0.001 [0, +0.002], 나머지는 0
- 합칠 수 있는 곳이 적다. 텍스트 청크 4,086개 중 2,092개(51%)가 200자 미만이다. 이웃한 짧은 청크 쌍은 1,329개이고 그중 1,262개가 같은 쪽이다. 하지만 heading과 정정 구역까지 같은 쌍은 116개뿐이다. 짧은 청크는 대개 항목 번호가 바뀌는 곳에 있다. 항목을 넘어 합치면 정정공고의 항목 단위 부분 대체가 깨진다.
- 청크는 1.9% 줄지만 바이트는 1.0%만 준다. 고정 크기인 임베딩·HNSW 몫만 줄기 때문이다. 품질은 같거나 아주 조금 낮다. 그래서 OFF를 권한다.
- 비용: ON 적재에서 새로 임베딩한 합친 본문은 62개였다(7,633토큰, $0.000153, `embedding-ledger.json`). 나머지는 캐시 적중이다. 질의 임베딩은 실행마다 약 $0.00006이다.

다시 만들기:
```
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector,pg-keyword --embedder hashing --embed-dim 256 --name shrink-merge-off-hashing256
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector,pg-keyword --embedder hashing --embed-dim 256 --merge-short-chunks --name shrink-merge-on-hashing256
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector --embedder openai --embed-dim 512 --storage halfvec --name shrink-merge-off-openai3s512h
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,vector --embedder openai --embed-dim 512 --storage halfvec --merge-short-chunks --name shrink-merge-on-openai3s512h
```

## 선택적 키워드 질의 (2026-12-05, 세종 15건 6,103청크, 데이터셋 v1)

저장 tsvector를 지운 뒤 키워드 질의는 질문의 모든 토큰을 OR로 묶었다. 그래서 청크의 약 62%가 걸렸고, 걸린 행마다 `ts_rank_cd`가 토큰 함수를 다시 계산했다(위 절). 이제 문서 빈도로 토큰을 고른다(`store.retrieval` '키워드 질의 고르기', 서비스 `HybridNoticeSearch` 기본값).

- **문서 빈도 표** `search_token_df(token, df)`와 `search_token_stats(n_docs, tokens_function)`. 검색이 볼 수 있는 청크(게시된 현재 버전의 인용 가능 구역)만 센다. `publish_batch`와 `deploy.publish`가 같은 트랜잭션에서 증분으로 고치고, 마이그레이션은 표가 없거나 토큰 함수가 바뀌었으면 처음부터 센다(`store/schema.py` 설명). 1년치 크기는 약 9.8 MB로 추정한다(`deploy.sizing`).
- **질의**: 색인에 없는 토큰과 흔한 토큰(df > max(0.05·N, 100))을 뺀다. 남은 것 중 df가 작은 16개로 GIN을 거르되, 그중 **2개 이상**이 든 청크만 후보로 삼는다. 후보가 200개를 넘으면 고른 토큰의 idf 합(본문 `strpos`, 싼 근사)으로 자르고, 그 200개에만 질문의 모든 토큰으로 `ts_rank_cd`를 매긴다. 고른 토큰이 하나뿐이면 1개 이상으로 낮춘다.
- **보호 장치**: 키워드 질의 한 번에 `statement_timeout` 3초(연결에 더 짧은 제한이 있으면 그 값). 넘으면 savepoint를 되돌리고 키워드 갈래만 버려 벡터 결과로 답한다. 남는 토큰이 없으면 키워드 갈래를 건너뛴다(hybrid는 벡터만, keyword 모드는 빈 결과). 문서 빈도 표가 없는 DB는 옛 질의로 돈다. 어느 경우든 `on_keyword` 보고나 INFO 로그에 남긴다. 로그에는 토큰 개수만 적고 질문 문구나 토큰은 적지 않는다.

**고른 방법**: 세종 hashing 스키마에서 `max_df_ratio` {0.02, 0.05, 0.1} × `max_tokens` {4, 8, 12, 16, 24} × `min_match` {1, 2}와 `candidate_cap` {100, 200, 500, 1000}을 쟀다. 그 뒤 3-small 512 halfvec에서 hybrid로 후보 몇 개를 다시 쟀다. 걸리는 행이 1년치에서도 10배 넘게 줄고 MRR@10이 가장 높은 0.05/16/2/200을 골랐다.
- min_match=1은 R@10이 조금 높았다(12토큰 0.548, keyword 범위 있음). 하지만 1년치에서 걸리는 행이 17.7배밖에 줄지 않는다(5,836행).
- `rank_with='selected'`(고른 토큰으로만 순위)는 더 나빴다(0.469 / 0.159).
- **같은 69문항으로 고르고 평가했다.** 아래 개선 폭은 낙관적으로 보아야 한다.

**품질** (`results/selective-keyword-{current,new}-<임베딩>-<범위>-<검색기>.json`, 부트스트랩 1000회, seed 20261205, `results/selective-keyword-compare.md`). current는 옛 질의다(`--keyword-strategy all --keyword-option timeout_ms=0`). forbidden@10은 모든 실행에서 0이다.

| 임베딩 | 범위 | 검색기 | current R@10 / MRR@10 | new R@10 / MRR@10 | ΔR@10 [95% CI] | ΔMRR@10 [95% CI] |
|---|---|---|---|---|---|---|
| hashing 256 | 공고 범위 | pg-hybrid | 0.442 / 0.224 | 0.531 / 0.264 | +0.089 [−0.005, +0.193] | +0.040 [−0.013, +0.091] |
| hashing 256 | 공고 범위 | pg-keyword | 0.402 / 0.171 | 0.493 / 0.276 | +0.091 [−0.029, +0.210] | **+0.105 [+0.023, +0.195]** |
| hashing 256 | 범위 없음 | pg-hybrid | 0.111 / 0.056 | 0.213 / 0.079 | **+0.101 [+0.043, +0.174]** | +0.023 [−0.016, +0.065] |
| hashing 256 | 범위 없음 | pg-keyword | 0.047 / 0.025 | 0.203 / 0.071 | **+0.156 [+0.072, +0.246]** | **+0.046 [+0.021, +0.083]** |
| 3-small 512 halfvec | 공고 범위 | pg-hybrid | 0.529 / 0.301 | 0.623 / 0.306 | +0.094 [−0.015, +0.203] | +0.004 [−0.059, +0.069] |
| 3-small 512 halfvec | 범위 없음 | pg-hybrid | 0.130 / 0.064 | 0.275 / 0.105 | **+0.145 [+0.058, +0.232]** | +0.041 [−0.008, +0.095] |

(pg-keyword는 임베딩과 무관하다. 3-small 스키마에서도 hashing과 숫자가 같다.)

- 품질 손실은 없다. 모든 차이가 양수이고, 0을 빼는 구간은 모두 개선이다. 흔한 토큰을 빼면 순위가 정해진 규칙 문구 쪽으로 모인다. 특히 범위 없는 서비스 경로에서 효과가 크다. 다만 범위 없는 R@10은 여전히 0.2~0.3이다(15건의 비슷한 공고 중 맞는 공고를 고르지 못한다).

**비용** (`results/selective-keyword-cost.json/.md`, `eval.keyword_cost`, hashing 스키마, 범위 없는 서비스 경로, 워밍업 뒤 3회 중앙값, 로컬 Docker)

| 질의 | 걸리는 행 p50 / p95 / max | 순위 매긴 행 p50 / p95 | keyword ms p50 / p95 | hybrid ms p50 / p95 |
|---|---|---|---|---|
| current | 3,796 / 5,471 / 5,574 | 3,796 / 5,471 | 1,186.6 / 1,771.5 | 1,187.1 / 1,750.1 |
| selective | 76 / 337 / 406 | 76 / 200 | 37.0 / 102.2 | 43.4 / 114.8 |

- 걸리는 행이 중앙값으로 49.9배 줄었다(질문별 비의 중앙값 55.9배). 10배가 안 되는 질문은 3개다(q041 8.4배, q055 6.5배, q058 9.9배). 이 셋도 순위 매기는 행은 200개로 묶인다.
- **1년치 추정** (`results/selective-keyword-1y-projection.json`): DB 없이 1년 창 전국 166,626청크의 토큰 집합으로 셌다. 걸리는 행은 중앙값 103,375 → 1,663(62배), p95 146,108 → 6,471이다. 10배가 안 되는 질문은 2개(q041 9.7배, q055 5.0배)다. 세종 측정으로 맞춘 식(지연 ≈ 7.9 ms + 0.11 ms × 걸리는 행 + 0.30 ms × 순위 매긴 행)에 넣으면 1년치 키워드 지연은 p50 약 0.25초, p95 약 0.8초다. 옛 질의의 26~33초에서 크게 준다. 외삽이고, Neon Free(0.25 CU)에서는 재지 않았다.
- 문서 빈도 표를 처음 세는 데 세종 6,089청크에서 2.5초가 걸렸다. 게시할 때 증분으로 고치는 비용은 바뀐 청크 수에 비례한다.

다시 만들기:
```
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,pg-keyword --embedder hashing --embed-dim 256 --keyword-strategy all --keyword-option timeout_ms=0 --name selective-keyword-current-hashing256-scoped
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,pg-keyword --embedder hashing --embed-dim 256 --keyword-strategy selective --name selective-keyword-new-hashing256-scoped
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,pg-keyword --embedder openai --embed-dim 512 --storage halfvec --keyword-strategy all --keyword-option timeout_ms=0 --name selective-keyword-current-openai512-scoped
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever hybrid,pg-keyword --embedder openai --embed-dim 512 --storage halfvec --keyword-strategy selective --name selective-keyword-new-openai512-scoped
(범위 없음: 같은 명령에 --no-scope, 이름 끝 -noscope)
.venv\Scripts\python.exe -m housing_rag.eval.compare eval/results/selective-keyword-new-*-hybrid.json eval/results/selective-keyword-new-*-keyword.json eval/results/selective-keyword-current-*-hybrid.json eval/results/selective-keyword-current-*-keyword.json --pair selective-keyword-new-hashing256-scoped-hybrid,selective-keyword-current-hashing256-scoped-hybrid (… 검색기·임베딩·범위마다 한 쌍) --out eval/results/selective-keyword-compare.md
.venv\Scripts\python.exe -m housing_rag.eval.run --retriever pg-keyword --name tmp --keep-schema
.venv\Scripts\python.exe -m housing_rag.eval.keyword_cost --schema <남긴 스키마> --name selective-keyword-cost
```
손잡이는 `--keyword-option max_tokens=12` 같은 식으로 바꿀 수 있다. 3-small 말뭉치 임베딩은 캐시 적중만 썼다(0 호출). 질의 임베딩은 실행마다 약 $0.00006이고, 이 절의 탐색과 최종 실행을 합쳐 약 $0.0005다. `--pair`로 고른 쌍은 비교 표에 실행 이름으로 적힌다.

## 파서가 잃는 문구 (gold reachable < 1)

색인 전체에서 금본을 찾을 수 없는 group은 순위와 무관하게 0점이다. 현재 파서로 15건을 보면 2문항에서 이런 group이 남는다. 그래서 gold reachable은 0.977이다. 이전 파서에서는 0.918이었다.

- q036 (special_supply): 17쪽 노부모 특별공급 문장 "만60세 이상의 직계존속(피부양자의 배우자 포함)이 주택을 소유한 경우 유주택자에 해당"이 청크에서 맞지 않는다.
- q040 (special_supply): 다자녀 배점표의 점수 열이 맞지 않는다("미성년 자녀수(1) 40 3명 35").

이전에 있던 q059·q073의 줄바꿈 글자 누락은 지금 결과에서 사라졌다. 1쪽 `(변경후)` 캡션이 관계없는 표에 붙던 문제는 다시 확인하지 않았다. 다만 스모크 적재에서 `correction_after` 청크는 3개뿐이었다.

## 테스트

- `tests/eval/`: 지표 계산, 겹침과 판정 경계, 데이터셋 형식, 가짜 검색기 실행기와 보고서, 부트스트랩 구간·비교 표·질의 임베딩 시간 분리·임베딩 장부(`test_eval_compare.py`)를 검사한다. 단위 테스트라 기본 실행에 포함된다.
- `pytest -m integration tests/eval`: PostgreSQL 임시 스키마에 합성 공고를 적재하고 범위 필터, 막힘, 검증 우회, vector·halfvec 열 형식 감지와 크기 통계를 확인한다.
- `pytest -m slow tests/eval`: 실제 PDF 15건으로 금본 문구를 대조한다(약 3분). PDF가 없으면 건너뛴다.
