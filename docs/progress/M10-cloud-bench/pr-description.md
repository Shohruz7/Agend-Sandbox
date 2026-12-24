M10: cloud bench automation (nothing deployed, no numbers measured)

## What
- **sandboxd:** capacity counts workspace disk and host threads (`--capacity-disk-mb`, `--capacity-threads`); ADR 0002 amended.
- **Benchmarks:** waits for the store's write lock are recorded; new `bench/sandbox_perf.py` (exec overhead, idle density, snapshot latency) and `bench/throughput.py` (E6, fake model); `--think-ms` for warm-pool runs.
- **AWS (ADR 0014):** `infra/` CDK stacks and `bench/cloud.py`, which creates one x86 host, runs the matrix over SSM, fetches the results and destroys it.

## Review closely
- `bench/cloud.py` teardown: its failures would cost money or lose results, and it has only met a fake AWS.
- `bench/host_setup.sh` has never run on a real host.
- `sandboxd/src/lease.rs`: the thread reservation is a ceiling, so under gVisor the default admits at most 56 default-size sandboxes.

## Not done
The paid EC2 run: E3, E4 (500 injections) and E6 result files and the docs built from them. See [acceptance](docs/progress/M10-cloud-bench/acceptance.md) and the [runbook](docs/runbooks/bench-host.md).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
