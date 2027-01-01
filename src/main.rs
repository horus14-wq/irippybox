mod events;
mod files;
mod ipc;
mod jobs;
mod kernel;
mod languages;
mod mcp;
mod process;
mod profile;
mod provision;
mod recipes;
mod session;
mod setup;
mod workspace;

use anyhow::Result;
use clap::error::ErrorKind;
use clap::{Parser, Subcommand};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::io::{self, Read, Write};
use std::process::{Child, Command, ExitCode};
use std::sync::{LazyLock, mpsc};

/// Start a child that dies with this process.
fn spawn_child(command: Command) -> io::Result<Child> {
    on_spawner(move || process::start(command))
}

// Linux's parent-death signal tracks the thread that launched the child.
// The service handles requests on short-lived threads, so use one persistent
// spawner. The caller holds its socket open until spawn() replies.
fn on_spawner(start: impl FnOnce() -> io::Result<Child> + Send + 'static) -> io::Result<Child> {
    type Task = Box<dyn FnOnce() + Send>;
    static SPAWNER: LazyLock<io::Result<mpsc::Sender<Task>>> = LazyLock::new(|| {
        let (tx, rx) = mpsc::channel::<Task>();
        // Deliberately detached for the lifetime of this process.
        let handle = std::thread::Builder::new()
            .name("process-launcher".into())
            .spawn(move || {
                for task in rx {
                    task();
                }
            })?;
        drop(handle);
        Ok(tx)
    });
    let (tx, rx) = mpsc::channel();
    SPAWNER
        .as_ref()
        .map_err(|e| io::Error::new(e.kind(), e.to_string()))?
        .send(Box::new(move || {
            let _ = tx.send(start());
        }))
        .map_err(|_| io::Error::other("spawner stopped"))?;
    rx.recv()
        .map_err(|_| io::Error::other("spawner unavailable"))?
}

#[derive(Parser)]
#[command(
    version,
    about,
    after_help = "Without a command, serve MCP on stdio. Developer mode runs code with your user permissions. Use only with trusted clients and code."
)]
struct Cli {
    /// Use a named session in the current directory. Everyone who names it shares it.
    /// Without a name, an agent gets its own session and a terminal gets "default".
    #[arg(
        long,
        short,
        env = "IRIPPYBOX_SESSION",
        allow_hyphen_values = true,
        global = true
    )]
    session: Option<String>,
    /// Return the full machine-readable reply.
    #[arg(long, global = true)]
    json: bool,
    #[command(subcommand)]
    command: Option<Action>,
}

#[derive(clap::Args)]
struct JobTarget {
    id: u64,
    /// Refuse if this job number now refers to a different run.
    #[arg(long, value_parser = clap::builder::NonEmptyStringValueParser::new())]
    run_id: Option<String>,
}

impl JobTarget {
    fn key(&self) -> Value {
        jobs::job_key(self.id, self.run_id.as_deref())
    }
}

#[derive(Subcommand)]
enum Action {
    /// Serve MCP on stdin/stdout.
    Mcp,
    /// Execute a cell in this session. Use - to read a multiline cell from stdin.
    Exec {
        #[arg(long = "lang", value_parser = kernel::LANGUAGES, default_value = "python")]
        language: String,
        #[arg(allow_hyphen_values = true)]
        code: String,
    },
    /// Run a trusted .irippybox/recipes/NAME.py script. Arguments are in args.
    Run {
        name: String,
        #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
        args: Vec<String>,
    },
    /// Show the workspace or inspect a variable by name.
    Inspect {
        #[arg(long = "lang", value_parser = kernel::LANGUAGES, default_value = "python")]
        language: String,
        name: Option<String>,
    },
    /// Start a shell command in the background.
    Bg {
        /// Report the job's end through this registered route.
        #[arg(long, value_name = "LABEL")]
        route: Option<String>,
        #[arg(allow_hyphen_values = true)]
        command: String,
    },
    /// Accept a mairc producer grant, read from stdin, for a route registered by this host.
    Route { label: String },
    /// Run a named JSON verification recipe, optionally waiting for its verdict.
    Verify {
        name: String,
        #[arg(long)]
        wait: bool,
        /// Ignore previous and in-flight results for a reusable check.
        #[arg(long)]
        fresh: bool,
        /// Describe the command and inputs without executing it.
        #[arg(long, conflicts_with = "wait")]
        show: bool,
    },
    /// Read a supervisor-generated job receipt.
    Receipt(JobTarget),
    /// Record an investigation summary and next step.
    Handoff {
        summary: String,
        #[arg(long)]
        next: Option<String>,
        #[arg(long)]
        evidence: Vec<String>,
        #[arg(long)]
        decision: Vec<String>,
        #[arg(long)]
        question: Vec<String>,
    },
    /// Inspect progress, retained jobs and the latest handoff without running code.
    Resume,
    /// Record a bounded progress note.
    Progress { message: String },
    /// Grant a live local session temporary access to a compact receipt.
    Share {
        #[command(flatten)]
        job: JobTarget,
        #[arg(long)]
        to: String,
        #[arg(long, default_value_t = 600)]
        ttl: u64,
    },
    /// Read evidence shared with this session, using an owner/reference pair.
    Open { reference: String },
    /// Revoke a temporary result grant.
    Revoke { reference: String },
    /// List recent sharing activity without showing result content.
    Audit,
    /// List jobs and their status.
    Jobs,
    /// Show a summary or request a slice of the completed job's output.
    Result {
        #[command(flatten)]
        job: JobTarget,
        /// Wait up to 5000 ms for completion. Returns current status on timeout.
        #[arg(long, default_value_t = 0, value_parser = clap::value_parser!(u64).range(..=jobs::MAX_WAIT_MS))]
        wait_ms: u64,
        /// Read stderr instead of stdout. Alone, show its last 20 lines.
        #[arg(long)]
        stderr: bool,
        #[arg(long,conflicts_with_all=["grep","start","end"])]
        tail: Option<u64>,
        /// Plain text to find, not a regular expression. It may start with a hyphen.
        #[arg(long, allow_hyphen_values = true, conflicts_with_all=["start","end"])]
        grep: Option<String>,
        #[arg(long)]
        start: Option<u64>,
        #[arg(long)]
        end: Option<u64>,
        /// Read a chunk beginning at a byte offset, including while running.
        #[arg(long, conflicts_with_all=["tail","grep","start","end"])]
        offset: Option<u64>,
        #[arg(long, requires = "offset")]
        limit: Option<u64>,
    },
    /// Cancel a running shell job and its process group.
    Cancel(JobTarget),
    /// Interrupt a cell. Unresponsive optional kernels may lose state.
    Interrupt {
        #[arg(long = "lang", value_parser = kernel::LANGUAGES, default_value = "python")]
        language: String,
    },
    /// Clear one kernel but retain shell jobs and results.
    Reset {
        #[arg(long = "lang", value_parser = kernel::LANGUAGES, default_value = "python")]
        language: String,
    },
    /// Stop the session. Archived job results survive, variables do not.
    Stop {
        /// Stop the session of another folder, given as its path or the ID that
        /// `sessions --all` shows. This also works after the folder was moved.
        #[arg(long, value_name = "FOLDER")]
        folder: Option<String>,
    },
    /// Show sessions in this directory.
    Sessions {
        /// Show the running sessions of every folder.
        #[arg(long)]
        all: bool,
    },
    /// Print an MCP configuration snippet. Does not edit client settings.
    Config,
    /// Discover supported configuration files or preview installing in one client.
    Install {
        #[command(flatten)]
        target: ClientTarget,
        /// Permit uv to provision a managed Python if python3 is unavailable.
        #[arg(long, requires = "client")]
        provision: bool,
    },
    /// Preview removing an unchanged irippybox entry from a client.
    Uninstall(ClientTarget),
    /// Print the bundled agent skill or preview setting it up for one client.
    Skill {
        #[command(flatten)]
        target: ClientTarget,
        /// Select the optional irippybox-mairc skill for cross-agent handoffs.
        #[arg(long, conflicts_with = "runtimes")]
        collaboration: bool,
        /// Select the irippybox-runtimes skill for setup and kernel troubleshooting.
        #[arg(long)]
        runtimes: bool,
        /// Remove an unmodified skill installed by irippybox.
        #[arg(long, requires = "client")]
        remove: bool,
    },
    /// Find SDKs for scripts and applications that control local sessions.
    Sdk,
    /// Check the session configuration or inspect optional runtimes.
    Doctor {
        /// Check all seven languages, including the TypeScript compiler.
        #[arg(long, conflicts_with = "language")]
        languages: bool,
        /// Check just one language.
        #[arg(long = "lang", value_parser = kernel::LANGUAGES)]
        language: Option<String>,
    },
    /// Preview runtime setup. Add --apply to make the proposed changes.
    Setup {
        #[arg(long = "lang", value_parser = kernel::LANGUAGES)]
        language: String,
        /// Compile a package into this folder's Go worker. Repeat for the full set.
        #[arg(long = "package", value_name = "PATH")]
        packages: Vec<String>,
        /// Upgrade an existing managed Mojo installation, keeping the previous version.
        #[arg(long, conflicts_with = "rollback")]
        upgrade: bool,
        /// Restore the managed Mojo installation saved by the last upgrade.
        #[arg(long)]
        rollback: bool,
        /// Apply the installation, upgrade or rollback in the private runtime directory.
        #[arg(long)]
        apply: bool,
    },
    #[command(hide = true)]
    Daemon,
    #[cfg(target_os = "macos")]
    #[command(hide = true)]
    Guard,
    /// Print each argument on a line, for the results of a built-in check.
    #[cfg(windows)]
    #[command(hide = true)]
    Lines { lines: Vec<String> },
}

#[derive(clap::Args)]
struct ClientTarget {
    /// Target client. Omit it for discovery or to print the bundled skill.
    #[arg(long, value_parser = setup::CLIENTS)]
    client: Option<String>,
    /// Override the config or SKILL.md file path. Required for generic JSON clients.
    #[arg(long, requires = "client")]
    path: Option<std::path::PathBuf>,
    /// Write the previewed changes. Without this flag, no files change.
    #[arg(long, requires = "client")]
    apply: bool,
}

fn run() -> Result<ExitCode> {
    let cli = Cli::try_parse().unwrap_or_else(|error| {
        if error.kind() == ErrorKind::DisplayVersion {
            let _ = show(io::stdout(), &format!("irippybox {}", session::version()));
            std::process::exit(0);
        }
        error.exit()
    });
    let action = cli.command.unwrap_or(Action::Mcp);
    let resolved = session::cli_name(cli.session.as_deref());
    // A server and its client entry name a session only if the user did. If
    // not, the server finds the own session of each agent that starts it.
    let fixed = cli.session.filter(|name| name != session::OWN);
    let name = match (&action, resolved) {
        (_, Ok(name)) => name,
        (Action::Mcp | Action::Config | Action::Install { .. } | Action::Uninstall(_), Err(_)) => {
            session::OWN.to_owned()
        }
        (_, Err(error)) => return display(session::error(error), cli.json),
    };
    let agent = session::cli_own().unwrap_or_else(|| "terminal".to_owned());
    let mut request = match action {
        Action::Mcp => {
            profile::client_env()?;
            if cfg!(target_os = "macos") {
                // Read the program file before an upgrade can replace it.
                std::thread::spawn(session::build);
            }
            let (own, _reserved) = session::own_connection();
            let agent = own.clone();
            let start = fixed.unwrap_or_else(|| own.clone());
            // Keep private delivery state outside the shared interpreter and daemon.
            let watches = std::sync::Mutex::new(HashMap::<String, workspace::Watches>::new());
            // When each session began in which this agent last ran a cell.
            let used = std::sync::Mutex::new(HashMap::<String, u64>::new());
            mcp::serve(own, start, move |mut req, cancellation| {
                let fields = req.as_object_mut().expect("calls are objects");
                let Some(Value::String(name)) = fields.remove("session") else {
                    return session::error(anyhow::anyhow!("call without a session"));
                };
                req["agent"] = json!(agent);
                let ordinary = !matches!(
                    req["op"].as_str(),
                    Some("events" | "task_get" | "task_cancel" | "task_release")
                ) && req["describe"] != true
                    && req["task"] != true;
                if ordinary {
                    req["notices"] = json!(true);
                }
                let mut response = session::call_cancellable(&name, &req, cancellation)
                    .unwrap_or_else(session::error);
                // A session ends when idle or stopped, and its next call starts
                // a new one that knows nothing of the variables it had.
                let fields = response.as_object_mut().expect("replies are objects");
                fields.remove("session_note");
                let began = fields.remove("session_began");
                if let Some(began) = began.as_ref().and_then(Value::as_u64) {
                    let mut used = used.lock().unwrap();
                    // Only a cell leaves variables to lose.
                    let before = if req["op"] == "execute" {
                        used.insert(name.clone(), began)
                    } else {
                        used.get(&name).copied()
                    };
                    if before.is_some_and(|before| before != began) {
                        if req["op"] != "execute" {
                            used.remove(&name);
                        }
                        let text = response["text"].as_str().unwrap_or_default();
                        response["text"] = json!(format!(
                            "{text}\n[irippybox] Session '{name}' ended after your last cell, because it was idle or stopped. This is a new one without your variables"
                        ));
                    }
                }
                // Only explicit, synchronous queries can consume a private
                // watch. Dashboard refreshes and cancelled cells must leave it pending.
                if (req["op"] == "jobs" || (req["op"] == "result" && req["watch"].is_boolean()))
                    && response["ok"] == true
                {
                    let mut watches = watches.lock().unwrap();
                    let here = watches.entry(name.clone()).or_default();
                    here.deliver(&name, &req, &mut response);
                }
                // Outside its own session, an agent sees where each reply came from.
                if ordinary && name != agent && response["session"].is_null() {
                    response["session"] = json!(name);
                }
                response
            })?;
            return Ok(ExitCode::SUCCESS);
        }
        Action::Daemon => {
            session::daemon(&name)?;
            return Ok(ExitCode::SUCCESS);
        }
        #[cfg(target_os = "macos")]
        Action::Guard => {
            process::guard();
            return Ok(ExitCode::SUCCESS);
        }
        #[cfg(windows)]
        Action::Lines { lines } => {
            show(io::stdout(), &lines.join("\n"))?;
            return Ok(ExitCode::SUCCESS);
        }
        Action::Doctor {
            languages,
            language,
        } => {
            let result = if languages || language.is_some() {
                languages::run(language.as_deref(), languages::Mode::Check, &[], None)
            } else {
                provision::doctor(&name)
            };
            return display(result.unwrap_or_else(session::error), cli.json);
        }
        Action::Setup {
            language,
            apply,
            packages,
            upgrade,
            rollback,
        } => {
            let mode = if apply {
                languages::Mode::Apply
            } else {
                languages::Mode::Preview
            };
            let change = if upgrade {
                Some(languages::Change::Upgrade)
            } else if rollback {
                Some(languages::Change::Rollback)
            } else {
                None
            };
            return display(
                languages::run(Some(&language), mode, &packages, change)
                    .unwrap_or_else(session::error),
                cli.json,
            );
        }
        Action::Sdk => {
            let base = "https://github.com/horus14-wq/irippybox";
            let version = env!("CARGO_PKG_VERSION");
            let guide = format!("{base}/tree/v{version}/sdk");
            let release = format!("{base}/releases/tag/v{version}");
            return display(
                json!({
                    "ok": true, "version": version, "guide": guide, "release": release,
                    "text": format!("Use a local irippybox binary with the matching SDK.\nPython, TypeScript, Rust and Go guides: {guide}\nLinux, macOS and Windows bundles, Python wheel and npm tarball: {release}")
                }),
                cli.json,
            );
        }
        Action::Skill {
            target,
            collaboration,
            runtimes,
            remove,
        } => {
            let skill = if collaboration {
                setup::skill::COLLABORATION
            } else if runtimes {
                setup::skill::RUNTIMES
            } else {
                setup::skill::EVERYDAY
            };
            return display(
                setup::skill::configure(target, skill, remove).unwrap_or_else(session::error),
                cli.json,
            );
        }
        Action::Install { target, provision } => {
            return display(
                provision::configure(target, fixed.as_deref(), false, provision)
                    .unwrap_or_else(session::error),
                cli.json,
            );
        }
        Action::Uninstall(target) => {
            return display(
                provision::configure(target, fixed.as_deref(), true, false)
                    .unwrap_or_else(session::error),
                cli.json,
            );
        }
        Action::Sessions { all: true } => {
            return display(
                session::overview_all(session::cli_own().as_deref()).unwrap_or_else(session::error),
                cli.json,
            );
        }
        Action::Sessions { all: false } => {
            let own = session::cli_own();
            let mut reply = session::overview(own.as_deref(), &name)?;
            if own.is_none() && reply["sessions"] == json!([]) {
                reply["text"] = json!("No sessions in this directory.");
            } else {
                let text = reply["text"].as_str().unwrap_or_default();
                reply["text"] = json!(format!(
                    "{text}\nUse one with irippybox --session NAME COMMAND."
                ));
            }
            return display(reply, cli.json);
        }
        Action::Config => {
            let mut config = json!({"mcpServers":{"irippybox":{
                "command":process::executable()?,
                "args":setup::server_args(fixed.as_deref())
            }}});
            let env = profile::client_env()?;
            if !env.is_empty() {
                config["mcpServers"]["irippybox"]["env"] = json!(env);
            }
            show(io::stdout(), &serde_json::to_string_pretty(&config)?)?;
            return Ok(ExitCode::SUCCESS);
        }
        Action::Exec { mut code, language } => {
            if code == "-" {
                code.clear();
                io::stdin()
                    .take(8 * 1024 * 1024)
                    .read_to_string(&mut code)?;
                // Some editors start a file with a byte order mark.
                if code.starts_with('\u{feff}') {
                    code.remove(0);
                }
            }
            json!({"op":"execute","code":code,"language":language})
        }
        Action::Run { name: recipe, args } => match recipes::load(&recipe, &args) {
            Ok(request) => request,
            Err(error) => return display(session::error(error), cli.json),
        },
        Action::Inspect {
            language,
            name: Some(key),
        } => json!({"op":"inspect","language":language,"name":key}),
        Action::Inspect {
            language,
            name: None,
        } => json!({"op":"workspace","language":language}),
        Action::Bg { command, route } => {
            let mut request =
                json!({"op":"run","command":command,"background":true,"run_id_guard":true});
            if let Some(route) = route {
                request["route"] = json!(route);
            }
            request
        }
        Action::Route { label } => {
            // The grant comes on stdin so it never shows in a process list.
            let mut grant = String::new();
            io::stdin().take(1024).read_to_string(&mut grant)?;
            json!({"op":"route","label":label,"grant":grant.trim()})
        }
        Action::Verify {
            name: recipe,
            wait,
            fresh,
            show,
        } => {
            let mut request = json!({"op":"verify","name":recipe,"describe":show,"fresh":fresh,"run_id_guard":true});
            if wait {
                request["agent"] = json!(agent);
                let mut response = session::call(&name, &request)?;
                let reuse = (response["reused"].clone(), response["joined"].clone());
                if let Some(id) = response["id"].as_u64().filter(|_| response["ok"] == true) {
                    let Some(run) = response["run_id"].as_str().map(str::to_owned) else {
                        return display(jobs::run_changed(), cli.json);
                    };
                    let guarded = response["run_id_guard"] == true;
                    let key = jobs::job_key(id, guarded.then_some(run.as_str()));
                    let receipt = json!({"op":"result","id":key,"action":"receipt",
                        "wait_ms":jobs::MAX_WAIT_MS,"run_id_guard":true});
                    loop {
                        let start = std::time::Instant::now();
                        response = session::call(&name, &receipt).unwrap_or_else(session::error);
                        // Older daemons accept only an integer ID. Check the
                        // actual receipt as well before reporting a verdict.
                        if response["ok"] == true && response["receipt"]["run_id"] != run {
                            return display(jobs::run_changed(), cli.json);
                        }
                        if response["status"] != "running" || response["ok"] != true {
                            break;
                        }
                        let min_interval = std::time::Duration::from_millis(100);
                        std::thread::sleep(min_interval.saturating_sub(start.elapsed()));
                    }
                    if reuse.0.is_boolean() {
                        response["reused"] = reuse.0;
                        response["joined"] = reuse.1;
                    }
                    if response["status"] != "completed"
                        || response["returncode"] != 0
                        || response["receipt"]["checks"]["verdict"]
                            .as_str()
                            .is_some_and(|v| v != "passed")
                    {
                        response["ok"] = json!(false);
                    }
                }
                return display(response, cli.json);
            }
            request
        }
        Action::Receipt(job) => {
            json!({"op":"result","id":job.key(),"action":"receipt","run_id_guard":true})
        }
        Action::Handoff {
            summary,
            next,
            evidence,
            decision,
            question,
        } => {
            json!({"op":"handoff","summary":summary,"next_action":next,"evidence":evidence,"decisions":decision,"open_questions":question})
        }
        Action::Resume => json!({"op":"resume"}),
        Action::Progress { message } => json!({"op":"progress","message":message}),
        Action::Share { job, to, ttl } => json!({"op":"share","id":job.key(),"to":to,"ttl":ttl}),
        Action::Open { reference } => json!({"op":"open","reference":reference}),
        Action::Revoke { reference } => json!({"op":"revoke","reference":reference}),
        Action::Audit => json!({"op":"audit"}),
        Action::Jobs => {
            let mut response =
                session::call(&name, &json!({"op":"jobs"})).unwrap_or_else(session::error);
            if !cli.json && response["ok"] == true && response["text"] == "" {
                response["text"] = json!("No jobs in this session.");
            }
            return display(response, cli.json);
        }
        Action::Cancel(job) => json!({"op":"cancel","id":job.key()}),
        Action::Interrupt { language } => json!({"language":language,"op":"interrupt"}),
        Action::Reset { language } => json!({"language":language,"op":"reset"}),
        Action::Stop {
            folder: Some(folder),
        } => {
            return display(
                session::stop_elsewhere(&name, &folder).unwrap_or_else(session::error),
                cli.json,
            );
        }
        Action::Stop { folder: None } => json!({"op":"stop"}),
        Action::Result {
            job,
            wait_ms,
            stderr,
            tail,
            grep,
            start,
            end,
            offset,
            limit,
        } => {
            let action = if offset.is_some() {
                "read"
            } else if tail.is_some() {
                "tail"
            } else if grep.is_some() {
                "grep"
            } else if start.is_some() || end.is_some() {
                "lines"
            } else if stderr {
                "tail"
            } else {
                "summary"
            };
            json!({"op":"result","id":job.key(),"run_id_guard":true,"wait_ms":wait_ms,"stream":if stderr {"stderr"} else {"stdout"},"action":action,
                "n":tail,"pattern":grep,"start":start,"end":end,"offset":offset,"limit":limit.unwrap_or(65536)})
        }
    };
    request["agent"] = json!(agent);
    display(
        session::call(&name, &request).unwrap_or_else(session::error),
        cli.json,
    )
}

/// Print text and end its last line. A reader such as `head` may stop early,
/// which is no failure of the command.
fn show(mut stream: impl Write, text: &str) -> io::Result<()> {
    let ending = if text.ends_with('\n') { "" } else { "\n" };
    match write!(stream, "{text}{ending}").and_then(|()| stream.flush()) {
        Err(error) if error.kind() == io::ErrorKind::BrokenPipe => Ok(()),
        result => result,
    }
}

fn display(value: Value, as_json: bool) -> Result<ExitCode> {
    let ok = value["ok"] == true;
    if as_json {
        show(io::stdout(), &value.to_string())?;
    } else if let Some(text) = value["text"].as_str() {
        if ok {
            show(io::stdout(), text)?;
        } else {
            show(io::stderr(), text)?;
        }
        for note in ["note", "session_note"] {
            if let Some(note) = value[note].as_str() {
                show(io::stderr(), note)?;
            }
        }
        if value["selection_truncated"] == true {
            let hint = "Output truncated. Narrow the selection or check capture limits.";
            show(io::stderr(), hint)?;
        }
    }
    Ok(if ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    })
}

fn main() -> Result<ExitCode> {
    files::settle();
    run()
}
