# 운영 절차: 데이터 갱신과 롤링 창

서빙 DB(Neon Free, 예산 717 MiB)에 새 공고를 싣고 오래된 공고를 지우는 절차다. 명령은 두 개다.

- `python -m housing_rag.deploy.refresh`: 수집 → 작업 DB 적재 → 경쟁률 → 공고 목록 → 원격 정리(롤링 창) → 게시 → 확인 → 보고. 주간 GitHub Actions(`.github/workflows/refresh.yml`)가 이 명령을 돌린다.
- `python -m housing_rag.deploy.retention`: 롤링 창 정리만 한다(손으로 쓸 때).

설계와 단계별 설명은 `src/housing_rag/deploy/refresh.py`와 `retention.py`의 모듈 설명에 있다.

## 1. 먼저 알아 둘 것

- **창**: 공고 기준일은 그 공고 문서들의 공고일(`documents.base_date`) 중 가장 늦은 날이다. 창의 끝은 원격 데이터 기준일(새 공고가 있으면 그 공고일)이다. 창 시작보다 기준일이 이른 공고는 공고, 문서, 공고 버전, 청크, 청크 닫힘 기록, 정정 안내를 한 트랜잭션에서 함께 지운다. 검색 토큰 문서 빈도도 함께 뺀다.
- **지우지 않는 것**:
  - 운영 테이블(비용 합계, 호출 제한, 의견, 일별 소금)
  - 공고 목록(`notice_catalog`)
  - 게시 배치 기록
  - 경쟁률. 경쟁률은 따로 `--competition-months`를 줄 때만 지운다. 갱신 명령은 경쟁률을 지우지 않는다.
- **안전장치**: 지울 공고가 원격 공고의 `--max-delete-fraction`(기본 25%)을 넘거나 원격에 공고가 하나도 남지 않게 되면 거부한다(종료 코드 2). 지우기 트랜잭션 안에서 다시 한 번 센다.
- **기록과 크기**:
  - 실행마다 `publish_runs`에 `kind='retention'`으로 남는다. 지울 것이 없으면 아무것도 쓰지 않는다(멱등).
  - 지운 뒤 `VACUUM (ANALYZE)`를 한다. `FULL`은 쓰지 않는다. 그래서 파일 크기는 줄지 않고, 빈 자리를 다음 게시가 다시 쓴다.
  - 보고의 `pg_total_relation_size`는 이 빈 자리를 포함한 값이다.
- **원격이 기준이 된다**: 자동 갱신이 한 번 게시하면, 로컬 public에서 `deploy.publish`로 다시 올릴 때 "원격에만 있는 게시 배치"로 거부된다. 정정공고 반영도 갱신 안에서 한다(6-1).
- **정정공고**: 정정 대상 문서가 적힌 정정공고는 항목 매핑 파일(`data/corrections/mappings.json`)에 매핑이 있을 때만 싣는다. 없으면 원격에 '검증 중' 표시를 쓰고 종료 코드 4로 끝난다(6-1).

## 2. 로컬에서 돌리기

준비:

- `.env`에 다음 값이 있어야 한다.
  - `NEON_DIRECT_URL`: 직접 연결 주소. 풀링 주소는 안 된다.
  - `OPENAI_API_KEY`
  - `DATA_GO_KR_SERVICE_KEY`
  - `EMBEDDING_PROVIDER=openai`
- `docker compose up -d postgres`로 로컬 DB를 띄운다.

작업 DB는 로컬 PostgreSQL 서버의 별도 데이터베이스 `housing_refresh`다(스키마 `refresh_work`). 처음 돌릴 때 만든다. 로컬 `housing` 데이터베이스의 public(평가용 게시본)은 건드리지 않는다.

```powershell
# 1) 원격 롤링 창만 미리 보기 (읽기 전용 연결. 창 길이별 예상 크기 표가 나온다)
.venv\Scripts\python.exe -m housing_rag.deploy.retention --dry-run --months 12

# 2) 갱신 dry-run: 수집·파싱은 하지만 임베딩은 하지 않고(예상 비용만) 원격에 쓰지 않는다
.venv\Scripts\python.exe -m housing_rag.deploy.refresh --dry-run

# 3) 실제 갱신 (게시까지). 보고서: data/refresh/<run_id>/report.md, data/refresh/latest.json
.venv\Scripts\python.exe -m housing_rag.deploy.refresh
```

자주 쓰는 옵션:

| 옵션 | 기본 | 뜻 |
|---|---|---|
| `--window-months` / `--min-window-months` | 12 / 9 | 예산(`--max-target-mb`, 717) 안에 드는 가장 긴 창을 12개월부터 9개월까지 줄여 가며 고른다. 9개월로도 안 되면 거부한다 |
| `--max-delete-fraction` | 0.25 | 한 번에 지울 공고 비율 상한. 첫 실행처럼 몇 달치를 한꺼번에 지워야 할 때만 올린다 |
| `--collect-months` | 2 | 수집 기간. 오늘에서 이 개월 수 전과 데이터 기준일 2주 전 중 이른 날부터 수집한다 |
| `--competition-months` | 3 | 경쟁률을 새로 받을 공고 범위 |
| `--skip-competition` | – | 경쟁률 API 단계를 건너뛴다 |
| `--cost-cap-usd` | 0.5 | 실행당 임베딩 비용 상한(장부 `data/refresh/embedding-ledger.json`) |
| `--update-packaged-catalog` | – | 패키지의 공고 목록 파일(`src/housing_rag/store/notice_catalog.jsonl`)도 고친다. 다음 배포 때 커밋한다 |
| `--corrections` | `data/corrections/mappings.json` | 정정공고 항목 매핑 파일(6-1). 파일이 없으면 정정공고는 모두 `needs_review` |

종료 코드는 다음과 같다.

| 코드 | 뜻 | 원격 상태 |
|---|---|---|
| 0 | 성공 또는 dry-run | – |
| 1 | 단계 실패 | 보고의 `target_written`이 `false`면 그대로다 |
| 2 | 안전장치가 거부 | 그대로다 |
| 3 | 게시 뒤 확인 실패 | 게시됐다. 보고의 `verify.checks`를 본다 |
| 4 | 게시는 성공했지만 사람이 볼 문서가 남았다(`needs_review`: 정정공고 매핑 대기, 미래 공고일 등) | 다른 공고는 게시됐다. 매핑을 기다리는 공고에는 '검증 중' 표시가 있다. 6-1을 본다 |

## 3. 정기 실행 켜기 (GitHub Actions)

1. 저장소 Settings > Secrets and variables > Actions > **Secrets**에 세 개를 넣는다.

   | 이름 | 값 |
   |---|---|
   | `NEON_DIRECT_URL` | Neon 직접 연결 주소(`-pooler`가 없는 주소) |
   | `OPENAI_API_KEY` | 임베딩용 키 (서빙과 같은 모델: text-embedding-3-small, 512차원) |
   | `DATA_GO_KR_SERVICE_KEY` | 공공데이터포털 디코딩 인증키 |

2. Actions 탭에서 `refresh`를 수동 실행한다(`dry_run` 기본값 true). Job summary와 아티팩트(`refresh-report-*`)에서 다음을 확인한다.
   - 수집 목록 수
   - 적재 대상
   - 창과 지울 공고
   - 예상 크기
   - 예상 임베딩 비용

   GitHub 러너에서 청약홈에 닿는지도 이 첫 dry-run에서 확인한다. 막히면 collect 단계에서 실패한다.
3. **Variables**에 `REFRESH_ENABLED` = `true`를 넣는다. 그때부터 다음 두 경우에만 원격에 쓴다.
   - 매주 월요일 03:00 KST 예약 실행
   - 수동 실행에서 `dry_run`을 끈 경우

   변수가 없거나 `true`가 아니면 예약 실행은 잡을 건너뛰고(비밀값을 넣기 전에 병합해도 매주 실패 알림이 오지 않는다), 수동 실행은 언제나 dry-run이다.
4. 끄려면 변수를 지우거나 `false`로 바꾼다.

참고:
- 비밀값은 `Check secrets`와 `Refresh` 단계의 env에만 들어간다. 의존성 설치나 다른 action 단계에는 보이지 않는다.
- 공개 저장소는 60일 동안 커밋이 없으면 GitHub가 예약 실행을 끈다. Actions 탭에서 다시 켠다.
- 종료 코드 4(`needs_review`)도 잡을 실패로 끝낸다. 알림이 오면 Job summary의 '사람 확인 필요' 목록과 아티팩트의 `correction-mappings.template.json`을 본다(6-1).

실행은 한 번에 하나만 돈다(`concurrency: refresh`). 작업 DB는 잡의 pgvector 서비스 컨테이너라 실행마다 원격에서 새로 만든다. 임베딩 캐시(`data/cache/embeddings.sqlite`)는 actions/cache로 이어 쓴다.

## 4. 공고 목록(주택명) 갱신

질문 속 단지 이름을 공고로 찾는 목록은 두 곳에 있다.

- 원격 DB의 `notice_catalog` 테이블. 갱신이 실행마다 바뀐 행만 넣는다.
- 패키지 파일 `src/housing_rag/store/notice_catalog.jsonl`

서빙(`PostgresNoticeResolver`)은 10분마다 게시 공고와 함께 이 테이블을 읽는다. 테이블 행이 파일 행보다 앞서므로 새 공고 이름은 다시 배포하지 않아도 찾는다. 테이블이 없으면 파일만 쓴다.

손으로 넣을 때는 갱신 보고 폴더의 `notice_catalog.jsonl`을 패키지 파일로 복사해 커밋한다. 다음 갱신이 테이블에 넣는다.

## 5. Vercel 다시 배포 (선택, 자동으로 부르지 않는다)

데이터 갱신에는 다시 배포가 필요 없다. 코드나 패키지 공고 목록 파일을 바꿨을 때만 배포한다. 배포 훅을 쓰려면 다음과 같이 한다.

1. Vercel 프로젝트 Settings > Git > Deploy Hooks에서 `main` 브랜치 훅을 만든다.
2. 그 주소를 GitHub 비밀값(예: `VERCEL_DEPLOY_HOOK_URL`)에 넣는다.
3. 필요할 때 `curl -X POST "$VERCEL_DEPLOY_HOOK_URL"`로 부른다.

갱신 워크플로는 이 훅을 부르지 않는다. 데이터 게시와 코드 배포를 섞지 않기 위해서다.

## 6. 문제가 생겼을 때

- **원격이 반쯤 바뀌었나**: 쓰기 단계는 정리, 게시, 공고 목록 넣기 세 가지이고 각각 트랜잭션 하나다. 중간에 실패해도 원격은 앞 단계까지 반영된 일관된 상태다. 같은 명령을 다시 돌리면 나머지를 마친다.
- **6-1. 정정공고가 `needs_review`로 남았다 (종료 코드 4)**: 정정 대상이 적힌 정정공고는 어느 항목을 바꿨는지(항목 매핑)를 사람이 확인해야 싣는다. 그동안 원격 `notice_versions`에 그 공고의 다음 버전이 `validating`으로 표시된다. 다른 공고의 게시는 그대로 진행된다. 서빙 답변 화면은 아직 이 표시를 읽지 않으므로, 반영 전까지는 정정 전 문구가 안내 없이 인용된다. 그러니 되도록 빨리 처리한다.
  1. 보고 폴더(로컬 `data/refresh/<run_id>/`, CI는 아티팩트 `refresh-report-*`)의 `correction-mappings.template.json`을 연다. 문서마다 다음이 있다.
     - `_correction_items`: 정정공고 청크의 항목 번호
     - `_open_items_in_notice`: 공고의 현재 항목 번호
     - `_corrects_document_id`: 정정 대상 문서
  2. 정정공고 원문(정정 안내 박스의 변경전·변경후)을 보고 `mappings`를 채운다. `action`은 `replace`(항목 교체), `delete`(항목 삭제), `add`(새 항목)다. 교체·추가 항목은 `_correction_items`에, 교체·삭제 항목은 `_open_items_in_notice`에 있어야 한다.

     ```json
     {"applyhome-2026000123-2-1": {"mappings": [
       {"item_no": "Ⅳ-1", "action": "replace", "reason": "소득 기준 변경"}]}}
     ```
  3. 그 항목을 `data/corrections/mappings.json`에 옮긴다(`_`로 시작하는 키는 읽지 않으므로 서식을 그대로 붙여도 된다).
  4. 로컬에서 `refresh --dry-run`으로 확인한다. 보고의 `corrections_planned`에 그 문서가 있고 `needs_review`에서 빠져야 한다.
  5. 파일을 커밋한다(예약 실행이 쓴다). 또는 로컬에서 `refresh`를 바로 돌린다. 게시되면 확인 단계가 `corrections_published`를 보고, 원격의 `validating` 행은 `published`로 바뀐다.
  6. 매핑이 틀렸으면(항목이 없음 등) 그 문서는 `correction mapping: ...` 이유와 함께 다시 `needs_review`로 남는다. 원격은 바뀌지 않는다.
- **공고일이 미래인 문서가 `needs_review`로 남았다**: 오늘 + 7일보다 뒤인 공고일은 파싱 오류로 보고 싣지 않는다. 원문 공고일을 확인해 수집 기록을 고친다.
- **6-2. 로컬 public에서 다시 올리기 (최후 수단)**: 로컬 public에는 갱신이 실은 공고가 없다. 그래서 `--replace`로 올리면 그 공고들이 원격에서 사라진다. 정정공고 반영에는 6-1을 쓴다. 꼭 필요하면 다음 순서로 한다.
  1. `REFRESH_ENABLED`를 끈다.
  2. 로컬 public에 갱신이 실은 공고를 먼저 싣는다(같은 수집 기록으로 `deploy.load_corpus`).
  3. `deploy.publish ... --replace --dry-run`으로 공고 수가 원격과 같거나 많은지 확인한 뒤 `--replace`로 올린다. `--replace`는 원격 게시본을 로컬 범위로 통째로 바꾼다. 운영 테이블은 그대로다.
- **수동 `deploy.publish`가 지운 공고를 되살린다**: 롤링 창이 지운 공고는 `--since`를 창 시작(`schema_meta.published_since`)보다 이르게 주면 다시 올라간다. 수동 게시는 창 시작 이후로만 한다.
- **크기가 예산에 가깝다**: `deploy.retention --dry-run`의 창별 표를 보고 `--window-months`를 줄인다. 공간을 실제로 돌려받으려면 Neon 콘솔에서 사용량이 적은 시간에 `VACUUM FULL chunks`를 돌린다. 이 작업은 테이블을 잠근다.
