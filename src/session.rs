//! Abstract Linux sockets disappear with the process, including after crashes.
//! Both ends verify the peer uid before passing any user code or state.
use crate::jobs::Jobs;
use crate::kernel::{Kernel, read_frame, write_frame};
use crate::workspace::Workspace;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use std::hash::{DefaultHasher, Hash, Hasher};
use std::io::{BufReader, ErrorKind, Write};
use std::net::Shutdown;
use std::os::fd::AsRawFd;
use std::os::linux::net::SocketAddrExt;
use std::os::unix::net::{SocketAddr, UnixListener, UnixStream};
use std::os::unix::process::CommandExt;
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

pub(crate) const MAX_CLIENTS: usize = 32;

fn uid() -> libc::uid_t {
    // SAFETY: geteuid has no preconditions.
    unsafe { libc::geteuid() }
}

fn check_peer(stream: &UnixStream) -> Result<libc::pid_t> {
    let mut cred = libc::ucred {
        pid: 0,
        uid: 0,
        gid: 0,
    };
    let mut len = size_of::<libc::ucred>() as libc::socklen_t;
    // SAFETY: cred and len are writable and the socket is borrowed for this call.
    let rc = unsafe {
        libc::getsockopt(
            stream.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_PEERCRED,
            (&raw mut cred).cast(),
            &mut len,
        )
    };
    ensure!(
        rc == 0 && len as usize == size_of::<libc::ucred>() && cred.uid == uid(),
        "session peer has a different uid or could not be verified"
    );
    Ok(cred.pid)
}

fn prefix() -> Result<String> {
    let mut hash = DefaultHasher::new();
    std::env::current_dir()?.hash(&mut hash);
    let policy = crate::profile::scope()?;
    if !policy.is_empty() {
        policy.hash(&mut hash);
    }
    // A client that never opted into persistence must not join a daemon
    // that will silently write its shell output to disk.
    if let Some(state) = std::env::var_os("IRIPPYBOX_STATE_DIR") {
        let root = std::path::Path::new(&state);
        ensure!(
            root.is_absolute(),
            "IRIPPYBOX_STATE_DIR must be an absolute path"
        );
        root.hash(&mut hash);
    }
    Ok(format!("irippybox.{}.{:016x}.", uid(), hash.finish()))
}

pub fn validate_name(name: &str) -> Result<()> {
    ensure!(
        (1..=48).contains(&name.len())
            && name
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"-_.".contains(&c)),
        "session names require 1–48 ASCII letters, numbers, dots, underscores or hyphens"
    );
    Ok(())
}

fn address(name: &str) -> Result<SocketAddr> {
    validate_name(name)?;
    Ok(SocketAddr::from_abstract_name(format!(
        "{}{name}",
        prefix()?
    ))?)
}

pub fn list() -> Result<Value> {
    let marker = format!("@{}", prefix()?);
    let table = std::fs::read_to_string("/proc/net/unix")?;
    let mut names: Vec<_> = table
        .lines()
        .filter_map(|line| {
            let name = line.split_whitespace().nth(7)?.strip_prefix(&marker)?;
            address(name).ok().map(|_| name)
        })
        .collect();
    names.sort_unstable();
    names.dedup();
    let text = if names.is_empty() {
        "No sessions in this directory.".into()
    } else {
        names.join("\n")
    };
    Ok(json!({"ok":true, "text":text, "sessions":names}))
}

/// A stable classification for clients, independent of the human-readable detail.
#[derive(Debug)]
struct Refusal {
    code: &'static str,
    detail: String,
}

impl std::fmt::Display for Refusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.detail)
    }
}

impl std::error::Error for Refusal {}

pub(crate) fn refuse(code: &'static str, detail: impl Into<String>) -> anyhow::Error {
    Refusal {
        code,
        detail: detail.into(),
    }
    .into()
}

pub fn error(err: impl Into<anyhow::Error>) -> Value {
    let err = err.into();
    let mut reply = json!({"ok":false,"text":format!("{err:#}")});
    if let Some(refusal) = err.downcast_ref::<Refusal>() {
        reply["error_code"] = json!(refusal.code);
    }
    reply
}

fn launch(name: &str) -> Result<()> {
    let mut cmd = Command::new(std::env::current_exe()?);
    cmd.args(["--session", name, "daemon"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    // SAFETY: setsid is async-signal-safe and runs only in the child.
    unsafe {
        cmd.pre_exec(|| {
            if libc::setsid() < 0 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = cmd.spawn()?;
    let stdout = child.stdout.take().unwrap();
    thread::spawn(move || {
        let _ = child.wait();
    });
    let reply =
        read_frame(&mut BufReader::new(stdout)).context("could not start session daemon")?;
    ensure!(reply["ok"] == true, "{}", reply["text"]);
    Ok(())
}

/// A cancellation belongs to a single client socket. Half-close its write
/// side so the daemon can finish cleanup before the next queued call starts.
#[derive(Default)]
pub enum Cancellation {
    #[default]
    Pending,
    Connected(UnixStream),
    Cancelled,
}

impl Cancellation {
    pub fn cancel(&mut self) {
        if let Self::Connected(socket) = self {
            let _ = socket.shutdown(Shutdown::Write);
        }
        *self = Self::Cancelled;
    }
}

pub fn call(name: &str, request: &Value) -> Result<Value> {
    call_cancellable(name, request, None)
}

pub fn call_cancellable(
    name: &str,
    request: &Value,
    cancellation: Option<&Mutex<Cancellation>>,
) -> Result<Value> {
    let addr = address(name)?;
    let mut conn = match UnixStream::connect_addr(&addr) {
        Ok(c) => c,
        Err(e) if e.kind() == ErrorKind::ConnectionRefused => {
            let op = request["op"].as_str();
            let archived_query = matches!(
                op,
                Some("jobs" | "result" | "task_get" | "task_cancel" | "task_release" | "resume")
            ) && std::env::var_os("IRIPPYBOX_STATE_DIR").is_some();
            if !(archived_query
                || matches!(
                    op,
                    Some(
                        "execute" | "run" | "verify" | "events" | "progress" | "handoff" | "route"
                    )
                ))
            {
                return Err(refuse(
                    "no_session",
                    format!("no active session '{name}' in this directory. Run exec or bg first"),
                ));
            }
            launch(name)?;
            UnixStream::connect_addr(&addr)?
        }
        Err(e) => return Err(e.into()),
    };
    check_peer(&conn)?;
    if let Some(token) = cancellation {
        let mut state = token.lock().unwrap();
        ensure!(
            !matches!(*state, Cancellation::Cancelled),
            "request cancelled"
        );
        *state = Cancellation::Connected(conn.try_clone()?);
    }
    let reply =
        write_frame(&mut conn, request).and_then(|()| read_frame(&mut BufReader::new(conn)));
    // Shutdown can close a parked read before its waiter has flushed the
    // interrupted receipt. Do not retry by number against a new session.
    if request["op"] == "result"
        && let Err(err) = &reply
        && let Some(io) = err.downcast_ref::<std::io::Error>()
        && matches!(
            io.kind(),
            ErrorKind::UnexpectedEof | ErrorKind::ConnectionReset | ErrorKind::BrokenPipe
        )
    {
        return Err(refuse("no_session", "session closed while reading the job"));
    }
    reply.map(|value| explain_legacy_guard(request, value))
}

fn explain_legacy_guard(request: &Value, reply: Value) -> Value {
    // A v0.8 supervisor only accepts a numeric job selector. Recognize its
    // two exact refusals for a compound selector. Never retry without the guard.
    if request["id"].is_object()
        && reply["ok"] == false
        && reply.get("error_code").is_none()
        && matches!(
            (request["op"].as_str(), reply["text"].as_str()),
            (
                Some("result" | "cancel"),
                Some("id must be a nonnegative integer")
            ) | (Some("share"), Some("missing job ID"))
        )
    {
        return error(refuse(
            "guard_unsupported",
            "This session uses an older supervisor that cannot check run IDs. Save your work and restart the session with the updated CLI.",
        ));
    }
    reply
}

#[test]
fn only_explain_legacy_id_refusals_when_a_run_was_requested() {
    for (op, text) in [
        ("result", "id must be a nonnegative integer"),
        ("cancel", "id must be a nonnegative integer"),
        ("share", "missing job ID"),
    ] {
        let key = crate::jobs::job_key(1, Some("run_test"));
        let guarded = json!({"op":op,"id":key});
        let plain = json!({"op":op,"id":1});
        let old = json!({"ok":false,"text":text});
        let current = crate::jobs::run_changed();
        assert_eq!(
            explain_legacy_guard(&guarded, old.clone())["error_code"],
            "guard_unsupported"
        );
        assert_eq!(explain_legacy_guard(&plain, old.clone()), old);
        assert_eq!(explain_legacy_guard(&guarded, current.clone()), current);
    }
}

struct Service {
    kernel: Kernel,
    jobs: Jobs,
    workspace: Workspace,
    stop_reply: Mutex<Option<UnixStream>>,
}

impl Service {
    fn handle(&self, req: &Value, client: &UnixStream) -> Result<Value> {
        match req["op"].as_str() {
            Some("execute" | "inspect" | "workspace" | "reset") => {
                let response = self
                    .kernel
                    .request(req, &self.jobs, client, &self.workspace)?;
                if req["op"] == "reset" {
                    crate::events::publish("session.reset", json!({}));
                }
                Ok(response)
            }
            Some("events") => crate::events::poll(req),
            Some("shared_receipt") => {
                self.workspace
                    .shared_receipt(req, check_peer(client)?, &self.jobs)
            }
            Some("identity") => Ok(self.workspace.identity()),
            // Handled here and not in the workspace, which also serves
            // Python cells: a cell can use a route but never registers one.
            Some("route") => Ok(self.jobs.route(req)),
            Some("interrupt") => {
                let interrupted = self.kernel.interrupt(false, &self.jobs);
                Ok(
                    json!({"ok":true,"text":if interrupted {"Interrupt sent"} else {"No running cell"}}),
                )
            }
            _ => self.workspace.handle(req, &self.jobs, None),
        }
    }

    fn serve(&self, mut socket: UnixStream, addr: &SocketAddr) -> Result<()> {
        check_peer(&socket)?;
        socket.set_read_timeout(Some(Duration::from_secs(10)))?;
        socket.set_write_timeout(Some(Duration::from_secs(10)))?;
        let request = read_frame(&mut BufReader::new(&socket))?;
        if request["op"] == "stop" {
            *self.stop_reply.lock().unwrap() = Some(socket);
            // Wake the listener. It closes the address before acknowledging stop.
            let _ = UnixStream::connect_addr(addr);
            return Ok(());
        }
        let mut response = self.handle(&request, &socket).unwrap_or_else(error);
        if request["run_id_guard"] == true && response["run_id"].is_string() {
            response["run_id_guard"] = json!(true);
        }
        if request["notices"] == true {
            let notices = self.jobs.take_notices();
            if !notices.is_empty() {
                response["text"] = json!(format!(
                    "{}\n[irippybox] {}",
                    response["text"].as_str().unwrap_or_default(),
                    notices.join("; ")
                ));
            }
        }
        write_frame(&mut socket, &response)
    }
}

pub fn daemon(name: &str) -> Result<()> {
    let listener = match UnixListener::bind_addr(&address(name)?) {
        Ok(listener) => listener,
        Err(e) if e.kind() == ErrorKind::AddrInUse => {
            return write_frame(std::io::stdout(), &json!({"ok":true}));
        }
        Err(e) => return write_frame(std::io::stdout(), &error(e)),
    };
    let jobs = match Jobs::open(name) {
        Ok(jobs) => jobs,
        Err(e) => return write_frame(std::io::stdout(), &error(e)),
    };
    let workspace = match Workspace::new(name).and_then(|workspace| {
        crate::events::init()?;
        Ok(workspace)
    }) {
        Ok(value) => value,
        Err(e) => return write_frame(std::io::stdout(), &error(e)),
    };
    let service = Arc::new(Service {
        kernel: Kernel::default(),
        jobs,
        workspace,
        stop_reply: Mutex::new(None),
    });
    write_frame(std::io::stdout(), &json!({"ok":true}))?;
    std::io::stdout().flush()?;
    let addr = listener.local_addr()?;
    let mut last = Instant::now();
    let outcome: Result<()> = loop {
        if let Some(reply) = service.stop_reply.lock().unwrap().take() {
            service.kernel.interrupt(true, &service.jobs);
            let result = service.jobs.shutdown();
            drop(listener);
            let response = match result {
                Ok(()) => json!({"ok":true,"text":"Session stopped"}),
                Err(e) => error(e.context("Session stopped but could not save jobs")),
            };
            return write_frame(reply, &response);
        }
        let mut poll = libc::pollfd {
            fd: listener.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        // SAFETY: poll points to a single valid pollfd with a live descriptor.
        let ready = unsafe { libc::poll(&mut poll, 1, 500) };
        if ready < 0 {
            let err = std::io::Error::last_os_error();
            if err.kind() == ErrorKind::Interrupted {
                continue;
            }
            break Err(err.into());
        }
        if ready == 0 {
            if Arc::strong_count(&service) > 1 || service.jobs.active() {
                last = Instant::now();
            } else if last.elapsed() >= Duration::from_secs(3600) {
                break Ok(());
            }
            continue;
        }
        let (mut socket, _) = match listener.accept() {
            Ok(pair) => pair,
            Err(err)
                if matches!(
                    err.kind(),
                    ErrorKind::Interrupted | ErrorKind::ConnectionAborted | ErrorKind::WouldBlock
                ) =>
            {
                continue;
            }
            Err(err)
                if matches!(
                    err.raw_os_error(),
                    Some(libc::EMFILE | libc::ENFILE | libc::ENOBUFS | libc::ENOMEM)
                ) =>
            {
                // The pending connection keeps the listener readable. Avoid
                // spinning while existing clients release resources.
                thread::sleep(Duration::from_millis(100));
                continue;
            }
            Err(err) => break Err(err.into()),
        };
        last = Instant::now();
        if Arc::strong_count(&service) > MAX_CLIENTS {
            let _ = write_frame(
                &mut socket,
                &error(refuse("busy", "session connection limit reached")),
            );
            continue;
        }
        let shared = service.clone();
        let addr = addr.clone();
        thread::spawn(move || {
            let _ = shared.serve(socket, &addr);
        });
    };
    service.kernel.interrupt(true, &service.jobs);
    service.jobs.shutdown()?;
    outcome
}
