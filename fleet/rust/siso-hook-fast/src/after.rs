//! After a shell command: verification-state.mjs and pending-stop.mjs `mark`, when neither has anything to write.
use crate::session::{safe_id, state_root};
use crate::{env, guards, line::{has_word, Line}, verdict::Verdict};
use serde_json::Value;
use Verdict::{Silent, Unknown};

/// Programs that `guards::is_leaf` accepts as safe for walls, yet `verification-state.mjs` must inspect because they
/// can either verify code (test/lint/typecheck/build/scripts) or mutate files. Everything else in `LEAF` is a pure
/// read-only inspection tool (`ls`, `cat`, `git status`/`grep`, `rg`, `head`, `tail`, ...) that never triggers
/// `isVerificationCommand` or `isMutationCommand` (which inspect executables/subcommands rather than arbitrary arguments).
pub fn verification(line: &Line) -> Verdict {
    let changes_or_verifies = |c: &Vec<String>| match c[0].as_str() {
        "mkdir" | "touch" | "npm" | "pnpm" | "yarn" | "node" | "python3" | "python"
        | "cargo" | "rustc" | "go" | "make" | "pytest" | "ruff" | "mypy" | "eslint"
        | "oxlint" | "vitest" | "jest" | "actionlint" | "shellcheck" | "gitleaks" => true,
        "sed" => c[1..].iter().any(|a| a.starts_with('-') && !matches!(a.as_str(), "-n" | "-e" | "-E" | "-r")),
        _ => !guards::is_leaf(c),
    };
    if line.writes || line.cmds.iter().any(changes_or_verifies) {
        Unknown("verification-state: may verify or change files")
    } else {
        Silent
    }
}

pub fn pending(payload: &Value, command: &str) -> Verdict {
    if env("SISO_PENDING_STOP").as_deref() == Some("off") {
        return Silent;
    }
    let background = !matches!(payload["tool_input"].get("run_in_background"), None | Some(Value::Null | Value::Bool(false)));
    if background || has_word(command, "gh") || command.contains("pending-stop") {
        return Unknown("pending-stop: work that may stay open");
    }
    let id = match payload.get("session_id") {
        None | Some(Value::Null) => return Silent,
        Some(Value::String(s)) => s,
        Some(_) => return Unknown("pending-stop: an odd session"),
    };
    match state_root() {
        Some(root) if !root.join("pending").join(format!("{}.json", safe_id(id))).exists() => Silent,
        _ => Unknown("pending-stop: work is open"),
    }
}
