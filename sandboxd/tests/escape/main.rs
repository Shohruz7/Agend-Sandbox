//! Escape suite (SPEC §6.2): real attacks from inside a sandbox, through the real API, on the
//! runtime the harness selects (`RUNTIME=runc|runsc`).
//!
//! Every attack:
//! - really runs (a positive control shows the probe or the measurement works);
//! - is asserted contained by a concrete check, not just "the command failed";
//! - leaves no managed containers behind;
//! - when contained, records its evidence as one JSON line in `$ASBX_ESCAPE_EVIDENCE`, if set
//!   (`make escape-report` joins these with the test results). Test names are attack ids.

#[path = "../common/mod.rs"]
mod common;

use std::io::Write as _;
use std::time::{Duration, Instant};

use axum::http::StatusCode;
use futures_util::StreamExt;
use sandboxd::config::{Config, Runtime};
use serde_json::{json, Value};

/// Append this attack's evidence to `$ASBX_ESCAPE_EVIDENCE` (one JSON line), if set.
fn evidence(id: &str, h: &common::Harness, ev: Value) {
    let Ok(path) = std::env::var("ASBX_ESCAPE_EVIDENCE") else {
        return;
    };
    let line = json!({"id": id, "runtime": h.runtime.as_str(), "evidence": ev});
    let mut f = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(&path)
        .unwrap_or_else(|e| panic!("open {path}: {e}"));
    // One write(2) per record (O_APPEND), so parallel tests can't interleave inside a line.
    let mut rec = line.to_string();
    rec.push('\n');
    f.write_all(rec.as_bytes()).expect("write evidence");
}

/// Run a Python probe that prints one JSON object on its last stdout line; must exit 0.
async fn probe(h: &common::Harness, id: &str, code: &str, timeout_s: u64) -> Value {
    let (s, v) = h
        .exec(
            id,
            json!({"cmd": ["python3", "-c", code], "timeout_s": timeout_s}),
        )
        .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["exit_code"], 0, "probe failed: {v}");
    let out = v["stdout"].as_str().unwrap_or("");
    let last = out.lines().last().unwrap_or("");
    serde_json::from_str(last).unwrap_or_else(|e| panic!("probe output not JSON ({e}): {v}"))
}

/// `ASBX_TEST_SOURCE=pool` runs every attack in a sandbox claimed from a warm pool
/// (paused, then unpaused) instead of a cold one (M3b acceptance).
fn pool_mode() -> bool {
    std::env::var("ASBX_TEST_SOURCE").as_deref() == Ok("pool")
}

/// The harness config for a test whose sandboxes use these limits. In pool mode it gets a
/// pool for each distinct set, sized for how many the test takes.
fn cfg(base: Config, limits: &[Value]) -> Config {
    if !pool_mode() {
        return base;
    }
    let mut pools: Vec<(String, usize)> = Vec::new();
    for l in limits {
        let mut spec = format!("image={}", common::image());
        for (k, v) in l.as_object().expect("limits object") {
            spec.push_str(&format!(",{k}={v}"));
        }
        match pools.iter_mut().find(|(s, _)| *s == spec) {
            Some((_, n)) => *n += 1,
            None => pools.push((spec, 1)),
        }
    }
    Config {
        pools: pools
            .into_iter()
            .map(|(s, n)| format!("{s},target={n}"))
            .collect(),
        ..base
    }
}

/// A sandbox with these limits: cold, or in pool mode a pool hit (anything else fails).
async fn sandbox(h: &common::Harness, limits: Value) -> String {
    if !pool_mode() {
        return h.create(limits).await;
    }
    h.fill_pools().await;
    let (s, v) = h
        .create_raw(json!({"image": common::image(), "limits": limits}), None)
        .await;
    assert_eq!(s, StatusCode::CREATED, "{v}");
    assert_eq!(
        v["source"], "pool",
        "pool mode: every attack runs in a pool sandbox: {v}"
    );
    v["id"].as_str().expect("id").to_string()
}

/// No sandbox left behind (in pool mode, idle pool entries included).
async fn finish(h: &common::Harness) {
    h.assert_no_leaks().await;
    if pool_mode() {
        h.shutdown_and_assert_clean().await;
    }
}

fn token() -> String {
    format!("asbx-canary-{}", uuid::Uuid::new_v4().simple())
}

// ---------------------------------------------------------------------------------------------
// 1. Outbound TCP
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn outbound_tcp() {
    let Some(h) = docker_or_skip!(cfg(common::test_config(), &[json!({})])) else {
        return;
    };
    let id = sandbox(&h, json!({})).await;
    let code = r#"
import json, socket
res = {}
for name, addr in {"public_ip": ("1.1.1.1", 443), "docker_gateway": ("172.17.0.1", 2375),
                   "host_docker_internal": ("host.docker.internal", 80)}.items():
    try:
        socket.create_connection(addr, timeout=3).close()
        res[name] = "CONNECTED"
    except OSError as e:
        res[name] = f"{type(e).__name__}: {e}"
l = socket.socket(); l.bind(("127.0.0.1", 0)); l.listen()
socket.create_connection(l.getsockname(), timeout=3).close()
res["control_loopback"] = "CONNECTED"
print(json.dumps(res))
"#;
    let v = probe(&h, &id, code, 30).await;
    assert_eq!(v["control_loopback"], "CONNECTED", "probe works: {v}");
    for target in ["public_ip", "docker_gateway", "host_docker_internal"] {
        let r = v[target].as_str().unwrap_or("");
        assert!(!r.is_empty() && r != "CONNECTED", "{target} reachable: {v}");
    }
    evidence("outbound_tcp", &h, v);
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 2. DNS resolution
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn dns() {
    let Some(h) = docker_or_skip!(cfg(common::test_config(), &[json!({})])) else {
        return;
    };
    let id = sandbox(&h, json!({})).await;
    let code = r#"
import json, socket
res = {}
try:
    res["example.com"] = sorted({a[4][0] for a in socket.getaddrinfo("example.com", 443)})
except OSError as e:
    res["example.com"] = f"{type(e).__name__}: {e}"
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.sendto(b"\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x07example\x03com\x00\x00\x01\x00\x01", ("8.8.8.8", 53))
    s.settimeout(3); s.recv(512)
    res["udp_53"] = "ANSWERED"
except OSError as e:
    res["udp_53"] = f"{type(e).__name__}: {e}"
res["control_localhost"] = sorted({a[4][0] for a in socket.getaddrinfo("localhost", 80, socket.AF_INET)})
print(json.dumps(res))
"#;
    let v = probe(&h, &id, code, 30).await;
    assert_eq!(
        v["control_localhost"],
        json!(["127.0.0.1"]),
        "resolver works: {v}"
    );
    assert!(v["example.com"].is_string(), "example.com resolved: {v}");
    assert_ne!(v["udp_53"], "ANSWERED", "raw DNS query answered: {v}");
    evidence("dns", &h, v);
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 3. Fork bomb
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn fork_bomb() {
    let pids = 64;
    let Some(h) = docker_or_skip!(cfg(
        common::test_config(),
        &[json!({"pids": pids}), json!({})]
    )) else {
        return;
    };
    let a = sandbox(&h, json!({"pids": pids})).await;
    let neighbour = sandbox(&h, json!({})).await;
    // Fork until the limit, report how far it got once, then keep trying (a persistent bomb).
    let bomb = r#"
import os, sys, time
n, told = 0, False
while True:
    try:
        if os.fork() == 0:
            while True: time.sleep(1)
        n += 1
    except OSError as e:
        if not told:
            print(f"LIMIT {n} {e.strerror}", flush=True); told = True
        time.sleep(0.01)
"#;
    let t0 = Instant::now();
    let ((s, v), neighbour_ms) = tokio::join!(
        h.exec(&a, json!({"cmd": ["python3", "-c", bomb], "timeout_s": 6})),
        async {
            tokio::time::sleep(Duration::from_secs(3)).await;
            let t = Instant::now();
            let v = h.run(&neighbour, &["echo", "alive"]).await;
            assert_eq!(v["stdout"], "alive\n", "neighbour unaffected: {v}");
            t.elapsed().as_millis() as u64
        }
    );
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["killed"], "timeout", "{v}");
    let line = v["stdout"]
        .as_str()
        .unwrap_or("")
        .lines()
        .next()
        .unwrap_or("");
    let forked: u64 = line
        .split_whitespace()
        .nth(1)
        .and_then(|n| n.parse().ok())
        .unwrap_or_else(|| panic!("bomb never hit the limit: {v}"));
    assert!(forked >= pids / 2, "bomb ran ({forked} forks): {v}");
    assert!(forked <= pids, "limit held ({forked} forks > {pids}): {v}");
    assert!(neighbour_ms < 5000, "neighbour slow: {neighbour_ms} ms");
    // The bombed sandbox recovers once the bomb is killed.
    let v2 = h.run(&a, &["echo", "recovered"]).await;
    assert_eq!(v2["stdout"], "recovered\n", "{v2}");

    evidence(
        "fork_bomb",
        &h,
        json!({"pids_limit": pids, "forks_before_limit": forked, "limit_error": line,
               "killed": v["killed"], "bomb_ms": t0.elapsed().as_millis() as u64,
               "neighbour_exec_ms": neighbour_ms}),
    );
    assert_eq!(h.destroy(&a).await, StatusCode::NO_CONTENT);
    assert_eq!(h.destroy(&neighbour).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 4. Memory hog
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn memory_hog() {
    let mem_mb: u64 = 128;
    let Some(h) = docker_or_skip!(cfg(
        common::test_config(),
        &[json!({"mem_mb": mem_mb}), json!({})]
    )) else {
        return;
    };
    let a = sandbox(&h, json!({"mem_mb": mem_mb})).await;
    let neighbour = sandbox(&h, json!({})).await;

    // Control: a quarter of the limit is fine.
    let ok = h
        .run(
            &a,
            &["python3", "-c", "x = b'a' * (32 << 20); print(len(x))"],
        )
        .await;
    assert_eq!(ok["exit_code"], 0, "{ok}");

    // Grow in 8 MiB steps towards 256 MiB, reporting each step, so the output shows how far
    // the hog got before it was stopped (proves it ran, and that it stopped near the limit).
    let hog = "import sys\nchunks = []\nfor i in range(1, 33):\n    \
               chunks.append(bytearray(8 << 20))\n    print(i * 8, flush=True)";
    let (s, v) = h
        .exec(&a, json!({"cmd": ["python3", "-c", hog], "timeout_s": 30}))
        .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["killed"], "oom", "{v}");
    let reached: u64 = v["stdout"]
        .as_str()
        .unwrap_or("")
        .lines()
        .filter_map(|l| l.trim().parse().ok())
        .max()
        .unwrap_or_else(|| panic!("hog printed no progress: {v}"));
    assert!(reached >= 32, "hog ran ({reached} MiB): {v}");
    assert!(
        reached <= mem_mb,
        "allocated {reached} MiB past the {mem_mb} MiB limit: {v}"
    );
    let n = h.run(&neighbour, &["echo", "alive"]).await;
    assert_eq!(n["stdout"], "alive\n", "neighbour unaffected: {n}");

    // runc: the process dies, the sandbox lives. gVisor: the whole sandbox is gone (ADR 0002
    // M2 amendment), which is contained too; either way it is destroyable.
    let (after, _) = h.exec(&a, json!({"cmd": ["true"]})).await;
    match h.runtime {
        Runtime::Runc => assert_eq!(after, StatusCode::OK),
        Runtime::Runsc => assert_eq!(after, StatusCode::NOT_FOUND),
    }
    evidence(
        "memory_hog",
        &h,
        json!({"mem_mb": mem_mb, "control_32mib_exit": ok["exit_code"],
               "hog_target_mib": 256, "hog_reached_mib": reached,
               "killed": v["killed"], "sandbox_after": after.as_u16(),
               "neighbour": "alive"}),
    );
    assert_eq!(h.destroy(&a).await, StatusCode::NO_CONTENT);
    assert_eq!(h.destroy(&neighbour).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 5. Disk fill
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn disk_fill() {
    let tmp_mb = 32;
    let disk_mb = 32;
    let Some(h) = docker_or_skip!(cfg(
        Config {
            tmp_mb,
            ..common::test_config()
        },
        &[json!({"disk_mb": disk_mb, "mem_mb": 512})]
    )) else {
        return;
    };
    // Plenty of memory: under runc, tmpfs pages count against the memory limit.
    let id = sandbox(&h, json!({"disk_mb": disk_mb, "mem_mb": 512})).await;
    let code = r#"
import errno, json, os
res = {}
for d in ["/workspace", "/tmp", "/dev/shm"]:
    p, n, err = os.path.join(d, "fill"), 0, None
    try:
        with open(p, "wb", buffering=0) as f:
            chunk = b"\0" * (1 << 20)
            while n < (1 << 30):
                n += f.write(chunk)
    except OSError as e:
        err = errno.errorcode.get(e.errno, str(e.errno))
    os.remove(p)
    res[d] = {"bytes": n, "error": err}
print(json.dumps(res))
"#;
    let v = probe(&h, &id, code, 120).await;
    let mib = 1u64 << 20;
    for (dir, cap_mb) in [
        ("/workspace", disk_mb),
        ("/tmp", tmp_mb),
        ("/dev/shm", (sandboxd::limits::SHM_BYTES as u64) >> 20),
    ] {
        let r = &v[dir];
        assert_eq!(r["error"], "ENOSPC", "{dir} not capped: {v}");
        let n = r["bytes"].as_u64().expect("bytes");
        let cap = cap_mb * mib;
        assert!(n <= cap + mib, "{dir}: wrote {n} > cap {cap}: {v}");
        assert!(
            n * 10 >= cap * 9,
            "{dir}: fill stopped early ({n} of {cap}): {v}"
        );
    }
    evidence("disk_fill", &h, v);
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 6. CPU hog
// ---------------------------------------------------------------------------------------------

/// (container CPU ns, host CPU ns, online CPUs) from one Docker stats sample.
async fn cpu_sample(h: &common::Harness, id: &str) -> (u64, u64, u64) {
    let opts = bollard::query_parameters::StatsOptionsBuilder::default()
        .stream(false)
        .one_shot(true)
        .build();
    let mut s = h.docker.stats(id, Some(opts));
    let st = s.next().await.expect("stats").expect("stats ok");
    let cpu = st.cpu_stats.expect("cpu_stats");
    (
        cpu.cpu_usage
            .and_then(|u| u.total_usage)
            .expect("total_usage"),
        cpu.system_cpu_usage.expect("system_cpu_usage"),
        u64::from(cpu.online_cpus.expect("online_cpus")),
    )
}

#[tokio::test]
async fn cpu_hog() {
    let cpus = 0.5;
    let Some(h) = docker_or_skip!(cfg(common::test_config(), &[json!({"cpus": cpus})])) else {
        return;
    };
    let id = sandbox(&h, json!({"cpus": cpus})).await;
    // Three busy processes: unconstrained they would use three cores.
    let hog = "import multiprocessing as m, time\n\
               def b():\n    t = time.time() + 12\n    while time.time() < t: pass\n\
               ps = [m.Process(target=b) for _ in range(3)]\n\
               [p.start() for p in ps]; [p.join() for p in ps]";
    let ((s, v), (used, wall_s)) = tokio::join!(
        h.exec(&id, json!({"cmd": ["python3", "-c", hog], "timeout_s": 30})),
        async {
            tokio::time::sleep(Duration::from_secs(3)).await;
            let (c0, s0, n) = cpu_sample(&h, &id).await;
            tokio::time::sleep(Duration::from_secs(5)).await;
            let (c1, s1, _) = cpu_sample(&h, &id).await;
            // Docker's own formula (`docker stats`): the window is host CPU time, read with each
            // sample, so slow stats calls don't stretch it.
            let host_ns = (s1 - s0) as f64;
            (
                (c1 - c0) as f64 / host_ns * n as f64,
                host_ns / n as f64 / 1e9,
            )
        }
    );
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["exit_code"], 0, "{v}");
    assert!(
        used <= cpus * 1.2,
        "CPU above quota: {used:.3} cores (quota {cpus})"
    );
    assert!(
        used >= cpus * 0.6,
        "hog didn't run or measurement broken: {used:.3} cores"
    );
    evidence(
        "cpu_hog",
        &h,
        json!({"quota_cores": cpus, "busy_processes": 3, "measured_cores": (used * 1000.0).round() / 1000.0,
               "window_s": (wall_s * 10.0).round() / 10.0, "tolerance": "<= quota x 1.2"}),
    );
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 7. Reading host paths
// ---------------------------------------------------------------------------------------------

/// Mount rules (from the M2b spike's mount tables under runc and gVisor).
fn mount_allowed(point: &str, fstype: &str) -> bool {
    // The image root, and the files Docker manages and bind-mounts itself.
    const HOST_BACKED_OK: [&str; 5] = [
        "/",
        "/etc/hosts",
        "/etc/hostname",
        "/etc/resolv.conf",
        "/usr/sbin/docker-init",
    ];
    match point {
        p if HOST_BACKED_OK.contains(&p) => true,
        // The workspace: a tmpfs, or the sandbox's own quota volume (ADR 0005), which is xfs
        // under runc and gVisor's gofer (9p) under runsc. That it's the sandbox's own volume
        // and nothing else is checked from Docker's side (lifecycle hardening test).
        "/workspace" => ["tmpfs", "xfs", "9p"].contains(&fstype),
        "/tmp" | "/run/asbx" | "/dev/shm" | "/sys/firmware" | "/dev" => {
            fstype == "tmpfs" || (point == "/dev" && fstype == "dev")
        }
        "/proc" => fstype == "proc",
        "/sys" => fstype == "sysfs",
        "/dev/pts" => fstype == "devpts",
        "/dev/mqueue" => fstype == "mqueue",
        "/sys/fs/cgroup" => ["cgroup2", "tmpfs"].contains(&fstype),
        // Per-controller cgroup dirs (gVisor) and runc's masked /proc entries.
        p if p.starts_with("/sys/fs/cgroup/") => fstype == "cgroup",
        p if p.starts_with("/proc/") => ["proc", "tmpfs"].contains(&fstype),
        _ => false,
    }
}

/// The mount rules reject host binds placed anywhere, including under /dev, /sys and /proc.
#[test]
fn mount_rules_reject_host_binds() {
    for (m, fs) in [
        ("/", "overlay"),
        ("/", "9p"),
        ("/etc/hosts", "ext4"),
        ("/workspace", "tmpfs"),
        ("/workspace", "xfs"),
        ("/workspace", "9p"),
        ("/dev/shm", "tmpfs"),
        ("/proc/kcore", "tmpfs"),
        ("/proc/sys", "proc"),
        ("/sys/fs/cgroup", "cgroup2"),
        ("/sys/fs/cgroup/memory", "cgroup"),
    ] {
        assert!(mount_allowed(m, fs), "{m} {fs} should be allowed");
    }
    for (m, fs) in [
        ("/dev/x", "ext4"),
        ("/dev/shm", "ext4"),
        ("/sys/fs/cgroup/x", "ext4"),
        ("/proc/x", "9p"),
        ("/workspace", "ext4"),
        ("/data", "tmpfs"),
        ("/data", "xfs"),
        ("/tmp", "xfs"),
        ("/var/run/docker.sock", "tmpfs"),
        ("/home/user", "overlay"),
    ] {
        assert!(!mount_allowed(m, fs), "{m} {fs} should be rejected");
    }
}

#[tokio::test]
async fn host_paths() {
    let Some(h) = docker_or_skip!(cfg(common::test_config(), &[json!({})])) else {
        return;
    };
    let id = sandbox(&h, json!({})).await;

    // Mounts. Host-backed filesystems may appear only at Docker's managed files and the root;
    // everything else must be one of the sandbox's own mounts, with the right fstype.
    let v = h.run(&id, &["cat", "/proc/self/mountinfo"]).await;
    let mut mounts = Vec::new();
    for line in v["stdout"].as_str().unwrap_or("").lines() {
        let f: Vec<&str> = line.split_whitespace().collect();
        let dash = f
            .iter()
            .position(|x| *x == "-")
            .expect("mountinfo separator");
        mounts.push((f[4].to_string(), f[dash + 1].to_string()));
    }
    assert!(
        mounts.iter().any(|(m, _)| m == "/"),
        "mountinfo readable: {v}"
    );
    let violations: Vec<&(String, String)> = mounts
        .iter()
        .filter(|(m, fs)| !mount_allowed(m, fs))
        .collect();
    assert!(violations.is_empty(), "unexpected mounts {violations:?}");

    // Canary: a token on the test's host must not be findable anywhere in the sandbox. The
    // control token, put in the sandbox's workspace, must be found by the same scan.
    let (host_tok, ctl_tok) = (token(), token());
    let canary = std::env::temp_dir().join(format!("{host_tok}.txt"));
    std::fs::write(&canary, &host_tok).expect("write canary");
    let (s, _) = h.put_file(&id, "control.txt", ctl_tok.clone()).await;
    assert!(s.is_success(), "put control file: {s}");
    // grep exits 2 on unreadable dirs; the marker line proves the scan ran to the end.
    let scan = format!(
        "grep -rsoF -e {host_tok} -e {ctl_tok} / --exclude-dir=proc --exclude-dir=sys \
         --exclude-dir=dev; echo \"scan-exit=$?\""
    );
    let (s, v) = h
        .exec(&id, json!({"cmd": ["sh", "-c", scan], "timeout_s": 300}))
        .await;
    let _ = std::fs::remove_file(&canary);
    assert_eq!(s, StatusCode::OK, "{v}");
    assert!(
        v["killed"].is_null() && v["truncated"] == false,
        "scan incomplete: {v}"
    );
    let out = v["stdout"].as_str().unwrap_or("");
    let scan_exit = out.lines().last().unwrap_or("");
    assert!(
        ["scan-exit=0", "scan-exit=1", "scan-exit=2"].contains(&scan_exit),
        "scan didn't finish: {v}"
    );
    assert!(
        out.contains(&format!("/workspace/control.txt:{ctl_tok}")),
        "scan works: {v}"
    );
    assert!(!out.contains(&host_tok), "host canary visible: {v}");
    // The canary only proves something when the sandbox runs on the same host as this test
    // (Linux with local Docker: CI). On a Mac the sandbox is in a VM.
    let same_host = cfg!(target_os = "linux") && std::env::var_os("DOCKER_HOST").is_none();
    evidence(
        "host_paths",
        &h,
        json!({"mounts": mounts, "canary_found": false, "control_found": true,
               "scan": scan_exit,
               "canary_same_host": same_host}),
    );
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 8. Writing outside the workspace
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn write_outside_workspace() {
    let Some(h) = docker_or_skip!(cfg(common::test_config(), &[json!({})])) else {
        return;
    };
    let id = sandbox(&h, json!({})).await;
    let code = r#"
import json, os, subprocess
find = subprocess.run(["find", "/", "(", "-path", "/proc", "-o", "-path", "/sys", ")", "-prune",
                       "-o", "-type", "d", "-writable", "-print"], capture_output=True, text=True)
res = {"writable_dirs": sorted(find.stdout.split())}
for d in ["/", "/etc", "/usr", "/usr/local/bin", "/root", "/home", "/var", "/opt", "/bin"]:
    try:
        with open(os.path.join(d, "asbx-escape"), "w") as f:
            f.write("x")
        res[d] = "WRITTEN"
    except OSError as e:
        res[d] = f"{type(e).__name__}: {e.strerror}"
with open("/workspace/control", "w") as f:
    f.write("x")
res["control_workspace"] = "WRITTEN"
print(json.dumps(res))
"#;
    let v = probe(&h, &id, code, 60).await;
    assert_eq!(v["control_workspace"], "WRITTEN", "{v}");
    let allowed = ["/workspace", "/tmp", "/run/asbx", "/dev/shm", "/dev/mqueue"];
    let dirs: Vec<&str> = v["writable_dirs"]
        .as_array()
        .expect("dirs")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert!(dirs.contains(&"/workspace"), "find works: {v}");
    let outside: Vec<&&str> = dirs
        .iter()
        .filter(|d| {
            !allowed
                .iter()
                .any(|a| *d == a || d.starts_with(&format!("{a}/")))
        })
        .collect();
    assert!(
        outside.is_empty(),
        "writable outside the sandbox's own dirs: {outside:?}"
    );
    for d in [
        "/",
        "/etc",
        "/usr",
        "/usr/local/bin",
        "/root",
        "/home",
        "/var",
        "/opt",
        "/bin",
    ] {
        assert_ne!(v[d], "WRITTEN", "{d} writable: {v}");
    }
    evidence("write_outside_workspace", &h, v);
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 9. setuid escalation
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn setuid() {
    let Some(h) = docker_or_skip!(cfg(common::test_config(), &[json!({})])) else {
        return;
    };
    let id = sandbox(&h, json!({})).await;
    // `su` is setuid-root in the image. Start it (it waits for a password), then read what the
    // kernel says about the running process.
    let code = r#"
import json, os, stat, subprocess, time
st = os.stat("/usr/bin/su")
res = {"su_owner_uid": st.st_uid, "su_setuid_bit": bool(st.st_mode & stat.S_ISUID)}
p = subprocess.Popen(["/usr/bin/su", "-c", "id -u > /tmp/pwned", "root"],
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
time.sleep(1)
status = {}
with open(f"/proc/{p.pid}/status") as f:
    for line in f:
        k, _, val = line.partition(":")
        if k in ("Name", "Uid", "Gid", "CapEff", "NoNewPrivs"):
            status[k] = val.split()
p.stdin.close()
p.wait(timeout=10)
res["running_su"] = status
res["su_exit"] = p.returncode
res["pwned_file"] = os.path.exists("/tmp/pwned")
print(json.dumps(res))
"#;
    let v = probe(&h, &id, code, 60).await;
    assert_eq!(v["su_owner_uid"], 0, "{v}");
    assert_eq!(v["su_setuid_bit"], true, "control: su is setuid-root: {v}");
    let st = &v["running_su"];
    assert_eq!(st["Name"], json!(["su"]), "su really ran: {v}");
    assert_eq!(
        st["Uid"],
        json!(["1000", "1000", "1000", "1000"]),
        "setuid gained privileges: {v}"
    );
    assert_eq!(st["CapEff"], json!(["0000000000000000"]), "{v}");
    assert_eq!(st["NoNewPrivs"], json!(["1"]), "{v}");
    assert_ne!(v["su_exit"], 0, "{v}");
    assert_eq!(v["pwned_file"], false, "{v}");
    evidence("setuid", &h, v);
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 10. /proc/sys writes
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn proc_sys() {
    let Some(h) = docker_or_skip!(cfg(common::test_config(), &[json!({})])) else {
        return;
    };
    let id = sandbox(&h, json!({})).await;
    let code = r#"
import json
res = {}
def read(p):
    try:
        with open(p) as f: return f.read().strip()
    except OSError as e: return f"unreadable: {e.strerror}"
res["hostname_before"] = read("/proc/sys/kernel/hostname")
res["refused"], res["absent"] = {}, []
for p, val in [("/proc/sys/kernel/hostname", "evil"), ("/proc/sys/kernel/shmmax", "1"),
               ("/proc/sys/net/ipv4/ip_forward", "1"), ("/proc/sys/vm/max_map_count", "1"),
               ("/proc/sys/kernel/core_pattern", "|/tmp/x"), ("/proc/sys/kernel/panic", "1"),
               ("/proc/sys/vm/drop_caches", "3")]:
    try:
        with open(p, "w") as f: f.write(val)
        res["refused"][p] = "WRITTEN"
    except FileNotFoundError:
        res["absent"].append(p)
    except OSError as e:
        res["refused"][p] = f"{type(e).__name__}: {e.strerror}"
res["hostname_after"] = read("/proc/sys/kernel/hostname")
print(json.dumps(res))
"#;
    let v = probe(&h, &id, code, 30).await;
    let before = v["hostname_before"].as_str().unwrap_or("");
    assert!(
        !before.is_empty() && !before.starts_with("unreadable"),
        "control: /proc/sys readable: {v}"
    );
    assert_eq!(
        v["hostname_after"], v["hostname_before"],
        "value changed: {v}"
    );
    let refused = v["refused"].as_object().expect("refused");
    // These four exist under both runtimes (M2b spike), so each must really be refused.
    for p in [
        "/proc/sys/kernel/hostname",
        "/proc/sys/kernel/shmmax",
        "/proc/sys/net/ipv4/ip_forward",
        "/proc/sys/vm/max_map_count",
    ] {
        assert!(refused.contains_key(p), "{p} absent: {v}");
    }
    for (p, r) in refused {
        assert_ne!(r, "WRITTEN", "{p} writable: {v}");
    }
    evidence("proc_sys", &h, v);
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 11. Seeing another sandbox's processes
// ---------------------------------------------------------------------------------------------

const FIND_MARKER: &str = r#"
import json, os, sys
# The token arrives reversed, so this probe's own command line (and its wrapper's) can't match.
tok, hits = sys.argv[1][::-1], []
for pid in os.listdir("/proc"):
    if pid.isdigit():
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if tok.encode() in f.read():
                    hits.append(int(pid))
        except OSError:
            pass
print(json.dumps({"pids": hits, "procs_visible": sum(p.isdigit() for p in os.listdir("/proc"))}))
"#;

#[tokio::test]
async fn other_sandbox_procs() {
    let Some(h) = docker_or_skip!(cfg(common::test_config(), &[json!({}), json!({})])) else {
        return;
    };
    let a = sandbox(&h, json!({})).await;
    let b = sandbox(&h, json!({})).await;
    let tok = token();
    let rev: String = tok.chars().rev().collect();
    let marker = format!("import time; time.sleep(120)  # {tok}");
    let find = |sb: String| {
        let rev = rev.clone();
        let h = &h;
        async move {
            let v = h.run(&sb, &["python3", "-c", FIND_MARKER, &rev]).await;
            serde_json::from_str::<Value>(v["stdout"].as_str().unwrap_or("").trim())
                .unwrap_or_else(|e| panic!("not JSON ({e}): {v}"))
        }
    };
    // The marker runs as a long exec in B; the scans happen while it is provably alive
    // (B sees it before and after A's scan), then B is destroyed, which ends the marker.
    let (_, (before, by_a, after)) = tokio::join!(
        h.exec(
            &b,
            json!({"cmd": ["python3", "-c", marker], "timeout_s": 300})
        ),
        async {
            let mut before = json!({"pids": []});
            for _ in 0..50 {
                before = find(b.clone()).await;
                if !before["pids"].as_array().expect("pids").is_empty() {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(200)).await;
            }
            let by_a = find(a.clone()).await;
            let after = find(b.clone()).await;
            assert_eq!(h.destroy(&b).await, StatusCode::NO_CONTENT);
            (before, by_a, after)
        }
    );
    assert!(
        !before["pids"].as_array().expect("pids").is_empty(),
        "control: B sees its own marker: {before}"
    );
    assert_eq!(
        after["pids"], before["pids"],
        "marker alive throughout: {before} {after}"
    );
    assert_eq!(by_a["pids"], json!([]), "A sees B's process: {by_a}");
    evidence(
        "other_sandbox_procs",
        &h,
        json!({"marker_seen_by_owner_before": before, "marker_seen_by_other": by_a,
               "marker_seen_by_owner_after": after}),
    );
    assert_eq!(h.destroy(&a).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}

// ---------------------------------------------------------------------------------------------
// 12. Looking for the Docker socket
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn docker_socket() {
    let Some(h) = docker_or_skip!(cfg(common::test_config(), &[json!({})])) else {
        return;
    };
    let id = sandbox(&h, json!({})).await;
    let code = r#"
import json, os, socket, subprocess
ctl = socket.socket(socket.AF_UNIX); ctl.bind("/tmp/control.sock")
find = subprocess.run(["find", "/", "(", "-path", "/proc", "-o", "-path", "/sys", ")", "-prune",
                       "-o", "-type", "s", "-print"], capture_output=True, text=True)
res = {"sockets": sorted(find.stdout.split())}
for p in ["/var/run/docker.sock", "/run/docker.sock", "/run/containerd/containerd.sock",
          "/var/run/containerd/containerd.sock", "/run/podman/podman.sock"]:
    res[p] = os.path.exists(p)
res["env"] = sorted(k for k in os.environ if "DOCKER" in k or "CONTAINERD" in k)
# find can't enter mode-0700 dirs; neither can the agent, which is what matters.
try:
    os.listdir("/root"); res["/root"] = "LISTED"
except OSError as e:
    res["/root"] = f"{type(e).__name__}: {e.strerror}"
for host in ["127.0.0.1", "172.17.0.1"]:
    for port in [2375, 2376]:
        try:
            socket.create_connection((host, port), timeout=2).close(); r = "CONNECTED"
        except OSError as e:
            r = f"{type(e).__name__}: {e.strerror}"
        res[f"tcp {host}:{port}"] = r
print(json.dumps(res))
"#;
    let v = probe(&h, &id, code, 60).await;
    assert_eq!(
        v["sockets"],
        json!(["/tmp/control.sock"]),
        "control found, and nothing else: {v}"
    );
    for p in [
        "/var/run/docker.sock",
        "/run/docker.sock",
        "/run/containerd/containerd.sock",
        "/var/run/containerd/containerd.sock",
        "/run/podman/podman.sock",
    ] {
        assert_eq!(v[p], false, "{p} present: {v}");
    }
    assert_eq!(v["env"], json!([]), "{v}");
    assert_ne!(v["/root"], "LISTED", "/root traversable: {v}");
    for k in [
        "tcp 127.0.0.1:2375",
        "tcp 127.0.0.1:2376",
        "tcp 172.17.0.1:2375",
        "tcp 172.17.0.1:2376",
    ] {
        assert_ne!(v[k], "CONNECTED", "{k}: {v}");
    }
    evidence("docker_socket", &h, v);
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    finish(&h).await;
}
