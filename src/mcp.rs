//! Minimal MCP stdio transport for the local execution tools.
//!
//! Cells from one client are FIFO within a session. Interrupts and job queries bypass the
//! queue so a busy interpreter cannot make its controls unreachable.

use crate::session::{self, Cancellation};
use anyhow::{Context, Result};
use serde_json::{Map, Value, json};
use std::collections::{HashMap, VecDeque};
use std::io::{self, BufRead, Write};
use std::sync::{Arc, Mutex, mpsc};
use std::thread;
use std::time::Duration;

mod events;
mod interactive;
mod tasks;

type Dispatch = dyn Fn(Value, Option<&Mutex<Cancellation>>) -> Value + Send + Sync + 'static;

const LEGACY: [&str; 4] = ["2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"];
const MODERN: &str = "2026-07-28";
const VERSION: &str = "io.modelcontextprotocol/protocolVersion";
const CLIENT_CAPS: &str = "io.modelcontextprotocol/clientCapabilities";

#[derive(Clone, Copy, Eq, PartialEq)]
enum Protocol {
    Text,
    Structured,
    Modern,
}

fn server_info() -> Value {
    json!({"name":"irippybox","version":env!("CARGO_PKG_VERSION")})
}

impl Protocol {
    fn response(self, id: Value, mut result: Value, cacheable: bool) -> Value {
        match self {
            Self::Modern => {
                result["resultType"] = json!("complete");
                result["_meta"]["io.modelcontextprotocol/serverInfo"] = server_info();
                if cacheable {
                    result["ttlMs"] = json!(3_600_000);
                    result["cacheScope"] = json!("private");
                }
            }
            Self::Text => {
                if let Some(fields) = result.as_object_mut() {
                    fields.remove("structuredContent");
                }
            }
            Self::Structured => {}
        }
        json!({"jsonrpc":"2.0","id":id,"result":result})
    }
}

type Cell = (Value, Value, Protocol);

/// The cells of one session, in order.
#[derive(Default)]
struct Lane {
    pending: VecDeque<Cell>,
    active: Option<(Value, Arc<Mutex<Cancellation>>)>,
}

/// A lane exists while a kernel has work. A slow cell in one kernel does
/// not hold up the others.
#[derive(Default)]
struct Lanes(HashMap<String, Lane>);

impl Lanes {
    /// Queue a cell. Returns true if its lane is new and needs a thread.
    fn enqueue(
        &mut self,
        session: &str,
        id: &Value,
        call: Value,
        protocol: Protocol,
    ) -> Result<bool, &'static str> {
        if self.0.values().any(|lane| {
            lane.active.as_ref().is_some_and(|(key, _)| key == id)
                || lane.pending.iter().any(|(key, ..)| key == id)
        }) {
            return Err("duplicate in-flight request ID");
        }
        let new = !self.0.contains_key(session);
        if new && self.0.len() >= 8 {
            return Err("cells already run in 8 kernels");
        }
        let lane = self.0.entry(session.to_owned()).or_default();
        if lane.pending.len() >= 8 {
            return Err("kernel queue full");
        }
        lane.pending.push_back((id.clone(), call, protocol));
        Ok(new)
    }

    /// Start the next cell of a session, or remove its lane if none is left.
    fn next(&mut self, session: &str, token: &Arc<Mutex<Cancellation>>) -> Option<Cell> {
        let lane = self.0.get_mut(session)?;
        let Some(cell) = lane.pending.pop_front() else {
            self.0.remove(session);
            return None;
        };
        lane.active = Some((cell.0.clone(), Arc::clone(token)));
        Some(cell)
    }

    /// Free the request ID before its reply is sent, so a client can reuse it.
    fn finish(&mut self, session: &str) {
        if let Some(lane) = self.0.get_mut(session) {
            lane.active = None;
        }
    }

    fn cancel(&mut self, id: &Value) {
        for lane in self.0.values_mut() {
            if let Some((key, token)) = &lane.active
                && key == id
            {
                token.lock().unwrap().cancel();
            }
            lane.pending.retain(|(key, ..)| key != id);
        }
    }
}

fn run_lane(session: &str, lanes: &Mutex<Lanes>, dispatch: &Dispatch, output: &Mutex<io::Stdout>) {
    loop {
        let token = Arc::new(Mutex::new(Cancellation::Pending));
        let Some((id, call, protocol)) = lanes.lock().unwrap().next(session, &token) else {
            return;
        };
        let shape = Shape::of(&call);
        let value = dispatch(call, Some(&token));
        lanes.lock().unwrap().finish(session);
        if matches!(*token.lock().unwrap(), Cancellation::Cancelled) {
            continue;
        }
        if write_value(output, &tool_response(id, value, protocol, shape)).is_err() {
            lanes.lock().unwrap().0.remove(session);
            return;
        }
    }
}

const INSTRUCTIONS: &str = "Run only trusted code. Cells and shell commands use your permissions. \
Variables and jobs live in a session. You start in your own, unless your setup names a shared one. \
Call sessions to see who uses which session here and to move between your own and shared ones. \
Any tool takes session=\"NAME\" to use another session for one call.";

/// The sessions this connection's calls go to.
struct Place {
    own: String,
    current: String,
}

impl Place {
    fn resolve(&self, asked: Option<&Value>) -> Result<String, String> {
        let Some(asked) = asked else {
            return Ok(self.current.clone());
        };
        match asked.as_str() {
            Some(session::OWN) => Ok(self.own.clone()),
            Some(name) => session::validate_name(name)
                .map(|()| name.to_owned())
                .map_err(|error| error.to_string()),
            None => Err("a session name must be a string".into()),
        }
    }

    /// List the sessions here, or make another one current.
    fn sessions(&mut self, target: Option<&Value>) -> Result<Value, String> {
        if target.is_some() {
            self.current = self.resolve(target)?;
            return Ok(session::entered(&self.current, &self.own));
        }
        let mut reply =
            session::overview(Some(&self.own), &self.current).unwrap_or_else(session::error);
        if reply["ok"] == true {
            let text = reply["text"].as_str().unwrap_or_default();
            reply["text"] = json!(format!(
                "{text}\nsessions(use=\"NAME\") moves you to a shared session and starts it if needed. sessions(use=\"own\") returns. session=\"NAME\" on any other tool uses a session for that call only."
            ));
        }
        Ok(reply)
    }
}

/// Serve MCP JSON-RPC over newline-delimited stdin/stdout. Every dispatched
/// call names its session.
pub fn serve(
    own: String,
    start: String,
    dispatch: impl Fn(Value, Option<&Mutex<Cancellation>>) -> Value + Send + Sync + 'static,
) -> Result<()> {
    let dispatch: Arc<Dispatch> = Arc::new(dispatch);
    let output = Arc::new(Mutex::new(io::stdout()));
    let lanes = Arc::new(Mutex::new(Lanes::default()));
    let mut place = Place {
        own,
        current: start,
    };
    let mut streams = events::Streams::default();
    let mut approvals = interactive::Approvals::default();
    let mut legacy_ui = false;
    // Each lane's thread holds a sender, so the channel closes with the last.
    let (done, finished) = mpsc::channel::<()>();

    let mut legacy = Protocol::Structured;
    // Read bytes, so a line that is not UTF-8 gets a parse error like any
    // other malformed request and the connection stays open.
    for line in io::stdin().lock().split(b'\n') {
        let line = line.context("read MCP request")?;
        let parsed = serde_json::from_slice::<Value>(&line);
        let request = match parsed {
            Ok(value) => value,
            Err(error) => {
                write_value(
                    &output,
                    &error_response(Value::Null, -32700, "Parse error", Some(error.to_string())),
                )?;
                continue;
            }
        };
        let Some(object) = request.as_object() else {
            write_value(
                &output,
                &error_response(Value::Null, -32600, "Invalid Request", None),
            )?;
            continue;
        };
        let id = object.get("id").cloned();
        let is_notification = id.is_none();
        let valid_id = id
            .as_ref()
            .is_none_or(|value| value.is_string() || value.is_number() || value.is_null());
        if object.get("jsonrpc") != Some(&Value::String("2.0".to_owned()))
            || object.get("method").and_then(Value::as_str).is_none()
            || !valid_id
        {
            if !is_notification {
                let response_id = if valid_id {
                    id.unwrap_or(Value::Null)
                } else {
                    Value::Null
                };
                write_value(
                    &output,
                    &error_response(response_id, -32600, "Invalid Request", None),
                )?;
            }
            continue;
        }
        let method = object
            .get("method")
            .and_then(Value::as_str)
            .unwrap_or_default();
        let mut params = object.get("params").cloned().unwrap_or_else(|| json!({}));
        let meta = &params["_meta"];
        // Modern requests are self-contained, including when the client
        // skipped discovery. Keep the legacy handshake independent of them.
        let protocol = if let Some(version) = meta.get(VERSION) {
            if version != MODERN {
                if !is_notification {
                    write_value(
                        &output,
                        &json!({"jsonrpc":"2.0","id":id,"error":{
                            "code":-32022,"message":"Unsupported protocol version",
                            "data":{"requested":version,"supported":[MODERN]}
                        }}),
                    )?;
                }
                continue;
            }
            Protocol::Modern
        } else {
            legacy
        };
        if is_notification {
            if method == "notifications/cancelled"
                && let Some(target) = request.pointer("/params/requestId")
                && (target.is_string() || target.is_number())
            {
                lanes.lock().unwrap().cancel(target);
                streams.cancel(target);
            }
            continue;
        }
        let id = id.unwrap_or(Value::Null);
        if !params.is_object()
            || params.get("_meta").is_some_and(|m| !m.is_object())
            || meta[CLIENT_CAPS]
                .get("extensions")
                .is_some_and(|extensions| !extensions.is_object())
            || (protocol == Protocol::Modern && !meta[CLIENT_CAPS].is_object())
            || (protocol != Protocol::Modern
                && (meta.get(CLIENT_CAPS).is_some() || method == "server/discover"))
        {
            write_value(&output, &error_response(id, -32602, "Invalid params", None))?;
            continue;
        }
        let ui = if protocol == Protocol::Modern {
            interactive::supports_ui(&meta[CLIENT_CAPS])
        } else {
            legacy_ui
        };
        // Resolve the session now, so a later move does not redirect this call.
        // Three tools act on the connection or on a task that names its session.
        let takes_session = method.starts_with("events/")
            || (method == "tools/call"
                && !matches!(
                    params["name"].as_str(),
                    Some("sessions" | "revoke_verification" | "release_task")
                ));
        let asked = params
            .get_mut("arguments")
            .filter(|_| takes_session)
            .and_then(Value::as_object_mut)
            .and_then(|arguments| arguments.remove("session"));
        let session = match place.resolve(asked.as_ref()) {
            Ok(session) => session,
            Err(message) => {
                write_value(&output, &refused(id, method, &params, protocol, message))?;
                continue;
            }
        };
        match method {
            "server/discover" =>write_value(&output, &protocol.response(id, json!({
                "supportedVersions":[MODERN],
                "capabilities":{"tools":{}, "resources":{}, "extensions":tasks::extensions()},
                "instructions":INSTRUCTIONS
            }), true))?,
            "initialize" if protocol != Protocol::Modern => {
                legacy_ui = interactive::supports_ui(&params["capabilities"]);
                let version = params["protocolVersion"].as_str()
                    .filter(|v| LEGACY.contains(v)).unwrap_or(LEGACY[3]);
                legacy = if version < LEGACY[2] { Protocol::Text } else { Protocol::Structured };
                write_value(&output, &legacy.response(id, json!({
                    "protocolVersion":version, "capabilities":{"tools":{}, "resources":{}}, "serverInfo":server_info(),
                    "instructions":INSTRUCTIONS
                }), false))?;
            }
            "ping" if protocol != Protocol::Modern => write_value(&output, &json!({"jsonrpc":"2.0","id":id,"result":{}}))?,
            "tools/list" => write_value(
                &output,
                &protocol.response(id, json!({"tools":tool_catalog(protocol == Protocol::Modern && tasks::available(), ui)}), true),
            )?,
            "skills/list" | "skills/get" if protocol == Protocol::Modern => {
                write_value(&output, &interactive::resources(id, method, &params, protocol))?;
            }
            "resources/list" | "resources/read" => {
                write_value(&output, &interactive::resources(id, method, &params, protocol))?;
            }
            "tasks/get" | "tasks/update" | "tasks/cancel" if protocol == Protocol::Modern && tasks::available() => {
                write_value(&output, &tasks::handle(id, method, &params, &session, &*dispatch))?;
            }
            "events/list" | "events/poll" | "events/stream" if protocol == Protocol::Modern => {
                streams.handle(id, method, &params, &session, &dispatch, &output)?;
            }
            "tools/call" => {
                if params["name"] == "run_task" {
                    let reply = if protocol == Protocol::Modern && tasks::available() {
                        tasks::handle(id, method, &params, &session, &*dispatch)
                    } else {
                        error_response(id, -32602, "run_task requires modern MCP and durable storage. Use bg() instead.", None)
                    };
                    write_value(&output, &reply)?;
                    continue;
                }
                if params["name"] == "release_task" {
                    let reply = if protocol == Protocol::Modern && tasks::available() {
                        tasks::release(id, &params, &session, &*dispatch)
                    } else {
                        error_response(id, -32602, "release_task requires modern MCP and durable storage.", None)
                    };
                    write_value(&output, &reply)?;
                    continue;
                }
                let mut call = match parse_call(&params) {
                    Ok(call) => call,
                    Err(message) => {
                        write_value(&output, &refused(id, method, &params, protocol, message))?;
                        continue;
                    }
                };
                let shape = Shape::of(&call);
                if call["op"] == "sessions" {
                    let reply = match place.sessions(call.get("use")) {
                        Ok(reply) => tool_response(id, reply, protocol, shape),
                        Err(message) => refused(id, method, &params, protocol, message),
                    };
                    write_value(&output, &reply)?;
                    continue;
                }
                if call["op"] == "revoke_verification" {
                    let revoked = approvals.revoke(call["name"].as_str().unwrap_or_default());
                    write_value(&output, &tool_response(id, revoked, protocol, shape))?;
                    continue;
                }
                call["session"] = json!(session);
                if call["op"] == "verify"
                    && let Some(reply) = approvals.check(id.clone(), protocol, &params, &mut call, &*dispatch)
                {
                    write_value(&output, &reply)?;
                    continue;
                }
                if call["op"] == "verify" && protocol == Protocol::Modern && tasks::available() && tasks::enabled(&params) {
                    write_value(&output, &tasks::start(id, call, &*dispatch))?;
                } else if matches!(call["op"].as_str(), Some("execute" | "inspect" | "reset")) {
                    let backend = crate::kernel::backend(call["language"].as_str().unwrap_or("python"));
                    let session = format!("{session}\0{backend}");
                    let queued = lanes.lock().unwrap().enqueue(&session, &id, call, protocol);
                    match queued {
                        Err(message) => {
                            write_value(&output, &error_response(id, -32000, message, None))?;
                        }
                        Ok(false) => {}
                        Ok(true) => {
                            let lanes = Arc::clone(&lanes);
                            let dispatch = Arc::clone(&dispatch);
                            let output = Arc::clone(&output);
                            let done = done.clone();
                            thread::spawn(move || {
                                run_lane(&session, &lanes, &*dispatch, &output);
                                drop(done);
                            });
                        }
                    }
                } else {
                    write_value(&output, &tool_response(id, dispatch(call, None), protocol, shape))?;
                }
            }
            _ => write_value(
                &output,
                &error_response(id, -32601, "Method not found", Some(method.to_owned())),
            )?,
        }
    }

    drop(done);
    drop(streams);
    // Let short piped requests finish, but never pin an abandoned stdio
    // connection to a slow cell. The session remains accessible over the CLI.
    let _ = finished.recv_timeout(Duration::from_secs(5));
    Ok(())
}

fn write_value(output: &Mutex<io::Stdout>, value: &Value) -> Result<()> {
    let mut stdout = output
        .lock()
        .map_err(|_| anyhow::anyhow!("stdout lock poisoned"))?;
    serde_json::to_writer(&mut *stdout, value).context("serialize MCP response")?;
    stdout.write_all(b"\n").context("write MCP response")?;
    stdout.flush().context("flush MCP response")?;
    Ok(())
}

fn error_response(id: Value, code: i64, message: &str, detail: Option<String>) -> Value {
    // Some clients show only the message, so it has to hold the reason.
    let message = match detail {
        Some(detail) => format!("{message}: {detail}"),
        None => message.to_owned(),
    };
    json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message}})
}

/// Answer arguments that a tool does not accept. MCP reports them as a result
/// of the tool, which a model can read and correct. A call to an unknown tool
/// and other malformed requests are protocol errors.
fn refused(id: Value, method: &str, params: &Value, protocol: Protocol, message: String) -> Value {
    let known = method == "tools/call"
        && tool_catalog(true, false)
            .as_array()
            .is_some_and(|tools| tools.iter().any(|tool| tool["name"] == params["name"]));
    if known {
        let reply = json!({"ok":false,"text":message,"error_code":"invalid_arguments"});
        tool_response(id, reply, protocol, Shape::Text)
    } else {
        error_response(id, -32602, "Invalid params", Some(message))
    }
}

fn parse_call(params: &Value) -> std::result::Result<Value, String> {
    let params = params
        .as_object()
        .ok_or_else(|| "params must be an object".to_owned())?;
    let name = params
        .get("name")
        .and_then(Value::as_str)
        .ok_or_else(|| "name must be a string".to_owned())?;
    let arguments = match params.get("arguments") {
        None => Map::new(),
        Some(Value::Object(arguments)) => arguments.clone(),
        Some(_) => return Err("arguments must be an object".into()),
    };
    let mut call = Map::new();
    call.insert("op".into(), Value::String(name.into()));
    let mut args = arguments;
    match name {
        "dashboard" | "resume" => {
            only_keys(&args, &[])?;
            call.insert("op".into(), json!("resume"));
        }
        "handoff" => {
            only_keys(
                &args,
                &[
                    "summary",
                    "next_action",
                    "open_questions",
                    "decisions",
                    "evidence",
                ],
            )?;
            required_string(&args, "summary")?;
            optional_string(&args, "next_action")?;
            for key in ["open_questions", "decisions", "evidence"] {
                if args.get(key).is_some_and(|v| {
                    v.as_array()
                        .is_none_or(|items| !items.iter().all(Value::is_string))
                }) {
                    return Err(format!("{key} must be an array of strings"));
                }
            }
        }
        "verify" | "revoke_verification" => {
            only_keys(&args, &["name"])?;
            required_string(&args, "name")?;
        }
        "receipt" => {
            only_keys(&args, &["id", "run_id"])?;
            job_selector(&mut args)?;
            call.insert("op".into(), json!("result"));
            call.insert("action".into(), json!("receipt"));
        }
        "execute" => {
            only_keys(&args, &["code", "language"])?;
            required_string(&args, "code")?;
        }
        "inspect" => {
            only_keys(&args, &["name", "language"])?;
            optional_string(&args, "name")?;
        }
        "jobs" => only_keys(&args, &[])?,
        "sessions" => only_keys(&args, &["use"])?,
        "interrupt" | "reset" => {
            only_keys(&args, &["force", "language"])?;
            // Others can share the session, so ask before disturbing them.
            let force = match args.remove("force") {
                None => false,
                Some(force) => force.as_bool().ok_or("force must be a boolean")?,
            };
            call.insert("guard".into(), json!(!force));
        }
        "cancel" => {
            only_keys(&args, &["id", "run_id"])?;
            job_selector(&mut args)?;
        }
        "result" => {
            only_keys(
                &args,
                &[
                    "id", "run_id", "tail", "grep", "start", "end", "stream", "offset", "limit",
                    "watch",
                ],
            )?;
            job_selector(&mut args)?;
            if args.get("watch").is_some_and(|v| !v.is_boolean()) {
                return Err("watch must be a boolean".into());
            }
            if let Some(value) = args.get("tail") {
                if value.as_u64().is_none() {
                    return Err("tail must be a nonnegative integer".into());
                }
                args.insert("action".into(), Value::String("tail".into()));
                let n = args.remove("tail").expect("present");
                args.insert("n".into(), n);
            }
            if let Some(value) = args.get("grep") {
                if !value.is_string() || args.contains_key("action") {
                    return Err("grep must be a string and cannot be combined with tail".into());
                }
                args.insert("action".into(), Value::String("grep".into()));
                let pattern = args.remove("grep").expect("present");
                args.insert("pattern".into(), pattern);
            }
            if args.contains_key("start") || args.contains_key("end") {
                if args.contains_key("action") {
                    return Err("line range cannot be combined with tail or grep".into());
                }
                for key in ["start", "end"] {
                    if args.contains_key(key) {
                        required_integer(&args, key)?;
                    }
                }
                if let (Some(start), Some(end)) = (args.get("start"), args.get("end"))
                    && start.as_u64() > end.as_u64()
                {
                    return Err("end must be at least start".into());
                }
                args.insert("action".into(), Value::String("lines".into()));
            }
            if args.contains_key("offset") || args.contains_key("limit") {
                if args.contains_key("action")
                    || args.get("offset").and_then(Value::as_u64).is_none()
                {
                    return Err(
                        "byte reads require a nonnegative offset without line options".into(),
                    );
                }
                if args.contains_key("limit") {
                    required_integer(&args, "limit")?;
                }
                args.insert("action".into(), json!("read"));
            }
            if let Some(stream) = args.get("stream")
                && !matches!(stream.as_str(), Some("stdout" | "stderr"))
            {
                return Err("stream must be stdout or stderr".into());
            }
            if args.contains_key("stream") && !args.contains_key("action") {
                args.insert("action".into(), json!("tail"));
            }
        }
        _ => return Err(format!("unknown tool: {name}")),
    }
    if let Some(language) = args.get("language")
        && !language
            .as_str()
            .is_some_and(|name| crate::kernel::LANGUAGES.contains(&name))
    {
        return Err(
            "language must be python, julia, rust, go, mojo, javascript (js) or typescript (ts)"
                .into(),
        );
    }
    for (key, value) in args {
        call.insert(key, value);
    }
    Ok(Value::Object(call))
}

fn job_selector(args: &mut Map<String, Value>) -> std::result::Result<(), String> {
    required_integer(args, "id")?;
    if let Some(value) = args.remove("run_id") {
        let run = value
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or("run_id must be a nonempty string")?;
        let id = args["id"].as_u64().expect("validated job number");
        args.insert("id".into(), crate::jobs::job_key(id, Some(run)));
    }
    Ok(())
}

fn only_keys(args: &Map<String, Value>, allowed: &[&str]) -> std::result::Result<(), String> {
    if let Some(key) = args.keys().find(|key| !allowed.contains(&key.as_str())) {
        return Err(format!("unexpected argument: {key}"));
    }
    Ok(())
}

fn required_string(args: &Map<String, Value>, key: &str) -> std::result::Result<(), String> {
    if args.get(key).and_then(Value::as_str).is_none() {
        Err(format!("{key} must be a string"))
    } else {
        Ok(())
    }
}

fn optional_string(args: &Map<String, Value>, key: &str) -> std::result::Result<(), String> {
    if args.get(key).is_some_and(|value| !value.is_string()) {
        Err(format!("{key} must be a string"))
    } else {
        Ok(())
    }
}

fn required_integer(args: &Map<String, Value>, key: &str) -> std::result::Result<(), String> {
    if args.get(key).and_then(Value::as_u64).is_none_or(|v| v == 0) {
        Err(format!("{key} must be a positive integer"))
    } else {
        Ok(())
    }
}

/// How a tool's reply is split between text and fields. Some clients show the
/// model only `structuredContent` when it is present, others only the text, so
/// each part must make sense without the other.
#[derive(Clone, Copy, Eq, PartialEq)]
enum Shape {
    /// The text is the result. Sending it twice would double long excerpts, so
    /// there is no `structuredContent`. A last line has the fields that matter
    /// for the next call, and `_meta` has all of them for programs.
    Text,
    /// The fields are the result. They include the text, which can carry
    /// errors and notices.
    Fields,
}

const DETAILS: &str = "irippybox/details";

impl Shape {
    fn of(call: &Value) -> Self {
        match call["op"].as_str() {
            Some("result") if call["action"] == "receipt" => Self::Fields,
            Some("execute" | "result" | "inspect" | "sessions") => Self::Text,
            _ => Self::Fields,
        }
    }
}

/// State the fields of a text reply that a model needs to go on.
fn footer(text: &str, fields: &Map<String, Value>) -> Option<String> {
    let mut parts = Vec::new();
    if let Some(session) = fields.get("session").and_then(Value::as_str) {
        parts.push(format!("session {session}"));
    }
    if let Some(code) = fields.get("error_code").and_then(Value::as_str) {
        parts.push(format!("error_code {code}"));
    }
    if let (Some(id), Some(run)) = (
        fields.get("id").and_then(Value::as_u64),
        fields.get("run_id").and_then(Value::as_str),
    ) {
        // A job summary says all of this but the run_id in its text.
        if !text.starts_with(&format!("job {id}: ")) {
            let status = fields.get("status").and_then(Value::as_str);
            parts.push(format!("job {id} {}", status.unwrap_or("unknown")));
            if let Some(code) = fields.get("returncode").and_then(Value::as_i64) {
                parts.push(format!("exit {code}"));
            }
            for stream in ["stdout", "stderr"] {
                let cut = fields.get(&format!("{stream}_truncated")) == Some(&json!(true));
                if let Some(lines) = fields.get(&format!("{stream}_lines")) {
                    let cut = if cut { " (capture truncated)" } else { "" };
                    parts.push(format!("{lines} {stream} lines{cut}"));
                }
            }
        }
        parts.push(format!("run_id {run}"));
    }
    if let (Some(offset), Some(next), Some(total)) = (
        fields.get("offset"),
        fields.get("next_offset"),
        fields.get("total_bytes"),
    ) {
        parts.push(format!("bytes {offset}-{next} of {total}"));
        for (key, words) in [
            ("gap", "bytes missing before this page"),
            ("partial_line", "partial line"),
            ("eof", "end of output"),
        ] {
            if fields.get(key) == Some(&json!(true)) {
                parts.push(words.to_owned());
            }
        }
        if fields.get("eof") != Some(&json!(true)) {
            parts.push(format!("next_offset {next}"));
        }
    }
    if fields.get("selection_truncated") == Some(&json!(true)) {
        parts.push("selection truncated".to_owned());
    }
    if let Some(watching) = fields.get("watching").and_then(Value::as_bool) {
        parts.push(if watching { "watching" } else { "not watching" }.to_owned());
    }
    (!parts.is_empty()).then(|| format!("[{}]", parts.join(" · ")))
}

fn tool_response(id: Value, value: Value, protocol: Protocol, shape: Shape) -> Value {
    let Value::Object(mut structured) = value else {
        return error_response(
            id,
            -32603,
            "Internal error",
            Some("dispatcher must return an object".into()),
        );
    };
    let ok = structured.remove("ok") == Some(Value::Bool(true));
    let Some(Value::String(mut text)) = structured.remove("text") else {
        return error_response(
            id,
            -32603,
            "Internal error",
            Some("dispatcher result must contain string text".into()),
        );
    };
    // Only MCP needs a numbered text view. Preserve any trailing notices
    // and truncation markers without sending the same excerpt twice.
    if let Some(Value::Array(lines)) = structured.remove("lines") {
        let mut numbered = String::new();
        let mut rest = text.as_str();
        for line in &lines {
            let Some(body) = line["text"].as_str() else {
                break;
            };
            let Some(next) = rest.strip_prefix(body) else {
                break;
            };
            use std::fmt::Write as _;
            let _ = write!(numbered, "{}: {body}", line["line"]);
            rest = if let Some(after_newline) = next.strip_prefix('\n') {
                numbered.push('\n');
                after_newline
            } else {
                next
            };
        }
        numbered.push_str(rest);
        text = numbered;
    }
    if let Some(Value::String(note)) = structured.remove("note") {
        text = if text.is_empty() {
            note
        } else {
            format!("{note}\n{text}")
        };
    }
    let mut content = vec![json!({"type":"text","text":text})];
    let mut result = json!({"isError":!ok});
    match shape {
        Shape::Text => {
            // Keep the footer apart, so the first item is exactly the output.
            if let Some(footer) = footer(&text, &structured) {
                content.push(json!({"type":"text","text":footer}));
            }
            if !structured.is_empty() {
                result["_meta"][DETAILS] = Value::Object(structured);
            }
        }
        Shape::Fields => {
            structured.insert("text".into(), json!(text));
            result["structuredContent"] = Value::Object(structured);
        }
    }
    result["content"] = json!(content);
    protocol.response(id, result, false)
}

fn job_schema(mut properties: Value) -> Value {
    properties["id"] = json!({"type":"integer","minimum":1});
    properties["run_id"] = json!({"type":"string","minLength":1,
        "description":"Pass the original run_id to reject a job number reused after a session restart."});
    json!({"type":"object","properties":properties,"required":["id"],"additionalProperties":false})
}

fn tool_catalog(tasks: bool, ui: bool) -> Value {
    let mut tools = vec![
        (
            "execute",
            "Execute trusted code with user permissions. Python is the default. Variables persist per kernel. JavaScript and TypeScript share Node.js. Go uses iXGo with optional compiled packages. Julia, Rust and experimental Mojo need local Jupyter kernels. In Python use sh(command), bg(command), jobs[id], workspace(), preview(value) and top-level await. Start servers and long commands with bg, because sh waits until the command and its background children end. Return small excerpts.",
            json!({"type":"object","properties":{"code":{"type":"string"}},"required":["code"],"additionalProperties":false}),
        ),
        (
            "resume",
            "Review job state, progress and the current handoff.",
            json!({"type":"object","properties":{},"additionalProperties":false}),
        ),
        (
            "handoff",
            "Save a summary, next action, open questions, decisions and evidence for this session.",
            json!({"type":"object","properties":{"summary":{"type":"string"},"next_action":{"type":"string"},"open_questions":{"type":"array","items":{"type":"string"}},"decisions":{"type":"array","items":{"type":"string"}},"evidence":{"type":"array","items":{"type":"string"}}},"required":["summary"],"additionalProperties":false}),
        ),
        (
            "verify",
            "Run a trusted .irippybox/recipes/NAME.json verification recipe and return its job handle or negotiated task.",
            json!({"type":"object","properties":{"name":{"type":"string"}},"required":["name"],"additionalProperties":false}),
        ),
        (
            "receipt",
            "Read the verification receipt for a completed job.",
            job_schema(json!({})),
        ),
        (
            "inspect",
            "Inspect Python, Go or Node.js state or one name. Julia and Rust support variable lists.",
            json!({"type":"object","properties":{"name":{"type":"string"}},"additionalProperties":false}),
        ),
        (
            "jobs",
            "List background jobs.",
            json!({"type":"object","properties":{},"additionalProperties":false}),
        ),
        (
            "result",
            "Read a job's status, or its output as numbered lines or bytes. Set watch=true for one private completion on this MCP connection, false to revoke.",
            job_schema(
                json!({"watch":{"type":"boolean"},"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1},"tail":{"type":"integer","minimum":0},
                    "grep":{"type":"string","description":"Plain text to find, not a regular expression."},
                    "start":{"type":"integer","minimum":1},"end":{"type":"integer","minimum":1},
                    "stream":{"type":"string","enum":["stdout","stderr"],"description":"Default stdout. Alone, it shows the last 20 lines."}}),
            ),
        ),
        ("cancel", "Cancel a background job.", job_schema(json!({}))),
        (
            "interrupt",
            "Interrupt your running cell. Rust may lose values. Unresponsive optional kernels are stopped and lose state. In a shared session, force=true also stops another agent's cell.",
            json!({"type":"object","properties":{"force":{"type":"boolean"}},"additionalProperties":false}),
        ),
        (
            "reset",
            "Clear one language (default Python). Jobs stay. In a shared session, force=true also clears what other agents made.",
            json!({"type":"object","properties":{"force":{"type":"boolean"}},"additionalProperties":false}),
        ),
        (
            "sessions",
            "List the sessions in this directory: your own, shared ones, who uses each and what runs there. use=\"NAME\" moves you to a shared session, which starts if it is new. use=\"own\" returns you to your own. Agents in one session share variables and jobs.",
            json!({"type":"object","properties":{"use":{"type":"string","minLength":1}},"additionalProperties":false}),
        ),
    ];
    for (name, _, schema) in &mut tools {
        if matches!(*name, "execute" | "inspect" | "reset" | "interrupt") {
            schema["properties"]["language"] =
                json!({"type":"string","enum":crate::kernel::LANGUAGES,"default":"python"});
        }
    }
    if interactive::rules_enabled() {
        tools.push((
            "revoke_verification",
            "Revoke consent and pending prompts for one recipe on this connection.",
            json!({"type":"object","properties":{"name":{"type":"string"}},"required":["name"],"additionalProperties":false}),
        ));
    }
    if tasks {
        tools.push((
            "run_task",
            "Run a trusted shell command as a durable task. Requires the Tasks extension on this request.",
            json!({"type":"object","properties":{"command":{"type":"string","minLength":1}},"required":["command"],"additionalProperties":false}),
        ));
        tools.push((
            "release_task",
            "Give up a finished task's result before its time runs out, so that another task can start. The job stays in the job list.",
            json!({"type":"object","properties":{"taskId":{"type":"string","minLength":1}},"required":["taskId"],"additionalProperties":false}),
        ));
    }
    let mut catalog: Vec<_> = tools.into_iter().map(|(name, description, input_schema)| json!({"name":name,"description":description,"inputSchema":input_schema})).collect();
    catalog.push(interactive::dashboard(ui));
    for tool in &mut catalog {
        if !matches!(
            tool["name"].as_str(),
            Some("sessions" | "revoke_verification" | "release_task")
        ) {
            tool["inputSchema"]["properties"]["session"] =
                json!({"type":"string","description":"Another session, for this call only."});
        }
    }
    Value::Array(catalog)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_result_arguments_into_dispatch_contract() {
        let call =
            parse_call(&json!({"name":"result","arguments":{"id":7,"tail":12,"stream":"stderr"}}))
                .unwrap();
        assert_eq!(
            call,
            json!({"op":"result","id":7,"action":"tail","n":12,"stream":"stderr"})
        );
    }

    #[test]
    fn rejects_unknown_arguments_and_conflicting_result_modes() {
        assert!(
            parse_call(&json!({"name":"execute","arguments":{"code":"1","extra":true}})).is_err()
        );
        assert!(
            parse_call(&json!({"name":"result","arguments":{"id":1,"tail":2,"grep":"x"}})).is_err()
        );
    }

    #[test]
    fn range_endpoints_are_optional_positive_and_ordered() {
        for args in [json!({"id":1,"start":2}), json!({"id":1,"end":2})] {
            assert_eq!(
                parse_call(&json!({"name":"result","arguments":args})).unwrap()["action"],
                "lines"
            );
        }
        for args in [
            json!({"id":1,"start":0}),
            json!({"id":1,"end":-1}),
            json!({"id":1,"start":5,"end":4}),
        ] {
            assert!(parse_call(&json!({"name":"result","arguments":args})).is_err());
        }
    }

    #[test]
    fn sends_numbered_excerpts_once_and_preserves_notices() {
        let reply = tool_response(
            json!(1),
            json!({
                "ok":true,"text":"needle\nsecond\n[Output truncated]\n[irippybox] ready",
                "lines":[{"line":3,"text":"needle"},{"line":99,"text":"second"}],
                "selection_truncated":true
            }),
            Protocol::Modern,
            Shape::Text,
        );
        assert_eq!(
            reply["result"]["content"],
            json!([
                {"type":"text","text":"3: needle\n99: second\n[Output truncated]\n[irippybox] ready"},
                {"type":"text","text":"[selection truncated]"}
            ])
        );
        assert!(reply["result"].get("structuredContent").is_none());
        assert_eq!(
            reply["result"]["_meta"][DETAILS],
            json!({"selection_truncated":true})
        );
    }

    #[test]
    fn a_client_that_shows_only_one_part_still_gets_the_text() {
        for op in ["execute", "result", "inspect", "sessions"] {
            let shape = Shape::of(&json!({"op":op}));
            let value = json!({"ok":true,"text":"done","truncated":false});
            let reply = tool_response(json!(3), value, Protocol::Structured, shape);
            assert!(reply["result"].get("structuredContent").is_none(), "{op}");
            assert_eq!(
                reply["result"]["content"],
                json!([{"type":"text","text":"done"}])
            );
        }
        let receipt = Shape::of(&json!({"op":"result","action":"receipt"}));
        for shape in [receipt, Shape::of(&json!({"op":"jobs"}))] {
            let value = json!({"ok":true,"text":"done","job_id":9});
            let reply = tool_response(json!(3), value, Protocol::Structured, shape);
            assert_eq!(reply["result"]["content"][0]["text"], "done");
            assert_eq!(
                reply["result"]["structuredContent"],
                json!({"text":"done","job_id":9})
            );
        }
    }

    #[test]
    fn lanes_keep_order_within_a_session_and_ids_unique_across_them() {
        let mut lanes = Lanes::default();
        let token = Arc::new(Mutex::new(Cancellation::Pending));
        let add = |lanes: &mut Lanes, session: &str, id: u64| {
            lanes.enqueue(session, &json!(id), json!({}), Protocol::Modern)
        };
        assert_eq!(add(&mut lanes, "a", 1), Ok(true));
        assert_eq!(add(&mut lanes, "a", 2), Ok(false));
        assert_eq!(add(&mut lanes, "b", 3), Ok(true));
        assert!(add(&mut lanes, "b", 1).is_err());
        assert_eq!(lanes.next("a", &token).unwrap().0, 1);
        assert!(add(&mut lanes, "b", 1).is_err());
        lanes.finish("a");
        assert_eq!(add(&mut lanes, "b", 1), Ok(false));
        lanes.cancel(&json!(2));
        assert!(lanes.next("a", &token).is_none());
        assert_eq!(add(&mut lanes, "a", 4), Ok(true));
    }
}
