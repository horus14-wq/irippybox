use std::collections::BTreeMap;
use std::fmt;
use std::io;

use serde::Deserialize;
use serde_json::Value;

/// A synchronous SDK operation can fail at launch, in transport or in the supervisor.
pub type Result<T> = std::result::Result<T, Error>;

/// Failures never include process arguments, raw stdout or stderr in their display text.
#[non_exhaustive]
pub enum Error {
    /// The binary, working directory or local connection was unavailable.
    Io(io::Error),
    /// A local argument failed validation before the command could start.
    InvalidInput(&'static str),
    /// A CLI or wait deadline expired. Submitted jobs may still be running.
    Timeout,
    /// The process did not produce a valid, bounded irippybox reply.
    InvalidReply,
    /// The same numeric job ID started referring to a different execution.
    RunChanged,
    /// A structured application failure. The reply can contain private output.
    Rejected(Box<Reply>),
}

// A binary returning Result from main prints the error with Debug. Keep both
// formatting paths safe for logs. Callers can inspect the rejected reply explicitly.
impl fmt::Debug for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        fmt::Display::fmt(self, f)
    }
}

const SAFE_CODES: &[&str] = &[
    "job_not_found",
    "job_not_running",
    "busy",
    "no_session",
    "reference_unavailable",
    "cell_error",
    "interrupted",
    "worker_lost",
    "run_changed",
    "guard_unsupported",
];

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Io(error) if error.kind() == io::ErrorKind::NotFound => f.write_str(
                "irippybox executable or working directory missing. Check IRIPPYBOX_BIN, PATH and cwd",
            ),
            Self::Io(error) => write!(f, "irippybox I/O failed ({})", error.kind()),
            Self::InvalidInput(reason) => f.write_str(reason),
            Self::Timeout => f.write_str("irippybox deadline expired"),
            Self::InvalidReply => f.write_str("invalid irippybox JSON reply"),
            Self::RunChanged => f.write_str("irippybox job identity changed (run_changed)"),
            Self::Rejected(reply) => {
                f.write_str("irippybox command failed")?;
                if let Some(code) = reply.error_code.as_deref().filter(|c| SAFE_CODES.contains(c)) {
                    write!(f, " ({code})")?;
                }
                Ok(())
            }
        }
    }
}

impl std::error::Error for Error {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Io(error) => Some(error),
            _ => None,
        }
    }
}

impl From<io::Error> for Error {
    fn from(error: io::Error) -> Self {
        Self::Io(error)
    }
}

/// Current state of a shell command, separate from the success of a query.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Deserialize)]
#[serde(rename_all = "lowercase")]
#[non_exhaustive]
pub enum Status {
    /// Execution is in progress.
    Running,
    /// The command exited successfully.
    Completed,
    /// The command failed or exited with a nonzero code.
    Failed,
    /// The supervisor cancelled the job.
    Cancelled,
    /// The session ended before the command completed.
    Interrupted,
}

/// One numbered line of stdout or stderr.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[non_exhaustive]
pub struct Line {
    /// Original one-based line number.
    pub line: u64,
    /// Retained text, without the newline.
    pub text: String,
}

/// A runtime or the reason it could not be used.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[non_exhaustive]
pub struct LanguageInfo {
    /// Whether the selected runtime and its dependencies were detected.
    pub available: bool,
    /// True when using an irippybox-managed install.
    #[serde(default)]
    pub managed: bool,
    /// Executable or compiler package path.
    pub path: Option<String>,
    /// Language version, when known.
    pub version: Option<String>,
    /// Selected Jupyter kernelspec name.
    pub kernel: Option<String>,
    /// Python interpreter that hosts the Jupyter adapter.
    pub adapter: Option<String>,
    /// Jupyter client version.
    pub jupyter_client: Option<String>,
    /// Evcxr version, when known.
    pub evcxr: Option<String>,
    /// iXGo version, when known.
    pub ixgo: Option<String>,
    /// Packages compiled into the selected Go worker.
    #[serde(default)]
    pub packages: Vec<String>,
    /// Mojo kernel version, when known.
    pub mojokernel: Option<String>,
    /// Node executable hosting the TypeScript compiler.
    pub node: Option<String>,
    /// Version of Node hosting TypeScript.
    pub node_version: Option<String>,
    /// Explanation when a component is unavailable.
    pub reason: Option<String>,
    /// How to fix a missing component.
    pub hint: Option<String>,
}

/// The CLI's typed envelope with operation-specific JSON preserved in [`Reply::fields`].
#[derive(Debug, Clone, PartialEq, Eq, Deserialize)]
#[non_exhaustive]
pub struct Reply {
    /// A successful query can describe a failed job.
    pub ok: bool,
    /// Human-readable output, potentially sensitive.
    pub text: String,
    /// A machine-readable rejection reason when supplied by the CLI.
    pub error_code: Option<String>,
    /// Numeric ID for reconnecting in the same session.
    pub id: Option<u64>,
    /// Unique execution identity for comparing evidence across reconnects.
    pub run_id: Option<String>,
    /// True when the supervisor can check an execution identity on each request.
    pub run_id_guard: Option<bool>,
    /// Job status, when reporting a command.
    pub status: Option<Status>,
    /// Exit code or negative signal number, if known.
    pub returncode: Option<i32>,
    /// True if cell output was clipped.
    pub truncated: Option<bool>,
    /// True for a cell that acknowledged an interrupt.
    pub interrupted: Option<bool>,
    /// A native interrupt may have discarded live values.
    pub state_lost: Option<bool>,
    /// Session start or state loss notice.
    pub session_note: Option<String>,
    /// Runtime checks by canonical language name, including missing dependencies.
    #[serde(default)]
    pub languages: BTreeMap<String, LanguageInfo>,
    /// True if bytes were omitted from retained standard output.
    pub stdout_truncated: Option<bool>,
    /// True if bytes were omitted from retained standard error.
    pub stderr_truncated: Option<bool>,
    /// True if the requested excerpt itself is incomplete.
    pub selection_truncated: Option<bool>,
    /// Original line numbers and text for an excerpt.
    #[serde(default)]
    pub lines: Vec<Line>,
    /// Exact bytes for a live read, encoded as base64.
    pub data_base64: Option<String>,
    /// First retained byte returned by a read.
    pub offset: Option<u64>,
    /// Byte position for the next read.
    pub next_offset: Option<u64>,
    /// True when the requested starting offset fell inside a capture gap.
    pub gap: Option<bool>,
    /// True when the stream ended and this read reached its end.
    pub eof: Option<bool>,
    /// Full local receipt or compact shared receipt.
    pub receipt: Option<Value>,
    /// Supervisor retry hint for a rejected launch, in milliseconds.
    pub retry_after_ms: Option<u64>,
    /// Other fields such as jobs, handoff, warnings, joined and reused.
    #[serde(flatten)]
    pub fields: BTreeMap<String, Value>,
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Session;

    #[test]
    fn error_formatting_omits_output_and_unrecognized_codes() {
        for (code, expected) in [
            (
                Some("job_not_found"),
                "irippybox command failed (job_not_found)",
            ),
            (Some("busy\nprivate"), "irippybox command failed"),
            (None, "irippybox command failed"),
        ] {
            let reply = serde_json::from_value(serde_json::json!({
                "ok": false, "text": "confidential output", "error_code": code,
                "private_metadata": ["redacted by default"]
            }))
            .unwrap();
            let error = Error::Rejected(Box::new(reply));
            assert_eq!(error.to_string(), expected);
            assert_eq!(format!("{error:?}"), expected);
            let Error::Rejected(reply) = error else {
                unreachable!()
            };
            assert_eq!(reply.text, "confidential output");
            assert_eq!(reply.error_code.as_deref(), code);
        }
    }

    #[test]
    fn missing_executable_explains_the_binary_and_directory_settings() -> Result<()> {
        let missing = std::env::temp_dir().join(Session::new()?.name());
        let error = Session::builder()
            .name("named")
            .binary(missing)
            .build()?
            .jobs()
            .unwrap_err();
        assert!(matches!(error, Error::Io(_)));
        let message = error.to_string();
        assert!(message.contains("IRIPPYBOX_BIN"));
        assert!(message.contains("cwd"));
        Ok(())
    }
}
