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

    // Gone from Docker within ttl + one reaper interval (+ the destroy itself).
    let bound = Duration::from_secs(2) + Duration::from_millis(200) + DESTROY_SLACK;
    while !h.remaining().await.is_empty() {
        assert!(t0.elapsed() < bound, "not reaped after {:?}", t0.elapsed());
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    assert!(
        t0.elapsed() >= Duration::from_millis(1900),
        "reaped before its lease ended: {:?}",
        t0.elapsed()
    );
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
