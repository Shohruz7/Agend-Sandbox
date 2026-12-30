# M10 follow-ups

- **Cold starts are slower on the bench host than on GitHub runners** (225.1 ms against 128.5 and 167.1 ms p50, gVisor). Cause unknown.
- **500 idle sandboxes is the benchmark's maximum,** not the host's. Raise `--max` to find the limit.
- **Unrecorded snapshot files:** 92 in the passing chaos run. Still no sweep for them.
- **The spending limit can return.** AWS Budgets blocks new hosts when forecast spend nears the limit; a denial then names `BudgetsSpendLimitDenyNewWorkloads`.
- **`cloud.py` leaves its temporary AWS config behind** in the system temp folder. It holds the operator role's name and a copy of `~/.aws/config`, no new keys.
- **`make fmt` doesn't format `bench/`,** but `make lint` checks it.
- **The thread reservation is a ceiling** (`128 + 4 × pids` under gVisor). Density on the host shows the real ratio.
- **The disk capacity default ignores the filesystem's size.** An operator with a smaller volume must lower it.
- **Lock waits** are counted in worker processes only, and only from 10 ms.
- **E3 memory overhead** comes from the host's `MemAvailable`, which includes whatever else runs there.
- **Density is idle density:** sandboxes that do nothing, probed one exec at a time. Density under load is not measured.
- **The 12 h shutdown timer doesn't survive a reboot** of the host. Nothing reboots it, but check after a run.
- **SSM keeps only the first 24,000 characters** of a command's output, so the end of a long failure can be lost.
- **The new capacity figures aren't in M9's metrics:** `/health` and `/v1/pool` report disk and threads; `/metrics` doesn't yet.
