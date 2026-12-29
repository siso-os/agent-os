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
    if heavy || matches!(words[..], ["find" | "bfs", "/", ..]) {
        return Unknown("safety-guard: heavy work");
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
            "cd /x && git reset --hard HEAD", "git worktree remove --force ../x", "git checkout -- a.txt", "pkill -f node", "rm -rf /", "rm -r -f ~", "rm -fr ~/"] {
            assert_eq!(said(raw), "deny", "{raw}");
        }
    }

    #[test]
    fn is_silent_or_unsure_about_the_rest() {
        for raw in ["git status", "git push origin b", "ls -la | head -3", "echo hi", "git reset HEAD a.txt", "cargo test -f && git push origin b"] {
            assert_eq!(said(raw), "silent", "{raw}");
        }
        for raw in ["rm -rf ./x", "rm x", "git commit -m x", "sleep 90", "ssh h ls", "gh pr view 1", "tsc -p .", "find / -name x", "echo 'rm -rf /'", "git checkout main", "codex -m gpt-5", "npm ci"] {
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
