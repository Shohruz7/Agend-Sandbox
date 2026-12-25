# 0015. Issue to pull request

Status: accepted
Date: 2026-12-24

## Context
M12 points the pipeline at real repos (SPEC §6.11). Three things are new:
- **Strangers' code runs with a network.** Installing dependencies executes the repo's build scripts. Until now everything untrusted ran offline (ADR 0010).
- **There is a credential that can change something outside this machine:** a GitHub token.
- **A run has an effect that can't be rolled back:** a pull request. A crash and resume must not open two.

The issue's author, the repo and the agents' output are all untrusted. One developer runs this on a laptop, so services to operate are a cost.

Tried on 2026-12-24 in the Lima VM (gVisor `20261130.0`, Docker 29.10.1):
- **`docker commit` after an install under gVisor loses the packages.** gVisor keeps root filesystem changes to itself, so the image comes out without them.
- **Installing into a volume works** (`numpy`), as uid 1000 with no capabilities and a read-only root filesystem.
- **On Docker's default network the build container could reach port 22 on the VM.** On an internal network with an isolated gateway it reached neither the VM, the metadata address, the internet nor DNS. `pip` still worked through a proxy that allows two hosts.

## Options

### A. How the dependency build is isolated
1. **`docker build` with the repo's install command.** Pros: simplest, and it caches. Cons: runs the repo's code as root under runc, which is not isolation. Switching later: cheap.
2. **Install in a gVisor container, then `docker commit`.** Cons: doesn't work, see above.
3. **Install in a gVisor container into a volume, then copy the volume into an image.** Pros: the repo's code only ever runs under gVisor; the image step only copies files. Cons: more steps to clean up after a crash; no layer cache. Switching later: cheap, the result is an image either way.
4. **A throwaway VM or GitHub runner per build.** Pros: the strongest boundary. Cons: slow, and the image has to be moved here. Switching later: moderate.

### B. What the build can reach
1. **The open internet.** Cons: also the host and the local network.
2. **Firewall rules on the host.** Cons: needs root, differs per machine, and a missing rule fails silently.
3. **An internal network whose only way out is a proxy that allows PyPI.** Pros: closed by default, needs no root, can be tested. Cons: a small proxy of our own; repos that download from elsewhere can't be built.

### C. How the branch gets to GitHub
1. **`git push` from a clone on the host.** Cons: runs git on an untrusted tree next to the token.
2. **GitHub's API: create blobs, a tree, a commit and a new branch.** Pros: the token stays in one HTTP client; no host git; creating a branch fails if it exists, so nothing can be overwritten. Cons: more calls. Switching later: cheap.

### D. How a label starts a run
1. **A webhook.** Cons: a public endpoint on a laptop.
2. **A workflow in the target repo.** Cons: the model key would have to live in GitHub.
3. **Polling.** Pros: only outgoing calls. Cons: a delay of one interval. Switching later: cheap.

## Decision
**A3, B3, C2, D3.** The deciding reason for each: untrusted code never runs under runc, nothing is reachable unless it is listed, the token has one user, and nothing listens on a public address.

### Issue sources
- One interface: `fetch(ref) -> Issue(key, title, body, url)`. GitHub is the default. Jira is refused unless it is switched on in the configuration, and needs the repo as an argument.
- Title and body only, no comments. The text is recorded when the run starts, so a later edit changes nothing.

### Repo and build
- **Clone:** public GitHub repos only, over HTTPS without a token, at a recorded commit. No submodules and no LFS. The agents get the files, not the history.
- **Config:** `.agentsandbox.toml` in the repo at that commit: `python` (from a fixed list of pinned base images), `install` and `test`. Unknown keys are an error. The commands run only inside a sandbox, never on the host.
- **Install:** in a gVisor container as uid 1000, no capabilities, `no-new-privileges`, read-only root filesystem, with limits on memory, processes and time. It writes to a virtual environment on a size-limited volume, and to a copy of the repo at `/workspace`. **Without gVisor the command refuses to run.** There is no fallback to runc.
- **Network:** an internal Docker network with an isolated gateway. A proxy container is the only way out, and allows `pypi.org:443` and `files.pythonhosted.org:443`. It runs under runc, because Docker's DNS didn't work for it under gVisor. It runs only our code and never the repo's. It checks the `CONNECT` host, not the TLS server name inside, so it limits where an install connects and is no defence against domain fronting; the build holds no secret.
- **No secrets:** the environment is a fixed list. No key, token or host variable, no Docker socket, no host mount.
- **Image:** the virtual environment is copied out by a container without a network, and added to the pinned base by a `docker build` with no `RUN` step. The image is named by a hash of the base, the config and the commit.
- **Lifetime:** build containers, volumes and networks carry the run's label, and are removed at the end and again on a resume. The orchestrator drives Docker for this, as it already does for SWE-bench images. `sandboxd` still accepts no network other than `none`, and ADR 0010 is unchanged.
- **Check before any model call:** the tests must run on the base commit in a normal offline sandbox. If they can't, the run ends with a report. Both the config's `test` command and the pipeline's own `python -m pytest` must work, because the pipeline's checks use the latter.

### GitHub token
- A fine-grained personal access token for the allowlisted repos only: Issues read, Contents write, Pull requests write. **Not Workflows,** which GitHub asks for when workflow files change.
- Read from the environment by the orchestrator process that talks to GitHub, and kept out of the run's config and the worker processes. Everything sent to GitHub, and the report, is scanned for it and for key-shaped text first. A hit stops the run.

### When a pull request is opened
All of these, else only the report:
- `policy_case` is `approved`, and at least one new test fails on the base and passes with the patch;
- the patch changes nothing under `.github/`, and holds only regular files;
- the scan is clean.

It is always a **draft**, on a new branch `agentsandbox/issue-<number>-<run id>`, with two commits: the patch, then the tester's discriminating tests. The tests stay out of the submitted patch, as ADR 0006 says. The text gives the evidence, the cost, the run id and a note that there were no hidden tests.

### Keeping pushed code away from CI secrets
A branch in the same repo runs that repo's workflows, with its secrets, before anyone has read the code.
- The last commit's message holds `[skip ci]`, which GitHub honours for `push` and `pull_request` workflows. The reviewer starts CI by pushing a commit, after reading the diff.
- It does **not** stop `pull_request_target`. If a workflow in the repo uses a trigger the marker doesn't stop (`pull_request_target`, `create`, `pull_request_review`, `pull_request_review_comment`), or one that can't be read with certainty, no pull request is opened and the report says why. Workflows are read at the base commit and on the default branch. `issue_comment` and the like run only the default branch's own files, and are allowed.
- The pull request says that a squash merge must drop `[skip ci]` from its message, or CI on the main branch is skipped too.

### One pull request per run
The `fix` command publishes after the workers have finished, because engine steps run in worker processes, which never see the token. It records its progress in the run folder, and `--resume` continues from there. The commits have a fixed author and date, so a repeat builds the same ones. Each call looks before it creates: an existing branch must point at our commit, and an existing pull request for the branch is the result. An answer that was lost is found on the next try.

### Label start
- `agentsandbox poll` makes one pass over the allowlisted repos and exits. Any scheduler can repeat it.
- A run starts only if the person who added the label has write access, and the issue's text wasn't edited after the label was added. Otherwise anyone who can edit the issue could change what was approved.
- The run id comes from the label event, so the same event can't start two runs.
- Every run needs a spending cap, and so does each pass.

## Consequences
- Easier: one rule for untrusted code, offline or not: gVisor, and only listed hosts; the token can be reasoned about in one file; a resume can't publish twice.
- Harder: a proxy and a multi-step build to maintain and clean up; first runs on a repo are slow, with no layer cache; required checks on the pull request stay pending until someone pushes a commit.
- **Not supported at first:** repos that need system packages, a private index, git dependencies, or files built inside the source tree (compiled extensions), because only the virtual environment is kept.
- **Left over:** a malicious package can put anything into the virtual environment, and can then fake test results. It can't reach a key or the network. The evidence is a help to the reviewer, not proof.
- **Checked while building (2026-12-24):** `pip install -e` imports the sandbox's workspace copy. The volume limit holds under gVisor, but Docker keys quotas by path: a volume recreated under a removed volume's name silently gets **no limit**, so every build attempt uses new names.
- **Unverified, to check in M12c:** which permission reading an issue's label events needs.
- Revisit if: many repos fail for one of the unsupported reasons; the proxy needs more than a few hosts; or several people use this, in which case a GitHub App should replace the personal token.

## Interview angle
- **Q: How do you install a stranger's dependencies safely?** A: The install runs in gVisor with no secrets, on a network that has no route anywhere. The only way out is a proxy that allows PyPI. I tested it: the host, the metadata address and DNS were unreachable, while `pip` still worked. The image is then made by copying files, without running any of their code.
- **Q: How do you make "open a pull request" exactly once when the process can crash?** A: I can't make the call itself exactly-once, so I make repeating it harmless. The branch name comes from the run and the commits are deterministic, so a retry finds what the first try made instead of making another.
- **Q: What's the risk of pushing agent-written code to a branch?** A: The repo's CI may run it with secrets before anyone reads it. I mark the commit to skip CI, refuse patches that touch workflows, and don't publish to repos whose triggers ignore the marker. A person starts CI after reading the diff.
