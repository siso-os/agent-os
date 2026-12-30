//! One question asked of every repo, and the answers put together as if there were one index.

use std::process::Stdio;

use anyhow::{anyhow, bail, Result};
use rayon::prelude::*;
use serde_json::{json, Value};

use crate::query::Graph;
use crate::repos::{self, Repo};
use crate::{db, indexer};

pub type Answers = Vec<(Repo, Result<Value>)>;

/// The repos of this machine, `own` in the place of the one it is a checkout of.
pub fn repos(own: Option<Repo>) -> Vec<Repo> {
    let mut all = repos::registry();
    if all.is_empty() && repos::renew_list().is_ok() {
        all = repos::registry();
    }
    if all.is_empty() {
        all = repos::known_once();
    }
    if let Some(own) = own {
        all.retain(|r| r.name != own.name);
        all.insert(0, own);
    }
    all
}

/// Ask each. A repo that has no index yet is left out here and named in the answer.
pub fn ask(repos: &[Repo], question: impl Fn(&Graph<'_>) -> Result<Value> + Sync) -> (Answers, Vec<String>) {
    let asked: Vec<(Repo, Option<Result<Value>>)> = repos
        .par_iter()
        .map(|repo| {
            let answer = match db::open_for_read(&repo.db) {
                Ok(Some(con)) => Some(Graph::new(&con).and_then(|g| question(&g))),
                Ok(None) => None,
                Err(e) => Some(Err(e)),
            };
            (repo.clone(), answer)
        })
        .collect();
    let missing = asked.iter().filter(|a| a.1.is_none()).map(|a| a.0.name.clone()).collect();
    (asked.into_iter().filter_map(|(repo, a)| Some((repo, a?))).collect(), missing)
}

/// How good a hit is, lower is better, whatever repo it comes from.
fn rank(hit: &Value, query: &str) -> (i64, f64) {
    let on = |key: &str| i64::from(hit[key] == true);
    match hit["match"].as_str() {
        Some(how) => {
            let tier = ["exact", "words", "prefix"].iter().position(|t| *t == how).unwrap_or(3) as i64;
            // `host_name` was asked for, not another repo's HOST_NAME
            let other_case = tier == 0 && !query.ends_with(hit["name"].as_str().unwrap_or(""));
            (tier * 4 + 2 * i64::from(other_case) + if tier == 1 { 0 } else { on("test") }, -hit["score"].as_f64().unwrap_or(0.0))
        }
        None => (hit["level"].as_i64().unwrap_or(1) * 100 + 5 * on("shadowed") + 3 * on("test") - 4 * on("linked"), 0.0),
    }
}

/// One answer to `find` or `callers`: the best hits first, and of equally good ones the first of each repo in turn.
pub fn merge(answers: Answers, missing: Vec<String>, limit: usize) -> Result<Value> {
    let mut out = Value::Null;
    let mut hits: Vec<(usize, Value)> = Vec::new();
    for (_, answer) in answers {
        let mut a = answer?;
        if let Value::Array(list) = a["results"].take() {
            hits.extend(list.into_iter().enumerate());
        }
        if out.is_null() {
            out = a;
            continue;
        }
        for key in ["total", "definitions"] {
            if let (Some(x), Some(y)) = (out[key].as_u64(), a[key].as_u64()) {
                out[key] = json!(x + y);
            }
        }
        // they were asked side by side
        out["ms"] = json!(out["ms"].as_f64().unwrap_or(0.0).max(a["ms"].as_f64().unwrap_or(0.0)));
        if let (Some(all), Some(more)) = (out["repos"].as_array_mut(), a["repos"].as_array()) {
            all.extend(more.iter().cloned());
        }
        if out["definition"].is_null() {
            out["definition"] = a["definition"].take();
        }
    }
    if out.is_null() {
        return Err(anyhow!("no repo is indexed yet ({}); it is being done now, ask again in a minute", missing.join(", ")));
    }
    let best = hits.iter().filter_map(|(_, h)| h["score"].as_f64()).fold(0.0, f64::max);
    // a file that only has a common word of the question is noise, not an answer
    hits.retain(|(_, h)| h["score"].as_f64().is_none_or(|s| s >= best * 0.3));
    let query = out["query"].as_str().unwrap_or("").trim().to_string();
    hits.sort_by(|(i, a), (j, b)| {
        let (a, b) = (rank(a, &query), rank(b, &query));
        a.0.cmp(&b.0).then(a.1.total_cmp(&b.1)).then(i.cmp(j))
    });
    hits.truncate(limit);
    if !out["count"].is_null() {
        out["count"] = json!(hits.len());
    }
    out["results"] = hits.into_iter().map(|(_, h)| h).collect();
    if !missing.is_empty() {
        out["not_indexed"] = json!(missing);
    }
    Ok(out)
}

/// The answer of the first repo that knows the file or symbol: `slice` and `blast` are about one thing in one place.
pub fn first(answers: Answers, missing: &[String], target: &str) -> Result<Value> {
    let mut found = Vec::new();
    let mut failed = None;
    for (_, answer) in answers {
        match answer {
            Ok(a) => found.push(a),
            Err(e) => failed = failed.or(Some(e)),
        }
    }
    if found.is_empty() {
        let missing = if missing.is_empty() { String::new() } else { format!(" (not indexed yet: {})", missing.join(", ")) };
        return Err(match failed {
            Some(e) if missing.is_empty() && !e.to_string().contains(target) => e,
            _ => anyhow!("no symbol or file {target:?} in any indexed repo{missing}"),
        });
    }
    let mut out = found.remove(0);
    if let Some(also) = out["alternatives"].as_array_mut() {
        also.extend(found.iter().map(|a| {
            let at = |k: &str| a[k].as_str().unwrap_or("").to_string();
            json!(format!("{}:{}:{}-{}", at("repo"), at("relpath"), a["start"], a["end"]))
        }));
        also.truncate(8);
    }
    Ok(out)
}

/// What there is, repo by repo. Counts only: looking for changes on disk in all of them takes seconds.
pub fn status(repos: &[Repo]) -> Value {
    let row = |repo: &Repo| {
        let con = db::open_for_read(&repo.db).ok().flatten();
        let count = |sql: &str| con.as_ref().and_then(|c| c.query_row(sql, [], |r| r.get::<_, i64>(0)).ok()).unwrap_or(0);
        let at = con.as_ref().and_then(|c| db::get_meta(c, "last_index_at").ok()??.parse::<f64>().ok());
        json!({"name": repo.name, "root": repo.root.to_string_lossy(), "db": repo.db.to_string_lossy(), "db_bytes": db::disk_bytes(&repo.db),
               "files": count("SELECT count(*) FROM files"), "symbols": count("SELECT count(*) FROM symbols"),
               "age_s": at.map(|t| (indexer::now() - t).round())})
    };
    let rows: Vec<Value> = repos.par_iter().map(row).collect();
    let sum = |key: &str| rows.iter().filter_map(|r| r[key].as_u64()).sum::<u64>();
    json!({"files": sum("files"), "symbols": sum("symbols"), "db_bytes": sum("db_bytes"), "repos": rows})
}

/// Bring every index up to date, one after the other, each in a process of its own.
pub fn index(extra: &[&str]) -> Result<()> {
    repos::renew_list()?;
    let mut failed = Vec::new();
    for repo in repos(None) {
        let out = repo.index_command(extra).stdin(Stdio::null()).stdout(Stdio::null()).stderr(Stdio::piped()).output()?;
        if !out.status.success() {
            failed.push(format!("{}: {}", repo.name, String::from_utf8_lossy(&out.stderr).trim()));
        }
    }
    if !failed.is_empty() {
        bail!("{}", failed.join("\n"));
    }
    Ok(())
}
