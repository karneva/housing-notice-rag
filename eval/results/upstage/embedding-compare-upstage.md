# Embedding comparison

Items: 69 scored + 6 unanswerable (common to all runs). Bootstrap: 1000 paired resamples over scored items, seed 20261205.

**Warning: runs used different chunking sources** (f7a50ea3ad40fcc5-63ff1d5df68d2f45, fee2a40532a73ba6-11295207c4487353). The corpora are not identical.

## Summary

| config | retriever | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | forbidden@10 | abstain AUROC | p50/p95 ms (search only) | p50/p95 ms (incl. query embed) | corpus embedding cost | HNSW MB | table MB | KB/chunk |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.149 | 0.417 | 0.522 | 0.623 | 0.310 | 0.387 | 0.000 | 0.797 | 74.1 / 186.2 | 355.7 / 486.2 | unknown | 5.3 | 27.8 | 4.7 |
| solar-embedding-2-passage 1024 halfvec | pg-hybrid | 0.192 | 0.417 | 0.483 | 0.681 | 0.338 | 0.420 | 0.000 | 0.873 | 126.6 / 208.8 | 178.3 / 260.3 | 1,384,300 tok / ? | 10.5 | 42.9 | 7.2 |
| text-embedding-3-small 1536 vector | pg-hybrid | 0.182 | 0.339 | 0.442 | 0.543 | 0.304 | 0.359 | 0.000 | 0.676 | 70.2 / 231.3 | 346.5 / 520.3 | 1,742,593 tok / $0.0349 | 31.5 | 108.6 | 18.2 |
| BAAI/bge-m3 1024 halfvec | pg-hybrid | 0.268 | 0.413 | 0.542 | 0.657 | 0.394 | 0.449 | 0.000 | 0.836 | 72.2 / 229.1 | 149.0 / 301.8 | $0 API, CPU 46 min | 10.5 | 56.4 | 9.5 |

## Per category (top two embedding models, pg-hybrid)

| category | n | R@10 solar-embedding-2-passage 1024 halfvec pg-hybrid | R@10 BAAI/bge-m3 1024 halfvec pg-hybrid | MRR@10 solar-embedding-2-passage 1024 halfvec pg-hybrid | MRR@10 BAAI/bge-m3 1024 halfvec pg-hybrid |
|---|---|---|---|---|---|
| eligibility_rule | 9 | 0.889 | 0.778 | 0.348 | 0.526 |
| schedule | 8 | 0.750 | 0.750 | 0.429 | 0.454 |
| supply_count | 7 | 1.000 | 0.429 | 0.489 | 0.243 |
| price | 8 | 0.500 | 0.625 | 0.250 | 0.500 |
| special_supply | 9 | 0.444 | 0.444 | 0.198 | 0.084 |
| restriction | 7 | 0.857 | 1.000 | 0.378 | 0.462 |
| correction | 9 | 0.889 | 0.889 | 0.551 | 0.573 |
| cross_notice | 6 | 0.333 | 0.417 | 0.208 | 0.375 |
| out_of_scope_judgement | 6 | 0.333 | 0.472 | 0.111 | 0.281 |

## Differences vs baseline (same retriever mode)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| solar-embedding-2-passage 1024 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | R@10 | 69 | 0.681 | 0.623 | +0.058 | [-0.043, +0.159] | no | 0.146 |
| solar-embedding-2-passage 1024 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 | 69 | 0.338 | 0.310 | +0.028 | [-0.038, +0.094] | no | 0.194 |
| text-embedding-3-small 1536 vector pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | R@10 | 69 | 0.543 | 0.623 | -0.080 | [-0.188, +0.036] | no | 0.925 |
| text-embedding-3-small 1536 vector pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 | 69 | 0.304 | 0.310 | -0.005 | [-0.077, +0.063] | no | 0.559 |
| BAAI/bge-m3 1024 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | R@10 | 69 | 0.657 | 0.623 | +0.034 | [-0.068, +0.143] | no | 0.251 |
| BAAI/bge-m3 1024 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 | 69 | 0.394 | 0.310 | +0.084 | [-0.002, +0.166] | no | 0.028 |

## Top two embedding models, same retriever mode (pg-hybrid)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| solar-embedding-2-passage 1024 halfvec pg-hybrid | BAAI/bge-m3 1024 halfvec pg-hybrid | R@10 | 69 | 0.681 | 0.657 | +0.024 | [-0.099, +0.145] | no | 0.365 |
| solar-embedding-2-passage 1024 halfvec pg-hybrid | BAAI/bge-m3 1024 halfvec pg-hybrid | MRR@10 | 69 | 0.338 | 0.394 | -0.056 | [-0.148, +0.040] | no | 0.880 |

## Best run per model, any retriever mode (mixes model and retriever-mode effects)

Reference only: when the two runs use different retriever modes, this difference is not a model difference. Use the same-mode tables above for model claims.

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| solar-embedding-2-passage 1024 halfvec pg-hybrid | BAAI/bge-m3 1024 halfvec pg-hybrid | R@10 | 69 | 0.681 | 0.657 | +0.024 | [-0.099, +0.145] | no | 0.365 |
| solar-embedding-2-passage 1024 halfvec pg-hybrid | BAAI/bge-m3 1024 halfvec pg-hybrid | MRR@10 | 69 | 0.338 | 0.394 | -0.056 | [-0.148, +0.040] | no | 0.880 |
