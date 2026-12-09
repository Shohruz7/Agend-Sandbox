//! Docker backend via bollard (ADR 0001, 0002). Runtime is `runc` or `runsc` from config.
//!
//! Docker is the source of truth for which sandboxes exist: the only in-memory state is the
//! last seen OOM-kill counter per sandbox.

use std::collections::{BTreeMap, HashMap};
use std::pin::Pin;
use std::sync::{Arc, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use bollard::container::LogOutput;
use bollard::errors::Error as DockerError;
use bollard::exec::{CreateExecOptions, StartExecOptions, StartExecResults};
use bollard::models::ContainerCreateBody;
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
use crate::limits::{host_config, WORKSPACE};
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
const EXEC_WRAPPER: &str = r#"p=$1; c=$2; shift 2
cd -- "$c" || exit 126
mkdir -p /tmp/.asbx || exit 125
exec 3<&0
setsid sh -c 'echo $$ > "$0"; exec "$@"' "$p" "$@" 0<&3 3<&- &
exec 3<&-
wait $!
rc=$?
rm -f -- "$p"
exit $rc"#;

/// Kills the process group recorded in the pidfile (`$0`).
const KILL_GROUP: &str = r#"pg=$(cat -- "$0" 2>/dev/null) && [ -n "$pg" ] && kill -9 -"$pg""#;

/// Prints the cgroup's OOM-kill counter (cgroup v2, falling back to v1).
const OOM_EVENTS: &str =
    "cat /sys/fs/cgroup/memory.events 2>/dev/null || cat /sys/fs/cgroup/memory/memory.oom_control";

/// After a timeout kill, how long to keep collecting trailing output.
const DRAIN_AFTER_KILL: Duration = Duration::from_millis(500);
/// Deadline for sandboxd's own helper execs (kill, OOM check, file I/O).
const HELPER_TIMEOUT: Duration = Duration::from_secs(30);

type OutputStream = Pin<Box<dyn Stream<Item = std::result::Result<LogOutput, DockerError>> + Send>>;

/// A started exec: its id, output stream, and the task feeding stdin (if any).
struct RunningExec {
    exec_id: String,
    output: OutputStream,
    stdin_task: Option<tokio::task::JoinHandle<()>>,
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
}

pub struct DockerBackend {
    docker: Docker,
    cfg: Arc<Config>,
    oom_seen: Mutex<HashMap<String, u64>>,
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
            oom_seen: Mutex::new(HashMap::new()),
        })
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
            // Bypass the image's entrypoint: PID 1 is docker-init, then an idle sleep.
            entrypoint: Some(vec!["sleep".into()]),
            cmd: Some(vec!["infinity".into()]),
            // Only fixed values: the host environment never enters a sandbox.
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
        let created = self
            .docker
            .create_exec(id, opts)
            .await
            .map_err(|e| map_exec_err(e, id))?;
        let started = self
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
            .map_err(|e| map_exec_err(e, id))?;
        let StartExecResults::Attached { output, mut input } = started else {
            return Err(Error::Backend("exec started detached".into()));
        };
        let (stdin_task, input) = match stdin {
            Some(data) => {
                let task = tokio::spawn(async move {
                    // Errors here mean the process exited without reading all of stdin.
                    let _ = input.write_all(&data).await;
                    let _ = input.shutdown().await;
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
        Ok(HelperOutput {
            exit_code: self.exit_code(&run.exec_id).await,
            stdout,
            stdout_overflow,
            stderr,
        })
    }

    async fn exit_code(&self, exec_id: &str) -> Option<i64> {
        match self.docker.inspect_exec(exec_id).await {
            Ok(i) if i.running != Some(true) => i.exit_code,
            Ok(_) => None,
            Err(e) => {
                tracing::warn!(exec_id, error = %e, "inspect exec failed");
                None
            }
        }
    }

    async fn exec_impl(&self, id: &str, spec: ExecSpec) -> Result<ExecResult> {
        let t0 = Instant::now();
        let pidfile = format!("/tmp/.asbx/{}.pid", uuid::Uuid::new_v4().simple());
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
        let finished = pump(&mut run.output, deadline, &mut sink).await?;

        let mut killed = None;
        if !finished {
            killed = Some(Killed::Timeout);
            self.kill_group(id, &pidfile).await;
            // Collect whatever the dying processes still flush; errors no longer matter.
            let _ = pump(
                &mut run.output,
                Instant::now() + DRAIN_AFTER_KILL,
                &mut sink,
            )
            .await;
        }
        let exit_code = self.exit_code(&run.exec_id).await;
        if killed.is_none() && exit_code == Some(137) && self.oom_happened(id).await {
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

    async fn kill_group(&self, id: &str, pidfile: &str) {
        let cmd = vec![
            "sh".into(),
            "-c".into(),
            KILL_GROUP.into(),
            pidfile.to_string(),
        ];
        match self.helper(id, cmd, None, 1024).await {
            Ok(o) if o.exit_code == Some(0) => {}
            Ok(o) => tracing::warn!(
                %id,
                exit_code = ?o.exit_code,
                stderr = %String::from_utf8_lossy(&o.stderr),
                "process-group kill after timeout did not succeed"
            ),
            Err(e) => tracing::warn!(%id, error = %e, "process-group kill after timeout failed"),
        }
    }

    /// Did the sandbox's cgroup OOM-kill something since we last looked?
    async fn oom_happened(&self, id: &str) -> bool {
        let cmd = vec!["sh".into(), "-c".into(), OOM_EVENTS.into()];
        let count = match self.helper(id, cmd, None, 4096).await {
            Ok(o) => parse_oom_kill(&String::from_utf8_lossy(&o.stdout)),
            Err(_) => None,
        };
        match count {
            Some(n) => {
                let mut seen = self.oom_seen.lock().unwrap_or_else(|p| p.into_inner());
                let prev = seen.insert(id.to_string(), n).unwrap_or(0);
                n > prev
            }
            // Counter unreadable (e.g. the container itself died): ask Docker.
            None => self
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

fn parse_oom_kill(events: &str) -> Option<u64> {
    events.lines().find_map(|l| {
        let mut it = l.split_whitespace();
        (it.next() == Some("oom_kill"))
            .then(|| it.next())
            .flatten()
            .and_then(|n| n.parse().ok())
    })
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
            self.remove(id).await?;
            self.oom_seen
                .lock()
                .unwrap_or_else(|p| p.into_inner())
                .remove(id);
            Ok(())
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
    fn parses_oom_kill_from_cgroup_v2_and_v1() {
        let v2 = "low 0\nhigh 0\nmax 39\noom 1\noom_kill 3\noom_group_kill 0\n";
        assert_eq!(parse_oom_kill(v2), Some(3));
        let v1 = "oom_kill_disable 0\nunder_oom 0\noom_kill 2\n";
        assert_eq!(parse_oom_kill(v1), Some(2));
        assert_eq!(parse_oom_kill("garbage"), None);
        assert_eq!(parse_oom_kill(""), None);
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
