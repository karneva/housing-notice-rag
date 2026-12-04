"""적재 파이프라인의 순수 함수 모음 (계획서 3장).

Spark 작업(spark_job.py)은 이 모듈들의 함수를 문서 단위로 map 한다.
- change_detection: 체크섬으로 신규·변경·동일 문서 분류
- batch: 결정적 배치 ID, 배치 계획, 임베딩 캐시 (재실행 멱등성)
- parse_pdf: PDF → 조항·표 블록 (실패는 격리)
- chunking: 블록 → 청크 (조항·표 단위, 내용 해시 중복 제거)
- versioning: 정정공고 항목 단위 부분 대체
- validation: 게시 전 배치 검증
"""
