//! The backend boundary (ADR 0001): sandbox operations in sandbox terms, not Docker terms.
//!
//! Handlers, and later the pool and the lease reaper, only see this trait, so a Firecracker
//! backend (M11) is a new implementation, not a rewrite.

pub mod docker;

use std::collections::BTreeMap;
use std::future::Future;
use std::pin::Pin;
use std::time::Duration;
use tokio::sync::mpsc;

use bytes::Bytes;
use serde::Serialize;

use crate::config::Runtime;
use crate::error::Result;
use crate::limits::Limits;

/// Boxed future so the trait stays object-safe (`Arc<dyn Backend>`).
pub type BoxFut<'a, T> = Pin<Box<dyn Future<Output = Result<T>> + Send + 'a>>;

/// Prefix of every sandbox id; the rest is 32 lowercase hex chars.
pub const ID_PREFIX: &str = "asbx-";

/// Whether `id` has the shape of a sandbox id. Ids that don't are never passed to the
/// backend, so the API can't be used to touch containers sandboxd didn't create.
pub fn is_sandbox_id(id: &str) -> bool {
    id.strip_prefix(ID_PREFIX).is_some_and(|hex| {
        hex.len() == 32 && hex.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    })
}

/// A new random sandbox id.
pub fn new_sandbox_id() -> String {
    format!("{ID_PREFIX}{}", uuid::Uuid::new_v4().simple())
}

/// A validated create request.
#[derive(Debug, Clone)]
pub struct SandboxSpec {
    pub image: String,
    pub limits: Limits,
    pub ttl_s: u64,
    /// Caller labels (stored as `asbx.user.<key>`).
    pub labels: BTreeMap<String, String>,
    /// Set for a warm-pool entry: labelled `asbx.pool=<key>`, without caller or lease labels
    /// (those live in the table once it's claimed).
    pub pool: Option<String>,
}

/// Outcome of [`Backend::reconcile`].
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Reconciled {
    pub removed: usize,
    /// Sandboxes that couldn't be removed (reconciliation is retried).
    pub failed: Vec<String>,
}

/// What `create` returns (`POST /v1/sandboxes`).
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct SandboxInfo {
    pub id: String,
    /// `"cold"` in M1; `"pool"` once warm pools exist (M3).
    pub source: &'static str,
    pub start_ms: u64,
    pub runtime: &'static str,
}

/// A validated exec request.
#[derive(Debug, Clone)]
pub struct ExecSpec {
    pub cmd: Vec<String>,
    /// Workspace-relative, already lexically confined; empty means the workspace root.
    pub cwd: String,
    pub env: BTreeMap<String, String>,
    pub timeout: Duration,
    pub stdin: Option<Bytes>,
    pub max_output_bytes: usize,
}

/// Why a command was killed by sandboxd or the kernel.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Killed {
    Timeout,
    Oom,
}

/// What `exec` returns.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ExecResult {
    /// `None` when the process didn't report an exit status (e.g. still exiting after a kill).
    pub exit_code: Option<i64>,
    pub stdout: String,
    pub stderr: String,
    pub truncated: bool,
    pub duration_ms: u64,
    pub killed: Option<Killed>,
    /// The sandbox itself died during this exec (gVisor OOM) and has been removed. Not part
    /// of the wire format; the API uses it to drop the sandbox from the live table.
    #[serde(skip)]
    pub sandbox_gone: bool,
}

/// Sandbox operations. Every method that takes an id returns `not_found` for an unknown or
/// destroyed sandbox, except `destroy`, which is idempotent.
pub trait Backend: Send + Sync + 'static {
    fn runtime(&self) -> Runtime;
    fn ping(&self) -> BoxFut<'_, ()>;
    /// Fail unless the configured runtime is available. Never falls back to another one.
    fn check_runtime(&self) -> BoxFut<'_, ()>;
    fn create(&self, spec: SandboxSpec) -> BoxFut<'_, SandboxInfo>;
    fn exec<'a>(&'a self, id: &'a str, spec: ExecSpec) -> BoxFut<'a, ExecResult>;
    /// Read a workspace file; `rel` is already lexically confined.
    fn read_file<'a>(&'a self, id: &'a str, rel: &'a str, max_bytes: usize) -> BoxFut<'a, Bytes>;
    /// Write a workspace file, creating parent directories; `rel` is already confined.
    fn write_file<'a>(&'a self, id: &'a str, rel: &'a str, data: Bytes) -> BoxFut<'a, ()>;
    fn destroy<'a>(&'a self, id: &'a str) -> BoxFut<'a, ()>;
    /// Freeze every process of a sandbox (warm-pool entries wait paused).
    fn pause<'a>(&'a self, id: &'a str) -> BoxFut<'a, ()>;
    /// Thaw a paused sandbox. `not_found` if it's gone; an error if it won't run again.
    fn unpause<'a>(&'a self, id: &'a str) -> BoxFut<'a, ()>;
    /// Destroy every sandbox of this daemon's instance that exists in the backend (startup
    /// reconciliation, ADR 0011). Tries all of them, even if some fail. Never touches
    /// sandboxes of other instances or containers sandboxd didn't create.
    fn reconcile(&self) -> BoxFut<'_, Reconciled>;
    /// Stream the workspace out as a tar (ADR 0005: `tar -c` inside the sandbox) into `sink`.
    /// Ok only if the whole archive was produced; stops early if `sink` is closed.
    fn capture<'a>(&'a self, id: &'a str, sink: mpsc::Sender<Bytes>) -> BoxFut<'a, ()>;
    /// Extract the tar streamed from `source` into the workspace (`tar -x` inside the
    /// sandbox, as the sandbox user). The archive is never parsed on the host.
    fn restore<'a>(&'a self, id: &'a str, source: mpsc::Receiver<Bytes>) -> BoxFut<'a, ()>;
    /// Retry removing what failed creates left behind (a workspace volume or helper whose
    /// cleanup failed). The reaper calls this every tick; a no-op when nothing is pending.
    fn retry_cleanup(&self) -> BoxFut<'_, ()> {
        Box::pin(async { Ok(()) })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn generated_ids_are_valid() {
        let id = new_sandbox_id();
        assert!(is_sandbox_id(&id), "{id}");
        assert_ne!(id, new_sandbox_id());
    }

    #[test]
    fn foreign_names_are_not_sandbox_ids() {
        for id in [
            "",
            "asbx-",
            "my-postgres",
            "asbx-0123456789abcdef0123456789abcde",   // 31 hex
            "asbx-0123456789abcdef0123456789abcdef0", // 33 hex
            "asbx-0123456789ABCDEF0123456789ABCDEF",  // upper case
            "asbx-0123456789abcdef0123456789abcdeg",
            "../asbx-0123456789abcdef0123456789abcdef",
        ] {
            assert!(!is_sandbox_id(id), "{id}");
        }
    }

    #[test]
    fn killed_serialises_lowercase() {
        assert_eq!(
            serde_json::to_string(&Some(Killed::Timeout)).expect("json"),
            "\"timeout\""
        );
        assert_eq!(
            serde_json::to_string(&Killed::Oom).expect("json"),
            "\"oom\""
        );
        assert_eq!(
            serde_json::to_string(&None::<Killed>).expect("json"),
            "null"
        );
    }
}
