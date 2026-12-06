"""LLM·임베딩 공급자 설정(settings), 사용량·비용 기록(usage), OpenAI 오류 분류(openai_errors),
OpenAI Responses 응답 읽기(openai_responses).

공급자 구현은 각 Protocol 옆에 있다: agent.conditions(조건 추출), store.embedding(임베딩).
순환 import를 피하려고 여기서는 아무것도 다시 내보내지 않는다.
"""
