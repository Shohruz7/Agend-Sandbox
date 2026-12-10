//! Warm pools against real Docker, under both runtimes (SPEC §6.4, ADR 0011 M3 amendment).
//! The hardening read-back on a pool hit is in `lifecycle.rs`.

mod common;

use std::sync::atomic::Ordering;

use axum::http::StatusCode;
use sandboxd::config::Config;
use serde_json::{json, Value};

fn pooled(spec: &str) -> Config {
    Config {
        pools: vec![format!("image={},{spec}", common::image())],
        ..common::test_config()
    }
}

async fn create(h: &common::Harness, body: Value) -> Value {
    let (s, v) = h.create_raw(body, None).await;
    assert_eq!(s, StatusCode::CREATED, "{v}");
    v
}

fn id(v: &Value) -> String {
    v["id"].as_str().expect("id").to_string()
}

async fn paused(h: &common::Harness, id: &str) -> bool {
    h.docker
        .inspect_container(id, None)
        .await
        .expect("inspect")
        .state
        .and_then(|s| s.paused)
        .unwrap_or(false)
}

#[tokio::test]
async fn refills_to_target_with_paused_entries_and_a_hit_runs_commands() {
    let Some(h) = docker_or_skip!(pooled("target=2,max=2")) else {
        return;
    };
    h.fill_pools().await;
    let idle = h.remaining_in_instance().await;
    assert_eq!(idle.len(), 2, "exactly target, never more");
    for e in &idle {
        assert!(paused(&h, e).await, "idle entry {e} is not paused");
    }

    let v = create(&h, json!({"image": common::image()})).await;
    assert_eq!(v["source"], "pool", "{v}");
    let sb = id(&v);
    assert!(!paused(&h, &sb).await);
    assert_eq!(h.run(&sb, &["echo", "hi"]).await["stdout"], "hi\n");
    assert_eq!(
        h.renew(&sb, 60).await.0,
        StatusCode::OK,
        "a claimed entry has a lease"
    );

    let p = &h.state.pools.stats(&h.state)[0];
    assert_eq!((p.hits, p.misses, p.ready), (1, 0, 1));
    h.fill_pools().await;
    assert_eq!(
        h.remaining_in_instance().await.len(),
        3,
        "2 idle + 1 claimed"
    );

    assert_eq!(h.destroy(&sb).await, StatusCode::NO_CONTENT);
    // Destroying paused entries must be quick: Docker can't kill a paused gVisor sandbox
    // (10 s, then an error) unless it's thawed first.
    let t0 = std::time::Instant::now();
    h.shutdown_and_assert_clean().await;
    assert!(
        t0.elapsed() < std::time::Duration::from_secs(5),
        "destroying 2 idle pool entries took {:?}",
        t0.elapsed()
    );
}

#[tokio::test]
async fn a_claimed_sandbox_shares_nothing_with_the_next_one() {
    let Some(h) = docker_or_skip!(pooled("target=1,max=1")) else {
        return;
    };
    h.fill_pools().await;
    let a = id(&create(&h, json!({"image": common::image()})).await);
    h.run(
        &a,
        &[
            "sh",
            "-c",
            "echo s > /workspace/secret && echo s > /tmp/secret && sleep 300 &",
        ],
    )
    .await;
    assert_eq!(h.destroy(&a).await, StatusCode::NO_CONTENT);

    h.fill_pools().await;
    let v = create(&h, json!({"image": common::image()})).await;
    assert_eq!(v["source"], "pool");
    let b = id(&v);
    assert_ne!(a, b, "a claimed entry never returns to the pool");
    let out = h
        .run(
            &b,
            &[
                "sh",
                "-c",
                "ls -A /workspace; cat /tmp/secret 2>/dev/null; ps -eo args | grep -c '[s]leep 300'",
            ],
        )
        .await;
    assert_eq!(out["stdout"], "0\n", "state leaked between claims: {out}");
    assert_eq!(h.destroy(&b).await, StatusCode::NO_CONTENT);
    h.shutdown_and_assert_clean().await;
}

#[tokio::test]
async fn two_concurrent_claims_never_get_the_same_entry() {
    let Some(h) = docker_or_skip!(pooled("target=2,max=2")) else {
        return;
    };
    h.fill_pools().await;
    let body = json!({"image": common::image()});
    let (x, y) = tokio::join!(create(&h, body.clone()), create(&h, body));
    assert_eq!(
        (x["source"].as_str(), y["source"].as_str()),
        (Some("pool"), Some("pool"))
    );
    assert_ne!(id(&x), id(&y));
    for v in [&x, &y] {
        assert_eq!(h.run(&id(v), &["true"]).await["exit_code"], 0);
        assert_eq!(h.destroy(&id(v)).await, StatusCode::NO_CONTENT);
    }
    h.shutdown_and_assert_clean().await;
}

#[tokio::test]
async fn a_broken_entry_falls_through_to_a_working_sandbox() {
    let Some(h) = docker_or_skip!(pooled("target=1,max=1")) else {
        return;
    };
    h.fill_pools().await;
    let entry = h.remaining_in_instance().await.pop().expect("entry");
    // Break it behind sandboxd's back. (A paused gVisor sandbox can't be killed: thaw it
    // first, as sandboxd's own remove does.)
    let _ = h.docker.unpause_container(&entry).await;
    let opts = bollard::query_parameters::RemoveContainerOptionsBuilder::default()
        .force(true)
        .build();
    h.docker
        .remove_container(&entry, Some(opts))
        .await
        .expect("rm");

    let v = create(&h, json!({"image": common::image()})).await;
    assert_eq!(v["source"], "cold", "{v}");
    let sb = id(&v);
    assert_eq!(h.run(&sb, &["true"]).await["exit_code"], 0);
    let p = &h.state.pools.stats(&h.state)[0];
    assert_eq!((p.broken, p.misses), (1, 1));
    assert_eq!(h.destroy(&sb).await, StatusCode::NO_CONTENT);
    h.shutdown_and_assert_clean().await;
}

#[tokio::test]
async fn at_capacity_a_cold_create_evicts_an_idle_entry() {
    let cfg = Config {
        capacity_sandboxes: 2,
        ..pooled("target=2,max=2")
    };
    let Some(h) = docker_or_skip!(cfg) else {
        return;
    };
    h.fill_pools().await;
    // Different limits: not the pool's, so it needs a slot of its own.
    let v = create(
        &h,
        json!({"image": common::image(), "limits": {"mem_mb": 256}}),
    )
    .await;
    assert_eq!(v["source"], "cold");
    let sb = id(&v);
    assert_eq!(h.state.registry.stats().used, 2, "never over capacity");
    assert_eq!(h.state.registry.stats().pooled, 1, "one idle entry evicted");
    assert_eq!(h.remaining_in_instance().await.len(), 2);
    assert_eq!(h.destroy(&sb).await, StatusCode::NO_CONTENT);
    h.shutdown_and_assert_clean().await;
}

#[tokio::test]
async fn reconciliation_removes_a_crashed_daemons_pool_entries() {
    let cfg = pooled("target=2,max=2");
    let Some(crashed) = docker_or_skip!(cfg.clone()) else {
        return;
    };
    crashed.fill_pools().await;
    assert_eq!(crashed.remaining_in_instance().await.len(), 2);
    // Restart with the same instance: the leftover entries are orphans.
    let Some(restarted) = docker_or_skip!(cfg) else {
        return;
    };
    assert!(restarted.remaining_in_instance().await.is_empty());
    assert_eq!(restarted.state.reaped_orphan.load(Ordering::Relaxed), 2);
    restarted.shutdown_and_assert_clean().await;
}
