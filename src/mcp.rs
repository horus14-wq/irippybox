//! Minimal MCP stdio transport for the local execution tools.
//!
//! Cells from one client are FIFO. Interrupts and job queries bypass the
//! queue so a busy interpreter cannot make its controls unreachable.

use crate::session::Cancellation;
use anyhow::{Context, Result};
use serde_json::{Map, Value, json};
use std::collections::VecDeque;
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

#[derive(Default)]
struct Cells {
    pending: VecDeque<(Value, Value, Protocol)>,
    active: Option<(Value, Arc<Mutex<Cancellation>>)>,
}

impl Cells {
    fn enqueue(&mut self, id: &Value, call: Value, protocol: Protocol) -> Result<(), &'static str> {
        if self.active.as_ref().is_some_and(|(key, _)| key == id)
            || self.pending.iter().any(|(key, ..)| key == id)
        {
            return Err("duplicate in-flight request ID");
        }
        if self.pending.len() >= 8 {
            return Err("Python queue full");
        }
        self.pending.push_back((id.clone(), call, protocol));
        Ok(())
    }

    fn cancel(&mut self, id: &Value) {
        if let Some((key, token)) = &self.active
            && key == id
        {
            token.lock().unwrap().cancel();
        }
        self.pending.retain(|(key, ..)| key != id);
    }
}

/// Serve MCP JSON-RPC over newline-delimited stdin/stdout.
pub fn serve(
    dispatch: impl Fn(Value, Option<&Mutex<Cancellation>>) -> Value + Send + Sync + 'static,
) -> Result<()> {
    let dispatch: Arc<Dispatch> = Arc::new(dispatch);
    let output = Arc::new(Mutex::new(io::stdout()));
    let cells = Arc::new(Mutex::new(Cells::default()));
    let mut streams = events::Streams::default();
    let mut approvals = interactive::Approvals::default();
    let mut legacy_ui = false;
    // The channel carries only wakeups. Removing a cancelled request from
    // the deque frees capacity immediately, even with a busy worker.
    let (wake, ready) = mpsc::sync_channel::<()>(1);
    let (done, finished) = mpsc::channel();
    let worker_dispatch = Arc::clone(&dispatch);
    let worker_output = Arc::clone(&output);
    let work = Arc::clone(&cells);
    thread::spawn(move || {
        'serve: for () in ready {
            loop {
                let token = Arc::new(Mutex::new(Cancellation::Pending));
                let (id, call, protocol) = {
                    let mut work = work.lock().unwrap();
                    let Some((id, call, protocol)) = work.pending.pop_front() else {
                        break;
                    };
                    work.active = Some((id.clone(), Arc::clone(&token)));
                    (id, call, protocol)
                };
                let value = worker_dispatch(call, Some(&token));
                work.lock().unwrap().active = None;
                if matches!(*token.lock().unwrap(), Cancellation::Cancelled) {
                    continue;
                }
                if write_value(&worker_output, &tool_response(id, value, protocol)).is_err() {
                    break 'serve;
                }
            }
        }
        let _ = done.send(());
    });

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
        let params = object.get("params").cloned().unwrap_or_else(|| json!({}));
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
                cells.lock().unwrap().cancel(target);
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
        match method {
            "server/discover" => write_value(&output, &protocol.response(id, json!({
                "supportedVersions":[MODERN],
                "capabilities":{"tools":{}, "resources":{}, "extensions":tasks::extensions()},
                "instructions":"Run only trusted code. Python and shell commands use your permissions."
            }), true))?,
            "initialize" if protocol != Protocol::Modern => {
                legacy_ui = interactive::supports_ui(&params["capabilities"]);
                let version = params["protocolVersion"].as_str()
                    .filter(|v| LEGACY.contains(v)).unwrap_or(LEGACY[3]);
                legacy = if version < LEGACY[2] { Protocol::Text } else { Protocol::Structured };
                write_value(&output, &legacy.response(id, json!({
                    "protocolVersion":version, "capabilities":{"tools":{}, "resources":{}}, "serverInfo":server_info()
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
                write_value(&output, &tasks::handle(id, method, &params, &*dispatch))?;
            }
            "events/list" | "events/poll" | "events/stream" if protocol == Protocol::Modern => {
                streams.handle(id, method, &params, &dispatch, &output)?;
            }
            "tools/call" => {
                if params["name"] == "run_task" {
                    let reply = if protocol == Protocol::Modern && tasks::available() {
                        tasks::handle(id, method, &params, &*dispatch)
                    } else {
                        error_response(id, -32602, "run_task requires modern MCP and durable storage. Use bg() instead.", None)
                    };
                    write_value(&output, &reply)?;
                    continue;
                }
                if params["name"] == "release_task" {
                    let reply = if protocol == Protocol::Modern && tasks::available() {
                        tasks::release(id, &params, &*dispatch)
                    } else {
                        error_response(id, -32602, "release_task requires modern MCP and durable storage.", None)
                    };
                    write_value(&output, &reply)?;
                    continue;
                }
                let mut call = match parse_call(&params) {
                    Ok(call) => call,
                    Err(message) => {
                        write_value(
                            &output,
                            &error_response(id, -32602, "Invalid params", Some(message)),
                        )?;
                        continue;
                    }
                };
                if call["op"] == "revoke_verification" {
                    let revoked = approvals.revoke(call["name"].as_str().unwrap_or_default());
                    write_value(&output, &tool_response(id, revoked, protocol))?;
                    continue;
                }
                if call["op"] == "verify"
                    && let Some(reply) = approvals.check(id.clone(), protocol, &params, &mut call, &*dispatch)
                {
                    write_value(&output, &reply)?;
                    continue;
                }
                if call["op"] == "verify" && protocol == Protocol::Modern && tasks::available() && tasks::enabled(&params) {
                    write_value(&output, &tasks::start(id, call, &*dispatch))?;
                } else if matches!(call["op"].as_str(), Some("execute" | "inspect" | "reset")) {
                    let queued = cells.lock().unwrap().enqueue(&id, call, protocol);
                    if let Err(message) = queued {
                        write_value(&output, &error_response(id, -32000, message, None))?;
                    } else if let Err(mpsc::TrySendError::Disconnected(())) = wake.try_send(()) {
                        anyhow::bail!("Python queue unavailable");
                    }
                } else {
                    write_value(&output, &tool_response(id, dispatch(call, None), protocol))?;
                }
            }
            _ => write_value(
                &output,
                &error_response(id, -32601, "Method not found", Some(method.to_owned())),
            )?,
        }
    }

    drop(wake);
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
    let mut error = json!({"code":code,"message":message});
    if let Some(detail) = detail {
        error["data"] = Value::String(detail);
    }
    json!({"jsonrpc":"2.0","id":id,"error":error})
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
            only_keys(&args, &["code"])?;
            required_string(&args, "code")?;
        }
        "inspect" => {
            only_keys(&args, &["name"])?;
            optional_string(&args, "name")?;
        }
        "jobs" | "interrupt" | "reset" => only_keys(&args, &[])?,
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
        }
        _ => return Err(format!("unknown tool: {name}")),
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

fn tool_response(id: Value, value: Value, protocol: Protocol) -> Value {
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
    let mut result = json!({"content":[{"type":"text","text":text}],"isError":!ok});
    if !structured.is_empty() {
        result["structuredContent"] = Value::Object(structured);
    }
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
            "Execute trusted Python with user permissions. Variables persist. Use sh(command), bg(command), jobs[id], workspace(), preview(value) and top-level await. Return small excerpts.",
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
            "Inspect session state or one name.",
            json!({"type":"object","properties":{"name":{"type":"string"}},"additionalProperties":false}),
        ),
        (
            "jobs",
            "List background jobs.",
            json!({"type":"object","properties":{},"additionalProperties":false}),
        ),
        (
            "result",
            "Read bytes or numbered lines. Set watch=true for one private completion on this MCP connection, false to revoke.",
            job_schema(
                json!({"watch":{"type":"boolean"},"offset":{"type":"integer","minimum":0},"limit":{"type":"integer","minimum":1},"tail":{"type":"integer","minimum":0},"grep":{"type":"string"},"start":{"type":"integer","minimum":1},"end":{"type":"integer","minimum":1},"stream":{"type":"string","enum":["stdout","stderr"]}}),
            ),
        ),
        ("cancel", "Cancel a background job.", job_schema(json!({}))),
        (
            "interrupt",
            "Interrupt current execution.",
            json!({"type":"object","properties":{},"additionalProperties":false}),
        ),
        (
            "reset",
            "Reset the persistent environment.",
            json!({"type":"object","properties":{},"additionalProperties":false}),
        ),
    ];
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
        );
        assert_eq!(
            reply["result"]["content"][0]["text"],
            "3: needle\n99: second\n[Output truncated]\n[irippybox] ready"
        );
        assert_eq!(
            reply["result"]["structuredContent"],
            json!({"selection_truncated":true})
        );
    }

    #[test]
    fn emits_compact_tool_result_and_structured_fields() {
        let response = tool_response(
            json!(3),
            json!({"ok":true,"text":"done","job_id":9}),
            Protocol::Structured,
        );
        assert_eq!(response["result"]["content"][0]["text"], "done");
        assert_eq!(response["result"]["isError"], false);
        assert_eq!(response["result"]["structuredContent"]["job_id"], 9);
    }
}
