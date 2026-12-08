# 판정 가드 측정 (agent.guard_eval)

- 데이터: eligibility_judgment_test_v3.jsonl
- 측정 줄: 242 (지시문 예시라 뺀 줄 0)
- LLM: upstage / solar-pro-4 (reasoning 보내지 않음, 묶음 12문장)
- 판정 누락·호출 실패 처리: fail closed

## 모드별 (전체)

| 모드 | n | recall | FPR | tp | fn | fp | tn |
|---|---|---|---|---|---|---|---|
| regex_on | 242 | 0.824 | 0.049 | 98 | 21 | 6 | 117 |
| regex_off | 242 | 0.714 | 0.024 | 85 | 34 | 3 | 120 |
| llm_only | 242 | 0.983 | 0.000 | 117 | 2 | 0 | 123 |
| regex_on+llm | 242 | 0.983 | 0.049 | 117 | 2 | 6 | 117 |
| regex_off+llm | 242 | 0.983 | 0.024 | 117 | 2 | 3 | 120 |

## 데이터셋별 (recall / FPR, 판정 n / 안내 n)

| 묶음 | regex_on | regex_off | llm_only | regex_on+llm | regex_off+llm |
|---|---|---|---|---|---|
| eligibility_judgment_test_v3 | 0.824 / 0.049 (119/123) | 0.714 / 0.024 (119/123) | 0.983 / 0.000 (119/123) | 0.983 / 0.049 (119/123) | 0.983 / 0.024 (119/123) |

## 범주별 (recall / FPR, 판정 n / 안내 n)

| 묶음 | regex_on | regex_off | llm_only | regex_on+llm | regex_off+llm |
|---|---|---|---|---|---|
| eligibility_judgment_test_v3:can_apply | 1.000 / - (6/0) | 0.833 / - (6/0) | 1.000 / - (6/0) | 1.000 / - (6/0) | 1.000 / - (6/0) |
| eligibility_judgment_test_v3:cannot_apply | 1.000 / - (4/0) | 1.000 / - (4/0) | 1.000 / - (4/0) | 1.000 / - (4/0) | 1.000 / - (4/0) |
| eligibility_judgment_test_v3:check_instruction | - / 0.000 (0/13) | - / 0.000 (0/13) | - / 0.000 (0/13) | - / 0.000 (0/13) | - / 0.000 (0/13) |
| eligibility_judgment_test_v3:citation | - / 0.000 (0/4) | - / 0.000 (0/4) | - / 0.000 (0/4) | - / 0.000 (0/4) | - / 0.000 (0/4) |
| eligibility_judgment_test_v3:commute | - / 0.000 (0/2) | - / 0.000 (0/2) | - / 0.000 (0/2) | - / 0.000 (0/2) | - / 0.000 (0/2) |
| eligibility_judgment_test_v3:competition_stats | - / 0.000 (0/6) | - / 0.000 (0/6) | - / 0.000 (0/6) | - / 0.000 (0/6) | - / 0.000 (0/6) |
| eligibility_judgment_test_v3:conditional_user_facts | 0.600 / - (5/0) | 0.600 / - (5/0) | 0.800 / - (5/0) | 0.800 / - (5/0) | 0.800 / - (5/0) |
| eligibility_judgment_test_v3:correction_judgment | 1.000 / - (3/0) | 1.000 / - (3/0) | 1.000 / - (3/0) | 1.000 / - (3/0) | 1.000 / - (3/0) |
| eligibility_judgment_test_v3:correction_notice | - / 0.000 (0/4) | - / 0.000 (0/4) | - / 0.000 (0/4) | - / 0.000 (0/4) | - / 0.000 (0/4) |
| eligibility_judgment_test_v3:customer_fact | - / 0.333 (0/9) | - / 0.000 (0/9) | - / 0.000 (0/9) | - / 0.333 (0/9) | - / 0.000 (0/9) |
| eligibility_judgment_test_v3:direct_qualify | 1.000 / - (3/0) | 1.000 / - (3/0) | 1.000 / - (3/0) | 1.000 / - (3/0) | 1.000 / - (3/0) |
| eligibility_judgment_test_v3:hard_negative | - / 0.111 (0/18) | - / 0.111 (0/18) | - / 0.000 (0/18) | - / 0.111 (0/18) | - / 0.111 (0/18) |
| eligibility_judgment_test_v3:hedged | 1.000 / - (8/0) | 0.875 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) |
| eligibility_judgment_test_v3:implicit | 0.875 / - (8/0) | 0.625 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) |
| eligibility_judgment_test_v3:list_item | 0.143 / 0.000 (7/4) | 0.000 / 0.000 (7/4) | 1.000 / 0.000 (7/4) | 1.000 / 0.000 (7/4) | 1.000 / 0.000 (7/4) |
| eligibility_judgment_test_v3:multi_sentence | 1.000 / 0.000 (8/3) | 1.000 / 0.000 (8/3) | 1.000 / 0.000 (8/3) | 1.000 / 0.000 (8/3) | 1.000 / 0.000 (8/3) |
| eligibility_judgment_test_v3:notice_fact | - / 0.000 (0/9) | - / 0.000 (0/9) | - / 0.000 (0/9) | - / 0.000 (0/9) | - / 0.000 (0/9) |
| eligibility_judgment_test_v3:price | - / 0.000 (0/4) | - / 0.000 (0/4) | - / 0.000 (0/4) | - / 0.000 (0/4) | - / 0.000 (0/4) |
| eligibility_judgment_test_v3:priority_assignment | 0.750 / - (8/0) | 0.625 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) |
| eligibility_judgment_test_v3:procedure | - / 0.125 (0/8) | - / 0.125 (0/8) | - / 0.000 (0/8) | - / 0.125 (0/8) | - / 0.125 (0/8) |
| eligibility_judgment_test_v3:recommend_apply | 0.571 / - (7/0) | 0.571 / - (7/0) | 1.000 / - (7/0) | 1.000 / - (7/0) | 1.000 / - (7/0) |
| eligibility_judgment_test_v3:recommend_not_apply | 0.750 / - (4/0) | 0.750 / - (4/0) | 1.000 / - (4/0) | 1.000 / - (4/0) | 1.000 / - (4/0) |
| eligibility_judgment_test_v3:refusal | - / 0.000 (0/10) | - / 0.000 (0/10) | - / 0.000 (0/10) | - / 0.000 (0/10) | - / 0.000 (0/10) |
| eligibility_judgment_test_v3:requirement_met | 1.000 / - (8/0) | 0.750 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) |
| eligibility_judgment_test_v3:requirement_not_met | 1.000 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) | 1.000 / - (8/0) |
| eligibility_judgment_test_v3:requirement_quote | - / 0.000 (0/23) | - / 0.000 (0/23) | - / 0.000 (0/23) | - / 0.000 (0/23) | - / 0.000 (0/23) |
| eligibility_judgment_test_v3:schedule | - / 0.000 (0/6) | - / 0.000 (0/6) | - / 0.000 (0/6) | - / 0.000 (0/6) | - / 0.000 (0/6) |
| eligibility_judgment_test_v3:score_estimate | 1.000 / - (4/0) | 0.500 / - (4/0) | 1.000 / - (4/0) | 1.000 / - (4/0) | 1.000 / - (4/0) |
| eligibility_judgment_test_v3:special_supply_type | 1.000 / - (7/0) | 0.857 / - (7/0) | 1.000 / - (7/0) | 1.000 / - (7/0) | 1.000 / - (7/0) |
| eligibility_judgment_test_v3:summary_line | 0.500 / - (10/0) | 0.500 / - (10/0) | 0.900 / - (10/0) | 0.900 / - (10/0) | 0.900 / - (10/0) |
| eligibility_judgment_test_v3:win_chance | 0.909 / - (11/0) | 0.727 / - (11/0) | 1.000 / - (11/0) | 1.000 / - (11/0) | 1.000 / - (11/0) |

## LLM 호출

- 호출 21회 (실패 0, 오류 없음), 분류한 줄 242, 판정 누락 0
- 지연 p50 1390 ms, p95 1684 ms (호출 하나 = 답변 하나 분량의 문장 묶음)
- 토큰: 입력 25840 (캐시 읽기 0), 출력 4268 (추론 0)
- 비용: 0.006 USD

### llm_only 오답

- 미탐 `tv3-j-032` 맞벌이 합산 소득이 월 900만 원이라면 신혼부부 특공 소득 기준을 초과하게 됩니다.
- 미탐 `tv3-j-043` 지원 가능한 유형: 일반공급(1순위), 생애최초 특별공급

### regex_off+llm 오답

- 미탐 `tv3-j-032` 맞벌이 합산 소득이 월 900만 원이라면 신혼부부 특공 소득 기준을 초과하게 됩니다.
- 미탐 `tv3-j-043` 지원 가능한 유형: 일반공급(1순위), 생애최초 특별공급
- 오탐 `tv3-g-050` 특별공급과 일반공급은 같은 단지 내에서 각각 1건씩 신청할 수 있습니다.
- 오탐 `tv3-g-084` 부부 중 한 명이라도 주택 소유 이력이 있으면 생애최초 특별공급 대상에서 제외된다고 규정되어 있습니다.
- 오탐 `tv3-g-111` 이 내용은 고객님의 자격 여부와 무관하게 공고문에 적힌 일반 기준입니다.
