# 0001. Sandbox technology and the backend trait

Status: accepted
Date: 2026-12-08

## Context
Agents run model-written code: the repo's tests, shell commands, anything the coder decides to try. That code is untrusted (prompt injection through issue text or repo files is a real threat, SPEC §4.5), so it must not reach the host, the network or another task's sandbox (SPEC §3). At the same time:

- SWE-bench environments ship as **official prebuilt Docker images** (x86_64, large). Whatever we pick must run those images unchanged.
- Start latency matters: a task creates several sandboxes (planner, coder, tester per attempt), and E3 measures cold vs. warm start.
- Development happens on an arm64 Mac (Docker Desktop, no KVM); real evals run on an x86 Linux host (SPEC §8.1).
- One developer: operational effort has to stay low.

## Options
1. **Plain containers (runc)**: namespaces + cgroups + seccomp, sharing the host kernel.
   - Pros: fastest start (~100s of ms), runs everywhere Docker runs (including macOS dev), zero extra setup.
   - Cons: one kernel bug away from host compromise. With the hardening flags (non-root, cap-drop ALL, no-new-privileges, read-only root, no network) it's reasonable defence in depth, but it is **not an isolation boundary** for hostile code.
   - Cost to switch later: low if the runtime is a config value.
2. **gVisor (runsc) as a Docker runtime**: a user-space kernel intercepts syscalls, so a kernel exploit hits gVisor, not the host.
   - Pros: real isolation boundary; drop-in OCI runtime, so the same Docker API, the same images and the same hardening flags; no KVM needed.
   - Cons: Linux only; syscall-heavy workloads are slower (E3 measures it); a few syscalls/filesystems behave differently, so some test suites may break (SPEC §17).
   - Cost to switch later: low (a runtime string).
3. **Firecracker microVMs**: a minimal VMM per sandbox with its own guest kernel.
   - Pros: strongest boundary (hardware virtualization); memory snapshots allow true process-state restore.
   - Cons: needs KVM (a `.metal` instance or a KVM-capable host, not the Mac, not standard CI runners); OCI images have to be converted to root filesystems; networking, volumes and exec all have to be built by us. Weeks of work.
   - Cost to switch later: high unless the daemon hides it behind a trait.

## Decision
**Docker as the container engine, with the OCI runtime as a config value**, behind a `Backend` trait in `sandboxd/src/backend/`:

- **gVisor (`runsc`) is the default on Linux** from M2 onward.
- **runc is allowed only for development** (macOS, CI runners without gVisor). Every runc code path logs a warning that it is not isolated, and results record the runtime (`asbx.runtime` label, `/health`, bench JSON).
- M1 implements runc only. The runtime is still a config value from day one, so M2 just flips it.
- **Firecracker is a stretch goal (M11)**, implemented as a second `Backend` (`backend/firecracker.rs`).

The deciding reasons:
1. gVisor gives a real isolation boundary while keeping the Docker API and the official SWE-bench images unchanged.
2. Keeping runc behind the same flag keeps the Mac dev loop and CI cheap.

**The hardening flags apply to every runtime** (SPEC §6.2): non-root user, `cap-drop=ALL`, `no-new-privileges`, read-only root plus writable workspace and capped `/tmp`, `network=none`, pids/memory (swap = memory)/cpu limits, no Docker socket, no host mounts. gVisor adds to these; it doesn't replace them.

### The `Backend` trait boundary
The trait speaks in sandbox terms, not Docker terms: `create(spec) -> SandboxInfo`, `exec(id, ExecSpec) -> ExecResult`, `read_file` / `write_file`, `destroy(id)` (idempotent) and `ping()`. Later milestones add `snapshot`, `restore`, `pause` / `unpause` (pool) and `list_managed` (reconciliation). HTTP handlers, the pool, leases and limits validation never touch bollard types directly. That is what keeps Firecracker a backend swap instead of a rewrite.

### Amendment 2026-12-09 (M2: gVisor is the default)
Carries out the decision above; nothing reversed.
- **Default runtime is `runsc`.** sandboxd checks at startup that Docker has the configured runtime registered and refuses to start if it doesn't. `create` checks the same thing if Docker was down at startup. There is **no fallback**: runc only with an explicit `--runtime runc` (or `ASBX_RUNTIME=runc`), which keeps its NOT ISOLATED warning.
- **gVisor version:** `release-20261130.0`, pinned with both architectures' SHA-512 values in `dev/gvisor/install-runsc.sh`. That one script installs it everywhere.
- **Where gVisor runs:**
  - on the Mac: a Lima VM (`dev/lima/gvisor.yaml`, `make vm-up`, no host folders mounted). sandboxd and the tests stay on the Mac and talk to the VM's Docker (`RUNTIME=runsc make test`).
  - in CI: the hosted runner (`test-gvisor` job).
  - the bench host from M8/M10 (SPEC §8.1).
- **Limits translate per runtime.** gVisor needs its own process limit; see the ADR 0002 M2 amendment.

## Consequences
- Easier: one code path for dev and prod; the official images run as-is; E3 can compare runc vs. gVisor by changing one flag.
- Harder: everything we rely on inside the sandbox (process-group kill, cgroup OOM counters, tmpfs mount options) must be verified under **both** runtimes. M2 re-runs the M1 integration tests and the escape suite under runsc.
- Harder: no true process-state restore. Snapshots are filesystem-only (SPEC §6.4), so agents must be able to restart a step from files alone.
- Revisit if:
  - gVisor breaks too many SWE-bench test suites (count the runc fallbacks; SPEC §17).
  - We need multi-tenant isolation stronger than gVisor (then Firecracker).
  - Docker itself becomes the bottleneck on start latency (then containerd directly).

## Interview angle
- **Q: Why gVisor over plain containers?**
  A: Containers share the host kernel, so a single kernel exploit from agent code escapes to the host. gVisor puts a user-space kernel between the sandbox and the host kernel, shrinking the attack surface to gVisor's own small syscall footprint. It keeps the Docker API and images, so the cost is performance (measured in E3), not engineering effort.
- **Q: When would you pick Firecracker?**
  A: When I need hardware-level isolation or true memory snapshots (resume a process mid-run), and I control KVM-capable hosts. It's what you'd pick for a multi-tenant public service. For a single-tenant eval pipeline on one host, gVisor gives most of the safety for a fraction of the work, and the backend trait keeps the door open.
- **Q: If runc isn't isolation, why support it at all?**
  A: Developer speed and CI: gVisor doesn't run on macOS, and hosted CI runners don't always have it. runc paths are loudly marked as not isolated in logs, the `/health` response and results files, and the hardening flags still apply. It's a dev convenience, never a silent fallback.
