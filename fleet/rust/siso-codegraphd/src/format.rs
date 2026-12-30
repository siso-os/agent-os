//! Compact text for agents, in the shape `siso-codegraph` prints.

use serde_json::Value;

fn s<'a>(v: &'a Value, key: &str) -> &'a str {
    v[key].as_str().unwrap_or("")
}

fn list<'a>(v: &'a Value, key: &str) -> &'a [Value] {
    v[key].as_array().map_or(&[], Vec::as_slice)
}

fn mark(v: &Value) -> &'static str {
    match (v["test"] == true, v["shadowed"] == true) {
        (true, true) => " (test) (other def)",
        (true, false) => " (test)",
        (false, true) => " (other def)",
        _ => "",
    }
}

pub fn bytes(n: u64) -> String {
    match n {
        0..1024 => format!("{n} B"),
        1024..1_048_576 => format!("{:.1} KB", n as f64 / 1024.0),
        _ => format!("{:.1} MB", n as f64 / 1_048_576.0),
    }
}

pub fn index(r: &Value) -> String {
    format!(
        "indexed {} files of {} in {} ms (list {} ms): {} parsed, {} touched, {} unchanged, {} deleted, {} left out; +{} symbols, +{} edges; {}",
        r["scanned"], s(r, "repo"), r["elapsed_ms"], r["walk_ms"], r["updated"], r["touched"], r["unchanged"], r["deleted"], r["left_out"],
        r["symbols_written"], r["edges_written"], bytes(r["db_bytes"].as_u64().unwrap_or(0))
    )
}

pub fn status(r: &Value) -> String {
    let langs: Vec<String> = r["langs"].as_object().into_iter().flatten().map(|(k, v)| format!("{k}={v}")).collect();
    let p = &r["pending"];
    format!(
        "db {} ({})\n{} {}\nfiles {}  symbols {}  edges {} (refs {}, imports {})  packages {}  last index {}s ago ({} ms)\nlangs {}\nstale {} ({} added, {} changed, {} deleted since)",
        s(r, "db"), bytes(r["db_bytes"].as_u64().unwrap_or(0)), s(r, "repo"), s(r, "root"), r["files"], r["symbols"], r["edges"], r["refs"],
        r["imports"], r["packages"], r["last_index_age_s"], r["last_index_ms"], langs.join(" "), r["stale"], p["added"], p["changed"], p["deleted"]
    )
}

fn not_indexed(r: &Value) -> Option<String> {
    let names: Vec<&str> = list(r, "not_indexed").iter().filter_map(Value::as_str).collect();
    (!names.is_empty()).then(|| format!("# not in this answer, being indexed for the first time now: {}", names.join(", ")))
}

pub fn status_all(r: &Value) -> String {
    let age = |x: &Value| x["age_s"].as_f64().map_or("not indexed yet".to_string(), |a| format!("{a:.0} s old"));
    let row = |x: &Value| {
        let size = bytes(x["db_bytes"].as_u64().unwrap_or(0));
        format!(
            "  {:<24} {:>7} files {:>8} symbols {:>9}  {}  {}",
            s(x, "name"),
            x["files"],
            x["symbols"],
            size,
            age(x),
            s(x, "root")
        )
    };
    let head = format!(
        "{} files, {} symbols, {} in {} repos",
        r["files"],
        r["symbols"],
        bytes(r["db_bytes"].as_u64().unwrap_or(0)),
        list(r, "repos").len()
    );
    std::iter::once(head).chain(list(r, "repos").iter().map(row)).collect::<Vec<_>>().join("\n")
}

pub fn find(r: &Value) -> String {
    let mut out = vec![format!("{} results for {:?} ({} ms)", r["count"], s(r, "query"), r["ms"])];
    out.extend(
        list(r, "results").iter().map(|x| format!("{} {} {}  | {}", s(x, "loc"), s(x, "kind"), s(x, "qname"), s(x, "signature"))),
    );
    out.extend(not_indexed(r));
    out.join("\n")
}

fn site(x: &Value) -> String {
    let level = x["level"].as_u64().filter(|l| *l > 1).map(|l| format!(" (level {l})")).unwrap_or_default();
    format!("{}:{}:{} [{}]{}{level} {}", s(x, "repo"), s(x, "relpath"), x["line"], s(x, "caller"), mark(x), s(x, "code"))
}

pub fn callers(r: &Value) -> String {
    let results = list(r, "results");
    let repos: Vec<&str> = list(r, "repos").iter().filter_map(Value::as_str).collect();
    let mut head = format!(
        "{} refs to {} across {} ({} ms)",
        r["total"],
        s(r, "symbol"),
        if repos.is_empty() { "-".into() } else { repos.join(", ") },
        r["ms"]
    );
    if r["total"].as_u64().unwrap_or(0) > results.len() as u64 {
        head += &format!("; showing {}", results.len());
    }
    if let Some(def) = r["definition"].as_str() {
        head += &format!("; def {def}");
    } else if r["definitions"].as_u64().unwrap_or(0) > 1 {
        head += &format!("; {} same-name defs (pass Class.name or slice the def for linked callers)", r["definitions"]);
    }
    std::iter::once(head).chain(results.iter().map(site)).chain(not_indexed(r)).collect::<Vec<_>>().join("\n")
}

pub fn blast(r: &Value) -> String {
    let what = r["symbol"].as_str().map(|x| format!(" {x}")).unwrap_or_default();
    let mut out = vec![format!(
        "blast {}:{}{what} depth {}: {} importers, {} tests, {} string refs ({} ms)",
        s(r, "repo"),
        s(r, "relpath"),
        r["depth"],
        r["importers_total"],
        r["tests_total"],
        r["string_refs_total"],
        r["ms"]
    )];
    for (i, level) in list(r, "levels").iter().enumerate() {
        let level = level.as_array().map_or(&[][..], Vec::as_slice);
        out.push(format!("## level {} importers ({})", i + 1, level.len()));
        out.extend(
            level.iter().map(|x| format!("{}:{}:{}  <- {}{}", s(x, "repo"), s(x, "relpath"), x["line"], s(x, "via"), mark(x))),
        );
    }
    if !list(r, "tests").is_empty() {
        out.push(format!("## tests ({})", r["tests_total"]));
        out.extend(list(r, "tests").iter().map(|x| format!("{}:{}  [{}]", s(x, "repo"), s(x, "relpath"), s(x, "why"))));
    }
    if !list(r, "string_refs").is_empty() {
        let tokens: Vec<&str> = list(r, "tokens").iter().filter_map(Value::as_str).collect();
        out.push(format!("## string/CLI refs to {} ({})", tokens.join(" | "), r["string_refs_total"]));
        out.extend(
            list(r, "string_refs").iter().map(|x| format!("{}:{}:{} {}", s(x, "repo"), s(x, "relpath"), x["line"], s(x, "code"))),
        );
    }
    out.join("\n")
}

pub fn slice(r: &Value) -> String {
    let symbol = &r["symbol"];
    let what = if symbol.is_null() { String::new() } else { format!(" {} {}", s(symbol, "kind"), s(symbol, "qname")) };
    let mut out = vec![
        format!(
            "# {}:{}:{}-{}{what}  ({} of {} bytes, {:.0}% saved)",
            s(r, "repo"),
            s(r, "relpath"),
            r["start"],
            r["end"],
            r["bytes"],
            r["file_bytes"],
            r["saved_pct"].as_f64().unwrap_or(0.0)
        ),
        s(r, "code").to_string(),
    ];
    if r["callers_total"].as_u64() == Some(0) {
        out.push("# callers: none found".into());
    } else if !list(r, "callers").is_empty() {
        out.push(format!("# callers ({} of {}):", list(r, "callers").len(), r["callers_total"]));
        out.extend(list(r, "callers").iter().map(site));
    }
    let also: Vec<&str> = list(r, "alternatives").iter().filter_map(Value::as_str).collect();
    if !also.is_empty() {
        out.push(format!("# also: {}", also.join("; ")));
    }
    out.join("\n")
}

pub fn dead(r: &Value) -> String {
    let mut out = vec![format!(
        "dead repo={} (>={} lines): {} dead symbols ({} lines) ({} ms)",
        s(r, "repo"),
        r["min_lines"],
        r["dead_symbols_total"],
        r["total_dead_lines"],
        r["query_ms"]
    )];
    out.extend(
        list(r, "dead_symbols")
            .iter()
            .map(|x| format!("  {:>4}L  {} {} {}", x["lines"], s(x, "loc"), s(x, "kind"), s(x, "qname"))),
    );
    out.join("\n")
}
