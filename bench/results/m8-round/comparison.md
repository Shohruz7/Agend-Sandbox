# E1 and E2: deepseek-flash, n = 50

SWE-bench Verified has known contamination and flawed tests (ADR 0009). Compare configs on the same tasks; don't read the rate as an absolute score.

## Resolve rate

| Config | Round | Resolved | 95% CI | Results file |
| --- | --- | --- | --- | --- |
| coder-retry | 1 | 28/50 | 42% to 70% | `swebench-coder-retry-deepseek-flash-20261224-142771c.json` |
| full | 1 | 27/50 | 40% to 68% | `swebench-full-deepseek-flash-20261224-142771c.json` |


## Paired comparisons (exact McNemar)

| Pair | Round | Only first | Only second | p | At 0.05 | Results files |
| --- | --- | --- | --- | --- | --- | --- |
| coder-retry vs full (main) | 1 | 7 | 6 | 1.0000 | Not significant | `swebench-coder-retry-deepseek-flash-20261224-142771c.json`, `swebench-full-deepseek-flash-20261224-142771c.json` |

## Cost, tokens and time

Times come from shared CI runners: rough only.

| Config | Round | Cost | Per task | Per resolved | Tokens per task | Tokens per resolved | Time per task | Time per resolved | Lost spend |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| coder-retry | 1 | $1.7196 | $0.0344 | $0.0614 | 719398 | 1284639 | 511 s | 912 s | $0.0000 |
| full | 1 | $3.4133 | $0.0683 | $0.1264 | 1154459 | 2137888 | 549 s | 1016 s | $0.0000 |

## Per stage

| Config | Round | Role | Tokens | Cost |
| --- | --- | --- | --- | --- |
| coder-retry | 1 | coder | 35969885 | $1.7196 |
| full | 1 | planner | 21393611 | $1.3491 |
| full | 1 | coder | 26164846 | $1.2615 |
| full | 1 | tester | 7380436 | $0.5298 |
| full | 1 | reviewer | 2784074 | $0.2729 |

## Verification against the official grader (submitted patches)

| Config | Round | Signal | Precision | Recall |
| --- | --- | --- | --- | --- |
| full | 1 | approval | 22/22 | 22/27 |
| full | 1 | discriminating test | 27/27 | 27/27 |

## Retries and failure classes

| Config | Round | Tasks retried | Classes |
| --- | --- | --- | --- |
| coder-retry | 1 | 11 | resolved 28, budget_exceeded:tokens 12, approved_but_wrong 5, no_patch 5 |
| full | 1 | 3 | resolved 27, budget_exceeded:tokens 23 |

