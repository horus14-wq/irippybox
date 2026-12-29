//! Connections between a session and its clients on this computer. An address
//! disappears with the process that listens there, including after crashes.
#[cfg(target_os = "linux")]
#[path = "ipc/linux.rs"]
mod system;
#[cfg(target_os = "macos")]
#[path = "ipc/macos.rs"]
mod system;

pub use system::{Address, Listener, listening, wait_closed};

use std::io::{self, ErrorKind};
use std::os::fd::AsRawFd;
use std::os::unix::net::UnixListener;
pub use std::os::unix::net::UnixStream as Stream;
use std::time::{Duration, Instant};

/// Which ends had closed when a wait returned. None of them means a timeout.
#[derive(Debug, Default, Eq, PartialEq)]
pub struct Closed {
    pub streams: Vec<bool>,
    pub process: bool,
}

impl Closed {
    pub fn any(&self) -> bool {
        self.process || self.streams.contains(&true)
    }
}

/// Whether the other end has closed its connection or given up its request.
pub fn disconnected(stream: &Stream) -> io::Result<bool> {
    Ok(wait_closed(&[stream], None, Some(Duration::ZERO))?.any())
}

/// The process at the other end, which must belong to this user.
pub fn check_peer(stream: &Stream) -> anyhow::Result<crate::process::Pid> {
    match system::peer(stream) {
        Ok((user, pid)) if user == crate::files::user() => Ok(pid),
        _ => anyhow::bail!("session peer has a different uid or could not be verified"),
    }
}

/// Wait for a client, but return without one after the limit and when the
/// connection failed in a way that says nothing about the next one.
fn accept(listener: &UnixListener, limit: Duration) -> io::Result<Option<Stream>> {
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

#[test]
fn a_wait_tells_a_half_closed_connection_from_unread_data() {
    use std::io::Write;
    let (ours, mut theirs) = Stream::pair().unwrap();
    let (other, _kept) = Stream::pair().unwrap();
    assert!(!disconnected(&ours).unwrap());
    theirs.write_all(b"unread").unwrap();
    assert!(!disconnected(&ours).unwrap());
    theirs.shutdown(std::net::Shutdown::Write).unwrap();
    let closed = wait_closed(&[&other, &ours], None, None).unwrap();
    assert_eq!(closed.streams, [false, true]);
    assert!(!closed.process);
}

#[test]
fn a_wait_notices_the_end_of_a_process() {
    let mut child = std::process::Command::new("sleep")
        .arg("30")
        .spawn()
        .unwrap();
    let handle = crate::process::Handle::of(child.id() as i32).unwrap();
    let (ours, _theirs) = Stream::pair().unwrap();
    let wait = |limit| wait_closed(&[&ours], Some(&handle), limit).unwrap();
    assert!(!wait(Some(std::time::Duration::from_millis(20))).any());
    child.kill().unwrap();
    let closed = wait(None);
    assert!(closed.process && !closed.streams[0]);
    child.wait().unwrap();
}

#[test]
fn an_address_has_one_listener_and_goes_away_with_it() {
    let name = format!(
        "irippybox.{}.test-{}",
        crate::files::user(),
        std::process::id()
    );
    let address = Address::new(name.clone());
    let refused = |error: io::Error| error.kind() == io::ErrorKind::ConnectionRefused;
    assert!(address.connect().is_err_and(refused));
    let listener = address.bind().unwrap();
    assert!(
        address
            .bind()
            .is_err_and(|error| error.kind() == io::ErrorKind::AddrInUse)
    );
    assert!(listening().unwrap().contains(&name));
    let limit = std::time::Duration::from_secs(5);
    let client = address.connect().unwrap();
    let server = listener.accept(limit).unwrap().unwrap();
    assert_eq!(check_peer(&client).unwrap(), std::process::id() as i32);
    assert_eq!(check_peer(&server).unwrap(), std::process::id() as i32);
    let short = std::time::Duration::from_millis(1);
    assert!(listener.accept(short).unwrap().is_none());
    drop(listener);
    // A child that another test starts now has a copy until it runs its program.
    crate::process::until(|| address.connect().is_err_and(refused));
    crate::process::until(|| !listening().unwrap().contains(&name));
}
