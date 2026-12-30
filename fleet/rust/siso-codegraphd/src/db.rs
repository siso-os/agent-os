//! One SQLite file per repo. Names and module paths are stored once (`names`) and every edge is a few small integers,
//! clustered by the name it points at, so "who calls X" is one range read and needs no second index.

use std::fs;
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{bail, Context, Result};
use rusqlite::{params, Connection, OpenFlags, OptionalExtension};

use crate::walls::walls;

/// An index made with other client walls is as good as one of another version: it may hold files that must not be there.
fn schema() -> String {
    format!("2{}", walls().stamp)
}

const SCHEMA_SQL: &str = r#"
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS names (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, lang TEXT NOT NULL, mtime_ns INTEGER NOT NULL,
  size INTEGER NOT NULL, content_hash INTEGER NOT NULL, lines INTEGER NOT NULL, is_test INTEGER NOT NULL);
-- parent_id: name of the enclosing class/function ('' = top level); the qualified name is parent + '.' + name
CREATE TABLE IF NOT EXISTS symbols (
  id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, name_id INTEGER NOT NULL, parent_id INTEGER NOT NULL,
  kind INTEGER NOT NULL, exported INTEGER NOT NULL, start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
  signature TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS symbols_file ON symbols(file_id);
CREATE INDEX IF NOT EXISTS symbols_name ON symbols(name_id);
-- caller_id: the enclosing symbol (0 = module level); recv_id: what stands before the dot (names.id, '' = nothing)
CREATE TABLE IF NOT EXISTS edges (
  name_id INTEGER NOT NULL, file_id INTEGER NOT NULL, line INTEGER NOT NULL, kind INTEGER NOT NULL,
  caller_id INTEGER NOT NULL, recv_id INTEGER NOT NULL,
  PRIMARY KEY (name_id, file_id, line, kind, caller_id, recv_id)) WITHOUT ROWID;
-- tail_id: last part of the module path, which is how the importers of a file are looked up
CREATE TABLE IF NOT EXISTS imports (
  tail_id INTEGER NOT NULL, file_id INTEGER NOT NULL, line INTEGER NOT NULL, module_id INTEGER NOT NULL,
  PRIMARY KEY (tail_id, file_id, line, module_id)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS packages (dir TEXT PRIMARY KEY, name TEXT NOT NULL, entry TEXT NOT NULL) WITHOUT ROWID;
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
  name, about, content='', contentless_delete=1, detail='column', tokenize="unicode61 remove_diacritics 2");
CREATE VIEW IF NOT EXISTS symbols_v AS
  SELECT s.id, f.path AS file, n.name, p.name AS parent, s.kind, s.start_line, s.end_line, s.signature
  FROM symbols s JOIN files f ON f.id = s.file_id JOIN names n ON n.id = s.name_id JOIN names p ON p.id = s.parent_id;
CREATE VIEW IF NOT EXISTS edges_v AS
  SELECT e.caller_id, n.name AS callee_name, f.path AS file, e.line, e.kind
  FROM edges e JOIN files f ON f.id = e.file_id JOIN names n ON n.id = e.name_id;
"#;

fn tune(con: &Connection, cache_kib: u32) -> Result<()> {
    con.busy_timeout(Duration::from_secs(15))?;
    con.execute_batch(&format!("PRAGMA synchronous = NORMAL; PRAGMA temp_store = MEMORY; PRAGMA cache_size = -{cache_kib};"))?;
    Ok(())
}

/// Open for indexing; creates the file and tables. A file made by another schema version is replaced.
pub fn open_for_write(path: &Path) -> Result<Connection> {
    if let Some(dir) = path.parent().filter(|d| !d.as_os_str().is_empty()) {
        fs::create_dir_all(dir).with_context(|| format!("create {}", dir.display()))?;
    }
    let con = Connection::open(path).with_context(|| format!("open {}", path.display()))?;
    tune(&con, 8000)?;
    let tables: i64 = con.query_row("SELECT count(*) FROM sqlite_master", [], |r| r.get(0))?;
    if tables > 0 && schema_version(&con).as_deref() != Some(schema().as_str()) {
        if schema_version(&con).is_none() {
            bail!("{} is not a siso-codegraphd index", path.display());
        }
        drop(con);
        for suffix in ["", "-wal", "-shm"] {
            let _ = fs::remove_file(with_suffix(path, suffix));
        }
        return open_for_write(path);
    }
    con.execute_batch("PRAGMA journal_mode = WAL;")?;
    con.execute_batch(SCHEMA_SQL)?;
    con.execute("INSERT OR IGNORE INTO names(id, name) VALUES (0, '')", [])?;
    set_meta(&con, "schema", &schema())?;
    Ok(con)
}

/// Open for queries. None when there is no finished index there yet.
pub fn open_for_read(path: &Path) -> Result<Option<Connection>> {
    if !path.exists() {
        return Ok(None);
    }
    let finished = |con: Connection| -> Result<Option<Connection>> {
        tune(&con, 2000)?;
        let version: Option<String> =
            con.query_row("SELECT value FROM meta WHERE key = 'schema'", [], |r| r.get(0)).optional()?;
        let ready = version.as_deref() == Some(schema().as_str()) && get_meta(&con, "last_index_at")?.is_some();
        Ok(ready.then_some(con))
    };
    let flags = OpenFlags::SQLITE_OPEN_READ_WRITE | OpenFlags::SQLITE_OPEN_NO_MUTEX;
    let usual = Connection::open_with_flags(path, flags).map_err(Into::into).and_then(finished);
    // An agent in a sandbox may read the index and write nothing, not even SQLite's own side files.
    usual.or_else(|e: anyhow::Error| {
        let name = path.to_string_lossy().replace('%', "%25").replace('?', "%3f").replace('#', "%23");
        let flags = OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_URI | OpenFlags::SQLITE_OPEN_NO_MUTEX;
        let as_it_is = Connection::open_with_flags(format!("file:{name}?immutable=1"), flags);
        as_it_is.map_err(Into::into).and_then(finished).map_err(|_| e.context(format!("open {}", path.display())))
    })
}

fn schema_version(con: &Connection) -> Option<String> {
    con.query_row("SELECT value FROM meta WHERE key = 'schema'", [], |r| r.get(0)).ok()
}

pub fn get_meta(con: &Connection, key: &str) -> Result<Option<String>> {
    Ok(con.query_row("SELECT value FROM meta WHERE key = ?1", [key], |r| r.get(0)).optional()?)
}

pub fn set_meta(con: &Connection, key: &str, value: &str) -> Result<()> {
    con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?1, ?2)", params![key, value])?;
    Ok(())
}

pub fn with_suffix(path: &Path, suffix: &str) -> PathBuf {
    let mut s = path.as_os_str().to_owned();
    s.push(suffix);
    PathBuf::from(s)
}

pub fn disk_bytes(path: &Path) -> u64 {
    ["", "-wal", "-shm"].iter().filter_map(|s| fs::metadata(with_suffix(path, s)).ok()).map(|m| m.len()).sum()
}
