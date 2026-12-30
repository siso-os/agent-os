//! MCP (JSON-RPC 2.0) over stdio. The gateway starts one for the whole machine and ends it when nobody asks. Each question
//! has a thread of its own, opens the index it needs and closes it again, so a server that waits holds no cache.

use std::io::{self, BufRead, Read, Write};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::process::Child;
use std::sync::Mutex;
use std::thread;

use anyhow::{anyhow, bail, Result};
use serde_json::{json, Value};

use crate::db::get_meta;
use crate::query::Graph;
use crate::repos::{self, Repo};
use crate::{every, format, indexer, python};

const PROTOCOLS: [&str; 4] = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"];
const MAX_MESSAGE: usize = 16 << 20;
/// An agent that passes `cwd` is editing there: its index may be this many seconds old before it is updated first.
const EDITING_AGE_S: f64 = 5.0;

pub fn tools() -> Value {
    let format = json!({"type": "string", "enum": ["text", "json"], "description": "text (compact, default) or json"});
    let repo =
        json!({"type": "string", "description": "name of an indexed repo, or the path of any checkout (default: all of them)"});
    let cwd = json!({"type": "string", "description": "your working dir: that git checkout is brought up to date first and stands in for the main one of its repo"});
    let mut all = json!([
        {"name": "codegraph_status", "description": "Index status: DB path/size, file/symbol/edge counts, age. With a repo also how many of its files changed since.",
         "inputSchema": {"type": "object", "properties": {"repo": repo, "cwd": cwd, "format": format}}},
        {"name": "codegraph_find", "description": "Ranked symbol search (functions, classes, methods, types). Returns repo:relpath:start-end + signature. Use before grepping, and before building: say what you need in a few words (\"qr code payment\") and the files that cover most of them come first.",
         "inputSchema": {"type": "object", "required": ["query"], "properties": {
            "query": {"type": "string", "description": "name, qualified name, or a few words saying what the code does"},
            "repo": repo, "kind": {"type": "string", "description": "function,class,method,interface,type,..."},
            "limit": {"type": "integer", "default": 20}, "cwd": cwd, "format": format}}},
        {"name": "codegraph_callers", "description": "Call sites and importers of a symbol, each with file:line and the line of code. depth 2+ adds the callers of those callers.",
         "inputSchema": {"type": "object", "required": ["symbol"], "properties": {
            "symbol": {"type": "string", "description": "name or Class.method"}, "repo": repo,
            "depth": {"type": "integer", "default": 1}, "limit": {"type": "integer", "default": 30}, "cwd": cwd, "format": format}}},
        {"name": "codegraph_slice", "description": "Read ONLY the lines of one symbol (with line numbers) plus its top callers, instead of the whole file. target: symbol | relpath:line | relpath:start-end | relpath:symbol | /abs/path:symbol, each with an optional leading repo:.",
         "inputSchema": {"type": "object", "required": ["target"], "properties": {
            "target": {"type": "string"}, "context": {"type": "integer", "default": 2}, "with_callers": {"type": "integer", "default": 5}, "repo": repo,
            "full": {"type": "boolean", "description": "whole body even for big classes (default: outline)"},
            "max_lines": {"type": "integer", "default": 400}, "cwd": cwd, "format": format}}},
        {"name": "codegraph_blast", "description": "Blast radius of a change: the files that import a file (or use a symbol), transitively, the tests among them, and the files that mention it by name.",
         "inputSchema": {"type": "object", "properties": {
            "relpath": {"type": "string", "description": "the file you change"}, "target": {"type": "string", "description": "or a file or symbol: relpath, Class.method, relpath:symbol"},
            "repo": repo, "depth": {"type": "integer", "default": 2}, "limit": {"type": "integer", "default": 40}, "cwd": cwd, "format": format}}},
        {"name": "codegraph_reindex", "description": "Incremental reindex now, of one repo or all (only changed files are re-parsed); also how a new repo gets its first index.",
         "inputSchema": {"type": "object", "properties": {
            "repo": repo, "full": {"type": "boolean", "description": "parse every file again"}, "cwd": cwd, "format": format}}},
    ]);
    if let (Some(list), Some(_)) = (all.as_array_mut(), python::command()) {
        list.extend(python::tools(&cwd, &format));
    }
    all
}

fn run_index(repo: &Repo, extra: &[&str]) -> Result<Value> {
    let out = repo.index_command(extra).arg("--json").output()?;
    if !out.status.success() {
        bail!("{}", String::from_utf8_lossy(&out.stderr).trim());
    }
    Ok(serde_json::from_slice(&out.stdout)?)
}

#[derive(Default)]
pub struct Server {
    /// Updates that run behind the answers. While one does, no other starts.
    refreshing: Mutex<Vec<Child>>,
}

fn text<'a>(args: &'a Value, key: &str) -> Option<&'a str> {
    args[key].as_str().map(str::trim).filter(|s| !s.is_empty())
}

fn number(args: &Value, key: &str, default: u64) -> usize {
    args[key].as_u64().or_else(|| args[key].as_str().and_then(|s| s.parse().ok())).unwrap_or(default) as usize
}

/// The checkout an agent says it works in.
fn own_repo(args: &Value) -> Option<Repo> {
    Repo::at(&repos::checkout_of(&repos::expand(text(args, "cwd")?))?, None).ok()
}

/// The one repo a call is about, or None when it may be any.
fn named_repo(args: &Value, own: Option<&Repo>) -> Result<Option<Repo>> {
    // a name means the agent's own checkout when that is a checkout of the same repo
    let named = |name: &str| {
        let repo = repos::by_name_or_path(name)?;
        Ok(own.filter(|own| own.name == repo.name && !name.starts_with(['/', '~'])).cloned().unwrap_or(repo))
    };
    if let Some(name) = text(args, "repo").filter(|r| !matches!(*r, "all" | "*")) {
        return named(name).map(Some);
    }
    named_in(["target", "relpath", "symbol"].iter().find_map(|k| text(args, k)).unwrap_or(""), named)
}

/// The repo that a target such as `shop:src/x.ts:open` or `/work/shop/src/x.ts:4` says itself.
pub fn named_in(target: &str, named: impl Fn(&str) -> Result<Repo>) -> Result<Option<Repo>> {
    if target.starts_with(['/', '~']) {
        let file = repos::expand(target.split(':').next().unwrap_or(target));
        let root = file.parent().and_then(repos::checkout_of);
        let root = root.ok_or_else(|| anyhow!("{} is not in a git checkout", file.display()))?;
        return Repo::at(&root, None).map(Some);
    }
    let first = target.split_once(':').filter(|(first, rest)| !first.contains(['/', '.']) && !rest.starts_with(':'));
    Ok(first.and_then(|(first, _)| named(first).ok()))
}

impl Server {
    fn refresh(&self, start: impl FnOnce() -> Option<Child>) {
        let mut running = self.refreshing.lock().unwrap();
        running.retain_mut(|child| matches!(child.try_wait(), Ok(None)));
        if running.is_empty() {
            running.extend(start());
        }
    }

    fn open(&self, repo: &Repo, editing: bool) -> Result<rusqlite::Connection> {
        let con = repo.open()?;
        let age = indexer::now() - get_meta(&con, "last_index_at")?.and_then(|v| v.parse().ok()).unwrap_or(0.0);
        if editing && age > EDITING_AGE_S {
            run_index(repo, &[])?;
        } else {
            self.refresh(|| repo.refresh_behind(&con));
        }
        Ok(con)
    }

    fn call(&self, name: &str, args: &Value) -> Result<String> {
        let own = own_repo(args);
        let limit = |default| number(args, "limit", default);
        let need = |key: &str| text(args, key).ok_or_else(|| anyhow!("missing argument: {key}"));
        let one = named_repo(args, own.as_ref())?;
        let on_one = |repo: &Repo, ask: &dyn Fn(&Graph<'_>) -> Result<Value>| -> Result<Value> {
            ask(&Graph::new(&self.open(repo, own.as_ref() == Some(repo))?)?)
        };
        let on_all = |ask: &(dyn Fn(&Graph<'_>) -> Result<Value> + Sync)| -> Result<(every::Answers, Vec<String>)> {
            if let Some(own) = &own {
                self.open(own, true)?;
            }
            let all = every::repos(own.clone());
            self.refresh(|| repos::refresh_all_behind(&all));
            Ok(every::ask(&all, ask))
        };
        let list = |limit: usize, ask: &(dyn Fn(&Graph<'_>) -> Result<Value> + Sync)| -> Result<Value> {
            if let Some(repo) = &one {
                return on_one(repo, &|g| ask(g));
            }
            let (answers, missing) = on_all(ask)?;
            every::merge(answers, missing, limit)
        };
        let place = |target: &str, ask: &(dyn Fn(&Graph<'_>) -> Result<Value> + Sync)| -> Result<Value> {
            if let Some(repo) = &one {
                return on_one(repo, &|g| ask(g));
            }
            let (answers, missing) = on_all(ask)?;
            every::first(answers, &missing, target)
        };
        let (result, show): (Value, fn(&Value) -> String) = match name {
            "codegraph_status" => match one.or(own.clone()) {
                Some(repo) => (Graph::new(&self.open(&repo, false)?)?.status(&repo.db)?, format::status),
                None => (every::status(&every::repos(None)), format::status_all),
            },
            "codegraph_find" => {
                let (query, limit) = (need("query")?, limit(20));
                (list(limit, &|g| g.find(query, text(args, "kind"), limit))?, format::find)
            }
            "codegraph_callers" => {
                let (symbol, limit) = (need("symbol")?, limit(30));
                (list(limit, &|g| g.callers(symbol, number(args, "depth", 1), limit))?, format::callers)
            }
            "codegraph_blast" => {
                let target = text(args, "relpath")
                    .or_else(|| text(args, "target"))
                    .ok_or_else(|| anyhow!("missing argument: relpath or target"))?;
                (place(target, &|g| g.blast(target, number(args, "depth", 2), limit(40)))?, format::blast)
            }
            "codegraph_slice" => {
                let target = need("target")?;
                let (context, callers, lines) =
                    (number(args, "context", 2) as u32, number(args, "with_callers", 5), number(args, "max_lines", 400));
                (place(target, &|g| g.slice(target, context, callers, args["full"] == true, lines))?, format::slice)
            }
            "codegraph_reindex" => {
                let extra: &[&str] = if args["full"] == true { &["--full"] } else { &[] };
                match one.or(own.clone()) {
                    Some(repo) => (run_index(&repo, extra)?, format::index),
                    None => {
                        every::index(extra)?;
                        (every::status(&every::repos(None)), format::status_all)
                    }
                }
            }
            other => return python::run(other.trim_start_matches("codegraph_"), args),
        };
        Ok(if args["format"] == "json" { result.to_string() } else { show(&result) })
    }

    /// One JSON-RPC message -> its answer, or None for a notification.
    pub fn handle(&self, msg: &Value) -> Option<Value> {
        if !msg.is_object() {
            return Some(error(&Value::Null, -32600, "Invalid Request"));
        }
        let method = msg["method"].as_str()?;
        let params = &msg["params"];
        let id = msg.get("id")?;
        let result = match method {
            "initialize" => {
                let wanted = params["protocolVersion"].as_str().unwrap_or("");
                json!({
                    "protocolVersion": if PROTOCOLS.contains(&wanted) { wanted } else { PROTOCOLS[0] },
                    "capabilities": {"tools": {"listChanged": false}},
                    "serverInfo": {"name": "siso-codegraph", "version": env!("CARGO_PKG_VERSION")},
                    "instructions": "Code graph of every listed repo, and of any other checkout by path. Use codegraph_find / codegraph_slice instead of grepping and reading whole files; pass cwd when editing in a worktree so line numbers are fresh; codegraph_callers and codegraph_blast before changing shared code.",
                })
            }
            "ping" => json!({}),
            "tools/list" => json!({"tools": tools()}),
            "resources/list" => json!({"resources": []}),
            "prompts/list" => json!({"prompts": []}),
            "tools/call" => {
                let name = params["name"].as_str().unwrap_or("");
                if !tools().as_array().is_some_and(|t| t.iter().any(|t| t["name"] == name)) {
                    return Some(error(id, -32602, &format!("Unknown tool: {name}")));
                }
                let answer = catch_unwind(AssertUnwindSafe(|| self.call(name, &params["arguments"])));
                let (text, failed) = match answer {
                    Ok(Ok(text)) => (text, false),
                    Ok(Err(e)) => (format!("error: {e:#}"), true),
                    Err(_) => ("error: this call crashed; see the server log".to_string(), true),
                };
                json!({"content": [{"type": "text", "text": text}], "isError": failed})
            }
            _ => return Some(error(id, -32601, &format!("Method not found: {method}"))),
        };
        Some(json!({"jsonrpc": "2.0", "id": id, "result": result}))
    }
}

fn error(id: &Value, code: i32, message: &str) -> Value {
    json!({"jsonrpc": "2.0", "id": id, "error": {"code": code, "message": message}})
}

/// The next message and whether it came with a `Content-Length` header; None at the end of input.
fn read_message(input: &mut impl BufRead) -> io::Result<Option<(Vec<u8>, bool)>> {
    let too_long = || io::Error::new(io::ErrorKind::InvalidData, "message too long");
    loop {
        let mut line = Vec::new();
        input.by_ref().take(MAX_MESSAGE as u64 + 1).read_until(b'\n', &mut line)?;
        if line.is_empty() {
            return Ok(None);
        }
        if line.len() > MAX_MESSAGE {
            return Err(too_long());
        }
        let body = line.trim_ascii();
        if body.is_empty() {
            continue;
        }
        if !body.get(..15).is_some_and(|h| h.eq_ignore_ascii_case(b"content-length:")) {
            return Ok(Some((body.to_vec(), false)));
        }
        let length = std::str::from_utf8(&body[15..]).ok().and_then(|n| n.trim().parse::<usize>().ok());
        let length = length.filter(|n| *n <= MAX_MESSAGE).ok_or_else(too_long)?;
        loop {
            let mut header = Vec::new();
            if input.read_until(b'\n', &mut header)? == 0 || header.trim_ascii().is_empty() {
                break;
            }
        }
        let mut body = vec![0; length];
        input.read_exact(&mut body)?;
        return Ok(Some((body, true)));
    }
}

/// An answer goes back framed the way its question came.
fn write_message(out: &mut impl Write, body: &[u8], framed: bool) -> io::Result<()> {
    let mut data = Vec::with_capacity(body.len() + 32);
    if framed {
        write!(data, "Content-Length: {}\r\n\r\n", body.len())?;
    }
    data.extend_from_slice(body);
    if !framed {
        data.push(b'\n');
    }
    out.write_all(&data)?;
    out.flush()
}

fn answer(server: &Server, body: &[u8]) -> Option<Value> {
    match serde_json::from_slice::<Value>(body) {
        Ok(Value::Array(batch)) => {
            let answers: Vec<Value> = batch.iter().filter_map(|m| server.handle(m)).collect();
            (!answers.is_empty()).then(|| Value::Array(answers))
        }
        Ok(msg) => server.handle(&msg),
        Err(_) => Some(error(&Value::Null, -32700, "Parse error")),
    }
}

/// Answer until the input ends. Questions already asked are still answered then.
pub fn serve(input: &mut impl BufRead, out: impl Write + Send) -> Result<()> {
    let (server, out) = (Server::default(), Mutex::new(out));
    thread::scope(|all| {
        while let Some((body, framed)) = read_message(input)? {
            let (server, out) = (&server, &out);
            all.spawn(move || {
                if let Some(answer) = answer(server, &body) {
                    // whoever asked may be gone
                    let _ = write_message(&mut *out.lock().unwrap(), answer.to_string().as_bytes(), framed);
                }
            });
        }
        Ok(())
    })
}
