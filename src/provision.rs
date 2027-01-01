//! Client setup probes an isolated interpreter so a project's modules cannot
//! influence the interpreter we pin in a client configuration.
use crate::{ClientTarget, jobs, kernel, process, session, setup};
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::env;
use std::path::Path;
use std::process::{Command, Stdio};

const MANAGED: &str = "3.13";
const PREVIEW: &str = "<managed Python 3.13>";

struct Interpreter {
    path: String,
    version: String,
}

fn probe(mut command: Command) -> Result<Interpreter> {
    let output = command
        .args(["-I", "-c", "import json,sys; print(json.dumps([sys.executable, sys.version.split()[0]])); sys.exit(sys.version_info < (3, 11))"])
        .stdin(Stdio::null())
        .output()
        .context("Python 3.11+ unavailable. Set IRIPPYBOX_PYTHON to an absolute interpreter path")?;
    let detail = String::from_utf8_lossy(&output.stderr);
    ensure!(
        output.status.success() || detail.trim().is_empty(),
        "Python probe failed: {}",
        detail.trim()
    );
    let [path, version]: [String; 2] =
        serde_json::from_slice(&output.stdout).context("unexpected Python probe response")?;
    ensure!(
        output.status.success(),
        "irippybox needs Python 3.11 or newer. {path} is Python {version}"
    );
    ensure!(
        Path::new(&path).is_absolute() && Path::new(&path).is_file(),
        "Python did not report a usable executable"
    );
    Ok(Interpreter { path, version })
}

/// Check the same interpreter that client setup would use.
pub fn check_python(command: Command) -> Result<()> {
    probe(command).map(drop)
}

fn managed_python() -> Result<Interpreter> {
    let status = Command::new("uv")
        .args(["python", "install", "--no-config", "--no-bin", MANAGED])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .status()
        .context("install uv to provision a managed Python interpreter")?;
    ensure!(status.success(), "uv could not provision Python {MANAGED}");
    find_managed()?.context("uv could not find Python after installation")
}

fn find_managed() -> Result<Option<Interpreter>> {
    let output = match Command::new("uv")
        .args([
            "python",
            "find",
            "--no-config",
            "--managed-python",
            "--no-project",
            "--no-python-downloads",
            "--offline",
            MANAGED,
        ])
        .output()
    {
        Ok(output) if output.status.success() => output,
        Ok(_) => return Ok(None),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e.into()),
    };
    let directory = Command::new("uv")
        .args(["python", "dir", "--offline", "--no-config"])
        .output()?;
    let root = Path::new(std::str::from_utf8(&directory.stdout)?.trim_end());
    ensure!(
        directory.status.success() && root.is_absolute() && root.is_dir(),
        "uv did not report its managed Python directory"
    );
    let requested = Path::new(std::str::from_utf8(&output.stdout)?.trim_end());
    ensure!(
        requested.is_absolute() && requested.is_file(),
        "uv did not report an absolute interpreter path"
    );
    let executable = requested.canonicalize()?;
    ensure!(
        executable.starts_with(root.canonicalize()?),
        "interpreter is outside the uv-managed Python directory"
    );
    // Windows writes a canonical path in a form that many programs refuse.
    let program = if cfg!(windows) {
        requested
    } else {
        &executable
    };
    probe(Command::new(program)).map(Some)
}

fn discovery() -> Value {
    let mut targets = Vec::new();
    let mut text = String::from("Client configuration files");
    for client in setup::CLIENTS
        .into_iter()
        .filter(|client| *client != "json")
    {
        if let Ok(path) = setup::target(client, None) {
            let exists = path.is_file();
            text.push_str(&format!(
                "\n  {:<15} {:<8} {}",
                client,
                if exists { "found" } else { "absent" },
                path.display()
            ));
            targets.push(json!({"client":client,"path":path,"exists":exists}));
        }
    }
    text.push_str("\nPreview with install --client NAME or install --client json --path FILE. Add --apply to write.");
    json!({"ok":true,"text":text,"clients":targets})
}

pub fn doctor(name: &str) -> Result<Value> {
    session::validate_name(name)?;
    let interpreter = probe(crate::profile::command(
        kernel::python()?,
        crate::profile::Surroundings::default(),
    )?)?;
    let max_jobs = jobs::retention_limit()?;
    let max_tasks = jobs::task_limit()?;
    let max_output_mb = jobs::output_limit_mb()?;
    let state = jobs::storage_root()?;
    let ttl = jobs::expiry_seconds()?;
    let expiry = ttl.map_or_else(
        || "no time limit".to_owned(),
        |n| format!("expire after {n}s"),
    );
    let retention = if state.is_some() {
        "disk (opt-in)"
    } else {
        "memory only"
    };
    // Tasks exist only with durable storage.
    let mut capacity = if state.is_some() {
        format!("up to {max_jobs} jobs and {max_tasks} held tasks")
    } else {
        format!("up to {max_jobs} jobs")
    };
    if let Some(mb) = max_output_mb {
        capacity.push_str(&format!(", {mb} MiB of captured output"));
    }
    let clients = discovery();
    let mode = if crate::profile::name() == "restricted" {
        "restricted (bubblewrap, read-only workspace, isolated network, clean environment)"
    } else {
        "developer mode (no sandbox)"
    };
    let (mairc, routes) = match jobs::delivery_binary() {
        Ok(Some(path)) if crate::profile::name() == "restricted" => {
            let text = format!("on, through {}", path.display());
            (Some(path), text)
        }
        // Without a sandbox a job runs as this user and can read what the session keeps.
        Ok(Some(path)) => {
            let text = format!(
                "on, through {} (developer mode does not keep route grants from jobs)",
                path.display()
            );
            (Some(path), text)
        }
        Ok(None) => (None, "off (IRIPPYBOX_MAIRC is not set)".to_owned()),
        Err(err) => (None, format!("off ({err:#})")),
    };
    let text = format!(
        "irippybox {} | Python {} ({}) | session {} | {mode}\nJob results: {} ({capacity}, {expiry})\nCompletion routes: {routes}\n{}",
        session::version(),
        interpreter.version,
        interpreter.path,
        name,
        retention,
        clients["text"].as_str().unwrap_or_default()
    );
    Ok(
        json!({"ok":true,"text":text,"version":env!("CARGO_PKG_VERSION"),"build":session::build(),"python":interpreter.version,"interpreter":interpreter.path,
        "session":name,"profile":crate::profile::name(),"max_active":crate::profile::max_active(),"state_dir":state,"max_jobs":max_jobs,"max_tasks":max_tasks,"max_output_mb":max_output_mb,"job_ttl_secs":ttl,"mairc":mairc,"clients":clients["clients"]}),
    )
}

pub fn configure(
    target: ClientTarget,
    session: Option<&str>,
    uninstall: bool,
    provision: bool,
) -> Result<Value> {
    let Some(client) = target.client.as_deref() else {
        return Ok(discovery());
    };
    let path = target.path.as_deref();
    if uninstall {
        return setup::apply(client, path, session, None, true, target.apply);
    }
    let interpreter = match probe(kernel::python()?) {
        Ok(value) => value,
        Err(e) if env::var_os("IRIPPYBOX_PYTHON").is_some() => {
            return Err(e.context("check IRIPPYBOX_PYTHON"));
        }
        Err(e) if !provision => {
            return Err(e.context("provide Python 3.11+ or retry with --provision to use uv"));
        }
        Err(_) => {
            if let Some(installed) = find_managed()? {
                return install(client, path, session, &installed.path, target.apply);
            }
            // Check the target and ownership before starting a download.
            let mut plan = install(client, path, session, PREVIEW, false)?;
            if !target.apply {
                plan["text"] = json!(format!(
                    "{}\nWould provision managed Python {MANAGED} via uv.",
                    plan["text"].as_str().unwrap_or_default()
                ));
                plan["would_provision"] = json!(true);
                return Ok(plan);
            }
            managed_python()?
        }
    };
    install(client, path, session, &interpreter.path, target.apply)
}

fn install(
    client: &str,
    path: Option<&Path>,
    session: Option<&str>,
    python: &str,
    apply: bool,
) -> Result<Value> {
    let mut result = setup::apply(client, path, session, Some(python), false, apply)?;
    result["interpreter"] = json!(python);
    if !apply && result["changed"] == true && result["previous_interpreter"].is_null() {
        let exe = process::executable()?;
        let args = setup::server_args(session);
        let sharing = match session {
            Some(name) => format!("every agent starts in the shared session {name}"),
            None => "each agent gets its own session. Use --session NAME for a shared one".into(),
        };
        result["text"] = json!(format!(
            "{}\n+ command: {}\n+ args: {}\n+ Python: {python}\nSessions: {sharing}.\nRepeat with --apply to write.",
            result["text"].as_str().unwrap_or_default(),
            exe.display(),
            args.join(" ")
        ));
        result["command"] = json!(exe);
        result["args"] = json!(args);
    }
    Ok(result)
}
