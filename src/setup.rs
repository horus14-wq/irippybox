//! Install or remove one managed MCP server entry in a client configuration.

pub mod skill;

use anyhow::{Context, Result, bail, ensure};
use serde_json::value::{RawValue, to_raw_value};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, HashSet};
use std::env;
use std::fs::{DirBuilder, File, Metadata, OpenOptions};
use std::io::{self, Read, Write};
use std::ops::Range;
use std::os::fd::AsRawFd;
use std::os::unix::fs::{DirBuilderExt, MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};
use toml_edit::{Array, Document, DocumentMut, Item, Table, value};

const KEY: &str = "irippybox";
const PYTHON: &str = "IRIPPYBOX_PYTHON";
const MANAGED: &str = "IRIPPYBOX_MANAGED";
const RECEIPT: &str = "IRIPPYBOX_MANAGED_PYTHON";
const POLICY_RECEIPT: &str = "IRIPPYBOX_MANAGED_POLICY";
const HOST_ONLY: [&str; 5] = [
    "IRIPPYBOX_STATE_DIR",
    "IRIPPYBOX_MAX_JOBS",
    "IRIPPYBOX_MAX_TASKS",
    "IRIPPYBOX_JOB_TTL_SECS",
    "IRIPPYBOX_MAX_OUTPUT_MB",
];
const ENV_COMMAND: &str = "/usr/bin/env";
const PROVISION_PREVIEW: &str = "<managed Python 3.13>";
const CONFIG_LIMIT: u64 = 4 * 1024 * 1024;
const JSON_DEPTH_LIMIT: usize = 128;

pub const CLIENTS: [&str; 12] = [
    "codex",
    "claude",
    "cursor",
    "claude-desktop",
    "pi",
    "gemini",
    "grok",
    "devin",
    "agy",
    "opencode",
    "prime-agent",
    "json",
];

pub fn target(client: &str, path: Option<&Path>) -> Result<PathBuf> {
    ensure!(CLIENTS.contains(&client), "unknown MCP client {client:?}");
    let home = || env::home_dir().context("cannot locate the home directory");
    let dir = |variable, default| match env::var_os(variable).filter(|path| !path.is_empty()) {
        Some(path) => Ok::<PathBuf, anyhow::Error>(PathBuf::from(path)),
        None => Ok(home()?.join(default)),
    };
    let path = match (client, path) {
        (_, Some(path)) => path.to_path_buf(),
        ("codex", None) => dir("CODEX_HOME", ".codex")?.join("config.toml"),
        ("grok", None) => dir("GROK_HOME", ".grok")?.join("config.toml"),
        ("claude", None) => dir("CLAUDE_CONFIG_DIR", "")?.join(".claude.json"),
        ("cursor", None) => home()?.join(".cursor/mcp.json"),
        ("claude-desktop", None) => home()?.join(".config/Claude/claude_desktop_config.json"),
        ("pi", None) => dir("PI_CODING_AGENT_DIR", ".pi/agent")?.join("mcp.json"),
        ("gemini", None) => home()?.join(".gemini/settings.json"),
        ("devin", None) => dir("XDG_CONFIG_HOME", ".config")?.join("devin/mcp_config.json"),
        ("agy", None) => home()?.join(".gemini/config/mcp_config.json"),
        ("prime-agent", None) => {
            dir("PRIME_AGENT_CODING_AGENT_DIR", ".prime/agent")?.join("settings.json")
        }
        ("opencode", None) => {
            let directory = dir("XDG_CONFIG_HOME", ".config")?.join("opencode");
            let jsonc = directory.join("opencode.jsonc");
            match jsonc.symlink_metadata() {
                Ok(_) => jsonc,
                Err(error) if error.kind() == io::ErrorKind::NotFound => {
                    directory.join("opencode.json")
                }
                Err(error) => return Err(error).context("could not locate OpenCode configuration"),
            }
        }
        ("json", None) => bail!("the json client requires --path"),
        _ => unreachable!(),
    };
    Ok(std::path::absolute(path)?)
}

/// The arguments of a client's server entry. Without a fixed name, each agent
/// that starts the server gets its own session.
pub fn server_args(session: Option<&str>) -> Vec<&str> {
    match session {
        Some(name) => vec!["--session", name, "mcp"],
        None => vec!["mcp"],
    }
}

struct Entry<'a> {
    command: String,
    args: Vec<&'a str>,
    python: Option<&'a str>,
    profile_env: BTreeMap<String, String>,
}

struct Installed {
    python: String,
    policy: BTreeMap<String, String>,
    has_policy_receipt: bool,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum JsonLayout {
    Stdio,
    OpenCode,
    PrimeAgent,
}

impl Entry<'_> {
    fn policy_receipt(&self, python: &str, policy: &BTreeMap<String, String>) -> Result<String> {
        // Bind the policy to the original launch. BTreeMap supplies stable key order.
        let settings = serde_json::to_vec(&(&self.command, &self.args, python, policy))?;
        Ok(format!("{:x}", Sha256::digest(settings)))
    }

    fn environment(
        &self,
        python: &str,
        policy: &BTreeMap<String, String>,
        has_policy_receipt: bool,
    ) -> Result<Vec<(String, String)>> {
        let managed = if has_policy_receipt { "2" } else { "1" };
        let mut vars = vec![
            (PYTHON.to_owned(), python.to_owned()),
            (MANAGED.to_owned(), managed.to_owned()),
            (RECEIPT.to_owned(), python.to_owned()),
        ];
        vars.extend(
            policy
                .iter()
                .map(|(key, setting)| (key.clone(), setting.clone())),
        );
        if has_policy_receipt {
            vars.push((
                POLICY_RECEIPT.to_owned(),
                self.policy_receipt(python, policy)?,
            ));
        }
        Ok(vars)
    }

    fn new_environment(&self, python: &str) -> Result<Vec<(String, String)>> {
        self.environment(python, &self.profile_env, !self.profile_env.is_empty())
    }

    fn json(&self, vars: Vec<(String, String)>, layout: JsonLayout) -> Value {
        match layout {
            JsonLayout::Stdio => json!({
                "command": self.command,
                "args": self.args,
                "env": vars.into_iter().collect::<BTreeMap<_, _>>(),
            }),
            JsonLayout::OpenCode => json!({
                "type": "local",
                "command": std::iter::once(self.command.as_str())
                    .chain(self.args.iter().copied())
                    .collect::<Vec<_>>(),
                "environment": vars.into_iter().collect::<BTreeMap<_, _>>(),
            }),
            // Prime Agent's env map takes references to variables in its own environment.
            JsonLayout::PrimeAgent => {
                let args = vars
                    .into_iter()
                    .map(|(key, value)| format!("{key}={value}"))
                    .chain(std::iter::once(self.command.clone()))
                    .chain(self.args.iter().map(|arg| (*arg).to_owned()))
                    .collect::<Vec<_>>();
                json!({"type": "stdio", "command": ENV_COMMAND, "args": args})
            }
        }
    }

    fn toml(&self, python: &str) -> Result<Item> {
        let mut vars = Table::new();
        vars.decor_mut().set_prefix("");
        for (key, setting) in self.new_environment(python)? {
            vars.insert(&key, value(setting));
        }
        let mut args = Array::new();
        for arg in &self.args {
            args.push(*arg);
        }
        let mut entry = Table::new();
        entry.insert("command", value(self.command.as_str()));
        entry.insert("args", value(args));
        entry.insert("env", Item::Table(vars));
        Ok(Item::Table(entry))
    }

    fn installed_environment(&self, mut vars: BTreeMap<String, String>) -> Result<Installed> {
        let python = vars.remove(RECEIPT).ok_or_else(conflict)?;
        ensure!(
            Path::new(&python).is_absolute() && vars.remove(PYTHON).as_ref() == Some(&python),
            conflict()
        );
        let managed = vars.remove(MANAGED).ok_or_else(conflict)?;
        let receipt = vars.remove(POLICY_RECEIPT);
        let has_policy_receipt = match (managed.as_str(), receipt) {
            ("2", Some(receipt)) => {
                ensure!(
                    !vars.is_empty() && receipt == self.policy_receipt(&python, &vars)?,
                    conflict()
                );
                true
            }
            ("1", None) => false,
            _ => return Err(conflict()),
        };
        ensure!(
            vars == self.profile_env
                || (self.python.is_none() && (vars.is_empty() || has_policy_receipt)),
            "The installed irippybox policy differs from this shell. Use the original settings, or uninstall the existing entry and then reinstall. Older entries require the original settings to uninstall."
        );
        Ok(Installed {
            python,
            policy: vars,
            has_policy_receipt,
        })
    }

    fn json_installed(&self, item: &Value, layout: JsonLayout) -> Result<Installed> {
        let vars = match layout {
            JsonLayout::Stdio | JsonLayout::OpenCode => {
                let key = if layout == JsonLayout::Stdio {
                    "env"
                } else {
                    "environment"
                };
                serde_json::from_value(item[key].clone()).map_err(|_| conflict())?
            }
            JsonLayout::PrimeAgent => {
                let args = item["args"].as_array().ok_or_else(conflict)?;
                // The executable and its arguments follow the assignments.
                let (assignments, _) = args
                    .len()
                    .checked_sub(self.args.len() + 1)
                    .map(|count| args.split_at(count))
                    .ok_or_else(conflict)?;
                assignments
                    .iter()
                    .map(|arg| {
                        let (key, value) = arg
                            .as_str()
                            .and_then(|arg| arg.split_once('='))
                            .ok_or_else(conflict)?;
                        Ok((key.to_owned(), value.to_owned()))
                    })
                    .collect::<Result<_>>()?
            }
        };
        let installed = self.installed_environment(vars)?;
        let vars = self.environment(
            &installed.python,
            &installed.policy,
            installed.has_policy_receipt,
        )?;
        ensure!(*item == self.json(vars, layout), conflict());
        Ok(installed)
    }

    fn toml_installed(&self, item: &Item) -> Result<Installed> {
        let table = item.as_table_like().ok_or_else(conflict)?;
        ensure!(
            table.len() == 3
                && table.get("command").and_then(Item::as_str) == Some(self.command.as_str())
                && table
                    .get("args")
                    .and_then(Item::as_array)
                    .is_some_and(|args| {
                        args.iter().map(toml_edit::Value::as_str).eq(self
                            .args
                            .iter()
                            .copied()
                            .map(Some))
                    }),
            conflict()
        );
        let vars = table
            .get("env")
            .and_then(Item::as_table_like)
            .ok_or_else(conflict)?;
        self.installed_environment(
            vars.iter()
                .map(|(key, value)| {
                    Ok((
                        key.to_owned(),
                        value.as_str().ok_or_else(conflict)?.to_owned(),
                    ))
                })
                .collect::<Result<_>>()?,
        )
    }
}

fn conflict() -> anyhow::Error {
    anyhow::anyhow!(
        "The existing irippybox entry was edited, is unmanaged, or belongs to a different executable or session. Retry with the original executable and --session, or review the entry and remove it manually."
    )
}

fn check_json_keys(source: &str) -> Result<()> {
    // Scan delimiters and string tokens for duplicates before serde_json
    // validates the rest of the grammar and collects object entries into maps.
    let mut containers = Vec::<Option<HashSet<String>>>::new();
    let mut bytes = source.bytes().enumerate().peekable();
    while let Some((start, byte)) = bytes.next() {
        match byte {
            b'{' | b'[' => {
                ensure!(
                    containers.len() < JSON_DEPTH_LIMIT,
                    "JSON configuration exceeds {JSON_DEPTH_LIMIT} levels of nesting"
                );
                containers.push((byte == b'{').then(HashSet::new));
            }
            b'}' | b']' => {
                containers.pop();
            }
            b'"' => {
                let end = loop {
                    match bytes.next() {
                        Some((_, b'\\')) => {
                            bytes.next();
                        }
                        Some((end, b'"')) => break end + 1,
                        Some(_) => {}
                        None => bail!("unterminated string in JSON configuration"),
                    }
                };
                let decoded = serde_json::from_str::<String>(&source[start..end])
                    .map_err(|_| anyhow::anyhow!("invalid JSON string near byte {start}"))?;
                while bytes
                    .next_if(|(_, byte)| byte.is_ascii_whitespace())
                    .is_some()
                {}
                if bytes.peek().is_some_and(|(_, byte)| *byte == b':') {
                    let keys = containers
                        .last_mut()
                        .and_then(Option::as_mut)
                        .context("invalid key outside a JSON object")?;
                    ensure!(
                        keys.insert(decoded),
                        "duplicate key in JSON configuration near byte {start}"
                    );
                }
            }
            _ => {}
        }
    }
    Ok(())
}

type JsonObject = BTreeMap<String, Box<RawValue>>;

fn json_object(source: &str) -> Result<JsonObject> {
    serde_json::from_str(source).map_err(|error| {
        anyhow::anyhow!(
            "invalid JSON object at line {}, column {}",
            error.line(),
            error.column()
        )
    })
}

struct Edit {
    text: String,
    previous: Option<Installed>,
}

fn edit_json(source: Option<&str>, entry: &Entry<'_>, layout: JsonLayout) -> Result<Option<Edit>> {
    let mut root = match source {
        Some(text) => {
            check_json_keys(text)?;
            json_object(text)?
        }
        None => JsonObject::new(),
    };
    let mut mcp = if layout == JsonLayout::OpenCode {
        let config = root
            .remove("mcp")
            .map(|raw| json_object(raw.get()).context("mcp must be an object"))
            .transpose()?
            .unwrap_or_default();
        ensure!(
            !config.contains_key(KEY),
            "OpenCode v2 stores MCP servers in mcp.servers. Update the existing mcp.irippybox entry manually."
        );
        if !config.contains_key("servers") {
            for raw in config.values() {
                if let Ok(server) = serde_json::from_str::<Value>(raw.get()) {
                    ensure!(
                        !matches!(server["type"].as_str(), Some("local" | "remote")),
                        "OpenCode v1 server entries found. Migrate them to mcp.servers in OpenCode v2 before installing."
                    );
                }
            }
        }
        Some(config)
    } else {
        None
    };
    let (section, container) = match &mut mcp {
        Some(config) => ("servers", config),
        None => ("mcpServers", &mut root),
    };
    let mut servers = match (container.remove(section), entry.python) {
        (Some(raw), _) => {
            json_object(raw.get()).with_context(|| format!("{section} must be an object"))?
        }
        (None, None) => return Ok(None),
        (None, Some(_)) => JsonObject::new(),
    };
    let previous = servers
        .get(KEY)
        .map(|raw| {
            let item = serde_json::from_str(raw.get()).map_err(|_| conflict())?;
            entry.json_installed(&item, layout)
        })
        .transpose()?;
    match (
        previous.as_ref().map(|installed| installed.python.as_str()),
        entry.python,
    ) {
        (old, new) if old == new => return Ok(None),
        (Some(_), None) => {
            servers.remove(KEY);
        }
        (_, Some(python)) => {
            let vars = entry.new_environment(python)?;
            servers.insert(KEY.to_owned(), to_raw_value(&entry.json(vars, layout))?);
        }
        (None, None) => return Ok(None),
    }
    container.insert(section.to_owned(), to_raw_value(&servers)?);
    if let Some(mcp) = mcp {
        root.insert("mcp".to_owned(), to_raw_value(&mcp)?);
    }
    Ok(Some(Edit {
        text: serde_json::to_string_pretty(&root)? + "\n",
        previous,
    }))
}

fn parse_toml(source: &str) -> Result<Document<&str>> {
    Document::parse(source).map_err(|error| {
        let offset = error.span().map_or(0, |span| span.start);
        anyhow::anyhow!("invalid TOML near byte {offset}")
    })
}

fn toml_line_endings(source: &str, rendered: String) -> String {
    if source.contains("\r\n")
        && source
            .match_indices('\n')
            .all(|(i, _)| source[..i].ends_with('\r'))
    {
        rendered.replace('\n', "\r\n")
    } else {
        rendered
    }
}

fn append_toml_entry(source: &str, server: Item) -> String {
    // The original trailing comments can belong to another installer's block.
    // Serializing that document with a new table would move them below it.
    let mut fragment = DocumentMut::new();
    let mut servers = Table::new();
    servers.set_implicit(true);
    servers.insert(KEY, server);
    fragment.insert("mcp_servers", Item::Table(servers));
    let separator = if source.is_empty() || source.ends_with('\n') {
        ""
    } else {
        "\n"
    };
    format!(
        "{source}{}",
        toml_line_endings(source, format!("{separator}{fragment}"))
    )
}

fn remove_toml_entry(source: &str, server: &Item) -> Result<String> {
    // The parser associates inter-table comments with the following header.
    // Remove the managed headers and assignments, never their comment prefixes.
    let mut spans = Vec::new();
    if let Some(table) = server.as_table() {
        let env = table
            .get("env")
            .and_then(Item::as_table)
            .filter(|env| !env.is_dotted());
        for table in std::iter::once(table).chain(env) {
            if !table.is_implicit() && !table.is_dotted() {
                spans.push(table.span().ok_or_else(conflict)?);
            }
            for (_, setting) in table.get_values() {
                spans.push(setting.span().ok_or_else(conflict)?);
            }
        }
    } else {
        spans.push(server.span().ok_or_else(conflict)?);
    }
    let mut lines = spans
        .into_iter()
        .map(|span| {
            let start = source[..span.start].rfind('\n').map_or(0, |i| i + 1);
            let end = source[span.end..]
                .find('\n')
                .map_or(source.len(), |i| span.end + i + 1);
            start..end
        })
        .collect::<Vec<Range<usize>>>();
    lines.sort_unstable_by_key(|span| span.start);
    lines.dedup();
    let mut text = source.to_owned();
    for line in lines.into_iter().rev() {
        text.replace_range(line, "");
    }
    Ok(text)
}

fn replace_toml_environment(
    source: &str,
    server: &Item,
    environment: Vec<(String, String)>,
) -> Option<String> {
    let vars = server.as_table_like()?.get("env")?.as_table_like()?;
    let mut replacements = Vec::new();
    for (key, setting) in environment {
        let old = vars.get(&key)?;
        if old.as_str() != Some(setting.as_str()) {
            replacements.push((old.span()?, toml_edit::Value::from(setting).to_string()));
        }
    }
    replacements.sort_unstable_by_key(|(span, _)| span.start);
    let mut text = source.to_owned();
    for (span, setting) in replacements.into_iter().rev() {
        text.replace_range(span, &setting);
    }
    Some(text)
}

fn edit_toml(source: Option<&str>, entry: &Entry<'_>) -> Result<Option<Edit>> {
    let source = source.unwrap_or_default();
    let config = parse_toml(source)?;
    let servers = config.get("mcp_servers");
    let inline = servers
        .filter(|servers| servers.is_inline_table())
        .and_then(Item::span);
    let server = servers
        .map(|item| item.as_table_like().context("mcp_servers must be a table"))
        .transpose()?
        .and_then(|servers| servers.get(KEY));
    let previous = server.map(|item| entry.toml_installed(item)).transpose()?;
    if previous.as_ref().map(|installed| installed.python.as_str()) == entry.python {
        return Ok(None);
    }

    let text = match (server, entry.python, inline) {
        (None, Some(python), None) => append_toml_entry(source, entry.toml(python)?),
        (Some(server), None, None) => remove_toml_entry(source, server)?,
        (Some(server), Some(python), inline) => {
            match replace_toml_environment(source, server, entry.new_environment(python)?) {
                Some(text) => text,
                // An older managed entry can require a new policy receipt field.
                None => update_toml_entry(source, config.into_mut(), entry, inline)?,
            }
        }
        (_, _, inline) => update_toml_entry(source, config.into_mut(), entry, inline)?,
    };
    parse_toml(&text)?;
    Ok(Some(Edit { text, previous }))
}

fn update_toml_entry(
    source: &str,
    mut config: DocumentMut,
    entry: &Entry<'_>,
    inline: Option<Range<usize>>,
) -> Result<String> {
    let item = config.get_mut("mcp_servers").ok_or_else(conflict)?;
    let servers = item.as_table_like_mut().ok_or_else(conflict)?;
    match (servers.contains_key(KEY), entry.python) {
        (_, None) => {
            servers.remove(KEY);
        }
        (true, Some(python)) => {
            let vars = servers
                .get_mut(KEY)
                .and_then(Item::as_table_like_mut)
                .and_then(|table| table.get_mut("env"))
                .and_then(Item::as_table_like_mut)
                .ok_or_else(conflict)?;
            for (key, setting) in entry.new_environment(python)? {
                if let Some(old) = vars.get_mut(&key).and_then(Item::as_value_mut) {
                    if old.as_str() != Some(setting.as_str()) {
                        let mut replacement = toml_edit::Value::from(setting);
                        *replacement.decor_mut() = old.decor().clone();
                        *old = replacement;
                    }
                } else {
                    vars.insert(&key, value(setting));
                }
            }
        }
        (false, Some(python)) => {
            servers.insert(KEY, entry.toml(python)?);
        }
    }
    if let Some(span) = inline {
        let inline = item.as_inline_table_mut().ok_or_else(conflict)?;
        inline.decor_mut().clear();
        let mut text = source.to_owned();
        text.replace_range(span, &toml_line_endings(source, inline.to_string()));
        Ok(text)
    } else {
        Ok(toml_line_endings(source, config.to_string()))
    }
}

struct Snapshot {
    text: String,
    metadata: Metadata,
}

fn read_config(path: &Path) -> Result<Option<Snapshot>> {
    let file = match OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
    {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) if error.raw_os_error() == Some(libc::ELOOP) => {
            bail!("refusing a symbolic link as the MCP configuration file");
        }
        Err(error) => return Err(error).context("could not open MCP configuration"),
    };
    let metadata = file.metadata()?;
    ensure!(
        metadata.is_file(),
        "MCP configuration must be a regular file"
    );
    ensure!(
        metadata.nlink() == 1,
        "refusing a hard-linked file because an atomic update would break the link"
    );
    let mut text = String::new();
    file.take(CONFIG_LIMIT + 1)
        .read_to_string(&mut text)
        .context("could not read MCP configuration as UTF-8")?;
    ensure!(
        text.len() as u64 <= CONFIG_LIMIT,
        "MCP configuration exceeds 4 MiB"
    );
    // Some editors add a byte order mark, which the parsers refuse.
    if text.starts_with('\u{feff}') {
        text.remove(0);
    }
    Ok(Some(Snapshot { text, metadata }))
}

fn unchanged(before: Option<&Snapshot>, after: Option<&Snapshot>) -> bool {
    match (before, after) {
        (Some(before), Some(after)) => {
            let (a, b) = (&before.metadata, &after.metadata);
            a.dev() == b.dev()
                && a.ino() == b.ino()
                && a.mode() == b.mode()
                && a.uid() == b.uid()
                && a.gid() == b.gid()
                && before.text == after.text
        }
        (None, None) => true,
        _ => false,
    }
}

fn lock_directory(parent: &Path) -> Result<File> {
    let parent_dir = File::open(parent)?;
    // SAFETY: flock borrows a live directory descriptor through the change.
    let locked = unsafe { libc::flock(parent_dir.as_raw_fd(), libc::LOCK_EX) };
    if locked != 0 {
        return Err(io::Error::last_os_error())
            .context("could not lock the configuration directory");
    }

    Ok(parent_dir)
}

fn write_config(path: &Path, before: Option<&Snapshot>, text: &str) -> Result<()> {
    let parent = path
        .parent()
        .context("MCP configuration needs a parent directory")?;
    DirBuilder::new()
        .recursive(true)
        .mode(0o700)
        .create(parent)?;
    let parent_dir = lock_directory(parent)?;
    let mut temp = tempfile::Builder::new()
        .prefix(".irippybox-")
        .tempfile_in(parent)?;
    temp.write_all(text.as_bytes())?;
    if let Some(before) = before {
        let owner = &before.metadata;
        let created = temp.as_file().metadata()?;
        if created.uid() != owner.uid() || created.gid() != owner.gid() {
            // SAFETY: fchown borrows the live temporary file descriptor.
            let status =
                unsafe { libc::fchown(temp.as_file().as_raw_fd(), owner.uid(), owner.gid()) };
            if status != 0 {
                return Err(io::Error::last_os_error())
                    .context("could not preserve configuration ownership");
            }
        }
        temp.as_file().set_permissions(owner.permissions())?;
    }
    temp.as_file().sync_all()?;
    ensure!(
        unchanged(before, read_config(path)?.as_ref()),
        "MCP configuration changed while preparing the update"
    );
    if before.is_some() {
        temp.persist(path).map_err(|error| error.error)?;
    } else {
        temp.persist_noclobber(path).map_err(|error| error.error)?;
    }
    parent_dir
        .sync_all()
        .context("configuration changed, but syncing its directory failed")?;
    Ok(())
}

pub fn apply(
    client: &str,
    path: Option<&Path>,
    session: Option<&str>,
    python: Option<&str>,
    uninstall: bool,
    apply: bool,
) -> Result<Value> {
    let path = target(client, path)?;
    if let Some(name) = session {
        crate::session::validate_name(name)?;
    }
    let python = if uninstall {
        None
    } else {
        let python = python.context("install requires an absolute Python interpreter path")?;
        ensure!(
            Path::new(python).is_absolute() || (!apply && python == PROVISION_PREVIEW),
            "install requires an absolute Python interpreter path"
        );
        Some(python)
    };
    let command = env::current_exe()?
        .into_os_string()
        .into_string()
        .map_err(|_| anyhow::anyhow!("the irippybox executable path is not UTF-8"))?;
    let profile_env = match crate::profile::client_env() {
        Ok(policy) => policy,
        Err(_) if uninstall => BTreeMap::new(),
        Err(error) => return Err(error),
    };
    let entry = Entry {
        command,
        args: server_args(session),
        python,
        profile_env,
    };
    let before = read_config(&path)?;
    let source = before.as_ref().map(|file| file.text.as_str());
    let after = match client {
        "codex" | "grok" => edit_toml(source, &entry)?,
        "opencode" => {
            if path.extension().is_some_and(|ext| ext == "jsonc")
                && let Some(text) = source
            {
                serde_json::from_str::<&RawValue>(text).context(
                    "OpenCode setup requires strict JSON. Keep files with comments or trailing commas intact and add the entry manually, or pass --path to a strict JSON file.",
                )?;
            }
            edit_json(source, &entry, JsonLayout::OpenCode)?
        }
        "prime-agent" => {
            ensure!(
                uninstall || Path::new(ENV_COMMAND).is_file(),
                "Prime Agent setup requires {ENV_COMMAND}"
            );
            ensure!(
                uninstall || !entry.command.contains('='),
                "Prime Agent setup requires an irippybox executable path without '='"
            );
            edit_json(source, &entry, JsonLayout::PrimeAgent)?
        }
        _ => edit_json(source, &entry, JsonLayout::Stdio)?,
    };
    ensure!(
        after
            .as_ref()
            .is_none_or(|edit| edit.text.len() as u64 <= CONFIG_LIMIT),
        "the updated MCP configuration exceeds 4 MiB"
    );
    let changed = after.is_some();
    if let Some(edit) = after.as_ref().filter(|_| apply) {
        write_config(&path, before.as_ref(), &edit.text)?;
    }

    let installed = after.as_ref().and_then(|edit| edit.previous.as_ref());
    let previous = installed.map(|entry| entry.python.as_str());
    let upgrading = previous.is_some() && !uninstall;
    let action = if uninstall { "uninstall" } else { "install" };
    let description = match (changed, apply, uninstall, upgrading) {
        (false, _, _, _) => "No change needed",
        (true, false, true, _) => "Would remove irippybox",
        (true, true, true, _) => "Removed irippybox",
        (true, false, false, true) => "Would update irippybox",
        (true, true, false, true) => "Updated irippybox",
        (true, false, false, false) => "Would add irippybox",
        (true, true, false, false) => "Added irippybox",
    };
    let mut text = format!("{description} in {}", path.display());
    if !uninstall
        && let Some(config) = entry.profile_env.get("IRIPPYBOX_MCP_CONFIG")
        && !Path::new(config).is_file()
    {
        text.push_str(
            "\nWarning: IRIPPYBOX_MCP_CONFIG does not point to a file yet. Create it before using outgoing MCP tools.",
        );
    }
    match (previous, python, apply) {
        (Some(old), Some(new), _) => {
            text.push_str(&format!("\nPython from {old}\nPython to {new}"))
        }
        (Some(old), None, false) => text.push_str(&format!(
            "\nCommand {} {}\nPython {old}",
            entry.command,
            entry.args.join(" ")
        )),
        _ => {}
    }
    let carried_policy = if uninstall {
        installed.map(|entry| &entry.policy)
    } else {
        Some(&entry.profile_env)
    }
    .into_iter()
    .flat_map(BTreeMap::keys)
    .collect::<Vec<_>>();
    let host_only = HOST_ONLY
        .into_iter()
        .filter(|key| env::var_os(key).is_some())
        .collect::<Vec<_>>();
    if !apply {
        if !carried_policy.is_empty() {
            text.push_str(&format!(
                "\nClient policy keys: {}",
                carried_policy
                    .iter()
                    .map(|key| key.as_str())
                    .collect::<Vec<_>>()
                    .join(", ")
            ));
        }
        if !host_only.is_empty() {
            text.push_str(&format!("\nHost-only settings: {}", host_only.join(", ")));
        }
    }
    Ok(json!({
        "ok": true,
        "text": text,
        "changed": changed,
        "applied": changed && apply,
        "client": client,
        "path": path.to_string_lossy(),
        "action": action,
        "previous_interpreter": previous,
        "interpreter": python,
        "carried_policy": carried_policy,
        "host_only": host_only,
    }))
}
