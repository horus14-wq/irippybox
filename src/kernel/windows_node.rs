//! Node cannot adopt an inherited Winsock handle as a net.Socket on
//! Windows. Use a local, single-client named pipe and verify its peer
//! before sending any code. Ordinary stdout and stderr remain separate.
use super::{PIPE_BYTES, owned};
use crate::ipc::Stream;
use crate::process::{self, Pid};
use std::ffi::OsStr;
use std::fs::File;
use std::io::{self, ErrorKind, Read, Write};
use std::net::Shutdown;
use std::os::windows::io::AsRawHandle;
use std::process::{Child, Command};
use std::ptr::{null, null_mut};
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::{ERROR_PIPE_CONNECTED, ERROR_PIPE_LISTENING};
use windows_sys::Win32::Storage::FileSystem::{FILE_FLAG_FIRST_PIPE_INSTANCE, PIPE_ACCESS_DUPLEX};
use windows_sys::Win32::System::Pipes::{
    ConnectNamedPipe, CreateNamedPipeW, DisconnectNamedPipe, GetNamedPipeClientProcessId,
    PIPE_NOWAIT, PIPE_READMODE_BYTE, PIPE_REJECT_REMOTE_CLIENTS, PIPE_TYPE_BYTE, PIPE_WAIT,
    SetNamedPipeHandleState,
};

pub enum Control {
    Socket(Stream),
    Node(File),
}

impl Control {
    pub fn try_clone(&self) -> io::Result<Self> {
        match self {
            Self::Socket(socket) => socket.try_clone().map(Self::Socket),
            Self::Node(pipe) => pipe.try_clone().map(Self::Node),
        }
    }

    pub fn shutdown(&self, how: Shutdown) -> io::Result<()> {
        match self {
            Self::Socket(socket) => socket.shutdown(how),
            Self::Node(pipe) => {
                // SAFETY: the server handle is borrowed for the call.
                if unsafe { DisconnectNamedPipe(pipe.as_raw_handle()) } == 0 {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            }
        }
    }
}

impl Read for Control {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        match self {
            Self::Socket(socket) => socket.read(buf),
            Self::Node(pipe) => pipe.read(buf),
        }
    }
}

impl Write for Control {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        match self {
            Self::Socket(socket) => socket.write(buf),
            Self::Node(pipe) => pipe.write(buf),
        }
    }

    fn flush(&mut self) -> io::Result<()> {
        match self {
            Self::Socket(socket) => socket.flush(),
            Self::Node(pipe) => pipe.flush(),
        }
    }
}

/// Nonblocking only while waiting for the worker to connect. In particular
/// a missing runtime or a syntax error in its bootstrap must not wedge spawn.
fn connect(pipe: &File, child: &mut Child) -> io::Result<()> {
    let handle = pipe.as_raw_handle();
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        // SAFETY: this is a synchronous handle, so no OVERLAPPED is needed.
        if unsafe { ConnectNamedPipe(handle, null_mut()) } == 0 {
            let error = io::Error::last_os_error();
            match error.raw_os_error().map(|code| code as u32) {
                Some(ERROR_PIPE_CONNECTED) => break,
                Some(ERROR_PIPE_LISTENING) => {}
                _ => return Err(error),
            }
        }
        if let Some(exit) = child.try_wait()? {
            return Err(io::Error::other(format!(
                "Node.js exited during startup ({exit})"
            )));
        }
        if Instant::now() >= deadline {
            return Err(ErrorKind::TimedOut.into());
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    let mut peer = 0;
    // SAFETY: the caller owns the connected pipe and peer is writable.
    if unsafe { GetNamedPipeClientProcessId(handle, &raw mut peer) } == 0 {
        return Err(io::Error::last_os_error());
    }
    if peer != child.id() {
        return Err(ErrorKind::PermissionDenied.into());
    }
    let mode = PIPE_READMODE_BYTE | PIPE_WAIT;
    // SAFETY: the handle remains live and mode is readable until return.
    if unsafe { SetNamedPipeHandleState(handle, &raw const mode, null(), null()) } == 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

pub fn start(mut command: Command) -> io::Result<(Child, File)> {
    let number = u128::from_ne_bytes(crate::files::random()?);
    let name = format!(r"\\.\pipe\irippybox-node-{number:032x}");
    // SAFETY: the name is NUL-terminated, the new handle uses the process
    // default security descriptor and is never inherited.
    let pipe = File::from(owned(unsafe {
        CreateNamedPipeW(
            crate::files::wide(OsStr::new(&name)).as_ptr(),
            PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE,
            PIPE_TYPE_BYTE | PIPE_READMODE_BYTE | PIPE_NOWAIT | PIPE_REJECT_REMOTE_CLIENTS,
            1,
            PIPE_BYTES,
            PIPE_BYTES,
            0,
            null(),
        )
    })?);
    command.env("IRIPPYBOX_NODE_PIPE", name);
    let mut child = crate::spawn_child(command)?;
    if let Err(error) = connect(&pipe, &mut child) {
        process::kill_session(child.id() as Pid);
        let _ = child.wait();
        return Err(error);
    }
    Ok((child, pipe))
}

// This test needs no AF_UNIX sockets. Exercise the Windows transport and
// V8 together, including separation of user output from control messages.
#[test]
fn node_named_pipe_keeps_state_across_cells() {
    use crate::kernel::{Worker, read_frame, write_frame};
    use serde_json::json;
    let node = std::env::var_os("IRIPPYBOX_NODE").unwrap_or_else(|| "node".into());
    if Command::new(&node).arg("--version").output().is_err() {
        return;
    }
    let mut worker = Worker::spawn("node").unwrap();
    let mut cell = |language: &str, code: &str| {
        let io = &mut worker.io;
        write_frame(
            io.get_mut(),
            &json!({"op":"execute","language":language,"code":code}),
        )
        .unwrap();
        assert_eq!(read_frame(io).unwrap()["rpc"]["op"], "cell_ready");
        write_frame(io.get_mut(), &json!({"ok":true,"proceed":true})).unwrap();
        read_frame(io).unwrap()
    };
    assert_eq!(cell("js", "const n = 40; console.log('hello')")["ok"], true);
    assert_eq!(cell("js", "n + 2")["text"], "42");
    // Trigger the worker's interrupt flag from the cell. Bound the loop
    // so a missed interrupt fails the assertion instead of hanging CI.
    let interrupted = cell(
        "js",
        "let completed = false; const until = Date.now() + 3000;
         require('node:fs').writeFileSync(process.env.IRIPPYBOX_INTERRUPT, '');
         while (Date.now() < until) {} completed = true",
    );
    assert_eq!(interrupted["interrupted"], true, "{interrupted}");
    let dir = worker.process.cancellation.as_ref().unwrap();
    std::fs::remove_file(dir.path().join("interrupt")).unwrap();
    assert_eq!(cell("js", "completed ? 0 : n + 2")["text"], "42");
    if std::env::var_os("IRIPPYBOX_TYPESCRIPT").is_some() {
        assert_eq!(cell("ts", "const x: number = n + 2; x")["text"], "42");
        let error = cell("ts", "x.toUpperCase()");
        assert!(
            error["text"].as_str().unwrap().contains("TS2339"),
            "{error}"
        );
    }
    let mut output = worker.output.lock().unwrap();
    output.drain();
    assert_eq!(output.take().unwrap().0, "hello");
}
