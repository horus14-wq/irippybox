//! Real CLI tests. Set IRIPPYBOX_BIN to the matching executable.

use std::fs;
use std::path::PathBuf;
use std::time::Duration;

use irippybox_sdk::{
    Error, Handoff, Language, Result, Session, SessionBuilder, Status, VerifyOptions,
};

const WAIT: Duration = Duration::from_secs(10);

struct Workspace(PathBuf);

impl Workspace {
    fn new() -> Result<Self> {
        let dir = std::env::temp_dir().join(Session::new()?.name());
        fs::create_dir(&dir)?;
        Ok(Self(dir))
    }

    fn session(&self) -> SessionBuilder {
        Session::builder().cwd(&self.0)
    }
}

impl Drop for Workspace {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

#[test]
fn go_uses_a_compiled_worker_when_available() -> Result<()> {
    let dir = Workspace::new()?;
    let session = dir.session().build()?;
    let go = session.kernel(Language::Go);
    let report = match go.doctor() {
        Err(Error::Rejected(reply)) if reply.languages.contains_key("go") => return Ok(()),
        result => result?,
    };
    assert!(report.languages["go"].ixgo.is_some());
    assert_eq!(go.execute("x := 21; x * 2")?, "42");
    assert_eq!(go.inspect(Some("x"))?.text, "21");
    Ok(())
}

#[test]
fn language_handles_share_only_the_selected_kernel() -> Result<()> {
    let dir = Workspace::new()?;
    let session = dir.session().build()?;
    let js = session.kernel(Language::JavaScript);
    let report = match js.doctor() {
        Err(Error::Rejected(reply))
            if reply.text.contains("Cannot find executable node")
                || reply.text.contains("too old") =>
        {
            return Ok(());
        }
        result => result?,
    };
    assert!(report.languages["javascript"].available);
    session.execute("x = 15")?;
    js.execute("const x = 21")?;
    assert_eq!(js.execute("x * 2")?, "42");
    assert_eq!(js.inspect(Some("x"))?.text, "21");
    session.kernel(Language::TypeScript).reset()?;
    assert_eq!(js.execute("typeof x")?, "'undefined'");
    assert_eq!(session.execute("x")?, "15");
    Ok(())
}

#[test]
fn private_drop_stops_the_session_while_named_clients_detach() -> Result<()> {
    let dir = Workspace::new()?;
    let owner = dir.session().build()?;
    let name = owner.name().to_owned();
    owner.execute("value = 21")?;
    {
        let peer = dir.session().name(&name).build()?;
        assert_eq!(peer.execute("value * 2")?, "42");
        peer.execute("value += 1")?;
    }
    assert_eq!(owner.execute("value")?, "22");
    assert!(owner.inspect(Some("value"))?.text.contains("22"));
    owner.reset()?;
    assert_eq!(owner.execute("'value' in globals()")?, "False");
    let watcher = dir.session().name(&name).build()?;
    assert!(watcher.sessions()?.text.contains(&name));
    drop(owner);
    // Accepted sockets may briefly remain in the session listing after stop.
    let Err(Error::Rejected(reply)) = watcher.inspect(None) else {
        panic!("dropped session should be unavailable");
    };
    assert!(reply.text.contains("no active session"));
    Ok(())
}

#[test]
fn stale_handles_cannot_read_share_or_cancel_a_recycled_job() -> Result<()> {
    let dir = Workspace::new()?;
    let session = dir.session().build()?;
    let reader = dir.session().build()?;
    reader.execute("pass")?;
    let previous = session.start("true")?;
    let saved = previous.wait(WAIT)?;
    dir.session().name(session.name()).build()?.stop()?;
    let current = session.start("exec sleep 30")?;
    assert_eq!(previous.id(), current.id());
    assert_ne!(previous.run_id(), current.run_id());
    let reconnected = session.job_for_run(previous.id(), previous.run_id().unwrap())?;
    for result in [
        reconnected.cancel(),
        session.job_from(&saved)?.cancel(),
        previous.result(),
        previous.stderr().tail(1),
        previous.receipt(),
        previous.wait(Duration::from_secs(1)),
        previous.cancel(),
    ] {
        assert!(matches!(result, Err(Error::RunChanged)));
    }
    assert!(matches!(
        previous.share(reader.name(), WAIT),
        Err(Error::RunChanged)
    ));
    assert_eq!(current.result()?.status, Some(Status::Running));
    current.cancel()?;
    assert_eq!(current.wait(WAIT)?.status, Some(Status::Cancelled));
    Ok(())
}

#[test]
fn handles_preserve_exit_codes_lines_bytes_and_capture_gaps() -> Result<()> {
    let dir = Workspace::new()?;
    let session = dir.session().build()?;
    let job = session.start("printf 'one\\ntwo\\n'; echo '--- FAIL' >&2; exit 7")?;
    let result = session.job(job.id())?.wait(WAIT)?;
    assert_eq!(result.status, Some(Status::Failed));
    assert_eq!(result.returncode, Some(7));
    assert_eq!(job.stderr().grep("--- FAIL")?.text, "--- FAIL");
    assert_eq!(job.lines(2, 2)?.lines[0].line, 2);
    assert_eq!(job.read(0, 3)?.data_base64.as_deref(), Some("b25l"));
    assert_eq!(job.receipt()?.run_id, result.run_id);
    assert!(matches!(job.cancel(), Err(Error::Rejected(_))));
    let large = session.start("head -c 1200000 /dev/zero | tr '\\0' 'x'; echo; echo end")?;
    assert_eq!(large.wait(WAIT)?.stdout_truncated, Some(true));
    let tail = large.tail(1)?;
    assert_eq!(tail.text, "end");
    assert_eq!(tail.selection_truncated, Some(false));
    assert_eq!(tail.stdout_truncated, Some(true));
    assert_eq!(large.lines(1, 2)?.selection_truncated, Some(true));
    Ok(())
}

#[test]
fn wait_deadline_leaves_the_job_running() -> Result<()> {
    let dir = Workspace::new()?;
    let session = dir.session().build()?;
    let job = session.start("exec sleep 30")?;
    assert!(matches!(
        job.wait(Duration::from_millis(80)),
        Err(Error::Timeout)
    ));
    assert_eq!(job.result()?.status, Some(Status::Running));
    job.cancel()?;
    assert_eq!(job.wait(WAIT)?.status, Some(Status::Cancelled));
    Ok(())
}

#[test]
fn verify_reuse_share_and_reconnect_with_original_evidence() -> Result<()> {
    let dir = Workspace::new()?;
    let recipes = dir.0.join(".irippybox/recipes");
    fs::create_dir_all(&recipes)?;
    fs::write(dir.0.join("data.json"), "[]")?;
    fs::write(
        recipes.join("-smoke.json"),
        r#"{"builtin":"json","inputs":["data.json"],"reusable":true}"#,
    )?;
    let owner = dir.session().name("checks").stop_on_drop().build()?;
    owner.describe("-smoke")?;
    let first = owner.verify("-smoke")?;
    let job = owner.job_from(&first)?;
    assert_eq!(job.wait(WAIT)?.returncode, Some(0));
    let again = owner.verify_with(
        "-smoke",
        VerifyOptions {
            wait: true,
            fresh: false,
        },
    )?;
    assert_eq!(again.fields["reused"], true);
    assert_eq!(again.receipt.unwrap()["checks"]["verdict"], "passed");
    let reader = dir.session().build()?;
    reader.execute("pass")?;
    let reference = job.share(reader.name(), Duration::from_secs(60))?;
    let compact = reader.open_result(&reference)?.receipt.unwrap();
    assert_eq!(compact["run_id"], first.run_id.unwrap());
    assert!(compact.get("evidence").is_none());
    owner.revoke(&reference)?;
    assert!(matches!(
        reader.open_result(&reference),
        Err(Error::Rejected(_))
    ));
    let evidence = format!("job:{}", job.id());
    owner.handoff(
        "Reviewed JSON",
        Handoff {
            evidence: &[&evidence],
            ..Handoff::default()
        },
    )?;
    let state = dir.session().name(owner.name()).build()?.resume()?;
    assert_eq!(state.fields["handoff"]["evidence"][0], evidence);
    assert_eq!(state.fields["warnings"].as_array().unwrap().len(), 0);
    Ok(())
}
