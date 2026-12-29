//! Open files without following links, and tell whose they are.
use std::ffi::CString;
use std::fs::{File, Metadata, OpenOptions};
use std::io::{self, Seek, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;

pub fn random() -> io::Result<[u8; 16]> {
    let mut bytes = [0; 16];
    getrandom::fill(&mut bytes).map_err(io::Error::other)?;
    Ok(bytes)
}

pub fn user() -> u32 {
    // SAFETY: geteuid has no preconditions.
    unsafe { libc::geteuid() }
}

pub fn is_own(meta: &Metadata) -> bool {
    meta.uid() == user()
}

/// Tells a folder or file from a later one at the same path.
pub fn identity(path: &Path) -> Option<String> {
    let data = std::fs::metadata(path).ok()?;
    Some(format!("{}:{}", data.dev(), data.ino()))
}

/// Refuse a link as the last component, and never wait for a FIFO.
pub fn options() -> OpenOptions {
    let mut options = OpenOptions::new();
    options.custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK);
    options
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

/// Text for a child to read, in a file without a name. Linux keeps it in
/// memory. Other systems write it to a disk, so pass no secrets there.
pub fn unnamed(content: &[u8]) -> io::Result<File> {
    #[cfg(target_os = "linux")]
    // SAFETY: the name is a C string. The new descriptor has no other owner.
    let mut file = unsafe {
        let fd = libc::memfd_create(c"irippybox".as_ptr(), libc::MFD_CLOEXEC);
        if fd < 0 {
            return Err(io::Error::last_os_error());
        }
        File::from_raw_fd(fd)
    };
    #[cfg(not(target_os = "linux"))]
    let mut file = tempfile::tempfile()?;
    file.write_all(content)?;
    file.rewind()?;
    Ok(file)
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
