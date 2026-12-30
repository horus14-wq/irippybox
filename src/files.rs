//! Open files without following links, and tell whose they are.
#[cfg(unix)]
#[path = "files/unix.rs"]
mod system;
#[cfg(windows)]
#[path = "files/windows.rs"]
mod system;

pub use system::*;

use std::fs::File;
use std::io::{self, Seek, Write};

pub fn random() -> io::Result<[u8; 16]> {
    let mut bytes = [0; 16];
    getrandom::fill(&mut bytes).map_err(io::Error::other)?;
    Ok(bytes)
}

/// Text for a child to read, in a file without a name. Linux keeps it in
/// memory. Other systems write it to a disk, so pass no secrets there.
pub fn unnamed(content: &[u8]) -> io::Result<File> {
    #[cfg(target_os = "linux")]
    // SAFETY: the name is a C string. The new descriptor has no other owner.
    let mut file = unsafe {
        use std::os::fd::FromRawFd;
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
