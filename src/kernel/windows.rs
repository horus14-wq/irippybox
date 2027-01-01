//! How Windows starts, reads and interrupts the worker.
use super::WorkerProcess;
#[path = "windows_pipe.rs"]
mod named_pipe;
use crate::ipc::Stream;
use crate::process::{self, Handle};
pub use named_pipe::Control;
use std::ffi::OsStr;
use std::fs::{File, OpenOptions};
use std::io;
use std::os::windows::io::{AsRawHandle, AsRawSocket, FromRawHandle, OwnedHandle};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::ptr::{null, null_mut};
use std::sync::LazyLock;
use windows_sys::Win32::Foundation::{
    ERROR_BROKEN_PIPE, ERROR_IO_PENDING, HANDLE, HANDLE_FLAG_INHERIT, INVALID_HANDLE_VALUE,
    STATUS_ACCESS_VIOLATION, STATUS_CONTROL_C_EXIT, STATUS_ILLEGAL_INSTRUCTION,
    STATUS_STACK_BUFFER_OVERRUN, STATUS_STACK_OVERFLOW, SetHandleInformation,
};
use windows_sys::Win32::Storage::FileSystem::{
    FILE_FLAG_FIRST_PIPE_INSTANCE, FILE_FLAG_OVERLAPPED, PIPE_ACCESS_INBOUND, ReadFile,
};
use windows_sys::Win32::System::IO::{GetOverlappedResult, OVERLAPPED};
use windows_sys::Win32::System::Pipes::{
    CreateNamedPipeW, PIPE_READMODE_BYTE, PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE, PIPE_WAIT,
    PeekNamedPipe,
};
use windows_sys::Win32::System::Threading::{CREATE_NO_WINDOW, CreateEventW, SetEvent};

/// The Python that is used unless the user names one. Both names can stand for
/// a launcher, which starts the real one, and the first also for an offer of
/// the Microsoft Store. So ask each for the program it leads to.
pub fn python() -> &'static Path {
    static FOUND: LazyLock<PathBuf> = LazyLock::new(|| {
        let find = |name: &str, version: &[&str]| {
            let output = Command::new(name)
                .args(version)
                .args([
                    "-I",
                    "-c",
                    "import os,sys; sys.stdout.buffer.write(os.fsencode(sys.executable))",
                ])
                .stdin(Stdio::null())
                .creation_flags(CREATE_NO_WINDOW)
                .output()
                .ok()?;
            let path = PathBuf::from(String::from_utf8(output.stdout).ok()?);
            path.is_absolute().then_some(path)
        };
        find("python", &[])
            .or_else(|| find("py", &["-3"]))
            .unwrap_or_else(|| "python".into())
    });
    &FOUND
}

/// How much programs can write before they wait for the reader.
const PIPE_BYTES: u32 = 64 * 1024;

fn owned(handle: HANDLE) -> io::Result<OwnedHandle> {
    if handle.is_null() || handle == INVALID_HANDLE_VALUE {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: the callers pass a new handle that nothing else owns.
    Ok(unsafe { OwnedHandle::from_raw_handle(handle) })
}

fn event(manual: bool) -> io::Result<OwnedHandle> {
    // SAFETY: the event has no name and the default access.
    owned(unsafe { CreateEventW(null(), manual.into(), 0, null()) })
}

/// The end of a pipe that reads what it holds now. A wait for more on one
/// thread does not hold up reads on another, which only this mode allows.
pub struct Pipe(OwnedHandle);

impl Pipe {
    /// A pipe and the end that programs write to.
    fn new() -> io::Result<(Self, File)> {
        let number = u128::from_ne_bytes(crate::files::random()?);
        let name = format!(r"\\.\pipe\irippybox-{number:032x}");
        // SAFETY: the name ends with zero and the access is the default one.
        let pipe = owned(unsafe {
            CreateNamedPipeW(
                crate::files::wide(OsStr::new(&name)).as_ptr(),
                PIPE_ACCESS_INBOUND | FILE_FLAG_OVERLAPPED | FILE_FLAG_FIRST_PIPE_INSTANCE,
                PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_WAIT | PIPE_REJECT_REMOTE_CLIENTS,
                1,
                PIPE_BYTES,
                PIPE_BYTES,
                0,
                null(),
            )
        })?;
        let writer = OpenOptions::new().write(true).open(name)?;
        Ok((Self(pipe), writer))
    }

    /// Without data this fails with `WouldBlock`. At the end it returns 0.
    pub fn read(&self, buffer: &mut [u8]) -> io::Result<usize> {
        let mut available = 0;
        // SAFETY: only the count is asked for, and it is writable.
        let found = unsafe {
            PeekNamedPipe(
                self.0.as_raw_handle(),
                null_mut(),
                0,
                null_mut(),
                &raw mut available,
                null_mut(),
            )
        };
        if found == 0 {
            return at_end(io::Error::last_os_error());
        }
        if available == 0 {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        let size = buffer.len().min(available as usize);
        self.receive(&mut buffer[..size])
    }

    /// Wait for data or the end. This returns false if it cannot wait.
    pub fn wait(&self) -> bool {
        // A read of nothing lasts until there is something.
        self.receive(&mut []).is_ok()
    }

    fn receive(&self, buffer: &mut [u8]) -> io::Result<usize> {
        let done = event(true)?;
        let mut state = OVERLAPPED {
            hEvent: done.as_raw_handle(),
            ..Default::default()
        };
        let mut count = 0;
        let pipe = self.0.as_raw_handle();
        // SAFETY: the buffer, the state and its event live until the read has
        // ended, because the second call waits for that.
        let read = unsafe {
            let size = buffer.len() as u32;
            let started = ReadFile(pipe, buffer.as_mut_ptr(), size, null_mut(), &raw mut state);
            if started == 0
                && io::Error::last_os_error().raw_os_error() != Some(ERROR_IO_PENDING as i32)
            {
                0
            } else {
                GetOverlappedResult(pipe, &raw const state, &raw mut count, 1)
            }
        };
        if read == 0 {
            return at_end(io::Error::last_os_error());
        }
        Ok(count as usize)
    }
}

/// Every writer has closed its end.
fn at_end(error: io::Error) -> io::Result<usize> {
    match error.raw_os_error() {
        Some(code) if code == ERROR_BROKEN_PIPE as i32 => Ok(0),
        _ => Err(error),
    }
}

/// An event on which a thread of the worker waits, to raise SIGINT there.
pub struct Alarm(OwnedHandle);

impl Alarm {
    pub fn interrupt(&self, _worker: &WorkerProcess, _can_wake: bool) {
        // SAFETY: the handle is live.
        unsafe { SetEvent(self.0.as_raw_handle()) };
    }

    /// No native call can be woken here.
    pub fn nudge(&self, _worker: &WorkerProcess) {}
}

/// Start the worker with its end of the control socket.
pub fn start(
    mut command: Command,
    _info: Option<&Stream>,
    named_pipe: bool,
) -> io::Result<(Child, Pipe, Alarm, Control)> {
    let alarm = event(false)?;
    let (output, writer) = Pipe::new()?;
    command.stdout(writer.try_clone()?).stderr(writer);
    if named_pipe {
        let (child, pipe) = named_pipe::start(command)?;
        return Ok((child, output, Alarm(alarm), Control::Pipe(pipe)));
    }
    let (server, guest) = crate::ipc::pair()?;
    let shared = [
        guest.as_raw_socket() as usize,
        alarm.as_raw_handle() as usize,
    ];
    command
        .env("IRIPPYBOX_FD", shared[0].to_string())
        .env("IRIPPYBOX_EVENT", shared[1].to_string());
    let share = move |flags| {
        for handle in shared {
            // SAFETY: only a flag changes. The caller waits for the start and
            // keeps both handles open meanwhile.
            unsafe { SetHandleInformation(handle as HANDLE, HANDLE_FLAG_INHERIT, flags) };
        }
    };
    let child = crate::on_spawner(move || {
        // Every child gets all handles with this flag, so it is set only here,
        // where no other child starts at the same time.
        share(HANDLE_FLAG_INHERIT);
        let child = process::start(command);
        share(0);
        child
    })?;
    Ok((child, output, Alarm(alarm), Control::Socket(server)))
}

/// Say how a process ended that did so by itself.
pub fn ending(status: i32) -> String {
    match status {
        STATUS_ACCESS_VIOLATION => "Python crashed (access violation)".to_owned(),
        STATUS_STACK_OVERFLOW => "Python crashed (stack overflow)".to_owned(),
        STATUS_ILLEGAL_INSTRUCTION => "Python crashed (illegal instruction)".to_owned(),
        STATUS_STACK_BUFFER_OVERRUN => "Python aborted".to_owned(),
        STATUS_CONTROL_C_EXIT => "Python was ended by Ctrl-C".to_owned(),
        ..0 => format!("Python exited with code {status:#x}"),
        _ => format!("Python exited with code {status}"),
    }
}

/// End processes. Windows has no request that every program understands.
pub fn end(processes: Vec<Handle>) {
    for process in processes {
        process.kill();
    }
}

#[test]
fn a_pipe_waits_for_data_without_holding_up_reads() {
    use std::io::Write;
    let (pipe, mut writer) = Pipe::new().unwrap();
    let pipe = std::sync::Arc::new(pipe);
    let mut buffer = [0; 8];
    let empty = |result: io::Result<usize>| result.unwrap_err().kind() == io::ErrorKind::WouldBlock;
    assert!(empty(pipe.read(&mut buffer)));
    let waiting = std::sync::Arc::clone(&pipe);
    let waiter = std::thread::spawn(move || waiting.wait());
    std::thread::sleep(std::time::Duration::from_millis(50));
    assert!(empty(pipe.read(&mut buffer)));
    assert!(!waiter.is_finished());
    writer.write_all(b"0123456789").unwrap();
    assert!(waiter.join().unwrap());
    assert_eq!(pipe.read(&mut buffer).unwrap(), 8);
    assert_eq!(pipe.read(&mut buffer).unwrap(), 2);
    drop(writer);
    assert!(pipe.wait());
    assert_eq!(pipe.read(&mut buffer).unwrap(), 0);
}
