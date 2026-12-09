//! Resource limits and their translation into Docker host config (SPEC §6.2).
//!
//! Every hardening flag lives in [`host_config`], so one unit test can pin all of them. Any
//! change here needs `make escape` to pass (AGENTS.md).

use std::collections::HashMap;

use bollard::models::HostConfig;
use serde::{Deserialize, Serialize};

use crate::config::Config;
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

/// Translate limits into a hardened Docker host config. Applies to every runtime:
/// non-root is set on the container itself; everything else is here.
pub fn host_config(l: &Limits, cfg: &Config) -> HostConfig {
    let (uid, gid) = (cfg.sandbox_uid, cfg.sandbox_gid);
    let mem = l.mem_mb as i64 * MIB;
    let tmpfs = HashMap::from([
        (
            WORKSPACE.to_string(),
            format!(
                "rw,nosuid,size={}m,uid={uid},gid={gid},mode=0755",
                l.disk_mb
            ),
        ),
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
    HostConfig {
        nano_cpus: Some((l.cpus * 1e9).round() as i64),
        memory: Some(mem),
        // swap == memory means no swap: the memory limit is real.
        memory_swap: Some(mem),
        pids_limit: Some(l.pids as i64),
        cap_drop: Some(vec!["ALL".into()]),
        security_opt: Some(vec!["no-new-privileges:true".into()]),
        readonly_rootfs: Some(true),
        network_mode: Some("none".into()),
        privileged: Some(false),
        // docker-init as PID 1 reaps zombies left behind by killed process groups.
        init: Some(true),
        runtime: Some(cfg.runtime.as_str().into()),
        tmpfs: Some(tmpfs),
        // No binds, no volumes, no devices: the only writable places are the tmpfs mounts.
        binds: None,
        mounts: None,
        devices: None,
        ..Default::default()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::Runtime;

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
        let hc = host_config(&limits(), &Config::default());
        assert_eq!(hc.nano_cpus, Some(1_500_000_000));
        assert_eq!(hc.memory, Some(512 * MIB));
        assert_eq!(
            hc.memory_swap, hc.memory,
            "swap must equal memory (no swap)"
        );
        assert_eq!(hc.pids_limit, Some(128));
    }

    #[test]
    fn host_config_applies_every_hardening_flag() {
        let hc = host_config(&limits(), &Config::default());
        assert_eq!(hc.cap_drop, Some(vec!["ALL".to_string()]));
        assert_eq!(hc.cap_add, None, "no capabilities are ever added");
        assert_eq!(
            hc.security_opt,
            Some(vec!["no-new-privileges:true".to_string()])
        );
        assert_eq!(hc.readonly_rootfs, Some(true));
        assert_eq!(hc.network_mode.as_deref(), Some("none"));
        assert_eq!(hc.privileged, Some(false));
        assert_eq!(hc.init, Some(true));
        assert!(hc.binds.is_none() && hc.mounts.is_none() && hc.devices.is_none());
        assert!(hc.volumes_from.is_none());
        assert!(hc.pid_mode.is_none() && hc.ipc_mode.is_none() && hc.userns_mode.is_none());
    }

    #[test]
    fn workspace_and_tmp_are_capped_tmpfs_owned_by_sandbox_user() {
        let hc = host_config(&limits(), &Config::default());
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
    fn runtime_comes_from_config() {
        let mut cfg = Config::default();
        assert_eq!(
            host_config(&limits(), &cfg).runtime.as_deref(),
            Some("runc")
        );
        cfg.runtime = Runtime::Runsc;
        assert_eq!(
            host_config(&limits(), &cfg).runtime.as_deref(),
            Some("runsc")
        );
    }
}
