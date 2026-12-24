# 0005. Workspace storage, disk limits and snapshots

Status: accepted
Date: 2026-12-09

## Context
The SPEC asks for two things here:
- **Disk (§6.2):** the workspace lives on a size-capped volume ("a loop-mounted file or an XFS project quota; ADR 0005 decides"). Writes past the cap fail inside the sandbox, never on the host.
- **Snapshots (§6.4):** capture the workspace's changes relative to the image ("the overlay upper dir, or a git-aware diff plus untracked files") as a content-addressed `tar.zst`, and restore one into a new sandbox. §15 adds `docker commit` and CRIU as candidates.

Today (ADR 0002, interim) `/workspace` is a tmpfs inside the container, capped at `disk_mb`. That has two problems:
- **Memory.** tmpfs pages are charged to the container's memory limit, so a workspace can never be bigger than `mem_mb` minus what the code uses. SWE-bench repos plus build outputs can be hundreds of MB.
- **`noexec`.** Docker's tmpfs default is `noexec`, so nothing built in the workspace can run. SWE-bench repos build C extensions in place (`build_ext --inplace`) and run scripts like `./runtests.py`.

Constraints:
- **gVisor is the default runtime (ADR 0001).** Anything the host must see has to be outside gVisor's own kernel.
- **Root filesystem is read-only, and sandboxd isn't root.** It talks to Docker and nothing else.
- **One developer.** It must run in three places: the Mac (Docker Desktop for runc; the Lima VM for gVisor), GitHub's hosted runners, and the EC2 bench host (M10).
- **Snapshot content is untrusted.** It was written by agent code.

## What the spike found (2026-12-09, Lima VM, Docker 29.1, gVisor 20261130.0)
Every check ran under both runc and runsc.

| Question | runc | runsc |
|---|---|---|
| Docker's archive API (`docker cp`) reads the in-container tmpfs workspace | no | no |
| It writes into it (read-only root) | no | no |
| Writes to a writable root filesystem visible on the host (overlay upper dir) | yes, under containerd's snapshot dir, root-only | **no**: gVisor keeps them in its own memory |
| Docker's `local` driver mounts a loop file (`o=loop`) | no: `loop: invalid argument` | no |
| `local` driver `size=` quota on ext4 | no: "no quota support" | no |
| `local` driver `size=` quota on XFS mounted with `prjquota` | yes, `ENOSPC` at exactly 64 MiB | yes, 3 of 3 runs |
| Recreating a volume **under a name used before** keeps its quota | **no** (project 0, unlimited) | **no** |
| Archive API reads a volume | yes, 0.87 s for 6,000 files | yes, 0.83 s |
| `tar -c` inside the sandbox over exec, same files | 0.11 s | 0.22 s |
| Small-file workload (3,000 files written, then all read) on tmpfs / XFS volume | 0.11 s / 0.16 s | 0.47 s / 0.66 s |
| Executing a file from the volume | works | works |
| `docker pause` + `unpause` + exec | 0.13 s | 0.11 s |
| Volume file pages released under memory pressure (192 MiB limit, 120 MiB file, then 120 MiB allocation) | **not shown**: the container was killed during the write | same |

The last row is the open question. The XFS filesystem in the spike sat on a loop file on the VM's ext4 disk, and loop-device writeback is charged to the writer's memory cgroup. A real disk (EBS on the bench host, an extra Lima disk) may behave differently. That is checked before relying on it (see Consequences).

Volumes are owned by root when Docker creates them, and `docker cp` won't re-own an existing directory. What works: put a `w/` directory owned by uid 1000 into the volume through a never-started helper container, then mount only that subdirectory as `/workspace` (`volume-subpath=w`, Docker 26+). It took 0.16–0.18 s.

## Options

### Disk
1. **tmpfs inside the container (today).**
   - Pros: works everywhere with no host setup; fastest; nothing to clean up outside the container.
   - Cons: charged to memory; `noexec` by default; invisible to the host.
   - Switch cost: none, it's what we have.
2. **A loop-mounted file per sandbox.**
   - Pros: a real filesystem with a hard size, not in memory.
   - Cons: Docker can't do it (spike), so sandboxd would need root for `losetup` and `mkfs`, or a privileged helper container. That breaks "sandboxd talks only to Docker" and adds a root-owned leak surface (loop devices).
   - Switch cost: high.
3. **A Docker volume per sandbox on XFS with project quotas** (`local` driver, `size=disk_mb`).
   - Pros: the SPEC's design; enforced at write time under both runtimes; Docker does the quota, so no root in sandboxd; executable; visible to Docker's archive API.
   - Cons: Docker's volume directory must be on XFS mounted with `prjquota`, which needs setup on each Docker host; a volume to create, label and reap per sandbox; about 1.4× slower small-file I/O under gVisor than its in-memory tmpfs; the name-reuse quota bug.
   - Switch cost: medium (create path, cleanup, host setup).
4. **A host tmpfs Docker volume.**
   - Pros: no XFS needed; host-visible.
   - Cons: still charged to the container's memory (spike: killed under both runtimes). It only fixes visibility, which snapshots don't need (below).

### Snapshots
1. **Overlay upper dir.** Ruled out: under gVisor the host never sees the writes, and the root filesystem is read-only anyway.
2. **`docker commit`.** Ruled out for the same reason, plus an image per snapshot.
3. **CRIU / process checkpoint.** Out of scope: §6.4 says process state isn't restored. gVisor's own checkpoint is a stretch-goal topic (§16).
4. **Git-aware diff plus untracked files.**
   - Pros: tiny step snapshots on SWE-bench repos.
   - Cons: needs `git` in the image (`python:3.12-slim` has none); misses ignored build outputs, which the next step needs; specific to repositories.
5. **`tar` of the workspace over the archive API.**
   - Pros: no process inside the sandbox.
   - Cons: only works with option 3 storage; 4–8× slower than tar over exec; restore would make the host's Docker daemon unpack an untrusted archive (`docker cp` has had symlink-escape CVEs).
6. **`tar` of the workspace inside the sandbox, over exec, in both directions.**
   - Pros: works with any storage and either runtime; fastest in the spike; an untrusted archive is only ever unpacked inside a sandbox, as uid 1000.
   - Cons: needs GNU `tar` in the image; needs a free process slot and some memory inside the sandbox.

## Decision
1. **Disk: option 3, an XFS-quota volume per sandbox, as the default. Option 1 (tmpfs) stays as an explicit opt-in for hosts without XFS quotas.**
   - Config `--workspace volume|tmpfs`, default `volume`.
   - At startup sandboxd makes a 1 MiB test volume and checks that Docker accepts the quota. If it doesn't, sandboxd refuses to start with a clear error. It never falls back silently, the same as the runtime check (ADR 0001).
   - `--workspace tmpfs` logs "workspace is memory-backed", and results record it.
   - Volume names come from the sandbox id (random), so they are never reused. A test checks the cap on every create path: cold, pool and restore.
   - The volume carries the sandbox's labels (`asbx.managed`, `asbx.instance`), is removed with its sandbox, and is included in reconciliation and leak checks (ADR 0011 amendment).
   - **Where XFS comes from:**
     - The Lima VM gets a second virtual disk, formatted XFS with `prjquota`, for Docker's volumes.
     - Both CI jobs mount an XFS file the same way before starting tests.
     - The bench host (M10) puts it on an EBS volume.
     - Docker Desktop (runc, dev only) uses `--workspace tmpfs`.
2. **Snapshots: option 6, tar inside the sandbox over exec.**
   - **Capture:** `tar -c` of `/workspace` with `--sort=name --numeric-owner`, read from exec stdout as a stream. sandboxd compresses it with zstd and stores `<sha256 of the tar>.tar.zst`. The id is the hash of the uncompressed tar, so the same files give the same id.
   - **Restore:** after the new sandbox is created, `tar -x --no-same-owner` into `/workspace`, with the archive on exec stdin, as uid 1000. The archive is never parsed by the host or by Docker.
   - "Changes relative to the image" is the whole workspace, because the workspace starts empty. A SWE-bench repo copied in at task setup (M7) is captured by the base snapshot.
3. **The workspace allows exec.** It keeps `nosuid` (and was to keep `nodev`; see the M3c amendment: Docker's quota control rules `nodev` out). Code there already runs as uid 1000 with no capabilities and `no-new-privileges`, so exec adds no privilege (escape attack 9 checks this). `/tmp` stays `noexec`.

## Consequences
- Easier:
  - Workspace size no longer depends on `mem_mb` (once the check below passes).
  - Compiled extensions and scripts in the repo run.
  - Snapshot and restore are the same code under every runtime and storage mode.
- Harder:
  - Every Docker host needs an XFS `prjquota` volume directory. That's three setups: Lima, CI and CDK.
  - Create gets slower: the volume and the ownership step took about 0.17 s in the spike. The warm pool hides this; cold-start numbers after M3 include it.
  - Every sandbox now has a second object, a volume, that can leak. It's covered by reconciliation and leak checks.
  - Under gVisor, small-file I/O on the volume is about 1.4× slower than tmpfs. Measured properly in E3 (M10).
  - Snapshots need a process slot and memory inside the sandbox. A sandbox at its process limit or out of memory can't be snapshotted: `backend_error`, and the step restarts from the previous snapshot (§11).
  - Each snapshot stores the whole workspace. Identical states share an id, but nothing is shared between different states.
- **Checked in M3c (passed; see the amendment below):** on the Lima VM's real XFS disk, a workspace file as large as `mem_mb` doesn't get the sandbox OOM-killed. If it does, the volume still gives exec and a bigger cap, but the memory benefit doesn't hold; this ADR gets amended with the measured behaviour.
- **New image requirement:** GNU `tar`. Debian/Ubuntu and the SWE-bench images have it.
- Revisit if:
  - the snapshot store grows too fast on SWE-bench runs (measure in M8); then a per-file content-addressed store;
  - gVisor volume I/O makes test suites noticeably slower (E3); then tmpfs with a larger memory limit for those tasks, recorded per task;
  - Docker fixes or changes quota handling.

### Amendment 2026-12-09 (M3c: as built)
No decision reversed; these are the details the build settled.
- **The memory check passed.** On the Lima VM's XFS disk, a 128 MiB sandbox wrote a 256 MiB workspace file and read it back twice without being OOM-killed, under runc and gVisor (`sandboxd/tests/workspace.rs`, `workspace_data_is_not_charged_as_sandbox_memory`). Workspace data is on disk, not charged as sandbox memory.
- **No `nodev` on the volumes filesystem.** Docker's quota control uses a device node (`backingFsBlockDev`) inside `/var/lib/docker/volumes`; on a `nodev` mount every quota volume fails with "quota size requested but no quota support". The XFS mount is `prjquota,nosuid` (`dev/xfs/setup-docker-volumes-xfs.sh`). Device nodes can't be made in a sandbox anyway: no `CAP_MKNOD`, and Docker's device rules.
- **Measured mount flags of `/workspace`:** under runc `xfs rw,nosuid`; under gVisor the gofer's `9p` mount. Setuid in the workspace can't give root on either: every file there belongs to uid 1000 (restore uses `--no-same-owner`), and `no-new-privileges` is set.
- **How the volume is made:** a Docker `local` volume named after the sandbox id with `size=<disk_mb>m` and the sandbox's labels. A never-started helper container (`<id>-init`) receives a one-entry tar that makes the uid-1000 subdirectory `w/`; the sandbox mounts only `w/` (volume subpath) at `/workspace`, so the volume root stays root's. Nothing runs in the helper; it's removed at once, and reconciliation removes one left by a crash.
- **The startup check** creates and removes a 1 MiB volume (`asbx-quota-check-<uuid>`) together with the runtime check: on a Docker without quotas sandboxd exits before listening, with the fix in the message. If Docker was unreachable at startup, the same check runs on the first create and refuses it.
- **Snapshot format:** `tar -c --format=posix --pax-option=exthdr.name=%d/PaxHeaders/%f,delete=atime,delete=ctime --sort=name --numeric-owner`. The default GNU format rounds mtimes to whole seconds; pax keeps nanoseconds, and these options keep its headers deterministic. A restored workspace snapshots to the same id (tested).
- **Restore:** `tar -x -p --no-same-owner` (`-p` keeps modes; a non-root tar would apply the umask). The host checks the decompressed stream's sha256 against the id; a corrupt or swapped file fails the create. A restore that runs out of disk gives `limit_exceeded` (ENOSPC under runc; tar's "Wrote only N of M bytes" under gVisor). Any failed restore destroys the new sandbox.
- **Disk overcommit:** quotas cap each sandbox, but nothing yet bounds their sum against the volumes filesystem (which also holds Docker's volume metadata). Sized so that `capacity_sandboxes × typical disk_mb` fits, for now; a `capacity_disk_mb` in the reservation is a follow-up (M10, on the bench host's EBS volume). Added in M10a (ADR 0002, amendment of 2026-12-23).
- **Failed-create cleanup:** if removing a failed create's container, helper or volume fails too, the reaper retries it every tick rather than leaving it until the next startup.
- **Lease during restore:** a restoring sandbox's lease is held for the restore timeout (600 s) plus its TTL, and set to the TTL once the restore succeeds, so a long restore is never reaped and the caller gets a full TTL.
- **Store:** `--snapshot-dir` (default `/tmp/asbx/snapshots/<instance>`: one store per daemon), `--max-snapshot-store-mb` (default 10240) on the compressed size. A snapshot is kept only when both the sandbox's `tar` and the store succeed, so a failed capture never replaces or removes a stored one.

## Interview angle
- **Q: Why not snapshot the container's overlay upper directory, like the original design said?**
  A: Under gVisor the container's writes never reach the host's overlay. gVisor keeps them inside its own user-space kernel, and our root filesystem is read-only anyway. I found that in a spike before writing code. Running `tar` inside the sandbox works the same under every runtime, and it was also the fastest option.
- **Q: How do you stop a malicious snapshot from escaping on restore?**
  A: It's only ever unpacked inside the new sandbox, by an unprivileged user, with the same isolation as agent code. The host and Docker never parse it. The worst it can do is write where that sandbox could already write.
- **Q: How is the disk cap enforced, and what went wrong on the way?**
  A: Each sandbox gets its own Docker volume on XFS with a project quota, so writes past the cap fail with "no space left" inside the sandbox, even under gVisor. The spike found that Docker drops the quota when a volume is recreated under a name it has used before. So names are always derived from fresh sandbox ids, and a test checks the cap on every create path.
