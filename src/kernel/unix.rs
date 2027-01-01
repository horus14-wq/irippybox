//! How Linux and macOS start, read and interrupt the worker.
use super::WorkerProcess;
use crate::ipc::{self, Stream};
use crate::process::{self, Handle};
use std::fs::File;
use std::io::{self, Read};
use std::os::fd::{AsRawFd, OwnedFd};
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Child, ChildStderr, Command, Stdio};
use std::time::{Duration, Instant};

/// The Python that is used unless the user names one.
pub fn python() -> &'static Path {
    Path::new("python3")
}

/// The end of a pipe that reads what it holds now, and never waits for more.
pub struct Pipe(File);

impl Pipe {
    pub fn new(pipe: ChildStderr) -> io::Result<Self> {
        let pipe = File::from(OwnedFd::from(pipe));
        // SAFETY: the pipe is open, and only its status flags change.
        if unsafe { libc::fcntl(pipe.as_raw_fd(), libc::F_SETFL, libc::O_NONBLOCK) } < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self(pipe))
    }

    /// Without data this fails with `WouldBlock`. At the end it returns 0.
    pub fn read(&self, buffer: &mut [u8]) -> io::Result<usize> {
        (&self.0).read(buffer)
    }

    /// Wait for data or the end. This returns false if it cannot wait.
    pub fn wait(&self) -> bool {
        ipc::poll(&mut [ipc::readable(&self.0)], None).is_ok()
    }
}

/// Signals need no preparation in the worker.
pub struct Alarm;

impl Alarm {
    pub fn interrupt(&self, worker: &WorkerProcess, can_wake: bool) {
        // While os.system waits, Python ignores SIGINT and would go on with
        // the cell. The worker answers this other signal afterwards.
        let signal = if can_wake && process::ignores_interrupts(worker.pid) {
            process::DEFERRED_INTERRUPT
        } else {
            libc::SIGINT
        };
        worker.handle.signal(signal);
    }

    /// Wake a native call once, so that Python notices the interrupt.
    pub fn nudge(&self, worker: &WorkerProcess) {
        worker.handle.signal(libc::SIGURG);
    }
}

pub type Control = Stream;

/// Start the worker with its end of the control socket. A sandbox reports the
/// ID of Python through the other socket.
pub fn start(
    mut command: Command,
    info: Option<&Stream>,
    _named_pipe: bool,
) -> io::Result<(Child, Pipe, Alarm, Control)> {
    let (server, guest) = ipc::pair()?;
    let fd = guest.as_raw_fd();
    let info = info.map(AsRawFd::as_raw_fd);
    command
        .env("IRIPPYBOX_FD", fd.to_string())
        .stdout(Stdio::null())
        .stderr(Stdio::piped());
    // SAFETY: both sockets stay open until spawn. Only the forked child
    // changes its descriptors, using async-signal-safe kernel operations.
    unsafe {
        command.pre_exec(move || {
            // MCP servers get process groups of their own. The session still
            // tells that they belong to this worker. One pipe for both streams
            // keeps the order of what programs write.
            if libc::setsid() < 0 || libc::dup2(2, 1) < 0 {
                return Err(io::Error::last_os_error());
            }
            for fd in [Some(fd), info].into_iter().flatten() {
                if libc::fcntl(fd, libc::F_SETFD, 0) < 0 {
                    return Err(io::Error::last_os_error());
                }
            }
            Ok(())
        });
    }
    let mut child = crate::spawn_child(command)?;
    let output = child.stderr.take().ok_or(io::ErrorKind::BrokenPipe);
    match output.map_err(io::Error::from).and_then(Pipe::new) {
        Ok(output) => Ok((child, output, Alarm, server)),
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            Err(error)
        }
    }
}

/// Say how a process ended that did so by itself.
pub fn ending(status: i32) -> String {
    match -status {
        libc::SIGKILL => "Python was killed (SIGKILL), possibly because memory ran out".to_owned(),
        libc::SIGSEGV => "Python crashed (SIGSEGV)".to_owned(),
        libc::SIGBUS => "Python crashed (SIGBUS)".to_owned(),
        libc::SIGILL => "Python crashed (SIGILL)".to_owned(),
        libc::SIGFPE => "Python crashed (SIGFPE)".to_owned(),
        libc::SIGABRT => "Python aborted (SIGABRT)".to_owned(),
        libc::SIGTERM => "Python was ended (SIGTERM)".to_owned(),
        libc::SIGXCPU => "Python used up its CPU time (SIGXCPU)".to_owned(),
        signal @ 1.. => format!("Python was ended by signal {signal}"),
        _ => format!("Python exited with code {status}"),
    }
}

/// End processes as Ctrl-C does in a terminal, and insist if they do not
/// follow.
pub fn end(mut processes: Vec<Handle>) {
    for process in &processes {
        process.signal(libc::SIGINT);
    }
    std::thread::spawn(move || {
        for (signal, delay) in [(libc::SIGTERM, 250), (libc::SIGKILL, 500)] {
            let end = Instant::now() + Duration::from_millis(delay);
            processes.retain(|process| {
                !process.wait(Some(end.saturating_duration_since(Instant::now())))
            });
            for process in &processes {
                process.signal(signal);
            }
        }
    });
}
