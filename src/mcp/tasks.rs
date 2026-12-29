//! 2026-07-28 Tasks. Handles are allocated and committed by the supervisor.
use super::{CLIENT_CAPS, Dispatch, Protocol, Shape, error_response, tool_response};
use serde_json::{Value, json};

const TASKS: &str = "io.modelcontextprotocol/tasks";

pub(super) fn available() -> bool {
    matches!(crate::jobs::storage_root(), Ok(Some(_)))
}

pub(super) fn extensions() -> Value {
    let mut extensions = json!({
        "io.modelcontextprotocol/events":{},
        "io.modelcontextprotocol/skills":{}
    });
    if available() {
        extensions[TASKS] = json!({});
    }
    extensions
}

pub(super) fn enabled(params: &Value) -> bool {
    params["_meta"][CLIENT_CAPS]["extensions"][TASKS].is_object()
}

pub(super) fn timestamp(ms: u64) -> Option<String> {
    // Gregorian ordinal days before January 1 of the given year. UTC Unix
    // milliseconds are independent of the server's local timezone.
    fn before(year: u64) -> u64 {
        let y = year - 1;
        365 * y + y / 4 - y / 100 + y / 400
    }
    let seconds = ms / 1000;
    let days = before(1970) + seconds / 86400;
    let (mut year, mut end) = (1970, 10000);
    if days >= before(end) {
        return None;
    }
    while end - year > 1 {
        let middle = (year + end) / 2;
        if before(middle) <= days {
            year = middle;
        } else {
            end = middle;
        }
    }
    let mut day = days - before(year);
    let feb = if before(year + 1) - before(year) == 366 {
        29
    } else {
        28
    };
    let months = [31, feb, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
    let mut month = 0;
    while day >= months[month] {
        day -= months[month];
        month += 1;
    }
    Some(format!(
        "{year:04}-{:02}-{:02}T{:02}:{:02}:{:02}.{:03}Z",
        month + 1,
        day + 1,
        seconds / 3600 % 24,
        seconds / 60 % 60,
        seconds % 60,
        ms % 1000
    ))
}

#[test]
fn timestamps_cover_epoch_leap_days_and_four_digit_limits() {
    for (ms, iso) in [
        (0, "1970-01-01T00:00:00.000Z"),
        (951782400001, "2000-02-29T00:00:00.001Z"),
        (4107542400000, "2100-03-01T00:00:00.000Z"),
        (253402300799999, "9999-12-31T23:59:59.999Z"),
    ] {
        assert_eq!(timestamp(ms).as_deref(), Some(iso));
    }
    assert_eq!(timestamp(u64::MAX), None);
}

fn missing_capability(id: Value) -> Value {
    json!({"jsonrpc":"2.0","id":id,"error":{
        "code":-32021,"message":"Missing required client capability",
        "data":{"requiredCapabilities":{"extensions":{(TASKS):{}}}}
    }})
}

/// A task ID names its session, so it stays valid after the connection moves
/// to another one. An ID without a session belongs to the current one.
fn locate<'a>(task_id: &'a str, current: &'a str) -> (&'a str, &'a str) {
    task_id.split_once('/').unwrap_or((current, task_id))
}

pub(super) fn handle(
    id: Value,
    method: &str,
    params: &Value,
    session: &str,
    dispatch: &Dispatch,
) -> Value {
    if !enabled(params) {
        return missing_capability(id);
    }
    if method == "tools/call" {
        let args = &params["arguments"];
        if !args.as_object().is_some_and(|a| a.len() == 1)
            || args["command"].as_str().is_none_or(|s| s.trim().is_empty())
        {
            return error_response(id, -32602, "Expected one nonempty command", None);
        }
        return start(
            id,
            json!({"op":"run","session":session,"command":args["command"],"background":true}),
            dispatch,
        );
    }
    let Some(task_id) = params["taskId"].as_str().filter(|task| {
        !task.is_empty() && (method != "tasks/update" || params["inputResponses"].is_object())
    }) else {
        return error_response(id, -32602, "Invalid task parameters", None);
    };
    let (session, handle) = locate(task_id, session);
    // Shell commands never request interactive input. The extension asks us
    // to acknowledge and ignore responses for non-outstanding keys.
    let op = if method == "tasks/cancel" {
        "task_cancel"
    } else {
        "task_get"
    };
    let job = dispatch(json!({"op":op,"session":session,"task_id":handle}), None);
    if job["ok"] != true {
        return error_response(
            id,
            -32000,
            "Task unavailable",
            job["text"].as_str().map(str::to_owned),
        );
    }
    if method == "tasks/get" {
        response(id, job, session, false)
    } else {
        Protocol::Modern.response(id, json!({}), false)
    }
}

/// The Tasks extension has no request for giving a result up early, so this
/// is a tool. The handle proves ownership, as it does for `tasks/get`.
pub(super) fn release(id: Value, params: &Value, session: &str, dispatch: &Dispatch) -> Value {
    if !enabled(params) {
        return missing_capability(id);
    }
    let args = &params["arguments"];
    let Some(task_id) = args["taskId"]
        .as_str()
        .filter(|task| !task.is_empty() && args.as_object().is_some_and(|a| a.len() == 1))
    else {
        return error_response(id, -32602, "Expected one nonempty taskId", None);
    };
    let (session, handle) = locate(task_id, session);
    let call = json!({"op":"task_release","session":session,"task_id":handle});
    tool_response(id, dispatch(call, None), Protocol::Modern, Shape::Fields)
}

pub(super) fn start(id: Value, mut call: Value, dispatch: &Dispatch) -> Value {
    call["task"] = json!(true);
    let session = call["session"].as_str().unwrap_or_default().to_owned();
    let job = dispatch(call, None);
    if job["ok"] != true {
        return tool_response(id, job, Protocol::Modern, Shape::Fields);
    }
    response(id, job, &session, true)
}

fn response(id: Value, mut job: Value, session: &str, creating: bool) -> Value {
    let invalid = || error_response(id.clone(), -32603, "Invalid task state", None);
    let (Some(created), Some(updated), Some(handle)) = (
        job["created_at"].as_u64(),
        job["updated_at"].as_u64(),
        job["task_id"].as_str(),
    ) else {
        return invalid();
    };
    let (Some(created_at), Some(updated_at)) = (timestamp(created), timestamp(updated)) else {
        return invalid();
    };
    let status = match job["status"].as_str() {
        Some("running") => "working",
        Some("cancelled") => "cancelled",
        Some("completed" | "failed" | "interrupted") => "completed",
        _ => return invalid(),
    };
    // The archive measures retention after completion. MCP measures it from creation.
    let ttl = job["ttl_ms"]
        .as_u64()
        .filter(|_| status != "working")
        .map(|ttl| updated.saturating_sub(created).saturating_add(ttl));
    let mut task = json!({
        "taskId":format!("{session}/{handle}"),"status":status,"createdAt":created_at,"lastUpdatedAt":updated_at,
        "ttlMs":ttl,"pollIntervalMs":1000,
        "statusMessage":job["text"],"_meta":{"irippybox/jobId":job["id"]}
    });
    if !creating && status == "working" {
        task["_meta"]["irippybox/progress"] = json!({
            "durationMs":job["duration_ms"],
            "stdoutLines":job["stdout_lines"],"stderrLines":job["stderr_lines"],
            "stdoutPreview":job["stdout"],"stderrPreview":job["stderr"]
        });
    }
    if !creating && status == "completed" {
        // An unsuccessful command is a tool error, not a JSON-RPC failure.
        let checks = &job["receipt"]["checks"];
        let verdict = checks["verdict"].as_str();
        let failed =
            job["status"] != "completed" || matches!(verdict, Some("failed" | "incomplete"));
        if let Some(verdict) = verdict {
            let summary = format!(
                "{} · verification {verdict} ({} passed, {} failed, {} skipped, {} missing)",
                job["text"].as_str().unwrap_or_default(),
                checks["passed"],
                checks["failed"],
                checks["skipped"],
                checks["missing"]
            );
            task["statusMessage"] = json!(summary);
            job["text"] = json!(summary);
        }
        let mut nested = tool_response(Value::Null, job, Protocol::Modern, Shape::Fields);
        nested["result"]["isError"] = json!(failed);
        task["result"] = nested["result"].take();
    }
    let mut reply = Protocol::Modern.response(id, task, false);
    if creating {
        reply["result"]["resultType"] = json!("task");
    }
    reply
}
