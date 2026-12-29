//! Owners, modes and links as Unix has them.
use std::ffi::{CString, OsStr, OsString};
use std::fs::{DirBuilder, File, Metadata, OpenOptions};
use std::io;
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::ffi::{OsStrExt, OsStringExt};
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt, fchown};
use std::path::Path;

/// What makes a file or folder private, for messages.
pub const PRIVATE_FILE: &str = "mode 0600";
pub const PRIVATE_FOLDER: &str = "mode 0700";

pub fn user() -> u32 {
    // SAFETY: geteuid has no preconditions.
    unsafe { libc::geteuid() }
}

/// Tells a folder or file from a later one at the same path.
pub fn identity(path: &Path) -> Option<String> {
    let data = std::fs::metadata(path).ok()?;
    Some(format!("{}:{}", data.dev(), data.ino()))
}

/// Bytes that a client sent as a path, an argument or a variable.
pub fn from_bytes(bytes: Vec<u8>) -> Option<OsString> {
    Some(OsString::from_vec(bytes))
}

/// Open a file but refuse a link as its last component, and never wait for a
/// FIFO.
pub fn open_with(options: &mut OpenOptions, path: &Path) -> io::Result<File> {
    options
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
}

/// Whether `open_with` found a link.
pub fn is_link(error: &io::Error) -> bool {
    error.raw_os_error() == Some(libc::ELOOP)
}

/// Options that create a file which only this user can read.
pub fn private_options() -> OpenOptions {
    let mut options = OpenOptions::new();
    options.mode(0o600);
    options
}

/// Whether only this user can read and change this ordinary file, under this
/// one name.
pub fn is_private(file: &File) -> io::Result<bool> {
    let meta = file.metadata()?;
    Ok(meta.is_file() && meta.nlink() == 1 && meta.uid() == user() && meta.mode() & 0o777 == 0o600)
}

/// Whether this is a folder, not a link to one, that only this user can enter.
pub fn is_private_folder(path: &Path) -> io::Result<bool> {
    let meta = std::fs::symlink_metadata(path)?;
    Ok(meta.is_dir() && meta.uid() == user() && meta.mode() & 0o777 == 0o700)
}

pub fn create_private_folder(path: &Path, parents: bool) -> io::Result<()> {
    DirBuilder::new()
        .recursive(parents)
        .mode(0o700)
        .create(path)
}

/// Make the names in a folder survive a power failure.
pub fn sync_folder(path: &Path) -> io::Result<()> {
    File::open(path)?.sync_all()
}

/// Wait until no other program changes the files of this folder.
pub fn lock_folder(path: &Path) -> io::Result<File> {
    let folder = File::open(path)?;
    folder.lock()?;
    Ok(folder)
}

/// A file as it was at one moment.
#[derive(Debug, Eq, PartialEq)]
pub struct Stamp {
    file: (u64, u64),
    size: u64,
    changed: [i64; 4],
}

impl Stamp {
    pub fn of(file: &File) -> io::Result<Self> {
        let meta = file.metadata()?;
        Ok(Self {
            file: (meta.dev(), meta.ino()),
            size: meta.size(),
            changed: [
                meta.mtime(),
                meta.mtime_nsec(),
                meta.ctime(),
                meta.ctime_nsec(),
            ],
        })
    }
}

/// Who owns a file and who can use it. A replacement has to keep that.
#[derive(Debug)]
pub struct Access(Metadata);

impl Access {
    pub fn of(file: &File) -> io::Result<Self> {
        file.metadata().map(Self)
    }

    /// Under how many names the file can be found.
    pub fn links(&self) -> u64 {
        self.0.nlink()
    }

    /// Whether this is the same file with the same owner and mode.
    pub fn is_same(&self, other: &Self) -> bool {
        let parts = |meta: &Metadata| (meta.dev(), meta.ino(), meta.mode(), meta.uid(), meta.gid());
        parts(&self.0) == parts(&other.0)
    }

    pub fn apply(&self, file: &File) -> io::Result<()> {
        let now = file.metadata()?;
        if now.uid() != self.0.uid() || now.gid() != self.0.gid() {
            fchown(file, Some(self.0.uid()), Some(self.0.gid()))?;
        }
        file.set_permissions(self.0.permissions())
    }
}

/// The kind of a file and who can use it, as a number.
pub fn mode(meta: &Metadata) -> u32 {
    meta.mode()
}

/// The folder this process works in.
pub fn here() -> io::Result<File> {
    File::open(".")
}

/// Open one component inside an open folder to read it. Links are refused.
pub fn open_at(parent: &File, name: &str, directory: bool) -> io::Result<File> {
    component(parent, name, directory, libc::O_RDONLY | libc::O_NONBLOCK)
}

/// Like `open_at`, but only to look at the metadata. This needs no permission
/// to read the file and has no effect on a FIFO or device.
#[cfg(target_os = "linux")]
pub fn look_at(parent: &File, name: &str, directory: bool) -> io::Result<File> {
    component(parent, name, directory, libc::O_PATH)
}

/// Like `open_at`. Where Linux only looks at a file, macOS has to open it.
#[cfg(target_os = "macos")]
pub fn look_at(parent: &File, name: &str, directory: bool) -> io::Result<File> {
    component(parent, name, directory, libc::O_EVTONLY | libc::O_NONBLOCK)
}

fn component(parent: &File, name: &str, directory: bool, access: i32) -> io::Result<File> {
    let name = CString::new(name)?;
    let kind = if directory { libc::O_DIRECTORY } else { 0 };
    let flags = access | kind | libc::O_CLOEXEC | libc::O_NOFOLLOW;
    // SAFETY: the parent descriptor and the name live through the call. The
    // new descriptor has no other owner.
    unsafe {
        let fd = libc::openat(parent.as_raw_fd(), name.as_ptr(), flags);
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(File::from_raw_fd(fd))
    }
}

/// The working directory already has only one name.
pub fn settle() {}

/// A folder can be removed while a process works in it.
pub fn leave() {}

/// The bytes that stand for a path in the archive.
pub fn bytes(path: &OsStr) -> &[u8] {
    path.as_bytes()
}
