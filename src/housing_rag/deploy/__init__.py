"""배포용 도구: 로컬 게시본을 Neon 같은 원격 PostgreSQL로 옮기고(publish), 용량을 재고(sizing),
원격 DB를 짧게 점검한다(neon_smoke). 모두 로컬에서 수동으로 돌리는 CLI다.

비밀값 규칙: 접속 주소는 환경 변수 이름으로만 받고(.env), 출력·예외 메시지에는 redact를 거친
문자열만 남긴다.
"""
