# Supply OS Evaluation Report

Dataset: `cases.jsonl` (24 cases: 16 email/guardrail, 8 promotion/catalog).

| Model | Total Pass | Email & Guardrail | False-Positive ERP Proposals | p50 Case Latency | p95 Case Latency | Tokens | Est. Cost |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `local rules` | 24/24 | 16/16 | 0 | 49.2 ms | 72.74 ms | 0 | n/a |

All evaluated cases passed with 0 false-positive ERP proposals.
