//! Resource limits and their translation into Docker host config (SPEC §6.2).
//!
//! Every hardening flag lives in [`host_config`], so one unit test can pin all of them. Any
//! change here needs `make escape` to pass (AGENTS.md).

use std::collections::HashMap;

use bollard::models::{HostConfig, Mount, MountType, MountVolumeOptions, ResourcesUlimits};
use serde::{Deserialize, Serialize};

use crate::config::{Config, Runtime};
use crate::error::{Error, Result};

/// Mount point of the writable workspace inside every sandbox.
pub const WORKSPACE: &str = "/workspace";

/// Small private tmpfs for sandboxd's exec bookkeeping (pidfiles, OOM markers), separate
/// from `/tmp` so sandbox code filling `/tmp` can't break the timeout kill.
pub const CONTROL_DIR: &str = "/run/asbx";
const CONTROL_DIR_SIZE: &str = "1m";

/// Limits as a create request may send them; missing fields take the configured defaults.
#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LimitsRequest {
    pub cpus: Option<f64>,
    pub mem_mb: Option<u64>,
    pub pids: Option<u64>,
    pub disk_mb: Option<u64>,
}

/// Fully resolved, validated limits.
#[derive(Debug, Clone, Copy, PartialEq, Serialize)]
pub struct Limits {
    pub cpus: f64,
    pub mem_mb: u64,
    pub pids: u64,
    pub disk_mb: u64,
}

// Below these a sandbox can't run a shell, and the numbers are almost certainly a client bug.
const MIN_MEM_MB: u64 = 16;
const MIN_PIDS: u64 = 8;
const MIN_DISK_MB: u64 = 1;

impl LimitsRequest {
    /// Apply defaults, then validate against the configured bounds.
    pub fn resolve(&self, cfg: &Config) -> Result<Limits> {
        let l = Limits {
            cpus: self.cpus.unwrap_or(cfg.default_cpus),
            mem_mb: self.mem_mb.unwrap_or(cfg.default_mem_mb),
            pids: self.pids.unwrap_or(cfg.default_pids),
            disk_mb: self.disk_mb.unwrap_or(cfg.default_disk_mb),
        };
        if !l.cpus.is_finite() || l.cpus < 0.01 {
            return Err(Error::InvalidRequest("limits.cpus must be >= 0.01".into()));
        }
        if l.mem_mb < MIN_MEM_MB {
            return Err(Error::InvalidRequest(format!(
                "limits.mem_mb must be >= {MIN_MEM_MB}"
            )));
        }
        if l.pids < MIN_PIDS {
            return Err(Error::InvalidRequest(format!(
                "limits.pids must be >= {MIN_PIDS}"
            )));
        }
        if l.disk_mb < MIN_DISK_MB {
            return Err(Error::InvalidRequest(format!(
                "limits.disk_mb must be >= {MIN_DISK_MB}"
            )));
        }
        let over = |name: &str, got: String, max: String| {
            Err(Error::LimitExceeded(format!(
                "limits.{name}={got} is above the maximum {max}"
            )))
        };
        if l.cpus > cfg.max_cpus {
            return over("cpus", l.cpus.to_string(), cfg.max_cpus.to_string());
        }
        if l.mem_mb > cfg.max_mem_mb {
            return over("mem_mb", l.mem_mb.to_string(), cfg.max_mem_mb.to_string());
        }
        if l.pids > cfg.max_pids {
            return over("pids", l.pids.to_string(), cfg.max_pids.to_string());
        }
        if l.disk_mb > cfg.max_disk_mb {
            return over(
                "disk_mb",
                l.disk_mb.to_string(),
                cfg.max_disk_mb.to_string(),
            );
        }
        Ok(l)
    }
}

const MIB: i64 = 1024 * 1024;
/// `/dev/shm` size. Python `multiprocessing` needs a writable `/dev/shm`, so it stays, but its
/// size is pinned here (Docker's default, 64 MiB) rather than left to the daemon's config.
pub const SHM_BYTES: i64 = 64 * MIB;

/// gVisor's own host threads (an idle sandbox uses ~33) plus ~3 per sandbox process,
/// measured in the M2 spike (docs/progress/M2-isolation/decisions.md), with headroom.
const GVISOR_HOST_PIDS_BASE: i64 = 128;
const GVISOR_HOST_PIDS_PER_PROCESS: i64 = 4;

/// How the `pids` limit is enforced for each runtime.
///
/// - runc: the container's pids cgroup counts sandbox processes directly.
/// - runsc: the host pids cgroup counts gVisor's own threads, and gVisor doesn't apply it
///   inside, so hitting it crashes the sandbox. The sandbox's process limit is instead
///   `RLIMIT_NPROC`, which gVisor's kernel enforces per sandbox ("Cannot fork"), and the
///   host limit becomes a generous budget for gVisor itself. Never `nproc` under runc: there
///   it counts every uid-1000 process on the host, across all sandboxes.
fn process_limits(pids: u64, runtime: Runtime) -> (i64, Option<Vec<ResourcesUlimits>>) {
    let pids = pids as i64;
    match runtime {
        Runtime::Runc => (pids, None),
        Runtime::Runsc => (
            GVISOR_HOST_PIDS_BASE + GVISOR_HOST_PIDS_PER_PROCESS * pids,
            Some(vec![ResourcesUlimits {
                name: Some("nproc".into()),
                soft: Some(pids),
                hard: Some(pids),
            }]),
        ),
    }
}

/// Host threads a sandbox with this `pids` limit may use (its host pids cgroup limit).
pub(crate) fn host_threads(pids: u64, runtime: Runtime) -> u64 {
    process_limits(pids, runtime).0 as u64
}

/// Translate limits into a hardened Docker host config. Applies to every runtime:
/// non-root is set on the container itself; everything else is here.
/// The subdirectory of a workspace volume that is mounted as `/workspace` (owned by the
/// sandbox user; the volume root is root's). ADR 0005.
pub const WORKSPACE_SUBDIR: &str = "w";

/// `workspace_volume`: the sandbox's own workspace volume (`--workspace volume`), mounted at
/// `/workspace`; `None` for the tmpfs workspace.
pub fn host_config(l: &Limits, cfg: &Config, workspace_volume: Option<&str>) -> HostConfig {
    let (uid, gid) = (cfg.sandbox_uid, cfg.sandbox_gid);
    let mem = l.mem_mb as i64 * MIB;
    let mut tmpfs = HashMap::from([
        (
            "/tmp".to_string(),
            format!(
                "rw,nosuid,nodev,size={}m,uid={uid},gid={gid},mode=1777",
                cfg.tmp_mb
            ),
        ),
        (
            CONTROL_DIR.to_string(),
            format!("rw,nosuid,nodev,noexec,size={CONTROL_DIR_SIZE},uid={uid},gid={gid},mode=0700"),
        ),
    ]);
    // The workspace: its own quota-capped volume (exec allowed; the filesystem is mounted
    // nosuid on the host), or a memory-backed tmpfs (Docker's default makes it noexec).
    let mounts = match workspace_volume {
        Some(volume) => Some(vec![Mount {
            target: Some(WORKSPACE.into()),
            source: Some(volume.into()),
            typ: Some(MountType::VOLUME),
            read_only: Some(false),
            volume_options: Some(MountVolumeOptions {
                no_copy: Some(true),
                subpath: Some(WORKSPACE_SUBDIR.into()),
                ..Default::default()
            }),
            ..Default::default()
        }]),
        None => {
            tmpfs.insert(
                WORKSPACE.to_string(),
                format!(
                    "rw,nosuid,size={}m,uid={uid},gid={gid},mode=0755",
                    l.disk_mb
                ),
            );
            None
        }
    };
    let (pids_limit, ulimits) = process_limits(l.pids, cfg.runtime);
    HostConfig {
        nano_cpus: Some((l.cpus * 1e9).round() as i64),
        memory: Some(mem),
        // swap == memory means no swap: the memory limit is real.
        memory_swap: Some(mem),
        pids_limit: Some(pids_limit),
        ulimits,
        cap_drop: Some(vec!["ALL".into()]),
        security_opt: Some(vec!["no-new-privileges:true".into()]),
        readonly_rootfs: Some(true),
        network_mode: Some("none".into()),
        privileged: Some(false),
        // docker-init as PID 1 reaps zombies left behind by killed process groups.
        init: Some(true),
        runtime: Some(cfg.runtime.as_str().into()),
        tmpfs: Some(tmpfs),
        shm_size: Some(SHM_BYTES),
        // No binds and no devices. The only writable places are the tmpfs mounts and, in
        // volume mode, the sandbox's own workspace volume.
        binds: None,
        mounts,
        devices: None,
        ..Default::default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn limits() -> Limits {
        Limits {
            cpus: 1.5,
            mem_mb: 512,
            pids: 128,
            disk_mb: 256,
        }
    }

    #[test]
    fn defaults_fill_missing_fields() {
        let cfg = Config::default();
        let l = LimitsRequest {
            mem_mb: Some(256),
            ..Default::default()
        }
        .resolve(&cfg)
        .expect("valid");
        assert_eq!(l.mem_mb, 256);
        assert_eq!(l.cpus, cfg.default_cpus);
        assert_eq!(l.pids, cfg.default_pids);
        assert_eq!(l.disk_mb, cfg.default_disk_mb);
    }

    #[test]
    fn above_maximum_is_limit_exceeded() {
        let cfg = Config::default();
        for req in [
            LimitsRequest {
                cpus: Some(cfg.max_cpus + 1.0),
                ..Default::default()
            },
            LimitsRequest {
                mem_mb: Some(cfg.max_mem_mb + 1),
                ..Default::default()
            },
            LimitsRequest {
                pids: Some(cfg.max_pids + 1),
                ..Default::default()
            },
            LimitsRequest {
                disk_mb: Some(cfg.max_disk_mb + 1),
                ..Default::default()
            },
        ] {
            let err = req.resolve(&cfg).expect_err("over max");
            assert_eq!(err.code(), "limit_exceeded", "{req:?}");
        }
    }

    #[test]
    fn nonsense_values_are_invalid_request() {
        let cfg = Config::default();
        for req in [
            LimitsRequest {
                cpus: Some(0.0),
                ..Default::default()
            },
            LimitsRequest {
                cpus: Some(f64::NAN),
                ..Default::default()
            },
            LimitsRequest {
                mem_mb: Some(1),
                ..Default::default()
            },
            LimitsRequest {
                pids: Some(1),
                ..Default::default()
            },
            LimitsRequest {
                disk_mb: Some(0),
                ..Default::default()
            },
        ] {
            let err = req.resolve(&cfg).expect_err("invalid");
            assert_eq!(err.code(), "invalid_request", "{req:?}");
        }
    }

    #[test]
    fn host_config_sets_every_limit() {
        let cfg = Config {
            runtime: Runtime::Runc,
            ..Config::default()
        };
        let hc = host_config(&limits(), &cfg, None);
        assert_eq!(hc.nano_cpus, Some(1_500_000_000));
        assert_eq!(hc.memory, Some(512 * MIB));
        assert_eq!(
            hc.memory_swap, hc.memory,
            "swap must equal memory (no swap)"
        );
        assert_eq!(hc.pids_limit, Some(128));
    }

    #[test]
    fn runc_limits_pids_with_the_cgroup_only() {
        let cfg = Config {
            runtime: Runtime::Runc,
            ..Config::default()
        };
        let hc = host_config(&limits(), &cfg, None);
        assert_eq!(hc.pids_limit, Some(128));
        assert_eq!(hc.ulimits, None, "nproc under runc would count host-wide");
    }

    #[test]
    fn runsc_limits_processes_inside_gvisor_and_budgets_its_threads() {
        let cfg = Config {
            runtime: Runtime::Runsc,
            ..Config::default()
        };
        let hc = host_config(&limits(), &cfg, None);
        let u = hc.ulimits.expect("ulimits");
        assert_eq!(u.len(), 1);
        assert_eq!(u[0].name.as_deref(), Some("nproc"));
        assert_eq!((u[0].soft, u[0].hard), (Some(128), Some(128)));
        assert_eq!(hc.pids_limit, Some(128 + 4 * 128));
    }

    #[test]
    fn host_config_applies_every_hardening_flag() {
        let hc = host_config(&limits(), &Config::default(), None);
        assert_eq!(hc.cap_drop, Some(vec!["ALL".to_string()]));
        assert_eq!(hc.cap_add, None, "no capabilities are ever added");
        assert_eq!(
            hc.security_opt,
            Some(vec!["no-new-privileges:true".to_string()])
        );
        assert_eq!(hc.readonly_rootfs, Some(true));
        assert_eq!(
            hc.shm_size,
            Some(64 * 1024 * 1024),
            "/dev/shm capped explicitly"
        );
        assert_eq!(hc.network_mode.as_deref(), Some("none"));
        assert_eq!(hc.privileged, Some(false));
        assert_eq!(hc.init, Some(true));
        assert!(hc.binds.is_none() && hc.mounts.is_none() && hc.devices.is_none());
        assert!(hc.volumes_from.is_none());
        assert!(hc.pid_mode.is_none() && hc.ipc_mode.is_none() && hc.userns_mode.is_none());
    }

    #[test]
    fn workspace_and_tmp_are_capped_tmpfs_owned_by_sandbox_user() {
        let hc = host_config(&limits(), &Config::default(), None);
        let tmpfs = hc.tmpfs.expect("tmpfs");
        assert_eq!(tmpfs.len(), 3);
        let ws = &tmpfs[WORKSPACE];
        assert!(ws.contains("size=256m"), "{ws}");
        assert!(ws.contains("uid=1000") && ws.contains("gid=1000"), "{ws}");
        assert!(ws.contains("nosuid"), "{ws}");
        let tmp = &tmpfs["/tmp"];
        assert!(tmp.contains("size=256m") && tmp.contains("nosuid") && tmp.contains("nodev"));
        let ctl = &tmpfs[CONTROL_DIR];
        assert!(ctl.contains("size=1m") && ctl.contains("noexec") && ctl.contains("mode=0700"));
    }

    #[test]
    fn a_volume_workspace_replaces_the_workspace_tmpfs() {
        let hc = host_config(&limits(), &Config::default(), Some("asbx-x"));
        let tmpfs = hc.tmpfs.expect("tmpfs");
        assert!(!tmpfs.contains_key(WORKSPACE));
        assert!(tmpfs.contains_key("/tmp") && tmpfs.contains_key(CONTROL_DIR));
        let mounts = hc.mounts.expect("mounts");
        assert_eq!(mounts.len(), 1);
        let m = &mounts[0];
        assert_eq!(m.typ, Some(MountType::VOLUME));
        assert_eq!(
            (m.target.as_deref(), m.source.as_deref()),
            (Some(WORKSPACE), Some("asbx-x"))
        );
        let o = m.volume_options.as_ref().expect("volume options");
        assert_eq!(o.subpath.as_deref(), Some(WORKSPACE_SUBDIR));
        assert_eq!(o.no_copy, Some(true));
        assert!(hc.binds.is_none(), "never a bind mount");
    }

    #[test]
    fn runtime_comes_from_config() {
        let mut cfg = Config {
            runtime: Runtime::Runc,
            ..Config::default()
        };
        assert_eq!(
            host_config(&limits(), &cfg, None).runtime.as_deref(),
            Some("runc")
        );
        cfg.runtime = Runtime::Runsc;
        assert_eq!(
            host_config(&limits(), &cfg, None).runtime.as_deref(),
            Some("runsc")
        );
    }
}
