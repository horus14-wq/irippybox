//! The same bounded supervisor feed backs both polling and stdio subscriptions.
use super::{Dispatch, Protocol, error_response, tasks::timestamp, write_value};
use anyhow::Result;
use serde_json::{Value, json};
use std::io::Stdout;
use std::sync::{Arc, Mutex, mpsc};
use std::thread;
use std::time::{Duration, Instant};

const TYPES: [(&str, &str); 6] = [
    (
        "file.changed",
        "A regular workspace file changed between samples. Supply a relative path.",
    ),
    ("session.reset", "The Python interpreter was reset."),
    ("session.started", "The session supervisor started."),
    (
        "job.started",
        "A shell job started in the selected session.",
    ),
    (
        "job.finished",
        "A shell job reached a terminal state in the selected session.",
    ),
    (
        "artifact.created",
        "An artifact became available in the selected session.",
    ),
];
const SUBSCRIPTION: &str = "io.modelcontextprotocol/subscriptionId";

type Output = Arc<Mutex<Stdout>>;

#[derive(Default)]
pub(super) struct Streams {
    // Dropping the sender interrupts the wait immediately. Each subscription
    // holds at most one bounded page and never buffers unsent history.
    active: Vec<(Value, mpsc::Sender<()>, thread::JoinHandle<()>)>,
}

impl Streams {
    pub(super) fn cancel(&mut self, id: &Value) {
        self.active
            .retain(|(key, _, thread)| key != id && !thread.is_finished());
    }

    pub(super) fn handle(
        &mut self,
        id: Value,
        method: &str,
        params: &Value,
        session: &str,
        dispatch: &Arc<Dispatch>,
        output: &Output,
    ) -> Result<()> {
        if method == "events/list" {
            let events: Vec<_> = TYPES.iter().map(|(name,description)| {
                let mut schema = if *name == "file.changed" {json!({"type":"object","properties":{"path":{"type":"string","minLength":1,"maxLength":1024}},"required":["path"],"additionalProperties":false})}
                    else {json!({"type":"object","properties":if name.starts_with("job.") {json!({"id":{"type":"integer","minimum":1}})} else {json!({})},"additionalProperties":false})};
                schema["properties"]["session"] = json!({"type":"string","description":"The session to watch. The current one if omitted."});
                json!({"name":name,"description":description,"delivery":["poll","push"],
                    "inputSchema":schema,"payloadSchema":{"type":"object"}})
            }).collect();
            return write_value(
                output,
                &Protocol::Modern.response(id, json!({"events":events}), true),
            );
        }
        if !TYPES.iter().any(|(name, _)| params["name"] == *name) {
            return write_value(
                output,
                &error_response(id, -32023, "Unknown event type", None),
            );
        }
        let job_filter = params["name"]
            .as_str()
            .is_some_and(|name| name.starts_with("job."));
        let file_filter = params["name"] == "file.changed";
        if (file_filter
            && !params["arguments"]["path"].as_str().is_some_and(|s| {
                !s.is_empty()
                    && s.len() <= 1024
                    && !s.contains('\0')
                    && s.split('/').all(|part| !matches!(part, "" | "." | ".."))
            }))
            || params.get("arguments").is_some_and(|v| {
                v.as_object().is_none_or(|m| {
                    m.iter().any(|(key, value)| {
                        if file_filter {
                            key != "path"
                        } else {
                            !job_filter || key != "id" || value.as_u64().is_none_or(|id| id == 0)
                        }
                    })
                })
            })
            || !(params["cursor"].is_null() || params["cursor"].is_string())
            || params.get("maxAgeMs").is_some_and(|v| v.as_u64().is_none())
            || ["heartbeatMs", "maxEvents"].iter().any(|k| {
                params
                    .get(*k)
                    .is_some_and(|v| v.as_u64().is_none_or(|n| n == 0))
            })
        {
            return write_value(
                output,
                &error_response(id, -32602, "Invalid event subscription", None),
            );
        }
        let mut query = json!({
            "op":"events","session":session,"name":params["name"],"cursor":params["cursor"],"arguments":params["arguments"],
            "maxEvents":params["maxEvents"].as_u64().unwrap_or(100).min(100)
        });
        if let Some(age) = params.get("maxAgeMs") {
            query["maxAgeMs"] = age.clone();
        }
        if method == "events/poll" {
            let reply = match poll(&**dispatch, &query) {
                Ok(mut page) => {
                    page.as_object_mut().unwrap().remove("startCursor");
                    Protocol::Modern.response(id, page, false)
                }
                Err(message) => error_response(id, -32603, "Event feed unavailable", Some(message)),
            };
            return write_value(output, &reply);
        }
        self.active.retain(|(_, _, thread)| !thread.is_finished());
        if self.active.iter().any(|(key, ..)| *key == id) {
            return write_value(
                output,
                &error_response(id, -32600, "Duplicate stream ID", None),
            );
        }
        if self.active.len() >= 16 {
            return write_value(
                output,
                &error_response(id, -32025, "Event stream limit reached", None),
            );
        }
        let interval = params["heartbeatMs"]
            .as_u64()
            .unwrap_or(30_000)
            .clamp(500, 60_000);
        let (stop, stopped) = mpsc::channel();
        let stream = Stream {
            id: id.clone(),
            stopped,
            interval: Duration::from_millis(interval),
            output: Arc::clone(output),
            dispatch: Arc::clone(dispatch),
        };
        let thread = thread::spawn(move || {
            let _ = stream.run(query);
        });
        self.active.push((id, stop, thread));
        Ok(())
    }
}

fn poll(dispatch: &Dispatch, query: &Value) -> Result<Value, String> {
    let mut page = dispatch(query.clone(), None);
    if page["ok"] != true {
        return Err(page["text"].as_str().unwrap_or("No feed").to_owned());
    }
    let events = page["events"].as_array_mut().ok_or("Missing events")?;
    for event in events {
        event["name"] = query["name"].clone();
        let time = event["timestamp"]
            .as_u64()
            .and_then(timestamp)
            .ok_or("Invalid event time")?;
        event["timestamp"] = json!(time);
    }
    let fields = page.as_object_mut().unwrap();
    fields.remove("ok");
    fields.remove("text");
    fields.insert("nextPollMs".to_owned(), json!(1000));
    Ok(page)
}

struct Stream {
    id: Value,
    stopped: mpsc::Receiver<()>,
    interval: Duration,
    output: Output,
    dispatch: Arc<Dispatch>,
}

impl Stream {
    fn notify(&self, kind: &str, mut params: Value) -> Result<()> {
        anyhow::ensure!(
            matches!(self.stopped.try_recv(), Err(mpsc::TryRecvError::Empty)),
            "cancelled"
        );
        params["_meta"][SUBSCRIPTION] = self.id.clone();
        write_value(
            &self.output,
            &json!({
                "jsonrpc":"2.0","method":format!("notifications/events/{kind}"),"params":params
            }),
        )
    }

    fn run(&self, mut query: Value) -> Result<()> {
        let mut first = true;
        let mut last = Instant::now();
        loop {
            let mut page = match poll(&*self.dispatch, &query) {
                Ok(page) => page,
                Err(message) => {
                    self.notify("error", json!({"error":{"code":-32603,"message":message}}))?;
                    let result = json!({"_meta":{(SUBSCRIPTION):self.id}});
                    return write_value(
                        &self.output,
                        &Protocol::Modern.response(self.id.clone(), result, false),
                    );
                }
            };
            if first || page["truncated"] == true {
                // Never acknowledge a cursor beyond an event we have yet to deliver.
                let start = if page["events"].as_array().unwrap().is_empty() {
                    &page["cursor"]
                } else {
                    page.get("startCursor").unwrap_or(&query["cursor"])
                };
                self.notify("active", json!({
                    "cursor":start,"truncated":page["truncated"],"heartbeatMs":self.interval.as_millis()
                }))?;
                first = false;
                last = Instant::now();
            }
            for event in page["events"].as_array_mut().unwrap() {
                self.notify("event", event.take())?;
                last = Instant::now();
            }
            query["cursor"] = page["cursor"].take();
            if last.elapsed() >= self.interval {
                self.notify("heartbeat", json!({"cursor":query["cursor"]}))?;
                last = Instant::now();
            }
            let delay = if page["hasMore"] == true {
                Duration::ZERO
            } else {
                self.interval
                    .saturating_sub(last.elapsed())
                    .min(Duration::from_millis(500))
            };
            if !matches!(
                self.stopped.recv_timeout(delay),
                Err(mpsc::RecvTimeoutError::Timeout)
            ) {
                return Ok(());
            }
        }
    }
}
