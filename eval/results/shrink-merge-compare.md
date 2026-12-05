> 짧은 글 청크 합치기 실험 (eval/README.md '저장 줄이기' 2부). 이 표 생성기는 임베딩 설정으로 줄 이름을 붙이므로 OFF·ON 줄 이름이 같다. Summary는 설정마다 **OFF 줄 다음 ON 줄** 순서이고, 'Other pairs'는 A = merge OFF, B = merge ON이다 (A−B > 0이면 OFF가 낫다). 결과 파일: `shrink-merge-{off,on}-{hashing256,openai3s512h}-*.json`.

# Embedding comparison

Items: 69 scored + 6 unanswerable (common to all runs). Bootstrap: 1000 paired resamples over scored items, seed 20261205.

## Summary

| config | retriever | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | forbidden@10 | abstain AUROC | p50/p95 ms (search only) | p50/p95 ms (incl. query embed) | corpus embedding cost | HNSW MB | table MB | KB/chunk |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| HashingEmbedder 256 vector | pg-hybrid | 0.105 | 0.272 | 0.357 | 0.442 | 0.224 | 0.276 | 0.000 | 0.598 | 279.5 / 916.9 | 279.6 / 917.0 | $0 (hash) | 5.2 | 27.2 | 4.6 |
| HashingEmbedder 256 vector | pg-hybrid | 0.105 | 0.257 | 0.357 | 0.428 | 0.219 | 0.268 | 0.000 | 0.598 | 253.2 / 747.4 | 253.3 / 747.4 | $0 (hash) | 5.1 | 27.0 | 4.6 |
| HashingEmbedder 256 vector | pg-vector | 0.076 | 0.190 | 0.271 | 0.406 | 0.172 | 0.228 | 0.000 | 0.650 | 3.9 / 5.0 | 4.0 / 5.1 | $0 (hash) | 5.2 | 27.2 | 4.6 |
| HashingEmbedder 256 vector | pg-vector | 0.072 | 0.193 | 0.256 | 0.391 | 0.159 | 0.215 | 0.000 | 0.643 | 4.6 / 6.1 | 4.6 / 6.2 | $0 (hash) | 5.1 | 27.0 | 4.6 |
| HashingEmbedder 256 vector | pg-keyword | 0.080 | 0.210 | 0.268 | 0.402 | 0.171 | 0.221 | 0.000 | 0.579 | 120.1 / 1143.1 | 120.1 / 1143.1 | $0 (hash) | 5.2 | 27.2 | 4.6 |
| HashingEmbedder 256 vector | pg-keyword | 0.080 | 0.210 | 0.268 | 0.402 | 0.171 | 0.221 | 0.000 | 0.579 | 235.5 / 1161.0 | 235.5 / 1161.0 | $0 (hash) | 5.1 | 27.0 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.182 | 0.354 | 0.428 | 0.529 | 0.301 | 0.353 | 0.000 | 0.699 | 296.0 / 2887.1 | 576.3 / 3148.0 | 1,742,720 tok / $0.0349 | 5.3 | 27.3 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-hybrid | 0.182 | 0.354 | 0.428 | 0.529 | 0.301 | 0.353 | 0.000 | 0.744 | 273.9 / 776.0 | 532.8 / 1029.9 | 1,750,353 tok / $0.0350 | 5.2 | 27.1 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-vector | 0.153 | 0.315 | 0.391 | 0.464 | 0.265 | 0.313 | 0.000 | 0.604 | 48.3 / 51.3 | 312.3 / 379.5 | 1,742,720 tok / $0.0349 | 5.3 | 27.3 | 4.6 |
| text-embedding-3-small 512 halfvec | pg-vector | 0.153 | 0.315 | 0.391 | 0.464 | 0.265 | 0.313 | 0.000 | 0.640 | 47.3 / 49.6 | 306.1 / 374.3 | 1,750,353 tok / $0.0350 | 5.2 | 27.1 | 4.6 |

## Per category (top two embedding models, pg-hybrid)

| category | n | R@10 text-embedding-3-small 512 halfvec pg-hybrid | R@10 HashingEmbedder 256 vector pg-hybrid | MRR@10 text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 HashingEmbedder 256 vector pg-hybrid |
|---|---|---|---|---|---|
| eligibility_rule | 9 | 0.556 | 0.444 | 0.337 | 0.244 |
| schedule | 8 | 0.750 | 0.375 | 0.419 | 0.174 |
| supply_count | 7 | 0.571 | 0.571 | 0.279 | 0.271 |
| price | 8 | 0.500 | 0.375 | 0.417 | 0.250 |
| special_supply | 9 | 0.333 | 0.222 | 0.090 | 0.093 |
| restriction | 7 | 0.714 | 0.714 | 0.330 | 0.324 |
| correction | 9 | 0.667 | 0.667 | 0.380 | 0.332 |
| cross_notice | 6 | 0.333 | 0.278 | 0.333 | 0.200 |
| out_of_scope_judgement | 6 | 0.250 | 0.306 | 0.097 | 0.117 |

## Per category (top two embedding models, pg-vector)

| category | n | R@10 text-embedding-3-small 512 halfvec pg-vector | R@10 HashingEmbedder 256 vector pg-vector | MRR@10 text-embedding-3-small 512 halfvec pg-vector | MRR@10 HashingEmbedder 256 vector pg-vector |
|---|---|---|---|---|---|
| eligibility_rule | 9 | 0.444 | 0.556 | 0.306 | 0.095 |
| schedule | 8 | 1.000 | 0.375 | 0.441 | 0.185 |
| supply_count | 7 | 0.429 | 0.571 | 0.235 | 0.302 |
| price | 8 | 0.625 | 0.375 | 0.396 | 0.146 |
| special_supply | 9 | 0.111 | 0.222 | 0.111 | 0.122 |
| restriction | 7 | 0.571 | 0.571 | 0.160 | 0.113 |
| correction | 9 | 0.556 | 0.444 | 0.343 | 0.300 |
| cross_notice | 6 | 0.333 | 0.333 | 0.333 | 0.222 |
| out_of_scope_judgement | 6 | 0.000 | 0.167 | 0.000 | 0.056 |

## Differences vs baseline (same retriever mode)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|

## Top two embedding models, same retriever mode (pg-hybrid)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 512 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | R@10 | 69 | 0.529 | 0.442 | +0.087 | [-0.010, +0.184] | no | 0.047 |
| text-embedding-3-small 512 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | MRR@10 | 69 | 0.301 | 0.224 | +0.077 | [+0.001, +0.160] | yes | 0.024 |

## Top two embedding models, same retriever mode (pg-vector)

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 512 halfvec pg-vector | HashingEmbedder 256 vector pg-vector | R@10 | 69 | 0.464 | 0.406 | +0.058 | [-0.072, +0.188] | no | 0.213 |
| text-embedding-3-small 512 halfvec pg-vector | HashingEmbedder 256 vector pg-vector | MRR@10 | 69 | 0.265 | 0.172 | +0.093 | [-0.001, +0.181] | no | 0.026 |

## Best run per model, any retriever mode (mixes model and retriever-mode effects)

Reference only: when the two runs use different retriever modes, this difference is not a model difference. Use the same-mode tables above for model claims.

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| text-embedding-3-small 512 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | R@10 | 69 | 0.529 | 0.442 | +0.087 | [-0.010, +0.184] | no | 0.047 |
| text-embedding-3-small 512 halfvec pg-hybrid | HashingEmbedder 256 vector pg-hybrid | MRR@10 | 69 | 0.301 | 0.224 | +0.077 | [+0.001, +0.160] | yes | 0.024 |

## Other pairs

| A | B | metric | n | A | B | A−B | 95% CI | excl. 0 | P(Δ≤0) |
|---|---|---|---|---|---|---|---|---|---|
| HashingEmbedder 256 vector pg-hybrid | HashingEmbedder 256 vector pg-hybrid | R@10 | 69 | 0.442 | 0.428 | +0.014 | [+0.000, +0.043] | no | 0.351 |
| HashingEmbedder 256 vector pg-hybrid | HashingEmbedder 256 vector pg-hybrid | MRR@10 | 69 | 0.224 | 0.219 | +0.006 | [+0.000, +0.016] | no | 0.115 |
| HashingEmbedder 256 vector pg-vector | HashingEmbedder 256 vector pg-vector | R@10 | 69 | 0.406 | 0.391 | +0.014 | [+0.000, +0.043] | no | 0.362 |
| HashingEmbedder 256 vector pg-vector | HashingEmbedder 256 vector pg-vector | MRR@10 | 69 | 0.172 | 0.159 | +0.013 | [-0.004, +0.043] | no | 0.362 |
| HashingEmbedder 256 vector pg-keyword | HashingEmbedder 256 vector pg-keyword | R@10 | 69 | 0.402 | 0.402 | +0.000 | [+0.000, +0.000] | no | 1.000 |
| HashingEmbedder 256 vector pg-keyword | HashingEmbedder 256 vector pg-keyword | MRR@10 | 69 | 0.171 | 0.171 | +0.000 | [+0.000, +0.000] | no | 1.000 |
| text-embedding-3-small 512 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | R@10 | 69 | 0.529 | 0.529 | +0.000 | [+0.000, +0.000] | no | 1.000 |
| text-embedding-3-small 512 halfvec pg-hybrid | text-embedding-3-small 512 halfvec pg-hybrid | MRR@10 | 69 | 0.301 | 0.301 | +0.001 | [+0.000, +0.002] | no | 0.132 |
| text-embedding-3-small 512 halfvec pg-vector | text-embedding-3-small 512 halfvec pg-vector | R@10 | 69 | 0.464 | 0.464 | +0.000 | [+0.000, +0.000] | no | 1.000 |
| text-embedding-3-small 512 halfvec pg-vector | text-embedding-3-small 512 halfvec pg-vector | MRR@10 | 69 | 0.265 | 0.265 | -0.00035 | [-0.001, +0.000] | no | 1.000 |
