# E1 and E2: deepseek-flash, n = 50

SWE-bench Verified has known contamination and flawed tests (ADR 0009). Compare configs on the same tasks; don't read the rate as an absolute score.

## Resolve rate

| Config | Round | Resolved | 95% CI | Results file |
| --- | --- | --- | --- | --- |
| coder-retry | 1 | 33/50 | 52% to 78% | `swebench-coder-retry-deepseek-flash-20261226-6fcf2cd.json` |
| full | 1 | 40/50 | 68% to 90% | `swebench-full-deepseek-flash-20261226-6fcf2cd.json` |


## Paired comparisons (exact McNemar)

| Pair | Round | Only first | Only second | p | At 0.05 | Results files |
| --- | --- | --- | --- | --- | --- | --- |
| coder-retry vs full (main) | 1 | 2 | 9 | 0.0654 | Not significant | `swebench-coder-retry-deepseek-flash-20261226-6fcf2cd.json`, `swebench-full-deepseek-flash-20261226-6fcf2cd.json` |

## Cost, tokens and time

Times come from shared CI runners: rough only.

| Config | Round | Cost | Per task | Per resolved | Tokens per task | Tokens per resolved | Time per task | Time per resolved | Lost spend |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| coder-retry | 1 | $1.1222 | $0.0224 | $0.0340 | 1008963 | 1528732 | 671 s | 1017 s | $0.0000 |
| full | 1 | $2.5419 | $0.0508 | $0.0635 | 1861904 | 2327380 | 913 s | 1141 s | $0.0000 |

## Per stage

| Config | Round | Role | Tokens | Cost |
| --- | --- | --- | --- | --- |
| coder-retry | 1 | coder | 50448169 | $1.1222 |
| full | 1 | planner | 8922682 | $0.4117 |
| full | 1 | coder | 46330463 | $0.9788 |
| full | 1 | tester | 26739094 | $0.7347 |
| full | 1 | reviewer | 11102978 | $0.4167 |

## Verification against the official grader (submitted patches)

| Config | Round | Signal | Precision | Recall |
| --- | --- | --- | --- | --- |
| full | 1 | approval | 28/34 | 28/40 |
| full | 1 | discriminating test | 39/48 | 39/40 |

## Retries and failure classes

| Config | Round | Tasks retried | Classes |
| --- | --- | --- | --- |
| coder-retry | 1 | 20 | resolved 33, no_patch 8, approved_but_wrong 6, stalled 3 |
| full | 1 | 21 | resolved 40, approved_but_wrong 6, tests_fail 3, stalled 1 |

