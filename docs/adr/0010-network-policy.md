# 0010. Network policy: no network during agent runs

Status: accepted
Date: 2026-12-09

## Context
Agent sandboxes run model-written code that may have been steered by prompt injection (issue text, repo files, tool output; SPEC §4.5). With a network, that code could:
- send data out: repo contents, or anything a mistake let into the sandbox (keys never should, SPEC §10)
- download and run tools
- attack other hosts, including the cloud metadata endpoint on the bench host

Constraints:
- **SWE-bench instance images ship with their dependencies installed.** Agent runs don't need to install packages.
- **Images are pulled by the host's Docker, outside any sandbox,** so pulls don't need sandbox networking.
- **Different sandboxes must not be able to talk to each other** (SPEC §6.2).
- **One developer,** so nothing that needs running and maintaining is free.

## Options
1. **No network at all.** Docker `network_mode=none`: the sandbox has only a loopback interface, with no routes and no DNS.
   - Pros: nothing to configure or run; the strongest default; easy to test; the same under runc and gVisor.
   - Cons: a task that really needs a download can't do it.
   - Cost to switch later: low. The API already has a `network` field, today limited to `"none"`.
2. **An egress allowlist proxy.** A network with no route out except through an HTTP(S) proxy that only lets a few hosts through (a PyPI mirror, for example).
   - Pros: allows package installs.
   - Cons:
     - A proxy to run, monitor and secure.
     - The allowlist is itself a way out: a package index can carry data.
     - DNS needs handling too.
     - Sandboxes on a shared network need extra isolation from each other.
3. **Network during setup, none during agent runs.** Connect the sandbox to a network for environment setup, then disconnect it before the agent starts.
   - Pros: flexible setup.
   - Cons: a disconnected container can keep whatever it set up while it had network (a background process, cached credentials). It's also more API surface, and the SWE-bench images don't need it.

## Decision
**Option 1: agent sandboxes have no network, ever.**
- **No route out:** `network_mode=none` on every sandbox, whatever the runtime.
- **Nothing else is accepted:** the create API rejects any `network` value other than `"none"` with `invalid_request`. This is already implemented and unit-tested (`api/types.rs`).
- **No per-task exceptions:** there are no opt-out flags. If a task ever needs network, it gets a new ADR (most likely Option 2 with a pinned mirror), not a special case.

Deciding reasons: the workload doesn't need network, and "no network" is the only policy that is trivially correct and testable under both runtimes.

## Consequences
- **Easier:**
  - The isolation story and its tests. The escape suite's outbound TCP and DNS attacks are this ADR's checks.
  - No proxy to run.
  - Sandboxes can't reach each other or the host.
- **Harder:**
  - Anything that needs a download must already be in the image.
  - The toy task suite (M4) must ship its dependencies in its images.
  - Agents can't look anything up online. That's intended.
- **Revisit if:** a large share of tasks fail only because something needs installing at run time, or a future workload needs a pinned package mirror. Count those failures in the taxonomy before changing anything.

## Interview angle
- Q: Why not just block outbound traffic with iptables? A: `network_mode=none` gives the sandbox no interface except loopback, so there is nothing to misconfigure. A firewall rule is one more thing that can be wrong.
- Q: What if an agent needs `pip install`? A: The SWE-bench images come with dependencies installed. If that changes, the next step is a pinned mirror behind an allowlist proxy, with its own ADR and tests. Never "turn the network on for this task".
- Q: How do you know it works? A: The escape suite runs real attempts (a TCP connect, a DNS lookup, a route and interface check) under every runtime and expects them to fail.
