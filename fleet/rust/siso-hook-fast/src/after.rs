//! After a shell command: verification-state.mjs and pending-stop.mjs `mark`, when neither has anything to write.
use crate::session::{safe_id, state_root};
use crate::{env, guards, line::{has_word, Line}, verdict::Verdict};
use serde_json::Value;
use Verdict::{Silent, Unknown};

/// The words isVerificationCommand looks for.
const VERIFIES: &[&str] = &["test", "tests", "unittest", "pytest", "vitest", "jest", "mocha", "ava", "rspec", "bats", "tox", "nox", "phpunit",
    "build", "lint", "oxlint", "eslint", "biome", "ruff", "flake8", "pylint", "mypy", "pyright", "typecheck", "tsc", "tsgo", "doctor",
    "verify", "smoke", "check", "clippy", "vet", "validate", "py_compile", "compileall", "shellcheck", "actionlint", "sh"];

pub fn verification(line: &Line) -> Verdict {
    if VERIFIES.iter().any(|w| has_word(line.raw, w)) {
        return Unknown("verification-state: a check ran");
    }
    let changes = |c: &Vec<String>| match c[0].as_str() {
        "mkdir" | "touch" | "npm" => true,
        "sed" => c[1..].iter().any(|a| a.starts_with('-') && !matches!(a.as_str(), "-n" | "-e" | "-E" | "-r")),
        _ => !guards::is_leaf(c),
    };
    if line.writes || line.cmds.iter().any(changes) { Unknown("verification-state: this may change files") } else { Silent }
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
