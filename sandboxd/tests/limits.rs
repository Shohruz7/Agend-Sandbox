//! Exec limits against real Docker: timeout, OOM, fork bomb, output cap.

mod common;

use std::time::{Duration, Instant};

use axum::http::StatusCode;
use sandboxd::config::Runtime;
use serde_json::json;

/// Soft RLIMIT_NPROC, which is the process limit under gVisor.
const NPROC_SOFT: &str = "import resource; print(resource.getrlimit(resource.RLIMIT_NPROC)[0])";

/// Command lines of every process in the sandbox, one per line.
const LIST_PROCS: &str =
    r#"for p in /proc/[0-9]*; do tr '\0' ' ' < "$p/cmdline" 2>/dev/null; echo; done"#;

#[tokio::test]
async fn exec_timeout_kills_process_group() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    let t0 = Instant::now();
    let (s, v) = h
        .exec(
            &id,
            // A background child plus a foreground one: both must die.
            json!({"cmd": ["sh", "-c", "sleep 61 & sleep 62; echo never"], "timeout_s": 1}),
        )
        .await;
    let elapsed = t0.elapsed();
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["killed"], "timeout", "{v}");
    assert!(elapsed < Duration::from_secs(2), "took {elapsed:?}");
    assert!(!v["stdout"].as_str().unwrap_or("").contains("never"));

    let procs = h.run(&id, &["sh", "-c", LIST_PROCS]).await;
    let procs = procs["stdout"].as_str().expect("stdout");
    assert!(
        !procs.contains("sleep 61") && !procs.contains("sleep 62"),
        "processes survived the timeout:\n{procs}"
    );

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn memory_hog_reports_oom() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({"mem_mb": 64})).await;

    let (s, v) = h
        .exec(
            &id,
            json!({"cmd": ["python3", "-c", "x = b'a' * (512 << 20)"], "timeout_s": 30}),
        )
        .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["killed"], "oom", "{v}");
    if h.runtime == Runtime::Runsc {
        // gVisor OOM-kills the whole sandbox: the exit code is unknown and the sandbox is
        // gone (sandboxd removed it), so the next call is not_found (ADR 0002 amendment).
        assert_eq!(v["exit_code"], serde_json::Value::Null, "{v}");
        let (s, v) = h.exec(&id, json!({"cmd": ["true"]})).await;
        assert_eq!(
            (s, v["code"].as_str()),
            (StatusCode::NOT_FOUND, Some("not_found"))
        );
        assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
        h.assert_no_leaks().await;
        return;
    }
    assert_eq!(v["exit_code"], 137, "{v}");

    // The sandbox survives and a normal exit afterwards isn't misreported as OOM.
    let v = h.run(&id, &["sh", "-c", "exit 0"]).await;
    assert_eq!(v["killed"], serde_json::Value::Null);
    let (_, v) = h
        .exec(&id, json!({"cmd": ["sh", "-c", "kill -9 $$"]}))
        .await;
    assert_eq!(v["exit_code"], 137);
    assert_eq!(
        v["killed"],
        serde_json::Value::Null,
        "SIGKILL without OOM is not 'oom'"
    );

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

/// Guards the gVisor "a SIGKILL death counts as OOM" rule: it applies only when the *sandbox*
/// dies. A process killed by SIGKILL, or one that exits 128 (the exit code gVisor uses for a
/// dead sandbox), in a live sandbox is a normal exit, and the sandbox is kept. Both runtimes.
#[tokio::test]
async fn sigkill_and_exit_128_in_a_live_sandbox_are_not_oom() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    let (s, v) = h
        .exec(&id, json!({"cmd": ["sh", "-c", "kill -9 $$"]}))
        .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["exit_code"], 137, "{v}");
    assert_eq!(
        v["killed"],
        serde_json::Value::Null,
        "SIGKILL is not 'oom': {v}"
    );

    let (s, v) = h.exec(&id, json!({"cmd": ["sh", "-c", "exit 128"]})).await;
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["exit_code"], 128, "{v}");
    assert_eq!(v["killed"], serde_json::Value::Null, "{v}");

    let v = h.run(&id, &["echo", "still here"]).await;
    assert_eq!(v["stdout"], "still here\n", "sandbox kept: {v}");

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn fork_bomb_is_contained_and_sandbox_destroyable() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({"pids": 64})).await;

    let t0 = Instant::now();
    let (s, v) = h
        .exec(
            &id,
            json!({"cmd": ["sh", "-c", "bomb() { bomb | bomb & }; bomb; sleep 30"], "timeout_s": 3}),
        )
        .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["killed"], "timeout", "{v}");
    assert!(
        t0.elapsed() < Duration::from_secs(10),
        "exec took {:?}",
        t0.elapsed()
    );

    // The bomb is really gone: the same sandbox can run a command again.
    let v = h.run(&id, &["echo", "recovered"]).await;
    assert_eq!(v["stdout"], "recovered\n", "{v}");
    // The process limit is still in force after the emergency kill.
    let limit = match h.runtime {
        Runtime::Runc => h.run(&id, &["cat", "/sys/fs/cgroup/pids.max"]).await,
        Runtime::Runsc => h.run(&id, &["python3", "-c", NPROC_SOFT]).await,
    };
    assert_eq!(
        limit["stdout"], "64\n",
        "process limit after the kill: {limit}"
    );

    let t0 = Instant::now();
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    assert!(
        t0.elapsed() < Duration::from_secs(20),
        "destroy took {:?}",
        t0.elapsed()
    );
    h.assert_no_leaks().await;

    // The host (and the daemon) still work: a fresh sandbox runs normally.
    let fresh = h.create(json!({})).await;
    let v = h.run(&fresh, &["echo", "alive"]).await;
    assert_eq!(v["stdout"], "alive\n");
    assert_eq!(h.destroy(&fresh).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn output_capped_with_head_and_tail() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    let script = "import sys; sys.stdout.write('START' + 'x' * (10 * 1024 * 1024) + 'END')";
    let (s, v) = h
        .exec(
            &id,
            json!({"cmd": ["python3", "-c", script], "max_output_bytes": 4096, "timeout_s": 30}),
        )
        .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    let out = v["stdout"].as_str().expect("stdout");
    assert!(out.len() <= 4096, "{} bytes", out.len());
    assert_eq!(v["truncated"], true);
    assert!(
        out.starts_with("START") && out.ends_with("END"),
        "head/tail lost"
    );
    assert!(out.contains("[truncated "));
    assert_eq!(v["exit_code"], 0);

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn oom_attribution_is_per_exec() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({"mem_mb": 64})).await;
    if h.runtime == Runtime::Runsc {
        // Under gVisor an OOM anywhere ends the whole sandbox, so there is no "earlier OOM"
        // for a later exec to inherit. The command that was running is reported as oom.
        let (_, v) = h
            .exec(
                &id,
                json!({"cmd": ["python3", "-c", "x = b'a' * (512 << 20)"], "timeout_s": 30}),
            )
            .await;
        assert_eq!(v["killed"], "oom", "{v}");
        let (s, _) = h.exec(&id, json!({"cmd": ["true"]})).await;
        assert_eq!(s, StatusCode::NOT_FOUND);
        h.assert_no_leaks().await;
        return;
    }

    // A child is OOM-killed but the command itself exits 1: not reported as killed.
    let script = "import subprocess, sys; \
        r = subprocess.run(['python3', '-c', 'x = b\\'a\\' * (512 << 20)']); \
        sys.exit(1)";
    let (_, v) = h
        .exec(
            &id,
            json!({"cmd": ["python3", "-c", script], "timeout_s": 30}),
        )
        .await;
    assert_eq!(v["exit_code"], 1, "{v}");
    assert_eq!(v["killed"], serde_json::Value::Null, "{v}");
    let events = h
        .run(&id, &["grep", "oom_kill ", "/sys/fs/cgroup/memory.events"])
        .await;
    assert_ne!(
        events["stdout"], "oom_kill 0\n",
        "the child should really have been OOM-killed"
    );

    // A later, unrelated SIGKILL must not inherit that earlier OOM.
    let (_, v) = h
        .exec(&id, json!({"cmd": ["sh", "-c", "kill -9 $$"]}))
        .await;
    assert_eq!(v["exit_code"], 137);
    assert_eq!(
        v["killed"],
        serde_json::Value::Null,
        "stale OOM counter: {v}"
    );

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn timeout_kill_works_with_tmp_full() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
    h.run(
        &id,
        &[
            "sh",
            "-c",
            "cat /dev/zero > /tmp/fill 2>/dev/null; df -k /tmp | tail -1",
        ],
    )
    .await;

    let t0 = Instant::now();
    let (_, v) = h
        .exec(
            &id,
            json!({"cmd": ["sh", "-c", "sleep 63 & sleep 64"], "timeout_s": 1}),
        )
        .await;
    assert_eq!(v["killed"], "timeout", "{v}");
    assert!(
        t0.elapsed() < Duration::from_secs(2),
        "took {:?}",
        t0.elapsed()
    );
    let procs = h.run(&id, &["sh", "-c", LIST_PROCS]).await;
    let procs = procs["stdout"].as_str().expect("stdout");
    assert!(
        !procs.contains("sleep 63") && !procs.contains("sleep 64"),
        "{procs}"
    );

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}
