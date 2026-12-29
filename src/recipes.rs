use anyhow::{Context, Result, bail, ensure};
use serde::Deserialize;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::ffi::CString;
use std::fs::File;
use std::io::{ErrorKind, Read};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::MetadataExt;

const MAX_RECIPE_BYTES: u64 = 256 * 1024;

fn checked_name(name: &str) -> Result<()> {
    if name.is_empty()
        || !name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || c == b'_' || c == b'-')
    {
        bail!("recipe name must contain only ASCII letters, digits, underscores or hyphens");
    }
    Ok(())
}

fn open_at(parent: &File, name: &str, directory: bool) -> Result<File> {
    let name = CString::new(name)?;
    let flags = libc::O_RDONLY
        | libc::O_CLOEXEC
        | libc::O_NOFOLLOW
        | libc::O_NONBLOCK
        | if directory { libc::O_DIRECTORY } else { 0 };
    // openat anchors each component to the already-open parent and rejects symlinks.
    let fd = unsafe { libc::openat(parent.as_raw_fd(), name.as_ptr(), flags) };
    if fd < 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    Ok(unsafe { File::from_raw_fd(fd) })
}

/// Only read ordinary loose refs under this workspace. No hooks, filters,
/// external worktrees or untrusted Git executables in the supervisor.
pub fn revision() -> Option<String> {
    fn read(dir: &File, name: &str) -> Option<String> {
        let f = open_at(dir, name, false).ok()?;
        let metadata = f.metadata().ok()?;
        if !metadata.is_file() || metadata.len() > 1024 {
            return None;
        }
        let mut value = String::new();
        f.take(1025).read_to_string(&mut value).ok()?;
        Some(value.trim().to_owned())
    }
    let mut dir = open_at(&File::open(".").ok()?, ".git", true).ok()?;
    let head = read(&dir, "HEAD")?;
    let hash = if let Some(target) = head.strip_prefix("ref: refs/heads/") {
        dir = open_at(&dir, "refs", true).ok()?;
        dir = open_at(&dir, "heads", true).ok()?;
        let mut parts = target.split('/').peekable();
        while let Some(part) = parts.peek() {
            if matches!(*part, "" | "." | "..") {
                return None;
            }
            let part = parts.next()?;
            if parts.peek().is_none() {
                return read(&dir, part).filter(|s| is_revision(s));
            }
            dir = open_at(&dir, part, true).ok()?;
        }
        return None;
    } else {
        head
    };
    is_revision(&hash).then_some(hash)
}

fn is_revision(hash: &str) -> bool {
    matches!(hash.len(), 40 | 64) && hash.bytes().all(|b| b.is_ascii_hexdigit())
}

fn execution(name: &str, source: &str, args: &[String]) -> Result<Value> {
    let path = format!(".irippybox/recipes/{name}.py");
    // JSON strings are valid Python string literals; decode the JSON args at runtime
    // so every argument remains data regardless of its contents.
    let source_literal = serde_json::to_string(source)?;
    let path_literal = serde_json::to_string(&path)?;
    let args_json_literal = serde_json::to_string(&serde_json::to_string(args)?)?;
    let code = format!(
        "exec(compile({source_literal}, {path_literal}, 'exec'), dict(globals(), __file__={path_literal}, __name__='__main__', args=__import__('json').loads({args_json_literal})))"
    );
    // The wrapper contains the entire recipe and its arguments. Only the
    // actual recipe frame should display source in Python tracebacks.
    Ok(json!({"op":"execute", "code":code, "recipe_wrapper":true}))
}

fn source(name: &str, extension: &str) -> Result<Vec<u8>> {
    checked_name(name)?;
    let cwd = File::open(".").context("open current directory")?;
    let config = open_at(&cwd, ".irippybox", true).context("open .irippybox directory")?;
    let recipes = open_at(&config, "recipes", true).context("open recipes directory")?;
    let file = open_at(&recipes, &format!("{name}.{extension}"), false).context("open recipe")?;
    let metadata = file.metadata().context("inspect recipe")?;
    if !metadata.is_file() {
        bail!("recipe must be a regular file");
    }
    if metadata.len() > MAX_RECIPE_BYTES {
        bail!("recipe exceeds 256 KiB");
    }
    let mut bytes = Vec::new();
    file.take(MAX_RECIPE_BYTES + 1)
        .read_to_end(&mut bytes)
        .context("read recipe")?;
    if bytes.len() as u64 > MAX_RECIPE_BYTES {
        bail!("recipe exceeds 256 KiB");
    }
    Ok(bytes)
}

/// Some editors start a file with a byte order mark, which no parser expects.
fn without_mark(bytes: &[u8]) -> &[u8] {
    bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes)
}

pub fn load(name: &str, args: &[String]) -> Result<Value> {
    let bytes = source(name, "py")?;
    let source = std::str::from_utf8(without_mark(&bytes)).context("recipe is not UTF-8")?;
    execution(name, source, args)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Check {
    #[serde(default)]
    command: Value,
    #[serde(default)]
    builtin: Option<String>,
    #[serde(default)]
    expected_checks: Vec<String>,
    #[serde(default)]
    inputs: Vec<String>,
    #[serde(default)]
    reusable: bool,
}

// Only explicitly declared, ordinary files are eligible. Missing, oversized,
// changing or indirect inputs always force a fresh run.
fn fingerprint(
    check: &Check,
    recipe_digest: &str,
    mut snapshots: Option<&mut Vec<Vec<u8>>>,
) -> Option<String> {
    if check.inputs.is_empty() {
        return None;
    }
    let mut digest = Sha256::new();
    digest.update(recipe_digest);
    digest.update(crate::profile::scope().ok()?);
    let mut budget = 128 * 1024 * 1024_u64;
    let executable = if check.command.is_string() {
        "/bin/sh"
    } else {
        check.command[0].as_str()?
    };
    if !(executable.starts_with("/bin/") || executable.starts_with("/usr/bin/"))
        || executable.split('/').any(|p| p == "..")
    {
        return None;
    }
    for (index, path) in std::iter::once(executable)
        .chain(check.inputs.iter().map(String::as_str))
        .enumerate()
    {
        let mut file = if index == 0 {
            File::open(path).ok()?
        } else {
            let mut dir = File::open(".").ok()?;
            let mut parts = path.split('/').peekable();
            while let Some(part) = parts.next() {
                if matches!(part, "" | "." | "..") {
                    return None;
                }
                dir = open_at(&dir, part, parts.peek().is_some()).ok()?;
            }
            dir
        };
        let meta = file.metadata().ok()?;
        if !meta.is_file() || meta.len() > budget {
            return None;
        }
        digest.update((path.len() as u64).to_le_bytes());
        digest.update(path.as_bytes());
        digest.update(meta.mode().to_le_bytes());
        digest.update(meta.len().to_le_bytes());
        let n = if index > 0
            && let Some(files) = snapshots.as_mut()
        {
            let mut bytes = Vec::new();
            let n = file
                .by_ref()
                .take(budget.min(8 * 1024 * 1024) + 1)
                .read_to_end(&mut bytes)
                .ok()?;
            if n > 8 * 1024 * 1024 {
                return None;
            }
            digest.update(&bytes);
            files.push(bytes);
            n as u64
        } else {
            std::io::copy(&mut file.by_ref().take(budget + 1), &mut digest).ok()?
        };
        if n != meta.len() || file.metadata().ok()?.modified().ok()? != meta.modified().ok()? {
            return None;
        }
        budget -= n;
    }
    Some(format!("{:x}", digest.finalize()))
}

/// A verification recipe is data, never an implicit Python import.
pub fn verification(req: &Value) -> Result<Value> {
    let name = req["name"]
        .as_str()
        .context("verify requires a recipe name")?;
    let bytes = source(name, "json").map_err(|error| {
        if req["describe"] == true
            && error
                .downcast_ref::<std::io::Error>()
                .is_some_and(|cause| cause.kind() == ErrorKind::NotFound)
        {
            // source validates the name before it opens any paths.
            error.context(format!(
                "Create .irippybox/recipes/{name}.json in this workspace"
            ))
        } else {
            error
        }
    })?;
    let mut spec: Check =
        serde_json::from_slice(without_mark(&bytes)).context("invalid verification recipe")?;
    let digest = format!("{:x}", Sha256::digest(&bytes));
    if let Some(expected) = req.get("digest") {
        ensure!(expected == &digest, "recipe changed since review");
    }
    if let Some(builtin) = &spec.builtin {
        ensure!(
            builtin == "json"
                && spec.command.is_null()
                && spec.expected_checks.is_empty()
                && (1..=128).contains(&spec.inputs.len())
                && req["item"].is_null(),
            "builtin json requires 1..128 inputs, without command, expected_checks or item"
        );
        spec.command = json!(["/usr/bin/printf", "%s\\n"]);
        spec.expected_checks.clone_from(&spec.inputs);
    }
    let valid = |s: &str| !s.is_empty() && !s.contains('\0');
    ensure!(
        spec.command.as_str().is_some_and(valid)
            || spec.command.as_array().is_some_and(|args| !args.is_empty()
                && args[0].as_str().is_some_and(valid)
                && args
                    .iter()
                    .all(|v| v.as_str().is_some_and(|s| !s.contains('\0')))),
        "command must be a shell string or argv"
    );
    ensure!(
        spec.expected_checks.len() <= 128
            && spec
                .expected_checks
                .iter()
                .all(|s| valid(s) && s.len() <= 160 && !s.contains(['\n', '\r'])),
        "invalid expected checks"
    );
    ensure!(
        spec.inputs.len() <= 256 && spec.inputs.iter().all(|s| valid(s) && s.len() <= 1024),
        "invalid inputs"
    );
    if let Some(item) = req.get("item").filter(|v| !v.is_null()) {
        let item = item
            .as_str()
            .filter(|s| valid(s) && s.len() <= 4096)
            .context("invalid map input")?;
        let args = spec
            .command
            .as_array_mut()
            .context("map requires an argument vector")?;
        let mut substituted = false;
        for arg in args.iter_mut().skip(1) {
            if arg == "{item}" {
                *arg = json!(item);
                substituted = true;
            }
        }
        ensure!(substituted, "map requires a standalone {{item}} argument");
        spec.inputs.push(item.to_owned());
    } else if spec
        .command
        .as_array()
        .is_some_and(|args| args.iter().any(|a| a == "{item}"))
    {
        bail!("this recipe requires recipes.map");
    }
    let fingerprint = fingerprint(&spec, &digest, None);
    let joinable = spec.reusable && fingerprint.is_some() && !spec.expected_checks.is_empty();
    // Arbitrary programs can read clocks, the network and undeclared inputs.
    // Only a pure check of the captured bytes can reuse a terminal pass.
    let eligible = joinable && spec.builtin.is_some();
    let mut result = json!({"op":"run","background":true,"command":spec.command,"reusable":eligible,
        "builtin":spec.builtin,"joinable":joinable,
        "recipe":{"name":name,"digest":digest,"expected_checks":spec.expected_checks,"input_fingerprint":fingerprint,
                  "source_revision":revision(),"builtin":spec.builtin}});
    if req["task"] == true {
        result["task"] = json!(true);
    }
    if req["notify"] == true {
        result["notify"] = json!(true);
    }
    if req["describe"] == true {
        return Ok(
            json!({"ok":true,"text":name,"recipe":result["recipe"],"command":result["command"],
            "inputs":spec.inputs,"builtin":spec.builtin,"reusable":spec.reusable,"eligible":eligible,"joinable":joinable}),
        );
    }
    Ok(result)
}

/// Run the parser over precisely the bytes that identify this check. Send only
/// its observations through the ordinary job pipe for retention and receipts.
pub fn prepare(spec: &mut Value) -> Result<()> {
    if spec["builtin"] == "json" {
        let digest = spec["recipe"]["digest"]
            .as_str()
            .context("missing digest")?;
        let check = Check {
            inputs: serde_json::from_value(spec["recipe"]["expected_checks"].clone())?,
            command: spec["command"].clone(),
            builtin: None,
            expected_checks: vec![],
            reusable: false,
        };
        let mut files = Vec::new();
        let actual = fingerprint(&check, digest, Some(&mut files)).context(
            "json inputs must be readable regular workspace files up to 8 MiB each, 128 MiB total",
        )?;
        ensure!(
            spec["recipe"]["input_fingerprint"] == actual,
            "inputs changed during verification"
        );
        let args = spec["command"].as_array_mut().unwrap();
        for (name, bytes) in check.inputs.iter().zip(files) {
            let text = without_mark(&bytes);
            let valid = serde_json::from_slice::<&serde_json::value::RawValue>(text).is_ok();
            args.push(json!(format!(
                "{} {name}",
                if valid { "ok" } else { "fail" }
            )));
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rejects_paths_and_accepts_simple_names() {
        for name in ["", ".", "..", "../secret", "x/y", "x.py", "a\0b"] {
            assert!(checked_name(name).is_err(), "accepted {name:?}");
        }
        assert!(checked_name("test_1-build").is_ok());
    }

    #[test]
    fn wrapper_quotes_code_and_arguments_as_data() {
        let value = execution("demo", "print('hello')\n", &["x'); exploit() #".into()]).unwrap();
        assert_eq!(value["op"], "execute");
        let code = value["code"].as_str().unwrap();
        assert_eq!(value["recipe_wrapper"], true);
        assert!(code.contains("dict(globals(), __file__=\".irippybox/recipes/demo.py\""));
        assert!(code.contains("__name__='__main__'"));
        assert!(code.contains("__import__('json').loads("));
        assert!(code.contains("x'); exploit() #"));
    }
}
