//! Explicit execution policy. Never silently downgrade an unavailable profile.
use anyhow::{Context, Result, ensure};
use std::collections::BTreeMap;
use std::env;
use std::ffi::OsString;
#[cfg(unix)]
use std::fs::File;
#[cfg(unix)]
use std::os::fd::{AsRawFd, RawFd};
#[cfg(unix)]
use std::os::unix::ffi::OsStrExt;
#[cfg(unix)]
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::Command;

#[cfg(unix)]
const BWRAP: &str = "/usr/bin/bwrap";
// Sandbox tmpfs pages are host memory that the address-space limit does not
// count. /tmp is capped at the memory limit, or at this default without one.
#[cfg(unix)]
const SCRATCH_BYTES: u64 = 256 * 1024 * 1024;
#[cfg(unix)]
const SHM_BYTES: &str = "16777216";
const LIMITS: [&str; 3] = [
    "IRIPPYBOX_MAX_ACTIVE",
    "IRIPPYBOX_CPU_SECS",
    "IRIPPYBOX_MEMORY_MB",
];

pub fn name() -> &'static str {
    match env::var_os("IRIPPYBOX_PROFILE") {
        None => "developer",
        Some(s) if s == "developer" => "developer",
        Some(s) if s == "restricted" => "restricted",
        _ => "invalid",
    }
}

fn limit(key: &str, max: u64) -> Result<Option<u64>> {
    let Some(raw) = env::var_os(key) else {
        return Ok(None);
    };
    Ok(Some(
        raw.to_str()
            .and_then(|s| s.parse::<u64>().ok())
            .filter(|v| (1..=max).contains(v))
            .with_context(|| format!("{key} must be in 1..={max}"))?,
    ))
}

pub fn max_active() -> usize {
    limit(LIMITS[0], 16).ok().flatten().unwrap_or(16) as usize
}

pub fn scope() -> Result<String> {
    ensure!(
        name() != "invalid",
        "IRIPPYBOX_PROFILE must be developer or restricted"
    );
    let active = limit(LIMITS[0], 16)?.unwrap_or(16);
    let cpu = limit(LIMITS[1], 86400)?.unwrap_or(0);
    let mem = limit(LIMITS[2], 1048576)?.unwrap_or(0);
    if !cfg!(target_os = "linux") {
        ensure!(
            name() != "restricted",
            "the restricted profile works only on Linux"
        );
        // macOS refuses to lower the address space of a process.
        ensure!(mem == 0, "{} works only on Linux", LIMITS[2]);
    }
    if cfg!(windows) {
        ensure!(cpu == 0, "{} does not work on Windows", LIMITS[1]);
    }
    if name() == "developer" && (active, cpu, mem) == (16, 0, 0) {
        return Ok(String::new());
    }
    Ok(format!("{}-{active}-{cpu}-{mem}", name()))
}

/// Capture explicit policy settings when emitting a client configuration.
pub fn client_env() -> Result<BTreeMap<String, String>> {
    scope()?;
    let mut values = BTreeMap::new();
    for key in [
        "IRIPPYBOX_PROFILE",
        LIMITS[0],
        LIMITS[1],
        LIMITS[2],
        "IRIPPYBOX_VERIFY_APPROVAL",
        "IRIPPYBOX_VERIFY_RULES",
        "IRIPPYBOX_MAIRC",
        "IRIPPYBOX_MCP_CONFIG",
        "IRIPPYBOX_SHELL",
    ] {
        if key == "IRIPPYBOX_SHELL" && !cfg!(windows) {
            continue;
        }
        match env::var(key) {
            Ok(value) => {
                if key == "IRIPPYBOX_VERIFY_APPROVAL" {
                    ensure!(
                        matches!(value.as_str(), "0" | "1"),
                        "IRIPPYBOX_VERIFY_APPROVAL must be 0 or 1"
                    );
                }
                // Clients can launch in another project. Pin the path chosen
                // during setup without copying server definitions or secrets.
                let value = if key == "IRIPPYBOX_MCP_CONFIG" {
                    if value.is_empty() {
                        continue;
                    }
                    std::path::absolute(value)?
                        .to_str()
                        .context("MCP configuration path is not UTF-8")?
                        .to_owned()
                } else {
                    value
                };
                values.insert(key.to_owned(), value);
            }
            Err(env::VarError::NotPresent) => {}
            Err(error) => return Err(error.into()),
        }
    }
    Ok(values)
}

pub fn storage_name(session: &str) -> String {
    match scope() {
        Ok(s) if s.is_empty() => session.into(),
        Ok(s) => format!("{s}:{session}"),
        Err(_) => format!("invalid:{session}"),
    }
}

/// Nobody can answer a prompt, editor or pager in a job. Git with this editor
/// accepts a prepared message and still refuses to commit without one.
const UNATTENDED: [(&str, &str); 7] = [
    ("GIT_EDITOR", "true"),
    ("EDITOR", "true"),
    ("VISUAL", "true"),
    ("PAGER", "cat"),
    ("GIT_PAGER", "cat"),
    ("GIT_TERMINAL_PROMPT", "0"),
    ("DEBIAN_FRONTEND", "noninteractive"),
];

/// What a cell changed since its Python process started: the directory and the
/// environment variables, where `None` removes one. In the restricted profile
/// the directory is a path inside the sandbox.
#[derive(Default)]
pub struct Surroundings {
    pub directory: Option<OsString>,
    pub variables: Vec<(OsString, Option<OsString>)>,
}

/// Prepare a shell job. The variables of the cell win over the defaults.
pub fn command(original: Command, surroundings: Surroundings) -> Result<Command> {
    #[cfg(unix)]
    if name() == "restricted" {
        return sandboxed_command(original, &surroundings);
    }
    let mut command = worker(original, None)?;
    command.envs(UNATTENDED);
    for (name, value) in surroundings.variables {
        match value {
            Some(value) => command.env(name, value),
            None => command.env_remove(name),
        };
    }
    if let Some(directory) = surroundings.directory {
        ensure!(
            Path::new(&directory).is_dir(),
            "the working directory of this cell no longer exists: {}",
            directory.display()
        );
        command.current_dir(directory);
    }
    Ok(command)
}

#[cfg(unix)]
fn sandboxed_command(original: Command, surroundings: &Surroundings) -> Result<Command> {
    // Set these inside the sandbox only. In the environment of bwrap itself a
    // variable such as LD_PRELOAD would load code outside it.
    let options = sandbox_options(surroundings)?;
    let mut command = sandboxed(original, None, options.as_ref())?;
    command.envs(UNATTENDED);
    if let Some(options) = options {
        // SAFETY: fcntl is async-signal-safe. The closure owns the file, which
        // keeps the descriptor open until the child has it.
        unsafe {
            command.pre_exec(move || {
                if libc::fcntl(options.as_raw_fd(), libc::F_SETFD, 0) < 0 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
    }
    Ok(command)
}

/// Pass the options through a file. Command lines are visible to every user
/// of the machine, and variables can hold secrets.
#[cfg(unix)]
fn sandbox_options(surroundings: &Surroundings) -> Result<Option<File>> {
    let mut options: Vec<&[u8]> = Vec::new();
    if let Some(directory) = &surroundings.directory {
        options.extend([b"--chdir".as_slice(), directory.as_bytes()]);
    }
    for (name, value) in &surroundings.variables {
        match value {
            Some(value) => {
                options.extend([b"--setenv".as_slice(), name.as_bytes(), value.as_bytes()]);
            }
            None => options.extend([b"--unsetenv".as_slice(), name.as_bytes()]),
        }
    }
    if options.is_empty() {
        return Ok(None);
    }
    let mut content = options.join(&0);
    content.push(0);
    let file = crate::files::unnamed(&content).context("cannot pass sandbox options")?;
    Ok(Some(file))
}

/// Prepare the worker. A sandbox reports the ID of Python through `info`.
#[cfg(unix)]
pub fn worker(original: Command, info: Option<&crate::ipc::Stream>) -> Result<Command> {
    sandboxed(original, info.map(AsRawFd::as_raw_fd), None)
}

/// Windows has neither a sandbox nor limits, which `scope` refuses.
#[cfg(windows)]
pub fn worker(original: Command, _info: Option<&crate::ipc::Stream>) -> Result<Command> {
    scope()?;
    Ok(original)
}

#[cfg(unix)]
fn sandboxed(
    mut original: Command,
    info_fd: Option<RawFd>,
    options: Option<&File>,
) -> Result<Command> {
    scope()?;
    let cpu = limit(LIMITS[1], 86400)?;
    let memory = limit(LIMITS[2], 1048576)?.map(|n| n * 1024 * 1024);
    if name() == "restricted" {
        let cwd = env::current_dir()?;
        ensure!(
            cwd.parent().is_some(),
            "refuse to expose filesystem root as workspace"
        );
        ensure!(
            Path::new(BWRAP).is_file(),
            "restricted mode requires /usr/bin/bwrap"
        );
        if let Some(root) = crate::jobs::storage_root()? {
            let root = root
                .canonicalize()
                .context("restricted job storage must exist")?;
            ensure!(
                !root.starts_with(&cwd) && !root.starts_with("/usr"),
                "keep restricted job storage outside the exposed workspace and /usr"
            );
        }
        let mut wrapper = Command::new(BWRAP);
        wrapper
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .env("HOME", "/tmp")
            // The sandbox has no user database, so name lookups need these.
            .env("USER", "user")
            .env("LOGNAME", "user")
            .env("LANG", "C.UTF-8")
            .env("PYTHONDONTWRITEBYTECODE", "1");
        wrapper.args([
            "--unshare-user",
            "--unshare-all",
            "--disable-userns",
            "--new-session",
            "--die-with-parent",
            "--ro-bind",
            "/usr",
            "/usr",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            // /dev is itself a writable tmpfs: give shared memory its own
            // bounded mount, then make the rest read-only.
            "--size",
            SHM_BYTES,
            "--tmpfs",
            "/dev/shm",
            "--remount-ro",
            "/dev",
            "--size",
            &memory.unwrap_or(SCRATCH_BYTES).to_string(),
            "--tmpfs",
            "/tmp",
        ]);
        if let Some(fd) = info_fd {
            wrapper.args(["--as-pid-1", "--info-fd", &fd.to_string()]);
        }
        // Debian-style systems link many /usr/bin commands through here.
        for path in ["/bin", "/lib", "/lib64", "/sbin", "/etc/alternatives"] {
            if Path::new(path).exists() {
                wrapper.args(["--ro-bind", path, path]);
            }
        }
        wrapper
            .arg("--ro-bind")
            .arg(cwd)
            .args(["/workspace", "--chdir", "/workspace"]);
        if let Some(options) = options {
            wrapper.args(["--args", &options.as_raw_fd().to_string()]);
        }
        wrapper
            .arg("--")
            .arg(original.get_program())
            .args(original.get_args());
        original = wrapper;
    }
    if cpu.is_some() || memory.is_some() {
        // SAFETY: only setrlimit and errno access run between fork and exec.
        unsafe {
            original.pre_exec(move || {
                for (resource, amount) in [(libc::RLIMIT_CPU, cpu), (libc::RLIMIT_AS, memory)] {
                    if let Some(n) = amount {
                        let cap = libc::rlimit {
                            rlim_cur: n as _,
                            rlim_max: n as _,
                        };
                        if libc::setrlimit(resource, &cap) != 0 {
                            return Err(std::io::Error::last_os_error());
                        }
                    }
                }
                Ok(())
            });
        }
    }
    Ok(original)
}
