//! Windows names a process by its ID and start time. An open handle keeps the
//! ID from being reused. A job object holds each child with its descendants,
//! and ends them together with this process.
use super::Pid;
use crate::files::wide;
use std::collections::HashMap;
use std::ffi::{OsStr, OsString, c_void};
use std::io;
use std::os::windows::ffi::OsStringExt;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle, RawHandle};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, ExitStatus};
use std::ptr::{null, null_mut};
use std::sync::{LazyLock, Mutex};
use std::time::Duration;
use windows_sys::Win32::Foundation::{
    ERROR_ACCESS_DENIED, ERROR_MORE_DATA, FILETIME, HANDLE, HANDLE_FLAG_INHERIT,
    SetHandleInformation, WAIT_OBJECT_0,
};
use windows_sys::Win32::System::Console::{
    GetStdHandle, STD_ERROR_HANDLE, STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, SetConsoleCtrlHandler,
};
use windows_sys::Win32::System::Diagnostics::Debug::ReadProcessMemory;
use windows_sys::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JOB_OBJECT_LIMIT_BREAKAWAY_OK,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
    JobObjectBasicProcessIdList, JobObjectExtendedLimitInformation, OpenJobObjectW,
    QueryInformationJobObject, SetInformationJobObject, TerminateJobObject,
};
use windows_sys::Win32::System::Registry::{
    HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE, RRF_RT_REG_SZ, RegGetValueW,
};
use windows_sys::Win32::System::SystemInformation::GetSystemTimePreciseAsFileTime;
use windows_sys::Win32::System::SystemServices::{JOB_OBJECT_QUERY, JOB_OBJECT_SET_ATTRIBUTES};
use windows_sys::Win32::System::Threading::{
    CREATE_BREAKAWAY_FROM_JOB, CREATE_NO_WINDOW, CREATE_SUSPENDED, GetCurrentProcess,
    GetExitCodeProcess, GetProcessTimes, INFINITE, OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION,
    PROCESS_SYNCHRONIZE, PROCESS_TERMINATE, PROCESS_VM_READ, QueryFullProcessImageNameW,
    TerminateProcess, WaitForSingleObject,
};

#[link(name = "ntdll", kind = "raw-dylib")]
unsafe extern "system" {
    fn NtResumeProcess(process: HANDLE) -> i32;
    fn NtQueryInformationProcess(
        process: HANDLE,
        class: i32,
        data: *mut c_void,
        size: u32,
        written: *mut u32,
    ) -> i32;
}

/// The exit code of killed processes, as shells report SIGKILL.
const KILLED: u32 = 137;

/// A process that had not exited at one moment.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct Process {
    pub pid: Pid,
    /// Tenths of microseconds since 1601. Together with the ID it names one
    /// process.
    pub started: u64,
}

fn open(pid: Pid, access: u32) -> io::Result<OwnedHandle> {
    // SAFETY: the call takes numbers. Nothing else owns the new handle.
    unsafe {
        let handle = OpenProcess(access, 0, pid as u32);
        if handle.is_null() {
            return Err(io::Error::last_os_error());
        }
        Ok(OwnedHandle::from_raw_handle(handle))
    }
}

fn number(time: FILETIME) -> u64 {
    u64::from(time.dwHighDateTime) << 32 | u64::from(time.dwLowDateTime)
}

pub fn look_up(pid: Pid) -> Option<Process> {
    let handle = Handle::of(pid).ok()?;
    if handle.wait(Some(Duration::ZERO)) {
        return None;
    }
    let mut times = [FILETIME::default(); 4];
    let [created, exited, kernel, user] = &mut times;
    // SAFETY: the handle is live and all results are writable.
    let found = unsafe { GetProcessTimes(handle.as_raw_handle(), created, exited, kernel, user) };
    (found != 0).then(|| Process {
        pid,
        started: number(times[0]),
    })
}

/// The name of the program that a process runs, or nothing.
pub fn program_name(pid: Pid) -> String {
    let Ok(handle) = Handle::of(pid) else {
        return String::new();
    };
    let mut path = vec![0; 32 * 1024];
    let mut size = path.len() as u32;
    // SAFETY: the handle is live and the buffer is writable for its size.
    let found = unsafe {
        QueryFullProcessImageNameW(handle.as_raw_handle(), 0, path.as_mut_ptr(), &raw mut size)
    };
    if found == 0 || handle.wait(Some(Duration::ZERO)) {
        return String::new();
    }
    let path = PathBuf::from(OsString::from_wide(&path[..size as usize]));
    path.file_stem()
        .map(|name| name.to_string_lossy().into_owned())
        .unwrap_or_default()
}

/// Exit status, address of the process block, affinity, priority, own ID and
/// the ID of the parent.
fn basics(process: HANDLE) -> Option<[usize; 6]> {
    let mut data = [0; 6];
    let size = size_of_val(&data) as u32;
    // SAFETY: the buffer is writable and has the size of this structure.
    let status = unsafe {
        NtQueryInformationProcess(process, 0, data.as_mut_ptr().cast(), size, null_mut())
    };
    (status >= 0).then_some(data)
}

/// The start parameters in the memory of another process of 64 bits. Windows
/// has no call that returns them.
struct Parameters {
    process: OwnedHandle,
    address: usize,
}

impl Parameters {
    fn of(pid: Pid) -> Option<Self> {
        let process = open(pid, PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ).ok()?;
        let block = basics(process.as_raw_handle())?[1];
        let mut parameters = Self {
            process,
            address: block,
        };
        parameters.address = parameters.number(0x20)?;
        Some(parameters)
    }

    fn read(&self, address: usize, data: &mut [u8]) -> Option<()> {
        // SAFETY: the buffer is writable for its size. A wrong address in the
        // other process only makes the call fail.
        let read = unsafe {
            ReadProcessMemory(
                self.process.as_raw_handle(),
                address as *const c_void,
                data.as_mut_ptr().cast(),
                data.len(),
                null_mut(),
            )
        };
        (read != 0).then_some(())
    }

    fn number(&self, offset: usize) -> Option<usize> {
        let mut data = [0; size_of::<usize>()];
        self.read(self.address + offset, &mut data)?;
        Some(usize::from_ne_bytes(data))
    }

    fn text(&self, address: usize, size: usize) -> Option<Vec<u16>> {
        let mut data = vec![0; size.min(1 << 20)];
        self.read(address, &mut data)?;
        let (pairs, _) = data.as_chunks();
        Some(pairs.iter().copied().map(u16::from_ne_bytes).collect())
    }
}

/// The variables a process has, each ended by a zero byte.
pub fn environment(pid: Pid) -> Vec<u8> {
    let read = || {
        let parameters = Parameters::of(pid)?;
        let (address, size) = (parameters.number(0x80)?, parameters.number(0x3f0)?);
        let text = parameters.text(address, size)?;
        Some(String::from_utf16_lossy(&text).into_bytes())
    };
    read().unwrap_or_default()
}

/// The folder a process works in and its identity. Windows lets nobody rename
/// or remove it meanwhile.
pub fn folder(pid: Pid) -> Option<(PathBuf, Option<String>)> {
    let parameters = Parameters::of(pid)?;
    // The size of the text comes first, and then its address.
    let size = parameters.number(0x38)? & 0xffff;
    let text = parameters.text(parameters.number(0x40)?, size)?;
    // This drops the separator at the end.
    let folder: PathBuf = Path::new(&OsString::from_wide(&text))
        .components()
        .collect();
    let identity = crate::files::identity(&folder);
    Some((folder, identity))
}

/// Where the program file of this process is.
pub fn executable() -> io::Result<PathBuf> {
    std::env::current_exe()
}

/// The program file of this process, which nobody can change while it runs.
pub fn image() -> &'static Path {
    static IMAGE: LazyLock<PathBuf> = LazyLock::new(|| std::env::current_exe().unwrap_or_default());
    &IMAGE
}

/// The process that started this one, or 0 if it has ended.
pub fn parent() -> Pid {
    // SAFETY: the pseudo handle of this process is always valid.
    let parent = basics(unsafe { GetCurrentProcess() }).map_or(0, |data| data[5] as Pid);
    let started = |pid| look_up(pid).map(|process| process.started);
    // A later process can have got the ID.
    match (started(parent), started(std::process::id() as Pid)) {
        (Some(parents), Some(own)) if parents <= own => parent,
        _ => 0,
    }
}

/// Undo an ignored Ctrl-C, which programs inherit from whoever started them.
pub fn restore_signals() {
    // SAFETY: without a handler this only changes a flag of this process.
    unsafe { SetConsoleCtrlHandler(None, 0) };
}

/// The job objects of the children and their names, by the ID of the child.
static GROUPS: LazyLock<Mutex<HashMap<Pid, (OwnedHandle, String)>>> = LazyLock::new(Mutex::default);

/// Tells a child the name of its job object. The worker puts MCP servers into
/// others inside that one, and tells them all names with semicolons between.
const GROUP: &str = "IRIPPYBOX_GROUP";

/// Own a job object that was created or opened.
fn job(handle: HANDLE) -> io::Result<OwnedHandle> {
    if handle.is_null() {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: the callers pass a new handle that nothing else owns.
    Ok(unsafe { OwnedHandle::from_raw_handle(handle) })
}

fn named(name: &str) -> io::Result<OwnedHandle> {
    let access = JOB_OBJECT_QUERY | JOB_OBJECT_SET_ATTRIBUTES;
    // SAFETY: the name ends with zero.
    job(unsafe { OpenJobObjectW(access, 0, wide(OsStr::new(name)).as_ptr()) })
}

/// Switch some limits on or off and leave the others.
fn limit(group: &OwnedHandle, flags: u32, on: bool) -> io::Result<()> {
    let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
    let size = size_of_val(&limits) as u32;
    let job = group.as_raw_handle();
    // SAFETY: the handle is live and the structure valid for its size.
    let set = unsafe {
        let class = JobObjectExtendedLimitInformation;
        let data = (&raw mut limits).cast();
        QueryInformationJobObject(job, class, data, size, null_mut()) != 0 && {
            let current = &mut limits.BasicLimitInformation.LimitFlags;
            *current = if on {
                *current | flags
            } else {
                *current & !flags
            };
            SetInformationJobObject(job, class, (&raw const limits).cast(), size) != 0
        }
    };
    if !set {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

/// Start a child that dies with this process, and so do its descendants. The
/// programs of Git Bash break away wherever that is allowed, so it is not.
/// Call this only on the thread that `spawn_child` keeps for it.
pub fn start(mut command: Command) -> io::Result<Child> {
    let number = u128::from_ne_bytes(crate::files::random()?);
    let name = format!("irippybox-{number:032x}");
    // SAFETY: the name ends with zero and the access is the default one.
    let group = job(unsafe { CreateJobObjectW(null(), wide(OsStr::new(&name)).as_ptr()) })?;
    limit(&group, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, true)?;
    command.env(GROUP, &name);
    let mut groups = GROUPS.lock().unwrap();
    groups.retain(|_, (group, _)| !members(group).is_empty());
    // It must not start others before it belongs to the job object.
    let mut child = command
        .creation_flags(CREATE_SUSPENDED | CREATE_NO_WINDOW)
        .spawn()?;
    // SAFETY: both handles are live.
    let started = unsafe {
        AssignProcessToJobObject(group.as_raw_handle(), child.as_raw_handle()) != 0
            && NtResumeProcess(child.as_raw_handle()) >= 0
    };
    if !started {
        let error = io::Error::last_os_error();
        let _ = child.kill();
        let _ = child.wait();
        return Err(error);
    }
    groups.insert(child.id() as Pid, (group, name));
    Ok(child)
}

/// Start a child that outlives this process, the session it runs in and also
/// the job object that an agent can keep its programs in, if that allows it.
pub fn start_detached(mut command: Command) -> io::Result<Child> {
    for stream in [STD_INPUT_HANDLE, STD_OUTPUT_HANDLE, STD_ERROR_HANDLE] {
        // The child would hold the connection to the agent open.
        // SAFETY: only a flag of a handle changes, and a wrong one is refused.
        unsafe { SetHandleInformation(GetStdHandle(stream), HANDLE_FLAG_INHERIT, 0) };
    }
    command.env_remove(GROUP);
    command.creation_flags(CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB);
    let names = std::env::var(GROUP).unwrap_or_default();
    let groups: Vec<_> = names.split(';').flat_map(named).collect();
    let allow = |on| {
        for group in &groups {
            let _ = limit(group, JOB_OBJECT_LIMIT_BREAKAWAY_OK, on);
        }
    };
    // Another start in the same session can take the permission away between
    // the two calls.
    for _ in 0..5 {
        allow(true);
        let child = command.spawn();
        allow(false);
        match child {
            Err(error) if error.raw_os_error() == Some(ERROR_ACCESS_DENIED as i32) => {}
            result => return result,
        }
    }
    command.creation_flags(CREATE_NO_WINDOW).spawn()
}

/// What a user of a new session has to know: the shell, and whether the
/// session ends with the agent. The session itself asks this at its start.
pub fn remarks() -> Option<String> {
    let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
    let size = size_of_val(&limits) as u32;
    // SAFETY: the structure is writable for its size. No handle stands for the
    // job object of this process, and without one the call fails.
    let bound = unsafe {
        let data = (&raw mut limits).cast();
        let class = JobObjectExtendedLimitInformation;
        QueryInformationJobObject(null_mut(), class, data, size, null_mut()) != 0
    } && limits.BasicLimitInformation.LimitFlags & JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        != 0;
    let mut text = format!("Shell commands run in {}", interpreter().display());
    if bound {
        text.push_str(". This session ends with the program that started it, because that program does not let others outlive it");
    }
    Some(text)
}

/// Every child leads a group here.
pub fn lead_group(_command: &mut Command) {}

fn members(group: &OwnedHandle) -> Vec<Pid> {
    // Two counts of 32 bits come first, and then the IDs.
    let mut data = vec![0_usize; 64];
    loop {
        let size = size_of_val(&*data) as u32;
        // SAFETY: the handle is live and the buffer writable for its size.
        let read = unsafe {
            QueryInformationJobObject(
                group.as_raw_handle(),
                JobObjectBasicProcessIdList,
                data.as_mut_ptr().cast(),
                size,
                null_mut(),
            )
        };
        if read != 0 {
            let count = data[0] >> 32;
            return data[1..]
                .iter()
                .take(count)
                .map(|pid| *pid as Pid)
                .collect();
        }
        if io::Error::last_os_error().raw_os_error() != Some(ERROR_MORE_DATA as i32) {
            return Vec::new();
        }
        data.resize(data.len() * 4, 0);
    }
}

/// The processes of a group that still run, without MCP servers of the worker.
pub fn in_group(group: Pid) -> Vec<Process> {
    let groups = GROUPS.lock().unwrap();
    let Some((group, name)) = groups.get(&group) else {
        return Vec::new();
    };
    let all = members(group);
    let servers =
        named(&format!("{name}-servers")).map_or_else(|_| Vec::new(), |job| members(&job));
    drop(groups);
    all.into_iter()
        .filter(|pid| !servers.contains(pid))
        // Windows adds this one to programs without a window, and ends it.
        .filter(|pid| program_name(*pid) != "conhost")
        .filter_map(look_up)
        .collect()
}

/// Kill all processes of a group.
pub fn kill_group(group: Pid) -> io::Result<()> {
    if let Some((group, _)) = GROUPS.lock().unwrap().get(&group) {
        // SAFETY: the handle is live.
        if unsafe { TerminateJobObject(group.as_raw_handle(), KILLED) } == 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(())
}

/// Kill a child with everything it started.
pub fn kill_session(session: Pid) {
    let _ = kill_group(session);
}

/// Let what is left of a group outlive this process.
pub fn let_go(group: Pid) {
    if let Some((group, _)) = GROUPS.lock().unwrap().get(&group) {
        let _ = limit(group, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE, false);
    }
}

/// The exit code of a child whose `Child` still exists. Without `block`,
/// `None` means that it still runs.
pub fn exit_status(pid: Pid, block: bool) -> io::Result<Option<i32>> {
    let handle = Handle::of(pid)?;
    if !handle.wait((!block).then_some(Duration::ZERO)) {
        return Ok(None);
    }
    let mut code = 0;
    // SAFETY: the handle is live and the result writable.
    if unsafe { GetExitCodeProcess(handle.as_raw_handle(), &raw mut code) } == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(Some(code as i32))
}

/// The same number for a child that has been reaped.
pub fn outcome(status: ExitStatus) -> Option<i32> {
    status.code()
}

/// Tells the processes from before and after it apart.
#[derive(Clone, Copy, Debug)]
pub struct Moment(u64);

impl Moment {
    pub fn now() -> Self {
        let mut time = FILETIME::default();
        // SAFETY: the result is writable.
        unsafe { GetSystemTimePreciseAsFileTime(&raw mut time) };
        Self(number(time))
    }

    pub fn is_before(&self, process: &Process) -> bool {
        process.started >= self.0
    }
}

/// A lasting reference to one process, whose ID nobody gets meanwhile.
#[derive(Debug)]
pub struct Handle {
    pid: Pid,
    process: OwnedHandle,
}

impl Handle {
    pub fn open(process: Process) -> Option<Self> {
        let handle = Self::of(process.pid).ok()?;
        // The ID can have changed hands before the handle was opened.
        (look_up(process.pid)? == process).then_some(handle)
    }

    /// Refer to whatever process has this ID now.
    pub fn of(pid: Pid) -> io::Result<Self> {
        let process = open(pid, PROCESS_SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION)?;
        Ok(Self { pid, process })
    }

    /// Wait for the process to exit. Without a limit this waits forever.
    pub fn wait(&self, limit: Option<Duration>) -> bool {
        let limit = limit.map_or(INFINITE, |limit| {
            u32::try_from(limit.as_millis()).unwrap_or(INFINITE - 1)
        });
        // SAFETY: the handle is live.
        unsafe { WaitForSingleObject(self.process.as_raw_handle(), limit) == WAIT_OBJECT_0 }
    }

    pub fn kill(&self) {
        if let Ok(process) = open(self.pid, PROCESS_TERMINATE) {
            // SAFETY: the handle is live.
            unsafe { TerminateProcess(process.as_raw_handle(), KILLED) };
        }
    }
}

impl AsRawHandle for Handle {
    fn as_raw_handle(&self) -> RawHandle {
        self.process.as_raw_handle()
    }
}

/// Holds a script on its way to a shell of Unix. Such a shell reads quotes and
/// backslashes in its command line by rules of its own.
const SCRIPT: &str = "IRIPPYBOX_SCRIPT";

/// Windows allows 32767 characters for a command line or a variable.
const LONGEST: usize = 32_000;

/// The shell for commands that are given as text: the one that the user names,
/// else that of Git, which most agents write for, else PowerShell.
pub fn interpreter() -> &'static Path {
    static SHELL: LazyLock<PathBuf> = LazyLock::new(|| {
        std::env::var_os("IRIPPYBOX_SHELL")
            .filter(|shell| !shell.is_empty())
            .map(PathBuf::from)
            .or_else(git_shell)
            .or_else(|| on_path("pwsh.exe"))
            .or_else(|| on_path("powershell.exe"))
            .unwrap_or_else(|| "powershell.exe".into())
    });
    &SHELL
}

fn on_path(program: &str) -> Option<PathBuf> {
    std::env::split_paths(&std::env::var_os("PATH")?)
        .map(|folder| folder.join(program))
        .find(|path| path.is_file())
}

/// A bare `bash` could be that of WSL, which sees other files and programs.
fn git_shell() -> Option<PathBuf> {
    let registered = [HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE].map(|root| {
        let mut path = vec![0_u16; 1024];
        let mut size = size_of_val(&*path) as u32;
        // SAFETY: the names end with zero and the buffer is writable for its
        // size in bytes. The result ends with zero too.
        let status = unsafe {
            RegGetValueW(
                root,
                wide(OsStr::new(r"SOFTWARE\GitForWindows")).as_ptr(),
                wide(OsStr::new("InstallPath")).as_ptr(),
                RRF_RT_REG_SZ,
                null_mut(),
                path.as_mut_ptr().cast(),
                &raw mut size,
            )
        };
        let length = path.iter().position(|unit| *unit == 0)?;
        (status == 0).then(|| PathBuf::from(OsString::from_wide(&path[..length])))
    });
    // Git puts git.exe into the folder cmd beside bin.
    let beside = on_path("git.exe").and_then(|git| Some(git.parent()?.parent()?.to_owned()));
    let usual = std::env::var_os("ProgramFiles").map(|folder| Path::new(&folder).join("Git"));
    registered
        .into_iter()
        .chain([beside, usual])
        .flatten()
        .map(|folder| folder.join(r"bin\bash.exe"))
        .find(|path| path.is_file())
}

pub fn shell(script: &OsStr) -> io::Result<Command> {
    if wide(script).len() > LONGEST {
        return Err(io::Error::new(
            io::ErrorKind::ArgumentListTooLong,
            "Windows allows about 32000 characters here. Write the command to a file and run that",
        ));
    }
    let shell = interpreter();
    let mut command = Command::new(shell);
    let name = shell.file_stem().unwrap_or_default().to_ascii_lowercase();
    if name == "pwsh" || name == "powershell" {
        let mut text = OsString::from("[Console]::OutputEncoding=[Text.Encoding]::UTF8;");
        text.push(script);
        command.args(["-NoProfile", "-NonInteractive", "-Command"]);
        command.arg(text);
    } else {
        // The script is in place before its first command removes the variable.
        command
            .args(["-c", &format!("eval \"unset {SCRIPT}; ${SCRIPT}\"")])
            .env(SCRIPT, script);
    }
    Ok(command)
}

#[test]
fn a_shell_gets_the_script_unchanged() {
    let script = r#"printf '%s|' "a\\b" 'c\d' "e\"f" ü "$IRIPPYBOX_SCRIPT""#;
    let output = shell(OsStr::new(script)).unwrap().output().unwrap();
    let text = String::from_utf8_lossy(&output.stdout);
    assert_eq!(text, r#"a\b|c\d|e"f|ü||"#, "{output:?}");
    assert!(shell(OsStr::new(&"x".repeat(40_000))).is_err());
}
