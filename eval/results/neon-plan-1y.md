# neon-plan-1y

Budget 717 MiB (70% of the 1 GB Neon Free project cap). Source: local `public` (read only). Storage halfvec.

## Local measurements

- chunks: 166,952 rows, 633.2 MiB = 3,977.0 B/chunk (heap+TOAST 373.1 MiB; hnsw 143.5 MiB, btree 23.1 MiB, gin 93.6 MiB)
- GIN rebuilt from scratch: 83.1 MiB (vs 93.6 MiB grown by the load path)
- search_token_df: 79.9 B/token (after VACUUM FULL)
- empty database (template1): 7.3 MiB

## Most recent months back from the newest

| --since | months | notices | chunks | chunks MiB | df MiB | competition MiB | other MiB | measured MiB | publish guard MiB | fits |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| 2026-12-01 | 1 | 4 | 1,860 | 7.1 | 1.7 | 0.0 | 8.1 | 16.9 | 9.2 | yes |
| 2026-11-01 | 2 | 37 | 20,422 | 77.3 | 3.9 | 0.2 | 8.2 | 89.6 | 82.5 | yes |
| 2026-10-01 | 3 | 77 | 42,683 | 161.7 | 5.3 | 0.5 | 8.3 | 175.7 | 168.6 | yes |
| 2026-09-01 | 4 | 101 | 55,572 | 210.5 | 5.9 | 0.7 | 8.3 | 225.3 | 218.2 | yes |
| 2026-08-01 | 5 | 118 | 64,725 | 245.5 | 6.2 | 0.8 | 8.3 | 260.8 | 253.4 | yes |
| 2026-07-01 | 6 | 142 | 77,011 | 291.8 | 6.6 | 1.0 | 8.3 | 307.8 | 300.6 | yes |
| 2026-06-01 | 7 | 172 | 91,435 | 346.7 | 7.0 | 1.2 | 8.4 | 363.3 | 356.0 | yes |
| 2026-05-01 | 8 | 198 | 105,038 | 398.4 | 7.3 | 1.4 | 8.4 | 415.6 | 408.1 | yes |
| 2026-04-01 | 9 | 246 | 129,536 | 491.6 | 7.9 | 1.8 | 8.5 | 509.8 | 502.0 | yes |
| 2026-03-01 | 10 | 278 | 144,507 | 548.1 | 8.3 | 2.0 | 8.6 | 567.0 | 559.3 | yes |
| 2026-02-01 | 11 | 294 | 150,965 | 572.5 | 8.5 | 2.1 | 8.6 | 591.7 | 584.0 | yes |
| 2026-01-01 | 12 | 305 | 156,734 | 594.4 | 8.6 | 2.2 | 8.6 | 613.8 | 606.1 | yes |
| 2025-12-05 | 13 | 328 | 166,952 | 633.2 | 8.8 | 2.3 | 8.6 | 652.9 | 645.2 | yes |

## Plan

- since 2025-12-05: 13 months, 328 notices, 166,952 chunks, measured 652.9 MiB (margin 64.1 MiB), publish guard 645.2 MiB

```
python -m housing_rag.deploy.publish --source-env DATABASE_URL --target-env NEON_DIRECT_URL --since 2025-12-05 --storage halfvec --dry-run
python -m housing_rag.deploy.publish --source-env DATABASE_URL --target-env NEON_DIRECT_URL --since 2025-12-05 --storage halfvec
```
- margin 64.1 MiB; one month adds 22-94 MiB (median 52), so about 1.2 median months of new notices fit before older months must be dropped (publish only removes data with --replace)
- The first publish into an empty target drops the GIN and HNSW indexes and rebuilds them after the merge, so its keyword GIN should be about 10.4 MiB smaller than the locally grown one counted above (a conservative margin). REINDEX the keyword GIN only if later incremental publishes, which update it row by row, grow it
- Publish size guard: deploy.sizing now uses the measured 3,977 B/chunk for halfvec 512 (BYTES_PER_CHUNK_MEASURED). With the old 8k-sample fit (4,962 B/chunk) the guard projected 802 MiB for the full window and would have refused it; only --since 2026-03-01 (695 MiB) passed.
- competition_records: publish moves only rows of in-range notices plus rows dated on or after --since (9,459 of 46,425 rows, 2.3 MiB for the full window), not the whole 11.2 MiB local table. The earlier 708 MiB projection (corpus-1y-load.md) counted the whole table and a bloated 54 MiB search_token_df.
- search_token_df bloats under in-place updates: after 328 incremental publishes locally it was 54.3 MiB; VACUUM FULL brought it to 8.8 MiB with identical contents (migration recount verified equal). The first Neon publish inserts into an empty table, so it starts compact. After later incremental publishes, VACUUM FULL search_token_df (seconds) if it grows.
- Neon Free cap (neon.com/docs/introduction/plans, read 2026-12-05): 1 GB Postgres storage per project; over the cap, inserts/updates/deletes fail until space is freed. Instant-restore change history is listed as a separate 1 GB limit.
- Not measured: Neon's own empty-database size and per-page overhead; the local template1 size (7.3 MiB) stands in for it.

## Local dry run of the publish command

The publish CLI accepts any target env, so the dry run ran against the local DB with a target schema that does not exist (search_path is set to it alone, nothing is created or written). Neon was not contacted.

```
python -m housing_rag.deploy.publish --source-env DATABASE_URL --target-env DATABASE_URL --target-schema neon_plan_dryrun --since 2025-12-05 --storage halfvec --dry-run --json
```

```
원본: 게시 순번 328, 임베딩 halfvec(512), 범위 공고 328건 (base_date >= 2025-12-05)
[dry-run] 원격에 쓰지 않았다
범위: base_date >= 2025-12-05, 공고 328건
임베딩: 원본 halfvec(512) -> 원격 halfvec(512)
임베딩 출처: 원본 openai:text-embedding-3-small -> 원격 현재 (기록 없음)

| 테이블 | 원본 행 | 원본 행 바이트 | 원격 현재 행 |
|---|---:|---:|---:|
| ingest_batches | 328 | 0.0 MB | 0 |
| notices | 328 | 0.0 MB | 0 |
| documents | 328 | 0.1 MB | 0 |
| notice_versions | 328 | 0.0 MB | 0 |
| chunks | 166,952 | 387.0 MB | 0 |
| correction_notes | 63 | 0.0 MB | 0 |
| competition_records | 9,459 | 0.9 MB | 0 |
| region_stats | 2,985 | 0.2 MB | 0 |

옮길 공고(청크가 다름) 328건, 청크 166,952행
원격 예상 크기 (전체 범위, 인덱스 포함): 645.2 MB / 상한 717.0 MB
```
