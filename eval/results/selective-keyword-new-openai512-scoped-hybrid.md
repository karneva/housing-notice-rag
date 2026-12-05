# selective-keyword-new-openai512-scoped-hybrid

| run | scored | blocked | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | gold reachable | forbidden@10 | abstain AUROC | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| selective-keyword-new-openai512-scoped-hybrid | 69 | 0 | 0.149 | 0.402 | 0.522 | 0.623 | 0.306 | 0.383 | 0.977 | 0.000 | 0.821 | 434.6 | 1854.2 |

## By category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.333 | 0.556 | 0.667 | 0.406 | – |
| schedule | 8 | 0 | 0.375 | 0.625 | 0.750 | 0.438 | – |
| supply_count | 7 | 0 | 0.143 | 0.571 | 0.571 | 0.333 | – |
| price | 8 | 0 | 0.250 | 0.750 | 0.750 | 0.410 | – |
| special_supply | 9 | 0 | 0.000 | 0.333 | 0.333 | 0.106 | – |
| restriction | 7 | 0 | 0.000 | 0.571 | 1.000 | 0.342 | – |
| correction | 9 | 0 | 0.111 | 0.778 | 0.778 | 0.374 | 0.000 |
| cross_notice | 6 | 0 | 0.042 | 0.167 | 0.333 | 0.194 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.167 | 0.333 | 0.072 | – |

## Blocked items

(none)
