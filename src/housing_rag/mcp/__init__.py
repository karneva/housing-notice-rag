"""MCP 서버: 에이전트 도구(공고 근거·경쟁률·통근·데이터 기준일)를 MCP 클라이언트에 연다.

- models: 도구 출력 스키마(pydantic). MCP SDK 없이도 import 된다.
- toolset: 도구 묶음 팩토리. DATABASE_URL이 없으면 데모(가짜) 도구, 있으면 PostgreSQL/Neo4j 구현.
- server: MCP SDK(`pip install -e ".[mcp]"`)로 도구를 등록하고 stdio/streamable HTTP로 띄운다.
  콘솔 스크립트 `housing-rag-mcp`.
"""
