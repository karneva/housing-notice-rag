# selective-keyword-current-openai512-scoped-hybrid

| run | scored | blocked | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | gold reachable | forbidden@10 | abstain AUROC | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| selective-keyword-current-openai512-scoped-hybrid | 69 | 0 | 0.182 | 0.354 | 0.428 | 0.529 | 0.301 | 0.353 | 0.977 | 0.000 | 0.743 | 428.6 | 882.0 |

## By category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.222 | 0.556 | 0.556 | 0.337 | – |
| schedule | 8 | 0 | 0.375 | 0.375 | 0.750 | 0.419 | – |
| supply_count | 7 | 0 | 0.143 | 0.571 | 0.571 | 0.279 | – |
| price | 8 | 0 | 0.375 | 0.500 | 0.500 | 0.417 | – |
| special_supply | 9 | 0 | 0.000 | 0.111 | 0.333 | 0.090 | – |
| restriction | 7 | 0 | 0.143 | 0.429 | 0.714 | 0.330 | – |
| correction | 9 | 0 | 0.222 | 0.667 | 0.667 | 0.380 | 0.000 |
| cross_notice | 6 | 0 | 0.097 | 0.333 | 0.333 | 0.333 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.250 | 0.250 | 0.097 | – |

## Blocked items

(none)
