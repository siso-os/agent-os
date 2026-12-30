//! Shell scripts: functions, and the words where a command stands. The rules of tools/codegraph/shparse.py, so both indexes
//! hold the same names. There is no syntax tree: quoted text and comments are blanked first.
use std::sync::OnceLock;

use regex::Regex;

use crate::parser::{Edge, EdgeKind, Import, ParsedFile, Symbol, SymbolKind};

const NOT_A_COMMAND: &[&str] = &[
    "if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac", "in", "function", "return",
    "local", "export", "readonly", "declare", "set", "unset", "shift", "echo", "printf", "test", "true", "false", "exit",
    "break", "continue", "eval", "exec", "source", "cd", "read", "trap", "wait",
];

struct Rules {
    quoted: Regex,
    comment: Regex,
    function: Regex,
    command: Regex,
    source: Regex,
}

fn rules() -> &'static Rules {
    static RULES: OnceLock<Rules> = OnceLock::new();
    let re = |s| Regex::new(s).expect("a fixed pattern");
    RULES.get_or_init(|| Rules {
        quoted: re(r#""(?:\\.|[^"\\])*"|'[^']*'"#),
        comment: re(r"(^|\s)#.*$"),
        function: re(r"^[ \t]*(?:function[ \t]+([\w:.-]+)[ \t]*(?:\(\))?|([\w:.-]+)[ \t]*\(\))[ \t]*\{?"),
        command: re(r"(?:^|[;|&]|\$\(|`|\b(?:then|do|else)\b)[ \t]*([A-Za-z_][\w.-]*)"),
        source: re(r#"^[ \t]*(?:source|\.)[ \t]+["']?([^\s"';]+)"#),
    })
}

pub fn parse(source: &str) -> ParsedFile {
    let r = rules();
    let lines: Vec<&str> = source.lines().collect();
    let clean: Vec<String> =
        lines.iter().map(|l| r.comment.replace(&r.quoted.replace_all(l, "\"\""), "$1").into_owned()).collect();
    let mut out = ParsedFile::default();
    let mut owner: Vec<Option<usize>> = vec![None; lines.len()];
    let mut declares = vec![false; lines.len()];
    for (i, line) in clean.iter().enumerate() {
        let Some(m) = r.function.captures(line) else { continue };
        let opens_here = line.contains('{');
        declares[i] = opens_here;
        if !opens_here && !clean.get(i + 1).is_some_and(|l| l.trim_start().starts_with('{')) {
            continue;
        }
        let (mut depth, mut end) = (0i64, clean.len() - 1);
        for (j, l) in clean.iter().enumerate().skip(i) {
            depth += l.matches('{').count() as i64 - l.matches('}').count() as i64;
            if depth <= 0 && (j > i || l.contains('}')) && !(j == i && !opens_here) {
                end = j;
                break;
            }
        }
        owner[i..=end].fill(Some(out.symbols.len()));
        let above = i.checked_sub(1).map_or("", |j| lines[j].trim());
        let doc = if above.starts_with('#') && !above.starts_with("#!") { above.trim_start_matches('#').trim() } else { "" };
        out.symbols.push(Symbol {
            name: m.get(1).or(m.get(2)).map_or("", |n| n.as_str()).to_string(),
            parent: String::new(),
            kind: SymbolKind::Function,
            exported: true,
            start_line: i as u32 + 1,
            end_line: end as u32 + 1,
            signature: lines[i].trim().chars().take(300).collect(),
            doc: doc.chars().take(200).collect(),
        });
    }
    for (i, line) in clean.iter().enumerate() {
        if let Some(m) = r.source.captures(lines[i]) {
            out.imports.push(Import { module: m[1].to_string(), line: i as u32 + 1 });
        }
        if declares[i] {
            continue;
        }
        for m in r.command.captures_iter(line) {
            let word = m.get(1).expect("the group is not optional");
            if NOT_A_COMMAND.contains(&word.as_str()) || line[word.end()..].starts_with('=') {
                continue;
            }
            let edge = Edge {
                caller: owner[i],
                name: word.as_str().into(),
                recv: String::new(),
                line: i as u32 + 1,
                kind: EdgeKind::Call,
            };
            if !out.edges.contains(&edge) {
                out.edges.push(edge);
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn functions_commands_and_sources() {
        let p = parse(
            "#!/bin/sh\n. ./lib/common.sh\n# Say hello\ngreet() {\n  name=$1\n  shout \"rm -rf {\" # not me\n}\nfunction wide\n{\n  greet x | tr a b\n}\none() { true; }\nif greet y; then build-it; fi\n",
        );
        let symbols: Vec<_> = p.symbols.iter().map(|s| (s.name.as_str(), s.start_line, s.end_line, s.doc.as_str())).collect();
        assert_eq!(symbols, [("greet", 4, 7, "Say hello"), ("wide", 8, 11, ""), ("one", 12, 12, "")]);
        let calls: Vec<_> =
            p.edges.iter().map(|e| (e.name.as_str(), e.line, e.caller.map(|c| p.symbols[c].name.as_str()))).collect();
        assert_eq!(calls, [("shout", 6, Some("greet")), ("greet", 10, Some("wide")), ("tr", 10, Some("wide"))]);
        assert_eq!(p.imports, [Import { module: "./lib/common.sh".into(), line: 2 }]);
    }
}
