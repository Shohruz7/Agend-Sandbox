//! Daemon configuration: CLI flags with `ASBX_*` environment fallbacks.

use std::net::SocketAddr;
use std::path::PathBuf;

use clap::{Parser, ValueEnum};

/// OCI runtime used for sandbox containers (ADR 0001).
#[derive(Debug, Clone, Copy, PartialEq, Eq, ValueEnum)]
pub enum Runtime {
    /// Plain containers. Development only: **not an isolation boundary**.
    Runc,
    /// gVisor user-space kernel. The default on Linux from M2.
    Runsc,
}

impl Runtime {
    /// The runtime name Docker knows it by.
    pub fn as_str(self) -> &'static str {
        match self {
            Runtime::Runc => "runc",
            Runtime::Runsc => "runsc",
        }
    }

    /// Whether this runtime is an isolation boundary for hostile code (ADR 0001).
    pub fn isolated(self) -> bool {
        matches!(self, Runtime::Runsc)
    }
}

/// Where a sandbox's `/workspace` lives (ADR 0005).
#[derive(Debug, Clone, Copy, PartialEq, Eq, ValueEnum)]
pub enum Workspace {
    /// A Docker volume per sandbox with an XFS project quota of `disk_mb`: on disk, exec
    /// allowed. Needs Docker's volume directory on XFS with `prjquota`; checked at startup.
    Volume,
    /// A tmpfs inside the container: memory-backed (counts against `mem_mb`), `noexec`. For
    /// Docker hosts without XFS quotas (Docker Desktop); explicit opt-in, logged.
    Tmpfs,
}

impl Workspace {
    pub fn as_str(self) -> &'static str {
        match self {
            Workspace::Volume => "volume",
            Workspace::Tmpfs => "tmpfs",
        }
    }
}

/// Where the API listens (ADR 0002).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Listen {
    /// Unix socket (default); access controlled by file permissions.
    Unix(PathBuf),
    /// Loopback TCP; requires a bearer token.
    Tcp(SocketAddr),
}

impl Listen {
    /// Parse `unix:///path` or `tcp://127.0.0.1:PORT`. Non-loopback addresses are refused.
    pub fn parse(s: &str) -> Result<Self, String> {
        if let Some(path) = s.strip_prefix("unix://") {
            if path.is_empty() {
                return Err("unix:// needs a socket path".into());
            }
            return Ok(Listen::Unix(PathBuf::from(path)));
        }
        if let Some(addr) = s.strip_prefix("tcp://") {
            let addr: SocketAddr = addr
                .parse()
                .map_err(|e| format!("invalid tcp address {addr:?}: {e}"))?;
            if !addr.ip().is_loopback() {
                return Err(format!(
                    "refusing to listen on non-loopback address {addr}; sandboxd never binds a public interface"
                ));
            }
            return Ok(Listen::Tcp(addr));
        }
        Err(format!(
            "listen address must start with unix:// or tcp:// (got {s:?})"
        ))
    }
}

/// All daemon settings. `Config::default()` is the same as running with no flags and no env.
#[derive(Debug, Clone, Parser)]
#[command(name = "sandboxd", version, about = "Sandbox daemon for Agent-Sandbox")]
pub struct Config {
    /// `unix:///path/to.sock` (default) or `tcp://127.0.0.1:PORT` (needs ASBX_TOKEN).
    #[arg(long, env = "ASBX_LISTEN", default_value = "unix:///tmp/asbx/sandboxd.sock", value_parser = Listen::parse)]
    pub listen: Listen,

    /// Also serve `/metrics`, and nothing else, on this loopback address with no token
    /// (ADR 0013). Off by default.
    #[arg(long, env = "ASBX_METRICS_LISTEN")]
    pub metrics_listen: Option<std::net::SocketAddr>,

    /// Bearer token required in TCP mode.
    #[arg(long, env = "ASBX_TOKEN", hide_env_values = true)]
    pub token: Option<String>,

    /// OCI runtime for sandbox containers. gVisor by default (ADR 0001); runc only on explicit
    /// request, and it is logged as NOT ISOLATED. sandboxd refuses to start if Docker doesn't
    /// have the runtime registered: there is no silent fallback.
    #[arg(long, env = "ASBX_RUNTIME", value_enum, default_value = "runsc")]
    pub runtime: Runtime,

    /// Workspace storage (ADR 0005): `volume` (XFS-quota volume, the default) or `tmpfs`
    /// (memory-backed, explicit opt-in). In `volume` mode sandboxd refuses to start if Docker
    /// can't apply a volume quota.
    #[arg(long, env = "ASBX_WORKSPACE", value_enum, default_value = "volume")]
    pub workspace: Workspace,

    /// Docker endpoint; defaults to DOCKER_HOST / the current docker context.
    #[arg(long, env = "ASBX_DOCKER_HOST")]
    pub docker_host: Option<String>,

    /// Numeric uid:gid that sandbox processes run as (never root).
    #[arg(long, env = "ASBX_SANDBOX_UID", default_value_t = 1000)]
    pub sandbox_uid: u32,
    #[arg(long, env = "ASBX_SANDBOX_GID", default_value_t = 1000)]
    pub sandbox_gid: u32,

    // Default limits, applied when a create request leaves a field out.
    #[arg(long, default_value_t = 1.0)]
    pub default_cpus: f64,
    #[arg(long, default_value_t = 1024)]
    pub default_mem_mb: u64,
    #[arg(long, default_value_t = 256)]
    pub default_pids: u64,
    #[arg(long, default_value_t = 1024)]
    pub default_disk_mb: u64,

    // Upper bounds a create request may ask for (`limit_exceeded` beyond them).
    #[arg(long, default_value_t = 8.0)]
    pub max_cpus: f64,
    #[arg(long, default_value_t = 16384)]
    pub max_mem_mb: u64,
    #[arg(long, default_value_t = 4096)]
    pub max_pids: u64,
    #[arg(long, default_value_t = 16384)]
    pub max_disk_mb: u64,

    /// Size of the per-sandbox `/tmp` tmpfs.
    #[arg(long, default_value_t = 256)]
    pub tmp_mb: u64,

    /// Default and maximum lease TTL. A sandbox whose lease isn't renewed (`POST /lease`)
    /// within its TTL is destroyed by the reaper (ADR 0011).
    #[arg(long, default_value_t = 120)]
    pub default_ttl_s: u64,
    #[arg(long, default_value_t = 86_400)]
    pub max_ttl_s: u64,

    /// Exec defaults and bounds.
    #[arg(long, default_value_t = 60)]
    pub default_timeout_s: u64,
    #[arg(long, default_value_t = 3600)]
    pub max_timeout_s: u64,
    #[arg(long, default_value_t = 64 * 1024)]
    pub default_max_output_bytes: usize,
    #[arg(long, default_value_t = 16 * 1024 * 1024)]
    pub max_output_bytes_cap: usize,

    /// Largest file the file API reads or writes.
    #[arg(long, env = "ASBX_MAX_FILE_BYTES", default_value_t = 10 * 1024 * 1024)]
    pub max_file_bytes: usize,

    /// How long an Idempotency-Key is remembered.
    #[arg(long, default_value_t = 600)]
    pub idempotency_ttl_s: u64,

    /// This daemon's instance name, stored as the `asbx.instance` label. Reconciliation and
    /// the reaper only touch sandboxes of their own instance (ADR 0011, M3 amendment).
    #[arg(long, env = "ASBX_INSTANCE", default_value = "default")]
    pub instance: String,

    /// Host capacity: most sandboxes alive at once, and most memory reserved by them
    /// (sum of `mem_mb`). A create beyond either gets `capacity` (SPEC §6.5).
    #[arg(long, env = "ASBX_CAPACITY_SANDBOXES", default_value_t = 32)]
    pub capacity_sandboxes: u64,
    #[arg(long, env = "ASBX_CAPACITY_MEM_MB", default_value_t = 32768)]
    pub capacity_mem_mb: u64,
    /// Most workspace disk reserved (sum of `disk_mb`; volume workspaces only). Keep it
    /// below the volumes filesystem: sandboxd doesn't measure it.
    #[arg(long, env = "ASBX_CAPACITY_DISK_MB", default_value_t = 32768)]
    pub capacity_disk_mb: u64,
    /// Most host threads reserved (each sandbox's host pids limit: `pids` under runc,
    /// `128 + 4 x pids` under runsc).
    #[arg(long, env = "ASBX_CAPACITY_THREADS", default_value_t = 65536)]
    pub capacity_threads: u64,

    /// How often the reaper looks for expired leases.
    #[arg(long, env = "ASBX_REAPER_INTERVAL_MS", default_value_t = 2000)]
    pub reaper_interval_ms: u64,

    /// Directory for the per-instance lock file: a second daemon of the same instance on
    /// this host refuses to start instead of reconciling away the first one's sandboxes.
    #[arg(long, env = "ASBX_LOCK_DIR", default_value = "/tmp/asbx")]
    pub lock_dir: std::path::PathBuf,

    /// Snapshot store directory (ADR 0005), created 0700. Default
    /// `/tmp/asbx/snapshots/<instance>`: each daemon needs its own store.
    #[arg(long, env = "ASBX_SNAPSHOT_DIR")]
    pub snapshot_dir: Option<std::path::PathBuf>,

    /// Cap on the snapshot store's total (compressed) size. A snapshot past it gets
    /// `capacity`; the orchestrator deletes snapshots it no longer needs.
    #[arg(long, env = "ASBX_MAX_SNAPSHOT_STORE_MB", default_value_t = 10240)]
    pub max_snapshot_store_mb: u64,

    /// Warm pool, repeatable: `image=<img>,target=N,max=M[,cpus=..,mem_mb=..,pids=..,disk_mb=..]`.
    /// In `ASBX_POOLS`, separate pools with `;`.
    #[arg(long = "pool", env = "ASBX_POOLS", value_delimiter = ';')]
    pub pools: Vec<String>,
}

/// Whether `s` is a valid instance name: 1-63 of `[a-z0-9-]`.
pub fn valid_instance(s: &str) -> bool {
    (1..=63).contains(&s.len())
        && s.bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

impl Default for Config {
    fn default() -> Self {
        // Parse defaults only: ignore the process's own args and ASBX_* env.
        let mut cfg = Config::parse_from(["sandboxd"]);
        cfg.listen = Listen::Unix(PathBuf::from("/tmp/asbx/sandboxd.sock"));
        cfg.token = None;
        cfg.metrics_listen = None;
        cfg.runtime = Runtime::Runsc;
        cfg.workspace = Workspace::Volume;
        cfg.docker_host = None;
        cfg.max_file_bytes = 10 * 1024 * 1024;
        cfg.instance = "default".into();
        cfg.capacity_sandboxes = 32;
        cfg.capacity_mem_mb = 32768;
        cfg.capacity_disk_mb = 32768;
        cfg.capacity_threads = 65536;
        cfg.reaper_interval_ms = 2000;
        cfg.lock_dir = "/tmp/asbx".into();
        cfg.snapshot_dir = None;
        cfg.pools = Vec::new();
        cfg
    }
}

impl Config {
    /// Where this daemon keeps snapshots.
    pub fn snapshot_dir(&self) -> std::path::PathBuf {
        self.snapshot_dir
            .clone()
            .unwrap_or_else(|| std::path::PathBuf::from("/tmp/asbx/snapshots").join(&self.instance))
    }

    /// Cross-field checks that clap can't express.
    pub fn validate(&self) -> Result<(), String> {
        if matches!(self.listen, Listen::Tcp(_)) && self.token.as_deref().unwrap_or("").len() < 16 {
            return Err("TCP mode needs ASBX_TOKEN of at least 16 characters".into());
        }
        if let Some(addr) = self.metrics_listen {
            if !addr.ip().is_loopback() {
                return Err(format!("metrics_listen {addr} is not a loopback address"));
            }
        }
        if self.sandbox_uid == 0 || self.sandbox_gid == 0 {
            return Err("sandboxes never run as root (uid/gid 0)".into());
        }
        if self.default_cpus > self.max_cpus
            || self.default_mem_mb > self.max_mem_mb
            || self.default_pids > self.max_pids
            || self.default_disk_mb > self.max_disk_mb
            || self.default_ttl_s > self.max_ttl_s
            || self.default_timeout_s > self.max_timeout_s
            || self.default_max_output_bytes > self.max_output_bytes_cap
        {
            return Err("a default limit is larger than its maximum".into());
        }
        if !valid_instance(&self.instance) {
            return Err(format!(
                "instance {:?} must be 1-63 characters of a-z, 0-9 and '-'",
                self.instance
            ));
        }
        // A request the limits allow must be able to fit on an empty host; otherwise it
        // would get `capacity` (which means "queue and retry") forever.
        if self.capacity_sandboxes == 0 || self.capacity_mem_mb < self.max_mem_mb {
            return Err(format!(
                "capacity must fit one sandbox of the largest allowed size: capacity_mem_mb {} < max_mem_mb {}",
                self.capacity_mem_mb, self.max_mem_mb
            ));
        }
        if self.workspace == Workspace::Volume && self.capacity_disk_mb < self.max_disk_mb {
            return Err(format!(
                "capacity must fit one sandbox of the largest allowed size: capacity_disk_mb {} < max_disk_mb {}",
                self.capacity_disk_mb, self.max_disk_mb
            ));
        }
        let max_threads = crate::limits::host_threads(self.max_pids, self.runtime);
        if self.capacity_threads < max_threads {
            return Err(format!(
                "capacity must fit one sandbox of the largest allowed size: capacity_threads {} < {max_threads} for max_pids {}",
                self.capacity_threads, self.max_pids
            ));
        }
        if self.reaper_interval_ms == 0 {
            return Err("reaper_interval_ms must be > 0".into());
        }
        crate::pool::parse_all(self)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_listens_on_unix_socket_with_gvisor() {
        let c = Config::default();
        assert_eq!(c.listen, Listen::Unix("/tmp/asbx/sandboxd.sock".into()));
        assert_eq!(
            c.runtime,
            Runtime::Runsc,
            "gVisor is the default (ADR 0001)"
        );
        assert_eq!(
            Config::parse_from(["sandboxd"]).runtime,
            Runtime::Runsc,
            "CLI default too"
        );
        assert!(c.validate().is_ok());
    }

    #[test]
    fn parses_unix_and_loopback_tcp() {
        assert_eq!(
            Listen::parse("unix:///run/x.sock"),
            Ok(Listen::Unix("/run/x.sock".into()))
        );
        assert!(matches!(
            Listen::parse("tcp://127.0.0.1:7070"),
            Ok(Listen::Tcp(_))
        ));
        assert!(matches!(
            Listen::parse("tcp://[::1]:7070"),
            Ok(Listen::Tcp(_))
        ));
    }

    #[test]
    fn refuses_public_interfaces_and_garbage() {
        assert!(Listen::parse("tcp://0.0.0.0:7070").is_err());
        assert!(Listen::parse("tcp://10.0.0.5:7070").is_err());
        assert!(Listen::parse("http://127.0.0.1:1").is_err());
        assert!(Listen::parse("unix://").is_err());
    }

    #[test]
    fn tcp_requires_a_real_token() {
        let mut c = Config {
            listen: Listen::parse("tcp://127.0.0.1:7070").expect("valid"),
            ..Config::default()
        };
        assert!(c.validate().is_err());
        c.token = Some("short".into());
        assert!(c.validate().is_err());
        c.token = Some("0123456789abcdef".into());
        assert!(c.validate().is_ok());
    }

    #[test]
    fn refuses_root_sandbox_user() {
        let c = Config {
            sandbox_uid: 0,
            ..Config::default()
        };
        assert!(c.validate().is_err());
    }

    #[test]
    fn instance_names_are_checked() {
        for ok in ["default", "a", "test-0f3a", &"x".repeat(63)] {
            assert!(valid_instance(ok), "{ok}");
        }
        for bad in ["", "Default", "a_b", "a.b", "a/b", &"x".repeat(64)] {
            assert!(!valid_instance(bad), "{bad}");
            let c = Config {
                instance: bad.to_string(),
                ..Config::default()
            };
            assert!(c.validate().is_err(), "{bad}");
        }
    }

    #[test]
    fn capacity_must_hold_one_default_sandbox() {
        let c = Config::default();
        assert_eq!((c.capacity_sandboxes, c.capacity_mem_mb), (32, 32768));
        assert_eq!(c.instance, "default");
        for bad in [
            Config {
                capacity_sandboxes: 0,
                ..Config::default()
            },
            Config {
                capacity_mem_mb: c.max_mem_mb - 1,
                ..Config::default()
            },
            Config {
                reaper_interval_ms: 0,
                ..Config::default()
            },
            Config {
                capacity_disk_mb: c.max_disk_mb - 1,
                ..Config::default()
            },
            // 128 + 4 x 4096 host threads for one max-size gVisor sandbox.
            Config {
                capacity_threads: 16_511,
                ..Config::default()
            },
        ] {
            assert!(bad.validate().is_err());
        }
        // A tmpfs workspace is memory, and under runc a sandbox's threads are its `pids`.
        let ok = Config {
            workspace: Workspace::Tmpfs,
            capacity_disk_mb: 0,
            runtime: Runtime::Runc,
            capacity_threads: c.max_pids,
            ..Config::default()
        };
        assert_eq!(ok.validate(), Ok(()));
    }

    #[test]
    fn only_runsc_counts_as_isolated() {
        assert!(!Runtime::Runc.isolated());
        assert!(Runtime::Runsc.isolated());
    }

    #[test]
    fn the_metrics_listener_is_loopback_only() {
        let with = |addr: &str| Config {
            metrics_listen: Some(addr.parse().expect("addr")),
            ..Config::default()
        };
        for ok in ["127.0.0.1:9464", "[::1]:9464"] {
            assert!(with(ok).validate().is_ok(), "{ok}");
        }
        for bad in ["0.0.0.0:9464", "[::]:9464", "192.168.1.5:9464"] {
            let e = with(bad).validate().expect_err(bad);
            assert!(e.contains("loopback"), "{e}");
        }
    }
}
