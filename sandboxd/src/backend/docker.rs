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
use bollard::models::{ContainerCreateBody, ContainerUpdateBody};
use bollard::query_parameters::{CreateContainerOptionsBuilder, RemoveContainerOptionsBuilder};
use bollard::Docker;
use bytes::Bytes;
use futures_util::{Stream, StreamExt};
use tokio::io::AsyncWriteExt;
use tokio::time::Instant;

use super::{
    is_sandbox_id, new_sandbox_id, Backend, BoxFut, ExecResult, ExecSpec, Killed, SandboxInfo,
    SandboxSpec,
};
use crate::config::{Config, Runtime};
use crate::error::{Error, Result};
use crate::limits::{host_config, CONTROL_DIR, WORKSPACE};
use crate::output::HeadTailBuffer;
use crate::paths::{self, exit};
use crate::MANAGED_LABEL;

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

/// Entrypoint of every sandbox: an idle keeper that ignores the signals sandbox code is most
/// likely to send by accident (`pkill sleep`, `kill 1` forwarded by docker-init) and restarts
/// its `sleep` if that's killed. Ignored dispositions are inherited by `sleep`.
const KEEPER: &str = "trap '' HUP INT TERM QUIT USR1 USR2; while :; do sleep 2147483647; done";

/// Extra pids granted for a moment when the timeout kill can't start (fork bomb).
const PIDS_HEADROOM: i64 = 32;

/// After a timeout kill, how long to keep collecting trailing output.
const DRAIN_AFTER_KILL: Duration = Duration::from_millis(500);
/// Deadline for sandboxd's own helper execs (kill, OOM check, file I/O).
const HELPER_TIMEOUT: Duration = Duration::from_secs(30);

type OutputStream = Pin<Box<dyn Stream<Item = std::result::Result<LogOutput, DockerError>> + Send>>;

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
    Failed(String),
}

pub struct DockerBackend {
    docker: Docker,
    cfg: Arc<Config>,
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
        Ok(Self { docker, cfg })
    }

    /// The underlying client (tests use it to inspect containers directly).
    pub fn docker(&self) -> &Docker {
        &self.docker
    }

    fn user(&self) -> String {
        format!("{}:{}", self.cfg.sandbox_uid, self.cfg.sandbox_gid)
    }

    async fn create_impl(&self, spec: SandboxSpec) -> Result<SandboxInfo> {
        let t0 = Instant::now();
        let id = new_sandbox_id();
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0);

        let mut labels = HashMap::from([
            (MANAGED_LABEL.to_string(), "true".to_string()),
            ("asbx.ttl_s".to_string(), spec.ttl_s.to_string()),
            (
                "asbx.expires_at".to_string(),
                (now + spec.ttl_s).to_string(),
            ),
            (
                "asbx.runtime".to_string(),
                self.cfg.runtime.as_str().to_string(),
            ),
        ]);
        for (k, v) in &spec.labels {
            labels.insert(format!("asbx.user.{k}"), v.clone());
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
            network_disabled: Some(true),
            tty: Some(false),
            host_config: Some(host_config(&spec.limits, &self.cfg)),
            ..Default::default()
        };
        let opts = CreateContainerOptionsBuilder::default().name(&id).build();
        match self.docker.create_container(Some(opts), body).await {
            Ok(_) => {}
            Err(DockerError::DockerResponseServerError {
                status_code: 404,
                message,
            }) => {
                return Err(Error::ImageNotFound(format!(
                    "image {:?} is not present locally (sandboxd never pulls): {message}",
                    spec.image
                )))
            }
            Err(e) => return Err(Error::Backend(format!("create container: {e}"))),
        }

        if let Err(e) = self.docker.start_container(&id, None).await {
            // Never leave a created-but-unstarted container behind.
            if let Err(rm) = self.remove(&id).await {
                tracing::error!(%id, error = %rm, "failed to remove container after start failure");
            }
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
        let opts = RemoveContainerOptionsBuilder::default()
            .force(true)
            .v(true)
            .build();
        match self.docker.remove_container(id, Some(opts)).await {
            Ok(()) => Ok(()),
            // Already gone, or someone else is removing it: destroy is idempotent.
            Err(DockerError::DockerResponseServerError {
                status_code: 404 | 409,
                ..
            }) => Ok(()),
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
            Some(data) => {
                let task = tokio::spawn(async move {
                    input.write_all(&data).await?;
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
                // We lost the output stream, not the process: stop it before reporting, so
                // a retried step never races a still-running copy of itself.
                if let KillOutcome::Failed(why) = self.kill_group(id, &pidfile).await {
                    tracing::error!(%id, %why, "could not stop command after stream error");
                }
                return Err(e);
            }
        };

        let mut killed = None;
        if !finished {
            killed = Some(Killed::Timeout);
            if let KillOutcome::Failed(why) = self.kill_group(id, &pidfile).await {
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
        })
    }

    async fn try_kill(&self, id: &str, pidfile: &str) -> KillOutcome {
        let cmd = vec![
            "sh".into(),
            "-c".into(),
            KILL_GROUP.into(),
            pidfile.to_string(),
        ];
        match self.helper(id, cmd, None, 1024).await {
            Ok(o) if o.exit_code == Some(0) => KillOutcome::Killed,
            Ok(o) if o.exit_code == Some(3) => KillOutcome::NotRunning,
            Ok(o) => KillOutcome::Failed(format!(
                "kill exited {:?}: {}",
                o.exit_code,
                String::from_utf8_lossy(&o.stderr).trim()
            )),
            Err(e) => KillOutcome::Failed(e.to_string()),
        }
    }

    /// Kill the exec's process group. If the kill exec itself can't start (the sandbox is out
    /// of pids, e.g. a fork bomb), raise the pids limit by a little for the duration of the
    /// kill, then restore it.
    async fn kill_group(&self, id: &str, pidfile: &str) -> KillOutcome {
        let first = self.try_kill(id, pidfile).await;
        let KillOutcome::Failed(why) = first else {
            return first;
        };
        tracing::warn!(%id, %why, "timeout kill failed; retrying with extra pids");
        let limit = self
            .docker
            .inspect_container(id, None)
            .await
            .ok()
            .and_then(|c| c.host_config)
            .and_then(|h| h.pids_limit)
            .filter(|l| *l > 0);
        let Some(limit) = limit else {
            return KillOutcome::Failed(why);
        };
        let set_pids = |pids: i64| ContainerUpdateBody {
            pids_limit: Some(pids),
            ..Default::default()
        };
        if let Err(e) = self
            .docker
            .update_container(id, set_pids(limit + PIDS_HEADROOM))
            .await
        {
            return KillOutcome::Failed(format!("{why}; raising pids failed: {e}"));
        }
        let second = self.try_kill(id, pidfile).await;
        if let Err(e) = self.docker.update_container(id, set_pids(limit)).await {
            tracing::error!(%id, error = %e, "could not restore pids limit after kill");
        }
        second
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

    fn destroy<'a>(&'a self, id: &'a str) -> BoxFut<'a, ()> {
        Box::pin(async move {
            if !is_sandbox_id(id) {
                // Can't be one of ours, so it's already "gone". Never touch foreign containers.
                return Ok(());
            }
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
