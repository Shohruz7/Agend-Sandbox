# Benchmarks: Agent-Sandbox

Methodology and results. Every number here is copied from a file in `bench/results/`.

For every experiment record: git commit, model name and version, prompt versions, config file, number of tasks and repetitions, sandbox runtime (runc / gVisor), host type and CPU model, and the SWE-bench harness version.

## E1: Ablation
_(table: config × resolve rate (mean, range, 95% CI), McNemar p-value vs. baseline)_

## E2: Cost and verification quality
_(cost per resolved task per config; reviewer precision/recall vs. official grader; failure taxonomy)_

## E3: Sandbox performance
_(start latency cold runc / cold gVisor / warm pool; exec overhead; density; snapshot latency)_

| Row | Host | Runtime | Load | p50 | p99 | Results file |
|---|---|---|---|---|---|---|
| Cold start (dev baseline) | M5 Mac, Docker Desktop 29.10.1 arm64 | runc (not isolated) | closed loop, c=1, 3 × 200 | 175.9 ms | 210.6 ms | `bench/results/sandbox-start-20261209-4974ec9.json` |

Median of 3 runs shown. The p50 spread across runs was 174.1 to 175.9 ms. Not a bench-host number. An earlier run before the M1 review fixes (`sandbox-start-20261209-9e137b1.json`) is superseded.

## E4: Chaos
_(injections, recovery rate, mean recovery time, wasted steps, leaked sandboxes)_

## E5: Isolation
_(escape suite: N/N contained per runtime)_

## E6: Throughput
_(tasks/hour vs. concurrency, fake model and real model)_
