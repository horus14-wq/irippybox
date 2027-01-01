//! Process groups, sessions and signals as Linux and macOS share them.
use super::Pid;
use super::system::{self, Handle, Process};
use std::ffi::OsStr;
use std::io;
use std::os::unix::process::{CommandExt, ExitStatusExt};
use std::path::Path;
use std::process::{Child, Command, ExitStatus};
use std::time::{Duration, Instant};

/// The shell for commands that are given as text.
pub fn interpreter() -> &'static Path {
    Path::new("/bin/sh")
}

pub fn shell(script: &OsStr) -> io::Result<Command> {
    let mut command = Command::new(interpreter());
    // The separator stops the shell reading a leading hyphen as its own options.
    command.arg("-c").arg("--").arg(script);
    Ok(command)
}

impl Handle {
    /// Wait for the process to exit. Without a limit this waits forever.
    pub fn wait(&self, limit: Option<Duration>) -> bool {
        crate::ipc::poll(&mut [crate::ipc::readable(self)], limit).unwrap_or(false)
    }
}

/// Start a child that dies with this process. Call this only on the thread
/// that `spawn_child` keeps for it.
pub fn start(mut command: Command) -> io::Result<Child> {
    system::tie(&mut command)?;
    command.spawn()
}

/// Start a child that outlives this process.
pub fn start_detached(mut command: Command) -> io::Result<Child> {
    system::detach(&mut command);
    command.spawn()
}

/// What a user of a new session has to know about this system: nothing here.
pub fn remarks() -> Option<String> {
    None
}

/// Let a child lead a group, which `in_group` and `kill_group` find by its ID.
pub fn lead_group(command: &mut Command) {
    command.process_group(0);
}

/// The processes of a group that still run.
pub fn in_group(group: Pid) -> Vec<Process> {
    // SAFETY: getpgid only takes a process ID. It fails for one that is gone.
    system::matching(|pid| unsafe { libc::getpgid(pid) } == group)
}

/// The processes of a session that still run, whatever group they are in.
pub(super) fn in_session(session: Pid) -> Vec<Process> {
    // SAFETY: getsid only takes a process ID. It fails for one that is gone.
    system::matching(|pid| unsafe { libc::getsid(pid) } == session)
}

/// A pseudoterminal starts a separate session. Find it while its parent
/// still belongs to our worker. The terminal leader is not our child and
/// can be reaped at any time, so never signal its numeric group ID.
pub fn kill_child_sessions(worker: Pid) {
    let belongs = |pid| {
        // SAFETY: getsid only queries the session of an existing PID.
        let session = |pid| unsafe { libc::getsid(pid) };
        session(pid) == pid
            && system::parent_of(pid).is_some_and(|parent| parent > 0 && session(parent) == worker)
    };
    for leader in system::matching(belongs) {
        let handles: Vec<_> = in_session(leader.pid)
            .into_iter()
            .filter_map(Handle::open)
            .collect();
        if system::look_up(leader.pid) != Some(leader) || !belongs(leader.pid) {
            continue;
        }
        for handle in &handles {
            handle.signal(libc::SIGKILL);
        }
        let end = Instant::now() + Duration::from_millis(250);
        for handle in handles {
            handle.wait(Some(end.saturating_duration_since(Instant::now())));
        }
    }
}

/// Kill all processes of a group. The caller has not reaped its leader yet,
/// which keeps the ID from being reused.
pub fn kill_group(group: Pid) -> io::Result<()> {
    // SAFETY: kill has no memory preconditions.
    if unsafe { libc::kill(-group, libc::SIGKILL) } == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

/// Kill a session with all its groups. As in `kill_group`, its leader must
/// not have been reaped yet.
pub fn kill_session(session: Pid) {
    let _ = kill_group(session);
    // Groups of their own, such as MCP servers, can fork until they end.
    for _ in 0..10 {
        let mut left = in_session(session);
        left.retain(|process| process.pid != session);
        if left.is_empty() {
            break;
        }
        for handle in left.into_iter().filter_map(Handle::open) {
            handle.signal(libc::SIGKILL);
            handle.wait(Some(Duration::from_millis(50)));
        }
    }
}

/// Let what is left of a group outlive this process, as it does here anyway.
pub fn let_go(_group: Pid) {}

/// The process that started this one.
pub fn parent() -> Pid {
    // SAFETY: getppid has no preconditions.
    unsafe { libc::getppid() }
}

/// Undo ignored and blocked signals, which programs inherit from whoever
/// started them. Otherwise no job or cell could be interrupted. Call this
/// before the first thread starts.
pub fn restore_signals() {
    // SAFETY: the structures are plain data for which zero is valid, and all
    // calls get live pointers. No other thread runs yet.
    unsafe {
        // Rust itself ignores SIGPIPE and restores it in each child.
        for signal in (1..=64).filter(|signal| *signal != libc::SIGPIPE) {
            let mut action: libc::sigaction = std::mem::zeroed();
            if libc::sigaction(signal, std::ptr::null(), &raw mut action) == 0
                && action.sa_sigaction == libc::SIG_IGN
            {
                libc::signal(signal, libc::SIG_DFL);
            }
        }
        let mut none: libc::sigset_t = std::mem::zeroed();
        libc::sigemptyset(&raw mut none);
        libc::sigprocmask(libc::SIG_SETMASK, &raw const none, std::ptr::null_mut());
    }
}

/// How a child ended: its exit code, or the signal as a negative number.
/// The child stays unreaped, so that its ID and group cannot be reused yet.
/// Without `block`, `None` means that it still runs.
pub fn exit_status(pid: Pid, block: bool) -> io::Result<Option<i32>> {
    loop {
        // SAFETY: siginfo_t is plain data for which zero is valid. waitid
        // receives writable storage and fills it for an exited child.
        unsafe {
            let mut info: libc::siginfo_t = std::mem::zeroed();
            let wait = if block { 0 } else { libc::WNOHANG };
            let result = libc::waitid(
                libc::P_PID,
                pid as libc::id_t,
                &raw mut info,
                libc::WEXITED | libc::WNOWAIT | wait,
            );
            if result == 0 {
                if info.si_pid() == 0 {
                    return Ok(None);
                }
                let status = info.si_status();
                return Ok(Some(if info.si_code == libc::CLD_EXITED {
                    status
                } else {
                    -status
                }));
            }
        }
        let error = io::Error::last_os_error();
        if error.kind() != io::ErrorKind::Interrupted {
            return Err(error);
        }
    }
}

/// The same number for a child that has been reaped.
pub fn outcome(status: ExitStatus) -> Option<i32> {
    status
        .code()
        .or_else(|| status.signal().map(|signal| -signal))
}
