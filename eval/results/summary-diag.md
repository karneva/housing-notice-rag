## Summary

| run | scored | blocked | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | gold reachable | forbidden@10 | abstain AUROC | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| baseline-keyword-mem | 69 | 0 | 0.121 | 0.304 | 0.362 | 0.514 | 0.239 | 0.304 | 0.918 | 0.000 | 0.733 | 1.8 | 19.1 |
| diag-noscope-keyword-mem | 69 | 0 | 0.019 | 0.116 | 0.174 | 0.275 | 0.088 | 0.132 | 0.918 | 0.000 | 0.771 | 16.6 | 28.7 |
| diag-novalidate-pg-hybrid | 69 | 0 | 0.072 | 0.203 | 0.266 | 0.415 | 0.164 | 0.223 | 0.918 | 0.000 | 0.796 | 23.2 | 170.4 |
| diag-novalidate-pg-vector | 69 | 0 | 0.101 | 0.193 | 0.242 | 0.362 | 0.171 | 0.217 | 0.918 | 0.000 | 0.630 | 5.5 | 24.1 |
| diag-novalidate-pg-keyword | 69 | 0 | 0.072 | 0.130 | 0.174 | 0.304 | 0.119 | 0.161 | 0.918 | 0.000 | 0.380 | 15.3 | 245.6 |

### baseline-keyword-mem by category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.333 | 0.444 | 0.667 | 0.388 | – |
| schedule | 8 | 0 | 0.125 | 0.250 | 0.375 | 0.205 | – |
| supply_count | 7 | 0 | 0.000 | 0.000 | 0.143 | 0.018 | – |
| price | 8 | 0 | 0.000 | 0.375 | 0.625 | 0.186 | – |
| special_supply | 9 | 0 | 0.222 | 0.444 | 0.556 | 0.294 | – |
| restriction | 7 | 0 | 0.143 | 0.429 | 0.857 | 0.301 | – |
| correction | 9 | 0 | 0.111 | 0.778 | 0.778 | 0.389 | 0.000 |
| cross_notice | 6 | 0 | 0.056 | 0.167 | 0.167 | 0.167 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.167 | 0.250 | 0.083 | – |

### diag-noscope-keyword-mem by category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.000 | 0.111 | 0.444 | 0.070 | – |
| schedule | 8 | 0 | 0.000 | 0.250 | 0.250 | 0.094 | – |
| supply_count | 7 | 0 | 0.000 | 0.000 | 0.143 | 0.018 | – |
| price | 8 | 0 | 0.000 | 0.000 | 0.125 | 0.016 | – |
| special_supply | 9 | 0 | 0.000 | 0.111 | 0.111 | 0.037 | – |
| restriction | 7 | 0 | 0.143 | 0.143 | 0.143 | 0.143 | – |
| correction | 9 | 0 | 0.000 | 0.667 | 0.778 | 0.222 | 0.000 |
| cross_notice | 6 | 0 | 0.056 | 0.167 | 0.167 | 0.167 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.000 | 0.167 | 0.017 | – |

### diag-novalidate-pg-hybrid by category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.000 | 0.222 | 0.444 | 0.101 | – |
| schedule | 8 | 0 | 0.125 | 0.250 | 0.500 | 0.184 | – |
| supply_count | 7 | 0 | 0.000 | 0.286 | 0.429 | 0.118 | – |
| price | 8 | 0 | 0.125 | 0.375 | 0.375 | 0.250 | – |
| special_supply | 9 | 0 | 0.111 | 0.222 | 0.222 | 0.167 | – |
| restriction | 7 | 0 | 0.143 | 0.286 | 0.714 | 0.274 | – |
| correction | 9 | 0 | 0.111 | 0.444 | 0.667 | 0.243 | 0.000 |
| cross_notice | 6 | 0 | 0.000 | 0.056 | 0.111 | 0.033 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.167 | 0.167 | 0.056 | – |

### diag-novalidate-pg-vector by category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.000 | 0.111 | 0.444 | 0.069 | – |
| schedule | 8 | 0 | 0.125 | 0.250 | 0.250 | 0.167 | – |
| supply_count | 7 | 0 | 0.286 | 0.429 | 0.429 | 0.357 | – |
| price | 8 | 0 | 0.000 | 0.250 | 0.375 | 0.146 | – |
| special_supply | 9 | 0 | 0.111 | 0.111 | 0.222 | 0.123 | – |
| restriction | 7 | 0 | 0.000 | 0.286 | 0.571 | 0.113 | – |
| correction | 9 | 0 | 0.333 | 0.444 | 0.556 | 0.405 | 0.000 |
| cross_notice | 6 | 0 | 0.000 | 0.111 | 0.167 | 0.056 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.167 | 0.167 | 0.056 | – |

### diag-novalidate-pg-keyword by category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.111 | 0.111 | 0.333 | 0.135 | – |
| schedule | 8 | 0 | 0.000 | 0.250 | 0.250 | 0.073 | – |
| supply_count | 7 | 0 | 0.000 | 0.143 | 0.143 | 0.029 | – |
| price | 8 | 0 | 0.250 | 0.250 | 0.500 | 0.286 | – |
| special_supply | 9 | 0 | 0.000 | 0.000 | 0.111 | 0.014 | – |
| restriction | 7 | 0 | 0.000 | 0.429 | 0.571 | 0.151 | – |
| correction | 9 | 0 | 0.222 | 0.222 | 0.556 | 0.267 | 0.000 |
| cross_notice | 6 | 0 | 0.000 | 0.000 | 0.000 | 0.000 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.167 | 0.167 | 0.056 | – |

## Unanswerable / abstention

| run | threshold | abstain recall | abstain precision | false abstain | top-score AUROC |
|---|---|---|---|---|---|
| baseline-keyword-mem | – | 0.000 | – | 0.000 | 0.733 |
| diag-noscope-keyword-mem | – | 0.000 | – | 0.000 | 0.771 |
| diag-novalidate-pg-hybrid | – | 0.000 | – | 0.000 | 0.796 |
| diag-novalidate-pg-vector | – | 0.000 | – | 0.000 | 0.630 |
| diag-novalidate-pg-keyword | – | 0.000 | – | 0.000 | 0.380 |
