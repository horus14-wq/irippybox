use super::route::{Notice, Route, Routes};
use super::{CAPTURE_BYTES, Capture, Job, MAX_JOBS, MAX_TASKS, State, TAIL_BYTES};
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine, engine::general_purpose::STANDARD};
use serde::{Deserialize, Serialize};
use std::cell::RefCell;
use std::collections::{BTreeMap, BTreeSet};
use std::fs::{self, File, OpenOptions};
use std::io::{BufReader, BufWriter, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use std::time::Instant;

// Ordinary jobs up to the job limit, beside held tasks up to their allowance.
const MAX_RETAINED: usize = MAX_JOBS + MAX_TASKS;
// Recipe check names can each expand to six JSON bytes per input byte.
// The index holds up to 256 jobs, each with 128 names of up to 1024 bytes.
const SNAPSHOT_LIMIT: u64 = 256 * 1024 * 1024;
const OUTPUT_LIMIT: u64 = 4 * 1024 * 1024;

struct LimitedWriter<W> {
    inner: W,
    remaining: u64,
}

impl<W: Write> Write for LimitedWriter<W> {
    fn write(&mut self, data: &[u8]) -> std::io::Result<usize> {
        if data.len() as u64 > self.remaining {
            return Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "job archive exceeds size limit",
            ));
        }
        let written = self.inner.write(data)?;
        self.remaining -= written as u64;
        Ok(written)
    }

    fn flush(&mut self) -> std::io::Result<()> {
        self.inner.flush()
    }
}

pub(super) mod bytes {
    use super::*;
    use serde::{Deserializer, Serializer};
    pub fn serialize<S: Serializer>(data: &[u8], serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&STANDARD.encode(data))
    }
    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<Vec<u8>, D::Error> {
        let data = String::deserialize(deserializer)?;
        STANDARD.decode(data).map_err(serde::de::Error::custom)
    }
}

pub(super) mod deque {
    use super::*;
    use serde::{Deserializer, Serializer};
    use std::collections::VecDeque;
    pub fn serialize<S: Serializer>(data: &VecDeque<u8>, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&STANDARD.encode(data.iter().copied().collect::<Vec<_>>()))
    }
    pub fn deserialize<'de, D: Deserializer<'de>>(
        deserializer: D,
    ) -> Result<VecDeque<u8>, D::Error> {
        Ok(bytes::deserialize(deserializer)?.into())
    }
}

#[derive(Serialize, Deserialize)]
struct SavedJob {
    id: u64,
    status: String,
    finished_at: Option<u64>,
    elapsed_ms: Option<u128>,
    returncode: Option<i32>,
    slot: Option<usize>,
    #[serde(default)]
    run_id: Option<String>,
    #[serde(default)]
    task_id: Option<String>,
    #[serde(default)]
    started_at: Option<u64>,
    #[serde(default)]
    updated_at: Option<u64>,
    #[serde(default)]
    recipe: Option<serde_json::Value>,
    #[serde(default)]
    command_kind: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    directory: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    notice: Option<Notice>,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    released: bool,
}

#[derive(Serialize, Deserialize)]
struct Snapshot {
    version: u32,
    cwd: String,
    session: String,
    next: u64,
    jobs: Vec<SavedJob>,
    // Producer grants of routes whose report is still owed. This file is the
    // only place a grant is written, and the entry goes when the report settles.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    routes: BTreeMap<String, Route>,
}

pub(super) struct Archive {
    dir: PathBuf,
    cwd: String,
    session: String,
    // Protected by the jobs mutex. Only committed slots may be reused on
    // recovery. A free slot is written and synced before the index refers to it.
    slots: RefCell<BTreeMap<u64, usize>>,
    lock: File,
}

impl Drop for Archive {
    fn drop(&mut self) {
        // A concurrent fork can briefly hold a duplicate until exec. Unlock
        // the shared open file description before acknowledging session stop.
        // SAFETY: the lock file is still owned and open here.
        unsafe { libc::flock(self.lock.as_raw_fd(), libc::LOCK_UN) };
    }
}

fn private_dir(path: &Path) -> Result<()> {
    match fs::DirBuilder::new().mode(0o700).create(path) {
        Ok(()) => {
            if let Some(parent) = path.parent() {
                File::open(parent)?
                    .sync_all()
                    .context("sync archive parent directory")?;
            }
        }
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
        Err(error) => {
            return Err(error).with_context(|| {
                format!(
                    "create private directory {} (parent must exist)",
                    path.display()
                )
            });
        }
    }
    check_dir(path, fs::symlink_metadata(path)?)
}

fn check_dir(path: &Path, meta: fs::Metadata) -> Result<()> {
    ensure!(
        meta.is_dir() && meta.uid() == unsafe { libc::geteuid() } && meta.mode() & 0o777 == 0o700,
        "{} must be a non-symlink directory owned by this user with mode 0700",
        path.display()
    );
    Ok(())
}

/// Validate the requested directory without creating it during a diagnostic.
pub(crate) fn storage_root() -> Result<Option<PathBuf>> {
    let Some(root) = std::env::var_os("IRIPPYBOX_STATE_DIR") else {
        return Ok(None);
    };
    let root: PathBuf = Path::new(&root).components().collect();
    ensure!(
        root.is_absolute(),
        "IRIPPYBOX_STATE_DIR must be an absolute path"
    );
    match fs::symlink_metadata(&root) {
        Ok(meta) => check_dir(&root, meta)?,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            ensure!(
                root.parent().is_some_and(Path::is_dir),
                "parent of IRIPPYBOX_STATE_DIR must exist"
            );
        }
        Err(error) => return Err(error.into()),
    }
    Ok(Some(root))
}

fn file_options() -> OpenOptions {
    let mut options = OpenOptions::new();
    options
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK)
        .mode(0o600);
    options
}

fn check_file(file: &File) -> Result<()> {
    let meta = file.metadata()?;
    ensure!(
        meta.is_file()
            && meta.nlink() == 1
            && meta.uid() == unsafe { libc::geteuid() }
            && meta.mode() & 0o777 == 0o600,
        "archive file must be owned by this user, regular, and mode 0600"
    );
    Ok(())
}

type Restored = (Option<Archive>, BTreeMap<u64, Job>, u64, bool, Routes);
type Loaded = (
    Archive,
    BTreeMap<u64, Job>,
    u64,
    bool,
    BTreeMap<String, Route>,
);

pub(super) fn open(name: &str) -> Result<Restored> {
    let Some(root) = storage_root()? else {
        return Ok((None, BTreeMap::new(), 0, false, Routes::default()));
    };
    let (archive, mut jobs, next, recovered, saved) = Archive::open_at(&root, name, folder()?)?;
    let now = super::unix_millis();
    let (routes, rerouted) = super::route::restore(&mut jobs, saved, now)?;
    Ok((Some(archive), jobs, next, recovered || rerouted, routes))
}

/// Whether this session ever had an archive here. A problem with the storage
/// counts as one, because the session then says what is wrong.
pub(crate) fn has_archive(session: &str) -> bool {
    let name = crate::profile::storage_name(session);
    match storage_root() {
        Ok(Some(root)) => folder().map_or(true, |cwd| bucket(&root, &name, &cwd).exists()),
        Ok(None) => false,
        Err(_) => true,
    }
}

fn folder() -> Result<String> {
    Ok(STANDARD.encode(std::env::current_dir()?.as_os_str().as_bytes()))
}

/// Stable FNV-1a bucket. The stored full identity is checked on restore.
fn bucket(root: &Path, name: &str, cwd: &str) -> PathBuf {
    let mut hash = 0xcbf29ce484222325_u64;
    for byte in cwd.bytes().chain(std::iter::once(0)).chain(name.bytes()) {
        hash = (hash ^ u64::from(byte)).wrapping_mul(0x100000001b3);
    }
    root.join(format!("session-{hash:016x}"))
}

impl Archive {
    fn open_at(root: &Path, name: &str, cwd: String) -> Result<Loaded> {
        private_dir(root)?;
        let dir = bucket(root, name, &cwd);
        private_dir(&dir)?;
        let lock = file_options()
            .read(true)
            .write(true)
            .create(true)
            .open(dir.join("lock"))?;
        check_file(&lock)?;
        ensure!(
            unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } == 0,
            "job archive is already in use for this session"
        );
        let archive = Self {
            dir,
            cwd,
            session: name.to_owned(),
            slots: RefCell::default(),
            lock,
        };
        let file = match file_options()
            .read(true)
            .open(archive.dir.join("snapshot.json"))
        {
            Ok(file) => file,
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
                return Ok((archive, BTreeMap::new(), 0, false, BTreeMap::new()));
            }
            Err(e) => return Err(e.into()),
        };
        check_file(&file)?;
        ensure!(
            file.metadata()?.len() <= SNAPSHOT_LIMIT,
            "job archive exceeds size limit"
        );
        let snapshot: Snapshot =
            serde_json::from_reader(BufReader::new(file).take(SNAPSHOT_LIMIT + 1))
                .context("read job archive")?;
        ensure!(
            snapshot.version == 1
                && snapshot.cwd == archive.cwd
                && snapshot.session == archive.session,
            "job archive identity or version mismatch"
        );
        ensure!(
            snapshot.jobs.len() <= MAX_RETAINED,
            "job archive has too many jobs"
        );
        ensure!(
            snapshot.next < u64::MAX,
            "job archive has exhausted the ID space"
        );
        let mut jobs = BTreeMap::new();
        let mut recovered = false;
        let mut used = BTreeSet::new();
        let mut task_ids = BTreeSet::new();
        let mut run_ids = BTreeSet::new();
        for record in snapshot.jobs {
            ensure!(
                record.id > 0 && record.id <= snapshot.next,
                "invalid job ID in archive"
            );
            ensure!(
                record.elapsed_ms.is_none_or(|ms| ms <= u64::MAX as u128),
                "invalid duration in job archive"
            );
            let (stdout, stderr) = if let Some(slot) = record.slot {
                ensure!(
                    slot <= MAX_RETAINED && used.insert(slot),
                    "invalid or duplicate job output slot"
                );
                let file = file_options()
                    .read(true)
                    .open(archive.dir.join(format!("output-{slot}.json")))
                    .context("open archived job output")?;
                check_file(&file)?;
                ensure!(
                    file.metadata()?.len() <= OUTPUT_LIMIT,
                    "archived output too large"
                );
                let (id, out, err): (u64, Capture, Capture) =
                    serde_json::from_reader(BufReader::new(file).take(OUTPUT_LIMIT + 1))
                        .context("read archived job output")?;
                ensure!(
                    id == record.id,
                    "archived output belongs to a different job"
                );
                archive.slots.borrow_mut().insert(id, slot);
                (out, err)
            } else {
                (Capture::default(), Capture::default())
            };
            for capture in [&stdout, &stderr] {
                ensure!(
                    capture.bytes.len() <= CAPTURE_BYTES
                        && capture.tail.len() <= TAIL_BYTES
                        && capture.total_bytes >= capture.bytes.len()
                        && capture.newlines <= capture.total_bytes
                        && capture.total_bytes < usize::MAX - 1
                        && capture.tail_newlines_dropped <= capture.newlines,
                    "invalid capture in job archive"
                );
            }
            let status = match record.status.as_str() {
                "running" => {
                    recovered = true;
                    "interrupted"
                }
                "interrupted" => "interrupted",
                "completed" => "completed",
                "failed" => "failed",
                "cancelled" => "cancelled",
                _ => bail!("invalid job status in archive"),
            };
            let run_id = match record.run_id {
                Some(run_id) => run_id,
                None => {
                    recovered = true;
                    super::opaque_id("run_")?
                }
            };
            let valid_id = |value: &str, prefix: &str| {
                value.strip_prefix(prefix).is_some_and(|suffix| {
                    suffix.len() == 32 && suffix.bytes().all(|byte| byte.is_ascii_hexdigit())
                })
            };
            ensure!(
                valid_id(&run_id, "run_") && run_ids.insert(run_id.clone()),
                "invalid or duplicate run ID in archive"
            );
            if let Some(task_id) = &record.task_id {
                ensure!(
                    valid_id(task_id, "task_")
                        && task_ids.insert(task_id.clone())
                        && record.started_at.is_some()
                        && record.updated_at.is_some()
                        && record.started_at <= record.updated_at
                        && record
                            .updated_at
                            .is_some_and(|at| at <= u64::MAX - super::TASK_TTL_MS),
                    "invalid or duplicate task in archive"
                );
            }
            let updated_at = if record.status == "running" {
                super::unix_millis().max(record.started_at.unwrap_or(0))
            } else {
                record.updated_at.unwrap_or_else(|| {
                    record
                        .finished_at
                        .unwrap_or_else(super::unix_now)
                        .saturating_mul(1000)
                })
            };
            let job = Job {
                id: record.id,
                run_id,
                task_id: record.task_id,
                started_at: record.started_at.unwrap_or(updated_at),
                updated_at,
                recipe: record.recipe,
                command_kind: record
                    .command_kind
                    .unwrap_or_else(|| "command (redacted)".into()),
                directory: record.directory,
                pid: 0,
                open_pipes: 0,
                left_running: 0,
                started: Instant::now(),
                finished_at: Some(record.finished_at.unwrap_or_else(super::unix_now)),
                // Nobody saw a job left running stop, so its duration stays unknown.
                elapsed_ms: record.elapsed_ms,
                status,
                returncode: record.returncode,
                stdout,
                stderr,
                cancelled: false,
                notify: false,
                notice: record.notice,
                released: record.released,
            };
            ensure!(
                jobs.insert(job.id, job).is_none(),
                "duplicate job ID in archive"
            );
        }
        Ok((archive, jobs, snapshot.next, recovered, snapshot.routes))
    }

    pub(super) fn save(&self, state: &State) -> Result<()> {
        let mut slots = self.slots.borrow_mut();
        let mut next_slots = BTreeMap::new();
        let mut used: BTreeSet<_> = slots.values().copied().collect();
        let mut records = Vec::with_capacity(state.jobs.len());
        for job in state.jobs.values() {
            // Captures become immutable once their readers join. Spawning a
            // job or querying old results never serializes older captures.
            let slot = if let Some(&existing) = slots.get(&job.id) {
                Some(existing)
            } else if job.status != "running"
                && (job.stdout.total_bytes > 0
                    || job.stderr.total_bytes > 0
                    || job.stdout.digest.is_some()
                    || job.stderr.digest.is_some())
            {
                let slot = (0..=MAX_RETAINED)
                    .find(|s| !used.contains(s))
                    .context("no free job output slot")?;
                self.write_atomic(
                    &format!("output-{slot}.json"),
                    &(job.id, &job.stdout, &job.stderr),
                    OUTPUT_LIMIT,
                )?;
                used.insert(slot);
                Some(slot)
            } else {
                None
            };
            if let Some(slot) = slot {
                next_slots.insert(job.id, slot);
            }
            records.push(SavedJob {
                id: job.id,
                status: job.status.into(),
                finished_at: job.finished_at,
                elapsed_ms: job.elapsed_ms,
                returncode: job.returncode,
                slot,
                run_id: Some(job.run_id.clone()),
                task_id: job.task_id.clone(),
                started_at: Some(job.started_at),
                updated_at: Some(job.updated_at),
                recipe: job.recipe.clone(),
                command_kind: Some(job.command_kind.clone()),
                directory: job.directory.clone(),
                notice: job.notice.clone(),
                released: job.released,
            });
        }
        let snapshot = Snapshot {
            version: 1,
            cwd: self.cwd.clone(),
            session: self.session.clone(),
            next: state.next,
            jobs: records,
            routes: state.routes.saved(),
        };
        self.write_atomic("snapshot.json", &snapshot, SNAPSHOT_LIMIT)?;
        *slots = next_slots;
        Ok(())
    }

    fn write_atomic(&self, name: &str, value: &impl Serialize, limit: u64) -> Result<()> {
        let mut file = file_options()
            .write(true)
            .create(true)
            .open(self.dir.join("snapshot.tmp"))?;
        check_file(&file)?;
        file.set_len(0)?;
        {
            let mut writer = BufWriter::new(LimitedWriter {
                inner: &mut file,
                remaining: limit,
            });
            serde_json::to_writer(&mut writer, value).context("write job archive")?;
            writer.flush().context("flush job archive")?;
        }
        file.sync_all().context("sync job archive")?;
        fs::rename(self.dir.join("snapshot.tmp"), self.dir.join(name))
            .context("replace job archive")?;
        File::open(&self.dir)?
            .sync_all()
            .context("sync job archive directory")?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt;

    fn private_root() -> tempfile::TempDir {
        let dir = tempfile::tempdir().unwrap();
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o700)).unwrap();
        dir
    }

    #[test]
    fn oversized_write_does_not_replace_previous_snapshot() {
        let dir = private_root();
        let (archive, _, _, _, _) = Archive::open_at(dir.path(), "test", "cwd".into()).unwrap();
        archive.write_atomic("snapshot.json", &"ok", 8).unwrap();
        assert!(
            archive
                .write_atomic("snapshot.json", &"too large", 8)
                .is_err()
        );
        assert_eq!(
            fs::read(archive.dir.join("snapshot.json")).unwrap(),
            b"\"ok\""
        );
    }

    #[test]
    fn restores_capture_and_marks_incomplete_once() {
        let dir = private_root();
        let cwd = "test-workspace".to_owned();
        let (archive, _, _, _, _) = Archive::open_at(dir.path(), "test", cwd.clone()).unwrap();
        let mut capture = Capture::default();
        let bytes = b"first\nlast\n";
        capture.bytes = bytes.to_vec();
        capture.tail = bytes.to_vec().into();
        capture.total_bytes = bytes.len();
        capture.newlines = 2;
        capture.last = Some(b'\n');
        let mut state = State {
            next: 6,
            ..State::default()
        };
        state.jobs.insert(
            5,
            Job {
                id: 5,
                run_id: format!("run_{}", "5".repeat(32)),
                task_id: None,
                started_at: 0,
                updated_at: 0,
                recipe: None,
                command_kind: "redacted".into(),
                directory: None,
                pid: 0,
                open_pipes: 0,
                left_running: 0,
                started: Instant::now(),
                finished_at: None,
                elapsed_ms: None,
                status: "completed",
                returncode: None,
                stdout: capture,
                stderr: Capture::default(),
                cancelled: false,
                notify: false,
                notice: None,
                released: false,
            },
        );
        state.jobs.insert(
            6,
            Job {
                id: 6,
                run_id: format!("run_{}", "6".repeat(32)),
                task_id: None,
                started_at: 0,
                updated_at: 0,
                recipe: None,
                command_kind: "redacted".into(),
                directory: None,
                pid: 0,
                open_pipes: 0,
                left_running: 0,
                started: Instant::now(),
                finished_at: None,
                elapsed_ms: None,
                status: "running",
                returncode: None,
                stdout: Capture::default(),
                stderr: Capture::default(),
                cancelled: false,
                notify: false,
                notice: None,
                released: false,
            },
        );
        archive.save(&state).unwrap();
        let output = archive.dir.join("output-0.json");
        let before = fs::metadata(&output).unwrap();
        archive.save(&state).unwrap();
        assert_eq!(
            before.ino(),
            fs::metadata(output).unwrap().ino(),
            "unchanged output should never be replaced"
        );
        drop(archive);
        let (archive, jobs, next, recovered, _) =
            Archive::open_at(dir.path(), "test", cwd.clone()).unwrap();
        assert!(recovered);
        assert_eq!(next, 6);
        assert_eq!(jobs[&6].status, "interrupted");
        assert_eq!(jobs[&6].elapsed_ms, None);
        assert_eq!(jobs[&5].stdout.bytes, bytes);
        assert_eq!(jobs[&5].stdout.count(), 2);
        state.jobs = jobs;
        archive.save(&state).unwrap();
        drop(archive);
        let (_, jobs, _, recovered, _) = Archive::open_at(dir.path(), "test", cwd).unwrap();
        assert!(!recovered);
        assert_eq!(jobs[&6].status, "interrupted");
    }

    #[test]
    fn lock_and_storage_failure_are_reported() {
        let dir = private_root();
        let cwd = "test-workspace".to_owned();
        let (archive, _, _, _, _) = Archive::open_at(dir.path(), "test", cwd.clone()).unwrap();
        assert!(Archive::open_at(dir.path(), "test", cwd.clone()).is_err());
        fs::create_dir(archive.dir.join("snapshot.tmp")).unwrap();
        assert!(archive.save(&State::default()).is_err());
        // Model a concurrently spawned child between fork and exec.
        let _inherited = archive.lock.try_clone().unwrap();
        drop(archive);
        Archive::open_at(dir.path(), "test", cwd).unwrap();
    }
}
