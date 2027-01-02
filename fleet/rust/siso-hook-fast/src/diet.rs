//! hooks/diet-router.mjs: runs siso-diet-hook and passes on only what is safe, without Node in between.
use crate::{env, home, host_command, line::has_word, runnable, verdict::Verdict, Host};
use regex_lite::Regex;
use serde_json::{json, Map, Value};
use std::path::{Path, PathBuf};
use std::time::Duration;
use Verdict::{Say, Silent, Unknown};

const NOOP_BINS: &[&str] = &["mkdir", "rmdir", "rm", "mv", "cp", "touch", "chmod", "chown", "ln", "ssh", "scp", "rsync", "kill", "pkill", "launchctl", "systemctl",
    "docker", "tar", "gzip", "zstd", "unzip", "brew", "export", "unset", "printf"];
const NOOP_GIT: &[&str] = &["add", "commit", "push", "pull", "fetch", "checkout", "switch", "branch", "merge", "rebase", "cherry-pick", "worktree", "stash",
    "tag", "reset", "revert", "remote", "init", "clone", "mv", "rm", "config"];
const COMMON_WORDS: &str = " todo fixme note error warning true false null none test main name type path file line data json text http https ";
const CD_DIR: &str = r#"(?:[A-Za-z0-9_./~@%+:,-]+|\$[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z0-9_./@%+:,-]*)?|'[^'\n\r;$`()|&<>\\]+'|"[^"\n\r;$`()|&<>\\]+")"#;
const SAFE_ENV: &str = r"^(?:TZ|LANG|LC_ALL|CI|NODE_ENV|FORCE_COLOR|NO_COLOR|GOFLAGS|PYTHONDONTWRITEBYTECODE|PYTHONUNBUFFERED|PYTHONHASHSEED|RUST_BACKTRACE|CARGO_TERM_COLOR)=[A-Za-z0-9_./:+,-]*[ \t]+";
const SECRET_PATH: &str = r"(?:^|/)(?:\.env[^/]*|\.credentials|\.ssh|\.gnupg|\.aws|secrets?|credentials?|id_[a-z0-9]+)(?:/|$)|\.(?:pem|key|p12|pfx|keystore)$|secret|credential|token|passw";
const LIMIT: usize = 1024 * 1024;

pub fn route(raw: &Value, host: Host, no_spill: bool) -> Verdict {
    let nothing = || if host == Host::Antigravity { Say(json!({})) } else { Silent };
    let Some(payload) = normalize(raw, host) else { return nothing() };
    let (tool, input) = (payload["tool_name"].as_str().unwrap_or(""), &payload["tool_input"]);
    if !input.is_object() {
        return Unknown("diet-router: no tool input");
    }
    let command = input.get("command").and_then(Value::as_str);
    if tool == "Bash" && !command.is_some_and(str::is_ascii) {
        return Unknown("diet-router: not a plain command");
    }
    if env("SISO_DIET_HOOK").unwrap_or_default().is_empty() {
        match tool {
            "Read" => {
                let set = |k: &str| input.get(k).is_some_and(truthy);
                let small = input.get("file_path").and_then(Value::as_str).and_then(|p| std::fs::metadata(p).ok()).is_some_and(|m| m.len() <= 8192);
                if set("limit") || set("offset") || small {
                    return nothing();
                }
            }
            "Grep" => return grep(input, host),
            "Bash" if is_noop(command.unwrap_or("")) => return nothing(),
            _ => {}
        }
    }
    let Some(binary) = diet_hook() else { return nothing() };
    let timeout = match env("SISO_DIET_ROUTER_TIMEOUT_MS").map(|t| t.parse::<u64>()) {
        None => 3000,
        Some(Ok(ms)) if ms > 0 => ms,
        Some(_) => return Unknown("diet-router: an odd timeout"),
    };
    let Ok(text) = serde_json::to_vec(&payload) else { return Unknown("diet-router: payload") };
    let spill: &[(&str, &str)] = if no_spill { &[("SISO_DIET_SPILL", "0")] } else { &[] };
    let Some(out) = host_command::output(&binary, &text, spill, Duration::from_millis(timeout), LIMIT) else { return nothing() };
    let said = if out.is_empty() { json!({}) } else {
        match serde_json::from_slice(&out) {
            Ok(v) => v,
            Err(_) => return nothing(),
        }
    };
    match sanitize(&payload, &said) {
        Ok(None) => nothing(),
        Ok(Some(kept)) => format(kept, host),
        Err(why) => Unknown(why),
    }
}

fn truthy(v: &Value) -> bool {
    !(v.is_null() || *v == json!(false) || *v == json!("") || v.as_f64() == Some(0.0))
}

fn normalize(raw: &Value, host: Host) -> Option<Value> {
    if host != Host::Antigravity {
        let mut payload = raw.clone();
        if raw["tool_name"] == "exec_command" && raw["tool_input"]["command"].is_string() {
            payload["tool_name"] = json!("Bash");
        }
        return Some(payload);
    }
    let (name, args) = (raw["toolCall"]["name"].as_str()?, raw["toolCall"]["args"].as_object()?);
    let given = |k: &str| args.get(k).filter(|v| !v.is_null());
    match name {
        "run_command" if given("IsDaemon") != Some(&json!(true)) => {
            Some(json!({ "tool_name": "Bash", "tool_input": { "command": given("CommandLine")?.as_str()? } }))
        }
        "read_file" | "view_file" if given("StartLine").is_none() && given("EndLine").is_none() => {
            Some(json!({ "tool_name": "Read", "tool_input": { "file_path": given("Path").or(given("AbsolutePath"))?.as_str()? } }))
        }
        _ => None,
    }
}

fn grep(input: &Value, host: Host) -> Verdict {
    if host == Host::Antigravity || env("SISO_DIET_RAW").is_some() {
        return Unknown("diet-router: grep");
    }
    let Some(pat) = input.get("pattern").and_then(Value::as_str) else { return Silent };
    let head = |c: u8| c.is_ascii_alphabetic() || c == b'_' || c == b'$';
    let b = pat.as_bytes();
    let symbol = (4..=61).contains(&b.len()) && head(b[0]) && b[1..].iter().all(|c| head(*c) || c.is_ascii_digit());
    if !symbol || COMMON_WORDS.contains(&format!(" {} ", pat.to_ascii_lowercase())) {
        return Silent;
    }
    match input.get("path") {
        None | Some(Value::Null) => {}
        Some(Value::String(p)) => match regex_lite::RegexBuilder::new(SECRET_PATH).case_insensitive(true).build() {
            Ok(secret) if !secret.is_match(p) => {}
            Ok(_) => return Silent,
            Err(_) => return Unknown("diet-router: grep"),
        },
        Some(_) => return Silent,
    }
    context(&format!("siso-diet: symbol lookup for '{pat}' — prefer siso-codegraph find {pat} (or codegraph_find / codegraph_slice) to get exact definitions/callers with far fewer tokens."))
}

fn context(text: &str) -> Verdict {
    Say(json!({ "hookSpecificOutput": { "hookEventName": "PreToolUse", "additionalContext": text } }))
}

fn is_noop(command: &str) -> bool {
    let command = command.trim();
    if command.is_empty() {
        return true;
    }
    if has_word(command, "gh") {
        return false;
    }
    if env("SISO_DIET_RAW").as_deref() == Some("1") || command.contains("SISO_DIET_RAW=1") {
        return true;
    }
    if ["sleep", "playwright", "puppeteer"].iter().any(|w| has_word(command, w)) {
        return false;
    }
    let mut rest = command;
    if rest.starts_with("cd") {
        rest = &rest[matched(&format!(r"^cd[ \t]+{CD_DIR}[ \t]*&&[ \t]+"), rest)..];
    }
    rest = &rest[envs(rest)..];
    if rest.contains(['|', '&', ';', '<', '>', '(', ')', '`', '\n', '\r']) || rest.contains("${") {
        return false;
    }
    let parts: Vec<&str> = rest.split([' ', '\t']).filter(|p| !p.is_empty()).collect();
    match parts.split_first() {
        Some((&"git", args)) => crate::guards::git_verb(args).is_some_and(|(verb, _)| NOOP_GIT.contains(&verb)),
        Some((head, _)) => NOOP_BINS.contains(head),
        None => false,
    }
}

/// How much of the text's beginning the pattern takes.
fn matched(pattern: &str, text: &str) -> usize {
    Regex::new(pattern).ok().and_then(|re| re.find(text)).map_or(0, |m| m.end())
}

fn envs(text: &str) -> usize {
    let mut at = 0;
    while text[at..].split([' ', '\t']).next().is_some_and(|w| w.contains('=')) {
        match matched(SAFE_ENV, &text[at..]) {
            0 => break,
            n => at += n,
        }
    }
    at
}

fn diet_hook() -> Option<PathBuf> {
    if let Some(set) = env("SISO_DIET_HOOK").filter(|s| !s.is_empty()) {
        return Some(PathBuf::from(set)).filter(|p| runnable(p));
    }
    let home = home();
    let native = (env("SISO_NATIVE_DISABLE").as_deref() != Some("1")).then(|| {
        env("SISO_NATIVE_BIN_DIR")
            .filter(|d| !d.is_empty())
            .map(PathBuf::from)
            .or_else(|| home.as_ref().map(|h| h.join(".siso/native/bin")))
    }).flatten();
    let local = home.map(|h| h.join(".local/bin"));
    let path = env("PATH").unwrap_or_default();
    native.into_iter().chain(local).chain(path.split(':').filter(|d| !d.is_empty()).map(PathBuf::from))
        .map(|dir| dir.join("siso-diet-hook")).find(|p| runnable(p))
}

/// Ok(None): the JS passes nothing on. Err: something this does not cut or print exactly as JS does.
fn sanitize(payload: &Value, said: &Value) -> Result<Option<Map<String, Value>>, &'static str> {
    let Some(own) = said.get("hookSpecificOutput").and_then(Value::as_object).filter(|o| o.get("hookEventName") == Some(&json!("PreToolUse"))) else { return Ok(None) };
    let mut kept = Map::new();
    kept.insert("hookEventName".into(), json!("PreToolUse"));
    if let Some(text) = own.get("additionalContext").and_then(Value::as_str).filter(|t| !t.is_empty()) {
        if text.len() > 2000 {
            return Err("diet-router: a long hint");
        }
        kept.insert("additionalContext".into(), json!(text));
    }
    if own.get("permissionDecision") == Some(&json!("allow")) && own.get("updatedInput").is_some_and(truthy) {
        let updated = &own["updatedInput"];
        if checked_rewrite(payload, updated)? {
            let reason = match own.get("permissionDecisionReason") {
                None | Some(Value::Null) => "siso-diet",
                Some(Value::String(s)) if s.is_empty() => "siso-diet",
                Some(Value::String(s)) if s.len() <= 300 => s,
                Some(_) => return Err("diet-router: an odd reason"),
            };
            kept.insert("permissionDecision".into(), json!("allow"));
            kept.insert("updatedInput".into(), updated.clone());
            kept.insert("permissionDecisionReason".into(), json!(reason));
        }
    }
    Ok((kept.len() > 1).then_some(kept))
}

fn checked_rewrite(payload: &Value, updated: &Value) -> Result<bool, &'static str> {
    let (Some(original), Some(new)) = (payload["tool_input"].as_object(), updated.as_object()) else { return Ok(false) };
    let (Some(was), Some(now)) = (original.get("command").and_then(Value::as_str), new.get("command").and_then(Value::as_str)) else { return Ok(false) };
    if payload["tool_name"] != "Bash" {
        return Ok(false);
    }
    // JS prints 1.0 as 1 and sorts number-like keys: leave both to it.
    if original.iter().chain(new).any(|(k, v)| k.starts_with(|c: char| c.is_ascii_digit()) || !plain(v)) {
        return Err("diet-router: a number JS prints its own way");
    }
    let same = |k: &String| original.get(k).map(Value::to_string) == new.get(k).map(Value::to_string);
    if !original.keys().chain(new.keys()).all(|k| k == "command" || same(k)) {
        return Ok(false);
    }
    if !now.is_ascii() {
        return Err("diet-router: a rewrite that is not ASCII");
    }
    Ok(is_shaped(was.trim(), now, &runnable))
}

fn plain(v: &Value) -> bool {
    match v {
        Value::Number(n) => n.as_i64().is_some_and(|n| n.abs() < 1 << 53),
        Value::Array(a) => a.iter().all(plain),
        Value::Object(o) => o.iter().all(|(k, v)| !k.starts_with(|c: char| c.is_ascii_digit()) && plain(v)),
        _ => true,
    }
}

/// The two shapes a rewrite may have: `<abs>/quiet-pass -- <cmd>` and `<abs>/siso-spill run --label <word> --sh <quoted cmd>`, with
/// the command, and what stands before it, as they were.
fn is_shaped(was: &str, now: &str, runnable: &dyn Fn(&Path) -> bool) -> bool {
    let (mut orig, mut rest) = (was, now);
    let subshell = rest.starts_with('(') && rest.ends_with(')') && rest.len() > 1;
    if subshell {
        let Some(inner) = orig.strip_prefix('(').and_then(|o| o.strip_suffix(')')) else { return false };
        orig = inner.trim();
        rest = rest[1..rest.len() - 1].trim();
    }
    let body = rest;
    let and = matched(&format!(r"^cd[ \t]+{CD_DIR}[ \t]*&&[ \t]+"), rest);
    let cd = if and > 0 || subshell { and } else { matched(&format!(r"^cd[ \t]+{CD_DIR}[ \t]*(?:&&|;|\n)[ \t]*"), rest) };
    if cd == 0 && subshell {
        return false;
    }
    rest = &rest[cd..];
    rest = &rest[envs(rest)..];
    let prefix = &body[..body.len() - rest.len()];
    let Some((program, args)) = rest.split_once(' ') else { return false };
    if program.contains(char::is_whitespace) || !program.starts_with('/') || !runnable(Path::new(program)) {
        return false;
    }
    match program.rsplit('/').next() {
        Some("quiet-pass") if cd == 0 || and > 0 => {
            let Some(core) = args.strip_prefix("-- ").map(str::trim) else { return false };
            let unsafe_ = core.is_empty() || core.contains(['|', '&', ';', '<', '>', '(', ')', '`', '\n', '\r', '\\', '#']) || core.contains("${");
            let short = orig.strip_suffix("2>&1").map(|o| (o.trim_end_matches([' ', '\t']), o)).filter(|(t, o)| t.len() < o.len()).map(|(t, _)| t);
            !unsafe_ && [Some(orig), short].into_iter().flatten().any(|o| o.strip_prefix(prefix) == Some(core))
        }
        Some("siso-spill") if !subshell => {
            let Some((label, quoted)) = args.strip_prefix("run --label ").and_then(|a| a.split_once(" --sh ")) else { return false };
            let word = !label.is_empty() && label.bytes().all(|c| c.is_ascii_alphanumeric() || b"_.-".contains(&c));
            word && !quoted.is_empty() && unquote(quoted).is_some_and(|core| orig.strip_prefix(prefix) == Some(core.as_str()))
        }
        _ => false,
    }
}

/// One POSIX sh word of '...' parts, `"'"` and bare safe characters; None for anything else.
fn unquote(word: &str) -> Option<String> {
    let (mut out, mut rest) = (String::new(), word);
    while !rest.is_empty() {
        if let Some(after) = rest.strip_prefix('\'') {
            let end = after.find('\'')?;
            out.push_str(&after[..end]);
            rest = &after[end + 1..];
        } else if let Some(after) = rest.strip_prefix("\"'\"") {
            out.push('\'');
            rest = after;
        } else {
            let len = rest.bytes().take_while(|c| c.is_ascii_alphanumeric() || b"_@%+=:,./-".contains(c)).count();
            if len == 0 {
                return None;
            }
            out.push_str(&rest[..len]);
            rest = &rest[len..];
        }
    }
    Some(out)
}

fn format(kept: Map<String, Value>, host: Host) -> Verdict {
    if host != Host::Antigravity {
        return Say(json!({ "hookSpecificOutput": kept }));
    }
    match kept.get("updatedInput").and_then(|u| u["command"].as_str()) {
        Some(command) => Say(json!({ "decision": "allow", "overwrite": { "CommandLine": command }, "reason": kept["permissionDecisionReason"] })),
        None => Unknown("diet-router: a hint to keep for the next turn"),
    }
}

/// `--agy-drain`: the hint kept for this conversation, which is nearly always none.
pub fn drain(raw: &Value) -> Verdict {
    let tmp = ["TMPDIR", "TMP", "TEMP"].iter().find_map(|k| env(k).filter(|v| !v.is_empty())).unwrap_or("/tmp".into());
    let id = raw["conversationId"].as_str().filter(|id| (4..=80).contains(&id.len()) && id.bytes().all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c)));
    match id {
        Some(id) if Path::new(&tmp).join(format!("siso-diet-agy-{id}.txt")).exists() => Unknown("diet-router: a kept hint"),
        _ => Say(json!({})),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn passes_only_the_two_shapes() {
        let shaped = |was, now| is_shaped(was, now, &|_| true);
        for (was, now) in [("npm test", "/b/quiet-pass -- npm test"), ("cd x && npm test 2>&1", "cd x && /b/quiet-pass -- npm test"), ("CI=1 npm test", "CI=1 /b/quiet-pass -- npm test"),
            ("(cd x && npm test)", "(cd x && /b/quiet-pass -- npm test)"), ("cat a | head", "/b/siso-spill run --label cat --sh 'cat a | head'"),
            ("cd x; echo 'a'", "cd x; /b/siso-spill run --label echo --sh 'echo '\"'\"'a'\"'\"''")] {
            assert!(shaped(was, now), "{now}");
        }
        for (was, now) in [("npm test", "/b/quiet-pass -- npm testx"), ("npm test", "quiet-pass -- npm test"), ("npm test", "/b/other -- npm test"), ("a; b", "/b/quiet-pass -- a; b"),
            ("npm test", "FOO=1 /b/quiet-pass -- npm test"), ("cd x; npm test", "cd x; /b/quiet-pass -- npm test"), ("ls", "/b/siso-spill run --label l --sh $(ls)"), ("ls", "rm -rf /"), ("ls", "")] {
            assert!(!shaped(was, now), "{now}");
        }
        assert!(!is_shaped("npm test", "/b/quiet-pass -- npm test", &|_| false));
    }
}
