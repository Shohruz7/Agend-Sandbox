//! `/metrics` against the real backend: a real timeout and snapshot reach the counters.

mod common;

use axum::body::Body;
use axum::http::{header, Request, StatusCode};
use serde_json::json;

#[tokio::test]
async fn real_events_reach_metrics() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
    let (s, v) = h
        .exec(&id, json!({"cmd": ["sleep", "30"], "timeout_s": 1}))
        .await;
    assert_eq!(
        (s, &v["killed"]),
        (StatusCode::OK, &json!("timeout")),
        "{v}"
    );
    let req = Request::post(format!("/v1/sandboxes/{id}/snapshot"))
        .header(header::CONTENT_TYPE, "application/json")
        .body(Body::empty())
        .expect("req");
    assert_eq!(h.call(req).await.0, StatusCode::CREATED);

    let req = Request::get("/metrics").body(Body::empty()).expect("req");
    let (s, body) = h.call(req).await;
    assert_eq!(s, StatusCode::OK);
    let text = String::from_utf8_lossy(&body);
    for line in [
        "asbx_exec_killed_total{reason=\"timeout\"} 1",
        "asbx_active_sandboxes 1",
    ] {
        assert!(text.lines().any(|l| l == line), "no {line:?} in:\n{text}");
    }
    assert!(
        !text.lines().any(|l| l == "asbx_snapshot_bytes 0"),
        "{text}"
    );
    assert!(!text.contains(&id), "a sandbox id in a label:\n{text}");

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}
