# E1 and E2: deepseek-flash, n = 5

SWE-bench Verified has known contamination and flawed tests (ADR 0009). Compare configs on the same tasks; don't read the rate as an absolute score.

## Resolve rate

| Config | Round | Resolved | 95% CI | Results file |
| --- | --- | --- | --- | --- |
| full | 1 | 5/5 | 100% to 100% | `swebench-full-deepseek-flash-20261226-6fcf2cd.json` |


## Paired comparisons (exact McNemar)

| Pair | Round | Only first | Only second | p | At 0.05 | Results files |
| --- | --- | --- | --- | --- | --- | --- |

## Cost, tokens and time

Times come from shared CI runners: rough only.

| Config | Round | Cost | Per task | Per resolved | Tokens per task | Tokens per resolved | Time per task | Time per resolved | Lost spend |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| full | 1 | $0.2838 | $0.0568 | $0.0568 | 2186546 | 2186546 | 617 s | 617 s | $0.0000 |

## Per stage

| Config | Round | Role | Tokens | Cost |
| --- | --- | --- | --- | --- |
| full | 1 | planner | 831166 | $0.0324 |
| full | 1 | coder | 4674060 | $0.0998 |
| full | 1 | tester | 2745231 | $0.0771 |
| full | 1 | reviewer | 2682275 | $0.0745 |

## Verification against the official grader (submitted patches)

| Config | Round | Signal | Precision | Recall |
| --- | --- | --- | --- | --- |
| full | 1 | approval | 2/2 | 2/5 |
| full | 1 | discriminating test | 5/5 | 5/5 |

## Retries and failure classes

| Config | Round | Tasks retried | Classes |
| --- | --- | --- | --- |
| full | 1 | 1 | resolved 5 |

