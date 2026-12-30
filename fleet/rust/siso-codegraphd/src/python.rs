//! What only `tools/codegraph` (Python) can do: a few verbs, and the choice of repos. The launchers in `bin/` say where it is
//! in SISO_CODEGRAPH_PYTHON; each call runs it once, so it holds no memory between calls.

use std::process::{Command, Stdio};

use anyhow::{bail, Result};
use serde_json::{json, Value};

pub fn command() -> Option<String> {
    std::env::var("SISO_CODEGRAPH_PYTHON").ok().filter(|c| !c.is_empty())
}

pub fn tools(cwd: &Value, format: &Value) -> Vec<Value> {
    let whole = |default: u32| json!({"type": "integer", "default": default});
    let on = |default: bool| json!({"type": "boolean", "default": default});
    let text = json!({"type": "string"});
    let tools = json!([
        {"name": "codegraph_slice_batch", "description": "Up to 15 slices in one call, with a bytes-saved receipt. targets: anything codegraph_slice takes.",
         "inputSchema": {"type": "object", "required": ["targets"], "properties": {
            "targets": {"type": "array", "items": text, "maxItems": 15}, "context": whole(2),
            "with_callers": {"type": "integer", "default": 0, "description": "top N callers per slice (0 = none)"},
            "repo": text, "full": {"type": "boolean"}, "max_lines": whole(400), "cwd": cwd, "format": format}}},
        {"name": "codegraph_dupes", "description": "Duplicate and near-duplicate functions across repos. Look before writing a helper.",
         "inputSchema": {"type": "object", "properties": {
            "min_lines": whole(12), "cross_repo_only": on(false), "limit": whole(25), "include_tests": on(false), "format": format}}},
        {"name": "codegraph_dead", "description": "Unreferenced functions, classes and exports, checked against every repo.",
         "inputSchema": {"type": "object", "properties": {
            "repo": {"type": "string", "description": "only report this repo"}, "min_lines": whole(15), "top": whole(30), "format": format}}},
        {"name": "codegraph_salvage", "description": "Useful code that is not used any more: dead symbols and deleted files worth taking back.",
         "inputSchema": {"type": "object", "properties": {
            "repo": {"type": "string", "description": "only report this repo"}, "min_lines": whole(15), "top": whole(30),
            "include_git": on(true), "format": format}}},
        {"name": "codegraph_impact_tests", "description": "The tests to run for the files you changed, and the command that runs them.",
         "inputSchema": {"type": "object", "properties": {
            "repo": {"type": "string", "description": "target repo name (inferred from files if omitted)"},
            "base": {"type": "string", "default": "origin/main", "description": "git diff base ref when files is omitted"},
            "files": {"type": "array", "items": text, "description": "explicit changed file paths (relpath, repo:relpath, or abs path)"},
            "format": format}}}
    ]);
    tools.as_array().cloned().unwrap_or_default()
}

/// `{"min_lines": 5, "include_tests": true}` -> `--min-lines=5 --include-tests`; lists go last, as plain arguments.
pub fn arguments(verb: &str, args: &Value) -> Vec<String> {
    let (mut flags, mut plain) = (vec![verb.replace('_', "-")], Vec::new());
    for (key, value) in args.as_object().into_iter().flatten() {
        let flag = format!("--{}", key.replace('_', "-"));
        match value {
            _ if key == "format" => flags.extend((value == "json").then(|| "--json".to_string())),
            Value::Bool(on) if key == "include_git" => flags.extend((!on).then(|| "--no-git".to_string())),
            Value::Bool(on) => flags.extend(on.then_some(flag)),
            Value::Array(list) if key == "files" => {
                flags.extend(list.iter().filter_map(Value::as_str).map(|f| format!("--files={f}")));
            }
            Value::Array(list) => plain.extend(list.iter().filter_map(Value::as_str).map(str::to_string)),
            Value::String(text) => flags.push(format!("{flag}={text}")),
            Value::Number(n) => flags.push(format!("{flag}={n}")),
            _ => {}
        }
    }
    if !plain.is_empty() {
        flags.push("--".into());
        flags.extend(plain);
    }
    flags
}

pub fn run(verb: &str, args: &Value) -> Result<String> {
    let Some(command) = command() else { bail!("unknown tool: codegraph_{verb}") };
    // the command line refuses what it does not know; agents pass `cwd` to everything
    let mut args = args.clone();
    let tools = tools(&Value::Null, &Value::Null);
    if let (Some(given), Some(tool)) = (args.as_object_mut(), tools.iter().find(|t| t["name"] == format!("codegraph_{verb}"))) {
        given.retain(|key, _| tool["inputSchema"]["properties"].get(key).is_some());
    }
    let out = Command::new(command).args(arguments(verb, &args)).stdin(Stdio::null()).output()?;
    let text = String::from_utf8_lossy(&out.stdout).trim_end().to_string();
    if !out.status.success() {
        bail!("{}", if text.is_empty() { String::from_utf8_lossy(&out.stderr).trim().to_string() } else { text });
    }
    Ok(text)
}
