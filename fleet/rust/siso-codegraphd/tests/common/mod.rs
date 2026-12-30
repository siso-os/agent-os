#![allow(dead_code)]

use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};

use anyhow::Result;
use serde_json::Value;
use siso_codegraphd::indexer::{index_repo, IndexStats};
use siso_codegraphd::{db, query::Graph};

static NEXT: AtomicUsize = AtomicUsize::new(0);

/// A repo in a temp folder and an index next to it, gone when the test ends.
pub struct Temp(PathBuf);

impl Temp {
    pub fn new() -> Self {
        let n = NEXT.fetch_add(1, Ordering::Relaxed);
        let dir = fs::canonicalize(std::env::temp_dir()).unwrap().join(format!("codegraphd-{}-{n}", std::process::id()));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(dir.join("shop")).unwrap();
        Temp(dir)
    }

    pub fn dir(&self) -> &Path {
        &self.0
    }

    pub fn root(&self) -> PathBuf {
        self.0.join("shop")
    }

    pub fn db(&self) -> PathBuf {
        self.0.join("index.sqlite")
    }

    pub fn write(&self, rel: &str, text: &str) {
        let path = self.root().join(rel);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, text).unwrap();
    }

    pub fn index(&self, full: bool) -> IndexStats {
        index_repo(&self.root(), &self.db(), full).unwrap()
    }

    pub fn try_graph(&self, ask: impl Fn(&Graph<'_>) -> Result<Value>) -> Result<Value> {
        let con = db::open_for_read(&self.db())?.expect("indexed");
        ask(&Graph::new(&con)?)
    }

    pub fn graph(&self, ask: impl Fn(&Graph<'_>) -> Result<Value>) -> Value {
        self.try_graph(ask).unwrap()
    }
}

impl Drop for Temp {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

pub fn names(r: &Value) -> Vec<&str> {
    r["results"].as_array().unwrap().iter().map(|x| x["qname"].as_str().unwrap()).collect()
}

/// The file of every row under `key` (a field, or a position in a list).
pub fn paths<'a>(r: &'a Value, key: &str) -> Vec<&'a str> {
    let rows = key.parse::<usize>().map_or(&r[key], |i| &r[i]);
    rows.as_array().into_iter().flatten().map(|x| x["relpath"].as_str().unwrap()).collect()
}
