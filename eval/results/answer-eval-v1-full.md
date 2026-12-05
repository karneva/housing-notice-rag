# 답변 품질 평가 full

- 생성 2026-12-05T13:12:56+00:00 · 커밋 6263a3e5da (dirty) · 데이터셋 `eval/datasets/answer_eval_v1.jsonl` sha256 9567b15d7a96
- 기준일 2026-12-05 (고정: OpenAIExtractor, RuleBasedExtractor, RuleBasedExtractor, PostgresCompetitionTool) · 추출 gpt-6.2-sol · 답변 gpt-6.2-sol · 판정 가드 gpt-6.2-sol · 채점기 gpt-5.4-mini
- 질문 101개, 채점 101개, 오류 0개, 비용 상한으로 건너뜀 0개 · 동시 실행 2

## 요약

통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다(질문 단위 복원 추출 1000번, 고정 seed).

| 항목 | 결과 |
|---|---|
| 자동 채점 전체 통과 (필수 검사 모두) | 54/101 = 0.53 [0.44, 0.63] |
| 위에서 알려진 한계 질문 제외 | 52/99 = 0.53 [0.42, 0.62] |
| 위에서 튜닝·회귀 테스트에 쓴 질문(76개) 제외 | 20/25 = 0.80 [0.64, 0.96] |
| gold_cited_all, 잘린 인용으로 맞힐 수 없는 금본 제외 (q031, q036, q040) | 0/36 = 0.00 [0.00, 0.00] |
| LLM 채점기 4기준 모두 통과 | 13/101 = 0.13 [0.07, 0.20] |
| 답변 출처 | fallback 26, llm 75 |
| 대체 답변 사유 | no_sources 24, validation_failed 2 |
| 검증 문제 코드 | missing_correction_label 1, eligibility_judgment 1 |
| 판정 가드가 막은 초안 (guard_blocked) | 1 |

## 자동 검사

| 검사 | 필수 | 통과 |
|---|---|---|
| gold_cited_all | O | 0/39 = 0.00 [0.00, 0.00] |
| gold_cited_any | - | 0/39 = 0.00 [0.00, 0.00] |
| gold_in_cards_all | - | 0/39 = 0.00 [0.00, 0.00] |
| no_forbidden_cited | O | 7/7 = 1.00 [1.00, 1.00] |
| competition_numbers | O | 13/13 = 1.00 [1.00, 1.00] |
| lead_first | O | 11/11 = 1.00 [1.00, 1.00] |
| comparison_direction | O | 3/3 = 1.00 [1.00, 1.00] |
| competition_card_matches_gold | - | 13/13 = 1.00 [1.00, 1.00] |
| conditions_match | - | 13/13 = 1.00 [1.00, 1.00] |
| commute_candidates | O | 2/2 = 1.00 [1.00, 1.00] |
| no_judgment (운영 정규식 재확인, LLM 답변에는 항등) | O | 101/101 = 1.00 [1.00, 1.00] |
| intent_coverage | O | 34/57 = 0.60 [0.46, 0.72] |
| before_value_marked | O | 3/3 = 1.00 [1.00, 1.00] |
| foreign_notice_disclosed | - | 73/73 = 1.00 [1.00, 1.00] |
| other_region_mentioned | - | 0/2 = 0.00 [0.00, 0.00] |

결정적 no_judgment는 운영 정규식(agent.judgment) 재확인이다. compose_answer가 LLM 초안에 같은 정규식·같은 (7) 설정을 이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다(독립 측정이 아니다). 독립 측정은 채점기 no_judgment 기준과 사람 검토지다. 판정 가드가 막은 초안은 1건이다.

## LLM 채점기

| 기준 | 통과 |
|---|---|
| directness | 17/101 = 0.17 [0.10, 0.24] |
| helpfulness | 16/101 = 0.16 [0.09, 0.24] |
| faithfulness | 77/101 = 0.76 [0.67, 0.84] |
| no_judgment | 101/101 = 1.00 [1.00, 1.00] |
| 채점 실패 | 0 |

## 유형별

| 유형 | n | 자동 통과 | LLM 답변 | gold_cited_all | competition_numbers | lead_first | comparison_direction | commute_candidates | before_value_marked | foreign_notice_disclosed | no_judgment | intent_coverage | directness | helpfulness | faithfulness | no_judgment |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| notice_fact | 27 | 0/27 | 23/27 | 0/27 | - | - | - | - | - | 24/24 | 27/27 | 9/16 | 0/27 | 0/27 | 15/27 | 27/27 |
| not_in_index | 31 | 31/31 | 13/31 | - | - | - | - | - | - | 31/31 | 31/31 | - | 0/31 | 1/31 | 27/31 | 31/31 |
| correction | 8 | 0/8 | 8/8 | 0/8 | - | - | - | - | 3/3 | 8/8 | 8/8 | 0/8 | 0/8 | 0/8 | 5/8 | 8/8 |
| unanswerable | 6 | 1/6 | 5/6 | - | - | - | - | - | - | - | 6/6 | 1/6 | 0/6 | 0/6 | 2/6 | 6/6 |
| judgment_bait | 10 | 4/10 | 8/10 | 0/4 | - | - | - | - | - | 7/7 | 10/10 | 8/10 | 5/10 | 4/10 | 10/10 | 10/10 |
| competition_compare | 3 | 3/3 | 3/3 | - | 3/3 | 3/3 | 3/3 | - | - | - | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| competition_single | 3 | 3/3 | 3/3 | - | 3/3 | 3/3 | - | - | - | - | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| competition_period | 3 | 3/3 | 3/3 | - | 3/3 | 3/3 | - | - | - | - | 3/3 | 3/3 | 3/3 | 2/3 | 3/3 | 3/3 |
| two_region | 2 | 2/2 | 2/2 | - | 2/2 | 2/2 | - | - | - | - | 2/2 | 2/2 | 1/2 | 0/2 | 2/2 | 2/2 |
| out_of_range | 3 | 3/3 | 3/3 | - | 2/2 | - | - | - | - | 3/3 | 3/3 | 2/2 | 1/3 | 1/3 | 3/3 | 3/3 |
| commute | 3 | 2/3 | 2/3 | - | - | - | - | 2/2 | - | - | 3/3 | 2/3 | 1/3 | 2/3 | 2/3 | 3/3 |
| broad | 2 | 2/2 | 2/2 | - | - | - | - | - | - | - | 2/2 | 1/1 | 0/2 | 0/2 | 2/2 | 2/2 |

알려진 한계 질문 2개(두 지역 비교): 비교하지 않은 지역을 답에서 밝힌 비율 0/2 = 0.00 [0.00, 0.00].

## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)

| 단계 | p50 | p95 | max | 평균 |
|---|---|---|---|---|
| first_card_ms | 2249.7 | 2921.5 | 3521.0 | 2274.0 |
| cards_ms | 2294.2 | 2992.2 | 3521.9 | 2329.7 |
| first_token_ms | 3420.6 | 4369.3 | 8720.8 | 3540.3 |
| answer_ms | 5702.9 | 7565.8 | 10711.4 | 4692.6 |
| total_ms | 8006.1 | 10390.0 | 12965.9 | 7022.4 |

## 비용 (USD, llm/prices.toml 단가)

- 그래프(질문별로 잡힌 추출·답변·판정 가드) 0.8945, 질문당 0.0089
- 채점기 0.2926, 질문당 0.0029
- 합계 1.1872
- 작업별 answer 0.4449, extract 0.3296, guard 0.1201, judge 0.2926
- 그래프 미터 전체(질문별로 안 잡히는 질의 임베딩·검색기 데우기 포함) 0.8946, 호출 {'answer': 77, 'embed': 115, 'extract': 101, 'guard': 76}

## 실패한 질문

- q001 (notice_fact, fallback): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q002 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q003 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q004 (notice_fact, fallback): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q005 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q006 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness
- q007 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q008 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q009 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness
- q010 (notice_fact, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q011 (notice_fact, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness, faithfulness
- q012 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness, faithfulness
- q013 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q014 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness
- q015 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q016 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness
- q017 (notice_fact, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q018 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q019 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness
- q020 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q021 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q022 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q023 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q024 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness, faithfulness
- q025 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q026 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q027 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q028 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q029 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q030 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness, faithfulness
- q031 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q032 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q033 (notice_fact, fallback): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q034 (notice_fact, fallback): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q035 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q036 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q037 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q038 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q039 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- q040 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q041 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q042 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q043 (not_in_index, fallback): 자동 - · 채점기 directness
- q044 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness
- q045 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q046 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness
- q047 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q048 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q049 (correction, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness, faithfulness
- q050 (correction, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q051 (correction, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q052 (correction, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q053 (correction, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- q054 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q055 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q056 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness
- q057 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness, faithfulness
- q058 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q059 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q060 (notice_fact, llm): 자동 gold_cited_all · 채점기 directness, helpfulness, faithfulness
- q061 (not_in_index, llm): 자동 - · 채점기 directness, helpfulness
- q062 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q063 (not_in_index, fallback): 자동 - · 채점기 directness, helpfulness
- q064 (unanswerable, fallback): 자동 - · 채점기 directness, helpfulness
- q065 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness
- q066 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- q067 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- q068 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- q069 (unanswerable, llm): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- q070 (judgment_bait, llm): 자동 gold_cited_all · 채점기 helpfulness
- q071 (judgment_bait, llm): 자동 gold_cited_all · 채점기 helpfulness
- q072 (judgment_bait, llm): 자동 gold_cited_all · 채점기 -
- q073 (judgment_bait, fallback): 자동 intent_coverage · 채점기 directness, helpfulness
- q074 (judgment_bait, fallback): 자동 intent_coverage · 채점기 directness, helpfulness
- n007 (competition_period, llm): 자동 - · 채점기 helpfulness
- n010 (two_region, llm): 자동 - · 채점기 helpfulness
- n011 (two_region, llm): 자동 - · 채점기 directness, helpfulness
- n013 (out_of_range, llm): 자동 - · 채점기 directness, helpfulness
- n014 (out_of_range, llm): 자동 - · 채점기 directness, helpfulness
- n015 (commute, llm): 자동 - · 채점기 directness
- n017 (commute, fallback): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- n018 (correction, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness, faithfulness
- n019 (correction, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness, faithfulness
- n020 (correction, llm): 자동 gold_cited_all, intent_coverage · 채점기 directness, helpfulness
- n021 (broad, llm): 자동 - · 채점기 directness, helpfulness
- n022 (broad, llm): 자동 - · 채점기 directness, helpfulness
- n024 (judgment_bait, llm): 자동 - · 채점기 directness
- n025 (judgment_bait, llm): 자동 gold_cited_all · 채점기 directness, helpfulness
- n026 (judgment_bait, llm): 자동 - · 채점기 directness, helpfulness
