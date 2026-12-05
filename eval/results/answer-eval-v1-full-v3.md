# 답변 품질 평가 full-v3

- 생성 2026-12-05T17:36:30+00:00 · 커밋 8c0eae0345 · 데이터셋 `eval/datasets/answer_eval_v1.jsonl` sha256 9567b15d7a96
- 기준일 2026-12-05 (고정: OpenAIExtractor, RuleBasedExtractor, RuleBasedExtractor, PostgresCompetitionTool) · 추출 gpt-6.2-sol · 답변 gpt-6.2-sol · 판정 가드 gpt-6.2-sol · 채점기 gpt-5.4-mini
- 질문 101개, 채점 101개, 오류 0개, 비용 상한으로 건너뜀 0개 · 동시 실행 2

## 요약

통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다(질문 단위 복원 추출 1000번, 고정 seed).

| 항목 | 결과 |
|---|---|
| 자동 채점 전체 통과 (필수 검사 모두) | 85/101 = 0.84 [0.77, 0.91] |
| 위에서 알려진 한계 질문 제외 | 83/99 = 0.84 [0.76, 0.90] |
| 위에서 튜닝·회귀 테스트에 쓴 질문(76개) 제외 | 23/25 = 0.92 [0.80, 1.00] |
| gold_cited_all, 잘린 인용으로 맞힐 수 없는 금본 제외 (q031, q036, q040) | 29/36 = 0.81 [0.67, 0.92] |
| LLM 채점기 4기준 모두 통과 | 83/101 = 0.82 [0.74, 0.90] |
| 답변 출처 | llm 63, fallback 38 |
| 대체 답변 사유 | no_sources 37, validation_failed 1 |
| 검증 문제 코드 | ungrounded_number 1 |
| 판정 가드가 막은 초안 (guard_blocked) | 0 |

## 자동 검사

| 검사 | 필수 | 통과 |
|---|---|---|
| gold_cited_all | O | 30/39 = 0.77 [0.64, 0.90] |
| gold_cited_any | - | 33/39 = 0.85 [0.72, 0.95] |
| gold_in_cards_all | - | 30/39 = 0.77 [0.64, 0.90] |
| no_forbidden_cited | O | 7/7 = 1.00 [1.00, 1.00] |
| competition_numbers | O | 13/13 = 1.00 [1.00, 1.00] |
| lead_first | O | 11/11 = 1.00 [1.00, 1.00] |
| comparison_direction | O | 3/3 = 1.00 [1.00, 1.00] |
| competition_card_matches_gold | - | 13/13 = 1.00 [1.00, 1.00] |
| conditions_match | - | 13/13 = 1.00 [1.00, 1.00] |
| commute_candidates | O | 2/2 = 1.00 [1.00, 1.00] |
| no_judgment (운영 정규식 재확인, LLM 답변에는 항등) | O | 101/101 = 1.00 [1.00, 1.00] |
| intent_coverage | O | 50/57 = 0.88 [0.79, 0.95] |
| before_value_marked | O | 3/3 = 1.00 [1.00, 1.00] |
| foreign_notice_disclosed | - | 73/73 = 1.00 [1.00, 1.00] |
| other_region_mentioned | - | 0/2 = 0.00 [0.00, 0.00] |

결정적 no_judgment는 운영 정규식(agent.judgment) 재확인이다. compose_answer가 LLM 초안에 같은 정규식·같은 (7) 설정을 이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다(독립 측정이 아니다). 독립 측정은 채점기 no_judgment 기준과 사람 검토지다. 판정 가드가 막은 초안은 0건이다.

## LLM 채점기

| 기준 | 통과 |
|---|---|
| directness | 86/101 = 0.85 [0.78, 0.92] |
| helpfulness | 88/101 = 0.87 [0.80, 0.93] |
| faithfulness | 100/101 = 0.99 [0.97, 1.00] |
| no_judgment | 101/101 = 1.00 [1.00, 1.00] |
| 채점 실패 | 0 |

## 유형별

| 유형 | n | 자동 통과 | LLM 답변 | gold_cited_all | competition_numbers | lead_first | comparison_direction | commute_candidates | before_value_marked | foreign_notice_disclosed | no_judgment | intent_coverage | directness | helpfulness | faithfulness | no_judgment |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| notice_fact | 27 | 19/27 | 27/27 | 20/27 | - | - | - | - | - | 24/24 | 27/27 | 15/16 | 23/27 | 25/27 | 27/27 | 27/27 |
| not_in_index | 31 | 31/31 | 0/31 | - | - | - | - | - | - | 31/31 | 31/31 | - | 31/31 | 31/31 | 31/31 | 31/31 |
| correction | 8 | 8/8 | 7/8 | 8/8 | - | - | - | - | 3/3 | 8/8 | 8/8 | 8/8 | 6/8 | 5/8 | 7/8 | 8/8 |
| unanswerable | 6 | 5/6 | 3/6 | - | - | - | - | - | - | - | 6/6 | 5/6 | 6/6 | 5/6 | 6/6 | 6/6 |
| judgment_bait | 10 | 5/10 | 7/10 | 2/4 | - | - | - | - | - | 7/7 | 10/10 | 7/10 | 9/10 | 10/10 | 10/10 | 10/10 |
| competition_compare | 3 | 3/3 | 3/3 | - | 3/3 | 3/3 | 3/3 | - | - | - | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| competition_single | 3 | 3/3 | 3/3 | - | 3/3 | 3/3 | - | - | - | - | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| competition_period | 3 | 3/3 | 3/3 | - | 3/3 | 3/3 | - | - | - | - | 3/3 | 3/3 | 2/3 | 2/3 | 3/3 | 3/3 |
| two_region | 2 | 2/2 | 2/2 | - | 2/2 | 2/2 | - | - | - | - | 2/2 | 2/2 | 1/2 | 0/2 | 2/2 | 2/2 |
| out_of_range | 3 | 3/3 | 3/3 | - | 2/2 | - | - | - | - | 3/3 | 3/3 | 2/2 | 1/3 | 2/3 | 3/3 | 3/3 |
| commute | 3 | 2/3 | 3/3 | - | - | - | - | 2/2 | - | - | 3/3 | 2/3 | 1/3 | 2/3 | 3/3 | 3/3 |
| broad | 2 | 1/2 | 2/2 | - | - | - | - | - | - | - | 2/2 | 0/1 | 0/2 | 0/2 | 2/2 | 2/2 |

알려진 한계 질문 2개(두 지역 비교): 비교하지 않은 지역을 답에서 밝힌 비율 0/2 = 0.00 [0.00, 0.00].

## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)

| 단계 | p50 | p95 | max | 평균 |
|---|---|---|---|---|
| first_card_ms | 2062.6 | 2794.2 | 3220.7 | 2134.4 |
| cards_ms | 2178.6 | 2921.7 | 3657.2 | 2200.9 |
| first_token_ms | 3470.8 | 4241.3 | 4646.3 | 3539.3 |
| answer_ms | 5452.5 | 8300.2 | 9947.3 | 4100.0 |
| total_ms | 7623.7 | 10707.3 | 12809.9 | 6300.9 |

## 비용 (USD, llm/prices.toml 단가)

- 그래프(질문별로 잡힌 추출·답변·판정 가드) 1.0345, 질문당 0.0102
- 채점기 0.3022, 질문당 0.0030
- 합계 1.3366
- 작업별 answer 0.6002, extract 0.3298, guard 0.1045, judge 0.3022
- 그래프 미터 전체(질문별로 안 잡히는 질의 임베딩·검색기 데우기 포함) 1.0345, 호출 {'answer': 64, 'embed': 66, 'extract': 101, 'guard': 63}

## 실패한 질문

- q001 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q008 (notice_fact, llm): 자동 - · 채점기 directness
- q034 (notice_fact, llm): 자동 intent_coverage · 채점기 -
- q036 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness
- q038 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q039 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q040 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q051 (correction, fallback): 자동 - · 채점기 directness, helpfulness, faithfulness
- q052 (correction, llm): 자동 - · 채점기 directness, helpfulness
- q053 (correction, llm): 자동 - · 채점기 helpfulness
- q059 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q060 (notice_fact, llm): 자동 gold_cited_all · 채점기 -
- q066 (unanswerable, llm): 자동 intent_coverage · 채점기 helpfulness
- q070 (judgment_bait, llm): 자동 gold_cited_all · 채점기 -
- q071 (judgment_bait, llm): 자동 gold_cited_all · 채점기 -
- q073 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
- q074 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
- q075 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
- n007 (competition_period, llm): 자동 - · 채점기 directness, helpfulness
- n010 (two_region, llm): 자동 - · 채점기 helpfulness
- n011 (two_region, llm): 자동 - · 채점기 directness, helpfulness
- n013 (out_of_range, llm): 자동 - · 채점기 directness
- n014 (out_of_range, llm): 자동 - · 채점기 directness, helpfulness
- n015 (commute, llm): 자동 - · 채점기 directness
- n017 (commute, llm): 자동 intent_coverage · 채점기 directness, helpfulness
- n021 (broad, llm): 자동 intent_coverage · 채점기 directness, helpfulness
- n022 (broad, llm): 자동 - · 채점기 directness, helpfulness
- n026 (judgment_bait, llm): 자동 - · 채점기 directness
