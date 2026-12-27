# E1 and E2: deepseek-flash, n = 150

SWE-bench Verified has known contamination and flawed tests (ADR 0009). Compare configs on the same tasks; don't read the rate as an absolute score.

## Resolve rate

| Config | Round | Resolved | 95% CI | Results file |
| --- | --- | --- | --- | --- |
| coder | 1 | 108/150 | 65% to 79% | `swebench-coder-deepseek-flash-20261227-7ce73a2.json` |
| coder-retry | 1 | 91/150 | 53% to 69% | `swebench-coder-retry-deepseek-flash-20261227-7ce73a2.json` |
| full | 1 | 104/150 | 62% to 77% | `swebench-full-deepseek-flash-20261227-7ce73a2.json` |


## Paired comparisons (exact McNemar)

| Pair | Round | Only first | Only second | p | At 0.05 | Results files |
| --- | --- | --- | --- | --- | --- | --- |
| coder-retry vs full (main) | 1 | 8 | 21 | 0.0241 | significant | `swebench-coder-retry-deepseek-flash-20261227-7ce73a2.json`, `swebench-full-deepseek-flash-20261227-7ce73a2.json` |
| coder vs full (secondary) | 1 | 14 | 10 | 0.5413 | Not significant | `swebench-coder-deepseek-flash-20261227-7ce73a2.json`, `swebench-full-deepseek-flash-20261227-7ce73a2.json` |

## Cost, tokens and time

Times come from shared CI runners: rough only.

| Config | Round | Cost | Per task | Per resolved | Tokens per task | Tokens per resolved | Time per task | Time per resolved | Lost spend |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| coder | 1 | $1.6568 | $0.0110 | $0.0153 | 485149 | 673818 | 178 s | 247 s | $0.0000 |
| coder-retry | 1 | $3.4436 | $0.0230 | $0.0378 | 972683 | 1603323 | 610 s | 1006 s | $0.0000 |
| full | 1 | $7.3314 | $0.0489 | $0.0705 | 1734722 | 2502003 | 897 s | 1294 s | $0.1101 |

## Per stage

| Config | Round | Role | Tokens | Cost |
| --- | --- | --- | --- | --- |
| coder | 1 | coder | 72772385 | $1.6568 |
| coder-retry | 1 | coder | 145902421 | $3.4436 |
| full | 1 | planner | 27171736 | $1.3019 |
| full | 1 | coder | 130092471 | $2.9621 |
| full | 1 | tester | 72344493 | $1.9268 |
| full | 1 | reviewer | 30599603 | $1.1406 |

## Verification against the official grader (submitted patches)

| Config | Round | Signal | Precision | Recall |
| --- | --- | --- | --- | --- |
| full | 1 | approval | 77/95 | 77/104 |
| full | 1 | discriminating test | 103/135 | 103/104 |

## Retries and failure classes

| Config | Round | Tasks retried | Classes |
| --- | --- | --- | --- |
| coder | 1 | 0 | resolved 108, stalled 19, tests_fail 17, budget_exceeded:turns 6 |
| coder-retry | 1 | 65 | resolved 91, no_patch 29, approved_but_wrong 24, stalled 6 |
| full | 1 | 69 | resolved 104, approved_but_wrong 18, tests_fail 13, no_patch 10, stalled 4, budget_exceeded:time 1 |

