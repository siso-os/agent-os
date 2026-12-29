//! The house fences in the private overlay (runtime/hooks/hooks/lib/overlay.mjs and houses.mjs). A command any fence names, for
//! any house, goes to the JS guard, which knows whose seat this is.
use crate::{env, home, line::Line};
use regex_lite::RegexBuilder;
use serde_json::Value;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};

fn folders(kit: &Path) -> Option<Vec<PathBuf>> {
    let Some(set) = env("SISO_OVERLAY") else {
        let release = kit.parent()?;
        return Some(vec![release.join("overlay"), release.join("../factory/overlay"), home()?.join(".config/siso/overlay"),
            home()?.join("Projects/siso-os/factory/overlay")]);
    };
    let set = set.trim();
    if ["", "0", "false", "none", "off", "/dev/null"].contains(&set.to_lowercase().as_str()) {
        return Some(vec![]);
    }
    let at = match set.strip_prefix('~') {
        Some(rest) if rest.is_empty() || rest.starts_with('/') => home()?.join(rest.trim_start_matches('/')),
        _ => PathBuf::from(set),
    };
    Some(vec![at.join("factory/overlay"), at])
}

/// Whether no fence can be meant by this line. An overlay that cannot be read, or a pattern this cannot compile, gives false.
pub fn unfenced(kit: Option<&Path>, line: &Line) -> bool {
    kit.and_then(|kit| clear(kit, line)).unwrap_or(false)
}

fn clear(kit: &Path, line: &Line) -> Option<bool> {
    let mut data = None;
    for folder in folders(kit)? {
        match std::fs::read(folder.join("kit-hooks.json")) {
            Ok(text) => {
                data = Some(serde_json::from_slice::<Value>(&text).ok()?);
                break;
            }
            Err(e) if matches!(e.kind(), ErrorKind::NotFound | ErrorKind::NotADirectory) => continue,
            Err(_) => return None,
        }
    }
    let Some(data) = data else { return Some(true) };
    let houses = match data.as_object()?.get("houses") {
        None | Some(Value::Null) => return Some(true),
        Some(h) => h.as_object()?,
    };
    // houses.mjs compiles every pattern, and fences everything when one of them is wrong.
    for table in ["plans", "seats"] {
        for row in houses.get(table).and_then(|t| t.get("houses")).and_then(Value::as_array).into_iter().flatten() {
            compile(row.get(1)?)?;
        }
    }
    for table in ["byPath", "byHouse"] {
        for row in houses.get("objectives").and_then(|t| t.get(table)).and_then(Value::as_array).into_iter().flatten() {
            compile(row.get(0)?)?;
        }
    }
    let fences = match houses.get("fences") {
        None => return Some(true),
        Some(f) => f.as_array()?,
    };
    let mut texts = vec![line.raw.to_string()];
    texts.extend(line.cmds.iter().map(|c| c.join("\n")));
    texts.push(texts[1..].join("\n"));
    for fence in fences {
        let pattern = compile(fence.get("pattern")?)?;
        if texts.iter().any(|t| pattern.is_match(t)) {
            return Some(false);
        }
    }
    Some(true)
}

fn compile(source: &Value) -> Option<regex_lite::Regex> {
    let source = source.as_str().filter(|s| !s.is_empty())?;
    RegexBuilder::new(&widened(source)?).case_insensitive(true).build().ok()
}

/// The pattern without its `(?![...])`, which this engine does not have. What may not follow only makes a pattern match less, so
/// without it the pattern matches all it did and more, and more only sends a call to the JS guard.
fn widened(source: &str) -> Option<String> {
    let (mut out, mut rest) = (String::new(), source);
    while let Some(c) = rest.chars().next() {
        let after = rest.strip_prefix("(?!");
        let len = match (c, after) {
            (_, Some(class)) => {
                rest = class.get(class_end(class)?..)?.strip_prefix(')')?;
                if rest.starts_with(['*', '+', '?', '{']) {
                    return None;
                }
                continue;
            }
            ('\\', _) => 1 + rest[1..].chars().next()?.len_utf8(),
            ('[', _) => class_end(rest)?,
            _ => c.len_utf8(),
        };
        out.push_str(&rest[..len]);
        rest = &rest[len..];
    }
    Some(out)
}

/// Where the `[...]` that this text starts with ends.
fn class_end(text: &str) -> Option<usize> {
    let mut chars = text.strip_prefix('[')?.char_indices();
    while let Some((i, c)) = chars.next() {
        match c {
            '\\' => {
                chars.next();
            }
            ']' => return Some(i + 2),
            _ => {}
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_pattern_may_only_grow() {
        let wide = |s| widened(s);
        assert_eq!(wide(r"a/\.b(?![\w.\]-])|c\(?!x").as_deref(), Some(r"a/\.b|c\(?!x"));
        assert_eq!(wide(r"[(?!)]x").as_deref(), Some(r"[(?!)]x"));
        for odd in [r"a(?!b)", r"a(?![b])*", r"a(?![b", r"a\"] {
            assert_eq!(wide(odd), None, "{odd}");
        }
        assert!(compile(&serde_json::json!(r"\/x(?=y)")).is_none());
    }
}
