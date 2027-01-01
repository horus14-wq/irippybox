use std::io;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::atomic::Ordering;
use std::thread;
use std::time::{Duration, Instant};

use serde_json::Value;

use crate::{Error, Reply, Result, Session};

// Match the CLI's input cap and supervisor's frame limit.
const MAX_FRAME: usize = 8 * 1024 * 1024;

pub(crate) fn deadline(timeout: Duration) -> Result<Instant> {
    Instant::now()
        .checked_add(timeout)
        .ok_or(Error::InvalidInput("timeout exceeds the supported range"))
}

pub(crate) fn remaining(end: Instant) -> Result<Duration> {
    end.checked_duration_since(Instant::now())
        .filter(|time| !time.is_zero())
        .ok_or(Error::Timeout)
}

// One local socket pair lets us service stdin and stdout without blocking on
// either direction or leaving reader threads behind when the deadline expires.
#[cfg(unix)]
mod wire {
    use std::io::{self, Read, Write};
    use std::net::Shutdown;
    use std::os::fd::OwnedFd;
    use std::os::unix::net::UnixStream;
    use std::process::{Command, Stdio};

    pub struct Wire(UnixStream);

    impl Wire {
        pub fn connect(command: &mut Command, input: bool) -> io::Result<Self> {
            let (client, peer) = UnixStream::pair()?;
            client.set_nonblocking(true)?;
            if input {
                command.stdin(Stdio::from(OwnedFd::from(peer.try_clone()?)));
            }
            command.stdout(Stdio::from(OwnedFd::from(peer)));
            Ok(Self(client))
        }

        pub fn write(&mut self, input: &[u8]) -> io::Result<usize> {
            self.0.write(input)
        }

        pub fn finish(&mut self) -> io::Result<()> {
            self.0.shutdown(Shutdown::Write)
        }

        pub fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
            self.0.read(buffer)
        }
    }
}

// Windows gives programs no sockets as stdin and stdout, and its pipes always
// block. A pipe tells how much it holds, so only the input needs a thread. That
// thread ends with the CLI, which holds the only other end.
#[cfg(windows)]
mod wire {
    use std::ffi::c_void;
    use std::io::{self, PipeReader, PipeWriter, Read, Write};
    use std::os::windows::io::{AsRawHandle, RawHandle};
    use std::process::Command;
    use std::ptr::{null, null_mut};
    use std::thread;

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn PeekNamedPipe(
            pipe: RawHandle,
            buffer: *mut c_void,
            size: u32,
            read: *mut u32,
            available: *mut u32,
            left: *const u32,
        ) -> i32;
    }

    pub struct Wire {
        input: Option<PipeWriter>,
        output: PipeReader,
    }

    impl Wire {
        pub fn connect(command: &mut Command, input: bool) -> io::Result<Self> {
            let (output, stdout) = io::pipe()?;
            command.stdout(stdout);
            let input = if input {
                let (stdin, input) = io::pipe()?;
                command.stdin(stdin);
                Some(input)
            } else {
                None
            };
            Ok(Self { input, output })
        }

        pub fn write(&mut self, input: &[u8]) -> io::Result<usize> {
            if let Some(mut pipe) = self.input.take() {
                let input = input.to_vec();
                // The reply shows whether the CLI had enough of the input.
                thread::Builder::new().spawn(move || pipe.write_all(&input))?;
            }
            Ok(input.len())
        }

        pub fn finish(&mut self) -> io::Result<()> {
            self.input = None;
            Ok(())
        }

        pub fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
            let mut available = 0;
            // SAFETY: The handle is open, and only the count is written.
            let known = unsafe {
                PeekNamedPipe(
                    self.output.as_raw_handle(),
                    null_mut(),
                    0,
                    null_mut(),
                    &mut available,
                    null(),
                )
            };
            if known == 0 {
                let error = io::Error::last_os_error();
                return match error.kind() {
                    // The other end is closed and nothing is left.
                    io::ErrorKind::BrokenPipe => Ok(0),
                    _ => Err(error),
                };
            }
            if available == 0 {
                return Err(io::ErrorKind::WouldBlock.into());
            }
            self.output.read(buffer)
        }
    }
}

fn exchange(
    child: &mut Child,
    mut wire: wire::Wire,
    mut input: &[u8],
    end: Instant,
) -> Result<(ExitStatus, Vec<u8>)> {
    let mut output = Vec::new();
    let mut buffer = [0; 16 * 1024];
    let mut eof = false;
    let mut sent = false;
    loop {
        remaining(end)?;
        let status = child.try_wait()?;
        let mut progress = false;
        if !input.is_empty() {
            match wire.write(input) {
                Ok(0) => return Err(io::Error::from(io::ErrorKind::WriteZero).into()),
                Ok(n) => {
                    input = &input[n..];
                    progress = true;
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => {}
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(e.into()),
            }
        }
        if input.is_empty() && !sent {
            wire.finish()?;
            sent = true;
        }
        if !eof {
            match wire.read(&mut buffer) {
                Ok(0) => eof = true,
                Ok(n) => {
                    if output.len() + n > MAX_FRAME {
                        return Err(Error::InvalidReply);
                    }
                    output.extend_from_slice(&buffer[..n]);
                    progress = true;
                }
                Err(e) if e.kind() == io::ErrorKind::WouldBlock => {}
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(e.into()),
            }
        }
        // Drain queued bytes after exit without waiting for any unrelated
        // process that inherited a wrapper's stdout to close the descriptor.
        if let Some(status) = status {
            if !progress {
                return Ok((status, output));
            }
            continue;
        }
        if !progress {
            thread::sleep(remaining(end)?.min(Duration::from_millis(2)));
        }
    }
}

impl Session {
    pub(crate) fn invoke(
        &self,
        command: &str,
        args: &[&str],
        input: Option<&str>,
        end: Instant,
    ) -> Result<Reply> {
        if input.is_some_and(|text| text.len() >= MAX_FRAME) {
            return Err(Error::InvalidInput("CLI input must be smaller than 8 MiB"));
        }
        let mut cli = Command::new(&self.binary);
        cli.current_dir(&self.cwd)
            .arg(format!("--session={}", self.name))
            .args(["--json", command])
            .args(args)
            .stdin(Stdio::null())
            .stderr(Stdio::null());
        let wire = wire::Wire::connect(&mut cli, input.is_some())?;
        remaining(end)?;
        let mut child = cli.spawn()?;
        // The command holds the CLI's ends, which would keep the wire open.
        drop(cli);
        self.used.store(true, Ordering::Relaxed);
        let (status, output) = match exchange(&mut child, wire, input.unwrap_or("").as_bytes(), end)
        {
            Ok(reply) => reply,
            Err(error) => {
                // Only abandon this CLI call. Never interrupt the whole session.
                let _ = child.kill();
                let _ = child.wait();
                return Err(error);
            }
        };
        let raw: Value = serde_json::from_slice(&output).map_err(|_| Error::InvalidReply)?;
        if !raw.is_object()
            || (command == "route"
                && raw
                    .to_string()
                    .as_bytes()
                    .windows(64)
                    .any(|part| part.iter().all(u8::is_ascii_hexdigit)))
        {
            return Err(Error::InvalidReply);
        }
        let reply: Reply = serde_json::from_value(raw).map_err(|_| Error::InvalidReply)?;
        if !status.success() && (status.code() != Some(1) || reply.ok) {
            return Err(Error::InvalidReply);
        }
        if !reply.ok {
            if reply.error_code.as_deref() == Some("run_changed") {
                return Err(Error::RunChanged);
            }
            return Err(Error::Rejected(Box::new(reply)));
        }
        Ok(reply)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::path::PathBuf;

    struct Fixture(PathBuf);

    impl Fixture {
        fn new() -> Result<Self> {
            let path = std::env::temp_dir().join(Session::new()?.name());
            let script = r#"#!/bin/sh
case "$3:$4" in
    exec:--lang)
        test "$#" = 6 && test "$5" = typescript && test "$6" = - || exit 2
        printf '{"ok":true,"text":"%s"}\n' "$(( $(wc -c) ))"
        exit
        ;;
    inspect:--lang|interrupt:--lang|reset:--lang|doctor:--lang|doctor:--languages)
        printf '{"ok":true,"text":"%s %s %s %s %s"}\n' "$3" "$4" "$5" "$6" "$7"
        exit
        ;;
    result:8|receipt:8|cancel:8|share:8)
        for last do :; done
        test "$last" = "--run-id=original" || exit 2
        printf '{"ok":true,"text":"","id":8,"run_id":"original","status":"completed","receipt":{"job_id":8,"run_id":"original"},"reference":"ref"}\n'
        exit
        ;;
    result:9)
        if test "$#" = 4; then
            printf '{"ok":true,"text":"","id":9,"run_id":"original","run_id_guard":true,"status":"running","max_wait_ms":5000}\n'
            exit
        fi
        test "$5" = "--wait-ms" && test "$7" = "--run-id=original" || exit 2
        printf '{"ok":false,"text":"gone","error_code":"run_changed"}\n'
        exit 1
        ;;
    result:10)
        test "$#" = 4 || exit 2
        printf '{"ok":true,"text":"","id":10,"run_id":"original","run_id_guard":true,"status":"running"}\n'
        exit
        ;;
    cancel:10)
        test "$5" = "--run-id=original" || exit 2
        printf '{"ok":true,"text":"","id":10}\n'
        exit
        ;;
esac
case "$3" in
    exec)
        test "$4" = "-" || exit 2
        test "$#" = 4 || exit 2
        count=$(($(wc -c)))
        printf '{"ok":true,"text":"%s"}\n' "$count"
        ;;
    bg)
        if test "$5" = "guarded"; then
            printf '{"ok":true,"text":"","id":8,"run_id":"original","run_id_guard":true,"status":"running"}\n'
            exit
        fi
        if test "$5" = "reuse"; then
            printf '{"ok":true,"text":"","id":3,"run_id":"original","status":"running"}\n'
            exit
        fi
        printf '{"ok":false,"text":"busy","retry_after_ms":300}\n'
        exit 1
        ;;
    result)
        if test "$4" = 1; then exec sleep 8; fi
        if test "$4" = 6 || test "$4" = 7; then
            test "$#" = 4 || exit 2
            extra=""
            if test "$4" = 7; then extra=',"max_wait_ms":"invalid"'; fi
            printf '{"ok":true,"text":"","id":%s,"run_id":"one","status":"running"%s}\n' "$4" "$extra"
            exit
        fi
        if test "$4" -ge 3; then
            if test "$#" = 4; then
                printf '{"ok":true,"text":"","id":%s,"run_id":"one","status":"running","max_wait_ms":9000}\n' "$4"
                exit
            fi
            test "$5" = "--wait-ms" && test "$6" -ge 1 || exit 2
            if test "$4" = 3; then test "$6" = 5000 || exit 2; fi
            if test "$4" = 4; then test "$6" -le 1000 || exit 2; fi
            run=one
            if test "$4" = 5; then run=two; fi
            printf '{"ok":true,"text":"","id":%s,"run_id":"%s","status":"completed","returncode":0}\n' "$4" "$run"
            exit
        fi
        printf '{"ok":true,"text":"","status":"completed","id":99,"run_id":"other"}\n'
        ;;
    route)
        test "$#" = 5 || exit 2
        grant=$(cat)
        printf '{"ok":true,"text":"ok","unexpected":["%s"]}\n' "$grant"
        ;;
    jobs) printf '{}\n' ;;
    doctor) printf '{"ok":true,"text":"no"}\n'; exit 1 ;;
    *) printf 'not JSON\n' ;;
esac
"#;
            // Windows starts no shell scripts. A batch file passes its
            // arguments on to the shell that comes with Git.
            if cfg!(windows) {
                let path = path.with_extension("cmd");
                fs::write(path.with_extension("sh"), script)?;
                fs::write(&path, "@sh \"%~dpn0.sh\" %*\r\n")?;
                return Ok(Self(path));
            }
            // Only the writer owns a writable descriptor. A parallel test's
            // child cannot inherit it across fork and cause ETXTBSY on exec.
            let status = Command::new("/bin/sh")
                .args([
                    "-c",
                    r#"set -C; umask 077; printf '%s' "$1" > "$2" && chmod 700 "$2""#,
                    "fixture",
                    script,
                ])
                .arg(&path)
                .status()?;
            assert!(status.success());
            Ok(Self(path))
        }

        fn session(&self) -> Result<Session> {
            Session::builder().name("named").binary(&self.0).build()
        }
    }

    impl Drop for Fixture {
        fn drop(&mut self) {
            let _ = fs::remove_file(&self.0);
            if cfg!(windows) {
                let _ = fs::remove_file(self.0.with_extension("sh"));
            }
        }
    }

    #[test]
    fn selecting_a_language_scopes_each_operation() -> Result<()> {
        use crate::Language;
        let fixture = Fixture::new()?;
        let session = fixture.session()?;
        let kernel = session.kernel(Language::TypeScript);
        assert_eq!(kernel.execute("const x: number = 7")?, "19");
        assert_eq!(
            kernel.inspect(Some("-x"))?.text,
            "inspect --lang typescript -- -x"
        );
        assert_eq!(
            kernel.interrupt()?.text.trim(),
            "interrupt --lang typescript"
        );
        assert_eq!(kernel.reset()?.text.trim(), "reset --lang typescript");
        assert_eq!(
            session.kernel(Language::Rust).doctor()?.text.trim(),
            "doctor --lang rust"
        );
        assert_eq!(session.languages()?.text.trim(), "doctor --languages");
        assert_eq!(session.execute("21 * 2")?, "6");
        Ok(())
    }

    #[test]
    fn sends_large_input_over_stdin_and_decodes_rejections() -> Result<()> {
        let fixture = Fixture::new()?;
        let session = fixture.session()?;
        assert_eq!(session.execute(&"x".repeat(500_000))?, "500000");
        let Err(Error::Rejected(reply)) = session.start("ignored") else {
            panic!("expected a structured refusal");
        };
        assert_eq!(reply.retry_after_ms, Some(300));
        assert_eq!(reply.text, "busy");
        Ok(())
    }

    #[test]
    fn rejects_malformed_json_misidentified_jobs_and_grant_echoes() -> Result<()> {
        let fixture = Fixture::new()?;
        let session = fixture.session()?;
        let grant = "ab".repeat(32);
        assert!(matches!(
            session.route("label", &grant),
            Err(Error::InvalidReply)
        ));
        assert!(matches!(
            session.route(&grant, &grant),
            Err(Error::InvalidInput(_))
        ));
        assert!(matches!(session.inspect(None), Err(Error::InvalidReply)));
        assert!(matches!(session.jobs(), Err(Error::InvalidReply)));
        assert!(matches!(session.doctor(), Err(Error::InvalidReply)));
        assert!(matches!(session.job(2)?.result(), Err(Error::InvalidReply)));
        Ok(())
    }

    #[test]
    fn wait_bounds_a_stalled_status_call() -> Result<()> {
        let fixture = Fixture::new()?;
        let session = fixture.session()?;
        let job = session.job(1)?;
        assert!(matches!(
            job.wait(Duration::from_millis(100)),
            Err(Error::Timeout)
        ));
        assert_eq!(session.execute("after")?, "5");
        Ok(())
    }

    #[test]
    fn waits_use_advertised_cap_and_reject_reassigned_ids() -> Result<()> {
        let fixture = Fixture::new()?;
        let session = fixture.session()?;
        let long = Duration::from_secs(30);
        let short = Duration::from_secs(2);
        assert!(matches!(session.job(0), Err(Error::InvalidInput(_))));
        assert_eq!(session.job(3)?.wait(long)?.returncode, Some(0));
        assert_eq!(session.job(4)?.wait(short)?.returncode, Some(0));
        let limited = Session::builder()
            .name("limited")
            .binary(&fixture.0)
            .timeout(short)
            .build()?;
        assert_eq!(limited.job(4)?.wait(long)?.returncode, Some(0));
        assert!(matches!(session.job(5)?.wait(long), Err(Error::RunChanged)));
        let launched = session.start("reuse")?;
        assert!(matches!(launched.wait(long), Err(Error::RunChanged)));
        assert!(matches!(launched.cancel(), Err(Error::RunChanged)));
        assert!(matches!(
            launched.share("reader", long),
            Err(Error::RunChanged)
        ));
        Ok(())
    }

    #[test]
    fn guards_reach_all_operations_and_are_shared_by_cloned_handles() -> Result<()> {
        let fixture = Fixture::new()?;
        let session = fixture.session()?;
        let long = Duration::from_secs(30);
        let job = session.start("guarded")?;
        assert_eq!(job.run_id(), Some("original"));
        job.result()?;
        job.stderr().tail(2)?;
        job.grep("test")?;
        job.lines(1, 2)?;
        job.read(0, 2)?;
        job.wait(long)?;
        let mut receipt = job.receipt()?;
        assert_eq!(session.job_from(&receipt)?.run_id(), Some("original"));
        receipt.receipt.as_mut().unwrap()["run_id"] = Value::from("other");
        assert!(matches!(session.job_from(&receipt), Err(Error::RunChanged)));
        receipt.run_id = Some("a".repeat(64));
        assert!(matches!(
            session.job_from(&receipt),
            Err(Error::InvalidReply)
        ));
        job.cancel()?;
        assert_eq!(job.share("reader", long)?, "ref");
        let attached = session.job(9)?;
        let clone = attached.stderr();
        assert_eq!(clone.run_id(), None);
        assert!(matches!(attached.wait(long), Err(Error::RunChanged)));
        assert_eq!(clone.run_id(), Some("original"));
        let saved = session.job_for_run(10, "original")?;
        assert_eq!(saved.run_id(), Some("original"));
        saved.cancel()?;
        let stale = session.job_for_run(10, "other")?;
        assert!(matches!(stale.cancel(), Err(Error::RunChanged)));
        assert!(matches!(
            session.job_for_run(10, &"a".repeat(64)),
            Err(Error::InvalidInput(_))
        ));
        Ok(())
    }

    #[test]
    fn old_or_malformed_advertisements_get_plain_queries() -> Result<()> {
        let fixture = Fixture::new()?;
        let session = fixture.session()?;
        for id in [6, 7] {
            assert!(matches!(
                session.job(id)?.wait(Duration::from_millis(180)),
                Err(Error::Timeout)
            ));
        }
        Ok(())
    }
}
