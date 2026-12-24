# M10 follow-ups

- **The paid run.** Needs the human: `aws sso login`, then the [runbook](../../runbooks/bench-host.md). After it: fill `docs/benchmarks.md` E3, E4, E6 and the resume rows from the result files, and check nothing is left.
- **`host_setup.sh` has never run on a real host.** Run `--only throughput` first: it is the cheapest end-to-end check.
- **The thread reservation is a ceiling** (`128 + 4 × pids` under gVisor). Density on the host shows the real ratio.
- **The disk capacity default ignores the filesystem's size.** An operator with a smaller volume must lower it.
- **Lock waits** are counted in worker processes only, and only from 10 ms.
- **E3 memory overhead** comes from the host's `MemAvailable`, which includes whatever else runs there.
- **Density is idle density:** sandboxes that do nothing, probed one exec at a time. Density under load is not measured.
- **The 12 h shutdown timer doesn't survive a reboot** of the host. Nothing reboots it, but check after a run.
- **SSM keeps only the first 24,000 characters** of a command's output, so the end of a long failure can be lost.
- **The new capacity figures aren't in M9's metrics:** `/health` and `/v1/pool` report disk and threads; `/metrics` doesn't yet.
