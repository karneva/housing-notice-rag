## Summary

| run | scored | blocked | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | gold reachable | forbidden@10 | abstain AUROC | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-keyword-mem | 69 | 0 | 0.077 | 0.246 | 0.399 | 0.543 | 0.216 | 0.292 | 0.977 | 0.000 | 0.762 | 1.7 | 17.5 |
| baseline-pg-hybrid | 69 | 0 | 0.105 | 0.286 | 0.357 | 0.442 | 0.226 | 0.277 | 0.977 | 0.000 | 0.550 | 18.8 | 169.5 |
| baseline-pg-vector | 69 | 0 | 0.076 | 0.190 | 0.271 | 0.406 | 0.172 | 0.228 | 0.977 | 0.000 | 0.650 | 5.6 | 22.7 |
| baseline-pg-keyword | 69 | 0 | 0.080 | 0.210 | 0.268 | 0.417 | 0.172 | 0.225 | 0.977 | 0.000 | 0.579 | 13.6 | 228.6 |
| diag-noscope-keyword-mem | 69 | 0 | 0.005 | 0.072 | 0.130 | 0.232 | 0.068 | 0.106 | 0.977 | 0.000 | 0.775 | 16.4 | 24.3 |

### baseline-keyword-mem by category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.333 | 0.333 | 0.556 | 0.362 | – |
| schedule | 8 | 0 | 0.125 | 0.250 | 0.500 | 0.226 | – |
| supply_count | 7 | 0 | 0.000 | 0.143 | 0.429 | 0.108 | – |
| price | 8 | 0 | 0.000 | 0.375 | 0.500 | 0.128 | – |
| special_supply | 9 | 0 | 0.111 | 0.444 | 0.444 | 0.217 | – |
| restriction | 7 | 0 | 0.000 | 0.429 | 0.857 | 0.208 | – |
| correction | 9 | 0 | 0.000 | 0.889 | 0.889 | 0.326 | 0.000 |
| cross_notice | 6 | 0 | 0.056 | 0.167 | 0.167 | 0.167 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.417 | 0.417 | 0.117 | – |

### baseline-pg-hybrid by category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.111 | 0.444 | 0.444 | 0.244 | – |
| schedule | 8 | 0 | 0.125 | 0.250 | 0.375 | 0.174 | – |
| supply_count | 7 | 0 | 0.143 | 0.571 | 0.571 | 0.271 | – |
| price | 8 | 0 | 0.125 | 0.375 | 0.375 | 0.250 | – |
| special_supply | 9 | 0 | 0.000 | 0.222 | 0.222 | 0.093 | – |
| restriction | 7 | 0 | 0.143 | 0.429 | 0.714 | 0.324 | – |
| correction | 9 | 0 | 0.222 | 0.444 | 0.667 | 0.341 | 0.000 |
| cross_notice | 6 | 0 | 0.042 | 0.222 | 0.278 | 0.200 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.222 | 0.306 | 0.117 | – |

### baseline-pg-vector by category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.000 | 0.222 | 0.556 | 0.095 | – |
| schedule | 8 | 0 | 0.125 | 0.250 | 0.375 | 0.185 | – |
| supply_count | 7 | 0 | 0.143 | 0.429 | 0.571 | 0.302 | – |
| price | 8 | 0 | 0.000 | 0.250 | 0.375 | 0.146 | – |
| special_supply | 9 | 0 | 0.111 | 0.111 | 0.222 | 0.122 | – |
| restriction | 7 | 0 | 0.000 | 0.286 | 0.571 | 0.113 | – |
| correction | 9 | 0 | 0.222 | 0.444 | 0.444 | 0.300 | 0.000 |
| cross_notice | 6 | 0 | 0.042 | 0.278 | 0.333 | 0.222 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.167 | 0.167 | 0.056 | – |

### baseline-pg-keyword by category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.111 | 0.444 | 0.444 | 0.259 | – |
| schedule | 8 | 0 | 0.000 | 0.250 | 0.375 | 0.108 | – |
| supply_count | 7 | 0 | 0.143 | 0.143 | 0.286 | 0.157 | – |
| price | 8 | 0 | 0.250 | 0.375 | 0.500 | 0.306 | – |
| special_supply | 9 | 0 | 0.000 | 0.111 | 0.222 | 0.040 | – |
| restriction | 7 | 0 | 0.000 | 0.571 | 0.857 | 0.201 | – |
| correction | 9 | 0 | 0.111 | 0.222 | 0.667 | 0.215 | 0.000 |
| cross_notice | 6 | 0 | 0.000 | 0.000 | 0.042 | 0.017 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.083 | 0.250 | 0.250 | 0.222 | – |

### diag-noscope-keyword-mem by category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.000 | 0.000 | 0.222 | 0.031 | – |
| schedule | 8 | 0 | 0.000 | 0.250 | 0.250 | 0.094 | – |
| supply_count | 7 | 0 | 0.000 | 0.143 | 0.286 | 0.087 | – |
| price | 8 | 0 | 0.000 | 0.000 | 0.125 | 0.016 | – |
| special_supply | 9 | 0 | 0.000 | 0.111 | 0.222 | 0.038 | – |
| restriction | 7 | 0 | 0.000 | 0.000 | 0.000 | 0.000 | – |
| correction | 9 | 0 | 0.000 | 0.444 | 0.667 | 0.175 | 0.000 |
| cross_notice | 6 | 0 | 0.056 | 0.167 | 0.167 | 0.167 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.000 | 0.000 | 0.000 | – |

## Unanswerable / abstention

| run | threshold | abstain recall | abstain precision | false abstain | top-score AUROC |
|---|---|---|---|---|---|
| baseline-keyword-mem | – | 0.000 | – | 0.000 | 0.762 |
| baseline-pg-hybrid | – | 0.000 | – | 0.000 | 0.550 |
| baseline-pg-vector | – | 0.000 | – | 0.000 | 0.650 |
| baseline-pg-keyword | – | 0.000 | – | 0.000 | 0.579 |
| diag-noscope-keyword-mem | – | 0.000 | – | 0.000 | 0.775 |
