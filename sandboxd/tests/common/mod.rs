//! Shared harness for Docker-backed integration tests.
//!
//! - Skips (with a message) when Docker is unavailable, unless `ASBX_REQUIRE_DOCKER=1` (CI).
//! - Drives the real router in-process (`oneshot`), backed by the real Docker backend.
//! - Tags every sandbox with a per-test label, and `assert_no_leaks` checks that label only,
//!   so tests running in parallel don't see each other's sandboxes.
//! - On drop (including panics) force-removes anything the test left behind.
#![allow(dead_code)]

use std::collections::BTreeMap;
use std::sync::Arc;

use axum::body::Body;
use axum::http::{header, Request, StatusCode};
use axum::Router;
use bollard::query_parameters::{
    CreateImageOptionsBuilder, ListContainersOptionsBuilder, ListVolumesOptionsBuilder,
    RemoveContainerOptionsBuilder, RemoveVolumeOptions,
};
use bollard::Docker;
use bytes::Bytes;
use futures_util::StreamExt;
use sandboxd::backend::docker::{managed_filter, DockerBackend};
use sandboxd::backend::Backend;
use sandboxd::config::{Config, Runtime, Workspace};
use sandboxd::state::AppState;
use serde_json::{json, Value};
use tower::ServiceExt;

/// Runtime for Docker-backed tests: `ASBX_TEST_RUNTIME` (`make test RUNTIME=...`), default
/// runc so plain `cargo test` works on Docker Desktop. sandboxd's own default is runsc.
pub fn test_runtime() -> Runtime {
    match std::env::var("ASBX_TEST_RUNTIME").as_deref() {
        Ok("runsc") => Runtime::Runsc,
        Ok("runc") | Err(_) => Runtime::Runc,
        Ok(other) => panic!("ASBX_TEST_RUNTIME={other:?}: expected runc or runsc"),
    }
}

/// sandboxd's default config with the test runtime and a fresh instance name. Tests that
/// need other settings build on this with struct-update syntax, so every test runs on the
/// selected runtime. The unique instance matters: reconciliation destroys every sandbox of
/// its own instance, so tests must never share one (ADR 0011, M3 amendment).
/// Workspace mode for Docker-backed tests: `ASBX_WORKSPACE` (the Makefile sets it), else
/// sandboxd's default, `volume`.
pub fn test_workspace() -> Workspace {
    match std::env::var("ASBX_WORKSPACE").as_deref() {
        Ok("tmpfs") => Workspace::Tmpfs,
        Ok("volume") | Err(_) => Workspace::Volume,
        Ok(other) => panic!("ASBX_WORKSPACE={other:?}: expected volume or tmpfs"),
    }
}

pub fn test_config() -> Config {
    Config {
        runtime: test_runtime(),
        workspace: test_workspace(),
        instance: unique_instance(),
        ..Config::default()
    }
}

/// A fresh instance name for one test daemon.
pub fn unique_instance() -> String {
    format!("test-{}", uuid::Uuid::new_v4().simple())
}

pub fn image() -> String {
    std::env::var("ASBX_TEST_IMAGE").unwrap_or_else(|_| "python:3.12-slim".into())
}

/// `let Some(h) = docker_or_skip!() else { return };`
#[macro_export]
macro_rules! docker_or_skip {
    () => {
        common::Harness::new(common::test_config()).await
    };
    ($cfg:expr) => {
        common::Harness::new($cfg).await
    };
}

pub struct Harness {
    pub app: Router,
    pub docker: Docker,
    pub test_label: String,
    pub runtime: Runtime,
    pub state: Arc<AppState>,
    /// The reaper runs in every harness, as it does in the daemon.
    reaper: tokio::task::JoinHandle<()>,
}

impl Harness {
    pub async fn new(cfg: Config) -> Option<Self> {
        let cfg = Arc::new(cfg);
        let runtime = cfg.runtime;
        let backend = DockerBackend::connect(cfg.clone());
        let ping = match &backend {
            Ok(b) => b.ping().await,
            Err(e) => Err(e.clone()),
        };
        if let Err(e) = ping {
            if std::env::var("ASBX_REQUIRE_DOCKER").as_deref() == Ok("1") {
                panic!("ASBX_REQUIRE_DOCKER=1 but Docker is unavailable: {e}");
            }
            eprintln!("SKIP: Docker unavailable ({e})");
            return None;
        }
        let backend = backend.ok()?;
        let docker = backend.docker().clone();
        ensure_image(&docker, &image()).await;
        let state = Arc::new(AppState::new(Arc::new(backend), cfg));
        // As in the daemon: reconcile before serving. Each test has its own instance, so
        // this only ever finds what an earlier harness of the same instance left.
        state.ensure_reconciled().await.expect("reconciliation");
        let label = uuid::Uuid::new_v4().simple().to_string();
        Some(Self::from_parts(state, docker, label, runtime))
    }

    /// A harness around an existing daemon state (e.g. one pointed at a broken Docker).
    pub fn from_parts(
        state: Arc<AppState>,
        docker: Docker,
        test_label: String,
        runtime: Runtime,
    ) -> Self {
        Self {
            app: sandboxd::api::router(state.clone()),
            docker,
            test_label,
            runtime,
            reaper: sandboxd::lease::spawn_reaper(state.clone()),
            state,
        }
    }

    pub async fn call(&self, req: Request<Body>) -> (StatusCode, Bytes) {
        let resp = self.app.clone().oneshot(req).await.expect("infallible");
        let status = resp.status();
        let body = axum::body::to_bytes(resp.into_body(), usize::MAX)
            .await
            .expect("body");
        (status, body)
    }

    pub async fn call_json(&self, req: Request<Body>) -> (StatusCode, Value) {
        let (s, b) = self.call(req).await;
        let v = if b.is_empty() {
            Value::Null
        } else {
            serde_json::from_slice(&b).unwrap_or_else(|_| {
                panic!("non-JSON response {s}: {}", String::from_utf8_lossy(&b))
            })
        };
        (s, v)
    }

    /// POST /v1/sandboxes with this test's label added to `body`.
    pub async fn create_raw(&self, mut body: Value, idem_key: Option<&str>) -> (StatusCode, Value) {
        body["labels"]["test"] = json!(self.test_label);
        let mut req =
            Request::post("/v1/sandboxes").header(header::CONTENT_TYPE, "application/json");
        if let Some(k) = idem_key {
            req = req.header("Idempotency-Key", k);
        }
        self.call_json(req.body(Body::from(body.to_string())).expect("req"))
            .await
    }

    /// Create a sandbox with the test image and the given limits; panics on failure.
    pub async fn create(&self, limits: Value) -> String {
        let (s, v) = self
            .create_raw(json!({"image": image(), "limits": limits}), None)
            .await;
        assert_eq!(s, StatusCode::CREATED, "create failed: {v}");
        v["id"].as_str().expect("id").to_string()
    }

    pub async fn exec(&self, id: &str, body: Value) -> (StatusCode, Value) {
        let req = Request::post(format!("/v1/sandboxes/{id}/exec"))
            .header(header::CONTENT_TYPE, "application/json")
            .body(Body::from(body.to_string()))
            .expect("req");
        self.call_json(req).await
    }

    /// Exec that must succeed at the HTTP level; returns the result body.
    pub async fn run(&self, id: &str, cmd: &[&str]) -> Value {
        let (s, v) = self.exec(id, json!({"cmd": cmd, "timeout_s": 30})).await;
        assert_eq!(s, StatusCode::OK, "exec {cmd:?} failed: {v}");
        v
    }

    pub async fn put_file(
        &self,
        id: &str,
        path: &str,
        data: impl Into<Body>,
    ) -> (StatusCode, Bytes) {
        let req = Request::put(format!("/v1/sandboxes/{id}/files?path={}", enc(path)))
            .body(data.into())
            .expect("req");
        self.call(req).await
    }

    pub async fn get_file(&self, id: &str, path: &str) -> (StatusCode, Bytes) {
        let req = Request::get(format!("/v1/sandboxes/{id}/files?path={}", enc(path)))
            .body(Body::empty())
            .expect("req");
        self.call(req).await
    }

    /// POST /v1/sandboxes/{id}/lease with `{ttl_s}`.
    pub async fn renew(&self, id: &str, ttl_s: u64) -> (StatusCode, Value) {
        let req = Request::post(format!("/v1/sandboxes/{id}/lease"))
            .header(header::CONTENT_TYPE, "application/json")
            .body(Body::from(json!({ "ttl_s": ttl_s }).to_string()))
            .expect("req");
        self.call_json(req).await
    }

    pub async fn destroy(&self, id: &str) -> StatusCode {
        let req = Request::delete(format!("/v1/sandboxes/{id}"))
            .body(Body::empty())
            .expect("req");
        self.call(req).await.0
    }

    /// Containers (running or not) with the managed label and this test's label.
    pub async fn remaining(&self) -> Vec<String> {
        list_tagged(&self.docker, &self.test_label).await
    }

    /// Nothing this test created is left: by its label, and (since a pool-claimed sandbox
    /// carries no caller label) by instance, ignoring only idle pool entries in the table.
    pub async fn assert_no_leaks(&self) {
        let left = self.remaining().await;
        assert!(left.is_empty(), "leaked sandboxes: {left:?}");
        let idle = self.state.registry.pooled_ids();
        let left: Vec<String> = list_instance_names(&self.docker, &self.state.cfg.instance)
            .await
            .into_iter()
            .filter(|n| !idle.contains(n))
            .collect();
        assert!(
            left.is_empty(),
            "leaked sandboxes of this instance: {left:?}"
        );
        let left: Vec<String> = self
            .remaining_volumes()
            .await
            .into_iter()
            .filter(|n| !idle.contains(n))
            .collect();
        assert!(left.is_empty(), "leaked workspace volumes: {left:?}");
    }

    /// Every Docker volume of this harness's instance (workspace volumes).
    pub async fn remaining_volumes(&self) -> Vec<String> {
        list_instance_volumes(&self.docker, &self.state.cfg.instance).await
    }

    /// Every container of this harness's instance, pool entries included.
    pub async fn remaining_in_instance(&self) -> Vec<String> {
        list_instance(&self.docker, &self.state.cfg.instance).await
    }

    /// Refill every pool until each holds its target (pool tests).
    pub async fn fill_pools(&self) {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(90);
        loop {
            let stats = self.state.pools.stats(&self.state);
            if stats.iter().all(|p| p.ready >= p.target) {
                return;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "pools not filled: {stats:?}"
            );
            sandboxd::pool::refill_once(&self.state);
            tokio::time::sleep(std::time::Duration::from_millis(200)).await;
        }
    }

    /// Graceful shutdown as in the daemon: destroy everything in the table, then check
    /// that nothing of this instance is left in Docker.
    pub async fn shutdown_and_assert_clean(&self) {
        sandboxd::lease::drain(&self.state, std::time::Duration::from_secs(60)).await;
        let left = self.remaining_in_instance().await;
        assert!(left.is_empty(), "leaked after shutdown: {left:?}");
        let left = self.remaining_volumes().await;
        assert!(left.is_empty(), "volumes leaked after shutdown: {left:?}");
    }
}

impl Drop for Harness {
    fn drop(&mut self) {
        self.reaper.abort();
        // Best-effort cleanup even when the test panicked. Drop can't be async, so use a
        // throwaway runtime on a separate thread.
        let docker = self.docker.clone();
        let label = self.test_label.clone();
        let instance = self.state.cfg.instance.clone();
        // Each test instance has its own snapshot store directory.
        let _ = std::fs::remove_dir_all(self.state.cfg.snapshot_dir());
        let _ = std::thread::spawn(move || {
            let Ok(rt) = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
            else {
                return;
            };
            rt.block_on(async move {
                let mut ids = list_tagged(&docker, &label).await;
                ids.extend(list_instance(&docker, &instance).await);
                for id in ids {
                    // A paused gVisor sandbox can't be killed until it's thawed.
                    let _ = docker.unpause_container(&id).await;
                    let opts = RemoveContainerOptionsBuilder::default().force(true).build();
                    let _ = docker.remove_container(&id, Some(opts)).await;
                }
                for v in list_instance_volumes(&docker, &instance).await {
                    let _ = docker.remove_volume(&v, None::<RemoveVolumeOptions>).await;
                }
            });
        })
        .join();
    }
}

async fn list_tagged(docker: &Docker, label: &str) -> Vec<String> {
    let filters = managed_filter(&BTreeMap::from([("test".to_string(), label.to_string())]));
    let opts = ListContainersOptionsBuilder::default()
        .all(true)
        .filters(&filters)
        .build();
    docker
        .list_containers(Some(opts))
        .await
        .expect("list containers")
        .into_iter()
        .filter_map(|c| c.id)
        .collect()
}

async fn list_instance_volumes(docker: &Docker, instance: &str) -> Vec<String> {
    let filters = std::collections::HashMap::from([(
        "label".to_string(),
        vec![format!("asbx.instance={instance}")],
    )]);
    let opts = ListVolumesOptionsBuilder::default()
        .filters(&filters)
        .build();
    docker
        .list_volumes(Some(opts))
        .await
        .expect("list volumes")
        .volumes
        .unwrap_or_default()
        .into_iter()
        .map(|v| v.name)
        .collect()
}

async fn list_instance(docker: &Docker, instance: &str) -> Vec<String> {
    let filters = std::collections::HashMap::from([(
        "label".to_string(),
        vec![format!("asbx.instance={instance}")],
    )]);
    let opts = ListContainersOptionsBuilder::default()
        .all(true)
        .filters(&filters)
        .build();
    docker
        .list_containers(Some(opts))
        .await
        .expect("list containers")
        .into_iter()
        .filter_map(|c| c.id)
        .collect()
}

async fn list_instance_names(docker: &Docker, instance: &str) -> Vec<String> {
    let filters = std::collections::HashMap::from([(
        "label".to_string(),
        vec![format!("asbx.instance={instance}")],
    )]);
    let opts = ListContainersOptionsBuilder::default()
        .all(true)
        .filters(&filters)
        .build();
    docker
        .list_containers(Some(opts))
        .await
        .expect("list containers")
        .into_iter()
        .flat_map(|c| c.names.unwrap_or_default())
        .map(|n| n.trim_start_matches('/').to_string())
        .collect()
}

async fn ensure_image(docker: &Docker, image: &str) {
    if docker
        .inspect_image(
            image,
            None::<bollard::query_parameters::InspectImageOptions>,
        )
        .await
        .is_ok()
    {
        return;
    }
    eprintln!("pulling test image {image} (one time)");
    let opts = CreateImageOptionsBuilder::default()
        .from_image(image)
        .build();
    let mut stream = docker.create_image(Some(opts), None, None);
    while let Some(item) = stream.next().await {
        item.unwrap_or_else(|e| panic!("pull {image}: {e}"));
    }
}

/// Percent-encode a query value.
pub fn enc(s: &str) -> String {
    s.bytes()
        .map(|b| match b {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                (b as char).to_string()
            }
            _ => format!("%{b:02X}"),
        })
        .collect()
}

pub fn code(body: &Bytes) -> String {
    serde_json::from_slice::<Value>(body)
        .ok()
        .and_then(|v| v["code"].as_str().map(str::to_string))
        .unwrap_or_else(|| format!("<non-JSON: {}>", String::from_utf8_lossy(body)))
}
