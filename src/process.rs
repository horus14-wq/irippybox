//! Find and signal processes without ever hitting a reused process ID.
#[cfg(target_os = "linux")]
#[path = "process/linux.rs"]
mod system;
#[cfg(target_os = "macos")]
#[path = "process/macos.rs"]
mod system;

#[cfg(target_os = "macos")]
pub use system::guard;
pub use system::{
    DEFERRED_INTERRUPT, Handle, Moment, Process, detach, environment, executable, folder,
    ignores_interrupts, image, look_up, program_name, tie,
};

use std::ffi::OsStr;
use std::io;
use std::process::Command;
use std::time::Duration;

pub type Pid = libc::pid_t;

/// The shell for commands that are given as text.
pub const SHELL: &str = "/bin/sh";

pub fn shell(script: &OsStr) -> Command {
    let mut command = Command::new(SHELL);
    // The separator stops the shell reading a leading hyphen as its own options.
    command.arg("-c").arg("--").arg(script);
    command
}

impl Handle {
    /// Wait for the process to exit. Without a limit this waits forever.
    pub fn wait(&self, limit: Option<Duration>) -> bool {
        crate::ipc::poll(&mut [crate::ipc::readable(self)], limit).unwrap_or(false)
    }
}

/// The processes of a group that still run.
pub fn in_group(group: Pid) -> Vec<Process> {
    // SAFETY: getpgid only takes a process ID. It fails for one that is gone.
    system::matching(|pid| unsafe { libc::getpgid(pid) } == group)
}

/// The processes of a session that still run, whatever group they are in.
pub fn in_session(session: Pid) -> Vec<Process> {
    // SAFETY: getsid only takes a process ID. It fails for one that is gone.
    system::matching(|pid| unsafe { libc::getsid(pid) } == session)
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

#[test]
fn a_moment_separates_processes_of_the_same_tick() {
    let start = || {
        std::process::Command::new("sleep")
            .arg("30")
            .spawn()
            .unwrap()
    };
    for _ in 0..20 {
        let mut earlier = start();
        let moment = Moment::now();
        let mut later = start();
        let seen = [&earlier, &later].map(|child| look_up(child.id() as Pid).unwrap());
        for child in [&mut earlier, &mut later] {
            child.kill().unwrap();
            child.wait().unwrap();
        }
        assert!(!moment.is_before(&seen[0]));
        assert!(moment.is_before(&seen[1]));
    }
}

#[cfg(test)]
#[track_caller]
pub fn until(mut done: impl FnMut() -> bool) {
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    while !done() {
        assert!(
            std::time::Instant::now() < deadline,
            "this did not happen in time"
        );
        std::thread::sleep(Duration::from_millis(5));
    }
}

#[test]
fn a_handle_refers_to_one_process() {
    use std::os::unix::process::CommandExt;
    let mut child = std::process::Command::new("sleep")
        .arg("30")
        .process_group(0)
        .spawn()
        .unwrap();
    let pid = child.id() as Pid;
    let found = in_group(pid);
    assert_eq!(found.len(), 1);
    assert!(!Moment::now().is_before(&found[0]));
    assert_eq!(exit_status(pid, false).unwrap(), None);
    let stale = Process {
        started: found[0].started + 1,
        ..found[0]
    };
    assert!(Handle::open(stale).is_none());
    let handle = Handle::open(found[0]).unwrap();
    assert!(!handle.wait(Some(Duration::ZERO)));
    handle.signal(libc::SIGTERM);
    assert!(handle.wait(Some(Duration::from_secs(5))));
    assert_eq!(exit_status(pid, true).unwrap(), Some(-libc::SIGTERM));
    assert!(in_group(pid).is_empty());
    child.wait().unwrap();
}

#[test]
fn a_process_shows_its_program_folder_and_first_variables() {
    let own = std::process::id() as Pid;
    let here = std::env::current_dir().unwrap();
    let identity = crate::files::identity(&here);
    assert_eq!(folder(own), Some((here, identity)));
    let mut child = std::process::Command::new("sleep")
        .arg("30")
        .env("IRIPPYBOX_TEST_MARK", "seen")
        .spawn()
        .unwrap();
    let pid = child.id() as Pid;
    let mark = b"IRIPPYBOX_TEST_MARK=seen";
    // The child can still be on its way from this program to the other.
    until(|| program_name(pid) == "sleep");
    until(|| {
        environment(pid)
            .split(|byte| *byte == 0)
            .any(|entry| entry == mark)
    });
    child.kill().unwrap();
    child.wait().unwrap();
    assert!(program_name(pid).is_empty() && environment(pid).is_empty());
}
