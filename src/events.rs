//! A bounded, per-daemon event history. Reading never consumes job notices.
use anyhow::{Result, ensure};
use serde_json::{Value, json};
use std::collections::{HashMap, VecDeque};
use std::ffi::CString;
use std::fs::File;
use std::io::Read;
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::MetadataExt;
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

static HISTORY: OnceLock<Mutex<History>> = OnceLock::new();
const CAPACITY: usize = 1024;

pub fn nonce() -> Result<String> {
    let mut bytes = [0; 16];
    std::fs::File::open("/dev/urandom")?.read_exact(&mut bytes)?;
    Ok(format!("{:032x}", u128::from_ne_bytes(bytes)))
}

pub fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

#[derive(Default)]
struct History {
    epoch: String,
    latest: u64,
    rows: VecDeque<Value>,
    paths: HashMap<String, (Option<FileStamp>, u64)>,
}

#[derive(PartialEq, Eq)]
struct FileStamp(u64, u64, u64, i64, i64, i64, i64);

fn stamp(path: &str) -> Result<Option<FileStamp>> {
    ensure!(
        !path.is_empty() && path.len() <= 1024,
        "expected relative file path"
    );
    let mut dir = File::open(".")?;
    let mut parts = path.split('/').peekable();
    while let Some(part) = parts.next() {
        ensure!(
            !matches!(part, "" | "." | ".."),
            "expected a relative workspace path"
        );
        let component = CString::new(part)?;
        let last = parts.peek().is_none();
        let flags = libc::O_CLOEXEC
            | libc::O_NOFOLLOW
            | libc::O_PATH
            | if last { 0 } else { libc::O_DIRECTORY };
        // SAFETY: anchor the lookup to the live descriptor. O_PATH reads no
        // file content and never blocks opening a FIFO.
        let fd = unsafe { libc::openat(dir.as_raw_fd(), component.as_ptr(), flags) };
        if fd < 0 {
            let error = std::io::Error::last_os_error();
            if last && error.kind() == std::io::ErrorKind::NotFound {
                return Ok(None);
            }
            return Err(error.into());
        }
        // SAFETY: openat returned a new owned descriptor.
        dir = unsafe { File::from_raw_fd(fd) };
    }
    let m = dir.metadata()?;
    ensure!(m.is_file(), "watch a regular workspace file");
    Ok(Some(FileStamp(
        m.dev(),
        m.ino(),
        m.size(),
        m.mtime(),
        m.mtime_nsec(),
        m.ctime(),
        m.ctime_nsec(),
    )))
}

pub fn init() -> Result<()> {
    HISTORY
        .get_or_init(|| Mutex::new(History::default()))
        .lock()
        .unwrap()
        .epoch = nonce()?;
    publish("session.started", json!({}));
    Ok(())
}

pub fn publish(name: &str, data: Value) {
    if let Some(history) = HISTORY.get() {
        history.lock().unwrap().append(name, data);
    }
}

pub fn poll(req: &Value) -> Result<Value> {
    let history = HISTORY.get().expect("daemon initialized");
    if req["name"] != "file.changed" {
        return history.lock().unwrap().page(req);
    }
    let path = req["arguments"]["path"]
        .as_str()
        .ok_or_else(|| anyhow::anyhow!("missing watched path"))?;
    let current = stamp(path)?;
    let mut history = history.lock().unwrap();
    let mut gap = false;
    if let Some((previous, _)) = history.paths.get(path) {
        if *previous != current {
            let change = if previous.is_none() {
                "created"
            } else if current.is_none() {
                "deleted"
            } else {
                "modified"
            };
            history.append("file.changed", json!({"path":path,"change":change}));
        }
    } else {
        gap = !req["cursor"].is_null();
        if history.paths.len() >= 128
            && let Some(old) = history
                .paths
                .iter()
                .min_by_key(|(_, (_, time))| time)
                .map(|(k, _)| k.clone())
        {
            history.paths.remove(&old);
        }
    }
    history.paths.insert(path.into(), (current, now()));
    let mut page = history.page(req)?;
    if gap {
        page["truncated"] = json!(true);
    }
    Ok(page)
}

impl History {
    fn cursor(&self, seq: u64) -> String {
        format!("{}.{}", self.epoch, seq)
    }

    fn append(&mut self, name: &str, data: Value) {
        self.latest += 1;
        let cursor = self.cursor(self.latest);
        if self.rows.len() == CAPACITY {
            self.rows.pop_front();
        }
        self.rows.push_back(
            json!({"eventId":cursor,"cursor":cursor,"name":name,"timestamp":now(),"data":data}),
        );
    }

    fn page(&self, req: &Value) -> Result<Value> {
        let limit = req["maxEvents"].as_u64().unwrap_or(100);
        ensure!((1..=100).contains(&limit), "maxEvents must be 1 to 100");
        let oldest = self.latest - self.rows.len() as u64;
        let mut gap = false;
        let mut start = if req["cursor"].is_null() {
            self.latest
        } else {
            let parsed = req["cursor"]
                .as_str()
                .and_then(|s| s.split_once('.'))
                .filter(|(epoch, _)| *epoch == self.epoch)
                .and_then(|(_, n)| n.parse::<u64>().ok())
                .filter(|n| *n <= self.latest);
            gap = parsed.is_none_or(|n| n < oldest);
            parsed.unwrap_or(oldest).max(oldest)
        };
        let cutoff = now().saturating_sub(req["maxAgeMs"].as_u64().unwrap_or(u64::MAX));
        let mut events = Vec::new();
        let mut last = start;
        let mut more = false;
        for row in self.rows.iter().skip((start - oldest) as usize) {
            if (req["name"].is_null() || row["name"] == req["name"])
                && (req["arguments"]["path"].is_null()
                    || row["data"]["path"] == req["arguments"]["path"])
                && (req["arguments"]["id"].is_null() || row["data"]["id"] == req["arguments"]["id"])
            {
                if row["timestamp"].as_u64().unwrap_or_default() < cutoff {
                    gap = true;
                    last += 1;
                    if events.is_empty() {
                        start = last;
                    }
                    continue;
                }
                if events.len() == limit as usize {
                    more = true;
                    break;
                }
                events.push(row);
            }
            last += 1;
        }
        Ok(
            json!({"ok":true,"text":"","events":events,"hasMore":more,"truncated":gap,
            "startCursor":self.cursor(start),"cursor":self.cursor(last)}),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cursor_pages_filtered_events_and_reports_restart_and_eviction() {
        let mut history = History {
            epoch: "fresh".into(),
            ..History::default()
        };
        for id in 0..CAPACITY + 3 {
            history.append(if id % 2 == 0 { "a" } else { "b" }, json!({"id":id}));
        }
        for cursor in ["fresh.1", "old.100", "bad"] {
            let mut req = json!({"name":"a","cursor":cursor,"maxEvents":1});
            let first = history.page(&req).unwrap();
            assert_eq!(first["events"][0]["data"]["id"], 4);
            assert_eq!(first["truncated"], true);
            assert_eq!(first["hasMore"], true);
            req["cursor"] = first["cursor"].clone();
            let next = history.page(&req).unwrap();
            assert_eq!(next["truncated"], false);
            assert_eq!(next["events"][0]["data"]["id"], 6);
        }
        assert_eq!(history.page(&json!({})).unwrap()["events"], json!([]));
        history.rows[0]["timestamp"] = json!(0);
        let page = history
            .page(&json!({"cursor":"fresh.3","maxAgeMs":60000}))
            .unwrap();
        assert_eq!(page["truncated"], true);
        assert_eq!(page["startCursor"], "fresh.4");
        assert_eq!(page["events"][0]["data"]["id"], 4);
    }
}
