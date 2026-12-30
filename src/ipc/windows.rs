//! Windows has Unix sockets too. They can close one direction, and the type
//! for internet connections of the standard library can read and write them.
use super::Closed;
use crate::files;
use crate::process::{Handle, Pid};
use std::io::{self, ErrorKind};
pub use std::net::TcpStream as Stream;
use std::os::windows::io::{AsRawHandle, AsRawSocket, FromRawSocket, OwnedSocket};
use std::path::{Path, PathBuf};
use std::sync::LazyLock;
use std::time::{Duration, Instant};
use windows_sys::Win32::Foundation::{HANDLE_FLAG_INHERIT, SetHandleInformation};
use windows_sys::Win32::Networking::WinSock::{
    AF_UNIX, INVALID_SOCKET, POLLRDNORM, SIO_AF_UNIX_GETPEERPID, SOCK_STREAM, SOCKADDR_UN,
    SOCKET_ERROR, WSA_FLAG_NO_HANDLE_INHERIT, WSA_FLAG_OVERLAPPED, WSADATA, WSAEMFILE, WSAENOBUFS,
    WSAIoctl, WSAPOLLFD, WSAPoll, WSASocketW, WSAStartup, accept as accept_raw, bind,
    connect as connect_raw, listen,
};

/// How often a wait for sockets also looks at a process.
const GLANCE: Duration = Duration::from_millis(50);

/// `poll` with no limit in milliseconds.
const FOREVER: i32 = -1;

fn socket() -> io::Result<OwnedSocket> {
    static STARTED: LazyLock<i32> = LazyLock::new(|| {
        // SAFETY: the structure is plain data for which zero is valid.
        unsafe {
            let mut data: WSADATA = std::mem::zeroed();
            WSAStartup(0x202, &raw mut data)
        }
    });
    if *STARTED != 0 {
        return Err(io::Error::from_raw_os_error(*STARTED));
    }
    let flags = WSA_FLAG_OVERLAPPED | WSA_FLAG_NO_HANDLE_INHERIT;
    // SAFETY: the call takes no pointers here. Nothing else owns the result.
    unsafe {
        let socket = WSASocketW(AF_UNIX.into(), SOCK_STREAM, 0, std::ptr::null(), 0, flags);
        if socket == INVALID_SOCKET {
            return Err(io::Error::last_os_error());
        }
        Ok(OwnedSocket::from_raw_socket(socket as u64))
    }
}

fn address(path: &Path) -> io::Result<SOCKADDR_UN> {
    let mut address = SOCKADDR_UN {
        sun_family: AF_UNIX,
        sun_path: [0; 108],
    };
    let path = path.to_str().ok_or(ErrorKind::InvalidInput)?.as_bytes();
    if path.len() >= address.sun_path.len() {
        return Err(io::Error::new(
            ErrorKind::InvalidInput,
            "the folder for local data of this user has too long a path",
        ));
    }
    for (to, from) in address.sun_path.iter_mut().zip(path) {
        *to = *from as i8;
    }
    Ok(address)
}

fn checked(result: i32) -> io::Result<()> {
    if result == SOCKET_ERROR {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

pub struct Socket(OwnedSocket);

impl Socket {
    pub fn bind(path: &Path) -> io::Result<Self> {
        let socket = socket()?;
        let (address, size) = (address(path)?, size_of::<SOCKADDR_UN>() as i32);
        let number = socket.as_raw_socket() as usize;
        // SAFETY: the address is valid for its size and the socket is live.
        unsafe {
            checked(bind(number, (&raw const address).cast(), size))?;
            checked(listen(number, 128))?;
        }
        Ok(Self(socket))
    }
}

pub fn connect(path: &Path) -> io::Result<Stream> {
    let socket = socket()?;
    let (address, size) = (address(path)?, size_of::<SOCKADDR_UN>() as i32);
    let number = socket.as_raw_socket() as usize;
    // SAFETY: the address is valid for its size and the socket is live.
    checked(unsafe { connect_raw(number, (&raw const address).cast(), size) })?;
    Ok(socket.into())
}

/// Wait for a client, but return without one after the limit and when the
/// connection failed in a way that says nothing about the next one.
pub fn accept(listener: &Socket, limit: Duration) -> io::Result<Option<Stream>> {
    let number = listener.0.as_raw_socket() as usize;
    let mut ready = [WSAPOLLFD {
        fd: number,
        events: POLLRDNORM,
        revents: 0,
    }];
    poll(&mut ready, milliseconds(limit))?;
    if ready[0].revents == 0 {
        return Ok(None);
    }
    // SAFETY: no address is asked for. Nothing else owns the new socket.
    let client = unsafe {
        let client = accept_raw(number, std::ptr::null_mut(), std::ptr::null_mut());
        if client == INVALID_SOCKET {
            let error = io::Error::last_os_error();
            return match error.raw_os_error() {
                Some(WSAEMFILE | WSAENOBUFS) => {
                    // The pending connection stays. Avoid spinning while
                    // existing clients release resources.
                    std::thread::sleep(Duration::from_millis(100));
                    Ok(None)
                }
                _ if error.kind() == ErrorKind::ConnectionReset => Ok(None),
                _ => Err(error),
            };
        }
        SetHandleInformation(client as _, HANDLE_FLAG_INHERIT, 0);
        OwnedSocket::from_raw_socket(client as u64)
    };
    Ok(Some(client.into()))
}

/// Two connected ends for this process and a child.
pub fn pair() -> io::Result<(Stream, Stream)> {
    let name = format!("{:032x}", u128::from_ne_bytes(files::random()?));
    let path = super::sockets::folder()?.join(format!("{}.pair", &name[..16]));
    let listener = Socket::bind(&path)?;
    let ends = connect(&path).and_then(|ours| {
        let theirs = accept(&listener, Duration::from_secs(5))?.ok_or(ErrorKind::TimedOut)?;
        Ok((ours, theirs))
    });
    std::fs::remove_file(&path)?;
    let (ours, theirs) = ends?;
    let own = std::process::id() as Pid;
    if peer_process(&ours)? != own || peer_process(&theirs)? != own {
        return Err(ErrorKind::PermissionDenied.into());
    }
    Ok((ours, theirs))
}

fn peer_process(stream: &Stream) -> io::Result<Pid> {
    let (mut pid, mut size) = (0_u32, 0);
    // SAFETY: the results are writable and the socket is borrowed.
    checked(unsafe {
        WSAIoctl(
            stream.as_raw_socket() as usize,
            SIO_AF_UNIX_GETPEERPID,
            std::ptr::null(),
            0,
            (&raw mut pid).cast(),
            size_of::<u32>() as u32,
            &raw mut size,
            std::ptr::null_mut(),
            None,
        )
    })?;
    Ok(pid as Pid)
}

/// The user and the process at the other end.
pub fn peer(stream: &Stream) -> io::Result<(u32, Pid)> {
    let pid = peer_process(stream)?;
    let account = files::account(Handle::of(pid)?.as_raw_handle())?;
    if account != files::own_account() {
        return Err(ErrorKind::PermissionDenied.into());
    }
    Ok((files::user(), pid))
}

pub fn folder() -> io::Result<PathBuf> {
    Ok(files::data_folder()?.join("run"))
}

fn milliseconds(limit: Duration) -> i32 {
    i32::try_from(limit.as_millis()).unwrap_or(i32::MAX)
}

fn poll(sockets: &mut [WSAPOLLFD], timeout: i32) -> io::Result<()> {
    // SAFETY: the slice is valid for its length during the call.
    checked(unsafe { WSAPoll(sockets.as_mut_ptr(), sockets.len() as u32, timeout) })
}

/// Wait until the other end of a connection has closed or half-closed it, or
/// the process has exited. Unread data does not end the wait.
pub fn wait_closed(
    streams: &[&Stream],
    process: Option<&Handle>,
    limit: Option<Duration>,
) -> io::Result<Closed> {
    let mut sockets: Vec<_> = streams
        .iter()
        .map(|stream| WSAPOLLFD {
            fd: stream.as_raw_socket() as usize,
            // Only the end of a connection is reported without being asked for.
            events: 0,
            revents: 0,
        })
        .collect();
    let end = limit.map(|limit| Instant::now() + limit);
    loop {
        let left = end.map(|end| end.saturating_duration_since(Instant::now()));
        let nap = match (left, process) {
            (Some(left), Some(_)) => Some(left.min(GLANCE)),
            (None, Some(_)) => Some(GLANCE),
            (left, None) => left,
        };
        poll(&mut sockets, nap.map_or(FOREVER, milliseconds))?;
        let closed = Closed {
            streams: sockets.iter().map(|socket| socket.revents != 0).collect(),
            process: process.is_some_and(|process| process.wait(Some(Duration::ZERO))),
        };
        if closed.any() || left.is_some_and(|left| left.is_zero()) {
            return Ok(closed);
        }
    }
}
