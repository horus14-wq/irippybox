//! Socket files in a private folder of the user. A path can have only about
//! 100 bytes, so a file has a short name and a lock file beside it holds the
//! address. The lock lasts as long as its listener, including after crashes.
use super::{Closed, Stream};
use crate::files;
use crate::process::{Handle, Pid};
use sha2::{Digest, Sha256};
use std::ffi::{CStr, OsStr};
use std::fs::{self, DirBuilder, File};
use std::io::{self, ErrorKind, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

#[derive(Clone, Debug)]
pub struct Address(String);

impl Address {
    pub fn new(name: String) -> Self {
        Self(name)
    }

    fn file(&self) -> io::Result<PathBuf> {
        let digest = format!("{:x}", Sha256::digest(&self.0));
        Ok(folder()?.join(&digest[..16]))
    }

    /// Without a listener this fails with `ConnectionRefused`.
    pub fn connect(&self) -> io::Result<Stream> {
        Stream::connect(self.file()?.with_extension("sock")).map_err(|error| match error.kind() {
            ErrorKind::NotFound => ErrorKind::ConnectionRefused.into(),
            _ => error,
        })
    }

    /// With another listener this fails with `AddrInUse`.
    pub fn bind(&self) -> io::Result<Listener> {
        let file = self.file()?;
        let _changing = locked_folder()?;
        if clean()?.contains(&self.0) {
            return Err(ErrorKind::AddrInUse.into());
        }
        let mut lock = files::options()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(file.with_extension("lock"))?;
        lock.lock()?;
        lock.write_all(self.0.as_bytes())?;
        let socket = UnixListener::bind(file.with_extension("sock"))?;
        Ok(Listener { socket, lock, file })
    }
}

pub struct Listener {
    socket: UnixListener,
    lock: File,
    file: PathBuf,
}

impl Listener {
    /// Wait for a client, but return without one after the limit and when the
    /// connection failed in a way that says nothing about the next one.
    pub fn accept(&self, limit: Duration) -> io::Result<Option<Stream>> {
        super::accept(&self.socket, limit)
    }
}

impl Drop for Listener {
    fn drop(&mut self) {
        if let Ok(_changing) = locked_folder() {
            remove(&self.file);
            let _ = self.lock.unlock();
        }
    }
}

fn remove(file: &Path) {
    for extension in ["sock", "lock"] {
        let _ = fs::remove_file(file.with_extension(extension));
    }
}

/// Return the addresses in use and remove what crashed listeners left behind.
/// The caller holds the lock of the folder.
fn clean() -> io::Result<Vec<String>> {
    let mut names = Vec::new();
    for entry in fs::read_dir(folder()?)? {
        let path = entry?.path();
        if path.extension() != Some(OsStr::new("lock")) {
            continue;
        }
        let mut lock = files::options().read(true).open(&path)?;
        if lock.try_lock().is_ok() {
            remove(&path);
        } else {
            let mut name = String::new();
            lock.read_to_string(&mut name)?;
            names.push(name);
        }
    }
    Ok(names)
}

/// Whoever adds, removes or tests files here holds this lock.
fn locked_folder() -> io::Result<File> {
    let folder = File::open(folder()?)?;
    folder.lock()?;
    Ok(folder)
}

/// Agents can set HOME for their commands, which must still find a session.
/// So this asks the user database.
fn folder() -> io::Result<PathBuf> {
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
    let folder = home.join(".irippybox/run");
    let private =
        |meta: &fs::Metadata| meta.is_dir() && files::is_own(meta) && meta.mode() & 0o777 == 0o700;
    if !fs::symlink_metadata(&folder).is_ok_and(|meta| private(&meta)) {
        DirBuilder::new()
            .recursive(true)
            .mode(0o700)
            .create(&folder)?;
        if !private(&fs::symlink_metadata(&folder)?) {
            return Err(io::Error::other(format!(
                "{} must be a directory owned by this user with mode 0700",
                folder.display()
            )));
        }
    }
    Ok(folder)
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

/// The addresses of this user on which a session listens.
pub fn listening() -> io::Result<Vec<String>> {
    let marker = format!("irippybox.{}.", files::user());
    let _changing = locked_folder()?;
    let mut names = clean()?;
    names.retain(|name| name.starts_with(&marker));
    names.sort_unstable();
    Ok(names)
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
