//! Content-addressed workspace snapshots (SPEC §6.4, ADR 0005).
//!
//! Capture streams `tar -c` out of a sandbox; the host hashes the tar (sha256, the snapshot
//! id) and compresses it with zstd into `<dir>/<id>.tar.zst`. Restore streams the
//! decompressed tar into `tar -x` inside the new sandbox and checks the hash on the way, so a
//! corrupt or altered file is refused. The host never parses an archive. Hashing and
//! compression run on a blocking thread; only small metadata calls (stat, rename, unlink)
//! run on the async runtime.

use std::fs::{self, File};
use std::io::{BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use bytes::Bytes;
use sha2::{Digest, Sha256};
use tokio::sync::{mpsc, OnceCell};

use crate::error::{Error, Result};
use crate::state::AppState;

/// Longest a snapshot capture or restore may take (large workspaces stream at disk speed;
/// this only stops a stuck one). A restoring sandbox's lease is held at least this long.
pub const TIMEOUT: std::time::Duration = std::time::Duration::from_secs(600);
/// Chunks in flight between the sandbox and the hashing thread (each up to an exec frame).
const CHANNEL_DEPTH: usize = 16;
/// Chunk size read back from a stored snapshot on restore.
const READ_CHUNK: usize = 256 * 1024;
const ZSTD_LEVEL: i32 = 3;
const SUFFIX: &str = ".tar.zst";
const TMP_PREFIX: &str = ".tmp-";

/// A stored snapshot, as the API reports it.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct SnapshotInfo {
    pub snapshot_id: String,
    /// Stored (compressed) size.
    pub size_bytes: u64,
    /// Size of the uncompressed tar.
    pub tar_bytes: u64,
}

/// A snapshot id is the lowercase hex sha256 of its tar.
pub fn is_snapshot_id(s: &str) -> bool {
    s.len() == 64 && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

fn check_id(s: &str) -> Result<()> {
    if is_snapshot_id(s) {
        Ok(())
    } else {
        Err(Error::InvalidRequest(format!(
            "snapshot id {s:?} is not a 64-character lowercase sha256"
        )))
    }
}

pub struct Store {
    dir: PathBuf,
    max_bytes: u64,
    /// Bytes of stored snapshots, known after the first `open`.
    used: Mutex<u64>,
    opened: OnceCell<()>,
}

impl Store {
    pub fn new(dir: PathBuf, max_mb: u64) -> Self {
        Self {
            dir,
            max_bytes: max_mb * 1024 * 1024,
            used: Mutex::new(0),
            opened: OnceCell::new(),
        }
    }

    /// Create the directory (0700) on first use, drop temp files a crash left, and count
    /// what's stored.
    pub(crate) async fn open(&self) -> Result<()> {
        self.opened
            .get_or_try_init(|| async {
                let dir = self.dir.clone();
                let used = tokio::task::spawn_blocking(move || scan(&dir))
                    .await
                    .map_err(|e| Error::Backend(format!("snapshot store: {e}")))??;
                *self.used.lock().expect("lock") = used;
                Ok::<(), Error>(())
            })
            .await
            .map(|_| ())
    }

    fn path(&self, id: &str) -> PathBuf {
        self.dir.join(format!("{id}{SUFFIX}"))
    }

    pub async fn exists(&self, id: &str) -> Result<bool> {
        check_id(id)?;
        self.open().await?;
        Ok(self.path(id).is_file())
    }

    /// Delete a snapshot. Idempotent: an unknown id is fine.
    pub async fn delete(&self, id: &str) -> Result<()> {
        check_id(id)?;
        self.open().await?;
        let path = self.path(id);
        let mut used = self.used.lock().expect("lock");
        match fs::metadata(&path) {
            Ok(m) => {
                fs::remove_file(&path)
                    .map_err(|e| Error::Backend(format!("delete snapshot: {e}")))?;
                *used = used.saturating_sub(m.len());
                Ok(())
            }
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
            Err(e) => Err(Error::Backend(format!("delete snapshot: {e}"))),
        }
    }

    pub fn used_bytes(&self) -> u64 {
        *self.used.lock().expect("lock")
    }

    /// Hash and compress a tar read from `rx` into a temp file. Stops with `capacity` as
    /// soon as the compressed size would overflow the store. Nothing is kept until
    /// [`Store::commit`].
    async fn write(&self, rx: mpsc::Receiver<Bytes>) -> Result<Pending> {
        self.open().await?;
        // Bounded by the whole store, not what's left: content identical to a stored snapshot
        // must still dedupe when the store is full. `commit` checks the real room.
        let room = self.max_bytes;
        let tmp = self
            .dir
            .join(format!("{TMP_PREFIX}{}", uuid::Uuid::new_v4().simple()));
        let tmp2 = tmp.clone();
        let written = tokio::task::spawn_blocking(move || write_compressed(rx, &tmp2, room))
            .await
            .map_err(|e| Error::Backend(format!("snapshot: {e}")));
        match written {
            Ok(Ok((id, tar_bytes, size))) => Ok(Pending {
                tmp,
                id,
                tar_bytes,
                size,
            }),
            Ok(Err(e)) | Err(e) => {
                let _ = fs::remove_file(&tmp);
                Err(e)
            }
        }
    }

    /// Keep a written snapshot under its id. Check and commit happen under one lock, so two
    /// captures can't both take the last room.
    fn commit(&self, p: Pending) -> Result<SnapshotInfo> {
        let mut used = self.used.lock().expect("lock");
        let path = self.path(&p.id);
        if let Ok(m) = fs::metadata(&path) {
            // Same content already stored: same id, nothing new to keep.
            let _ = fs::remove_file(&p.tmp);
            return Ok(SnapshotInfo {
                snapshot_id: p.id,
                size_bytes: m.len(),
                tar_bytes: p.tar_bytes,
            });
        }
        if *used + p.size > self.max_bytes {
            let _ = fs::remove_file(&p.tmp);
            return Err(store_full(self.max_bytes));
        }
        if let Err(e) = fs::rename(&p.tmp, &path) {
            let _ = fs::remove_file(&p.tmp);
            return Err(Error::Backend(format!("store snapshot: {e}")));
        }
        *used += p.size;
        Ok(SnapshotInfo {
            snapshot_id: p.id,
            size_bytes: p.size,
            tar_bytes: p.tar_bytes,
        })
    }

    /// Store an existing tar archive (tests; a future upload API). Same rules as a capture.
    pub async fn import(&self, tar: Vec<u8>) -> Result<SnapshotInfo> {
        let (tx, rx) = mpsc::channel(1);
        let feed = tokio::spawn(async move { tx.send(Bytes::from(tar)).await });
        let r = self.write(rx).await;
        let _ = feed.await;
        self.commit(r?)
    }
}

/// A written, not yet kept, snapshot.
struct Pending {
    tmp: PathBuf,
    id: String,
    tar_bytes: u64,
    size: u64,
}

impl Pending {
    fn discard(self) {
        let _ = fs::remove_file(&self.tmp);
    }
}

/// Snapshot sandbox `id`'s workspace into the store.
pub async fn capture(st: &Arc<AppState>, id: &str) -> Result<SnapshotInfo> {
    let (tx, rx) = mpsc::channel(CHANNEL_DEPTH);
    let (written, produced) = tokio::join!(st.snapshots.write(rx), st.backend.capture(id, tx));
    match (written, produced) {
        (Ok(p), Ok(())) => st.snapshots.commit(p),
        // Failed in the sandbox: whatever prefix arrived is never kept.
        (Ok(p), Err(e)) => {
            p.discard();
            Err(e)
        }
        // The store's reason (e.g. full) explains why the sandbox side stopped.
        (Err(e), _) => Err(e),
    }
}

/// Extract snapshot `snapshot_id` into sandbox `id`'s workspace. Fails, without trusting
/// what was written, if the stored file doesn't decompress to a tar with that hash.
pub async fn restore(st: &Arc<AppState>, id: &str, snapshot_id: &str) -> Result<()> {
    if !st.snapshots.exists(snapshot_id).await? {
        return Err(Error::NotFound(format!(
            "snapshot {snapshot_id:?} not found"
        )));
    }
    let path = st.snapshots.path(snapshot_id);
    let want = snapshot_id.to_string();
    let (tx, rx) = mpsc::channel(CHANNEL_DEPTH);
    let reader = tokio::task::spawn_blocking(move || read_verified(&path, &want, tx));
    let extracted = st.backend.restore(id, rx).await;
    let verified = reader
        .await
        .map_err(|e| Error::Backend(format!("restore: {e}")))?;
    // A bad file is the more useful error even if tar also failed on the truncated stream.
    verified?;
    extracted
}

fn store_full(max: u64) -> Error {
    Error::Capacity(format!(
        "the snapshot store is full ({} MiB); delete snapshots to make room",
        max / (1024 * 1024)
    ))
}

fn scan(dir: &Path) -> Result<u64> {
    let io = |e: std::io::Error| Error::Backend(format!("snapshot store {}: {e}", dir.display()));
    fs::create_dir_all(dir).map_err(io)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        fs::set_permissions(dir, fs::Permissions::from_mode(0o700)).map_err(io)?;
    }
    let mut used = 0;
    for entry in fs::read_dir(dir).map_err(io)? {
        let entry = entry.map_err(io)?;
        let name = entry.file_name().to_string_lossy().to_string();
        if name.starts_with(TMP_PREFIX) {
            let _ = fs::remove_file(entry.path());
        } else if name.strip_suffix(SUFFIX).is_some_and(is_snapshot_id) {
            used += entry.metadata().map_err(io)?.len();
        }
    }
    Ok(used)
}

/// Counts what passes through, and fails once more than `limit` bytes are written.
struct Bounded<W> {
    inner: W,
    written: u64,
    limit: u64,
}

impl<W: Write> Write for Bounded<W> {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        if self.written + buf.len() as u64 > self.limit {
            return Err(std::io::Error::other(STORE_FULL));
        }
        let n = self.inner.write(buf)?;
        self.written += n as u64;
        Ok(n)
    }
    fn flush(&mut self) -> std::io::Result<()> {
        self.inner.flush()
    }
}

const STORE_FULL: &str = "snapshot store full";

/// Blocking: hash the tar from `rx` and write it zstd-compressed to `tmp`, at most `room`
/// bytes. Returns (sha256 hex, tar bytes, compressed bytes).
fn write_compressed(
    mut rx: mpsc::Receiver<Bytes>,
    tmp: &Path,
    room: u64,
) -> Result<(String, u64, u64)> {
    let io = |e: std::io::Error| {
        if e.to_string() == STORE_FULL {
            Error::Capacity("the snapshot store is full; delete snapshots to make room".into())
        } else {
            Error::Backend(format!("write snapshot: {e}"))
        }
    };
    let file = File::create(tmp).map_err(io)?;
    let out = Bounded {
        inner: file,
        written: 0,
        limit: room,
    };
    let mut enc = zstd::stream::write::Encoder::new(out, ZSTD_LEVEL).map_err(io)?;
    enc.include_checksum(true).map_err(io)?;
    let mut hash = Sha256::new();
    let mut tar_bytes = 0u64;
    while let Some(chunk) = rx.blocking_recv() {
        hash.update(&chunk);
        tar_bytes += chunk.len() as u64;
        enc.write_all(&chunk).map_err(io)?;
    }
    let mut out = enc.finish().map_err(io)?;
    out.flush().map_err(io)?;
    out.inner.sync_all().map_err(io)?;
    Ok((hex(&hash.finalize()), tar_bytes, out.written))
}

/// Blocking: decompress `path` into `tx`, then check the tar's sha256 is `want`. A
/// mismatch is reported after the stream ends, so the caller discards the sandbox.
fn read_verified(path: &Path, want: &str, tx: mpsc::Sender<Bytes>) -> Result<()> {
    let corrupt = |what: String| Error::Backend(format!("snapshot {want} is corrupt: {what}"));
    let file = File::open(path).map_err(|e| match e.kind() {
        // Deleted between the existence check and here.
        std::io::ErrorKind::NotFound => Error::NotFound(format!("snapshot {want:?} not found")),
        _ => Error::Backend(format!("open snapshot: {e}")),
    })?;
    let mut dec = zstd::stream::read::Decoder::with_buffer(BufReader::new(file))
        .map_err(|e| corrupt(e.to_string()))?;
    let mut hash = Sha256::new();
    let mut buf = vec![0u8; READ_CHUNK];
    loop {
        let n = dec.read(&mut buf).map_err(|e| corrupt(e.to_string()))?;
        if n == 0 {
            break;
        }
        hash.update(&buf[..n]);
        if tx.blocking_send(Bytes::copy_from_slice(&buf[..n])).is_err() {
            // tar stopped reading. If it failed, it reports why; if it exited 0, it had read
            // the end-of-archive marker, and everything it extracted came through zstd's
            // block checks (the whole-stream hash can't be checked then).
            return Ok(());
        }
    }
    let got = hex(&hash.finalize());
    if got != want {
        return Err(corrupt(format!("its content hashes to {got}")));
    }
    Ok(())
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn store(max_mb: u64) -> (tempfile::TempDir, Store) {
        let dir = tempfile::tempdir().expect("tempdir");
        let s = Store::new(dir.path().join("snaps"), max_mb);
        (dir, s)
    }

    fn sha(b: &[u8]) -> String {
        hex(&Sha256::digest(b))
    }

    #[tokio::test]
    async fn ids_are_the_sha256_of_the_tar_and_dedupe() {
        let (_d, s) = store(10);
        let a = s.import(b"same bytes".to_vec()).await.expect("a");
        assert_eq!(a.snapshot_id, sha(b"same bytes"));
        assert_eq!(a.tar_bytes, 10);
        let used = s.used_bytes();
        let b = s.import(b"same bytes".to_vec()).await.expect("b");
        assert_eq!(a.snapshot_id, b.snapshot_id);
        assert_eq!(s.used_bytes(), used, "stored once");
        let c = s.import(b"other bytes".to_vec()).await.expect("c");
        assert_ne!(a.snapshot_id, c.snapshot_id);
        assert!(s.exists(&c.snapshot_id).await.expect("exists"));
    }

    #[tokio::test]
    async fn a_stored_snapshot_reads_back_verified() {
        let (_d, s) = store(10);
        let data: Vec<u8> = (0..1_000_000u32).flat_map(|i| i.to_le_bytes()).collect();
        let info = s.import(data.clone()).await.expect("put");
        assert!(info.size_bytes < info.tar_bytes, "compressed");
        let (tx, mut rx) = mpsc::channel(4);
        let path = s.path(&info.snapshot_id);
        let id = info.snapshot_id.clone();
        let reader = tokio::task::spawn_blocking(move || read_verified(&path, &id, tx));
        let mut got = Vec::new();
        while let Some(c) = rx.recv().await {
            got.extend_from_slice(&c);
        }
        reader.await.expect("join").expect("verified");
        assert_eq!(got, data);
    }

    #[tokio::test]
    async fn a_corrupt_or_swapped_file_is_refused() {
        let (_d, s) = store(10);
        let a = s.import(b"aaaa".repeat(1000)).await.expect("a");
        let b = s.import(b"bbbb".repeat(1000)).await.expect("b");
        let read = |id: String| {
            let path = s.path(&id);
            async move {
                let (tx, mut rx) = mpsc::channel(4);
                let r = tokio::task::spawn_blocking(move || read_verified(&path, &id, tx));
                while rx.recv().await.is_some() {}
                r.await.expect("join")
            }
        };
        // Swapped: b's (valid) file under a's name.
        fs::copy(s.path(&b.snapshot_id), s.path(&a.snapshot_id)).expect("copy");
        let e = read(a.snapshot_id.clone()).await.expect_err("swapped");
        assert!(e.to_string().contains("corrupt"), "{e}");
        // Corrupt: garbage bytes.
        fs::write(s.path(&b.snapshot_id), b"not zstd at all").expect("write");
        let e = read(b.snapshot_id.clone()).await.expect_err("garbage");
        assert!(e.to_string().contains("corrupt"), "{e}");
    }

    #[tokio::test]
    async fn the_store_limit_refuses_and_keeps_nothing() {
        let (_d, s) = store(1);
        // Incompressible 2 MiB: over the 1 MiB store.
        let mut x = 0x2545_f491_4f6c_dd1du64;
        let noise: Vec<u8> = (0..2 * 1024 * 1024)
            .map(|_| {
                x ^= x << 13;
                x ^= x >> 7;
                x ^= x << 17;
                x as u8
            })
            .collect();
        let e = s.import(noise).await.expect_err("full");
        assert_eq!(e.code(), "capacity");
        assert_eq!(s.used_bytes(), 0);
        let left: Vec<_> = fs::read_dir(&s.dir).expect("dir").collect();
        assert!(left.is_empty(), "no temp file left: {left:?}");
        // Small ones still fit.
        s.import(b"small".to_vec()).await.expect("fits");
    }

    #[tokio::test]
    async fn delete_is_idempotent_and_frees_room() {
        let (_d, s) = store(10);
        let a = s.import(b"x".repeat(5000)).await.expect("a");
        assert!(s.used_bytes() > 0);
        s.delete(&a.snapshot_id).await.expect("delete");
        assert_eq!(s.used_bytes(), 0);
        assert!(!s.exists(&a.snapshot_id).await.expect("exists"));
        s.delete(&a.snapshot_id).await.expect("again");
        assert_eq!(
            s.delete("../../etc/passwd")
                .await
                .expect_err("bad id")
                .code(),
            "invalid_request"
        );
    }

    #[tokio::test]
    async fn reopening_counts_stored_snapshots_and_drops_temp_files() {
        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join("snaps");
        let s = Store::new(path.clone(), 10);
        let a = s.import(b"keep me".repeat(100)).await.expect("a");
        fs::write(path.join(".tmp-crashed"), b"half a snapshot").expect("tmp");
        let s2 = Store::new(path.clone(), 10);
        assert!(s2.exists(&a.snapshot_id).await.expect("exists"));
        assert_eq!(s2.used_bytes(), a.size_bytes);
        assert!(!path.join(".tmp-crashed").exists());
    }
}
