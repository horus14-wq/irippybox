//! Find and signal processes without ever hitting a reused process ID.
use std::fs;
use std::io;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::time::{Duration, Instant};

pub type Pid = libc::pid_t;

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

fn matching(selected: impl Fn(Pid) -> bool) -> Vec<Process> {
    let Ok(entries) = fs::read_dir("/proc") else {
        return Vec::new();
    };
    entries
        .filter_map(|entry| entry.ok()?.file_name().to_str()?.parse().ok())
        .filter(|pid| selected(*pid))
        .filter_map(look_up)
        .collect()
}

/// The processes of a group that still run.
pub fn in_group(group: Pid) -> Vec<Process> {
    // SAFETY: getpgid only takes a process ID. It fails for one that is gone.
    matching(|pid| unsafe { libc::getpgid(pid) } == group)
}

/// The processes of a session that still run, whatever group they are in.
pub fn in_session(session: Pid) -> Vec<Process> {
    // SAFETY: getsid only takes a process ID. It fails for one that is gone.
    matching(|pid| unsafe { libc::getsid(pid) } == session)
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

    /// Wait for the process to exit. Without a limit this waits forever.
    pub fn wait(&self, limit: Option<Duration>) -> bool {
        let end = limit.map(|limit| Instant::now() + limit);
        loop {
            let timeout = end.map_or(-1, |end| {
                let left = end.saturating_duration_since(Instant::now());
                i32::try_from(left.as_millis()).unwrap_or(i32::MAX)
            });
            let mut poll = libc::pollfd {
                fd: self.0.as_raw_fd(),
                events: libc::POLLIN,
                revents: 0,
            };
            // SAFETY: poll points to a single valid pollfd.
            let ready = unsafe { libc::poll(&raw mut poll, 1, timeout) };
            if ready >= 0 {
                return ready > 0;
            }
            if io::Error::last_os_error().kind() != io::ErrorKind::Interrupted {
                return false;
            }
        }
    }
}

impl AsRawFd for Handle {
    fn as_raw_fd(&self) -> i32 {
        self.0.as_raw_fd()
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
