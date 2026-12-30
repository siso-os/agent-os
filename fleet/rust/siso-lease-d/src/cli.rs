//! The command line of `siso-lease-plane`: same flags, same output, same exit codes.
use crate::client::{target, Options, Target};
use crate::json::{obj, Value};
use crate::server::{bind_scope, resolve_token, Server, DEFAULT_PORT, SERVICE};
use crate::store::{Store, DEFAULT_TTL_MIN, LOCAL_WARNING};
use crate::util::{env, fail, float, hostname, Result};
use std::collections::HashMap;
use std::io::Write;

const PROG: &str = "siso-lease-d";
const HELP: &str = "Lease coordinator and client: the protocol, database and commands of siso-lease-plane.

usage: siso-lease-d [--db FILE] [--url URL] [--token-file FILE] [--expected-coordinator ID] [--json] COMMAND ...

  claim      --owner O --repo R --paths A,B [--goal G] [--machine M] [--branch B] [--pr N] [--id ID]
             [--ttl-min 60] [--force]                 claim paths + intent; exit 2 on conflict unless --force
  check      --repo R [--paths A,B] [--goal G] [--owner O] [--branch B]     read-only check before a claim
  heartbeat  --id ID [--ttl-min 60]                   extend a lease
  release    [--id ID] [--owner O] [--repo R]         release by --id or every lease of --owner
  list       [--repo R] [--include-expired]           list active leases
  health                                              which server answers, and is it well
  serve      [--bind HOST[:PORT]] [--host 127.0.0.1|tailscale] [--port 18441] [--token-file FILE]
             [--coordinator-id ID] [--db FILE]        the HTTP API; loopback or a Tailscale address only

Exit codes: 0 done, 1 nothing to release, 2 conflict or wrong usage, 3 error.
";

const GLOBAL: &[&str] = &["--db=", "--url=", "--token-file=", "--expected-coordinator=", "--json"];
/// `=` takes a value, `!` must be given.
const COMMANDS: &[(&str, &[&str])] = &[
    ("claim", &["--json", "--owner=!", "--machine=", "--repo=!", "--paths=!", "--goal=", "--branch=", "--pr=", "--id=",
                "--ttl-min=", "--force"]),
    ("check", &["--json", "--repo=!", "--paths=", "--goal=", "--owner=", "--branch="]),
    ("heartbeat", &["--json", "--id=!", "--ttl-min="]),
    ("release", &["--json", "--id=", "--owner=", "--repo="]),
    ("list", &["--json", "--repo=", "--include-expired"]),
    ("health", &["--json"]),
    ("serve", &["--json", "--bind=", "--host=", "--port=", "--token-file=", "--coordinator-id=", "--db="]),
];

type Flags = HashMap<&'static str, String>;

/// Reads flags the way argparse does: `--flag value`, `--flag=value`, and any beginning that fits one flag only.
/// Stops at the first word that is not a flag.
fn read_flags(args: &mut std::iter::Peekable<std::vec::IntoIter<String>>, spec: &[&'static str]) -> std::result::Result<Flags, String> {
    let mut found = Flags::new();
    while let Some(word) = args.next_if(|a| a.starts_with('-') && a.len() > 1) {
        let (name, inline) = word.split_once('=').map_or((word.as_str(), None), |(n, v)| (n, Some(v.to_string())));
        let bare = |s: &'static str| s.trim_end_matches(['=', '!']);
        let exact: Vec<_> = spec.iter().filter(|s| bare(s) == name).collect();
        let near: Vec<_> = spec.iter().filter(|s| name.len() > 2 && bare(s).starts_with(name)).collect();
        let flag = match (&exact[..], &near[..]) {
            ([one], _) | ([], [one]) => **one,
            ([], []) => return Err(format!("unrecognized arguments: {word}")),
            _ => return Err(format!("ambiguous option: {name} could match several")),
        };
        let value = if !flag.contains('=') {
            if inline.is_some() {
                return Err(format!("argument {name}: ignored explicit argument"));
            }
            "1".to_string()
        } else {
            let fits = |v: &String| !v.starts_with('-') || v.len() == 1 || v.contains(' ') || v.parse::<f64>().is_ok();
            match inline.or_else(|| args.next_if(fits)) {
                Some(value) => value,
                None => return Err(format!("argument {}: expected one argument", bare(flag))),
            }
        };
        found.insert(bare(flag), value);
    }
    let missing: Vec<&str> =
        spec.iter().filter(|s| s.ends_with('!')).map(|s| s.trim_end_matches(['=', '!'])).filter(|n| !found.contains_key(n)).collect();
    if missing.is_empty() { Ok(found) } else { Err(format!("the following arguments are required: {}", missing.join(", "))) }
}

fn say(to_stderr: bool, text: &str) {
    // A reader that went away is no reason to fail.
    let _ = if to_stderr { writeln!(std::io::stderr(), "{text}") } else { writeln!(std::io::stdout(), "{text}") };
}

pub fn main(args: Vec<String>) -> i32 {
    if args.iter().any(|a| a == "-h" || a == "--help") {
        say(false, HELP.trim_end());
        return 0;
    }
    if args.first().is_some_and(|a| a == "--version") {
        say(false, concat!("siso-lease-d ", env!("CARGO_PKG_VERSION")));
        return 0;
    }
    let mut args = args.into_iter().peekable();
    let wrong = |why: String| {
        say(true, &format!("usage: {PROG} [--db FILE] [--url URL] [--json] COMMAND ...\n{PROG}: error: {why}"));
        2
    };
    let global = match read_flags(&mut args, GLOBAL) {
        Ok(flags) => flags,
        Err(why) => return wrong(why),
    };
    let Some(name) = args.next() else { return wrong("the following arguments are required: cmd".into()) };
    let Some((name, spec)) = COMMANDS.iter().find(|(c, _)| *c == name) else {
        return wrong(format!("argument cmd: invalid choice: '{name}'"));
    };
    let flags = match read_flags(&mut args, spec) {
        Ok(flags) => flags,
        Err(why) => return wrong(why),
    };
    if let Some(extra) = args.next() {
        return wrong(format!("unrecognized arguments: {extra}"));
    }
    let ttl = match flags.get("--ttl-min").map(|t| float(t)) {
        None => DEFAULT_TTL_MIN,
        Some(Some(ttl)) => ttl,
        Some(None) => return wrong("argument --ttl-min: invalid float value".into()),
    };
    if let Some(port) = flags.get("--port").filter(|p| p.trim().parse::<u16>().is_err()) {
        return wrong(format!("argument --port: not a port: {port}"));
    }
    let json = global.contains_key("--json") || flags.contains_key("--json");
    let answer = if *name == "serve" { serve(&global, &flags) } else { ask(name, &global, &flags, ttl) };
    match answer {
        Ok(answer) => {
            say(false, &if json { answer.dump_pretty() } else { describe(&answer, name) });
            match answer.get("status").str() {
                Some("conflict") => 2,
                Some("not_found") => 1,
                _ => 0,
            }
        }
        Err(e) => {
            let error = obj([("status", "error".into()), ("error", e.message.as_str().into())]);
            say(true, &if json { error.dump() } else { format!("error: {}", e.message) });
            3
        }
    }
}

fn ask(name: &str, global: &Flags, flags: &Flags, ttl: f64) -> Result<Value> {
    let given = |k: &str| global.get(k).cloned();
    let options = Options {
        db: given("--db"),
        url: given("--url"),
        token_file: given("--token-file"),
        expected_coordinator: given("--expected-coordinator"),
    };
    let target = target(&options)?;
    if name == "health" {
        return match target {
            Target::Remote(remote) => remote.health(),
            Target::Local(path) => {
                let store = Store::open(Some(&path), None)?;
                let mut answer = obj([
                    ("status", "ok".into()),
                    ("service", SERVICE.into()),
                    ("coordinator_id", store.coordinator_id.as_str().into()),
                    ("machine", hostname().into()),
                    ("bind_scope", "local_only".into()),
                ]);
                if let Value::Obj(items) = store.scope_info() {
                    items.into_iter().for_each(|(k, v)| answer.set(&k, v));
                }
                Ok(answer)
            }
        };
    }
    let mut payload = Value::Obj(Vec::new());
    let spec = COMMANDS.iter().find(|(c, _)| *c == name).map_or(&[][..], |(_, spec)| spec);
    for flag in spec.iter().filter(|f| **f != "--json") {
        let bare = flag.trim_end_matches(['=', '!']);
        let key = bare.trim_start_matches('-').replace('-', "_");
        let value: Value = match (bare, flags.get(bare)) {
            ("--ttl-min", _) => ttl.into(),
            (_, given) if !flag.contains('=') => given.is_some().into(),
            ("--machine", None) => hostname().into(),
            ("--goal", None) if name == "claim" => "".into(),
            (_, given) => given.cloned().into(),
        };
        payload.set(&key, value);
    }
    if let Some(expected) = options.expected_coordinator.filter(|e| !e.is_empty()) {
        payload.set("expected_coordinator", expected);
    }
    match target {
        Target::Remote(remote) => remote.dispatch(name, payload),
        Target::Local(path) => Store::open(Some(&path), None)?.dispatch(name, &payload, None),
    }
}

fn serve(global: &Flags, flags: &Flags) -> Result<Value> {
    let given = |k: &str| flags.get(k).cloned().filter(|v| !v.is_empty());
    let mut host = given("--host").or_else(|| env("SISO_LEASE_BIND_HOST")).unwrap_or_else(|| "127.0.0.1".into());
    let mut port = given("--port").or_else(|| env("SISO_LEASE_PORT")).unwrap_or_else(|| DEFAULT_PORT.to_string());
    if let Some(bind) = given("--bind") {
        match bind.rsplit_once(':') {
            // "::1" has colons and no port; "[::1]:80" and "127.0.0.1:80" have one.
            Some((h, p)) if !h.contains(':') || h.ends_with(']') => (host, port) = (h.to_string(), p.to_string()),
            _ => host = bind,
        }
    }
    let Ok(port) = port.trim().parse() else { return fail(400, format!("not a port: {port}")) };
    let global = |k: &str| global.get(k).cloned().filter(|v| !v.is_empty());
    let store = Store::open(given("--db").or_else(|| global("--db")).as_deref(), given("--coordinator-id").as_deref())?;
    let token = resolve_token(given("--token-file").or_else(|| global("--token-file")).as_deref())?;
    let (listener, server) = Server::bind(store, &host, port, token)?;
    let at = listener.local_addr().or_else(|e| fail(503, e.to_string()))?;
    say(
        true,
        &format!(
            "{SERVICE} serving on http://{}:{} scope={} coordinator={} db={}",
            at.ip(),
            at.port(),
            bind_scope(&at.ip().to_string()),
            server.coordinator_id(),
            server.db_path()
        ),
    );
    server.run(listener);
    Ok(Value::Null)
}

fn describe(answer: &Value, command: &str) -> String {
    let text = |v: &Value, key: &str| v.get(key).text();
    let or_dash = |v: &Value| if v.truthy() { v.text() } else { "-".into() };
    let first = |v: &Value, n: usize| v.arr().iter().take(n).map(Value::text).collect::<Vec<_>>().join(",");
    let mut lines = Vec::new();
    match command {
        "claim" | "check" => {
            let forced = if answer.get("forced").truthy() { " (forced)" } else { "" };
            lines.push(format!("{command}: {}{forced}", text(answer, "status")));
            for c in answer.get("conflicts").arr() {
                let why = c.get("reasons").arr().iter().map(|r| {
                    if r.get("type").str() != Some("path") {
                        return format!("goal similarity {}", text(r, "similarity"));
                    }
                    let pairs = r.get("overlap").arr().iter().take(2);
                    let pairs = pairs.map(|p| p.arr().iter().map(Value::text).collect::<Vec<_>>().join("~"));
                    format!("paths {}", pairs.collect::<Vec<_>>().join(", "))
                });
                lines.push(format!(
                    "  CONFLICT {}@{} paths={} pr={} expires={}  ({})",
                    text(c, "owner"),
                    text(c, "machine"),
                    first(c.get("paths"), 4),
                    or_dash(c.get("pr")),
                    text(c, "expires_at_iso"),
                    why.collect::<Vec<_>>().join("; ")
                ));
            }
            let lease = answer.get("lease");
            if lease.truthy() {
                lines.push(format!("  lease {} until {}", text(lease, "id"), text(lease, "expires_at_iso")));
            }
        }
        "list" => {
            lines.push(format!("{} active lease(s)", text(answer, "count")));
            for l in answer.get("leases").arr() {
                lines.push(format!(
                    "  {} {}@{} {} {} -> {}  {}",
                    text(l, "id"),
                    text(l, "owner"),
                    text(l, "machine"),
                    text(l, "repo"),
                    first(l.get("paths"), 3),
                    text(l, "expires_at_iso"),
                    text(l, "goal").chars().take(60).collect::<String>()
                ));
            }
            for o in answer.get("overlaps").arr() {
                let owners = o.get("owners").arr().iter().map(Value::text).collect::<Vec<_>>().join(" vs ");
                lines.push(format!("  OVERLAP {} {owners} ({})", text(o, "repo"), first(o.get("lease_ids"), 2)));
            }
        }
        "health" => {
            let part = |key: &str| if answer.has(key) { text(answer, key) } else { "-".into() };
            return format!(
                "health: {} coordinator={}@{} bind={}",
                text(answer, "status"),
                part("coordinator_id"),
                part("machine"),
                part("bind_scope")
            );
        }
        _ => return answer.dump(),
    }
    if answer.has("scope") {
        let coordinator = answer.get("coordinator");
        let (id, machine) = (or_dash(coordinator.get("id")), or_dash(coordinator.get("machine")));
        let warning = answer.get("warning");
        if answer.get("scope").str() == Some("local_only") {
            let warning = if answer.has("warning") { warning.text() } else { LOCAL_WARNING.into() };
            lines.push(format!("  WARNING [local_only] coordinator={id}@{machine}: {warning}"));
        } else {
            let url = coordinator.get("url");
            let url = if url.truthy() { format!(" ({})", url.text()) } else { String::new() };
            lines.push(format!("  scope={} coordinator={id}@{machine}{url}", text(answer, "scope")));
            if warning.truthy() {
                lines.push(format!("  WARNING: {}", warning.text()));
            }
        }
    }
    lines.join("\n")
}
