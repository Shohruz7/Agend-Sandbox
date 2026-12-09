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
