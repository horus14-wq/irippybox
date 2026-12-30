//! Owners, access lists and links as Windows has them.
use std::ffi::{OsStr, OsString, c_void};
use std::fs::{File, Metadata, OpenOptions};
use std::io;
use std::os::windows::ffi::{OsStrExt, OsStringExt};
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
use std::path::{Component, Path, PathBuf};
use std::ptr::null_mut;
use std::sync::LazyLock;
use windows_sys::Win32::Foundation::{ERROR_STOPPED_ON_SYMLINK, HANDLE, LocalFree};
use windows_sys::Win32::Security::Authorization::{
    ConvertSidToStringSidW, ConvertStringSecurityDescriptorToSecurityDescriptorW, GetSecurityInfo,
    SDDL_REVISION_1, SE_FILE_OBJECT,
};
use windows_sys::Win32::Security::{
    ACCESS_ALLOWED_ACE, ACE_HEADER, DACL_SECURITY_INFORMATION, GetAce, GetLengthSid,
    GetTokenInformation, OWNER_SECURITY_INFORMATION, PSID, SECURITY_ATTRIBUTES, TOKEN_QUERY,
    TOKEN_USER, TokenUser,
};
use windows_sys::Win32::Storage::FileSystem::{
    BY_HANDLE_FILE_INFORMATION, CreateDirectoryW, FILE_BASIC_INFO, FILE_FLAG_BACKUP_SEMANTICS,
    FILE_FLAG_OPEN_REPARSE_POINT, FILE_READ_ATTRIBUTES, FileBasicInfo, GetFileInformationByHandle,
    GetFileInformationByHandleEx, GetFinalPathNameByHandleW,
};
use windows_sys::Win32::System::Com::CoTaskMemFree;
use windows_sys::Win32::System::Threading::{GetCurrentProcess, OpenProcessToken};
use windows_sys::Win32::UI::Shell::{FOLDERID_LocalAppData, KF_FLAG_CREATE, SHGetKnownFolderPath};

/// What makes a file or folder private, for messages.
pub const PRIVATE_FILE: &str = "no access for others";
pub const PRIVATE_FOLDER: &str = "no access for others";

/// The system, the administrators, and whoever owns or creates a file. Their
/// access takes nothing from the privacy of a file.
const TRUSTED: [&[u8]; 4] = [
    &[1, 1, 0, 0, 0, 0, 0, 5, 18, 0, 0, 0],
    &[1, 2, 0, 0, 0, 0, 0, 5, 32, 0, 0, 0, 32, 2, 0, 0],
    &[1, 1, 0, 0, 0, 0, 0, 3, 0, 0, 0, 0],
    &[1, 1, 0, 0, 0, 0, 0, 3, 4, 0, 0, 0],
];

pub fn wide(text: &OsStr) -> Vec<u16> {
    text.encode_wide().chain([0]).collect()
}

/// The text up to the first zero.
///
/// # Safety
/// The pointer must refer to such a text.
unsafe fn from_wide(text: *const u16) -> OsString {
    // SAFETY: the caller promises that a zero follows.
    unsafe {
        let length = (0..).take_while(|at| *text.add(*at) != 0).count();
        OsString::from_wide(std::slice::from_raw_parts(text, length))
    }
}

/// Copy an account number out of a structure of Windows.
///
/// # Safety
/// The pointer must refer to a valid one.
unsafe fn copy(sid: PSID) -> Vec<u8> {
    // SAFETY: a valid number tells its own length.
    unsafe { std::slice::from_raw_parts(sid.cast(), GetLengthSid(sid) as usize) }.to_vec()
}

/// The account that a process runs as.
pub fn account(process: HANDLE) -> io::Result<Vec<u8>> {
    let mut token = null_mut();
    // At most 68 bytes follow the structure. The numbers align it.
    let mut data = [0_u64; 16];
    let mut size = 0;
    // SAFETY: the handle is live and all results are writable. The structure
    // points into the buffer, which outlives it.
    unsafe {
        if OpenProcessToken(process, TOKEN_QUERY, &raw mut token) == 0 {
            return Err(io::Error::last_os_error());
        }
        let token = OwnedHandle::from_raw_handle(token);
        if GetTokenInformation(
            token.as_raw_handle(),
            TokenUser,
            data.as_mut_ptr().cast(),
            size_of_val(&data) as u32,
            &raw mut size,
        ) == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(copy((*data.as_ptr().cast::<TOKEN_USER>()).User.Sid))
    }
}

pub fn own_account() -> &'static [u8] {
    static OWN: LazyLock<Vec<u8>> = LazyLock::new(|| {
        // SAFETY: the pseudo handle of this process is always valid.
        account(unsafe { GetCurrentProcess() }).unwrap_or_default()
    });
    &OWN
}

/// The last part of the account number, which tells local users apart.
pub fn user() -> u32 {
    let number = own_account().last_chunk().copied();
    u32::from_le_bytes(number.unwrap_or_default())
}

/// Agents can change the variables of their commands, which must still find a
/// session. So this asks Windows, for which only `USERPROFILE` matters. Under
/// another one the folder can be missing, and Windows then creates it.
pub fn data_folder() -> io::Result<PathBuf> {
    let mut path = null_mut();
    // SAFETY: the result is a text that this has to release in every case.
    unsafe {
        let status = SHGetKnownFolderPath(
            &FOLDERID_LocalAppData,
            KF_FLAG_CREATE as u32,
            null_mut(),
            &raw mut path,
        );
        let folder = (status == 0).then(|| PathBuf::from(from_wide(path)));
        CoTaskMemFree(path.cast());
        Ok(folder
            .ok_or_else(|| io::Error::other("this user has no folder for local data"))?
            .join("irippybox"))
    }
}

/// Tells a folder or file from a later one at the same path.
pub fn identity(path: &Path) -> Option<String> {
    let mut options = OpenOptions::new();
    options
        .access_mode(FILE_READ_ATTRIBUTES)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS);
    let data = information(&options.open(path).ok()?).ok()?;
    let (volume, number) = number(&data);
    Some(format!("{volume}:{number}"))
}

fn information(file: &File) -> io::Result<BY_HANDLE_FILE_INFORMATION> {
    // SAFETY: the structure is plain data for which zero is valid, and the
    // handle is live.
    unsafe {
        let mut data = std::mem::zeroed();
        if GetFileInformationByHandle(file.as_raw_handle(), &raw mut data) == 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(data)
    }
}

fn number(data: &BY_HANDLE_FILE_INFORMATION) -> (u64, u64) {
    let index = u64::from(data.nFileIndexHigh) << 32 | u64::from(data.nFileIndexLow);
    (data.dwVolumeSerialNumber.into(), index)
}

/// Text that a client sent as bytes. Windows has no other paths and arguments.
pub fn from_bytes(bytes: Vec<u8>) -> Option<OsString> {
    String::from_utf8(bytes).ok().map(OsString::from)
}

/// Open a file but refuse a link as its last component.
pub fn open_with(options: &mut OpenOptions, path: &Path) -> io::Result<File> {
    let file = options
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)?;
    no_link(file)
}

fn no_link(file: File) -> io::Result<File> {
    // Files in a cloud folder are reparse points too, but not links.
    if file.metadata()?.file_type().is_symlink() {
        return Err(io::Error::from_raw_os_error(
            ERROR_STOPPED_ON_SYMLINK as i32,
        ));
    }
    Ok(file)
}

/// Whether `open_with` found a link.
pub fn is_link(error: &io::Error) -> bool {
    error.raw_os_error() == Some(ERROR_STOPPED_ON_SYMLINK as i32)
}

/// Options for a new file, which gets the access list of its private folder.
pub fn private_options() -> OpenOptions {
    OpenOptions::new()
}

/// Whether only this user can read and change this ordinary file, under this
/// one name.
pub fn is_private(file: &File) -> io::Result<bool> {
    Ok(file.metadata()?.is_file()
        && information(file)?.nNumberOfLinks == 1
        && excludes_others(file)?)
}

/// Whether this is a folder, not a link to one, that only this user can enter.
pub fn is_private_folder(path: &Path) -> io::Result<bool> {
    let folder = OpenOptions::new()
        .read(true)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)?;
    Ok(folder.metadata()?.is_dir() && excludes_others(&folder)?)
}

/// Whether the access list names nobody but this user and those with power
/// over every file anyway.
fn excludes_others(file: &File) -> io::Result<bool> {
    let harmless = |sid: &[u8]| sid == own_account() || TRUSTED.contains(&sid);
    let (mut owner, mut list, mut descriptor) = (null_mut(), null_mut(), null_mut());
    // SAFETY: the handle is live and all results are writable. The owner and
    // the list lie in the descriptor, which this releases at the end. Each
    // entry of these two kinds ends with an account number.
    unsafe {
        let status = GetSecurityInfo(
            file.as_raw_handle(),
            SE_FILE_OBJECT,
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
            &raw mut owner,
            null_mut(),
            &raw mut list,
            null_mut(),
            &raw mut descriptor,
        );
        if status != 0 {
            return Err(io::Error::from_raw_os_error(status as i32));
        }
        // Without a list everybody has access.
        let mut private = !list.is_null() && harmless(&copy(owner));
        if private {
            for index in 0..u32::from((*list).AceCount) {
                let mut entry: *mut c_void = null_mut();
                private &= GetAce(list, index, &raw mut entry) != 0
                    && match (*entry.cast::<ACE_HEADER>()).AceType {
                        0 => {
                            let entry = entry.cast::<ACCESS_ALLOWED_ACE>();
                            harmless(&copy((&raw mut (*entry).SidStart).cast()))
                        }
                        // This one denies access.
                        1 => true,
                        _ => false,
                    };
            }
        }
        LocalFree(descriptor);
        Ok(private)
    }
}

pub fn create_private_folder(path: &Path, parents: bool) -> io::Result<()> {
    if parents {
        if path.is_dir() {
            return Ok(());
        }
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent)?;
        }
    }
    let mut own = own_account().to_vec();
    let (mut text, mut descriptor) = (null_mut(), null_mut());
    // SAFETY: all pointers are valid during their calls. The two results are
    // released once they are no longer needed.
    unsafe {
        if ConvertSidToStringSidW(own.as_mut_ptr().cast(), &raw mut text) == 0 {
            return Err(io::Error::last_os_error());
        }
        let own = from_wide(text);
        LocalFree(text.cast());
        // Full access for the system, the administrators and this user. This
        // passes on to everything inside, and nothing comes from the parent.
        let rules = format!(
            "D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{})",
            own.display()
        );
        if ConvertStringSecurityDescriptorToSecurityDescriptorW(
            wide(OsStr::new(&rules)).as_ptr(),
            SDDL_REVISION_1,
            &raw mut descriptor,
            null_mut(),
        ) == 0
        {
            return Err(io::Error::last_os_error());
        }
        let attributes = SECURITY_ATTRIBUTES {
            nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: descriptor,
            bInheritHandle: 0,
        };
        let result = match CreateDirectoryW(wide(path.as_os_str()).as_ptr(), &raw const attributes)
        {
            0 => Err(io::Error::last_os_error()),
            _ => Ok(()),
        };
        LocalFree(descriptor);
        result
    }
}

/// NTFS keeps a journal of names, and a folder cannot be synced by itself.
pub fn sync_folder(_path: &Path) -> io::Result<()> {
    Ok(())
}

/// Wait until no other program changes the files of this folder. A folder has
/// no lock of its own here, so a file elsewhere stands for it.
pub fn lock_folder(path: &Path) -> io::Result<File> {
    let locks = data_folder()?.join("locks");
    if !is_private_folder(&locks).unwrap_or(false) {
        create_private_folder(&locks, true)?;
    }
    let identity = identity(path).ok_or(io::ErrorKind::NotFound)?;
    let file = private_options()
        .write(true)
        .create(true)
        .truncate(false)
        .open(locks.join(identity.replace(':', "-")))?;
    file.lock()?;
    Ok(file)
}

/// A file as it was at one moment.
#[derive(Debug, Eq, PartialEq)]
pub struct Stamp {
    file: (u64, u64),
    size: u64,
    changed: [i64; 2],
}

impl Stamp {
    pub fn of(file: &File) -> io::Result<Self> {
        let data = information(file)?;
        // SAFETY: the structure is plain data for which zero is valid. The
        // handle is live and the size is that of the structure.
        let times = unsafe {
            let mut times: FILE_BASIC_INFO = std::mem::zeroed();
            if GetFileInformationByHandleEx(
                file.as_raw_handle(),
                FileBasicInfo,
                (&raw mut times).cast(),
                size_of::<FILE_BASIC_INFO>() as u32,
            ) == 0
            {
                return Err(io::Error::last_os_error());
            }
            times
        };
        Ok(Self {
            file: number(&data),
            size: u64::from(data.nFileSizeHigh) << 32 | u64::from(data.nFileSizeLow),
            changed: [times.LastWriteTime, times.ChangeTime],
        })
    }
}

/// Who owns a file and who can use it. A replacement in the same folder gets
/// the access list of that folder, as the file did.
#[derive(Debug)]
pub struct Access {
    file: (u64, u64),
    attributes: u32,
    links: u64,
}

impl Access {
    pub fn of(file: &File) -> io::Result<Self> {
        let data = information(file)?;
        Ok(Self {
            file: number(&data),
            attributes: data.dwFileAttributes,
            links: data.nNumberOfLinks.into(),
        })
    }

    /// Under how many names the file can be found.
    pub fn links(&self) -> u64 {
        self.links
    }

    pub fn is_same(&self, other: &Self) -> bool {
        (self.file, self.attributes) == (other.file, other.attributes)
    }

    pub fn apply(&self, _file: &File) -> io::Result<()> {
        Ok(())
    }
}

/// The kind of a file, as a number.
pub fn mode(meta: &Metadata) -> u32 {
    meta.file_attributes()
}

/// The folder this process works in.
pub fn here() -> io::Result<File> {
    OpenOptions::new()
        .read(true)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS)
        .open(".")
}

/// Open one component inside an open folder to read it. Links are refused.
pub fn open_at(parent: &File, name: &str, directory: bool) -> io::Result<File> {
    component(parent, name, directory, OpenOptions::new().read(true))
}

/// Like `open_at`, but only to look at the metadata. This needs no permission
/// to read the file.
pub fn look_at(parent: &File, name: &str, directory: bool) -> io::Result<File> {
    let mut options = OpenOptions::new();
    component(
        parent,
        name,
        directory,
        options.access_mode(FILE_READ_ATTRIBUTES),
    )
}

fn component(
    parent: &File,
    name: &str,
    directory: bool,
    options: &mut OpenOptions,
) -> io::Result<File> {
    // A backslash, a drive or a stream would lead somewhere else.
    let mut parts = Path::new(name).components();
    let plain = matches!(parts.next(), Some(Component::Normal(part)) if part == name)
        && parts.next().is_none()
        && !name.contains(':');
    if !plain {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    let file = options
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path(parent)?.join(name))?;
    let file = no_link(file)?;
    if directory && !file.metadata()?.is_dir() {
        return Err(io::ErrorKind::NotADirectory.into());
    }
    Ok(file)
}

/// Where an open file is now.
fn path(file: &File) -> io::Result<PathBuf> {
    let mut text = vec![0; 1024];
    loop {
        // SAFETY: the handle is live and the buffer is writable for its length.
        let length = unsafe {
            let size = text.len() as u32;
            GetFinalPathNameByHandleW(file.as_raw_handle(), text.as_mut_ptr(), size, 0)
        } as usize;
        if length == 0 {
            return Err(io::Error::last_os_error());
        }
        if length < text.len() {
            return Ok(OsString::from_wide(&text[..length]).into());
        }
        text.resize(length + 1, 0);
    }
}

/// Name the working directory in one way. Windows also accepts short names and
/// any case, and each of them would lead to a session of its own.
pub fn settle() {
    if let Ok(path) = Path::new(".").canonicalize()
        && let Some(path) = path.to_str().and_then(|path| path.strip_prefix(r"\\?\"))
        // Some programs refuse to work in a network folder without a drive.
        && !path.starts_with("UNC")
    {
        let _ = std::env::set_current_dir(path);
    }
}

/// Leave the working directory, which nobody can remove as long as a process
/// works in it. The folder for temporary files can be the same one, but the
/// root of the drive with this program is in use anyway.
pub fn leave() {
    if let Some(root) = crate::process::image().ancestors().last() {
        let _ = std::env::set_current_dir(root);
    }
}

/// The bytes that stand for a path in the archive.
pub fn bytes(path: &OsStr) -> &[u8] {
    path.as_encoded_bytes()
}

#[test]
fn a_private_folder_keeps_others_out() {
    let root = tempfile::tempdir().unwrap();
    let folder = root.path().join("private");
    create_private_folder(&folder, false).unwrap();
    assert!(is_private_folder(&folder).unwrap());
    let path = folder.join("file");
    let mut options = private_options();
    let file = open_with(options.write(true).create_new(true), &path).unwrap();
    assert!(is_private(&file).unwrap());
    // SAFETY: the name is a text that ends with zero, and the default access
    // of a new folder is asked for.
    let public = root.path().join("public");
    let everyone = wide(OsStr::new("D:(A;OICI;FA;;;WD)"));
    unsafe {
        let mut descriptor = null_mut();
        assert_ne!(
            ConvertStringSecurityDescriptorToSecurityDescriptorW(
                everyone.as_ptr(),
                SDDL_REVISION_1,
                &raw mut descriptor,
                null_mut(),
            ),
            0
        );
        let attributes = SECURITY_ATTRIBUTES {
            nLength: size_of::<SECURITY_ATTRIBUTES>() as u32,
            lpSecurityDescriptor: descriptor,
            bInheritHandle: 0,
        };
        let name = wide(public.as_os_str());
        assert_ne!(CreateDirectoryW(name.as_ptr(), &raw const attributes), 0);
        LocalFree(descriptor);
    }
    assert!(!is_private_folder(&public).unwrap());
    let other = File::create(public.join("file")).unwrap();
    assert!(!is_private(&other).unwrap());
    std::fs::hard_link(&path, folder.join("second")).unwrap();
    assert!(!is_private(&file).unwrap());
}

#[test]
fn a_component_stays_in_its_folder() {
    let root = tempfile::tempdir().unwrap();
    std::fs::create_dir(root.path().join("inner")).unwrap();
    std::fs::write(root.path().join("inner/file"), "text").unwrap();
    let mut options = OpenOptions::new();
    let folder = options
        .read(true)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS)
        .open(root.path())
        .unwrap();
    let inner = open_at(&folder, "inner", true).unwrap();
    assert!(open_at(&inner, "file", false).is_ok());
    assert!(open_at(&inner, "file", true).is_err());
    for name in [
        "..",
        ".",
        "",
        r"..\inner",
        "inner/file",
        "file:stream",
        r"C:\",
    ] {
        assert!(open_at(&folder, name, false).is_err(), "{name}");
    }
}
