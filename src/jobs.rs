use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, VecDeque};
use std::ffi::OsString;
use std::io::Read;
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::process::CommandExt;
use std::os::unix::process::ExitStatusExt;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use crate::process::{self, Handle, Process};
use crate::profile::Surroundings;

#[path = "archive.rs"]
mod archive;
#[path = "route.rs"]
mod route;
pub(crate) use archive::{has_archive, storage_root};
pub(crate) use route::configured as delivery_binary;

/// Keep one waiting client bounded even if it disconnects during a long build.
pub(crate) const MAX_WAIT_MS: u64 = 5_000;
// Control calls such as stop, cancel and interrupt need connections too.
const MAX_RESULT_WAITERS: usize = crate::session::MAX_CLIENTS / 2;

const MAX_JOBS: usize = 128;
// Running tasks and finished task results that are still promised to their
// client. They have this allowance of their own beside the job limit.
const MAX_TASKS: usize = 128;
const MIB: usize = 1024 * 1024;
const CAPTURE_BYTES: usize = MIB;
const TAIL_BYTES: usize = 64 * 1024;
// Both stdout and stderr can fill their prefix and suffix independently.
const JOB_OUTPUT_BYTES: usize = 2 * (CAPTURE_BYTES + TAIL_BYTES);
const MIN_OUTPUT_MB: usize = JOB_OUTPUT_BYTES.div_ceil(MIB);
const MAX_OUTPUT_MB: usize = ((MAX_JOBS + MAX_TASKS) * JOB_OUTPUT_BYTES).div_ceil(MIB);
const RESPONSE_BYTES: usize = 64 * 1024;
const RESPONSE_LINES: usize = 1000;
const TASK_TTL_MS: u64 = 600_000;
// Longest stdout line the check parser keeps: far above "fail " plus a name.
const CHECK_LINE_BYTES: usize = 4096;
// How much a search shows of a line that is too long for the reply.
const EXCERPT_BYTES: usize = 4096;
// A cancelled job gives its last output this long to arrive. A descendant that
// left the process group can hold the pipes open for as long as it likes.
const DRAIN: Duration = Duration::from_millis(500);

#[derive(Default, serde::Serialize, serde::Deserialize)]
struct Capture {
    #[serde(with = "archive::bytes")]
    bytes: Vec<u8>,
    #[serde(with = "archive::deque")]
    tail: VecDeque<u8>,
    tail_newlines_dropped: usize,
    tail_last_dropped: Option<u8>,
    total_bytes: usize,
    newlines: usize,
    last: Option<u8>,
    #[serde(default)]
    digest: Option<String>,
    #[serde(default)]
    complete: bool,
    #[serde(default)]
    observations: BTreeMap<String, String>,
}

impl Capture {
    fn feed(&mut self, chunk: &[u8]) {
        self.total_bytes = self.total_bytes.saturating_add(chunk.len());
        self.newlines = self
            .newlines
            .saturating_add(chunk.iter().filter(|b| **b == b'\n').count());
        self.last = chunk.last().copied().or(self.last);
        let keep = CAPTURE_BYTES
            .saturating_sub(self.bytes.len())
            .min(chunk.len());
        self.bytes.extend_from_slice(&chunk[..keep]);
        self.tail.extend(chunk);
        while self.tail.len() > TAIL_BYTES {
            self.tail_last_dropped = self.tail.pop_front();
            if self.tail_last_dropped == Some(b'\n') {
                self.tail_newlines_dropped += 1;
            }
        }
    }

    #[cfg(test)]
    fn read(mut input: impl Read) -> Self {
        let mut result = Self::default();
        let mut digest = Sha256::new();
        let mut buf = [0; 8192];
        loop {
            match input.read(&mut buf) {
                Ok(0) => {
                    result.complete = true;
                    break;
                }
                Ok(n) => {
                    let chunk = &buf[..n];
                    result.feed(chunk);
                    digest.update(chunk);
                }
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(_) => break,
            }
        }
        result.digest = Some(format!("{:x}", digest.finalize()));
        result
    }

    fn count(&self) -> usize {
        self.newlines + usize::from(self.last.is_some() && self.last != Some(b'\n'))
    }
    fn truncated(&self) -> bool {
        self.total_bytes > self.bytes.len()
    }
}

fn capture_pipe(mut input: impl Read, shared: &Shared, id: u64, stdout: bool) {
    let mut digest = Sha256::new();
    let mut buffer = [0; 8192];
    let expected: Vec<String> = if stdout {
        let state = shared.state.lock().unwrap();
        state
            .jobs
            .get(&id)
            .and_then(|job| job.recipe.as_ref())
            .and_then(|recipe| recipe.get("expected_checks"))
            .and_then(Value::as_array)
            .map(|checks| {
                checks
                    .iter()
                    .filter_map(Value::as_str)
                    .map(str::to_owned)
                    .collect()
            })
            .unwrap_or_default()
    } else {
        Vec::new()
    };
    let mut observations = BTreeMap::new();
    let mut line = Vec::new();
    // A check line is a keyword, a space and a declared name. Names are valid
    // UTF-8 of at most 160 bytes, so a line over CHECK_LINE_BYTES or with
    // invalid UTF-8 cannot report a check and is skipped like any other output.
    let mut line_overflow = false;
    let process_line = |line: &[u8], observations: &mut BTreeMap<String, String>| {
        let Ok(line) = std::str::from_utf8(line) else {
            return;
        };
        let line = line.trim_end_matches('\r');
        let Some((kind, name)) = line.split_once(' ') else {
            return;
        };
        let status = match kind {
            "ok" => "passed",
            "skip" => "skipped",
            "fail" => "failed",
            _ => return,
        };
        if expected.iter().any(|check| check == name) {
            let previous = observations.get(name).map(String::as_str);
            let merged = if previous == Some("failed") || status == "failed" {
                "failed"
            } else if previous == Some("skipped") || status == "skipped" {
                "skipped"
            } else {
                "passed"
            };
            observations.insert(name.to_owned(), merged.to_owned());
        }
    };
    let complete = loop {
        match input.read(&mut buffer) {
            Ok(0) => break true,
            Ok(n) => {
                digest.update(&buffer[..n]);
                if stdout && !expected.is_empty() {
                    for &byte in &buffer[..n] {
                        if byte == b'\n' {
                            if !line_overflow {
                                process_line(&line, &mut observations);
                            }
                            line.clear();
                            line_overflow = false;
                        } else if line.len() < CHECK_LINE_BYTES {
                            line.push(byte);
                        } else {
                            line_overflow = true;
                        }
                    }
                }
                let mut state = shared.state.lock().unwrap();
                let Some(job) = state
                    .jobs
                    .get_mut(&id)
                    .filter(|job| job.status == "running")
                else {
                    return;
                };
                job.updated_at = unix_millis().max(job.started_at);
                let capture = if stdout {
                    &mut job.stdout
                } else {
                    &mut job.stderr
                };
                capture.feed(&buffer[..n]);
            }
            Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => break false,
        }
    };
    if stdout && !expected.is_empty() && !line_overflow {
        process_line(&line, &mut observations);
    }
    let mut state = shared.state.lock().unwrap();
    if let Some(job) = state
        .jobs
        .get_mut(&id)
        .filter(|job| job.status == "running")
    {
        let capture = if stdout {
            &mut job.stdout
        } else {
            &mut job.stderr
        };
        capture.digest = Some(format!("{:x}", digest.finalize()));
        capture.complete = complete;
        capture.observations = observations;
        job.open_pipes -= 1;
        shared.changed.notify_all();
    }
}

/// Wait until both streams of a job have ended. After a cancellation this
/// takes at most `DRAIN`, and a reader that is still busy ends by itself.
fn wait_for_output(shared: &Shared, id: u64) {
    let mut deadline = None;
    let mut state = shared.state.lock().unwrap();
    while let Some(job) = state
        .jobs
        .get(&id)
        .filter(|job| job.status == "running" && job.open_pipes > 0)
    {
        if !job.cancelled {
            state = shared.changed.wait(state).unwrap();
            continue;
        }
        let end = *deadline.get_or_insert_with(|| Instant::now() + DRAIN);
        let left = end.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return;
        }
        state = shared.changed.wait_timeout(state, left).unwrap().0;
    }
}

/// The processes that still run in the group of an exited job. One that is
/// about to end anyway gets a moment, and a killed one gets more.
fn left_in_group(group: i32, killed: bool) -> Vec<Process> {
    let grace = if killed {
        DRAIN
    } else {
        Duration::from_millis(20)
    };
    let end = Instant::now() + grace;
    loop {
        let left = process::in_group(group);
        if left.is_empty() || Instant::now() >= end {
            return left;
        }
        thread::sleep(Duration::from_millis(5));
    }
}

/// Read text, or bytes that are not valid text as {"base64": …}.
fn os_string(value: &Value) -> Option<OsString> {
    let bytes = match value.as_str() {
        Some(text) => text.as_bytes().to_vec(),
        None => STANDARD.decode(value["base64"].as_str()?).ok()?,
    };
    (!bytes.contains(&0)).then(|| OsString::from_vec(bytes))
}

fn surroundings(req: &Value) -> Option<Surroundings> {
    let directory = match &req["cwd"] {
        Value::Null => None,
        value => Some(os_string(value).filter(|path| path.as_bytes().starts_with(b"/"))?),
    };
    let variables = match &req["env"] {
        Value::Null => Vec::new(),
        value => value
            .as_array()?
            .iter()
            .map(|pair| {
                let [name, value] = pair.as_array()?.as_slice() else {
                    return None;
                };
                let name = os_string(name)
                    .filter(|name| !name.is_empty() && !name.as_bytes().contains(&b'='))?;
                let value = match value {
                    Value::Null => None,
                    value => Some(os_string(value)?),
                };
                Some((name, value))
            })
            .collect::<Option<_>>()?,
    };
    Some(Surroundings {
        directory,
        variables,
    })
}

/// Name a job's directory in its receipt without telling where the project is.
fn receipt_directory(directory: &OsString) -> String {
    let root = if crate::profile::name() == "restricted" {
        "/workspace".into()
    } else {
        std::env::current_dir().unwrap_or_default()
    };
    match std::path::Path::new(directory).strip_prefix(root) {
        Ok(path) if path.as_os_str().is_empty() => ".".into(),
        Ok(path) => path.to_string_lossy().into_owned(),
        Err(_) => "(outside the project)".into(),
    }
}

/// The part of a long line around a match, with more after it than before.
fn excerpt(line: &str, at: usize, limit: usize) -> &str {
    let mut start = at
        .saturating_sub(limit / 4)
        .min(line.len().saturating_sub(limit));
    while !line.is_char_boundary(start) {
        start += 1;
    }
    let mut end = line.len().min(start + limit);
    while !line.is_char_boundary(end) {
        end -= 1;
    }
    &line[start..end]
}

struct Job {
    id: u64,
    run_id: String,
    task_id: Option<String>,
    started_at: u64,
    updated_at: u64,
    recipe: Option<Value>,
    command_kind: String,
    /// Where it ran, if not in the project directory itself.
    directory: Option<String>,
    pid: i32,
    open_pipes: u8,
    /// Processes of its group that outlived it, such as a started server.
    left_running: usize,
    started: Instant,
    elapsed_ms: Option<u128>,
    finished_at: Option<u64>,
    status: &'static str,
    returncode: Option<i32>,
    stdout: Capture,
    stderr: Capture,
    cancelled: bool,
    notify: bool,
    // Set when the job reports its end through a mairc route.
    notice: Option<route::Notice>,
    // The client gave up the finished task's result before its time ran out.
    released: bool,
}

impl Job {
    fn metadata(&self) -> Value {
        let mut metadata = json!({"id":self.id,"run_id":self.run_id,"started_at":self.started_at,"updated_at":self.updated_at,"status":self.status,"returncode":self.returncode,
            "duration_ms":self.duration_ms(),"finished_at":self.finished_at_ms(),
            "stdout_lines":self.stdout.count(),"stderr_lines":self.stderr.count(),
            "stdout_truncated":self.stdout.truncated(),"stderr_truncated":self.stderr.truncated()});
        if let Some(notice) = &self.notice {
            metadata["notice"] = notice.public(&self.run_id);
        }
        if self.left_running > 0 {
            metadata["left_running"] = json!(self.left_running);
        }
        metadata
    }

    fn line(&self) -> String {
        format!("job {}: {}{}", self.id, self.status, self.left_note())
    }

    fn left_note(&self) -> String {
        match self.left_running {
            0 => String::new(),
            1 => ", 1 background process of it still runs (cancel ends it)".into(),
            n => format!(", {n} background processes of it still run (cancel ends them)"),
        }
    }

    // A running job reports the time so far. A job recovered after a crash was
    // never seen to stop, so it has no duration.
    fn duration_ms(&self) -> Option<u128> {
        if self.status == "running" {
            Some(self.started.elapsed().as_millis())
        } else {
            self.elapsed_ms
        }
    }

    // Replies give every time in milliseconds. `finished_at` holds seconds for
    // expiry; `updated_at` stops at the finish and has the precise time.
    fn finished_at_ms(&self) -> Option<u64> {
        self.finished_at.map(|_| self.updated_at)
    }

    /// A running task, or a finished one whose result is still promised to
    /// its client. It counts against the task allowance, not the job limit.
    fn task_protected(&self, now: u64) -> bool {
        self.task_id.is_some()
            && !self.released
            && (self.status == "running" || now < self.updated_at.saturating_add(TASK_TTL_MS))
    }

    /// Reserve both full streams until their readers have finished. The
    /// prefix and tail are distinct buffers, even where their contents overlap.
    fn output_charge(&self) -> usize {
        if self.status == "running" {
            JOB_OUTPUT_BYTES
        } else {
            self.stdout.bytes.len()
                + self.stdout.tail.len()
                + self.stderr.bytes.len()
                + self.stderr.tail.len()
        }
    }

    fn receipt(&self) -> Value {
        fn stream(capture: &Capture) -> Value {
            let total = capture.total_bytes;
            let prefix = capture.bytes.len();
            let suffix = total.saturating_sub(capture.tail.len());
            let mut ranges = vec![];
            if prefix > 0 {
                ranges.push(json!({"start":0,"end":prefix}));
            }
            if suffix > prefix && suffix < total {
                ranges.push(json!({"start":suffix,"end":total}));
            } else if suffix <= prefix && total > prefix {
                ranges = vec![json!({"start":0,"end":total})];
            }
            let gaps = if suffix > prefix {
                vec![json!({"start":prefix,"end":suffix})]
            } else {
                vec![]
            };
            json!({"bytes_observed":total,"sha256":capture.digest,"digest_state":if capture.digest.is_none() {"unavailable"} else if capture.complete {"complete"} else {"partial"},"capture_complete":capture.complete,"retained_ranges":ranges,"gaps":gaps})
        }
        let expected = self
            .recipe
            .as_ref()
            .and_then(|recipe| recipe.get("expected_checks"))
            .and_then(Value::as_array);
        let observations = &self.stdout.observations;
        let passed = observations
            .values()
            .filter(|status| *status == "passed")
            .count();
        let failed = observations
            .values()
            .filter(|status| *status == "failed")
            .count();
        let skipped = observations
            .values()
            .filter(|status| *status == "skipped")
            .count();
        let has_gap = self
            .stdout
            .total_bytes
            .saturating_sub(self.stdout.tail.len())
            > self.stdout.bytes.len();
        let verdict = expected.filter(|checks| !checks.is_empty()).map(|checks| {
            if failed > 0
                || self.status == "failed"
                || self.returncode.is_some_and(|code| code != 0)
                    && self.status != "cancelled"
                    && self.status != "interrupted"
            {
                "failed"
            } else if self.status != "completed"
                || !self.stdout.complete
                || has_gap
                || skipped > 0
                || observations.len() < checks.len()
            {
                "incomplete"
            } else {
                "passed"
            }
        });
        let checks = match expected {
            Some(expected) => {
                json!({"expected":expected,"run":passed+failed,"passed":passed,"failed":failed,"skipped":skipped,"missing":expected.len().saturating_sub(observations.len()),"observations":observations,"verdict":verdict,"source":"stdout line parser; self-reported by command"})
            }
            None => {
                json!({"expected":null,"run":null,"passed":null,"failed":null,"skipped":null,"verdict":null,"source":"not measured"})
            }
        };
        json!({"version":1,"run_id":self.run_id,"job_id":self.id,
            "inputs":{"recipe":self.recipe,"source_revision":self.recipe.as_ref().and_then(|r|r.get("source_revision")),
                "working_tree":null,"tool_versions":self.recipe.as_ref().and_then(|r|r.get("tool_versions")),"profile":crate::profile::name()},
            "execution":{"requested_action":self.recipe.as_ref().and_then(|recipe| recipe.get("name")),"command":self.command_kind,"working_directory":self.directory.as_deref().unwrap_or("."),"started_at":self.started_at,"finished_at":self.finished_at_ms(),"status":self.status,"returncode":self.returncode},
            "checks":checks,
            "evidence":{"stdout":stream(&self.stdout),"stderr":stream(&self.stderr),"result_ref":self.id},
            "review":{"producer":null,"verifier":null},"integrity":"local observation; not protected against local modification"})
    }
}

#[derive(Default)]
struct State {
    jobs: BTreeMap<u64, Job>,
    /// Process groups that outlived their job, by job ID. The exited leader of
    /// each stays unreaped, so that its group ID cannot be reused.
    leftovers: BTreeMap<u64, i32>,
    result_waiters: usize,
    next: u64,
    foreground: Option<u64>,
    closed: bool,
    archive: Option<archive::Archive>,
    storage_error: Option<String>,
    max_jobs: usize,
    max_tasks: usize,
    max_output_bytes: Option<usize>,
    ttl_secs: Option<u64>,
    routes: route::Routes,
    #[cfg(test)]
    fail_persist: bool,
}

struct Shared {
    state: Mutex<State>,
    changed: Condvar,
}

#[derive(Debug, Default)]
struct EvictionPlan {
    ids: Vec<u64>,
    jobs_short: usize,
    bytes_short: usize,
}

#[derive(Clone)]
pub struct Jobs {
    shared: Arc<Shared>,
}

impl Default for Jobs {
    fn default() -> Self {
        Self::new()
    }
}

fn error(message: impl std::fmt::Display) -> Value {
    json!({"ok":false,"text":message.to_string()})
}

fn missing_job() -> Value {
    json!({"ok":false,"text":"job not found","error_code":"job_not_found"})
}

pub fn run_changed() -> Value {
    json!({"ok":false,"text":"job number now belongs to a different run","error_code":"run_changed"})
}

// A guarded request must be rejected by older daemons, which only accept
// integer IDs. An extra top-level field could be silently ignored.
pub fn job_key(id: u64, run_id: Option<&str>) -> Value {
    match run_id {
        None => json!(id),
        Some(run) => json!({"job":id,"run_id":run}),
    }
}

fn parse_key(key: &Value) -> Option<(u64, Option<&str>)> {
    if let Some(id) = key.as_u64() {
        return Some((id, None));
    }
    let run = key["run_id"].as_str().filter(|run| !run.is_empty())?;
    Some((key["job"].as_u64()?, Some(run)))
}

fn count_limit(key: &str, max: usize, default: usize) -> anyhow::Result<usize> {
    match std::env::var(key) {
        Ok(value) => value
            .parse()
            .ok()
            .filter(|value| (1..=max).contains(value))
            .ok_or_else(|| anyhow::anyhow!("{key} must be an integer from 1 to {max}")),
        Err(std::env::VarError::NotPresent) => Ok(default),
        Err(error) => Err(error.into()),
    }
}

pub fn retention_limit() -> anyhow::Result<usize> {
    count_limit("IRIPPYBOX_MAX_JOBS", MAX_JOBS, MAX_JOBS)
}

/// How many tasks may be running or have a result still promised to their
/// client. Without a setting it follows the job limit.
pub fn task_limit() -> anyhow::Result<usize> {
    count_limit("IRIPPYBOX_MAX_TASKS", MAX_TASKS, retention_limit()?)
}

/// Optional session allowance for captured stdout and stderr, in MiB.
pub fn output_limit_mb() -> anyhow::Result<Option<usize>> {
    let Some(raw) = std::env::var_os("IRIPPYBOX_MAX_OUTPUT_MB") else {
        return Ok(None);
    };
    let mb = raw
        .to_str()
        .and_then(|s| s.parse::<usize>().ok())
        .filter(|mb| (MIN_OUTPUT_MB..=MAX_OUTPUT_MB).contains(mb))
        .ok_or_else(|| {
            anyhow::anyhow!(
                "IRIPPYBOX_MAX_OUTPUT_MB must be an integer from {MIN_OUTPUT_MB} to {MAX_OUTPUT_MB}"
            )
        })?;
    Ok(Some(mb))
}

pub fn expiry_seconds() -> anyhow::Result<Option<u64>> {
    match std::env::var("IRIPPYBOX_JOB_TTL_SECS") {
        Ok(value) => {
            let seconds = value.parse::<u64>().map_err(|_| {
                anyhow::anyhow!("IRIPPYBOX_JOB_TTL_SECS must be a positive integer")
            })?;
            anyhow::ensure!(
                seconds > 0,
                "IRIPPYBOX_JOB_TTL_SECS must be a positive integer"
            );
            Ok(Some(seconds))
        }
        Err(std::env::VarError::NotPresent) => Ok(None),
        Err(error) => Err(error.into()),
    }
}

pub(super) fn unix_now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

fn unix_millis() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis()
        .min(u64::MAX as u128) as u64
}

fn opaque_id(prefix: &str) -> std::io::Result<String> {
    let mut bytes = [0; 16];
    std::fs::File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    Ok(format!(
        "{prefix}{}",
        bytes
            .iter()
            .map(|byte| format!("{byte:02x}"))
            .collect::<String>()
    ))
}

impl Jobs {
    pub(crate) fn snapshot(&self) -> Vec<Value> {
        self.shared
            .state
            .lock()
            .unwrap()
            .jobs
            .values()
            .map(Job::metadata)
            .collect()
    }
    pub fn take_notices(&self) -> Vec<String> {
        let mut state = self.shared.state.lock().unwrap();
        state
            .jobs
            .values_mut()
            .filter(|job| job.notify && job.status != "running")
            .take(8)
            .map(|job| {
                job.notify = false;
                format!(
                    "job {}: {} ({} ms)",
                    job.id,
                    job.status,
                    job.elapsed_ms.unwrap_or_default()
                )
            })
            .collect()
    }

    pub fn new() -> Self {
        Self {
            shared: Arc::new(Shared {
                state: Mutex::new(State {
                    max_jobs: MAX_JOBS,
                    max_tasks: MAX_TASKS,
                    ..State::default()
                }),
                changed: Condvar::new(),
            }),
        }
    }

    pub fn open(name: &str) -> anyhow::Result<Self> {
        let name = crate::profile::storage_name(name);
        let name = name.as_str();
        let max_jobs = retention_limit()?;
        let max_tasks = task_limit()?;
        let max_output_bytes = output_limit_mb()?.map(|mb| mb * MIB);
        let ttl_secs = expiry_seconds()?;
        let (archive, jobs, next, recovered, routes) = archive::open(name)?;
        let mut state = State {
            jobs,
            next,
            archive,
            max_jobs,
            max_tasks,
            max_output_bytes,
            ttl_secs,
            routes,
            ..State::default()
        };
        // Expired jobs go first, so that a lowered job limit is not spent on
        // them at the cost of a job that would have stayed.
        let now = unix_millis();
        let pruned = state.remove_expired(now);
        // A lowered allowance cannot revoke a task or an undelivered report.
        // Keep those readable and refuse new work until it fits.
        let evicted = state.eviction_plan(now, 0, 0).ids;
        for id in &evicted {
            state.jobs.remove(id);
        }
        if recovered || !pruned.is_empty() || !evicted.is_empty() {
            state.persist()?;
        }
        let shared = Arc::new(Shared {
            state: Mutex::new(state),
            changed: Condvar::new(),
        });
        // Reports the last daemon recorded but could not send go out now.
        route::start_courier(&shared, &mut shared.state.lock().unwrap());
        Ok(Self { shared })
    }

    pub fn handle(&self, req: &Value) -> Value {
        self.handle_cell(req, None)
    }

    pub fn handle_cell(&self, req: &Value, abandoned: Option<&AtomicBool>) -> Value {
        let op = req.get("op").and_then(Value::as_str);
        // A launch prunes under its admission lock using the same timestamp.
        if op != Some("run") {
            self.shared.state.lock().unwrap().prune(unix_millis());
        }
        let mut response = match op {
            Some("run") => self.run(req, abandoned),
            Some("jobs") => {
                let state = self.shared.state.lock().unwrap();
                let jobs: Vec<_> = state.jobs.values().map(Job::metadata).collect();
                let text = state
                    .jobs
                    .values()
                    .map(Job::line)
                    .collect::<Vec<_>>()
                    .join("\n");
                let mut reply = json!({"ok":true,"text":text,"jobs":jobs});
                if let Some(limit) = state.max_output_bytes {
                    reply["output_limit_bytes"] = json!(limit);
                    reply["output_reserved_bytes"] = json!(state.output_charge());
                }
                reply
            }
            Some("result") => self.result(req),
            Some("cancel") => self.cancel(req),
            Some("task_get") => self.task(req, false),
            Some("task_cancel") => self.task(req, true),
            Some("task_release") => self.release(req),
            _ => error("unknown job operation"),
        };
        if let Some(message) = &self.shared.state.lock().unwrap().storage_error {
            let text = response["text"].as_str().unwrap_or_default().to_owned();
            response["text"] = json!(format!("{text}\n[Job storage failed: {message}]"));
            response["storage_error"] = json!(message);
        }
        response
    }

    fn run(&self, req: &Value, abandoned: Option<&AtomicBool>) -> Value {
        let mut command = match req.get("command") {
            Some(Value::String(s)) => {
                let mut c = Command::new("/bin/sh");
                // The separator stops the shell reading a leading hyphen as its own options.
                c.arg("-c").arg("--").arg(s);
                c
            }
            // A command can also be text that is not valid UTF-8.
            Some(value @ Value::Object(_)) if os_string(value).is_some() => {
                let mut c = Command::new("/bin/sh");
                c.arg("-c").arg("--").args(os_string(value));
                c
            }
            Some(Value::Array(args))
                if !args.is_empty() && args.iter().all(|arg| os_string(arg).is_some()) =>
            {
                let mut args = args.iter().filter_map(os_string);
                let mut c = Command::new(args.next().unwrap());
                c.args(args);
                c
            }
            _ => return error("command must be a string or nonempty string array"),
        };
        let Some(surroundings) = surroundings(req) else {
            return error("cwd must be an absolute path and env a list of [name, value] pairs");
        };
        let directory = surroundings.directory.as_ref().map(receipt_directory);
        let background = match req.get("background") {
            None => false,
            Some(Value::Bool(b)) => *b,
            _ => return error("background must be a boolean"),
        };
        let task = match req.get("task") {
            None => false,
            Some(Value::Bool(value)) => *value,
            _ => return error("task must be a boolean"),
        };
        if task && !background {
            return error("tasks must run in the background");
        }
        let recipe = match req.get("recipe") {
            None | Some(Value::Null) => None,
            Some(value) => {
                let Some(name) = value
                    .get("name")
                    .and_then(Value::as_str)
                    .filter(|s| !s.is_empty() && s.len() <= 256)
                else {
                    return error("recipe name is required");
                };
                let Some(digest) = value
                    .get("digest")
                    .and_then(Value::as_str)
                    .filter(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
                else {
                    return error("recipe digest must be SHA-256 hex");
                };
                let Some(checks) = value
                    .get("expected_checks")
                    .and_then(Value::as_array)
                    .filter(|v| {
                        v.len() <= 128
                            && v.iter().all(|x| {
                                x.as_str().is_some_and(|s| {
                                    !s.is_empty() && s.len() <= 1024 && !s.contains(['\n', '\r'])
                                })
                            })
                    })
                else {
                    return error("recipe expected_checks must be a bounded string array");
                };
                let unique: std::collections::BTreeSet<_> =
                    checks.iter().filter_map(Value::as_str).collect();
                if unique.len() != checks.len() {
                    return error("recipe expected_checks must be unique");
                }
                let fingerprint = value.get("input_fingerprint");
                if fingerprint.is_some_and(|item| {
                    !item.is_null() && !item.as_str().is_some_and(|s| s.len() <= 1024)
                }) {
                    return error("invalid input fingerprint");
                }
                Some(
                    json!({"name":name,"digest":digest,"input_fingerprint":fingerprint,"expected_checks":checks,
                        "source_revision":value["source_revision"],"builtin":value["builtin"],
                        "tool_versions":{"irippybox":env!("CARGO_PKG_VERSION")},"provenance":"verification request"}),
                )
            }
        };
        let route = match req.get("route") {
            None | Some(Value::Null) => None,
            Some(Value::String(label)) if route::valid_label(label) => Some(label.as_str()),
            _ => return error("route must be the label of a registered route"),
        };
        let mut state = self.shared.state.lock().unwrap();
        // Check under the same lock that publishes the foreground job. The
        // disconnect watcher either prevents the launch or sees its job ID.
        if abandoned.is_some_and(|flag| flag.load(Ordering::Acquire)) {
            return error("cell cancelled");
        }
        if state.closed {
            return error("job manager is shut down");
        }
        if task && state.archive.is_none() {
            return error("durable task storage is not enabled");
        }
        let now = unix_millis();
        state.prune(now);
        if let Some(message) = &state.storage_error {
            return error(format!("job storage failed: {message}"));
        }
        if let Some(label) = route
            && let Err(err) = state.routes.claimable(label, unix_millis())
        {
            return error(format!("{err:#}"));
        }
        if state
            .jobs
            .values()
            .filter(|j| j.status == "running")
            .count()
            >= crate::profile::max_active()
        {
            return error("active job limit reached");
        }
        if !background && state.foreground.is_some() {
            return error("a foreground job is already running");
        }
        let plan = match state.launch_plan(now, task) {
            Ok(plan) => plan,
            Err(refusal) => return refusal,
        };
        let Some(id) = state.next.checked_add(1).filter(|id| *id < u64::MAX) else {
            return error("job ID space exhausted");
        };
        let run_id = match opaque_id("run_") {
            Ok(value) => value,
            Err(err) => return error(format!("cannot allocate run ID: {err}")),
        };
        let task_id = if task {
            match opaque_id("task_") {
                Ok(value) => Some(value),
                Err(err) => return error(format!("cannot allocate task ID: {err}")),
            }
        } else {
            None
        };
        let started_at = unix_millis();
        let command_kind = if !req["command"].is_array() {
            "shell command (redacted)"
        } else {
            "argument vector (redacted)"
        }
        .to_owned();
        command = match crate::profile::command(command, surroundings) {
            Ok(command) => command,
            Err(err) => return error(format!("{err:#}")),
        };
        command
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .process_group(0);
        let mut child = match crate::spawn_child(command) {
            Ok(child) => child,
            Err(e) => return error(format!("failed to start command: {e}")),
        };
        let evicted: Vec<_> = plan
            .ids
            .into_iter()
            .filter_map(|id| state.jobs.remove(&id).map(|job| (id, job)))
            .collect();
        let previous_next = state.next;
        state.next = id;
        let pid = child.id() as i32;
        let stdout = child.stdout.take().unwrap();
        let stderr = child.stderr.take().unwrap();
        let notice = route.and_then(|label| state.routes.claim(label, id));
        state.jobs.insert(
            id,
            Job {
                id,
                run_id,
                task_id,
                started_at,
                updated_at: started_at,
                recipe,
                command_kind,
                directory,
                pid,
                open_pipes: 2,
                left_running: 0,
                started: Instant::now(),
                elapsed_ms: None,
                finished_at: None,
                status: "running",
                returncode: None,
                stdout: Capture::default(),
                stderr: Capture::default(),
                cancelled: false,
                notify: background && req["notify"] == true,
                notice,
                released: false,
            },
        );
        if let Err(err) = state.persist() {
            unsafe {
                libc::kill(-pid, libc::SIGKILL);
            }
            let _ = child.wait();
            state.jobs.remove(&id);
            if let Some(label) = route {
                state.routes.release(label);
            }
            state.jobs.extend(evicted);
            state.next = previous_next;
            state.storage_error = Some(format!("{err:#}"));
            return error(format!("job storage failed: {err:#}"));
        }
        // The archive is committed. Release the old buffers before a foreground
        // command fills its own captures or waits for the child to exit.
        drop(evicted);
        if !background {
            state.foreground = Some(id);
        }
        crate::events::publish("job.started", state.jobs[&id].metadata());
        let shared = Arc::clone(&self.shared);
        thread::spawn(move || {
            let out_shared = Arc::clone(&shared);
            let err_shared = Arc::clone(&shared);
            thread::spawn(move || capture_pipe(stdout, &out_shared, id, true));
            thread::spawn(move || capture_pipe(stderr, &err_shared, id, false));
            // Keep the leader unreaped while descendants still hold its pipes. This
            // reserves the process-group ID until cancellation can no longer need it.
            wait_for_output(&shared, id);
            // Observe exit without reaping, so shutdown cannot signal a reused PID.
            let mut left = Vec::new();
            let returncode = match process::exit_status(pid, true) {
                Ok(status) => {
                    let state = shared.state.lock().unwrap();
                    let killed = state.jobs.get(&id).is_some_and(|job| job.cancelled);
                    drop(state);
                    left = left_in_group(pid, killed);
                    status
                }
                Err(_) => {
                    if let Some(job) = shared.state.lock().unwrap().jobs.get_mut(&id) {
                        job.pid = 0;
                    }
                    let exit = child.wait().ok();
                    exit.and_then(|s| s.code().or_else(|| s.signal().map(|signal| -signal)))
                }
            };
            let mut state = shared.state.lock().unwrap();
            if left.is_empty() {
                let _ = child.wait();
            } else {
                state.leftovers.insert(id, pid);
            }
            let closed = state.closed;
            if let Some(job) = state
                .jobs
                .get_mut(&id)
                .filter(|job| job.status == "running")
            {
                job.elapsed_ms = Some(job.started.elapsed().as_millis());
                job.finished_at = Some(unix_now());
                job.updated_at = unix_millis().max(job.started_at);
                job.returncode = returncode;
                job.left_running = left.len();
                job.status = if closed {
                    "interrupted"
                } else if job.cancelled {
                    "cancelled"
                } else if returncode == Some(0) {
                    "completed"
                } else {
                    "failed"
                };
                // The report is fixed and saved with the result before any send.
                route::finish(job);
            }
            if !state.closed
                && let Err(err) = state.persist()
            {
                state.storage_error = Some(format!("{err:#}"));
            }
            if let Some(job) = state.jobs.get(&id).filter(|job| job.status != "running") {
                crate::events::publish("job.finished", job.metadata());
            }
            route::start_courier(&shared, &mut state);
            shared.changed.notify_all();
            drop(state);
            while !left.is_empty() {
                match left.iter().find_map(|process| Handle::open(*process)) {
                    Some(handle) => {
                        handle.wait(None);
                    }
                    None => thread::sleep(Duration::from_millis(100)),
                }
                let mut state = shared.state.lock().unwrap();
                left = process::in_group(pid);
                if let Some(job) = state.jobs.get_mut(&id) {
                    job.left_running = left.len();
                }
                if left.is_empty() {
                    // Give the group ID back only after forgetting it.
                    state.leftovers.remove(&id);
                    let _ = child.wait();
                }
            }
        });
        if !background {
            let mut deadline = None;
            while let Some(job) = state.jobs.get(&id).filter(|j| j.status == "running") {
                if job.cancelled {
                    // An escaped descendant can keep a pipe open after the
                    // group is killed. Let the reader finish independently.
                    let end =
                        deadline.get_or_insert_with(|| Instant::now() + Duration::from_millis(200));
                    let remaining = end.saturating_duration_since(Instant::now());
                    if remaining.is_zero() {
                        break;
                    }
                    state = self
                        .shared
                        .changed
                        .wait_timeout(state, remaining)
                        .unwrap()
                        .0;
                } else {
                    state = self.shared.changed.wait(state).unwrap();
                }
            }
            if state.foreground == Some(id) {
                state.foreground = None;
            }
        }
        if let Some(message) = &state.storage_error {
            return error(format!("job storage failed: {message}"));
        }
        let job = &state.jobs[&id];
        let mut response = job.metadata();
        response["ok"] = json!(true);
        response["text"] = json!(job.line());
        if let Some(task_id) = &job.task_id {
            response["task_id"] = json!(task_id);
            response["ttl_ms"] = json!(TASK_TTL_MS);
            response["created_at"] = json!(job.started_at);
        }
        response
    }

    fn result(&self, req: &Value) -> Value {
        let Some((id, expected)) = parse_key(&req["id"]) else {
            return error("id must be a nonnegative integer or a job and run_id");
        };
        let wait = req.get("wait_ms").and_then(Value::as_u64).unwrap_or(0);
        if wait > MAX_WAIT_MS {
            return error(format!("wait_ms must be at most {MAX_WAIT_MS}"));
        }
        let mut state = self.shared.state.lock().unwrap();
        if wait > 0 && state.result_waiters < MAX_RESULT_WAITERS {
            // Release the mutex while waiting. Other jobs and partial output can
            // wake this condition, so always recheck the requested job.
            state.result_waiters += 1;
            state = self
                .shared
                .changed
                .wait_timeout_while(state, Duration::from_millis(wait), |state| {
                    !state.closed
                        && state.jobs.get(&id).is_some_and(|j| {
                            j.status == "running" && expected.is_none_or(|run| run == j.run_id)
                        })
                })
                .unwrap()
                .0;
            state.result_waiters -= 1;
        }
        let Some(job) = state.jobs.get(&id) else {
            return missing_job();
        };
        if expected.is_some_and(|run| run != job.run_id) {
            return run_changed();
        }
        let action = req
            .get("action")
            .and_then(Value::as_str)
            .unwrap_or("summary");
        let mut response = job.metadata();
        response["ok"] = json!(true);
        if action == "summary" {
            if job.status == "running" && state.result_waiters < MAX_RESULT_WAITERS {
                response["max_wait_ms"] = json!(MAX_WAIT_MS);
            }
            let exit = match job.returncode {
                Some(code) => code.to_string(),
                None if job.status == "running" => "pending".to_owned(),
                None => "unknown".to_owned(),
            };
            response["text"] = json!(format!(
                "job {}: {}, exit {}, {} stdout lines, {} stderr lines{}{}",
                id,
                job.status,
                exit,
                job.stdout.count(),
                job.stderr.count(),
                if job.stdout.truncated() || job.stderr.truncated() {
                    " (capture truncated)"
                } else {
                    ""
                },
                job.left_note()
            ));
            return response;
        }
        if action == "receipt" {
            let receipt = job.receipt();
            let checks = &receipt["checks"];
            let verdict = checks["verdict"].as_str().unwrap_or("not measured");
            response["text"] = json!(format!(
                "job {} / {}: {}, exit {}; checks: {}, passed {}, failed {}, skipped {}, missing {}",
                job.id,
                job.run_id,
                job.status,
                job.returncode
                    .map_or_else(|| "unknown".to_owned(), |code| code.to_string()),
                verdict,
                checks["passed"],
                checks["failed"],
                checks["skipped"],
                checks["missing"]
            ));
            response["receipt"] = receipt;
            return response;
        }
        let capture = match req
            .get("stream")
            .and_then(Value::as_str)
            .unwrap_or("stdout")
        {
            "stdout" => &job.stdout,
            "stderr" => &job.stderr,
            _ => return error("stream must be stdout or stderr"),
        };
        if action == "read" {
            let offset = match req.get("offset") {
                None => 0,
                Some(value) => match value.as_u64() {
                    Some(value) => value,
                    None => return error("offset must be a nonnegative integer"),
                },
            };
            let limit = match req.get("limit") {
                None => RESPONSE_BYTES as u64,
                Some(value) => match value.as_u64() {
                    Some(value) if (1..=RESPONSE_BYTES as u64).contains(&value) => value,
                    _ => return error("limit must be between 1 and 65536"),
                },
            };
            let total = capture.total_bytes as u64;
            if offset > total {
                return error("offset exceeds observed output");
            }
            let prefix_end = capture.bytes.len() as u64;
            let suffix_start = total.saturating_sub(capture.tail.len() as u64);
            let mut cursor = offset;
            let mut gap = false;
            if cursor >= prefix_end && cursor < suffix_start {
                cursor = suffix_start;
                gap = true;
            }
            let start = cursor;
            let mut bytes = Vec::new();
            if cursor < prefix_end {
                let end = prefix_end.min(cursor.saturating_add(limit));
                bytes.extend_from_slice(&capture.bytes[cursor as usize..end as usize]);
                cursor = end;
            }
            if cursor >= suffix_start && cursor < total && (bytes.len() as u64) < limit {
                let count = ((limit - bytes.len() as u64).min(total - cursor)) as usize;
                bytes.extend(
                    capture
                        .tail
                        .iter()
                        .skip((cursor - suffix_start) as usize)
                        .take(count)
                        .copied(),
                );
                cursor += count as u64;
            }
            let eof = capture.complete && cursor == total;
            let previous = if start == 0 {
                Some(b'\n')
            } else if start <= prefix_end {
                capture.bytes.get(start as usize - 1).copied()
            } else if start > suffix_start {
                capture
                    .tail
                    .get((start - suffix_start - 1) as usize)
                    .copied()
            } else {
                capture.tail_last_dropped
            };
            response["text"] = json!(String::from_utf8_lossy(&bytes));
            response["data_base64"] = json!(STANDARD.encode(&bytes));
            response["offset"] = json!(start);
            response["next_offset"] = json!(cursor);
            response["gap"] = json!(gap);
            response["eof"] = json!(eof);
            response["partial_line"] = json!(
                !bytes.is_empty() && (previous != Some(b'\n') || bytes.last() != Some(&b'\n'))
            );
            response["total_bytes"] = json!(total);
            return response;
        }
        let suffix_only = action == "tail" && capture.tail_last_dropped.is_some();
        // If the retained regions touch, reconstruct the original byte stream
        // before decoding. This also handles a cut inside a Unicode character.
        let excess = capture.total_bytes.saturating_sub(capture.bytes.len());
        let gap = excess > capture.tail.len();
        let joined;
        let prefix_bytes = if suffix_only {
            &[][..]
        } else if excess > 0 && !gap {
            joined = capture
                .bytes
                .iter()
                .chain(capture.tail.iter().skip(capture.tail.len() - excess))
                .copied()
                .collect::<Vec<_>>();
            &joined
        } else {
            capture.bytes.as_slice()
        };
        let suffix_bytes: Vec<u8> = if suffix_only || gap {
            capture.tail.iter().copied().collect()
        } else {
            Vec::new()
        };
        let suffix_first = capture.tail_newlines_dropped + 1;
        let first_line = if suffix_only { suffix_first } else { 1 };
        let prefix = String::from_utf8_lossy(prefix_bytes);
        let suffix = String::from_utf8_lossy(&suffix_bytes);
        let all = prefix.lines().enumerate().map(|(i, s)| (i + 1, s)).chain(
            suffix
                .lines()
                .enumerate()
                .map(|(i, s)| (i + suffix_first, s)),
        );
        let start = req.get("start").and_then(Value::as_u64).unwrap_or(1).max(1) as usize;
        let end = req.get("end").and_then(Value::as_u64).unwrap_or(u64::MAX) as usize;
        let requested = req.get("n").and_then(Value::as_u64).unwrap_or(20);
        let n = requested.min(RESPONSE_LINES as u64) as usize;
        let limit = req
            .get("limit")
            .and_then(Value::as_u64)
            .unwrap_or(100)
            .min(RESPONSE_LINES as u64) as usize;
        let pattern = req.get("pattern").and_then(Value::as_str);
        if action == "grep" && pattern.is_none() {
            return error("grep requires a string pattern");
        }
        if !matches!(action, "lines" | "tail" | "grep" | "failures" | "errors") {
            return error("unknown result action");
        }
        let mut lines = Vec::new();
        let mut size = 0;
        let mut omitted = false;
        for (number, line) in all {
            let found = match action {
                "grep" => line.find(pattern.unwrap()),
                "failures" => line.to_ascii_lowercase().find("fail"),
                "errors" => line.to_ascii_lowercase().find("error"),
                _ => None,
            };
            let selected = match action {
                "lines" => number >= start && number <= end,
                "tail" => number > capture.count().saturating_sub(n),
                _ => found.is_some(),
            };
            if !selected {
                continue;
            }
            if lines.len()
                >= if matches!(action, "grep" | "failures" | "errors") {
                    limit
                } else {
                    RESPONSE_LINES
                }
            {
                omitted = true;
                break;
            }
            let available = RESPONSE_BYTES.saturating_sub(size);
            if line.len() > available {
                omitted = true;
                if let Some(at) = found.filter(|_| available > 0) {
                    let part = excerpt(line, at, available.min(EXCERPT_BYTES));
                    size += part.len();
                    lines.push(json!({"line":number,"text":part}));
                    continue;
                }
                if available > 0 {
                    let part = if action == "tail" {
                        let mut start = line.len() - available;
                        while !line.is_char_boundary(start) {
                            start += 1;
                        }
                        &line[start..]
                    } else {
                        let mut end = available;
                        while !line.is_char_boundary(end) {
                            end -= 1;
                        }
                        &line[..end]
                    };
                    lines.push(json!({"line":number,"text":part}));
                }
                break;
            }
            size += line.len();
            lines.push(json!({"line":number,"text":line}));
        }
        let mut text = lines
            .iter()
            .filter_map(|v| v["text"].as_str())
            .collect::<Vec<_>>()
            .join("\n");
        let requested_first = capture.count().saturating_sub(n) + 1;
        let missing_tail = action == "tail"
            && n > 0
            && (first_line > requested_first
                || (first_line == requested_first
                    && capture.tail_last_dropped.is_some()
                    && capture.tail_last_dropped != Some(b'\n')));
        // The stream-wide flags describe the capture. Here only flag data
        // missing from the requested selection, including partial boundary lines.
        let incomplete = match action {
            "tail" => missing_tail || (requested > n as u64 && capture.count() > n),
            "lines" if gap => {
                let prefix_end = prefix
                    .lines()
                    .count()
                    .saturating_sub(usize::from(!prefix_bytes.ends_with(b"\n")));
                let suffix_start =
                    suffix_first + usize::from(capture.tail_last_dropped != Some(b'\n'));
                start < suffix_start && end > prefix_end && start <= capture.count()
            }
            _ => gap,
        };
        let truncated = omitted || incomplete;
        // The text is empty without a hit, so that programs can test it. The
        // note keeps a person or model from reading that as good news.
        if action == "grep" && lines.is_empty() && !omitted {
            let (name, other_name, other) = if std::ptr::eq(capture, &job.stdout) {
                ("stdout", "stderr", job.stderr.count())
            } else {
                ("stderr", "stdout", job.stdout.count())
            };
            let scope = match (gap, job.status) {
                (true, _) => " in the part of the output that was kept",
                (false, "running") => " so far",
                _ => "",
            };
            let mut note = format!(
                "No {name} line contains {}{scope}. The search is for plain text, not a regular expression.",
                json!(pattern)
            );
            if other > 0 {
                note.push_str(&format!(
                    " {other} {other_name} line{} not searched.",
                    if other == 1 { " was" } else { "s were" }
                ));
            }
            response["note"] = json!(note);
        }
        if truncated {
            if !text.is_empty() {
                text.push('\n');
            }
            text.push_str("[Output truncated]");
        }
        response["text"] = json!(text);
        response["lines"] = json!(lines);
        response["selection_truncated"] = json!(truncated);
        response
    }

    fn cancel(&self, req: &Value) -> Value {
        let Some((id, expected)) = parse_key(&req["id"]) else {
            return error("id must be a nonnegative integer or a job and run_id");
        };
        let mut state = self.shared.state.lock().unwrap();
        let leftover = state.leftovers.get(&id).copied();
        let Some(job) = state.jobs.get_mut(&id) else {
            return missing_job();
        };
        if expected.is_some_and(|run| run != job.run_id) {
            return run_changed();
        }
        if let Some(group) = leftover {
            // SAFETY: the unreaped leader keeps this group ID reserved.
            unsafe { libc::kill(-group, libc::SIGKILL) };
            return json!({"ok":true,"text":format!("job {id}: its background processes were ended"),"id":id});
        }
        if job.status != "running" {
            return json!({"ok":false,"text":"job is not running","error_code":"job_not_running"});
        }
        if job.pid <= 0 {
            return error("job process is no longer available for cancellation");
        }
        // Each child starts its own process group, so its descendants are signalled too.
        if unsafe { libc::kill(-job.pid, libc::SIGKILL) } != 0 {
            return error(format!(
                "cancel failed: {}",
                std::io::Error::last_os_error()
            ));
        }
        job.cancelled = true;
        self.shared.changed.notify_all();
        json!({"ok":true,"text":format!("job {id}: cancellation requested"),"id":id})
    }

    fn task(&self, req: &Value, cancel: bool) -> Value {
        let Some(task_id) = req.get("task_id").and_then(Value::as_str) else {
            return error("task_id must be a string");
        };
        let id = {
            let state = self.shared.state.lock().unwrap();
            let Some(job) = state.jobs.values().find(|job| {
                job.task_id.as_deref() == Some(task_id) && job.task_protected(unix_millis())
            }) else {
                return error("task not found or expired");
            };
            job.id
        };
        if cancel {
            let result = self.cancel(&json!({"id":id}));
            if result["ok"] != true {
                return result;
            }
        }
        let state = self.shared.state.lock().unwrap();
        let Some(job) = state.jobs.get(&id) else {
            return error("task not found or expired");
        };
        if job.status != "running" && state.storage_error.is_some() {
            return json!({"ok":false,"retryable":true,"text":"job result has not been durably stored; retry the task request"});
        }
        let mut response = job.metadata();
        response["ok"] = json!(true);
        response["task_id"] = json!(task_id);
        response["created_at"] = json!(job.started_at);
        response["ttl_ms"] = if job.status == "running" {
            Value::Null
        } else {
            json!(TASK_TTL_MS)
        };
        response["text"] = json!(format!("job {}: {}", id, job.status));
        response["stdout"] = json!(String::from_utf8_lossy(
            &job.stdout.bytes[..job.stdout.bytes.len().min(8192)]
        ));
        response["stderr"] = json!(String::from_utf8_lossy(
            &job.stderr.bytes[..job.stderr.bytes.len().min(8192)]
        ));
        if job.status != "running" {
            response["receipt"] = job.receipt();
        }
        response
    }

    /// The client is done with a finished task and gives up the rest of the
    /// time its result was promised for. Holding the task's handle is the
    /// proof of ownership, as it is for reading the result. The job stays an
    /// ordinary finished job, with any notice it still owes, until it gives
    /// way at the job limit. Releasing again changes nothing.
    fn release(&self, req: &Value) -> Value {
        let Some(task_id) = req.get("task_id").and_then(Value::as_str) else {
            return error("task_id must be a string");
        };
        let mut state = self.shared.state.lock().unwrap();
        let now = unix_millis();
        let Some(job) = state
            .jobs
            .values_mut()
            .find(|job| job.task_id.as_deref() == Some(task_id))
        else {
            return error("task not found or expired");
        };
        if job.status == "running" {
            return error("task is still running; cancel it before releasing its result");
        }
        let id = job.id;
        if !job.released {
            // A handle whose time ran out is gone, as it is for a read.
            if !job.task_protected(now) {
                return error("task not found or expired");
            }
            job.released = true;
            if let Err(err) = state.persist() {
                if let Some(job) = state.jobs.get_mut(&id) {
                    job.released = false;
                }
                state.storage_error = Some(format!("{err:#}"));
                return error(format!("job storage failed: {err:#}"));
            }
        }
        json!({"ok":true,"text":format!("job {id}: task result released"),"id":id,"released":true})
    }

    pub fn interrupt_foreground(&self) {
        let id = self.shared.state.lock().unwrap().foreground;
        if let Some(id) = id {
            let _ = self.cancel(&json!({"id":id}));
        }
    }

    /// A job is running or a finished job still has a report to deliver.
    /// The route's deadline bounds how long an undelivered report counts.
    pub fn active(&self) -> bool {
        self.shared
            .state
            .lock()
            .unwrap()
            .jobs
            .values()
            .any(|job| job.status == "running" || job.undelivered())
    }

    /// End all running jobs and save. Processes that outlived their job end
    /// too when a client asked for the stop. An idle session leaves them.
    pub fn shutdown(&self, requested: bool) -> anyhow::Result<()> {
        let mut state = self.shared.state.lock().unwrap();
        state.closed = true;
        if requested {
            for group in state.leftovers.values() {
                // SAFETY: the unreaped leader keeps this group ID reserved.
                unsafe { libc::kill(-group, libc::SIGKILL) };
            }
        }
        for job in state.jobs.values_mut().filter(|j| j.status == "running") {
            if job.pid > 0 {
                unsafe {
                    libc::kill(-job.pid, libc::SIGKILL);
                }
            }
            job.cancelled = true;
        }
        self.shared.changed.notify_all();
        let deadline = Instant::now() + Duration::from_secs(2);
        while state.jobs.values().any(|job| job.status == "running") {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining.is_zero() {
                break;
            }
            let (next, timeout) = self.shared.changed.wait_timeout(state, remaining).unwrap();
            state = next;
            if timeout.timed_out() {
                break;
            }
        }
        for job in state
            .jobs
            .values_mut()
            .filter(|job| job.status == "running")
        {
            job.status = "interrupted";
            job.elapsed_ms = Some(job.started.elapsed().as_millis());
            job.finished_at = Some(unix_now());
            job.updated_at = unix_millis().max(job.started_at);
            job.pid = 0;
        }
        // Routed jobs this stop interrupted report as failed. The reports are
        // saved first, so a crash cannot recover a result that differs from
        // one already sent. Each then gets one attempt, and the next start
        // retries what is left.
        state.jobs.values_mut().for_each(route::finish);
        let mut result = state.persist();
        if result.is_ok() {
            route::flush(&mut state, Duration::from_secs(3));
            result = state.persist();
        }
        state.archive.take();
        self.shared.changed.notify_all();
        result
    }
}

impl State {
    fn held(&self, now: u64) -> impl Iterator<Item = &Job> {
        self.jobs
            .values()
            .filter(move |job| job.task_protected(now))
    }

    fn output_charge(&self) -> usize {
        self.jobs.values().map(Job::output_charge).sum()
    }

    /// Compute both limits under the launch lock. Do not remove any job
    /// until a new command has actually started and can replace it.
    fn eviction_plan(&self, now: u64, added_jobs: usize, added_bytes: usize) -> EvictionPlan {
        let ordinary = self.jobs.len() - self.held(now).count();
        let mut plan = EvictionPlan {
            jobs_short: (ordinary + added_jobs).saturating_sub(self.max_jobs),
            bytes_short: self.max_output_bytes.map_or(0, |limit| {
                (self.output_charge() + added_bytes).saturating_sub(limit)
            }),
            ..EvictionPlan::default()
        };
        let count_required = plan.jobs_short;
        let mut spare = 0;
        for job in self.jobs.values() {
            if plan.jobs_short == 0 && plan.bytes_short == 0 {
                break;
            }
            if job.status == "running"
                || self.foreground == Some(job.id)
                || job.task_protected(now)
                || job.undelivered()
            {
                continue;
            }
            let bytes = job.output_charge();
            if plan.jobs_short == 0 && bytes == 0 {
                continue;
            }
            plan.ids.push(job.id);
            plan.jobs_short = plan.jobs_short.saturating_sub(1);
            spare = bytes.saturating_sub(plan.bytes_short);
            plan.bytes_short = plan.bytes_short.saturating_sub(bytes);
        }
        // A large result can free more than needed. Keep smaller results
        // when possible without changing the oldest-first count policy.
        if spare > 0 && plan.ids.len() > count_required {
            let extra = plan.ids.split_off(count_required);
            for id in extra.into_iter().rev() {
                let cost = self.jobs[&id].output_charge();
                if cost <= spare {
                    spare -= cost;
                } else {
                    plan.ids.push(id);
                }
            }
            plan.ids[count_required..].reverse();
        }
        plan
    }

    /// Held tasks have their own count. When a hold ends, the result becomes
    /// an ordinary job. Both kinds of launch must fit the shared byte limit.
    fn launch_plan(&self, now: u64, task: bool) -> Result<EvictionPlan, Value> {
        let plan = self.eviction_plan(now, usize::from(!task), JOB_OUTPUT_BYTES);
        if plan.jobs_short > 0 {
            let unsent = self
                .jobs
                .values()
                .filter(|job| job.undelivered() && !job.task_protected(now))
                .count();
            if unsent > 0 {
                return Err(error(format!(
                    "job retention limit reached: {unsent} finished jobs still have a report to deliver"
                )));
            }
            return Err(error(
                "job retention limit reached: all remaining jobs are active",
            ));
        }
        let tasks_short = if task {
            (self.held(now).count() + 1).saturating_sub(self.max_tasks)
        } else {
            0
        };
        if tasks_short == 0 && plan.bytes_short == 0 {
            return Ok(plan);
        }
        let wait = self.retry_after(now, task, tasks_short, plan.bytes_short);
        let mut reasons = Vec::new();
        if tasks_short > 0 {
            let (limit, minutes) = (self.max_tasks, TASK_TTL_MS / 60_000);
            let running = self.held(now).filter(|job| job.status == "running").count();
            if running >= limit {
                reasons.push(format!(
                    "task limit of {limit} reached; tasks still running: {running}. Each result is kept for {minutes} minutes after its task finishes"
                ));
            } else {
                reasons.push(format!(
                    "task limit of {limit} reached: a result is kept for {minutes} minutes after its task finishes"
                ));
            }
        }
        let output_limit = self.max_output_bytes.filter(|_| plan.bytes_short > 0);
        if let Some(limit) = output_limit {
            reasons.push(format!(
                "job output limit reached ({} MiB): need {} more bytes after eligible jobs give way",
                limit / MIB, plan.bytes_short
            ));
        }
        if let Some(ms) = wait {
            reasons.push(format!(
                "retry in {} s, or give up a finished result with release_task",
                ms.div_ceil(1000)
            ));
        }
        let mut reply = error(reasons.join("; "));
        if let Some(limit) = output_limit {
            reply["output_limit_bytes"] = json!(limit);
            reply["output_shortfall_bytes"] = json!(plan.bytes_short);
        }
        if let Some(ms) = wait {
            reply["retry_after_ms"] = json!(ms);
        }
        Err(reply)
    }

    /// The first hold to lapse may free a task slot but too few bytes.
    /// Never predict completion times for running jobs or pending reports.
    fn retry_after(&self, now: u64, task: bool, mut tasks: usize, mut bytes: usize) -> Option<u64> {
        let mut expiries: Vec<_> = self
            .held(now)
            .filter(|job| job.status != "running")
            .map(|job| {
                let freed = if job.undelivered() || self.foreground == Some(job.id) {
                    0
                } else {
                    job.output_charge()
                };
                (job.updated_at.saturating_add(TASK_TTL_MS), freed)
            })
            .collect();
        expiries.sort_unstable();
        for (end, freed) in expiries {
            tasks = tasks.saturating_sub(1);
            bytes = bytes.saturating_sub(freed);
            if tasks == 0 && bytes == 0 {
                // An expired task awaiting delivery now needs an ordinary
                // job slot. Only give a time if those slots also suffice.
                let plan = self.eviction_plan(end, usize::from(!task), JOB_OUTPUT_BYTES);
                return (plan.jobs_short == 0 && plan.bytes_short == 0)
                    .then_some(end.saturating_sub(now));
            }
        }
        None
    }

    fn prune(&mut self, now_ms: u64) {
        let pruned = self.remove_expired(now_ms);
        // A previous failed save blocks launches until we can persist
        // the current state again, including any completed jobs.
        if (!pruned.is_empty() || self.storage_error.is_some())
            && let Err(err) = self.persist()
        {
            self.jobs.extend(pruned);
            self.storage_error = Some(format!("{err:#}"));
        }
    }

    fn remove_expired(&mut self, now_ms: u64) -> BTreeMap<u64, Job> {
        let Some(ttl) = self.ttl_secs else {
            return BTreeMap::new();
        };
        let ids: Vec<_> = self
            .jobs
            .values()
            .filter(|job| {
                job.status != "running"
                    && self.foreground != Some(job.id)
                    && !job.task_protected(now_ms)
                    && !job.undelivered()
                    && job
                        .finished_at
                        .is_some_and(|finished| (now_ms / 1000).saturating_sub(finished) >= ttl)
            })
            .map(|job| job.id)
            .collect();
        ids.into_iter()
            .filter_map(|id| self.jobs.remove(&id).map(|job| (id, job)))
            .collect()
    }

    fn persist(&mut self) -> anyhow::Result<()> {
        #[cfg(test)]
        if self.fail_persist {
            anyhow::bail!("injected archive failure");
        }
        if let Some(archive) = &self.archive {
            archive.save(self)?;
        }
        self.storage_error = None;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn saturated_waiters_fall_back_to_a_running_snapshot() {
        let jobs = stored(b"");
        {
            let mut state = jobs.shared.state.lock().unwrap();
            state.jobs.get_mut(&1).unwrap().status = "running";
            state.result_waiters = MAX_RESULT_WAITERS;
        }
        let request = json!({"op":"result","id":1,"wait_ms":1});
        let limited = jobs.handle(&request);
        assert_eq!(limited["status"], "running");
        assert!(limited.get("max_wait_ms").is_none());
        jobs.shared.state.lock().unwrap().result_waiters -= 1;
        let available = jobs.handle(&request);
        assert_eq!(available["max_wait_ms"], MAX_WAIT_MS);
        assert_eq!(
            jobs.shared.state.lock().unwrap().result_waiters,
            MAX_RESULT_WAITERS - 1
        );
    }

    #[test]
    fn captures_and_queries_original_line_numbers() {
        let jobs = Jobs::new();
        let run =
            jobs.handle(&json!({"op":"run","command":"printf 'first\\nerror here\\nlast\\n'"}));
        assert_eq!(run["status"], "completed");
        let result =
            jobs.handle(&json!({"op":"result","id":run["id"],"action":"grep","pattern":"error"}));
        assert_eq!(result["lines"][0]["line"], 2);
        assert_eq!(result["text"], "error here");
    }

    #[test]
    fn capture_is_bounded_but_counts_all_lines() {
        let bytes = vec![b'\n'; CAPTURE_BYTES + 10];
        let capture = Capture::read(bytes.as_slice());
        assert_eq!(capture.count(), CAPTURE_BYTES + 10);
        assert_eq!(capture.bytes.len(), CAPTURE_BYTES);
        assert_eq!(capture.tail.len(), TAIL_BYTES);
        assert!(capture.truncated());
    }

    fn result_for(bytes: &[u8], n: usize) -> Value {
        stored(bytes).handle(&json!({"op":"result", "id":1, "action":"tail", "n":n}))
    }

    fn stored(bytes: &[u8]) -> Jobs {
        let jobs = Jobs::new();
        jobs.shared.state.lock().unwrap().jobs.insert(
            1,
            Job {
                id: 1,
                run_id: "run_test".into(),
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
                elapsed_ms: Some(0),
                finished_at: Some(unix_now()),
                status: "completed",
                returncode: Some(0),
                stdout: Capture::read(bytes),
                stderr: Capture::default(),
                cancelled: false,
                notify: false,
                notice: None,
                released: false,
            },
        );
        jobs
    }

    #[test]
    fn searches_cover_the_retained_suffix_of_a_truncated_stream() {
        let mut output = vec![b'\n'; CAPTURE_BYTES + TAIL_BYTES];
        output.extend_from_slice(b"FAILED tests/test_x.py\nerror: last\n");
        let jobs = stored(&output);
        let last = CAPTURE_BYTES + TAIL_BYTES + 1;
        let grep =
            jobs.handle(&json!({"op":"result", "id":1, "action":"grep", "pattern":"FAILED"}));
        assert_eq!(
            grep["lines"],
            json!([{"line": last, "text": "FAILED tests/test_x.py"}])
        );
        assert_eq!(grep["selection_truncated"], true);
        let failures = jobs.handle(&json!({"op":"result", "id":1, "action":"failures"}));
        assert_eq!(failures["lines"][0]["line"], last);
        let errors = jobs.handle(&json!({"op":"result", "id":1, "action":"errors"}));
        assert_eq!(
            errors["lines"],
            json!([{"line": last + 1, "text": "error: last"}])
        );
    }

    #[test]
    fn overlapping_prefix_and_suffix_report_each_line_once() {
        // The prefix ends exactly after "marke\n"; the suffix overlaps it.
        let filler = (CAPTURE_BYTES - 6) / 2;
        let mut output = b"a\n".repeat(filler);
        output.extend_from_slice(b"marke\nend\n");
        let jobs = stored(&output);
        let marker =
            jobs.handle(&json!({"op":"result", "id":1, "action":"grep", "pattern":"marke"}));
        assert_eq!(
            marker["lines"],
            json!([{"line": filler + 1, "text": "marke"}])
        );
        let end = jobs.handle(&json!({"op":"result", "id":1, "action":"grep", "pattern":"end"}));
        assert_eq!(end["lines"], json!([{"line": filler + 2, "text": "end"}]));

        // A line cut by the prefix is read whole from the suffix.
        let mut cut = b"a\n".repeat(filler);
        cut.extend_from_slice(b"needle here\n");
        let whole =
            stored(&cut).handle(&json!({"op":"result", "id":1, "action":"grep", "pattern":"here"}));
        assert_eq!(
            whole["lines"],
            json!([{"line": filler + 1, "text": "needle here"}])
        );
    }

    #[test]
    fn tail_retains_suffix_and_original_line_numbers_after_overflow() {
        let mut output = vec![b'\n'; CAPTURE_BYTES + 10];
        output.extend_from_slice(b"last one\nlast two\n");
        let result = result_for(&output, 2);
        assert_eq!(result["lines"][0]["line"], CAPTURE_BYTES + 11);
        assert_eq!(result["lines"][1]["line"], CAPTURE_BYTES + 12);
        assert_eq!(result["lines"][1]["text"], "last two");
        assert_eq!(result["stdout_truncated"], true);
        assert_eq!(result["selection_truncated"], false);
        assert_eq!(result["text"], "last one\nlast two");
    }

    #[test]
    fn range_truncation_tracks_the_gap_and_partial_boundary_lines() {
        let mut output = b"first\n".to_vec();
        output.extend(vec![b'x'; CAPTURE_BYTES + TAIL_BYTES]);
        output.extend_from_slice(b"\nlast\n");
        let jobs = stored(&output);
        for (line, incomplete) in [(1, false), (2, true), (3, false), (4, false)] {
            let result = jobs
                .handle(&json!({"op":"result","id":1,"action":"lines","start":line,"end":line}));
            assert_eq!(result["selection_truncated"], incomplete);
            if line == 3 {
                assert_eq!(result["text"], "last");
            }
        }
    }

    #[test]
    fn tail_exposes_suffix_of_a_giant_line_and_marks_loss() {
        let mut output = vec![b'a'; CAPTURE_BYTES + 1];
        output.extend_from_slice(b"END");
        let result = result_for(&output, 1);
        assert_eq!(result["lines"][0]["line"], 1);
        assert!(
            result["lines"][0]["text"]
                .as_str()
                .unwrap()
                .ends_with("END")
        );
        assert_eq!(result["selection_truncated"], true);
    }

    #[test]
    fn tail_marks_missing_data_even_below_capture_limit() {
        let output = vec![b'x'; TAIL_BYTES + 1];
        let result = result_for(&output, 1);
        assert_eq!(result["stdout_truncated"], false);
        assert_eq!(result["selection_truncated"], true);
    }

    #[test]
    fn evicts_oldest_completed_but_not_active_jobs() {
        let jobs = Jobs::new();
        jobs.shared.state.lock().unwrap().max_jobs = 1;
        let first = jobs.handle(&json!({"op":"run","command":"printf first"}));
        let second = jobs.handle(&json!({"op":"run","command":"printf second"}));
        assert_eq!(first["id"], 1);
        assert_eq!(second["id"], 2);
        assert_eq!(jobs.handle(&json!({"op":"result","id":1}))["ok"], false);
        let active = jobs.handle(&json!({"op":"run","command":"sleep 30","background":true}));
        assert_eq!(active["id"], 3);
        assert_eq!(
            jobs.handle(&json!({"op":"run","command":"true"}))["ok"],
            false
        );
        assert_eq!(jobs.handle(&json!({"op":"cancel","id":3}))["ok"], true);
        jobs.shutdown(true).unwrap();
    }

    #[test]
    fn output_allowance_counts_both_buffers_and_streams() {
        let jobs = stored(b"abc");
        {
            let mut state = jobs.shared.state.lock().unwrap();
            state.jobs.get_mut(&1).unwrap().stderr = Capture::read(&b"xy"[..]);
            state.max_output_bytes = Some(JOB_OUTPUT_BYTES + 10);
            assert!(state.eviction_plan(0, 1, JOB_OUTPUT_BYTES).ids.is_empty());
            state.max_output_bytes = Some(JOB_OUTPUT_BYTES + 9);
            assert_eq!(state.eviction_plan(0, 1, JOB_OUTPUT_BYTES).ids, [1]);
        }
        let listing = jobs.handle(&json!({"op":"jobs"}));
        assert_eq!(listing["output_reserved_bytes"], 10);
        assert_eq!(listing["output_limit_bytes"], JOB_OUTPUT_BYTES + 9);
    }

    #[test]
    fn output_retry_waits_for_enough_reclaimable_bytes() {
        let jobs = stored(b"one");
        let second = stored(b"two");
        let mut job = second.shared.state.lock().unwrap().jobs.remove(&1).unwrap();
        let mut state = jobs.shared.state.lock().unwrap();
        state.max_output_bytes = Some(JOB_OUTPUT_BYTES + 4);
        state.max_tasks = 2;
        let first = state.jobs.get_mut(&1).unwrap();
        first.task_id = Some("task_one".into());
        first.updated_at = 100;
        job.id = 2;
        job.task_id = Some("task_two".into());
        job.updated_at = 300;
        state.jobs.insert(2, job);
        let plan = state.eviction_plan(500, 1, JOB_OUTPUT_BYTES);
        assert!(plan.ids.is_empty());
        assert_eq!(plan.bytes_short, 8);
        let refusal = state.launch_plan(500, false).unwrap_err();
        assert_eq!(refusal["output_shortfall_bytes"], 8);
        assert_eq!(refusal["retry_after_ms"], TASK_TTL_MS - 200);
        let task_refusal = state.launch_plan(500, true).unwrap_err();
        assert_eq!(task_refusal["output_shortfall_bytes"], 8);
        assert_eq!(task_refusal["retry_after_ms"], TASK_TTL_MS - 200);
        let expiring = state.eviction_plan(100 + TASK_TTL_MS, 1, JOB_OUTPUT_BYTES);
        assert_eq!(expiring.bytes_short, 2);
        assert_eq!(expiring.ids, [1]);
        let ready = state.eviction_plan(300 + TASK_TTL_MS, 1, JOB_OUTPUT_BYTES);
        assert_eq!(ready.bytes_short, 0);
        assert_eq!(ready.ids, [1, 2]);
        state.jobs.get_mut(&2).unwrap().notice = Some(
            serde_json::from_value(json!({"route":"r1","state":"pending","deadline_ms":u64::MAX}))
                .unwrap(),
        );
        let blocked = state.launch_plan(500, false).unwrap_err();
        assert!(blocked.get("retry_after_ms").is_none());
        let blocked_task = state.launch_plan(500, true).unwrap_err();
        assert!(blocked_task.get("retry_after_ms").is_none());
        let protected = state.eviction_plan(300 + TASK_TTL_MS, 1, JOB_OUTPUT_BYTES);
        assert_eq!(protected.ids, [1]);
        assert_eq!(protected.bytes_short, 2);
    }

    #[test]
    fn interrupted_cell_cannot_launch_a_pending_shell_request() {
        let jobs = Jobs::new();
        let flag = AtomicBool::new(true);
        let result = jobs.handle_cell(&json!({"op":"run","command":"exit 0"}), Some(&flag));
        assert_eq!(result["ok"], false);
        assert_eq!(jobs.shared.state.lock().unwrap().next, 0);
    }

    #[test]
    fn failed_initial_persist_restores_evicted_jobs() {
        for (max_jobs, max_output_bytes) in [(1, None), (MAX_JOBS, Some(JOB_OUTPUT_BYTES))] {
            check_failed_persist(max_jobs, max_output_bytes);
        }
    }

    fn check_failed_persist(max_jobs: usize, max_output_bytes: Option<usize>) {
        let jobs = Jobs::new();
        let first = jobs.handle(&json!({"op":"run", "command":"printf retained"}));
        assert_eq!(first["id"], 1);
        {
            let mut state = jobs.shared.state.lock().unwrap();
            state.max_jobs = max_jobs;
            state.max_output_bytes = max_output_bytes;
            assert_eq!(
                state.eviction_plan(unix_millis(), 1, JOB_OUTPUT_BYTES).ids,
                [1]
            );
            state.fail_persist = true;
        }
        let failed = jobs.handle(&json!({"op":"run", "command":"sleep 30", "background":true}));
        assert_eq!(failed["ok"], false);
        let state = jobs.shared.state.lock().unwrap();
        assert_eq!(state.next, 1);
        assert_eq!(state.jobs.len(), 1);
        assert_eq!(state.jobs[&1].status, "completed");
        assert_eq!(state.jobs[&1].stdout.bytes, b"retained");
        assert!(state.jobs.values().all(|job| job.status != "running"));
        drop(state);
        let blocked = jobs.handle(&json!({"op":"run","command":"exit 0"}));
        assert!(blocked["storage_error"].is_string());
        assert_eq!(jobs.shared.state.lock().unwrap().next, 1);
        jobs.shared.state.lock().unwrap().fail_persist = false;
        let retried = jobs.handle(&json!({"op":"run","command":"exit 0"}));
        assert_eq!(retried["status"], "completed");
        assert_eq!(retried["id"], 2);
        assert!(retried.get("storage_error").is_none());
    }

    #[test]
    fn terminal_task_waits_for_durable_storage() {
        let jobs = Jobs::new();
        let started = jobs.handle(&json!({"op":"run", "command":"true"}));
        let id = started["id"].as_u64().unwrap();
        let task_id = "task_test";
        {
            let mut state = jobs.shared.state.lock().unwrap();
            state.jobs.get_mut(&id).unwrap().task_id = Some(task_id.into());
            state.storage_error = Some("injected failure".into());
            state.fail_persist = true;
        }
        let failed = jobs.handle(&json!({"op":"task_get", "task_id":task_id}));
        assert_eq!(failed["ok"], false);
        assert_eq!(failed["retryable"], true);
        assert!(failed.get("receipt").is_none());
        assert_eq!(
            jobs.handle(&json!({"op":"result", "id":started["id"]}))["ok"],
            true
        );
        jobs.shared.state.lock().unwrap().fail_persist = false;
        assert_eq!(
            jobs.handle(&json!({"op":"task_get", "task_id":task_id}))["ok"],
            true
        );
    }

    #[test]
    fn shutdown_drains_output_before_marking_interrupted() {
        let jobs = Jobs::new();
        let started = jobs.handle(
            &json!({"op":"run", "command":"printf 'ready\\n'; exec sleep 30", "background":true}),
        );
        let id = started["id"].as_u64().unwrap();
        let pid = jobs.shared.state.lock().unwrap().jobs[&id].pid;
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            let name = std::fs::read_to_string(format!("/proc/{pid}/comm")).unwrap_or_default();
            if name.trim() == "sleep" {
                break;
            }
            assert!(Instant::now() < deadline, "job did not reach sleep");
            thread::yield_now();
        }
        jobs.shutdown(true).unwrap();
        let result = jobs.handle(&json!({"op":"result", "id":id, "action":"lines"}));
        assert_eq!(result["status"], "interrupted");
        assert_eq!(result["text"], "ready");
    }

    fn until(mut done: impl FnMut() -> bool) {
        let deadline = Instant::now() + Duration::from_secs(5);
        while !done() {
            assert!(Instant::now() < deadline, "this did not happen in time");
            thread::sleep(Duration::from_millis(5));
        }
    }

    #[test]
    fn a_cancelled_job_ends_while_an_escaped_process_holds_its_pipes() {
        let jobs = Jobs::new();
        let run = jobs.handle(
            &json!({"op":"run","command":"setsid sh -c 'echo $$; exec sleep 20' & sleep 20","background":true}),
        );
        let result = || jobs.handle(&json!({"op":"result","id":run["id"],"action":"lines"}));
        until(|| result()["text"] != "");
        let escaped: i32 = result()["text"].as_str().unwrap().parse().unwrap();
        jobs.handle(&json!({"op":"cancel","id":run["id"]}));
        until(|| result()["status"] == "cancelled");
        assert!(!jobs.active());
        // SAFETY: the test started this process, and it sleeps until now.
        unsafe { libc::kill(escaped, libc::SIGKILL) };
    }

    #[test]
    fn processes_that_outlive_their_job_are_reported_and_can_be_ended() {
        let jobs = Jobs::new();
        let command = json!({"op":"run","command":"sleep 20 >/dev/null 2>&1 & echo $!"});
        let alive = |run: &Value| {
            let request = json!({"op":"result","id":run["id"],"action":"lines"});
            let pid = jobs.handle(&request)["text"]
                .as_str()
                .unwrap()
                .parse()
                .unwrap();
            process::look_up(pid).is_some()
        };
        let first = jobs.handle(&command);
        assert_eq!(first["status"], "completed");
        assert_eq!(first["left_running"], 1);
        assert!(first["text"].as_str().unwrap().contains("still runs"));
        assert!(alive(&first));
        assert_eq!(
            jobs.handle(&json!({"op":"cancel","id":first["id"]}))["ok"],
            true
        );
        until(|| !alive(&first));
        let list = || jobs.handle(&json!({"op":"jobs"}));
        until(|| list()["jobs"][0].get("left_running").is_none());
        let again = jobs.handle(&json!({"op":"cancel","id":first["id"]}));
        assert_eq!(again["error_code"], "job_not_running");
        let second = jobs.handle(&command);
        assert!(alive(&second));
        jobs.shutdown(true).unwrap();
        until(|| !alive(&second));
    }

    #[test]
    fn jobs_are_unattended_and_follow_the_surroundings_of_the_cell() {
        let jobs = Jobs::new();
        let show = "echo $GIT_EDITOR $EDITOR $VISUAL $PAGER $GIT_PAGER $GIT_TERMINAL_PROMPT $DEBIAN_FRONTEND; pwd; echo \"${HOME-none}\"";
        let run = |request: Value| {
            let run = jobs.handle(&request);
            assert_eq!(run["ok"], true, "{run}");
            let id = &run["id"];
            let receipt = jobs.handle(&json!({"op":"result","id":id,"action":"receipt"}));
            let mut text = jobs.handle(&json!({"op":"result","id":id,"action":"lines"}));
            (
                text["text"].take(),
                receipt["receipt"]["execution"]["working_directory"].clone(),
            )
        };
        let here = std::env::current_dir().unwrap();
        let (text, directory) = run(json!({"op":"run","command":show}));
        let text = text.as_str().unwrap().to_owned();
        assert!(text.starts_with("true true true cat cat 0 noninteractive\n"));
        assert!(text.contains(here.to_str().unwrap()));
        assert_eq!(directory, ".");
        let (text, directory) = run(json!({"op":"run","command":show,"cwd":here.join("src"),
            "env":[["EDITOR","ed"],["HOME",null],["PAGER",{"base64":STANDARD.encode(b"\xff")}]]}));
        let text = text.as_str().unwrap().to_owned();
        assert!(text.starts_with("true ed true \u{fffd} cat 0 noninteractive\n"));
        assert!(text.ends_with("/src\nnone"));
        assert_eq!(directory, "src");
        let (_, directory) = run(json!({"op":"run","command":["true"],"cwd":"/"}));
        assert_eq!(directory, "(outside the project)");
        for wrong in [
            json!({"cwd":"src"}),
            json!({"cwd":"/no such directory"}),
            json!({"env":{"A":"b"}}),
            json!({"env":[["A=B","c"]]}),
            json!({"env":[["A","b\0c"]]}),
        ] {
            let mut request = json!({"op":"run","command":"true"});
            request
                .as_object_mut()
                .unwrap()
                .extend(wrong.as_object().unwrap().clone());
            assert_eq!(jobs.handle(&request)["ok"], false, "{wrong}");
        }
    }

    #[test]
    fn searches_show_the_match_in_a_very_long_line() {
        let mut output = "é".repeat(50_000);
        output.push_str("NEEDLE Error: failed");
        output.push_str(&"b".repeat(50_000));
        output.push_str("\nNEEDLE again: error, fail\n");
        let jobs = stored(output.as_bytes());
        for search in [
            json!({"action":"grep","pattern":"NEEDLE"}),
            json!({"action":"failures"}),
            json!({"action":"errors"}),
        ] {
            let mut request = json!({"op":"result","id":1});
            request
                .as_object_mut()
                .unwrap()
                .extend(search.as_object().unwrap().clone());
            let result = jobs.handle(&request);
            let first = result["lines"][0]["text"].as_str().unwrap();
            assert!(first.contains("NEEDLE Error: failed"), "{search}");
            assert!(first.len() <= EXCERPT_BYTES);
            assert_eq!(result["lines"][1]["line"], 2);
            assert_eq!(result["selection_truncated"], true);
        }
        assert_eq!(excerpt("abcdef", 5, 2), "ef");
        assert_eq!(excerpt("abcdef", 0, 2), "ab");
    }

    #[test]
    fn task_hold_expires_before_a_lowered_limit_is_applied() {
        let jobs = stored(b"fresh");
        let old = stored(b"expired");
        let mut job = old.shared.state.lock().unwrap().jobs.remove(&1).unwrap();
        let mut state = jobs.shared.state.lock().unwrap();
        state.max_jobs = 1;
        state.ttl_secs = Some(60);
        state.jobs.get_mut(&1).unwrap().finished_at = Some(599);
        job.id = 2;
        job.task_id = Some("task_old".into());
        job.finished_at = Some(0);
        job.updated_at = 500;
        state.jobs.insert(2, job);
        let now = TASK_TTL_MS + 500;
        assert!(state.remove_expired(now - 1).is_empty());
        assert!(state.remove_expired(now).contains_key(&2));
        assert!(state.eviction_plan(now, 0, 0).ids.is_empty());
    }

    #[test]
    fn expiry_uses_terminal_time_and_protects_active_and_foreground() {
        let mut state = State {
            ttl_secs: Some(10),
            foreground: Some(3),
            ..State::default()
        };
        for (id, status, finished_at) in [
            (1, "completed", Some(90)),
            (2, "running", Some(1)),
            (3, "completed", Some(1)),
            (4, "failed", Some(91)),
            (5, "completed", Some(101)),
        ] {
            state.jobs.insert(
                id,
                Job {
                    id,
                    run_id: format!("run_{id}"),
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
                    elapsed_ms: None,
                    finished_at,
                    status,
                    returncode: None,
                    stdout: Capture::default(),
                    stderr: Capture::default(),
                    cancelled: false,
                    notify: false,
                    notice: None,
                    released: false,
                },
            );
        }
        let removed = state.remove_expired(100_000);
        assert_eq!(removed.keys().copied().collect::<Vec<_>>(), vec![1]);
        assert_eq!(
            state.jobs.keys().copied().collect::<Vec<_>>(),
            vec![2, 3, 4, 5]
        );
    }

    #[test]
    fn receipt_hashes_discarded_output_and_read_reports_gap() {
        let mut data = vec![b'x'; CAPTURE_BYTES + TAIL_BYTES + 100];
        data.extend_from_slice(b"END\n");
        let jobs = stored(&data);
        let receipt = jobs.handle(&json!({"op":"result","id":1,"action":"receipt"}));
        let stream = &receipt["receipt"]["evidence"]["stdout"];
        assert_eq!(stream["sha256"], format!("{:x}", Sha256::digest(&data)));
        assert_eq!(stream["digest_state"], "complete");
        assert_eq!(stream["gaps"].as_array().unwrap().len(), 1);
        let result = jobs.handle(
            &json!({"op":"result","id":1,"action":"read","offset":CAPTURE_BYTES,"limit":64}),
        );
        assert_eq!(result["gap"], true);
        assert_eq!(result["offset"], data.len() - TAIL_BYTES);
        assert_eq!(result["next_offset"], data.len() - TAIL_BYTES + 64);
    }

    #[test]
    fn verification_observations_do_not_turn_skips_into_success() {
        let jobs = Jobs::new();
        let run = jobs.handle(&json!({"op":"run","command":"printf 'ok first\\nskip second\\n'","recipe":{"name":"example","digest":"0".repeat(64),"expected_checks":["first","second"]}}));
        assert_eq!(run["status"], "completed");
        let receipt = jobs.handle(&json!({"op":"result","id":run["id"],"action":"receipt"}));
        let checks = &receipt["receipt"]["checks"];
        assert_eq!(checks["passed"], 1);
        assert_eq!(checks["skipped"], 1);
        assert_eq!(checks["verdict"], "incomplete");
        assert_eq!(
            checks["source"],
            "stdout line parser; self-reported by command"
        );
    }

    #[test]
    fn output_that_cannot_name_a_check_leaves_the_verdict_alone() {
        let jobs = Jobs::new();
        let command = "head -c 5000 /dev/zero | tr '\\0' x; printf '\\nfail first'; head -c 5000 /dev/zero | tr '\\0' x; printf '\\n\\377\\376\\nok first\\n'";
        let run = jobs.handle(&json!({"op":"run","command":command,"recipe":{"name":"example","digest":"0".repeat(64),"expected_checks":["first"]}}));
        assert_eq!(run["status"], "completed");
        let receipt = jobs.handle(&json!({"op":"result","id":run["id"],"action":"receipt"}));
        let checks = &receipt["receipt"]["checks"];
        assert_eq!(checks["observations"], json!({"first":"passed"}));
        assert_eq!(checks["verdict"], "passed");
    }

    #[test]
    fn replies_give_the_finish_time_in_milliseconds() {
        let jobs = Jobs::new();
        let run = jobs.handle(&json!({"op":"run","command":"true"}));
        let reply = jobs.handle(&json!({"op":"result","id":run["id"],"action":"receipt"}));
        let finished = reply["finished_at"].as_u64().unwrap();
        assert!(finished >= reply["started_at"].as_u64().unwrap());
        assert_eq!(reply["updated_at"], finished);
        assert_eq!(reply["receipt"]["execution"]["finished_at"], finished);
        let seconds = jobs.shared.state.lock().unwrap().jobs[&1].finished_at;
        assert!(finished / 1000 >= seconds.unwrap());
    }

    #[test]
    fn a_job_nobody_saw_stop_has_no_duration() {
        let jobs = stored(b"");
        {
            let mut state = jobs.shared.state.lock().unwrap();
            let job = state.jobs.get_mut(&1).unwrap();
            job.status = "interrupted";
            job.elapsed_ms = None;
            job.returncode = None;
        }
        let reply = jobs.handle(&json!({"op":"result","id":1}));
        assert_eq!(reply["status"], "interrupted");
        assert!(reply["duration_ms"].is_null(), "{reply}");
        assert!(reply["text"].as_str().unwrap().contains("exit unknown"));
        {
            let mut state = jobs.shared.state.lock().unwrap();
            state.jobs.get_mut(&1).unwrap().status = "running";
        }
        let reply = jobs.handle(&json!({"op":"result","id":1}));
        assert!(reply["duration_ms"].is_u64(), "{reply}");
        assert!(reply["text"].as_str().unwrap().contains("exit pending"));
    }

    #[test]
    fn held_task_results_do_not_take_job_places() {
        let jobs = Jobs::new();
        jobs.shared.state.lock().unwrap().max_jobs = 1;
        let first = jobs.handle(&json!({"op":"run","command":"true"}));
        let id = first["id"].as_u64().unwrap();
        {
            let mut state = jobs.shared.state.lock().unwrap();
            state.jobs.get_mut(&id).unwrap().task_id = Some("task_test".into());
        }
        // The job limit of one is free for ordinary jobs, which replace each
        // other while the held task stays.
        for _ in 0..2 {
            assert_eq!(
                jobs.handle(&json!({"op":"run","command":"true"}))["ok"],
                true
            );
        }
        let state = jobs.shared.state.lock().unwrap();
        assert_eq!(state.jobs.keys().copied().collect::<Vec<_>>(), [id, id + 2]);
    }

    #[test]
    fn a_task_whose_hold_ended_gives_way_like_any_job() {
        let jobs = stored(b"ok\n");
        {
            let mut state = jobs.shared.state.lock().unwrap();
            state.max_jobs = 1;
            state.next = 1;
            let job = state.jobs.get_mut(&1).unwrap();
            job.task_id = Some("task_test".into());
            job.updated_at = 1;
        }
        let next = jobs.handle(&json!({"op":"run","command":"true"}));
        assert_eq!(next["ok"], true, "{next}");
        let state = jobs.shared.state.lock().unwrap();
        assert_eq!(state.jobs.keys().copied().collect::<Vec<_>>(), [2]);
    }

    #[test]
    fn task_refusal_says_when_the_next_place_frees() {
        let jobs = stored(b"ok\n");
        let mut state = jobs.shared.state.lock().unwrap();
        state.max_tasks = 1;
        assert!(state.launch_plan(0, true).is_ok());
        let job = state.jobs.get_mut(&1).unwrap();
        job.task_id = Some("task_test".into());
        job.updated_at = 1000;
        let refused = state
            .launch_plan(1000 + TASK_TTL_MS - 2500, true)
            .unwrap_err();
        assert_eq!(refused["ok"], false);
        assert_eq!(refused["retry_after_ms"], 2500);
        assert_eq!(
            refused["text"],
            "task limit of 1 reached: a result is kept for 10 minutes after its task finishes; retry in 3 s, or give up a finished result with release_task"
        );
        assert!(state.launch_plan(1000 + TASK_TTL_MS, true).is_ok());
        state.max_tasks = 2;
        assert!(state.launch_plan(1000, true).is_ok());
        // Nobody can say when a running task will finish.
        state.max_tasks = 1;
        state.jobs.get_mut(&1).unwrap().status = "running";
        let refused = state.launch_plan(1000, true).unwrap_err();
        assert!(refused.get("retry_after_ms").is_none());
        assert_eq!(
            refused["text"],
            "task limit of 1 reached; tasks still running: 1. Each result is kept for 10 minutes after its task finishes"
        );
    }

    #[test]
    fn a_lowered_task_limit_waits_for_enough_results_to_lapse() {
        let jobs = stored(b"ok\n");
        let mut state = jobs.shared.state.lock().unwrap();
        state.max_tasks = 1;
        state.jobs.get_mut(&1).unwrap().task_id = Some("task_a".into());
        state.jobs.get_mut(&1).unwrap().updated_at = 5000;
        for (id, finished) in [(2, 1000), (3, 3000)] {
            state.jobs.insert(
                id,
                Job {
                    id,
                    run_id: format!("run_{id}"),
                    task_id: Some(format!("task_{id}")),
                    started_at: 0,
                    updated_at: finished,
                    recipe: None,
                    command_kind: "redacted".into(),
                    directory: None,
                    pid: 0,
                    open_pipes: 0,
                    left_running: 0,
                    started: Instant::now(),
                    elapsed_ms: Some(0),
                    finished_at: Some(0),
                    status: "completed",
                    returncode: Some(0),
                    stdout: Capture::default(),
                    stderr: Capture::default(),
                    cancelled: false,
                    notify: false,
                    notice: None,
                    released: false,
                },
            );
        }
        // Three results are held where one is allowed, so all three must lapse.
        let refused = state.launch_plan(6000, true).unwrap_err();
        assert_eq!(refused["retry_after_ms"], 5000 + TASK_TTL_MS - 6000);
    }

    #[test]
    fn released_task_frees_its_place_and_keeps_the_job() {
        let jobs = stored(b"ok\n");
        {
            let mut state = jobs.shared.state.lock().unwrap();
            state.max_tasks = 1;
            let job = state.jobs.get_mut(&1).unwrap();
            job.task_id = Some("task_test".into());
            job.updated_at = unix_millis();
            job.notify = true;
            job.notice = Some(
                serde_json::from_value(
                    json!({"route":"r1","state":"pending","deadline_ms":u64::MAX}),
                )
                .unwrap(),
            );
            assert!(state.launch_plan(unix_millis(), true).is_err());
        }
        let release = json!({"op":"task_release","task_id":"task_test"});
        assert_eq!(
            jobs.handle(&json!({"op":"task_release","task_id":"task_other"}))["ok"],
            false
        );
        // A release that cannot be saved does not count.
        jobs.shared.state.lock().unwrap().fail_persist = true;
        assert_eq!(jobs.handle(&release)["ok"], false);
        {
            let mut state = jobs.shared.state.lock().unwrap();
            assert!(!state.jobs[&1].released);
            state.fail_persist = false;
        }
        for _ in 0..2 {
            let reply = jobs.handle(&release);
            assert_eq!(reply["ok"], true, "{reply}");
            assert_eq!(reply["id"], 1);
        }
        assert_eq!(
            jobs.handle(&json!({"op":"task_get","task_id":"task_test"}))["ok"],
            false
        );
        assert_eq!(jobs.handle(&json!({"op":"result","id":1}))["ok"], true);
        {
            let mut state = jobs.shared.state.lock().unwrap();
            assert!(state.launch_plan(unix_millis(), true).is_ok());
            assert!(
                state.jobs[&1].notify,
                "a completion note survives a release"
            );
            state.max_jobs = 1;
        }
        // The released job still owes its report, so it does not give way yet.
        let refused = jobs.handle(&json!({"op":"run","command":"true"}));
        assert_eq!(
            refused["text"],
            "job retention limit reached: 1 finished jobs still have a report to deliver"
        );
        assert!(jobs.shared.state.lock().unwrap().jobs[&1].undelivered());
    }

    #[test]
    fn a_handle_whose_time_ran_out_cannot_be_released() {
        let jobs = stored(b"ok\n");
        {
            let mut state = jobs.shared.state.lock().unwrap();
            let job = state.jobs.get_mut(&1).unwrap();
            job.task_id = Some("task_test".into());
            job.updated_at = 1;
        }
        let reply = jobs.handle(&json!({"op":"task_release","task_id":"task_test"}));
        assert_eq!(reply["ok"], false);
        assert_eq!(reply["text"], "task not found or expired");
        assert!(!jobs.shared.state.lock().unwrap().jobs[&1].released);
    }

    #[test]
    fn running_task_cannot_be_released() {
        let jobs = stored(b"ok\n");
        {
            let mut state = jobs.shared.state.lock().unwrap();
            let job = state.jobs.get_mut(&1).unwrap();
            job.task_id = Some("task_test".into());
            job.status = "running";
        }
        let reply = jobs.handle(&json!({"op":"task_release","task_id":"task_test"}));
        assert_eq!(reply["ok"], false);
        assert_eq!(
            reply["text"],
            "task is still running; cancel it before releasing its result"
        );
    }

    #[test]
    fn terminal_task_is_protected_until_its_lifetime_expires() {
        let jobs = stored(b"ok\n");
        let mut state = jobs.shared.state.lock().unwrap();
        let job = state.jobs.get_mut(&1).unwrap();
        job.task_id = Some("task_test".into());
        job.updated_at = 1000;
        assert!(job.task_protected(1000 + TASK_TTL_MS - 1));
        assert!(!job.task_protected(1000 + TASK_TTL_MS));
        job.status = "running";
        assert!(job.task_protected(u64::MAX));
    }
}
