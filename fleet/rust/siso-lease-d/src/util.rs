//! Small pieces of Python's standard library that the wire format depends on.
use std::ffi::c_char;
use std::io::Read;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, PartialEq)]
pub enum Kind {
    /// `LeaseError`: the message is for the caller.
    Lease,
    /// The other side did not answer; asking once more may help.
    Transient,
    /// Python's ValueError, TypeError and sqlite3.Error; the message is the name of the class.
    Bad,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Error {
    pub status: u16,
    pub message: String,
    pub kind: Kind,
}

pub type Result<T> = std::result::Result<T, Error>;

pub fn fail<T>(status: u16, message: impl Into<String>) -> Result<T> {
    Err(Error { status, message: message.into(), kind: Kind::Lease })
}

pub fn bad(class: &str) -> Error {
    Error { status: 400, message: format!("bad request: {class}"), kind: Kind::Bad }
}

pub fn env(name: &str) -> Option<String> {
    std::env::var(name).ok().filter(|v| !v.is_empty())
}

/// `str.strip()`: Python also counts the four separators below as space.
pub fn strip(s: &str) -> &str {
    s.trim_matches(|c: char| c.is_whitespace() || ('\x1c'..='\x1f').contains(&c))
}

/// `float(text)`: spaces around it and single underscores between digits are fine.
pub fn float(text: &str) -> Option<f64> {
    let text = strip(text);
    let digit = |b: Option<&u8>| b.is_some_and(u8::is_ascii_digit);
    let raw = text.as_bytes();
    if (0..raw.len()).any(|n| raw[n] == b'_' && !(n > 0 && digit(raw.get(n - 1)) && digit(raw.get(n + 1)))) {
        return None;
    }
    text.replace('_', "").parse().ok()
}

pub fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64())
}

/// `time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))`
pub fn iso(ts: f64) -> String {
    let ts = ts.floor() as i64;
    let (days, secs) = (ts.div_euclid(86_400), ts.rem_euclid(86_400));
    // Days to a date in the calendar that starts on 1 March, 400 years at a time.
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097);
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let (day, month) = (doy - (153 * mp + 2) / 5 + 1, if mp < 10 { mp + 3 } else { mp - 9 });
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!("{year:04}-{month:02}-{day:02}T{:02}:{:02}:{:02}Z", secs / 3600, secs / 60 % 60, secs % 60)
}

pub fn hostname() -> String {
    extern "C" {
        fn gethostname(name: *mut c_char, len: usize) -> i32;
    }
    let mut buf = [0u8; 256];
    // SAFETY: the buffer is ours and one byte longer than the length given, so it always ends in a zero.
    if unsafe { gethostname(buf.as_mut_ptr().cast(), buf.len() - 1) } != 0 {
        return "localhost".into();
    }
    let end = buf.iter().position(|b| *b == 0).unwrap_or(0);
    String::from_utf8_lossy(&buf[..end]).into_owned()
}

/// Twelve random hex digits, as in `uuid4().hex[:12]`.
pub fn short_id() -> std::io::Result<String> {
    let mut raw = [0u8; 6];
    std::fs::File::open("/dev/urandom")?.read_exact(&mut raw)?;
    Ok(raw.iter().map(|b| format!("{b:02x}")).collect())
}

pub fn expand_user(path: &str) -> String {
    match (path.strip_prefix('~'), env("HOME")) {
        (Some(rest), Some(home)) if rest.is_empty() || rest.starts_with('/') => home.trim_end_matches('/').to_string() + rest,
        _ => path.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dates() {
        for (ts, want) in [
            (0.0, "1970-01-01T00:00:00Z"),
            (951_782_399.9, "2000-02-28T23:59:59Z"),
            (951_782_400.0, "2000-02-29T00:00:00Z"),
            (4_107_542_400.0, "2100-03-01T00:00:00Z"),
            (253_402_300_799.0, "9999-12-31T23:59:59Z"),
        ] {
            assert_eq!(iso(ts), want);
        }
    }
}
