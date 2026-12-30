//! The HTTP side. Each worker accepts a connection and answers it itself; when the last idle one gets work it starts
//! another, so a slow caller holds up nobody.
use crate::json::{obj, parse, Value};
use crate::store::{with_scope, Store};
use crate::util::{env, expand_user, fail, hostname, iso, now, strip, Error, Kind, Result};
use std::io::{ErrorKind, Read, Write};
use std::os::fd::AsRawFd;
use std::net::{IpAddr, Shutdown, TcpListener, TcpStream};
use std::sync::atomic::{AtomicUsize, Ordering::SeqCst};
use std::sync::Arc;
use std::time::{Duration, Instant};

pub const SERVICE: &str = "siso-lease-plane";
pub const DEFAULT_PORT: u16 = 18441;
const MAX_BODY: usize = 64 * 1024;
const MAX_HEAD: usize = 64 * 1024;
const WAITING: i32 = 1024;
const IDLE: usize = 16;
const MOST_WORKERS: usize = 512;
/// How long one request may take to arrive.
const PATIENCE: Duration = Duration::from_secs(10);

pub fn bind_scope(host: &str) -> &'static str {
    if host == "localhost" {
        return "loopback";
    }
    match host.trim_matches(['[', ']']).parse::<IpAddr>() {
        Ok(ip) if ip.is_loopback() => "loopback",
        Ok(IpAddr::V4(ip)) if ip.octets()[0] == 100 && ip.octets()[1] & 0xc0 == 64 => "tailscale",
        Ok(IpAddr::V6(ip)) if ip.segments()[..3] == [0xfd7a, 0x115c, 0xa1e0] => "tailscale",
        _ => "disallowed",
    }
}

pub fn resolve_bind_host(host: &str) -> Result<String> {
    let host = strip(if host.is_empty() { "127.0.0.1" } else { host });
    if !host.eq_ignore_ascii_case("tailscale") {
        return Ok(host.to_string());
    }
    if let Some(ip) = env("SISO_TAILSCALE_IP").map(|ip| strip(&ip).to_string()).filter(|ip| !ip.is_empty()) {
        if bind_scope(&ip) != "tailscale" {
            return fail(403, format!("SISO_TAILSCALE_IP is not a valid Tailscale IP: {}", Value::from(ip).repr()));
        }
        return Ok(ip);
    }
    let out = std::process::Command::new("tailscale").args(["ip", "-4"]).output();
    let out = out.or_else(|e| fail(503, format!("cannot resolve Tailscale IP: {e}")))?;
    match String::from_utf8_lossy(&out.stdout).lines().map(strip).find(|ip| bind_scope(ip) == "tailscale") {
        Some(ip) => Ok(ip.to_string()),
        None => fail(503, "no active Tailscale IPv4 found; bring up Tailscale or bind 127.0.0.1"),
    }
}

fn read_token_file(path: &str) -> Result<String> {
    let path = expand_user(path);
    let raw = match std::fs::read_to_string(&path) {
        Ok(raw) => raw,
        Err(e) => {
            let why = e.to_string();
            return fail(403, format!("cannot read lease token file {path}: {}", why.split(" (os error").next().unwrap_or("")));
        }
    };
    for line in raw.lines().map(strip).filter(|l| !l.is_empty() && !l.starts_with('#')) {
        let token = match line.split_once('=') {
            Some((key, value)) => {
                let known = ["SISO_CONTROL_TOKEN", "SISO_LEASE_TOKEN", "TOKEN", "BEARER_TOKEN"];
                if !known.contains(&strip(key)) {
                    continue;
                }
                strip(value).trim_matches(['\'', '"'])
            }
            None => line,
        };
        if !token.is_empty() {
            return Ok(token.to_string());
        }
    }
    fail(403, format!("lease token file {path} is empty"))
}

pub fn resolve_token(token_file: Option<&str>) -> Result<Option<String>> {
    if let Some(token) = env("SISO_CONTROL_TOKEN") {
        return Ok(Some(strip(&token).to_string()));
    }
    match token_file.filter(|f| !f.is_empty()).map(str::to_string).or_else(|| env("SISO_CONTROL_TOKEN_FILE")) {
        Some(file) => read_token_file(&file).map(Some),
        None => Ok(None),
    }
}

pub struct Server {
    store: Store,
    /// The whole `Authorization` value that opens the door, or nothing when none is needed.
    expected: Option<Vec<u8>>,
    scope: &'static str,
    idle: AtomicUsize,
    workers: AtomicUsize,
}

impl Server {
    pub fn bind(store: Store, host: &str, port: u16, token: Option<String>) -> Result<(TcpListener, Arc<Server>)> {
        let host = resolve_bind_host(host)?;
        let scope = bind_scope(&host);
        let token = token.filter(|t| !t.is_empty());
        if scope != "loopback" && token.is_none() {
            return fail(403, "refusing to bind non-loopback address without SISO_CONTROL_TOKEN");
        }
        if scope == "disallowed" {
            return fail(
                403,
                format!(
                    "refusing to bind non-loopback/non-Tailscale host {}; bind loopback or a Tailscale IP \
                     (100.64.0.0/10, fd7a:115c:a1e0::/48)",
                    Value::from(host).repr()
                ),
            );
        }
        let listener = TcpListener::bind((host.trim_matches(['[', ']']), port))
            .or_else(|e| fail(503, format!("cannot listen on {host}:{port}: {e}")))?;
        // The library lets 128 callers wait to be let in; with more, some are dropped and try again 0.2 s later.
        extern "C" {
            fn listen(socket: i32, waiting: i32) -> i32;
        }
        // SAFETY: the socket is open and listening already; asking again only sets the number.
        unsafe { listen(listener.as_raw_fd(), WAITING) };
        let expected = token.map(|t| format!("Bearer {t}").into_bytes());
        let (idle, workers) = (AtomicUsize::new(0), AtomicUsize::new(0));
        Ok((listener, Arc::new(Server { store, expected, scope, idle, workers })))
    }

    pub fn coordinator_id(&self) -> &str {
        &self.store.coordinator_id
    }

    pub fn db_path(&self) -> &str {
        &self.store.db_path
    }

    /// Answers until the process ends.
    pub fn run(self: Arc<Self>, listener: TcpListener) {
        let listener = Arc::new(listener);
        for _ in 0..IDLE {
            self.start_worker(&listener);
        }
        loop {
            std::thread::sleep(Duration::from_secs(1));
            self.store.tidy();
        }
    }

    fn start_worker(self: &Arc<Self>, listener: &Arc<TcpListener>) {
        if self.workers.fetch_add(1, SeqCst) >= MOST_WORKERS {
            self.workers.fetch_sub(1, SeqCst);
            return;
        }
        self.idle.fetch_add(1, SeqCst);
        let (me, ear) = (self.clone(), listener.clone());
        let started = std::thread::Builder::new().stack_size(512 * 1024).spawn(move || me.work(&ear));
        if started.is_err() {
            self.idle.fetch_sub(1, SeqCst);
            self.workers.fetch_sub(1, SeqCst);
        }
    }

    fn work(self: Arc<Self>, listener: &Arc<TcpListener>) {
        loop {
            let stream = match listener.accept() {
                Ok((stream, _)) => stream,
                Err(e) => {
                    if !matches!(e.kind(), ErrorKind::Interrupted | ErrorKind::ConnectionAborted) {
                        std::thread::sleep(Duration::from_millis(10)); // out of file handles, most likely
                    }
                    continue;
                }
            };
            if self.idle.fetch_sub(1, SeqCst) == 1 {
                self.start_worker(listener);
            }
            // A fault in one answer must not cost a worker.
            let _ = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| self.serve(stream)));
            if self.idle.fetch_add(1, SeqCst) >= IDLE {
                self.idle.fetch_sub(1, SeqCst);
                self.workers.fetch_sub(1, SeqCst);
                return;
            }
        }
    }

    fn serve(&self, mut stream: TcpStream) {
        let _ = stream.set_nodelay(true);
        let _ = stream.set_write_timeout(Some(PATIENCE));
        let until = Instant::now() + PATIENCE;
        let Some(mut request) = read_head(&mut stream, until) else { return };
        let (status, answer) = self.answer(&mut request, &mut stream, until);
        let body = answer.dump();
        let out = format!(
            "HTTP/1.0 {status} {}\r\nServer: {SERVICE}\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
            reason(status),
            body.len()
        );
        if stream.write_all(out.as_bytes()).is_err() || request.missing() == 0 {
            return;
        }
        // Closing on unread input would reset the connection and could destroy the answer on its way.
        let _ = stream.shutdown(Shutdown::Write);
        let mut left = request.missing().min(MAX_BODY * 16);
        while left > 0 {
            match read_some(&mut stream, until) {
                Some(chunk) => left = left.saturating_sub(chunk.len()),
                None => return,
            }
        }
    }

    fn answer(&self, request: &mut Request, stream: &mut TcpStream, until: Instant) -> (u16, Value) {
        let plain = |status: u16, message: &str| (status, obj([("error", message.into())]));
        if request.too_large {
            return plain(431, "headers too large");
        }
        if !matches!(request.method.as_str(), "GET" | "POST") {
            return plain(501, "unsupported method");
        }
        if !self.authed(request) {
            return plain(401, "unauthorized");
        }
        let (path, query) = request.target.split_once('?').unwrap_or((&request.target, ""));
        if request.method == "GET" {
            return match path {
                "/health" => (200, self.health()),
                "/leases" => {
                    let mut asked = obj([("repo", Value::Null), ("include_expired", false.into())]);
                    for (key, value) in query.split('&').filter_map(|kv| kv.split_once('=')) {
                        match key {
                            "repo" => asked.set("repo", unquote(value)),
                            "include_expired" => asked.set("include_expired", unquote(value) == "1"),
                            _ => {}
                        }
                    }
                    self.handle("list", asked)
                }
                _ => plain(404, "not found"),
            };
        }
        let op = path.trim_start_matches('/').to_string();
        if !matches!(op.as_str(), "claim" | "check" | "release" | "heartbeat") {
            return plain(404, "not found");
        }
        let Some(length) = request.length else { return plain(400, "invalid JSON") };
        if length > MAX_BODY {
            return plain(413, "body too large");
        }
        while request.missing() > 0 {
            match read_some(stream, until) {
                Some(chunk) => request.body.extend(chunk),
                None => return plain(400, "invalid JSON"),
            }
        }
        let body = &request.body[..length];
        match parse(if body.is_empty() { b"{}" } else { body }) {
            Some(payload @ Value::Obj(_)) => self.handle(&op, payload),
            Some(payload) if !payload.truthy() => self.handle(&op, Value::Obj(Vec::new())),
            Some(_) => plain(400, "bad request: TypeError"),
            None => plain(400, "invalid JSON"),
        }
    }

    fn authed(&self, request: &Request) -> bool {
        let Some(want) = &self.expected else { return true };
        let got = &request.authorization;
        // Looks at every byte whatever it finds, so that the time taken does not tell how much was right.
        let mut wrong = usize::from(got.len() != want.len());
        for (n, byte) in want.iter().enumerate() {
            wrong |= std::hint::black_box(usize::from(got.get(n).copied().unwrap_or(0) ^ byte));
        }
        std::hint::black_box(wrong) == 0
    }

    fn coordinator(&self) -> Value {
        obj([
            ("kind", "http".into()),
            ("service", SERVICE.into()),
            ("id", self.coordinator_id().into()),
            ("machine", hostname().into()),
            ("bind_scope", self.scope.into()),
        ])
    }

    fn health(&self) -> Value {
        obj([
            ("status", "ok".into()),
            ("service", SERVICE.into()),
            ("coordinator_id", self.coordinator_id().into()),
            ("machine", hostname().into()),
            ("bind_scope", self.scope.into()),
            ("coordinator", self.coordinator()),
            ("now", iso(now()).into()),
        ])
    }

    fn handle(&self, op: &str, payload: Value) -> (u16, Value) {
        let expected = payload.get("expected_coordinator");
        if expected.truthy() && expected.str().is_none_or(|e| e != self.coordinator_id() && e != hostname()) {
            let own = Value::from(self.coordinator_id()).repr();
            let error = format!("coordinator identity mismatch: expected {}, got {own}", expected.repr());
            return (409, obj([("error", error.into()), ("coordinator", self.coordinator())]));
        }
        match self.store.dispatch(op, &payload, None) {
            Ok(answer) => {
                let scope = obj([
                    ("scope", "shared_remote".into()),
                    ("shared", true.into()),
                    ("authoritative", true.into()),
                    ("coordinator", self.coordinator()),
                ]);
                let answer = with_scope(answer, scope);
                (if answer.get("status").str() == Some("conflict") { 409 } else { 200 }, answer)
            }
            Err(Error { status, message, kind: Kind::Bad }) => (status, obj([("error", message.into())])),
            Err(e) => (e.status, obj([("error", e.message.into()), ("coordinator", self.coordinator())])),
        }
    }
}

struct Request {
    method: String,
    target: String,
    authorization: Vec<u8>,
    /// Nothing when the header is there and is not a length.
    length: Option<usize>,
    body: Vec<u8>,
    too_large: bool,
}

impl Request {
    fn missing(&self) -> usize {
        self.length.unwrap_or(0).saturating_sub(self.body.len())
    }
}

fn read_some(stream: &mut TcpStream, until: Instant) -> Option<Vec<u8>> {
    let left = until.checked_duration_since(Instant::now()).filter(|d| !d.is_zero())?;
    stream.set_read_timeout(Some(left)).ok()?;
    let mut chunk = [0u8; 16 * 1024];
    loop {
        match stream.read(&mut chunk) {
            Ok(0) => return None,
            Ok(n) => return Some(chunk[..n].to_vec()),
            Err(e) if e.kind() == ErrorKind::Interrupted => {}
            Err(_) => return None,
        }
    }
}

/// Nothing when the caller went away before it had asked anything.
fn read_head(stream: &mut TcpStream, until: Instant) -> Option<Request> {
    let mut raw = Vec::new();
    let (mut seen, mut too_large) = (0, false);
    let (head, body) = loop {
        raw.extend(read_some(stream, until)?);
        if let Some((end, next)) = end_of_head(&raw, seen) {
            break (end, next);
        }
        if raw.len() > MAX_HEAD {
            too_large = true;
            break (raw.len(), raw.len());
        }
        seen = raw.len().saturating_sub(3);
    };
    // Headers are Latin-1, one byte per character.
    let head_text: String = raw[..head].iter().map(|b| *b as char).collect();
    let mut lines = head_text.split('\n').map(|l| l.trim_end_matches('\r'));
    let mut first = lines.next().unwrap_or("").split_whitespace().map(str::to_string);
    let (method, target) = (first.next().unwrap_or_default(), first.next().unwrap_or_default());
    let target = if target.starts_with("//") { format!("/{}", target.trim_start_matches('/')) } else { target };
    let mut request =
        Request { method, target, authorization: Vec::new(), length: Some(0), body: raw.split_off(body), too_large };
    let (mut authorized, mut measured) = (false, false);
    for (name, value) in lines.filter_map(|l| l.split_once(':')) {
        let value = value.trim_start_matches([' ', '\t']);
        if name.eq_ignore_ascii_case("authorization") && !authorized {
            authorized = true;
            request.authorization = value.as_bytes().to_vec();
        } else if name.eq_ignore_ascii_case("content-length") && !measured {
            measured = true;
            request.length = if value.is_empty() { Some(0) } else { value.trim().parse().ok() };
        }
    }
    Some(request)
}

fn end_of_head(raw: &[u8], from: usize) -> Option<(usize, usize)> {
    (from..raw.len()).find_map(|at| match &raw[at..] {
        [b'\r', b'\n', b'\r', b'\n', ..] => Some((at, at + 4)),
        [b'\n', b'\n', ..] => Some((at, at + 2)),
        _ => None,
    })
}

/// `urllib.parse.unquote`
fn unquote(s: &str) -> String {
    let raw = s.as_bytes();
    let (mut out, mut at) = (Vec::with_capacity(raw.len()), 0);
    while at < raw.len() {
        let pair = raw.get(at + 1..at + 3).filter(|p| raw[at] == b'%' && p.iter().all(u8::is_ascii_hexdigit));
        let byte = pair.and_then(|p| std::str::from_utf8(p).ok()).and_then(|p| u8::from_str_radix(p, 16).ok());
        out.push(byte.unwrap_or(raw[at]));
        at += if byte.is_some() { 3 } else { 1 };
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn reason(status: u16) -> &'static str {
    match status {
        200 => "OK",
        400 => "Bad Request",
        401 => "Unauthorized",
        403 => "Forbidden",
        404 => "Not Found",
        409 => "Conflict",
        413 => "Request Entity Too Large",
        431 => "Request Header Fields Too Large",
        501 => "Not Implemented",
        503 => "Service Unavailable",
        _ => "Error",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn where_it_may_listen() {
        for (host, want) in [
            ("127.0.0.1", "loopback"),
            ("localhost", "loopback"),
            ("[::1]", "loopback"),
            ("fd7a:115c:a1e0::1", "tailscale"),
            ("0.0.0.0", "disallowed"),
            ("::", "disallowed"),
            ("example.com", "disallowed"),
            ("", "disallowed"),
        ] {
            assert_eq!(bind_scope(host), want, "{host}");
        }
        for (second, want) in [(63, "disallowed"), (64, "tailscale"), (127, "tailscale"), (128, "disallowed")] {
            assert_eq!(bind_scope(&std::net::Ipv4Addr::from([100, second, 1, 1]).to_string()), want);
        }
    }

    #[test]
    fn unquotes() {
        assert_eq!(unquote("acme%2Fapp%C3%A9+%zz%4"), "acme/app\u{e9}+%zz%4");
    }
}
