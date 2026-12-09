//! Path confinement for the file API and exec `cwd` (SPEC §10, ADR 0002).
//!
//! Two layers:
//! 1. [`confine`] is a lexical check done here: no absolute paths, no `..`, no NUL.
//! 2. The in-sandbox scripts below resolve symlinks with `realpath -m` and refuse anything that
//!    doesn't land under `/workspace/`. They run *inside* the sandbox as the sandbox user, so
//!    even a symlink race can only reach what that sandbox could already read.

use crate::error::{Error, Result};

const MAX_PATH_LEN: usize = 4096;

/// Lexically confine a workspace-relative path. Returns the normalised relative path
/// (`a/./b//c` → `a/b/c`); the empty string means the workspace root.
pub fn confine(rel: &str) -> Result<String> {
    if rel.len() > MAX_PATH_LEN {
        return Err(Error::InvalidPath("path is too long".into()));
    }
    if rel.contains('\0') {
        return Err(Error::InvalidPath("path contains a NUL byte".into()));
    }
    if rel.starts_with('/') {
        return Err(Error::InvalidPath(
            "path must be relative to the workspace, not absolute".into(),
        ));
    }
    let mut parts = Vec::new();
    for part in rel.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                return Err(Error::InvalidPath(
                    "path must not contain '..' components".into(),
                ))
            }
            p => parts.push(p),
        }
    }
    Ok(parts.join("/"))
}

/// Like [`confine`], but the result must name something inside the workspace (not the root).
pub fn confine_file(rel: &str) -> Result<String> {
    let p = confine(rel)?;
    if p.is_empty() {
        return Err(Error::InvalidPath("path must name a file".into()));
    }
    Ok(p)
}

/// Exit codes shared by the in-sandbox file scripts.
pub mod exit {
    pub const RESOLVE_FAILED: i64 = 3;
    pub const OUTSIDE_WORKSPACE: i64 = 4;
    pub const MISSING: i64 = 5;
    pub const NOT_A_FILE: i64 = 6;
    pub const TOO_LARGE: i64 = 7;
    pub const PARENT_FAILED: i64 = 8;
}

/// `sh -c READ_SCRIPT sh <rel> <max_bytes>`: resolve, confine, size-check, then `cat`.
pub const READ_SCRIPT: &str = r#"p=$(realpath -m -- "/workspace/$1") || exit 3
case "$p" in /workspace/*) ;; *) exit 4 ;; esac
[ -e "$p" ] || exit 5
[ -f "$p" ] || exit 6
s=$(stat -c %s -- "$p") || exit 6
[ "$s" -le "$2" ] || exit 7
exec cat -- "$p""#;

/// `sh -c WRITE_SCRIPT sh <rel>` with the content on stdin: resolve, confine, create parents,
/// then write. Anything that exists and isn't a regular file (directory, FIFO, device) is
/// refused, so a FIFO can't stall the write.
pub const WRITE_SCRIPT: &str = r#"p=$(realpath -m -- "/workspace/$1") || exit 3
case "$p" in /workspace/*) ;; *) exit 4 ;; esac
if [ -e "$p" ] && [ ! -f "$p" ]; then exit 6; fi
mkdir -p -- "$(dirname -- "$p")" || exit 8
exec cat > "$p""#;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_and_normalises_relative_paths() {
        assert_eq!(confine("a/b.txt").expect("ok"), "a/b.txt");
        assert_eq!(confine("./a//b/./c").expect("ok"), "a/b/c");
        assert_eq!(confine("a/").expect("ok"), "a");
        assert_eq!(confine("").expect("ok"), "");
        assert_eq!(confine(".").expect("ok"), "");
        assert_eq!(confine("..hidden/x..y").expect("ok"), "..hidden/x..y");
    }

    #[test]
    fn rejects_parent_traversal() {
        for p in ["..", "../etc/passwd", "a/../../etc", "a/..", "./.."] {
            let err = confine(p).expect_err(p);
            assert_eq!(err.code(), "invalid_path", "{p}");
        }
    }

    #[test]
    fn rejects_absolute_paths() {
        for p in ["/etc/passwd", "/workspace/a", "/"] {
            assert_eq!(confine(p).expect_err(p).code(), "invalid_path", "{p}");
        }
    }

    #[test]
    fn rejects_nul_and_overlong() {
        assert_eq!(confine("a\0b").expect_err("nul").code(), "invalid_path");
        let long = "a/".repeat(MAX_PATH_LEN);
        assert_eq!(confine(&long).expect_err("long").code(), "invalid_path");
    }

    #[test]
    fn file_paths_must_name_something() {
        assert!(confine_file("").is_err());
        assert!(confine_file("./").is_err());
        assert_eq!(confine_file("x").expect("ok"), "x");
    }

    #[test]
    fn scripts_never_interpolate_the_path() {
        // The path is passed as $1, never spliced into the script text.
        assert!(READ_SCRIPT.contains("\"/workspace/$1\""));
        assert!(WRITE_SCRIPT.contains("\"/workspace/$1\""));
    }
}
