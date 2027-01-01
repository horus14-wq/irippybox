//! A synchronous client for local irippybox sessions and jobs.
//!
//! The SDK invokes a separately installed executable directly. Use trusted
//! code and commands. Developer mode runs with your user permissions.
//!
//! ```no_run
//! use irippybox_sdk::{Session, Status};
//! use std::time::Duration;
//!
//! # fn main() -> irippybox_sdk::Result<()> {
//! let session = Session::new()?;
//! session.execute("value = 21")?;
//! println!("{}", session.execute("value * 2")?);
//! let job = session.start("echo ready")?;
//! let result = job.wait(Duration::from_secs(10))?;
//! if result.status == Some(Status::Completed) {
//!     println!("{}", job.tail(1)?.text);
//! }
//! session.stop()?;
//! # Ok(())
//! # }
//! ```
//!
//! All calls returning [`Result`] can fail with [`Error::Io`], [`Error::Timeout`],
//! [`Error::InvalidReply`] or a structured [`Error::Rejected`]. A timeout can
//! leave submitted work running. Inspect [`Session::jobs`] before retrying.

mod job;
mod kernel;
mod reply;
mod transport;

pub use job::Job;
pub use kernel::{Kernel, Language};
pub use reply::{Error, LanguageInfo, Line, Reply, Result, Status};
pub use serde_json::Value;

use std::env;
use std::io;
use std::path::{self, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

/// Configure the executable, session identity and per-invocation timeout.
#[derive(Debug, Default, Clone)]
pub struct SessionBuilder {
    name: Option<String>,
    cwd: Option<PathBuf>,
    binary: Option<PathBuf>,
    timeout: Option<Duration>,
    auto_stop: Option<bool>,
}

impl SessionBuilder {
    /// Use a shared name in place of a generated one.
    pub fn name(mut self, name: impl Into<String>) -> Self {
        self.name = Some(name.into());
        self
    }

    /// Select the working directory for all calls.
    pub fn cwd(mut self, cwd: impl Into<PathBuf>) -> Self {
        self.cwd = Some(cwd.into());
        self
    }

    /// Override IRIPPYBOX_BIN and the default executable on PATH.
    pub fn binary(mut self, binary: impl Into<PathBuf>) -> Self {
        self.binary = Some(binary.into());
        self
    }

    /// Bound each CLI call separately. The default is 30 seconds.
    pub fn timeout(mut self, timeout: Duration) -> Self {
        self.timeout = Some(timeout);
        self
    }

    /// Stop even a named session when its owner goes out of scope.
    pub fn stop_on_drop(mut self) -> Self {
        self.auto_stop = Some(true);
        self
    }

    /// Keep even a generated session running for another client.
    pub fn keep_running(mut self) -> Self {
        self.auto_stop = Some(false);
        self
    }

    /// Resolve the configuration without executing any commands.
    ///
    /// # Errors
    /// Returns an error for an invalid name, directory, timeout or unavailable randomness.
    pub fn build(self) -> Result<Session> {
        let auto_stop = self.auto_stop.unwrap_or(self.name.is_none());
        let name = match self.name {
            Some(name) => name,
            None => {
                let mut bytes = [0; 16];
                getrandom::fill(&mut bytes).map_err(io::Error::other)?;
                format!("sdk_{:032x}", u128::from_le_bytes(bytes))
            }
        };
        if !(1..=48).contains(&name.len())
            || !name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"-_.".contains(&b))
        {
            return Err(Error::InvalidInput("invalid irippybox session name"));
        }
        let timeout = self.timeout.unwrap_or(Duration::from_secs(30));
        if timeout.is_zero() {
            return Err(Error::InvalidInput("CLI timeout must be positive"));
        }
        transport::deadline(timeout)?;
        // A canonical path on Windows has a prefix that many programs reject.
        let cwd = path::absolute(self.cwd.unwrap_or_else(|| PathBuf::from(".")))?;
        if !cwd.metadata()?.is_dir() {
            return Err(Error::InvalidInput("working directory must be a directory"));
        }
        let mut binary = self
            .binary
            .or_else(|| {
                env::var_os("IRIPPYBOX_BIN")
                    .filter(|s| !s.is_empty())
                    .map(PathBuf::from)
            })
            .unwrap_or_else(|| PathBuf::from("irippybox"));
        if binary.components().count() > 1 {
            binary = path::absolute(binary)?;
        }
        Ok(Session {
            name,
            cwd,
            binary,
            timeout,
            auto_stop,
            used: AtomicBool::new(false),
        })
    }
}

/// A handle to a session in one workspace. Dropping a private session attempts
/// to stop it. Use [`Session::stop`] to observe shutdown errors.
#[derive(Debug)]
pub struct Session {
    name: String,
    cwd: PathBuf,
    binary: PathBuf,
    timeout: Duration,
    auto_stop: bool,
    used: AtomicBool,
}

impl Session {
    /// Create a private, randomly named session that stops on drop.
    pub fn new() -> Result<Self> {
        Self::builder().build()
    }

    /// Attach by name and leave the session running on drop.
    pub fn named(name: impl Into<String>) -> Result<Self> {
        Self::builder().name(name).build()
    }

    /// Configure a session before use.
    pub fn builder() -> SessionBuilder {
        SessionBuilder::default()
    }

    /// Use this name in the same working directory to reconnect.
    pub fn name(&self) -> &str {
        &self.name
    }

    fn call(&self, command: &str, args: &[&str], stdin: Option<&str>) -> Result<Reply> {
        self.invoke(command, args, stdin, transport::deadline(self.timeout)?)
    }

    /// Evaluate a cell and return its text. Use [`Self::execute_result`] for truncation details.
    pub fn execute(&self, code: &str) -> Result<String> {
        Ok(self.execute_result(code)?.text)
    }

    /// Pipe Python source to the CLI and retain all reply metadata.
    pub fn execute_result(&self, code: &str) -> Result<Reply> {
        self.kernel(Language::Python).execute_result(code)
    }

    /// Inspect the session or one Python variable.
    pub fn inspect(&self, name: Option<&str>) -> Result<Reply> {
        self.kernel(Language::Python).inspect(name)
    }

    /// Check interpreter availability and execution settings.
    pub fn doctor(&self) -> Result<Reply> {
        self.call("doctor", &[], None)
    }

    /// List sessions in this workspace with matching storage and profile settings.
    pub fn sessions(&self) -> Result<Reply> {
        self.call("sessions", &[], None)
    }

    /// Run a trusted Python recipe with literal arguments.
    pub fn run(&self, recipe: &str, args: &[&str]) -> Result<Reply> {
        let mut argv = vec!["--", recipe];
        argv.extend_from_slice(args);
        self.call("run", &argv, None)
    }

    /// Preview a verification recipe without running its command.
    pub fn describe(&self, recipe: &str) -> Result<Reply> {
        self.call("verify", &["--show", "--", recipe], None)
    }

    /// Start or join a named verification. Use the returned ID with [`Self::job`].
    pub fn verify(&self, recipe: &str) -> Result<Reply> {
        self.verify_with(recipe, VerifyOptions::default())
    }

    /// Choose whether to wait for the verdict or force a fresh check.
    pub fn verify_with(&self, recipe: &str, options: VerifyOptions) -> Result<Reply> {
        let mut args = Vec::new();
        if options.wait {
            args.push("--wait");
        }
        if options.fresh {
            args.push("--fresh");
        }
        args.extend(["--", recipe]);
        self.call("verify", &args, None)
    }

    /// Record a short progress note.
    pub fn progress(&self, message: &str) -> Result<Reply> {
        self.call("progress", &["--", message], None)
    }

    /// Leave a summary and optional evidence, decisions and questions.
    pub fn handoff(&self, summary: &str, note: Handoff<'_>) -> Result<Reply> {
        let mut flags = Vec::new();
        if let Some(next) = note.next_action {
            flags.push(format!("--next={next}"));
        }
        for (flag, items) in [
            ("evidence", note.evidence),
            ("decision", note.decisions),
            ("question", note.open_questions),
        ] {
            flags.extend(items.iter().map(|item| format!("--{flag}={item}")));
        }
        let mut args: Vec<_> = flags.iter().map(String::as_str).collect();
        args.extend(["--", summary]);
        self.call("handoff", &args, None)
    }

    /// Read saved notes, warnings and job snapshots without executing suggestions.
    pub fn resume(&self) -> Result<Reply> {
        self.call("resume", &[], None)
    }

    /// Open a compact receipt granted to this live session.
    pub fn open_result(&self, reference: &str) -> Result<Reply> {
        self.call("open", &["--", reference], None)
    }

    /// Revoke access granted by this session.
    pub fn revoke(&self, reference: &str) -> Result<Reply> {
        self.call("revoke", &["--", reference], None)
    }

    /// Inspect recent sharing activity.
    pub fn audit(&self) -> Result<Reply> {
        self.call("audit", &[], None)
    }

    /// Interrupt the active Python cell, possibly another client's.
    /// Use `session.kernel(language).interrupt()` for other languages.
    pub fn interrupt(&self) -> Result<Reply> {
        self.kernel(Language::Python).interrupt()
    }

    /// Clear Python state while retaining shell jobs.
    pub fn reset(&self) -> Result<Reply> {
        self.kernel(Language::Python).reset()
    }

    /// Stop the session for all clients and consume this handle.
    pub fn stop(mut self) -> Result<()> {
        self.auto_stop = false;
        self.call("stop", &[], None).map(drop)
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        if self.auto_stop && self.used.load(Ordering::Relaxed) {
            let _ = self.call("stop", &[], None);
        }
    }
}

/// Options for [`Session::verify_with`].
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct VerifyOptions {
    /// Let the CLI wait and check the verdict within its per-call timeout.
    pub wait: bool,
    /// Ignore reusable receipts and matching in-flight checks.
    pub fresh: bool,
}

/// Optional fields for [`Session::handoff`].
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Handoff<'a> {
    /// Proposed next action, saved as text only.
    pub next_action: Option<&'a str>,
    /// References such as `job:7`.
    pub evidence: &'a [&'a str],
    /// Decisions already made.
    pub decisions: &'a [&'a str],
    /// Questions still open.
    pub open_questions: &'a [&'a str],
}
