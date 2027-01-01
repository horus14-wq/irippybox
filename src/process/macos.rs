//! macOS names a process by its ID and start time. It has no reference that
//! outlasts a process, and does not end a child together with its parent.
use super::Pid;
use super::unix::{in_session, kill_group};
use std::ffi::{OsStr, c_int};
use std::io::{self, Read};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{ChildStdin, Command, Stdio};
use std::sync::{LazyLock, Mutex};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// The signal that python/worker.py answers with an interrupt. Nothing else
/// uses it here, since cells have no terminal to press Ctrl-T in.
pub const DEFERRED_INTERRUPT: c_int = libc::SIGINFO;

/// A process that had not exited at one moment.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Process {
    pub pid: Pid,
    /// Microseconds since 1970. Together with the ID it names one process.
    pub started: u64,
}

fn info<T>(pid: Pid, flavor: c_int) -> Option<T> {
    let size = size_of::<T>() as c_int;
    // SAFETY: the callers ask for plain C structures, for which zero is valid.
    // The kernel writes at most the given size.
    unsafe {
        let mut data: T = std::mem::zeroed();
        (libc::proc_pidinfo(pid, flavor, 0, (&raw mut data).cast(), size) == size).then_some(data)
    }
}

/// This finds no zombies.
fn basics(pid: Pid) -> Option<libc::proc_bsdinfo> {
    info::<libc::proc_bsdinfo>(pid, libc::PROC_PIDTBSDINFO)
        .filter(|data| data.pbi_status != libc::SZOMB)
}

pub fn look_up(pid: Pid) -> Option<Process> {
    let data = basics(pid)?;
    Some(Process {
        pid,
        started: data.pbi_start_tvsec * 1_000_000 + data.pbi_start_tvusec,
    })
}

pub(super) fn parent_of(pid: Pid) -> Option<Pid> {
    Some(basics(pid)?.pbi_ppid as Pid)
}

pub(super) fn matching(selected: impl Fn(Pid) -> bool) -> Vec<Process> {
    // SAFETY: without a buffer this only counts. Then the buffer is writable
    // for the given size. New processes can start in between.
    let pids = unsafe {
        let count = libc::proc_listallpids(std::ptr::null_mut(), 0).max(0) as usize + 256;
        let mut pids: Vec<Pid> = vec![0; count];
        let size = (count * size_of::<Pid>()) as c_int;
        let found = libc::proc_listallpids(pids.as_mut_ptr().cast(), size).max(0);
        pids.truncate(found as usize);
        pids
    };
    pids.into_iter()
        .filter(|pid| *pid > 0 && selected(*pid))
        .filter_map(look_up)
        .collect()
}

/// The bytes of a C string in a fixed field.
fn text(field: &[libc::c_char]) -> Vec<u8> {
    field
        .iter()
        .take_while(|byte| **byte != 0)
        .map(|byte| *byte as u8)
        .collect()
}

/// The short name of the program that a process runs, or nothing.
pub fn program_name(pid: Pid) -> String {
    let Some(data) = basics(pid) else {
        return String::new();
    };
    let name = Some(text(&data.pbi_name)).filter(|name| !name.is_empty());
    String::from_utf8_lossy(&name.unwrap_or_else(|| text(&data.pbi_comm))).into_owned()
}

/// Read one kernel value of at most `size` bytes.
fn kernel_value(name: &mut [c_int], size: usize) -> Option<Vec<u8>> {
    let mut data = vec![0; size];
    let mut length = size;
    // SAFETY: the name and the buffer are valid for their given lengths.
    let result = unsafe {
        libc::sysctl(
            name.as_mut_ptr(),
            name.len() as libc::c_uint,
            data.as_mut_ptr().cast(),
            &raw mut length,
            std::ptr::null_mut(),
            0,
        )
    };
    data.truncate(length);
    (result == 0).then_some(data)
}

/// The variables a process started with, each ended by a zero byte.
pub fn environment(pid: Pid) -> Vec<u8> {
    kernel_value(&mut [libc::CTL_KERN, libc::KERN_PROCARGS2, pid], 1 << 20)
        .and_then(|data| variables(&data).map(<[u8]>::to_vec))
        .unwrap_or_default()
}

/// A debugger can ask launchd to start the evaluator in another session.
/// That process inherits the per-worker interrupt path, but can have no
/// parent in either the terminal's session or the Jupyter worker's.
pub fn stop_detached_evaluators(worker: Pid, flag: &Path) {
    let Some(owner) = look_up(worker) else {
        return;
    };
    let mut marker = b"IRIPPYBOX_INTERRUPT=".to_vec();
    marker.extend_from_slice(flag.as_os_str().as_bytes());
    let targets: Vec<_> = matching(|pid| {
        // SAFETY: getsid only reads the session ID. The normal cleanup
        // handles processes that still belong to the worker's session.
        pid != worker && unsafe { libc::getsid(pid) } != worker
    })
    .into_iter()
    .filter(|p| p.started >= owner.started)
    .filter(|p| {
        environment(p.pid)
            .split(|byte| *byte == 0)
            .any(|entry| entry == marker)
    })
    .filter_map(Handle::open)
    .collect();
    for target in &targets {
        target.signal(libc::SIGKILL);
    }
    let end = std::time::Instant::now() + Duration::from_millis(250);
    for target in targets {
        target.wait(Some(
            end.saturating_duration_since(std::time::Instant::now()),
        ));
    }
}

#[test]
fn detached_evaluator_cleanup_matches_the_entire_worker_marker() {
    let home = tempfile::tempdir().unwrap();
    let flag = home.path().join("interrupt");
    let launch = |path: &Path| {
        let mut command = Command::new("sleep");
        command.arg("30").env("IRIPPYBOX_INTERRUPT", path);
        detach(&mut command);
        command.spawn().unwrap()
    };
    let mut ours = launch(&flag);
    let mut other = launch(&flag.with_extension("other"));
    super::until(|| {
        program_name(ours.id() as Pid) == "sleep" && program_name(other.id() as Pid) == "sleep"
    });
    stop_detached_evaluators(std::process::id() as Pid, &flag);
    let stopped = ours.try_wait().unwrap().is_some();
    let isolated = other.try_wait().unwrap().is_none();
    for child in [&mut ours, &mut other] {
        let _ = child.kill();
        let _ = child.wait();
    }
    assert!(stopped && isolated);
}

/// Skip the number of arguments, the program, its padding and the arguments.
fn variables(data: &[u8]) -> Option<&[u8]> {
    let (count, data) = data.split_first_chunk()?;
    let program = data.iter().position(|byte| *byte == 0)?;
    let padding = data[program..].iter().position(|byte| *byte != 0)?;
    let mut rest = &data[program + padding..];
    for _ in 0..i32::from_ne_bytes(*count) {
        let end = rest.iter().position(|byte| *byte == 0)?;
        rest = &rest[end + 1..];
    }
    Some(rest)
}

#[test]
fn variables_follow_the_arguments() {
    let mut data = 2_i32.to_ne_bytes().to_vec();
    data.extend(b"/bin/x\0\0\0\0x\0A=argument\0A=1\0B=2\0");
    assert_eq!(variables(&data), Some(&b"A=1\0B=2\0"[..]));
    assert_eq!(variables(b"\x01\0\0\0/bin/x"), None);
    assert_eq!(variables(b""), None);
}

/// The folder a process works in and its identity, unless it was removed.
/// This follows a rename. A removed folder keeps its last path with a remark.
pub fn folder(pid: Pid) -> Option<(PathBuf, Option<String>)> {
    let data: libc::proc_vnodepathinfo = info(pid, libc::PROC_PIDVNODEPATHINFO)?;
    let mut path = text(data.pvi_cdir.vip_path.as_flattened());
    let stat = &data.pvi_cdir.vip_vi.vi_stat;
    // The same digits as in files::identity, where the device is signed.
    let ours = format!("{}:{}", stat.vst_dev as i32 as u64, stat.vst_ino);
    let identity =
        crate::files::identity(OsStr::from_bytes(&path).as_ref()).filter(|there| *there == ours);
    if identity.is_none() {
        path.extend(b" (deleted)");
    }
    Some((PathBuf::from(OsStr::from_bytes(&path)), identity))
}

/// Where the program file of this process is, with all links followed.
pub fn executable() -> io::Result<PathBuf> {
    std::env::current_exe()?.canonicalize()
}

/// The program file of this process. An upgrade can have replaced it, and
/// macOS has no way to reach the running image then.
pub fn image() -> &'static Path {
    static IMAGE: LazyLock<PathBuf> = LazyLock::new(|| std::env::current_exe().unwrap_or_default());
    &IMAGE
}

/// Whether a process ignores SIGINT now.
pub fn ignores_interrupts(pid: Pid) -> bool {
    // The field p_sigignore of struct extern_proc in <sys/proc.h>, which
    // starts struct kinfo_proc. The libc crate has neither.
    const SIZE: usize = 648;
    const IGNORED: usize = 232;
    let mut name = [libc::CTL_KERN, libc::KERN_PROC, libc::KERN_PROC_PID, pid];
    kernel_value(&mut name, SIZE)
        .filter(|data| data.len() == SIZE)
        .and_then(|data| data[IGNORED..].first_chunk().copied())
        .is_some_and(|mask| u32::from_ne_bytes(mask) & (1 << (libc::SIGINT - 1)) != 0)
}

/// Let the child die with this process, however that ends. A guard process
/// waits for the end and then kills every child that announced itself.
pub fn tie(command: &mut Command) -> io::Result<()> {
    // The test program cannot run as a guard.
    if cfg!(test) {
        return Ok(());
    }
    let pipe = guard_pipe()?;
    // SAFETY: only async-signal-safe system calls in the forked child, which
    // has a copy of the pipe until it starts its program.
    unsafe {
        command.pre_exec(move || {
            let pid = libc::getpid();
            let size = size_of::<Pid>();
            if libc::write(pipe, (&raw const pid).cast(), size) != size as isize {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
    }
    Ok(())
}

/// The connection to the guard, which starts with the first child.
fn guard_pipe() -> io::Result<RawFd> {
    // Never closed, so the guard sees its end only when this process is gone.
    static GUARD: Mutex<Option<ChildStdin>> = Mutex::new(None);
    let mut guard = GUARD.lock().unwrap();
    if let Some(pipe) = &*guard {
        return Ok(pipe.as_raw_fd());
    }
    let mut command = Command::new(image());
    command
        .arg("guard")
        .current_dir("/")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    detach(&mut command);
    let mut child = command.spawn()?;
    let pipe = child.stdin.take().ok_or(io::ErrorKind::BrokenPipe)?;
    // Without its guard a child must fail to start, not die of SIGPIPE.
    // SAFETY: the descriptor is open, and only its flag changes.
    if unsafe { libc::fcntl(pipe.as_raw_fd(), libc::F_SETNOSIGPIPE, 1) } < 0 {
        return Err(io::Error::last_os_error());
    }
    std::thread::spawn(move || child.wait());
    Ok(guard.insert(pipe).as_raw_fd())
}

/// Run as the guard of the process at the other end of standard input.
pub fn guard() {
    let mut children: Vec<Process> = Vec::new();
    let mut pid = [0; size_of::<Pid>()];
    let mut input = io::stdin().lock();
    while input.read_exact(&mut pid).is_ok() {
        children.retain(|child| look_up(child.pid) == Some(*child));
        children.extend(look_up(Pid::from_ne_bytes(pid)));
    }
    for child in children {
        if look_up(child.pid) != Some(child) {
            continue;
        }
        let _ = kill_group(child.pid);
        // Python also leads a session with groups of their own, such as MCP
        // servers, which can fork until they end.
        for _ in 0..10 {
            let left = in_session(child.pid);
            if left.is_empty() {
                break;
            }
            for handle in left.into_iter().filter_map(Handle::open) {
                handle.signal(libc::SIGKILL);
                handle.wait(Some(Duration::from_millis(50)));
            }
        }
    }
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
            for fd in 3..libc::getdtablesize().clamp(256, 65536) {
                libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC);
            }
            Ok(())
        });
    }
}

/// Tells the processes from before and after it apart.
#[derive(Clone, Copy, Debug)]
pub struct Moment(u64);

impl Moment {
    pub fn now() -> Self {
        let time = SystemTime::now().duration_since(UNIX_EPOCH);
        Self(time.unwrap_or_default().as_micros() as u64)
    }

    pub fn is_before(&self, process: &Process) -> bool {
        // Starting a process takes far longer than one microsecond.
        process.started >= self.0
    }
}

/// Watches one process, and signals it only while its ID still belongs to it.
#[derive(Debug)]
pub struct Handle {
    /// Has an event once the process has exited.
    queue: OwnedFd,
    process: Option<Process>,
}

impl Handle {
    pub fn open(process: Process) -> Option<Self> {
        let handle = Self::of(process.pid).ok()?;
        // The ID can have changed hands before the handle was opened.
        (handle.process == Some(process) && look_up(process.pid)? == process).then_some(handle)
    }

    /// Refer to whatever process has this ID now, such as an unreaped child.
    pub fn of(pid: Pid) -> io::Result<Self> {
        // SAFETY: the call returns a new descriptor without another owner.
        let queue = unsafe {
            let fd = libc::kqueue();
            if fd < 0 {
                return Err(io::Error::last_os_error());
            }
            OwnedFd::from_raw_fd(fd)
        };
        let process = look_up(pid);
        let exit = libc::kevent {
            ident: pid as usize,
            filter: libc::EVFILT_PROC,
            flags: libc::EV_ADD,
            fflags: libc::NOTE_EXIT,
            data: 0,
            udata: std::ptr::null_mut(),
        };
        if let Err(error) = change(&queue, &exit) {
            // SAFETY: signal 0 only asks whether the ID is taken.
            let zombie =
                error.raw_os_error() == Some(libc::ESRCH) && unsafe { libc::kill(pid, 0) } == 0;
            if !zombie {
                return Err(error);
            }
            // It has exited already. Add an event that says so.
            let now = libc::kevent {
                filter: libc::EVFILT_USER,
                fflags: libc::NOTE_TRIGGER,
                ..exit
            };
            change(&queue, &now)?;
        }
        Ok(Self { queue, process })
    }

    pub fn signal(&self, signal: c_int) {
        if let Some(process) = self.process
            && look_up(process.pid) == Some(process)
        {
            // SAFETY: kill has no memory preconditions.
            unsafe { libc::kill(process.pid, signal) };
        }
    }
}

fn change(queue: &OwnedFd, event: &libc::kevent) -> io::Result<()> {
    // SAFETY: the event is valid for reading and no result is asked for.
    let result = unsafe {
        libc::kevent(
            queue.as_raw_fd(),
            event,
            1,
            std::ptr::null_mut(),
            0,
            std::ptr::null(),
        )
    };
    if result < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

/// Readable once the process has exited.
impl AsRawFd for Handle {
    fn as_raw_fd(&self) -> i32 {
        self.queue.as_raw_fd()
    }
}
