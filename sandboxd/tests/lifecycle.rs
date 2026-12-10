//! Lifecycle, hardening, idempotency and failure paths against real Docker.

mod common;

use std::sync::Arc;

use axum::http::StatusCode;
use common::{code, image};
use sandboxd::config::{Config, Runtime, Workspace};
use serde_json::json;

#[tokio::test]
async fn create_exec_write_read_destroy() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({"mem_mb": 256})).await;

    let v = h.run(&id, &["echo", "hello"]).await;
    assert_eq!(v["exit_code"], 0);
    assert_eq!(v["stdout"], "hello\n");
    assert_eq!(v["killed"], serde_json::Value::Null);
    assert_eq!(v["truncated"], false);

    let (s, _) = h.put_file(&id, "notes/a.txt", "data\n").await;
    assert_eq!(s, StatusCode::NO_CONTENT);
    let (s, body) = h.get_file(&id, "notes/a.txt").await;
    assert_eq!(s, StatusCode::OK);
    assert_eq!(&body[..], b"data\n");

    // The file is really in the sandbox's workspace, owned by the sandbox user.
    let v = h
        .run(
            &id,
            &["sh", "-c", "cat notes/a.txt; stat -c %u notes/a.txt"],
        )
        .await;
    assert_eq!(v["stdout"], "data\n1000\n");

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    let (s, v) = h.exec(&id, json!({"cmd": ["true"]})).await;
    assert_eq!(s, StatusCode::NOT_FOUND, "{v}");
    assert_eq!(v["code"], "not_found");
    // Destroy is idempotent.
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn hardening_flags_are_in_effect() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({"mem_mb": 128, "pids": 100})).await;
    check_hardening(&h, &id).await;

    // Labels the reaper (M3) and leak checks rely on.
    let info = h
        .docker
        .inspect_container(&id, None)
        .await
        .expect("inspect");
    let labels = info.config.and_then(|c| c.labels).expect("labels");
    assert_eq!(labels["asbx.managed"], "true");
    assert_eq!(labels["asbx.ttl_s"], "120");
    assert_eq!(labels["asbx.runtime"], h.runtime.as_str());
    assert!(labels["asbx.expires_at"].parse::<u64>().is_ok());
    assert_eq!(labels["asbx.user.test"], h.test_label);

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn hardening_flags_are_in_effect_on_a_pool_hit() {
    let cfg = Config {
        pools: vec![format!(
            "image={},target=1,mem_mb=128,pids=100",
            common::image()
        )],
        ..common::test_config()
    };
    let Some(h) = docker_or_skip!(cfg) else {
        return;
    };
    h.fill_pools().await;
    let (s, v) = h
        .create_raw(
            json!({"image": common::image(), "limits": {"mem_mb": 128, "pids": 100}}),
            None,
        )
        .await;
    assert_eq!(s, StatusCode::CREATED, "{v}");
    assert_eq!(v["source"], "pool", "{v}");
    let id = v["id"].as_str().expect("id").to_string();
    check_hardening(&h, &id).await;

    // An idle entry is labelled with its pool and instance, never with a caller's labels.
    let labels = h
        .docker
        .inspect_container(&id, None)
        .await
        .expect("inspect")
        .config
        .and_then(|c| c.labels)
        .expect("labels");
    assert_eq!(labels["asbx.managed"], "true");
    assert_eq!(labels["asbx.instance"], h.state.cfg.instance);
    assert_eq!(labels["asbx.pool"], h.state.pools.stats(&h.state)[0].key);
    assert!(
        !labels.keys().any(|k| k.starts_with("asbx.user.")),
        "{labels:?}"
    );

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.shutdown_and_assert_clean().await;
}

/// The SPEC §6.2 hardening, checked from inside the sandbox and read back from Docker.
async fn check_hardening(h: &common::Harness, id: &str) {
    let id = id.to_string();

    let v = h.run(&id, &["id", "-u"]).await;
    assert_eq!(v["stdout"], "1000\n", "sandbox must not run as root");

    let v = h.run(&id, &["sh", "-c", "touch /should-fail"]).await;
    assert_ne!(v["exit_code"], 0, "root filesystem must be read-only");

    let v = h
        .run(
            &id,
            &[
                "sh",
                "-c",
                "grep -E '^(CapEff|CapPrm|NoNewPrivs)' /proc/self/status",
            ],
        )
        .await;
    let status = v["stdout"].as_str().expect("stdout");
    assert!(status.contains("CapEff:\t0000000000000000"), "{status}");
    assert!(status.contains("CapPrm:\t0000000000000000"), "{status}");
    assert!(status.contains("NoNewPrivs:\t1"), "{status}");

    // Limits as the sandbox sees them. runc: the cgroup v2 files. gVisor: its own cgroupfs
    // (v1 layout) for memory, and RLIMIT_NPROC for processes (decisions.md, M2 spike).
    let (cmd, want) = match h.runtime {
        Runtime::Runc => (
            "cat /sys/fs/cgroup/memory.max /sys/fs/cgroup/pids.max",
            format!("{}\n100\n", 128 * 1024 * 1024),
        ),
        Runtime::Runsc => (
            "cat /sys/fs/cgroup/memory/memory.limit_in_bytes; \
             python3 -c 'import resource; print(resource.getrlimit(resource.RLIMIT_NPROC)[0])'",
            format!("{}\n100\n", 128 * 1024 * 1024),
        ),
    };
    let v = h.run(&id, &["sh", "-c", cmd]).await;
    assert_eq!(v["stdout"], want, "{v}");

    // The same flags read back from Docker, for every runtime (SPEC §6.2).
    let hc = h
        .docker
        .inspect_container(&id, None)
        .await
        .expect("inspect")
        .host_config
        .expect("host config");
    assert_eq!(hc.runtime.as_deref(), Some(h.runtime.as_str()));
    assert_eq!(hc.cap_drop, Some(vec!["ALL".to_string()]));
    assert!(
        hc.cap_add.unwrap_or_default().is_empty(),
        "no capabilities added"
    );
    let sec = hc.security_opt.unwrap_or_default();
    assert!(
        sec.iter().any(|o| o.starts_with("no-new-privileges")),
        "{sec:?}"
    );
    assert!(
        !sec.iter().any(|o| o.contains("unconfined")),
        "seccomp/AppArmor must not be disabled: {sec:?}"
    );
    assert_eq!(hc.readonly_rootfs, Some(true));
    assert_eq!(hc.network_mode.as_deref(), Some("none"));
    assert_eq!(hc.privileged, Some(false));
    assert_eq!(hc.memory, Some(128 * 1024 * 1024));
    assert_eq!(hc.memory_swap, hc.memory, "no swap");
    assert_eq!(hc.shm_size, Some(64 * 1024 * 1024), "/dev/shm capped");
    assert!(hc.nano_cpus.unwrap_or(0) > 0, "cpu limit set");
    // Process limit per runtime (ADR 0002 M2 amendment). Under runc, never an nproc ulimit:
    // it would count uid 1000's processes across every sandbox on the host.
    let nproc: Vec<(Option<String>, Option<i64>, Option<i64>)> = hc
        .ulimits
        .unwrap_or_default()
        .into_iter()
        .map(|u| (u.name, u.soft, u.hard))
        .collect();
    match h.runtime {
        Runtime::Runc => {
            assert_eq!(hc.pids_limit, Some(100));
            assert!(nproc.is_empty(), "no ulimits under runc: {nproc:?}");
        }
        Runtime::Runsc => {
            assert_eq!(hc.pids_limit, Some(128 + 4 * 100));
            assert_eq!(nproc, [(Some("nproc".into()), Some(100), Some(100))]);
        }
    }
    assert!(hc.binds.unwrap_or_default().is_empty(), "no host mounts");
    assert!(hc.devices.unwrap_or_default().is_empty(), "no devices");
    let mounts: Vec<(Option<String>, Option<String>, Option<String>)> = hc
        .mounts
        .unwrap_or_default()
        .into_iter()
        .map(|m| {
            let sub = m.volume_options.and_then(|o| o.subpath);
            (m.target, m.source, sub)
        })
        .collect();
    let mut tmpfs: Vec<String> = hc.tmpfs.unwrap_or_default().into_keys().collect();
    tmpfs.sort();
    match h.state.cfg.workspace {
        Workspace::Volume => {
            // Only the sandbox's own volume, by name, and only its `w/` subdirectory.
            assert_eq!(
                mounts,
                [(
                    Some("/workspace".into()),
                    Some(id.clone()),
                    Some("w".into())
                )]
            );
            assert_eq!(tmpfs, ["/run/asbx", "/tmp"]);
            let v = h
                .run(&id, &["sh", "-c", "stat -c '%u %g %a' /workspace"])
                .await;
            assert_eq!(v["stdout"], "1000 1000 755\n", "{v}");
        }
        Workspace::Tmpfs => {
            assert!(mounts.is_empty(), "no volumes: {mounts:?}");
            assert_eq!(tmpfs, ["/run/asbx", "/tmp", "/workspace"]);
        }
    }

    let v = h
        .run(
            &id,
            &["sh", "-c", "touch /workspace/ok /tmp/ok && echo writable"],
        )
        .await;
    assert_eq!(v["stdout"], "writable\n");

    let v = h
        .run(
            &id,
            &[
                "sh",
                "-c",
                "test -S /var/run/docker.sock && echo FOUND || echo none",
            ],
        )
        .await;
    assert_eq!(v["stdout"], "none\n", "no Docker socket inside a sandbox");
}

#[tokio::test]
async fn exec_passes_stdin_env_and_cwd() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    let (_, v) = h
        .exec(&id, json!({"cmd": ["cat"], "stdin": "from stdin"}))
        .await;
    assert_eq!(v["stdout"], "from stdin");

    let (_, v) = h
        .exec(
            &id,
            json!({"cmd": ["sh", "-c", "echo $GREETING"], "env": {"GREETING": "hi"}}),
        )
        .await;
    assert_eq!(v["stdout"], "hi\n");

    h.run(&id, &["mkdir", "-p", "src/pkg"]).await;
    let (_, v) = h.exec(&id, json!({"cmd": ["pwd"], "cwd": "src/pkg"})).await;
    assert_eq!(v["stdout"], "/workspace/src/pkg\n");

    let (_, v) = h
        .exec(&id, json!({"cmd": ["pwd"], "cwd": "does/not/exist"}))
        .await;
    assert_eq!(v["exit_code"], 126, "{v}");

    // Exit codes and stderr come through unchanged.
    let (_, v) = h
        .exec(&id, json!({"cmd": ["sh", "-c", "echo oops >&2; exit 7"]}))
        .await;
    assert_eq!(v["exit_code"], 7);
    assert_eq!(v["stderr"], "oops\n");

    // Only fixed variables plus the request's: nothing from the daemon's own environment.
    let v = h.run(&id, &["env"]).await;
    let env = v["stdout"].as_str().expect("stdout");
    assert!(env.contains("HOME=/tmp"), "{env}");
    for host_var in ["ASBX_", "DOCKER_HOST", "CARGO", "RUST"] {
        assert!(
            !env.contains(host_var),
            "host env {host_var} leaked into sandbox: {env}"
        );
    }

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn idempotency_key_returns_same_sandbox() {
    let Some(h) = docker_or_skip!() else { return };
    let body = json!({"image": image()});

    // Sequential retry.
    let (s1, a) = h.create_raw(body.clone(), Some("idem-seq")).await;
    let (s2, b) = h.create_raw(body.clone(), Some("idem-seq")).await;
    assert_eq!((s1, s2), (StatusCode::CREATED, StatusCode::CREATED));
    assert_eq!(a["id"], b["id"]);

    // Concurrent duplicates.
    let h = Arc::new(h);
    let mut tasks = Vec::new();
    for _ in 0..4 {
        let (h, body) = (h.clone(), body.clone());
        tasks.push(tokio::spawn(async move {
            h.create_raw(body, Some("idem-par")).await
        }));
    }
    let mut ids = Vec::new();
    for t in tasks {
        let (s, v) = t.await.expect("join");
        assert_eq!(s, StatusCode::CREATED, "{v}");
        ids.push(v["id"].as_str().expect("id").to_string());
    }
    assert!(ids.windows(2).all(|w| w[0] == w[1]), "{ids:?}");

    // Same key, different body.
    let (s, v) = h
        .create_raw(json!({"image": image(), "ttl_s": 5}), Some("idem-seq"))
        .await;
    assert_eq!(s, StatusCode::BAD_REQUEST);
    assert_eq!(v["code"], "invalid_request");

    assert_eq!(h.remaining().await.len(), 2, "exactly one sandbox per key");
    for id in [a["id"].as_str().expect("id"), ids[0].as_str()] {
        assert_eq!(h.destroy(id).await, StatusCode::NO_CONTENT);
    }
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn unknown_and_foreign_ids_are_not_found() {
    let Some(h) = docker_or_skip!() else { return };
    let ghost = "asbx-00000000000000000000000000000000";
    let (s, v) = h.exec(ghost, json!({"cmd": ["true"]})).await;
    assert_eq!(
        (s, v["code"].as_str()),
        (StatusCode::NOT_FOUND, Some("not_found"))
    );

    let (s, b) = h.get_file(ghost, "a.txt").await;
    assert_eq!((s, code(&b)), (StatusCode::NOT_FOUND, "not_found".into()));

    // Names that aren't sandbox ids never reach Docker, so the API can't touch other containers.
    let (s, v) = h
        .exec("some-other-container", json!({"cmd": ["true"]}))
        .await;
    assert_eq!(
        (s, v["code"].as_str()),
        (StatusCode::NOT_FOUND, Some("not_found"))
    );
    assert_eq!(
        h.destroy("some-other-container").await,
        StatusCode::NO_CONTENT
    );
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn missing_image_is_image_not_found_and_leaves_nothing() {
    let Some(h) = docker_or_skip!() else { return };
    let (s, v) = h
        .create_raw(
            json!({"image": "asbx-test/definitely-not-here:0.0.0"}),
            None,
        )
        .await;
    assert_eq!(s, StatusCode::NOT_FOUND, "{v}");
    assert_eq!(v["code"], "image_not_found");
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn docker_unreachable_is_backend_error() {
    // Needs real Docker only for the harness's leak check. The backend under test points at
    // a socket file with no daemon behind it (connection refused), like a stopped Docker.
    let Some(h) = docker_or_skip!() else { return };

    // A socket path that doesn't exist at all fails when the client is built.
    let missing = Config {
        docker_host: Some("unix:///nonexistent/asbx-test/docker.sock".into()),
        ..common::test_config()
    };
    let err = sandboxd::backend::docker::DockerBackend::connect(Arc::new(missing))
        .err()
        .expect("missing socket must fail");
    assert_eq!(err.code(), "backend_error");

    let dir = tempfile::tempdir().expect("tempdir");
    let sock = dir.path().join("docker.sock");
    drop(std::os::unix::net::UnixListener::bind(&sock).expect("bind"));
    let cfg = Config {
        docker_host: Some(format!("unix://{}", sock.display())),
        ..common::test_config()
    };
    let cfg = Arc::new(cfg);
    let backend = sandboxd::backend::docker::DockerBackend::connect(cfg.clone()).expect("client");
    let state = Arc::new(sandboxd::state::AppState::new(Arc::new(backend), cfg));
    let bad = common::Harness::from_parts(state, h.docker.clone(), h.test_label.clone(), h.runtime);
    let (s, v) = bad.create_raw(json!({"image": image()}), None).await;
    assert_eq!(s, StatusCode::BAD_GATEWAY, "{v}");
    assert_eq!(v["code"], "backend_error");

    let (s, v) = bad
        .call_json(
            axum::http::Request::get("/health")
                .body(axum::body::Body::empty())
                .expect("req"),
        )
        .await;
    assert_eq!(s, StatusCode::OK);
    assert_eq!(v["status"], "degraded");
    assert_eq!(v["docker"], "unreachable");
    h.assert_no_leaks().await;
}

/// Pids of the keeper's `sleep` (the only `sleep 2147483647` in the sandbox).
const KEEPER_SLEEP: &str = r#"for p in /proc/[0-9]*; do c=$(tr '\0' ' ' < "$p/cmdline" 2>/dev/null); [ "$c" = "sleep 2147483647 " ] && echo "${p#/proc/}"; done; true"#;

async fn keeper_sleep(h: &common::Harness, id: &str) -> String {
    let v = h.run(id, &["sh", "-c", KEEPER_SLEEP]).await;
    v["stdout"].as_str().unwrap_or("").trim().to_string()
}

#[tokio::test]
async fn keeper_restarts_its_sleep_and_usr1_kills_running_execs() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    // SIGKILL on the keeper's sleep: the keeper starts a new one and the sandbox lives on.
    let before = keeper_sleep(&h, &id).await;
    assert!(!before.is_empty(), "keeper sleep not found");
    h.run(&id, &["sh", "-c", &format!("kill -9 {before}")])
        .await;
    let mut after = String::new();
    for _ in 0..20 {
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
        after = keeper_sleep(&h, &id).await;
        if !after.is_empty() && after != before {
            break;
        }
    }
    assert!(
        !after.is_empty() && after != before,
        "sleep not restarted ({before} → {after})"
    );

    // USR1 with no exec registered: the trap's glob matches nothing; the sandbox lives on.
    let usr1 = bollard::query_parameters::KillContainerOptionsBuilder::default()
        .signal("USR1")
        .build();
    h.docker
        .kill_container(&id, Some(usr1.clone()))
        .await
        .expect("USR1");
    tokio::time::sleep(std::time::Duration::from_millis(200)).await;
    let v = h.run(&id, &["echo", "still here"]).await;
    assert_eq!(v["stdout"], "still here\n");
    assert_eq!(keeper_sleep(&h, &id).await, after, "sleep ignores USR1");

    // USR1 during a long exec: the keeper kills its group at once (exit 137, not a timeout),
    // and the sandbox keeps working.
    let t0 = std::time::Instant::now();
    let ((s, v), ()) = tokio::join!(
        h.exec(&id, json!({"cmd": ["sleep", "30"], "timeout_s": 60})),
        async {
            tokio::time::sleep(std::time::Duration::from_millis(500)).await;
            h.docker
                .kill_container(&id, Some(usr1.clone()))
                .await
                .expect("USR1");
        }
    );
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["exit_code"], 137, "{v}");
    assert_eq!(v["killed"], serde_json::Value::Null, "{v}");
    assert!(
        t0.elapsed() < std::time::Duration::from_secs(10),
        "{:?}",
        t0.elapsed()
    );
    let v = h.run(&id, &["echo", "still here"]).await;
    assert_eq!(v["stdout"], "still here\n");

    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

/// A sandbox that dies during an exec for a reason other than SIGKILL is reported as
/// backend_error on both runtimes (never as OOM), then removed.
#[tokio::test]
async fn non_sigkill_death_during_exec_is_a_backend_error() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
    // SIGALRM to the keeper (not trapped) ends it, and docker-init exits 128+14.
    let (s, v) = h
        .exec(
            &id,
            json!({"cmd": ["sh", "-c", "kill -ALRM $(cat /proc/1/task/1/children); sleep 10"], "timeout_s": 30}),
        )
        .await;
    assert_eq!(s, StatusCode::BAD_GATEWAY, "{v}");
    assert_eq!(v["code"], "backend_error", "{v}");
    assert!(
        v["message"]
            .as_str()
            .unwrap_or("")
            .contains("died during exec"),
        "{v}"
    );
    let (s, _) = h.exec(&id, json!({"cmd": ["true"]})).await;
    assert_eq!(s, StatusCode::NOT_FOUND);
    h.assert_no_leaks().await;
}

/// `destroy` while an exec runs: the exec is told the sandbox was destroyed, not OOM (under
/// gVisor removal is a SIGKILL death, which would otherwise count as OOM).
#[tokio::test]
async fn destroy_during_exec_is_not_reported_as_oom() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
    let ((s, v), d) = tokio::join!(
        h.exec(&id, json!({"cmd": ["sleep", "30"], "timeout_s": 60})),
        async {
            tokio::time::sleep(std::time::Duration::from_millis(500)).await;
            h.destroy(&id).await
        }
    );
    assert_eq!(d, StatusCode::NO_CONTENT);
    assert_ne!(v["killed"], "oom", "{s}: {v}");
    assert_eq!(v["code"], "backend_error", "{s}: {v}");
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn sandbox_survives_stray_signals_and_is_removed_if_killed() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    // Things agent code does by accident: kill every sleep, signal PID 1.
    h.run(
        &id,
        &["sh", "-c", "pkill sleep; kill 1; kill -TERM -1; true"],
    )
    .await;
    tokio::time::sleep(std::time::Duration::from_millis(300)).await;
    let v = h.run(&id, &["echo", "still here"]).await;
    assert_eq!(v["stdout"], "still here\n");

    // Deliberately killing the keeper stops the container, and the stopped container is
    // removed. The exec that did it sees one of exactly three outcomes:
    // - it finished before the sandbox went down: 200, exit 0;
    // - runsc: the sandbox died by SIGKILL, which gVisor rules count as OOM: 200, killed:"oom";
    // - runc: a death without an OOM event: backend_error "died during exec".
    let (s, v) = h
        .exec(
            &id,
            json!({"cmd": ["sh", "-c", "kill -9 $(cat /proc/1/task/1/children)"]}),
        )
        .await;
    let finished_first = s == StatusCode::OK && v["exit_code"] == 0 && v["killed"].is_null();
    let runsc_oom = s == StatusCode::OK && h.runtime == Runtime::Runsc && v["killed"] == "oom";
    let died = v["code"] == "backend_error"
        && v["message"]
            .as_str()
            .unwrap_or("")
            .contains("died during exec");
    assert!(
        finished_first || runsc_oom || died,
        "unexpected outcome {s}: {v}"
    );
    let mut gone = false;
    for _ in 0..50 {
        let (s, _) = h.exec(&id, json!({"cmd": ["true"]})).await;
        if s == StatusCode::NOT_FOUND {
            gone = true;
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    }
    assert!(gone, "exec on a stopped sandbox must be not_found");
    h.assert_no_leaks().await;
}

#[tokio::test]
async fn runtime_is_really_in_effect() {
    // A misconfigured daemon must not pass as isolated: check from inside the sandbox.
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
    let v = h.run(&id, &["uname", "-r"]).await;
    let release = v["stdout"].as_str().expect("stdout").trim().to_string();
    match h.runtime {
        Runtime::Runsc => assert!(release.ends_with("-gvisor"), "not gVisor: {release:?}"),
        Runtime::Runc => assert!(
            !release.contains("gvisor"),
            "unexpected gVisor: {release:?}"
        ),
    }
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}
