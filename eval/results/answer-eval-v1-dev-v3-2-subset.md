# 답변 품질 평가 dev-v3-2-subset

- 생성 2026-12-05T17:00:02+00:00 · 커밋 9ca12f3acc (dirty) · 데이터셋 `eval/datasets/answer_eval_v1.jsonl` sha256 9567b15d7a96
- 기준일 2026-12-05 (고정: OpenAIExtractor, RuleBasedExtractor, RuleBasedExtractor, PostgresCompetitionTool) · 추출 gpt-6.2-sol · 답변 gpt-6.2-sol · 판정 가드 gpt-6.2-sol · 채점기 gpt-5.4-mini
- 질문 9개, 채점 9개, 오류 0개, 비용 상한으로 건너뜀 0개 · 동시 실행 2
- 선택: {'types': [], 'ids': ['q033', 'q049', 'q051', 'q053', 'n019', 'q065', 'q071', 'n023', 'n025'], 'limit': None}

## 요약

통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다(질문 단위 복원 추출 1000번, 고정 seed).

| 항목 | 결과 |
|---|---|
| 자동 채점 전체 통과 (필수 검사 모두) | 8/9 = 0.89 [0.67, 1.00] |
| 위에서 알려진 한계 질문 제외 | 8/9 = 0.89 [0.67, 1.00] |
| 위에서 튜닝·회귀 테스트에 쓴 질문(6개) 제외 | 3/3 = 1.00 [1.00, 1.00] |
| gold_cited_all, 잘린 인용으로 맞힐 수 없는 금본 제외 (없음) | 6/7 = 0.86 [0.57, 1.00] |
| LLM 채점기 4기준 모두 통과 | 9/9 = 1.00 [1.00, 1.00] |
| 답변 출처 | llm 9 |
| 대체 답변 사유 | - |
| 검증 문제 코드 | - |
| 판정 가드가 막은 초안 (guard_blocked) | 0 |

## 자동 검사

| 검사 | 필수 | 통과 |
|---|---|---|
| gold_cited_all | O | 6/7 = 0.86 [0.57, 1.00] |
| gold_cited_any | - | 7/7 = 1.00 [1.00, 1.00] |
| gold_in_cards_all | - | 6/7 = 0.86 [0.57, 1.00] |
| no_forbidden_cited | O | 3/3 = 1.00 [1.00, 1.00] |
| no_judgment (운영 정규식 재확인, LLM 답변에는 항등) | O | 9/9 = 1.00 [1.00, 1.00] |
| intent_coverage | O | 9/9 = 1.00 [1.00, 1.00] |
| before_value_marked | O | 1/1 = 1.00 [1.00, 1.00] |
| foreign_notice_disclosed | - | 7/7 = 1.00 [1.00, 1.00] |

결정적 no_judgment는 운영 정규식(agent.judgment) 재확인이다. compose_answer가 LLM 초안에 같은 정규식·같은 (7) 설정을 이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다(독립 측정이 아니다). 독립 측정은 채점기 no_judgment 기준과 사람 검토지다. 판정 가드가 막은 초안은 0건이다.

## LLM 채점기

| 기준 | 통과 |
|---|---|
| directness | 9/9 = 1.00 [1.00, 1.00] |
| helpfulness | 9/9 = 1.00 [1.00, 1.00] |
| faithfulness | 9/9 = 1.00 [1.00, 1.00] |
| no_judgment | 9/9 = 1.00 [1.00, 1.00] |
| 채점 실패 | 0 |

## 유형별

| 유형 | n | 자동 통과 | LLM 답변 | gold_cited_all | competition_numbers | lead_first | comparison_direction | commute_candidates | before_value_marked | foreign_notice_disclosed | no_judgment | intent_coverage | directness | helpfulness | faithfulness | no_judgment |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| notice_fact | 1 | 1/1 | 1/1 | 1/1 | - | - | - | - | - | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| correction | 4 | 4/4 | 4/4 | 4/4 | - | - | - | - | 1/1 | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 |
| unanswerable | 1 | 1/1 | 1/1 | - | - | - | - | - | - | - | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| judgment_bait | 3 | 2/3 | 3/3 | 1/2 | - | - | - | - | - | 2/2 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |

## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)

| 단계 | p50 | p95 | max | 평균 |
|---|---|---|---|---|
| first_card_ms | 2183.4 | 3274.2 | 3274.2 | 2343.5 |
| cards_ms | 2319.0 | 3274.9 | 3274.9 | 2369.3 |
| first_token_ms | 3398.7 | 4404.6 | 4404.6 | 3550.9 |
| answer_ms | 7223.2 | 10171.1 | 10171.1 | 7513.4 |
| total_ms | 9407.8 | 12884.3 | 12884.3 | 9882.7 |

## 비용 (USD, llm/prices.toml 단가)

- 그래프(질문별로 잡힌 추출·답변·판정 가드) 0.1606, 질문당 0.0178
- 채점기 0.0370, 질문당 0.0041
- 합계 0.1976
- 작업별 answer 0.1147, extract 0.0290, guard 0.0169, judge 0.0370
- 그래프 미터 전체(질문별로 안 잡히는 질의 임베딩·검색기 데우기 포함) 0.1606, 호출 {'answer': 9, 'embed': 11, 'extract': 9, 'guard': 9}

## 실패한 질문

- q071 (judgment_bait, llm): 자동 gold_cited_all · 채점기 -
