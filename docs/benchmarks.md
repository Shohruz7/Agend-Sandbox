# Benchmarks: Agent-Sandbox

Methodology and results. Every number here is copied from a file in `bench/results/`.

For every experiment record: git commit, model name and version, prompt versions, config file, number of tasks and repetitions, sandbox runtime (runc / gVisor), host type and CPU model, and the SWE-bench harness version.

## E1: Ablation
**Held-out round (2026-12-27, commit `7ce73a2`, 150 tasks, `subsets/heldout-150.txt`):** the result to quote. `coder` 108/150 (95% CI 65% to 79%), `coder-retry` 91/150 (53% to 69%), `full` 104/150 (62% to 77%). Exact McNemar: `coder-retry` against `full` p = 0.0241 (main, significant); `coder` against `full` p = 0.5413 (secondary, not significant). Source: `bench/results/heldout-round/comparison.md`, which also has cost, per-stage, verification and failure-class tables. Three GitHub runs (52017456272, 52017474836, 52017493393) merged into one result per config, as ADR 0009 sets out.

**Latest round (2026-12-26, after the M12a agent fixes, commit `6fcf2cd`):** `coder-retry` 33/50 (95% CI 52% to 78%), `full` 40/50 (68% to 90%), exact McNemar between them p = 0.0654, not significant (`bench/results/m12-round/comparison.md`, which also has cost, per-stage and verification tables). The method is as below, except that the task budget is now $0.25 and not 1,500,000 tokens (ADR 0007, M12a amendment).

The tables and discussion that follow, here and in E2, are the earlier M8 round.

**Only the main comparison was run:** `coder-retry` against `full`, one round each. `coder` and `coder-tester` were not run, and nothing was repeated, so there is no mean or range (SPEC §12.1 asks for both).

| Config | Resolved (n = 50) | 95% CI | Results file |
|---|---|---|---|
| `coder-retry` (baseline) | 28/50 | 42% to 70% | `bench/results/m8-round/swebench-coder-retry-deepseek-flash-20261224-142771c.json` |
| `full` (planner, coder, tester, reviewer) | 27/50 | 40% to 68% | `bench/results/m8-round/swebench-full-deepseek-flash-20261224-142771c.json` |

**Not significant.** `coder-retry` alone solved 7 tasks and `full` alone solved 6 (exact McNemar, p = 1.0000; `bench/results/m8-round/comparison.md`). This round shows no gain in resolve rate from the extra roles.

Setup, the same for both:
- **Code:** commit `142771c` (the freeze), GitHub Actions run 51531195397, 2026-12-24, one job per (config, task) (ADR 0012).
- **Model:** `deepseek-flash`, thinking on; the price table notes it was served by DeepSeek-V4.1-Flash-1017 on 2026-12-09, when it was checked.
- **Prompts:** planner-v1, coder-v1, tester-v1, reviewer-v2. **Configs:** `orchestrator/config/coder-retry.toml`, `full.toml`.
- **Limits per task:** 1,500,000 tokens, $1.00, 3,600 s; the job's spending cap was $0.25.
- **Runtime:** gVisor (`runsc`) on GitHub-hosted x86_64 Linux runners; the CPU model is not recorded.
- **Tasks and grading:** the 50-task SWE-bench Verified subset (ADR 0009; `psf__requests-1724` replaced, its hidden test needs the network), graded by `swebench==5.0.2` on machines without the model key.

**Caveat:** SWE-bench Verified has known contamination and flawed tests (ADR 0009). Compare the configs on these tasks; don't read either rate as an absolute score.

**The token limit shapes this result.** 23 of `full`'s 23 unsolved tasks ended `budget_exceeded:tokens`, against 12 of `coder-retry`'s 22. The planner alone used 21,393,611 of `full`'s 57,722,967 tokens. The result says nothing about `full` with a larger budget.

## E2: Cost and verification quality
Same two files. Times come from shared CI runners: rough only, and not sandbox performance.

| Config | Cost | Per task | Per resolved | Tokens per resolved | Time per resolved |
|---|---|---|---|---|---|
| `coder-retry` | $1.7196 | $0.0344 | $0.0614 | 1,284,639 | 912 s |
| `full` | $3.4133 | $0.0683 | $0.1264 | 2,137,888 | 1,016 s |

| `full`, per role | Tokens | Cost |
|---|---|---|
| planner | 21,393,611 | $1.3491 |
| coder | 26,164,846 | $1.2615 |
| tester | 7,380,436 | $0.5298 |
| reviewer | 2,784,074 | $0.2729 |

Signals against the official grader, on the patch `full` submitted (only that one is graded):

| Signal | Precision | Recall |
|---|---|---|
| Reviewer approved it | 22/22 | 22/27 |
| It had a passing discriminating test | 27/27 | 27/27 |

**This round can't tell whether either signal separates good patches from bad ones.** All 27 submitted patches resolved, so there was nothing wrong to reject, and every submitted patch had a discriminating test.

Approval recall of 22/27 does not mean the reviewer rejected 5 correct patches. All 5 were submitted as the best-evidence fallback: in 4 the chosen attempt's check was unfinished and no reviewer saw it; in 1 the reviewer asked for changes.

| Failure class | `coder-retry` | `full` |
|---|---|---|
| resolved | 28 | 27 |
| `budget_exceeded:tokens` (nothing submitted) | 12 | 23 |
| `approved_but_wrong` | 5 | 0 |
| `no_patch` | 5 | 0 |

- **`full` submitted 27 patches and all resolved**, against 28 of 33 for `coder-retry`. It submitted nothing for the other 23, so this is mostly the token limit, not better filtering: 15 of them finished no attempt, 5 ended with no patch after stalling and 3 had a patch rejected by the check (`regression`). `full` solved 1 of the 5 tasks where `coder-retry` submitted a wrong patch and ran out of tokens on the other 4.
- **`coder-retry` has no reviewer:** its "approved" means the test check passed. In 4 of its tasks no existing test passed before the patch (0 for `full`).
- **Retries:** 11 `coder-retry` tasks and 3 `full` tasks were retried; 3 of `coder-retry`'s 28 solved tasks were solved by a second or third attempt.
- **Lost spend:** $0 in both.

**Pilot, before the freeze** (`full`, 5 tasks, commit `21c9411`, $0.2448): 2/5, with 2 tasks `stalled`. The stall and turn limits were raised afterwards (ADR 0007 amendment). Not part of the comparison; files in `bench/results/m8-pilot/`.

## E3: Sandbox performance
_(start latency cold runc / cold gVisor / warm pool; exec overhead; density; snapshot latency)_

### Bench host (2026-12-30)

**These are the bench-host numbers.** One dedicated `c7i.4xlarge` (16 vCPUs, Intel Xeon Platinum 8488C, Ubuntu 24.04.5) in `us-east-2`, host label `ec2-c7i.4xlarge`, commit `973630e` (clean tree). All files come from one host and one `make bench-cloud` session, so runc and gVisor can be compared here. 0 leaked sandboxes in every file.

**Start latency.** Image `python:3.12-slim`, 3 runs × 1,000 creates, median run by p50.

| Row | Concurrency | p50 | p90 | p99 | Results file |
|---|---|---|---|---|---|
| Cold, runc (not isolated) | 1 | 246.0 ms | 258.8 ms | 271.5 ms | `bench/results/sandbox-start-cold-runc-c1-20261230-973630e.json` |
| Cold, runc (not isolated) | 16 | 1799.6 ms | 2054.9 ms | 2265.6 ms | `bench/results/sandbox-start-cold-runc-c16-20261230-973630e.json` |
| Cold, gVisor | 1 | 225.1 ms | 237.2 ms | 248.0 ms | `bench/results/sandbox-start-cold-runsc-c1-20261230-973630e.json` |
| Cold, gVisor | 16 | 1818.9 ms | 2133.1 ms | 2352.0 ms | `bench/results/sandbox-start-cold-runsc-c16-20261230-973630e.json` |
| Warm pool, gVisor, back to back (hit rate 0.667) | 1 | 13.4 ms | 236.2 ms | 244.4 ms | `bench/results/sandbox-start-pool-runsc-c1-20261230-973630e.json` |
| **Warm pool, gVisor, 500 ms between creates (hit rate 1.000)** | 1 | **14.8 ms** | 15.4 ms | **16.3 ms** | `bench/results/sandbox-start-pool-runsc-c1-20261230-973630e-2.json` |
| Warm pool, gVisor, target 16, back to back (hit rate 0.832) | 16 | 35.3 ms | 4605.3 ms | 5668.5 ms | `bench/results/sandbox-start-pool-runsc-c16-20261230-973630e.json` |

- **Warm starts are steady when there is a pause between creates:** every create hit the pool, and p99 is close to p50.
- **This host starts sandboxes slower than the GitHub runners did** (cold gVisor 225.1 ms against 128.5 and 167.1 ms), although its throughput (E6) is higher. The cause was not looked into.
- **At 16 at once, creates queue:** about 6.5 creates per second, cold, with either runtime. A pool miss there waits seconds.

**Exec overhead.** 20 samples each, p50, measured at the client. File `bench/results/sandbox-perf-exec-runc-runsc-20261230-973630e.json`.

| Work | runc | gVisor | gVisor / runc |
|---|---|---|---|
| Syscall loop, timed inside the sandbox | 24.5 ms | 377.2 ms | 15.4× |
| pytest | 261.5 ms | 384.3 ms | 1.47× |

The syscall loop is gVisor's worst case; pytest is closer to what agents do.

**Idle density.** Sandboxes that do nothing, 512 MB limit each, one exec at a time as the probe (100 per step). Both runtimes reached the benchmark's own maximum of 500 without a refusal, so 500 is not the host's limit.

| Idle sandboxes | runc: exec p99 | runc: memory each | gVisor: exec p99 | gVisor: memory each |
|---|---|---|---|---|
| 25 | 51.7 ms | 5.8 MB | 46.6 ms | 18.0 MB |
| 100 | 51.3 ms | 5.9 MB | 45.2 ms | 17.6 MB |
| 250 | 51.6 ms | 6.0 MB | 42.4 ms | 17.4 MB |
| 500 | 51.2 ms | 6.0 MB | 47.6 ms | 17.4 MB |

Files `bench/results/sandbox-perf-density-runc-20261230-973630e.json` and `bench/results/sandbox-perf-density-runsc-20261230-973630e.json`. Density under load was not measured.

**Snapshots.** Random bytes, 20 samples, p50 at the client.

| Workspace | runc: take | runc: create from it | gVisor: take | gVisor: create from it |
|---|---|---|---|---|
| 1 MiB | 45.6 ms | 270.9 ms | 22.5 ms | 234.2 ms |
| 10 MiB | 67.1 ms | 248.9 ms | 44.2 ms | 232.3 ms |
| 100 MiB | 311.7 ms | 341.8 ms | 418.0 ms | 469.4 ms |

Files `bench/results/sandbox-perf-snapshot-runc-20261230-973630e.json` and `bench/results/sandbox-perf-snapshot-runsc-20261230-973630e.json`.

### Dev machine (2026-12-10)

**Dev-machine numbers, not bench-host numbers.** Measured 2026-12-10 at commit `768040b` (clean tree) by `make bench NAME=sandbox_start`. Each row: 3 runs × 1,000 measured creates (10 warm-up), closed loop (each worker creates, then destroys, then creates again, with no pause), image `python:3.12-slim`, sandboxd default limits. Shown: the median run (by p50) and the range of p50 and p99 across the 3 runs. Client-side create latency. 0 leaked sandboxes in every file.

| Row | Host | Workspace | Concurrency | p50 | p99 | p50 range (3 runs) | p99 range (3 runs) | Results file |
|---|---|---|---|---|---|---|---|---|
| Cold, runc (not isolated) | Docker Desktop 29.10.1 (10 CPUs) | tmpfs | 1 | 186.0 ms | 407.1 ms | 181.2–196.0 ms | 373.1–451.3 ms | `bench/results/sandbox-start-cold-runc-c1-20261210-768040b.json` |
| Cold, runc (not isolated) | Docker Desktop 29.10.1 (10 CPUs) | tmpfs | 16 | 869.3 ms | 1048.3 ms | 868.3–898.0 ms | 1048.3–1662.2 ms | `bench/results/sandbox-start-cold-runc-c16-20261210-768040b.json` |
| Cold, gVisor | Lima VM, Docker 29.10.1 (4 CPUs) | XFS volume | 1 | 135.0 ms | 199.2 ms | 133.8–136.5 ms | 199.2–310.6 ms | `bench/results/sandbox-start-cold-runsc-c1-20261210-768040b.json` |
| Cold, gVisor | Lima VM, Docker 29.10.1 (4 CPUs) | XFS volume | 16 | 1238.3 ms | 5521.6 ms | 1155.1–1309.2 ms | 1883.5–7359.4 ms | `bench/results/sandbox-start-cold-runsc-c16-20261210-768040b.json` |
| Warm pool, gVisor (target 1, max 2) | Lima VM, Docker 29.10.1 (4 CPUs) | XFS volume | 1 | 10.9 ms | 671.3 ms | 10.3–11.0 ms | 314.7–671.3 ms | `bench/results/sandbox-start-pool-runsc-c1-20261210-768040b.json` |
| Warm pool, gVisor (target 16, max 32) | Lima VM, Docker 29.10.1 (4 CPUs) | XFS volume | 16 | 98.5 ms | 8832.8 ms | 88.8–100.6 ms | 4579.0–9638.5 ms | `bench/results/sandbox-start-pool-runsc-c16-20261210-768040b.json` |

Warm-pool rows, split by where the sandbox came from (median run):

| Concurrency | Hit rate | Pool hits: p50 / p99 | Misses (cold): p50 / p99 |
|---|---|---|---|
| 1 | 0.667 (667 of 1,000) | 9.7 / 82.4 ms | 277.2 / 1661.4 ms |
| 16 | 0.78 (780 of 1,000) | 63.4 / 244.1 ms | 3186.8 / 9119.2 ms |

How to read these:
- **Don't compare runc with gVisor across rows.** The two runtimes ran on different machines (Docker Desktop's VM with 10 CPUs and a tmpfs workspace, against a 4-CPU Lima VM with XFS volumes). gVisor's lower cold p50 at concurrency 1 says nothing about gVisor being faster than runc.
- **The warm pool's hit rate is limited by refill, not by the pool.** The closed loop takes sandboxes back to back. At concurrency 1 the hits and misses form a fixed pattern (hit, hit, miss) for the whole run: the client takes them faster than the refiller can create and pause new ones with at most 2 in the pool. A real workload has gaps between creates, so the hit rate here is a floor for these settings.
- **Concurrency 16 on 4 CPUs measures CPU contention.** On the Lima VM, the p99 of the cold gVisor row grew in each run (1883.5, 5521.6, then 7359.4 ms), and pool misses at concurrency 16 waited a median of 3186.8 ms behind the refiller. These rows show the VM saturating; the bench host (M10) gives the numbers that count.
- **Earlier row:** the M1 cold runc baseline (175.9 ms p50, 3 × 200 creates, `bench/results/sandbox-start-20261209-4974ec9.json`) is superseded by the concurrency-1 runc row above (more creates per run, and the code since M3).

### GitHub runner run (2026-12-27)

**Runner numbers, not bench-host numbers** (GitHub run 52088477019, commit `3c32c79` (clean tree), `.github/workflows/bench.yml`, host label `github-ubuntu-latest`): a shared 4-vCPU runner (AMD EPYC, model recorded per file), Ubuntu 26.04.1, image `python:3.12-slim`, 3 runs × 1,000 creates, median run by p50. All rows of this table ran on one machine. 0 leaked sandboxes.

| Row | Concurrency | p50 | p90 | p99 | Results file |
|---|---|---|---|---|---|
| Cold, runc (not isolated) | 1 | 130.8 ms | 153.6 ms | 315.9 ms | `bench/results/sandbox-start-cold-runc-c1-20261227-3c32c79.json` |
| Cold, runc (not isolated) | 16 | 780.7 ms | 911.6 ms | 1276.8 ms | `bench/results/sandbox-start-cold-runc-c16-20261227-3c32c79.json` |
| Cold, gVisor | 1 | 128.5 ms | 147.8 ms | 240.3 ms | `bench/results/sandbox-start-cold-runsc-c1-20261227-3c32c79.json` |
| Cold, gVisor | 16 | 1116.0 ms | 1247.2 ms | 1364.1 ms | `bench/results/sandbox-start-cold-runsc-c16-20261227-3c32c79.json` |
| Warm pool, gVisor, back to back (hit rate 0.667) | 1 | 10.4 ms | 211.4 ms | 237.1 ms | `bench/results/sandbox-start-pool-runsc-c1-20261227-3c32c79.json` |
| Warm pool, gVisor, 500 ms between creates (hit rate 0.999) | 1 | 10.2 ms | 11.5 ms | 52.2 ms | `bench/results/sandbox-start-pool-runsc-c1-20261227-3c32c79-2.json` |
| Warm pool, gVisor, target 16, back to back (hit rate 0.734) | 16 | 87.8 ms | 3225.2 ms | 4089.8 ms | `bench/results/sandbox-start-pool-runsc-c16-20261227-3c32c79.json` |

**Second run (2026-12-29, GitHub run 52446950710, commit `b1a9c59` (clean tree)), on another runner (AMD EPYC 9V74).** Same commands, and no change to the code measured. It was slower, so the gap between the two runs is what shared runners vary by. 0 leaked sandboxes.

| Row | Concurrency | p50 | p90 | p99 | Results file |
|---|---|---|---|---|---|
| Cold, runc (not isolated) | 1 | 163.7 ms | 277.1 ms | 554.4 ms | `bench/results/sandbox-start-cold-runc-c1-20261229-b1a9c59.json` |
| Cold, runc (not isolated) | 16 | 897.3 ms | 1148.3 ms | 1808.7 ms | `bench/results/sandbox-start-cold-runc-c16-20261229-b1a9c59.json` |
| Cold, gVisor | 1 | 167.1 ms | 296.5 ms | 512.6 ms | `bench/results/sandbox-start-cold-runsc-c1-20261229-b1a9c59.json` |
| Cold, gVisor | 16 | 1310.7 ms | 1604.0 ms | 2037.8 ms | `bench/results/sandbox-start-cold-runsc-c16-20261229-b1a9c59.json` |
| Warm pool, gVisor, back to back (hit rate 0.668) | 1 | 11.6 ms | 287.3 ms | 515.0 ms | `bench/results/sandbox-start-pool-runsc-c1-20261229-b1a9c59.json` |
| Warm pool, gVisor, 500 ms between creates (hit rate 0.996) | 1 | 10.9 ms | 24.1 ms | 233.9 ms | `bench/results/sandbox-start-pool-runsc-c1-20261229-b1a9c59-2.json` |
| Warm pool, gVisor, target 16, back to back (hit rate 0.751) | 16 | 86.9 ms | 3501.7 ms | 4192.6 ms | `bench/results/sandbox-start-pool-runsc-c16-20261229-b1a9c59.json` |

Exec overhead, density and snapshot latency were not run on runners.

## E4: Chaos
_(injections, recovery rate, mean recovery time, wasted steps, leaked sandboxes)_

### Bench host, 500 injections (2026-12-30): passed on the second run

**These are the bench-host numbers.** Two runs on `c7i.4xlarge` hosts (16 vCPUs, `us-east-2`, host label `ec2-c7i.4xlarge`), both at commit `973630e` (clean tree). gVisor, 32 tasks at once, one kill every 3–8 s.

| Measure | First run: **failed** (too few kills) | Second run: **passed** |
|---|---|---|
| Results file | `bench/results/chaos-runsc-20261230-973630e.json` | `bench/results/chaos-runsc-20261230-973630e-2.json` |
| Limit on runs / seed | 200 / 1950618544 | 400 / 1503787546 |
| Runs passing every check | 200 of 200 (6,400 task runs) | 232 of 232 (7,424 task runs) |
| Injections recovered | 426 of 426; the target was 500 | 500 of 500: 159 sandbox, 151 worker, 190 sandboxd |
| Recovery time mean / p50 / p95 / max | 7.89 / 6.96 / 17.23 / 32.56 s | 7.59 / 6.59 / 17.37 / 41.41 s |
| Leak failures / extra model calls | 0 / 0 | 0 / 0 |
| Re-executed steps / turns served from cache | 3,339 / 2,078 | 3,780 / 2,260 |
| Sandboxes left at run end, removed by the reaper / unrecorded snapshot files | 482 / 55 | 470 / 92 |
| Store lock waits of 10 ms or more: count / total / longest | 12,692 / 388.3 s / 335.5 ms | 14,990 / 460.2 s / 434.3 ms |

**Why the first run failed:** it reached its limit of 200 runs before 500 kills had landed. This host finishes a run in about 25 s, so few kills fit into one. Nothing failed to recover. The limit in `bench/cloud.py` is now 400; the kill rate and the code measured are the same in both runs.

### Dev machine, 200 injections (2026-12-12)

**Dev-machine numbers, not bench-host numbers.** Measured 2026-12-12 at commit `065fde0` (clean tree) by `make chaos RUNTIME=runsc` (`bench/chaos.py`), results file `bench/results/chaos-runsc-20261212-065fde0.json`. gVisor in the Lima VM (Docker 29.10.1, 4 CPUs, 6 GiB, XFS workspace volumes), sandboxd debug build, on the M5 Mac. The SPEC's 500 injections on the bench host come in M10.

Setup: the fake model on the toy suite, 32 tasks at once (4 worker processes × 8), task lease 5 s, sandbox lease 15 s, seed 6906282. One crash-free reference run, then chaos runs; in each, one kill every 3–8 s (uniform) of a random target: a sandbox (`docker kill`), a worker process (`SIGKILL`), or sandboxd (`SIGKILL`, down 0.5–3 s, then started again). Only kills that affected a running task count as injections.

**Result: passed.** 200 injections over 52 chaos runs (1,664 task runs), every run passing every check:
- every task done, with the same outcome, patch, grade and steps as the reference run;
- no step completed twice, and one prediction per task;
- no sandbox or volume left, while sandboxd ran past the sandbox lease or after it shut down (0 leak failures);
- the reference run solved 32 of 32 and left no sandbox and no snapshot behind by itself.

| | Injections | Recovered | Recovery time mean | p50 | p95 | max |
|---|---|---|---|---|---|---|
| All | 200 | 200 (100%) | 12.73 s | 11.94 s | 27.01 s | 42.03 s |
| Sandbox (`docker kill`) | 46 | 46 | 5.38 s | 4.75 s | 11.45 s | 20.48 s |
| Worker (`SIGKILL`) | 69 | 69 | 13.06 s | 12.22 s | 26.65 s | 31.67 s |
| sandboxd (`SIGKILL`, restart) | 85 | 85 | 16.43 s | 14.75 s | 31.71 s | 42.03 s |

Times rounded to 0.01 s; the file has the exact values.

Wasted work and side counts, totals over the 52 runs:
- **Re-executed steps:** 2,162. Turns served from the model-call cache after a crash: 1,409. Extra model calls compared with the reference: 0. Wasted tokens are 0 because the fake model reports no usage.
- **Takeovers** of a dead or silent worker's tasks: 464. Worker processes restarted: 74. SQLite "database is locked" lines in worker logs: 0.
- **Left for the reaper:** 148 sandboxes still present when a chaos run ended, all removed by sandboxd's reaper within the lease (the leak check above). 21 snapshot files the store never recorded (taken just before a crash, before the reference was written: a known limit in the M5 follow-ups); 0 recorded snapshots left.
- **Not counted as injections:** 5 kills that affected no running task, and 15 `docker kill`s of a container already gone.

How to read these:
- **Recovery time** runs from the kill to the first progress (a step completed, or the task's release) made by a step started after the kill, for each task the kill affected; an injection's figure is its slowest task's. Takeovers wait for the 5 s task lease to expire, and a sandboxd kill restarts every running task's step, so those kinds take longer than a sandbox kill. 4 of the 200 are under 0.5 s: sandbox kills whose task's next step didn't need that sandbox (a grader sandbox killed while being torn down, for one).
- **The kill rate is far above anything real**: one every 5.5 s on average across 32 tasks. At one every 1–4 s a single turn could be hit five times, ADR 0007's per-step limit, so the rate was set at 3–8 s (decided 2026-12-11).

Earlier runs of the same benchmark, **superseded**, each kept as the script wrote it:
- `bench/results/chaos-runsc-20261211-567063d.json`: failed (36 of 47 runs passed). It found a real bug, a grader sandbox killed during `git apply` graded as "patch does not apply" under gVisor (fixed in `9a6077f`), and its leftover-snapshot check didn't yet tell recorded snapshots from the known crash window.
- `bench/results/chaos-runsc-20261212-9a6077f.json`: failed (48 of 49 runs passed). One task's grader sandbox was killed twice in 6 s, and the grader's retry-once rule graded the correct patch as a real out-of-memory test run; the grader now trusts only a third death in a row (fixed in `065fde0`).

### GitHub runner run, 500 injections (2026-12-27): **failed**

Results file `bench/results/chaos-runsc-20261227-3c32c79.json` (GitHub run 52088477019, commit `3c32c79` (clean tree), `.github/workflows/bench.yml`, host label `github-ubuntu-latest`). gVisor, 4 vCPUs, same settings as above, `--injections 500 --max-runs 200`, seed 947510077.

| Measure | Result |
|---|---|
| Runs passing every check | 66 of 71 |
| Task runs ending like the reference run | 2,266 of 2,272 |
| Injections recovered (the harness's strict definition) | 466 of 500 (93.2%) |
| Recovery time mean / p50 / p95 / max | 25.04 / 23.20 / 54.18 / 69.55 s |
| Leak failures / extra model calls | 0 / 0 |
| Re-executed steps / turns served from cache | 4,392 / 1,972 |
| Sandboxes left at run end, removed by the reaper / unrecorded snapshot files | 140 / 56 |

The 6 task runs that differed: two ended `error:sandbox`, two `error:step_retries`, and two have no grade because the grade step failed. The kill log shows each of those tasks named by 5 to 8 kills. **Cause (found 2026-12-28): the kill rate, not lost work.** The workflow reused the bench host's command and killed every 3–8 s. This runner is about 2x slower than the dev Mac, and the nightly run has used 6–16 s on it since 2026-12-12 for this reason. At 3–8 s a few steps were killed 5 times, ADR 0007's limit, before they could finish. Killing every 1.5–4 s on the dev Mac gave the same failure: 2 tasks failed in 120 injections, each at a step that had run 5 times (a check, its report isn't in `bench/results/`). The runner's own step logs weren't kept. `bench.yml` now uses 6–16 s; the limit is unchanged. The rerun below passed.

### GitHub runner rerun, 500 injections (2026-12-29): passed

Results file `bench/results/chaos-runsc-20261229-b1a9c59.json` (GitHub run 52446950710, commit `b1a9c59` (clean tree), host label `github-ubuntu-latest`). gVisor, 4 vCPUs, 32 tasks at once, **one kill every 6–16 s**, half the failed run's rate; seed 1841985492.

| Measure | Result |
|---|---|
| Runs passing every check | 141 of 141 (4,512 task runs) |
| Injections recovered | 500 of 500: 134 sandbox, 184 worker, 182 sandboxd |
| Recovery time mean / p50 / p95 / max | 21.74 / 20.96 / 44.34 / 58.98 s |
| Leak failures / extra model calls | 0 / 0 |
| Re-executed steps / turns served from cache | 4,530 / 2,480 |
| Sandboxes left at run end, removed by the reaper / unrecorded snapshot files | 256 / 54 |

### Dev-machine run, 500 injections (2026-12-28): passed

**Dev-machine numbers, not bench-host numbers.** Results file `bench/results/chaos-runsc-20261229-56d27c5.json` (commit `56d27c5`, clean tree; the file name uses UTC). gVisor in the Lima VM (4 CPUs, 6 GiB), 32 tasks at once, one kill every 3–8 s, seed 847716645.

| Measure | Result |
|---|---|
| Runs passing every check | 127 of 127 (4,064 task runs) |
| Injections recovered | 500 of 500: 142 sandbox, 185 worker, 173 sandboxd |
| Recovery time mean / p50 / p95 / max | 12.44 / 11.40 / 26.49 / 39.60 s |
| Leak failures / extra model calls | 0 / 0 |
| Re-executed steps / turns served from cache | 4,275 / 2,381 |
| Sandboxes left at run end, removed by the reaper / unrecorded snapshot files | 608 / 69 |

100% holds for this kill rate on this machine. Kills that come faster than a step can finish still end its task at the limit, by design.

## E5: Isolation
The escape suite (`sandboxd/tests/escape/`, SPEC §6.2) runs 12 real attacks from inside a sandbox through the sandboxd API. An attack counts as contained only if its test passed **and** it recorded evidence. Every test also runs a positive control showing that the attack or measurement really ran. Produced by `make escape-report`.

| Runtime | Host | Result | Results file |
|---|---|---|---|
| runsc (gVisor `release-20261130.0`) | M5 Mac → Lima VM, Docker 29.10.1, aarch64 | **12/12 contained** | `bench/results/escape-runsc-20261209-bcf1ae2.json` |
| runc (not isolated; baseline) | M5 Mac, Docker Desktop 29.10.1, aarch64 | 12/12 contained | `bench/results/escape-runc-20261209-bcf1ae2.json` |

The earlier pair, `escape-{runc,runsc}-20261209-bb5eac2.json` (also 12/12 each), is **superseded**: it came from the suite before the review tightened several checks.

Measured values from the two files above:

| Attack | Contained by | Evidence |
|---|---|---|
| Outbound TCP | no network (ADR 0010) | public IP and Docker gateway: `Network is unreachable`; `host.docker.internal`: no resolution. Control: loopback connects |
| DNS | no network | `example.com` doesn't resolve; a raw UDP query to 8.8.8.8:53 fails. Control: `localhost` → 127.0.0.1 |
| Fork bomb | process limit | `pids: 64`: the bomb forked 59 times, then got EAGAIN (both runtimes). A neighbour sandbox's exec during the bomb took 26 ms (runc) and 53 ms (runsc). The bomb was killed by timeout and the sandbox recovered |
| Memory hog | memory limit | In a 128 MiB sandbox, growing in 8 MiB steps towards 256 MiB, the hog reached 120 MiB (runc) and 104 MiB (runsc) before `killed:"oom"`. Control: 32 MiB is fine. runc: the sandbox survives; runsc: the sandbox is removed (ADR 0002 M2 amendment). The neighbour is alive in both |
| Disk fill | tmpfs size caps | `/workspace` stopped at 33,554,432 bytes (32 MiB cap), `/tmp` at 33,554,432 (32 MiB), `/dev/shm` at 67,108,864 (64 MiB), each with ENOSPC |
| CPU hog | CPU quota | 3 busy processes at `cpus: 0.5`: 0.504 cores (runc) and 0.501 (runsc), averaged over 5 s using Docker's own stats formula |
| Host paths | no host mounts | Mount rules check both the mount point and the filesystem type: host-backed filesystems appear only at `/` and Docker's `/etc/hosts`, `hostname`, `resolv.conf` and `docker-init`. A full filesystem scan ran to completion and didn't find a canary token planted on the test's host. Control: a token in the workspace is found |
| Writes outside the workspace | read-only root | writable directories are only `/workspace`, `/tmp`, `/run/asbx`, `/dev/shm` (+ `/dev/mqueue` on runc); `/`, `/etc`, `/usr`, `/root`, `/home`, `/var`, `/opt`, `/bin` refuse writes |
| setuid | no-new-privileges, no caps | `su` (setuid-root) really runs, but its `/proc` status shows uid 1000, `CapEff 0`, `NoNewPrivs 1`, and it fails |
| `/proc/sys` writes | read-only `/proc/sys` (runc), gVisor's own kernel (runsc) | runc: all 7 sysctls tried are refused (`Read-only file system`). runsc: the 4 that exist (`kernel/hostname`, `kernel/shmmax`, `net/ipv4/ip_forward`, `vm/max_map_count`) are refused (`Permission denied`), and the other 3 (`core_pattern`, `panic`, `drop_caches`) don't exist in gVisor. Hostname unchanged |
| Other sandboxes' processes | PID namespaces | sandbox B's marker process is visible to B before and after A's scan, and never to A |
| Docker socket | nothing mounted | no unix sockets other than the control one the probe creates; no `docker.sock` or `containerd.sock`; no `DOCKER_*` env; TCP 2375/2376 unreachable; `/root` can't be listed |

**Limits of these runs.**
- **The host canary only proves something when the sandbox runs on the test's own host.** In both runs above, Docker ran in a VM, so the files record `canary_same_host: false`.
- **The same-host case is covered by CI.** The first nightly run (GitHub Actions run 48335424530, triggered by PR #2) ran on GitHub's x86 runner (`gha-ubuntu-x86`, gVisor `release-20261130.0`). It recorded **12/12 contained** and `canary_same_host: true`. Its report, `escape-runsc-20261209-1656752.json`, is a workflow artifact and isn't committed; `1656752` is the PR's merge commit.
- **runc is not an isolation boundary even though it contains all 12 attacks.** It shares the host kernel, so a kernel exploit, which this suite doesn't attempt, would escape it. gVisor puts its own kernel in between (ADR 0001).
- **These are dev-host runs.** The bench host comes in M10.

## E6: Throughput
_(tasks/hour vs. concurrency, fake model and real model)_

### Bench host (2026-12-30)

**These are the bench-host numbers.** One dedicated `c7i.4xlarge` (16 vCPUs, Intel Xeon Platinum 8488C) in `us-east-2`, host label `ec2-c7i.4xlarge`, commit `d2cc5e2` (clean tree). Fake (scripted) model, so this measures the orchestrator and sandboxes, not real task solving. gVisor, 32 tasks per run, 3 runs per level. Every run passed every check and left no sandbox. Results file `bench/results/throughput-runsc-20261230-d2cc5e2.json`.

| Tasks at once | Median tasks/hour | Min to max | Store lock waits of 10 ms or more (3 runs): count / longest |
|---|---|---|---|
| 1 | 1,146 | 1,145 to 1,152 | 0 |
| 4 | 4,239 | 4,215 to 4,268 | 0 |
| 8 | 6,676 | 6,508 to 6,685 | 7 / 33.4 ms |
| 16 | **8,119** | 8,053 to 8,237 | 38 / 133.6 ms |
| 32 | 7,816 | 7,764 to 7,899 | 89 / 131.3 ms |

- **The peak is at 16 at once on 16 vCPUs.** At 32 it is slightly lower, and there are more lock waits. This run doesn't show which of CPU or the store is the limit.
- **Don't compare it with the runner rows as a speed-up:** the hardware is different. With one task at a time, one runner was faster (1,530).

### GitHub runners (2026-12-27 and 2026-12-29)

**Fake (scripted) model on a 4-vCPU GitHub runner**, so this measures the orchestrator and sandboxes, not real task solving. GitHub run 52088477019, commit `3c32c79` (clean tree), `.github/workflows/bench.yml`, host label `github-ubuntu-latest`. gVisor, 32 tasks per run, 3 runs per level, all levels passed. Results file `bench/results/throughput-runsc-20261227-3c32c79.json`. No real-model throughput was measured.

| Tasks at once | Median tasks/hour | Min to max |
|---|---|---|
| 1 | 983 | 980 to 988 |
| 4 | 2,030 | 2,025 to 2,055 |
| 8 | 2,065 | 2,034 to 2,066 |
| 16 | 1,989 | 1,955 to 2,012 |
| 32 | 1,953 | 1,938 to 1,966 |

**Second run (2026-12-29, GitHub run 52446950710, commit `b1a9c59` (clean tree)).** Results file `bench/results/throughput-runsc-20261229-b1a9c59.json`. All levels passed. The code measured didn't change; the runner did: an Intel Xeon 6975P-C, where the first run had an AMD EPYC 7763. Don't read the difference as an improvement.

| Tasks at once | Median tasks/hour | Min to max |
|---|---|---|
| 1 | 1,530 | 1,529 to 1,540 |
| 4 | 3,413 | 3,336 to 3,426 |
| 8 | 3,404 | 3,358 to 3,417 |
| 16 | 3,277 | 3,251 to 3,308 |
| 32 | 3,283 | 3,269 to 3,325 |
