//! Abstract Linux sockets, which need no file.
use super::{Closed, Stream, poll, readable, unix};
use crate::process::{Handle, Pid};
use std::io::{self, ErrorKind};
use std::os::fd::AsRawFd;
use std::os::linux::net::SocketAddrExt;
use std::os::unix::net::{SocketAddr, UnixListener};
use std::time::Duration;

#[derive(Clone, Debug)]
pub struct Address(String);

impl Address {
    pub fn new(name: String) -> Self {
        Self(name)
    }

    /// Without a listener this fails with `ConnectionRefused`.
    pub fn connect(&self) -> io::Result<Stream> {
        Stream::connect_addr(&SocketAddr::from_abstract_name(&self.0)?)
    }

    /// With another listener this fails with `AddrInUse`.
    pub fn bind(&self) -> io::Result<Listener> {
        let address = SocketAddr::from_abstract_name(&self.0)?;
        UnixListener::bind_addr(&address).map(Listener)
    }
}

pub struct Listener(UnixListener);

impl Listener {
    /// Wait for a client, but return without one after the limit and when the
    /// connection failed in a way that says nothing about the next one.
    pub fn accept(&self, limit: Duration) -> io::Result<Option<Stream>> {
        unix::accept(&self.0, limit)
    }
}

/// The user and the process at the other end.
pub fn peer(stream: &Stream) -> io::Result<(u32, Pid)> {
    let mut cred = libc::ucred {
        pid: 0,
        uid: 0,
        gid: 0,
    };
    let mut len = size_of::<libc::ucred>() as libc::socklen_t;
    // SAFETY: cred and len are writable and the socket is borrowed for this call.
    let rc = unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            (&raw mut cred).cast(),
            &mut len,
        )
    };
    if rc != 0 {
        return Err(io::Error::last_os_error());
    }
    if len as usize != size_of::<libc::ucred>() {
        return Err(ErrorKind::InvalidData.into());
    }
    Ok((cred.uid, cred.pid))
}

/// The addresses of this user on which a session listens.
pub fn listening() -> io::Result<Vec<String>> {
    Ok(listeners(&std::fs::read_to_string("/proc/net/unix")?))
}

/// Connections to a session show the same address, also for a moment after it
/// has stopped, but without the flag of a listener.
fn listeners(table: &str) -> Vec<String> {
    let marker = format!("@irippybox.{}.", crate::files::user());
    let mut names: Vec<_> = table
        .lines()
        .filter_map(|line| {
            let mut columns = line.split_whitespace();
            (columns.nth(3)? == "00010000").then_some(())?;
            let name = columns.nth(3)?;
            name.starts_with(&marker).then(|| name[1..].to_owned())
        })
        .collect();
    names.sort_unstable();
    names.dedup();
    names
}

#[test]
fn only_listening_sockets_are_sessions() {
    let uid = crate::files::user();
    let row = |flags: &str, name: &str| {
        format!("0000000000000000: 00000002 00000000 {flags} 0001 01 12345 {name}\n")
    };
    let table = [
        "Num       RefCount Protocol Flags    Type St Inode Path\n".to_owned(),
        row("00010000", &format!("@irippybox.{uid}.0123.live")),
        row("00000000", &format!("@irippybox.{uid}.0123.gone")),
        row("00010000", "@irippybox.9.0123.other"),
        row("00010000", ""),
    ]
    .concat();
    assert_eq!(listeners(&table), [format!("irippybox.{uid}.0123.live")]);
}

/// Wait until the other end of a connection has closed or half-closed it, or
/// the process has exited. Unread data does not end the wait.
pub fn wait_closed(
    streams: &[&Stream],
    process: Option<&Handle>,
    limit: Option<Duration>,
) -> io::Result<Closed> {
    let mut fds: Vec<_> = streams
        .iter()
        .map(|stream| libc::pollfd {
            events: libc::POLLRDHUP,
            ..readable(*stream)
        })
        .chain(process.map(readable))
        .collect();
    poll(&mut fds, limit)?;
    let mut closed = fds.iter().map(|fd| fd.revents != 0);
    Ok(Closed {
        streams: closed.by_ref().take(streams.len()).collect(),
        process: closed.next().unwrap_or(false),
    })
}
