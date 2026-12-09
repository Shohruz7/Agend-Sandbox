use std::os::unix::fs::{FileTypeExt, PermissionsExt};
use std::process::ExitCode;
use std::sync::Arc;

use clap::Parser;
use sandboxd::backend::docker::DockerBackend;
use sandboxd::backend::Backend;
use sandboxd::config::{Config, Listen};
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

    let backend = DockerBackend::connect(cfg.clone()).map_err(|e| e.to_string())?;
    match backend.ping().await {
        Ok(()) => tracing::info!("docker reachable"),
        Err(e) => tracing::warn!(error = %e, "docker not reachable yet; /health reports degraded"),
    }
    let state = Arc::new(AppState::new(Arc::new(backend), cfg.clone()));
    let app = sandboxd::api::router(state);

    match &cfg.listen {
        Listen::Unix(path) => {
            if let Some(dir) = path.parent() {
                std::fs::create_dir_all(dir).map_err(|e| format!("create {dir:?}: {e}"))?;
            }
            // Remove a stale socket from a previous run, but never a regular file.
            if let Ok(meta) = std::fs::symlink_metadata(path) {
                if !meta.file_type().is_socket() {
                    return Err(format!("{path:?} exists and is not a socket"));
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
