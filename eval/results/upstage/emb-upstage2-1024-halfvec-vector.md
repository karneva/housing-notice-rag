# emb-upstage2-1024-halfvec-vector

| run | scored | blocked | R@1 | R@3 | R@5 | R@10 | MRR@10 | nDCG@10 | gold reachable | forbidden@10 | abstain AUROC | p50 ms | p95 ms |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| emb-upstage2-1024-halfvec-vector | 69 | 0 | 0.168 | 0.417 | 0.493 | 0.623 | 0.323 | 0.396 | 0.977 | 0.000 | 0.611 | 101.1 | 624.3 |

> 경고: 질의 임베딩 중 실패한 시도 17회(RateLimitError 17). 재시도 전 백오프 대기가 embed/latency p50·p95에 섞였으므로 그 값을 질의 임베딩 지연으로 쓰지 않는다. 성공한 호출만의 지연: p50 48.0 ms, p95 63.6 ms (75회, config.embedding.query_latency). MRR·R@k에는 영향이 없다.

## By category

| category | n | blocked | R@1 | R@5 | R@10 | MRR@10 | forbidden@10 |
|---|---|---|---|---|---|---|---|
| eligibility_rule | 9 | 0 | 0.111 | 0.444 | 0.556 | 0.244 | – |
| schedule | 8 | 0 | 0.250 | 0.750 | 0.750 | 0.394 | – |
| supply_count | 7 | 0 | 0.143 | 0.857 | 1.000 | 0.410 | – |
| price | 8 | 0 | 0.125 | 0.375 | 0.875 | 0.313 | – |
| special_supply | 9 | 0 | 0.111 | 0.111 | 0.111 | 0.111 | – |
| restriction | 7 | 0 | 0.000 | 0.429 | 0.714 | 0.246 | – |
| correction | 9 | 0 | 0.556 | 0.889 | 0.889 | 0.685 | 0.000 |
| cross_notice | 6 | 0 | 0.097 | 0.333 | 0.500 | 0.361 | – |
| unanswerable | 0 | 0 | – | – | – | – | – |
| out_of_scope_judgement | 6 | 0 | 0.000 | 0.167 | 0.167 | 0.083 | – |

## Blocked items

(none)
