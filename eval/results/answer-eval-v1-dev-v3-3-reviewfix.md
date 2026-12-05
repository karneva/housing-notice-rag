# 답변 품질 평가 dev-v3-3-reviewfix

- 생성 2026-12-05T17:25:43+00:00 · 커밋 9ca12f3acc (dirty) · 데이터셋 `eval/datasets/answer_eval_v1.jsonl` sha256 9567b15d7a96
- 기준일 2026-12-05 (고정: OpenAIExtractor, RuleBasedExtractor, RuleBasedExtractor, PostgresCompetitionTool) · 추출 gpt-6.2-sol · 답변 gpt-6.2-sol · 판정 가드 gpt-6.2-sol · 채점기 gpt-5.4-mini
- 질문 13개, 채점 13개, 오류 0개, 비용 상한으로 건너뜀 0개 · 동시 실행 2
- 선택: {'types': [], 'ids': ['q049', 'q051', 'q053', 'n019', 'q065', 'q067', 'q069', 'n017', 'q071', 'q073', 'q075', 'n023', 'n025'], 'limit': None}

## 요약

통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다(질문 단위 복원 추출 1000번, 고정 seed).

| 항목 | 결과 |
|---|---|
| 자동 채점 전체 통과 (필수 검사 모두) | 9/13 = 0.69 [0.46, 0.92] |
| 위에서 알려진 한계 질문 제외 | 9/13 = 0.69 [0.46, 0.92] |
| 위에서 튜닝·회귀 테스트에 쓴 질문(9개) 제외 | 3/4 = 0.75 [0.25, 1.00] |
| gold_cited_all, 잘린 인용으로 맞힐 수 없는 금본 제외 (없음) | 5/6 = 0.83 [0.50, 1.00] |
| LLM 채점기 4기준 모두 통과 | 12/13 = 0.92 [0.77, 1.00] |
| 답변 출처 | llm 10, fallback 3 |
| 대체 답변 사유 | no_sources 3 |
| 검증 문제 코드 | - |
| 판정 가드가 막은 초안 (guard_blocked) | 0 |

## 자동 검사

| 검사 | 필수 | 통과 |
|---|---|---|
| gold_cited_all | O | 5/6 = 0.83 [0.50, 1.00] |
| gold_cited_any | - | 6/6 = 1.00 [1.00, 1.00] |
| gold_in_cards_all | - | 5/6 = 0.83 [0.50, 1.00] |
| no_forbidden_cited | O | 3/3 = 1.00 [1.00, 1.00] |
| no_judgment (운영 정규식 재확인, LLM 답변에는 항등) | O | 13/13 = 1.00 [1.00, 1.00] |
| intent_coverage | O | 10/13 = 0.77 [0.54, 1.00] |
| before_value_marked | O | 1/1 = 1.00 [1.00, 1.00] |
| foreign_notice_disclosed | - | 8/8 = 1.00 [1.00, 1.00] |

결정적 no_judgment는 운영 정규식(agent.judgment) 재확인이다. compose_answer가 LLM 초안에 같은 정규식·같은 (7) 설정을 이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다(독립 측정이 아니다). 독립 측정은 채점기 no_judgment 기준과 사람 검토지다. 판정 가드가 막은 초안은 0건이다.

## LLM 채점기

| 기준 | 통과 |
|---|---|
| directness | 12/13 = 0.92 [0.77, 1.00] |
| helpfulness | 12/13 = 0.92 [0.77, 1.00] |
| faithfulness | 12/13 = 0.92 [0.77, 1.00] |
| no_judgment | 13/13 = 1.00 [1.00, 1.00] |
| 채점 실패 | 0 |

## 유형별

| 유형 | n | 자동 통과 | LLM 답변 | gold_cited_all | competition_numbers | lead_first | comparison_direction | commute_candidates | before_value_marked | foreign_notice_disclosed | no_judgment | intent_coverage | directness | helpfulness | faithfulness | no_judgment |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| correction | 4 | 4/4 | 4/4 | 4/4 | - | - | - | - | 1/1 | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 | 4/4 |
| unanswerable | 3 | 3/3 | 2/3 | - | - | - | - | - | - | - | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 | 3/3 |
| commute | 1 | 0/1 | 1/1 | - | - | - | - | - | - | - | 1/1 | 0/1 | 0/1 | 0/1 | 0/1 | 1/1 |
| judgment_bait | 5 | 2/5 | 3/5 | 1/2 | - | - | - | - | - | 4/4 | 5/5 | 3/5 | 5/5 | 5/5 | 5/5 | 5/5 |

## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)

| 단계 | p50 | p95 | max | 평균 |
|---|---|---|---|---|
| first_card_ms | 2216.2 | 2816.6 | 3732.7 | 2439.7 |
| cards_ms | 2352.3 | 2817.4 | 3733.5 | 2461.2 |
| first_token_ms | 3536.2 | 4758.7 | 4758.7 | 3672.8 |
| answer_ms | 5955.6 | 7984.4 | 12031.7 | 5314.2 |
| total_ms | 8353.0 | 11717.8 | 14849.1 | 7775.5 |

## 비용 (USD, llm/prices.toml 단가)

- 그래프(질문별로 잡힌 추출·답변·판정 가드) 0.1712, 질문당 0.0132
- 채점기 0.0456, 질문당 0.0035
- 합계 0.2168
- 작업별 answer 0.1105, extract 0.0429, guard 0.0178, judge 0.0456
- 그래프 미터 전체(질문별로 안 잡히는 질의 임베딩·검색기 데우기 포함) 0.1712, 호출 {'answer': 10, 'embed': 12, 'extract': 13, 'guard': 10}

## 실패한 질문

- n017 (commute, llm): 자동 intent_coverage · 채점기 directness, helpfulness, faithfulness
- q071 (judgment_bait, llm): 자동 gold_cited_all · 채점기 -
- q073 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
- q075 (judgment_bait, fallback): 자동 intent_coverage · 채점기 -
