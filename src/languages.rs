//! Language diagnostics and private runtime selection for new workers.
//! An installation uses its final directory from the start (venvs contain
//! absolute paths). A small pointer selects it only after verification.
use crate::{files, kernel, profile, provision};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::env;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Mode {
    Check,
    Preview,
    Apply,
}

#[derive(serde::Serialize)]
#[serde(rename_all = "lowercase")]
pub enum Change {
    Upgrade,
    Rollback,
}

const NAMES: [&str; 7] = [
    "python",
    "javascript",
    "typescript",
    "julia",
    "rust",
    "go",
    "mojo",
];

fn root() -> Result<PathBuf> {
    let base = if let Some(dir) = env::var_os("IRIPPYBOX_RUNTIME_DIR") {
        PathBuf::from(dir)
    } else {
        #[cfg(windows)]
        let data = files::data_folder()?.join("runtimes");
        #[cfg(target_os = "macos")]
        let data = env::home_dir()
            .context("cannot locate home")?
            .join("Library/Application Support/irippybox/runtimes");
        #[cfg(target_os = "linux")]
        let data = env::var_os("XDG_DATA_HOME")
            .map(PathBuf::from)
            .filter(|path| path.is_absolute())
            .or_else(|| env::home_dir().map(|path| path.join(".local/share")))
            .context("cannot locate home")?
            .join("irippybox/runtimes");
        data
    };
    ensure!(
        base.is_absolute(),
        "IRIPPYBOX_RUNTIME_DIR must be an absolute path"
    );
    Ok(base.join("v1"))
}

fn selected(root: &Path, name: &str) -> Option<PathBuf> {
    let pointer = root.join(format!("{name}.current"));
    if !pointer.is_file() || !files::is_private_folder(root).ok()? {
        return None;
    }
    let entry = std::fs::read_to_string(pointer).ok()?;
    let suffix = entry.strip_prefix(name)?.strip_prefix('-')?;
    if suffix.is_empty()
        || !suffix
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'_')
    {
        return None;
    }
    Some(root.join(entry))
}

/// Look up a managed runtime without creating directories on a normal call.
pub fn active(name: &str) -> Option<PathBuf> {
    selected(&root().ok()?, name)
}

// A compiled package can run its own init functions at worker startup. Never
// load one from another project merely because it was the last one installed.
fn go_key() -> Result<String> {
    let dir = env::current_dir()?.canonicalize()?;
    let digest = format!("{:x}", Sha256::digest(dir.as_os_str().as_encoded_bytes()));
    Ok(format!("go_{}", &digest[..24]))
}

fn go_home(root: &Path, key: &str) -> Option<PathBuf> {
    selected(root, key).or_else(|| selected(root, "go"))
}

pub fn go() -> Result<Command> {
    let folder = go_home(&root()?, &go_key()?)
        .context("Go worker missing. Run irippybox setup --lang go --apply")?;
    Ok(Command::new(folder.join(if cfg!(windows) {
        "irippybox-go.exe"
    } else {
        "irippybox-go"
    })))
}

fn go_sources() -> Value {
    json!({
        "go.mod":include_str!("../golang/go.mod"),
        "go.sum":include_str!("../golang/go.sum"),
        "worker.go":include_str!("../golang/worker.go"),
        "cells.go":include_str!("../golang/cells.go"),
        "control_unix.go":include_str!("../golang/control_unix.go"),
        "control_windows.go":include_str!("../golang/control_windows.go")
    })
}

/// Keep the virtual environment's path, including its interpreter symlink.
pub fn venv_python(dir: &Path) -> PathBuf {
    dir.join(if cfg!(windows) {
        "venv/Scripts/python.exe"
    } else {
        "venv/bin/python"
    })
}

/// Explicit Node and compiler settings take precedence over managed copies.
pub fn node() -> Result<Command> {
    let mut cmd = if let Some(path) = env::var_os("IRIPPYBOX_NODE") {
        let node = PathBuf::from(path);
        ensure!(
            node.is_absolute() && node.is_file(),
            "IRIPPYBOX_NODE must be an absolute path to Node.js"
        );
        Command::new(node)
    } else if let Some(dir) = active("javascript") {
        Command::new(dir.join(if cfg!(windows) { "node.exe" } else { "node" }))
    } else {
        Command::new("node")
    };
    if env::var_os("IRIPPYBOX_TYPESCRIPT").is_none()
        && let Some(dir) = active("typescript")
    {
        cmd.env("IRIPPYBOX_TYPESCRIPT", dir.join("package"));
    }
    Ok(cmd)
}

/// An explicit kernelspec requests the user's Jupyter environment.
pub fn adapter(language: &str) -> Result<Command> {
    let key = format!("IRIPPYBOX_{}_KERNEL", language.to_ascii_uppercase());
    if env::var_os(key).is_none()
        && let Some(dir) = active(language)
    {
        let mut cmd = Command::new(venv_python(&dir));
        cmd.env("IRIPPYBOX_KERNEL_HOME", dir);
        return Ok(cmd);
    }
    let mut cmd = kernel::python()?;
    cmd.env_remove("IRIPPYBOX_KERNEL_HOME");
    Ok(cmd)
}

fn bootstrap(root: &Path) -> Result<()> {
    let directory = tempfile::Builder::new()
        .prefix("python-")
        .tempdir_in(root)?;
    let status = Command::new("uv")
        .args([
            "venv",
            "--no-project",
            "--no-config",
            "--managed-python",
            "--python",
            "3.13",
        ])
        .arg(directory.path().join("venv"))
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .status()
        .context("install uv to provision Python 3.13")?;
    ensure!(status.success(), "uv could not provision Python 3.13");
    provision::check_python(Command::new(venv_python(directory.path())))?;
    let mut pointer = tempfile::NamedTempFile::new_in(root)?;
    pointer.write_all(
        directory
            .path()
            .file_name()
            .context("missing venv name")?
            .as_encoded_bytes(),
    )?;
    pointer.persist(root.join("python.current"))?;
    let _ = directory.keep();
    Ok(())
}

/// Check one or all languages, or provision one on an explicit setup request.
pub fn run(
    language: Option<&str>,
    mode: Mode,
    packages: &[String],
    change: Option<Change>,
) -> Result<Value> {
    profile::scope()?;
    ensure!(
        change.is_none() || language == Some("mojo"),
        "--upgrade and --rollback require --lang mojo"
    );
    ensure!(
        packages.is_empty() || language == Some("go"),
        "--package requires --lang go"
    );
    ensure!(
        profile::name() == "developer",
        "Optional language diagnostics and setup require the developer profile. Use doctor to check restricted Python."
    );
    let language = language.map(|lang| match lang {
        "js" => "javascript",
        "ts" => "typescript",
        name => name,
    });
    let root = root()?;
    let _lock = if mode == Mode::Apply {
        files::create_private_folder(&root, true)?;
        ensure!(
            files::is_private_folder(&root)?,
            "runtime directory must be private: {}",
            root.display()
        );
        Some(files::lock_folder(&root)?)
    } else {
        None
    };
    let mut installed_python = false;
    if let Err(error) = kernel::python().and_then(provision::check_python) {
        let can_install = env::var_os("IRIPPYBOX_PYTHON").is_none();
        if can_install && language == Some("python") && mode == Mode::Apply {
            bootstrap(&root)?;
            installed_python = true;
        } else {
            let hint = if can_install {
                "Install Python 3.13 with uv using irippybox setup --lang python --apply"
            } else {
                "Correct or unset IRIPPYBOX_PYTHON"
            };
            return Ok(json!({
                "ok": can_install && mode == Mode::Preview && language == Some("python"),
                "text":format!("{error:#}. {hint}"),"changed":false,"applied":false,
                "languages":{"python":{"available":false,"reason":error.to_string(),"hint":hint}}
            }));
        }
    }
    let key = go_key()?;
    let active: serde_json::Map<_, _> = NAMES
        .into_iter()
        .filter_map(|name| {
            let home = if name == "go" {
                go_home(&root, &key)
            } else {
                selected(&root, name)
            };
            home.map(|path| (name.to_owned(), json!(path)))
        })
        .collect();
    let input = json!({
        "program": concat!(include_str!("../python/installer.py"), "\n", include_str!("../python/go_setup.py"), "\n", include_str!("../python/languages.py")),
        "spec": include_str!("../python/kernel_spec.py"),
        "downloads": serde_json::from_str::<Value>(include_str!("../python/runtime_downloads.json"))?,
        "root":root, "active":active, "names":NAMES, "language":language,
        "go_key":key, "go_sources":go_sources(), "packages":packages,
        "mode": match mode { Mode::Check => "check", Mode::Preview => "preview", Mode::Apply => "apply" },
        "installed_python":installed_python, "change":change
    });
    let output = kernel::python()?
        .args([
            "-I",
            "-B",
            "-c",
            "import sys,json; request=json.load(sys.stdin.buffer); exec(request.pop('program'))",
        ])
        .stdin(files::unnamed(&serde_json::to_vec(&input)?)?)
        .stderr(Stdio::inherit())
        .output()?;
    ensure!(
        output.status.success(),
        "language diagnostics failed ({})",
        output.status
    );
    serde_json::from_slice(&output.stdout).context("invalid language diagnostics")
}
