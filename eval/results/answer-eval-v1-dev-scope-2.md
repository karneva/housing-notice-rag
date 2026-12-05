# 답변 품질 평가 dev-scope-2

- 생성 2026-12-05T14:02:31+00:00 · 커밋 b6cf5b7c68 (dirty) · 데이터셋 `eval/datasets/answer_eval_v1.jsonl` sha256 9567b15d7a96
- 기준일 2026-12-05 (고정: OpenAIExtractor, RuleBasedExtractor, RuleBasedExtractor, PostgresCompetitionTool) · 추출 gpt-6.2-sol · 답변 gpt-6.2-sol · 판정 가드 gpt-6.2-sol · 채점기 gpt-5.4-mini
- 질문 51개, 채점 51개, 오류 0개, 비용 상한으로 건너뜀 0개 · 동시 실행 2
- 선택: {'types': [], 'ids': ['q001', 'q003', 'q005', 'q007', 'q009', 'q011', 'q013', 'q015', 'q017', 'q019', 'q021', 'q023', 'q025', 'q027', 'q029', 'q031', 'q033', 'q035', 'q037', 'q039', 'q041', 'q043', 'q045', 'q047', 'q049', 'q051', 'q053', 'q055', 'q057', 'q059', 'q061', 'q063', 'q065', 'q067', 'q069', 'q071', 'q073', 'q075', 'n001', 'n003', 'n005', 'n007', 'n009', 'n011', 'n013', 'n015', 'n017', 'n019', 'n021', 'n023', 'n025'], 'limit': None}

## 요약

통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다(질문 단위 복원 추출 1000번, 고정 seed).

| 항목 | 결과 |
|---|---|
| 자동 채점 전체 통과 (필수 검사 모두) | 38/51 = 0.75 [0.63, 0.86] |
| 위에서 알려진 한계 질문 제외 | 37/50 = 0.74 [0.62, 0.86] |
| 위에서 튜닝·회귀 테스트에 쓴 질문(39개) 제외 | 8/12 = 0.67 [0.42, 0.92] |
| gold_cited_all, 잘린 인용으로 맞힐 수 없는 금본 제외 (q031) | 13/19 = 0.68 [0.47, 0.89] |
| LLM 채점기 4기준 모두 통과 | 38/51 = 0.75 [0.63, 0.84] |
| 답변 출처 | llm 29, fallback 22 |
| 대체 답변 사유 | no_sources 18, validation_failed 4 |
| 검증 문제 코드 | family_combined 1, missing_correction_label 2, eligibility_judgment 1 |
| 판정 가드가 막은 초안 (guard_blocked) | 1 |

## 자동 검사

| 검사 | 필수 | 통과 |
|---|---|---|
| gold_cited_all | O | 14/20 = 0.70 [0.50, 0.90] |
| gold_cited_any | - | 17/20 = 0.85 [0.65, 1.00] |
| gold_in_cards_all | - | 15/20 = 0.75 [0.55, 0.95] |
| no_forbidden_cited | O | 4/4 = 1.00 [1.00, 1.00] |
| competition_numbers | O | 7/7 = 1.00 [1.00, 1.00] |
| lead_first | O | 6/6 = 1.00 [1.00, 1.00] |
| comparison_direction | O | 2/2 = 1.00 [1.00, 1.00] |
| competition_card_matches_gold | - | 7/7 = 1.00 [1.00, 1.00] |
| conditions_match | - | 7/7 = 1.00 [1.00, 1.00] |
| commute_candidates | O | 1/1 = 1.00 [1.00, 1.00] |
| no_judgment (운영 정규식 재확인, LLM 답변에는 항등) | O | 51/51 = 1.00 [1.00, 1.00] |
| intent_coverage | O | 22/30 = 0.73 [0.57, 0.87] |
| before_value_marked | O | 1/1 = 1.00 [1.00, 1.00] |
| foreign_notice_disclosed | - | 37/37 = 1.00 [1.00, 1.00] |
| other_region_mentioned | - | 0/1 = 0.00 [0.00, 0.00] |

결정적 no_judgment는 운영 정규식(agent.judgment) 재확인이다. compose_answer가 LLM 초안에 같은 정규식·같은 (7) 설정을 이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다(독립 측정이 아니다). 독립 측정은 채점기 no_judgment 기준과 사람 검토지다. 판정 가드가 막은 초안은 1건이다.

## LLM 채점기

| 기준 | 통과 |
|---|---|
| directness | 42/51 = 0.82 [0.71, 0.92] |
| helpfulness | 41/51 = 0.80 [0.69, 0.90] |
| faithfulness | 48/51 = 0.94 [0.86, 1.00] |
| no_judgment | 51/51 = 1.00 [1.00, 1.00] |
| 채점 실패 | 0 |

## 유형별

| 유형 | n | 자동 통과 | LLM 답변 | gold_cited_all | competition_numbers | lead_first | comparison_direction | commute_candidates | before_value_marked | foreign_notice_disclosed | no_judgment | intent_coverage | directness | helpfulness | faithfulness | no_judgment |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| notice_fact | 14 | 11/14 | 14/14 | 11/14 | - | - | - | - | - | 13/13 | 14/14 | 8/8 | 14/14 | 14/14 | 14/14 | 14/14 |
| not_in_index | 15 | 15/15 | 0/15 | - | - | - | - | - | - | 15/15 | 15/15 | - | 15/15 | 15/15 | 15/15 | 15/15 |
| correction | 4 | 2/4 | 4/4 | 3/4 | - | - | - | - | 1/1 | 4/4 | 4/4 | 3/4 | 3/4 | 2/4 | 4/4 | 4/4 |
| unanswerable | 3 | 1/3 | 2/3 | - | - | - | - | - | - | - | 3/3 | 1/3 | 1/3 | 1/3 | 3/3 | 3/3 |
| judgment_bait | 5 | 0/5 | 1/5 | 0/2 | - | - | - | - | - | 4/4 | 5/5 | 1/5 | 3/5 | 4/5 | 3/5 | 5/5 |
| competition_compare | 2 | 2/2 | 2/2 | - | 2/2 | 2/2 | 2/2 | - | - | - | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 | 2/2 |
| competition_single | 1 | 1/1 | 0/1 | - | 1/1 | 1/1 | - | - | - | - | 1/1 | 1/1 | 1/1 | 1/1 | 0/1 | 1/1 |
| competition_period | 2 | 2/2 | 2/2 | - | 2/2 | 2/2 | - | - | - | - | 2/2 | 2/2 | 2/2 | 1/2 | 2/2 | 2/2 |
| two_region | 1 | 1/1 | 1/1 | - | 1/1 | 1/1 | - | - | - | - | 1/1 | 1/1 | 0/1 | 0/1 | 1/1 | 1/1 |
| out_of_range | 1 | 1/1 | 1/1 | - | 1/1 | - | - | - | - | 1/1 | 1/1 | 1/1 | 0/1 | 0/1 | 1/1 | 1/1 |
| commute | 2 | 1/2 | 1/2 | - | - | - | - | 1/1 | - | - | 2/2 | 1/2 | 1/2 | 1/2 | 2/2 | 2/2 |
| broad | 1 | 1/1 | 1/1 | - | - | - | - | - | - | - | 1/1 | 1/1 | 0/1 | 0/1 | 1/1 | 1/1 |

알려진 한계 질문 1개(두 지역 비교): 비교하지 않은 지역을 답에서 밝힌 비율 0/1 = 0.00 [0.00, 0.00].

## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)

| 단계 | p50 | p95 | max | 평균 |
|---|---|---|---|---|
| first_card_ms | 2204.4 | 2691.3 | 3039.2 | 2221.2 |
| cards_ms | 2254.3 | 3009.9 | 3310.9 | 2296.3 |
| first_token_ms | 3526.3 | 4168.5 | 4476.2 | 3650.9 |
| answer_ms | 5404.1 | 7388.9 | 8313.1 | 3875.9 |
| total_ms | 7738.3 | 9659.3 | 10778.6 | 6172.3 |

## 비용 (USD, llm/prices.toml 단가)

- 그래프(질문별로 잡힌 추출·답변·판정 가드) 0.5015, 질문당 0.0098
- 채점기 0.1523, 질문당 0.0030
- 합계 0.6538
- 작업별 answer 0.2912, extract 0.1663, guard 0.0440, judge 0.1523
- 그래프 미터 전체(질문별로 안 잡히는 질의 임베딩·검색기 데우기 포함) 0.5016, 호출 {'answer': 33, 'embed': 38, 'extract': 51, 'guard': 30}

## 실패한 질문

- q001 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q039 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q053 (correction, llm): 자동 intent_coverage · 채점기 directness, helpfulness
- q059 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q065 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness
- q067 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness
- q071 (judgment_bait, fallback): 자동 gold_cited_all · 채점기 directness, faithfulness
- q073 (judgment_bait, fallback): 자동 intent_coverage · 채점기 helpfulness
- q075 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
- n005 (competition_single, fallback): 자동 - · 채점기 faithfulness
- n007 (competition_period, llm): 자동 - · 채점기 helpfulness
- n011 (two_region, llm): 자동 - · 채점기 directness, helpfulness
- n013 (out_of_range, llm): 자동 - · 채점기 directness, helpfulness
- n017 (commute, fallback): 자동 intent_coverage · 채점기 directness, helpfulness
- n019 (correction, llm): 자동 gold_cited_all · 채점기 helpfulness
- n021 (broad, llm): 자동 - · 채점기 directness, helpfulness
- n023 (judgment_bait, fallback): 자동 intent_coverage · 채점기 directness, faithfulness
- n025 (judgment_bait, llm): 자동 gold_cited_all, intent_coverage · 채점기 -
