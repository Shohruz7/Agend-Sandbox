use std::os::unix::fs::{FileTypeExt, PermissionsExt};
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use clap::Parser;
use sandboxd::backend::docker::DockerBackend;
use sandboxd::backend::Backend;
use sandboxd::config::{Config, Listen, Workspace};
use sandboxd::lease;
use sandboxd::state::AppState;
use tracing_subscriber::EnvFilter;

#[tokio::main]
async fn main() -> ExitCode {
    tracing_subscriber::fmt()
        .json()
        .with_env_filter(EnvFilter::try_from_env("ASBX_LOG").unwrap_or_else(|_| "info".into()))
        .init();

    match run(Config::parse()).await {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            tracing::error!(error = %e, "sandboxd failed");
            ExitCode::FAILURE
        }
    }
}

async fn run(cfg: Config) -> Result<(), String> {
    cfg.validate()?;
    let cfg = Arc::new(cfg);

    if !cfg.runtime.isolated() {
        tracing::warn!(
            runtime = cfg.runtime.as_str(),
            "runtime is runc: sandboxes are NOT ISOLATED from the host kernel (dev only, ADR 0001)"
        );
    }

    if cfg.workspace == Workspace::Tmpfs {
        tracing::warn!(
            "workspace is tmpfs: memory-backed, counts against each sandbox's mem_mb, noexec (ADR 0005)"
        );
    }

    let backend = DockerBackend::connect(cfg.clone()).map_err(|e| e.to_string())?;
    match backend.ping().await {
        Ok(()) => {
            // Refuse to start on a runtime Docker doesn't have: never a silent downgrade.
            backend.check_runtime().await.map_err(|e| e.to_string())?;
            tracing::info!(
                runtime = cfg.runtime.as_str(),
                "docker reachable, runtime available"
            );
        }
        // Started before Docker: create re-checks the runtime once Docker is up.
        Err(e) => tracing::warn!(error = %e, "docker not reachable yet; /health reports degraded"),
    }
    // One daemon per instance per host (ADR 0011): held until the process exits, so a crash
    // releases it and the restart can reconcile.
    let _lock = lock_instance(&cfg)?;
    let state = Arc::new(AppState::new(Arc::new(backend), cfg.clone()));
    // Startup reconciliation before serving: destroy this instance's sandboxes left by an
    // earlier process (ADR 0011). If Docker isn't reachable yet, the first create does it.
    if let Err(e) = state.ensure_reconciled().await {
        tracing::warn!(error = %e, "reconciliation deferred until Docker is reachable");
    }
    // Before the refiller creates anything: an address in use must fail the start without
    // leaving a container behind.
    let metrics = match cfg.metrics_listen {
        Some(addr) => Some(spawn_metrics(addr, state.clone()).await?),
        None => None,
    };
    let app = sandboxd::api::router(state.clone());
    let reaper = lease::spawn_reaper(state.clone());
    let refiller = sandboxd::pool::spawn_refiller(state.clone());

    let served = serve(&cfg, app).await;
    if let Some(task) = metrics {
        task.abort();
    }

    // Graceful shutdown: destroy what this process still owns. After a crash, the next
    // start's reconciliation does it instead (ADR 0011).
    reaper.abort();
    refiller.abort();
    // Always drain: a pool refill still creating holds a reservation but no table entry yet,
    // and its container must not outlive this process.
    let done = lease::drain(&state, Duration::from_secs(10)).await;
    let left = state.registry.stats().used;
    if done > 0 || left > 0 {
        tracing::info!(
            destroyed = done,
            left,
            "shutdown: destroyed live sandboxes and pool entries"
        );
    }
    served
}

async fn spawn_metrics(
    addr: std::net::SocketAddr,
    state: Arc<AppState>,
) -> Result<tokio::task::JoinHandle<()>, String> {
    let listener = tokio::net::TcpListener::bind(addr)
        .await
        .map_err(|e| format!("bind metrics {addr}: {e}"))?;
    tracing::info!(%addr, "metrics listening (loopback, no auth)");
    let app = sandboxd::api::metrics_router(state);
    Ok(tokio::spawn(async move {
        if let Err(e) = axum::serve(listener, app).await {
            tracing::error!(error = %e, "metrics server stopped");
        }
    }))
}

async fn serve(cfg: &Config, app: axum::Router) -> Result<(), String> {
    match &cfg.listen {
        Listen::Unix(path) => {
            if let Some(dir) = path.parent() {
                secure_socket_dir(dir)?;
            }
            // Remove a stale socket from a previous run, but never a regular file, and never
            // one something is still listening on.
            if let Ok(meta) = std::fs::symlink_metadata(path) {
                if !meta.file_type().is_socket() {
                    return Err(format!("{path:?} exists and is not a socket"));
                }
                if std::os::unix::net::UnixStream::connect(path).is_ok() {
                    return Err(format!("{path:?} is in use by another process"));
                }
                std::fs::remove_file(path).map_err(|e| format!("remove stale {path:?}: {e}"))?;
            }
            let listener =
                tokio::net::UnixListener::bind(path).map_err(|e| format!("bind {path:?}: {e}"))?;
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))
                .map_err(|e| format!("chmod {path:?}: {e}"))?;
            tracing::info!(socket = %path.display(), version = sandboxd::version(), "sandboxd listening");
            let served = axum::serve(listener, app)
                .with_graceful_shutdown(shutdown())
                .await;
            let _ = std::fs::remove_file(path);
            served.map_err(|e| format!("server: {e}"))
        }
        Listen::Tcp(addr) => {
            let listener = tokio::net::TcpListener::bind(addr)
                .await
                .map_err(|e| format!("bind {addr}: {e}"))?;
            tracing::info!(%addr, version = sandboxd::version(), "sandboxd listening (bearer auth)");
            axum::serve(listener, app)
                .with_graceful_shutdown(shutdown())
                .await
                .map_err(|e| format!("server: {e}"))
        }
    }
}

/// Take the exclusive per-instance lock, or fail if another daemon holds it. Uses std's
/// `flock`-based `File::try_lock`; no new dependency.
fn lock_instance(cfg: &Config) -> Result<std::fs::File, String> {
    secure_socket_dir(&cfg.lock_dir)?;
    let path = cfg.lock_dir.join(format!("instance-{}.lock", cfg.instance));
    let file = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(&path)
        .map_err(|e| format!("open {path:?}: {e}"))?;
    match file.try_lock() {
        Ok(()) => Ok(file),
        Err(std::fs::TryLockError::WouldBlock) => Err(format!(
            "another sandboxd is running with instance {:?} on this host ({path:?} is locked)",
            cfg.instance
        )),
        Err(std::fs::TryLockError::Error(e)) => Err(format!("lock {path:?}: {e}")),
    }
}

/// Create the socket's directory as 0700, or accept an existing one only if no other user
/// can write to it. Otherwise another local user could swap the socket for their own and
/// receive (and forge) the orchestrator's sandbox traffic.
fn secure_socket_dir(dir: &std::path::Path) -> Result<(), String> {
    use std::os::unix::fs::DirBuilderExt;
    match std::fs::DirBuilder::new().mode(0o700).create(dir) {
        Ok(()) => return Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {}
        Err(e) => {
            // Parent missing: create parents normally, then the final directory as 0700.
            if let Some(parent) = dir.parent() {
                std::fs::create_dir_all(parent).map_err(|e| format!("create {parent:?}: {e}"))?;
            }
            return std::fs::DirBuilder::new()
                .mode(0o700)
                .create(dir)
                .map_err(|e2| format!("create {dir:?}: {e}; {e2}"));
        }
    }
    let meta = std::fs::symlink_metadata(dir).map_err(|e| format!("stat {dir:?}: {e}"))?;
    if !meta.is_dir() {
        return Err(format!(
            "{dir:?} exists and is not a directory (symlinks refused)"
        ));
    }
    if meta.permissions().mode() & 0o022 != 0 {
        return Err(format!(
            "{dir:?} is writable by group or others (mode {:o}); refusing to put the socket there",
            meta.permissions().mode() & 0o777
        ));
    }
    Ok(())
}

async fn shutdown() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    let term = async {
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(mut s) => {
                s.recv().await;
            }
            Err(_) => std::future::pending::<()>().await,
        }
    };
    tokio::select! {
        _ = ctrl_c => {},
        _ = term => {},
    }
    tracing::info!("shutting down");
}
