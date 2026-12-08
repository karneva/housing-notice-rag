# Embedding comparison

Items: 69 scored + 6 unanswerable (common to all runs). Bootstrap: 1000 paired resamples over scored items, seed 20261205.

## Summary

| config | retriever | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | forbidden@10 | abstain AUROC | p50/p95 ms (search only) | p50/p95 ms (incl. query embed) | corpus embedding cost | HNSW MB | table MB | KB/chunk |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.149 | 0.417 | 0.522 | 0.623 | 0.310 | 0.387 | 0.000 | 0.797 | 74.1 / 186.2 | 355.7 / 486.2 | unknown | 5.3 | 27.8 | 4.7 |
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.149 | 0.312 | 0.437 | 0.601 | 0.278 | 0.352 | 0.000 | 0.942 | 87.5 / 226.2 | 380.1 / 521.9 | 3,183,988 tok / $0.0637 | 6.1 | 28.6 | 5.2 |

## Differences vs baseline (same retriever mode)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 512 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | R@10 | 69 | 0.601 | 0.623 | -0.022 | [-0.094, +0.058] | no | 0.726 |
| text-embedding-3-small 512 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 | 69 | 0.278 | 0.310 | -0.032 | [-0.096, +0.037] | no | 0.833 |
