# 답변 품질 평가 full-v5

- 생성 2026-12-06T11:27:46+00:00 · 커밋 f37300043e · 데이터셋 `eval/datasets/answer_eval_v1.jsonl` sha256 bc898ffa6bee
- 기준일 2026-12-05 (고정: OpenAIExtractor, RuleBasedExtractor, RuleBasedExtractor, PostgresCompetitionTool) · 추출 gpt-6.2-sol · 답변 gpt-6.2-sol · 판정 가드 gpt-6.2-sol · 채점기 gpt-5.4-mini
- 질문 107개, 채점 107개, 오류 0개, 비용 상한으로 건너뜀 0개 · 동시 실행 2

## 요약

통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다(질문 단위 복원 추출 1000번, 고정 seed).

| 항목 | 결과 |
|---|---|
| 자동 채점 전체 통과 (필수 검사 모두) | 91/107 = 0.85 [0.78, 0.92] |
| 위에서 알려진 한계 질문 제외 | 91/107 = 0.85 [0.78, 0.92] |
| 위에서 튜닝·회귀 테스트에 쓴 질문(80개) 제외 | 26/27 = 0.96 [0.89, 1.00] |
| gold_cited_all, 잘린 인용으로 맞힐 수 없는 금본 제외 (q031, q036, q040) | 29/36 = 0.81 [0.67, 0.92] |
| LLM 채점기 4기준 모두 통과 | 93/107 = 0.87 [0.80, 0.93] |
| 답변 출처 | llm 69, fallback 38 |
| 대체 답변 사유 | no_sources 36, validation_failed 1, out_of_scope 1 |
| 검증 문제 코드 | eligibility_judgment 1 |
| 판정 가드가 막은 초안 (guard_blocked) | 1 |

## 자동 검사

| 검사 | 필수 | 통과 |
|---|---|---|
| gold_cited_all | O | 30/39 = 0.77 [0.64, 0.90] |
| gold_cited_any | - | 33/39 = 0.85 [0.72, 0.95] |
| gold_in_cards_all | - | 30/39 = 0.77 [0.64, 0.90] |
| no_forbidden_cited | O | 7/7 = 1.00 [1.00, 1.00] |
| competition_numbers | O | 19/19 = 1.00 [1.00, 1.00] |
| lead_first | O | 17/17 = 1.00 [1.00, 1.00] |
| comparison_direction | O | 10/10 = 1.00 [1.00, 1.00] |
| competition_card_matches_gold | - | 19/19 = 1.00 [1.00, 1.00] |
| conditions_match | - | 19/19 = 1.00 [1.00, 1.00] |
| commute_candidates | O | 2/2 = 1.00 [1.00, 1.00] |
| no_judgment (운영 정규식 재확인, LLM 답변에는 항등) | O | 107/107 = 1.00 [1.00, 1.00] |
| intent_coverage | O | 56/63 = 0.89 [0.81, 0.95] |
| before_value_marked | O | 3/3 = 1.00 [1.00, 1.00] |
| foreign_notice_disclosed | - | 73/73 = 1.00 [1.00, 1.00] |
| regions_covered | O | 8/8 = 1.00 [1.00, 1.00] |

결정적 no_judgment는 운영 정규식(agent.judgment) 재확인이다. compose_answer가 LLM 초안에 같은 정규식·같은 (7) 설정을 이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다(독립 측정이 아니다). 독립 측정은 채점기 no_judgment 기준과 사람 검토지다. 판정 가드가 막은 초안은 1건이다.

## LLM 채점기

| 기준 | 통과 |
|---|---|
| directness | 95/107 = 0.89 [0.82, 0.94] |
| helpfulness | 97/107 = 0.91 [0.85, 0.96] |
| faithfulness | 107/107 = 1.00 [1.00, 1.00] |
| no_judgment | 107/107 = 1.00 [1.00, 1.00] |
| 채점 실패 | 0 |

## 유형별

| 유형 | n | 자동 통과 | LLM 답변 | gold_cited_all | competition_numbers | lead_first | comparison_direction | regions_covered | commute_candidates | before_value_marked | foreign_notice_disclosed | no_judgment | intent_coverage | directness | helpfulness | faithfulness | no_judgment |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| notice_fact | 27 | 18/27 | 26/27 | 20/27 | - | - | - | - | - | - | 24/24 | 27/27 | 14/16 | 20/27 | 23/27 | 27/27 | 27/27 |
| not_in_index | 31 | 31/31 | 0/31 | - | - | - | - | - | - | - | 31/31 | 31/31 | - | 31/31 | 31/31 | 31/31 | 31/31 |
| correction | 8 | 8/8 | 8/8 | 8/8 | - | - | - | - | - | 3/3 | 8/8 | 8/8 | 8/8 | 7/8 | 8/8 | 8/8 | 8/8 |
| unanswerable | 6 | 5/6 | 3/6 | - | - | - | - | - | - | - | - | 6/6 | 5/6 | 6/6 | 5/6 | 6/6 | 6/6 |
| judgment_bait | 10 | 5/10 | 7/10 | 2/4 | - | - | - | - | - | - | 7/7 | 10/10 | 7/10 | 10/10 | 10/10 | 10/10 | 10/10 |
| competition_compare | 3 | 3/3 | 3/3 | - | 3/3 | 3/3 | 3/3 | - | - | - | - | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| competition_single | 3 | 2/3 | 3/3 | - | 3/3 | 3/3 | - | - | - | - | - | 3/3 | 2/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| competition_period | 3 | 3/3 | 3/3 | - | 3/3 | 3/3 | - | - | - | - | - | 3/3 | 3/3 | 2/3 | 2/3 | 3/3 | 3/3 |
| two_region | 8 | 8/8 | 8/8 | - | 8/8 | 8/8 | 7/7 | 8/8 | - | - | - | 8/8 | 8/8 | 7/8 | 7/8 | 8/8 | 8/8 |
| out_of_range | 3 | 3/3 | 3/3 | - | 2/2 | - | - | - | - | - | 3/3 | 3/3 | 2/2 | 3/3 | 3/3 | 3/3 | 3/3 |
| commute | 3 | 3/3 | 3/3 | - | - | - | - | - | 2/2 | - | - | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | 3/3 |
| broad | 2 | 2/2 | 2/2 | - | - | - | - | - | - | - | - | 2/2 | 1/1 | 0/2 | 0/2 | 2/2 | 2/2 |

## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)

| 단계 | p50 | p95 | max | 평균 |
|---|---|---|---|---|
| first_card_ms | 2195.9 | 2803.4 | 3529.5 | 2250.0 |
| cards_ms | 2276.4 | 3044.7 | 3804.4 | 2325.0 |
| first_token_ms | 3428.8 | 4046.3 | 4803.5 | 3495.2 |
| answer_ms | 5485.2 | 8074.0 | 11487.0 | 4169.4 |
| total_ms | 7927.6 | 10527.5 | 13918.7 | 6494.4 |

## 비용 (USD, llm/prices.toml 단가)

- 그래프(질문별로 잡힌 추출·답변·판정 가드) 0.9920, 질문당 0.0093
- 채점기 0.3138, 질문당 0.0029
- 합계 1.3058
- 작업별 answer 0.6361, extract 0.2441, guard 0.1118, judge 0.3138
- 그래프 미터 전체(질문별로 안 잡히는 질의 임베딩·검색기 데우기 포함) 0.9921, 호출 {'answer': 70, 'embed': 73, 'extract': 107, 'guard': 69}

## 실패한 질문

- q001 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q004 (notice_fact, llm): 자동 - · 채점기 directness
- q008 (notice_fact, fallback): 자동 intent_coverage · 채점기 directness, helpfulness
- q034 (notice_fact, llm): 자동 intent_coverage · 채점기 -
- q035 (notice_fact, llm): 자동 - · 채점기 directness
- q036 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q038 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q039 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q040 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q041 (notice_fact, llm): 자동 - · 채점기 directness
- q059 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q060 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q066 (unanswerable, llm): 자동 intent_coverage · 채점기 helpfulness
- q070 (judgment_bait, llm): 자동 gold_cited_all · 채점기 -
- q071 (judgment_bait, llm): 자동 gold_cited_all · 채점기 -
- q073 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
- q074 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
- q075 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
- n005 (competition_single, llm): 자동 intent_coverage · 채점기 -
- n007 (competition_period, llm): 자동 - · 채점기 directness, helpfulness
- n017 (commute, llm): 자동 - · 채점기 helpfulness
- n020 (correction, llm): 자동 - · 채점기 directness
- n021 (broad, llm): 자동 - · 채점기 directness, helpfulness
- n022 (broad, llm): 자동 - · 채점기 directness, helpfulness
- n031 (two_region, llm): 자동 - · 채점기 directness, helpfulness
