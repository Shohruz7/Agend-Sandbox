# E1 and E2: deepseek-flash, n = 5

SWE-bench Verified has known contamination and flawed tests (ADR 0009). Compare configs on the same tasks; don't read the rate as an absolute score.

## Resolve rate

| Config | Round | Resolved | 95% CI | Results file |
| --- | --- | --- | --- | --- |
| full | 1 | 2/5 | 0% to 80% | `swebench-full-deepseek-flash-20261224-21c9411.json` |


## Paired comparisons (exact McNemar)

| Pair | Round | Only first | Only second | p | At 0.05 | Results files |
| --- | --- | --- | --- | --- | --- | --- |

## Cost, tokens and time

Times come from shared CI runners: rough only.

| Config | Round | Cost | Per task | Per resolved | Tokens per task | Tokens per resolved | Time per task | Time per resolved | Lost spend |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| full | 1 | $0.2448 | $0.0490 | $0.1224 | 698306 | 1745765 | 292 s | 731 s | $0.0000 |

## Per stage

| Config | Round | Role | Tokens | Cost |
| --- | --- | --- | --- | --- |
| full | 1 | planner | 928411 | $0.0646 |
| full | 1 | coder | 1795580 | $0.1193 |
| full | 1 | tester | 364600 | $0.0268 |
| full | 1 | reviewer | 402939 | $0.0341 |

## Verification against the official grader (submitted patches)

| Config | Round | Signal | Precision | Recall |
| --- | --- | --- | --- | --- |
| full | 1 | approval | 2/2 | 2/2 |
| full | 1 | discriminating test | 2/2 | 2/2 |

## Retries and failure classes

| Config | Round | Tasks retried | Classes |
| --- | --- | --- | --- |
| full | 1 | 3 | stalled 2, resolved 2, no_patch 1 |

