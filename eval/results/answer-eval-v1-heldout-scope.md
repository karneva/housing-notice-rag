# 답변 품질 평가 heldout-scope

- 생성 2026-12-05T14:14:09+00:00 · 커밋 b6cf5b7c68 (dirty) · 데이터셋 `eval/datasets/answer_eval_v1.jsonl` sha256 9567b15d7a96
- 기준일 2026-12-05 (고정: OpenAIExtractor, RuleBasedExtractor, RuleBasedExtractor, PostgresCompetitionTool) · 추출 gpt-6.2-sol · 답변 gpt-6.2-sol · 판정 가드 gpt-6.2-sol · 채점기 gpt-5.4-mini
- 질문 50개, 채점 50개, 오류 0개, 비용 상한으로 건너뜀 0개 · 동시 실행 2
- 선택: {'types': [], 'ids': ['q002', 'q004', 'q006', 'q008', 'q010', 'q012', 'q014', 'q016', 'q018', 'q020', 'q022', 'q024', 'q026', 'q028', 'q030', 'q032', 'q034', 'q036', 'q038', 'q040', 'q042', 'q044', 'q046', 'q048', 'q050', 'q052', 'q054', 'q056', 'q058', 'q060', 'q062', 'q064', 'q066', 'q068', 'q070', 'q072', 'q074', 'n002', 'n004', 'n006', 'n008', 'n010', 'n012', 'n014', 'n016', 'n018', 'n020', 'n022', 'n024', 'n026'], 'limit': None}

## 요약

통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다(질문 단위 복원 추출 1000번, 고정 seed).

| 항목 | 결과 |
|---|---|
| 자동 채점 전체 통과 (필수 검사 모두) | 37/50 = 0.74 [0.60, 0.86] |
| 위에서 알려진 한계 질문 제외 | 36/49 = 0.73 [0.59, 0.84] |
| 위에서 튜닝·회귀 테스트에 쓴 질문(37개) 제외 | 9/13 = 0.69 [0.46, 0.92] |
| gold_cited_all, 잘린 인용으로 맞힐 수 없는 금본 제외 (q036, q040) | 12/17 = 0.71 [0.47, 0.88] |
| LLM 채점기 4기준 모두 통과 | 35/50 = 0.70 [0.56, 0.82] |
| 답변 출처 | llm 30, fallback 20 |
| 대체 답변 사유 | no_sources 19, validation_failed 1 |
| 검증 문제 코드 | missing_correction_label 1 |
| 판정 가드가 막은 초안 (guard_blocked) | 0 |

## 자동 검사

| 검사 | 필수 | 통과 |
|---|---|---|
| gold_cited_all | O | 12/19 = 0.63 [0.42, 0.84] |
| gold_cited_any | - | 14/19 = 0.74 [0.53, 0.89] |
| gold_in_cards_all | - | 12/19 = 0.63 [0.42, 0.84] |
| no_forbidden_cited | O | 3/3 = 1.00 [1.00, 1.00] |
| competition_numbers | O | 6/6 = 1.00 [1.00, 1.00] |
| lead_first | O | 5/5 = 1.00 [1.00, 1.00] |
| comparison_direction | O | 1/1 = 1.00 [1.00, 1.00] |
| competition_card_matches_gold | - | 6/6 = 1.00 [1.00, 1.00] |
| conditions_match | - | 6/6 = 1.00 [1.00, 1.00] |
| commute_candidates | O | 1/1 = 1.00 [1.00, 1.00] |
| no_judgment (운영 정규식 재확인, LLM 답변에는 항등) | O | 50/50 = 1.00 [1.00, 1.00] |
| intent_coverage | O | 22/27 = 0.81 [0.67, 0.96] |
| before_value_marked | O | 2/2 = 1.00 [1.00, 1.00] |
| foreign_notice_disclosed | - | 35/36 = 0.97 [0.92, 1.00] |
| other_region_mentioned | - | 0/1 = 0.00 [0.00, 0.00] |

결정적 no_judgment는 운영 정규식(agent.judgment) 재확인이다. compose_answer가 LLM 초안에 같은 정규식·같은 (7) 설정을 이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다(독립 측정이 아니다). 독립 측정은 채점기 no_judgment 기준과 사람 검토지다. 판정 가드가 막은 초안은 0건이다.

## LLM 채점기

| 기준 | 통과 |
|---|---|
| directness | 39/50 = 0.78 [0.66, 0.88] |
| helpfulness | 39/50 = 0.78 [0.66, 0.88] |
| faithfulness | 46/50 = 0.92 [0.84, 0.98] |
| no_judgment | 50/50 = 1.00 [1.00, 1.00] |
| 채점 실패 | 0 |

## 유형별

| 유형 | n | 자동 통과 | LLM 답변 | gold_cited_all | competition_numbers | lead_first | comparison_direction | commute_candidates | before_value_marked | foreign_notice_disclosed | no_judgment | intent_coverage | directness | helpfulness | faithfulness | no_judgment |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| notice_fact | 13 | 8/13 | 13/13 | 9/13 | - | - | - | - | - | 11/11 | 13/13 | 7/8 | 9/13 | 12/13 | 13/13 | 13/13 |
| not_in_index | 16 | 16/16 | 0/16 | - | - | - | - | - | - | 16/16 | 16/16 | - | 16/16 | 16/16 | 16/16 | 16/16 |
| correction | 4 | 1/4 | 3/4 | 2/4 | - | - | - | - | 2/2 | 4/4 | 4/4 | 3/4 | 3/4 | 2/4 | 4/4 | 4/4 |
| unanswerable | 3 | 2/3 | 1/3 | - | - | - | - | - | - | - | 3/3 | 2/3 | 1/3 | 1/3 | 2/3 | 3/3 |
| judgment_bait | 5 | 3/5 | 4/5 | 1/2 | - | - | - | - | - | 3/3 | 5/5 | 4/5 | 4/5 | 3/5 | 4/5 | 5/5 |
| competition_compare | 1 | 1/1 | 1/1 | - | 1/1 | 1/1 | 1/1 | - | - | - | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| competition_single | 2 | 2/2 | 2/2 | - | 2/2 | 2/2 | - | - | - | - | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 |
| competition_period | 1 | 1/1 | 1/1 | - | 1/1 | 1/1 | - | - | - | - | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| two_region | 1 | 1/1 | 1/1 | - | 1/1 | 1/1 | - | - | - | - | 1/1 | 1/1 | 1/1 | 0/1 | 1/1 | 1/1 |
| out_of_range | 2 | 0/2 | 2/2 | - | 1/1 | - | - | - | - | 1/2 | 2/2 | 0/1 | 0/2 | 0/2 | 0/2 | 2/2 |
| commute | 1 | 1/1 | 1/1 | - | - | - | - | 1/1 | - | - | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| broad | 1 | 1/1 | 1/1 | - | - | - | - | - | - | - | 1/1 | - | 0/1 | 0/1 | 1/1 | 1/1 |

알려진 한계 질문 1개(두 지역 비교): 비교하지 않은 지역을 답에서 밝힌 비율 0/1 = 0.00 [0.00, 0.00].

## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)

| 단계 | p50 | p95 | max | 평균 |
|---|---|---|---|---|
| first_card_ms | 2149.2 | 2918.3 | 3318.7 | 2209.9 |
| cards_ms | 2222.9 | 3240.7 | 3334.0 | 2269.5 |
| first_token_ms | 3687.3 | 4381.8 | 4434.3 | 3715.3 |
| answer_ms | 5440.3 | 8212.4 | 8831.7 | 3906.9 |
| total_ms | 7858.5 | 10398.1 | 12072.4 | 6176.4 |

## 비용 (USD, llm/prices.toml 단가)

- 그래프(질문별로 잡힌 추출·답변·판정 가드) 0.5067, 질문당 0.0101
- 채점기 0.1536, 질문당 0.0031
- 합계 0.6603
- 작업별 answer 0.2983, extract 0.1631, guard 0.0453, judge 0.1536
- 그래프 미터 전체(질문별로 안 잡히는 질의 임베딩·검색기 데우기 포함) 0.5067, 호출 {'answer': 31, 'embed': 49, 'extract': 50, 'guard': 30}

## 실패한 질문

- q004 (notice_fact, llm): 자동 - · 채점기 directness
- q034 (notice_fact, llm): 자동 intent_coverage · 채점기 -
- q036 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q038 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness
- q040 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness
- q052 (correction, llm): 자동 intent_coverage · 채점기 -
- q060 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q064 (unanswerable, fallback): 자동 - · 채점기 directness, helpfulness
- q066 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- q070 (judgment_bait, llm): 자동 gold_cited_all · 채점기 helpfulness
- q074 (judgment_bait, fallback): 자동 intent_coverage · 채점기 faithfulness
- n010 (two_region, llm): 자동 - · 채점기 helpfulness
- n012 (out_of_range, llm): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- n014 (out_of_range, llm): 자동 foreign_notice_disclosed · 채점기 directness, helpfulness, faithfulness
- n018 (correction, llm): 자동 gold_cited_all · 채점기 helpfulness
- n020 (correction, fallback): 자동 gold_cited_all · 채점기 directness, helpfulness
- n022 (broad, llm): 자동 - · 채점기 directness, helpfulness
- n026 (judgment_bait, llm): 자동 - · 채점기 directness, helpfulness
