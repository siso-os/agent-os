//! Where indexes live, and which repo a name, a path or a working folder means.

use std::fs;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::Duration;

use anyhow::{anyhow, bail, Context, Result};
use rusqlite::Connection;
use serde_json::Value;
use xxhash_rust::xxh3::xxh3_64;

use crate::db::{self, get_meta};
use crate::{filters, indexer, python, walls};

/// An index older than this is answered from as it is, and brought up to date behind the answer.
pub const MAX_AGE_S: f64 = 60.0;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Repo {
    pub name: String,
    pub root: PathBuf,
    pub db: PathBuf,
}

pub fn home() -> PathBuf {
    if let Some(dir) = std::env::var_os("SISO_CODEGRAPHD_HOME").filter(|d| !d.is_empty()) {
        return PathBuf::from(dir);
    }
    PathBuf::from(std::env::var_os("HOME").unwrap_or_default()).join(".cache/siso-codegraphd")
}

/// The other names agents use for a repo: `SISO_CODEGRAPHD_ALIASES="old-name=repo,short=repo"`, before those of the overlay.
fn named_alias(list: &str, name: &str) -> Option<String> {
    let pairs = list.split(',').filter_map(|pair| pair.split_once('='));
    pairs
        .map(|(other, repo)| (other.trim(), repo.trim()))
        .find(|(other, repo)| *other == name && !repo.is_empty())
        .map(|(_, repo)| repo.to_string())
}

/// The list is looked up again after this long.
const LIST_AGE: Duration = Duration::from_secs(3600);

fn list_path() -> PathBuf {
    home().join("repos.json")
}

/// The repos that every question goes to: the main checkout of each.
pub fn registry() -> Vec<Repo> {
    let list = fs::read(list_path()).ok().and_then(|b| serde_json::from_slice::<Value>(&b).ok());
    let entry = |r: &Value| {
        let root = PathBuf::from(r["root"].as_str()?);
        let name = r["name"].as_str()?.to_string();
        (root.is_dir() && filters::root_allowed(&root)).then(|| Repo { db: index_path(&name, &root), name, root })
    };
    list.as_ref().and_then(Value::as_array).into_iter().flatten().filter_map(entry).collect()
}

/// Write the list when there is none or it is old. `siso-codegraph.py repos` picks the repos; when it cannot, the old list
/// stays.
pub fn renew_list() -> Result<()> {
    let path = list_path();
    let young = |m: fs::Metadata| m.modified().ok()?.elapsed().ok().map(|age| age < LIST_AGE);
    if fs::metadata(&path).ok().and_then(young).unwrap_or(false) {
        return Ok(());
    }
    let Some(python) = python::command() else { return Ok(()) };
    let out = Command::new(python).args(["--json", "repos"]).stdin(Stdio::null()).stderr(Stdio::null()).output()?;
    if out.status.success()
        && serde_json::from_slice::<Value>(&out.stdout).is_ok_and(|l| l.as_array().is_some_and(|l| !l.is_empty()))
    {
        fs::create_dir_all(home())?;
        let new = db::with_suffix(&path, &format!(".{}", std::process::id()));
        fs::write(&new, &out.stdout)?;
        fs::rename(new, path)?;
    }
    Ok(())
}

/// The name in the list for a checkout in it and for every worktree of the same repo, else the name of its folder.
pub fn name_for(root: &Path) -> String {
    let list = registry();
    if let Some(r) = list.iter().find(|r| r.root == root) {
        return r.name.clone();
    }
    let own = clone_name(root);
    let same = list.into_iter().find(|r| clone_name(&r.root) == own);
    same.map_or_else(|| alias(&own), |r| r.name)
}

fn alias(name: &str) -> String {
    let named = std::env::var("SISO_CODEGRAPHD_ALIASES").ok().and_then(|list| named_alias(&list, name));
    named.or_else(|| walls::walls().alias(name).map(str::to_string)).unwrap_or_else(|| name.to_string())
}

fn index_path(name: &str, root: &Path) -> PathBuf {
    let safe: String = name.chars().map(|c| if c.is_alphanumeric() || c == '-' { c } else { '_' }).collect();
    home().join("index").join(format!("{safe}-{:016x}.sqlite", xxh3_64(root.as_os_str().as_encoded_bytes())))
}

/// `~/x/shop/main` is called "shop", and so is every git worktree made from it, whatever its folder is called.
fn clone_name(root: &Path) -> String {
    let link = fs::read_to_string(root.join(".git")).unwrap_or_default();
    let shared = link.strip_prefix("gitdir:").and_then(|l| l.trim().rsplit_once("/worktrees/")).map(|(git, _)| git.to_string());
    if let Some(git) = shared {
        // "/x/shop/main/.git", or a bare "/x/shop.git"
        return folder_name(Path::new(git.trim_end_matches("/.git").trim_end_matches(".git")));
    }
    folder_name(root)
}

fn folder_name(root: &Path) -> String {
    let base = |p: &Path| p.file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default();
    let name = base(root);
    match root.parent().map(base) {
        Some(parent) if matches!(name.as_str(), "main" | "master") && !parent.is_empty() => parent,
        _ => name,
    }
}

impl Repo {
    pub fn at(root: &Path, db: Option<&Path>) -> Result<Repo> {
        let root = fs::canonicalize(root).with_context(|| format!("no such repo: {}", root.display()))?;
        if !filters::root_allowed(&root) {
            bail!("{} is behind a client's wall: it is never indexed", root.display());
        }
        let name = name_for(&root);
        let db = match db {
            Some(path) => path.to_path_buf(),
            None => index_path(&name, &root),
        };
        Ok(Repo { name, root, db })
    }

    /// The index, built first when there is none yet.
    pub fn open(&self) -> Result<Connection> {
        if let Some(con) = db::open_for_read(&self.db)? {
            let root = get_meta(&con, "root")?.unwrap_or_default();
            if Path::new(&root) != self.root {
                bail!("{} holds the index of {root}, not of {}", self.db.display(), self.root.display());
            }
            return Ok(con);
        }
        let done = self.index_command(&[]).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::piped()).output()?;
        if !done.status.success() {
            bail!("could not index {}: {}", self.root.display(), String::from_utf8_lossy(&done.stderr).trim());
        }
        db::open_for_read(&self.db)?.ok_or_else(|| anyhow!("no index at {}", self.db.display()))
    }

    /// Indexing runs in a process of its own: its memory goes back to the system, and a grammar that crashes on a
    /// strange file cannot take the daemon down.
    pub fn index_command(&self, extra: &[&str]) -> Command {
        let mut cmd = Command::new(this_program());
        cmd.arg("index").arg("--repo").arg(&self.root).arg("--db").arg(&self.db).args(extra);
        cmd
    }

    /// Start an update when the index is old. The caller answers from the index it has.
    pub fn refresh_behind(&self, con: &Connection) -> Option<Child> {
        let age = indexer::now() - get_meta(con, "last_index_at").ok()??.parse::<f64>().ok()?;
        if age < MAX_AGE_S {
            return None;
        }
        let mut cmd = self.index_command(&["--background"]);
        cmd.stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null()).process_group(0).spawn().ok()
    }
}

/// Bring every index up to date behind the answer, when one of them is old or missing. One run at a time does them all.
pub fn refresh_all_behind(repos: &[Repo]) -> Option<Child> {
    let fresh = |r: &Repo| {
        let at = db::open_for_read(&r.db).ok()??;
        Some(indexer::now() - get_meta(&at, "last_index_at").ok()??.parse::<f64>().ok()? < MAX_AGE_S)
    };
    if repos.iter().all(|r| fresh(r).unwrap_or(false)) {
        return None;
    }
    let mut cmd = Command::new(this_program());
    cmd.args(["index", "--every", "--background"]).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::null());
    cmd.process_group(0).spawn().ok()
}

fn this_program() -> PathBuf {
    std::env::current_exe().unwrap_or_else(|_| PathBuf::from("siso-codegraphd"))
}

/// The checkout a folder is in.
pub fn checkout_of(dir: &Path) -> Option<PathBuf> {
    let dir = fs::canonicalize(dir).ok()?;
    dir.ancestors().find(|d| d.join(".git").exists()).map(Path::to_path_buf)
}

/// Remove the indexes of checkouts that are gone. Worktrees come and go all day; their indexes must not stay behind.
pub fn prune() {
    for entry in fs::read_dir(home().join("index")).into_iter().flatten().flatten() {
        let path = entry.path();
        if path.extension().is_none_or(|e| e != "sqlite") {
            continue;
        }
        let root = db::open_for_read(&path).ok().flatten().and_then(|con| get_meta(&con, "root").ok().flatten());
        if root.is_some_and(|r| !Path::new(&r).exists()) {
            for suffix in ["", "-wal", "-shm", ".lock"] {
                let _ = fs::remove_file(db::with_suffix(&path, suffix));
            }
        }
    }
}

/// Every indexed repo whose folder still exists.
pub fn known() -> Vec<Repo> {
    let mut out = Vec::new();
    for entry in fs::read_dir(home().join("index")).into_iter().flatten().flatten() {
        let db = entry.path();
        if db.extension().is_none_or(|e| e != "sqlite") {
            continue;
        }
        let Ok(Some(con)) = db::open_for_read(&db) else { continue };
        if let (Ok(Some(root)), Ok(Some(name))) = (get_meta(&con, "root"), get_meta(&con, "name")) {
            let root = PathBuf::from(root);
            if root.is_dir() {
                out.push(Repo { name, root, db });
            }
        }
    }
    out.sort_by(|a, b| (&a.name, &a.root).cmp(&(&b.name, &b.root)));
    out
}

/// `known`, with only the best checkout of each name: a clone before its worktrees.
pub fn known_once() -> Vec<Repo> {
    let mut all = known();
    all.sort_by_key(|r| (r.name.clone(), !r.root.join(".git").is_dir()));
    all.dedup_by(|a, b| a.name == b.name);
    all
}

pub fn expand(path: &str) -> PathBuf {
    match path.strip_prefix("~/") {
        Some(rest) => PathBuf::from(std::env::var_os("HOME").unwrap_or_default()).join(rest),
        None => PathBuf::from(path),
    }
}

/// A repo by path, or by the name of one that is indexed.
pub fn by_name_or_path(text: &str) -> Result<Repo> {
    if text.starts_with(['/', '~']) {
        return Repo::at(&expand(text), None);
    }
    let mut known = registry();
    known.extend(known_once());
    let text = &*alias(text);
    known.iter().find(|r| r.name == text).cloned().ok_or_else(|| {
        let names: Vec<&str> = known.iter().map(|r| r.name.as_str()).collect();
        anyhow!("no indexed repo is called {text:?} (indexed: {}); pass its path", names.join(", "))
    })
}
