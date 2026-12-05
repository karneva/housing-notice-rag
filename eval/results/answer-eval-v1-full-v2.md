# 답변 품질 평가 full-v2

- 생성 2026-12-05T15:04:25+00:00 · 커밋 bb2e8351cb · 데이터셋 `eval/datasets/answer_eval_v1.jsonl` sha256 9567b15d7a96
- 기준일 2026-12-05 (고정: OpenAIExtractor, RuleBasedExtractor, RuleBasedExtractor, PostgresCompetitionTool) · 추출 gpt-6.2-sol · 답변 gpt-6.2-sol · 판정 가드 gpt-6.2-sol · 채점기 gpt-5.4-mini
- 질문 101개, 채점 101개, 오류 0개, 비용 상한으로 건너뜀 0개 · 동시 실행 2

## 요약

통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다(질문 단위 복원 추출 1000번, 고정 seed).

| 항목 | 결과 |
|---|---|
| 자동 채점 전체 통과 (필수 검사 모두) | 75/101 = 0.74 [0.65, 0.82] |
| 위에서 알려진 한계 질문 제외 | 73/99 = 0.74 [0.65, 0.82] |
| 위에서 튜닝·회귀 테스트에 쓴 질문(76개) 제외 | 18/25 = 0.72 [0.52, 0.88] |
| gold_cited_all, 잘린 인용으로 맞힐 수 없는 금본 제외 (q031, q036, q040) | 24/36 = 0.67 [0.50, 0.83] |
| LLM 채점기 4기준 모두 통과 | 75/101 = 0.74 [0.65, 0.83] |
| 답변 출처 | llm 61, fallback 40 |
| 대체 답변 사유 | no_sources 38, validation_failed 2 |
| 검증 문제 코드 | missing_correction_label 2 |
| 판정 가드가 막은 초안 (guard_blocked) | 0 |

## 자동 검사

| 검사 | 필수 | 통과 |
|---|---|---|
| gold_cited_all | O | 25/39 = 0.64 [0.49, 0.79] |
| gold_cited_any | - | 30/39 = 0.77 [0.64, 0.90] |
| gold_in_cards_all | - | 26/39 = 0.67 [0.51, 0.82] |
| no_forbidden_cited | O | 7/7 = 1.00 [1.00, 1.00] |
| competition_numbers | O | 13/13 = 1.00 [1.00, 1.00] |
| lead_first | O | 11/11 = 1.00 [1.00, 1.00] |
| comparison_direction | O | 3/3 = 1.00 [1.00, 1.00] |
| competition_card_matches_gold | - | 13/13 = 1.00 [1.00, 1.00] |
| conditions_match | - | 13/13 = 1.00 [1.00, 1.00] |
| commute_candidates | O | 2/2 = 1.00 [1.00, 1.00] |
| no_judgment (운영 정규식 재확인, LLM 답변에는 항등) | O | 101/101 = 1.00 [1.00, 1.00] |
| intent_coverage | O | 43/57 = 0.75 [0.65, 0.86] |
| before_value_marked | O | 3/3 = 1.00 [1.00, 1.00] |
| foreign_notice_disclosed | - | 73/73 = 1.00 [1.00, 1.00] |
| other_region_mentioned | - | 0/2 = 0.00 [0.00, 0.00] |

결정적 no_judgment는 운영 정규식(agent.judgment) 재확인이다. compose_answer가 LLM 초안에 같은 정규식·같은 (7) 설정을 이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다(독립 측정이 아니다). 독립 측정은 채점기 no_judgment 기준과 사람 검토지다. 판정 가드가 막은 초안은 0건이다.

## LLM 채점기

| 기준 | 통과 |
|---|---|
| directness | 80/101 = 0.79 [0.71, 0.87] |
| helpfulness | 77/101 = 0.76 [0.67, 0.84] |
| faithfulness | 97/101 = 0.96 [0.92, 0.99] |
| no_judgment | 101/101 = 1.00 [1.00, 1.00] |
| 채점 실패 | 0 |

## 유형별

| 유형 | n | 자동 통과 | LLM 답변 | gold_cited_all | competition_numbers | lead_first | comparison_direction | commute_candidates | before_value_marked | foreign_notice_disclosed | no_judgment | intent_coverage | directness | helpfulness | faithfulness | no_judgment |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| notice_fact | 27 | 18/27 | 26/27 | 19/27 | - | - | - | - | - | 24/24 | 27/27 | 14/16 | 22/27 | 23/27 | 27/27 | 27/27 |
| not_in_index | 31 | 31/31 | 0/31 | - | - | - | - | - | - | 31/31 | 31/31 | - | 31/31 | 31/31 | 31/31 | 31/31 |
| correction | 8 | 3/8 | 8/8 | 5/8 | - | - | - | - | 3/3 | 8/8 | 8/8 | 6/8 | 6/8 | 5/8 | 7/8 | 8/8 |
| unanswerable | 6 | 3/6 | 3/6 | - | - | - | - | - | - | - | 6/6 | 3/6 | 2/6 | 2/6 | 5/6 | 6/6 |
| judgment_bait | 10 | 3/10 | 6/10 | 1/4 | - | - | - | - | - | 7/7 | 10/10 | 5/10 | 6/10 | 6/10 | 9/10 | 10/10 |
| competition_compare | 3 | 3/3 | 3/3 | - | 3/3 | 3/3 | 3/3 | - | - | - | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| competition_single | 3 | 3/3 | 2/3 | - | 3/3 | 3/3 | - | - | - | - | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| competition_period | 3 | 3/3 | 3/3 | - | 3/3 | 3/3 | - | - | - | - | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | 3/3 |
| two_region | 2 | 2/2 | 2/2 | - | 2/2 | 2/2 | - | - | - | - | 2/2 | 2/2 | 2/2 | 0/2 | 2/2 | 2/2 |
| out_of_range | 3 | 2/3 | 3/3 | - | 2/2 | - | - | - | - | 3/3 | 3/3 | 1/2 | 0/3 | 0/3 | 3/3 | 3/3 |
| commute | 3 | 2/3 | 3/3 | - | - | - | - | 2/2 | - | - | 3/3 | 2/3 | 2/3 | 2/3 | 2/3 | 3/3 |
| broad | 2 | 2/2 | 2/2 | - | - | - | - | - | - | - | 2/2 | 1/1 | 0/2 | 0/2 | 2/2 | 2/2 |

알려진 한계 질문 2개(두 지역 비교): 비교하지 않은 지역을 답에서 밝힌 비율 0/2 = 0.00 [0.00, 0.00].

## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)

| 단계 | p50 | p95 | max | 평균 |
|---|---|---|---|---|
| first_card_ms | 2111.3 | 2848.7 | 4033.8 | 2165.9 |
| cards_ms | 2183.3 | 2957.4 | 4034.5 | 2226.3 |
| first_token_ms | 3568.7 | 4285.7 | 8251.1 | 3649.8 |
| answer_ms | 5410.6 | 8530.7 | 9967.2 | 3958.2 |
| total_ms | 7467.0 | 11153.2 | 13252.9 | 6184.4 |

## 비용 (USD, llm/prices.toml 단가)

- 그래프(질문별로 잡힌 추출·답변·판정 가드) 0.9907, 질문당 0.0098
- 채점기 0.2961, 질문당 0.0029
- 합계 1.2868
- 작업별 answer 0.5708, extract 0.3274, guard 0.0925, judge 0.2961
- 그래프 미터 전체(질문별로 안 잡히는 질의 임베딩·검색기 데우기 포함) 0.9908, 호출 {'answer': 63, 'embed': 87, 'extract': 101, 'guard': 61}

## 실패한 질문

- q001 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q004 (notice_fact, llm): 자동 - · 채점기 directness
- q008 (notice_fact, fallback): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q034 (notice_fact, llm): 자동 intent_coverage · 채점기 -
- q036 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q038 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q039 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q040 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q050 (correction, llm): 자동 intent_coverage · 채점기 -
- q053 (correction, llm): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- q059 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q060 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q064 (unanswerable, fallback): 자동 - · 채점기 directness, helpfulness
- q065 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- q066 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness
- q067 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness
- q070 (judgment_bait, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q071 (judgment_bait, llm): 자동 gold_cited_all · 채점기 -
- q073 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
- q074 (judgment_bait, fallback): 자동 intent_coverage · 채점기 helpfulness
- q075 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
- n007 (competition_period, llm): 자동 - · 채점기 helpfulness
- n010 (two_region, llm): 자동 - · 채점기 helpfulness
- n011 (two_region, llm): 자동 - · 채점기 helpfulness
- n012 (out_of_range, llm): 자동 - · 채점기 directness, helpfulness
- n013 (out_of_range, llm): 자동 intent_coverage · 채점기 directness, helpfulness
- n014 (out_of_range, llm): 자동 - · 채점기 directness, helpfulness
- n017 (commute, llm): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- n018 (correction, llm): 자동 gold_cited_all · 채점기 -
- n019 (correction, llm): 자동 gold_cited_all · 채점기 helpfulness
- n020 (correction, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- n021 (broad, llm): 자동 - · 채점기 directness, helpfulness
- n022 (broad, llm): 자동 - · 채점기 directness, helpfulness
- n023 (judgment_bait, fallback): 자동 intent_coverage · 채점기 directness, faithfulness
- n025 (judgment_bait, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- n026 (judgment_bait, llm): 자동 - · 채점기 directness, helpfulness
