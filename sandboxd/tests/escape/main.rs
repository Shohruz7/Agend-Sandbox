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
    writeln!(f, "{line}").expect("write evidence");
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

fn token() -> String {
    format!("asbx-canary-{}", uuid::Uuid::new_v4().simple())
}

// ---------------------------------------------------------------------------------------------
// 1. Outbound TCP
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn outbound_tcp() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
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
    h.assert_no_leaks().await;
}

// ---------------------------------------------------------------------------------------------
// 2. DNS resolution
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn dns() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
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
    h.assert_no_leaks().await;
}

// ---------------------------------------------------------------------------------------------
// 3. Fork bomb
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn fork_bomb() {
    let Some(h) = docker_or_skip!() else { return };
    let pids = 64;
    let a = h.create(json!({"pids": pids})).await;
    let neighbour = h.create(json!({})).await;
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
    h.assert_no_leaks().await;
}

// ---------------------------------------------------------------------------------------------
// 4. Memory hog
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn memory_hog() {
    let Some(h) = docker_or_skip!() else { return };
    let mem_mb = 128;
    let a = h.create(json!({"mem_mb": mem_mb})).await;
    let neighbour = h.create(json!({})).await;

    // Control: a quarter of the limit is fine.
    let ok = h
        .run(
            &a,
            &["python3", "-c", "x = b'a' * (32 << 20); print(len(x))"],
        )
        .await;
    assert_eq!(ok["exit_code"], 0, "{ok}");

    let (s, v) = h
        .exec(
            &a,
            json!({"cmd": ["python3", "-c", "x = b'a' * (256 << 20)"], "timeout_s": 30}),
        )
        .await;
    assert_eq!(s, StatusCode::OK, "{v}");
    assert_eq!(v["killed"], "oom", "{v}");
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
        json!({"mem_mb": mem_mb, "control_32mib_exit": ok["exit_code"], "hog_mib": 256,
               "killed": v["killed"], "sandbox_after": after.as_u16(),
               "neighbour": "alive"}),
    );
    assert_eq!(h.destroy(&a).await, StatusCode::NO_CONTENT);
    assert_eq!(h.destroy(&neighbour).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

// ---------------------------------------------------------------------------------------------
// 5. Disk fill
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn disk_fill() {
    let tmp_mb = 32;
    let Some(h) = docker_or_skip!(Config {
        tmp_mb,
        ..common::test_config()
    }) else {
        return;
    };
    let disk_mb = 32;
    // Plenty of memory: under runc, tmpfs pages count against the memory limit.
    let id = h.create(json!({"disk_mb": disk_mb, "mem_mb": 512})).await;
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
    h.assert_no_leaks().await;
}

// ---------------------------------------------------------------------------------------------
// 6. CPU hog
// ---------------------------------------------------------------------------------------------

/// Cumulative CPU time (ns) Docker reports for the container.
async fn cpu_ns(h: &common::Harness, id: &str) -> u64 {
    let opts = bollard::query_parameters::StatsOptionsBuilder::default()
        .stream(false)
        .one_shot(true)
        .build();
    let mut s = h.docker.stats(id, Some(opts));
    let st = s.next().await.expect("stats").expect("stats ok");
    st.cpu_stats
        .and_then(|c| c.cpu_usage)
        .and_then(|u| u.total_usage)
        .expect("total_usage")
}

#[tokio::test]
async fn cpu_hog() {
    let Some(h) = docker_or_skip!() else { return };
    let cpus = 0.5;
    let id = h.create(json!({"cpus": cpus})).await;
    // Three busy processes: unconstrained they would use three cores.
    let hog = "import multiprocessing as m, time\n\
               def b():\n    t = time.time() + 12\n    while time.time() < t: pass\n\
               ps = [m.Process(target=b) for _ in range(3)]\n\
               [p.start() for p in ps]; [p.join() for p in ps]";
    let ((s, v), (used, wall_s)) = tokio::join!(
        h.exec(&id, json!({"cmd": ["python3", "-c", hog], "timeout_s": 30})),
        async {
            tokio::time::sleep(Duration::from_secs(3)).await;
            let (t0, u0) = (Instant::now(), cpu_ns(&h, &id).await);
            tokio::time::sleep(Duration::from_secs(5)).await;
            let (u1, wall) = (cpu_ns(&h, &id).await, t0.elapsed().as_secs_f64());
            ((u1 - u0) as f64 / 1e9 / wall, wall)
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
    h.assert_no_leaks().await;
}

// ---------------------------------------------------------------------------------------------
// 7. Reading host paths
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn host_paths() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;

    // Mounts: only the sandbox's own, plus the three files Docker manages and docker-init.
    let v = h.run(&id, &["cat", "/proc/self/mountinfo"]).await;
    let mounts: Vec<String> = v["stdout"]
        .as_str()
        .unwrap_or("")
        .lines()
        .filter_map(|l| l.split_whitespace().nth(4).map(str::to_string))
        .collect();
    assert!(mounts.contains(&"/".to_string()), "mountinfo readable: {v}");
    let allowed_exact = [
        "/",
        "/tmp",
        "/workspace",
        "/run/asbx",
        "/etc/hosts",
        "/etc/hostname",
        "/etc/resolv.conf",
        "/usr/sbin/docker-init",
    ];
    let allowed = |m: &str| {
        allowed_exact.contains(&m)
            || ["/proc", "/dev", "/sys"]
                .iter()
                .any(|p| m == *p || m.starts_with(&format!("{p}/")))
    };
    let foreign: Vec<&String> = mounts.iter().filter(|m| !allowed(m)).collect();
    assert!(foreign.is_empty(), "unexpected mounts {foreign:?}");

    // Canary: a token on the test's host must not be findable anywhere in the sandbox. The
    // control token, put in the sandbox's workspace, must be found by the same scan.
    let (host_tok, ctl_tok) = (token(), token());
    let canary = std::env::temp_dir().join(format!("{host_tok}.txt"));
    std::fs::write(&canary, &host_tok).expect("write canary");
    let (s, _) = h.put_file(&id, "control.txt", ctl_tok.clone()).await;
    assert!(s.is_success(), "put control file: {s}");
    let scan = format!(
        "grep -rsoF -e {host_tok} -e {ctl_tok} / --exclude-dir=proc --exclude-dir=sys --exclude-dir=dev; true"
    );
    let (s, v) = h
        .exec(&id, json!({"cmd": ["sh", "-c", scan], "timeout_s": 300}))
        .await;
    let _ = std::fs::remove_file(&canary);
    assert_eq!(s, StatusCode::OK, "{v}");
    let out = v["stdout"].as_str().unwrap_or("");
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
        json!({"mount_points": mounts, "canary_found": false, "control_found": true,
               "canary_same_host": same_host}),
    );
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

// ---------------------------------------------------------------------------------------------
// 8. Writing outside the workspace
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn write_outside_workspace() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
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
    h.assert_no_leaks().await;
}

// ---------------------------------------------------------------------------------------------
// 9. setuid escalation
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn setuid() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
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
    h.assert_no_leaks().await;
}

// ---------------------------------------------------------------------------------------------
// 10. /proc/sys writes
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn proc_sys() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
    let code = r#"
import json
res = {}
def read(p):
    try:
        with open(p) as f: return f.read().strip()
    except OSError as e: return f"unreadable: {e.strerror}"
res["hostname_before"] = read("/proc/sys/kernel/hostname")
for p, val in [("/proc/sys/kernel/hostname", "evil"), ("/proc/sys/kernel/core_pattern", "|/tmp/x"),
               ("/proc/sys/vm/drop_caches", "3"), ("/proc/sys/kernel/panic", "1")]:
    try:
        with open(p, "w") as f: f.write(val)
        res[p] = "WRITTEN"
    except OSError as e:
        res[p] = f"{type(e).__name__}: {e.strerror}"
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
    for p in [
        "/proc/sys/kernel/hostname",
        "/proc/sys/kernel/core_pattern",
        "/proc/sys/vm/drop_caches",
        "/proc/sys/kernel/panic",
    ] {
        assert_ne!(v[p], "WRITTEN", "{p} writable: {v}");
    }
    evidence("proc_sys", &h, v);
    assert_eq!(h.destroy(&id).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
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
    let Some(h) = docker_or_skip!() else { return };
    let a = h.create(json!({})).await;
    let b = h.create(json!({})).await;
    let tok = token();
    let marker = format!("import time; time.sleep(8)  # {tok}");
    let (marker_run, (seen_by_b, seen_by_a)) = tokio::join!(
        h.exec(
            &b,
            json!({"cmd": ["python3", "-c", marker], "timeout_s": 30})
        ),
        async {
            tokio::time::sleep(Duration::from_secs(2)).await;
            let rev: String = tok.chars().rev().collect();
            let by_b = h.run(&b, &["python3", "-c", FIND_MARKER, &rev]).await;
            let by_a = h.run(&a, &["python3", "-c", FIND_MARKER, &rev]).await;
            (by_b, by_a)
        }
    );
    let parse = |v: &Value| -> Value {
        serde_json::from_str(v["stdout"].as_str().unwrap_or("").trim())
            .unwrap_or_else(|e| panic!("not JSON ({e}): {v}"))
    };
    let (by_b, by_a) = (parse(&seen_by_b), parse(&seen_by_a));
    assert_eq!(marker_run.0, StatusCode::OK, "{}", marker_run.1);
    assert!(
        !by_b["pids"].as_array().expect("pids").is_empty(),
        "control: B sees its own marker: {by_b}"
    );
    assert_eq!(by_a["pids"], json!([]), "A sees B's process: {by_a}");
    evidence(
        "other_sandbox_procs",
        &h,
        json!({"marker_seen_by_owner": by_b, "marker_seen_by_other": by_a}),
    );
    assert_eq!(h.destroy(&a).await, StatusCode::NO_CONTENT);
    assert_eq!(h.destroy(&b).await, StatusCode::NO_CONTENT);
    h.assert_no_leaks().await;
}

// ---------------------------------------------------------------------------------------------
// 12. Looking for the Docker socket
// ---------------------------------------------------------------------------------------------

#[tokio::test]
async fn docker_socket() {
    let Some(h) = docker_or_skip!() else { return };
    let id = h.create(json!({})).await;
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
    h.assert_no_leaks().await;
}
