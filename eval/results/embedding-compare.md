# Embedding comparison

Items: 69 scored + 6 unanswerable (common to all runs). Bootstrap: 1000 paired resamples over scored items, seed 20261205.

## Summary

| config | retriever | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | forbidden@10 | abstain AUROC | p50/p95 ms (search only) | p50/p95 ms (incl. query embed) | corpus embedding cost | HNSW MB | table MB | KB/chunk |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| HashingEmbedder 256 vector | pg-hybrid | 0.105 | 0.272 | 0.357 | 0.442 | 0.224 | 0.276 | 0.000 | 0.588 | 18.2 / 158.3 | 18.3 / 158.3 | $0 (hash) | 5.2 | 43.1 | 7.2 |
| HashingEmbedder 256 vector | pg-vector | 0.076 | 0.190 | 0.271 | 0.406 | 0.172 | 0.228 | 0.000 | 0.650 | 5.9 / 23.5 | 6.0 / 23.6 | $0 (hash) | 5.2 | 43.1 | 7.2 |
| text-embedding-3-small 1536 vector | pg-hybrid | 0.182 | 0.339 | 0.442 | 0.543 | 0.304 | 0.359 | 0.000 | 0.676 | 70.2 / 231.3 | 346.5 / 520.3 | 1,742,593 tok / $0.0349 | 31.5 | 108.6 | 18.2 |
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.182 | 0.354 | 0.442 | 0.529 | 0.302 | 0.354 | 0.000 | 0.740 | 62.7 / 164.6 | 369.9 / 1456.6 | 1,742,720 tok / $0.0349 | 5.3 | 43.2 | 7.2 |
| text-embedding-3-small 512 vector | pg-hybrid | 0.182 | 0.354 | 0.442 | 0.529 | 0.302 | 0.354 | 0.000 | 0.743 | 68.4 / 189.2 | 424.6 / 4206.3 | 1,742,720 tok / $0.0349 | 10.5 | 56.4 | 9.5 |
| text-embedding-3-small 1536 vector | pg-vector | 0.153 | 0.286 | 0.435 | 0.507 | 0.269 | 0.326 | 0.000 | 0.575 | 50.8 / 93.8 | 320.3 / 502.8 | 1,742,593 tok / $0.0349 | 31.5 | 108.6 | 18.2 |
| text-embedding-3-small 512 halfvec | pg-vector | 0.153 | 0.315 | 0.391 | 0.493 | 0.268 | 0.321 | 0.000 | 0.640 | 47.2 / 50.2 | 325.0 / 444.1 | 1,742,720 tok / $0.0349 | 5.3 | 43.2 | 7.2 |
| text-embedding-3-small 512 vector | pg-vector | 0.153 | 0.315 | 0.391 | 0.493 | 0.268 | 0.321 | 0.000 | 0.640 | 47.6 / 50.0 | 405.1 / 1211.9 | 1,742,720 tok / $0.0349 | 10.5 | 56.4 | 9.5 |
| BAAI/bge-m3 1024 halfvec | pg-hybrid | 0.268 | 0.413 | 0.542 | 0.657 | 0.394 | 0.449 | 0.000 | 0.836 | 72.2 / 229.1 | 149.0 / 301.8 | $0 API, CPU 46 min | 10.5 | 56.4 | 9.5 |
| BAAI/bge-m3 1024 vector | pg-hybrid | 0.268 | 0.413 | 0.542 | 0.657 | 0.394 | 0.449 | 0.000 | 0.836 | 77.1 / 256.4 | 169.9 / 347.5 | $0 API, CPU 46 min | 31.5 | 92.5 | 15.5 |
| BAAI/bge-m3 1024 halfvec | pg-vector | 0.287 | 0.507 | 0.650 | 0.737 | 0.454 | 0.519 | 0.000 | 0.664 | 50.4 / 78.0 | 127.1 / 155.6 | $0 API, CPU 46 min | 10.5 | 56.4 | 9.5 |
| BAAI/bge-m3 1024 vector | pg-vector | 0.287 | 0.507 | 0.650 | 0.737 | 0.454 | 0.519 | 0.000 | 0.664 | 50.8 / 97.1 | 142.5 / 200.0 | $0 API, CPU 46 min | 31.5 | 92.5 | 15.5 |
| HashingEmbedder 256 vector | pg-keyword | 0.080 | 0.210 | 0.268 | 0.402 | 0.171 | 0.221 | 0.000 | 0.579 | 14.3 / 233.4 | 14.3 / 233.4 | $0 (hash) | 5.2 | 43.1 | 7.2 |

## Per category (top two embedding models, pg-vector)

| category | n | R@10 BAAI/bge-m3 1024 halfvec pg-vector | R@10 text-embedding-3-small 1536 vector pg-vector | MRR@10 BAAI/bge-m3 1024 halfvec pg-vector | MRR@10 text-embedding-3-small 1536 vector pg-vector |
|---|---|---|---|---|---|
| eligibility_rule | 9 | 0.889 | 0.556 | 0.537 | 0.306 |
| schedule | 8 | 1.000 | 0.875 | 0.588 | 0.406 |
| supply_count | 7 | 0.571 | 0.714 | 0.321 | 0.330 |
| price | 8 | 0.750 | 0.625 | 0.490 | 0.278 |
| special_supply | 9 | 0.333 | 0.222 | 0.244 | 0.133 |
| restriction | 7 | 0.857 | 0.571 | 0.600 | 0.152 |
| correction | 9 | 0.778 | 0.556 | 0.528 | 0.417 |
| cross_notice | 6 | 0.667 | 0.333 | 0.542 | 0.333 |
| out_of_scope_judgement | 6 | 0.806 | 0.000 | 0.206 | 0.000 |

## Per category (top two embedding models, pg-hybrid)

| category | n | R@10 BAAI/bge-m3 1024 halfvec pg-hybrid | R@10 text-embedding-3-small 1536 vector pg-hybrid | MRR@10 BAAI/bge-m3 1024 halfvec pg-hybrid | MRR@10 text-embedding-3-small 1536 vector pg-hybrid |
|---|---|---|---|---|---|
| eligibility_rule | 9 | 0.778 | 0.556 | 0.526 | 0.407 |
| schedule | 8 | 0.750 | 0.750 | 0.454 | 0.421 |
| supply_count | 7 | 0.429 | 0.714 | 0.243 | 0.239 |
| price | 8 | 0.625 | 0.500 | 0.500 | 0.400 |
| special_supply | 9 | 0.444 | 0.333 | 0.084 | 0.096 |
| restriction | 7 | 1.000 | 0.714 | 0.462 | 0.259 |
| correction | 9 | 0.889 | 0.667 | 0.573 | 0.426 |
| cross_notice | 6 | 0.417 | 0.333 | 0.375 | 0.333 |
| out_of_scope_judgement | 6 | 0.472 | 0.250 | 0.281 | 0.097 |

## Differences vs baseline (same retriever mode)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 1536 vector pg-hybrid | HashingEmbedder 256 vector pg-hybrid | R@10 | 69 | 0.543 | 0.442 | +0.101 | [+0.000, +0.198] | no | 0.029 |
| text-embedding-3-small 1536 vector pg-hybrid | HashingEmbedder 256 vector pg-hybrid | MRR@10 | 69 | 0.304 | 0.224 | +0.080 | [+3.6e-06, +0.160] | yes | 0.025 |
| text-embedding-3-small 512 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | R@10 | 69 | 0.529 | 0.442 | +0.087 | [-0.010, +0.184] | no | 0.047 |
| text-embedding-3-small 512 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | MRR@10 | 69 | 0.302 | 0.224 | +0.077 | [+0.002, +0.160] | yes | 0.023 |
| text-embedding-3-small 512 vector pg-hybrid | HashingEmbedder 256 vector pg-hybrid | R@10 | 69 | 0.529 | 0.442 | +0.087 | [-0.010, +0.184] | no | 0.047 |
| text-embedding-3-small 512 vector pg-hybrid | HashingEmbedder 256 vector pg-hybrid | MRR@10 | 69 | 0.302 | 0.224 | +0.077 | [+0.002, +0.160] | yes | 0.023 |
| text-embedding-3-small 1536 vector pg-vector | HashingEmbedder 256 vector pg-vector | R@10 | 69 | 0.507 | 0.406 | +0.101 | [-0.014, +0.232] | no | 0.065 |
| text-embedding-3-small 1536 vector pg-vector | HashingEmbedder 256 vector pg-vector | MRR@10 | 69 | 0.269 | 0.172 | +0.097 | [+0.008, +0.181] | yes | 0.017 |
| text-embedding-3-small 512 halfvec pg-vector | HashingEmbedder 256 vector pg-vector | R@10 | 69 | 0.493 | 0.406 | +0.087 | [-0.043, +0.217] | no | 0.106 |
| text-embedding-3-small 512 halfvec pg-vector | HashingEmbedder 256 vector pg-vector | MRR@10 | 69 | 0.268 | 0.172 | +0.096 | [+0.002, +0.183] | yes | 0.021 |
| text-embedding-3-small 512 vector pg-vector | HashingEmbedder 256 vector pg-vector | R@10 | 69 | 0.493 | 0.406 | +0.087 | [-0.043, +0.217] | no | 0.106 |
| text-embedding-3-small 512 vector pg-vector | HashingEmbedder 256 vector pg-vector | MRR@10 | 69 | 0.268 | 0.172 | +0.096 | [+0.002, +0.183] | yes | 0.021 |
| BAAI/bge-m3 1024 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | R@10 | 69 | 0.657 | 0.442 | +0.215 | [+0.104, +0.326] | yes | 0.000 |
| BAAI/bge-m3 1024 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | MRR@10 | 69 | 0.394 | 0.224 | +0.169 | [+0.089, +0.247] | yes | 0.000 |
| BAAI/bge-m3 1024 vector pg-hybrid | HashingEmbedder 256 vector pg-hybrid | R@10 | 69 | 0.657 | 0.442 | +0.215 | [+0.104, +0.326] | yes | 0.000 |
| BAAI/bge-m3 1024 vector pg-hybrid | HashingEmbedder 256 vector pg-hybrid | MRR@10 | 69 | 0.394 | 0.224 | +0.169 | [+0.089, +0.247] | yes | 0.000 |
| BAAI/bge-m3 1024 halfvec pg-vector | HashingEmbedder 256 vector pg-vector | R@10 | 69 | 0.737 | 0.406 | +0.331 | [+0.200, +0.459] | yes | 0.000 |
| BAAI/bge-m3 1024 halfvec pg-vector | HashingEmbedder 256 vector pg-vector | MRR@10 | 69 | 0.454 | 0.172 | +0.282 | [+0.177, +0.385] | yes | 0.000 |
| BAAI/bge-m3 1024 vector pg-vector | HashingEmbedder 256 vector pg-vector | R@10 | 69 | 0.737 | 0.406 | +0.331 | [+0.200, +0.459] | yes | 0.000 |
| BAAI/bge-m3 1024 vector pg-vector | HashingEmbedder 256 vector pg-vector | MRR@10 | 69 | 0.454 | 0.172 | +0.282 | [+0.177, +0.385] | yes | 0.000 |

## Top two embedding models, same retriever mode (pg-vector)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| BAAI/bge-m3 1024 halfvec pg-vector | text-embedding-3-small 1536 vector pg-vector | R@10 | 69 | 0.737 | 0.507 | +0.229 | [+0.094, +0.365] | yes | 0.001 |
| BAAI/bge-m3 1024 halfvec pg-vector | text-embedding-3-small 1536 vector pg-vector | MRR@10 | 69 | 0.454 | 0.269 | +0.185 | [+0.094, +0.279] | yes | 0.000 |

## Top two embedding models, same retriever mode (pg-hybrid)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| BAAI/bge-m3 1024 halfvec pg-hybrid | text-embedding-3-small 1536 vector pg-hybrid | R@10 | 69 | 0.657 | 0.543 | +0.114 | [+0.000, +0.227] | no | 0.026 |
| BAAI/bge-m3 1024 halfvec pg-hybrid | text-embedding-3-small 1536 vector pg-hybrid | MRR@10 | 69 | 0.394 | 0.304 | +0.089 | [+0.020, +0.162] | yes | 0.003 |

## Best run per model, any retriever mode (mixes model and retriever-mode effects)

Reference only: when the two runs use different retriever modes, this difference is not a model difference. Use the same-mode tables above for model claims.

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| BAAI/bge-m3 1024 halfvec pg-vector | text-embedding-3-small 1536 vector pg-hybrid | R@10 | 69 | 0.737 | 0.543 | +0.193 | [+0.072, +0.314] | yes | 0.001 |
| BAAI/bge-m3 1024 halfvec pg-vector | text-embedding-3-small 1536 vector pg-hybrid | MRR@10 | 69 | 0.454 | 0.304 | +0.150 | [+0.058, +0.240] | yes | 0.000 |

## Other pairs

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| BAAI/bge-m3 1024 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | R@10 | 69 | 0.657 | 0.529 | +0.128 | [+0.019, +0.232] | yes | 0.013 |
| BAAI/bge-m3 1024 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 | 69 | 0.394 | 0.302 | +0.092 | [+0.019, +0.170] | yes | 0.005 |
| BAAI/bge-m3 1024 halfvec pg-vector | BAAI/bge-m3 1024 halfvec pg-hybrid | R@10 | 69 | 0.737 | 0.657 | +0.080 | [-0.014, +0.188] | no | 0.060 |
| BAAI/bge-m3 1024 halfvec pg-vector | BAAI/bge-m3 1024 halfvec pg-hybrid | MRR@10 | 69 | 0.454 | 0.394 | +0.061 | [-0.017, +0.149] | no | 0.064 |
| BAAI/bge-m3 1024 halfvec pg-vector | text-embedding-3-small 512 halfvec pg-hybrid | R@10 | 69 | 0.737 | 0.529 | +0.208 | [+0.085, +0.336] | yes | 0.001 |
| BAAI/bge-m3 1024 halfvec pg-vector | text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 | 69 | 0.454 | 0.302 | +0.152 | [+0.063, +0.247] | yes | 0.000 |
| text-embedding-3-small 1536 vector pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | R@10 | 69 | 0.543 | 0.529 | +0.014 | [+0.000, +0.043] | no | 0.358 |
| text-embedding-3-small 1536 vector pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 | 69 | 0.304 | 0.302 | +0.003 | [-0.027, +0.037] | no | 0.455 |
| BAAI/bge-m3 1024 halfvec pg-vector | BAAI/bge-m3 1024 vector pg-vector | R@10 | 69 | 0.737 | 0.737 | +0.000 | [+0.000, +0.000] | no | 1.000 |
| BAAI/bge-m3 1024 halfvec pg-vector | BAAI/bge-m3 1024 vector pg-vector | MRR@10 | 69 | 0.454 | 0.454 | +0.000 | [+0.000, +0.000] | no | 1.000 |
