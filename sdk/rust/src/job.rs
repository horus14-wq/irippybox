use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, OnceLock};
use std::thread;
use std::time::{Duration, Instant};

use crate::{Error, Reply, Result, Session, Status, Value, transport};

const INITIAL_DELAY: Duration = Duration::from_millis(100);
const MAX_SERVER_WAIT_MS: u64 = 5000;

fn valid_run_id(run: &str) -> bool {
    (1..=64).contains(&run.len())
        && run
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        && !(run.len() == 64 && run.bytes().all(|b| b.is_ascii_hexdigit()))
}

fn check_label(label: &str) -> Result<()> {
    if !(1..=64).contains(&label.len())
        || !label
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"-_.:".contains(&b))
        || (label.len() == 64 && label.bytes().all(|b| b.is_ascii_hexdigit()))
    {
        return Err(Error::InvalidInput("invalid route label"));
    }
    Ok(())
}

impl Session {
    /// List retained jobs, including those currently running.
    pub fn jobs(&self) -> Result<Reply> {
        self.call("jobs", &[], None)
    }

    /// Register a private completion grant through stdin. Pass only its label to [`Self::start_routed`].
    pub fn route(&self, label: &str, grant: &str) -> Result<Reply> {
        check_label(label)?;
        let grant = grant.trim();
        if grant.len() != 64
            || !grant
                .bytes()
                .all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase())
        {
            return Err(Error::InvalidInput("invalid producer grant"));
        }
        self.call("route", &["--", label], Some(grant))
    }

    /// Submit a trusted shell command and return the launch metadata.
    pub fn bg(&self, command: &str) -> Result<Reply> {
        self.call("bg", &["--", command], None)
    }

    /// Start a command once and receive a local handle.
    pub fn start(&self, command: &str) -> Result<Job<'_>> {
        self.job_from(&self.bg(command)?)
    }

    /// Start a command with a registered completion route.
    pub fn start_routed(&self, command: &str, label: &str) -> Result<Job<'_>> {
        check_label(label)?;
        self.job_from(&self.call("bg", &[&format!("--route={label}"), "--", command], None)?)
    }

    /// Reattach to a specific execution from an earlier launch, verification or result.
    /// The job borrows this session and copies the execution identity from the reply.
    pub fn job_from(&self, reply: &Reply) -> Result<Job<'_>> {
        let job = self
            .job(reply.id.ok_or(Error::InvalidReply)?)
            .map_err(|_| Error::InvalidReply)?;
        job.remember(reply)?;
        Ok(job)
    }

    /// Reconnect with only a saved job number and execution ID. The first
    /// snapshot is checked before returning output, cancelling or sharing.
    pub fn job_for_run(&self, id: u64, run_id: &str) -> Result<Job<'_>> {
        let job = self.job(id)?;
        if !valid_run_id(run_id) {
            return Err(Error::InvalidInput("invalid job run_id"));
        }
        job.bind(run_id, false)?;
        Ok(job)
    }

    /// Construct a local handle for a positive ID. The first query checks availability.
    pub fn job(&self, id: u64) -> Result<Job<'_>> {
        if id == 0 {
            return Err(Error::InvalidInput("job ID must be positive"));
        }
        Ok(Job {
            session: self,
            id,
            identity: Arc::default(),
            stderr: false,
        })
    }
}

// Clones, including stderr views, must agree on which run they refer to
// even when the first usable snapshot arrives after the clone was made.
#[derive(Debug, Default)]
struct Identity {
    run_id: OnceLock<String>,
    guarded: AtomicBool,
}

/// A session-local handle. Every query requests a fresh snapshot.
#[derive(Debug, Clone)]
pub struct Job<'session> {
    session: &'session Session,
    id: u64,
    identity: Arc<Identity>,
    stderr: bool,
}

impl Job<'_> {
    /// Save this number and the session name to reconnect.
    pub fn id(&self) -> u64 {
        self.id
    }

    /// The execution identity from launch or the first successful snapshot.
    pub fn run_id(&self) -> Option<&str> {
        self.identity.run_id.get().map(String::as_str)
    }

    fn remember(&self, reply: &Reply) -> Result<()> {
        if !reply.ok || reply.id != Some(self.id) {
            return Err(Error::InvalidReply);
        }
        let run_id = reply
            .run_id
            .as_deref()
            .filter(|run| valid_run_id(run))
            .ok_or(Error::InvalidReply)?;
        if let Some(receipt) = &reply.receipt
            && (receipt["run_id"].as_str() != Some(run_id)
                || receipt["job_id"].as_u64() != Some(self.id))
        {
            return Err(Error::RunChanged);
        }
        self.bind(run_id, reply.run_id_guard == Some(true))
    }

    fn bind(&self, run_id: &str, guarded: bool) -> Result<()> {
        if self.identity.run_id.get_or_init(|| run_id.to_owned()) != run_id {
            return Err(Error::RunChanged);
        }
        if guarded {
            self.identity.guarded.store(true, Ordering::Release);
        }
        Ok(())
    }

    /// Select standard error for subsequent output queries on this handle.
    #[must_use]
    pub fn stderr(&self) -> Self {
        Self {
            stderr: true,
            ..self.clone()
        }
    }

    fn request(&self, command: &str, args: &[&str], end: Instant) -> Result<Reply> {
        let id = self.id.to_string();
        let mut options = vec![id.as_str()];
        options.extend_from_slice(args);
        let guard;
        if self.identity.guarded.load(Ordering::Acquire) {
            guard = format!("--run-id={}", self.run_id().ok_or(Error::InvalidReply)?);
            options.push(&guard);
        }
        self.session.invoke(command, &options, None, end)
    }

    fn mutate(&self, command: &str, args: &[&str]) -> Result<Reply> {
        let end = transport::deadline(self.session.timeout)?;
        if self.run_id().is_some() && !self.identity.guarded.load(Ordering::Acquire) {
            // Older supervisors can only be checked immediately before a mutation.
            self.query(&[], end)?;
        }
        self.request(command, args, end)
    }

    fn query(&self, args: &[&str], end: Instant) -> Result<Reply> {
        let reply = self.request("result", args, end)?;
        if reply.status.is_none() {
            return Err(Error::InvalidReply);
        }
        self.remember(&reply)?;
        Ok(reply)
    }

    fn output(&self, args: &[&str]) -> Result<Reply> {
        let mut args = args.to_vec();
        if self.stderr {
            args.push("--stderr");
        }
        self.query(&args, transport::deadline(self.session.timeout)?)
    }

    /// Inspect the job immediately, including while running. After
    /// [`Self::stderr`] the text is the end of standard error.
    pub fn result(&self) -> Result<Reply> {
        self.output(&[])
    }

    /// Wait for terminal status, including nonzero exits and cancellations.
    /// Use server waits when advertised and back off between older CLI calls.
    ///
    /// # Errors
    /// [`Error::Timeout`] stops only this wait. Use [`Self::cancel`] to stop the job.
    /// [`Error::RunChanged`] means the job ID was reassigned while waiting.
    pub fn wait(&self, timeout: Duration) -> Result<Reply> {
        let end = transport::deadline(timeout)?;
        let mut max_wait_ms = 0;
        let mut backoff = INITIAL_DELAY;
        loop {
            let started = Instant::now();
            let call_end = transport::deadline(self.session.timeout)?.min(end);
            // Leave at least half of a short budget for starting the CLI and
            // receiving its reply. The first query always works on older CLIs.
            let wait_ms =
                u128::from(max_wait_ms).min(transport::remaining(call_end)?.as_millis() / 2);
            let reply = if wait_ms == 0 {
                self.query(&[], call_end)?
            } else {
                self.query(&["--wait-ms", &wait_ms.to_string()], call_end)?
            };
            if reply.status != Some(Status::Running) {
                return Ok(reply);
            }
            let advertised = reply.fields.get("max_wait_ms").and_then(Value::as_u64);
            let delay = if let Some(ms) = advertised.filter(|&ms| ms > 0) {
                let first = max_wait_ms == 0;
                max_wait_ms = ms.min(MAX_SERVER_WAIT_MS);
                backoff = INITIAL_DELAY;
                if first {
                    Duration::ZERO
                } else {
                    // Guard against a server repeatedly waking early.
                    INITIAL_DELAY.saturating_sub(started.elapsed())
                }
            } else {
                max_wait_ms = 0;
                let pause = backoff;
                backoff = (backoff * 2).min(Duration::from_secs(1));
                pause
            };
            if !delay.is_zero() {
                thread::sleep(transport::remaining(end)?.min(delay));
            }
        }
    }

    /// Select the last n lines. Inspect [`Reply::selection_truncated`] for an incomplete answer.
    pub fn tail(&self, n: u64) -> Result<Reply> {
        self.output(&["--tail", &n.to_string()])
    }

    /// Select lines containing a literal substring, including leading hyphens.
    pub fn grep(&self, pattern: &str) -> Result<Reply> {
        self.output(&[&format!("--grep={pattern}")])
    }

    /// Select a one-based inclusive range of output lines.
    pub fn lines(&self, start: u64, end: u64) -> Result<Reply> {
        if start == 0 || end < start {
            return Err(Error::InvalidInput("invalid one-based line range"));
        }
        self.output(&["--start", &start.to_string(), "--end", &end.to_string()])
    }

    /// Read live output bytes. Check [`Reply::gap`] before advancing the offset.
    pub fn read(&self, offset: u64, limit: usize) -> Result<Reply> {
        if !(1..=65536).contains(&limit) {
            return Err(Error::InvalidInput("read limit must be 1 to 65536 bytes"));
        }
        self.output(&[
            "--offset",
            &offset.to_string(),
            "--limit",
            &limit.to_string(),
        ])
    }

    /// Request termination of this job and its process group.
    pub fn cancel(&self) -> Result<Reply> {
        self.mutate("cancel", &[])
    }

    /// Inspect execution, coverage and capture gaps.
    pub fn receipt(&self) -> Result<Reply> {
        let reply = self.request("receipt", &[], transport::deadline(self.session.timeout)?)?;
        if reply.receipt.is_none() {
            return Err(Error::InvalidReply);
        }
        self.remember(&reply)?;
        Ok(reply)
    }

    /// Share a compact receipt with another live session for 1 to 86400 seconds.
    pub fn share(&self, to: &str, ttl: Duration) -> Result<String> {
        if !(1..=86400).contains(&ttl.as_secs()) || ttl.subsec_nanos() != 0 {
            return Err(Error::InvalidInput(
                "choose a whole-second TTL between 1 and 86400",
            ));
        }
        let reply = self.mutate(
            "share",
            &[&format!("--to={to}"), "--ttl", &ttl.as_secs().to_string()],
        )?;
        reply
            .fields
            .get("reference")
            .and_then(|value| value.as_str())
            .filter(|s| !s.is_empty())
            .map(String::from)
            .ok_or(Error::InvalidReply)
    }
}
