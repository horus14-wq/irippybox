//! Install the same agent instructions distributed in the Linux archive.

use super::{lock_directory, read_config, target, unchanged, write_config};
use crate::ClientTarget;
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};

const SKILL: &str = include_str!("../../skills/irippybox/SKILL.md");
const MARKER: &str = "\n<!-- irippybox managed skill sha256=";

fn skill_path(client: &str, path: Option<&Path>) -> Result<PathBuf> {
    if let Some(path) = path {
        ensure!(
            path.file_name().is_some_and(|name| name == "SKILL.md"),
            "use --path ending in SKILL.md for an agent skill"
        );
        return Ok(std::path::absolute(path)?);
    }
    let home = || std::env::home_dir().context("cannot locate the home directory");
    let directory = match client {
        "codex" => home()?.join(".agents"),
        "claude" => match std::env::var_os("CLAUDE_CONFIG_DIR").filter(|p| !p.is_empty()) {
            Some(directory) => std::path::absolute(directory)?,
            None => home()?.join(".claude"),
        },
        "json" | "claude-desktop" => bail!("specify a skill file with --path for this client"),
        _ => target(client, None)?
            .parent()
            .context("missing agent directory")?
            .to_owned(),
    };
    Ok(directory.join("skills/irippybox/SKILL.md"))
}

// Put the receipt last so the YAML front matter stays at the start. It lets a
// later version distinguish an intact older installation from a local edit.
fn managed(body: &str) -> String {
    format!("{body}{MARKER}{:x} -->\n", Sha256::digest(body.as_bytes()))
}

fn is_managed(text: &str) -> bool {
    text.rsplit_once(MARKER)
        .is_some_and(|(body, _)| managed(body) == text)
}

pub(crate) fn configure(target: ClientTarget, remove: bool) -> Result<Value> {
    let Some(client) = target.client.as_deref() else {
        return Ok(json!({"ok":true, "text":SKILL, "changed":false, "applied":false}));
    };
    let path = skill_path(client, target.path.as_deref())?;
    let before = read_config(&path).context("cannot read the agent skill")?;
    if let Some(file) = &before {
        ensure!(
            is_managed(&file.text),
            "the existing skill was edited or installed separately, leaving it unchanged"
        );
    }
    let desired = (!remove).then(|| managed(SKILL));
    let changed = before.as_ref().map(|file| &file.text) != desired.as_ref();
    let applied = changed && target.apply;
    if applied {
        if let Some(text) = &desired {
            write_config(&path, before.as_ref(), text)?;
        } else {
            let parent = path.parent().context("missing skill directory")?;
            let locked = lock_directory(parent)?;
            ensure!(
                unchanged(before.as_ref(), read_config(&path)?.as_ref()),
                "skill changed while preparing removal"
            );
            std::fs::remove_file(&path)?;
            locked.sync_all()?;
        }
    }
    let action = match (changed, applied, remove) {
        (false, _, true) => "No installed skill at",
        (false, _, false) => "Skill already current at",
        (true, false, true) => "Would remove the skill at",
        (true, false, false) => "Would install the skill at",
        (true, true, true) => "Removed the skill at",
        (true, true, false) => "Installed the skill at",
    };
    Ok(json!({
        "ok": true, "client": client, "path": path.to_string_lossy(),
        "text": format!("{action} {}", path.display()), "changed": changed, "applied": applied
    }))
}
