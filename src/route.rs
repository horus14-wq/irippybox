//! Private completion routes through mairc.
//!
//! A trusted host registers a route with mairc from its own named session and
//! hands this session the producer grant. When the routed job ends, the
//! session reports one fixed-field result by running the mairc binary. The
//! local result is recorded first and stays whatever happens to the report.
//! The grant never reaches a job, a reply, an event or a receipt.

use super::{Job, Jobs, Shared, State, unix_millis};
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::BTreeMap;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

const MAX_ROUTES: usize = 128;
// mairc gives up on its own request after five seconds.
const COMMAND_LIMIT: Duration = Duration::from_secs(8);
const BACKOFF_MS: [u64; 4] = [1_000, 5_000, 30_000, 300_000];
const NOT_CONFIGURED: &str = "mairc delivery is not configured: set IRIPPYBOX_MAIRC to the absolute path of the mairc binary";

#[derive(Clone, Copy, PartialEq, Eq, Debug, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub(super) enum Delivery {
    /// The job is still running.
    Waiting,
    /// The result is recorded and the report has not been accepted yet.
    Pending,
    Delivered,
    /// mairc no longer has the route: revoked, released, rotated or expired.
    Gone,
    /// The route already carries a different final result.
    Conflict,
    /// mairc refused the report itself. Retrying cannot help.
    Rejected,
    /// The route's deadline passed and no acceptance was seen. The report may
    /// still have arrived if mairc could not be asked afterwards.
    Expired,
}

impl Delivery {
    fn open(self) -> bool {
        matches!(self, Self::Waiting | Self::Pending)
    }
}

/// What a job records about its route. It holds no secret.
#[derive(Clone, Serialize, Deserialize)]
pub(super) struct Notice {
    route: String,
    state: Delivery,
    deadline_ms: u64,
    /// The mairc state and summary, fixed when the job ends so that every
    /// retry sends the same report.
    #[serde(default)]
    report: Option<String>,
    #[serde(default)]
    summary: Option<String>,
    #[serde(default)]
    attempts: u32,
    #[serde(default)]
    at: Option<u64>,
    #[serde(skip)]
    retry_at: u64,
}

impl Notice {
    fn settle(&mut self, state: Delivery, now: u64) {
        self.state = state;
        self.at = Some(now);
    }

    pub(super) fn pending(&self) -> bool {
        self.state == Delivery::Pending
    }

    pub(super) fn public(&self, run_id: &str) -> Value {
        json!({"route":self.route,"state":self.state,"update":update_id(run_id),"report":self.report,
            "attempts":self.attempts,"at":self.at,"deadline_ms":self.deadline_ms})
    }
}

/// The secret half of a route. It is written only to the private job archive.
#[derive(Clone, Serialize, Deserialize)]
pub(super) struct Route {
    grant: String,
    deadline_ms: u64,
    #[serde(default)]
    job: Option<u64>,
}

#[derive(Default)]
pub(super) struct Routes {
    map: BTreeMap<String, Route>,
    courier: bool,
    #[cfg(test)]
    pub(super) binary: Option<PathBuf>,
}

impl Routes {
    pub(super) fn saved(&self) -> BTreeMap<String, Route> {
        self.map.clone()
    }

    fn admit(&mut self, label: &str, grant: &str, now: u64) -> Result<()> {
        self.map
            .retain(|_, route| route.job.is_some() || route.deadline_ms > now);
        ensure!(
            !self.map.contains_key(label),
            "route {label} is already registered"
        );
        ensure!(
            self.map.values().all(|route| route.grant != grant),
            "this grant is already registered under another route"
        );
        ensure!(self.map.len() < MAX_ROUTES, "route limit reached");
        Ok(())
    }

    /// Check that a new job may take the route. Call `claim` once it exists.
    pub(super) fn claimable(&self, label: &str, now: u64) -> Result<()> {
        let route = self
            .map
            .get(label)
            .with_context(|| format!("route {label} is not registered"))?;
        if let Some(id) = route.job {
            bail!("route {label} already belongs to job {id}");
        }
        ensure!(route.deadline_ms > now, "route {label} has expired");
        Ok(())
    }

    pub(super) fn claim(&mut self, label: &str, job: u64) -> Option<Notice> {
        let route = self.map.get_mut(label)?;
        route.job = Some(job);
        Some(Notice {
            route: label.to_owned(),
            state: Delivery::Waiting,
            deadline_ms: route.deadline_ms,
            report: None,
            summary: None,
            attempts: 0,
            at: None,
            retry_at: 0,
        })
    }

    /// Undo a claim whose job could not be recorded.
    pub(super) fn release(&mut self, label: &str) {
        if let Some(route) = self.map.get_mut(label) {
            route.job = None;
        }
    }
}

pub(super) fn valid_label(label: &str) -> bool {
    // Labels are shown in replies. One shaped like a grant is refused, so a
    // grant passed as the label by mistake is never echoed.
    let grant_shaped = label.len() == 64 && label.bytes().all(|byte| byte.is_ascii_hexdigit());
    (1..=64).contains(&label.len())
        && !grant_shaped
        && label
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || b"-_.:".contains(&byte))
}

fn valid_grant(grant: &str) -> bool {
    grant.len() == 64
        && grant
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn update_id(run_id: &str) -> String {
    format!("{run_id}.end")
}

/// The configured mairc binary, or none when delivery is off.
pub(crate) fn configured() -> Result<Option<PathBuf>> {
    let Some(path) = std::env::var_os("IRIPPYBOX_MAIRC") else {
        return Ok(None);
    };
    let path = PathBuf::from(path);
    ensure!(
        path.is_absolute(),
        "IRIPPYBOX_MAIRC must be an absolute path"
    );
    ensure!(
        path.is_file(),
        "IRIPPYBOX_MAIRC does not name a file: {}",
        path.display()
    );
    Ok(Some(path))
}

fn binary(routes: &Routes) -> Result<Option<PathBuf>> {
    #[cfg(test)]
    if let Some(path) = &routes.binary {
        return Ok(Some(path.clone()));
    }
    let _ = routes;
    configured()
}

/// Run mairc with the grant on its standard input and nothing else of ours:
/// a cleared environment apart from what locates its own files. It runs in
/// the session's directory, so a relative MAIRC_HOME means what it means there.
fn mairc(
    binary: &Path,
    args: &[&str],
    grant: &str,
    limit: Duration,
) -> Result<(Option<i32>, Vec<u8>)> {
    let mut command = Command::new(binary);
    command
        .args(args)
        .env_clear()
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    crate::process::lead_group(&mut command);
    let system: &[&str] = if cfg!(windows) {
        &["SYSTEMROOT", "USERPROFILE", "APPDATA", "LOCALAPPDATA"]
    } else {
        &["HOME"]
    };
    for key in ["MAIRC_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME"]
        .iter()
        .chain(system)
    {
        if let Some(value) = std::env::var_os(key) {
            command.env(key, value);
        }
    }
    let mut child = crate::spawn_child(command).context("could not start mairc")?;
    let pid = child.id() as i32;
    if let Some(mut stdin) = child.stdin.take() {
        // A binary that exits without reading closes the pipe. Its exit code decides.
        let _ = stdin.write_all(format!("{grant}\n").as_bytes());
    }
    let stdout = child.stdout.take();
    let reader = thread::spawn(move || {
        let mut output = Vec::new();
        if let Some(stdout) = stdout {
            let _ = stdout.take(64 * 1024).read_to_end(&mut output);
        }
        output
    });
    let end = Instant::now() + limit;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break Some(status),
            Ok(None) if Instant::now() < end => thread::sleep(Duration::from_millis(20)),
            _ => {
                let _ = crate::process::kill_group(pid);
                let _ = child.wait();
                break None;
            }
        }
    };
    let output = reader.join().unwrap_or_default();
    Ok((status.and_then(|status| status.code()), output))
}

/// Ask mairc whether the grant names a live route and when it stops accepting reports.
fn check(binary: &Path, grant: &str) -> Result<u64> {
    let (code, output) = mairc(binary, &["notify", "--check"], grant, COMMAND_LIMIT)?;
    match code {
        Some(0) => {}
        Some(3) => bail!("mairc does not know this route, or it has expired or been revoked"),
        Some(75) => bail!("mairc could not be reached"),
        Some(code) => bail!("mairc refused the route check (exit {code})"),
        None => bail!("mairc did not answer the route check in time"),
    }
    let page: Value =
        serde_json::from_slice(&output).context("mairc gave an unreadable route status")?;
    ensure!(
        page["items"]
            .as_array()
            .is_some_and(|items| items.iter().all(|item| item["state"] == "progress")),
        "the route already carries a final result"
    );
    page["deadline_ms"]
        .as_u64()
        .filter(|deadline| *deadline > unix_millis())
        .context("mairc gave no future deadline for the route")
}

/// What an exit code of `mairc notify` settles, or none to try again later.
fn settled(code: Option<i32>) -> Option<Delivery> {
    match code {
        Some(0) => Some(Delivery::Delivered),
        Some(3) => Some(Delivery::Gone),
        Some(4) => Some(Delivery::Conflict),
        Some(2 | 6) => Some(Delivery::Rejected),
        // Quota, a network or server fault, a local setup fault or a timeout.
        _ => None,
    }
}

fn backoff(attempts: u32) -> u64 {
    BACKOFF_MS[(attempts.max(1) as usize - 1).min(BACKOFF_MS.len() - 1)]
}

/// Fix the report of a job that has stopped. The caller saves it before any send.
pub(super) fn finish(job: &mut Job) {
    let Some(mut notice) = job.notice.take() else {
        return;
    };
    if notice.state == Delivery::Waiting && job.status != "running" {
        let receipt = job.receipt();
        let verdict = receipt["checks"]["verdict"].as_str();
        let report = match job.status {
            "completed" if verdict.is_none_or(|verdict| verdict == "passed") => "completed",
            "cancelled" => "cancelled",
            _ => "failed",
        };
        // Fixed fields only. Job output never travels with the report.
        let mut summary = format!("job {} {}", job.id, job.status);
        match job.returncode {
            Some(code) => summary.push_str(&format!(" exit {code}")),
            None => summary.push_str(" exit unknown"),
        }
        if let Some(verdict) = verdict {
            summary.push_str(&format!(" verdict {verdict}"));
        }
        match job.elapsed_ms {
            Some(elapsed) => summary.push_str(&format!(" {elapsed} ms")),
            None => summary.push_str(" duration unknown"),
        }
        notice.report = Some(report.to_owned());
        notice.summary = Some(summary);
        notice.settle(Delivery::Pending, job.updated_at);
    }
    job.notice = Some(notice);
}

/// Reconcile restored jobs and routes. Returns the routes and whether anything changed.
pub(super) fn restore(
    jobs: &mut BTreeMap<u64, Job>,
    mut map: BTreeMap<String, Route>,
    now: u64,
) -> Result<(Routes, bool)> {
    ensure!(map.len() <= MAX_ROUTES, "job archive has too many routes");
    ensure!(
        map.iter()
            .all(|(label, route)| valid_label(label) && valid_grant(&route.grant)),
        "invalid route in job archive"
    );
    let mut changed = false;
    for job in jobs.values_mut() {
        let Some(state) = job.notice.as_ref().map(|notice| notice.state) else {
            continue;
        };
        // A job left running by a crash was not seen to stop. Report it as failed.
        if state == Delivery::Waiting && job.status != "running" {
            finish(job);
            changed = true;
        }
        let id = job.id;
        let Some(notice) = job.notice.as_mut() else {
            continue;
        };
        ensure!(valid_label(&notice.route), "invalid route in job archive");
        let bound = map
            .get(&notice.route)
            .is_some_and(|route| route.job == Some(id));
        if notice.state.open() && !bound {
            notice.settle(Delivery::Gone, now);
            changed = true;
        }
    }
    let before = map.len();
    map.retain(|label, route| match route.job {
        Some(id) => jobs
            .get(&id)
            .and_then(|job| job.notice.as_ref())
            .is_some_and(|notice| notice.route == *label && notice.state.open()),
        None => route.deadline_ms > now,
    });
    changed |= map.len() != before;
    Ok((
        Routes {
            map,
            ..Routes::default()
        },
        changed,
    ))
}

struct Parcel {
    job: u64,
    grant: String,
    report: String,
    update: String,
    summary: String,
    /// The deadline has passed. Ask mairc what it holds and send nothing.
    confirm: bool,
}

/// Settle what can no longer be sent and list what is due. Returns the due
/// parcels, the next time to look again and whether a notice changed.
fn sweep(state: &mut State, now: u64) -> (Vec<Parcel>, Option<u64>, bool) {
    let mut due = vec![];
    let mut wake: Option<u64> = None;
    let mut changed = false;
    for job in state.jobs.values_mut() {
        let Some(notice) = job.notice.as_mut().filter(|notice| notice.pending()) else {
            continue;
        };
        let grant = state
            .routes
            .map
            .get(&notice.route)
            .filter(|route| route.job == Some(job.id))
            .map(|route| route.grant.clone());
        let (Some(grant), Some(report), Some(summary)) =
            (grant, notice.report.clone(), notice.summary.clone())
        else {
            notice.settle(Delivery::Gone, now);
            changed = true;
            continue;
        };
        // Past the deadline mairc takes no report. An earlier attempt may
        // still have arrived with its reply lost, even one made before a
        // crash that this record never counted, so every late report is
        // checked before it is given up.
        let late = now >= notice.deadline_ms;
        if !late && notice.retry_at > now {
            let next = notice.retry_at.min(notice.deadline_ms);
            wake = Some(wake.map_or(next, |wake| wake.min(next)));
        } else {
            due.push(Parcel {
                job: job.id,
                grant,
                report,
                update: update_id(&job.run_id),
                summary,
                confirm: late,
            });
        }
    }
    (due, wake, changed)
}

/// Make one attempt. Returns what it settles, or none to try again later.
fn attempt(binary: Option<&Path>, parcel: &Parcel, limit: Duration) -> Option<Delivery> {
    if parcel.confirm {
        return Some(binary.map_or(Delivery::Expired, |binary| confirm(binary, parcel, limit)));
    }
    let args = [
        "notify",
        "--status",
        &parcel.report,
        "--update",
        &parcel.update,
        &parcel.summary,
    ];
    // Delivery was configured when the route was registered. A missing binary
    // is a setup fault that may be repaired, so it is tried again.
    let code = mairc(binary?, &args, &parcel.grant, limit).ok()?.0;
    settled(code)
}

/// The deadline passed after an attempt whose reply may have been lost. mairc
/// keeps a route's last report readable for a day, so ask what it holds.
/// Expired means no acceptance was seen, not that the report was refused.
fn confirm(binary: &Path, parcel: &Parcel, limit: Duration) -> Delivery {
    let Ok((Some(0), output)) = mairc(binary, &["notify", "--check"], &parcel.grant, limit) else {
        return Delivery::Expired;
    };
    let page: Value = serde_json::from_slice(&output).unwrap_or_default();
    let held = page["items"]
        .as_array()
        .and_then(|items| items.iter().find(|item| item["state"] != "progress"));
    match held {
        Some(item)
            if item["update"] == parcel.update.as_str()
                && item["state"] == parcel.report.as_str()
                && item["summary"] == parcel.summary.as_str() =>
        {
            Delivery::Delivered
        }
        Some(_) => Delivery::Conflict,
        None => Delivery::Expired,
    }
}

/// Record the outcome of one attempt. Returns whether the notice is settled.
fn record(state: &mut State, job: u64, outcome: Option<Delivery>, now: u64) -> bool {
    let Some(notice) = state
        .jobs
        .get_mut(&job)
        .and_then(|job| job.notice.as_mut())
        .filter(|notice| notice.pending())
    else {
        return false;
    };
    notice.attempts = notice.attempts.saturating_add(1);
    match outcome {
        Some(outcome) => {
            notice.settle(outcome, now);
            // The grant has no further use. Forget it.
            state.routes.map.remove(&notice.route);
            true
        }
        None => {
            notice.retry_at = now.saturating_add(backoff(notice.attempts));
            false
        }
    }
}

fn save(state: &mut State) {
    if !state.closed
        && let Err(err) = state.persist()
    {
        state.storage_error = Some(format!("{err:#}"));
    }
}

/// Start the delivery thread unless one is running or nothing is pending.
pub(super) fn start_courier(shared: &Arc<Shared>, state: &mut State) {
    if state.routes.courier || state.closed || !state.jobs.values().any(Job::undelivered) {
        return;
    }
    let worker = Arc::clone(shared);
    state.routes.courier = thread::Builder::new()
        .name("route-courier".into())
        .spawn(move || courier(&worker))
        .is_ok();
}

fn courier(shared: &Shared) {
    let mut guard = shared.state.lock().unwrap();
    while !guard.closed {
        let now = unix_millis();
        let (due, wake, changed) = sweep(&mut guard, now);
        if changed || guard.storage_error.is_some() {
            save(&mut guard);
        }
        if guard.storage_error.is_some() && !due.is_empty() {
            // A report leaves only after its result is saved. Otherwise a
            // crash could recover a different result than the one reported.
            guard = shared
                .changed
                .wait_timeout(guard, Duration::from_secs(1))
                .unwrap()
                .0;
            continue;
        }
        let Some(parcel) = due.into_iter().next() else {
            let Some(wake) = wake else {
                break;
            };
            let wait = Duration::from_millis(wake.saturating_sub(now).max(10));
            guard = shared.changed.wait_timeout(guard, wait).unwrap().0;
            continue;
        };
        let binary = binary(&guard.routes).ok().flatten();
        drop(guard);
        let outcome = attempt(binary.as_deref(), &parcel, COMMAND_LIMIT);
        guard = shared.state.lock().unwrap();
        if record(&mut guard, parcel.job, outcome, unix_millis()) {
            save(&mut guard);
        }
    }
    guard.routes.courier = false;
}

/// One last attempt for each pending report while the session stops. The
/// caller has saved the reports. A report waiting out a retry delay goes too,
/// because a session without an archive has no later chance.
pub(super) fn flush(state: &mut State, budget: Duration) {
    let end = Instant::now() + budget;
    let Ok(Some(path)) = binary(&state.routes) else {
        return;
    };
    for notice in state
        .jobs
        .values_mut()
        .filter_map(|job| job.notice.as_mut())
    {
        notice.retry_at = 0;
    }
    let (due, _, _) = sweep(state, unix_millis());
    for parcel in due {
        let remaining = end.saturating_duration_since(Instant::now());
        if remaining < Duration::from_millis(200) {
            break;
        }
        let outcome = attempt(Some(&path), &parcel, remaining.min(COMMAND_LIMIT));
        record(state, parcel.job, outcome, unix_millis());
    }
}

impl Job {
    /// The job ended and its report has not been accepted or given up on.
    pub(super) fn undelivered(&self) -> bool {
        self.notice.as_ref().is_some_and(Notice::pending)
    }
}

impl Jobs {
    /// Accept a producer grant for a route a host registered with mairc.
    /// Only the session's own clients reach this. Python cells do not.
    pub(crate) fn route(&self, req: &Value) -> Value {
        self.register(req)
            .unwrap_or_else(|err| super::error(format!("{err:#}")))
    }

    fn register(&self, req: &Value) -> Result<Value> {
        let label = req["label"]
            .as_str()
            .filter(|label| valid_label(label))
            .context("route label must be 1 to 64 letters, digits or any of - _ . :")?;
        let grant = req["grant"]
            .as_str()
            .filter(|grant| valid_grant(grant))
            .context("route grant must be 64 lowercase hexadecimal characters")?;
        let binary = {
            let mut state = self.shared.state.lock().unwrap();
            ensure!(!state.closed, "job manager is shut down");
            let binary = binary(&state.routes)?.context(NOT_CONFIGURED)?;
            state.routes.admit(label, grant, unix_millis())?;
            binary
        };
        // Fail now, before a job depends on a route mairc does not have.
        let deadline_ms = check(&binary, grant)?;
        let mut state = self.shared.state.lock().unwrap();
        ensure!(!state.closed, "job manager is shut down");
        state.routes.admit(label, grant, unix_millis())?;
        state.routes.map.insert(
            label.to_owned(),
            Route {
                grant: grant.to_owned(),
                deadline_ms,
                job: None,
            },
        );
        if let Err(err) = state.persist() {
            state.routes.map.remove(label);
            bail!("job storage failed: {err:#}");
        }
        let kept = if state.archive.is_some() {
            "kept across restarts"
        } else {
            "kept in memory only"
        };
        Ok(
            json!({"ok":true,"text":format!("route {label} is ready ({kept})"),"route":label,
            "deadline_ms":deadline_ms,"durable":state.archive.is_some()}),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const GRANT: &str = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

    /// A stand-in for mairc that logs each call and exits as the test scripts it.
    /// The shell writes the file, so this process never holds it open for writing.
    fn stub(dir: &Path) -> PathBuf {
        let path = dir.join("mairc");
        let deadline = unix_millis() + 600_000;
        let script = format!(
            "#!/bin/sh\nread -r grant\nprintf '%s %s\\n' \"$grant\" \"$*\" >> {dir}/calls\n\
             if [ \"$1 $2\" = \"notify --check\" ]; then\n\
             if [ -f {dir}/page ]; then cat {dir}/page; exit 0; fi\n\
             printf '{{\"items\":[],\"cursor\":0,\"deadline_ms\":{deadline}}}\\n'\nexit 0\nfi\n\
             code=0\nif [ -f {dir}/code ]; then read -r code < {dir}/code; fi\nexit \"${{code:-0}}\"\n",
            dir = dir.display().to_string().replace('\\', "/")
        );
        if cfg!(windows) {
            // Windows starts no scripts of Unix shells, but its own can do it.
            let start = dir.join("mairc.cmd");
            let shell = crate::process::shell("".as_ref()).unwrap();
            let line = format!("@{:?} \"%~dp0mairc\" %*\r\n", shell.get_program());
            std::fs::write(&path, script).unwrap();
            std::fs::write(&start, line.replace(r"\\", r"\")).unwrap();
            return start;
        }
        let status = Command::new("/bin/sh")
            .args([
                "-c",
                "printf '%s' \"$1\" > \"$2\" && chmod 755 \"$2\"",
                "sh",
            ])
            .arg(script)
            .arg(&path)
            .status()
            .unwrap();
        assert!(status.success());
        path
    }

    fn with_stub(dir: &Path) -> Jobs {
        let jobs = Jobs::new();
        jobs.shared.state.lock().unwrap().routes.binary = Some(stub(dir));
        jobs
    }

    fn calls(dir: &Path) -> Vec<String> {
        std::fs::read_to_string(dir.join("calls"))
            .unwrap_or_default()
            .lines()
            .map(str::to_owned)
            .collect()
    }

    fn notice_of(jobs: &Jobs, id: u64) -> Value {
        jobs.handle(&json!({"op":"jobs"}))["jobs"]
            .as_array()
            .unwrap()
            .iter()
            .find(|job| job["id"] == id)
            .unwrap()["notice"]
            .clone()
    }

    fn wait_for(jobs: &Jobs, id: u64, state: &str) -> Value {
        let end = Instant::now() + Duration::from_secs(20);
        loop {
            let notice = notice_of(jobs, id);
            if notice["state"] == state {
                return notice;
            }
            assert!(
                Instant::now() < end,
                "notice stayed {notice} instead of {state}"
            );
            thread::sleep(Duration::from_millis(20));
        }
    }

    #[test]
    fn labels_and_grants_are_checked() {
        assert!(valid_label("build-1.a:b_c"));
        assert!(!valid_label(""));
        assert!(!valid_label("has space"));
        assert!(!valid_label(&"x".repeat(65)));
        assert!(!valid_label(GRANT), "a grant is never taken as a label");
        assert!(!valid_label(&GRANT.to_uppercase()));
        assert!(valid_grant(GRANT));
        assert!(!valid_grant(&GRANT.to_uppercase()));
        assert!(!valid_grant(&GRANT[1..]));
    }

    #[test]
    fn exit_codes_settle_or_retry() {
        assert_eq!(settled(Some(0)), Some(Delivery::Delivered));
        assert_eq!(settled(Some(3)), Some(Delivery::Gone));
        assert_eq!(settled(Some(4)), Some(Delivery::Conflict));
        assert_eq!(settled(Some(6)), Some(Delivery::Rejected));
        for retry in [Some(1), Some(5), Some(75), None] {
            assert_eq!(settled(retry), None);
        }
        assert_eq!(backoff(1), 1_000);
        assert_eq!(backoff(4), 300_000);
        assert_eq!(backoff(99), 300_000);
    }

    #[test]
    fn delivery_is_off_without_a_configured_binary() {
        let jobs = Jobs::new();
        let reply = jobs.route(&json!({"label":"build","grant":GRANT}));
        assert_eq!(reply["ok"], false);
        assert!(reply["text"].as_str().unwrap().contains("not configured"));
        let run = jobs.handle(&json!({"op":"run","command":"true","route":"build"}));
        assert!(run["text"].as_str().unwrap().contains("not registered"));
    }

    #[test]
    fn a_routed_job_reports_once_and_keeps_the_grant_out_of_replies() {
        let dir = tempfile::tempdir().unwrap();
        let jobs = with_stub(dir.path());
        let ready = jobs.route(&json!({"label":"build","grant":GRANT}));
        assert_eq!(ready["ok"], true, "{ready}");
        assert!(!ready.to_string().contains(GRANT));
        let again = jobs.route(&json!({"label":"build","grant":GRANT}));
        assert!(
            again["text"]
                .as_str()
                .unwrap()
                .contains("already registered")
        );

        let run = jobs.handle(&json!({"op":"run","command":"printf done","route":"build"}));
        assert_eq!(run["ok"], true, "{run}");
        let id = run["id"].as_u64().unwrap();
        let notice = wait_for(&jobs, id, "delivered");
        assert_eq!(notice["route"], "build");
        assert_eq!(notice["report"], "completed");
        assert_eq!(notice["attempts"], 1);

        let second = jobs.handle(&json!({"op":"run","command":"true","route":"build"}));
        assert_eq!(second["ok"], false, "one job per route");

        let log = calls(dir.path());
        assert_eq!(log.len(), 2, "{log:?}");
        assert_eq!(log[0], format!("{GRANT} notify --check"));
        let update = format!("{}.end", run["run_id"].as_str().unwrap());
        assert!(
            log[1].starts_with(&format!(
                "{GRANT} notify --status completed --update {update} job {id} completed exit 0"
            )),
            "{log:?}"
        );
        let receipt = jobs.handle(&json!({"op":"result","id":id,"action":"receipt"}));
        let listing = jobs.handle(&json!({"op":"jobs"}));
        assert!(!receipt.to_string().contains(GRANT));
        assert!(!listing.to_string().contains(GRANT));
        assert!(jobs.shared.state.lock().unwrap().routes.map.is_empty());
    }

    #[test]
    fn a_failed_send_is_retried_with_the_same_report() {
        let dir = tempfile::tempdir().unwrap();
        let jobs = with_stub(dir.path());
        std::fs::write(dir.path().join("code"), "75\n").unwrap();
        jobs.route(&json!({"label":"tests","grant":GRANT}));
        let run = jobs.handle(&json!({"op":"run","command":"exit 3","route":"tests"}));
        let id = run["id"].as_u64().unwrap();
        let end = Instant::now() + Duration::from_secs(10);
        while notice_of(&jobs, id)["attempts"] == 0 {
            assert!(Instant::now() < end);
            thread::sleep(Duration::from_millis(20));
        }
        assert_eq!(notice_of(&jobs, id)["state"], "pending");
        assert_eq!(run["status"], "failed", "the local result does not wait");
        std::fs::write(dir.path().join("code"), "0\n").unwrap();
        let notice = wait_for(&jobs, id, "delivered");
        assert_eq!(notice["report"], "failed");
        let log = calls(dir.path());
        assert!(log.len() >= 3, "{log:?}");
        assert!(log[1].contains("--status failed"));
        assert!(log[1..].iter().all(|line| *line == log[1]), "{log:?}");
    }

    #[test]
    fn a_route_mairc_no_longer_has_is_recorded_as_gone() {
        let dir = tempfile::tempdir().unwrap();
        let jobs = with_stub(dir.path());
        std::fs::write(dir.path().join("code"), "3\n").unwrap();
        jobs.route(&json!({"label":"lost","grant":GRANT}));
        let run = jobs.handle(&json!({"op":"run","command":"printf kept","route":"lost"}));
        let id = run["id"].as_u64().unwrap();
        wait_for(&jobs, id, "gone");
        let result = jobs.handle(&json!({"op":"result","id":id,"action":"tail","n":1}));
        assert_eq!(result["text"], "kept", "{result}");
        assert_eq!(calls(dir.path()).len(), 2);
    }

    /// Run a routed job whose report mairc keeps failing to take, then move
    /// the route's deadline into the past.
    fn overdue(jobs: &Jobs, dir: &Path, held: impl Fn(&str, &str) -> Option<Value>) -> u64 {
        std::fs::write(dir.join("code"), "75\n").unwrap();
        jobs.route(&json!({"label":"late","grant":GRANT}));
        let run = jobs.handle(&json!({"op":"run","command":"true","route":"late"}));
        let id = run["id"].as_u64().unwrap();
        let end = Instant::now() + Duration::from_secs(10);
        while notice_of(jobs, id)["attempts"] == 0 {
            assert!(Instant::now() < end);
            thread::sleep(Duration::from_millis(20));
        }
        let mut state = jobs.shared.state.lock().unwrap();
        let job = state.jobs.get_mut(&id).unwrap();
        let update = update_id(&job.run_id);
        let notice = job.notice.as_mut().unwrap();
        if let Some(item) = held(&update, notice.summary.as_deref().unwrap()) {
            let page = json!({"items":[item],"cursor":1}).to_string();
            std::fs::write(dir.join("page"), page).unwrap();
        }
        notice.deadline_ms = 0;
        drop(state);
        jobs.shared.changed.notify_all();
        id
    }

    #[test]
    fn a_late_report_mairc_already_holds_counts_as_delivered() {
        let dir = tempfile::tempdir().unwrap();
        let jobs = with_stub(dir.path());
        // An earlier attempt arrived and only its reply was lost.
        let id = overdue(&jobs, dir.path(), |update, summary| {
            Some(
                json!({"id":1,"job":"late","update":update,"state":"completed","summary":summary,"at_ms":1}),
            )
        });
        wait_for(&jobs, id, "delivered");
        assert_eq!(
            calls(dir.path()).last().unwrap(),
            &format!("{GRANT} notify --check")
        );
    }

    #[test]
    fn a_late_report_mairc_does_not_hold_expires() {
        let dir = tempfile::tempdir().unwrap();
        let jobs = with_stub(dir.path());
        let id = overdue(&jobs, dir.path(), |_, _| None);
        wait_for(&jobs, id, "expired");
        assert!(jobs.shared.state.lock().unwrap().routes.map.is_empty());
        let other = tempfile::tempdir().unwrap();
        let jobs = with_stub(other.path());
        let id = overdue(&jobs, other.path(), |update, _| {
            Some(
                json!({"id":1,"job":"late","update":update,"state":"failed","summary":"other","at_ms":1}),
            )
        });
        wait_for(&jobs, id, "conflict");
    }

    #[test]
    fn a_restored_job_nobody_saw_stop_reports_failed() {
        let job = |id: u64, status: &'static str, state| {
            let jobs = Jobs::new();
            let run = jobs.handle(&json!({"op":"run","command":"true"}));
            let mut state_guard = jobs.shared.state.lock().unwrap();
            let mut job = state_guard
                .jobs
                .remove(&run["id"].as_u64().unwrap())
                .unwrap();
            job.id = id;
            job.status = status;
            job.elapsed_ms = None;
            job.returncode = None;
            job.notice = Some(Notice {
                route: format!("r{id}"),
                state,
                deadline_ms: u64::MAX,
                report: None,
                summary: None,
                attempts: 0,
                at: None,
                retry_at: 0,
            });
            job
        };
        let route = |job| Route {
            grant: GRANT.to_owned(),
            deadline_ms: u64::MAX,
            job,
        };
        let mut jobs = BTreeMap::new();
        // Job 1 was running when the daemon died. Job 2 lost its grant.
        jobs.insert(1, job(1, "interrupted", Delivery::Waiting));
        jobs.insert(2, job(2, "completed", Delivery::Pending));
        let mut map = BTreeMap::new();
        map.insert("r1".to_owned(), route(Some(1)));
        map.insert("orphan".to_owned(), route(Some(9)));
        map.insert("unused".to_owned(), route(None));
        let (routes, changed) = restore(&mut jobs, map, unix_millis()).unwrap();
        assert!(changed);
        let first = jobs[&1].notice.as_ref().unwrap();
        assert_eq!(first.state, Delivery::Pending);
        assert_eq!(first.report.as_deref(), Some("failed"));
        assert_eq!(
            first.summary.as_deref(),
            Some("job 1 interrupted exit unknown duration unknown")
        );
        assert_eq!(jobs[&2].notice.as_ref().unwrap().state, Delivery::Gone);
        assert_eq!(
            routes.map.keys().collect::<Vec<_>>(),
            ["r1", "unused"],
            "a route whose job is gone is dropped"
        );
    }
}
