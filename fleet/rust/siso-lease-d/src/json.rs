//! JSON as Python's `json` module reads and writes it: same key order, same spacing, ASCII only.
use std::fmt::Write;

/// Deeper input is refused, so that no request can overflow a worker's stack.
const MAX_DEPTH: usize = 100;

#[derive(Clone, Debug, PartialEq)]
pub enum Value {
    Null,
    Bool(bool),
    /// The number as Python would print it.
    Num(String),
    Str(String),
    Arr(Vec<Value>),
    Obj(Vec<(String, Value)>),
}

pub const NULL: Value = Value::Null;

impl From<&str> for Value {
    fn from(s: &str) -> Self {
        Value::Str(s.to_string())
    }
}
impl From<String> for Value {
    fn from(s: String) -> Self {
        Value::Str(s)
    }
}
impl From<bool> for Value {
    fn from(b: bool) -> Self {
        Value::Bool(b)
    }
}
impl From<i64> for Value {
    fn from(n: i64) -> Self {
        Value::Num(n.to_string())
    }
}
impl From<usize> for Value {
    fn from(n: usize) -> Self {
        Value::Num(n.to_string())
    }
}
impl From<f64> for Value {
    fn from(n: f64) -> Self {
        Value::Num(float_text(n))
    }
}
impl From<Option<String>> for Value {
    fn from(s: Option<String>) -> Self {
        s.map_or(Value::Null, Value::Str)
    }
}
impl From<Vec<Value>> for Value {
    fn from(v: Vec<Value>) -> Self {
        Value::Arr(v)
    }
}

/// An object in the order given.
pub fn obj<const N: usize>(items: [(&str, Value); N]) -> Value {
    Value::Obj(items.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
}

/// `repr(float)`, with the spellings `json` uses for the three values that are not numbers.
pub fn float_text(n: f64) -> String {
    if n.is_nan() {
        return "NaN".into();
    }
    if n.is_infinite() {
        return if n > 0.0 { "Infinity" } else { "-Infinity" }.into();
    }
    let size = n.abs();
    if size != 0.0 && !(1e-4..1e16).contains(&size) {
        let text = format!("{n:e}");
        let (digits, power) = text.split_once('e').unwrap_or((&text, "0"));
        let (sign, power) = power.strip_prefix('-').map_or(('+', power), |p| ('-', p));
        return format!("{digits}e{sign}{power:0>2}");
    }
    let text = format!("{n}");
    if text.contains('.') { text } else { text + ".0" }
}

impl Value {
    pub fn get(&self, key: &str) -> &Value {
        match self {
            Value::Obj(items) => items.iter().find(|(k, _)| k == key).map_or(&NULL, |(_, v)| v),
            _ => &NULL,
        }
    }

    pub fn has(&self, key: &str) -> bool {
        matches!(self, Value::Obj(items) if items.iter().any(|(k, _)| k == key))
    }

    /// Like `d[key] = value`: a key that is there keeps its place.
    pub fn set(&mut self, key: &str, value: impl Into<Value>) {
        if let Value::Obj(items) = self {
            match items.iter_mut().find(|(k, _)| k == key) {
                Some(item) => item.1 = value.into(),
                None => items.push((key.to_string(), value.into())),
            }
        }
    }

    pub fn remove(&mut self, key: &str) {
        if let Value::Obj(items) = self {
            items.retain(|(k, _)| k != key);
        }
    }

    pub fn str(&self) -> Option<&str> {
        match self {
            Value::Str(s) => Some(s),
            _ => None,
        }
    }

    pub fn arr(&self) -> &[Value] {
        match self {
            Value::Arr(items) => items,
            _ => &[],
        }
    }

    /// Python's `bool(value)`.
    pub fn truthy(&self) -> bool {
        match self {
            Value::Null => false,
            Value::Bool(b) => *b,
            Value::Num(n) => n.parse::<f64>().map_or(true, |n| n != 0.0),
            Value::Str(s) => !s.is_empty(),
            Value::Arr(a) => !a.is_empty(),
            Value::Obj(o) => !o.is_empty(),
        }
    }

    /// Python's `str(value)`.
    pub fn text(&self) -> String {
        match self {
            Value::Str(s) => s.clone(),
            other => other.repr(),
        }
    }

    /// Python's `repr(value)`.
    pub fn repr(&self) -> String {
        let join = |items: Vec<String>| items.join(", ");
        match self {
            Value::Null => "None".into(),
            Value::Bool(b) => if *b { "True" } else { "False" }.into(),
            Value::Num(n) => match n.as_str() {
                "NaN" => "nan".into(),
                "Infinity" => "inf".into(),
                "-Infinity" => "-inf".into(),
                _ => n.clone(),
            },
            Value::Str(s) => repr_str(s),
            Value::Arr(a) => format!("[{}]", join(a.iter().map(Value::repr).collect())),
            Value::Obj(o) => {
                format!("{{{}}}", join(o.iter().map(|(k, v)| format!("{}: {}", repr_str(k), v.repr())).collect()))
            }
        }
    }

    /// `json.dumps(value)`
    pub fn dump(&self) -> String {
        let mut out = String::with_capacity(1024);
        self.write(&mut out, None);
        out
    }

    /// `json.dumps(value, indent=2)`
    pub fn dump_pretty(&self) -> String {
        let mut out = String::with_capacity(1024);
        self.write(&mut out, Some(0));
        out
    }

    fn write(&self, out: &mut String, indent: Option<usize>) {
        let line = |out: &mut String, depth: usize| {
            out.push('\n');
            out.extend(std::iter::repeat_n(' ', depth * 2));
        };
        match self {
            Value::Null => out.push_str("null"),
            Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Value::Num(n) => out.push_str(n),
            Value::Str(s) => write_str(out, s),
            Value::Arr(a) if a.is_empty() => out.push_str("[]"),
            Value::Obj(o) if o.is_empty() => out.push_str("{}"),
            Value::Arr(a) => {
                out.push('[');
                for (n, item) in a.iter().enumerate() {
                    match indent {
                        Some(d) => {
                            out.push_str(if n > 0 { "," } else { "" });
                            line(out, d + 1);
                        }
                        None => out.push_str(if n > 0 { ", " } else { "" }),
                    }
                    item.write(out, indent.map(|d| d + 1));
                }
                if let Some(d) = indent {
                    line(out, d);
                }
                out.push(']');
            }
            Value::Obj(o) => {
                out.push('{');
                for (n, (key, item)) in o.iter().enumerate() {
                    match indent {
                        Some(d) => {
                            out.push_str(if n > 0 { "," } else { "" });
                            line(out, d + 1);
                        }
                        None => out.push_str(if n > 0 { ", " } else { "" }),
                    }
                    write_str(out, key);
                    out.push_str(": ");
                    item.write(out, indent.map(|d| d + 1));
                }
                if let Some(d) = indent {
                    line(out, d);
                }
                out.push('}');
            }
        }
    }
}

fn repr_str(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut out = String::from(quote);
    for c in s.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => out.extend(['\\', c]),
            c if (c as u32) < 0x20 || (0x7f..=0xa0).contains(&(c as u32)) || c as u32 == 0xad => {
                let _ = write!(out, "\\x{:02x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn write_str(out: &mut String, s: &str) {
    out.push('"');
    let mut plain = 0;
    for (at, c) in s.char_indices() {
        if matches!(c, ' '..='~') && c != '"' && c != '\\' {
            continue;
        }
        out.push_str(&s[plain..at]);
        plain = at + c.len_utf8();
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\x08' => out.push_str("\\b"),
            '\x0c' => out.push_str("\\f"),
            c => {
                for unit in c.encode_utf16(&mut [0; 2]) {
                    let _ = write!(out, "\\u{unit:04x}");
                }
            }
        }
    }
    out.push_str(&s[plain..]);
    out.push('"');
}

/// `None` for anything `json.loads` refuses, and for half of a surrogate pair, which no database can hold.
pub fn parse(bytes: &[u8]) -> Option<Value> {
    let text = std::str::from_utf8(bytes.strip_prefix(b"\xef\xbb\xbf").unwrap_or(bytes)).ok()?;
    let mut p = Parser { text, at: 0 };
    p.space();
    let value = p.value(0)?;
    p.space();
    (p.at == text.len()).then_some(value)
}

struct Parser<'a> {
    text: &'a str,
    at: usize,
}

impl Parser<'_> {
    fn peek(&self) -> Option<u8> {
        self.text.as_bytes().get(self.at).copied()
    }

    fn space(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\n' | b'\r' | b'\t')) {
            self.at += 1;
        }
    }

    fn eat(&mut self, word: &str) -> bool {
        let found = self.text.as_bytes()[self.at..].starts_with(word.as_bytes());
        if found {
            self.at += word.len();
        }
        found
    }

    fn value(&mut self, depth: usize) -> Option<Value> {
        if depth > MAX_DEPTH {
            return None;
        }
        for (word, value) in [("null", Value::Null), ("true", Value::Bool(true)), ("false", Value::Bool(false))] {
            if self.eat(word) {
                return Some(value);
            }
        }
        for word in ["NaN", "Infinity", "-Infinity"] {
            if self.eat(word) {
                return Some(Value::Num(word.into()));
            }
        }
        match self.peek()? {
            b'"' => self.string().map(Value::Str),
            b'[' => {
                self.at += 1;
                let mut items = Vec::new();
                self.space();
                if self.eat("]") {
                    return Some(Value::Arr(items));
                }
                loop {
                    self.space();
                    items.push(self.value(depth + 1)?);
                    self.space();
                    if self.eat("]") {
                        return Some(Value::Arr(items));
                    }
                    if !self.eat(",") {
                        return None;
                    }
                }
            }
            b'{' => {
                self.at += 1;
                let mut object = Value::Obj(Vec::new());
                self.space();
                if self.eat("}") {
                    return Some(object);
                }
                loop {
                    self.space();
                    let key = self.string()?;
                    self.space();
                    if !self.eat(":") {
                        return None;
                    }
                    self.space();
                    let value = self.value(depth + 1)?;
                    object.set(&key, value);
                    self.space();
                    if self.eat("}") {
                        return Some(object);
                    }
                    if !self.eat(",") {
                        return None;
                    }
                }
            }
            _ => self.number(),
        }
    }

    fn digits(&mut self) -> usize {
        let start = self.at;
        while matches!(self.peek(), Some(b'0'..=b'9')) {
            self.at += 1;
        }
        self.at - start
    }

    fn number(&mut self) -> Option<Value> {
        let start = self.at;
        self.eat("-");
        if !self.eat("0") && self.digits() == 0 {
            return None;
        }
        let whole = self.at;
        for (mark, signs) in [(&["."][..], &[][..]), (&["e", "E"][..], &["+", "-"][..])] {
            let before = self.at;
            if mark.iter().any(|m| self.eat(m)) {
                let _ = signs.iter().any(|s| self.eat(s));
                if self.digits() == 0 {
                    self.at = before;
                    break;
                }
            }
        }
        let text = &self.text[start..self.at];
        Some(if self.at > whole {
            text.parse::<f64>().ok()?.into()
        } else {
            Value::Num(if text == "-0" { "0" } else { text }.into())
        })
    }

    fn hex(&mut self) -> Option<u32> {
        let digits = self.text.as_bytes().get(self.at..self.at + 4)?;
        if !digits.iter().all(u8::is_ascii_hexdigit) {
            return None;
        }
        self.at += 4;
        u32::from_str_radix(std::str::from_utf8(digits).ok()?, 16).ok()
    }

    fn string(&mut self) -> Option<String> {
        if !self.eat("\"") {
            return None;
        }
        let mut out = String::new();
        loop {
            let start = self.at;
            while !matches!(self.peek()?, b'"' | b'\\' | 0..=0x1f) {
                self.at += 1;
            }
            out.push_str(&self.text[start..self.at]);
            let mark = self.peek()?;
            self.at += 1;
            match mark {
                b'"' => return Some(out),
                b'\\' => {
                    let escape = self.peek()?;
                    self.at += 1;
                    out.push(match escape {
                        b'"' | b'\\' | b'/' => escape as char,
                        b'n' => '\n',
                        b'r' => '\r',
                        b't' => '\t',
                        b'b' => '\x08',
                        b'f' => '\x0c',
                        b'u' => {
                            let high = self.hex()?;
                            if (0xd800..0xdc00).contains(&high) {
                                if !self.eat("\\u") {
                                    return None;
                                }
                                let low = self.hex()?;
                                if !(0xdc00..0xe000).contains(&low) {
                                    return None;
                                }
                                char::from_u32(0x10000 + ((high - 0xd800) << 10) + (low - 0xdc00))?
                            } else {
                                char::from_u32(high)?
                            }
                        }
                        _ => return None,
                    });
                }
                _ => return None,
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn writes_what_python_writes() {
        let v = parse(br#" {"a": [1, 2.50, -0, 1e20, true, null, {}], "b": "\u00e9\ud83d\ude00\n\u007f/", "a": []} "#).unwrap();
        assert_eq!(v.dump(), r#"{"a": [], "b": "\u00e9\ud83d\ude00\n\u007f/"}"#);
        let v = parse(b"[1, 2.50, -0, 1e20, 1e-5, {\"k\": [3]}]").unwrap();
        assert_eq!(v.dump(), "[1, 2.5, 0, 1e+20, 1e-05, {\"k\": [3]}]");
        assert_eq!(parse(b"{\"k\": [3], \"e\": []}").unwrap().dump_pretty(), "{\n  \"k\": [\n    3\n  ],\n  \"e\": []\n}");
        assert_eq!(parse(b"[null, true, \"it's\", NaN]").unwrap().repr(), "[None, True, \"it's\", nan]");
    }

    #[test]
    fn refuses_what_is_not_json() {
        let deep = "[".repeat(60_000);
        for bad in ["", "{", "[1,]", "{\"a\" 1}", "01", "1.", "\"\\ud800\"", "\"\n\"", "nul", "{} x", "'a'", "+1", &deep] {
            assert_eq!(parse(bad.as_bytes()), None, "{}", &bad[..bad.len().min(20)]);
        }
        assert_eq!(parse(b"\"\xff\""), None);
    }
}
