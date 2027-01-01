//! Find and signal processes without ever hitting a reused process ID.
#[cfg(target_os = "linux")]
#[path = "process/linux.rs"]
mod system;
#[cfg(target_os = "macos")]
#[path = "process/macos.rs"]
mod system;
#[cfg(windows)]
#[path = "process/windows.rs"]
mod system;
#[cfg(unix)]
#[path = "process/unix.rs"]
mod unix;

#[cfg(unix)]
pub use system::{DEFERRED_INTERRUPT, ignores_interrupts};
pub use system::{
    Handle, Moment, Process, environment, executable, folder, image, look_up, program_name,
};
#[cfg(windows)]
pub use system::{
    exit_status, in_group, interpreter, kill_group, kill_session, lead_group, let_go, outcome,
    parent, remarks, restore_signals, shell, start, start_detached,
};
#[cfg(target_os = "macos")]
pub use system::{guard, stop_detached_evaluators};
#[cfg(unix)]
pub use unix::{
    exit_status, in_group, interpreter, kill_child_sessions, kill_group, kill_session, lead_group,
    let_go, outcome, parent, remarks, restore_signals, shell, start, start_detached,
};

#[cfg(test)]
use std::time::Duration;

pub type Pid = i32;

#[cfg(unix)]
#[test]
fn a_moment_separates_processes_of_the_same_tick() {
    let start = || {
        std::process::Command::new("sleep")
            .arg("30")
            .spawn()
            .unwrap()
    };
    for _ in 0..20 {
        let mut earlier = start();
        let moment = Moment::now();
        let mut later = start();
        let seen = [&earlier, &later].map(|child| look_up(child.id() as Pid).unwrap());
        for child in [&mut earlier, &mut later] {
            child.kill().unwrap();
            child.wait().unwrap();
        }
        assert!(!moment.is_before(&seen[0]));
        assert!(moment.is_before(&seen[1]));
    }
}

#[cfg(test)]
#[track_caller]
pub fn until(mut done: impl FnMut() -> bool) {
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    while !done() {
        assert!(
            std::time::Instant::now() < deadline,
            "this did not happen in time"
        );
        std::thread::sleep(Duration::from_millis(5));
    }
}

#[cfg(unix)]
#[test]
fn a_handle_refers_to_one_process() {
    use std::os::unix::process::CommandExt;
    let mut child = std::process::Command::new("sleep")
        .arg("30")
        .process_group(0)
        .spawn()
        .unwrap();
    let pid = child.id() as Pid;
    let found = in_group(pid);
    assert_eq!(found.len(), 1);
    assert!(!Moment::now().is_before(&found[0]));
    assert_eq!(exit_status(pid, false).unwrap(), None);
    let stale = Process {
        started: found[0].started + 1,
        ..found[0]
    };
    assert!(Handle::open(stale).is_none());
    let handle = Handle::open(found[0]).unwrap();
    assert!(!handle.wait(Some(Duration::ZERO)));
    handle.signal(libc::SIGTERM);
    assert!(handle.wait(Some(Duration::from_secs(5))));
    assert_eq!(exit_status(pid, true).unwrap(), Some(-libc::SIGTERM));
    assert!(in_group(pid).is_empty());
    child.wait().unwrap();
}

#[cfg(unix)]
#[test]
fn a_process_shows_its_program_folder_and_first_variables() {
    let own = std::process::id() as Pid;
    let here = std::env::current_dir().unwrap();
    let identity = crate::files::identity(&here);
    assert_eq!(folder(own), Some((here, identity)));
    let mut child = std::process::Command::new("sleep")
        .arg("30")
        .env("IRIPPYBOX_TEST_MARK", "seen")
        .spawn()
        .unwrap();
    let pid = child.id() as Pid;
    let mark = b"IRIPPYBOX_TEST_MARK=seen";
    // The child can still be on its way from this program to the other.
    until(|| program_name(pid) == "sleep");
    until(|| {
        environment(pid)
            .split(|byte| *byte == 0)
            .any(|entry| entry == mark)
    });
    child.kill().unwrap();
    child.wait().unwrap();
    assert!(program_name(pid).is_empty() && environment(pid).is_empty());
}
