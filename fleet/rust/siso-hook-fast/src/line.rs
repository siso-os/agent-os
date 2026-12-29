//! Reads the plain part of shell: words, quotes with nothing live inside, `&&`, `||`, `;`, `|`, newlines and redirects to a
//! plain name. Anything else (variables, substitutions, subshells, heredocs, escapes, braces, `&`) gives None, and the JS
//! reader, which knows all of shell, gets the line.

#[derive(Debug)]
pub struct Line<'a> {
    pub raw: &'a str,
    /// The words of each command, quotes taken off.
    pub cmds: Vec<Vec<String>>,
    /// Something is redirected to a file other than /dev/null.
    pub writes: bool,
    pub quoted: bool,
}

const LONGEST: usize = 8000;

fn bare(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b"_@%+=:,./-*?~[]^".contains(&b)
}

pub fn read(raw: &str) -> Option<Line<'_>> {
    let b = raw.as_bytes();
    if b.len() > LONGEST || !b.iter().all(|c| (0x20..0x7f).contains(c) || *c == b'\n' || *c == b'\t') || raw.contains("<<") {
        return None;
    }
    let (mut cmds, mut cmd, mut writes, mut quoted) = (Vec::new(), Vec::new(), false, false);
    let mut i = 0;
    let mut joined = false; // an operator that still needs a command after it
    while i < b.len() {
        match b[i] {
            b' ' | b'\t' => i += 1,
            b'\n' => {
                if cmd.is_empty() {
                    if joined {
                        return None;
                    }
                } else {
                    cmds.push(std::mem::take(&mut cmd));
                }
                i += 1;
            }
            b';' | b'|' | b'&' => {
                if cmd.is_empty() {
                    return None;
                }
                let twice = b.get(i + 1) == Some(&b[i]);
                match (b[i], twice) {
                    (b'&', false) if b.get(i + 1) == Some(&b'>') => {
                        let (target, next) = word(b, skip(b, i + 2), &mut quoted)?;
                        if target.starts_with("/dev/") && target != "/dev/null" {
                            return None;
                        }
                        writes |= target != "/dev/null";
                        i = next;
                        continue;
                    }
                    (b'&', false) | (b';', true) => return None,
                    _ => {}
                }
                joined = b[i] != b';';
                cmds.push(std::mem::take(&mut cmd));
                i += if twice { 2 } else { 1 };
            }
            b'>' | b'1' | b'2' if redirect_at(b, i) => {
                i += usize::from(b[i] != b'>') + 1;
                if b.get(i) == Some(&b'>') {
                    i += 1;
                }
                if b.get(i) == Some(&b'&') {
                    if !matches!(b.get(i + 1), Some(b'1' | b'2')) || b.get(i + 2).is_some_and(|c| !b" \t\n;|".contains(c)) {
                        return None;
                    }
                    i += 2;
                    continue;
                }
                let (target, next) = word(b, skip(b, i), &mut quoted)?;
                if target.starts_with("/dev/") && target != "/dev/null" {
                    return None;
                }
                writes |= target != "/dev/null";
                i = next;
            }
            _ => {
                let (text, next) = word(b, i, &mut quoted)?;
                cmd.push(text);
                joined = false;
                i = next;
            }
        }
    }
    if joined && cmd.is_empty() {
        return None;
    }
    if !cmd.is_empty() {
        cmds.push(cmd);
    }
    Some(Line { raw, cmds, writes, quoted })
}

fn skip(b: &[u8], mut i: usize) -> usize {
    while matches!(b.get(i), Some(b' ' | b'\t')) {
        i += 1;
    }
    i
}

fn redirect_at(b: &[u8], i: usize) -> bool {
    b[i] == b'>' || b.get(i + 1) == Some(&b'>')
}

/// One word and where it ends.
fn word(b: &[u8], start: usize, quoted: &mut bool) -> Option<(String, usize)> {
    let (mut out, mut i) = (String::new(), start);
    while i < b.len() {
        match b[i] {
            b'\'' => {
                let len = b[i + 1..].iter().position(|c| *c == b'\'')?;
                let inside = &b[i + 1..i + 1 + len];
                if inside.last() == Some(&b'\\') {
                    return None; // safety-guard.mjs reads that backslash as an escape
                }
                out.push_str(std::str::from_utf8(inside).ok()?);
                *quoted = true;
                i += len + 2;
            }
            b'"' => {
                *quoted = true;
                i += 1;
                loop {
                    match (*b.get(i)?, b.get(i + 1)) {
                        (b'"', _) => break,
                        (b'$' | b'`' | b'!', _) | (b'\\', None | Some(b'$' | b'`' | b'!' | b'\n')) => return None,
                        (b'\\', Some(next @ (b'"' | b'\\'))) => {
                            out.push(*next as char);
                            i += 2;
                        }
                        (c, _) => {
                            out.push(c as char);
                            i += 1;
                        }
                    }
                }
                i += 1;
            }
            c if bare(c) => {
                out.push(c as char);
                i += 1;
            }
            b' ' | b'\t' | b'\n' | b';' | b'|' | b'&' => break,
            b'>' if i > start => return None, // `a>b`, `3>x`
            _ => return None,
        }
    }
    (i > start).then_some((out, i))
}

/// The words as safety-guard.mjs cuts them: at white space only, with quotes taken off a word that is quoted as a whole.
pub fn js_words(raw: &str) -> Vec<&str> {
    let b = raw.as_bytes();
    let (mut out, mut i) = (Vec::new(), 0);
    while i < b.len() {
        if b[i].is_ascii_whitespace() {
            i += 1;
            continue;
        }
        let start = i;
        while i < b.len() && !b[i].is_ascii_whitespace() {
            let quote = b[i];
            i += 1;
            if quote == b'\'' || quote == b'"' {
                while i < b.len() && b[i] != quote {
                    i += if quote == b'"' && b[i] == b'\\' { 2 } else { 1 };
                }
                i += 1;
            }
        }
        let w = &raw[start..i.min(b.len())];
        let whole = w.len() > 1 && ((w.starts_with('\'') && w.ends_with('\'')) || (w.starts_with('"') && w.ends_with('"')));
        out.push(if whole { &w[1..w.len() - 1] } else { w });
    }
    out
}

/// Is this word in the text, where a word ends at anything but a letter, a digit or `_`? JS `\bword\b`.
pub fn has_word(text: &str, word: &str) -> bool {
    text.split(|c: char| !c.is_ascii_alphanumeric() && c != '_').any(|w| w.eq_ignore_ascii_case(word))
}

pub fn has_any(text: &str, parts: &[&str]) -> bool {
    let low = text.to_ascii_lowercase();
    parts.iter().any(|p| low.contains(p))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reads_plain_lines() {
        let l = read("cd /tmp && ls -la 'a b' 2>&1 | head -5 >/dev/null; echo \"x\"").unwrap();
        assert_eq!(l.cmds, vec![vec!["cd", "/tmp"], vec!["ls", "-la", "a b"], vec!["head", "-5"], vec!["echo", "x"]]);
        assert!(!l.writes && l.quoted);
        assert_eq!(read(r#"echo 'say "hi"' "it's" "a\|b \"c\"""#).unwrap().cmds[0][1..], ["say \"hi\"", "it's", "a\\|b \"c\""]);
        assert!(read("echo a > out.txt").unwrap().writes);
        assert_eq!(read("ls\n\necho b\n").unwrap().cmds.len(), 2);
    }

    #[test]
    fn hands_over_what_is_live() {
        for raw in ["echo $HOME", "echo `id`", "(ls)", "ls &", "cat <<E\nE", "a\\b", "ls {a,b}", "ls && ", "| ls", "echo \"$x\"", "echo 'a", "echo x > /dev/sda",
            "echo 'a\\'", "echo \"a\\$x\"", "echo \"a", "ls \u{e9}", "echo a>b", "ls 3>x", "ls # x", "ls ;; ls", "! ls", "cat < x"] {
            assert!(read(raw).is_none(), "{raw}");
        }
    }

    #[test]
    fn cuts_words_as_the_guard_does() {
        assert_eq!(js_words("git push 'a b' \"c\" x'y z'; ls"), ["git", "push", "a b", "c", "x'y z';", "ls"]);
        assert_eq!(js_words(r#"echo "a \" b" '"'"#), ["echo", r#"a \" b"#, "\""]);
    }
}
