//! Workspace storage (ADR 0005): a per-sandbox XFS-quota volume (`--workspace volume`) or a
//! tmpfs. The disk cap holds on every way a sandbox is made; in volume mode files in the
//! workspace can be run, are on disk rather than in the sandbox's memory, and the volume
//! goes with the sandbox.

mod common;

use axum::http::StatusCode;
use bollard::models::VolumeCreateRequest;
use sandboxd::config::Workspace;
use serde_json::json;

/// `dd` of 32 MiB into a 16 MiB workspace: refused once the cap is reached.
async fn assert_disk_capped(h: &common::Harness, id: &str) {
    let v = h
        .run(
            id,
            &[
                "sh",
                "-c",
                "dd if=/dev/zero of=/workspace/big bs=1M count=32 2>&1; echo rc=$?; \
                 wc -c < /workspace/big",
            ],
        )
        .await;
    let out = v["stdout"].as_str().expect("stdout");
    assert!(out.contains("No space left on device"), "{out}");
    assert!(!out.contains("rc=0"), "{out}");
    let written: u64 = out
        .lines()
        .last()
        .and_then(|l| l.trim().parse().ok())
        .unwrap_or_else(|| panic!("size: {out}"));
    assert!(written <= 16 * 1024 * 1024, "wrote {written} bytes: {out}");
    assert!(
        written >= 8 * 1024 * 1024,
        "the cap is 16 MiB, not far less: {out}"
    );
}

const SMALL_DISK: &str = r#"{"disk_mb": 16}"#;

fn small_disk() -> serde_json::Value {
    serde_json::from_str(SMALL_DISK).expect("json")
}

#[tokio::test]
async fn the_disk_cap_holds_on_a_cold_create() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(small_disk()).await;
    assert_disk_capped(&h, &id).await;
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn the_disk_cap_holds_on_a_pool_hit() {
    let mut cfg = common::test_config();
    cfg.pools = vec![format!(
        "image={},target=1,max=1,disk_mb=16",
        common::image()
    )];
    let Some(h) = docker_or_skip!(cfg) else {
        return;
    };
    h.fill_pools().await;
    let (s, v) = h
        .create_raw(
            json!({"image": common::image(), "limits": small_disk()}),
            None,
        )
        .await;
    assert_eq!(s, StatusCode::CREATED, "{v}");
    assert_eq!(v["source"], "pool", "{v}");
    let id = v["id"].as_str().expect("id").to_string();
    assert_disk_capped(&h, &id).await;
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.shutdown_and_assert_clean().await;
}

/// Under gVisor the workspace isn't a host filesystem the sandbox can see: the quota must
/// still be enforced through the gofer, and a fresh volume must start with its own quota
/// (Docker loses a quota when a volume name is reused; sandboxd never reuses one).
#[tokio::test]
async fn every_sandbox_gets_its_own_quota() {
    let Some(h) = docker_or_skip!() else { return };
    for _ in 0..3 {
        let id = h.create(small_disk()).await;
        assert_disk_capped(&h, &id).await;
        assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    }
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn workspace_files_can_run_but_tmp_files_cannot() {
    let Some(h) = docker_or_skip!() else { return };
    if h.state.cfg.workspace != Workspace::Volume {
        eprintln!("SKIP: the tmpfs workspace is noexec by design");
        return;
    }
    let id = h.create(json!({})).await;
    let v = h
        .run(
            &id,
            &[
                "sh",
                "-c",
                "for d in /workspace /tmp; do printf '#!/bin/sh\\necho ran\\n' > $d/x.sh; \
                 chmod +x $d/x.sh; $d/x.sh 2>/dev/null || echo \"blocked $d\"; done",
            ],
        )
        .await;
    assert_eq!(v["stdout"], "ran\nblocked /tmp\n", "{v}");
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

/// The open check from ADR 0005: data written to a volume workspace is on disk and doesn't
/// count against the sandbox's memory limit, so a 128 MiB sandbox can hold and read back a
/// 256 MiB file (a tmpfs workspace would have to hold it in memory).
#[tokio::test]
async fn workspace_data_is_not_charged_as_sandbox_memory() {
    let Some(h) = docker_or_skip!() else { return };
    if h.state.cfg.workspace != Workspace::Volume {
        eprintln!("SKIP: the tmpfs workspace is memory by design");
        return;
    }
    // A loop-file XFS (CI) charges writeback to the writer's memory cgroup, so there the
    // test would measure the loop device, not the design (ADR 0005 spike; M3 task, Risks).
    if std::env::var("ASBX_REAL_XFS").as_deref() != Ok("1") {
        eprintln!("SKIP: needs Docker's volumes on a real XFS disk (ASBX_REAL_XFS=1)");
        return;
    }
    let id = h.create(json!({"mem_mb": 128, "disk_mb": 512})).await;
    let (s, v) = h
        .exec(
            &id,
            json!({"cmd": ["sh", "-c",
                "dd if=/dev/urandom of=/workspace/big bs=1M count=256 2>/dev/null && \
                 sync && cat /workspace/big /workspace/big | wc -c"],
                   "timeout_s": 120}),
        )
        .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["killed"], serde_json::Value::Null, "{v}");
    assert_eq!(v["exit_code"], 0, "{v}");
    assert_eq!(v["stdout"], format!("{}\n", 2 * 256 * 1024 * 1024), "{v}");
    let v = h.run(&id, &["echo", "alive"]).await;
    assert_eq!(v["stdout"], "alive\n", "the sandbox survived: {v}");
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn destroy_removes_the_workspace_volume() {
    let Some(h) = docker_or_skip!() else { return };
    if h.state.cfg.workspace != Workspace::Volume {
        eprintln!("SKIP: no volume in tmpfs mode");
        return;
    }
    let id = h.create(json!({})).await;
    assert_eq!(h.remaining_volumes().await, std::slice::from_ref(&id));
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    // DELETE returns before Docker confirms (a detached destroy): wait for the table.
    for _ in 0..100 {
        if h.state.registry.stats().used == 0 {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(50)).await;
    }
    assert!(h.remaining_volumes().await.is_empty());
    h.assert_no_leaks().await;
}

/// A crash can leave a sandbox, a workspace volume without its sandbox (crash between the
/// volume and the container), or a quota-check volume. Reconciliation removes all three,
/// and never a volume that only copied our labels.
#[tokio::test]
async fn reconciliation_removes_leftover_volumes() {
    let Some(a) = docker_or_skip!() else { return };
    if a.state.cfg.workspace != Workspace::Volume {
        eprintln!("SKIP: no volume in tmpfs mode");
        return;
    }
    let instance = a.state.cfg.instance.clone();
    let id = a.create(json!({})).await;
    let labels = std::collections::HashMap::from([
        ("asbx.managed".to_string(), "true".to_string()),
        ("asbx.instance".to_string(), instance.clone()),
    ]);
    let orphan = format!("asbx-{}", uuid::Uuid::new_v4().simple());
    let orphan2 = format!("asbx-{}", uuid::Uuid::new_v4().simple());
    let check = format!("asbx-quota-check-{}", uuid::Uuid::new_v4().simple());
    let bystander = format!("not-ours-{}", uuid::Uuid::new_v4().simple());
    for name in [&orphan, &orphan2, &check, &bystander] {
        a.docker
            .create_volume(VolumeCreateRequest {
                name: Some(name.clone()),
                labels: Some(labels.clone()),
                ..Default::default()
            })
            .await
            .expect("create volume");
    }
    // A crash mid-create also leaves a never-started helper holding its volume.
    a.docker
        .create_container(
            Some(
                bollard::query_parameters::CreateContainerOptionsBuilder::default()
                    .name(&format!("{orphan2}-init"))
                    .build(),
            ),
            bollard::models::ContainerCreateBody {
                image: Some(common::image()),
                labels: Some(labels.clone()),
                host_config: Some(bollard::models::HostConfig {
                    network_mode: Some("none".into()),
                    mounts: Some(vec![bollard::models::Mount {
                        target: Some("/v".into()),
                        source: Some(orphan2.clone()),
                        typ: Some(bollard::models::MountType::VOLUME),
                        ..Default::default()
                    }]),
                    ..Default::default()
                }),
                ..Default::default()
            },
        )
        .await
        .expect("create helper");
    // "Crash": a second daemon of the same instance starts and reconciles.
    let mut cfg = common::test_config();
    cfg.instance = instance;
    let Some(b) = docker_or_skip!(cfg) else {
        return;
    };
    let left = b.remaining_volumes().await;
    assert_eq!(
        left,
        std::slice::from_ref(&bystander),
        "only the hand-made volume survives"
    );
    assert!(b.remaining_in_instance().await.is_empty(), "{id} removed");
    b.docker
        .remove_volume(
            &bystander,
            None::<bollard::query_parameters::RemoveVolumeOptions>,
        )
        .await
        .expect("remove bystander");
    drop(a);
}

/// A failed create whose cleanup also failed is retried by the reaper, not left until the
/// next startup: plant what such a create leaves (a volume pinned by its helper) and queue it.
#[tokio::test]
async fn the_reaper_removes_what_a_failed_create_left() {
    let Some(h) = docker_or_skip!() else { return };
    if h.state.cfg.workspace != Workspace::Volume {
        eprintln!("SKIP: no volume in tmpfs mode");
        return;
    }
    let id = format!("asbx-{}", uuid::Uuid::new_v4().simple());
    let labels = std::collections::HashMap::from([
        ("asbx.managed".to_string(), "true".to_string()),
        ("asbx.instance".to_string(), h.state.cfg.instance.clone()),
    ]);
    h.docker
        .create_volume(VolumeCreateRequest {
            name: Some(id.clone()),
            labels: Some(labels.clone()),
            ..Default::default()
        })
        .await
        .expect("volume");
    h.docker
        .create_container(
            Some(
                bollard::query_parameters::CreateContainerOptionsBuilder::default()
                    .name(&format!("{id}-init"))
                    .build(),
            ),
            bollard::models::ContainerCreateBody {
                image: Some(common::image()),
                labels: Some(labels),
                host_config: Some(bollard::models::HostConfig {
                    network_mode: Some("none".into()),
                    mounts: Some(vec![bollard::models::Mount {
                        target: Some("/v".into()),
                        source: Some(id.clone()),
                        typ: Some(bollard::models::MountType::VOLUME),
                        ..Default::default()
                    }]),
                    ..Default::default()
                }),
                ..Default::default()
            },
        )
        .await
        .expect("helper");
    // The daemon's own backend has the queue; a second client on the same config shares
    // nothing, so drive the retry through a backend we hold.
    let backend =
        sandboxd::backend::docker::DockerBackend::connect(h.state.cfg.clone()).expect("connect");
    backend.defer_cleanup(&id);
    use sandboxd::backend::Backend;
    backend.retry_cleanup().await.expect("retry");
    assert!(h.remaining_volumes().await.is_empty(), "volume removed");
    assert!(h.remaining_in_instance().await.is_empty(), "helper removed");
    h.assert_no_leaks().await;
}

/// Without XFS quotas (Docker Desktop), volume mode refuses to create anything, with an
/// error that says how to fix it. Runs where the Makefile chose tmpfs for lack of quotas.
#[tokio::test]
async fn volume_mode_refuses_a_docker_without_quotas() {
    if std::env::var("ASBX_WORKSPACE").as_deref() != Ok("tmpfs") {
        eprintln!("SKIP: this Docker has XFS quotas (ASBX_WORKSPACE != tmpfs)");
        return;
    }
    let mut cfg = common::test_config();
    cfg.workspace = Workspace::Volume;
    let Some(h) = docker_or_skip!(cfg) else {
        return;
    };
    let (s, v) = h.create_raw(json!({"image": common::image()}), None).await;
    assert_eq!(s, StatusCode::BAD_GATEWAY, "{v}");
    let msg = v["message"].as_str().unwrap_or_default();
    assert!(
        msg.contains("prjquota") && msg.contains("--workspace tmpfs"),
        "{v}"
    );
    assert!(
        h.remaining_volumes().await.is_empty(),
        "the check cleans up"
    );
    h.assert_no_leaks().await;
}
