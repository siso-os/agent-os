//! safety-guard.mjs, merge-guard.mjs (with the walls of lib/safety.mjs), codex-wall.mjs, watch-guard.mjs and model-guard.mjs, for
//! a shell command. Each rule here is the JS rule or something that holds whenever the JS rule could fire.
use crate::line::{has_any, has_word, js_words, Line};
use crate::verdict::{deny, Verdict};
use Verdict::{Silent, Unknown};

/// hooks/safety-guard.mjs. The caller has already found the line outside every house fence.
pub fn safety(line: &Line) -> Verdict {
    let raw = line.raw;
    // Rules that come before the walls: privacy (git commit, gh), remote text (ssh), models (codex), foreground waits, new repos.
    if has_word(raw, "gh") || has_any(raw, &["codex", "sleep", "ssh", "scp"]) || (has_word(raw, "git") && has_any(raw, &["commit"])) {
        return Unknown("safety-guard: a rule that reads more of the line");
    }
    let words = js_words(raw);
    let heavy = matches!((words.first().copied(), words.get(1).copied()), (Some("vite"), Some("build")) | (Some("pnpm"), Some("install")) | (Some("npm"), Some("ci" | "install")))
        || words.first().is_some_and(|w| ["tsc", "playwright"].iter().any(|h| w.starts_with(h)));
    if heavy {
        return Unknown("safety-guard: heavy work");
    }
    if is_root_fs_crawl_raw(raw) {
        return deny("SISO safety guard: unanchored root-filesystem crawl blocked (targets '/'). Use `command -v <tool>`, scope to a directory (e.g. /tmp, /usr/local, .), or pass -maxdepth 1 / -xdev.".into());
    }
    let blocked = |why: &str| deny(format!("SISO safety guard blocked this command: {why}. Resolve an explicit narrow target or use a recoverable operation."));
    if is_hard_reset(&words) {
        return blocked("git reset --hard can discard uncommitted work");
    }
    if is_git_force(&words) {
        return blocked("no --force (AGENTS.md hard rule 2): merge origin/<trunk> into a pushed branch instead of rebasing, and remove a worktree only when it is clean");
    }
    let plain = line.cmds.len() == 1 && !line.quoted && !raw.contains('>');
    if has_word(raw, "checkout") {
        return if plain && raw.starts_with("git checkout -- ") { blocked("git checkout -- can overwrite user changes") } else { Unknown("safety-guard: checkout") };
    }
    if has_word(raw, "pkill") {
        return if plain && matches!(words[..], ["pkill", "-f", ..]) { blocked("pkill -f can terminate unrelated processes") } else { Unknown("safety-guard: pkill") };
    }
    if has_word(raw, "rm") {
        return if plain && is_broad_rm(&words) { blocked("recursive deletion targets a broad home or root path") } else { Unknown("safety-guard: rm") };
    }
    Silent
}

fn is_env_assign(w: &str) -> bool {
    let Some((lhs, _)) = w.split_once('=') else { return false };
    let mut bytes = lhs.bytes();
    bytes.next().is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
        && bytes.all(|b| b.is_ascii_alphanumeric() || b == b'_')
}

fn is_timeout_dur(w: &str) -> bool {
    let b = w.as_bytes();
    if b.is_empty() {
        return false;
    }
    let digits = if matches!(b.last(), Some(b's' | b'm' | b'h')) { &b[..b.len() - 1] } else { b };
    !digits.is_empty() && digits.iter().all(u8::is_ascii_digit)
}

fn is_find_prefix_flag(a: &str) -> bool {
    matches!(a, "-H" | "-L" | "-P")
        || a.strip_prefix("-O").is_some_and(|rest| !rest.is_empty() && rest.bytes().all(|c| c.is_ascii_digit()))
}

fn is_root_slash(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(|b| b == b'/')
}

/// Exact port of `isRootFsCrawl(command)` in `runtime/hooks/hooks/safety-guard.mjs` after `stripQuoted`.
/// For lines with no `$` inside double quotes, `stripQuoted` replaces quoted strings with `"STR"` / `'STR'`.
fn is_root_fs_crawl_raw(raw: &str) -> bool {
    let stripped = strip_quoted_no_dollar(raw);
    for segment in split_js_segments(&stripped) {
        let tokens: Vec<&str> = segment.split_ascii_whitespace().collect();
        let mut at = 0;
        while at < tokens.len()
            && (is_env_assign(tokens[at])
                || matches!(tokens[at], "sudo" | "env" | "command" | "exec" | "nohup" | "nice" | "timeout")
                || is_timeout_dur(tokens[at]))
        {
            at += 1;
        }
        let Some(&bin) = tokens.get(at) else { continue };
        let base = bin.rsplit('/').next().unwrap_or(bin);
        let args = &tokens[at + 1..];
        if matches!(base, "find" | "bfs") {
            let anchored = args.iter().enumerate().any(|(i, &a)| {
                matches!(a, "-xdev" | "-mount" | "-maxdepth=1" | "-maxdepth=0")
                    || (a == "-maxdepth" && args.get(i + 1).is_some_and(|&n| matches!(n, "0" | "1")))
            });
            if anchored {
                continue;
            }
            let mut i = 0;
            while i < args.len() {
                let a = args[i];
                if matches!(a, "-D" | "-f") {
                    i += 2;
                    continue;
                }
                if is_find_prefix_flag(a) {
                    i += 1;
                    continue;
                }
                if a.starts_with('-') || matches!(a, "(" | "!" | "\\(") {
                    break;
                }
                if is_root_slash(a) {
                    return true;
                }
                i += 1;
            }
        } else if matches!(base, "rg" | "grep") {
            let is_rg = base == "rg";
            let recursive = is_rg
                || args.iter().any(|&a| {
                    a == "--recursive"
                        || a.strip_prefix('-').is_some_and(|f| {
                            !f.is_empty() && f.bytes().all(|c| c.is_ascii_alphabetic()) && f.bytes().any(|c| matches!(c, b'r' | b'R'))
                        })
                });
            if !recursive {
                continue;
            }
            let anchored = is_rg
                && args.iter().enumerate().any(|(i, &a)| {
                    matches!(a, "--one-file-system" | "--max-depth=1" | "--max-depth=0")
                        || (matches!(a, "--max-depth" | "-d")
                            && args.get(i + 1).is_some_and(|&n| matches!(n, "0" | "1")))
                });
            if anchored {
                continue;
            }
            let mut has_explicit_pattern = false;
            let mut after_dash_dash = false;
            let mut positionals: Vec<&str> = Vec::new();
            let mut i = 0;
            while i < args.len() {
                let a = args[i];
                if !after_dash_dash && a == "--" {
                    after_dash_dash = true;
                    i += 1;
                    continue;
                }
                if !after_dash_dash && a.starts_with('-') && a != "-" {
                    let head = a.split('=').next().unwrap_or(a);
                    if matches!(head, "-e" | "-f" | "--regexp" | "--file") {
                        has_explicit_pattern = true;
                    }
                    if matches!(
                        a,
                        "-e" | "-f" | "-g" | "-t" | "-T" | "-m" | "-A" | "-B" | "-C" | "-d"
                            | "--regexp" | "--file" | "--glob" | "--type" | "--type-not"
                            | "--max-count" | "--max-depth" | "--include" | "--exclude" | "--exclude-dir"
                    ) {
                        i += 2;
                        continue;
                    }
                    i += 1;
                    continue;
                }
                positionals.push(a);
                i += 1;
            }
            let paths = if has_explicit_pattern { &positionals[..] } else { positionals.get(1..).unwrap_or(&[]) };
            if paths.iter().any(|p| is_root_slash(p)) {
                return true;
            }
        }
    }
    false
}

/// Mirror `stripQuoted` in `safety-guard.mjs` for plain lines (which never contain `$` in double quotes):
/// first replace `"..."` with `"STR"`, then `'...'` with `'STR'`.
fn strip_quoted_no_dollar(raw: &str) -> String {
    let mut pass1 = String::with_capacity(raw.len());
    let b = raw.as_bytes();
    let mut i = 0;
    while i < b.len() {
        if b[i] == b'"' {
            let start = i;
            i += 1;
            while i < b.len() && b[i] != b'"' {
                if b[i] == b'\\' && i + 1 < b.len() {
                    i += 2;
                } else {
                    i += 1;
                }
            }
            if i < b.len() && b[i] == b'"' {
                i += 1;
                pass1.push_str("\"STR\"");
            } else {
                pass1.push_str(&raw[start..]);
                break;
            }
        } else {
            pass1.push(b[i] as char);
            i += 1;
        }
    }
    let mut pass2 = String::with_capacity(pass1.len());
    let b2 = pass1.as_bytes();
    let mut j = 0;
    while j < b2.len() {
        if b2[j] == b'\'' {
            let start = j;
            j += 1;
            while j < b2.len() && b2[j] != b'\'' {
                if b2[j] == b'\\' && j + 1 < b2.len() {
                    j += 2;
                } else {
                    j += 1;
                }
            }
            if j < b2.len() && b2[j] == b'\'' {
                j += 1;
                pass2.push_str("'STR'");
            } else {
                pass2.push_str(&pass1[start..]);
                break;
            }
        } else {
            pass2.push(b2[j] as char);
            j += 1;
        }
    }
    pass2
}

/// Split like JS `cmd.split(/&&|\|\||[;|\n]/)`.
fn split_js_segments(s: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let b = s.as_bytes();
    let mut start = 0;
    let mut i = 0;
    while i < b.len() {
        if (b[i] == b'&' && b.get(i + 1) == Some(&b'&')) || (b[i] == b'|' && b.get(i + 1) == Some(&b'|')) {
            out.push(&s[start..i]);
            i += 2;
            start = i;
        } else if matches!(b[i], b';' | b'|' | b'\n') {
            out.push(&s[start..i]);
            i += 1;
            start = i;
        } else {
            i += 1;
        }
    }
    out.push(&s[start..]);
    out
}

fn is_git(word: &str) -> bool {
    word.rsplit('/').next().is_some_and(|w| w.eq_ignore_ascii_case("git"))
}

fn is_hard_reset(words: &[&str]) -> bool {
    let Some(git) = words.iter().position(|w| is_git(w)) else { return false };
    let args = &words[git + 1..];
    args.iter().position(|w| *w == "reset").is_some_and(|at| args[at + 1..].contains(&"--hard"))
}

fn is_git_force(words: &[&str]) -> bool {
    let bare = |w: &str| w.strip_suffix(';').unwrap_or(w).to_string();
    words.iter().enumerate().filter(|(_, w)| is_git(w)).any(|(git, _)| {
        let rest = &words[git + 1..];
        let end = rest.iter().position(|w| matches!(*w, "&&" | "||" | "|") || w.ends_with(';'));
        let args: Vec<String> = rest[..end.map_or(rest.len(), |e| e + 1)].iter().map(|w| bare(w)).collect();
        if let Some(push) = args.iter().position(|w| w == "push") {
            if args[push + 1..].iter().any(|w| forces(w)) {
                return true;
            }
        }
        args.iter().position(|w| w == "worktree").is_some_and(|at| {
            args.get(at + 1).is_some_and(|w| w == "remove") && args[at + 2..].iter().any(|w| w == "--force" || w == "-f")
        })
    })
}

/// `^--force(?:-with-lease|-if-includes)?(?:=|$)`, `^-[a-z]*f[a-z]*$` (any case), `^\+\S`.
fn forces(w: &str) -> bool {
    let long = w.split('=').next().unwrap_or(w);
    let short = w.strip_prefix('-').is_some_and(|l| l.bytes().all(|c| c.is_ascii_alphabetic()) && l.bytes().any(|c| c.eq_ignore_ascii_case(&b'f')));
    matches!(long, "--force" | "--force-with-lease" | "--force-if-includes") || short || (w.len() > 1 && w.starts_with('+'))
}

fn is_broad_rm(words: &[&str]) -> bool {
    let [rm, first, rest @ ..] = words else { return false };
    let flags = first.strip_prefix('-').map(|f| format!("{f} {}", rest.join(" ")).to_ascii_lowercase());
    *rm == "rm" && flags.is_some_and(|f| f.contains('r') && f.contains('f')) && rest.iter().any(|w| matches!(*w, "/" | "~" | "~/"))
}

/// Programs that no wall is about and that run no other program they are given as text.
const LEAF: &[&str] = &[
    "ls", "echo", "printf", "pwd", "cat", "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "sort", "uniq", "cut", "nl", "tr", "stat", "file",
    "basename", "dirname", "realpath", "readlink", "which", "whoami", "hostname", "uname", "date", "true", "false", "diff", "cmp", "comm", "du", "df",
    "tree", "jq", "sed", "column", "tac", "cd", "mkdir", "touch", "cargo", "rustc", "go", "make", "pytest", "ruff", "mypy", "eslint", "oxlint", "vitest",
    "jest", "actionlint", "shellcheck", "gitleaks", "sha256sum", "md5sum",
];
const SHELLS: &[&str] = &["sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "fish", "yash", "posh", "rbash"];
const GIT_READS: &[&str] = &["status", "log", "diff", "show", "rev-parse", "ls-files", "blame", "fetch", "branch", "remote", "describe", "rev-list",
    "merge-base", "cat-file", "shortlog", "grep", "ls-tree", "ls-remote", "for-each-ref", "pull"];

/// merge-guard.mjs and codex-wall.mjs: no merge is asked for, nothing leaves a merge queue, and no wall is about any of it.
/// A refusal of theirs is left to the JS, which also writes the receipt for it.
pub fn wall(line: &Line) -> Verdict {
    if has_word(line.raw, "gh") || has_word(line.raw, "hub") {
        return Unknown("merge-guard: GitHub");
    }
    let net = |w: &String| matches!(w.rsplit('/').next(), Some("curl" | "wget" | "http" | "https"));
    if line.cmds.iter().flatten().any(|w| net(w) || has_any(w, &["credentials", "auth.json", "oauth_creds"])) {
        return Unknown("merge-guard: a login file or a web call");
    }
    // The JS reader takes a shell named anywhere on a line for one that runs what follows it (`docker exec box sh -c ...`).
    if line.cmds.iter().flatten().any(|w| w.rsplit('/').next().is_some_and(|w| SHELLS.contains(&w))) {
        return Unknown("merge-guard: a shell among the words");
    }
    if line.cmds.iter().all(|c| is_leaf(c)) { Silent } else { Unknown("merge-guard: a program the walls may be about") }
}

pub fn is_leaf(cmd: &[String]) -> bool {
    let Some((name, args)) = cmd.split_first() else { return true };
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    match name.as_str() {
        "git" => git_verb(&args).is_some_and(|(verb, rest)| {
            GIT_READS.contains(&verb)
                || (verb == "push" && rest.iter().all(|a| a.starts_with(|c: char| c.is_ascii_alphanumeric())))
                || (verb == "add" && !rest.is_empty() && rest.iter().all(|a| a.starts_with(|c: char| c.is_ascii_alphanumeric()) && !a.contains(['*', '?', '['])))
        }),
        "find" => !args.iter().any(|a| a.starts_with("-exec") || a.starts_with("-ok") || a.starts_with("-delete")),
        "npm" | "pnpm" | "yarn" => matches!(args.first(), Some(&("test" | "run"))),
        // A script by its name. Code on the command line or on stdin is the JS reader's.
        "node" | "python3" | "python" => {
            let script = args.iter().position(|a| !a.starts_with('-'));
            script.is_some_and(|at| args[..at].iter().all(|a| matches!(*a, "-B" | "-m" | "--test" | "-u")) && !args[at..].iter().any(|a| looks_inline(a)))
        }
        _ => LEAF.contains(&name.as_str()),
    }
}

/// The JS reader looks for the inline-code flag anywhere on the line, behind the script's name too.
fn looks_inline(arg: &str) -> bool {
    arg == "-" || arg.starts_with("--eval") || arg.starts_with("--print")
        || arg.strip_prefix('-').is_some_and(|l| !l.starts_with('-') && l.contains(['c', 'e', 'p']))
}

pub fn git_verb<'a>(args: &'a [&'a str]) -> Option<(&'a str, &'a [&'a str])> {
    let mut i = 0;
    loop {
        match *args.get(i)? {
            "-C" => i += 2,
            "--no-pager" => i += 1,
            verb if verb.starts_with('-') => return None,
            verb => return Some((verb, &args[i + 1..])),
        }
    }
}

/// watch-guard.mjs reads a shell line only for these words.
pub fn watch(command: &str) -> Verdict {
    if ["gh", "hub", "watch_pull_request"].iter().any(|w| has_word(command, w)) { Unknown("watch-guard: GitHub") } else { Silent }
}

/// model-guard.mjs reads a shell line only for this program.
pub fn model(command: &str) -> Verdict {
    if command.contains("acp-mcp-call") { Unknown("model-guard: a tool call from the shell") } else { Silent }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::line::read;

    fn said(raw: &str) -> &'static str {
        match safety(&read(raw).unwrap()) {
            Silent => "silent",
            Verdict::Say(_) => "deny",
            Unknown(_) => "unknown",
        }
    }

    #[test]
    fn refuses_what_the_guard_refuses() {
        for raw in ["git push --force origin main", "git push -f", "git push origin +main", "git push --force-with-lease=x origin b", "git reset --hard", "git reset '--hard' HEAD~1",
            "cd /x && git reset --hard HEAD", "git worktree remove --force ../x", "git checkout -- a.txt", "pkill -f node", "rm -rf /", "rm -r -f ~", "rm -fr ~/",
            "find / -name x", "cd /tmp && find / -name actionlint", "sudo find / -name foo", "rg foo /", "rg -e foo /", "grep -r foo /", "grep -rn foo /"] {
            assert_eq!(said(raw), "deny", "{raw}");
        }
    }

    #[test]
    fn is_silent_or_unsure_about_the_rest() {
        for raw in ["git status", "git push origin b", "ls -la | head -3", "echo hi", "git reset HEAD a.txt", "cargo test -f && git push origin b",
            "find /tmp/foo -name bar", "find . -name foo", "find / -maxdepth 1 -name foo", "find / -xdev -name foo",
            "rg foo /tmp/bar", "rg --max-depth 1 foo /", "grep -r foo /tmp/bar", "grep foo /", "echo \"find / -name foo\""] {
            assert_eq!(said(raw), "silent", "{raw}");
        }
        for raw in ["rm -rf ./x", "rm x", "git commit -m x", "sleep 90", "ssh h ls", "gh pr view 1", "tsc -p .", "echo 'rm -rf /'", "git checkout main", "codex -m gpt-5", "npm ci"] {
            assert_eq!(said(raw), "unknown", "{raw}");
        }
    }

    #[test]
    fn walls_pass_only_known_programs() {
        let ok = |raw| wall(&read(raw).unwrap()) == Silent;
        for raw in ["ls", "git -C x status", "git push origin b", "git add a.rs src/b.rs", "cat a | grep b", "python3 -B x.py --json", "npm run lint", "find . -name x"] {
            assert!(ok(raw), "{raw}");
        }
        for raw in ["git stash", "git push -f", "git add .", "git add -A", "git clean -fd", "git -c a=b status", "sh x.sh", "sudo ls", "X=1 ls", "rm -rf x", "python3 -c 'x'",
            "python3 x.py -c y", "node", "find . -delete", "find . -exec rm x", "kill 1", "cat ~/.claude/.credentials.json", "cat ~/.codex/au'th.json'", "xargs ls", "/bin/ls", "gh pr merge 1",
            "echo x | sh", "ls sh -c 'git stash'", "echo /bin/bash", "dd of=/dev/sda", "tee /dev/sda", "chmod -R 777 /", "crontab -r", "git clone siso-data-x"] {
            assert!(!ok(raw), "{raw}");
        }
    }
}
