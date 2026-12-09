//! Sandboxes have no network (ADR 0010, SPEC §4.5).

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

    // Interfaces from /proc/net/dev, which both runtimes provide (gVisor has no
    // /sys/class/net). Loopback must be listed, so the check can't pass by reading nothing.
    // Some kernels add placeholder tunnel devices (sit0, gre0, ...) to every namespace:
    // those are allowed only if /sys/class/net shows them down. Anything else fails.
    let ifaces = r#"tail -n +3 /proc/net/dev | while IFS=: read -r n _; do n=$(echo $n); echo "if=$n"; [ "$n" = lo ] && continue; s=$(cat "/sys/class/net/$n/operstate" 2>/dev/null || echo unknown); [ "$s" = down ] || echo "UP:$n=$s"; done"#;
    let v = h.run(&id, &["sh", "-c", ifaces]).await;
    let out = v["stdout"].as_str().expect("stdout");
    assert!(
        out.lines().any(|l| l == "if=lo"),
        "loopback not listed: {v}"
    );
    assert!(!out.contains("UP:"), "non-loopback interface is up: {v}");

    // Loopback works (ADR 0010: loopback only), so test suites can run local servers.
    let lo = "import socket; s = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(); \
              c = socket.create_connection(s.getsockname(), timeout=3); print('loopback ok')";
    let v = h.run(&id, &["python3", "-c", lo]).await;
    assert_eq!(v["stdout"], "loopback ok\n", "{v}");

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}
