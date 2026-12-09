//! File API against real Docker: confinement, symlinks, sizes, binary data.

mod common;

use axum::http::StatusCode;
use common::code;
use sandboxd::config::Config;
use serde_json::json;

#[tokio::test]
async fn rejects_dotdot_absolute_and_symlink_escape() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    for path in ["../etc/passwd", "/etc/passwd", "a/../../etc/passwd"] {
        let (s, b) = h.get_file(&id, path).await;
        assert_eq!(
            (s, code(&b)),
            (StatusCode::BAD_REQUEST, "invalid_path".into()),
            "GET {path}"
        );
        let (s, b) = h.put_file(&id, path, "x").await;
        assert_eq!(
            (s, code(&b)),
            (StatusCode::BAD_REQUEST, "invalid_path".into()),
            "PUT {path}"
        );
    }

    // Symlinks created inside the sandbox that point outside the workspace.
    h.run(&id, &["ln", "-s", "/etc/passwd", "/workspace/evil"])
        .await;
    h.run(&id, &["ln", "-s", "/etc", "/workspace/etcdir"]).await;
    h.run(&id, &["ln", "-s", "/tmp", "/workspace/tmpdir"]).await;
    for path in ["evil", "etcdir/passwd", "etcdir/new.txt", "tmpdir/x"] {
        let (s, b) = h.get_file(&id, path).await;
        assert_eq!(
            (s, code(&b)),
            (StatusCode::BAD_REQUEST, "invalid_path".into()),
            "GET {path}"
        );
        let (s, b) = h.put_file(&id, path, "x").await;
        assert_eq!(
            (s, code(&b)),
            (StatusCode::BAD_REQUEST, "invalid_path".into()),
            "PUT {path}"
        );
    }
    let v = h.run(&id, &["ls", "/tmp"]).await;
    assert!(
        !v["stdout"].as_str().unwrap_or("").contains('x'),
        "write escaped via symlink"
    );

    // Symlinks that stay inside the workspace are fine.
    h.put_file(&id, "real.txt", "inside").await;
    h.run(&id, &["ln", "-s", "real.txt", "/workspace/link"])
        .await;
    let (s, b) = h.get_file(&id, "link").await;
    assert_eq!((s, &b[..]), (StatusCode::OK, &b"inside"[..]));

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn missing_files_and_directories() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    let (s, b) = h.get_file(&id, "nope.txt").await;
    assert_eq!((s, code(&b)), (StatusCode::NOT_FOUND, "not_found".into()));

    h.run(&id, &["mkdir", "dir"]).await;
    let (s, b) = h.get_file(&id, "dir").await;
    assert_eq!(
        (s, code(&b)),
        (StatusCode::BAD_REQUEST, "invalid_path".into())
    );
    let (s, b) = h.put_file(&id, "dir", "x").await;
    assert_eq!(
        (s, code(&b)),
        (StatusCode::BAD_REQUEST, "invalid_path".into())
    );

    // A FIFO is refused immediately instead of blocking the write.
    h.run(&id, &["mkfifo", "pipe"]).await;
    let t0 = std::time::Instant::now();
    let (s, b) = h.put_file(&id, "pipe", "x").await;
    assert_eq!(
        (s, code(&b)),
        (StatusCode::BAD_REQUEST, "invalid_path".into())
    );
    assert!(t0.elapsed() < std::time::Duration::from_secs(5));

    // Parent is a file, so parents can't be created.
    h.put_file(&id, "plain", "x").await;
    let (s, b) = h.put_file(&id, "plain/child.txt", "x").await;
    assert_eq!(
        (s, code(&b)),
        (StatusCode::BAD_REQUEST, "invalid_path".into())
    );

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn binary_round_trip_and_overwrite() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    let data: Vec<u8> = (0..=255u8).cycle().take(300_000).collect();
    let (s, _) = h.put_file(&id, "deep/nested/bin.dat", data.clone()).await;
    assert_eq!(s, StatusCode::NO_CONTENT);
    let (s, b) = h.get_file(&id, "deep/nested/bin.dat").await;
    assert_eq!(s, StatusCode::OK);
    assert_eq!(&b[..], &data[..]);

    h.put_file(&id, "deep/nested/bin.dat", "short").await;
    let (_, b) = h.get_file(&id, "deep/nested/bin.dat").await;
    assert_eq!(&b[..], b"short", "write must truncate the old content");

    let (s, _) = h.put_file(&id, "empty", "").await;
    assert_eq!(s, StatusCode::NO_CONTENT);
    let (_, b) = h.get_file(&id, "empty").await;
    assert!(b.is_empty());

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn size_limits_are_enforced() {
    let cfg = Config {
        max_file_bytes: 64 * 1024,
        ..common::test_config()
    };
    let Some(h) = docker_or_skip!(cfg) else {
        return;
    };
    let id = h.create(json!({"disk_mb": 1})).await;

    // Read of a file larger than the cap (created inside the sandbox).
    h.run(&id, &["sh", "-c", "head -c 100000 /dev/zero > big"])
        .await;
    let (s, b) = h.get_file(&id, "big").await;
    assert_eq!(
        (s, code(&b)),
        (StatusCode::PAYLOAD_TOO_LARGE, "limit_exceeded".into())
    );

    // Write larger than the cap never reaches the sandbox.
    let (s, b) = h.put_file(&id, "w", vec![0u8; 64 * 1024 + 1]).await;
    assert_eq!(
        (s, code(&b)),
        (StatusCode::PAYLOAD_TOO_LARGE, "limit_exceeded".into())
    );

    // Workspace full (disk_mb = 1): fails inside the sandbox, reported as limit_exceeded.
    h.run(
        &id,
        &["sh", "-c", "head -c 1000000 /dev/zero > filler || true"],
    )
    .await;
    let (s, b) = h.put_file(&id, "more", vec![1u8; 60 * 1024]).await;
    assert_eq!(code(&b), "limit_exceeded", "status {s}");

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}
