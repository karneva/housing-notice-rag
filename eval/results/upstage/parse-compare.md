# Embedding comparison

Items: 69 scored + 6 unanswerable (common to all runs). Bootstrap: 1000 paired resamples over scored items, seed 20261205.

## Summary

| config | retriever | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | forbidden@10 | abstain AUROC | p50/p95 ms (search only) | p50/p95 ms (incl. query embed) | corpus embedding cost | HNSW MB | table MB | KB/chunk |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.149 | 0.417 | 0.522 | 0.623 | 0.310 | 0.387 | 0.000 | 0.797 | 74.1 / 186.2 | 355.7 / 486.2 | unknown | 5.3 | 27.8 | 4.7 |
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.178 | 0.312 | 0.457 | 0.548 | 0.288 | 0.345 | 0.000 | 0.876 | 88.5 / 220.6 | 367.1 / 488.5 | 2,236,626 tok / $0.0447 | 5.7 | 26.4 | 5.3 |

## Differences vs baseline (same retriever mode)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 512 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | R@10 | 69 | 0.548 | 0.623 | -0.075 | [-0.181, +0.041] | no | 0.905 |
| text-embedding-3-small 512 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 | 69 | 0.288 | 0.310 | -0.022 | [-0.085, +0.044] | no | 0.755 |
