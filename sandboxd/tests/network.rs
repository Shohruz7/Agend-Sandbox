//! Sandboxes have no network (ADR 0002, SPEC §4.5).

mod common;

use axum::http::StatusCode;
use serde_json::json;

#[tokio::test]
async fn no_outbound_tcp_or_dns() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    let tcp = "import socket; socket.create_connection(('1.1.1.1', 80), timeout=3)";
    let v = h.run(&id, &["python3", "-c", tcp]).await;
    assert_ne!(v["exit_code"], 0, "outbound TCP succeeded: {v}");

    let dns = "import socket; socket.getaddrinfo('example.com', 80)";
    let v = h.run(&id, &["python3", "-c", dns]).await;
    assert_ne!(v["exit_code"], 0, "DNS lookup succeeded: {v}");

    let v = h.run(&id, &["getent", "hosts", "example.com"]).await;
    assert_ne!(v["exit_code"], 0, "getent resolved a name: {v}");

    // No IPv4 routes at all (only the header line of /proc/net/route).
    let v = h
        .run(&id, &["sh", "-c", "tail -n +2 /proc/net/route"])
        .await;
    assert_eq!(v["stdout"], "", "sandbox has a route: {v}");

    // Some kernels create placeholder tunnel devices (sit0, gre0, ...) in every network
    // namespace; what matters is that nothing except loopback is up.
    let up = r#"for i in /sys/class/net/*; do n=${i##*/}; [ "$n" = lo ] && continue; [ -d "$i" ] || continue; s=$(cat "$i/operstate"); [ "$s" = down ] || echo "$n=$s"; done"#;
    let v = h.run(&id, &["sh", "-c", up]).await;
    assert_eq!(v["stdout"], "", "non-loopback interface is up: {v}");

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}
