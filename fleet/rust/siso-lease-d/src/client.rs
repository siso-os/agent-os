//! `RemoteStore` of `leases.py`: asks the shared list, once more when it does not answer, and never writes a local one.
use crate::json::{obj, parse, Value};
use crate::server::resolve_token;
use crate::store::with_scope;
use crate::util::{env, expand_user, fail, float, short_id, strip, Error, Kind, Result};
use std::io::{Read, Write};
use std::net::{TcpStream, ToSocketAddrs};
use std::time::Duration;

const DEFAULT_TIMEOUT_S: f64 = 2.5;
const CLIENT_CONFIG: &str = "~/.config/siso-control/lease-client.json";
const UNREACHABLE: &str = "The claims server on the Mini did not answer. Nothing was recorded. \
                           Carry on, and claim again when it is back.";

pub struct Remote {
    host: String,
    port: u16,
    base: String,
    shown: String,
    token: Option<String>,
    expected: Option<String>,
    timeout: Duration,
}

/// What the command line gives; every field may be left out.
#[derive(Default, Clone)]
pub struct Options {
    pub db: Option<String>,
    pub url: Option<String>,
    pub token_file: Option<String>,
    pub expected_coordinator: Option<String>,
}

fn split_urls(value: &Value) -> Vec<String> {
    let clean = |u: String| strip(&u).trim_end_matches('/').to_string();
    let items: Vec<String> = match value {
        v if !v.truthy() => Vec::new(),
        Value::Arr(items) => items.iter().map(|v| clean(v.text())).collect(),
        other => other.text().split(',').map(|u| clean(u.to_string())).collect(),
    };
    items.into_iter().filter(|u| !u.is_empty()).collect()
}

fn load_config() -> Result<Value> {
    let named = std::env::var("SISO_LEASE_CONFIG").ok();
    let path = match &named {
        Some(p) if ["", "0", "none", "off", "false"].contains(&strip(p).to_lowercase().as_str()) => return Ok(Value::Null),
        Some(p) => expand_user(p),
        None if env("SISO_LEASE_DB").is_some() => return Ok(Value::Null),
        None => expand_user(CLIENT_CONFIG),
    };
    if !std::path::Path::new(&path).is_file() {
        return if named.is_some() { fail(503, format!("lease client config not found: {path}")) } else { Ok(Value::Null) };
    }
    let raw = std::fs::read(&path).or_else(|e| fail(503, format!("invalid lease client config {path}: {e}")))?;
    match parse(&raw) {
        Some(config @ Value::Obj(_)) => Ok(config),
        Some(_) => fail(503, format!("lease client config {path} must be a JSON object")),
        None => fail(503, format!("invalid lease client config {path}: not JSON")),
    }
}

/// The server to ask, or the local file that was asked for by name.
pub enum Target {
    Remote(Remote),
    Local(String),
}

pub fn target(options: &Options) -> Result<Target> {
    let given = |v: &Option<String>| v.clone().filter(|v| !v.is_empty());
    let db = given(&options.db);
    let config = if db.is_some() { Value::Null } else { load_config()? };
    let sources = [
        options.url.clone().into(),
        env("SISO_LEASE_URL").into(),
        env("SISO_LEASE_URLS").into(),
        config.get("urls").clone(),
        config.get("url").clone(),
    ];
    let Some(url) = sources.iter().find_map(|s| split_urls(s).into_iter().next()) else {
        return match db.or_else(|| env("SISO_LEASE_DB")) {
            Some(path) => Ok(Target::Local(path)),
            None => fail(
                503,
                format!(
                    "this machine is not connected to the shared claims server ({} not found and SISO_LEASE_URL is \
                     unset). Connect it by creating {CLIENT_CONFIG} with url and token_file (or setting SISO_LEASE_URL), \
                     or pass --db / SISO_LEASE_DB for an explicit local store.",
                    expand_user(CLIENT_CONFIG)
                ),
            ),
        };
    };
    let of_config = |key: &str| Some(config.get(key)).filter(|v| v.truthy()).map(Value::text);
    let token_file = given(&options.token_file).or_else(|| of_config("token_file"));
    let expected =
        given(&options.expected_coordinator).or_else(|| env("SISO_LEASE_COORDINATOR_ID")).or_else(|| of_config("expected_coordinator"));
    let seconds = match env("SISO_LEASE_TIMEOUT_S").or_else(|| of_config("timeout_s")) {
        Some(text) => float(&text).filter(|s| *s > 0.0 && *s < 1e6),
        None => Some(DEFAULT_TIMEOUT_S),
    };
    let Some(seconds) = seconds else { return fail(400, "the lease timeout is not a number of seconds") };
    Remote::new(&url, resolve_token(token_file.as_deref())?, expected, Duration::from_secs_f64(seconds)).map(Target::Remote)
}

impl Remote {
    pub fn new(url: &str, token: Option<String>, expected: Option<String>, timeout: Duration) -> Result<Remote> {
        let Some(rest) = url.strip_prefix("http://") else {
            return fail(400, format!("only http:// lease server URLs are supported, not {}", url.split("://").next().unwrap_or("")));
        };
        let (place, path) = rest.split_once('/').unwrap_or((rest, ""));
        let place = place.rsplit_once('@').map_or(place, |(_, p)| p);
        let (host, port) = match place.rsplit_once(':') {
            Some((host, port)) if !port.contains(']') => (host, port.parse().ok()),
            _ => (place, Some(80)),
        };
        let Some(port) = port.filter(|_| !host.is_empty()) else { return fail(400, "invalid lease server URL") };
        if url.chars().chain(token.iter().flat_map(|t| t.chars())).any(|c| c.is_control() || c as u32 > 255) {
            return fail(400, "the lease server URL or token has a character that cannot be sent");
        }
        let expected = expected.map(|e| strip(&e).to_string()).filter(|e| !e.is_empty());
        Ok(Remote {
            host: host.trim_matches(['[', ']']).to_string(),
            port,
            base: if path.is_empty() { String::new() } else { format!("/{path}") },
            shown: format!("http://{place}").to_lowercase(),
            token,
            expected,
            timeout,
        })
    }

    fn talk(&self, method: &str, path: &str, body: &str) -> std::io::Result<Vec<u8>> {
        let mut last = std::io::Error::other("no address");
        for address in (self.host.as_str(), self.port).to_socket_addrs()? {
            let mut stream = match TcpStream::connect_timeout(&address, self.timeout) {
                Ok(stream) => stream,
                Err(e) => {
                    last = e;
                    continue;
                }
            };
            stream.set_nodelay(true)?;
            stream.set_read_timeout(Some(self.timeout))?;
            stream.set_write_timeout(Some(self.timeout))?;
            let mut out = format!(
                "{method} {}{path} HTTP/1.1\r\nHost: {}\r\nConnection: close\r\nContent-Type: application/json\r\n",
                self.base,
                self.shown.trim_start_matches("http://")
            );
            if method == "POST" {
                out += &format!("Content-Length: {}\r\n", body.len());
            }
            if let Some(token) = &self.token {
                out += &format!("Authorization: Bearer {token}\r\n");
            }
            out += "\r\n";
            out += body;
            // Headers are Latin-1; the body is ASCII already.
            stream.write_all(&out.chars().map(|c| c as u8).collect::<Vec<u8>>())?;
            let mut raw = Vec::with_capacity(16 * 1024);
            stream.read_to_end(&mut raw)?;
            return Ok(raw);
        }
        Err(last)
    }

    /// One question, one answer: the status and the JSON.
    pub fn ask(&self, method: &str, path: &str, body: Option<&Value>) -> Result<(u16, Value)> {
        let transient = |why: String| Error { status: 503, message: why, kind: Kind::Transient };
        let raw = self
            .talk(method, path, &body.map(Value::dump).unwrap_or_default())
            .map_err(|e| transient(format!("lease server unreachable at {}: {e}", self.shown)))?;
        let cut = raw.windows(4).position(|w| w == b"\r\n\r\n").ok_or_else(|| transient("no HTTP answer".into()))?;
        let head = String::from_utf8_lossy(&raw[..cut]).into_owned();
        let status: Option<u16> = head.split_whitespace().nth(1).and_then(|s| s.parse().ok());
        let status = status.ok_or_else(|| transient("no HTTP status".into()))?;
        let length = head.lines().filter_map(|l| l.split_once(':')).find(|(k, _)| k.eq_ignore_ascii_case("content-length"));
        let length = length.and_then(|(_, v)| v.trim().parse().ok()).unwrap_or(raw.len() - cut - 4);
        let answer = raw.get(cut + 4..cut + 4 + length).and_then(parse);
        match (status, answer) {
            (200..=299, None) => Err(transient("the answer was cut short".into())),
            (_, answer) => Ok((status, answer.unwrap_or(Value::Null))),
        }
    }

    fn once(&self, method: &str, path: &str, body: Option<&Value>) -> Result<Value> {
        let (status, answer) = self.ask(method, path, body)?;
        if !(200..300).contains(&status) && !(status == 409 && answer.get("status").str() == Some("conflict")) {
            let error = answer.get("error");
            let message = if error.truthy() { error.text() } else { format!("HTTP {status}") };
            let kind = if (500..600).contains(&status) { Kind::Transient } else { Kind::Lease };
            return Err(Error { status, message, kind });
        }
        if let (Some(expected), Value::Obj(_)) = (&self.expected, &answer) {
            let from = answer.get("coordinator");
            let either = |a: &Value, b: &Value| if a.truthy() { a.clone() } else { b.clone() };
            let id = either(from.get("id"), answer.get("coordinator_id"));
            let machine = either(from.get("machine"), answer.get("machine"));
            if id.str() != Some(expected) && machine.str() != Some(expected) {
                let want = Value::from(expected.as_str()).repr();
                let got = format!("got id={} machine={}", id.repr(), machine.repr());
                return fail(503, format!("coordinator identity mismatch at {}: expected {want}, {got}", self.shown));
            }
        }
        Ok(answer)
    }

    fn call(&self, method: &str, path: &str, body: Option<&Value>) -> Result<Value> {
        let retry = |e: Error| if e.kind == Kind::Transient { self.once(method, path, body) } else { Err(e) };
        match self.once(method, path, body).or_else(retry) {
            Err(Error { kind: Kind::Transient, .. }) => fail(503, UNREACHABLE),
            other => other,
        }
    }

    pub fn dispatch(&self, op: &str, mut payload: Value) -> Result<Value> {
        if op == "claim" && !payload.get("id").truthy() {
            let id = short_id().or_else(|e| fail(503, format!("no random numbers: {e}")))?;
            payload.set("id", format!("ls-{id}")); // so that asking a second time cannot claim twice
        }
        let answer = if op == "list" {
            let mut asked = Vec::new();
            if payload.get("repo").truthy() {
                asked.push(format!("repo={}", quote(&payload.get("repo").text())));
            }
            if payload.get("include_expired").truthy() {
                asked.push("include_expired=1".into());
            }
            let query = if asked.is_empty() { String::new() } else { format!("?{}", asked.join("&")) };
            self.call("GET", &format!("/leases{query}"), None)?
        } else {
            if let Some(expected) = &self.expected {
                if !payload.has("expected_coordinator") {
                    payload.set("expected_coordinator", expected.as_str());
                }
            }
            self.call("POST", &format!("/{op}"), Some(&payload))?
        };
        let mut coordinator = obj([("kind", "http".into()), ("url", self.shown.as_str().into())]);
        for key in ["id", "machine", "bind_scope"] {
            let value = answer.get("coordinator").get(key);
            if value.truthy() {
                coordinator.set(key, value.text().chars().take(80).collect::<String>());
            }
        }
        let scope = obj([
            ("scope", "shared_remote".into()),
            ("shared", true.into()),
            ("authoritative", true.into()),
            ("coordinator", coordinator),
        ]);
        Ok(with_scope(answer, scope))
    }

    pub fn health(&self) -> Result<Value> {
        let mut answer = self.call("GET", "/health", None)?;
        for (key, value) in [("scope", "shared_remote".into()), ("shared", true.into()), ("url", self.shown.as_str().into())] {
            if !answer.has(key) {
                answer.set(key, Value::clone(&value));
            }
        }
        Ok(answer)
    }
}

/// `urllib.parse.quote(s, safe="")`
fn quote(s: &str) -> String {
    let plain = |b: u8| b.is_ascii_alphanumeric() || b"_.-~".contains(&b);
    s.bytes().map(|b| if plain(b) { (b as char).to_string() } else { format!("%{b:02X}") }).collect()
}
