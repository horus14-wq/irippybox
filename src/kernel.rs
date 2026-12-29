//! One ordered Python interpreter per session. The control socket is separate
//! from all three standard streams, including output from native extensions.
use crate::jobs::Jobs;
use crate::process::{self, Handle, Moment, Pid};
use crate::workspace::Workspace;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::collections::VecDeque;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::Shutdown;
use std::os::fd::{AsRawFd, RawFd};
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::process::{Child, ChildStderr, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, TryLockError, mpsc};
use std::time::{Duration, Instant};

const WORKER: &str = concat!(
    "IRIPPYBOX_VERSION = '",
    env!("CARGO_PKG_VERSION"),
    "'\n",
    include_str!("../python/tools.py"),
    "\nEMBEDDED_HELPERS = {'mcp': mcp, 'irc': irc, 'wait_any':wait_any, 'watch':watch}\n",
    include_str!("../python/workflows.py"),
    "\n",
    include_str!("../python/worker.py")
);
const MAX_FRAME: u64 = 8 * 1024 * 1024;
const STDERR_TAIL: usize = 2048;
const NATIVE_HEAD: usize = 16 * 1024;
const NATIVE_TAIL: usize = 8 * 1024;
/// A real-time signal that python/worker.py answers with an interrupt.
const DEFERRED_INTERRUPT: libc::c_int = 42;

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
        return Ok(Command::new("python3"));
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
    pipe: ChildStderr,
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
    /// The pipe must not block, since this reads whatever it holds now.
    fn new(pipe: ChildStderr) -> std::io::Result<Self> {
        // SAFETY: the pipe is open, and only its status flags change.
        if unsafe { libc::fcntl(pipe.as_raw_fd(), libc::F_SETFL, libc::O_NONBLOCK) } < 0 {
            return Err(std::io::Error::last_os_error());
        }
        Ok(Self {
            pipe,
            closed: false,
            head: Vec::new(),
            tail: VecDeque::new(),
            bytes: 0,
            last: VecDeque::new(),
        })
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
        let text = String::from_utf8_lossy(&bytes).trim_end().to_owned();
        Some((text, missing > 0))
    }
}

/// Empty the pipe as it fills, so that no writer has to wait for a cell.
fn collect_output(output: &Mutex<NativeOutput>) {
    let mut poll = libc::pollfd {
        fd: output.lock().unwrap().pipe.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };
    loop {
        // SAFETY: poll is valid, and `output` keeps the descriptor open.
        if unsafe { libc::poll(&raw mut poll, 1, -1) } < 0
            && std::io::Error::last_os_error().kind() != std::io::ErrorKind::Interrupted
        {
            return;
        }
        let mut output = output.lock().unwrap();
        output.drain();
        if output.closed {
            return;
        }
    }
}

struct Worker {
    child: Child,
    io: BufReader<UnixStream>,
    reaped: bool,
    output: Arc<Mutex<NativeOutput>>,
    output_closed: mpsc::Receiver<()>,
    /// The started program: Python, or the sandbox around it.
    exit: Handle,
    python: Arc<Python>,
}

/// The interpreter itself, which also leads the process group of its cells.
struct Python {
    pid: Pid,
    handle: Handle,
}

impl Worker {
    fn spawn() -> Result<Self> {
        let (server, guest) = UnixStream::pair()?;
        let fd = guest.as_raw_fd();
        let info = if crate::profile::name() == "restricted" {
            Some(UnixStream::pair()?)
        } else {
            None
        };
        let info_fd = info.as_ref().map(|(_, guest)| guest.as_raw_fd());
        let mut cmd = crate::profile::worker(python()?, info_fd)?;
        // -P keeps the working directory off sys.path while the worker imports
        // its own standard-library modules. The worker adds it back afterwards.
        cmd.args(["-u", "-P", "-X", "faulthandler", "-c", WORKER])
            .env("IRIPPYBOX_FD", fd.to_string())
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped());
        // SAFETY: guest lives through spawn. Only the forked child changes
        // its descriptors, using async-signal-safe kernel operations.
        unsafe {
            cmd.pre_exec(move || {
                // MCP servers get process groups of their own. The session
                // still tells that they belong to this worker. One pipe for
                // both streams keeps the order of what programs write.
                if libc::setsid() < 0 || libc::dup2(2, 1) < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                if libc::fcntl(fd, libc::F_SETFD, 0) < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                if let Some(fd) = info_fd
                    && libc::fcntl(fd, libc::F_SETFD, 0) < 0
                {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let mut child =
            crate::spawn_child(cmd).context("cannot start Python, check IRIPPYBOX_PYTHON")?;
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
            let open = |pid| Handle::of(pid).context("cannot watch Python, pidfd support needed");
            let python = Python {
                pid,
                handle: open(pid)?,
            };
            let output = NativeOutput::new(child.stderr.take().unwrap())?;
            Ok((python, open(started)?, output))
        });
        let (python, exit, output) = match parts {
            Ok(parts) => parts,
            Err(error) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(error);
            }
        };
        let output = Arc::new(Mutex::new(output));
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
            exit,
            python: Arc::new(python),
        })
    }

    /// Kill everything in the worker's session and reap the worker, once. A
    /// second signal could reach unrelated processes that reused the ID.
    fn kill(&mut self) {
        if self.reaped {
            return;
        }
        let session = self.child.id() as Pid;
        signal_group(self.child.id(), libc::SIGKILL);
        // Groups of their own, such as MCP servers, can fork until they end.
        for _ in 0..10 {
            let mut left = process::in_session(session);
            left.retain(|process| process.pid != session);
            if left.is_empty() {
                break;
            }
            for handle in left.into_iter().filter_map(Handle::open) {
                handle.signal(libc::SIGKILL);
                handle.wait(Some(Duration::from_millis(50)));
            }
        }
        let _ = self.child.wait();
        self.reaped = true;
    }

    /// Say how Python ended if it did so by itself.
    fn cause(&self) -> Option<String> {
        // The connection closes shortly before the process has ended.
        self.exit.wait(Some(Duration::from_millis(200)));
        let status = process::exit_status(self.child.id() as Pid, false).ok()??;
        // The sandbox passes a signal on as an exit code.
        let status = match status {
            129.. if crate::profile::name() == "restricted" => 128 - status,
            status => status,
        };
        Some(match -status {
            libc::SIGKILL => {
                "Python was killed (SIGKILL), possibly because memory ran out".to_owned()
            }
            libc::SIGSEGV => "Python crashed (SIGSEGV)".to_owned(),
            libc::SIGBUS => "Python crashed (SIGBUS)".to_owned(),
            libc::SIGILL => "Python crashed (SIGILL)".to_owned(),
            libc::SIGFPE => "Python crashed (SIGFPE)".to_owned(),
            libc::SIGABRT => "Python aborted (SIGABRT)".to_owned(),
            libc::SIGTERM => "Python was ended (SIGTERM)".to_owned(),
            libc::SIGXCPU => "Python used up its CPU time (SIGXCPU)".to_owned(),
            signal @ 1.. => format!("Python was ended by signal {signal}"),
            _ => format!("Python exited with code {status}"),
        })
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
        client: &UnixStream,
    ) -> Result<Value> {
        write_frame(self.io.get_mut(), request)?;
        loop {
            let message = read_frame(&mut self.io)?;
            let Some(rpc) = message.get("rpc") else {
                ensure!(message["ok"].is_boolean(), "invalid Python reply");
                return Ok(message);
            };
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

fn signal_group(pid: u32, signal: i32) {
    // SAFETY: only signal the group of our own unreaped child.
    unsafe {
        libc::kill(-(pid as libc::pid_t), signal);
    }
}

impl Drop for Worker {
    fn drop(&mut self) {
        self.kill();
    }
}

struct Execution {
    pid: u32,
    python: Arc<Python>,
    /// The start of the cell, before any process of its own.
    since: Moment,
    completion: Arc<UnixStream>,
    agent: Option<String>,
    armed: bool,
    can_wake: bool,
}

#[derive(Default)]
pub struct Kernel {
    worker: Mutex<Option<Worker>>,
    // Separate lock so interrupts do not wait behind the execution they target.
    executing: Mutex<Option<Execution>>,
    // Reset only by the owner of the worker slot before publishing its PID.
    interrupted: AtomicBool,
    closed: AtomicBool,
}

impl Kernel {
    /// End Python and the processes of its cells for good. This returns when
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
    fn arm(&self, client: &UnixStream, can_wake: bool) -> Result<bool> {
        let mut active = self.executing.lock().unwrap();
        let cell = active.as_mut().context("no active Python worker")?;
        if self.interrupted.load(Ordering::Acquire) || disconnected(client)? {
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
                "Python in this session is busy with a cell from {}. Wait for it, interrupt it or choose another session",
                owner.as_deref().unwrap_or("another client")
            ),
        ))
    }

    pub fn request(
        &self,
        req: &Value,
        jobs: &Jobs,
        client: &UnixStream,
        workspace: &Workspace,
    ) -> Result<Value> {
        let mut slot = self.vacant()?;
        ensure!(!disconnected(client)?, "client disconnected");
        ensure!(!self.closed.load(Ordering::Acquire), "session is stopping");
        if req["op"] == "reset" {
            slot.take();
            return Ok(json!({"ok":true,"text":"Python reset. Shell jobs and results retained."}));
        }
        if slot.is_none() {
            *slot = Some(Worker::spawn()?);
        }
        let worker = slot.as_mut().unwrap();
        let (done, wake) = UnixStream::pair()?;
        let wake = Arc::new(wake);
        let control = worker.io.get_ref().try_clone()?;
        self.interrupted.store(false, Ordering::Release);
        let (wake_ref, control_ref) = (&*wake, &control);
        let mut forced = false;
        let response = std::thread::scope(|scope| {
            // Only the owner of this worker slot may watch this socket. Join
            // the watcher before a subsequent cell can acquire the worker.
            *self.executing.lock().unwrap() = Some(Execution {
                pid: worker.child.id(),
                python: Arc::clone(&worker.python),
                since: Moment::now(),
                completion: Arc::clone(&wake),
                agent: req["agent"].as_str().map(str::to_owned),
                armed: false,
                can_wake: false,
            });
            let exit = worker.exit.as_raw_fd();
            let watcher =
                scope.spawn(move || self.watch_client(client, wake_ref, exit, control_ref, jobs));
            let response = worker.exchange(req, jobs, self, workspace, client);
            *self.executing.lock().unwrap() = None;
            drop(done);
            // Even a buffered success cannot make a forcibly killed worker reusable.
            forced = watcher.join().unwrap_or(true);
            ensure!(!forced, "abandoned cell did not stop after interrupt");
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
            let mut message = format!(
                "Python worker disconnected ({error:#}). Live state lost, next call starts fresh. No code was replayed"
            );
            if let Some(cause) = cause {
                message = format!("{cause}. {message}");
            }
            if !output.is_empty() {
                message.push_str("\nLast output of Python and its subprocesses:\n");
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
                let gap = if text.is_empty() || text.ends_with('\n') {
                    ""
                } else {
                    "\n"
                };
                reply["text"] = json!(format!(
                    "{text}{gap}[Output of subprocesses and native code]\n{native}"
                ));
                if missing {
                    reply["truncated"] = json!(true);
                }
            }
        }
        Ok(reply)
    }

    fn watch_client(
        &self,
        client: &UnixStream,
        wake: &UnixStream,
        exit: RawFd,
        control: &UnixStream,
        jobs: &Jobs,
    ) -> bool {
        let exit = libc::pollfd {
            fd: exit,
            events: libc::POLLIN,
            revents: 0,
        };
        // A forked child can keep the other end of the control socket open
        // after Python has ended. Close this end, which still leaves a reply
        // that already arrived to be read.
        let ended = |exit: &libc::pollfd| {
            if exit.revents != 0 {
                let _ = control.shutdown(Shutdown::Both);
            }
            exit.revents != 0
        };
        let mut sockets = [watch_fd(client), watch_fd(wake), exit];
        if !matches!(poll_hangup(&mut sockets, -1), Ok(true))
            || sockets[1].revents != 0
            || ended(&sockets[2])
        {
            return false;
        }
        // A CLI exit, SDK timeout or cancelled MCP call closes the write
        // half of exactly one socket. Allow Python to unwind first.
        let deadline = Instant::now() + Duration::from_secs(1);
        if !self.interrupt(false, jobs) {
            return false;
        }
        let mut done = [watch_fd(wake), exit];
        let remaining = deadline.saturating_duration_since(Instant::now());
        if !matches!(
            poll_hangup(&mut done, remaining.as_millis() as i32),
            Ok(false)
        ) {
            ended(&done[1]);
            return false;
        }
        if self.interrupt(true, jobs) {
            let _ = control.shutdown(Shutdown::Both);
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
        if force {
            signal_group(cell.pid, libc::SIGKILL);
        } else if cell.armed {
            // While os.system waits, Python ignores SIGINT and would go on
            // with the cell. The worker answers this other signal afterwards.
            let signal = if cell.can_wake && ignores_interrupts(cell.python.pid) {
                DEFERRED_INTERRUPT
            } else {
                libc::SIGINT
            };
            cell.python.handle.signal(signal);
            // Supervised shell jobs are cancelled separately, and MCP servers
            // have process groups of their own.
            end_children(cell.python.pid, cell.since);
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
        if matches!(poll_hangup(&mut [watch_fd(&completion)], 250), Ok(false)) {
            let active = self.executing.lock().unwrap();
            // A manual interrupt can outlive its cell. A later request can
            // reuse the same PID, but has its own completion socket.
            if let Some(cell) = active.as_ref()
                && Arc::ptr_eq(&completion, &cell.completion)
            {
                cell.python.handle.signal(libc::SIGURG);
            }
        }
        true
    }
}

fn ignores_interrupts(pid: Pid) -> bool {
    let status = std::fs::read_to_string(format!("/proc/{pid}/status")).unwrap_or_default();
    status
        .lines()
        .find_map(|line| line.strip_prefix("SigIgn:"))
        .and_then(|mask| u64::from_str_radix(mask.trim(), 16).ok())
        .is_some_and(|mask| mask & (1 << (libc::SIGINT - 1)) != 0)
}

/// End the processes that a cell started, as Ctrl-C does in a terminal, and
/// insist if they do not follow. Those of earlier cells and those that left
/// the process group keep running. The caller holds the executing lock, which
/// keeps the group ID from being reused.
fn end_children(python: Pid, since: Moment) {
    let mut children: Vec<_> = process::in_group(python)
        .into_iter()
        .filter(|process| process.pid != python && since.is_before(process))
        .filter_map(Handle::open)
        .collect();
    for child in &children {
        child.signal(libc::SIGINT);
    }
    if children.is_empty() {
        return;
    }
    std::thread::spawn(move || {
        for (signal, delay) in [(libc::SIGTERM, 250), (libc::SIGKILL, 500)] {
            let end = Instant::now() + Duration::from_millis(delay);
            children
                .retain(|child| !child.wait(Some(end.saturating_duration_since(Instant::now()))));
            for child in &children {
                child.signal(signal);
            }
        }
    });
}

#[test]
fn native_output_keeps_its_start_and_end() {
    use std::io::Write;
    let mut child = Command::new("sh")
        .args(["-c", "printf 'one\\n'; cat >&2"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut output = NativeOutput::new(child.stderr.take().unwrap()).unwrap();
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

fn watch_fd(stream: &UnixStream) -> libc::pollfd {
    libc::pollfd {
        fd: stream.as_raw_fd(),
        events: libc::POLLRDHUP,
        revents: 0,
    }
}

/// Whether the client has closed its connection or given up its request.
pub fn disconnected(client: &UnixStream) -> std::io::Result<bool> {
    poll_hangup(&mut [watch_fd(client)], 0)
}

fn poll_hangup(fds: &mut [libc::pollfd], timeout_ms: i32) -> std::io::Result<bool> {
    loop {
        // SAFETY: each pollfd refers to a live stream in the caller's scope.
        let n = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, timeout_ms) };
        if n >= 0 {
            return Ok(n > 0);
        }
        let error = std::io::Error::last_os_error();
        if error.kind() != std::io::ErrorKind::Interrupted {
            return Err(error);
        }
    }
}
