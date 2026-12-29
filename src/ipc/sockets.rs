//! Socket files in a private folder of the user. A path can have only about
//! 100 bytes, so a socket has a short name. The name of a lock file beside it
//! holds the address. The lock lasts as long as its listener, including after
//! crashes.
use super::Stream;
use super::system::{self, Socket};
use crate::files;
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{self, ErrorKind};
use std::path::PathBuf;
use std::time::Duration;

#[derive(Clone, Debug)]
pub struct Address(String);

impl Address {
    pub fn new(name: String) -> Self {
        Self(name)
    }

    /// The names of the socket and of its lock.
    fn files(&self) -> io::Result<[PathBuf; 2]> {
        let digest = &format!("{:x}", Sha256::digest(&self.0))[..16];
        let folder = folder()?;
        Ok([
            folder.join(format!("{digest}.sock")),
            folder.join(format!("{digest}.{}.lock", self.0)),
        ])
    }

    /// Without a listener this fails with `ConnectionRefused`.
    pub fn connect(&self) -> io::Result<Stream> {
        let [socket, _] = self.files()?;
        system::connect(&socket).map_err(|error| match error.kind() {
            ErrorKind::NotFound => ErrorKind::ConnectionRefused.into(),
            _ => error,
        })
    }

    /// With another listener this fails with `AddrInUse`.
    pub fn bind(&self) -> io::Result<Listener> {
        let files = self.files()?;
        let _changing = files::lock_folder(&folder()?)?;
        if clean()?.contains(&self.0) {
            return Err(ErrorKind::AddrInUse.into());
        }
        let lock = files::open_with(
            files::private_options().write(true).create_new(true),
            &files[1],
        )?;
        lock.lock()?;
        let socket = Socket::bind(&files[0])?;
        Ok(Listener {
            socket,
            lock,
            files,
        })
    }
}

pub struct Listener {
    socket: Socket,
    lock: File,
    files: [PathBuf; 2],
}

impl Listener {
    /// Wait for a client, but return without one after the limit and when the
    /// connection failed in a way that says nothing about the next one.
    pub fn accept(&self, limit: Duration) -> io::Result<Option<Stream>> {
        system::accept(&self.socket, limit)
    }
}

impl Drop for Listener {
    fn drop(&mut self) {
        if let Ok(_changing) = folder().and_then(|folder| files::lock_folder(&folder)) {
            remove(&self.files);
            let _ = self.lock.unlock();
        }
    }
}

fn remove(files: &[PathBuf; 2]) {
    for file in files {
        let _ = fs::remove_file(file);
    }
}

/// Return the addresses in use and remove what crashed listeners left behind.
/// The caller holds the lock of the folder.
fn clean() -> io::Result<Vec<String>> {
    let mut names = Vec::new();
    for entry in fs::read_dir(folder()?)? {
        let path = entry?.path();
        let name = path.file_name().and_then(|name| name.to_str());
        let Some((digest, name)) = name
            .and_then(|name| name.strip_suffix(".lock"))
            .and_then(|name| name.split_once('.'))
        else {
            continue;
        };
        let lock = files::open_with(files::private_options().read(true), &path)?;
        if lock.try_lock().is_ok() {
            remove(&[path.with_file_name(format!("{digest}.sock")), path]);
        } else {
            names.push(name.to_owned());
        }
    }
    Ok(names)
}

pub(super) fn folder() -> io::Result<PathBuf> {
    let folder = system::folder()?;
    if !files::is_private_folder(&folder).unwrap_or(false) {
        match files::create_private_folder(&folder, true) {
            Err(error) if error.kind() != ErrorKind::AlreadyExists => return Err(error),
            _ => {}
        }
        if !files::is_private_folder(&folder)? {
            return Err(io::Error::other(format!(
                "{} must be a directory owned by this user with {}",
                folder.display(),
                files::PRIVATE_FOLDER
            )));
        }
    }
    Ok(folder)
}

/// The addresses of this user on which a session listens.
pub fn listening() -> io::Result<Vec<String>> {
    let marker = format!("irippybox.{}.", files::user());
    let _changing = files::lock_folder(&folder()?)?;
    let mut names = clean()?;
    names.retain(|name| name.starts_with(&marker));
    names.sort_unstable();
    Ok(names)
}
