//! Which file does an import point at? The rules follow `tools/codegraph/query.py` (`_resolves`, `_importers`), plus Rust
//! module paths and the `exports` map of workspace packages.

use std::collections::{BTreeSet, HashMap};

use anyhow::Result;
use rusqlite::{params, Connection, OptionalExtension};
use serde_json::Value;

const TS_EXT: [&str; 9] = [".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".d.ts"];

#[derive(Debug, Clone)]
pub struct Importer {
    pub path: String,
    pub line: u32,
    pub module: String,
    pub is_test: bool,
}

pub struct Package {
    dir: String,
    name: String,
    /// `exports` when package.json has one, else its main file as a string.
    entry: Value,
}

pub fn dirname(path: &str) -> &str {
    path.rsplit_once('/').map_or("", |(d, _)| d)
}

pub fn basename(path: &str) -> &str {
    path.rsplit('/').next().unwrap_or(path)
}

pub fn stem(path: &str) -> &str {
    let base = basename(path);
    [".d.ts"]
        .iter()
        .chain(&TS_EXT)
        .chain(&[".py", ".pyi", ".rs", ".sh", ".bash", ".zsh"])
        .find_map(|e| base.strip_suffix(e))
        .unwrap_or(base)
}

/// "a/./b/../c" -> "a/c". None when it climbs out of the repo.
fn normalize(path: &str) -> Option<String> {
    let mut out: Vec<&str> = Vec::new();
    for part in path.split('/') {
        match part {
            "" | "." => {}
            ".." => {
                out.pop()?;
            }
            p => out.push(p),
        }
    }
    Some(out.join("/"))
}

fn join(dir: &str, rest: &str) -> Option<String> {
    normalize(&format!("{dir}/{rest}"))
}

/// Last part of a module path: the key importers are stored under. Rust paths get two, because the last word may be an
/// item (`crate::db::open`) or the module itself (`crate::db`).
pub fn tails(module: &str, lang: &str) -> Vec<String> {
    match lang {
        "py" => vec![module.trim_start_matches('.').rsplit('.').next().unwrap_or("").to_string()],
        "rs" => {
            let mut parts = module.rsplit("::");
            let mut out: Vec<String> = parts.next().map(str::to_string).into_iter().collect();
            out.extend(parts.next().filter(|p| *p != "mod").map(str::to_string));
            out
        }
        _ => {
            let last = module.trim_end_matches('/').rsplit('/').next().unwrap_or("");
            let last = last.split('?').next().unwrap_or(last);
            vec![TS_EXT.iter().find_map(|e| last.strip_suffix(e)).unwrap_or(last).to_string()]
        }
    }
}

/// Is `path` (normalized, maybe without extension) the file `target`, as Node, bundlers and tsc look it up?
fn is_ts_file(path: &str, target: &str) -> bool {
    if path == target {
        return true;
    }
    for js in [".js", ".mjs", ".cjs", ".jsx"] {
        if let Some(base) = path.strip_suffix(js) {
            if [".ts", ".tsx", ".mts", ".cts"].iter().any(|e| target.strip_suffix(e) == Some(base)) {
                return true;
            }
        }
    }
    let rest = if path.is_empty() { Some(target) } else { target.strip_prefix(path) };
    let Some(rest) = rest else { return false };
    let index = if path.is_empty() { rest.strip_prefix("index") } else { rest.strip_prefix("/index") };
    TS_EXT.contains(&rest) || index.is_some_and(|r| TS_EXT.contains(&r))
}

/// Directory and every directory above it, nearest first, "" last.
fn ancestors(dir: &str) -> impl Iterator<Item = &str> {
    std::iter::successors(Some(dir), |d| (!d.is_empty()).then(|| dirname(d)))
}

fn python_resolves(module: &str, from: &str, target: &str) -> bool {
    let body = module.trim_start_matches('.');
    let level = module.len() - body.len();
    let body = body.replace('.', "/");
    let Some(place) = ["/__init__.py", ".py", ".pyi"].iter().find_map(|e| target.strip_suffix(e)) else {
        return false;
    };
    let is = |root: &str| match (root.is_empty(), body.is_empty()) {
        (_, true) => place == root,
        (true, _) => place == body,
        _ => place.strip_prefix(root).and_then(|r| r.strip_prefix('/')) == Some(body.as_str()),
    };
    if level > 0 {
        return ancestors(dirname(from)).nth(level - 1).is_some_and(is);
    }
    // sys.path roots added at run time cannot be seen, so a dotted path also matches the end of a file's path
    ancestors(dirname(from)).any(is) || is("src") || (body.contains('/') && place.ends_with(&format!("/{body}")))
}

fn ts_resolves(module: &str, from: &str, target: &str) -> bool {
    if module.starts_with('.') {
        return join(dirname(from), module).is_some_and(|p| is_ts_file(&p, target));
    }
    if let Some(rest) = module.strip_prefix("@/").or_else(|| module.strip_prefix("~/")) {
        return ancestors(dirname(from)).any(|dir| {
            ["src", "app", ""].iter().any(|pre| join(dir, &format!("{pre}/{rest}")).is_some_and(|p| is_ts_file(&p, target)))
        });
    }
    false
}

/// (crate directory, module path) of a Rust file: "x/src/a/mod.rs" -> ("x", ["a"]). Tests, examples and extra binaries
/// are crates of their own, so they have no module path that others could name.
fn rust_place(path: &str) -> (&str, Vec<&str>) {
    let (krate, inside) = match path.rfind("/src/") {
        Some(i) => (&path[..i], &path[i + 5..]),
        None => path.strip_prefix("src/").map_or((dirname(path), basename(path)), |p| ("", p)),
    };
    let mut parts: Vec<&str> = inside.trim_end_matches(".rs").split('/').collect();
    if matches!(parts.last(), Some(&"mod")) || (parts.len() == 1 && matches!(parts[0], "lib" | "main")) {
        parts.pop();
    }
    (krate, parts)
}

fn rust_resolves(module: &str, from: &str, target: &str) -> bool {
    let (from_crate, from_mod) = rust_place(from);
    if let Some(name) = module.strip_prefix("mod::") {
        let base = basename(from);
        let owns_dir = matches!(base, "lib.rs" | "main.rs" | "mod.rs") || !from.contains("src/");
        let dir = if owns_dir { dirname(from).to_string() } else { from.trim_end_matches(".rs").to_string() };
        return join(&dir, &format!("{name}.rs")).as_deref() == Some(target)
            || join(&dir, &format!("{name}/mod.rs")).as_deref() == Some(target);
    }
    let (crate_dir, target_mod) = rust_place(target);
    let mut parts = module.split("::").peekable();
    let mut full: Vec<&str> = Vec::new();
    match parts.next() {
        Some("crate") if crate_dir == from_crate => {}
        Some("self") if crate_dir == from_crate => full = from_mod,
        Some("super") if crate_dir == from_crate => {
            full = from_mod;
            full.pop();
            while parts.next_if_eq(&"super").is_some() {
                full.pop();
            }
        }
        // another crate of the workspace, known by the name of its directory
        Some(name) if basename(crate_dir).replace('-', "_") == name && !name.is_empty() => {
            if basename(target) == "main.rs" {
                return false;
            }
        }
        // `use db::open` next to `mod db` in the same file's module
        Some(name) if crate_dir == from_crate && !target_mod.is_empty() => {
            full = from_mod;
            full.push(name);
        }
        _ => return false,
    }
    full.extend(parts);
    // the path names the module itself, or one item in it
    full == target_mod
        || (full.len() == target_mod.len() + 1 && full.starts_with(&target_mod) && !target_mod.is_empty())
        || (target_mod.is_empty() && full.len() <= 1 && basename(target) == "lib.rs")
}

impl Package {
    /// Does `@scope/pkg` + `sub` ("" for the package itself) load `inner`, a path inside the package?
    fn loads(&self, sub: &str, inner: &str) -> bool {
        let hits = |path: &str| {
            let Some(p) = normalize(path) else { return false };
            is_ts_file(&p, inner)
                || p.strip_prefix("dist/").is_some_and(|r| {
                    let r = r.strip_suffix(".d.ts").unwrap_or(r);
                    is_ts_file(r, inner) || is_ts_file(&format!("src/{r}"), inner)
                })
        };
        if let Value::Object(map) = &self.entry {
            let key = if sub.is_empty() { ".".to_string() } else { format!("./{sub}") };
            let conditions_only = !map.keys().any(|k| k.starts_with('.'));
            let direct = if conditions_only && sub.is_empty() { Some(&self.entry) } else { map.get(&key) };
            if let Some(v) = direct {
                return strings(v).iter().any(|s| hits(s));
            }
            for (pattern, v) in map {
                let Some((pre, post)) = pattern.split_once('*') else { continue };
                if let Some(star) = key.strip_prefix(pre).and_then(|k| k.strip_suffix(post)) {
                    return strings(v).iter().any(|s| hits(&s.replace('*', star)));
                }
            }
            return false;
        }
        let main = self.entry.as_str().unwrap_or("");
        if !sub.is_empty() {
            return hits(sub) || hits(&format!("src/{sub}"));
        }
        if main.is_empty() {
            hits("index") || hits("src/index")
        } else {
            hits(main) || hits("src/index")
        }
    }
}

fn strings(v: &Value) -> Vec<&str> {
    match v {
        Value::String(s) => vec![s],
        Value::Object(m) => m.values().flat_map(strings).collect(),
        Value::Array(a) => a.iter().flat_map(strings).collect(),
        _ => Vec::new(),
    }
}

pub fn packages(con: &Connection) -> Result<Vec<Package>> {
    let mut stmt = con.prepare("SELECT dir, name, entry FROM packages")?;
    let rows = stmt.query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get::<_, String>(2)?)))?;
    let mut out = Vec::new();
    for row in rows {
        let (dir, name, entry) = row?;
        out.push(Package { dir, name, entry: serde_json::from_str(&entry).unwrap_or(Value::Null) });
    }
    Ok(out)
}

pub fn name_id(con: &Connection, name: &str) -> Result<Option<i64>> {
    Ok(con.prepare_cached("SELECT id FROM names WHERE name = ?1")?.query_row([name], |r| r.get(0)).optional()?)
}

/// Every file that imports `target`, one row per file (its first import of it).
pub fn importers(con: &Connection, target: &str, packages: &[Package]) -> Result<Vec<Importer>> {
    let mut found: HashMap<String, Importer> = HashMap::new();
    let mut keep = |i: Importer| {
        found
            .entry(i.path.clone())
            .and_modify(|old| {
                if i.line < old.line {
                    *old = i.clone()
                }
            })
            .or_insert(i);
    };
    let target_stem = stem(target);
    let mut keys = BTreeSet::from([target_stem]);
    if matches!(target_stem, "index" | "__init__" | "mod" | "lib") {
        let dir = dirname(target);
        keys.extend([basename(dir), ".", "..", ""]);
        keys.extend(["crate", "super", "self"].iter().filter(|_| target_stem == "lib"));
    }
    let crate_name = (target_stem == "lib").then(|| basename(rust_place(target).0).replace('-', "_"));
    keys.extend(crate_name.as_deref());
    let mut by_tail = con.prepare_cached(
        "SELECT f.path, i.line, m.name, f.is_test, f.lang FROM imports i JOIN files f ON f.id = i.file_id
         JOIN names m ON m.id = i.module_id WHERE i.tail_id = ?1",
    )?;
    for key in keys {
        let Some(id) = name_id(con, key)? else { continue };
        let mut rows = by_tail.query([id])?;
        while let Some(r) = rows.next()? {
            let (path, module, lang): (String, String, String) = (r.get(0)?, r.get(2)?, r.get(4)?);
            let hit = path != target
                && match lang.as_str() {
                    "py" => python_resolves(&module, &path, target),
                    "rs" => rust_resolves(&module, &path, target),
                    _ => ts_resolves(&module, &path, target),
                };
            if hit {
                keep(Importer { path, line: r.get(1)?, module, is_test: r.get(3)? });
            }
        }
    }
    let mut by_module = con.prepare_cached(
        "SELECT f.path, i.line, f.is_test FROM imports i JOIN files f ON f.id = i.file_id
         WHERE i.tail_id = ?1 AND i.module_id = ?2",
    )?;
    for p in packages {
        let inner = if p.dir.is_empty() { Some(target) } else { target.strip_prefix(&p.dir).and_then(|r| r.strip_prefix('/')) };
        let Some(inner) = inner else { continue };
        let mut modules = con.prepare_cached("SELECT id, name FROM names WHERE name = ?1 OR (name > ?2 AND name < ?3)")?;
        let mut rows = modules.query(params![p.name, format!("{}/", p.name), format!("{}0", p.name)])?;
        while let Some(r) = rows.next()? {
            let (module_id, module): (i64, String) = (r.get(0)?, r.get(1)?);
            let sub = module[p.name.len()..].trim_start_matches('/');
            if !p.loads(sub, inner) {
                continue;
            }
            for tail in tails(&module, "ts") {
                let Some(tail_id) = name_id(con, &tail)? else { continue };
                let mut hits = by_module.query([tail_id, module_id])?;
                while let Some(h) = hits.next()? {
                    let path: String = h.get(0)?;
                    if path != target {
                        keep(Importer { path, line: h.get(1)?, module: module.clone(), is_test: h.get(2)? });
                    }
                }
            }
        }
    }
    let mut out: Vec<Importer> = found.into_values().collect();
    out.sort_by(|a, b| a.path.cmp(&b.path));
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn typescript_paths() {
        assert!(ts_resolves("./core", "src/a.ts", "src/core.ts"));
        assert!(ts_resolves("./core.js", "src/a.ts", "src/core.ts"));
        assert!(ts_resolves("../lib", "src/a/b.ts", "src/lib/index.tsx"));
        assert!(ts_resolves(".", "src/a.ts", "src/index.ts"));
        assert!(ts_resolves("@/ui/button", "apps/web/src/page.tsx", "apps/web/src/ui/button.tsx"));
        assert!(!ts_resolves("./core", "src/a.ts", "lib/core.ts"));
        assert!(!ts_resolves("./core", "src/a.ts", "src/score.ts"));
        assert!(!ts_resolves("../../../core", "src/a.ts", "core.ts"));
        assert!(!ts_resolves("react", "src/a.ts", "src/react.ts"));
    }

    #[test]
    fn python_paths() {
        assert!(python_resolves("billing.tax", "app/main.py", "app/billing/tax.py"));
        assert!(python_resolves(".tax", "app/billing/x.py", "app/billing/tax.py"));
        assert!(python_resolves("..tax", "app/billing/x.py", "app/tax.py"));
        assert!(python_resolves("codegraph.db", "bin/tool", "tools/codegraph/db.py"));
        assert!(python_resolves(".", "app/x.py", "app/__init__.py"));
        assert!(!python_resolves("tax", "app/main.py", "lib/tax.py"));
        assert!(!python_resolves("billing.tax", "app/main.py", "app/billing/tax_rules.py"));
    }

    #[test]
    fn rust_paths() {
        assert!(rust_resolves("crate::db::open", "x/src/main.rs", "x/src/db.rs"));
        assert!(rust_resolves("crate::db", "x/src/a/b.rs", "x/src/db/mod.rs"));
        assert!(rust_resolves("super::db::open", "x/src/query.rs", "x/src/db.rs"));
        assert!(rust_resolves("mod::db", "x/src/main.rs", "x/src/db.rs"));
        assert!(rust_resolves("mod::part", "x/src/db.rs", "x/src/db/part.rs"));
        assert!(rust_resolves("my_tool::db::open", "my-tool/tests/t.rs", "my-tool/src/db.rs"));
        assert!(rust_resolves("my_tool::run", "my-tool/src/main.rs", "my-tool/src/lib.rs"));
        assert!(!rust_resolves("crate::db::open", "x/src/main.rs", "y/src/db.rs"));
        assert!(!rust_resolves("std::path::Path", "x/src/main.rs", "x/src/path.rs"));
    }

    #[test]
    fn workspace_packages() {
        let entry =
            serde_json::json!({ ".": "./src/index.ts", "./db": { "import": "./dist/db.js" }, "./ui/*": "./src/ui/*.tsx" });
        let p = Package { dir: "packages/core".into(), name: "@acme/core".into(), entry };
        assert!(p.loads("", "src/index.ts"));
        assert!(p.loads("db", "src/db.ts"));
        assert!(p.loads("ui/button", "src/ui/button.tsx"));
        assert!(!p.loads("db", "src/index.ts"));
        assert!(!p.loads("missing", "src/missing.ts"));
    }
}
