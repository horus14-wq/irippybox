mod events;
mod jobs;
mod kernel;
mod mcp;
mod profile;
mod provision;
mod recipes;
mod session;
mod setup;
mod workspace;

use anyhow::Result;
use clap::{Parser, Subcommand};
use serde_json::{Value, json};
use std::io::{self, Read};
use std::process::{Child, Command, ExitCode};
use std::sync::{LazyLock, mpsc};

// Linux's parent-death signal tracks the thread that launched the child.
// The service handles requests on short-lived threads, so use one persistent
// spawner. The caller holds its socket open until spawn() replies.
fn spawn_child(mut command: Command) -> io::Result<Child> {
    type Task = (Command, mpsc::Sender<io::Result<Child>>);
    static SPAWNER: LazyLock<io::Result<mpsc::Sender<Task>>> = LazyLock::new(|| {
        let (tx, rx) = mpsc::channel::<Task>();
        // Deliberately detached for the lifetime of this process.
        let handle = std::thread::Builder::new()
            .name("process-launcher".into())
            .spawn(move || {
                for (mut command, reply) in rx {
                    let _ = reply.send(command.spawn());
                }
            })?;
        drop(handle);
        Ok(tx)
    });
    let parent = std::process::id() as libc::pid_t;
    use std::os::unix::process::CommandExt;
    // SAFETY: only async-signal-safe system calls in the forked child.
    unsafe {
        command.pre_exec(move || {
            if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL) != 0 {
                return Err(io::Error::last_os_error());
            }
            if libc::getppid() != parent {
                return Err(io::Error::from_raw_os_error(libc::ESRCH));
            }
            Ok(())
        });
    }
    let (tx, rx) = mpsc::channel();
    SPAWNER
        .as_ref()
        .map_err(|e| io::Error::new(e.kind(), e.to_string()))?
        .send((command, tx))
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
    /// Share a named session in the current directory.
    #[arg(
        long,
        short,
        env = "IRIPPYBOX_SESSION",
        default_value = "default",
        allow_hyphen_values = true,
        global = true
    )]
    session: String,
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
    /// Execute Python in this session. Use - to read a multiline cell from stdin.
    Exec {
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
    Inspect { name: Option<String> },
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
        #[arg(long)]
        stderr: bool,
        #[arg(long,conflicts_with_all=["grep","start","end"])]
        tail: Option<u64>,
        /// Literal text to find. It may start with a hyphen.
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
    /// Interrupt the current Python cell.
    Interrupt,
    /// Clear Python state but retain shell jobs and results.
    Reset,
    /// Stop the session. Archived job results survive, Python variables do not.
    Stop,
    /// Show sessions in this directory.
    Sessions,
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
        #[arg(long)]
        collaboration: bool,
        /// Remove an unmodified skill installed by irippybox.
        #[arg(long, requires = "client")]
        remove: bool,
    },
    /// Find SDKs for scripts and applications that control local sessions.
    Sdk,
    /// Check Python availability, selected profile and session configuration.
    Doctor,
    #[command(hide = true)]
    Daemon,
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
    let cli = Cli::parse();
    let name = cli.session;
    let request = match cli.command.unwrap_or(Action::Mcp) {
        Action::Mcp => {
            profile::client_env()?;
            // Keep private delivery state outside the shared interpreter and daemon.
            let watches = std::sync::Mutex::new(workspace::Watches::default());
            mcp::serve(move |mut req, cancellation| {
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
                // Only explicit, synchronous queries can consume a private
                // watch. Dashboard refreshes and cancelled cells must leave it pending.
                if (req["op"] == "jobs" || (req["op"] == "result" && req["watch"].is_boolean()))
                    && response["ok"] == true
                {
                    watches.lock().unwrap().deliver(&name, &req, &mut response);
                }
                response
            })?;
            return Ok(ExitCode::SUCCESS);
        }
        Action::Daemon => {
            session::daemon(&name)?;
            return Ok(ExitCode::SUCCESS);
        }
        Action::Doctor => {
            return display(
                provision::doctor(&name).unwrap_or_else(session::error),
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
                    "text": format!("Use a local irippybox binary with the matching SDK.\nPython, TypeScript, Rust and Go guides: {guide}\nLinux bundles, Python wheel and npm tarball: {release}")
                }),
                cli.json,
            );
        }
        Action::Skill {
            target,
            collaboration,
            remove,
        } => {
            return display(
                setup::skill::configure(target, collaboration, remove)
                    .unwrap_or_else(session::error),
                cli.json,
            );
        }
        Action::Install { target, provision } => {
            return display(
                provision::configure(target, &name, false, provision)
                    .unwrap_or_else(session::error),
                cli.json,
            );
        }
        Action::Uninstall(target) => {
            return display(
                provision::configure(target, &name, true, false).unwrap_or_else(session::error),
                cli.json,
            );
        }
        Action::Sessions => return display(session::list()?, cli.json),
        Action::Config => {
            let mut config = json!({"mcpServers":{"irippybox":{
                "command":std::env::current_exe()?,
                "args":["--session",name,"mcp"]
            }}});
            let env = profile::client_env()?;
            if !env.is_empty() {
                config["mcpServers"]["irippybox"]["env"] = json!(env);
            }
            println!("{}", serde_json::to_string_pretty(&config)?);
            return Ok(ExitCode::SUCCESS);
        }
        Action::Exec { mut code } => {
            if code == "-" {
                code.clear();
                io::stdin()
                    .take(8 * 1024 * 1024)
                    .read_to_string(&mut code)?;
            }
            json!({"op":"execute","code":code})
        }
        Action::Run { name: recipe, args } => match recipes::load(&recipe, &args) {
            Ok(request) => request,
            Err(error) => return display(session::error(error), cli.json),
        },
        Action::Inspect { name: Some(key) } => json!({"op":"inspect","name":key}),
        Action::Inspect { name: None } => json!({"op":"workspace"}),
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
            let request = json!({"op":"verify","name":recipe,"describe":show,"fresh":fresh,"run_id_guard":true});
            if wait {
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
        Action::Interrupt => json!({"op":"interrupt"}),
        Action::Reset => json!({"op":"reset"}),
        Action::Stop => json!({"op":"stop"}),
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
            } else {
                "summary"
            };
            json!({"op":"result","id":job.key(),"run_id_guard":true,"wait_ms":wait_ms,"stream":if stderr {"stderr"} else {"stdout"},"action":action,
                "n":tail,"pattern":grep,"start":start,"end":end,"offset":offset,"limit":limit.unwrap_or(65536)})
        }
    };
    display(
        session::call(&name, &request).unwrap_or_else(session::error),
        cli.json,
    )
}

fn display(value: Value, as_json: bool) -> Result<ExitCode> {
    let ok = value["ok"] == true;
    if as_json {
        println!("{value}");
    } else if let Some(text) = value["text"].as_str() {
        let ending = if text.ends_with('\n') { "" } else { "\n" };
        if ok {
            print!("{text}{ending}");
        } else {
            eprint!("{text}{ending}");
        }
        if value["selection_truncated"] == true {
            eprintln!("Output truncated. Narrow the selection or check capture limits.");
        }
    }
    Ok(if ok {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    })
}

fn main() -> Result<ExitCode> {
    run()
}
