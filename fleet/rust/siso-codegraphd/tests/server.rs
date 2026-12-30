//! The program as agents run it: its command line, its MCP server, and questions that go to every repo.

mod common;

use std::fs;
use std::io::{BufRead, BufReader, Write};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Output, Stdio};

use common::{names, paths, Temp};
use serde_json::{json, Value};

/// A machine with a few repos in the list. None is a temp checkout's neighbour in Git: `.git` is an empty folder.
struct Machine(Temp);

impl Machine {
    fn new(repos: &[(&str, &[(&str, &str)])]) -> Machine {
        let m = Machine(Temp::new());
        for (name, files) in repos {
            fs::create_dir_all(m.root(name).join(".git")).unwrap();
            for (rel, text) in *files {
                m.write(name, rel, text);
            }
        }
        m.list(&repos.iter().map(|r| r.0).collect::<Vec<_>>());
        m
    }

    fn root(&self, name: &str) -> PathBuf {
        self.0.dir().join(name)
    }

    fn home(&self) -> PathBuf {
        self.0.dir().join("home")
    }

    fn write(&self, name: &str, rel: &str, text: &str) {
        let path = self.root(name).join(rel);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::write(path, text).unwrap();
    }

    fn list(&self, names: &[&str]) {
        let list: Vec<Value> = names.iter().map(|n| json!({"name": n, "root": self.root(n), "include": []})).collect();
        fs::create_dir_all(self.home()).unwrap();
        fs::write(self.home().join("repos.json"), Value::from(list).to_string()).unwrap();
    }

    fn command(&self) -> Command {
        let mut c = Command::new(env!("CARGO_BIN_EXE_siso-codegraphd"));
        c.env("SISO_CODEGRAPHD_HOME", self.home()).env_remove("SISO_CODEGRAPH_PYTHON").current_dir(self.0.dir());
        // never the overlay of the machine the test runs on
        let walls = self.root("walls");
        c.env("SISO_OVERLAY", if walls.is_dir() { walls.as_os_str() } else { "off".as_ref() });
        c
    }

    fn output(&self, args: &[&str]) -> Output {
        self.command().args(args).output().unwrap()
    }

    fn run(&self, args: &[&str]) -> String {
        let out = self.output(args);
        assert!(out.status.success(), "{args:?}: {}", String::from_utf8_lossy(&out.stderr));
        String::from_utf8(out.stdout).unwrap()
    }

    fn json(&self, args: &[&str]) -> Value {
        serde_json::from_str(&self.run(&[args, &["--json"]].concat())).unwrap()
    }

    fn refused(&self, args: &[&str]) -> String {
        let out = self.output(args);
        assert!(!out.status.success(), "{args:?} should fail: {}", String::from_utf8_lossy(&out.stdout));
        String::from_utf8(out.stderr).unwrap()
    }

    fn indexed(self) -> Machine {
        self.run(&["index", "--every"]);
        self
    }
}

fn git(root: &Path, args: &[&str]) {
    let who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"];
    let out = Command::new("git").arg("-C").arg(root).args(who).args(args).output().unwrap();
    assert!(out.status.success(), "git {args:?}: {}", String::from_utf8_lossy(&out.stderr));
}

struct Server(Child, ChildStdin, BufReader<ChildStdout>);

impl Server {
    fn start(command: &mut Command) -> Server {
        let mut c = command.arg("serve").stdin(Stdio::piped()).stdout(Stdio::piped()).spawn().unwrap();
        let (i, o) = (c.stdin.take().unwrap(), BufReader::new(c.stdout.take().unwrap()));
        Server(c, i, o)
    }

    fn say(&mut self, text: &str) -> Value {
        writeln!(self.1, "{text}").unwrap();
        self.hear()
    }

    fn hear(&mut self) -> Value {
        let mut line = String::new();
        self.2.read_line(&mut line).unwrap();
        serde_json::from_str(&line).unwrap()
    }

    fn call(&mut self, tool: &str, args: Value) -> (bool, String) {
        let msg = json!({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}});
        let r = &self.say(&msg.to_string())["result"];
        (r["isError"] == false, r["content"][0]["text"].as_str().unwrap_or_default().to_string())
    }

    fn ask(&mut self, tool: &str, mut args: Value) -> Value {
        args["format"] = json!("json");
        let (ok, text) = self.call(tool, args);
        assert!(ok, "{tool}: {text}");
        serde_json::from_str(&text).unwrap()
    }
}

/// Looks like a GitHub key and is none. In two parts, or the commit check takes this file for a leak.
fn key() -> String {
    ["ghp", "_0123456789abcdefghijABCDEFGHIJ012345"].concat()
}

const LIB: &str = "pub fn greet_user(name: &str) {}\npub fn entry() { greet_user(\"world\"); }\n";

#[test]
fn every_tool_answers_over_stdio() {
    let m = Machine::new(&[("shop", &[("lib.rs", LIB)])]).indexed();
    let mut s = Server::start(&mut m.command());
    let hello = s.say(r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26"}}"#);
    assert_eq!(hello["result"]["protocolVersion"], "2025-03-26");
    let list = s.say(r#"{"jsonrpc":"2.0","id":"two","method":"tools/list"}"#);
    assert_eq!(list["id"], "two");
    let tools: Vec<&str> = list["result"]["tools"].as_array().unwrap().iter().map(|t| t["name"].as_str().unwrap()).collect();
    let own =
        ["codegraph_status", "codegraph_find", "codegraph_callers", "codegraph_slice", "codegraph_blast", "codegraph_reindex"];
    assert_eq!(tools, own);

    for (tool, args, key, want) in [
        ("codegraph_find", json!({"query": "greet_user"}), "count", json!(1)),
        ("codegraph_callers", json!({"symbol": "greet_user"}), "total", json!(1)),
        ("codegraph_slice", json!({"target": "shop:lib.rs:entry"}), "start", json!(1)),
        ("codegraph_slice", json!({"target": "entry"}), "repo", json!("shop")),
        ("codegraph_blast", json!({"relpath": "lib.rs", "repo": "shop"}), "importers_total", json!(0)),
        ("codegraph_reindex", json!({"repo": "shop"}), "unchanged", json!(1)),
        ("codegraph_reindex", json!({}), "files", json!(1)),
        ("codegraph_status", json!({"repo": "shop"}), "stale", json!(false)),
        ("codegraph_status", json!({}), "symbols", json!(2)),
    ] {
        assert_eq!(s.ask(tool, args)[key], want, "{tool}");
    }
    let (_, text) = s.call("codegraph_find", json!({"query": "greet_user"}));
    assert!(text.contains("shop:lib.rs:1-1 function greet_user"), "{text}");
    assert!(!s.call("codegraph_slice", json!({"target": "nope"})).0);
    assert!(!s.call("codegraph_find", json!({})).0);
    assert_eq!(s.say(r#"{"jsonrpc":"2.0","id":9,"method":"nope"}"#)["error"]["code"], -32601);
    assert_eq!(s.say(r#"{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{"name":"nope"}}"#)["error"]["code"], -32602);
    assert_eq!(s.say("not json")["error"]["code"], -32700);

    // framed questions get framed answers, and what was asked before the input ended is still answered
    let ping = r#"{"jsonrpc":"2.0","id":7,"method":"ping"}"#;
    write!(s.1, "Content-Length: {}\r\n\r\n{ping}", ping.len()).unwrap();
    let Server(mut child, input, mut out) = s;
    drop(input);
    let mut rest = String::new();
    std::io::Read::read_to_string(&mut out, &mut rest).unwrap();
    assert!(rest.starts_with("Content-Length: ") && rest.contains("\"id\":7"), "{rest}");
    assert!(child.wait().unwrap().success());
}

#[test]
fn a_question_goes_to_every_repo() {
    let m = Machine::new(&[
        ("alpha", &[("a.ts", "export function payInvoice() {}\n"), ("a.test.ts", "function helperOne() { payInvoice(); }\n")]),
        (
            "beta",
            &[
                ("b.py", "def pay():\n    payInvoice()\n"),
                ("pay_invoice_later.py", "def run():\n    pass\n"),
                ("c.py", "PAYINVOICE = 1\n"),
            ],
        ),
        ("tools", &[("bin/tool", "#!/bin/sh\npayInvoice() {\n  echo hi\n}\n")]),
    ])
    .indexed();
    let found = m.json(&["find", "payInvoice"]);
    assert_eq!(paths(&found, "results")[..2], ["a.ts", "bin/tool"], "exact ones of every repo first: {found}");
    assert!(
        !m.run(&["find", "payInvoice", "--limit", "2"]).contains("PAYINVOICE"),
        "the same letters in another case come after"
    );
    assert_eq!(paths(&m.json(&["find", "pay invoice", "--repo", "beta"]), "results"), ["pay_invoice_later.py"]);
    let named = m
        .command()
        .env("SISO_CODEGRAPHD_ALIASES", "x=y, old-tools = tools")
        .args(["find", "payInvoice", "--repo", "old-tools", "--json"])
        .output()
        .unwrap();
    assert_eq!(serde_json::from_slice::<Value>(&named.stdout).unwrap()["results"][0]["repo"], "tools", "its other name");
    let callers = m.json(&["callers", "payInvoice"]);
    assert_eq!((&callers["total"], paths(&callers, "results")), (&json!(2), vec!["b.py", "a.test.ts"]), "tests last");
    assert_eq!(callers["repos"], json!(["alpha", "beta"]));
    assert_eq!(m.json(&["slice", "pay"])["repo"], "beta");
    for args in [&["blast", "beta", "b.py"][..], &["blast", "beta:b.py"], &["blast", "b.py"]] {
        assert_eq!((&m.json(args)["repo"], &m.json(args)["relpath"]), (&json!("beta"), &json!("b.py")), "{args:?}");
    }
    let nothing = m.refused(&["slice", "noSuchThing"]);
    assert!(nothing.contains("noSuchThing"), "{nothing}");

    // a repo without an index is named, never silently missing
    m.list(&["alpha", "beta", "tools", "gamma"]);
    fs::create_dir_all(m.root("gamma/.git")).unwrap();
    let text = m.run(&["find", "payInvoice", "--no-refresh"]);
    assert!(text.contains("being indexed for the first time now: gamma"), "{text}");
}

#[test]
fn a_worktree_stands_in_for_the_main_checkout() {
    let m = Machine::new(&[
        ("shop", &[("a.py", "def old_name():\n    pass\n")]),
        ("other", &[("b.py", "def elsewhere():\n    pass\n")]),
    ]);
    let shop = m.root("shop");
    fs::remove_dir(shop.join(".git")).unwrap();
    git(&shop, &["init", "-q"]);
    git(&shop, &["add", "."]);
    git(&shop, &["commit", "-qm", "one"]);
    git(&shop, &["worktree", "add", "-q", "../task"]);
    m.run(&["index", "--every"]);
    m.write("task", "a.py", "def new_name():\n    pass\n");
    let task = m.root("task");
    let find = |word: &str, more: &[&str]| m.json(&[&["find", word], more].concat())["count"].clone();
    let cwd = ["--cwd", task.to_str().unwrap()];
    assert_eq!((find("new_name", &[]), find("new_name", &cwd)), (json!(0), json!(1)));
    assert_eq!((find("old_name", &[]), find("old_name", &cwd)), (json!(1), json!(0)));
    assert_eq!(find("elsewhere", &cwd), 1, "the other repos are asked too");
    assert_eq!(find("new_name", &["--repo", "shop", cwd[0], cwd[1]]), 1);
    m.write("task", "a.py", "def newer_name():\n    pass\n");
    let mut s = Server::start(&mut m.command());
    let found = s.ask("codegraph_find", json!({"query": "new_name", "cwd": task}));
    assert_eq!(names(&found), ["new_name"], "an index a moment old is good enough");
    std::thread::sleep(std::time::Duration::from_millis(5100));
    let found = s.ask("codegraph_find", json!({"query": "newer_name", "cwd": task}));
    assert_eq!(names(&found), ["newer_name"]);
}

#[test]
fn files_a_partial_checkout_leaves_out_are_found() {
    let m = Machine::new(&[(
        "siso",
        &[
            ("kept/a.ts", "import { hiddenOne } from '../hidden/b';\nhiddenOne();\n"),
            ("hidden/b.ts", "export function hiddenOne() {\n  return 1;\n}\n"),
            ("hidden/keys.ts", &format!("export const k = '{}';\nexport function leaky() {{}}\n", key())),
            ("hidden/clients/c.ts", "export function clientThing() {}\n"),
            ("gone.ts", "export function goneOne() {}\n"),
        ],
    )]);
    let root = m.root("siso");
    fs::remove_dir(root.join(".git")).unwrap();
    git(&root, &["init", "-q"]);
    git(&root, &["add", "."]);
    git(&root, &["commit", "-qm", "one"]);
    git(&root, &["sparse-checkout", "set", "kept"]);
    fs::remove_file(root.join("gone.ts")).unwrap();
    assert!(!root.join("hidden/b.ts").exists());
    m.run(&["index", "--every"]);
    let found = m.json(&["find", "hiddenOne"]);
    assert_eq!(found["results"][0]["loc"], "siso:hidden/b.ts:1-3");
    let slice = m.run(&["slice", "hiddenOne"]);
    assert!(slice.contains("return 1;") && slice.contains("kept/a.ts"), "{slice}");
    for (word, why) in [("leaky", "holds a key"), ("clientThing", "client data"), ("goneOne", "deleted")] {
        assert_eq!(m.json(&["find", word])["count"], 0, "{why}");
    }
    let again = m.json(&["index", "--repo", "siso"]);
    assert_eq!((&again["updated"], &again["deleted"], &again["unchanged"]), (&json!(0), &json!(0), &json!(2)));
    assert_eq!(m.json(&["blast", "siso:hidden/b.ts"])["importers_total"], 1);
    assert_eq!(m.json(&["status", "--repo", "siso"])["stale"], false);

    // the file changes in Git, still off the disk
    git(&root, &["sparse-checkout", "disable"]);
    m.write("siso", "hidden/b.ts", "export function hiddenTwo() {}\n");
    git(&root, &["commit", "-qam", "two"]);
    git(&root, &["sparse-checkout", "set", "kept"]);
    m.run(&["index", "--repo", "siso"]);
    assert_eq!(
        (&m.json(&["find", "hiddenOne", "--kind", "function"])["count"], &m.json(&["find", "hiddenTwo"])["count"]),
        (&json!(0), &json!(1))
    );
}

#[test]
fn the_overlay_names_the_walls_and_a_change_makes_the_index_again() {
    let m =
        Machine::new(&[("shop", &[("a.py", "def kept():\n    pass\n"), ("acme-notes/b.py", "def acme_only():\n    pass\n")])]);
    let overlay = m.root("overlay");
    let file = overlay.join("factory/overlay/tools-codegraph.json");
    fs::create_dir_all(file.parent().unwrap()).unwrap();
    let ask = |args: &[&str]| m.command().env("SISO_OVERLAY", &overlay).args(args).output().unwrap();
    let found = |word: &str| {
        let out = ask(&["find", word, "--json"]);
        assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
        serde_json::from_slice::<Value>(&out.stdout).unwrap()["count"].clone()
    };
    let walls = |path: &str| json!({"frozen_re": "", "skip_dirs": [], "skip_path_re": path, "skip_name_re": "", "skip_discover_re": "", "aliases": {}});

    fs::write(&file, walls("").to_string()).unwrap();
    assert!(ask(&["index", "--every"]).status.success());
    assert_eq!((found("acme_only"), found("kept")), (json!(1), json!(1)));
    fs::write(&file, walls("acme-notes").to_string()).unwrap();
    assert!(ask(&["index", "--every"]).status.success());
    assert_eq!((found("acme_only"), found("kept")), (json!(0), json!(1)));

    // no walls that can be read: no answer at all, on the command line or as a server
    let mut short = walls("acme-notes");
    short.as_object_mut().unwrap().remove("frozen_re");
    for broken in [short.to_string(), "{".into(), walls("(").to_string()] {
        fs::write(&file, &broken).unwrap();
        for args in [&["find", "kept"][..], &["serve"], &["index", "--every"]] {
            let out = ask(args);
            let why = String::from_utf8_lossy(&out.stderr).into_owned();
            assert!(
                !out.status.success() && out.stdout.is_empty() && why.contains("refused: the client walls"),
                "{broken} {args:?}: {why}"
            );
        }
    }
    fs::remove_file(&file).unwrap();
    assert!(!ask(&["find", "kept"]).status.success(), "a private checkout without its walls");
}

#[test]
fn frozen_and_client_checkouts_are_never_read() {
    let secret: &[(&str, &str)] = &[("a.py", "def walled_off():\n    pass\n")];
    let walled = ["desk-live", "BolA_Workspace/app", "bol-a-crm", "bol_a", "bo\u{302}l-a", "live-desk"];
    let m = Machine::new(&[("open", &[("b.py", "def fine():\n    pass\n")])]);
    for name in walled {
        fs::create_dir_all(m.root(name).join(".git")).unwrap();
        m.write(name, secret[0].0, secret[0].1);
    }
    // an ordinary folder on the live branch
    fs::create_dir_all(m.root("desk/.git")).unwrap();
    fs::write(m.root("desk/.git/HEAD"), "ref: refs/heads/desk-live-1\n").unwrap();
    m.write("desk", secret[0].0, secret[0].1);
    let walls = json!({"frozen_re": "desk[-_]live|live[-_]desk", "skip_dirs": [], "skip_path_re": "", "skip_name_re": "",
        "skip_discover_re": "^b[oô]l[-_]?a([-_]|$)", "aliases": {}});
    m.write("walls", "factory/overlay/tools-codegraph.json", &walls.to_string());
    let mut all = walled.to_vec();
    all.extend(["desk", "open"]);
    m.list(&all);
    m.run(&["index", "--every"]);
    assert_eq!(
        (m.json(&["find", "walled_off"])["count"].clone(), m.json(&["find", "fine"])["count"].clone()),
        (json!(0), json!(1))
    );
    let mut s = Server::start(&mut m.command());
    for name in &all[..all.len() - 1] {
        let root = m.root(name);
        let root = root.to_str().unwrap();
        for args in [vec!["index", "--repo", root], vec!["find", "walled_off", "--repo", root], vec!["find", "x", "--cwd", root]]
        {
            let why = m.refused(&args);
            assert!(why.contains("never indexed"), "{args:?}: {why}");
        }
        for args in [json!({"query": "walled_off", "repo": root}), json!({"query": "walled_off", "cwd": root})] {
            let (_, text) = s.call("codegraph_find", args);
            assert!(!text.contains("a.py"), "{text}");
        }
        assert!(!s.call("codegraph_slice", json!({"target": format!("{root}/a.py:1")})).0);
    }
    assert_eq!(
        fs::read_dir(m.home().join("index"))
            .unwrap()
            .filter(|e| e.as_ref().unwrap().path().extension().is_some_and(|x| x == "sqlite"))
            .count(),
        1
    );
}

#[test]
fn an_agent_that_may_not_write_is_answered_from_the_saved_index() {
    use std::os::unix::fs::PermissionsExt;
    let m = Machine::new(&[("shop", &[("lib.rs", LIB)]), ("new", &[("a.py", "def one():\n    pass\n")])]);
    m.list(&["shop"]);
    let m = m.indexed();
    let index = m.home().join("index");
    let lock = |dir: u32, file: u32| {
        for f in fs::read_dir(&index).unwrap() {
            fs::set_permissions(f.unwrap().path(), fs::Permissions::from_mode(file)).unwrap();
        }
        fs::set_permissions(&index, fs::Permissions::from_mode(dir)).unwrap();
    };
    lock(0o555, 0o444);
    let all = m.output(&["find", "greet_user"]);
    // and from a checkout that has no index and cannot get one
    let inside = m.command().current_dir(m.root("new")).args(["find", "greet_user"]).output().unwrap();
    lock(0o755, 0o644);
    for out in [all, inside] {
        assert!(out.status.success() && String::from_utf8_lossy(&out.stdout).contains("shop:lib.rs"), "{out:?}");
    }
}

#[test]
fn a_key_written_after_the_last_index_is_not_shown() {
    let m = Machine::new(&[("shop", &[("a.py", "def one():\n    pass\none()\n")])]).indexed();
    m.write("shop", "a.py", &format!("def one():\n    pass\none('{}')\n", key()));
    let callers = m.run(&["callers", "one", "--no-refresh"]);
    assert!(callers.contains("a.py:3") && !callers.contains("ghp_"), "{callers}");
    assert!(m.refused(&["slice", "shop:a.py:3", "--no-refresh"]).contains("credential"));
}

#[test]
fn blast_names_the_files_that_mention_a_script() {
    let m = Machine::new(&[(
        "shop",
        &[
            ("bin/siso-pay", "#!/usr/bin/env python3\ndef main():\n    pass\n"),
            ("bin/caller", "#!/bin/sh\n# pays\nsiso-pay --now\n"),
            ("bin/not", "#!/bin/sh\nsiso-payments\nmy-siso-pay\n"),
            ("tests/test_pay.py", "RUN = ['siso-pay']\n"),
            ("docs/how.md", "First\nrun `siso-pay` then\n"),
            ("docs/key.md", &format!("siso-pay {}\n", key())),
            ("clients/x.md", "siso-pay\n"),
            ("notes.md", "read docs/how.md\n"),
            ("bin/read", "#!/bin/sh\ncat docs/how.md\n"),
        ],
    )]);
    fs::remove_dir(m.root("shop/.git")).unwrap();
    git(&m.root("shop"), &["init", "-q"]);
    git(&m.root("shop"), &["add", "."]);
    let m = m.indexed();
    let r = m.json(&["blast", "shop", "bin/siso-pay"]);
    assert_eq!((paths(&r, "string_refs"), &r["string_refs"][0]["line"]), (vec!["bin/caller", "docs/how.md"], &json!(3)));
    assert_eq!(r["tests"][0]["why"], "mentions");
    let text = m.run(&["blast", "shop:bin/siso-pay"]);
    assert!(text.contains("0 importers, 1 tests, 2 string refs") && text.contains("siso-pay --now"), "{text}");
    // a file that is not code has no entry in the index, and its mentions are answered all the same
    assert_eq!(paths(&m.json(&["blast", "shop", "docs/how.md"]), "string_refs"), ["bin/read", "notes.md"]);
    for unknown in ["shop:clients/x.md", "shop:docs/none.md"] {
        assert!(m.refused(&["blast", unknown]).contains("no "), "{unknown}");
    }
}

#[test]
fn verbs_only_python_has_are_passed_on() {
    let m = Machine::new(&[("shop", &[("lib.rs", LIB)])]).indexed();
    let old = m.0.dir().join("old");
    fs::write(&old, "#!/bin/sh\nif [ \"$1\" = salvage ]; then echo broken >&2; exit 3; fi\nprintf '%s ' \"$@\"\n").unwrap();
    fs::set_permissions(&old, fs::Permissions::from_mode(0o755)).unwrap();
    let mut s = Server::start(m.command().env("SISO_CODEGRAPH_PYTHON", &old));
    let list = s.say(r#"{"jsonrpc":"2.0","id":1,"method":"tools/list"}"#);
    assert_eq!(list["result"]["tools"].as_array().unwrap().len(), 11);
    let said = |s: &mut Server, tool: &str, args: Value| s.call(tool, args).1;
    assert_eq!(
        said(&mut s, "codegraph_dupes", json!({"min_lines": 5, "include_tests": true, "cross_repo_only": false, "cwd": "/x"})),
        "dupes --include-tests --min-lines=5"
    );
    assert_eq!(
        said(&mut s, "codegraph_impact_tests", json!({"files": ["a.ts", "b.ts"], "format": "json"})),
        "impact-tests --files=a.ts --files=b.ts --json"
    );
    assert_eq!(
        said(&mut s, "codegraph_slice_batch", json!({"targets": ["a", "--b"], "context": 0})),
        "slice-batch --context=0 -- a --b"
    );
    assert_eq!(s.call("codegraph_salvage", json!({"include_git": false})), (false, "error: broken".into()));
}

#[test]
fn command_line_in_a_checkout_that_is_not_listed() {
    let m = Machine::new(&[("listed", &[("x.py", "def listed_one():\n    pass\n")])]).indexed();
    fs::create_dir_all(m.root("mine/.git")).unwrap();
    m.write("mine", "lib.rs", LIB);
    let run = |args: &[&str]| {
        let out = m.command().args(args).current_dir(m.root("mine")).output().unwrap();
        (out.status.success(), String::from_utf8_lossy(&out.stdout).to_string(), String::from_utf8_lossy(&out.stderr).to_string())
    };
    for (args, want) in [
        (vec!["index"], "mine"),
        (vec!["find", "greet", "user"], "mine:lib.rs:1-1 function greet_user"),
        (vec!["find", "listed_one"], "listed:x.py:1-2"),
        (vec!["--no-refresh", "--json", "find", "listed_one"], "\"relpath\":\"x.py\""),
        (vec!["callers", "greet_user"], "mine:lib.rs:2 [entry]"),
        (vec!["blast", "greet_user"], "blast mine:lib.rs greet_user"),
        (vec!["slice", "lib.rs:1-1"], "1| pub fn greet_user"),
        (vec!["status", "--repo", "mine"], "files 1  symbols 2"),
        (vec!["status"], "listed"),
        (vec!["dead", "--min-lines", "1"], "entry"),
    ] {
        let (ok, out, err) = run(&args);
        assert!(ok && out.contains(want), "{args:?}: {out}{err}");
    }
    let (ok, _, err) = run(&["slice", "missing"]);
    assert!(!ok && err.contains("no symbol"), "{err}");
}

#[test]
fn a_new_index_clears_out_those_of_deleted_checkouts() {
    let m = Machine::new(&[("one", &[("lib.rs", LIB)]), ("two", &[("lib.rs", LIB)]), ("three", &[("lib.rs", LIB)])]);
    m.list(&[]);
    let index = |name: &str| m.run(&["index", "--repo", m.root(name).to_str().unwrap()]);
    let count = || {
        let all = fs::read_dir(m.home().join("index")).unwrap();
        all.filter(|e| e.as_ref().unwrap().path().extension().is_some_and(|x| x == "sqlite")).count()
    };
    index("one");
    index("two");
    assert_eq!(count(), 2);
    fs::remove_dir_all(m.root("one")).unwrap();
    index("two");
    assert_eq!(count(), 2, "only a new checkout looks for old ones");
    index("three");
    assert_eq!(count(), 2);
}

#[test]
fn the_list_of_repos_is_looked_up_when_missing_or_old() {
    let m = Machine::new(&[("one", &[("a.py", "def first():\n    pass\n")]), ("two", &[("b.py", "def second():\n    pass\n")])]);
    let (list, picks) = (m.home().join("repos.json"), m.0.dir().join("picks"));
    fs::rename(&list, &picks).unwrap();
    let python = m.0.dir().join("python");
    let script = |text: &str| {
        fs::write(&python, format!("#!/bin/sh\n{text}\n")).unwrap();
        fs::set_permissions(&python, fs::Permissions::from_mode(0o755)).unwrap();
    };
    let index = || m.command().env("SISO_CODEGRAPH_PYTHON", &python).args(["index", "--every"]).status().unwrap().success();
    script(&format!("[ \"$*\" = '--json repos' ] && cat '{}'", picks.display()));
    assert!(index());
    assert_eq!(m.json(&["status"])["repos"].as_array().unwrap().len(), 2);

    let mut two = m.json(&["status"]);
    two["repos"].as_array_mut().unwrap().truncate(1);
    fs::write(&picks, two["repos"].to_string()).unwrap();
    assert!(index());
    assert_eq!(m.json(&["status"])["repos"].as_array().unwrap().len(), 2, "looked up a moment ago");
    let age = |hours: u64| {
        let at = std::time::SystemTime::now() - std::time::Duration::from_secs(hours * 3600);
        fs::File::options().write(true).open(&list).unwrap().set_modified(at).unwrap();
    };
    age(2);
    script("exit 1");
    assert!(index());
    assert_eq!(m.json(&["status"])["repos"].as_array().unwrap().len(), 2, "a failed look keeps the list");
    script(&format!("cat '{}'", picks.display()));
    assert!(index());
    assert_eq!(m.json(&["status"])["repos"].as_array().unwrap().len(), 1);
}
