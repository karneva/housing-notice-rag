# selective-keyword-cost

schema chunks n_docs=6089, questions=75, repeat=3 (median), unscoped service path

| strategy | matched p50 / p95 / max | ranked p50 / p95 / max | keyword ms p50 / p95 | hybrid ms p50 / p95 | skipped |
|---|---|---|---|---|---|
| current | 3,796 / 5,471 / 5,574 | 3,796 / 5,471 / 5,574 | 1,186.6 / 1,771.5 | 1,187.1 / 1,750.1 | 0 |
| selective | 76 / 337 / 406 | 76 / 200 / 200 | 37.0 / 102.2 | 43.4 / 114.8 | 0 |

reduction (current / selective): matched p50 49.9x, ranked p50 49.9x, per-question matched ratio p50 55.9x, questions below 10x: 3
