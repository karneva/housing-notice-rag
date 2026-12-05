# 1년치 말뭉치 준비 통계 (2025-12-05 ~ 2026-12-05 미만)

생성: 2026-12-05T01:53:53+00:00 · 파서 8e8078b92af9387f · 청킹 441ea02443bb4410-11295207c4487353 · 임베딩 없음

## 선택

- 공고 329건 / 문서 329건: 원공고 266, 정정공고 63 (정정 대상 없는 정정 반영본 63), 파일 없음 0
- LH청약플러스(청약홈에 공고문 파일 없음): 창 안 33건, 창 밖 0건, 날짜 모름 28건 (전체 61건)
- 목록 스냅숏의 창 안 공고 362건 = PDF 329 + LH 33; 파일도 LH 표시도 없는 공고 0건
- 2025000417(문수데시앙2단지, 모집공고일 2025-09-05)의 깨진 PDF는 창 시작 3개월 전이라 다시 받지 않았다. 수집기는 manifest에 있는 첨부 번호를 건너뛰므로 --notices 2025000417만으로는 다시 받지 않는다(그 manifest 행·PDF를 치운 뒤 --notices로 받아야 한다).
- LH 공고 날짜와 창 안 공고 수는 collect_applyhome.iter_notices로 202512~202612 목록을 읽기 전용으로 받은 스냅숏(37쪽, 1초 간격)으로 맞췄다: data/raw/applyhome-national/list-snapshot-202512-202612.jsonl. 날짜 모름 28건은 이 목록(2025-12-01 이후)에 없으므로 창 밖이다.
- 격리 validation:zero_chunks 1건(applyhome-2026000235-1852153-9)은 글자 층이 없는 스캔본 PDF(23쪽, 1쪽 글자 0개)다. OCR 없이는 적재할 수 없다.
- 격리 store:nul_byte_in_text 3건(applyhome-2026000033-1747196-2, applyhome-2026000388-1954055-3, applyhome-2026000595-2044045-2)은 청크 하나씩 본문에 NUL 문자가 남아 있다. 검증은 통과하지만 PostgreSQL이 행을 거부하므로(DataError) 지금 적재 경로에서는 임베딩을 계산한 뒤 upsert에서 실패한다. 파서나 적재 전에 NUL을 지우면 이 3건(청크 1,645개)도 들어간다.
- 저장 용량: 작업 중에 store.schema가 저장 tsvector 열(search_tokens)을 없애고 SQL 토큰 함수 식 GIN으로 바뀌었다(다른 작업). 저장 tsvector 모양은 바뀌기 전 실행에서, 식 인덱스 모양은 바뀐 스키마로 같은 40,000행 표본을 다시 재서 둘 다 실측이다.

## 처리 결과 (parse → chunk → validate → 정정 박스)

- 처리 329 / 통과 325 / 격리 4
- 격리 이유: {'store:nul_byte_in_text': 3, 'validation:zero_chunks': 1}
- 정정 박스: 찾은 문서 63 ({'correction': 63}), 항목 있는 박스 16, 박스 안 정정일 29, 박스 없는 정정공고 0
- 파싱: 캐시 적중 329, 새로 파싱 0, 오류 {}, 파싱 시간 합 1초

## 청크 (통과 문서 = 적재될 행)

- 청크 165,307개 (공고당 평균 508.6)
- 종류: {'table': 65080, 'text': 100227}; 캡션 머리가 붙은 표 조각 63,945 (별도 caption 종류는 없다)
- 구역: {'body': 164824, 'correction_after': 4, 'correction_before': 3, 'correction_mixed': 418, 'correction_notice': 58} (검색 제외 421)
- 길이(글자): 중앙 374, 평균 396, p90 781, p99 800, 최대 804
- 길이 구간: {'0-99': 38165, '100-199': 23830, '200-399': 22968, '400-599': 24909, '600-799': 49671, '800-999': 5764, '1000-1499': 0, '1500-1999': 0, '>=2000': 0}
- 완전 중복: 같은 공고 안 3,937행 (2.4%), 다른 공고에도 있는 행 73,345 (44.4%), 전체 중복 행 61,084 (37.0%)
- 임베딩할 고유 텍스트(캐시 키 정규화): 104,223

## 토큰·비용·시간

- OpenAI 토큰: 32,359,348 (chars/1.6 estimate (tiktoken not installed)); 8,192 초과 0
- OpenAI 토큰 (실측 보정): 49,012,518 (chars/1.056 (embedding-ledger.json text-embedding-3-small: 1,742,037 billed tokens for the Sejong eval corpus (4,013 texts, 1,839,809 chars) = 1.056 chars/token)); 8,192 초과 0
- bge-m3 토큰: 30,192,530 (BAAI/bge-m3 tokenizer (local cache, special tokens included)); 최대 691
- text-embedding-3-small: $0.6472 (0.02/1M 토큰), 실측 보정 토큰 기준 $0.9803
- 호스팅 bge-m3: 단가 미확인 → 가입할 때 확인 (30,192,530 토큰 x 단가 / 1M)
- 로컬 bge-m3 CPU: 104,223개 / 1.46개/초 = 약 19.83시간 (평균 길이 보정 21.46시간)

## 저장 용량 예측

| 조합 | 출처 | B/청크 (저장 tsvector) | MB | B/청크 (식 인덱스) | MB |
|---|---|---:|---:|---:|---:|
| hashing-256-vector | measured (stored shape from baseline run) | 7,247 | 1,158 | 4,539 | 732 |
| openai-3-small-512-halfvec | measured (stored shape from baseline run) | 7,246 | 1,158 | 4,539 | 732 |
| bge-m3-1024-halfvec | measured (stored shape from baseline run) | 9,936 | 1,582 | 7,669 | 1,225 |

MB = 행 165,307 x B/청크 + 고정분 16MB. 식 인덱스 = 이번 실행에서 저장 tsvector 열이 없는 현재 스키마(SQL 토큰 함수 + 식 GIN)로 잰 값. 저장 tsvector = 앞선 실행(같은 청크·같은 표본 크기)에서 그 열이 있던 스키마로 잰 값.
실측: 로컬 PostgreSQL 임시 스키마에 통과 청크 40,000행(무작위 표본)을 실제 적재 경로로 넣고 HNSW·GIN을 만든 뒤 잰 청크당 바이트 (스키마는 지움, 벡터는 임의 단위 벡터). 표본이 전체보다 작으면 GIN 압축이 덜 되어 조금 크게 나올 수 있다.
