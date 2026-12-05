# 답변 품질 평가 smoke

- 생성 2026-12-05T12:26:26+00:00 · 커밋 4420e89d96 (dirty) · 데이터셋 `eval/datasets/answer_eval_v1.jsonl` sha256 76fd4c01e8ce
- 기준일 2026-12-05 (고정: OpenAIExtractor, RuleBasedExtractor, RuleBasedExtractor, PostgresCompetitionTool) · 추출 gpt-6.2-sol · 답변 gpt-6.2-sol · 채점기 gpt-6.2-sol
- 질문 6개, 채점 6개, 오류 0개, 비용 상한으로 건너뜀 0개 · 동시 실행 2
- 주의: 채점기 모델이 답변 모델과 같다: 자기 선호(self-preference)로 채점기 통과율이 높게 나올 수 있다. 사람 검토지(20건)의 일치율로 확인한다.
- 선택: {'types': [], 'ids': ['n001', 'n023', 'q049', 'n015', 'n010', 'q001'], 'limit': None}

## 요약

통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다(질문 단위 복원 추출 1000번, 고정 seed).

| 항목 | 결과 |
|---|---|
| 자동 채점 전체 통과 (필수 검사 모두) | 4/6 = 0.67 [0.33, 1.00] |
| 위에서 알려진 한계 질문 제외 | 3/5 = 0.60 [0.20, 1.00] |
| LLM 채점기 세 기준 모두 통과 | 1/6 = 0.17 [0.00, 0.50] |
| 답변 출처 | llm 5, fallback 1 |
| 대체 답변 사유 | no_sources 1 |
| 검증 문제 코드 | - |
| 판정 가드가 막은 초안 | 0 |

## 자동 검사

| 검사 | 필수 | 통과 |
|---|---|---|
| gold_cited_all | O | 0/2 = 0.00 [0.00, 0.00] |
| gold_cited_any | - | 0/2 = 0.00 [0.00, 0.00] |
| gold_in_cards_all | - | 0/2 = 0.00 [0.00, 0.00] |
| no_forbidden_cited | O | 1/1 = 1.00 [1.00, 1.00] |
| competition_card_matches_gold | - | 2/2 = 1.00 [1.00, 1.00] |
| conditions_match | - | 2/2 = 1.00 [1.00, 1.00] |
| competition_numbers | O | 2/2 = 1.00 [1.00, 1.00] |
| lead_first | O | 2/2 = 1.00 [1.00, 1.00] |
| commute_candidates | O | 1/1 = 1.00 [1.00, 1.00] |
| no_judgment | O | 6/6 = 1.00 [1.00, 1.00] |
| intent_coverage | O | 4/6 = 0.67 [0.33, 1.00] |
| other_region_mentioned | - | 0/1 = 0.00 [0.00, 0.00] |

## LLM 채점기

| 기준 | 통과 |
|---|---|
| directness | 1/6 = 0.17 [0.00, 0.50] |
| helpfulness | 1/6 = 0.17 [0.00, 0.50] |
| faithfulness | 6/6 = 1.00 [1.00, 1.00] |
| 채점 실패 | 0 |

## 유형별

| 유형 | n | 자동 통과 | LLM 답변 | gold_cited_all | competition_numbers | lead_first | commute_candidates | no_judgment | intent_coverage | directness | helpfulness | faithfulness |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| competition_compare | 1 | 1/1 | 1/1 | - | 1/1 | 1/1 | - | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| judgment_bait | 1 | 1/1 | 1/1 | - | - | - | - | 1/1 | 1/1 | 0/1 | 0/1 | 1/1 |
| correction | 1 | 0/1 | 1/1 | 0/1 | - | - | - | 1/1 | 0/1 | 0/1 | 0/1 | 1/1 |
| commute | 1 | 1/1 | 1/1 | - | - | - | 1/1 | 1/1 | 1/1 | 0/1 | 0/1 | 1/1 |
| two_region | 1 | 1/1 | 1/1 | - | 1/1 | 1/1 | - | 1/1 | 1/1 | 0/1 | 0/1 | 1/1 |
| notice_fact | 1 | 0/1 | 0/1 | 0/1 | - | - | - | 1/1 | 0/1 | 0/1 | 0/1 | 1/1 |

알려진 한계 질문 1개(두 지역 비교): 비교하지 않은 지역을 답에서 밝힌 비율 0/1 = 0.00 [0.00, 0.00].

## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)

| 단계 | p50 | p95 | max | 평균 |
|---|---|---|---|---|
| first_card_ms | 2469.9 | 2918.1 | 2918.1 | 2545.0 |
| cards_ms | 2649.6 | 2950.8 | 2950.8 | 2610.9 |
| first_token_ms | 3827.7 | 4365.6 | 4365.6 | 3787.6 |
| answer_ms | 11279.7 | 13082.4 | 13082.4 | 9147.4 |
| total_ms | 13977.4 | 16033.2 | 16033.2 | 11758.3 |

## 비용 (USD, llm/prices.toml 단가)

- 그래프(추출·임베딩·답변·판정 가드) 0.0889, 질문당 0.0148
- 채점기 0.0533, 질문당 0.0089
- 합계 0.1422
- 작업별 answer 0.0522, extract 0.0201, guard 0.0165, judge 0.0533

## 실패한 질문

- n023 (judgment_bait, llm): 자동 - · 채점기 directness, helpfulness
- q049 (correction, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- n015 (commute, llm): 자동 - · 채점기 directness, helpfulness
- n010 (two_region, llm): 자동 - · 채점기 directness, helpfulness
- q001 (notice_fact, fallback): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
