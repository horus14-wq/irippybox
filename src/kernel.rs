//! One ordered Python interpreter per session. The control socket is separate
//! from all three standard streams, including output from native extensions.
use crate::jobs::Jobs;
use crate::workspace::Workspace;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::collections::VecDeque;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::Shutdown;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::process::{Child, ChildStderr, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, mpsc};
use std::thread::JoinHandle;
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

/// Keep the end of the worker's native stderr. It is the only explanation
/// available when the interpreter cannot start or dies.
fn collect_stderr(mut pipe: ChildStderr, tail: &Mutex<VecDeque<u8>>) {
    let mut buf = [0; 4096];
    loop {
        match pipe.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                let mut tail = tail.lock().unwrap();
                tail.extend(&buf[..n]);
                let excess = tail.len().saturating_sub(STDERR_TAIL);
                tail.drain(..excess);
            }
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
}

struct Worker {
    child: Child,
    io: BufReader<UnixStream>,
    reaped: bool,
    stderr: Arc<Mutex<VecDeque<u8>>>,
    stderr_closed: mpsc::Receiver<()>,
    stderr_reader: Option<JoinHandle<()>>,
    signal_fd: Option<OwnedFd>,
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
            .stderr(Stdio::piped())
            .process_group(0);
        // SAFETY: guest lives through spawn. Only the forked child changes
        // this descriptor's flags, using async-signal-safe kernel operations.
        unsafe {
            cmd.pre_exec(move || {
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
        let signal_fd = if let Some((reader, writer)) = info {
            drop(writer);
            let info = (|| -> Result<OwnedFd> {
                reader.set_read_timeout(Some(Duration::from_secs(5)))?;
                let mut bytes = Vec::new();
                BufReader::new(reader)
                    .take(64 * 1024)
                    .read_until(b'}', &mut bytes)?;
                let metadata: Value =
                    serde_json::from_slice(&bytes).context("read restricted worker identity")?;
                let pid = metadata["child-pid"]
                    .as_i64()
                    .filter(|pid| *pid > 0 && *pid <= i32::MAX as i64)
                    .context("invalid restricted worker identity")?;
                // SAFETY: pidfd_open takes a PID and flags only; a successful return is a new owned fd.
                let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid as libc::pid_t, 0) };
                if fd < 0 {
                    return Err(std::io::Error::last_os_error())
                        .context("restricted mode requires pidfd support");
                }
                Ok(unsafe { OwnedFd::from_raw_fd(fd as RawFd) })
            })();
            match info {
                Ok(fd) => Some(fd),
                Err(error) => {
                    let _ = child.kill();
                    let _ = child.wait();
                    return Err(error);
                }
            }
        } else {
            None
        };
        let pipe = child.stderr.take().unwrap();
        let stderr = Arc::new(Mutex::new(VecDeque::new()));
        let (closed, stderr_closed) = mpsc::channel();
        let tail = Arc::clone(&stderr);
        // The reader ends when every holder of the pipe has exited.
        let stderr_reader = std::thread::spawn(move || {
            collect_stderr(pipe, &tail);
            drop(closed);
        });
        Ok(Self {
            child,
            io: BufReader::new(server),
            reaped: false,
            stderr,
            stderr_closed,
            stderr_reader: Some(stderr_reader),
            signal_fd,
        })
    }

    /// Kill the worker's process group and reap the worker, once. A second
    /// signal could reach an unrelated group that reused the ID.
    fn kill(&mut self) {
        if !self.reaped {
            signal_group(self.child.id(), libc::SIGKILL);
            let _ = self.child.wait();
            self.reaped = true;
        }
    }

    /// Stop a worker whose exchange failed and return the end of its stderr.
    fn post_mortem(&mut self) -> String {
        self.kill();
        // A descendant outside the process group can hold the pipe open, so
        // wait for the reader only briefly and leave it detached if it is busy.
        let closed = self.stderr_closed.recv_timeout(Duration::from_millis(200));
        if closed == Err(mpsc::RecvTimeoutError::Disconnected)
            && let Some(reader) = self.stderr_reader.take()
        {
            let _ = reader.join();
        }
        let tail = self.stderr.lock().unwrap();
        let bytes: Vec<u8> = tail.iter().copied().collect();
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
    signal_fd: Option<RawFd>,
    completion: Arc<UnixStream>,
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
}

impl Kernel {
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

    pub fn request(
        &self,
        req: &Value,
        jobs: &Jobs,
        client: &UnixStream,
        workspace: &Workspace,
    ) -> Result<Value> {
        let mut slot = self.worker.try_lock().map_err(|_| {
            crate::session::refuse(
                "busy",
                "Python is busy in another client. Interrupt it or choose another session",
            )
        })?;
        ensure!(!disconnected(client)?, "client disconnected");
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
        let response = std::thread::scope(|scope| {
            // Only the owner of this worker slot may watch this socket. Join
            // the watcher before a subsequent cell can acquire the worker.
            *self.executing.lock().unwrap() = Some(Execution {
                pid: worker.child.id(),
                signal_fd: worker.signal_fd.as_ref().map(AsRawFd::as_raw_fd),
                completion: Arc::clone(&wake),
                armed: false,
                can_wake: false,
            });
            let watcher = scope.spawn(|| self.watch_client(client, &wake, &control, jobs));
            let response = worker.exchange(req, jobs, self, workspace, client);
            *self.executing.lock().unwrap() = None;
            drop(done);
            // Even a buffered success cannot make a forcibly killed worker reusable.
            ensure!(
                !watcher.join().unwrap_or(true),
                "abandoned cell did not stop after interrupt"
            );
            response
        });
        response.map_err(|error| {
            let stderr = slot
                .take()
                .map(|mut worker| worker.post_mortem())
                .unwrap_or_default();
            let mut message = format!(
                "Python worker disconnected ({error:#}). Live state lost, next call starts fresh. No code was replayed"
            );
            if !stderr.is_empty() {
                message.push_str("\nPython stderr:\n");
                message.push_str(&stderr);
            }
            crate::session::refuse("worker_lost", message)
        })
    }

    fn watch_client(
        &self,
        client: &UnixStream,
        wake: &UnixStream,
        control: &UnixStream,
        jobs: &Jobs,
    ) -> bool {
        let mut sockets = [watch_fd(client), watch_fd(wake)];
        if !matches!(poll_hangup(&mut sockets, -1), Ok(true)) || sockets[1].revents != 0 {
            return false;
        }
        // A CLI exit, SDK timeout or cancelled MCP call closes the write
        // half of exactly one socket. Allow Python to unwind first.
        let deadline = Instant::now() + Duration::from_secs(1);
        if !self.interrupt(false, jobs) {
            return false;
        }
        let mut done = [watch_fd(wake)];
        let remaining = deadline.saturating_duration_since(Instant::now());
        if !matches!(
            poll_hangup(&mut done, remaining.as_millis() as i32),
            Ok(false)
        ) {
            return false;
        }
        if self.interrupt(true, jobs) {
            let _ = control.shutdown(Shutdown::Both);
            return true;
        }
        false
    }

    pub fn interrupt(&self, force: bool, jobs: &Jobs) -> bool {
        let active = self.executing.lock().unwrap();
        let Some(cell) = active.as_ref() else {
            return false;
        };
        self.interrupted.store(true, Ordering::Release);
        if force {
            signal_group(cell.pid, libc::SIGKILL);
        } else if cell.armed {
            // Helpers such as mairc have their own signal handlers. Only
            // interrupt Python. Supervised shell jobs are cancelled separately.
            signal_python(cell.pid, cell.signal_fd, libc::SIGINT);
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
                signal_python(cell.pid, cell.signal_fd, libc::SIGURG);
            }
        }
        true
    }
}

// Signal only Python, using the child pidfd inside the restricted profile.
// Callers hold the executing lock, which pins the worker and its descriptor.
fn signal_python(pid: u32, signal_fd: Option<RawFd>, signal: libc::c_int) {
    if let Some(fd) = signal_fd {
        // SAFETY: the worker owns the pidfd and the kernel supplies the siginfo.
        unsafe {
            libc::syscall(
                libc::SYS_pidfd_send_signal,
                fd,
                signal,
                std::ptr::null::<libc::siginfo_t>(),
                0,
            )
        };
    } else {
        // SAFETY: the executing lock protects the unreaped child's PID.
        unsafe { libc::kill(pid as libc::pid_t, signal) };
    }
}

fn watch_fd(stream: &UnixStream) -> libc::pollfd {
    libc::pollfd {
        fd: stream.as_raw_fd(),
        events: libc::POLLRDHUP,
        revents: 0,
    }
}

fn disconnected(client: &UnixStream) -> std::io::Result<bool> {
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
