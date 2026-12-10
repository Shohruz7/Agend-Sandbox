//! Docker backend via bollard (ADR 0001, 0002). Runtime is `runc` or `runsc` from config.
//!
//! Docker is the source of truth for which sandboxes exist: this backend keeps no state.

use std::collections::{BTreeMap, HashMap};
use std::pin::Pin;
use std::sync::Arc;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use bollard::container::LogOutput;
use bollard::errors::Error as DockerError;
use bollard::exec::{CreateExecOptions, StartExecOptions, StartExecResults};
use bollard::models::{ContainerCreateBody, HostConfig, Mount, MountType, VolumeCreateRequest};
use bollard::query_parameters::{
    CreateContainerOptionsBuilder, EventsOptionsBuilder, KillContainerOptionsBuilder,
    ListContainersOptionsBuilder, ListVolumesOptionsBuilder, RemoveContainerOptionsBuilder,
    RemoveVolumeOptionsBuilder, UploadToContainerOptionsBuilder,
};
use bollard::Docker;
use bytes::Bytes;
use futures_util::{Stream, StreamExt};
use tokio::io::AsyncWriteExt;
use tokio::sync::{mpsc, OnceCell};
use tokio::time::Instant;

use super::{
    is_sandbox_id, new_sandbox_id, Backend, BoxFut, ExecResult, ExecSpec, Killed, Reconciled,
    SandboxInfo, SandboxSpec,
};
use crate::config::{Config, Runtime, Workspace};
use crate::error::{Error, Result};
use crate::limits::{host_config, CONTROL_DIR, WORKSPACE, WORKSPACE_SUBDIR};
use crate::output::HeadTailBuffer;
use crate::paths::{self, exit};
use crate::{INSTANCE_LABEL, MANAGED_LABEL};

/// Runs every exec command as the leader of its own process group, so a timeout can kill
/// the whole tree (`kill -9 -PGID`), not just the top process.
///
/// Args: `$1` pidfile, `$2` working directory, then the command. The command is never
/// interpolated into the script. `setsid` is started in the background because when its
/// caller is already a group leader it forks, and `setsid -w` then misreports signal deaths
/// (an OOM kill would not show up as 137). `wait` reports `128+signal` correctly. Background
/// jobs get /dev/null as stdin, so stdin is passed through fd 3.
///
/// OOM attribution is per exec: the wrapper reads the cgroup's `oom_kill` counter (shell
/// builtins only) before starting the command and again if it died with 137, and leaves a
/// `<pidfile>.oom` marker when the counter went up in between.
///
/// The pidfile lives on its own small tmpfs (`CONTROL_DIR`), so a full `/tmp` can't break
/// the timeout kill.
const EXEC_WRAPPER: &str = r#"p=$1; c=$2; shift 2
cd -- "$c" || exit 126
f=/sys/fs/cgroup/memory.events
[ -r "$f" ] || f=/sys/fs/cgroup/memory/memory.oom_control
b=
if [ -r "$f" ]; then while read -r k v; do [ "$k" = oom_kill ] && b=$v; done < "$f"; fi
exec 3<&0
setsid sh -c 'echo $$ > "$0"; exec "$@"' "$p" "$@" 0<&3 3<&- &
exec 3<&-
wait $!
rc=$?
rm -f -- "$p"
if [ "$rc" = 137 ] && [ -n "$b" ]; then
  a=
  while read -r k v; do [ "$k" = oom_kill ] && a=$v; done < "$f"
  if [ -n "$a" ] && [ "$a" -gt "$b" ]; then echo oom > "$p.oom"; fi
fi
exit $rc"#;

/// Kills the process group recorded in the pidfile (`$0`) and keeps killing until the
/// group is empty (a fork bomb can fork while the first kill is delivered). Builtins only,
/// apart from the exec itself, so it works with almost no free pids.
/// Exit 0: group dead or already gone. 3: no pidfile (not started yet or already done).
/// 4: group still alive after 100 rounds.
const KILL_GROUP: &str = r#"[ -f "$0" ] || exit 3
read -r pg < "$0" || exit 3
[ -n "$pg" ] || exit 3
kill -9 -"$pg" 2>/dev/null || exit 0
i=0
while kill -9 -"$pg" 2>/dev/null; do i=$((i+1)); [ "$i" -lt 100 ] || exit 4; done
exit 0"#;

/// Prints `oom` and removes the marker if the wrapper recorded an OOM kill for this exec.
const TAKE_OOM_MARKER: &str = r#"[ -f "$0.oom" ] || exit 1
rm -f -- "$0.oom"
echo oom"#;

/// Entrypoint of every sandbox (PID 1 is docker-init, which forwards signals to it).
///
/// - Ignores the signals sandbox code is most likely to send by accident (`kill 1`,
///   `kill -TERM -1`), so the sandbox doesn't stop under the agent.
/// - **USR1 = emergency kill:** kills every exec's process group listed in `CONTROL_DIR`,
///   with shell builtins only (glob, `read`, `kill`), so it works when nothing new can fork
///   (fork bomb at the process limit, where even a new `docker exec` fails). sandboxd sends
///   it with `docker kill -s USR1` when the normal kill exec can't start.
/// - `sleep` runs in the background and the keeper `wait`s, so a trapped signal runs at once
///   (a foreground `sleep` would delay it); a killed `sleep` is restarted. `sleep` ignores USR1
///   too, so `kill -USR1 -1` from inside doesn't kill it.
/// - Known limit: restarting `sleep` needs a fork. If code inside kills it while the sandbox
///   is at its process limit, dash's fatal "Cannot fork" ends the keeper and the sandbox
///   (reported as `backend_error`). Only sandbox code can cause this.
const KEEPER: &str = r#"trap '' HUP INT TERM QUIT USR2
trap 'for f in /run/asbx/*.pid; do [ -f "$f" ] && read -r g < "$f" || continue; i=0; while kill -9 -"$g" 2>/dev/null && [ "$i" -lt 1000 ]; do i=$((i+1)); done; done' USR1
(trap '' USR1; exec sleep 2147483647) & s=$!
while :; do wait "$s"; kill -0 "$s" 2>/dev/null || { (trap '' USR1; exec sleep 2147483647) & s=$!; }; done"#;

/// How long to wait for Docker to mark a sandbox stopped when an exec's exit status says it
/// may have gone down with the command.
const DEATH_SETTLE: Duration = Duration::from_secs(2);
/// Bound on one kill exec attempt (a thrashing sandbox can make execs slow).
const KILL_ATTEMPT_TIMEOUT: Duration = Duration::from_secs(5);
/// Bound on the USR1 emergency kill plus its confirmation.
const EMERGENCY_KILL_DEADLINE: Duration = Duration::from_secs(5);
/// How long `destroy` remembers an id, so an exec it interrupts isn't reported as OOM.
const DESTROY_MEMORY: Duration = Duration::from_secs(30);

/// How long to wait for Docker's OOM flag on a sandbox that died with exit 137.
const OOM_FLAG_SETTLE: Duration = Duration::from_secs(1);
/// After a timeout kill, how long to keep collecting trailing output.
const DRAIN_AFTER_KILL: Duration = Duration::from_millis(500);
/// Deadline for sandboxd's own helper execs (kill, OOM check, file I/O).
const HELPER_TIMEOUT: Duration = Duration::from_secs(30);
/// Name suffix of the never-started container that prepares a workspace volume (ADR 0005).
const INIT_SUFFIX: &str = "-init";
const SNAPSHOT_TIMEOUT: Duration = crate::snapshot::TIMEOUT;
/// Name prefix of the 1 MiB volume the startup quota check creates and removes.
const QUOTA_CHECK_PREFIX: &str = "asbx-quota-check-";

type OutputStream = Pin<Box<dyn Stream<Item = std::result::Result<LogOutput, DockerError>> + Send>>;

/// What an exec reads on stdin.
enum Stdin {
    Bytes(Bytes),
    Stream(mpsc::Receiver<Bytes>),
}

/// A started exec: its id, output stream, and the task feeding stdin (if any).
struct RunningExec {
    exec_id: String,
    output: OutputStream,
    stdin_task: Option<tokio::task::JoinHandle<std::io::Result<()>>>,
    // Held so the hijacked connection's write half stays open when there is no stdin.
    _input: Option<Pin<Box<dyn tokio::io::AsyncWrite + Send>>>,
}

impl Drop for RunningExec {
    fn drop(&mut self) {
        if let Some(t) = &self.stdin_task {
            t.abort();
        }
    }
}

/// Output of a helper exec, collected into memory with a cap.
struct HelperOutput {
    exit_code: Option<i64>,
    stdout: Vec<u8>,
    stdout_overflow: bool,
    stderr: Vec<u8>,
    /// Whether all of stdin (if any) was delivered.
    stdin_ok: bool,
}

/// Outcome of the timeout kill.
#[derive(Debug, PartialEq, Eq)]
enum KillOutcome {
    Killed,
    /// No pidfile: the command already finished (or never started).
    NotRunning,
    /// The kill exec couldn't run because the sandbox can't create a process (fork bomb at
    /// the process limit), or the group outlived the kill loop. Only this escalates to the
    /// keeper's USR1 emergency kill, which also kills every other exec in the sandbox.
    CannotStart(String),
    /// Anything else (Docker API error, timeout). Not escalated.
    Failed(String),
}

pub struct DockerBackend {
    docker: Docker,
    cfg: Arc<Config>,
    /// Set once Docker has confirmed the configured runtime exists (failures aren't cached).
    runtime_ok: OnceCell<()>,
    /// Sandboxes this daemon is destroying (or just destroyed). Removal SIGKILLs the sandbox,
    /// which under gVisor looks exactly like an OOM death; an exec it interrupts is reported
    /// as "destroyed", not OOM. Also covers the M3 reaper, which destroys through here.
    destroying: Arc<std::sync::Mutex<std::collections::HashSet<String>>>,
    /// Ids of failed creates whose cleanup (container, helper, volume) also failed. They're
    /// in no table, so the reaper retries them here (`retry_cleanup`) instead of leaving
    /// them until the next startup reconciliation.
    cleanup: Arc<std::sync::Mutex<std::collections::BTreeSet<String>>>,
}

/// How a sandbox looks after it stopped under a running exec.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct Death {
    oom_killed: bool,
    exit_code: Option<i64>,
}

impl DockerBackend {
    /// Build a client from config (`--docker-host`, else DOCKER_HOST / docker context).
    /// Doesn't contact the daemon; call [`Backend::ping`] for that.
    pub fn connect(cfg: Arc<Config>) -> Result<Self> {
        let docker = match &cfg.docker_host {
            Some(host) => Docker::connect_with_host(host),
            None => Docker::connect_with_defaults(),
        }
        .map_err(|e| Error::Backend(format!("cannot build docker client: {e}")))?;
        Ok(Self {
            docker,
            cfg,
            runtime_ok: OnceCell::new(),
            destroying: Arc::default(),
            cleanup: Arc::default(),
        })
    }

    /// The underlying client (tests use it to inspect containers directly).
    pub fn docker(&self) -> &Docker {
        &self.docker
    }

    fn user(&self) -> String {
        format!("{}:{}", self.cfg.sandbox_uid, self.cfg.sandbox_gid)
    }

    /// Fail unless Docker has the configured runtime registered. Never falls back to another
    /// runtime (ADR 0001): a missing gVisor is an error, not a quiet downgrade to runc.
    async fn check_runtime_impl(&self) -> Result<()> {
        self.runtime_ok
            .get_or_try_init(|| async {
                let info = self
                    .docker
                    .info()
                    .await
                    .map_err(|e| Error::Backend(format!("docker unreachable: {e}")))?;
                let want = self.cfg.runtime.as_str();
                let mut have: Vec<String> = info.runtimes.unwrap_or_default().into_keys().collect();
                have.sort();
                if !have.iter().any(|r| r == want) {
                    return Err(runtime_missing(want, &have));
                }
                if self.cfg.workspace == Workspace::Volume {
                    self.check_volume_quota().await?;
                }
                Ok(())
            })
            .await
            .map(|_| ())
    }

    /// Volume workspaces need Docker's local driver to set an XFS project quota (`size=`).
    /// Without it a sandbox's disk would be unbounded, so refuse to run (ADR 0005): never a
    /// silent fallback to an uncapped workspace.
    async fn check_volume_quota(&self) -> Result<()> {
        let name = format!("{QUOTA_CHECK_PREFIX}{}", uuid::Uuid::new_v4().simple());
        let req = VolumeCreateRequest {
            name: Some(name.clone()),
            driver: Some("local".into()),
            driver_opts: Some(HashMap::from([("size".to_string(), "1m".to_string())])),
            labels: Some(self.owner_labels()),
            ..Default::default()
        };
        if let Err(e) = self.docker.create_volume(req).await {
            return Err(Error::Backend(format!(
                "workspace volumes need Docker's volume directory on XFS mounted with prjquota \
                 (dev/xfs/setup-docker-volumes-xfs.sh), or pass --workspace tmpfs for a \
                 memory-backed workspace: Docker refused a quota-capped volume: {e}"
            )));
        }
        self.remove_volume(&name).await
    }

    /// The labels that make a Docker object this instance's (reconciliation finds it).
    fn owner_labels(&self) -> HashMap<String, String> {
        HashMap::from([
            (MANAGED_LABEL.to_string(), "true".to_string()),
            (INSTANCE_LABEL.to_string(), self.cfg.instance.clone()),
        ])
    }

    /// Create sandbox `id`'s workspace volume: an XFS-quota volume of `disk_mb` whose `w/`
    /// subdirectory (owned by the sandbox user) becomes `/workspace` (ADR 0005). The volume
    /// root stays root's, so the sandbox can't replace the mount point. `w/` is made by
    /// uploading a one-entry tar through a never-started helper container: nothing runs.
    async fn create_workspace(
        &self,
        id: &str,
        spec: &SandboxSpec,
        labels: &HashMap<String, String>,
    ) -> Result<()> {
        let req = VolumeCreateRequest {
            name: Some(id.to_string()),
            driver: Some("local".into()),
            driver_opts: Some(HashMap::from([(
                "size".to_string(),
                format!("{}m", spec.limits.disk_mb),
            )])),
            labels: Some(labels.clone()),
            ..Default::default()
        };
        self.docker
            .create_volume(req)
            .await
            .map_err(|e| Error::Backend(format!("create workspace volume: {e}")))?;
        let r = self.init_workspace(id, &spec.image).await;
        let helper = format!("{id}{INIT_SUFFIX}");
        match (r, self.remove_container(&helper).await) {
            (Ok(()), Ok(())) => Ok(()),
            (r, c) => {
                self.clean_up_failed_create(id).await;
                r.and(c)
            }
        }
    }

    /// Remove what a failed create made (container, helper, volume); if that fails too,
    /// leave it for `retry_cleanup`.
    async fn clean_up_failed_create(&self, id: &str) {
        if let Err(e) = self.remove(id).await {
            tracing::warn!(%id, error = %e, "cleanup after a failed create failed; the reaper retries it");
            self.defer_cleanup(id);
        }
    }

    /// Queue `id` for `retry_cleanup` (tests use this directly).
    pub fn defer_cleanup(&self, id: &str) {
        self.cleanup.lock().expect("lock").insert(id.to_string());
    }

    async fn retry_cleanup_impl(&self) -> Result<()> {
        let pending: Vec<String> = self.cleanup.lock().expect("lock").iter().cloned().collect();
        for id in pending {
            match self.remove(&id).await {
                Ok(()) => {
                    self.cleanup.lock().expect("lock").remove(&id);
                    tracing::info!(%id, "removed what a failed create left");
                }
                Err(e) => tracing::warn!(%id, error = %e, "cleanup retry failed"),
            }
        }
        Ok(())
    }

    async fn init_workspace(&self, id: &str, image: &str) -> Result<()> {
        let helper = format!("{id}{INIT_SUFFIX}");
        let body = ContainerCreateBody {
            image: Some(image.to_string()),
            entrypoint: Some(vec!["true".into()]),
            cmd: Some(vec![]),
            labels: Some(self.owner_labels()),
            network_disabled: Some(true),
            host_config: Some(HostConfig {
                network_mode: Some("none".into()),
                mounts: Some(vec![Mount {
                    target: Some("/v".into()),
                    source: Some(id.to_string()),
                    typ: Some(MountType::VOLUME),
                    // Never copy the image's /v into the fresh volume.
                    volume_options: Some(bollard::models::MountVolumeOptions {
                        no_copy: Some(true),
                        ..Default::default()
                    }),
                    ..Default::default()
                }]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let opts = CreateContainerOptionsBuilder::default()
            .name(&helper)
            .build();
        self.docker
            .create_container(Some(opts), body)
            .await
            .map_err(|e| match e {
                DockerError::DockerResponseServerError {
                    status_code: 404,
                    message,
                } => Error::ImageNotFound(format!(
                    "image {image:?} is not present locally (sandboxd never pulls): {message}"
                )),
                e => Error::Backend(format!("create workspace helper: {e}")),
            })?;
        let tar = dir_tar(
            WORKSPACE_SUBDIR,
            self.cfg.sandbox_uid,
            self.cfg.sandbox_gid,
            0o755,
        );
        // No copy_uidgid: the tar header's owner is kept as is.
        let opts = UploadToContainerOptionsBuilder::default()
            .path("/v")
            .build();
        self.docker
            .upload_to_container(&helper, Some(opts), bollard::body_full(Bytes::from(tar)))
            .await
            .map_err(|e| Error::Backend(format!("prepare workspace volume: {e}")))
    }

    async fn remove_container(&self, name: &str) -> Result<()> {
        let opts = RemoveContainerOptionsBuilder::default().force(true).build();
        match self.docker.remove_container(name, Some(opts)).await {
            Ok(())
            | Err(DockerError::DockerResponseServerError {
                status_code: 404, ..
            }) => Ok(()),
            Err(e) => Err(Error::Backend(format!("remove {name}: {e}"))),
        }
    }

    async fn remove_volume(&self, name: &str) -> Result<()> {
        let opts = RemoveVolumeOptionsBuilder::default().force(false).build();
        match self.docker.remove_volume(name, Some(opts)).await {
            Ok(())
            | Err(DockerError::DockerResponseServerError {
                status_code: 404, ..
            }) => Ok(()),
            // In use (a container still being removed): not gone; the caller retries.
            Err(e) => Err(Error::Backend(format!("remove volume {name}: {e}"))),
        }
    }

    async fn reconcile_impl(&self) -> Result<Reconciled> {
        let filters = HashMap::from([(
            "label".to_string(),
            vec![
                format!("{MANAGED_LABEL}=true"),
                format!("{INSTANCE_LABEL}={}", self.cfg.instance),
            ],
        )]);
        let opts = ListContainersOptionsBuilder::default()
            .all(true)
            .filters(&filters)
            .build();
        let found = self
            .docker
            .list_containers(Some(opts))
            .await
            .map_err(|e| Error::Backend(format!("list containers: {e}")))?;
        let mut out = Reconciled::default();
        for c in found {
            let names: Vec<String> = c
                .names
                .unwrap_or_default()
                .into_iter()
                .map(|n| n.trim_start_matches('/').to_string())
                .collect();
            // A workspace helper left by a crash mid-create: remove it, it's not a sandbox.
            if let Some(helper) = names
                .iter()
                .find(|n| n.strip_suffix(INIT_SUFFIX).is_some_and(is_sandbox_id))
            {
                if let Err(e) = self.remove_container(helper).await {
                    tracing::warn!(name = %helper, error = %e, "reconciliation: could not remove");
                    out.failed.push(helper.clone());
                }
                continue;
            }
            // Belt and braces: only names sandboxd generates, so a hand-made container that
            // copied our labels is still never touched.
            let Some(name) = names.into_iter().find(|n| is_sandbox_id(n)) else {
                continue;
            };
            self.mark_destroying(&name);
            match self.remove(&name).await {
                Ok(()) => out.removed += 1,
                Err(e) => {
                    tracing::warn!(id = %name, error = %e, "reconciliation: could not remove");
                    out.failed.push(name);
                }
            }
        }
        // Workspace volumes whose sandbox is gone (removed above, or never made it), and a
        // quota-check volume left by a crash. Same instance label, generated names only.
        let opts = ListVolumesOptionsBuilder::default()
            .filters(&filters)
            .build();
        let volumes = self
            .docker
            .list_volumes(Some(opts))
            .await
            .map_err(|e| Error::Backend(format!("list volumes: {e}")))?;
        for v in volumes.volumes.unwrap_or_default() {
            if !(is_sandbox_id(&v.name) || v.name.starts_with(QUOTA_CHECK_PREFIX)) {
                continue;
            }
            if let Err(e) = self.remove_volume(&v.name).await {
                tracing::warn!(volume = %v.name, error = %e, "reconciliation: could not remove");
                out.failed.push(v.name);
            }
        }
        Ok(out)
    }

    async fn create_impl(&self, spec: SandboxSpec) -> Result<SandboxInfo> {
        self.check_runtime_impl().await?;
        let t0 = Instant::now();
        let id = new_sandbox_id();
        let labels = sandbox_labels(&spec, &self.cfg, unix_now());
        let volume = self.cfg.workspace == Workspace::Volume;
        if volume {
            self.create_workspace(&id, &spec, &labels).await?;
        }

        let body = ContainerCreateBody {
            image: Some(spec.image.clone()),
            user: Some(self.user()),
            hostname: Some("sandbox".into()),
            // Bypass the image's entrypoint: PID 1 is docker-init, then the idle keeper.
            entrypoint: Some(vec!["sh".into()]),
            cmd: Some(vec!["-c".into(), KEEPER.into()]),
            // The image's own ENV plus these; the host environment never enters a sandbox.
            env: Some(vec!["HOME=/tmp".into(), "LANG=C.UTF-8".into()]),
            working_dir: Some(WORKSPACE.into()),
            labels: Some(labels),
            // No `network_disabled`: `network_mode=none` (host_config) already gives an isolated
            // namespace with loopback only (ADR 0010). Under gVisor, `network_disabled` also
            // removes loopback, which breaks test suites that start servers on 127.0.0.1.
            tty: Some(false),
            host_config: Some(host_config(
                &spec.limits,
                &self.cfg,
                volume.then_some(id.as_str()),
            )),
            ..Default::default()
        };
        let opts = CreateContainerOptionsBuilder::default().name(&id).build();
        let created = match self.docker.create_container(Some(opts), body).await {
            Ok(_) => Ok(()),
            Err(DockerError::DockerResponseServerError {
                status_code: 404,
                message,
            }) => Err(Error::ImageNotFound(format!(
                "image {:?} is not present locally (sandboxd never pulls): {message}",
                spec.image
            ))),
            Err(e) => Err(Error::Backend(format!("create container: {e}"))),
        };
        if let Err(e) = created {
            if volume {
                self.clean_up_failed_create(&id).await;
            }
            return Err(e);
        }

        if let Err(e) = self.docker.start_container(&id, None).await {
            // Never leave a created-but-unstarted container behind.
            self.clean_up_failed_create(&id).await;
            return Err(Error::Backend(format!("start container: {e}")));
        }
        Ok(SandboxInfo {
            id,
            source: "cold",
            start_ms: t0.elapsed().as_millis() as u64,
            runtime: self.cfg.runtime.as_str(),
        })
    }

    async fn remove(&self, id: &str) -> Result<()> {
        // Docker can't kill a *paused* gVisor sandbox: `rm -f` waits 10 s, then fails with
        // "PID is zombie and can not be killed" (M3b finding; unpause + rm takes ~0.1 s).
        // Idle pool entries are paused, so under gVisor always thaw first. On a running
        // container this is one cheap 409.
        if self.cfg.runtime == Runtime::Runsc {
            let _ = self.docker.unpause_container(id).await;
        }
        match self.remove_once(id).await {
            // Belt and braces for any runtime: thaw and try once more.
            Err(Error::Backend(m)) if !m.contains("still being removed") => {
                let _ = self.docker.unpause_container(id).await;
                self.remove_once(id).await
            }
            r => r,
        }?;
        // The workspace goes with the sandbox. A failure here is a failed destroy: the
        // capacity stays held and the reaper (or reconciliation) retries.
        if self.cfg.workspace == Workspace::Volume {
            self.remove_container(&format!("{id}{INIT_SUFFIX}")).await?;
            self.remove_volume(id).await?;
        }
        Ok(())
    }

    async fn remove_once(&self, id: &str) -> Result<()> {
        let opts = RemoveContainerOptionsBuilder::default()
            .force(true)
            .v(true)
            .build();
        match self.docker.remove_container(id, Some(opts)).await {
            Ok(()) => Ok(()),
            // Already gone: destroy is idempotent.
            Err(DockerError::DockerResponseServerError {
                status_code: 404, ..
            }) => Ok(()),
            // Someone else's removal is in progress. Not gone yet: report it, so the caller
            // keeps the sandbox's capacity and the reaper retries until Docker says 404.
            Err(DockerError::DockerResponseServerError {
                status_code: 409,
                message,
            }) => Err(Error::Backend(format!(
                "remove container: still being removed ({message})"
            ))),
            Err(e) => Err(Error::Backend(format!("remove container: {e}"))),
        }
    }

    /// Map an exec-setup error. A sandbox that exists but isn't running (its keeper was
    /// killed from inside) is removed here, so it can't linger as a stopped, labelled
    /// container after the orchestrator treats `not_found` as "gone".
    async fn exec_setup_error(&self, e: DockerError, id: &str) -> Error {
        let err = map_exec_err(e, id);
        if matches!(err, Error::NotFound(_)) {
            if let Err(rm) = self.remove(id).await {
                tracing::warn!(%id, error = %rm, "could not remove stopped sandbox");
            }
        }
        err
    }

    /// Create and start an attached exec in sandbox `id`.
    async fn start(
        &self,
        id: &str,
        cmd: Vec<String>,
        env: Vec<String>,
        stdin: Option<Bytes>,
    ) -> Result<RunningExec> {
        self.start_with(id, cmd, env, stdin.map(Stdin::Bytes)).await
    }

    async fn start_with(
        &self,
        id: &str,
        cmd: Vec<String>,
        env: Vec<String>,
        stdin: Option<Stdin>,
    ) -> Result<RunningExec> {
        let opts = CreateExecOptions::<String> {
            attach_stdin: Some(stdin.is_some()),
            attach_stdout: Some(true),
            attach_stderr: Some(true),
            tty: Some(false),
            cmd: Some(cmd),
            env: Some(env),
            user: Some(self.user()),
            working_dir: Some(WORKSPACE.into()),
            privileged: Some(false),
            ..Default::default()
        };
        let created = match self.docker.create_exec(id, opts).await {
            Ok(c) => c,
            Err(e) => return Err(self.exec_setup_error(e, id).await),
        };
        let started = match self
            .docker
            .start_exec(
                &created.id,
                Some(StartExecOptions {
                    detach: false,
                    tty: false,
                    output_capacity: None,
                }),
            )
            .await
        {
            Ok(s) => s,
            Err(e) => return Err(self.exec_setup_error(e, id).await),
        };
        let StartExecResults::Attached { output, mut input } = started else {
            return Err(Error::Backend("exec started detached".into()));
        };
        let (stdin_task, input) = match stdin {
            Some(Stdin::Bytes(data)) => {
                let task = tokio::spawn(async move {
                    input.write_all(&data).await?;
                    input.shutdown().await
                });
                (Some(task), None)
            }
            Some(Stdin::Stream(mut rx)) => {
                let task = tokio::spawn(async move {
                    while let Some(chunk) = rx.recv().await {
                        input.write_all(&chunk).await?;
                    }
                    input.shutdown().await
                });
                (Some(task), None)
            }
            None => (None, Some(input)),
        };
        Ok(RunningExec {
            exec_id: created.id,
            output,
            stdin_task,
            _input: input,
        })
    }

    /// Run a helper command (not wrapped, no process-group handling) and collect its output.
    async fn helper(
        &self,
        id: &str,
        cmd: Vec<String>,
        stdin: Option<Bytes>,
        stdout_cap: usize,
    ) -> Result<HelperOutput> {
        let mut run = self.start(id, cmd, Vec::new(), stdin).await?;
        let mut stdout = Vec::new();
        let mut stdout_overflow = false;
        let mut stderr = Vec::new();
        let finished = pump(
            &mut run.output,
            Instant::now() + HELPER_TIMEOUT,
            |is_err, b| {
                let (buf, cap) = if is_err {
                    (&mut stderr, 4096)
                } else {
                    (&mut stdout, stdout_cap)
                };
                let room = cap.saturating_sub(buf.len());
                if b.len() > room {
                    if !is_err {
                        stdout_overflow = true;
                    }
                    buf.extend_from_slice(&b[..room]);
                } else {
                    buf.extend_from_slice(b);
                }
            },
        )
        .await?;
        if !finished {
            return Err(Error::Backend(format!(
                "helper command in sandbox {id} timed out"
            )));
        }
        let stdin_ok = match run.stdin_task.take() {
            Some(task) => matches!(task.await, Ok(Ok(()))),
            None => true,
        };
        Ok(HelperOutput {
            exit_code: self.exit_code(&run.exec_id).await,
            stdout,
            stdout_overflow,
            stderr,
            stdin_ok,
        })
    }

    /// Exit code of a finished exec. Docker can close the output stream a moment before it
    /// records the exit, so poll briefly while it still says "running".
    async fn exit_code(&self, exec_id: &str) -> Option<i64> {
        for attempt in 0..10 {
            match self.docker.inspect_exec(exec_id).await {
                Ok(i) if i.running != Some(true) => return i.exit_code,
                Ok(_) if attempt < 9 => tokio::time::sleep(Duration::from_millis(20)).await,
                Ok(_) => return None,
                Err(e) => {
                    tracing::warn!(exec_id, error = %e, "inspect exec failed");
                    return None;
                }
            }
        }
        None
    }

    async fn exec_impl(&self, id: &str, spec: ExecSpec) -> Result<ExecResult> {
        let t0 = Instant::now();
        let started_at = unix_now();
        let pidfile = format!("{CONTROL_DIR}/{}.pid", uuid::Uuid::new_v4().simple());
        let cwd = if spec.cwd.is_empty() {
            WORKSPACE.to_string()
        } else {
            format!("{WORKSPACE}/{}", spec.cwd)
        };
        let mut cmd = vec![
            "sh".to_string(),
            "-c".to_string(),
            EXEC_WRAPPER.to_string(),
            "asbx-exec".to_string(),
            pidfile.clone(),
            cwd,
        ];
        cmd.extend(spec.cmd);
        let env = spec.env.iter().map(|(k, v)| format!("{k}={v}")).collect();

        let mut out = HeadTailBuffer::new(spec.max_output_bytes);
        let mut err = HeadTailBuffer::new(spec.max_output_bytes);
        let deadline = Instant::now() + spec.timeout;
        let mut run = self.start(id, cmd, env, spec.stdin).await?;
        let mut sink = |is_err: bool, b: &[u8]| {
            if is_err {
                err.push(b)
            } else {
                out.push(b)
            }
        };
        let finished = match pump(&mut run.output, deadline, &mut sink).await {
            Ok(f) => f,
            Err(e) => {
                if let Some(death) = self.death(id).await {
                    let (out, err) = (out.finish(), err.finish());
                    return self.died(id, death, started_at, out, err, t0).await;
                }
                // We lost the output stream, not the process: stop it before reporting, so
                // a retried step never races a still-running copy of itself.
                if let KillOutcome::Failed(why) | KillOutcome::CannotStart(why) =
                    self.kill_group(id, &pidfile).await
                {
                    tracing::error!(%id, %why, "could not stop command after stream error");
                }
                return Err(e);
            }
        };

        let mut killed = None;
        if !finished {
            if let Some(death) = self.death(id).await {
                let (out, err) = (out.finish(), err.finish());
                return self.died(id, death, started_at, out, err, t0).await;
            }
            killed = Some(Killed::Timeout);
            if let KillOutcome::Failed(why) | KillOutcome::CannotStart(why) =
                self.kill_group(id, &pidfile).await
            {
                // The sandbox may have died while we tried; then report that (and remove it).
                if let Some(death) = self.death(id).await {
                    let (out, err) = (out.finish(), err.finish());
                    return self.died(id, death, started_at, out, err, t0).await;
                }
                tracing::error!(%id, %why, "timeout kill failed; sandbox state unknown");
                return Err(Error::Backend(format!(
                    "command timed out and could not be killed ({why}); destroy this sandbox"
                )));
            }
            // Collect whatever the dying processes still flush; errors no longer matter.
            let _ = pump(
                &mut run.output,
                Instant::now() + DRAIN_AFTER_KILL,
                &mut sink,
            )
            .await;
        }
        let exit_code = self.exit_code(&run.exec_id).await;
        // No exit code, or death by signal: the sandbox itself may have gone down with the
        // command (under gVisor an OOM ends the whole sandbox).
        if killed.is_none() && exit_code.is_none_or(|c| c >= 128) {
            // The exec of a sandbox that went down reports its exit (gVisor: 128 or 137; runc:
            // 137) a moment before Docker marks the container stopped. So ask the sandbox
            // whether it still answers (a trivial exec): if it does, this was an ordinary
            // signal death of the command; if not, give Docker time to show the death.
            // A death Docker shows later than DEATH_SETTLE is reported as a plain exit (the
            // next call then finds the sandbox stopped, gets not_found, and removes it).
            let settle = if exit_code.is_none() || !self.answers(id).await {
                DEATH_SETTLE
            } else {
                Duration::ZERO
            };
            if let Some(death) = self.death_within(id, settle).await {
                let (out, err) = (out.finish(), err.finish());
                return self.died(id, death, started_at, out, err, t0).await;
            }
        }
        if killed.is_none() && exit_code == Some(137) && self.took_oom(id, &pidfile).await {
            killed = Some(Killed::Oom);
        }

        let (out, err) = (out.finish(), err.finish());
        Ok(ExecResult {
            exit_code,
            truncated: out.truncated || err.truncated,
            stdout: out.text,
            stderr: err.text,
            duration_ms: t0.elapsed().as_millis() as u64,
            killed,
            sandbox_gone: false,
        })
    }

    async fn try_kill(&self, id: &str, pidfile: &str) -> KillOutcome {
        let cmd = vec![
            "sh".into(),
            "-c".into(),
            KILL_GROUP.into(),
            pidfile.to_string(),
        ];
        let attempt = tokio::time::timeout(KILL_ATTEMPT_TIMEOUT, self.helper(id, cmd, None, 1024));
        let o = match attempt.await {
            Err(_) => return KillOutcome::Failed("kill exec timed out".into()),
            Ok(Err(e)) if cannot_fork(&e.to_string()) => {
                return KillOutcome::CannotStart(e.to_string())
            }
            Ok(Err(e)) => return KillOutcome::Failed(e.to_string()),
            Ok(Ok(o)) => o,
        };
        classify_kill(
            o.exit_code,
            &String::from_utf8_lossy(&o.stdout),
            &String::from_utf8_lossy(&o.stderr),
        )
    }

    /// Kill the exec's process group. If the kill exec itself can't start (the sandbox is at
    /// its process limit, e.g. a fork bomb), send USR1 to the keeper, which kills every exec
    /// group in the sandbox without forking, then confirm with a second kill exec.
    async fn kill_group(&self, id: &str, pidfile: &str) -> KillOutcome {
        let first = self.try_kill(id, pidfile).await;
        let KillOutcome::CannotStart(why) = first else {
            return first;
        };
        tracing::warn!(%id, %why, "kill exec can't start; asking the keeper to kill all exec groups");
        let opts = KillContainerOptionsBuilder::default()
            .signal("USR1")
            .build();
        if let Err(e) = self.docker.kill_container(id, Some(opts)).await {
            return KillOutcome::Failed(format!("{why}; signalling the keeper failed: {e}"));
        }
        // Give the keeper's trap a moment, then confirm, all within one deadline. The keeper
        // kills until each group is empty and the wrapper then removes the pidfile, so
        // `NotRunning` here means the emergency kill worked.
        let until = Instant::now() + EMERGENCY_KILL_DEADLINE;
        while Instant::now() < until {
            tokio::time::sleep(Duration::from_millis(50)).await;
            match self.try_kill(id, pidfile).await {
                KillOutcome::Killed | KillOutcome::NotRunning => return KillOutcome::Killed,
                KillOutcome::CannotStart(_) | KillOutcome::Failed(_) => continue,
            }
        }
        KillOutcome::Failed(format!("{why}; group still not killable after USR1"))
    }

    /// Does the sandbox still run a trivial command? (Cheap liveness check, bounded.) A sandbox
    /// at its process limit also says no; the caller then only waits for a death that never
    /// comes, and reports the exit as is.
    ///
    /// Talks to Docker directly, not through `start`/`helper`: their setup-error path removes
    /// a stopped sandbox, which would destroy the evidence (exit code, OOM) the caller is
    /// about to read (M2b: a gVisor OOM was then reported as a plain death).
    async fn answers(&self, id: &str) -> bool {
        let probe = async {
            let opts = CreateExecOptions::<String> {
                cmd: Some(vec!["true".into()]),
                user: Some(self.user()),
                privileged: Some(false),
                ..Default::default()
            };
            let created = self.docker.create_exec(id, opts).await.ok()?;
            let detached = StartExecOptions {
                detach: true,
                tty: false,
                output_capacity: None,
            };
            self.docker
                .start_exec(&created.id, Some(detached))
                .await
                .ok()?;
            loop {
                let ins = self.docker.inspect_exec(&created.id).await.ok()?;
                if ins.running != Some(true) {
                    return Some(ins.exit_code == Some(0));
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        };
        matches!(
            tokio::time::timeout(Duration::from_secs(2), probe).await,
            Ok(Some(true))
        )
    }

    /// Like [`Self::death`], but keeps checking for up to `settle` while the sandbox still
    /// looks alive.
    async fn death_within(&self, id: &str, settle: Duration) -> Option<Death> {
        let until = Instant::now() + settle;
        loop {
            let d = self.death(id).await;
            if d.is_some() || Instant::now() >= until {
                return d;
            }
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    }

    /// Remember for a while that we are destroying `id` (see `destroying`).
    fn mark_destroying(&self, id: &str) {
        if let Ok(mut set) = self.destroying.lock() {
            set.insert(id.to_string());
        }
        let set = Arc::clone(&self.destroying);
        let id = id.to_string();
        tokio::spawn(async move {
            tokio::time::sleep(DESTROY_MEMORY).await;
            if let Ok(mut set) = set.lock() {
                set.remove(&id);
            }
        });
    }

    fn is_destroying(&self, id: &str) -> bool {
        self.destroying
            .lock()
            .map(|s| s.contains(id))
            .unwrap_or(false)
    }

    /// Did Docker emit an `oom` event for this sandbox since `since` (unix seconds)?
    async fn oom_event_since(&self, id: &str, since: u64) -> bool {
        let filters = HashMap::from([
            ("type", vec!["container"]),
            ("container", vec![id]),
            ("event", vec!["oom"]),
        ]);
        let opts = EventsOptionsBuilder::new()
            .since(&since.saturating_sub(1).to_string())
            .until(&(unix_now() + 1).to_string())
            .filters(&filters)
            .build();
        let mut events = self.docker.events(Some(opts));
        // With `until` set the stream ends on its own; any item is a matching oom event.
        match tokio::time::timeout(Duration::from_secs(5), events.next()).await {
            Ok(Some(Ok(_))) => true,
            Ok(Some(Err(e))) => {
                tracing::warn!(%id, error = %e, "reading docker events failed");
                false
            }
            Ok(None) | Err(_) => false,
        }
    }

    /// `Some` if the sandbox is no longer running (or no longer exists).
    async fn death(&self, id: &str) -> Option<Death> {
        match self.docker.inspect_container(id, None).await {
            Ok(c) => {
                let st = c.state?;
                (st.running == Some(false)).then_some(Death {
                    oom_killed: st.oom_killed.unwrap_or(false),
                    exit_code: st.exit_code,
                })
            }
            Err(DockerError::DockerResponseServerError {
                status_code: 404, ..
            }) => Some(Death {
                oom_killed: false,
                exit_code: None,
            }),
            Err(_) => None,
        }
    }

    /// The sandbox went down under this exec. Remove it (later calls get `not_found`), then
    /// report: out of memory → `killed:"oom"` with an unknown exit code (under gVisor the
    /// whole sandbox is OOM-killed, not one process); anything else → `backend_error`.
    async fn died(
        &self,
        id: &str,
        death: Death,
        started_at: u64,
        out: crate::output::Captured,
        err: crate::output::Captured,
        t0: Instant,
    ) -> Result<ExecResult> {
        if self.is_destroying(id) {
            return Err(Error::Backend(format!(
                "sandbox {id} was destroyed while this command was running"
            )));
        }
        let mut death = death;
        match self.cfg.runtime {
            // Under gVisor, Docker loses the OOM notification for roughly 1 in 8 OOM kills (1 in
            // 3 under concurrency; M2 spike), and the memory limit is the only thing sandboxd
            // sets up that SIGKILLs a gVisor sandbox while it runs. So a SIGKILL death counts as
            // OOM (decided 2026-12-09, ADR 0002 amendment). Our own destroy/reaper is excluded
            // above; the remaining other causes are code inside killing its own keeper, or an
            // operator's `docker kill`.
            Runtime::Runsc => death.oom_killed |= death.exit_code == Some(137),
            // runc: `OOMKilled` is sticky (an earlier per-process OOM in this sandbox would set
            // it), so only an `oom` event since this exec started counts. Docker emits it
            // shortly after the exit; wait briefly. (Its event buffer is finite: on a very busy
            // host an event can be missed, and the death is then reported as backend_error.)
            Runtime::Runc => {
                death.oom_killed = false;
                let until = Instant::now() + OOM_FLAG_SETTLE;
                loop {
                    if self.oom_event_since(id, started_at).await {
                        death.oom_killed = true;
                        break;
                    }
                    if Instant::now() >= until {
                        break;
                    }
                    tokio::time::sleep(Duration::from_millis(100)).await;
                }
            }
        }
        tracing::warn!(%id, ?death, "sandbox stopped during exec; removing it");
        if let Err(e) = self.remove(id).await {
            tracing::error!(%id, error = %e, "could not remove dead sandbox");
        }
        if !death.oom_killed {
            return Err(Error::SandboxDied(format!(
                "sandbox {id} died during exec (container exit {:?}); it has been removed",
                death.exit_code
            )));
        }
        Ok(ExecResult {
            exit_code: None,
            truncated: out.truncated || err.truncated,
            stdout: out.text,
            stderr: err.text,
            duration_ms: t0.elapsed().as_millis() as u64,
            killed: Some(Killed::Oom),
            sandbox_gone: true,
        })
    }

    /// Did the wrapper record an OOM kill during this exec? Falls back to Docker's
    /// container-level flag if the sandbox can't run the check (e.g. it died).
    async fn took_oom(&self, id: &str, pidfile: &str) -> bool {
        let cmd = vec![
            "sh".into(),
            "-c".into(),
            TAKE_OOM_MARKER.into(),
            pidfile.to_string(),
        ];
        match self.helper(id, cmd, None, 64).await {
            Ok(o) => o.exit_code == Some(0) && o.stdout.starts_with(b"oom"),
            Err(_) => self
                .docker
                .inspect_container(id, None)
                .await
                .ok()
                .and_then(|c| c.state)
                .and_then(|s| s.oom_killed)
                .unwrap_or(false),
        }
    }

    async fn read_file_impl(&self, id: &str, rel: &str, max_bytes: usize) -> Result<Bytes> {
        let cmd = vec![
            "sh".into(),
            "-c".into(),
            paths::READ_SCRIPT.into(),
            "sh".into(),
            rel.to_string(),
            max_bytes.to_string(),
        ];
        let o = self.helper(id, cmd, None, max_bytes).await?;
        match o.exit_code {
            Some(0) if o.stdout_overflow => Err(too_large(rel, max_bytes)),
            Some(0) => Ok(Bytes::from(o.stdout)),
            Some(code) => Err(file_error(code, rel, &o.stderr, max_bytes)),
            None => Err(Error::Backend(format!("reading {rel:?}: no exit status"))),
        }
    }

    async fn capture_impl(&self, id: &str, sink: mpsc::Sender<Bytes>) -> Result<()> {
        // pax keeps nanosecond mtimes (the default GNU format rounds to seconds). Its headers
        // are made deterministic (no atime/ctime, no PID in header names), so the same files
        // always give the same tar, and so the same snapshot id.
        let cmd = [
            "tar",
            "-c",
            "--format=posix",
            "--pax-option=exthdr.name=%d/PaxHeaders/%f,delete=atime,delete=ctime",
            "--sort=name",
            "--numeric-owner",
            "-f",
            "-",
            "-C",
            WORKSPACE,
            ".",
        ];
        let mut run = self
            .start(id, cmd.map(String::from).to_vec(), Vec::new(), None)
            .await?;
        let deadline = Instant::now() + SNAPSHOT_TIMEOUT;
        let mut stderr = Vec::new();
        loop {
            let next = tokio::time::timeout_at(deadline, run.output.next()).await;
            match next {
                Err(_) => return Err(Error::Backend("snapshot: tar timed out".into())),
                Ok(None) => break,
                Ok(Some(Err(e))) => return Err(Error::Backend(format!("snapshot: {e}"))),
                Ok(Some(Ok(LogOutput::StdOut { message }))) => {
                    if sink.send(message).await.is_err() {
                        // The store stopped reading (e.g. full); it reports why.
                        return Err(Error::Backend("snapshot: store stopped reading".into()));
                    }
                }
                Ok(Some(Ok(LogOutput::StdErr { message }))) => {
                    let room = 4096usize.saturating_sub(stderr.len());
                    stderr.extend_from_slice(&message[..message.len().min(room)]);
                }
                Ok(Some(Ok(_))) => {}
            }
        }
        match self.exit_code(&run.exec_id).await {
            Some(0) => Ok(()),
            code => Err(Error::Backend(format!(
                "snapshot: tar exited {code:?}: {}",
                String::from_utf8_lossy(&stderr).trim()
            ))),
        }
    }

    async fn restore_impl(&self, id: &str, source: mpsc::Receiver<Bytes>) -> Result<()> {
        // -p: keep the archive's modes exactly (a non-root tar applies the umask otherwise).
        // --no-same-owner: everything belongs to the sandbox user. GNU tar refuses `..`
        // members and delays symlinks that point outside, so it never writes through them.
        let cmd = [
            "tar",
            "-x",
            "-p",
            "--no-same-owner",
            "-f",
            "-",
            "-C",
            WORKSPACE,
        ];
        let mut run = self
            .start_with(
                id,
                cmd.map(String::from).to_vec(),
                Vec::new(),
                Some(Stdin::Stream(source)),
            )
            .await?;
        let mut stderr = Vec::new();
        let pumped = pump(
            &mut run.output,
            Instant::now() + SNAPSHOT_TIMEOUT,
            |is_err, b| {
                if is_err {
                    let room = 4096usize.saturating_sub(stderr.len());
                    stderr.extend_from_slice(&b[..b.len().min(room)]);
                }
            },
        )
        .await;
        if !matches!(pumped, Ok(true)) {
            // Stop feeding the archive: dropping the stdin task drops its receiver, which
            // stops the host-side reader at once.
            if let Some(task) = run.stdin_task.take() {
                task.abort();
            }
            pumped?;
            return Err(Error::Backend("restore: tar timed out".into()));
        }
        let stdin_ok = match run.stdin_task.take() {
            Some(task) => matches!(task.await, Ok(Ok(()))),
            None => true,
        };
        let code = self.exit_code(&run.exec_id).await;
        let stderr = String::from_utf8_lossy(&stderr);
        match code {
            Some(0) if stdin_ok => Ok(()),
            // ENOSPC/EDQUOT under runc; a short write ("Wrote only N of M bytes") under gVisor.
            // Only tar's own messages count: a member name can contain any text.
            _ if stderr.lines().any(|l| {
                l.starts_with("tar: ")
                    && (l.ends_with("No space left on device")
                        || l.ends_with("Disk quota exceeded")
                        || (l.contains(": Wrote only ") && l.ends_with(" bytes")))
            }) =>
            {
                Err(Error::LimitExceeded(
                    "the snapshot doesn't fit in this sandbox's disk_mb".into(),
                ))
            }
            Some(0) => Err(Error::Backend(
                "restore: the archive was not fully delivered".into(),
            )),
            code => Err(Error::Backend(format!(
                "restore: tar exited {code:?}: {}",
                stderr.trim()
            ))),
        }
    }

    async fn write_file_impl(&self, id: &str, rel: &str, data: Bytes) -> Result<()> {
        let cmd = vec![
            "sh".into(),
            "-c".into(),
            paths::WRITE_SCRIPT.into(),
            "sh".into(),
            rel.to_string(),
        ];
        let max = self.cfg.max_file_bytes;
        let o = self.helper(id, cmd, Some(data), 0).await?;
        match o.exit_code {
            Some(0) if !o.stdin_ok => Err(Error::Backend(format!(
                "writing {rel:?}: content was not fully delivered"
            ))),
            Some(0) => Ok(()),
            Some(code) => Err(file_error(code, rel, &o.stderr, max)),
            None => Err(Error::Backend(format!("writing {rel:?}: no exit status"))),
        }
    }
}

/// Feed `output` into `sink` until it ends (`Ok(true)`) or `deadline` passes (`Ok(false)`).
async fn pump(
    output: &mut OutputStream,
    deadline: Instant,
    mut sink: impl FnMut(bool, &[u8]),
) -> Result<bool> {
    loop {
        match tokio::time::timeout_at(deadline, output.next()).await {
            Err(_) => return Ok(false),
            Ok(None) => return Ok(true),
            Ok(Some(Ok(LogOutput::StdOut { message }))) => sink(false, &message),
            Ok(Some(Ok(LogOutput::StdErr { message }))) => sink(true, &message),
            Ok(Some(Ok(_))) => {}
            Ok(Some(Err(e))) => return Err(Error::Backend(format!("exec output stream: {e}"))),
        }
    }
}

/// Exec on a missing or stopped container means the sandbox is gone.
fn map_exec_err(e: DockerError, id: &str) -> Error {
    match e {
        DockerError::DockerResponseServerError {
            status_code: 404, ..
        } => Error::NotFound(format!("sandbox {id} not found")),
        DockerError::DockerResponseServerError {
            status_code: 409,
            message,
        } => Error::NotFound(format!("sandbox {id} is not running: {message}")),
        other => Error::Backend(format!("exec in {id}: {other}")),
    }
}

/// What a finished kill exec means. Docker reports an exec it couldn't start with exit
/// 126-128 and the runtime's error on the exec's **stdout** ("OCI runtime exec failed …
/// try again" under gVisor at the process limit; M2b finding), or with no output at all.
fn classify_kill(exit: Option<i64>, stdout: &str, stderr: &str) -> KillOutcome {
    let (stdout, stderr) = (stdout.trim(), stderr.trim());
    let why = format!("kill exited {exit:?}: stderr={stderr:?} stdout={stdout:?}");
    let never_ran = stdout.is_empty() || stdout.starts_with("OCI runtime exec failed");
    match exit {
        Some(0) => KillOutcome::Killed,
        Some(3) => KillOutcome::NotRunning,
        // 4: the group outlived the kill loop (still forking).
        Some(4) => KillOutcome::CannotStart(why),
        Some(126..=128) if never_ran => KillOutcome::CannotStart(why),
        _ if cannot_fork(stderr) || cannot_fork(stdout) => KillOutcome::CannotStart(why),
        _ => KillOutcome::Failed(why),
    }
}

/// Error text meaning "no new process could be created in the sandbox".
fn cannot_fork(text: &str) -> bool {
    let t = text.to_ascii_lowercase();
    [
        "try again",
        "resource temporarily unavailable",
        "cannot fork",
    ]
    .iter()
    .any(|p| t.contains(p))
}

fn unix_now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn runtime_missing(want: &str, have: &[String]) -> Error {
    Error::Backend(format!(
        "runtime {want:?} is not registered with Docker (available: {}); install gVisor \
         (dev/gvisor/install-runsc.sh) or pass --runtime runc for an unisolated dev setup",
        have.join(", ")
    ))
}

fn too_large(rel: &str, max: usize) -> Error {
    Error::TooLarge(format!("file {rel:?} is larger than the {max}-byte limit"))
}

fn file_error(code: i64, rel: &str, stderr: &[u8], max: usize) -> Error {
    let stderr = String::from_utf8_lossy(stderr);
    match code {
        exit::OUTSIDE_WORKSPACE | exit::RESOLVE_FAILED => {
            Error::InvalidPath(format!("path {rel:?} resolves outside the workspace"))
        }
        exit::MISSING => Error::NotFound(format!("file {rel:?} does not exist")),
        exit::NOT_A_FILE => Error::InvalidPath(format!("path {rel:?} is not a regular file")),
        exit::TOO_LARGE => too_large(rel, max),
        exit::PARENT_FAILED => Error::InvalidPath(format!(
            "cannot create parent directories for {rel:?}: {}",
            stderr.trim()
        )),
        _ if stderr.contains("No space left") => {
            Error::LimitExceeded(format!("workspace is full while writing {rel:?}"))
        }
        _ => Error::Backend(format!(
            "file operation on {rel:?} failed with exit code {code}: {}",
            stderr.trim()
        )),
    }
}

impl Backend for DockerBackend {
    fn runtime(&self) -> Runtime {
        self.cfg.runtime
    }

    fn check_runtime(&self) -> BoxFut<'_, ()> {
        Box::pin(self.check_runtime_impl())
    }

    fn ping(&self) -> BoxFut<'_, ()> {
        Box::pin(async move {
            self.docker
                .ping()
                .await
                .map(|_| ())
                .map_err(|e| Error::Backend(format!("docker unreachable: {e}")))
        })
    }

    fn create(&self, spec: SandboxSpec) -> BoxFut<'_, SandboxInfo> {
        Box::pin(self.create_impl(spec))
    }

    fn exec<'a>(&'a self, id: &'a str, spec: ExecSpec) -> BoxFut<'a, ExecResult> {
        Box::pin(async move {
            ensure_id(id)?;
            self.exec_impl(id, spec).await
        })
    }

    fn read_file<'a>(&'a self, id: &'a str, rel: &'a str, max_bytes: usize) -> BoxFut<'a, Bytes> {
        Box::pin(async move {
            ensure_id(id)?;
            self.read_file_impl(id, rel, max_bytes).await
        })
    }

    fn write_file<'a>(&'a self, id: &'a str, rel: &'a str, data: Bytes) -> BoxFut<'a, ()> {
        Box::pin(async move {
            ensure_id(id)?;
            self.write_file_impl(id, rel, data).await
        })
    }

    fn capture<'a>(&'a self, id: &'a str, sink: mpsc::Sender<Bytes>) -> BoxFut<'a, ()> {
        Box::pin(async move {
            ensure_id(id)?;
            self.capture_impl(id, sink).await
        })
    }

    fn restore<'a>(&'a self, id: &'a str, source: mpsc::Receiver<Bytes>) -> BoxFut<'a, ()> {
        Box::pin(async move {
            ensure_id(id)?;
            self.restore_impl(id, source).await
        })
    }

    fn retry_cleanup(&self) -> BoxFut<'_, ()> {
        Box::pin(self.retry_cleanup_impl())
    }

    fn reconcile(&self) -> BoxFut<'_, Reconciled> {
        Box::pin(self.reconcile_impl())
    }

    fn pause<'a>(&'a self, id: &'a str) -> BoxFut<'a, ()> {
        Box::pin(async move {
            if !is_sandbox_id(id) {
                return Err(Error::NotFound(format!("sandbox {id:?} not found")));
            }
            self.docker
                .pause_container(id)
                .await
                .map_err(|e| pause_error(id, "pause", e))
        })
    }

    fn unpause<'a>(&'a self, id: &'a str) -> BoxFut<'a, ()> {
        Box::pin(async move {
            if !is_sandbox_id(id) {
                return Err(Error::NotFound(format!("sandbox {id:?} not found")));
            }
            self.docker
                .unpause_container(id)
                .await
                .map_err(|e| pause_error(id, "unpause", e))
        })
    }

    fn destroy<'a>(&'a self, id: &'a str) -> BoxFut<'a, ()> {
        Box::pin(async move {
            if !is_sandbox_id(id) {
                // Can't be one of ours, so it's already "gone". Never touch foreign containers.
                return Ok(());
            }
            self.mark_destroying(id);
            self.remove(id).await
        })
    }
}

fn ensure_id(id: &str) -> Result<()> {
    if is_sandbox_id(id) {
        Ok(())
    } else {
        Err(Error::NotFound(format!("sandbox {id:?} not found")))
    }
}

/// Docker's answer to a pause or unpause, as a typed error (404: the sandbox is gone).
fn pause_error(id: &str, what: &str, e: DockerError) -> Error {
    match e {
        DockerError::DockerResponseServerError {
            status_code: 404, ..
        } => Error::NotFound(format!("sandbox {id:?} not found")),
        e => Error::Backend(format!("{what} container {id}: {e}")),
    }
}

/// A tar archive holding one directory entry `name/`, owned by `uid:gid`. Hand-built (one
/// 512-byte ustar header) rather than adding a tar crate for a single entry.
fn dir_tar(name: &str, uid: u32, gid: u32, mode: u32) -> Vec<u8> {
    fn octal(field: &mut [u8], v: u64) {
        let s = format!("{v:0w$o}\0", w = field.len() - 1);
        field.copy_from_slice(s.as_bytes());
    }
    let path = format!("{name}/");
    assert!(path.len() < 100, "tar name too long");
    let mut h = [0u8; 512];
    h[..path.len()].copy_from_slice(path.as_bytes());
    octal(&mut h[100..108], mode.into());
    octal(&mut h[108..116], uid.into());
    octal(&mut h[116..124], gid.into());
    octal(&mut h[124..136], 0); // size
    octal(&mut h[136..148], 0); // mtime
    h[156] = b'5'; // directory
    h[257..263].copy_from_slice(b"ustar\0");
    h[263..265].copy_from_slice(b"00");
    h[148..156].fill(b' ');
    let sum: u32 = h.iter().map(|&b| u32::from(b)).sum();
    h[148..156].copy_from_slice(format!("{sum:06o}\0 ").as_bytes());
    let mut out = h.to_vec();
    out.extend_from_slice(&[0u8; 1024]); // end of archive
    out
}

/// Docker labels of a new sandbox (ADR 0011). Caller labels are namespaced, so they can't
/// spoof the managed, instance or lease labels.
fn sandbox_labels(spec: &SandboxSpec, cfg: &Config, now: u64) -> HashMap<String, String> {
    let mut labels = HashMap::from([
        (MANAGED_LABEL.to_string(), "true".to_string()),
        (INSTANCE_LABEL.to_string(), cfg.instance.clone()),
        ("asbx.runtime".to_string(), cfg.runtime.as_str().to_string()),
    ]);
    // A pool entry has no lease or caller yet; the table holds both once it's claimed.
    if let Some(pool) = &spec.pool {
        labels.insert(crate::pool::POOL_LABEL.to_string(), pool.clone());
        return labels;
    }
    labels.insert("asbx.ttl_s".to_string(), spec.ttl_s.to_string());
    labels.insert(
        "asbx.expires_at".to_string(),
        (now + spec.ttl_s).to_string(),
    );
    for (k, v) in &spec.labels {
        labels.insert(format!("asbx.user.{k}"), v.clone());
    }
    labels
}

/// Labels exposed for tests and reconciliation (M3).
pub fn managed_filter(extra: &BTreeMap<String, String>) -> HashMap<String, Vec<String>> {
    let mut labels = vec![format!("{MANAGED_LABEL}=true")];
    labels.extend(extra.iter().map(|(k, v)| format!("asbx.user.{k}={v}")));
    HashMap::from([("label".to_string(), labels)])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dir_tar_is_a_valid_one_entry_archive() {
        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join("w.tar");
        std::fs::write(&path, dir_tar("w", 1000, 1001, 0o755)).expect("write");
        let out = std::process::Command::new("tar")
            .args(["-tvf"])
            .arg(&path)
            .args(["--numeric-owner"])
            .output()
            .expect("tar");
        let listing = String::from_utf8_lossy(&out.stdout);
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert_eq!(listing.lines().count(), 1, "{listing}");
        assert!(listing.starts_with("drwxr-xr-x"), "{listing}");
        assert!(
            listing.contains("1000") && listing.contains("1001"),
            "{listing}"
        );
        assert!(listing.trim_end().ends_with("w/"), "{listing}");
    }

    #[test]
    fn labels_carry_instance_and_namespace_caller_labels() {
        let cfg = Config {
            instance: "ci-7".into(),
            runtime: crate::config::Runtime::Runsc,
            ..Config::default()
        };
        let spec = SandboxSpec {
            image: "img".into(),
            limits: crate::limits::LimitsRequest::default()
                .resolve(&cfg)
                .expect("defaults"),
            ttl_s: 30,
            labels: BTreeMap::from([
                ("test".to_string(), "t1".to_string()),
                ("managed".to_string(), "false".to_string()),
            ]),
            pool: None,
        };
        let l = sandbox_labels(&spec, &cfg, 1000);
        assert_eq!(l["asbx.managed"], "true");
        assert_eq!(l["asbx.instance"], "ci-7");
        assert_eq!(l["asbx.expires_at"], "1030");
        assert_eq!(l["asbx.runtime"], "runsc");
        assert_eq!(l["asbx.user.test"], "t1");
        assert_eq!(
            l["asbx.user.managed"], "false",
            "caller can't spoof asbx.managed"
        );
        assert_eq!(l.len(), 7);

        let pooled = SandboxSpec {
            pool: Some("img|x".into()),
            ..spec
        };
        let l = sandbox_labels(&pooled, &cfg, 1000);
        assert_eq!(l["asbx.pool"], "img|x");
        assert_eq!(
            l["asbx.instance"], "ci-7",
            "pool entries are reconciled too"
        );
        assert!(
            !l.keys()
                .any(|k| k.starts_with("asbx.user.") || k.contains("expires")),
            "no caller or lease labels on an idle entry: {l:?}"
        );
    }

    #[test]
    fn file_exit_codes_map_to_stable_errors() {
        let c = |code| file_error(code, "x", b"", 10).code();
        assert_eq!(c(exit::OUTSIDE_WORKSPACE), "invalid_path");
        assert_eq!(c(exit::RESOLVE_FAILED), "invalid_path");
        assert_eq!(c(exit::MISSING), "not_found");
        assert_eq!(c(exit::NOT_A_FILE), "invalid_path");
        assert_eq!(c(exit::TOO_LARGE), "limit_exceeded");
        assert_eq!(c(exit::PARENT_FAILED), "invalid_path");
        assert_eq!(c(1), "backend_error");
        assert_eq!(
            file_error(1, "x", b"cat: write error: No space left on device", 10).code(),
            "limit_exceeded"
        );
    }

    #[test]
    fn exec_errors_on_missing_or_stopped_container_are_not_found() {
        let e404 = DockerError::DockerResponseServerError {
            status_code: 404,
            message: "No such container".into(),
        };
        let e409 = DockerError::DockerResponseServerError {
            status_code: 409,
            message: "container is not running".into(),
        };
        let e500 = DockerError::DockerResponseServerError {
            status_code: 500,
            message: "boom".into(),
        };
        assert_eq!(map_exec_err(e404, "a").code(), "not_found");
        assert_eq!(map_exec_err(e409, "a").code(), "not_found");
        assert_eq!(map_exec_err(e500, "a").code(), "backend_error");
    }

    #[test]
    fn missing_runtime_error_names_it_and_the_alternatives() {
        let e = runtime_missing("runsc", &["io.containerd.runc.v2".into(), "runc".into()]);
        assert_eq!(e.code(), "backend_error");
        let msg = e.to_string();
        assert!(msg.contains("\"runsc\" is not registered"), "{msg}");
        assert!(
            msg.contains("available: io.containerd.runc.v2, runc"),
            "{msg}"
        );
        assert!(msg.contains("--runtime runc"), "{msg}");
    }

    #[test]
    fn kill_exec_that_could_not_start_escalates_and_nothing_else_does() {
        let cannot = |o: KillOutcome| matches!(o, KillOutcome::CannotStart(_));
        // gVisor at the process limit: the runtime error arrives on stdout (M2b).
        let oci = "OCI runtime exec failed: executing processes for container: executing \
                   command \"sh -c …\" in sandbox: try again";
        assert!(cannot(classify_kill(Some(128), oci, "")));
        assert!(cannot(classify_kill(Some(128), "", "")));
        assert!(cannot(classify_kill(Some(126), "", "")));
        assert!(cannot(classify_kill(Some(4), "", "")));
        assert!(cannot(classify_kill(Some(2), "", "sh: 1: Cannot fork")));
        assert!(matches!(
            classify_kill(Some(0), "", ""),
            KillOutcome::Killed
        ));
        assert!(matches!(
            classify_kill(Some(3), "", ""),
            KillOutcome::NotRunning
        ));
        // The script ran and failed some other way, or the exit was 128 with real output.
        assert!(matches!(
            classify_kill(Some(1), "", "oops"),
            KillOutcome::Failed(_)
        ));
        assert!(matches!(
            classify_kill(Some(128), "something else", ""),
            KillOutcome::Failed(_)
        ));
        assert!(matches!(
            classify_kill(None, "", ""),
            KillOutcome::Failed(_)
        ));
    }

    #[test]
    fn only_process_creation_failures_count_as_cannot_fork() {
        assert!(cannot_fork(
            "OCI runtime exec failed: ... in sandbox: try again"
        ));
        assert!(cannot_fork("fork: Resource temporarily unavailable"));
        assert!(cannot_fork("sh: 1: Cannot fork"));
        assert!(!cannot_fork("docker unreachable: connection refused"));
        assert!(!cannot_fork("helper command in sandbox x timed out"));
    }

    #[test]
    fn keeper_emergency_kill_uses_builtins_only() {
        // The USR1 trap must not fork: at the process limit nothing new can start.
        let trap = KEEPER
            .lines()
            .find(|l| l.contains("USR1"))
            .expect("USR1 trap");
        for external in ["cat", "xargs", "pkill", "ls", "sleep"] {
            assert!(!trap.contains(external), "trap uses {external}: {trap}");
        }
        // Command substitution forks; arithmetic `$((...))` doesn't.
        assert!(
            !trap.replace("$((", "").contains("$("),
            "trap uses command substitution: {trap}"
        );
        assert!(
            trap.contains("while kill -9"),
            "kills until the group is empty"
        );
        assert!(
            trap.contains(CONTROL_DIR),
            "kills groups registered in {CONTROL_DIR}"
        );
    }

    #[test]
    fn wrapper_passes_command_as_arguments() {
        // The command is "$@", never spliced into script text.
        assert!(EXEC_WRAPPER.contains(r#"exec "$@"' "$p" "$@""#));
        assert!(EXEC_WRAPPER.contains("wait $!"));
    }

    #[test]
    fn managed_filter_scopes_by_user_labels() {
        let f = managed_filter(&BTreeMap::from([("test".to_string(), "t1".to_string())]));
        assert_eq!(
            f["label"],
            vec![
                "asbx.managed=true".to_string(),
                "asbx.user.test=t1".to_string()
            ]
        );
    }
}
