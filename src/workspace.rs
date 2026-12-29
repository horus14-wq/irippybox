//! Local handoffs and explicit, short-lived grants between live daemons.
use crate::events::{self, nonce, now};
use crate::{jobs::Jobs, recipes, session};
use anyhow::{Context, Result, bail, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::collections::{HashMap, VecDeque};
use std::fs::{File, OpenOptions};
use std::io::{Read, Write};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::PathBuf;
use std::sync::{Mutex, atomic::AtomicBool};

#[derive(Clone, Default, Serialize, Deserialize)]
struct Notes {
    handoff: Option<Value>,
    progress: VecDeque<Value>,
}

fn unavailable() -> anyhow::Error {
    session::refuse("reference_unavailable", "reference unavailable")
}

struct Grant {
    reader: String,
    pid: i32,
    instance: String,
    expires: u64,
    job: u64,
    run: String,
}

/// Per-stdio connection. An opaque run ID prevents a replacement daemon's
/// job with the same numeric ID from satisfying an old watch.
#[derive(Default)]
pub struct Watches {
    pending: HashMap<String, u64>,
    delivered: VecDeque<String>,
}

impl Watches {
    pub fn deliver(&mut self, name: &str, req: &Value, reply: &mut Value) {
        if req["op"] == "result"
            && let Some(watch) = req["watch"].as_bool()
            && let Some(run) = reply["run_id"].as_str().map(str::to_owned)
        {
            let id = reply["id"].as_u64().unwrap_or_default();
            if !watch {
                self.pending.remove(&run);
            } else if !self.delivered.contains(&run) {
                if self.pending.len() >= 128 && !self.pending.contains_key(&run) {
                    reply["ok"] = json!(false);
                    reply["text"] = json!("Too many completion watches");
                    return;
                }
                self.pending.insert(run.clone(), id);
            }
            reply["watching"] = json!(self.pending.contains_key(&run));
        }
        if self.pending.is_empty() {
            return;
        }
        let snapshot;
        let rows = if let Some(rows) = reply["jobs"].as_array() {
            rows
        } else {
            let Ok(value) = session::call(name, &json!({"op":"jobs"})) else {
                return;
            };
            snapshot = value;
            let Some(rows) = snapshot["jobs"].as_array() else {
                return;
            };
            rows
        };
        let mut notices = Vec::new();
        let mut text = reply["text"].as_str().unwrap_or_default().to_owned();
        self.pending.retain(|run, id| {
            if notices.len() == 8 {
                return true;
            }
            let status = rows
                .iter()
                .find(|row| row["run_id"] == *run && row["id"] == *id)
                .and_then(|row| row["status"].as_str())
                .unwrap_or("unavailable");
            if status == "running" {
                return true;
            }
            self.delivered.push_back(run.clone());
            if self.delivered.len() > 128 {
                self.delivered.pop_front();
            }
            text.push_str(&format!("\n[Private completion: job {id} {status}]"));
            notices.push(json!({"id":id,"eventId":run,"status":status}));
            false
        });
        if !notices.is_empty() {
            if let Some(run) = reply["run_id"].as_str()
                && req["watch"].is_boolean()
            {
                reply["watching"] = json!(self.pending.contains_key(run));
            }
            reply["completions"] = json!(notices);
            reply["text"] = json!(text);
        }
    }
}

#[derive(Default)]
struct Sharing {
    grants: HashMap<String, Grant>,
    audit: VecDeque<Value>,
}

impl Sharing {
    fn record(&mut self, what: &str, reader: &str, id: u64) {
        if self.audit.len() >= 128 {
            self.audit.pop_front();
        }
        self.audit
            .push_back(json!({"time":now(),"action":what,"reader":reader,"id":id}));
    }
}

pub struct Workspace {
    name: String,
    instance: String,
    notes: Mutex<Notes>,
    path: Option<PathBuf>,
    sharing: Mutex<Sharing>,
    checks: Mutex<HashMap<String, u64>>,
}

fn text<'a>(req: &'a Value, key: &str) -> Result<&'a str> {
    let value = req[key].as_str().context("expected text")?;
    ensure!(
        !value.trim().is_empty() && value.len() <= 2048 && !value.contains('\0'),
        "invalid {key}"
    );
    Ok(value)
}

fn load_notes(path: &PathBuf) -> Result<Notes> {
    let f = match OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(path)
    {
        Ok(f) => f,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(Notes::default()),
        Err(err) => return Err(err.into()),
    };
    let meta = f.metadata()?;
    // SAFETY: geteuid has no preconditions.
    ensure!(
        meta.is_file()
            && meta.uid() == unsafe { libc::geteuid() }
            && meta.nlink() == 1
            && meta.mode() & 0o077 == 0
            && meta.len() <= 256 * 1024,
        "invalid session notes"
    );
    Ok(serde_json::from_reader(f.take(256 * 1024))?)
}

impl Workspace {
    pub fn new(name: &str) -> Result<Self> {
        let key = format!(
            "{:x}",
            Sha256::digest(std::env::current_dir()?.as_os_str().as_encoded_bytes())
        );
        let scoped = crate::profile::storage_name(name);
        let path = crate::jobs::storage_root()?
            .map(|root| root.join(format!("notes-{key}-{scoped}.json")));
        let notes = path
            .as_ref()
            .map(load_notes)
            .transpose()?
            .unwrap_or_default();
        Ok(Self {
            name: name.into(),
            instance: nonce()?,
            path,
            notes: Mutex::new(notes),
            sharing: Mutex::default(),
            checks: Mutex::default(),
        })
    }

    /// The instance value tells this daemon from a later one with the same
    /// name and pid. It is not a secret: every local client of this user may
    /// read it, and a grant is also bound to the reader's kernel-reported pid.
    pub fn identity(&self) -> Value {
        json!({"ok":true,"instance":self.instance,"pid":std::process::id(),"name":self.name})
    }

    /// The start of the current handoff, to recognize a session in a list.
    pub fn handoff_line(&self) -> Option<String> {
        let notes = self.notes.lock().unwrap();
        let summary = notes.handoff.as_ref()?["summary"].as_str()?;
        let line = summary.trim().lines().next()?;
        let mut short: String = line.chars().take(80).collect();
        if short.len() < summary.trim().len() {
            short.push('…');
        }
        Some(short)
    }

    fn note(&self, req: &Value, jobs: &Jobs) -> Result<Value> {
        let mut notes = self.notes.lock().unwrap();
        let mut updated = notes.clone();
        let kind = if req["op"] == "progress" {
            if updated.progress.len() >= 24 {
                updated.progress.pop_front();
            }
            updated.progress.push_back(
                json!({"time":now(),"message":text(req,"message")?,"job":req["job"].as_u64()}),
            );
            "progress"
        } else {
            let mut item = json!({"version":1,"time":now(),"summary":text(req,"summary")?,"session":self.name,
                "source_revision":recipes::revision(), "last_progress":notes.progress.back()});
            if !req["next_action"].is_null() {
                item["next_action"] = json!(text(req, "next_action")?);
            }
            for key in ["decisions", "evidence", "open_questions"] {
                if !req[key].is_null() {
                    let list = req[key].as_array().context("expected list of references")?;
                    ensure!(
                        list.len() <= 32
                            && list
                                .iter()
                                .all(|v| v.as_str().is_some_and(|s| s.len() <= 512)),
                        "invalid {key}"
                    );
                    item[key] = req[key].clone();
                }
            }
            let rows = jobs.snapshot();
            let mut refs = Vec::new();
            for entry in item["evidence"]
                .as_array()
                .into_iter()
                .flatten()
                .filter_map(Value::as_str)
            {
                let Some(id) = entry
                    .strip_prefix("job:")
                    .and_then(|s| s.parse::<u64>().ok())
                else {
                    continue;
                };
                let run = rows
                    .iter()
                    .find(|row| row["id"] == id)
                    .map(|row| &row["run_id"]);
                refs.push(json!({"id":id, "run_id":run}));
            }
            item["references"] = json!(refs);
            updated.handoff = Some(item);
            "handoff"
        };
        let data = serde_json::to_vec(&updated)?;
        ensure!(data.len() <= 256 * 1024, "session notes too large");
        if let Some(path) = &self.path {
            let dir = path.parent().context("missing directory")?;
            let mut file = tempfile::NamedTempFile::new_in(dir)?;
            file.write_all(&data)?;
            file.as_file().sync_all()?;
            file.persist(path)?;
            File::open(dir)?.sync_all()?;
        }
        *notes = updated;
        events::publish("artifact.created", json!({"kind":kind}));
        Ok(json!({"ok":true,"text":format!("Recorded {kind}"),"persistent":self.path.is_some()}))
    }

    fn resume(&self, jobs: &Jobs) -> Value {
        let _ = jobs.handle(&json!({"op":"jobs"}));
        let rows = jobs.snapshot();
        let notes = self.notes.lock().unwrap().clone();
        let plural = if rows.len() == 1 { "" } else { "s" };
        let mut lines = vec![format!(
            "Session {} · {} job{plural}",
            self.name,
            rows.len()
        )];
        let mut warnings = Vec::new();
        if let Some(item) = &notes.handoff {
            if item["source_revision"].is_string()
                && item["source_revision"] != json!(recipes::revision())
            {
                warnings.push("Source revision changed or unavailable".to_owned());
            }
            for (i, reference) in item["references"]
                .as_array()
                .into_iter()
                .flatten()
                .enumerate()
            {
                let id = &reference["id"];
                let current = jobs.handle(&json!({"op":"result","id":id,"action":"receipt"}));
                if current["ok"] != true || current["run_id"] != reference["run_id"] {
                    warnings.push(format!("Job {id} evidence missing or expired"));
                    continue;
                }
                if current["status"] == "interrupted" {
                    warnings.push(format!("Job {id} was interrupted"));
                }
                let recipe = &current["receipt"]["inputs"]["recipe"];
                if recipe.is_null() {
                    continue;
                }
                if i >= 8 || recipe["input_fingerprint"].is_null() {
                    warnings.push(format!("Job {id} inputs unverified"));
                } else {
                    let check = recipes::verification(
                        &json!({"name":recipe["name"],"digest":recipe["digest"],"describe":true}),
                    );
                    if !check.is_ok_and(|spec| {
                        spec["recipe"]["input_fingerprint"] == recipe["input_fingerprint"]
                    }) {
                        warnings.push(format!("Job {id} inputs changed or unavailable"));
                    }
                }
            }
            lines.extend(warnings.iter().cloned());
            lines.push(format!(
                "Handoff: {}",
                item["summary"].as_str().unwrap_or_default()
            ));
            if let Some(next) = item["next_action"].as_str() {
                lines.push(format!("Next: {next}"));
            }
            for (key, label) in [
                ("open_questions", "Question"),
                ("decisions", "Decision"),
                ("evidence", "Evidence"),
            ] {
                for value in item[key].as_array().into_iter().flatten().take(4) {
                    lines.push(format!("{label}: {}", value.as_str().unwrap_or_default()));
                }
            }
        }
        for note in notes.progress.iter().rev().take(3) {
            lines.push(format!(
                "Progress: {}",
                note["message"].as_str().unwrap_or_default()
            ));
        }
        for row in rows.iter().rev().take(12) {
            let duration = match row["duration_ms"].as_u64() {
                Some(ms) => format!("{ms} ms"),
                None => "duration unknown".to_owned(),
            };
            lines.push(format!(
                "Job {}: {} ({duration})",
                row["id"],
                row["status"].as_str().unwrap_or_default()
            ));
        }
        json!({"ok":true,"text":lines.join("\n"),"session":self.name,"progress":notes.progress,
               "handoff":notes.handoff,"warnings":warnings,"jobs":rows,"persistent":self.path.is_some()})
    }

    fn share(&self, req: &Value, jobs: &Jobs) -> Result<Value> {
        let reader = text(req, "to")?;
        ensure!(reader != self.name, "choose another session");
        let identity = session::call(reader, &json!({"op":"identity"}))?;
        let pid = i32::try_from(identity["pid"].as_i64().context("missing reader pid")?)?;
        let ttl = req
            .get("ttl")
            .map_or(Some(600), Value::as_u64)
            .context("ttl must be 1 to 86400 seconds")?;
        ensure!((1..=86400).contains(&ttl), "ttl must be 1 to 86400 seconds");
        let status = jobs.handle(&json!({"op":"result","id":req["id"]}));
        if status["ok"] != true {
            return Ok(status);
        }
        let job = status["id"].as_u64().context("missing job ID")?;
        ensure!(status["status"] != "running", "choose a completed job");
        let reference = format!("{}/{}", self.name, nonce()?);
        let expires = now() + ttl * 1000;
        let mut state = self.sharing.lock().unwrap();
        state.grants.retain(|_, g| g.expires > now());
        ensure!(state.grants.len() < 128, "too many active grants");
        state.grants.insert(
            reference.clone(),
            Grant {
                reader: reader.into(),
                pid,
                instance: text(&identity, "instance")?.into(),
                expires,
                job,
                run: text(&status, "run_id")?.into(),
            },
        );
        state.record("granted", reader, job);
        Ok(json!({"ok":true,"text":reference,"reference":reference,"expires_at":expires}))
    }

    pub fn shared_receipt(&self, req: &Value, pid: i32, jobs: &Jobs) -> Result<Value> {
        let mut state = self.sharing.lock().unwrap();
        let grant = state
            .grants
            .get(text(req, "reference")?)
            .ok_or_else(unavailable)?;
        ensure!(
            grant.pid == pid && grant.expires > now() && req["instance"] == grant.instance,
            unavailable()
        );
        let id = grant.job;
        let reader = grant.reader.clone();
        let row = jobs.handle(&json!({"op":"result","id":id,"action":"receipt"}));
        ensure!(
            row["ok"] == true && row["receipt"]["run_id"] == grant.run,
            unavailable()
        );
        // Only allow explicitly selected fields. Never export argv, environment or log text.
        let r = &row["receipt"];
        let public = json!({"version":r["version"],"run_id":r["run_id"],"status":row["status"],"returncode":row["returncode"],
            "duration_ms":row["duration_ms"],"stdout_sha256":r["evidence"]["stdout"]["sha256"],
            "stderr_sha256":r["evidence"]["stderr"]["sha256"],"verdict":r["checks"]["verdict"],
            "capture_complete":r["evidence"]["stdout"]["capture_complete"]==true && r["evidence"]["stderr"]["capture_complete"]==true});
        state.record("read", &reader, id);
        Ok(json!({"ok":true,"text":public.to_string(),"receipt":public}))
    }

    pub fn handle(
        &self,
        req: &Value,
        jobs: &Jobs,
        abandoned: Option<&AtomicBool>,
    ) -> Result<Value> {
        match req["op"].as_str() {
            Some("verify") => {
                let mut spec = recipes::verification(req)?;
                if req["describe"] == true {
                    spec["text"] = json!(serde_json::to_string_pretty(&spec)?);
                    return Ok(spec);
                }
                if spec["joinable"] != true || req["task"] == true || req["notify"] == true {
                    recipes::prepare(&mut spec)?;
                    return Ok(jobs.handle_cell(&spec, abandoned));
                }
                let key = format!(
                    "{}:{}",
                    text(&spec["recipe"], "name")?,
                    text(&spec["recipe"], "input_fingerprint")?
                );
                let mut checks = self.checks.lock().unwrap();
                if req["fresh"] != true
                    && let Some(id) = checks.get(&key)
                {
                    let mut existing =
                        jobs.handle(&json!({"op":"result","action":"receipt","id":id}));
                    let pending = existing["status"] == "running";
                    if existing["ok"] == true
                        && (pending
                            || (spec["reusable"] == true
                                && existing["status"] == "completed"
                                && existing["receipt"]["checks"]["verdict"] == "passed"))
                    {
                        existing["reused"] = json!(!pending);
                        existing["joined"] = json!(pending);
                        existing["text"] = json!(format!(
                            "{} job {id}",
                            if pending {
                                "Joined running"
                            } else {
                                "Reused passing"
                            }
                        ));
                        return Ok(existing);
                    }
                }
                recipes::prepare(&mut spec)?;
                let reply = jobs.handle_cell(&spec, abandoned);
                if let Some(id) = reply["id"].as_u64().filter(|_| reply["ok"] == true) {
                    if checks.len() >= 128 {
                        let snapshot = jobs.snapshot();
                        checks.retain(|_, id| snapshot.iter().any(|r| r["id"] == *id));
                    }
                    if checks.len() < 128 {
                        checks.insert(key, id);
                    }
                }
                Ok(reply)
            }
            Some("run") if req.get("recipe").is_some() => bail!("use verify for recipe metadata"),
            Some(
                "run" | "result" | "jobs" | "cancel" | "task_get" | "task_cancel" | "task_release",
            ) => Ok(jobs.handle_cell(req, abandoned)),
            Some("progress" | "handoff") => self.note(req, jobs),
            Some("resume") => Ok(self.resume(jobs)),
            Some("share") => self.share(req, jobs),
            Some("open") => {
                let reference = text(req, "reference")?;
                let (owner, _) = reference
                    .split_once('/')
                    .context("expected owner/reference")?;
                session::call(
                    owner,
                    &json!({"op":"shared_receipt","reference":reference,"instance":self.instance}),
                )
            }
            Some("revoke") => {
                let mut state = self.sharing.lock().unwrap();
                let grant = state
                    .grants
                    .remove(text(req, "reference")?)
                    .ok_or_else(unavailable)?;
                state.record("revoked", &grant.reader, grant.job);
                Ok(json!({"ok":true,"text":"Revoked"}))
            }
            Some("audit") => {
                let state = self.sharing.lock().unwrap();
                Ok(
                    json!({"ok":true,"text":serde_json::to_string_pretty(&state.audit)?,"audit":state.audit}),
                )
            }
            _ => bail!("unknown operation"),
        }
    }
}
