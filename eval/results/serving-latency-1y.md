# serving-latency-1y

schema `public`: chunks n_docs=166,531 (searchable), questions=40 (gold 32 + broad 8), service path HybridNoticeSearch.search(k=5), no notice scope, warm = median of 3 after the first call. Latency excludes the query-embedding API call (see embed_ms).

| mode | first p50 / p95 / max ms | warm p50 / p95 / max ms |
|---|---|---|
| keyword | 135.4 / 380.4 / 509.5 | 134.9 / 376.8 / 495.0 |
| vector | 47.8 / 50.3 / 52.5 | 47.7 / 48.1 / 49.1 |
| hybrid | 180.2 / 413.6 / 574.9 | 182.7 / 411.6 / 552.6 |

- keyword matched rows p50 / p95 / max: 1,229.0 / 5,842 / 7,585; ranked: 200.0 / 200 / 200
- keyword arm skipped (no rare token): 2, timeouts: 0
- gold: hybrid warm ms 212.9 / 411.6 / 552.6, matched 1,545.0 / 5,842 / 7,585
- broad: hybrid warm ms 82.0 / 224.7 / 224.7, matched 79.5 / 3,991 / 3,991
- query embedding API (OpenAIEmbedder(text-embedding-3-small, dim=512)) ms p50 / p95: 261.0 / 329.9
- round trip by parameter size (bytes: ms): 8000: 0.42, 10000: 43.91 (the 512-d query vector literal is ~10 KB)
- target hybrid warm p95 < 1,500 ms: met (411.6 ms)

## Old query (all tokens OR, no cap, no timeout) for reference

| id | matched | keyword ms |
|---|---:|---:|
| q061 | 103,328 | 10,167.8 |
| q038 | 136,403 | 11,981.4 |
| n08 | 101,835 | 9,362.5 |

## Findings (2026-12-05)

- Migration path on the loaded 1-year `public`: `apply_migrations` was a no-op (stats row current, 0.02 s); the incrementally maintained df matched a from-scratch count exactly (115,205 tokens, n_docs 166,531). Forcing the recount path (stats row removed) took 44.0 s and produced the identical table; VACUUM FULL shrank `search_token_df` from 54.3 MiB to 8.8 MiB.
- Target met without tuning: hybrid warm p95 is far below 1.5 s, so K/threshold/cap were left at the keyword-track defaults and the Sejong gold comparison was not re-run.
- Generic-plan stall (fixed in this run): the first measurement, with psycopg's default `prepare_threshold=5` (the serving pool keeps it), had 4 keyword timeouts (3.0 s) and hybrid warm p95 545 ms / max 1,668 ms. Questions with the same number of kept tokens share one SQL text, so after 5 runs the statement is server-prepared and PostgreSQL may switch to a generic plan that does not know the tsquery. For q017 that plan was a nested loop running the GIN bitmap scan once per published batch (328 x 27 ms = 9.2 s, vs 323 ms for the custom plan). `HybridNoticeSearch.run_keyword` now executes the keyword query with `prepare=False` (unnamed statement, planned with the real values every time). Re-measured: 0 timeouts, numbers above.
- Vector arm is ~47 ms locally, but EXPLAIN ANALYZE shows 1.4-3.3 ms of execution. The rest is transport: on this Windows + Docker Desktop setup any message over 8 KB costs ~44 ms extra (see the round-trip probe), and the 512-d query vector literal is ~10 KB. This is a local artifact; the Neon latency still needs its own measurement (deploy.neon_smoke or the API).
- Two broad questions (n01 '청약 일정', n02 '신혼부부 특별공급 소득 기준') have no rare token after df filtering, so their keyword arm is skipped and hybrid answers from vectors only.

## Per question

| id | kind | match tok | min | matched | ranked | kw warm | vec warm | hyb first | hyb warm |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| q001 | gold | 16 | 2 | 6,384 | 200 | 376.8 | 47.7 | 413.6 | 411.6 |
| q003 | gold | 12 | 2 | 5,842 | 200 | 495.0 | 48.1 | 574.9 | 552.6 |
| q005 | gold | 9 | 2 | 149 | 149 | 72.1 | 46.9 | 118.1 | 119.7 |
| q008 | gold | 9 | 2 | 798 | 200 | 100.2 | 47.9 | 144.1 | 145.3 |
| q010 | gold | 6 | 2 | 86 | 86 | 27.7 | 46.7 | 75.6 | 76.0 |
| q012 | gold | 8 | 2 | 175 | 175 | 87.8 | 44.6 | 142.8 | 134.1 |
| q015 | gold | 5 | 2 | 0 | 0 | 4.8 | 48.0 | 51.9 | 51.2 |
| q017 | gold | 16 | 2 | 3,457 | 200 | 311.8 | 45.0 | 357.4 | 360.8 |
| q019 | gold | 12 | 2 | 316 | 200 | 117.6 | 47.2 | 164.0 | 173.1 |
| q022 | gold | 9 | 2 | 433 | 200 | 85.9 | 46.6 | 127.7 | 129.5 |
| q024 | gold | 5 | 2 | 44 | 44 | 14.7 | 44.8 | 62.1 | 60.5 |
| q026 | gold | 8 | 2 | 2,658 | 200 | 205.0 | 46.6 | 245.5 | 248.8 |
| q029 | gold | 8 | 2 | 2,800 | 200 | 210.4 | 47.7 | 258.3 | 256.7 |
| q031 | gold | 11 | 2 | 1,031 | 200 | 182.4 | 45.1 | 227.8 | 228.2 |
| q033 | gold | 8 | 2 | 3,812 | 200 | 243.3 | 47.7 | 278.1 | 281.8 |
| q036 | gold | 16 | 2 | 5,733 | 200 | 350.5 | 48.1 | 405.4 | 396.2 |
| q038 | gold | 11 | 2 | 7,585 | 200 | 348.5 | 47.7 | 398.2 | 394.2 |
| q040 | gold | 16 | 2 | 5,841 | 200 | 407.6 | 47.6 | 443.9 | 442.1 |
| q043 | gold | 12 | 2 | 2,326 | 200 | 213.4 | 47.6 | 264.7 | 262.4 |
| q045 | gold | 10 | 2 | 1,427 | 200 | 95.6 | 44.8 | 143.1 | 139.5 |
| q047 | gold | 10 | 2 | 1,727 | 200 | 212.0 | 47.5 | 255.4 | 256.5 |
| q050 | gold | 7 | 2 | 18 | 18 | 11.3 | 48.0 | 56.8 | 56.4 |
| q052 | gold | 16 | 2 | 1,900 | 200 | 316.2 | 49.1 | 363.1 | 359.3 |
| q054 | gold | 13 | 2 | 4,270 | 200 | 355.6 | 47.6 | 390.3 | 391.5 |
| q057 | gold | 16 | 2 | 2,168 | 200 | 296.7 | 48.0 | 362.9 | 373.5 |
| q059 | gold | 12 | 2 | 1,700 | 200 | 194.6 | 47.5 | 229.3 | 223.4 |
| q061 | gold | 12 | 2 | 1,663 | 200 | 134.1 | 47.9 | 177.7 | 180.0 |
| q064 | gold | 11 | 2 | 411 | 200 | 108.8 | 47.5 | 153.0 | 153.8 |
| q066 | gold | 15 | 2 | 625 | 200 | 135.8 | 47.8 | 182.8 | 187.2 |
| q068 | gold | 6 | 2 | 12 | 12 | 9.1 | 48.1 | 53.9 | 56.1 |
| q071 | gold | 12 | 2 | 510 | 200 | 117.2 | 48.0 | 166.8 | 164.5 |
| q073 | gold | 13 | 2 | 823 | 200 | 157.5 | 46.5 | 202.4 | 202.5 |
| n01 | broad | 0 | 1 | 0 | 0 | 1.0 | 48.1 | 47.9 | 47.5 |
| n02 | broad | 0 | 1 | 0 | 0 | 1.3 | 47.4 | 47.6 | 47.9 |
| n03 | broad | 2 | 2 | 3 | 3 | 6.4 | 48.3 | 52.5 | 52.4 |
| n04 | broad | 2 | 2 | 3 | 3 | 6.7 | 47.8 | 52.4 | 52.1 |
| n05 | broad | 3 | 2 | 3,208 | 200 | 141.8 | 47.5 | 187.6 | 185.3 |
| n06 | broad | 2 | 2 | 156 | 156 | 62.8 | 47.7 | 110.4 | 111.5 |
| n07 | broad | 6 | 2 | 2,129 | 200 | 116.2 | 47.8 | 166.8 | 166.6 |
| n08 | broad | 7 | 2 | 3,991 | 200 | 182.7 | 47.6 | 225.7 | 224.7 |

## EXPLAIN (ANALYZE, BUFFERS) q061 (matched 1663)

keyword:

```
Limit  (cost=4551.26..4551.31 rows=20 width=931) (actual time=126.103..126.110 rows=20 loops=1)
  Buffers: shared hit=13556 read=374
  ->  Sort  (cost=4551.26..4551.49 rows=91 width=931) (actual time=126.102..126.108 rows=20 loops=1)
        Sort Method: top-N heapsort  Memory: 61kB
        Buffers: shared hit=13556 read=374
        ->  Nested Loop  (cost=3504.01..4548.84 rows=91 width=931) (actual time=80.453..125.957 rows=200 loops=1)
              Buffers: shared hit=13556 read=374
              ->  Seq Scan on serving_pointer sp  (cost=0.00..1.01 rows=1 width=0) (actual time=0.004..0.006 rows=1 loops=1)
                    Filter: (id = 1)
                    Buffers: shared hit=1
              ->  Nested Loop Left Join  (cost=3504.01..4318.96 rows=91 width=927) (actual time=80.285..82.312 rows=200 loops=1)
                    Buffers: shared hit=13444 read=374
                    ->  Nested Loop  (cost=3503.74..4292.56 rows=91 width=923) (actual time=80.279..81.972 rows=200 loops=1)
                          Buffers: shared hit=12844 read=374
                          ->  Nested Loop  (cost=3503.47..4266.12 rows=91 width=914) (actual time=80.271..81.516 rows=200 loops=1)
                                Buffers: shared hit=12244 read=374
                                ->  Nested Loop  (cost=3503.19..4239.72 rows=91 width=933) (actual time=80.262..81.160 rows=200 loops=1)
                                      Buffers: shared hit=11843 read=374
                                      ->  Limit  (cost=3502.77..3503.00 rows=91 width=16) (actual time=80.252..80.295 rows=200 loops=1)
                                            Buffers: shared hit=11068 read=349
                                            ->  Sort  (cost=3502.77..3503.00 rows=91 width=16) (actual time=80.252..80.276 rows=200 loops=1)
                                                  Sort Method: top-N heapsort  Memory: 33kB
                                                  Buffers: shared hit=11068 read=349
                                                  ->  Nested Loop  (cost=1764.00..3499.81 rows=91 width=16) (actual time=6.107..80.037 rows=1663 lo...
                                                        Join Filter: (b_1.publish_seq <= sp_1.publish_seq)
                                                        Buffers: shared hit=11068 read=349
                                                        ->  Seq Scan on serving_pointer sp_1  (cost=0.00..1.01 rows=1 width=8) (actual time=0.001.....
                                                              Filter: (id = 1)
                                                              Buffers: shared hit=1
                                                        ->  Hash Join  (cost=1764.00..3479.25 rows=272 width=540) (actual time=6.087..9.168 rows=16...
                                                              Hash Cond: (c_1.batch_id = b_1.batch_id)
                                                              Buffers: shared hit=1629 read=211
                                                              ->  Bitmap Heap Scan on chunks c_1  (cost=1749.62..3464.14 rows=272 width=551) (actua...
                                                                    Rows Removed by Filter: 3
                                                                    Heap Blocks: exact=1392
                                                                    Buffers: shared hit=1622 read=211
                                                                    ->  Bitmap Index Scan on chunks_search_tokens_expr_gin  (cost=0.00..1749.55 row...
                                                                          Buffers: shared hit=432 read=9
                                                              ->  Hash  (cost=10.28..10.28 rows=328 width=27) (actual time=0.048..0.049 rows=328 lo...
                                                                    Buckets: 1024  Batches: 1  Memory Usage: 29kB
                                                                    Buffers: shared hit=7
                                                                    ->  Seq Scan on ingest_batches b_1  (cost=0.00..10.28 rows=328 width=27) (actua...
                                                                          Buffers: shared hit=7
                                      ->  Index Scan using chunks_pkey on chunks c  (cost=0.42..8.09 rows=1 width=933) (actual time=0.003..0.003 ro...
                                            Index Cond: (id = c_1.id)
                                            Buffers: shared hit=775 read=25
                                ->  Index Only Scan using ingest_batches_pkey on ingest_batches b  (cost=0.27..0.29 rows=1 width=19) (actual time=0...
                                      Index Cond: (batch_id = c.batch_id)
                                      Heap Fetches: 0
                                      Buffers: shared hit=401
                          ->  Index Scan using documents_pkey on documents d  (cost=0.27..0.29 rows=1 width=40) (actual time=0.002..0.002 rows=1 lo...
                                Index Cond: (document_id = c.document_id)
                                Buffers: shared hit=600
                    ->  Index Scan using notices_pkey on notices n  (cost=0.27..0.29 rows=1 width=15) (actual time=0.001..0.001 rows=1 loops=200)
                          Index Cond: (notice_id = c.notice_id)
                          Buffers: shared hit=600
Planning:
  Buffers: shared hit=45
Planning Time: 1.200 ms
Execution Time: 126.172 ms
```

vector:

```
Limit  (cost=639.15..720.04 rows=20 width=943) (actual time=2.463..2.614 rows=20 loops=1)
  Buffers: shared hit=943 read=399
  ->  Nested Loop Left Join  (cost=639.15..223430.60 rows=55087 width=943) (actual time=2.462..2.612 rows=20 loops=1)
        Buffers: shared hit=943 read=399
        ->  Nested Loop  (cost=638.87..221409.62 rows=55087 width=1525) (actual time=2.456..2.568 rows=20 loops=1)
              Buffers: shared hit=883 read=399
              ->  Nested Loop  (cost=638.58..219939.41 rows=55087 width=1516) (actual time=2.449..2.512 rows=20 loops=1)
                    Join Filter: (b.publish_seq <= sp.publish_seq)
                    Buffers: shared hit=823 read=399
                    ->  Nested Loop  (cost=638.58..217459.47 rows=165262 width=1524) (actual time=2.443..2.502 rows=20 loops=1)
                          Buffers: shared hit=822 read=399
                          ->  Index Scan using chunks_embedding_hnsw on chunks c  (cost=638.30..213239.95 rows=165262 width=1535) (actual time=2.43...
                                Order By: (embedding <=> '[-0.0075531006,0.028320312,0.022903442,-0.019363403,-0.028900146,0.06524658,0.024291992,0...
                                Buffers: shared hit=762 read=399
                          ->  Memoize  (cost=0.28..0.30 rows=1 width=27) (actual time=0.002..0.002 rows=1 loops=20)
                                Cache Key: c.batch_id
                                Cache Mode: logical
                                Hits: 0  Misses: 20  Evictions: 0  Overflows: 0  Memory Usage: 3kB
                                Buffers: shared hit=60
                                ->  Index Scan using ingest_batches_pkey on ingest_batches b  (cost=0.27..0.29 rows=1 width=27) (actual time=0.001....
                                      Index Cond: (batch_id = c.batch_id)
                                      Buffers: shared hit=60
                    ->  Materialize  (cost=0.00..1.02 rows=1 width=8) (actual time=0.000..0.000 rows=1 loops=20)
                          Buffers: shared hit=1
                          ->  Seq Scan on serving_pointer sp  (cost=0.00..1.01 rows=1 width=8) (actual time=0.005..0.005 rows=1 loops=1)
                                Filter: (id = 1)
                                Buffers: shared hit=1
              ->  Memoize  (cost=0.28..0.30 rows=1 width=40) (actual time=0.003..0.003 rows=1 loops=20)
                    Cache Key: c.document_id
                    Cache Mode: logical
                    Hits: 0  Misses: 20  Evictions: 0  Overflows: 0  Memory Usage: 4kB
                    Buffers: shared hit=60
                    ->  Index Scan using documents_pkey on documents d  (cost=0.27..0.29 rows=1 width=40) (actual time=0.002..0.002 rows=1 loops=20)
                          Index Cond: (document_id = c.document_id)
                          Buffers: shared hit=60
        ->  Memoize  (cost=0.28..0.30 rows=1 width=15) (actual time=0.002..0.002 rows=1 loops=20)
              Cache Key: c.notice_id
              Cache Mode: logical
              Hits: 0  Misses: 20  Evictions: 0  Overflows: 0  Memory Usage: 3kB
              Buffers: shared hit=60
              ->  Index Scan using notices_pkey on notices n  (cost=0.27..0.29 rows=1 width=15) (actual time=0.001..0.001 rows=1 loops=20)
                    Index Cond: (notice_id = c.notice_id)
                    Buffers: shared hit=60
Planning:
  Buffers: shared hit=25
Planning Time: 0.745 ms
Execution Time: 2.667 ms
```


## EXPLAIN (ANALYZE, BUFFERS) q038 (matched 7585)

keyword:

```
Limit  (cost=12438.14..12438.19 rows=20 width=931) (actual time=338.650..338.893 rows=20 loops=1)
  Buffers: shared hit=32650 read=3257
  ->  Sort  (cost=12438.14..12438.64 rows=200 width=931) (actual time=338.649..338.890 rows=20 loops=1)
        Sort Method: top-N heapsort  Memory: 91kB
        Buffers: shared hit=32650 read=3257
        ->  Nested Loop  (cost=10183.45..12432.82 rows=200 width=931) (actual time=264.914..338.707 rows=200 loops=1)
              Buffers: shared hit=32650 read=3257
              ->  Seq Scan on serving_pointer sp  (cost=0.00..1.01 rows=1 width=0) (actual time=0.006..0.009 rows=1 loops=1)
                    Filter: (id = 1)
                    Buffers: shared hit=1
              ->  Nested Loop Left Join  (cost=10183.45..11928.80 rows=200 width=927) (actual time=263.706..266.630 rows=200 loops=1)
                    Buffers: shared hit=32364 read=3257
                    ->  Nested Loop  (cost=10183.17..11870.79 rows=200 width=923) (actual time=263.700..266.254 rows=200 loops=1)
                          Buffers: shared hit=31764 read=3257
                          ->  Nested Loop  (cost=10182.90..11812.71 rows=200 width=914) (actual time=263.692..265.689 rows=200 loops=1)
                                Buffers: shared hit=31170 read=3251
                                ->  Nested Loop  (cost=10182.63..11754.71 rows=200 width=933) (actual time=263.684..265.310 rows=200 loops=1)
                                      Buffers: shared hit=30770 read=3250
                                      ->  Limit  (cost=10182.21..10205.21 rows=200 width=16) (actual time=263.670..264.005 rows=200 loops=1)
                                            Buffers: shared hit=30101 read=3119
                                            ->  Gather Merge  (cost=10182.21..10217.97 rows=311 width=16) (actual time=263.669..263.981 rows=200 lo...
                                                  Workers Planned: 1
                                                  Workers Launched: 1
                                                  Buffers: shared hit=30101 read=3119
                                                  ->  Sort  (cost=9182.20..9182.98 rows=311 width=16) (actual time=256.618..256.638 rows=152 loops=2)
                                                        Sort Method: top-N heapsort  Memory: 36kB
                                                        Buffers: shared hit=30101 read=3119
                                                        Worker 0:  Sort Method: top-N heapsort  Memory: 36kB
                                                        ->  Hash Join  (cost=1484.03..9169.32 rows=311 width=16) (actual time=10.851..256.044 rows=...
                                                              Hash Cond: (c_1.batch_id = b_1.batch_id)
                                                              Buffers: shared hit=30089 read=3116
                                                              ->  Parallel Bitmap Heap Scan on chunks c_1  (cost=1467.28..9095.43 rows=933 width=55...
                                                                    Rows Removed by Filter: 8
                                                                    Heap Blocks: exact=2259
                                                                    Buffers: shared hit=2105 read=2855
                                                                    ->  Bitmap Index Scan on chunks_search_tokens_expr_gin  (cost=0.00..1466.88 row...
                                                                          Buffers: shared hit=432 read=29
                                                              ->  Hash  (cost=15.39..15.39 rows=109 width=19) (actual time=0.077..0.079 rows=328 lo...
                                                                    Buckets: 1024  Batches: 1  Memory Usage: 25kB
                                                                    Buffers: shared hit=12 read=4
                                                                    ->  Nested Loop  (cost=0.00..15.39 rows=109 width=19) (actual time=0.011..0.052...
                                                                          Join Filter: (b_1.publish_seq <= sp_1.publish_seq)
                                                                          Buffers: shared hit=12 read=4
                                                                          ->  Seq Scan on serving_pointer sp_1  (cost=0.00..1.01 rows=1 width=8) (a...
                                                                                Filter: (id = 1)
                                                                                Buffers: shared hit=2
                                                                          ->  Seq Scan on ingest_batches b_1  (cost=0.00..10.28 rows=328 width=27) ...
                                                                                Buffers: shared hit=10 read=4
                                      ->  Index Scan using chunks_pkey on chunks c  (cost=0.42..7.74 rows=1 width=933) (actual time=0.005..0.005 ro...
                                            Index Cond: (id = c_1.id)
                                            Buffers: shared hit=669 read=131
                                ->  Index Only Scan using ingest_batches_pkey on ingest_batches b  (cost=0.27..0.29 rows=1 width=19) (actual time=0...
                                      Index Cond: (batch_id = c.batch_id)
                                      Heap Fetches: 0
                                      Buffers: shared hit=400 read=1
                          ->  Index Scan using documents_pkey on documents d  (cost=0.27..0.29 rows=1 width=40) (actual time=0.002..0.002 rows=1 lo...
                                Index Cond: (document_id = c.document_id)
                                Buffers: shared hit=594 read=6
                    ->  Index Scan using notices_pkey on notices n  (cost=0.27..0.29 rows=1 width=15) (actual time=0.001..0.001 rows=1 loops=200)
                          Index Cond: (notice_id = c.notice_id)
                          Buffers: shared hit=600
Planning:
  Buffers: shared hit=28 read=17
Planning Time: 1.260 ms
Execution Time: 338.975 ms
```

vector:

```
Limit  (cost=639.15..720.04 rows=20 width=943) (actual time=2.543..2.715 rows=20 loops=1)
  Buffers: shared hit=712 read=990
  ->  Nested Loop Left Join  (cost=639.15..223430.60 rows=55087 width=943) (actual time=2.542..2.713 rows=20 loops=1)
        Buffers: shared hit=712 read=990
        ->  Nested Loop  (cost=638.87..221409.62 rows=55087 width=1525) (actual time=2.535..2.634 rows=20 loops=1)
              Buffers: shared hit=634 read=987
              ->  Nested Loop  (cost=638.58..219939.41 rows=55087 width=1516) (actual time=2.528..2.594 rows=20 loops=1)
                    Join Filter: (b.publish_seq <= sp.publish_seq)
                    Buffers: shared hit=595 read=987
                    ->  Nested Loop  (cost=638.58..217459.47 rows=165262 width=1524) (actual time=2.521..2.583 rows=20 loops=1)
                          Buffers: shared hit=594 read=987
                          ->  Index Scan using chunks_embedding_hnsw on chunks c  (cost=638.30..213239.95 rows=165262 width=1535) (actual time=2.50...
                                Order By: (embedding <=> '[0.045562744,0.027542114,0.08068848,0.010795593,0.017471313,-0.043792725,-0.01675415,0.03...
                                Buffers: shared hit=555 read=987
                          ->  Memoize  (cost=0.28..0.30 rows=1 width=27) (actual time=0.002..0.002 rows=1 loops=20)
                                Cache Key: c.batch_id
                                Cache Mode: logical
                                Hits: 7  Misses: 13  Evictions: 0  Overflows: 0  Memory Usage: 2kB
                                Buffers: shared hit=39
                                ->  Index Scan using ingest_batches_pkey on ingest_batches b  (cost=0.27..0.29 rows=1 width=27) (actual time=0.002....
                                      Index Cond: (batch_id = c.batch_id)
                                      Buffers: shared hit=39
                    ->  Materialize  (cost=0.00..1.02 rows=1 width=8) (actual time=0.000..0.000 rows=1 loops=20)
                          Buffers: shared hit=1
                          ->  Seq Scan on serving_pointer sp  (cost=0.00..1.01 rows=1 width=8) (actual time=0.005..0.005 rows=1 loops=1)
                                Filter: (id = 1)
                                Buffers: shared hit=1
              ->  Memoize  (cost=0.28..0.30 rows=1 width=40) (actual time=0.002..0.002 rows=1 loops=20)
                    Cache Key: c.document_id
                    Cache Mode: logical
                    Hits: 7  Misses: 13  Evictions: 0  Overflows: 0  Memory Usage: 3kB
                    Buffers: shared hit=39
                    ->  Index Scan using documents_pkey on documents d  (cost=0.27..0.29 rows=1 width=40) (actual time=0.002..0.002 rows=1 loops=13)
                          Index Cond: (document_id = c.document_id)
                          Buffers: shared hit=39
        ->  Memoize  (cost=0.28..0.30 rows=1 width=15) (actual time=0.001..0.001 rows=1 loops=20)
              Cache Key: c.notice_id
              Cache Mode: logical
              Hits: 7  Misses: 13  Evictions: 0  Overflows: 0  Memory Usage: 2kB
              Buffers: shared hit=39
              ->  Index Scan using notices_pkey on notices n  (cost=0.27..0.29 rows=1 width=15) (actual time=0.001..0.001 rows=1 loops=13)
                    Index Cond: (notice_id = c.notice_id)
                    Buffers: shared hit=39
Planning:
  Buffers: shared hit=24 read=1
Planning Time: 0.666 ms
Execution Time: 2.757 ms
```


## EXPLAIN (ANALYZE, BUFFERS) n08 (matched 3991)

keyword:

```
Limit  (cost=3029.80..3029.85 rows=20 width=931) (actual time=181.158..181.169 rows=20 loops=1)
  Buffers: shared hit=9136 read=2525
  ->  Sort  (cost=3029.80..3030.00 rows=80 width=931) (actual time=181.158..181.167 rows=20 loops=1)
        Sort Method: top-N heapsort  Memory: 71kB
        Buffers: shared hit=9136 read=2525
        ->  Nested Loop  (cost=2105.04..3027.68 rows=80 width=931) (actual time=130.357..181.018 rows=200 loops=1)
              Buffers: shared hit=9136 read=2525
              ->  Seq Scan on serving_pointer sp  (cost=0.00..1.01 rows=1 width=0) (actual time=0.003..0.007 rows=1 loops=1)
                    Filter: (id = 1)
                    Buffers: shared hit=1
              ->  Nested Loop Left Join  (cost=2105.04..2825.46 rows=80 width=927) (actual time=129.678..131.648 rows=200 loops=1)
                    Buffers: shared hit=9042 read=2525
                    ->  Nested Loop  (cost=2104.77..2802.25 rows=80 width=923) (actual time=129.670..131.311 rows=200 loops=1)
                          Buffers: shared hit=8442 read=2525
                          ->  Nested Loop  (cost=2104.50..2779.01 rows=80 width=914) (actual time=129.652..130.810 rows=200 loops=1)
                                Buffers: shared hit=7848 read=2519
                                ->  Nested Loop  (cost=2104.22..2755.80 rows=80 width=933) (actual time=129.640..130.485 rows=200 loops=1)
                                      Buffers: shared hit=7448 read=2518
                                      ->  Limit  (cost=2103.80..2104.00 rows=80 width=16) (actual time=129.627..129.678 rows=200 loops=1)
                                            Buffers: shared hit=6691 read=2475
                                            ->  Sort  (cost=2103.80..2104.00 rows=80 width=16) (actual time=129.627..129.660 rows=200 loops=1)
                                                  Sort Method: top-N heapsort  Memory: 36kB
                                                  Buffers: shared hit=6691 read=2475
                                                  ->  Nested Loop  (cost=572.45..2101.27 rows=80 width=16) (actual time=4.780..129.114 rows=3991 lo...
                                                        Join Filter: (b_1.publish_seq <= sp_1.publish_seq)
                                                        Buffers: shared hit=6691 read=2475
                                                        ->  Seq Scan on serving_pointer sp_1  (cost=0.00..1.01 rows=1 width=8) (actual time=0.001.....
                                                              Filter: (id = 1)
                                                              Buffers: shared hit=1
                                                        ->  Hash Join  (cost=572.45..2089.07 rows=239 width=540) (actual time=4.752..13.292 rows=39...
                                                              Hash Cond: (c_1.batch_id = b_1.batch_id)
                                                              Buffers: shared hit=1090 read=2363
                                                              ->  Bitmap Heap Scan on chunks c_1  (cost=558.07..2074.06 rows=239 width=551) (actual...
                                                                    Rows Removed by Filter: 25
                                                                    Heap Blocks: exact=3249
                                                                    Buffers: shared hit=1087 read=2359
                                                                    ->  Bitmap Index Scan on chunks_search_tokens_expr_gin  (cost=0.00..558.01 rows...
                                                                          Buffers: shared hit=176 read=21
                                                              ->  Hash  (cost=10.28..10.28 rows=328 width=27) (actual time=0.057..0.059 rows=328 lo...
                                                                    Buckets: 1024  Batches: 1  Memory Usage: 29kB
                                                                    Buffers: shared hit=3 read=4
                                                                    ->  Seq Scan on ingest_batches b_1  (cost=0.00..10.28 rows=328 width=27) (actua...
                                                                          Buffers: shared hit=3 read=4
                                      ->  Index Scan using chunks_pkey on chunks c  (cost=0.42..8.14 rows=1 width=933) (actual time=0.003..0.003 ro...
                                            Index Cond: (id = c_1.id)
                                            Buffers: shared hit=757 read=43
                                ->  Index Only Scan using ingest_batches_pkey on ingest_batches b  (cost=0.27..0.29 rows=1 width=19) (actual time=0...
                                      Index Cond: (batch_id = c.batch_id)
                                      Heap Fetches: 0
                                      Buffers: shared hit=400 read=1
                          ->  Index Scan using documents_pkey on documents d  (cost=0.27..0.29 rows=1 width=40) (actual time=0.002..0.002 rows=1 lo...
                                Index Cond: (document_id = c.document_id)
                                Buffers: shared hit=594 read=6
                    ->  Index Scan using notices_pkey on notices n  (cost=0.27..0.29 rows=1 width=15) (actual time=0.001..0.001 rows=1 loops=200)
                          Index Cond: (notice_id = c.notice_id)
                          Buffers: shared hit=600
Planning:
  Buffers: shared hit=27 read=18
Planning Time: 1.018 ms
Execution Time: 181.250 ms
```

vector:

```
Limit  (cost=639.15..720.04 rows=20 width=943) (actual time=1.471..1.640 rows=20 loops=1)
  Buffers: shared hit=396 read=648
  ->  Nested Loop Left Join  (cost=639.15..223430.60 rows=55087 width=943) (actual time=1.471..1.638 rows=20 loops=1)
        Buffers: shared hit=396 read=648
        ->  Nested Loop  (cost=638.87..221409.62 rows=55087 width=1525) (actual time=1.463..1.594 rows=20 loops=1)
              Buffers: shared hit=336 read=648
              ->  Nested Loop  (cost=638.58..219939.41 rows=55087 width=1516) (actual time=1.456..1.536 rows=20 loops=1)
                    Join Filter: (b.publish_seq <= sp.publish_seq)
                    Buffers: shared hit=278 read=646
                    ->  Nested Loop  (cost=638.58..217459.47 rows=165262 width=1524) (actual time=1.448..1.525 rows=20 loops=1)
                          Buffers: shared hit=277 read=646
                          ->  Index Scan using chunks_embedding_hnsw on chunks c  (cost=638.30..213239.95 rows=165262 width=1535) (actual time=1.43...
                                Order By: (embedding <=> '[0.031799316,0.02746582,0.035491943,-0.043304443,-0.014671326,-0.010871887,-0.054840088,0...
                                Buffers: shared hit=217 read=646
                          ->  Memoize  (cost=0.28..0.30 rows=1 width=27) (actual time=0.002..0.002 rows=1 loops=20)
                                Cache Key: c.batch_id
                                Cache Mode: logical
                                Hits: 0  Misses: 20  Evictions: 0  Overflows: 0  Memory Usage: 3kB
                                Buffers: shared hit=60
                                ->  Index Scan using ingest_batches_pkey on ingest_batches b  (cost=0.27..0.29 rows=1 width=27) (actual time=0.001....
                                      Index Cond: (batch_id = c.batch_id)
                                      Buffers: shared hit=60
                    ->  Materialize  (cost=0.00..1.02 rows=1 width=8) (actual time=0.000..0.000 rows=1 loops=20)
                          Buffers: shared hit=1
                          ->  Seq Scan on serving_pointer sp  (cost=0.00..1.01 rows=1 width=8) (actual time=0.005..0.005 rows=1 loops=1)
                                Filter: (id = 1)
                                Buffers: shared hit=1
              ->  Memoize  (cost=0.28..0.30 rows=1 width=40) (actual time=0.003..0.003 rows=1 loops=20)
                    Cache Key: c.document_id
                    Cache Mode: logical
                    Hits: 0  Misses: 20  Evictions: 0  Overflows: 0  Memory Usage: 4kB
                    Buffers: shared hit=58 read=2
                    ->  Index Scan using documents_pkey on documents d  (cost=0.27..0.29 rows=1 width=40) (actual time=0.002..0.002 rows=1 loops=20)
                          Index Cond: (document_id = c.document_id)
                          Buffers: shared hit=58 read=2
        ->  Memoize  (cost=0.28..0.30 rows=1 width=15) (actual time=0.002..0.002 rows=1 loops=20)
              Cache Key: c.notice_id
              Cache Mode: logical
              Hits: 0  Misses: 20  Evictions: 0  Overflows: 0  Memory Usage: 3kB
              Buffers: shared hit=60
              ->  Index Scan using notices_pkey on notices n  (cost=0.27..0.29 rows=1 width=15) (actual time=0.001..0.001 rows=1 loops=20)
                    Index Cond: (notice_id = c.notice_id)
                    Buffers: shared hit=60
Planning:
  Buffers: shared hit=24 read=1
Planning Time: 0.595 ms
Execution Time: 1.676 ms
```

