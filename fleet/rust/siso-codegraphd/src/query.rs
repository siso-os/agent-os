//! Questions about one index. Each returns JSON with the field names of `siso-codegraph --json`; `format` turns it into text.

use std::cell::RefCell;
use std::cmp::Reverse;
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::time::Instant;

use anyhow::{anyhow, bail, Result};
use memchr::memmem::Finder;
use rayon::prelude::*;
use rusqlite::{params, Connection, OptionalExtension, Row, ToSql};
use serde_json::{json, Value};

use crate::db::{self, get_meta};
use crate::filters::has_secret;
use crate::indexer;
use crate::left_out::{self, Blobs};
use crate::parser::{self, identifier_words, join_name, EdgeKind, SymbolKind};
use crate::resolve::{self, basename, name_id, Package};

pub struct Graph<'c> {
    con: &'c Connection,
    pub repo: String,
    pub root: PathBuf,
    lines: RefCell<HashMap<String, Vec<String>>>,
    git: RefCell<Option<Blobs>>,
}

#[derive(Debug, Clone)]
struct Sym {
    id: i64,
    path: String,
    name: String,
    qname: String,
    kind: &'static str,
    exported: bool,
    start: u32,
    end: u32,
    signature: String,
    is_test: bool,
    /// How well it covers a description, 0 when it was asked for by name.
    score: f64,
}

const SYM: &str =
    "SELECT s.id, f.path, n.name, p.name, s.kind, s.exported, s.start_line, s.end_line, s.signature, f.is_test, s.file_id
  FROM symbols s JOIN files f ON f.id = s.file_id JOIN names n ON n.id = s.name_id JOIN names p ON p.id = s.parent_id";

fn sym(r: &Row<'_>) -> rusqlite::Result<Sym> {
    let (name, parent): (String, String) = (r.get(2)?, r.get(3)?);
    Ok(Sym {
        id: r.get(0)?,
        path: r.get(1)?,
        qname: join_name(&parent, &name),
        name,
        kind: SymbolKind::from_id(r.get(4)?),
        exported: r.get(5)?,
        start: r.get(6)?,
        end: r.get(7)?,
        signature: r.get(8)?,
        is_test: r.get(9)?,
        score: 0.0,
    })
}

struct Site {
    path: String,
    line: u32,
    kind: i64,
    is_test: bool,
    caller: Option<String>,
    recv: String,
    score: i64,
    linked: bool,
    shadowed: bool,
}

fn ms(t: Instant) -> f64 {
    (t.elapsed().as_secs_f64() * 100_000.0).round() / 100.0
}

/// Where `text` has the word: "siso-pay", not "siso-payments" or "my-siso-pay".
fn whole_word(text: &[u8], word: &Finder<'_>) -> Option<usize> {
    let letter = |b: u8| b.is_ascii_alphanumeric() || b == b'_';
    word.find_iter(text).find(|&at| {
        let before = at == 0 || !(letter(text[at - 1]) || text[at - 1] == b'-');
        before && text.get(at + word.needle().len()).is_none_or(|b| !letter(*b))
    })
}

fn clip(line: &str) -> String {
    let line = line.trim();
    if line.chars().count() > 160 {
        line.chars().take(157).chain("...".chars()).collect()
    } else {
        line.to_string()
    }
}

/// What other files call this file when they run it or point at it: its name, or folder and name when the name is common.
fn mention_tokens(path: &str) -> Vec<String> {
    const COMMON: &[&str] = &[
        "index",
        "__init__",
        "main",
        "utils",
        "util",
        "types",
        "constants",
        "config",
        "helpers",
        "lib",
        "mod",
        "app",
        "server",
        "client",
        "common",
        "test",
        "cli",
        "run",
        "setup",
        "README",
        "package",
    ];
    let (base, stem) = (basename(path), resolve::stem(path));
    if COMMON.contains(&stem) || stem.len() < 4 {
        let from = path.rmatch_indices('/').nth(1).map_or(0, |(i, _)| i + 1);
        return vec![path[from..].to_string()];
    }
    let mut out = vec![base.to_string()];
    if stem != base && ["bin/", "scripts/"].iter().any(|d| path.starts_with(d)) {
        out.push(stem.to_string());
    }
    out
}

/// Does a part of the path begin with `word`?
fn path_says(path: &str, word: &str) -> bool {
    path.split(['/', '-', '.', '_']).any(|p| p.get(..word.len()).is_some_and(|s| s.eq_ignore_ascii_case(word)))
}

/// "shop:src/desk.ts:Desk::open" style separators, as "Desk.open".
fn dotted(symbol: &str) -> String {
    symbol.trim().replace("::", ".").replace('#', ".")
}

impl<'c> Graph<'c> {
    pub fn new(con: &'c Connection) -> Result<Self> {
        let root = PathBuf::from(get_meta(con, "root")?.ok_or_else(|| anyhow!("the index has no repo"))?);
        let repo = get_meta(con, "name")?.unwrap_or_default();
        Ok(Graph { con, repo, root, lines: Default::default(), git: Default::default() })
    }

    fn syms(&self, rest: &str, args: &[&dyn ToSql]) -> Result<Vec<Sym>> {
        let mut stmt = self.con.prepare_cached(&format!("{SYM} {rest}"))?;
        let rows = stmt.query_map(args, sym)?;
        Ok(rows.collect::<rusqlite::Result<_>>()?)
    }

    fn sym_json(&self, s: &Sym, how: &str) -> Value {
        let mut out = json!({"repo": self.repo, "relpath": s.path, "start": s.start, "end": s.end, "name": s.name,
               "qname": s.qname, "kind": s.kind, "signature": s.signature, "loc": self.loc(s), "match": how, "test": s.is_test});
        if s.score != 0.0 {
            out["score"] = json!((s.score * 100.0).round() / 100.0);
        }
        out
    }

    fn loc(&self, s: &Sym) -> String {
        format!("{}:{}:{}-{}", self.repo, s.path, s.start, s.end)
    }

    fn code_line(&self, path: &str, line: u32) -> String {
        let mut cache = self.lines.borrow_mut();
        let lines = cache.entry(path.to_string()).or_insert_with(|| self.read_lines(path));
        clip(lines.get(line as usize - 1).map_or("", String::as_str))
    }

    fn read_lines(&self, path: &str) -> Vec<String> {
        String::from_utf8_lossy(&self.read(path)).lines().map(str::to_string).collect()
    }

    /// The text of an indexed file as it is now, from Git when the checkout leaves it out. Empty when it has come to hold
    /// a credential since it was indexed.
    fn read(&self, path: &str) -> Vec<u8> {
        let from_git = || {
            let sql = "SELECT mtime_ns FROM files WHERE path = ?1 AND size = ?2";
            let key = self.con.query_row(sql, params![path, left_out::IN_GIT], |r| r.get::<_, i64>(0)).ok()?;
            let mut git = self.git.borrow_mut();
            if git.is_none() {
                *git = Blobs::open(&self.root).ok();
            }
            git.as_mut()?.read(&left_out::blob(key)).ok()?
        };
        let bytes = fs::read(self.root.join(path)).ok().or_else(from_git).unwrap_or_default();
        if has_secret(&bytes) {
            return Vec::new();
        }
        bytes
    }

    /// Run `look` over the text of every indexed file, several at a time.
    fn scan<T: Send>(&self, look: impl Fn(&str, bool, &[u8]) -> Option<T> + Sync) -> Result<Vec<T>> {
        let mut stmt = self.con.prepare("SELECT path, is_test, mtime_ns, size FROM files ORDER BY path")?;
        let files = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?)))?;
        let files = files.collect::<rusqlite::Result<Vec<(String, bool, i64, i64)>>>()?;
        let (in_git, on_disk): (Vec<_>, Vec<_>) = files.into_iter().partition(|f| f.3 == left_out::IN_GIT);
        let see = |path: &str, test: bool, bytes: &[u8]| if has_secret(bytes) { None } else { look(path, test, bytes) };
        let root = &self.root;
        let read = |path: &str| fs::read(root.join(path)).ok();
        let mut out: Vec<T> = on_disk.par_iter().filter_map(|(path, test, ..)| see(path, *test, &read(path)?)).collect();
        if !in_git.is_empty() {
            let mut git = Blobs::open(&self.root)?;
            for some in in_git.chunks(256) {
                let texts = some.iter().map(|f| git.read(&left_out::blob(f.2))).collect::<Result<Vec<_>>>()?;
                out.par_extend(
                    some.par_iter().zip(texts).filter_map(|((path, test, ..), text)| see(path, *test, &read(path).or(text)?)),
                );
            }
        }
        Ok(out)
    }

    // --- status ----------------------------------------------------------------------------------------------------

    pub fn status(&self, db_path: &Path) -> Result<Value> {
        let one = |sql: &str| self.con.query_row(sql, [], |r| r.get::<_, i64>(0));
        let mut stmt = self.con.prepare("SELECT lang, count(*) FROM files GROUP BY lang")?;
        let langs: BTreeMap<String, i64> =
            stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect::<rusqlite::Result<_>>()?;
        let (refs, imports) =
            (one("SELECT count(*) FROM edges")?, one("SELECT count(DISTINCT file_id * 1000000 + line) FROM imports")?);
        let at: f64 = get_meta(self.con, "last_index_at")?.and_then(|v| v.parse().ok()).unwrap_or(0.0);
        let took: i64 = get_meta(self.con, "last_index_ms")?.and_then(|v| v.parse().ok()).unwrap_or(0);
        let (added, changed, deleted) = indexer::pending(self.con, &self.root)?;
        Ok(json!({
            "db": db_path.to_string_lossy(), "db_bytes": db::disk_bytes(db_path), "repo": self.repo, "root": self.root.to_string_lossy(),
            "files": langs.values().sum::<i64>(), "langs": langs, "symbols": one("SELECT count(*) FROM symbols")?,
            "refs": refs, "imports": imports, "edges": refs + imports, "packages": one("SELECT count(*) FROM packages")?,
            "last_index_at": at, "last_index_age_s": (indexer::now() - at).max(0.0) as i64, "last_index_ms": took,
            "stale": added + changed + deleted > 0, "pending": {"added": added, "changed": changed, "deleted": deleted},
        }))
    }

    // --- find ------------------------------------------------------------------------------------------------------

    /// A name ("openDesk", "Desk.open"), or a few words saying what the code does ("qr code payment").
    pub fn find(&self, query: &str, kind: Option<&str>, limit: usize) -> Result<Value> {
        let t = Instant::now();
        let q = query.trim();
        let limit = limit.clamp(1, 500);
        let kinds: Vec<&str> = kind.unwrap_or("").split(',').map(str::trim).filter(|k| !k.is_empty()).collect();
        let mut hits: Vec<(Sym, &str)> = Vec::new();
        let mut seen = HashSet::new();
        let mut add = |rows: Vec<Sym>, how: &'static str| {
            for s in rows {
                if (kinds.is_empty() || kinds.contains(&s.kind)) && seen.insert(s.id) {
                    hits.push((s, how));
                }
            }
            hits.len() >= limit
        };
        let mut done = q.is_empty() || add(self.named(q)?, "exact");
        let asked = description_words(q);
        if !done && asked.len() > 1 {
            done = add(self.described(&asked, limit)?, "words");
        }
        if !done && !q.contains(char::is_whitespace) {
            done = add(self.prefixed(&dotted(q), limit * 2)?, "prefix");
        }
        if !done {
            let words: Vec<String> =
                identifier_words(q).split(' ').filter(|w| !w.is_empty()).map(|w| format!("\"{w}\"*")).collect();
            if !words.is_empty() {
                let rows = self.syms(
                    "JOIN symbols_fts ON symbols_fts.rowid = s.id WHERE symbols_fts MATCH ?1
                     ORDER BY bm25(symbols_fts, 10.0, 1.0) + f.is_test * 2.0 - s.exported * 0.5 + length(n.name) * 0.02 LIMIT ?2",
                    params![words.join(" AND "), (limit * 4) as i64],
                )?;
                done = add(rows, "fts");
            }
        }
        let parts = description_words(&q.replace(['-', '_', '/', '.', ':'], " "));
        if !done && asked.is_empty() && parts.len() > 1 {
            add(self.spread(&parts, limit)?, "path");
        }
        hits.truncate(limit);
        let results: Vec<Value> = hits.iter().map(|(s, how)| self.sym_json(s, how)).collect();
        Ok(json!({"query": query, "count": results.len(), "results": results, "ms": ms(t)}))
    }

    /// Symbols called exactly this; when there are none, the same in any case.
    fn named(&self, symbol: &str) -> Result<Vec<Sym>> {
        let full = dotted(symbol);
        let (parent, name) = full.rsplit_once('.').unwrap_or(("", &full));
        let fits = |rows: Vec<Sym>, same: fn(&str, &str) -> bool| {
            let tail = format!(".{full}");
            rows.into_iter()
                .filter(|s| {
                    let end = s.qname.len().checked_sub(tail.len()).and_then(|i| s.qname.get(i..));
                    parent.is_empty() || same(&s.qname, &full) || end.is_some_and(|e| same(e, &tail))
                })
                .collect::<Vec<Sym>>()
        };
        let mut rows = match name_id(self.con, name)? {
            Some(id) => fits(self.syms("WHERE s.name_id = ?1", params![id])?, |a, b| a == b),
            None => Vec::new(),
        };
        if rows.is_empty() {
            let any_case =
                self.syms("WHERE s.name_id IN (SELECT id FROM names WHERE name = ?1 COLLATE NOCASE)", params![name])?;
            rows = fits(any_case, |a, b| a.eq_ignore_ascii_case(b));
        }
        rows.sort_by_cached_key(|s| {
            let body = matches!(s.kind, "function" | "method" | "class" | "struct" | "trait");
            (s.is_test, s.qname != full, !s.exported, !body, Reverse(s.end - s.start), s.path.clone(), s.start)
        });
        Ok(rows)
    }

    fn prefixed(&self, q: &str, limit: usize) -> Result<Vec<Sym>> {
        let name = q.rsplit('.').next().unwrap_or(q);
        if name != q || name.is_empty() {
            return Ok(Vec::new());
        }
        self.syms(
            "WHERE s.name_id IN (SELECT id FROM names WHERE name >= ?1 AND name < ?1 || char(1114111))
             ORDER BY f.is_test, length(n.name), s.exported DESC, f.path, s.start_line LIMIT ?2",
            params![name, limit as i64],
        )
    }

    /// `board-compare` is `Compare` in apps/board: each word is in the symbol's own text or in the path of its file.
    fn spread(&self, words: &[String], limit: usize) -> Result<Vec<Sym>> {
        let mut own: HashMap<i64, (i64, usize)> = HashMap::new();
        let mut stmt = self.con.prepare_cached(
            "SELECT s.id, s.file_id FROM symbols_fts JOIN symbols s ON s.id = symbols_fts.rowid WHERE symbols_fts MATCH ?1",
        )?;
        for (i, word) in words.iter().enumerate() {
            let mut rows = stmt.query([format!("\"{word}\"*")])?;
            while let Some(r) = rows.next()? {
                own.entry(r.get(0)?).or_insert((r.get(1)?, 0)).1 |= 1 << i;
            }
        }
        let mut stmt = self.con.prepare_cached("SELECT id, path FROM files")?;
        let in_path =
            |path: &str| words.iter().enumerate().filter(|(_, w)| path_says(path, w)).map(|(i, _)| 1 << i).sum::<usize>();
        let paths: HashMap<i64, usize> =
            stmt.query_map([], |r| Ok((r.get(0)?, in_path(&r.get::<_, String>(1)?))))?.collect::<rusqlite::Result<_>>()?;
        let all = (1 << words.len()) - 1;
        let mut found: Vec<(u32, i64)> = own
            .iter()
            .filter(|(_, (file, said))| said | paths[file] == all)
            .map(|(id, (_, said))| (said.count_ones(), *id))
            .collect();
        found.sort_by_key(|(said, id)| (Reverse(*said), *id));
        let mut out = Vec::new();
        for (_, id) in found.iter().take(limit * 4) {
            out.extend(self.syms("WHERE s.id = ?1", params![id])?);
        }
        for (file, _) in paths.iter().filter(|(_, said)| **said == all).take(limit) {
            out.extend(
                self.syms("WHERE s.file_id = ?1 ORDER BY s.exported DESC, s.start_line LIMIT ?2", params![file, limit as i64])?,
            );
        }
        out.sort_by_cached_key(|s| {
            (s.is_test, Reverse(own.get(&s.id).map_or(0, |o| o.1.count_ones())), !s.exported, s.path.clone(), s.start)
        });
        Ok(out)
    }

    /// The best symbol of each file that covers a description best. The words of a job are spread over a file (one in its
    /// folder, one in a function's name, one in a comment), so a word counts wherever the file has it, once, and a rare
    /// word counts for more than a common one. Same scoring as `_describe` in tools/codegraph/query.py.
    fn described(&self, asked: &[String], limit: usize) -> Result<Vec<Sym>> {
        let mut stmt = self.con.prepare_cached("SELECT id, path, is_test FROM files")?;
        let files: Vec<(i64, String, bool)> =
            stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))?.collect::<rusqlite::Result<_>>()?;
        let (mut file_marks, mut symbol_marks): (HashMap<i64, (f64, usize)>, HashMap<i64, f64>) = Default::default();
        let mut match_word = self.con.prepare_cached(
            "SELECT s.id, s.file_id FROM symbols_fts JOIN symbols s ON s.id = symbols_fts.rowid WHERE symbols_fts MATCH ?1",
        )?;
        for word in asked {
            let (mut here, mut mine): (HashMap<i64, f64>, HashMap<i64, f64>) = Default::default();
            for (column, weight) in [("about", 0.6), ("name", 1.0)] {
                let mut rows = match_word.query([format!("{{{column}}} : \"{word}\"*")])?;
                while let Some(r) = rows.next()? {
                    mine.insert(r.get(0)?, weight);
                    here.insert(r.get(1)?, weight);
                }
            }
            for (id, path, _) in &files {
                if path_says(path, word) {
                    here.insert(*id, 2.0);
                }
            }
            let rare = (1.0 + files.len() as f64 / (1.0 + here.len() as f64)).ln();
            for (id, weight) in here {
                let mark = file_marks.entry(id).or_default();
                *mark = (mark.0 + rare * weight, mark.1 + 1);
            }
            for (id, weight) in mine {
                *symbol_marks.entry(id).or_default() += rare * weight;
            }
        }
        let tests: HashSet<i64> = files.iter().filter(|f| f.2).map(|f| f.0).collect();
        let mark = |id: i64| {
            let (sum, met) = file_marks[&id];
            sum * met as f64 / asked.len() as f64 - if tests.contains(&id) { 2.0 } else { 0.0 }
        };
        let mut ranked: Vec<(i64, f64)> = file_marks.keys().map(|id| (*id, mark(*id))).collect();
        ranked.sort_by(|a, b| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0)));
        ranked.truncate(limit * 4);
        let mut out = Vec::new();
        for (id, value) in &ranked {
            // a file that only has a common word of the question is noise, not an answer
            if out.len() >= limit || *value < ranked[0].1 * 0.3 {
                break;
            }
            let best = self.syms("WHERE s.file_id = ?1", params![id])?.into_iter().max_by(|a, b| {
                let key = |s: &Sym| (symbol_marks.get(&s.id).copied().unwrap_or(0.0), s.exported, s.end - s.start);
                let (a, b) = (key(a), key(b));
                a.0.total_cmp(&b.0).then((a.1, a.2).cmp(&(b.1, b.2)))
            });
            out.extend(best.map(|s| Sym { score: *value, ..s }));
        }
        Ok(out)
    }

    // --- callers ---------------------------------------------------------------------------------------------------

    /// Every place that calls, imports or hands on a symbol. Matching is by name, so places are ranked: files that import
    /// the file defining it first, files with a definition of their own under the same name last.
    fn sites(&self, symbol: &str, def_file: Option<&str>, packages: &[Package]) -> Result<(Vec<Site>, Option<String>, usize)> {
        let full = dotted(symbol);
        let (parent, name) = full.rsplit_once('.').unwrap_or(("", &full));
        let owner = parent.rsplit('.').next().unwrap_or("");
        let defs: HashSet<String> = self
            .named(&full)?
            .into_iter()
            .chain(if parent.is_empty() { Vec::new() } else { self.named(name)? })
            .filter(|s| !s.is_test && s.name == name && !matches!(s.kind, "type" | "const"))
            .map(|s| s.path)
            .collect();
        let exact: HashSet<String> = self.named(&full)?.into_iter().filter(|s| !s.is_test).map(|s| s.path).collect();
        let def_file = def_file.map(str::to_string).or_else(|| {
            let one = if exact.len() == 1 { &exact } else { &defs };
            if one.len() == 1 {
                one.iter().next().cloned()
            } else {
                None
            }
        });
        let mut near: HashSet<String> = HashSet::new();
        if let Some(def) = &def_file {
            near.extend(resolve::importers(self.con, def, packages)?.into_iter().map(|i| i.path));
            near.insert(def.clone());
        }
        let mut out: Vec<Site> = Vec::new();
        let mut seen: HashSet<(String, u32)> = HashSet::new();
        if let Some(id) = name_id(self.con, name)? {
            let mut stmt = self.con.prepare_cached(
                "SELECT f.path, e.line, e.kind, f.is_test, n.name, p.name, v.name FROM edges e JOIN files f ON f.id = e.file_id
                 JOIN names v ON v.id = e.recv_id LEFT JOIN symbols s ON s.id = e.caller_id
                 LEFT JOIN names n ON n.id = s.name_id LEFT JOIN names p ON p.id = s.parent_id
                 WHERE e.name_id = ?1 ORDER BY e.file_id, e.line, e.kind",
            )?;
            let mut rows = stmt.query([id])?;
            while let Some(r) = rows.next()? {
                let (path, line): (String, u32) = (r.get(0)?, r.get(1)?);
                if !seen.insert((path.clone(), line)) {
                    continue;
                }
                let (kind, is_test, recv): (i64, bool, String) = (r.get(2)?, r.get(3)?, r.get(6)?);
                let caller = r
                    .get::<_, Option<String>>(4)?
                    .map(|n| join_name(&r.get::<_, Option<String>>(5).ok().flatten().unwrap_or_default(), &n));
                let (linked, shadowed) = (near.contains(&path), defs.contains(&path) && !near.contains(&path));
                let own = matches!(recv.as_str(), "this" | "self" | "cls" | "Self" | "super");
                let mut score = 0;
                if !owner.is_empty() {
                    let inside = caller.as_deref().is_some_and(|c| c.split('.').any(|p| p == owner));
                    if recv == owner || (own && inside) {
                        score -= 2;
                    } else if !recv.is_empty() && !own {
                        score += 1;
                    }
                }
                score += 3 * i64::from(is_test) + i64::from(kind != EdgeKind::Call as i64);
                score += if linked {
                    -4
                } else if shadowed {
                    5
                } else {
                    0
                };
                out.push(Site { path, line, kind, is_test, caller, recv, score, linked, shadowed });
            }
        }
        out.sort_by(|a, b| (a.score, &a.path, a.line).cmp(&(b.score, &b.path, b.line)));
        Ok((out, def_file, defs.len()))
    }

    fn site_json(&self, s: &Site, level: usize) -> Value {
        let caller = match (&s.caller, s.kind == EdgeKind::Import as i64) {
            (_, true) => "<import>",
            (Some(c), _) => c,
            _ => "<module>",
        };
        json!({"repo": self.repo, "relpath": s.path, "line": s.line, "caller": caller, "via": s.recv, "kind": EdgeKind::from_id(s.kind),
               "test": s.is_test, "linked": s.linked, "shadowed": s.shadowed, "level": level, "code": self.code_line(&s.path, s.line)})
    }

    /// Callers of a symbol; with depth above 1 also the callers of those callers. Past the first level only calls that are
    /// tied to the definition by an import, or whose name exists once, are followed: a chain of same-name guesses is noise.
    pub fn callers(&self, symbol: &str, depth: usize, limit: usize) -> Result<Value> {
        let t = Instant::now();
        let limit = limit.clamp(1, 500);
        let packages = resolve::packages(self.con)?;
        let (first, def, defs) = self.sites(symbol, None, &packages)?;
        let mut total = first.len();
        let mut results: Vec<Value> = first.iter().take(limit).map(|s| self.site_json(s, 1)).collect();
        let mut seen: HashSet<(String, String)> = HashSet::from([(def.clone().unwrap_or_default(), dotted(symbol))]);
        let mut frontier = next_callers(&first, defs, &mut seen);
        for level in 2..=depth.clamp(1, 6) {
            let mut found: Vec<Site> = Vec::new();
            for (path, caller) in &frontier {
                let (sites, _, defs) = self.sites(caller, Some(path), &packages)?;
                found.extend(sites.into_iter().filter(|s| s.linked || (defs <= 1 && !s.shadowed)));
            }
            if found.is_empty() {
                break;
            }
            total += found.len();
            let room = limit.saturating_sub(results.len());
            results.extend(found.iter().take(room).map(|s| self.site_json(s, level)));
            frontier = next_callers(&found, 1, &mut seen);
        }
        let repos: &[&str] = if total > 0 { &[&self.repo] } else { &[] };
        Ok(json!({"symbol": symbol, "depth": depth, "total": total, "repos": repos, "results": results,
                  "definition": def.map(|d| format!("{}:{d}", self.repo)), "definitions": defs, "ms": ms(t)}))
    }

    // --- blast -----------------------------------------------------------------------------------------------------

    /// What a change can reach. A file reaches the files that import it, and theirs. A symbol reaches the files that use
    /// it, then the files that use the functions doing so.
    pub fn blast(&self, target: &str, depth: usize, limit: usize) -> Result<Value> {
        let t = Instant::now();
        let packages = resolve::packages(self.con)?;
        let limit = limit.clamp(1, 1000);
        let depth = depth.clamp(1, 10);
        let path = self.relative(target);
        let is_file =
            self.file_id(&path)?.is_some() || (crate::filters::path_allowed(&path) && left_out::is_note(&self.root, &path));
        let (start, symbol, levels) = if is_file {
            (path.clone(), None, self.file_blast(&path, depth, &packages)?)
        } else {
            let def = self.definition(target)?;
            let levels = self.symbol_blast(&def, depth, &packages)?;
            (def.path, Some(def.qname), levels)
        };
        let importers: usize = levels.iter().map(Vec::len).sum();
        let mut tests: BTreeMap<String, &str> = BTreeMap::new();
        for x in levels.iter().flatten().filter(|x| x["test"] == true) {
            tests.insert(x["relpath"].as_str().unwrap_or("").to_string(), if is_file { "imports" } else { "uses" });
        }
        let stem = resolve::stem(&start);
        let mut stmt = self.con.prepare_cached("SELECT path FROM files WHERE is_test = 1")?;
        let mut rows = stmt.query([])?;
        while let Some(r) = rows.next()? {
            let test: String = r.get(0)?;
            if test != start && tests_by_name(basename(&test), stem) {
                tests.entry(test).or_insert("name");
            }
        }
        let tokens = if is_file { mention_tokens(&start) } else { Vec::new() };
        let known: HashSet<&str> = levels.iter().flatten().filter_map(|x| x["relpath"].as_str()).collect();
        let mut mentions = Vec::new();
        for (path, test, line, code) in self.mentions(&tokens)? {
            if path == start || known.contains(path.as_str()) || tests.contains_key(&path) {
                continue;
            }
            if test {
                tests.insert(path, "mentions");
            } else {
                mentions.push(json!({"repo": self.repo, "relpath": path, "line": line, "code": code, "test": false}));
            }
        }
        let mentioned = mentions.len();
        mentions.truncate(limit);
        let total_tests = tests.len();
        let tests: Vec<Value> =
            tests.iter().take(limit).map(|(p, why)| json!({"repo": self.repo, "relpath": p, "why": why})).collect();
        let shown: Vec<&[Value]> = levels.iter().map(|l| &l[..l.len().min(limit)]).collect();
        Ok(json!({"repo": self.repo, "relpath": start, "symbol": symbol, "depth": depth,
                  "levels": shown, "importers_total": importers, "tests": tests, "tests_total": total_tests,
                  "tokens": tokens, "string_refs": mentions, "string_refs_total": mentioned, "ms": ms(t)}))
    }

    /// Files that say one of `tokens` as a word of its own: scripts are run by name, not imported. The first line of each,
    /// code before notes and settings.
    fn mentions(&self, tokens: &[String]) -> Result<Vec<(String, bool, u32, String)>> {
        if tokens.is_empty() {
            return Ok(Vec::new());
        }
        let finders: Vec<_> = tokens.iter().map(|t| Finder::new(t.as_bytes())).collect();
        let mut out = self.scan(|path, test, text| {
            let at = finders.iter().filter_map(|f| whole_word(text, f)).min()?;
            let start = text[..at].iter().rposition(|b| *b == b'\n').map_or(0, |i| i + 1);
            let end = text[at..].iter().position(|b| *b == b'\n').map_or(text.len(), |i| at + i);
            let line = text[..at].iter().filter(|b| **b == b'\n').count() as u32 + 1;
            Some((path.to_string(), test, line, clip(&String::from_utf8_lossy(&text[start..end]))))
        })?;
        out.sort();
        let code = out.len();
        for (path, line, text) in left_out::grep(&self.root, tokens) {
            let named = finders.iter().any(|f| whole_word(text.as_bytes(), f).is_some());
            if named && crate::filters::path_allowed(&path) && !has_secret(text.as_bytes()) {
                out.push((path, false, line, clip(&text)));
            }
        }
        out[code..].sort();
        out.dedup_by(|a, b| a.0 == b.0);
        Ok(out)
    }

    fn file_blast(&self, path: &str, depth: usize, packages: &[Package]) -> Result<Vec<Vec<Value>>> {
        let mut seen = HashSet::from([path.to_string()]);
        let mut frontier = vec![path.to_string()];
        let mut levels = Vec::new();
        for level in 1..=depth {
            let (mut next, mut found) = (Vec::new(), Vec::new());
            for file in &frontier {
                for i in resolve::importers(self.con, file, packages)? {
                    if seen.insert(i.path.clone()) {
                        found.push(json!({"repo": self.repo, "relpath": i.path, "line": i.line, "via": i.module,
                                          "imports": format!("{}:{file}", self.repo), "level": level, "test": i.is_test}));
                        next.push(i.path);
                    }
                }
            }
            if found.is_empty() {
                break;
            }
            levels.push(found);
            frontier = next;
        }
        Ok(levels)
    }

    /// The best definition for `symbol` or `file:symbol`.
    fn definition(&self, target: &str) -> Result<Sym> {
        let (hint, symbol) = match target.rsplit_once(':') {
            Some((file, symbol)) if self.file_id(&self.relative(file))?.is_some() => (Some(self.relative(file)), symbol),
            _ => (None, target),
        };
        let def = self.named(symbol)?.into_iter().find(|s| hint.as_ref().is_none_or(|h| *h == s.path));
        def.ok_or_else(|| anyhow!("no indexed file or symbol {target:?} in {}", self.repo))
    }

    fn symbol_blast(&self, def: &Sym, depth: usize, packages: &[Package]) -> Result<Vec<Vec<Value>>> {
        let mut seen_files = HashSet::from([def.path.clone()]);
        let mut seen = HashSet::from([(def.path.clone(), def.qname.clone())]);
        let mut frontier = vec![(def.path.clone(), def.qname.clone())];
        let mut levels = Vec::new();
        for level in 1..=depth {
            let mut found: Vec<Site> = Vec::new();
            let mut vias: Vec<String> = Vec::new();
            for (path, symbol) in &frontier {
                let (sites, _, defs) = self.sites(symbol, Some(path), packages)?;
                for s in sites.into_iter().filter(|s| s.linked || (defs <= 1 && !s.shadowed)) {
                    vias.push(symbol.clone());
                    found.push(s);
                }
            }
            let mut files = Vec::new();
            for (s, via) in found.iter().zip(&vias) {
                if seen_files.insert(s.path.clone()) {
                    files.push(json!({"repo": self.repo, "relpath": s.path, "line": s.line, "via": via,
                                      "caller": s.caller, "level": level, "test": s.is_test}));
                }
            }
            frontier = next_callers(&found, 1, &mut seen);
            if !files.is_empty() {
                levels.push(files);
            }
            if frontier.is_empty() {
                break;
            }
        }
        Ok(levels)
    }

    // --- slice -----------------------------------------------------------------------------------------------------

    fn relative(&self, path: &str) -> String {
        let path = path.trim();
        let path = path.strip_prefix(&format!("{}:", self.repo)).unwrap_or(path);
        if path.starts_with(['/', '~']) {
            let full = crate::repos::expand(path);
            let full = fs::canonicalize(&full).unwrap_or(full);
            return full.strip_prefix(&self.root).map(|p| p.to_string_lossy().to_string()).unwrap_or_default();
        }
        path.trim_start_matches("./").to_string()
    }

    fn file_id(&self, path: &str) -> Result<Option<i64>> {
        Ok(self.con.prepare_cached("SELECT id FROM files WHERE path = ?1")?.query_row([path], |r| r.get(0)).optional()?)
    }

    /// The symbols of a file as it is on disk now, so line numbers are right while someone is editing it.
    fn current_symbols(&self, path: &str, text: &str) -> Result<Vec<Sym>> {
        let known: Option<i64> =
            self.con.query_row("SELECT content_hash FROM files WHERE path = ?1", [path], |r| r.get(0)).optional()?;
        if known == Some(xxhash_rust::xxh3::xxh3_64(text.as_bytes()) as i64) {
            return self.syms("WHERE f.path = ?1", params![path]);
        }
        let Some((lang, text, _)) = indexer::read_code(&self.root.join(path), path) else {
            bail!("{path} may no longer be read into the index");
        };
        let is_test = crate::filters::is_test(path);
        Ok(parser::parse_file(lang, &text)
            .symbols
            .into_iter()
            .map(|s| Sym {
                id: 0,
                path: path.to_string(),
                qname: s.qname(),
                name: s.name,
                kind: s.kind.as_str(),
                exported: s.exported,
                start: s.start_line,
                end: s.end_line,
                signature: s.signature,
                is_test,
                score: 0.0,
            })
            .collect())
    }

    /// target: symbol | file:line | file:start-end | file:symbol, the file relative or absolute. Only indexed files are
    /// read, so nothing the walls keep out can be asked for by path.
    pub fn slice(&self, target: &str, context: u32, with_callers: usize, full: bool, max_lines: usize) -> Result<Value> {
        let t = Instant::now();
        let target_text = target.trim().strip_prefix(&format!("{}:", self.repo)).unwrap_or(target.trim());
        let split = target_text.split_once(':').filter(|(_, rest)| !rest.starts_with(':'));
        let (path, rest) = match split {
            Some((file, rest)) => (self.relative(file), rest),
            None if target_text.contains('/') => (self.relative(target_text), "1"),
            None => (String::new(), target_text),
        };
        let mut alternatives: Vec<String> = Vec::new();
        let (path, wanted) = if path.is_empty() && split.is_none() {
            let named = self.named(rest)?;
            let Some(best) = named.first() else {
                let near = self.find(rest, None, 5)?;
                let near = near["results"].as_array().into_iter().flatten();
                let near: Vec<String> =
                    near.map(|r| format!("{} {}", r["loc"].as_str().unwrap_or(""), r["qname"].as_str().unwrap_or(""))).collect();
                bail!(
                    "no symbol {rest:?} in {}{}",
                    self.repo,
                    if near.is_empty() { String::new() } else { format!("; closest:\n  {}", near.join("\n  ")) }
                );
            };
            alternatives = named[1..].iter().take(5).map(|s| format!("{} {}", self.loc(s), s.qname)).collect();
            (best.path.clone(), best.qname.clone())
        } else {
            (path, rest.to_string())
        };
        if self.file_id(&path)?.is_none() {
            bail!("file not indexed: {}:{}", self.repo, if path.is_empty() { target } else { &path });
        }
        let bytes = self.read(&path);
        if bytes.is_empty() {
            bail!("{}:{path} is gone, empty, or holds a credential now", self.repo);
        }
        let text = String::from_utf8_lossy(&bytes);
        let lines: Vec<&str> = text.lines().collect();
        let count = (lines.len() as u32).max(1);
        let syms = self.current_symbols(&path, &text)?;

        let range = wanted.split_once('-').and_then(|(a, b)| Some((a.parse::<u32>().ok()?, b.parse::<u32>().ok()?)));
        let mut symbol: Option<&Sym> = None;
        let (lo, hi) = if let Some((a, b)) = range {
            (a, b)
        } else if let Ok(line) = wanted.parse::<u32>() {
            let mut around: Vec<&Sym> = syms.iter().filter(|s| s.start <= line && line <= s.end).collect();
            around.sort_by_key(|s| (matches!(s.kind, "const" | "type" | "mod"), s.end - s.start));
            symbol = if split.is_some() { around.first().copied() } else { None };
            symbol.map_or((line.saturating_sub(context.max(10)), line.saturating_add(context.max(10))), |s| {
                (s.start.saturating_sub(context), s.end.saturating_add(context))
            })
        } else {
            let name = dotted(&wanted);
            let found = syms.iter().find(|s| s.qname == name).or_else(|| syms.iter().find(|s| s.name == name));
            let s = found.ok_or_else(|| anyhow!("no symbol {wanted:?} in {}:{path}", self.repo))?;
            symbol = Some(s);
            (s.start.saturating_sub(context), s.end.saturating_add(context))
        };
        let (lo, hi) = (lo.clamp(1, count), hi.clamp(1, count));
        let width = hi.to_string().len();
        let numbered = |n: u32| format!("{n:>width$}| {}", lines.get(n as usize - 1).unwrap_or(&""));
        let mut out: Vec<String> = Vec::new();
        let outline = symbol.filter(|s| matches!(s.kind, "class" | "trait") && s.end - s.start > 150 && !full);
        if let Some(class) = outline {
            let head_end = hi.min(lo + context + 6);
            let members: Vec<&Sym> = syms.iter().filter(|s| s.qname == join_name(&class.qname, &s.name)).collect();
            out.extend((lo..=head_end).map(numbered));
            out.push(format!(
                "{:width$}  ... outline: {} members (slice <Class.member> for a body, or ask for full) ...",
                "",
                members.len()
            ));
            out.extend(
                members
                    .iter()
                    .filter(|s| s.start > head_end)
                    .map(|s| format!("{}   [{}-{}]", numbered(s.start).trim_end(), s.start, s.end)),
            );
        } else {
            out.extend((lo..=hi).take(max_lines).map(numbered));
            if (hi - lo + 1) as usize > max_lines {
                out.push(format!("{:width$}  ... truncated at {max_lines} lines (end {hi}) ...", ""));
            }
        }
        let code = out.join("\n");
        let saved = if bytes.is_empty() { 0.0 } else { 1000.0 * (1.0 - code.len() as f64 / bytes.len() as f64) };
        let mut result = json!({
            "target": target, "repo": self.repo, "relpath": path, "abspath": self.root.join(&path).to_string_lossy(), "start": lo, "end": hi,
            "symbol": symbol.map(|s| json!({"qname": s.qname, "kind": s.kind, "start": s.start, "end": s.end, "signature": s.signature})),
            "bytes": code.len(), "code": code, "file_bytes": bytes.len(), "file_lines": lines.len(), "alternatives": alternatives,
            "saved_pct": saved.round() / 10.0,
        });
        if let (Some(s), true) = (symbol, with_callers > 0) {
            let (mut sites, _, _) = self.sites(&s.qname, Some(&path), &resolve::packages(self.con)?)?;
            sites.retain(|c| c.path != path || c.line < s.start || c.line > s.end);
            result["callers_total"] = json!(sites.len());
            result["callers"] = sites.iter().take(with_callers).map(|c| self.site_json(c, 1)).collect();
        }
        result["ms"] = json!(ms(t));
        Ok(result)
    }

    // --- dead ------------------------------------------------------------------------------------------------------

    /// Functions, methods and types whose name appears nowhere in the indexed code but at their own definition. The files
    /// themselves are read, not the edges, so a name in a string or a dispatch table counts as used.
    pub fn dead(&self, min_lines: u32, limit: usize) -> Result<Value> {
        let t = Instant::now();
        let candidates = self.syms(
            "WHERE f.is_test = 0 AND s.kind IN (0, 1, 2, 7, 8) AND s.end_line - s.start_line + 1 >= ?1 AND length(n.name) > 2",
            params![min_lines],
        )?;
        let mut defined: HashMap<&str, usize> = HashMap::new();
        for s in &candidates {
            *defined.entry(&s.name).or_default() += 1;
        }
        let count = |_: &str, _: bool, bytes: &[u8]| {
            let mut met: HashMap<&str, usize> = HashMap::new();
            for word in String::from_utf8_lossy(bytes).split(|c: char| !c.is_alphanumeric() && !matches!(c, '_' | '$')) {
                if let Some((name, _)) = defined.get_key_value(word) {
                    *met.entry(name).or_default() += 1;
                }
            }
            Some(met)
        };
        let met = self.scan(count)?.into_iter().fold(HashMap::new(), |mut a: HashMap<&str, usize>, b| {
            for (name, n) in b {
                *a.entry(name).or_default() += n;
            }
            a
        });
        // One mention each is the definition itself. Languages call some without naming them, and what an attribute or a
        // decorator marks (#[test], @app.route) is called by whoever reads the mark.
        let called_by_language = |s: &Sym| {
            s.name.starts_with("__") || matches!(s.name.as_str(), "main" | "constructor" | "default" | "drop" | "fmt" | "from")
        };
        let marked = |s: &Sym| s.start > 1 && ["@", "#["].iter().any(|m| self.code_line(&s.path, s.start - 1).starts_with(m));
        let mut dead: Vec<&Sym> = candidates
            .iter()
            .filter(|s| {
                met.get(s.name.as_str()).copied().unwrap_or(0) <= defined[s.name.as_str()] && !called_by_language(s) && !marked(s)
            })
            .collect();
        dead.sort_by_key(|s| (Reverse(s.end - s.start), s.path.clone(), s.start));
        let lines: u32 = dead.iter().map(|s| s.end - s.start + 1).sum();
        let shown: Vec<Value> = dead
            .iter()
            .take(limit)
            .map(|s| json!({"repo": self.repo, "relpath": s.path, "loc": self.loc(s), "qname": s.qname, "kind": s.kind, "lines": s.end - s.start + 1}))
            .collect();
        Ok(json!({"repo": self.repo, "min_lines": min_lines, "dead_symbols": shown, "dead_symbols_total": dead.len(),
                  "total_dead_lines": lines, "query_ms": ms(t)}))
    }
}

/// The functions that hold these sites, each once, as (file, qualified name). `defs`: how many definitions share the name
/// they were found under.
fn next_callers(sites: &[Site], defs: usize, seen: &mut HashSet<(String, String)>) -> Vec<(String, String)> {
    let mut out = Vec::new();
    for s in sites.iter().filter(|s| s.kind != EdgeKind::Import as i64 && (s.linked || (defs <= 1 && !s.shadowed))) {
        if let Some(caller) = &s.caller {
            let key = (s.path.clone(), caller.clone());
            if seen.insert(key.clone()) {
                out.push(key);
            }
        }
    }
    out
}

fn tests_by_name(test: &str, stem: &str) -> bool {
    let snake = stem.replace('-', "_");
    let rest = |prefix: &str| test.strip_prefix(prefix).unwrap_or("");
    !stem.is_empty()
        && (rest(stem).starts_with(".test.")
            || rest(stem).starts_with(".spec.")
            || rest(stem).starts_with("_test.")
            || rest(&format!("test_{snake}")).starts_with('.')
            || test.starts_with(&format!("test-{stem}")))
}

/// Words that say nothing about which code is meant.
const FILLER: &[&str] = &[
    "a", "an", "and", "any", "are", "as", "at", "be", "by", "can", "do", "does", "each", "every", "for", "from", "get", "has",
    "have", "how", "in", "into", "is", "it", "its", "of", "on", "one", "or", "our", "own", "per", "so", "than", "that", "the",
    "their", "them", "then", "they", "this", "to", "two", "use", "uses", "using", "via", "we", "what", "when", "where", "which",
    "who", "why", "with", "without", "your",
];

/// The telling words of a description, each once, shortened so a prefix search meets every form. One word is a name.
fn description_words(query: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    if query.split_whitespace().count() < 2 {
        return out;
    }
    for word in identifier_words(query).split(' ') {
        let word = shorten(word);
        if word.len() > 1 && !FILLER.contains(&word.as_str()) && !out.contains(&word) {
            out.push(word);
        }
    }
    out.truncate(8);
    out
}

fn shorten(word: &str) -> String {
    const ENDINGS: &[(&str, &str)] = &[
        ("ies", ""),
        ("sses", "ss"),
        ("ations", "at"),
        ("ation", "at"),
        ("ing", ""),
        ("ers", "er"),
        ("ed", ""),
        ("es", "e"),
        ("s", ""),
    ];
    if word.len() > 4 && !["ss", "us", "is"].iter().any(|e| word.ends_with(e)) {
        for (end, put) in ENDINGS {
            if let Some(base) = word.strip_suffix(end).filter(|b| b.len() >= 3) {
                return format!("{base}{put}");
            }
        }
    }
    word.strip_suffix('y').filter(|_| word.len() > 4).unwrap_or(word).to_string()
}
