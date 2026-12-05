# Embedding comparison

Items: 69 scored + 6 unanswerable (common to all runs). Bootstrap: 1000 paired resamples over scored items, seed 20261205.

## Summary

| config | retriever | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | forbidden@10 | abstain AUROC | p50/p95 ms (search only) | p50/p95 ms (incl. query embed) | corpus embedding cost | HNSW MB | table MB | KB/chunk |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| HashingEmbedder 256 vector | pg-hybrid | 0.047 | 0.054 | 0.058 | 0.213 | 0.079 | 0.109 | 0.000 | 0.513 | 49.8 / 126.9 | 49.8 / 127.0 | $0 (hash) | 5.2 | 27.3 | 4.6 |
| HashingEmbedder 256 vector | pg-hybrid | 0.134 | 0.344 | 0.391 | 0.531 | 0.264 | 0.328 | 0.000 | 0.667 | 94.5 / 232.7 | 94.7 / 232.8 | $0 (hash) | 5.2 | 27.4 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.033 | 0.127 | 0.159 | 0.275 | 0.105 | 0.146 | 0.000 | 0.541 | 125.3 / 1444.4 | 393.5 / 1743.3 | 4,374,712 tok / $0.0875 | 5.3 | 27.3 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.149 | 0.402 | 0.522 | 0.623 | 0.306 | 0.383 | 0.000 | 0.821 | 178.8 / 1595.7 | 434.6 / 1854.2 | 4,374,712 tok / $0.0875 | 5.3 | 27.3 | 4.6 |
| HashingEmbedder 256 vector | pg-keyword | 0.018 | 0.069 | 0.159 | 0.203 | 0.071 | 0.102 | 0.000 | 0.622 | 48.0 / 125.5 | 48.0 / 125.5 | $0 (hash) | 5.2 | 27.3 | 4.6 |
| HashingEmbedder 256 vector | pg-keyword | 0.163 | 0.344 | 0.435 | 0.493 | 0.276 | 0.328 | 0.000 | 0.492 | 39.8 / 177.2 | 39.8 / 177.2 | $0 (hash) | 5.2 | 27.4 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-keyword | 0.018 | 0.069 | 0.159 | 0.203 | 0.071 | 0.102 | 0.000 | 0.622 | 39.1 / 114.7 | 39.1 / 114.7 | 4,374,712 tok / $0.0875 | 5.3 | 27.3 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-keyword | 0.163 | 0.344 | 0.435 | 0.493 | 0.276 | 0.328 | 0.000 | 0.492 | 12.5 / 109.3 | 12.5 / 109.3 | 4,374,712 tok / $0.0875 | 5.3 | 27.3 | 4.6 |
| HashingEmbedder 256 vector | pg-hybrid | 0.033 | 0.040 | 0.063 | 0.111 | 0.056 | 0.069 | 0.000 | 0.473 | 1086.3 / 1651.2 | 1086.4 / 1651.3 | $0 (hash) | 5.2 | 28.1 | 4.7 |
| HashingEmbedder 256 vector | pg-hybrid | 0.105 | 0.272 | 0.357 | 0.442 | 0.224 | 0.276 | 0.000 | 0.574 | 222.2 / 2480.4 | 222.3 / 2480.5 | $0 (hash) | 5.2 | 27.2 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.008 | 0.079 | 0.116 | 0.130 | 0.064 | 0.078 | 0.000 | 0.472 | 1131.7 / 2882.9 | 1392.2 / 3165.5 | 4,374,712 tok / $0.0875 | 5.3 | 27.3 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.182 | 0.354 | 0.428 | 0.529 | 0.301 | 0.353 | 0.000 | 0.743 | 160.7 / 595.8 | 428.6 / 882.0 | 4,374,712 tok / $0.0875 | 5.3 | 27.5 | 4.6 |
| HashingEmbedder 256 vector | pg-keyword | 0.014 | 0.029 | 0.029 | 0.047 | 0.025 | 0.029 | 0.000 | 0.768 | 1086.8 / 1552.8 | 1086.8 / 1552.8 | $0 (hash) | 5.2 | 28.1 | 4.7 |
| HashingEmbedder 256 vector | pg-keyword | 0.080 | 0.210 | 0.268 | 0.402 | 0.171 | 0.221 | 0.000 | 0.579 | 110.5 / 1124.8 | 110.5 / 1124.8 | $0 (hash) | 5.2 | 27.2 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-keyword | 0.014 | 0.029 | 0.029 | 0.047 | 0.025 | 0.029 | 0.000 | 0.768 | 1097.2 / 1618.6 | 1097.2 / 1618.6 | 4,374,712 tok / $0.0875 | 5.3 | 27.3 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-keyword | 0.080 | 0.210 | 0.268 | 0.402 | 0.171 | 0.221 | 0.000 | 0.579 | 112.3 / 1111.8 | 112.3 / 1111.8 | 4,374,712 tok / $0.0875 | 5.3 | 27.5 | 4.6 |

## Per category (top two embedding models, pg-hybrid)

| category | n | R@10 text-embedding-3-small 512 halfvec pg-hybrid | R@10 HashingEmbedder 256 vector pg-hybrid | MRR@10 text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 HashingEmbedder 256 vector pg-hybrid |
|---|---|---|---|---|---|
| eligibility_rule | 9 | 0.667 | 0.556 | 0.406 | 0.389 |
| schedule | 8 | 0.750 | 0.375 | 0.438 | 0.292 |
| supply_count | 7 | 0.571 | 0.857 | 0.333 | 0.256 |
| price | 8 | 0.750 | 0.375 | 0.410 | 0.164 |
| special_supply | 9 | 0.333 | 0.333 | 0.106 | 0.181 |
| restriction | 7 | 1.000 | 1.000 | 0.342 | 0.377 |
| correction | 9 | 0.778 | 0.778 | 0.374 | 0.398 |
| cross_notice | 6 | 0.333 | 0.278 | 0.194 | 0.188 |
| out_of_scope_judgement | 6 | 0.333 | 0.167 | 0.072 | 0.056 |

## Per category (top two embedding models, pg-keyword)

| category | n | R@10 HashingEmbedder 256 vector pg-keyword | R@10 text-embedding-3-small 512 halfvec pg-keyword | MRR@10 HashingEmbedder 256 vector pg-keyword | MRR@10 text-embedding-3-small 512 halfvec pg-keyword |
|---|---|---|---|---|---|
| eligibility_rule | 9 | 0.667 | 0.667 | 0.316 | 0.316 |
| schedule | 8 | 0.375 | 0.375 | 0.250 | 0.250 |
| supply_count | 7 | 0.571 | 0.571 | 0.343 | 0.343 |
| price | 8 | 0.250 | 0.250 | 0.188 | 0.188 |
| special_supply | 9 | 0.444 | 0.444 | 0.118 | 0.118 |
| restriction | 7 | 1.000 | 1.000 | 0.668 | 0.668 |
| correction | 9 | 0.556 | 0.556 | 0.333 | 0.333 |
| cross_notice | 6 | 0.167 | 0.167 | 0.167 | 0.167 |
| out_of_scope_judgement | 6 | 0.333 | 0.333 | 0.089 | 0.089 |

## Differences vs baseline (same retriever mode)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|

## Top two embedding models, same retriever mode (pg-hybrid)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 512 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | R@10 | 69 | 0.623 | 0.531 | +0.092 | [+0.005, +0.184] | yes | 0.021 |
| text-embedding-3-small 512 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | MRR@10 | 69 | 0.306 | 0.264 | +0.041 | [-0.032, +0.118] | no | 0.142 |

## Top two embedding models, same retriever mode (pg-keyword)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| HashingEmbedder 256 vector pg-keyword | text-embedding-3-small 512 halfvec pg-keyword | R@10 | 69 | 0.493 | 0.493 | +0.000 | [+0.000, +0.000] | no | 1.000 |
| HashingEmbedder 256 vector pg-keyword | text-embedding-3-small 512 halfvec pg-keyword | MRR@10 | 69 | 0.276 | 0.276 | +0.000 | [+0.000, +0.000] | no | 1.000 |

## Best run per model, any retriever mode (mixes model and retriever-mode effects)

Reference only: when the two runs use different retriever modes, this difference is not a model difference. Use the same-mode tables above for model claims.

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 512 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | R@10 | 69 | 0.623 | 0.531 | +0.092 | [+0.005, +0.184] | yes | 0.021 |
| text-embedding-3-small 512 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | MRR@10 | 69 | 0.306 | 0.264 | +0.041 | [-0.032, +0.118] | no | 0.142 |

## Other pairs

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| selective-keyword-new-hashing256-scoped-hybrid | selective-keyword-current-hashing256-scoped-hybrid | R@10 | 69 | 0.531 | 0.442 | +0.089 | [-0.005, +0.193] | no | 0.042 |
| selective-keyword-new-hashing256-scoped-hybrid | selective-keyword-current-hashing256-scoped-hybrid | MRR@10 | 69 | 0.264 | 0.224 | +0.040 | [-0.013, +0.091] | no | 0.062 |
| selective-keyword-new-hashing256-scoped-keyword | selective-keyword-current-hashing256-scoped-keyword | R@10 | 69 | 0.493 | 0.402 | +0.091 | [-0.029, +0.210] | no | 0.071 |
| selective-keyword-new-hashing256-scoped-keyword | selective-keyword-current-hashing256-scoped-keyword | MRR@10 | 69 | 0.276 | 0.171 | +0.105 | [+0.023, +0.195] | yes | 0.004 |
| selective-keyword-new-hashing256-noscope-hybrid | selective-keyword-current-hashing256-noscope-hybrid | R@10 | 69 | 0.213 | 0.111 | +0.101 | [+0.043, +0.174] | yes | 0.001 |
| selective-keyword-new-hashing256-noscope-hybrid | selective-keyword-current-hashing256-noscope-hybrid | MRR@10 | 69 | 0.079 | 0.056 | +0.023 | [-0.016, +0.065] | no | 0.142 |
| selective-keyword-new-hashing256-noscope-keyword | selective-keyword-current-hashing256-noscope-keyword | R@10 | 69 | 0.203 | 0.047 | +0.156 | [+0.072, +0.246] | yes | 0.000 |
| selective-keyword-new-hashing256-noscope-keyword | selective-keyword-current-hashing256-noscope-keyword | MRR@10 | 69 | 0.071 | 0.025 | +0.046 | [+0.021, +0.083] | yes | 0.000 |
| selective-keyword-new-openai512-scoped-hybrid | selective-keyword-current-openai512-scoped-hybrid | R@10 | 69 | 0.623 | 0.529 | +0.094 | [-0.015, +0.203] | no | 0.057 |
| selective-keyword-new-openai512-scoped-hybrid | selective-keyword-current-openai512-scoped-hybrid | MRR@10 | 69 | 0.306 | 0.301 | +0.004 | [-0.059, +0.069] | no | 0.431 |
| selective-keyword-new-openai512-scoped-keyword | selective-keyword-current-openai512-scoped-keyword | R@10 | 69 | 0.493 | 0.402 | +0.091 | [-0.029, +0.210] | no | 0.071 |
| selective-keyword-new-openai512-scoped-keyword | selective-keyword-current-openai512-scoped-keyword | MRR@10 | 69 | 0.276 | 0.171 | +0.105 | [+0.023, +0.195] | yes | 0.004 |
| selective-keyword-new-openai512-noscope-hybrid | selective-keyword-current-openai512-noscope-hybrid | R@10 | 69 | 0.275 | 0.130 | +0.145 | [+0.058, +0.232] | yes | 0.000 |
| selective-keyword-new-openai512-noscope-hybrid | selective-keyword-current-openai512-noscope-hybrid | MRR@10 | 69 | 0.105 | 0.064 | +0.041 | [-0.008, +0.095] | no | 0.053 |
| selective-keyword-new-openai512-noscope-keyword | selective-keyword-current-openai512-noscope-keyword | R@10 | 69 | 0.203 | 0.047 | +0.156 | [+0.072, +0.246] | yes | 0.000 |
| selective-keyword-new-openai512-noscope-keyword | selective-keyword-current-openai512-noscope-keyword | MRR@10 | 69 | 0.071 | 0.025 | +0.046 | [+0.021, +0.083] | yes | 0.000 |
