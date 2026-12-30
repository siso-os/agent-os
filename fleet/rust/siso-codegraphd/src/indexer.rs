//! Walk a repo and bring its index up to date. A file is skipped on (mtime, size) and only re-parsed when its content
//! hash changed too. Everything lands in one transaction, so a query never sees half an index.

use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::Read;
use std::path::Path;
use std::process::Command;
use std::sync::Mutex;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use anyhow::{bail, Context, Result};
use ignore::{WalkBuilder, WalkState};
use rayon::prelude::*;
use rusqlite::{params, Connection, Transaction};
use serde_json::{json, Value};
use xxhash_rust::xxh3::xxh3_64;

use crate::db::{self, get_meta, set_meta};
use crate::filters::{self, Lang};
use crate::left_out::{self, Blobs};
use crate::parser::{self, ParsedFile};
use crate::{repos, resolve};

/// Raise when the parser starts to find different things: the next run then rebuilds every index.
pub const PARSER_VERSION: &str = "2";

/// Files parsed before their rows are written: bounds how many syntax results are held at once.
const BATCH: usize = 512;

#[derive(Debug, Default, Clone)]
pub struct IndexStats {
    pub repo: String,
    pub root: String,
    pub db: String,
    pub scanned: usize,
    pub parsed: usize,
    pub touched: usize,
    pub unchanged: usize,
    pub deleted: usize,
    /// Never indexed: not code after all, too big, binary, or it looks like it holds a credential.
    pub left_out: usize,
    pub symbols: usize,
    pub edges: usize,
    pub full: bool,
    pub walk_ms: u64,
    pub elapsed_ms: u64,
    pub db_bytes: u64,
}

impl IndexStats {
    pub fn to_json(&self) -> Value {
        json!({
            "repo": self.repo, "root": self.root, "db": self.db, "scanned": self.scanned, "updated": self.parsed,
            "touched": self.touched, "unchanged": self.unchanged, "deleted": self.deleted, "left_out": self.left_out,
            "symbols_written": self.symbols, "edges_written": self.edges, "full": self.full, "walk_ms": self.walk_ms,
            "elapsed_ms": self.elapsed_ms, "db_bytes": self.db_bytes,
        })
    }
}

struct Known {
    id: i64,
    mtime_ns: i64,
    size: i64,
    hash: i64,
}

impl Known {
    fn is(&self, f: &Found) -> bool {
        self.mtime_ns == f.mtime_ns && self.size == f.size
    }
}

#[derive(Debug, Clone)]
pub struct Found {
    pub path: String,
    pub mtime_ns: i64,
    pub size: i64,
    /// Its name in Git, when the checkout leaves the file off the disk.
    pub blob: Option<String>,
}

enum Outcome {
    Unchanged,
    Touched,
    LeftOut,
    Parsed { lang: Lang, hash: i64, lines: i64, parsed: ParsedFile },
}

pub fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64())
}

type Listing = Mutex<(Vec<Found>, Vec<Found>)>;

/// Put a file on the list when it may hold code and no wall keeps it out.
fn note(root: &Path, rel: &str, blob: Option<String>, found: &Listing) {
    let package = resolve::basename(rel) == "package.json";
    if !(package || Lang::from_path(rel).is_some() || filters::may_be_script(rel)) || !filters::path_allowed(rel) {
        return;
    }
    let (mtime_ns, size) = match &blob {
        Some(blob) => (left_out::key(blob), left_out::IN_GIT),
        None => {
            let Some(meta) = fs::symlink_metadata(root.join(rel)).ok().filter(|m| m.is_file()) else { return };
            let mtime = meta.modified().ok().and_then(|t| t.duration_since(UNIX_EPOCH).ok());
            (mtime.map_or(0, |d| d.as_nanos() as i64), meta.len() as i64)
        }
    };
    let file = Found { path: rel.to_string(), mtime_ns, size, blob };
    let mut lists = found.lock().unwrap();
    if package {
        lists.1.push(file);
    } else {
        lists.0.push(file);
    }
}

/// Files committed in spite of a .gitignore rule: for git they are not ignored, so they are not for us either.
fn tracked_but_ignored(root: &Path) -> Vec<String> {
    if !root.join(".git").exists() {
        return Vec::new();
    }
    let out = Command::new("git").arg("-C").arg(root).args(["ls-files", "-z", "-c", "-i", "--exclude-standard"]).output();
    let out = out.map(|o| o.stdout).unwrap_or_default();
    out.split(|&b| b == 0).filter(|f| !f.is_empty()).filter_map(|f| String::from_utf8(f.to_vec()).ok()).collect()
}

/// Code files of a repo by path, honouring .gitignore and the walls in `filters`, and the package.json files next to them.
pub fn walk(root: &Path) -> Result<(Vec<Found>, Vec<Found>)> {
    let found = Listing::default();
    WalkBuilder::new(root)
        .hidden(false)
        .require_git(false)
        .git_global(false)
        .filter_entry(|e| {
            e.depth() == 0 || !e.file_type().is_some_and(|t| t.is_dir()) || !filters::skip_dir(&e.file_name().to_string_lossy())
        })
        .build_parallel()
        .run(|| {
            Box::new(|entry| {
                if let Ok(entry) = entry {
                    let rel = entry.path().strip_prefix(root).ok().and_then(Path::to_str);
                    if let Some(rel) = rel.filter(|_| entry.file_type().is_some_and(|t| t.is_file())) {
                        note(root, rel, None, &found);
                    }
                }
                WalkState::Continue
            })
        });
    for rel in tracked_but_ignored(root) {
        note(root, &rel, None, &found);
    }
    for (rel, blob) in left_out::list(root)? {
        note(root, &rel, Some(blob), &found);
    }
    let (mut files, mut packages) = found.into_inner().unwrap();
    for list in [&mut files, &mut packages] {
        // the one on disk comes first and is the one that stays
        list.sort_by(|a, b| (&a.path, a.blob.is_some()).cmp(&(&b.path, b.blob.is_some())));
        list.dedup_by(|a, b| a.path == b.path);
    }
    Ok((files, packages))
}

/// Language and text of a file, or None when it must stay out of the index.
pub fn read_code(path: &Path, rel: &str) -> Option<(Lang, String, i64)> {
    let mut file = File::open(path).ok()?;
    if file.metadata().ok()?.len() > filters::MAX_CODE_BYTES {
        return None;
    }
    let mut bytes = Vec::new();
    let lang = match Lang::from_path(rel) {
        Some(lang) => lang,
        None => {
            file.by_ref().take(128).read_to_end(&mut bytes).ok()?;
            Lang::from_shebang(&bytes)?
        }
    };
    file.read_to_end(&mut bytes).ok()?;
    admit(lang, bytes)
}

fn admit(lang: Lang, bytes: Vec<u8>) -> Option<(Lang, String, i64)> {
    if bytes.len() as u64 > filters::MAX_CODE_BYTES || filters::is_binary(&bytes) || filters::has_secret(&bytes) {
        return None;
    }
    let hash = xxh3_64(&bytes) as i64;
    let text = String::from_utf8(bytes).unwrap_or_else(|e| String::from_utf8_lossy(e.as_bytes()).into_owned());
    Some((lang, text, hash))
}

/// The text of the files in `batch` that Git holds for us, those that did not change left out.
fn texts_in_git(root: &Path, batch: &[Found], known: &HashMap<String, Known>) -> Result<HashMap<String, Vec<u8>>> {
    let wanted: Vec<(&Found, &str)> = batch
        .iter()
        .filter(|f| !known.get(&f.path).is_some_and(|k| k.is(f)))
        .filter_map(|f| Some((f, f.blob.as_deref()?)))
        .collect();
    let mut texts = HashMap::new();
    if wanted.is_empty() {
        return Ok(texts);
    }
    let mut git = Blobs::open(root)?;
    let mut missing = Vec::new();
    for (f, blob) in wanted {
        match git.read(blob)? {
            Some(text) => drop(texts.insert(f.path.clone(), text)),
            None => missing.push((f, blob)),
        }
    }
    if !missing.is_empty() && left_out::fetch(root, &missing.iter().map(|m| m.1).collect::<Vec<_>>()) {
        let mut git = Blobs::open(root)?;
        for (f, blob) in missing {
            if let Some(text) = git.read(blob)? {
                texts.insert(f.path.clone(), text);
            }
        }
    }
    Ok(texts)
}

fn code_of(root: &Path, file: &Found, in_git: &HashMap<String, Vec<u8>>) -> Option<(Lang, String, i64)> {
    if file.blob.is_none() {
        return read_code(&root.join(&file.path), &file.path);
    }
    let bytes = in_git.get(&file.path)?;
    let lang = Lang::from_path(&file.path).or_else(|| Lang::from_shebang(&bytes[..bytes.len().min(128)]))?;
    admit(lang, bytes.clone())
}

fn examine(root: &Path, file: &Found, known: Option<&Known>, in_git: &HashMap<String, Vec<u8>>) -> Outcome {
    if known.is_some_and(|k| k.is(file)) {
        return Outcome::Unchanged;
    }
    let Some((lang, text, hash)) = code_of(root, file, in_git) else {
        return Outcome::LeftOut;
    };
    if known.is_some_and(|k| k.hash == hash) {
        return Outcome::Touched;
    }
    Outcome::Parsed { lang, hash, lines: text.lines().count() as i64, parsed: parser::parse_file(lang, &text) }
}

/// Held for the length of a run: one writer per index, across processes.
pub fn lock(db_path: &Path, wait: bool) -> Result<Option<File>> {
    if let Some(dir) = db_path.parent().filter(|d| !d.as_os_str().is_empty()) {
        fs::create_dir_all(dir)?;
    }
    let path = db::with_suffix(db_path, ".lock");
    let file = File::options().create(true).truncate(false).write(true).open(&path)?;
    if wait {
        file.lock().with_context(|| format!("lock {}", path.display()))?;
        return Ok(Some(file));
    }
    Ok(file.try_lock().is_ok().then_some(file))
}

pub fn index_repo(root: &Path, db_path: &Path, full: bool) -> Result<IndexStats> {
    let _lock = lock(db_path, true)?;
    index_locked(root, db_path, full)
}

pub fn index_locked(root: &Path, db_path: &Path, full: bool) -> Result<IndexStats> {
    let start = Instant::now();
    let root = fs::canonicalize(root).with_context(|| format!("no such repo: {}", root.display()))?;
    if !root.is_dir() {
        bail!("not a directory: {}", root.display());
    }
    let mut con = db::open_for_write(db_path)?;
    let root_text = root.to_string_lossy().to_string();
    if let Some(other) = get_meta(&con, "root")?.filter(|r| *r != root_text) {
        bail!("{} already holds the index of {other}; give {root_text} its own --db", db_path.display());
    }
    let mut stats = IndexStats {
        repo: repos::name_for(&root),
        root: root_text.clone(),
        db: db_path.to_string_lossy().to_string(),
        full: full || get_meta(&con, "parser")?.as_deref() != Some(PARSER_VERSION),
        ..Default::default()
    };

    let (files, package_files) = walk(&root)?;
    stats.walk_ms = start.elapsed().as_millis() as u64;
    stats.scanned = files.len();

    let tx = con.transaction_with_behavior(rusqlite::TransactionBehavior::Immediate)?;
    if stats.full {
        tx.execute_batch(
            "DELETE FROM edges; DELETE FROM imports; DELETE FROM symbols; DELETE FROM files; DELETE FROM names WHERE id > 0;
             INSERT INTO symbols_fts(symbols_fts) VALUES ('delete-all');",
        )?;
    }
    let known = known_files(&tx)?;
    let mut writer = Writer { tx: &tx, names: HashMap::new(), edges: Vec::new(), imports: Vec::new(), stale: Vec::new() };

    let present: HashSet<&str> = files.iter().map(|f| f.path.as_str()).collect();
    for (path, k) in &known {
        if !present.contains(path.as_str()) {
            writer.forget(k.id)?;
            stats.deleted += 1;
        }
    }
    for batch in files.chunks(BATCH) {
        let in_git = texts_in_git(&root, batch, &known)?;
        let outcomes: Vec<Outcome> = batch.par_iter().map(|f| examine(&root, f, known.get(&f.path), &in_git)).collect();
        for (file, outcome) in batch.iter().zip(outcomes) {
            let old = known.get(&file.path);
            match outcome {
                Outcome::Unchanged => stats.unchanged += 1,
                Outcome::Touched => {
                    tx.prepare_cached("UPDATE files SET mtime_ns = ?1, size = ?2 WHERE path = ?3")?.execute(params![
                        file.mtime_ns,
                        file.size,
                        file.path
                    ])?;
                    stats.touched += 1;
                }
                Outcome::LeftOut => {
                    if let Some(k) = old {
                        writer.forget(k.id)?;
                        stats.deleted += 1;
                    }
                    stats.left_out += 1;
                }
                Outcome::Parsed { lang, hash, lines, parsed } => {
                    if let Some(k) = old {
                        writer.forget(k.id)?;
                    }
                    stats.symbols += parsed.symbols.len();
                    stats.edges += parsed.edges.len() + parsed.imports.len();
                    writer.add(file, lang, hash, lines, &parsed)?;
                    stats.parsed += 1;
                }
            }
        }
    }
    writer.flush()?;
    write_packages(&tx, &root, &package_files)?;
    if stats.full {
        tx.execute("INSERT INTO symbols_fts(symbols_fts) VALUES ('optimize')", [])?;
    }
    set_meta(&tx, "root", &root_text)?;
    set_meta(&tx, "name", &stats.repo)?;
    set_meta(&tx, "parser", PARSER_VERSION)?;
    set_meta(&tx, "last_index_at", &format!("{:.3}", now()))?;
    set_meta(&tx, "last_index_ms", &start.elapsed().as_millis().to_string())?;
    tx.commit()?;
    if stats.full || stats.parsed + stats.deleted > 200 {
        con.execute_batch("ANALYZE;")?;
    }
    // Readers may hold the log open; then the next run shrinks it.
    let _ = con.query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |_| Ok(()));
    stats.db_bytes = db::disk_bytes(db_path);
    stats.elapsed_ms = start.elapsed().as_millis() as u64;
    Ok(stats)
}

fn known_files(con: &Connection) -> Result<HashMap<String, Known>> {
    let mut stmt = con.prepare("SELECT path, id, mtime_ns, size, content_hash FROM files")?;
    let rows =
        stmt.query_map([], |r| Ok((r.get(0)?, Known { id: r.get(1)?, mtime_ns: r.get(2)?, size: r.get(3)?, hash: r.get(4)? })))?;
    Ok(rows.collect::<rusqlite::Result<_>>()?)
}

/// (added, changed, deleted) files on disk since the index was made.
pub fn pending(con: &Connection, root: &Path) -> Result<(usize, usize, usize)> {
    let mut known = known_files(con)?;
    let (mut new, mut changed) = (Vec::new(), 0);
    for f in walk(root)?.0 {
        match known.remove(&f.path) {
            Some(k) if !k.is(&f) => changed += 1,
            Some(_) => {}
            None => new.push(f),
        }
    }
    // only files that would really be indexed: not a Makefile, not one that holds a key
    let in_git = texts_in_git(root, &new, &known)?;
    let added = new.iter().filter(|f| code_of(root, f, &in_git).is_some()).count();
    Ok((added, changed, known.len()))
}

struct Writer<'t> {
    tx: &'t Transaction<'t>,
    names: HashMap<String, i64>,
    /// (name, file, line, kind, caller, receiver), sorted before writing so each table page is written once.
    edges: Vec<(i64, i64, u32, u8, i64, i64)>,
    imports: Vec<(i64, i64, u32, i64)>,
    stale: Vec<i64>,
}

impl Writer<'_> {
    fn name(&mut self, name: &str) -> Result<i64> {
        if name.is_empty() {
            return Ok(0);
        }
        if let Some(id) = self.names.get(name) {
            return Ok(*id);
        }
        let id = match resolve::name_id(self.tx, name)? {
            Some(id) => id,
            None => {
                self.tx.prepare_cached("INSERT INTO names(name) VALUES (?1)")?.execute([name])?;
                self.tx.last_insert_rowid()
            }
        };
        self.names.insert(name.to_string(), id);
        Ok(id)
    }

    fn forget(&mut self, file_id: i64) -> Result<()> {
        self.tx
            .prepare_cached("DELETE FROM symbols_fts WHERE rowid IN (SELECT id FROM symbols WHERE file_id = ?1)")?
            .execute([file_id])?;
        self.tx.prepare_cached("DELETE FROM symbols WHERE file_id = ?1")?.execute([file_id])?;
        self.tx.prepare_cached("DELETE FROM files WHERE id = ?1")?.execute([file_id])?;
        self.stale.push(file_id);
        Ok(())
    }

    fn add(&mut self, file: &Found, lang: Lang, hash: i64, lines: i64, parsed: &ParsedFile) -> Result<()> {
        // Never reuse the id of a forgotten file: its edges are only removed in `flush`.
        self.tx
            .prepare_cached(
                "INSERT INTO files(id, path, lang, mtime_ns, size, content_hash, lines, is_test)
                 VALUES ((SELECT max(coalesce((SELECT max(id) FROM files), 0), ?8) + 1), ?1, ?2, ?3, ?4, ?5, ?6, ?7)",
            )?
            .execute(params![
                file.path,
                lang.as_str(),
                file.mtime_ns,
                file.size,
                hash,
                lines,
                filters::is_test(&file.path),
                self.stale.iter().max().copied().unwrap_or(0)
            ])?;
        let file_id = self.tx.last_insert_rowid();
        let mut ids = Vec::with_capacity(parsed.symbols.len());
        for s in &parsed.symbols {
            let (name, parent) = (self.name(&s.name)?, self.name(&s.parent)?);
            self.tx
                .prepare_cached(
                    "INSERT INTO symbols(file_id, name_id, parent_id, kind, exported, start_line, end_line, signature)
                     VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8)",
                )?
                .execute(params![file_id, name, parent, s.kind as i64, s.exported, s.start_line, s.end_line, s.signature])?;
            let id = self.tx.last_insert_rowid();
            ids.push(id);
            let words = parser::identifier_words(&s.qname());
            let about = format!("{} {} {}", s.doc, s.signature, parser::identifier_words(&s.signature));
            self.tx.prepare_cached("INSERT INTO symbols_fts(rowid, name, about) VALUES (?1, ?2, ?3)")?.execute(params![
                id,
                format!("{} {words}", s.name),
                about
            ])?;
        }
        for e in &parsed.edges {
            let row = (self.name(&e.name)?, file_id, e.line, e.kind as u8, e.caller.map_or(0, |c| ids[c]), self.name(&e.recv)?);
            self.edges.push(row);
        }
        for i in &parsed.imports {
            let module = self.name(&i.module)?;
            for tail in resolve::tails(&i.module, lang.as_str()) {
                let tail = self.name(&tail)?;
                self.imports.push((tail, file_id, i.line, module));
            }
        }
        Ok(())
    }

    fn flush(mut self) -> Result<()> {
        if !self.stale.is_empty() {
            self.tx.execute_batch("CREATE TEMP TABLE IF NOT EXISTS stale(id INTEGER PRIMARY KEY); DELETE FROM stale;")?;
            for id in &self.stale {
                self.tx.prepare_cached("INSERT INTO stale(id) VALUES (?1)")?.execute([id])?;
            }
            self.tx.execute_batch(
                "DELETE FROM edges WHERE file_id IN (SELECT id FROM stale);
                 DELETE FROM imports WHERE file_id IN (SELECT id FROM stale); DROP TABLE stale;",
            )?;
        }
        self.edges.sort_unstable();
        for (name, file, line, kind, caller, recv) in self.edges {
            self.tx
                .prepare_cached("INSERT OR IGNORE INTO edges(name_id, file_id, line, kind, caller_id, recv_id) VALUES (?1, ?2, ?3, ?4, ?5, ?6)")?
                .execute(params![name, file, line, kind, caller, recv])?;
        }
        self.imports.sort_unstable();
        for (tail, file, line, module) in self.imports {
            self.tx
                .prepare_cached("INSERT OR IGNORE INTO imports(tail_id, file_id, line, module_id) VALUES (?1, ?2, ?3, ?4)")?
                .execute(params![tail, file, line, module])?;
        }
        Ok(())
    }
}

fn write_packages(tx: &Transaction<'_>, root: &Path, files: &[Found]) -> Result<()> {
    tx.execute("DELETE FROM packages", [])?;
    let mut in_git = texts_in_git(root, files, &HashMap::new())?;
    for f in files {
        let rel = &f.path;
        let package =
            in_git.remove(rel).or_else(|| fs::read(root.join(rel)).ok()).and_then(|b| serde_json::from_slice::<Value>(&b).ok());
        let Some(package) = package else { continue };
        let Some(name) = package["name"].as_str().filter(|n| !n.is_empty()) else { continue };
        let entry = ["exports", "main", "module", "types"].iter().map(|k| &package[*k]).find(|v| !v.is_null());
        tx.execute(
            "INSERT OR REPLACE INTO packages(dir, name, entry) VALUES (?1, ?2, ?3)",
            params![resolve::dirname(rel), name, entry.unwrap_or(&Value::Null).to_string()],
        )?;
    }
    Ok(())
}
