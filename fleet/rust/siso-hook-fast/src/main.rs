//! siso-hook-fast: stands before the hooks of runtime/hooks. It answers a call only where it can prove what they would say, and
//! becomes the JS hook for every other call.
mod after;
mod diet;
mod guards;
mod host_command;
mod line;
mod overlay;
mod rules;
mod session;
mod verdict;

use serde_json::{json, Value};
use std::io::{Read, Write};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::path::{Path, PathBuf};
use std::process::exit;
use verdict::Verdict::{self, Say, Silent, Unknown};

const HELP: &str = "siso-hook-fast MODE [options] --fallback COMMAND     (the hook call is JSON on stdin)

  pre-tool-use | post-tool-use   several hooks at once: --on TOOL=hook,hook for each tool
  safety-guard | merge-guard | command-guard | codex-wall | diet-router | session-guard | context-guard |
  watch-guard | model-guard | verification-state | pending-stop          one hook (command-guard is merge-guard)
  rules                          the version of each JS hook this program was proven against, as JSON

  --fallback COMMAND   run for every call this cannot prove. Without it such a call is refused (exit 2)
  --kit DIR            the hooks folder the JS runs from; the private overlay is found beside it
  --release DIR        what DIR has to resolve to; another release means the fallback
  --rules ID           the rules this was wired for; another ID means the fallback
  --agy, --agy-drain, --no-spill   as the JS hooks take them
  --explain            print the verdict and run nothing

SISO_NATIVE_DISABLE=1, SISO_NATIVE_DISABLE_IDS=siso-hook-fast or the file ~/.siso/native/off/siso-hook-fast: always the fallback.";

#[derive(Clone, Copy, PartialEq)]
pub enum Host {
    Claude,
    Antigravity,
}

#[derive(Default)]
struct Asked {
    mode: String,
    on: Vec<(String, Vec<String>)>,
    fallback: Option<String>,
    kit: Option<PathBuf>,
    release: Option<PathBuf>,
    rules: Option<String>,
    agy: bool,
    drain: bool,
    no_spill: bool,
    explain: bool,
}

pub fn env(name: &str) -> Option<String> {
    std::env::var_os(name).map(|v| v.to_string_lossy().into_owned())
}

pub fn home() -> Option<PathBuf> {
    env("HOME").filter(|h| !h.is_empty()).map(PathBuf::from)
}

pub fn runnable(path: &Path) -> bool {
    std::fs::metadata(path).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
}

/// Whole or not at all, and readable to its owner only. State that cannot be kept stops nobody, as in the JS.
pub fn write_private(path: &Path, text: &str) {
    let part = path.with_extension(format!("json.{}.tmp", std::process::id()));
    let write = || -> std::io::Result<()> {
        std::fs::create_dir_all(path.parent().unwrap_or(Path::new(".")))?;
        std::fs::OpenOptions::new().write(true).create(true).truncate(true).mode(0o600).open(&part)?.write_all(text.as_bytes())?;
        std::fs::rename(&part, path)
    };
    if write().is_err() {
        let _ = std::fs::remove_file(&part);
    }
}

fn asked() -> Result<Asked, String> {
    let mut a = Asked::default();
    let mut args = std::env::args().skip(1);
    a.mode = args.next().unwrap_or_default();
    while let Some(arg) = args.next() {
        let mut value = || args.next().ok_or(format!("{arg} needs a value"));
        match arg.as_str() {
            "--on" => {
                let pair = value()?;
                let (tool, hooks) = pair.split_once('=').ok_or("--on takes TOOL=hook,hook")?;
                a.on.push((tool.into(), hooks.split(',').filter(|h| !h.is_empty()).map(Into::into).collect()));
            }
            "--fallback" => a.fallback = Some(value()?),
            "--kit" => a.kit = Some(value()?.into()),
            "--release" => a.release = Some(value()?.into()),
            "--rules" => a.rules = Some(value()?),
            "--agy" => a.agy = true,
            "--agy-drain" => a.drain = true,
            "--no-spill" => a.no_spill = true,
            "--explain" => a.explain = true,
            _ => return Err(format!("unknown option {arg}")),
        }
    }
    Ok(a)
}

fn switched_off() -> bool {
    let on = |v: Option<String>| v.is_some_and(|v| matches!(v.as_str(), "1" | "true" | "yes" | "on"));
    on(env("SISO_NATIVE_DISABLE"))
        || env("SISO_NATIVE_DISABLE_IDS").is_some_and(|ids| ids.split(',').any(|id| id.trim() == rules::NAME))
        || home().is_some_and(|h| h.join(".siso/native/off").join(rules::NAME).exists())
}

fn decide(a: &Asked, text: &[u8]) -> Verdict {
    if switched_off() {
        return Unknown("switched off");
    }
    if a.rules.as_ref().is_some_and(|id| *id != rules::id()) {
        return Unknown("wired for other rules");
    }
    if let Some(release) = &a.release {
        if a.kit.as_ref().and_then(|k| k.canonicalize().ok()).as_ref() != Some(release) {
            return Unknown("wired for another release");
        }
    }
    let Ok(payload) = serde_json::from_slice::<Value>(text) else { return Unknown("a call it could not read") };
    if !payload.is_object() || payload.get("toolName").is_some() || payload.get("toolInput").is_some() {
        return Unknown("a call in another form");
    }
    let host = if a.agy || payload.get("toolCall").is_some() { Host::Antigravity } else { Host::Claude };
    let after = matches!(a.mode.as_str(), "post-tool-use" | "verification-state" | "pending-stop");
    if a.drain {
        return if a.mode == "diet-router" { diet::drain(&payload) } else { Unknown("a drain of another hook") };
    }
    let event = if after { "PostToolUse" } else { "PreToolUse" };
    if payload.get("hook_event_name").is_some_and(|e| e != event) {
        return Unknown("another event");
    }
    let tool = match host {
        Host::Claude => payload["tool_name"].as_str(),
        Host::Antigravity => payload["toolCall"]["name"].as_str(),
    };
    let Some(tool) = tool else { return Unknown("no tool") };
    let one = [a.mode.clone()];
    let mut hooks: Vec<&str> = if a.mode.ends_with("-tool-use") {
        match a.on.iter().find(|(t, _)| t == tool) {
            Some((_, hooks)) => hooks.iter().map(String::as_str).collect(),
            None => return Unknown("a tool it was not wired for"),
        }
    } else {
        one.iter().map(String::as_str).collect()
    };
    // The dear one next to last, and the one that writes a file last: nothing is written for a call the JS will take.
    hooks.sort_by_key(|h| match *h { "diet-router" => 1, "session-guard" => 2, _ => 0 });
    let mut said = Silent;
    for hook in hooks {
        match answer(hook, a, host, tool, &payload) {
            Silent => {}
            Say(v) if v["hookSpecificOutput"]["permissionDecision"] == "deny" => return Say(v),
            Say(v) if said == Silent => said = Say(v),
            Say(_) => return Unknown("two hooks with something to say"),
            unknown => return unknown,
        }
    }
    said
}

fn answer(hook: &str, a: &Asked, host: Host, tool: &str, payload: &Value) -> Verdict {
    if hook == "diet-router" {
        return if host == Host::Antigravity || matches!(tool, "Bash" | "exec_command" | "Read" | "Grep") { diet::route(payload, host, a.no_spill) } else { Unknown("diet-router: another tool") };
    }
    let shell = matches!(tool, "Bash" | "exec_command" | "run_command");
    if host == Host::Antigravity {
        let command = payload["toolCall"]["args"]["CommandLine"].as_str();
        let verdict = match (hook, command) {
            ("watch-guard", Some(c)) if shell => guards::watch(c),
            ("model-guard", Some(c)) if shell => guards::model(c),
            _ => return Unknown("a hook with no fast answer on Antigravity"),
        };
        return if verdict == Silent { Say(json!({})) } else { verdict };
    }
    match hook {
        "context-guard" => return session::context(payload),
        "read-dedupe" => return if env("SISO_READ_DEDUPE").is_none_or(|v| v.trim().is_empty()) { Silent } else { Unknown("read-dedupe: switched on") },
        "session-guard" => return session::session(payload),
        _ => {}
    }
    if !shell {
        let quiet = matches!(tool, "Read" | "Grep" | "Glob" | "Edit" | "Write") && matches!(hook, "safety-guard" | "merge-guard" | "command-guard" | "codex-wall" | "watch-guard" | "model-guard");
        return if quiet { Silent } else { Unknown("a tool with no fast answer") };
    }
    let input = &payload["tool_input"];
    let (Some(command), None) = (input["command"].as_str().filter(|c| !c.is_empty()), input.get("cmd")) else { return Unknown("no plain command") };
    match hook {
        "watch-guard" => return guards::watch(command),
        "model-guard" => return guards::model(command),
        _ => {}
    }
    let Some(line) = line::read(command) else { return Unknown("more shell than it reads") };
    match hook {
        "safety-guard" | "merge-guard" | "command-guard" | "codex-wall" if !overlay::unfenced(a.kit.as_deref(), &line) => Unknown("a house fence, or no kit to look for one in"),
        "safety-guard" => guards::safety(&line),
        "merge-guard" | "command-guard" | "codex-wall" => guards::wall(&line),
        "verification-state" => after::verification(&line),
        "pending-stop" => after::pending(payload, command),
        _ => Unknown("a hook it does not know"),
    }
}

fn main() {
    let first = std::env::args().nth(1);
    match first.as_deref() {
        Some("rules") => return println!("{}", rules::listed()),
        Some("--version" | "version") => return println!("{} {}", rules::NAME, env!("CARGO_PKG_VERSION")),
        None | Some("--help" | "-h" | "help") => return println!("{HELP}"),
        _ => {}
    }
    let a = asked().unwrap_or_else(|why| {
        eprintln!("siso-hook-fast: {why}");
        exit(2);
    });
    let mut text = Vec::new();
    let read = std::io::stdin().lock().read_to_end(&mut text);
    std::panic::set_hook(Box::new(|_| {}));
    let verdict = match read {
        Ok(_) => std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| decide(&a, &text))).unwrap_or(Unknown("it broke")),
        Err(_) => Unknown("stdin could not be read"),
    };
    if a.explain {
        return println!("{}", match verdict {
            Silent => json!({ "verdict": "silent" }),
            Say(output) => json!({ "verdict": "say", "output": output }),
            Unknown(why) => json!({ "verdict": "fallback", "why": why }),
        });
    }
    match verdict {
        Silent => {}
        Say(output) => {
            let mut out = std::io::stdout().lock();
            if out.write_all(output.to_string().as_bytes()).and_then(|()| out.flush()).is_err() {
                exit(2);
            }
        }
        Unknown(why) => {
            match &a.fallback {
                Some(command) => eprintln!("siso-hook-fast: the hook could not start: {}", host_command::become_hook(command, &text)),
                None => eprintln!("siso-hook-fast cannot prove that this call is allowed ({why}), and it was given no --fallback to ask."),
            }
            exit(2);
        }
    }
}
