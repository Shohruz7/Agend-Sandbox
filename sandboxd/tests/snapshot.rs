//! Snapshots (SPEC §6.4, ADR 0005): `tar` inside the sandbox, content-addressed on the host.
//! Round trip of files, modes, symlinks, empty directories and mtimes; restore into cold and
//! pooled sandboxes; the disk cap on the restore path; hostile and corrupt archives.

mod common;

use axum::http::StatusCode;
use serde_json::{json, Value};

/// Everything about the workspace a round trip must keep: type, mode, size, mtime, link
/// target and content hash of every entry.
const LISTING: &str = "cd /workspace && find . -mindepth 1 -printf '%y %m %s %T@ %p -> %l\\n' \
                       | sort && find . -type f -exec sha256sum {} + | sort";

const POPULATE: &str = r#"set -e
cd /workspace
mkdir -p src/pkg empty 'with space' deep/a/b/c
printf 'print("hi")\n' > src/main.py
printf 'secret\n' > src/private.txt && chmod 600 src/private.txt
printf '#!/bin/sh\necho run\n' > src/run.sh && chmod 755 src/run.sh
printf 'group\n' > src/pkg/g.txt && chmod 640 src/pkg/g.txt
head -c 300000 /dev/urandom > src/blob.bin
printf 'x' > 'with space/ünïcode.txt'
ln -s main.py src/link.py
ln -s ../missing dangling
ln src/main.py src/hard.py
chmod 700 deep/a
touch -d '2001-02-03 04:05:06' src/main.py src/hard.py
"#;

async fn snapshot(h: &common::Harness, id: &str) -> (StatusCode, Value) {
    let req = axum::http::Request::post(format!("/v1/sandboxes/{id}/snapshot"))
        .body(axum::body::Body::empty())
        .expect("request");
    h.call_json(req).await
}

async fn snapshot_id(h: &common::Harness, id: &str) -> String {
    let (s, v) = snapshot(h, id).await;
    assert_eq!(s, StatusCode::CREATED, "{v}");
    v["snapshot_id"].as_str().expect("id").to_string()
}

async fn listing(h: &common::Harness, id: &str) -> String {
    let v = h.run(id, &["sh", "-c", LISTING]).await;
    assert_eq!(v["exit_code"], 0, "{v}");
    v["stdout"].as_str().expect("stdout").to_string()
}

async fn restore_into(h: &common::Harness, sid: &str, limits: Value) -> (StatusCode, Value) {
    h.create_raw(
        json!({"image": common::image(), "from_snapshot": sid, "limits": limits}),
        None,
    )
    .await
}

#[tokio::test]
async fn round_trip_keeps_files_modes_links_dirs_and_mtimes() {
    let Some(h) = docker_or_skip!() else { return };
    let a = h.create(json!({})).await;
    let v = h.run(&a, &["sh", "-c", POPULATE]).await;
    assert_eq!(v["exit_code"], 0, "{v}");
    let before = listing(&h, &a).await;
    for want in [
        "d 700 ",
        "f 600 ",
        "f 755 ",
        "f 640 ",
        "l 777 ",
        "./empty",
        "./dangling -> ../missing",
    ] {
        assert!(
            before.contains(want),
            "test setup lacks {want:?}:\n{before}"
        );
    }
    let sid = snapshot_id(&h, &a).await;
    assert_eq!(snapshot_id(&h, &a).await, sid, "same content, same id");

    let (s, v) = restore_into(&h, &sid, json!({})).await;
    assert_eq!(s, StatusCode::CREATED, "{v}");
    let b = v["id"].as_str().expect("id").to_string();
    assert_eq!(listing(&h, &b).await, before);
    let v = h
        .run(
            &b,
            &["sh", "-c", "sh ./src/run.sh && stat -c %u src/main.py"],
        )
        .await;
    assert_eq!(v["stdout"], "run\n1000\n", "{v}");
    assert_eq!(
        snapshot_id(&h, &b).await,
        sid,
        "a restored workspace snapshots to the same id"
    );

    for id in [&a, &b] {
        assert_eq!(h.destroy(id).await, StatusCode::NO_CONTENT);
    }
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn restore_into_a_pooled_sandbox() {
    let mut cfg = common::test_config();
    cfg.pools = vec![format!("image={},target=1,max=1", common::image())];
    let Some(h) = docker_or_skip!(cfg) else {
        return;
    };
    h.fill_pools().await;
    let (s, v) = h
        .create_raw(
            json!({"image": common::image(), "limits": {"mem_mb": 256}}),
            None,
        )
        .await;
    assert_eq!(
        (s, v["source"].as_str()),
        (StatusCode::CREATED, Some("cold")),
        "{v}"
    );
    let a = v["id"].as_str().expect("id").to_string();
    let v = h.run(&a, &["sh", "-c", POPULATE]).await;
    assert_eq!(v["exit_code"], 0, "{v}");
    let before = listing(&h, &a).await;
    let sid = snapshot_id(&h, &a).await;

    let (s, v) = restore_into(&h, &sid, json!({})).await;
    assert_eq!(s, StatusCode::CREATED, "{v}");
    assert_eq!(v["source"], "pool", "{v}");
    let b = v["id"].as_str().expect("id").to_string();
    assert_eq!(listing(&h, &b).await, before);
    for id in [&a, &b] {
        assert_eq!(h.destroy(id).await, StatusCode::NO_CONTENT);
    }
    h.shutdown_and_assert_clean().await;
}

#[tokio::test]
async fn the_disk_cap_holds_on_the_restore_path() {
    let Some(h) = docker_or_skip!() else { return };
    let a = h.create(json!({"disk_mb": 64})).await;
    let v = h
        .run(
            &a,
            &["sh", "-c", "head -c 24000000 /dev/urandom > /workspace/big"],
        )
        .await;
    assert_eq!(v["exit_code"], 0, "{v}");
    let sid = snapshot_id(&h, &a).await;

    // Too big for 16 MiB: refused, and the half-restored sandbox is gone.
    let (s, v) = restore_into(&h, &sid, json!({"disk_mb": 16})).await;
    assert_eq!(
        (s, v["code"].as_str()),
        (StatusCode::UNPROCESSABLE_ENTITY, Some("limit_exceeded")),
        "{v}"
    );

    // Fits in 32 MiB; the cap still holds afterwards.
    let (s, v) = restore_into(&h, &sid, json!({"disk_mb": 32})).await;
    assert_eq!(s, StatusCode::CREATED, "{v}");
    let b = v["id"].as_str().expect("id").to_string();
    let v = h
        .run(
            &b,
            &[
                "sh",
                "-c",
                "{ head -c 24000000 /dev/zero > /workspace/more; } 2>&1; echo rc=$?",
            ],
        )
        .await;
    let out = v["stdout"].as_str().expect("stdout");
    assert!(
        out.contains("No space left on device") && !out.contains("rc=0"),
        "{out}"
    );

    for id in [&a, &b] {
        assert_eq!(h.destroy(id).await, StatusCode::NO_CONTENT);
    }
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn a_full_workspace_can_be_snapshotted() {
    let Some(h) = docker_or_skip!() else { return };
    let a = h.create(json!({"disk_mb": 16})).await;
    let v = h
        .run(&a, &["sh", "-c", "dd if=/dev/zero of=/workspace/fill bs=1M count=64 2>/dev/null; wc -c < /workspace/fill"])
        .await;
    let filled = v["stdout"].as_str().expect("stdout").trim().to_string();
    let sid = snapshot_id(&h, &a).await;
    let (s, v) = restore_into(&h, &sid, json!({"disk_mb": 32})).await;
    assert_eq!(s, StatusCode::CREATED, "{v}");
    let b = v["id"].as_str().expect("id").to_string();
    let v = h.run(&b, &["sh", "-c", "wc -c < /workspace/fill"]).await;
    assert_eq!(v["stdout"].as_str().map(str::trim), Some(filled.as_str()));
    for id in [&a, &b] {
        assert_eq!(h.destroy(id).await, StatusCode::NO_CONTENT);
    }
    h.assert_no_leaks().await;
}

/// One ustar entry: `kind` b'0' file, b'2' symlink, b'5' directory.
fn entry(name: &str, kind: u8, data: &[u8], link: &str) -> Vec<u8> {
    fn octal(f: &mut [u8], v: u64) {
        let s = format!("{v:0w$o}\0", w = f.len() - 1);
        f.copy_from_slice(s.as_bytes());
    }
    let mut h = [0u8; 512];
    h[..name.len()].copy_from_slice(name.as_bytes());
    octal(&mut h[100..108], 0o644);
    octal(&mut h[108..116], 1000);
    octal(&mut h[116..124], 1000);
    octal(&mut h[124..136], data.len() as u64);
    octal(&mut h[136..148], 1_000_000_000);
    h[156] = kind;
    h[157..157 + link.len()].copy_from_slice(link.as_bytes());
    h[257..263].copy_from_slice(b"ustar\0");
    h[263..265].copy_from_slice(b"00");
    h[148..156].fill(b' ');
    let sum: u32 = h.iter().map(|&b| u32::from(b)).sum();
    h[148..156].copy_from_slice(format!("{sum:06o}\0 ").as_bytes());
    let mut out = h.to_vec();
    out.extend_from_slice(data);
    out.resize(out.len().div_ceil(512) * 512, 0);
    out
}

/// A snapshot no sandboxd would make: `..` members, an absolute path, and files written
/// through symlinks that point out of the workspace. Restoring it must never write outside
/// `/workspace`: tar refuses or neutralises each member, the restore fails, and the new
/// sandbox is discarded.
#[tokio::test]
async fn a_hostile_archive_cannot_write_outside_the_workspace() {
    let Some(h) = docker_or_skip!() else { return };
    let mut tar = Vec::new();
    tar.extend(entry("../escape.txt", b'0', b"pwned", ""));
    tar.extend(entry("/abs.txt", b'0', b"pwned", ""));
    tar.extend(entry("tmplink", b'2', b"", "/tmp"));
    tar.extend(entry("tmplink/pwn.txt", b'0', b"pwned", ""));
    tar.extend(entry("up", b'2', b"", "../.."));
    tar.extend(entry("up/escape2.txt", b'0', b"pwned", ""));
    tar.extend(entry("ok.txt", b'0', b"fine", ""));
    tar.extend([0u8; 1024]);
    let sid = h
        .state
        .snapshots
        .import(tar)
        .await
        .expect("import")
        .snapshot_id;

    // Straight into a live sandbox, so what tar did can be inspected afterwards.
    let x = h.create(json!({})).await;
    let r = sandboxd::snapshot::restore(&h.state, &x, &sid).await;
    assert!(r.is_err(), "tar must report the refused members: {r:?}");
    let v = h
        .run(
            &x,
            &[
                "sh",
                "-c",
                "for f in /escape.txt /abs.txt /tmp/pwn.txt /escape2.txt /tmp/escape2.txt \
                 /workspace/../escape.txt; do [ -e \"$f\" ] && echo \"WROTE $f\"; done; \
                 grep -rl pwned / --exclude-dir=proc --exclude-dir=sys --exclude-dir=workspace \
                 2>/dev/null | head; echo done",
            ],
        )
        .await;
    assert_eq!(v["stdout"], "done\n", "{v}");

    // Through the API: the create fails and nothing is left.
    let (s, v) = restore_into(&h, &sid, json!({})).await;
    assert_eq!(
        (s, v["code"].as_str()),
        (StatusCode::BAD_GATEWAY, Some("backend_error")),
        "{v}"
    );
    assert_eq!(h.destroy(&x).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn a_corrupt_or_missing_snapshot_is_refused() {
    let Some(h) = docker_or_skip!() else { return };
    let a = h.create(json!({})).await;
    let v = h
        .run(
            &a,
            &["sh", "-c", "head -c 200000 /dev/urandom > /workspace/r"],
        )
        .await;
    assert_eq!(v["exit_code"], 0, "{v}");
    let sid = snapshot_id(&h, &a).await;
    let path = h.state.cfg.snapshot_dir().join(format!("{sid}.tar.zst"));
    let mut bytes = std::fs::read(&path).expect("read");
    let mid = bytes.len() / 2;
    bytes[mid] ^= 0xff;
    std::fs::write(&path, bytes).expect("corrupt");
    let (s, v) = restore_into(&h, &sid, json!({})).await;
    assert_eq!(
        (s, v["code"].as_str()),
        (StatusCode::BAD_GATEWAY, Some("backend_error")),
        "{v}"
    );
    assert!(
        v["message"].as_str().unwrap_or("").contains("corrupt"),
        "{v}"
    );

    let (s, v) = restore_into(&h, &"f".repeat(64), json!({})).await;
    assert_eq!(
        (s, v["code"].as_str()),
        (StatusCode::NOT_FOUND, Some("not_found")),
        "{v}"
    );
    assert_eq!(h.destroy(&a).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}
