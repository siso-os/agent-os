//! The index and its questions, on small repos written to a temp folder.

mod common;

use std::fs;
use std::time::{Duration, SystemTime};

use common::{names, paths, Temp};
use siso_codegraphd::filters::Lang;
use siso_codegraphd::parser::{identifier_words, parse_file, EdgeKind, ParsedFile};
use siso_codegraphd::{db, filters};

fn symbols(p: &ParsedFile) -> Vec<(String, &'static str)> {
    p.symbols.iter().map(|s| (s.qname(), s.kind.as_str())).collect()
}

fn has(p: &ParsedFile, name: &str, kind: EdgeKind) -> bool {
    p.edges.iter().any(|e| e.name == name && e.kind == kind)
}

fn caller<'a>(p: &'a ParsedFile, callee: &str) -> Vec<Option<&'a str>> {
    p.edges
        .iter()
        .filter(|e| e.name == callee && e.kind == EdgeKind::Call)
        .map(|e| e.caller.map(|c| p.symbols[c].name.as_str()))
        .collect()
}

fn modules(p: &ParsedFile) -> Vec<&str> {
    p.imports.iter().map(|i| i.module.as_str()).collect()
}

#[test]
fn typescript_symbols_and_edges() {
    let p = parse_file(
        Lang::Tsx,
        r#"import { computeTotal as total, type Money } from "./math";
export interface CartItem { id: string }
export type CartId = string;
export enum Status { Open }
/** Holds a cart. */
export class CartService {
  checkout(items: CartItem[]): number {
    return total(items);
  }
  save = async () => { this.checkout([]); };
}
export const LIMIT = 5;
const hidden = 3;
export const price = (cents: number): string => `${cents}`;
export const Row = memo(function Row() { return <Badge value={price(1)} />; });
export function view() { return [1].map(price); }
export { helper } from "./helper";
const lazy = () => import("./lazy");
declare function outside(a: string): void;
"#,
    );
    assert_eq!(
        symbols(&p),
        [
            ("CartItem", "interface"),
            ("CartId", "type"),
            ("Status", "enum"),
            ("CartService", "class"),
            ("CartService.checkout", "method"),
            ("CartService.save", "method"),
            ("LIMIT", "const"),
            ("price", "function"),
            ("Row", "function"),
            ("view", "function"),
            ("lazy", "function"),
            ("outside", "function"),
        ]
        .map(|(n, k)| (n.to_string(), k))
    );
    assert_eq!(modules(&p), ["./math", "./helper", "./lazy"]);
    // the import renames it, the edge does not
    assert_eq!(caller(&p, "computeTotal"), [Some("checkout")]);
    assert_eq!(caller(&p, "checkout"), [Some("save")]);
    assert_eq!(caller(&p, "Badge"), [Some("Row")]);
    assert!(has(&p, "price", EdgeKind::Ref), "a function handed on is a use");
    assert!(has(&p, "Money", EdgeKind::Import));
    let class = p.symbols.iter().find(|s| s.name == "CartService").unwrap();
    assert_eq!((class.doc.as_str(), class.exported, class.start_line, class.end_line), ("Holds a cart.", true, 6, 11));
    let price = p.symbols.iter().find(|s| s.name == "price").unwrap();
    assert_eq!(price.signature, "price = (cents: number): string");
    assert!(!p.symbols.iter().find(|s| s.name == "lazy").unwrap().exported);
}

#[test]
fn javascript_text_that_only_looks_like_code_is_ignored() {
    let p = parse_file(
        Lang::JavaScript,
        r#"const fs = require("fs");
// notCalled()
const s = "alsoNot() function fake() {}";
class Loader { read(file) { return fs.readFileSync(file)
    .trim(); } }
function outer() { function inner() { deep(); } inner(); }
export { outer };
"#,
    );
    let names: Vec<String> = symbols(&p).into_iter().map(|s| s.0).collect();
    assert_eq!(names, ["Loader", "Loader.read", "outer", "outer.inner"]);
    assert!(!has(&p, "notCalled", EdgeKind::Call) && !has(&p, "alsoNot", EdgeKind::Call));
    assert_eq!(modules(&p), ["fs"]);
    assert_eq!(caller(&p, "deep"), [Some("inner")]);
    assert_eq!(caller(&p, "inner"), [Some("outer")]);
    let trim = p.edges.iter().find(|e| e.name == "trim").unwrap();
    assert_eq!(trim.line, 5, "a chained call is on its own line");
    let read = p.edges.iter().find(|e| e.name == "readFileSync").unwrap();
    assert_eq!(read.recv, "fs");
    assert!(p.symbols.iter().find(|s| s.name == "outer").unwrap().exported);
}

#[test]
fn python_symbols_and_edges() {
    let p = parse_file(
        Lang::Python,
        r#"import os.path
from billing.tax import calculate as calc
from . import rates
MAX_ROWS = 10

@cached
class Invoice(Base):
    """Adds things up."""
    def total(self, amount):
        return self.round(calc(amount))

    @staticmethod
    def round(v): return v

async def run():
    pool.map(helper, [])

def helper(): pass
"#,
    );
    assert_eq!(
        symbols(&p),
        [
            ("MAX_ROWS", "const"),
            ("Invoice", "class"),
            ("Invoice.total", "method"),
            ("Invoice.round", "method"),
            ("run", "function"),
            ("helper", "function")
        ]
        .map(|(n, k)| (n.to_string(), k))
    );
    assert_eq!(modules(&p), ["os.path", "billing.tax", "billing.tax.calculate", ".", ".rates"]);
    assert_eq!(caller(&p, "calculate"), [Some("total")]);
    assert_eq!(caller(&p, "round"), [Some("total")]);
    assert!(has(&p, "helper", EdgeKind::Ref));
    let class = p.symbols.iter().find(|s| s.name == "Invoice").unwrap();
    assert_eq!((class.doc.as_str(), class.signature.as_str()), ("Adds things up.", "class Invoice(Base)"));
}

#[test]
fn rust_symbols_and_edges() {
    let p = parse_file(
        Lang::Rust,
        r#"use crate::db::{self, open as open_db, Row};
mod helpers;
/// Runs things.
pub struct Engine { id: u64 }
pub trait Runner { fn execute(&self); }
impl<T> Runner for Engine { fn execute(&self) { self.start(); } }
impl Engine {
    pub fn start(&self) { open_db(); helpers::boot(); assert_eq!(check(1), 2); }
}
const N: usize = 3;
macro_rules! shout { () => {} }
fn top() { crate::net::send::<u8>(); vec.iter().map(parse); }
fn parse() {}
"#,
    );
    let names: Vec<String> = symbols(&p).into_iter().map(|s| s.0).collect();
    assert_eq!(names, ["Engine", "Runner", "Runner.execute", "Engine.execute", "Engine.start", "N", "shout", "top", "parse"]);
    let mut found = modules(&p);
    found.sort();
    assert_eq!(found, ["crate::db", "crate::db::Row", "crate::db::open", "crate::net::send", "mod::helpers"]);
    assert_eq!(caller(&p, "open"), [Some("start")]);
    assert_eq!(caller(&p, "boot"), [Some("start")]);
    assert_eq!(caller(&p, "check"), [Some("start")], "a call inside a macro");
    assert_eq!(caller(&p, "send"), [Some("top")]);
    assert!(has(&p, "parse", EdgeKind::Ref));
    let engine = p.symbols.iter().find(|s| s.name == "Engine").unwrap();
    assert_eq!((engine.doc.as_str(), engine.exported), ("Runs things.", true));
}

#[test]
fn deep_nesting_does_not_overflow_the_stack() {
    let source = format!("const x = {}1{};\nfunction after() {{}}\n", "f(".repeat(60_000), ")".repeat(60_000));
    let p = std::thread::Builder::new()
        .stack_size(512 * 1024)
        .spawn(move || parse_file(Lang::JavaScript, &source))
        .unwrap()
        .join()
        .unwrap();
    assert!(p.symbols.iter().any(|s| s.name == "after"));
}

#[test]
fn walls_match_the_python_index() {
    for closed in [
        "node_modules/pkg/index.js",
        "target/debug/main.rs",
        ".env.local",
        ".agents/live-proofs/server.ts",
        "library/private/notes.ts",
        "clients/acme/data.ts",
        "src/my-secret.ts",
        "a/.credentials/x.py",
        "data/recordings/x.ts",
        "app.min.js",
    ] {
        assert!(!filters::path_allowed(closed), "{closed}");
    }
    assert!(filters::path_allowed("src/billing/invoice.ts"));
    assert!(filters::has_secret(format!("{}AbCdEfGhIjKlMnOpQrStUvWxYz1234567890", "sk-ant-").as_bytes()));
    assert!(!filters::has_secret(b"const task = 'sk-1';"));
}

#[test]
fn words_of_identifiers() {
    assert_eq!(identifier_words("parseHTTPRequest_v2"), "parse http request v2");
    assert_eq!(identifier_words("Desk.openDesk"), "desk open desk");
}

fn shop() -> Temp {
    let t = Temp::new();
    t.write(".gitignore", "ignored/\n");
    t.write("src/core.ts", "/** Money off for a returning customer. */\nexport function computeDiscount(price: number) {\n  return price * 0.9;\n}\n\nexport function unusedHelper(x: number) {\n  const a = x + 1;\n  const b = a + 2;\n  return b;\n}\n");
    t.write("src/checkout.ts", "import { computeDiscount } from \"./core\";\n\nexport function priceCart(total: number) {\n  return computeDiscount(total);\n}\n");
    t.write("src/handler.ts", "import { priceCart } from \"./checkout.js\";\n\nexport function handleOrder(amount: number) {\n  return priceCart(amount);\n}\n");
    t.write("src/checkout.test.ts", "import { priceCart } from \"./checkout\";\npriceCart(100);\n");
    // same name, other thing: must rank last and must not spread a blast
    t.write(
        "other/core.ts",
        "export function computeDiscount() { return 0; }\nexport function lonely() { return computeDiscount(); }\n",
    );
    t.write("ignored/x.ts", "export function neverSeen() {}\n");
    t.write("node_modules/p/x.ts", "export function neverSeen() {}\n");
    t.write("src/leaked.ts", &format!("export const TOKEN = '{}{}'; export function neverSeen() {{}}\n", "ghp_", "a".repeat(36)));
    t.write("bin/tool", "#!/usr/bin/env python3\ndef tool_entry():\n    pass\n");
    t.write("bin/other", "#!/bin/sh\necho hi\n");
    t
}

#[test]
fn incremental_index() {
    let t = shop();
    let first = t.index(false);
    assert!(first.full);
    assert_eq!((first.parsed, first.left_out), (7, 1), "{first:?}");

    let again = t.index(false);
    assert_eq!((again.parsed, again.touched, again.unchanged, again.full), (0, 0, 7, false), "{again:?}");

    // new mtime, same content: hashed, not parsed
    let file = fs::File::options().write(true).open(t.root().join("src/core.ts")).unwrap();
    file.set_modified(SystemTime::now() + Duration::from_secs(5)).unwrap();
    let touched = t.index(false);
    assert_eq!((touched.parsed, touched.touched, touched.unchanged), (0, 1, 6));

    assert!(names(&t.graph(|g| g.find("neverSeen", None, 9))).is_empty(), "ignored, vendored and secret files stay out");
    assert_eq!(names(&t.graph(|g| g.find("tool_entry", None, 9))), ["tool_entry"], "a script without extension");

    t.write("src/core.ts", "export function renamedDiscount(price: number) { return price; }\n");
    fs::remove_file(t.root().join("src/handler.ts")).unwrap();
    t.write("src/fresh.ts", "export function brandNew() {}\n");
    let pending = t.graph(|g| g.status(&t.db()));
    assert_eq!(pending["pending"], serde_json::json!({"added": 1, "changed": 1, "deleted": 1}));
    let changed = t.index(false);
    assert_eq!((changed.parsed, changed.deleted, changed.unchanged), (2, 1, 5));
    let found = t.graph(|g| g.find("computeDiscount", None, 9));
    assert_eq!(paths(&found, "results"), ["other/core.ts"]);
    assert!(names(&t.graph(|g| g.find("handleOrder", None, 9))).is_empty());
    assert_eq!(names(&t.graph(|g| g.find("renamedDiscount", None, 9))), ["renamedDiscount"]);

    // the incremental index says the same as one made from nothing
    let edges = |t: &Temp| {
        let con = db::open_for_read(&t.db()).unwrap().unwrap();
        let mut stmt = con.prepare("SELECT callee_name, file, line, kind FROM edges_v ORDER BY 1, 2, 3, 4").unwrap();
        let rows = stmt
            .query_map([], |r| {
                Ok(format!("{:?}", (r.get::<_, String>(0)?, r.get::<_, String>(1)?, r.get::<_, i64>(2)?, r.get::<_, i64>(3)?)))
            })
            .unwrap();
        rows.map(Result::unwrap).collect::<Vec<_>>()
    };
    let step_by_step = edges(&t);
    assert_eq!(t.index(true).parsed, 7);
    assert_eq!(step_by_step, edges(&t));
}

#[test]
fn an_index_belongs_to_one_repo() {
    let (a, b) = (shop(), shop());
    a.index(false);
    let e = siso_codegraphd::indexer::index_repo(&b.root(), &a.db(), false).unwrap_err();
    assert!(e.to_string().contains("already holds the index of"), "{e}");
    assert_eq!(a.index(false).unchanged, 7);
}

#[test]
fn find_by_name_prefix_and_words() {
    let t = shop();
    t.index(false);
    let exact = t.graph(|g| g.find("computeDiscount", None, 9));
    assert_eq!(exact["results"][0]["match"], "exact");
    assert_eq!(names(&t.graph(|g| g.find("COMPUTEDISCOUNT", None, 1))), ["computeDiscount"]);
    assert_eq!(t.graph(|g| g.find("handleO", None, 9))["results"][0]["match"], "prefix");
    assert_eq!(names(&t.graph(|g| g.find("discount", Some("function"), 9)))[0], "computeDiscount");
    assert!(names(&t.graph(|g| g.find("discount", Some("class"), 9))).is_empty());
    let words = t.graph(|g| g.find("money for returning customers", None, 9));
    assert_eq!(paths(&words, "results")[0], "src/core.ts", "found by its comment: {words}");
    assert!(names(&t.graph(|g| g.find("\"* (", None, 9))).is_empty());
    // one word from the folder and one from the name, joined the way paths and page names are
    t.write("apps/board/src/look.tsx", "export function Compare() { return 1; }\nexport function Other() { return 2; }\n");
    t.index(false);
    for joined in ["board-compare", "board/compare"] {
        assert_eq!(names(&t.graph(|g| g.find(joined, None, 9))), ["Compare"], "{joined}");
    }
}

#[test]
fn callers_rank_the_linked_definition_first() {
    let t = shop();
    t.write("src/dup.ts", "import { computeDiscount } from \"./core\";\nexport const x = computeDiscount(1);\n");
    t.index(false);
    let r = t.graph(|g| g.callers("priceCart", 1, 9));
    assert_eq!(r["definition"].as_str().unwrap().rsplit(':').next(), Some("src/checkout.ts"));
    assert_eq!(r["total"], 4, "two calls and two imports: {r}");
    assert_eq!(
        (r["results"][0]["relpath"].as_str(), r["results"][0]["caller"].as_str()),
        (Some("src/handler.ts"), Some("handleOrder"))
    );
    assert_eq!(r["results"][0]["code"], "return priceCart(amount);");
    assert_eq!(t.graph(|g| g.callers("priceCart", 1, 1))["total"], 4, "total is not the limit");
    assert_eq!(t.graph(|g| g.callers("computeDiscount", 1, 9))["definitions"], 2);

    let t = Temp::new();
    t.write("a.ts", "export function low() {}\n");
    t.write("b.ts", "import { low } from './a';\nexport function mid() { low(); }\n");
    t.write("c.ts", "import { mid } from './b';\nexport function high() { mid(); }\n");
    t.index(false);
    let deep = t.graph(|g| g.callers("low", 2, 9));
    let second: Vec<_> =
        deep["results"].as_array().unwrap().iter().filter(|x| x["level"] == 2).map(|x| x["relpath"].as_str().unwrap()).collect();
    assert_eq!(second, ["c.ts", "c.ts"], "{deep}");
}

#[test]
fn callers_of_a_method_prefer_its_class() {
    let t = Temp::new();
    t.write("m.py", "class Desk:\n    def open(self):\n        pass\n    def go(self):\n        self.open()\n\nclass Door:\n    def open(self):\n        pass\n\ndef f(door):\n    door.open()\n    Desk.open()\n");
    t.index(false);
    let r = t.graph(|g| g.callers("Desk.open", 1, 9));
    let lines: Vec<i64> = r["results"].as_array().unwrap().iter().map(|x| x["line"].as_i64().unwrap()).collect();
    assert_eq!(lines, [5, 13, 12]);
}

#[test]
fn blast_follows_imports_not_names() {
    let t = shop();
    t.index(false);
    let r = t.graph(|g| g.blast("src/core.ts", 3, 9));
    assert_eq!(paths(&r["levels"], "0"), ["src/checkout.ts"]);
    assert_eq!(paths(&r["levels"], "1"), ["src/checkout.test.ts", "src/handler.ts"]);
    assert_eq!(r["importers_total"], 3);
    assert_eq!(paths(&r, "tests"), ["src/checkout.test.ts"]);
    assert_eq!(t.graph(|g| g.blast("src/core.ts", 1, 9))["importers_total"], 1);

    let r = t.graph(|g| g.blast("src/core.ts:computeDiscount", 2, 9));
    assert_eq!((r["symbol"].as_str(), r["relpath"].as_str()), (Some("computeDiscount"), Some("src/core.ts")));
    assert_eq!(paths(&r["levels"], "0"), ["src/checkout.ts"]);
    assert_eq!(paths(&r["levels"], "1"), ["src/handler.ts", "src/checkout.test.ts"]);
    assert!(t.try_graph(|g| g.blast("no/such.ts", 2, 9)).is_err());
}

#[test]
fn blast_through_a_workspace_package() {
    let t = Temp::new();
    t.write(
        "packages/core/package.json",
        r#"{"name": "@acme/core", "exports": {".": "./src/index.ts", "./db": "./src/store.ts"}}"#,
    );
    t.write("packages/core/src/index.ts", "export const a = 1;\n");
    t.write("packages/core/src/store.ts", "export const b = 1;\n");
    t.write("apps/web/one.ts", "import { a } from '@acme/core';\n");
    t.write("apps/web/two.ts", "import { b } from '@acme/core/db';\n");
    t.index(false);
    assert_eq!(paths(&t.graph(|g| g.blast("packages/core/src/index.ts", 1, 9))["levels"], "0"), ["apps/web/one.ts"]);
    assert_eq!(paths(&t.graph(|g| g.blast("packages/core/src/store.ts", 1, 9))["levels"], "0"), ["apps/web/two.ts"]);
}

#[test]
fn slice_targets() {
    let t = shop();
    t.index(false);
    let r = t.graph(|g| g.slice("computeDiscount", 0, 5, false, 400));
    assert_eq!(r["code"], "2| export function computeDiscount(price: number) {\n3|   return price * 0.9;\n4| }");
    assert_eq!(r["callers"][0]["relpath"], "src/checkout.ts");
    assert_eq!(r["alternatives"].as_array().unwrap().len(), 1);
    let range = t.graph(|g| g.slice("src/checkout.ts:3-5", 2, 0, false, 400));
    assert_eq!((range["start"].as_i64(), range["end"].as_i64()), (Some(3), Some(5)), "a range is exact");
    assert_eq!(t.graph(|g| g.slice("src/checkout.ts:4", 0, 0, false, 400))["symbol"]["qname"], "priceCart");
    let abs = format!("{}:handleOrder", t.root().join("src/handler.ts").display());
    assert_eq!(t.graph(|g| g.slice(&abs, 0, 0, false, 400))["relpath"], "src/handler.ts");

    // someone is editing: line numbers follow the file, not the index
    let text = fs::read_to_string(t.root().join("src/core.ts")).unwrap();
    t.write("src/core.ts", &format!("// new\n// lines\n{text}"));
    assert_eq!(t.graph(|g| g.slice("src/core.ts:computeDiscount", 0, 0, false, 400))["start"], 4);
}

#[test]
fn slice_never_reads_what_the_walls_keep_out() {
    let t = shop();
    t.write(".env", "KEY=value\n");
    t.index(false);
    for target in [".env:1-5", "src/leaked.ts:1-5", "../../etc/passwd:1-2", "/etc/passwd:1", "node_modules/p/x.ts:1"] {
        let e = t.try_graph(|g| g.slice(target, 2, 0, false, 400)).unwrap_err();
        assert!(e.to_string().contains("not indexed"), "{target}: {e}");
    }
    t.write("src/core.ts", &format!("const KEY = '{}{}';\nexport function computeDiscount() {{}}\n", "ghp_", "b".repeat(36)));
    assert!(t.try_graph(|g| g.slice("src/core.ts:1-2", 0, 0, false, 400)).is_err(), "a key added since the index was made");
}

#[test]
fn dead_code() {
    let t = shop();
    t.write("app.py", "@app.route('/')\ndef page():\n    a = 1\n    b = 2\n    return a + b\n");
    t.index(false);
    let r = t.graph(|g| g.dead(4, 9));
    assert_eq!(names(&serde_json::json!({"results": r["dead_symbols"]})), ["unusedHelper"]);
}

#[test]
fn a_worktree_carries_the_name_of_its_repo() {
    let t = Temp::new();
    t.write(".git", "gitdir: /x/worktrees/shelf/main/.git/worktrees/t3-1234\n");
    assert_eq!(siso_codegraphd::repos::name_for(&t.root()), "shelf");
    t.write(".git", "gitdir: /x/desk.git/worktrees/t3-1234\n");
    assert_eq!(siso_codegraphd::repos::name_for(&t.root()), "desk");
    std::fs::remove_file(t.root().join(".git")).unwrap();
    assert_eq!(siso_codegraphd::repos::name_for(&t.root()), "shop");
}

#[test]
fn a_committed_file_counts_even_when_gitignore_matches_it() {
    let t = shop();
    let git = |args: &[&str]| {
        assert!(std::process::Command::new("git").arg("-C").arg(t.root()).args(args).output().unwrap().status.success())
    };
    git(&["init", "-q"]);
    t.write("ignored/kept.ts", "export function keptAnyway() {}\n");
    git(&["add", "-f", "ignored/kept.ts"]);
    t.index(false);
    assert_eq!(names(&t.graph(|g| g.find("keptAnyway", None, 9))), ["keptAnyway"]);
    assert!(names(&t.graph(|g| g.find("neverSeen", None, 9))).is_empty(), "ignored and not committed");
}
