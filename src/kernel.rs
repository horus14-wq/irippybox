//! One ordered worker per language in each session. The control socket is separate
//! from all three standard streams, including output from native extensions.
#[cfg(unix)]
#[path = "kernel/unix.rs"]
mod system;
#[cfg(windows)]
#[path = "kernel/windows.rs"]
mod system;

use crate::ipc::{self, Stream};
use crate::jobs::Jobs;
use crate::process::{self, Handle, Moment, Pid};
use crate::workspace::Workspace;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::collections::VecDeque;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::Shutdown;
use std::process::{Child, Command};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, TryLockError, mpsc};
use std::time::{Duration, Instant};

pub const LANGUAGES: [&str; 9] = [
    "python",
    "julia",
    "rust",
    "go",
    "mojo",
    "javascript",
    "typescript",
    "js",
    "ts",
];
pub const BACKENDS: [&str; 6] = ["python", "julia", "rust", "go", "mojo", "node"];
pub fn backend(language: &str) -> &str {
    match language {
        "js" | "ts" | "javascript" | "typescript" => "node",
        _ => language,
    }
}

// Keep bootstrap bindings private to the worker, outside the REPL scope.
const NODE_WORKER: &str = concat!(
    "(() => {\n",
    include_str!("../javascript/typescript.cjs"),
    "\n",
    include_str!("../javascript/worker.cjs"),
    "\n})()"
);

const WORKER: &str = concat!(
    "IRIPPYBOX_VERSION = '",
    env!("CARGO_PKG_VERSION"),
    "'\n",
    include_str!("../python/tools.py"),
    "\nEMBEDDED_HELPERS = {'mcp': mcp, 'irc': irc, 'wait_any':wait_any, 'watch':watch}\n",
    include_str!("../python/workflows.py"),
    "\n",
    include_str!("../python/kernel_spec.py"),
    "\n",
    include_str!("../python/kernels.py"),
    "\n",
    include_str!("../python/worker.py")
);
/// The worker is too long for an argument. It arrives as standard input, which
/// is empty for the cells. An old Python has to understand the first lines. The
/// working directory stays off sys.path while the worker imports its own
/// standard-library modules, and the worker adds it back afterwards.
const START: &str = "\
import sys
if sys.version_info < (3, 11):
    sys.exit('irippybox needs Python 3.11 or newer. %s is Python %s. Set IRIPPYBOX_PYTHON to the full path of a newer one.'
             % (sys.executable, sys.version.split()[0]))
if sys.path[:1] == ['']:
    del sys.path[0]
import os
with open(0, encoding='utf-8', closefd=False) as source:
    source = source.read()
empty = os.open(os.devnull, os.O_RDONLY)
os.dup2(empty, 0)
os.close(empty)
exec(compile(source, '<string>', 'exec'))
";
const MAX_FRAME: u64 = 8 * 1024 * 1024;
const STDERR_TAIL: usize = 2048;
const NATIVE_HEAD: usize = 16 * 1024;
const NATIVE_TAIL: usize = 8 * 1024;

pub fn read_frame(reader: &mut impl BufRead) -> Result<Value> {
    let mut bytes = Vec::new();
    reader.take(MAX_FRAME).read_until(b'\n', &mut bytes)?;
    if bytes.last() != Some(&b'\n') {
        ensure!(bytes.len() < MAX_FRAME as usize, "message exceeded 8 MiB");
        return Err(std::io::Error::new(
            std::io::ErrorKind::UnexpectedEof,
            "connection closed before the reply was complete",
        )
        .into());
    }
    Ok(serde_json::from_slice(&bytes)?)
}

pub fn write_frame(mut writer: impl Write, value: &Value) -> Result<()> {
    let mut bytes = serde_json::to_vec(value)?;
    ensure!(bytes.len() < MAX_FRAME as usize, "message exceeded 8 MiB");
    bytes.push(b'\n');
    writer.write_all(&bytes)?;
    Ok(())
}

pub fn python() -> Result<Command> {
    let Some(configured) = std::env::var_os("IRIPPYBOX_PYTHON") else {
        if let Some(dir) = crate::languages::active("python") {
            return Ok(Command::new(crate::languages::venv_python(&dir)));
        }
        return Ok(Command::new(system::python()));
    };
    // Preserve venv symlinks. Never resolve an override relative to the
    // project directory or split it into a command and arbitrary flags.
    let interpreter = std::path::PathBuf::from(configured);
    ensure!(
        interpreter.is_absolute() && interpreter.is_file(),
        "IRIPPYBOX_PYTHON must be the absolute path to a Python 3.11+ interpreter"
    );
    Ok(Command::new(interpreter))
}

/// What subprocesses and native code write to the worker's own stdout and
/// stderr. Python's print does not pass through here. The end of it is also
/// the only explanation available when the interpreter cannot start or dies.
struct NativeOutput {
    pipe: Arc<system::Pipe>,
    closed: bool,
    /// Output since the last cell reply: its start, its end and its length.
    head: Vec<u8>,
    tail: VecDeque<u8>,
    bytes: usize,
    last: VecDeque<u8>,
}

fn keep_end(buffer: &mut VecDeque<u8>, bytes: &[u8], limit: usize) {
    buffer.extend(bytes);
    let excess = buffer.len().saturating_sub(limit);
    buffer.drain(..excess);
}

impl NativeOutput {
    fn new(pipe: system::Pipe) -> Self {
        Self {
            pipe: Arc::new(pipe),
            closed: false,
            head: Vec::new(),
            tail: VecDeque::new(),
            bytes: 0,
            last: VecDeque::new(),
        }
    }

    fn drain(&mut self) {
        let mut buffer = [0; 16 * 1024];
        // A process that never stops writing must not hold up a cell's reply.
        for _ in 0..64 {
            match self.pipe.read(&mut buffer) {
                Ok(0) => self.closed = true,
                Ok(n) => {
                    self.feed(&buffer[..n]);
                    continue;
                }
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {}
                Err(_) => self.closed = true,
            }
            return;
        }
    }

    fn feed(&mut self, bytes: &[u8]) {
        self.bytes += bytes.len();
        keep_end(&mut self.last, bytes, STDERR_TAIL);
        let start = bytes.len().min(NATIVE_HEAD - self.head.len());
        self.head.extend(&bytes[..start]);
        keep_end(&mut self.tail, &bytes[start..], NATIVE_TAIL);
    }

    /// Hand over the output since the last call, and whether some is missing.
    fn take(&mut self) -> Option<(String, bool)> {
        if self.bytes == 0 {
            return None;
        }
        let missing = self.bytes - self.head.len() - self.tail.len();
        let mut bytes = std::mem::take(&mut self.head);
        if missing > 0 {
            bytes.extend(format!("\n[{missing} bytes left out]\n").as_bytes());
        }
        bytes.extend(std::mem::take(&mut self.tail));
        self.bytes = 0;
        let mut text = String::from_utf8_lossy(&bytes).trim_end().to_owned();
        if cfg!(windows) {
            text = text.replace("\r\n", "\n");
        }
        Some((text, missing > 0))
    }
}

/// Empty the pipe as it fills, so that no writer has to wait for a cell.
fn collect_output(output: &Mutex<NativeOutput>) {
    let pipe = Arc::clone(&output.lock().unwrap().pipe);
    while pipe.wait() {
        let mut output = output.lock().unwrap();
        output.drain();
        if output.closed {
            return;
        }
    }
}

struct Worker {
    child: Child,
    io: BufReader<system::Control>,
    reaped: bool,
    output: Arc<Mutex<NativeOutput>>,
    output_closed: mpsc::Receiver<()>,
    /// The worker or the sandbox around it.
    exit: Arc<Handle>,
    process: Arc<WorkerProcess>,
}

/// The interpreter itself, which also leads the process group of its cells.
struct WorkerProcess {
    /// Optional kernels and their cells see the same cancellation flag.
    cancellation: Option<tempfile::TempDir>,
    #[cfg(unix)]
    owns_terminal: bool,
    pid: Pid,
    #[cfg_attr(windows, expect(dead_code))]
    handle: Handle,
    alarm: system::Alarm,
}

impl WorkerProcess {
    fn stop_terminal(&self) {
        // Mojo's pexpect backend runs the REPL and debugger in their own
        // session. End them before the Jupyter process can orphan them.
        #[cfg(unix)]
        if self.owns_terminal {
            process::kill_child_sessions(self.pid);
            #[cfg(target_os = "macos")]
            if let Some(dir) = &self.cancellation {
                process::stop_detached_evaluators(self.pid, &dir.path().join("interrupt"));
            }
        }
    }
}

impl Worker {
    fn spawn(language: &str) -> Result<Self> {
        let info = if crate::profile::name() == "restricted" {
            Some(ipc::pair()?)
        } else {
            None
        };
        let info_guest = info.as_ref().map(|(_, guest)| guest);
        let mut cmd = if language == "go" {
            let mut cmd = crate::languages::go()?;
            cmd.stdin(std::process::Stdio::null());
            cmd
        } else if language == "node" {
            let mut cmd = crate::languages::node()?;
            cmd.args(["--input-type=commonjs", "-e", NODE_WORKER])
                .stdin(std::process::Stdio::null());
            cmd
        } else {
            let source = crate::files::unnamed(WORKER.as_bytes())
                .context("cannot write the worker for Python to a temporary file")?;
            let interpreter = if language == "python" {
                python()?
            } else {
                crate::languages::adapter(language)?
            };
            let mut cmd = crate::profile::worker(interpreter, info_guest)?;
            cmd.args(["-u", "-X", "faulthandler", "-c", START])
                .env("IRIPPYBOX_WORKER", language)
                .stdin(source);
            cmd
        };
        // One private directory for the lifetime of this worker. The flag
        // is absent at the start of each cell. Creating it wakes a kernel
        // even while that kernel is busy and cannot read its control socket.
        let cancellation = if language == "python" {
            None
        } else {
            let mut builder = tempfile::Builder::new();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                builder.permissions(std::fs::Permissions::from_mode(0o700));
            }
            let dir = builder.prefix("irippybox-kernel-").tempdir()?;
            cmd.env("IRIPPYBOX_INTERRUPT", dir.path().join("interrupt"));
            Some(dir)
        };
        let (mut child, output, alarm, server) =
            system::start(cmd, info_guest, matches!(language, "node" | "go")).context(
                match language {
                    "node" => "cannot start Node.js, check IRIPPYBOX_NODE",
                    "go" => "cannot start Go, run irippybox setup --lang go --apply",
                    _ => "cannot start Python, check IRIPPYBOX_PYTHON",
                },
            )?;
        let started = child.id() as Pid;
        let identity = (|| -> Result<Pid> {
            if let Some((reader, writer)) = info {
                drop(writer);
                reader.set_read_timeout(Some(Duration::from_secs(5)))?;
                let mut bytes = Vec::new();
                BufReader::new(reader)
                    .take(64 * 1024)
                    .read_until(b'}', &mut bytes)?;
                let metadata: Value =
                    serde_json::from_slice(&bytes).context("read restricted worker identity")?;
                metadata["child-pid"]
                    .as_i64()
                    .and_then(|pid| Pid::try_from(pid).ok())
                    .filter(|pid| *pid > 0)
                    .context("invalid restricted worker identity")
            } else {
                Ok(started)
            }
        })();
        let parts = identity.and_then(|pid| {
            let open = |pid| Handle::of(pid).context("cannot watch worker, pidfd support needed");
            let process = WorkerProcess {
                cancellation,
                #[cfg(unix)]
                owns_terminal: language == "mojo",
                pid,
                handle: open(pid)?,
                alarm,
            };
            Ok((process, open(started)?))
        });
        let (process, exit) = match parts {
            Ok(parts) => parts,
            Err(error) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(error);
            }
        };
        let output = Arc::new(Mutex::new(NativeOutput::new(output)));
        let (closed, output_closed) = mpsc::channel();
        let shared = Arc::clone(&output);
        // The reader ends when every holder of the pipe has exited.
        std::thread::spawn(move || {
            collect_output(&shared);
            drop(closed);
        });
        Ok(Self {
            child,
            io: BufReader::new(server),
            reaped: false,
            output,
            output_closed,
            exit: Arc::new(exit),
            process: Arc::new(process),
        })
    }

    /// Kill everything in the worker's session and reap the worker, once. A
    /// second signal could reach unrelated processes that reused the ID.
    fn kill(&mut self) {
        if self.reaped {
            return;
        }
        self.process.stop_terminal();
        process::kill_session(self.child.id() as Pid);
        let _ = self.child.wait();
        self.reaped = true;
    }

    /// Say how the worker ended if it did so by itself.
    fn cause(&self) -> Option<String> {
        // The connection closes shortly before the process has ended.
        self.exit.wait(Some(Duration::from_millis(200)));
        let status = process::exit_status(self.child.id() as Pid, false).ok()??;
        // The sandbox passes a signal on as an exit code.
        let status = match status {
            129.. if crate::profile::name() == "restricted" => 128 - status,
            status => status,
        };
        Some(system::ending(status))
    }

    /// Stop a worker whose exchange failed and return the end of its output.
    fn post_mortem(&mut self) -> String {
        self.kill();
        // A descendant in another session can hold the pipe open, so wait for
        // the reader only briefly and leave it alone if it is busy.
        let _ = self.output_closed.recv_timeout(Duration::from_millis(200));
        let output = self.output.lock().unwrap();
        let bytes: Vec<u8> = output.last.iter().copied().collect();
        let text = String::from_utf8_lossy(&bytes);
        // A full buffer starts mid-line. Drop that fragment.
        let lines = match text.split_once('\n') {
            Some((_, rest)) if bytes.len() == STDERR_TAIL => rest,
            _ => &*text,
        };
        lines.trim().to_owned()
    }

    fn exchange(
        &mut self,
        request: &Value,
        jobs: &Jobs,
        kernel: &Kernel,
        workspace: &Workspace,
        client: &Stream,
    ) -> Result<Value> {
        write_frame(self.io.get_mut(), request)?;
        loop {
            let message = read_frame(&mut self.io)?;
            let Some(rpc) = message.get("rpc") else {
                ensure!(message["ok"].is_boolean(), "invalid worker reply");
                return Ok(message);
            };
            if rpc["op"] == "kernel_ready" {
                // Drop startup banners only after a successful handshake.
                let mut output = self.output.lock().unwrap();
                output.drain();
                output.take();
                output.last.clear();
                write_frame(self.io.get_mut(), &json!({"ok":true}))?;
                continue;
            }
            if rpc["op"] == "cell_ready" {
                // Startup and framing can mask SIGINT. The worker has armed
                // its handler now. Never start code for an abandoned call.
                let proceed = kernel.arm(client, rpc["can_wake"] == true)?;
                write_frame(self.io.get_mut(), &json!({"ok":true,"proceed":proceed}))?;
                continue;
            }
            let response = workspace
                .handle(rpc, jobs, Some(&kernel.interrupted))
                .unwrap_or_else(crate::session::error);
            write_frame(self.io.get_mut(), &response)?;
        }
    }
}

impl Drop for Worker {
    fn drop(&mut self) {
        self.kill();
    }
}

struct Execution {
    pid: Pid,
    process: Arc<WorkerProcess>,
    /// The start of the cell, before any process of its own.
    since: Moment,
    completion: Arc<Stream>,
    agent: Option<String>,
    armed: bool,
    can_wake: bool,
}

pub struct Kernel {
    language: &'static str,
    worker: Mutex<Option<Worker>>,
    // Separate lock so interrupts do not wait behind the execution they target.
    executing: Mutex<Option<Execution>>,
    // Reset only by the owner of the worker slot before publishing its PID.
    interrupted: AtomicBool,
    closed: AtomicBool,
    /// Whether this worker was ever ready for a cell in this session.
    started: AtomicBool,
}

impl Kernel {
    pub fn new(language: &'static str) -> Self {
        Self {
            language,
            worker: Mutex::default(),
            executing: Mutex::default(),
            interrupted: AtomicBool::default(),
            closed: AtomicBool::default(),
            started: AtomicBool::default(),
        }
    }
    pub fn language(&self) -> &'static str {
        self.language
    }
    pub fn label(&self) -> &'static str {
        match self.language {
            "rust" => "Rust",
            "go" => "Go",
            "julia" => "Julia",
            "mojo" => "Mojo",
            "node" => "Node.js",
            _ => "Python",
        }
    }
    pub fn started(&self) -> bool {
        self.started.load(Ordering::Acquire)
    }

    /// End the worker and the processes of its cells for good. This returns when
    /// they are gone.
    pub fn shutdown(&self, jobs: &Jobs) {
        self.closed.store(true, Ordering::Release);
        let end = Instant::now() + Duration::from_secs(5);
        loop {
            self.interrupt(true, jobs);
            match self.worker.try_lock() {
                Ok(mut worker) => {
                    worker.take();
                    return;
                }
                Err(TryLockError::Poisoned(error)) => {
                    error.into_inner().take();
                    return;
                }
                // The thread of the ended cell still has the worker.
                Err(TryLockError::WouldBlock) if Instant::now() < end => {
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(TryLockError::WouldBlock) => return,
            }
        }
    }

    // Check for cancellation and enable signals under the same lock. An
    // interrupt either prevents dispatch or reaches the installed handler.
    fn arm(&self, client: &Stream, can_wake: bool) -> Result<bool> {
        self.started.store(true, Ordering::Release);
        let mut active = self.executing.lock().unwrap();
        let cell = active.as_mut().context("no active worker")?;
        if self.interrupted.load(Ordering::Acquire) || ipc::disconnected(client)? {
            return Ok(false);
        }
        cell.armed = true;
        cell.can_wake = can_wake;
        Ok(true)
    }

    /// The worker, unless a cell runs. After the end of a cell its thread keeps
    /// the worker for a moment, longer if it has to remove a killed Python.
    /// `sessions` already shows no cell then, so wait instead of refusing.
    fn vacant(&self) -> Result<MutexGuard<'_, Option<Worker>>> {
        let end = Instant::now() + Duration::from_secs(5);
        loop {
            match self.worker.try_lock() {
                Ok(slot) => return Ok(slot),
                Err(TryLockError::WouldBlock) if Instant::now() < end => {}
                Err(_) => break,
            }
            if self.running().is_some() {
                break;
            }
            std::thread::sleep(Duration::from_millis(5));
        }
        let owner = self.running().flatten();
        Err(crate::session::refuse(
            "busy",
            format!(
                "{} in this session is busy with a cell from {}. Wait for it, interrupt it or choose another session",
                self.label(),
                owner.as_deref().unwrap_or("another client")
            ),
        ))
    }

    pub fn request(
        &self,
        req: &Value,
        jobs: &Jobs,
        client: &Stream,
        workspace: &Workspace,
    ) -> Result<Value> {
        let mut slot = self.vacant()?;
        ensure!(!ipc::disconnected(client)?, "client disconnected");
        ensure!(!self.closed.load(Ordering::Acquire), "session is stopping");
        if req["op"] == "reset" {
            slot.take();
            return Ok(
                json!({"ok":true,"text":format!("{} reset. Shell jobs and results retained.", self.label())}),
            );
        }
        if self.language != "python" && crate::profile::name() == "restricted" {
            return Err(crate::session::refuse(
                "unsupported_profile",
                "Optional kernels require the developer profile".to_owned(),
            ));
        }
        if slot.is_none() {
            *slot = Some(Worker::spawn(self.language)?);
        }
        let worker = slot.as_mut().unwrap();
        // The preceding exchange, including its interrupt watcher, has
        // finished. No late interrupt may spill over into this cell.
        if let Some(dir) = &worker.process.cancellation {
            match std::fs::remove_file(dir.path().join("interrupt")) {
                Ok(()) => {}
                Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
                Err(e) => return Err(e.into()),
            }
        }
        let (done, wake) = ipc::pair()?;
        let wake = Arc::new(wake);
        let control = worker.io.get_ref().try_clone()?;
        self.interrupted.store(false, Ordering::Release);
        let (wake_ref, control_ref) = (&*wake, &control);
        let mut forced = false;
        let response = std::thread::scope(|scope| {
            // Only the owner of this worker slot may watch this socket. Join
            // the watcher before a subsequent cell can acquire the worker.
            *self.executing.lock().unwrap() = Some(Execution {
                pid: worker.child.id() as Pid,
                process: Arc::clone(&worker.process),
                since: Moment::now(),
                completion: Arc::clone(&wake),
                agent: req["agent"].as_str().map(str::to_owned),
                armed: false,
                can_wake: false,
            });
            let exit = Arc::clone(&worker.exit);
            let watcher =
                scope.spawn(move || self.watch_client(client, wake_ref, &exit, control_ref, jobs));
            let response = worker.exchange(req, jobs, self, workspace, client);
            *self.executing.lock().unwrap() = None;
            drop(done);
            // Even a buffered success cannot make a forcibly killed worker reusable.
            forced = watcher.join().unwrap_or(true);
            ensure!(!forced, "cell did not stop after interrupt");
            response
        });
        let mut reply = response.map_err(|error| {
            let mut cause = None;
            let output = slot
                .take()
                .map(|mut worker| {
                    if !forced && !self.closed.load(Ordering::Acquire) {
                        cause = worker.cause();
                    }
                    worker.post_mortem()
                })
                .unwrap_or_default();
            if !self.started() && cause.is_some() && !output.is_empty() {
                return crate::session::refuse(
                    "worker_lost",
                    format!("{} could not start and your code did not run.\n{output}", self.label()),
                );
            }
            let mut message = format!(
                "{} worker disconnected ({error:#}). Live state lost, next call starts fresh. No code was replayed", self.label()
            );
            if let Some(cause) = cause {
                message = format!("{}. {message}", cause.replacen("Python", self.label(), 1));
            }
            if !output.is_empty() {
                message.push_str(&format!("\nLast output of {} and its subprocesses:\n", self.label()));
                message.push_str(&output);
            }
            crate::session::refuse("worker_lost", message)
        })?;
        if req["op"] == "execute"
            && let Some(worker) = slot.as_ref()
        {
            let mut output = worker.output.lock().unwrap();
            output.drain();
            if let Some((native, missing)) = output.take().filter(|(text, _)| !text.is_empty()) {
                let text = reply["text"].as_str().unwrap_or_default();
                if self.language == "go" {
                    // All Go output, including fmt.Print, goes to this pipe.
                    // The control frame carries just the final value or error.
                    reply["text"] = json!(if text.is_empty() {
                        native
                    } else {
                        format!("{native}\n{text}")
                    });
                } else {
                    let gap = if text.is_empty() || text.ends_with('\n') {
                        ""
                    } else {
                        "\n"
                    };
                    reply["text"] = json!(format!(
                        "{text}{gap}[Output of subprocesses and native code]\n{native}"
                    ));
                }
                if missing {
                    reply["truncated"] = json!(true);
                }
            }
        }
        Ok(reply)
    }

    fn watch_client(
        &self,
        client: &Stream,
        wake: &Stream,
        exit: &Handle,
        control: &system::Control,
        jobs: &Jobs,
    ) -> bool {
        // A forked child can keep the other end of the control socket open
        // after Python has ended. Close this end, which still leaves a reply
        // that already arrived to be read.
        let release = || {
            let _ = control.shutdown(Shutdown::Both);
        };
        // Optional kernels get a bounded grace period for both explicit
        // interrupts and abandoned requests. A client still waiting for the
        // interrupted cell must not hang forever in a blocked native call.
        let optional = self.language != "python";
        let tick = optional.then_some(Duration::from_millis(100));
        let abandoned = loop {
            let Ok(closed) = ipc::wait_closed(&[client, wake], Some(exit), tick) else {
                return false;
            };
            if closed.streams[1] {
                return false;
            }
            if closed.process {
                release();
                return false;
            }
            if closed.streams[0] || (optional && self.interrupted.load(Ordering::Acquire)) {
                break closed.streams[0];
            }
        };
        let deadline = Instant::now() + Duration::from_secs(if optional { 6 } else { 1 });
        if abandoned && !self.interrupt(false, jobs) {
            return false;
        }
        let remaining = deadline.saturating_duration_since(Instant::now());
        let Ok(closed) = ipc::wait_closed(&[wake], Some(exit), Some(remaining)) else {
            return false;
        };
        if closed.process {
            release();
        }
        if closed.any() {
            return false;
        }
        if self.interrupt(true, jobs) {
            release();
            return true;
        }
        false
    }

    /// Whether a cell runs now, and for which agent if it said so.
    pub fn running(&self) -> Option<Option<String>> {
        let active = self.executing.lock().unwrap();
        active.as_ref().map(|cell| cell.agent.clone())
    }

    pub fn interrupt(&self, force: bool, jobs: &Jobs) -> bool {
        self.stop_cell(self.executing.lock().unwrap(), force, jobs)
    }

    /// Interrupt the running cell only if this agent started it.
    pub fn interrupt_own(&self, agent: &str, jobs: &Jobs) -> Result<bool> {
        let active = self.executing.lock().unwrap();
        if let Some(cell) = active.as_ref()
            && cell.agent.as_deref() != Some(agent)
        {
            let owner = cell.agent.as_deref().unwrap_or("another client");
            return Err(crate::session::refuse(
                "others_present",
                format!(
                    "the running cell belongs to {owner}. To stop it anyway, repeat with force=true"
                ),
            ));
        }
        Ok(self.stop_cell(active, false, jobs))
    }

    fn stop_cell(
        &self,
        active: MutexGuard<'_, Option<Execution>>,
        force: bool,
        jobs: &Jobs,
    ) -> bool {
        let Some(cell) = active.as_ref() else {
            return false;
        };
        self.interrupted.store(true, Ordering::Release);
        if let Some(dir) = &cell.process.cancellation {
            // Only Python runs supervisor-owned foreground jobs. Leave
            // those alone when a different kernel receives an interrupt.
            if force {
                cell.process.stop_terminal();
                let _ = process::kill_group(cell.pid);
            } else if cell.armed {
                // Failing to signal is covered by the watchdog above.
                let _ = std::fs::File::create_new(dir.path().join("interrupt"));
            }
            return true;
        }
        if force {
            let _ = process::kill_group(cell.pid);
        } else if cell.armed {
            cell.process.alarm.interrupt(&cell.process, cell.can_wake);
            // Supervised shell jobs are cancelled separately, and MCP servers
            // have process groups of their own.
            end_children(cell.process.pid, cell.since);
        }
        // Keep this cell current until we have handled its shell job.
        jobs.interrupt_foreground();
        if force || !cell.can_wake {
            return true;
        }

        // A signal can arrive just before Python blocks in a native call.
        // Wake the syscall once so CPython can process its pending SIGINT.
        // A second SIGINT could interrupt cleanup or cancel a task twice.
        let completion = Arc::clone(&cell.completion);
        drop(active);
        let limit = Some(Duration::from_millis(250));
        if ipc::wait_closed(&[&completion], None, limit).is_ok_and(|closed| !closed.any()) {
            let active = self.executing.lock().unwrap();
            // A manual interrupt can outlive its cell. A later request can
            // reuse the same PID, but has its own completion socket.
            if let Some(cell) = active.as_ref()
                && Arc::ptr_eq(&completion, &cell.completion)
            {
                cell.process.alarm.nudge(&cell.process);
            }
        }
        true
    }
}

/// End the processes that a cell started. Those of earlier cells and those
/// that left the process group keep running. The caller holds the executing
/// lock, which keeps the group ID from being reused.
fn end_children(python: Pid, since: Moment) {
    let children: Vec<_> = process::in_group(python)
        .into_iter()
        .filter(|process| process.pid != python && since.is_before(process))
        .filter_map(Handle::open)
        .collect();
    if !children.is_empty() {
        system::end(children);
    }
}

#[cfg(unix)]
#[test]
fn native_output_keeps_its_start_and_end() {
    use std::io::Write;
    use std::process::Stdio;
    let mut child = Command::new("sh")
        .args(["-c", "printf 'one\\n'; cat >&2"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let pipe = system::Pipe::new(child.stderr.take().unwrap()).unwrap();
    let mut output = NativeOutput::new(pipe);
    output.drain();
    assert!(!output.closed);
    assert_eq!(output.take(), None);
    child.stdin.take().unwrap().write_all(b"start\n").unwrap();
    child.wait().unwrap();
    output.drain();
    assert!(output.closed);
    assert_eq!(output.take(), Some(("start".to_owned(), false)));
    output.feed(&vec![b'x'; NATIVE_HEAD + NATIVE_TAIL + 5]);
    output.feed(b"end\n");
    let (text, missing) = output.take().unwrap();
    assert!(missing && text.contains("\n[9 bytes left out]\n") && text.ends_with("xend"));
    assert_eq!(output.last.len(), STDERR_TAIL);
    assert_eq!(output.take(), None);
}
