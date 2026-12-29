//! What Linux and macOS have in common.
use std::io::{self, ErrorKind};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixListener;
pub use std::os::unix::net::UnixStream as Stream;
use std::time::{Duration, Instant};

/// Two connected ends for this process and a child.
pub fn pair() -> io::Result<(Stream, Stream)> {
    Stream::pair()
}

/// Wait for a client, but return without one after the limit and when the
/// connection failed in a way that says nothing about the next one.
pub(super) fn accept(listener: &UnixListener, limit: Duration) -> io::Result<Option<Stream>> {
    let ready = poll(&mut [readable(listener)], Some(limit))
        .and_then(|ready| ready.then(|| listener.accept()).transpose());
    match ready {
        Ok(client) => Ok(client.map(|(stream, _)| stream)),
        Err(error)
            if matches!(
                error.kind(),
                ErrorKind::ConnectionAborted | ErrorKind::Interrupted | ErrorKind::WouldBlock
            ) =>
        {
            Ok(None)
        }
        Err(error)
            if matches!(
                error.raw_os_error(),
                Some(libc::EMFILE | libc::ENFILE | libc::ENOBUFS | libc::ENOMEM)
            ) =>
        {
            // The pending connection keeps the listener readable. Avoid
            // spinning while existing clients release resources.
            std::thread::sleep(Duration::from_millis(100));
            Ok(None)
        }
        Err(error) => Err(error),
    }
}

pub fn readable(source: &impl AsRawFd) -> libc::pollfd {
    libc::pollfd {
        fd: source.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    }
}

/// Whether one of these is ready. The caller keeps the descriptors open.
pub fn poll(fds: &mut [libc::pollfd], limit: Option<Duration>) -> io::Result<bool> {
    let end = limit.map(|limit| Instant::now() + limit);
    loop {
        let timeout = end.map_or(-1, |end| {
            let left = end.saturating_duration_since(Instant::now());
            i32::try_from(left.as_millis()).unwrap_or(i32::MAX)
        });
        // SAFETY: the slice is valid for its length during the call.
        let n = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, timeout) };
        if n >= 0 {
            return Ok(n > 0);
        }
        let error = io::Error::last_os_error();
        if error.kind() != ErrorKind::Interrupted {
            return Err(error);
        }
    }
}
