//! Request bodies and their validation into backend specs.

use std::collections::BTreeMap;
use std::time::Duration;

use bytes::Bytes;
use serde::Deserialize;

use crate::backend::{ExecSpec, SandboxSpec};
use crate::config::Config;
use crate::error::{Error, Result};
use crate::limits::LimitsRequest;
use crate::paths;

const MAX_LABELS: usize = 32;
const MAX_ENV: usize = 256;
const MAX_ARGS: usize = 4096;

/// `POST /v1/sandboxes`. Unknown fields (e.g. `from_snapshot`, which arrives in M3) are
/// rejected rather than silently ignored.
#[derive(Debug, Clone, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CreateRequest {
    pub image: String,
    #[serde(default)]
    pub limits: LimitsRequest,
    #[serde(default)]
    pub network: Option<String>,
    #[serde(default)]
    pub ttl_s: Option<u64>,
    #[serde(default)]
    pub labels: BTreeMap<String, String>,
    /// Restore this snapshot into the new sandbox's workspace before returning (ADR 0005).
    #[serde(default)]
    pub from_snapshot: Option<String>,
}

impl CreateRequest {
    pub fn to_spec(&self, cfg: &Config) -> Result<SandboxSpec> {
        let image = self.image.trim();
        if image.is_empty()
            || image.len() > 512
            || image.chars().any(|c| c.is_whitespace() || c.is_control())
        {
            return Err(Error::InvalidRequest(
                "image must be a non-empty image reference".into(),
            ));
        }
        match self.network.as_deref() {
            None | Some("none") => {}
            Some(other) => {
                return Err(Error::InvalidRequest(format!(
                    "network {other:?} is not supported; sandboxes have no network (ADR 0010)"
                )))
            }
        }
        let ttl_s = resolve_ttl(self.ttl_s, cfg)?;
        if self.labels.len() > MAX_LABELS {
            return Err(Error::InvalidRequest(format!(
                "at most {MAX_LABELS} labels"
            )));
        }
        for (k, v) in &self.labels {
            let key_ok = !k.is_empty()
                && k.len() <= 63
                && k.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'));
            if !key_ok {
                return Err(Error::InvalidRequest(format!(
                    "label key {k:?} must be 1-63 chars of [A-Za-z0-9._-]"
                )));
            }
            if v.len() > 256 || v.chars().any(char::is_control) {
                return Err(Error::InvalidRequest(format!(
                    "label {k:?}: value must be <= 256 chars without control characters"
                )));
            }
        }
        Ok(SandboxSpec {
            image: image.to_string(),
            limits: self.limits.resolve(cfg)?,
            ttl_s,
            labels: self.labels.clone(),
            pool: None,
        })
    }
}

/// A requested lease TTL, defaulted and bounded like on create.
fn resolve_ttl(ttl_s: Option<u64>, cfg: &Config) -> Result<u64> {
    let ttl_s = ttl_s.unwrap_or(cfg.default_ttl_s);
    if ttl_s == 0 {
        return Err(Error::InvalidRequest("ttl_s must be > 0".into()));
    }
    if ttl_s > cfg.max_ttl_s {
        return Err(Error::LimitExceeded(format!(
            "ttl_s={ttl_s} is above the maximum {}",
            cfg.max_ttl_s
        )));
    }
    Ok(ttl_s)
}

/// `POST /v1/sandboxes/{id}/lease`. The body is optional; without `ttl_s` the lease is
/// extended by the default TTL.
#[derive(Debug, Clone, Default, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LeaseRequest {
    #[serde(default)]
    pub ttl_s: Option<u64>,
}

impl LeaseRequest {
    pub fn ttl_s(&self, cfg: &Config) -> Result<u64> {
        resolve_ttl(self.ttl_s, cfg)
    }
}

/// `POST /v1/sandboxes/{id}/exec`.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExecRequest {
    pub cmd: Vec<String>,
    #[serde(default)]
    pub cwd: Option<String>,
    #[serde(default)]
    pub env: BTreeMap<String, String>,
    #[serde(default)]
    pub timeout_s: Option<f64>,
    #[serde(default)]
    pub stdin: Option<String>,
    #[serde(default)]
    pub max_output_bytes: Option<usize>,
}

fn valid_env_key(k: &str) -> bool {
    let mut bytes = k.bytes();
    matches!(bytes.next(), Some(b) if b.is_ascii_alphabetic() || b == b'_')
        && bytes.all(|b| b.is_ascii_alphanumeric() || b == b'_')
        && k.len() <= 128
}

impl ExecRequest {
    pub fn to_spec(self, cfg: &Config) -> Result<ExecSpec> {
        if self.cmd.is_empty() || self.cmd[0].is_empty() {
            return Err(Error::InvalidRequest(
                "cmd must be a non-empty argv list".into(),
            ));
        }
        if self.cmd.len() > MAX_ARGS {
            return Err(Error::InvalidRequest(format!(
                "cmd has more than {MAX_ARGS} arguments"
            )));
        }
        if self.cmd.iter().any(|a| a.contains('\0')) {
            return Err(Error::InvalidRequest(
                "cmd arguments must not contain NUL".into(),
            ));
        }
        let cwd = paths::confine(self.cwd.as_deref().unwrap_or(""))?;
        if self.env.len() > MAX_ENV {
            return Err(Error::InvalidRequest(format!(
                "at most {MAX_ENV} env variables"
            )));
        }
        for (k, v) in &self.env {
            if !valid_env_key(k) {
                return Err(Error::InvalidRequest(format!(
                    "env key {k:?} must match [A-Za-z_][A-Za-z0-9_]*"
                )));
            }
            if v.contains('\0') {
                return Err(Error::InvalidRequest(format!(
                    "env {k}: value contains NUL"
                )));
            }
        }
        let timeout_s = self.timeout_s.unwrap_or(cfg.default_timeout_s as f64);
        if !timeout_s.is_finite() || timeout_s <= 0.0 {
            return Err(Error::InvalidRequest("timeout_s must be > 0".into()));
        }
        if timeout_s > cfg.max_timeout_s as f64 {
            return Err(Error::LimitExceeded(format!(
                "timeout_s={timeout_s} is above the maximum {}",
                cfg.max_timeout_s
            )));
        }
        let max_output_bytes = self
            .max_output_bytes
            .unwrap_or(cfg.default_max_output_bytes);
        if max_output_bytes > cfg.max_output_bytes_cap {
            return Err(Error::LimitExceeded(format!(
                "max_output_bytes={max_output_bytes} is above the maximum {}",
                cfg.max_output_bytes_cap
            )));
        }
        if let Some(s) = &self.stdin {
            if s.len() > cfg.max_file_bytes {
                return Err(Error::TooLarge(format!(
                    "stdin is larger than the {}-byte limit",
                    cfg.max_file_bytes
                )));
            }
        }
        Ok(ExecSpec {
            cmd: self.cmd,
            cwd,
            env: self.env,
            timeout: Duration::from_secs_f64(timeout_s),
            stdin: self.stdin.map(Bytes::from),
            max_output_bytes,
        })
    }
}

/// `?path=` on the file endpoints.
#[derive(Debug, Deserialize)]
pub struct FileQuery {
    pub path: String,
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn create(v: serde_json::Value) -> std::result::Result<CreateRequest, serde_json::Error> {
        serde_json::from_value(v)
    }

    fn exec(v: serde_json::Value) -> ExecRequest {
        serde_json::from_value(v).expect("parses")
    }

    #[test]
    fn minimal_create_uses_defaults() {
        let cfg = Config::default();
        let spec = create(json!({"image": "python:3.12-slim"}))
            .expect("parses")
            .to_spec(&cfg)
            .expect("valid");
        assert_eq!(spec.ttl_s, cfg.default_ttl_s);
        assert_eq!(spec.limits.mem_mb, cfg.default_mem_mb);
    }

    #[test]
    fn unknown_fields_are_rejected() {
        assert!(create(json!({"image": "x", "from_image": "abc"})).is_err());
        // from_snapshot is part of the API since M3 (ADR 0005); its id is checked on create.
        assert!(create(json!({"image": "x", "from_snapshot": "abc"})).is_ok());
        assert!(create(json!({"image": "x", "limits": {"gpus": 1}})).is_err());
    }

    #[test]
    fn only_network_none_is_allowed() {
        let cfg = Config::default();
        assert!(create(json!({"image": "x", "network": "none"}))
            .expect("parses")
            .to_spec(&cfg)
            .is_ok());
        let err = create(json!({"image": "x", "network": "bridge"}))
            .expect("parses")
            .to_spec(&cfg)
            .expect_err("bridge");
        assert_eq!(err.code(), "invalid_request");
    }

    #[test]
    fn bad_images_labels_and_ttls_are_rejected() {
        let cfg = Config::default();
        for v in [
            json!({"image": ""}),
            json!({"image": "a b"}),
            json!({"image": "x", "ttl_s": 0}),
            json!({"image": "x", "labels": {"bad key": "v"}}),
            json!({"image": "x", "labels": {"k": "line\nbreak"}}),
        ] {
            let err = create(v.clone())
                .expect("parses")
                .to_spec(&cfg)
                .expect_err("bad");
            assert_eq!(err.code(), "invalid_request", "{v}");
        }
        let err = create(json!({"image": "x", "ttl_s": cfg.max_ttl_s + 1}))
            .expect("parses")
            .to_spec(&cfg)
            .expect_err("ttl");
        assert_eq!(err.code(), "limit_exceeded");
    }

    #[test]
    fn exec_defaults_and_confined_cwd() {
        let cfg = Config::default();
        let spec = exec(json!({"cmd": ["echo", "hi"], "cwd": "./src//pkg"}))
            .to_spec(&cfg)
            .expect("valid");
        assert_eq!(spec.cwd, "src/pkg");
        assert_eq!(spec.timeout, Duration::from_secs(cfg.default_timeout_s));
        assert_eq!(spec.max_output_bytes, cfg.default_max_output_bytes);
    }

    #[test]
    fn exec_rejects_escaping_cwd() {
        let cfg = Config::default();
        for cwd in ["../", "/etc", "a/../.."] {
            let err = exec(json!({"cmd": ["ls"], "cwd": cwd}))
                .to_spec(&cfg)
                .expect_err(cwd);
            assert_eq!(err.code(), "invalid_path", "{cwd}");
        }
    }

    #[test]
    fn exec_rejects_bad_input() {
        let cfg = Config::default();
        for v in [
            json!({"cmd": []}),
            json!({"cmd": [""]}),
            json!({"cmd": ["a\u{0000}b"]}),
            json!({"cmd": ["env"], "env": {"1BAD": "x"}}),
            json!({"cmd": ["env"], "env": {"A=B": "x"}}),
            json!({"cmd": ["sleep", "1"], "timeout_s": 0}),
            json!({"cmd": ["sleep", "1"], "timeout_s": -1}),
        ] {
            let err = exec(v.clone()).to_spec(&cfg).expect_err("bad");
            assert_eq!(err.code(), "invalid_request", "{v}");
        }
    }

    #[test]
    fn exec_bounds_are_limit_exceeded() {
        let cfg = Config::default();
        for v in [
            json!({"cmd": ["x"], "timeout_s": cfg.max_timeout_s + 1}),
            json!({"cmd": ["x"], "max_output_bytes": cfg.max_output_bytes_cap + 1}),
        ] {
            let err = exec(v.clone()).to_spec(&cfg).expect_err("over");
            assert_eq!(err.code(), "limit_exceeded", "{v}");
        }
    }
}
