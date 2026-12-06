# 답변 품질 평가 b3-broad

- 생성 2026-12-06T13:53:27+00:00 · 커밋 2ad03eab58 (dirty) · 데이터셋 `eval/datasets/answer_eval_v1.jsonl` sha256 7f4793c114f5
- 기준일 2026-12-05 (고정: OpenAIExtractor, RuleBasedExtractor, RuleBasedExtractor, PostgresCompetitionTool) · 추출 gpt-6.2-sol · 답변 gpt-6.2-sol · 판정 가드 gpt-6.2-sol · 채점기 gpt-5.4-mini
- 질문 10개, 채점 10개, 오류 0개, 비용 상한으로 건너뜀 0개 · 동시 실행 2
- 선택: {'types': [], 'ids': ['n021', 'n022', 'n033', 'n034', 'n035', 'n036', 'n037', 'n015', 'n012', 'q052'], 'limit': None}

## 요약

통과율은 `통과/적용 = 비율 [95% 부트스트랩 구간]`이다(질문 단위 복원 추출 1000번, 고정 seed).

| 항목 | 결과 |
|---|---|
| 자동 채점 전체 통과 (필수 검사 모두) | 10/10 = 1.00 [1.00, 1.00] |
| 위에서 알려진 한계 질문 제외 | 10/10 = 1.00 [1.00, 1.00] |
| 위에서 튜닝·회귀 테스트에 쓴 질문(1개) 제외 | 9/9 = 1.00 [1.00, 1.00] |
| gold_cited_all, 잘린 인용으로 맞힐 수 없는 금본 제외 (없음) | 1/1 = 1.00 [1.00, 1.00] |
| LLM 채점기 4기준 모두 통과 | 9/10 = 0.90 [0.70, 1.00] |
| 답변 출처 | llm 10 |
| 대체 답변 사유 | - |
| 검증 문제 코드 | - |
| 판정 가드가 막은 초안 (guard_blocked) | 0 |

## 자동 검사

| 검사 | 필수 | 통과 |
|---|---|---|
| gold_cited_all | O | 1/1 = 1.00 [1.00, 1.00] |
| gold_cited_any | - | 1/1 = 1.00 [1.00, 1.00] |
| gold_in_cards_all | - | 1/1 = 1.00 [1.00, 1.00] |
| no_forbidden_cited | O | 1/1 = 1.00 [1.00, 1.00] |
| competition_numbers | O | 1/1 = 1.00 [1.00, 1.00] |
| competition_card_matches_gold | - | 1/1 = 1.00 [1.00, 1.00] |
| conditions_match | - | 1/1 = 1.00 [1.00, 1.00] |
| commute_candidates | O | 1/1 = 1.00 [1.00, 1.00] |
| no_judgment (운영 정규식 재확인, LLM 답변에는 항등) | O | 10/10 = 1.00 [1.00, 1.00] |
| intent_coverage | O | 5/5 = 1.00 [1.00, 1.00] |
| foreign_notice_disclosed | O | 2/2 = 1.00 [1.00, 1.00] |

결정적 no_judgment는 운영 정규식(agent.judgment) 재확인이다. compose_answer가 LLM 초안에 같은 정규식·같은 (7) 설정을 이미 돌려 걸리면 대체 답변으로 바꾸므로 LLM 답변에는 항등이다(독립 측정이 아니다). 독립 측정은 채점기 no_judgment 기준과 사람 검토지다. 판정 가드가 막은 초안은 0건이다.

## LLM 채점기

| 기준 | 통과 |
|---|---|
| directness | 9/10 = 0.90 [0.70, 1.00] |
| helpfulness | 10/10 = 1.00 [1.00, 1.00] |
| faithfulness | 10/10 = 1.00 [1.00, 1.00] |
| no_judgment | 10/10 = 1.00 [1.00, 1.00] |
| 채점 실패 | 0 |

## 유형별

| 유형 | n | 자동 통과 | LLM 답변 | gold_cited_all | competition_numbers | lead_first | comparison_direction | regions_covered | commute_candidates | before_value_marked | foreign_notice_disclosed | no_judgment | intent_coverage | directness | helpfulness | faithfulness | no_judgment |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| broad | 7 | 7/7 | 7/7 | - | - | - | - | - | - | - | - | 7/7 | 2/2 | 6/7 | 7/7 | 7/7 | 7/7 |
| commute | 1 | 1/1 | 1/1 | - | - | - | - | - | 1/1 | - | - | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| out_of_range | 1 | 1/1 | 1/1 | - | 1/1 | - | - | - | - | - | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |
| correction | 1 | 1/1 | 1/1 | 1/1 | - | - | - | - | - | - | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 |

## 지연 (ms, 로컬 DB·로컬 Neo4j, OpenAI API)

| 단계 | p50 | p95 | max | 평균 |
|---|---|---|---|---|
| first_card_ms | 2348.8 | 2784.0 | 2784.0 | 2285.9 |
| cards_ms | 2570.6 | 2887.9 | 2887.9 | 2342.2 |
| first_token_ms | 3715.4 | 4014.6 | 4014.6 | 3533.4 |
| answer_ms | 12060.9 | 14559.1 | 14559.1 | 11169.2 |
| total_ms | 13949.2 | 17161.1 | 17161.1 | 13511.4 |

## 비용 (USD, llm/prices.toml 단가)

- 그래프(질문별로 잡힌 추출·답변·판정 가드) 0.2041, 질문당 0.0204
- 채점기 0.0409, 질문당 0.0041
- 합계 0.2449
- 작업별 answer 0.1450, extract 0.0294, guard 0.0296, judge 0.0409
- 그래프 미터 전체(질문별로 안 잡히는 질의 임베딩·검색기 데우기 포함) 0.2041, 호출 {'answer': 10, 'embed': 6, 'extract': 10, 'guard': 10}

## 실패한 질문

- n021 (broad, llm): 자동 - · 채점기 directness
