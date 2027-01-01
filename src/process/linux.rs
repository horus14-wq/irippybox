//! Linux names a process by its ID and start time, and refers to it by pidfd.
use super::Pid;
use std::fs;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;

/// A real-time signal that python/worker.py answers with an interrupt.
pub const DEFERRED_INTERRUPT: libc::c_int = 42;

/// A process that has not exited, as /proc described it at one moment.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Process {
    pub pid: Pid,
    /// Clock ticks since boot. Together with the ID it names one process.
    pub started: u64,
}

fn parse_stat(pid: Pid, stat: &[u8]) -> Option<Process> {
    let stat = String::from_utf8_lossy(stat);
    // A program name can contain spaces and parentheses.
    let (_, fields) = stat.rsplit_once(')')?;
    let fields: Vec<_> = fields.split_whitespace().collect();
    // Threads can outlive the first one, which then looks like a zombie.
    let threads: i64 = fields.get(17)?.parse().ok()?;
    if matches!(*fields.first()?, "Z" | "X" | "x") && threads <= 1 {
        return None;
    }
    Some(Process {
        pid,
        started: fields.get(19)?.parse().ok()?,
    })
}

pub fn look_up(pid: Pid) -> Option<Process> {
    parse_stat(pid, &fs::read(format!("/proc/{pid}/stat")).ok()?)
}

pub(super) fn parent_of(pid: Pid) -> Option<Pid> {
    let stat = fs::read(format!("/proc/{pid}/stat")).ok()?;
    let stat = String::from_utf8_lossy(&stat);
    let (_, fields) = stat.rsplit_once(')')?;
    fields.split_whitespace().nth(1)?.parse().ok()
}

pub(super) fn matching(selected: impl Fn(Pid) -> bool) -> Vec<Process> {
    let Ok(entries) = fs::read_dir("/proc") else {
        return Vec::new();
    };
    entries
        .filter_map(|entry| entry.ok()?.file_name().to_str()?.parse().ok())
        .filter(|pid| selected(*pid))
        .filter_map(look_up)
        .collect()
}

/// The short name of the program that a process runs, or nothing.
pub fn program_name(pid: Pid) -> String {
    fs::read(format!("/proc/{pid}/comm"))
        .map(|name| String::from_utf8_lossy(&name).trim_end().to_owned())
        .unwrap_or_default()
}

/// The variables a process started with, each ended by a zero byte.
pub fn environment(pid: Pid) -> Vec<u8> {
    fs::read(format!("/proc/{pid}/environ")).unwrap_or_default()
}

/// The folder a process works in and its identity, unless it was removed.
/// This follows a rename. A removed folder keeps its last path with a remark.
pub fn folder(pid: Pid) -> Option<(PathBuf, Option<String>)> {
    let link = PathBuf::from(format!("/proc/{pid}/cwd"));
    let folder = fs::read_link(&link).ok()?;
    let identity = crate::files::identity(&link)
        .filter(|_| !folder.as_os_str().as_bytes().ends_with(b" (deleted)"));
    Some((folder, identity))
}

/// Where the program file of this process is, with all links followed.
pub fn executable() -> io::Result<PathBuf> {
    std::env::current_exe()
}

/// The running image of this program, also after an upgrade replaced its file.
pub fn image() -> &'static Path {
    Path::new("/proc/self/exe")
}

/// Whether a process ignores SIGINT now.
pub fn ignores_interrupts(pid: Pid) -> bool {
    let status = fs::read_to_string(format!("/proc/{pid}/status")).unwrap_or_default();
    status
        .lines()
        .find_map(|line| line.strip_prefix("SigIgn:"))
        .and_then(|mask| u64::from_str_radix(mask.trim(), 16).ok())
        .is_some_and(|mask| mask & (1 << (libc::SIGINT - 1)) != 0)
}

/// Let the child die with this process. The kernel ties it to the thread that
/// starts it, so that thread has to last as long as the process.
pub fn tie(command: &mut Command) -> io::Result<()> {
    let parent = std::process::id() as Pid;
    // SAFETY: only async-signal-safe system calls in the forked child.
    unsafe {
        command.pre_exec(move || {
            if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL) != 0 {
                return Err(io::Error::last_os_error());
            }
            if libc::getppid() != parent {
                return Err(io::Error::from_raw_os_error(libc::ESRCH));
            }
            Ok(())
        });
    }
    Ok(())
}

/// Let the child outlive its caller, in a session of its own and without the
/// locks and pipes that the caller passed on by accident.
pub fn detach(command: &mut Command) {
    // SAFETY: these calls are async-signal-safe and run only in the child.
    unsafe {
        command.pre_exec(|| {
            if libc::setsid() < 0 {
                return Err(io::Error::last_os_error());
            }
            // The libc crate has no close_range function for musl.
            let (first, last, flags) = (3, libc::c_uint::MAX, libc::CLOSE_RANGE_CLOEXEC);
            if libc::syscall(libc::SYS_close_range, first as libc::c_uint, last, flags) != 0 {
                let limit = libc::sysconf(libc::_SC_OPEN_MAX).clamp(256, 65536);
                for fd in 3..limit as i32 {
                    libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC);
                }
            }
            Ok(())
        });
    }
}

/// Tells the processes from before and after it apart. The clock of
/// `Process::started` is too coarse for that alone: a tick takes 10 ms.
#[derive(Clone, Copy, Debug)]
pub struct Moment {
    tick: u64,
    /// The newest process ID. Linux hands them out in ascending order.
    newest: Pid,
}

impl Moment {
    pub fn now() -> Self {
        let mut time = libc::timespec {
            tv_sec: 0,
            tv_nsec: 0,
        };
        // SAFETY: time is writable, and sysconf has no preconditions.
        let ticks = unsafe {
            libc::clock_gettime(libc::CLOCK_BOOTTIME, &raw mut time);
            libc::sysconf(libc::_SC_CLK_TCK)
        };
        let ticks = u64::try_from(ticks).unwrap_or(100);
        Self {
            tick: time.tv_sec as u64 * ticks + time.tv_nsec as u64 * ticks / 1_000_000_000,
            newest: fs::read_to_string("/proc/loadavg")
                .ok()
                .and_then(|text| text.split_whitespace().last()?.parse().ok())
                .unwrap_or(0),
        }
    }

    pub fn is_before(&self, process: &Process) -> bool {
        process.started > self.tick || process.started == self.tick && process.pid > self.newest
    }
}

/// A lasting reference to one process. A later process that gets the same ID
/// is never signalled through it.
#[derive(Debug)]
pub struct Handle(OwnedFd);

impl Handle {
    pub fn open(process: Process) -> Option<Self> {
        let handle = Self::of(process.pid).ok()?;
        // The ID can have changed hands before the handle was opened.
        (look_up(process.pid)? == process).then_some(handle)
    }

    /// Refer to whatever process has this ID now, such as an unreaped child.
    pub fn of(pid: Pid) -> io::Result<Self> {
        // SAFETY: the call takes two integers and returns a new descriptor,
        // which nothing else owns yet.
        unsafe {
            let fd = libc::syscall(libc::SYS_pidfd_open, pid, 0);
            if fd < 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(Self(OwnedFd::from_raw_fd(fd as i32)))
        }
    }

    pub fn signal(&self, signal: libc::c_int) {
        // SAFETY: the descriptor is live and a null siginfo is allowed.
        unsafe {
            libc::syscall(
                libc::SYS_pidfd_send_signal,
                self.0.as_raw_fd(),
                signal,
                std::ptr::null::<libc::siginfo_t>(),
                0,
            );
        }
    }
}

/// Readable once the process has exited.
impl AsRawFd for Handle {
    fn as_raw_fd(&self) -> i32 {
        self.0.as_raw_fd()
    }
}

#[test]
fn stat_fields_survive_odd_names_and_skip_the_dead() {
    let fields = |state: &str, threads: u8| {
        format!("7 (a) (b c) {state} 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 {threads} 18 4242 99")
    };
    let alive = Some(Process {
        pid: 7,
        started: 4242,
    });
    assert_eq!(parse_stat(7, fields("S", 1).as_bytes()), alive);
    assert_eq!(parse_stat(7, fields("Z", 2).as_bytes()), alive);
    assert_eq!(parse_stat(7, fields("Z", 1).as_bytes()), None);
    assert_eq!(parse_stat(7, b"nothing"), None);
}
