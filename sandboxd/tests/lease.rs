//! Leases, the reaper and capacity against real Docker (SPEC §6.5, ADR 0011).

mod common;

use std::time::{Duration, Instant};

use axum::http::StatusCode;
use serde_json::json;
use std::sync::atomic::Ordering;

/// A fast reaper, so lease tests take seconds.
fn fast_reaper() -> sandboxd::config::Config {
    sandboxd::config::Config {
        reaper_interval_ms: 200,
        ..common::test_config()
    }
}

/// Destroying a container takes longer under gVisor; leave room for it, nothing more.
const DESTROY_SLACK: Duration = Duration::from_secs(3);

/// Scheduling slack on a loaded CI runner, well under one reaper interval.
const SCHED_SLACK: Duration = Duration::from_millis(150);

#[tokio::test]
async fn unrenewed_sandbox_is_reaped_within_ttl_plus_one_interval() {
    let Some(h) = docker_or_skip!(fast_reaper()) else {
        return;
    };
    let (s, v) = h
        .create_raw(json!({"image": common::image(), "ttl_s": 2}), None)
        .await;
    assert_eq!(s, StatusCode::CREATED, "{v}");
    let id = v["id"].as_str().expect("id").to_string();
    let t0 = Instant::now();
    assert_eq!(h.run(&id, &["true"]).await["exit_code"], 0);

    // The acceptance criterion: the reaper takes it within ttl + one interval (plus a little
    // scheduling slack). Timed on the reaper's decision, not on Docker's removal.
    let reap_bound = Duration::from_secs(2) + Duration::from_millis(200) + SCHED_SLACK;
    while h.state.registry.stats().live > 0 {
        assert!(
            t0.elapsed() < reap_bound,
            "not reaped after {:?}",
            t0.elapsed()
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    let reaped_at = t0.elapsed();
    assert!(
        reaped_at >= Duration::from_millis(1900),
        "reaped before its lease ended: {reaped_at:?}"
    );
    // Then gone from Docker once the destroy itself finishes.
    while !h.remaining().await.is_empty() {
        assert!(
            t0.elapsed() < reaped_at + DESTROY_SLACK,
            "container still there {:?} after the reaper took it",
            t0.elapsed() - reaped_at
        );
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    let (s, _) = h.exec(&id, json!({"cmd": ["true"]})).await;
    assert_eq!(s, StatusCode::NOT_FOUND);
    assert_eq!(h.renew(&id, 10).await.0, StatusCode::NOT_FOUND);
    assert_eq!(h.state.reaped_lease.load(Ordering::Relaxed), 1);
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT, "idempotent");
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn renewed_sandbox_outlives_several_ttls() {
    let Some(h) = docker_or_skip!(fast_reaper()) else {
        return;
    };
    let (_, v) = h
        .create_raw(json!({"image": common::image(), "ttl_s": 2}), None)
        .await;
    let id = v["id"].as_str().expect("id").to_string();
    h.put_file(&id, "keep.txt", "still here").await;
    let t0 = Instant::now();
    while t0.elapsed() < Duration::from_secs(7) {
        let (s, v) = h.renew(&id, 2).await;
        assert_eq!(
            s,
            StatusCode::OK,
            "renew failed after {:?}: {v}",
            t0.elapsed()
        );
        assert_eq!(v["ttl_s"], 2);
        tokio::time::sleep(Duration::from_millis(700)).await;
    }
    let (s, body) = h.get_file(&id, "keep.txt").await;
    assert_eq!((s, &body[..]), (StatusCode::OK, &b"still here"[..]));
    assert_eq!(h.state.reaped_lease.load(Ordering::Relaxed), 0);
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn reaping_during_an_exec_ends_the_exec_cleanly() {
    let Some(h) = docker_or_skip!(fast_reaper()) else {
        return;
    };
    let (_, v) = h
        .create_raw(json!({"image": common::image(), "ttl_s": 2}), None)
        .await;
    let id = v["id"].as_str().expect("id").to_string();
    let t0 = Instant::now();
    let (s, v) = h
        .exec(&id, json!({"cmd": ["sleep", "30"], "timeout_s": 60}))
        .await;
    assert!(
        t0.elapsed() < Duration::from_secs(2) + DESTROY_SLACK + Duration::from_secs(1),
        "exec outlived its reaped sandbox: {:?}",
        t0.elapsed()
    );
    assert_eq!(s, StatusCode::BAD_GATEWAY, "{v}");
    assert_eq!(v["code"], "backend_error");
    assert!(
        v["message"]
            .as_str()
            .unwrap_or("")
            .contains("destroyed while"),
        "{v}"
    );
    assert_eq!(
        h.exec(&id, json!({"cmd": ["true"]})).await.0,
        StatusCode::NOT_FOUND
    );
    // The exec ends as soon as its process is killed; the reaper's removal of the
    // container finishes a moment later. Wait for the reaper to report it, then check.
    while h.state.reaped_lease.load(Ordering::Relaxed) == 0 {
        assert!(
            t0.elapsed() < Duration::from_secs(10),
            "reaper never finished"
        );
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn capacity_refuses_then_frees_on_destroy() {
    let cfg = sandboxd::config::Config {
        capacity_sandboxes: 1,
        ..common::test_config()
    };
    let Some(h) = docker_or_skip!(cfg) else {
        return;
    };
    let a = h.create(json!({})).await;
    let (s, v) = h.create_raw(json!({"image": common::image()}), None).await;
    assert_eq!(
        (s, v["code"].as_str()),
        (StatusCode::SERVICE_UNAVAILABLE, Some("capacity")),
        "{v}"
    );
    assert_eq!(
        h.remaining().await.len(),
        1,
        "no container for a refused create"
    );
    assert_eq!(h.destroy(&a).await, StatusCode::NO_CONTENT);
    let b = h.create(json!({})).await;
    assert_eq!(h.run(&b, &["true"]).await["exit_code"], 0);
    assert_eq!(h.destroy(&b).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn restart_reconciles_its_own_instance_only() {
    let instance = common::unique_instance();
    let mine = sandboxd::config::Config {
        instance: instance.clone(),
        ..common::test_config()
    };
    // The "crashed" daemon: it leaves a sandbox behind and never destroys it.
    let Some(crashed) = docker_or_skip!(mine.clone()) else {
        return;
    };
    let orphan = crashed.create(json!({})).await;
    // A daemon of another instance on the same Docker.
    let Some(other) = docker_or_skip!(common::test_config()) else {
        return;
    };
    let neighbour = other.create(json!({})).await;

    // Restart: a new daemon with the crashed one's instance reconciles before serving.
    let Some(restarted) = docker_or_skip!(mine) else {
        return;
    };
    assert!(
        crashed.remaining().await.is_empty(),
        "orphan {orphan} survived reconciliation"
    );
    assert_eq!(restarted.state.reaped_orphan.load(Ordering::Relaxed), 1);
    assert_eq!(
        other.remaining().await.len(),
        1,
        "another instance's sandbox was touched"
    );
    assert_eq!(other.run(&neighbour, &["true"]).await["exit_code"], 0);

    let (_, health) = restarted
        .call_json(
            axum::http::Request::get("/health")
                .body(axum::body::Body::empty())
                .expect("req"),
        )
        .await;
    assert_eq!(health["reconciled"], true);
    assert_eq!(health["reaped"]["orphan"], 1);
    assert_eq!(health["instance"], instance.as_str());

    // The restarted daemon doesn't know the orphan's id: it's not_found, never touched.
    assert_eq!(
        restarted.exec(&orphan, json!({"cmd": ["true"]})).await.0,
        StatusCode::NOT_FOUND
    );
    assert_eq!(other.destroy(&neighbour).await, StatusCode::NO_CONTENT);
    other.assert_no_leaks().await;
    crashed.assert_no_leaks().await;
}

#[tokio::test]
async fn reconciliation_skips_containers_sandboxd_did_not_name() {
    use bollard::models::ContainerCreateBody;
    use bollard::query_parameters::{CreateContainerOptionsBuilder, RemoveContainerOptionsBuilder};
    let cfg = common::test_config();
    let Some(h) = docker_or_skip!(cfg.clone()) else {
        return;
    };
    // Someone copied our labels onto a container of their own.
    let name = format!("not-a-sandbox-{}", uuid::Uuid::new_v4().simple());
    let labels = std::collections::HashMap::from([
        ("asbx.managed".to_string(), "true".to_string()),
        ("asbx.instance".to_string(), cfg.instance.clone()),
    ]);
    let body = ContainerCreateBody {
        image: Some(common::image()),
        cmd: Some(vec!["true".into()]),
        labels: Some(labels),
        ..Default::default()
    };
    h.docker
        .create_container(
            Some(CreateContainerOptionsBuilder::default().name(&name).build()),
            body,
        )
        .await
        .expect("create foreign container");

    let Some(restarted) = docker_or_skip!(cfg) else {
        return;
    };
    let still_there = h.docker.inspect_container(&name, None).await.is_ok();
    let _ = h
        .docker
        .remove_container(
            &name,
            Some(RemoveContainerOptionsBuilder::default().force(true).build()),
        )
        .await;
    assert!(
        still_there,
        "reconciliation removed a container it didn't create"
    );
    assert_eq!(restarted.state.reaped_orphan.load(Ordering::Relaxed), 0);
}
