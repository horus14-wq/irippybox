//! Find, start and serve sessions. Both ends of a connection verify that they
//! belong to the same user before passing any user code or state.
use crate::files::{identity, user};
use crate::ipc::{self, Address, Listener, Stream, check_peer};
use crate::jobs::Jobs;
use crate::kernel::{Kernel, read_frame, write_frame};
use crate::process;
use crate::workspace::Workspace;
use anyhow::{Context, Result, ensure};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, HashSet};
use std::hash::{DefaultHasher, Hash, Hasher};
use std::io::{BufReader, ErrorKind, Write};
use std::net::Shutdown;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, LazyLock, Mutex};
use std::thread;
use std::time::{Duration, Instant};

pub(crate) const MAX_CLIENTS: usize = 32;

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
    Ok(format!("irippybox.{}.{:016x}.", user(), hash.finish()))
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

fn address(name: &str) -> Result<Address> {
    validate_name(name)?;
    Ok(Address::new(format!("{}{name}", prefix()?)))
}

/// Selects an agent's own session wherever a session name is accepted.
pub const OWN: &str = "own";
/// The session of a plain terminal, which belongs to no known agent.
const TERMINAL: &str = "default";
/// Conversation IDs that agent hosts give to the processes they start.
const HOSTS: [(&str, &str); 3] = [
    ("CLAUDE_CODE_SESSION_ID", "claude"),
    ("GEMINI_SESSION_ID", "gemini"),
    ("GROK_SESSION_ID", "grok"),
];

fn agent_name(label: &str, key: &str) -> String {
    // Hash the whole ID, since time-ordered IDs of agents that began together
    // share their first digits. The name must also survive an upgrade.
    let digest = format!("{:x}", Sha256::digest(key));
    format!("{label}-{}", &digest[..8])
}

/// Name a session after its agent's conversation. An agent that restarts in
/// the same conversation then finds the same session.
fn conversation(inherited: &[u8]) -> Option<String> {
    HOSTS.iter().find_map(|(variable, label)| {
        let id = std::env::var(variable).ok().filter(|id| !id.is_empty())?;
        let entry = format!("{variable}={id}");
        let passed_on = inherited
            .split(|byte| *byte == 0)
            .any(|other| other == entry.as_bytes());
        (!passed_on).then(|| agent_name(label, &id))
    })
}

/// Find the own session of the agent at the other end of this MCP connection.
/// The listener, if any, reserves that name for as long as the caller holds it.
pub fn own_connection() -> (String, Option<Listener>) {
    let parent = process::parent();
    // A host sets its variable for its children only. If the host itself has
    // the same value, it came from an outer agent that started this host.
    if let Some(name) = conversation(&process::environment(parent)) {
        return (name, None);
    }
    let label = host_label(&process::program_name(parent));
    let started = process::look_up(parent).map_or(0, |host| host.started);
    let base = agent_name(&label, &format!("{parent}.{started}"));
    // One host process can hold several conversations, each with a connection
    // of its own. A bad setting in the scope is reported by the first call.
    let scope = prefix().unwrap_or_default();
    let mut name = base.clone();
    let mut n = 1;
    loop {
        match Address::new(format!("claim.{scope}{name}")).bind() {
            Ok(listener) => return (name, Some(listener)),
            Err(e) if e.kind() == ErrorKind::AddrInUse => {
                n += 1;
                name = format!("{base}-{n}");
            }
            Err(_) => return (name, None),
        }
    }
}

/// A label for the program that hosts an agent.
fn host_label(program: &str) -> String {
    let label: String = program
        .chars()
        .take_while(char::is_ascii_alphanumeric)
        .collect::<String>()
        .to_ascii_lowercase();
    // Interpreters, shells and bare version numbers do not name an agent.
    let generic = label.starts_with(|c: char| c.is_ascii_digit())
        || label.starts_with("python")
        || matches!(
            label.as_str(),
            "" | "node" | "bun" | "deno" | "sh" | "bash" | "zsh" | "dash" | "fish" | "env" | "uv"
        );
    if generic { "agent".into() } else { label }
}

/// Tells the cells and jobs of a session which one they run in, followed by
/// the own session of the agent that started it, if known.
const INSIDE: &str = "IRIPPYBOX_INSIDE";

/// Read `INSIDE`. The session's processes also inherit the conversation ID of
/// the agent that started it, which says nothing about the agent whose cell
/// runs now. An agent started in here has an ID of its own, and is no part of
/// this session.
fn enclosing(inside: Option<&str>, own: Option<&str>) -> Option<String> {
    let (session, starter) = inside?.split_once(' ')?;
    (validate_name(session).is_ok() && starter == own.unwrap_or_default())
        .then(|| session.to_owned())
}

/// The session this CLI runs in, and the own session of its agent.
fn cli_place() -> (Option<String>, Option<String>) {
    let own = conversation(&[]);
    let inside = std::env::var(INSIDE).ok();
    let inside = enclosing(inside.as_deref(), own.as_deref());
    // In a session of another name anyone could have started this command.
    let own = own.filter(|own| inside.as_ref().is_none_or(|session| session == own));
    (inside, own)
}

/// Resolve the session of a CLI command. An agent's shell commands reach the
/// same session as its MCP tools. In a cell or job it is the session around it.
pub fn cli_name(asked: Option<&str>) -> Result<String> {
    let (inside, own) = cli_place();
    match (asked, inside) {
        (Some(OWN), Some(session)) => own.with_context(|| {
            format!("this command runs in session '{session}', which any agent can use. Name the session you want with --session NAME")
        }),
        (Some(OWN), None) => own.context(
            "cannot tell which agent runs this terminal. Name its session with --session NAME",
        ),
        (Some(name), _) => Ok(name.to_owned()),
        (None, Some(session)) => Ok(session),
        (None, None) => Ok(own.unwrap_or_else(|| TERMINAL.to_owned())),
    }
}

/// The own session of the agent that runs this CLI, if its host is known.
pub fn cli_own() -> Option<String> {
    cli_place().1
}

#[test]
fn a_command_in_a_session_knows_it_from_a_nested_agent() {
    let team = || Some("team".to_owned());
    assert_eq!(enclosing(Some("team claude-1"), Some("claude-1")), team());
    assert_eq!(enclosing(Some("team "), None), team());
    assert_eq!(enclosing(Some("team claude-1"), Some("claude-2")), None);
    assert_eq!(enclosing(Some("team "), Some("claude-2")), None);
    assert_eq!(enclosing(Some("bad/name "), None), None);
    assert_eq!(enclosing(None, None), None);
}

fn live() -> Result<Vec<String>> {
    let marker = prefix()?;
    Ok(ipc::listening()?
        .iter()
        .filter_map(|address| address.strip_prefix(&marker))
        .filter(|name| validate_name(name).is_ok())
        .map(str::to_owned)
        .collect())
}

/// A session of any folder, found without knowing the path it started in.
struct Found {
    name: String,
    /// Tells apart sessions of the same name.
    id: String,
    address: Address,
    folder: PathBuf,
    /// Device and inode of the folder, unless it was removed.
    identity: Option<String>,
}

/// Find the running sessions of this user in all folders.
fn everywhere() -> Result<Vec<Found>> {
    let marker = format!("irippybox.{}.", user());
    Ok(ipc::listening()?
        .iter()
        .filter_map(|full| {
            let (id, name) = full.strip_prefix(&marker)?.split_once('.')?;
            validate_name(name).ok()?;
            let address = Address::new(full.clone());
            let pid = check_peer(&address.connect().ok()?).ok()?;
            // The daemon stays in its folder, so this follows a rename.
            let (folder, identity) = process::folder(pid)?;
            Some(Found {
                name: name.to_owned(),
                id: id.to_owned(),
                address,
                folder,
                identity,
            })
        })
        .collect())
}

/// List the sessions of all folders. A session keeps running when its folder
/// is renamed or removed, and is then out of reach by its old path.
pub fn overview_all(own: Option<&str>) -> Result<Value> {
    let mut lines = Vec::new();
    let mut details = Vec::new();
    for found in everywhere()? {
        let state = peek_address(&found.address);
        let what = match &state {
            Ok(state) => activity(state, own),
            Err(silence) => silence.text().into(),
        };
        lines.push(format!(
            "{} in {} [{}]: {what}",
            found.name,
            found.folder.display(),
            found.id
        ));
        let mut row = state.unwrap_or_else(|_| json!({}));
        row["name"] = json!(found.name);
        row["folder"] = json!(found.folder.to_string_lossy());
        row["folder_exists"] = json!(found.identity.is_some());
        row["id"] = json!(found.id);
        details.push(row);
    }
    let text = if lines.is_empty() {
        "No sessions".to_owned()
    } else {
        lines.join("\n")
    };
    Ok(json!({"ok":true,"text":text,"details":details}))
}

/// Stop a session of another folder, given by path or by the ID that
/// `overview_all` shows.
pub fn stop_elsewhere(name: &str, folder: &str) -> Result<Value> {
    let path = std::path::absolute(folder)?;
    let real = path.canonicalize().unwrap_or_else(|_| path.clone());
    let deleted = PathBuf::from(format!("{} (deleted)", path.display()));
    let mut found = everywhere()?;
    found.retain(|session| {
        session.name == name
            && (session.id == folder || [&path, &real, &deleted].contains(&&session.folder))
    });
    match found.as_slice() {
        [] => Err(refuse(
            "no_session",
            format!("no active session '{name}' in {folder}. List all with sessions --all"),
        )),
        [session] => exchange(session.address.connect()?, &json!({"op":"stop"}), None),
        several => {
            let ids: Vec<_> = several.iter().map(|session| session.id.as_str()).collect();
            Err(refuse(
                "ambiguous",
                format!(
                    "{} sessions named '{name}' run in {folder}. Stop one with --folder ID, where ID is one of {}",
                    ids.len(),
                    ids.join(", ")
                ),
            ))
        }
    }
}

/// Mention sessions that started in this same folder under an earlier path.
fn earlier_path() -> Option<String> {
    let here = identity(Path::new("."))?;
    let known = live().ok()?;
    let marker = prefix().ok()?;
    let id = marker.trim_end_matches('.').rsplit('.').next()?;
    let left: Vec<_> = everywhere()
        .ok()?
        .into_iter()
        .filter(|session| session.identity.as_ref() == Some(&here) && session.id != id)
        // A session with other settings has another ID too, but this path.
        .filter(|session| !known.contains(&session.name))
        .map(|session| format!("'{}' [{}]", session.name, session.id))
        .collect();
    (!left.is_empty()).then(|| {
        format!(
            "This folder also has sessions that started under an earlier path or with other settings: {}. End one with stop --session NAME --folder ID",
            left.join(", ")
        )
    })
}

/// Identify the executable of this process. Builds from different sources can
/// have the same version number, and a session outlives an upgrade. These are
/// the first digits that sha256sum prints for the file.
pub fn build() -> &'static str {
    static BUILD: LazyLock<String> = LazyLock::new(|| {
        std::fs::read(process::image()).map_or_else(
            |_| "unknown".to_owned(),
            |file| format!("{:x}", Sha256::digest(file))[..8].to_owned(),
        )
    });
    &BUILD
}

pub fn version() -> String {
    format!("{} (build {})", env!("CARGO_PKG_VERSION"), build())
}

/// Why a session gives no details.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Silence {
    Absent,
    Older,
    Busy,
}

impl Silence {
    fn text(self) -> &'static str {
        match self {
            Self::Absent => "not started, its first cell or job starts it",
            Self::Older => "no details, it runs an older irippybox version",
            Self::Busy => "no details, it did not answer in time and may be busy",
        }
    }
}

/// Ask a live session who uses it. This never starts one or waits for long.
fn peek(name: &str) -> std::result::Result<Value, Silence> {
    peek_address(&address(name).map_err(|_| Silence::Absent)?)
}

fn peek_address(address: &Address) -> std::result::Result<Value, Silence> {
    let ask = || -> Result<Value> {
        let mut conn = address.connect()?;
        check_peer(&conn)?;
        let limit = Some(Duration::from_millis(500));
        conn.set_read_timeout(limit)?;
        conn.set_write_timeout(limit)?;
        write_frame(&mut conn, &json!({"op":"peek"}))?;
        read_frame(&mut BufReader::new(conn))
    };
    let mut reply = ask().map_err(|error| {
        let kind = error.downcast_ref::<std::io::Error>().map(|e| e.kind());
        if kind == Some(ErrorKind::ConnectionRefused) {
            Silence::Absent
        } else {
            Silence::Busy
        }
    })?;
    // A session that predates this question refuses it.
    if reply["ok"] != true {
        return Err(Silence::Older);
    }
    if let Some(fields) = reply.as_object_mut() {
        fields.remove("ok");
        fields.remove("text");
    }
    Ok(reply)
}

fn users(state: &Value) -> impl Iterator<Item = (&str, u64)> {
    let agents = state["agents"].as_array().into_iter().flatten();
    agents.filter_map(|agent| Some((agent["name"].as_str()?, agent["last_used"].as_u64()?)))
}

fn ago(ms: u64) -> String {
    match ms / 1000 {
        0..60 => "just now".into(),
        s @ 60..3600 => format!("{} min ago", s / 60),
        s => format!("{} h ago", s / 3600),
    }
}

/// Describe a session's users and current work in one line.
fn activity(state: &Value, own: Option<&str>) -> String {
    let now = crate::events::now();
    let users: Vec<_> = users(state)
        .map(|(name, last)| {
            let who = if Some(name) == own { "you" } else { name };
            format!("{who} ({})", ago(now.saturating_sub(last)))
        })
        .collect();
    let mut parts = vec![if users.is_empty() {
        "no cells or jobs yet".into()
    } else {
        format!("used by {}", users.join(", "))
    }];
    if let Some(cells) = state["active_cells"].as_array()
        && cells.iter().any(|cell| cell["kernel"] != "python")
    {
        for cell in cells {
            let kernel = cell["kernel"].as_str().unwrap_or("unknown");
            parts.push(match cell["agent"].as_str() {
                Some(name) => format!("running a {kernel} cell for {name}"),
                None => format!("running a {kernel} cell"),
            });
        }
    } else if state["busy"] == true {
        parts.push(match state["busy_agent"].as_str() {
            Some(name) if Some(name) == own => "running your cell".into(),
            Some(name) => format!("running a cell for {name}"),
            None => "running a cell".into(),
        });
    }
    if let Some(n) = state["running_jobs"].as_u64().filter(|n| *n > 0) {
        parts.push(format!("{n} running job{}", if n == 1 { "" } else { "s" }));
    }
    if let Some(summary) = state["handoff"].as_str() {
        parts.push(format!("handoff: {summary}"));
    }
    if state["build"] != build() {
        // Without the field it is a build from before builds were reported.
        let other = state["build"].as_str().unwrap_or("older");
        parts.push(format!(
            "runs another irippybox build ({other}, this one is {})",
            build()
        ));
    }
    parts.join("; ")
}

/// List the sessions of this directory, who uses each and what runs there.
/// The caller's own and current sessions appear even before they start.
pub fn overview(own: Option<&str>, current: &str) -> Result<Value> {
    let live = live()?;
    let mut details = Vec::new();
    let mut lines = Vec::new();
    let expected = [Some(current), own].into_iter().flatten();
    let all: BTreeSet<&str> = live.iter().map(String::as_str).chain(expected).collect();
    for name in all {
        let state = peek(name);
        let what = match &state {
            Ok(state) => activity(state, own),
            Err(silence) => silence.text().into(),
        };
        let role = match (Some(name) == own, name == current) {
            (true, true) => " (your own, current)",
            (true, false) => " (your own)",
            (false, true) => " (current)",
            (false, false) => "",
        };
        lines.push(format!("{name}{role}: {what}"));
        let mut row = state.unwrap_or_else(|_| json!({}));
        row["name"] = json!(name);
        details.push(row);
    }
    Ok(
        json!({"ok":true,"text":lines.join("\n"),"sessions":live,"details":details,
            "own":own,"current":current}),
    )
}

/// Explain what moving to a session means before any code runs there.
pub fn entered(name: &str, own: &str) -> Value {
    let state = peek(name);
    let mut text = if name == own {
        format!("You are now in your own session, {name}.")
    } else if state != Err(Silence::Absent) {
        format!("You are now in {name}. Everyone who uses it shares its variables and jobs.")
    } else {
        format!(
            "You are now in {name}, a new session. Other agents can join you there with sessions(use=\"{name}\")."
        )
    };
    let others: Vec<_> = state
        .iter()
        .flat_map(users)
        .map(|(agent, _)| agent)
        .filter(|agent| *agent != own)
        .collect();
    if !others.is_empty() {
        text.push_str(&format!(" Also used by {}.", others.join(", ")));
    }
    if name != own {
        text.push_str(" Return with sessions(use=\"own\").");
    }
    json!({"ok":true,"text":text,"current":name,"own":own,"others":others})
}

/// An agent that ran a cell or job here since this session started.
#[derive(Default)]
struct Member {
    last_used: u64,
    /// It ran a cell since the last reset, so it can have variables here.
    has_state: bool,
    /// A warning about lost state, until it has been told.
    lost: Option<String>,
    /// The other members it has been told about.
    met: HashSet<String>,
}

#[derive(Default)]
struct Members(BTreeMap<String, Member>, Unnamed);

/// All clients that give no agent name, such as commands in a terminal.
#[derive(Default)]
struct Unnamed {
    has_state: bool,
    lost: Option<String>,
}

impl Members {
    fn record_cell(&mut self, agent: Option<&str>) {
        match agent {
            Some(agent) => self.record(agent, true),
            None => self.1.has_state = true,
        }
    }

    /// A native interrupt may leave definitions alive. Only lift the
    /// shared reset guard if the entire kernel has gone away.
    fn report_loss(&mut self, reason: &str, ended: bool) {
        let unnamed = &mut self.1;
        let states = self
            .0
            .values_mut()
            .map(|member| (&mut member.has_state, &mut member.lost));
        for (has_state, lost) in states.chain([(&mut unnamed.has_state, &mut unnamed.lost)]) {
            if *has_state {
                *has_state = !ended;
                *lost = Some(reason.to_owned());
            }
        }
    }

    /// Say once why an agent's variables are gone.
    fn loss(&mut self, agent: Option<&str>) -> Option<String> {
        match agent {
            Some(agent) => self.0.get_mut(agent)?.lost.take(),
            None => self.1.lost.take(),
        }
    }

    fn record(&mut self, agent: &str, ran_cell: bool) {
        if self.0.len() >= 64
            && !self.0.contains_key(agent)
            && let Some(oldest) = self
                .0
                .iter()
                .min_by_key(|(_, member)| member.last_used)
                .map(|(name, _)| name.clone())
        {
            self.0.remove(&oldest);
        }
        let member = self.0.entry(agent.to_owned()).or_default();
        member.last_used = crate::events::now();
        member.has_state |= ran_cell;
    }

    fn others_with_state(&self, agent: &str) -> Vec<&str> {
        self.0
            .iter()
            .filter(|(name, member)| member.has_state && *name != agent)
            .map(|(name, _)| name.as_str())
            .collect()
    }

    fn reset(&mut self, by: Option<&str>) {
        let who = by.unwrap_or("another client");
        self.report_loss(
            &format!("{who} reset this session, your variables are gone"),
            true,
        );
        self.loss(by);
    }

    /// Tell an agent once about each other user and about a lost workspace.
    fn news(&mut self, agent: &str) -> Vec<String> {
        let mut others: Vec<_> = self
            .0
            .keys()
            .filter(|name| *name != agent)
            .cloned()
            .collect();
        let Some(member) = self.0.get_mut(agent) else {
            return Vec::new();
        };
        others.retain(|other| member.met.insert(other.clone()));
        let mut news = Vec::new();
        news.extend(member.lost.take());
        if !others.is_empty() {
            news.push(format!(
                "you share this session's variables and jobs with {}",
                others.join(", ")
            ));
        }
        news
    }
}

#[test]
fn members_learn_once_about_each_other_and_about_a_reset() {
    let mut members = Members::default();
    members.record("a", true);
    assert!(members.news("a").is_empty());
    members.record("b", false);
    assert_eq!(members.others_with_state("b"), ["a"]);
    assert!(members.others_with_state("a").is_empty());
    assert!(members.news("b")[0].ends_with("with a"));
    assert!(members.news("b").is_empty());
    assert!(members.news("a")[0].ends_with("with b"));
    members.reset(Some("b"));
    assert!(members.others_with_state("b").is_empty());
    assert_eq!(
        members.news("a"),
        ["b reset this session, your variables are gone"]
    );
    assert!(members.news("a").is_empty() && members.news("b").is_empty());
}

#[test]
fn everyone_with_variables_learns_once_that_they_are_gone() {
    let mut members = Members::default();
    members.record("a", true);
    members.record("b", false);
    members.record_cell(None);
    members.report_loss("gone", true);
    assert_eq!(members.news("a")[0], "gone");
    assert_eq!(members.loss(Some("a")), None);
    assert_eq!(members.loss(Some("b")), None);
    assert_eq!(members.loss(None).as_deref(), Some("gone"));
    members.report_loss("again", true);
    assert_eq!(members.loss(None), None);
    members.record_cell(None);
    members.reset(None);
    assert_eq!(members.loss(None), None);
}

#[test]
fn partial_loss_warns_members_and_keeps_the_reset_guard() {
    let mut members = Members::default();
    members.record("a", true);
    members.record_cell(None);
    members.report_loss("check :vars", false);
    assert_eq!(members.news("a"), ["check :vars"]);
    assert!(members.news("a").is_empty());
    assert_eq!(members.loss(None).as_deref(), Some("check :vars"));
    assert_eq!(members.others_with_state("b"), ["a"]);
    members.report_loss("gone", true);
    assert_eq!(members.news("a"), ["gone"]);
    assert!(members.others_with_state("b").is_empty());
}

#[test]
fn host_labels_come_from_agent_programs_only() {
    for (program, label) in [
        ("codex", "codex"),
        ("agy-real", "agy"),
        ("odd) (name", "odd"),
        ("2.1.358", "agent"),
        ("python3.13", "agent"),
        ("node", "agent"),
        ("", "agent"),
    ] {
        assert_eq!(host_label(program), label);
    }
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

/// An upgrade replaces the file this process runs from, and then its recorded
/// path no longer exists. The running image is still there, and a daemon of the
/// same version as its client is the right one to start.
fn executable() -> Result<PathBuf> {
    let path = process::executable().context("cannot locate the irippybox executable")?;
    Ok(if path.exists() {
        path
    } else {
        process::image().into()
    })
}

/// Start a session. The result is what its users have to know about it.
fn launch(name: &str) -> Result<Option<String>> {
    let executable = executable()?;
    let mut cmd = Command::new(&executable);
    cmd.args(["--session", name, "daemon"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    let mut child = process::start_detached(cmd).with_context(|| {
        format!(
            "cannot start a session daemon from {}",
            executable.display()
        )
    })?;
    let stdout = child.stdout.take().unwrap();
    thread::spawn(move || {
        let _ = child.wait();
    });
    let reply =
        read_frame(&mut BufReader::new(stdout)).context("could not start session daemon")?;
    ensure!(reply["ok"] == true, "{}", reply["text"]);
    Ok(reply["remarks"].as_str().map(str::to_owned))
}

/// A cancellation belongs to a single client socket. Half-close its write
/// side so the daemon can finish cleanup before the next queued call starts.
#[derive(Default)]
pub enum Cancellation {
    #[default]
    Pending,
    Connected(Stream),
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
    let mut started = false;
    let mut remarks = None;
    let conn = match addr.connect() {
        Ok(c) => c,
        Err(e) if e.kind() == ErrorKind::ConnectionRefused => {
            let op = request["op"].as_str();
            let archived_query = match op {
                Some("jobs" | "result" | "resume") => {
                    std::env::var_os("IRIPPYBOX_STATE_DIR").is_some()
                }
                // A task ID can name any session. A wrong one must not start it.
                Some("task_get" | "task_cancel" | "task_release") => crate::jobs::has_archive(name),
                _ => false,
            };
            if !(archived_query
                || matches!(
                    op,
                    Some(
                        "execute" | "run" | "verify" | "events" | "progress" | "handoff" | "route"
                    )
                ))
            {
                let mut detail =
                    format!("no active session '{name}' in this directory. Run exec or bg first");
                let others = live().unwrap_or_default();
                if !others.is_empty() {
                    detail.push_str(&format!(". Active here: {}", others.join(", ")));
                }
                if let Some(hint) = earlier_path() {
                    detail.push_str(&format!(". {hint}"));
                }
                return Err(refuse("no_session", detail));
            }
            remarks = launch(name)?;
            started = true;
            addr.connect()?
        }
        Err(e) => return Err(e.into()),
    };
    // The session compares these with its own, which are fixed at its start.
    let mut request = request.clone();
    if matches!(request["op"].as_str(), Some("execute" | "run" | "verify")) {
        request["folder"] = json!(identity(Path::new(".")));
        if let Some(python) = std::env::var_os("IRIPPYBOX_PYTHON") {
            request["python"] = json!(python.to_string_lossy());
        }
    }
    let language = request["language"].as_str().unwrap_or("python").to_owned();
    let execute = request["op"] == "execute";
    if language != "python" {
        request["operation"] = request["op"].take();
        request["op"] = json!("kernel");
    }
    let mut reply = exchange(conn, &request, cancellation)?;
    if started && execute {
        // Python may not have started, for example because it is too old. End
        // the session, or it would keep this interpreter after a better one
        // is installed. It refuses if anything was used in it.
        if reply["ok"] == false
            && matches!(reply["error_code"].as_str(), None | Some("worker_lost"))
            && let Ok(conn) = addr.connect()
            && let Ok(ended) = exchange(conn, &json!({"op":"stop","if_unused":true}), None)
            && ended["ok"] == true
        {
            return Ok(reply);
        }
        let label = if language == "python" {
            "Python"
        } else {
            &language
        };
        let mut note = format!("Started session '{name}' with a fresh {label}");
        for more in [remarks, earlier_path()].into_iter().flatten() {
            note.push_str(&format!(". {more}"));
        }
        reply["session_note"] = json!(note);
    }
    Ok(reply)
}

fn exchange(
    mut conn: Stream,
    request: &Value,
    cancellation: Option<&Mutex<Cancellation>>,
) -> Result<Value> {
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

struct Interpreter {
    kernel: Kernel,
    members: Mutex<Members>,
}

struct Service {
    interpreters: BTreeMap<&'static str, Interpreter>,
    jobs: Jobs,
    workspace: Workspace,
    stop_reply: Mutex<Option<Stream>>,
    name: String,
    /// When this session began. A new session of the same name differs.
    began: u64,
    folder: Option<String>,
}

/// The interpreter of this process, which its session keeps for good.
fn interpreter() -> String {
    std::env::var_os("IRIPPYBOX_PYTHON")
        .or_else(|| {
            if cfg!(windows) {
                return Some(crate::kernel::python().ok()?.get_program().to_owned());
            }
            let path = std::env::var_os("PATH")?;
            std::env::split_paths(&path)
                .map(|folder| folder.join("python3"))
                .find(|file| file.is_file())
                .map(Into::into)
        })
        .unwrap_or_else(|| "python3".into())
        .to_string_lossy()
        .into_owned()
}

impl Service {
    /// Refuse to run anything where the client does not expect it. Its path
    /// leads here, but the folder at that path can have been replaced, and
    /// this session still works in the old one.
    fn check_place(&self, req: &Value) -> Result<()> {
        let name = &self.name;
        if let (Some(theirs), Some(ours)) = (req["folder"].as_str(), &self.folder)
            && theirs != ours
        {
            let old = std::env::current_dir().map_or_else(
                |_| "a removed folder".to_owned(),
                |path| path.display().to_string(),
            );
            return Err(refuse(
                "folder_replaced",
                format!(
                    "session '{name}' started before this folder was replaced and still works in the old one ({old}). Save what you need from it, end it with irippybox stop --session {name} and repeat this"
                ),
            ));
        }
        if req["op"] == "execute"
            && !matches!(
                crate::kernel::backend(req["language"].as_str().unwrap_or("python")),
                "node" | "go"
            )
            && let Some(theirs) = req["python"].as_str()
            && let ours = interpreter()
            && theirs != ours
        {
            return Err(refuse(
                "python_differs",
                format!(
                    "session '{name}' runs {ours}, but IRIPPYBOX_PYTHON now asks for {theirs}. A session keeps the interpreter and environment it started with. Use another session, or end this one with irippybox stop --session {name} and repeat this"
                ),
            ));
        }
        Ok(())
    }

    /// Run a cell and remember who can lose variables with this interpreter.
    fn execute(
        &self,
        interpreter: &Interpreter,
        req: &Value,
        agent: Option<&str>,
        client: &Stream,
    ) -> Result<Value> {
        let reply = interpreter
            .kernel
            .request(req, &self.jobs, client, &self.workspace);
        let loss = match &reply {
            Err(error) if error.downcast_ref::<Refusal>().is_some_and(|r| r.code == "worker_lost") => Some((
                format!("{} ended unexpectedly or was stopped by force, your variables are gone", interpreter.kernel.label()),
                true,
            )),
            Ok(value) if value["state_lost"] == true => Some((
                "Evcxr was interrupted and may have discarded live Rust variables. Check :vars before continuing".to_owned(),
                false,
            )),
            _ => None,
        };
        if let Some((reason, ended)) = loss {
            let mut members = interpreter.members.lock().unwrap();
            members.report_loss(&reason, ended);
            // This reply already tells its reader, if it still has one.
            if !ipc::disconnected(client).unwrap_or(true) {
                members.loss(agent);
            }
        }
        reply
    }

    fn peek(&self) -> Value {
        let mut seen = BTreeMap::<String, u64>::new();
        for interpreter in self.interpreters.values() {
            for (name, member) in &interpreter.members.lock().unwrap().0 {
                let last = seen.entry(name.clone()).or_default();
                *last = (*last).max(member.last_used);
            }
        }
        let agents: Vec<_> = seen
            .into_iter()
            .map(|(name, last)| json!({"name":name,"last_used":last}))
            .collect();
        let active: Vec<_> = self
            .interpreters
            .values()
            .filter_map(|interpreter| {
                interpreter
                    .kernel
                    .running()
                    .map(|agent| json!({"kernel": interpreter.kernel.language(),"agent":agent}))
            })
            .collect();
        let jobs = self.jobs.snapshot();
        json!({"ok":true,"text":"","build":build(),"agents":agents,"busy":!active.is_empty(),
            "busy_agent":active.first().map(|cell| &cell["agent"]), "active_cells":active,"jobs":jobs.len(),
            "running_jobs":jobs.iter().filter(|job| job["status"] == "running").count(),
            "handoff":self.workspace.handoff_line()})
    }

    fn reset(
        &self,
        interpreter: &Interpreter,
        req: &Value,
        agent: Option<&str>,
        client: &Stream,
    ) -> Result<Value> {
        // A cell records its agent before it reaches the kernel. Holding the lock
        // keeps an agent that starts now from losing state it was not asked about.
        let mut members = interpreter.members.lock().unwrap();
        if req["guard"] == true
            && let others = members.others_with_state(agent.unwrap_or_default())
            && !others.is_empty()
        {
            return Err(refuse(
                "others_present",
                format!(
                    "{} also ran {} in this session since the last reset, and would lose those variables. Ask first, then repeat with force=true, or use another session",
                    others.join(", "),
                    interpreter.kernel.label()
                ),
            ));
        }
        let response = interpreter
            .kernel
            .request(req, &self.jobs, client, &self.workspace)?;
        members.reset(agent);
        crate::events::publish(
            "session.reset",
            json!({"language":interpreter.kernel.language()}),
        );
        Ok(response)
    }

    fn handle(&self, interpreter: &Interpreter, req: &Value, client: &Stream) -> Result<Value> {
        let agent = req["agent"]
            .as_str()
            .filter(|name| validate_name(name).is_ok());
        let op = req["op"].as_str();
        if matches!(op, Some("execute" | "run" | "verify")) && req["describe"] != true {
            self.check_place(req)?;
            let mut members = interpreter.members.lock().unwrap();
            if op == Some("execute") {
                members.record_cell(agent);
            } else if let Some(agent) = agent {
                members.record(agent, false);
            }
        }
        match op {
            Some("execute" | "inspect" | "workspace") => {
                self.execute(interpreter, req, agent, client)
            }
            Some("reset") => self.reset(interpreter, req, agent, client),
            Some("peek") => Ok(self.peek()),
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
                // An unresponsive optional kernel may have to be stopped.
                if req["guard"] == true
                    && interpreter.kernel.language() != "python"
                    && interpreter.kernel.running().is_some()
                {
                    let members = interpreter.members.lock().unwrap();
                    let others = members.others_with_state(agent.unwrap_or_default());
                    if !others.is_empty() {
                        return Err(refuse(
                            "others_present",
                            format!(
                                "Interrupting {} could discard variables used by {}. Ask first, then repeat with force=true",
                                interpreter.kernel.label(),
                                others.join(", ")
                            ),
                        ));
                    }
                }
                let interrupted = if req["guard"] == true {
                    interpreter
                        .kernel
                        .interrupt_own(agent.unwrap_or_default(), &self.jobs)?
                } else {
                    interpreter.kernel.interrupt(false, &self.jobs)
                };
                Ok(
                    json!({"ok":true,"text":if interrupted {"Interrupt sent"} else {"No running cell"}}),
                )
            }
            _ => self.workspace.handle(req, &self.jobs, None),
        }
    }

    fn serve(&self, mut socket: Stream, addr: &Address) -> Result<()> {
        check_peer(&socket)?;
        socket.set_read_timeout(Some(Duration::from_secs(10)))?;
        socket.set_write_timeout(Some(Duration::from_secs(10)))?;
        let mut request = read_frame(&mut BufReader::new(&socket))?;
        // A pre-language daemon must reject these operations, especially reset.
        if request["op"] == "kernel" {
            let op = request["operation"].take();
            ensure!(
                matches!(
                    op.as_str(),
                    Some("execute" | "interrupt" | "inspect" | "workspace" | "reset")
                ),
                "invalid kernel operation"
            );
            request["op"] = op;
        }
        let language = request["language"].as_str().unwrap_or("python");
        let Some(interpreter) = self.interpreters.get(crate::kernel::backend(language)) else {
            return write_frame(
                &mut socket,
                &json!({"ok":false,"text":"Unknown language","error_code":"invalid_arguments"}),
            );
        };
        if request["op"] == "stop" {
            if request["if_unused"] == true
                && (self
                    .interpreters
                    .values()
                    .any(|interpreter| interpreter.kernel.started())
                    || !self.jobs.snapshot().is_empty())
            {
                return write_frame(&mut socket, &json!({"ok":false,"text":"session in use"}));
            }
            *self.stop_reply.lock().unwrap() = Some(socket);
            // Wake the listener. It closes the address before acknowledging stop.
            let _ = addr.connect();
            return Ok(());
        }
        let mut response = self
            .handle(interpreter, &request, &socket)
            .unwrap_or_else(error);
        if request["run_id_guard"] == true && response["run_id"].is_string() {
            response["run_id_guard"] = json!(true);
        }
        // Notices are given once. Keep them if the reader of this reply left.
        if ipc::disconnected(&socket).unwrap_or(true) {
            return write_frame(&mut socket, &response);
        }
        if request["notices"] == true {
            let mut notices = self.jobs.take_notices();
            // Only replies the agent itself reads carry these. A dashboard
            // refresh must not use them up.
            if let Some(agent) = request["agent"].as_str()
                && matches!(request["op"].as_str(), Some("execute" | "run" | "verify"))
            {
                notices.extend(interpreter.members.lock().unwrap().news(agent));
            }
            if !notices.is_empty() {
                response["text"] = json!(format!(
                    "{}\n[irippybox] {}",
                    response["text"].as_str().unwrap_or_default(),
                    notices.join("; ")
                ));
            }
            response["session_began"] = json!(self.began);
        } else if request["op"] == "execute"
            && let Some(loss) = interpreter
                .members
                .lock()
                .unwrap()
                .loss(request["agent"].as_str())
        {
            response["session_note"] = json!(loss);
        }
        write_frame(&mut socket, &response)
    }
}

pub fn daemon(name: &str) -> Result<()> {
    process::restore_signals();
    let starter = conversation(&[]).unwrap_or_default();
    // SAFETY: the daemon has not started any thread that could read the
    // environment at the same time.
    unsafe { std::env::set_var(INSIDE, format!("{name} {starter}")) };
    let addr = address(name)?;
    let listener = match addr.bind() {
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
    if cfg!(target_os = "macos") {
        // Read the program file before an upgrade can replace it.
        thread::spawn(build);
    }
    let service = Arc::new(Service {
        interpreters: crate::kernel::BACKENDS
            .into_iter()
            .map(|lang| {
                (
                    lang,
                    Interpreter {
                        kernel: Kernel::new(lang),
                        members: Mutex::default(),
                    },
                )
            })
            .collect(),
        jobs,
        workspace,
        stop_reply: Mutex::new(None),
        name: name.to_owned(),
        began: crate::events::now(),
        folder: identity(Path::new(".")),
    });
    write_frame(
        std::io::stdout(),
        &json!({"ok":true,"remarks":process::remarks()}),
    )?;
    std::io::stdout().flush()?;
    let mut last = Instant::now();
    let outcome: Result<()> = loop {
        if let Some(reply) = service.stop_reply.lock().unwrap().take() {
            // Other threads can still hold the service, so dropping it would
            // not end Python and the processes of its cells in time.
            for interpreter in service.interpreters.values() {
                interpreter.kernel.shutdown(&service.jobs);
            }
            let result = service.jobs.shutdown(true);
            crate::files::leave();
            drop(listener);
            let response = match result {
                Ok(()) => json!({"ok":true,"text":"Session stopped"}),
                Err(e) => error(e.context("Session stopped but could not save jobs")),
            };
            return write_frame(reply, &response);
        }
        let client = match listener.accept(Duration::from_millis(500)) {
            Ok(client) => client,
            Err(err) => break Err(err.into()),
        };
        let Some(mut socket) = client else {
            if Arc::strong_count(&service) > 1 || service.jobs.active() {
                last = Instant::now();
            } else if last.elapsed() >= Duration::from_secs(3600) {
                break Ok(());
            }
            continue;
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
    for interpreter in service.interpreters.values() {
        interpreter.kernel.shutdown(&service.jobs);
    }
    service.jobs.shutdown(false)?;
    outcome
}
