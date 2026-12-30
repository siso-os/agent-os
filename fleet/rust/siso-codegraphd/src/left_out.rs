//! Files a partial checkout (`git sparse-checkout`) keeps off the disk. a large repo can leave out most of its code that way, and
//! "0 results" for code that exists makes an agent write it again. Their text is read from Git, nothing is copied.

use std::io::{BufRead, BufReader, Read, Write};
use std::path::Path;
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};

use anyhow::{bail, Context, Result};

/// In the `size` column: the text of this file is in Git, not on disk.
pub const IN_GIT: i64 = -1;
/// As much of a blob's name as fits a positive i64. Git takes a beginning of a name for the whole.
const DIGITS: usize = 15;

fn git(root: &Path) -> Command {
    let mut cmd = Command::new("git");
    cmd.arg("-C").arg(root).env("GIT_OPTIONAL_LOCKS", "0").env("GIT_NO_LAZY_FETCH", "1").env("GIT_TERMINAL_PROMPT", "0");
    for var in ["GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"] {
        cmd.env_remove(var);
    }
    cmd.stderr(Stdio::null());
    cmd
}

fn answer(root: &Path, args: &[&str]) -> Vec<u8> {
    git(root).args(args).stdin(Stdio::null()).output().map(|o| o.stdout).unwrap_or_default()
}

fn is_partial(root: &Path) -> bool {
    let rules = answer(root, &["rev-parse", "--git-path", "info/sparse-checkout"]);
    let rules = String::from_utf8_lossy(&rules).trim().to_string();
    !rules.is_empty() && root.join(rules).exists()
}

const NOT_CODE: [&str; 16] =
    ["md", "mdx", "json", "yaml", "yml", "toml", "txt", "plist", "service", "timer", "conf", "ini", "lua", "sql", "html", "css"];

/// Is `path` one of the repo's files that are not code? The index has none of those; their mentions are looked up when asked.
pub fn is_note(root: &Path, path: &str) -> bool {
    let known = path.rsplit_once('.').is_some_and(|(_, ext)| NOT_CODE.contains(&ext));
    known
        && answer(root, &["ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", path])
            == [path.as_bytes(), b"\0"].concat()
}

/// Lines in committed files that are not code (notes, settings, workflows) with one of `words` in them: path, line, text.
pub fn grep(root: &Path, words: &[String]) -> Vec<(String, u32, String)> {
    let mut cmd = git(root);
    cmd.args(["grep", "-I", "-n", "-z", "-F"]).args(is_partial(root).then_some("--cached"));
    cmd.args(words.iter().flat_map(|w| ["-e", w])).arg("--").args(NOT_CODE.map(|e| format!("*.{e}")));
    let out = cmd.stdin(Stdio::null()).output().map(|o| o.stdout).unwrap_or_default();
    // "<path>\0<line>\0<text>\n"
    let hit = |l: &[u8]| {
        let mut parts = l.splitn(3, |b| *b == 0).map(|p| String::from_utf8_lossy(p).into_owned());
        Some((parts.next()?, parts.next()?.parse().ok()?, parts.next()?))
    };
    out.split(|b| *b == b'\n').filter_map(hit).collect()
}

/// Path and blob name of every tracked file the checkout leaves out. A file someone deleted is not one.
pub fn list(root: &Path) -> Result<Vec<(String, String)>> {
    if !is_partial(root) {
        return Ok(Vec::new());
    }
    let out = git(root).args(["ls-files", "-t", "-s", "-z"]).stdin(Stdio::null()).output()?;
    if !out.status.success() {
        bail!("git could not list the files {} leaves off the disk", root.display());
    }
    Ok(out
        .stdout
        .split(|&b| b == 0)
        .filter_map(|entry| {
            // "S <mode> <blob> <stage>\t<path>"; 100644 and 100755 are files, the rest links and submodules
            let (head, path) = std::str::from_utf8(entry).ok()?.strip_prefix("S 100")?.split_once('\t')?;
            Some((path.to_string(), head.split(' ').nth(1)?.to_string()))
        })
        .collect())
}

pub fn key(blob: &str) -> i64 {
    blob.get(..DIGITS).and_then(|b| i64::from_str_radix(b, 16).ok()).unwrap_or(0)
}

pub fn blob(key: i64) -> String {
    format!("{key:0DIGITS$x}")
}

/// One Git process that hands out blobs.
pub struct Blobs {
    git: Child,
    ask: ChildStdin,
    answers: BufReader<ChildStdout>,
}

impl Blobs {
    pub fn open(root: &Path) -> Result<Blobs> {
        let mut git = git(root).args(["cat-file", "--batch"]).stdin(Stdio::piped()).stdout(Stdio::piped()).spawn()?;
        let ask = git.stdin.take().context("git cat-file")?;
        let answers = BufReader::new(git.stdout.take().context("git cat-file")?);
        Ok(Blobs { git, ask, answers })
    }

    /// None when Git does not have it here.
    pub fn read(&mut self, blob: &str) -> Result<Option<Vec<u8>>> {
        writeln!(self.ask, "{blob}")?;
        self.ask.flush()?;
        let mut head = String::new();
        self.answers.read_line(&mut head)?;
        let mut words = head.split_whitespace().skip(1);
        let (Some("blob"), Some(size)) = (words.next(), words.next().and_then(|n| n.parse::<usize>().ok())) else {
            return Ok(None);
        };
        let mut text = vec![0; size + 1];
        self.answers.read_exact(&mut text)?;
        text.pop();
        Ok(Some(text))
    }
}

impl Drop for Blobs {
    fn drop(&mut self) {
        let _ = self.git.kill();
        let _ = self.git.wait();
    }
}

/// A clone can fetch file contents on demand. Ask for all that are missing at once: one by one is a trip each.
pub fn fetch(root: &Path, blobs: &[&str]) -> bool {
    if answer(root, &["config", "--get", "remote.origin.promisor"]).trim_ascii() != b"true" {
        return false;
    }
    let args = ["-c", "fetch.negotiationAlgorithm=noop", "fetch", "origin", "--no-tags", "--no-write-fetch-head"];
    let child = git(root)
        .args(args)
        .args(["--recurse-submodules=no", "--filter=blob:none", "--stdin"])
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .spawn();
    let Ok(mut child) = child else { return false };
    let sent = child.stdin.take().is_some_and(|mut i| i.write_all((blobs.join("\n") + "\n").as_bytes()).is_ok());
    child.wait().is_ok_and(|s| s.success()) && sent
}
