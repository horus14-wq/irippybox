//! Peers and the end of connections as macOS reports them.
pub(super) use super::unix::accept;
use super::{Closed, Stream};
use crate::files;
use crate::process::{Handle, Pid};
use std::ffi::{CStr, OsStr};
use std::io::{self, ErrorKind};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
pub use std::os::unix::net::UnixListener as Socket;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

pub fn connect(path: &Path) -> io::Result<Stream> {
    Stream::connect(path)
}

/// Agents can set HOME for their commands, which must still find a session.
/// So this asks the user database.
pub fn folder() -> io::Result<PathBuf> {
    let mut data = vec![0; 16 * 1024];
    // SAFETY: the structure is plain data for which zero is valid. The strings
    // in it point into the buffer, which outlives them.
    let home = unsafe {
        let mut user: libc::passwd = std::mem::zeroed();
        let mut found = std::ptr::null_mut();
        let (buffer, size) = (data.as_mut_ptr(), data.len());
        let status = libc::getpwuid_r(files::user(), &raw mut user, buffer, size, &raw mut found);
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status));
        }
        if found.is_null() {
            return Err(io::Error::other("this user has no home directory"));
        }
        PathBuf::from(OsStr::from_bytes(CStr::from_ptr(user.pw_dir).to_bytes()))
    };
    Ok(home.join(".irippybox/run"))
}

/// The user and the process at the other end.
pub fn peer(stream: &Stream) -> io::Result<(u32, Pid)> {
    let (mut user, mut group, mut pid) = (0, 0, 0);
    let mut size = size_of::<Pid>() as libc::socklen_t;
    // SAFETY: all results are writable and the socket is borrowed.
    let failed = unsafe {
        libc::getpeereid(stream.as_raw_fd(), &raw mut user, &raw mut group) != 0
            || libc::getsockopt(
                stream.as_raw_fd(),
                libc::SOL_LOCAL,
                libc::LOCAL_PEERPID,
                (&raw mut pid).cast(),
                &raw mut size,
            ) != 0
    };
    if failed {
        return Err(io::Error::last_os_error());
    }
    Ok((user, pid))
}

/// Wait until the other end of a connection has closed or half-closed it, or
/// the process has exited. Unread data does not end the wait.
pub fn wait_closed(
    streams: &[&Stream],
    process: Option<&Handle>,
    limit: Option<Duration>,
) -> io::Result<Closed> {
    // SAFETY: the call returns a new descriptor without another owner.
    let queue = unsafe {
        let fd = libc::kqueue();
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        OwnedFd::from_raw_fd(fd)
    };
    let sources = streams.iter().map(|stream| stream.as_raw_fd());
    let mut changes: Vec<_> = sources
        .chain(process.map(AsRawFd::as_raw_fd))
        .enumerate()
        .map(|(index, fd)| libc::kevent {
            ident: fd as usize,
            filter: libc::EVFILT_READ,
            // Report data once when it arrives, not for as long as it is unread.
            flags: libc::EV_ADD | libc::EV_CLEAR,
            fflags: 0,
            data: 0,
            udata: index as *mut libc::c_void,
        })
        .collect();
    let mut events = changes.clone();
    let mut closed = Closed {
        streams: vec![false; streams.len()],
        process: false,
    };
    let end = limit.map(|limit| Instant::now() + limit);
    loop {
        let left = end.map(|end| end.saturating_duration_since(Instant::now()));
        let timeout = left.map(|left| libc::timespec {
            tv_sec: left.as_secs() as libc::time_t,
            tv_nsec: libc::c_long::from(left.subsec_nanos()),
        });
        // SAFETY: both lists and the timeout are valid for their lengths. The
        // caller keeps the descriptors open.
        let count = unsafe {
            libc::kevent(
                queue.as_raw_fd(),
                changes.as_ptr(),
                changes.len() as libc::c_int,
                events.as_mut_ptr(),
                events.len() as libc::c_int,
                timeout.as_ref().map_or(std::ptr::null(), |time| time),
            )
        };
        if count < 0 {
            let error = io::Error::last_os_error();
            if error.kind() != ErrorKind::Interrupted {
                return Err(error);
            }
            continue;
        }
        changes.clear();
        for event in &events[..count as usize] {
            if event.flags & libc::EV_ERROR != 0 {
                return Err(io::Error::from_raw_os_error(event.data as i32));
            }
            match closed.streams.get_mut(event.udata as usize) {
                Some(stream) => *stream |= event.flags & libc::EV_EOF != 0,
                None => closed.process = true,
            }
        }
        if closed.any() || left.is_some_and(|left| left.is_zero()) {
            return Ok(closed);
        }
    }
}
