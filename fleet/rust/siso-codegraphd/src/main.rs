use std::ffi::OsString;
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use anyhow::{bail, Context, Result};
use clap::{Args, Parser, Subcommand};
use rusqlite::Connection;
use serde_json::Value;

use siso_codegraphd::query::Graph;
use siso_codegraphd::repos::{self, Repo};
use siso_codegraphd::{every, format, indexer, server, walls};

/// Code graph of a repo from its syntax trees: find, callers, blast, slice. One small SQLite index per repo.
#[derive(Parser)]
#[command(version)]
struct Cli {
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Args)]
struct Target {
    /// Name of a repo, or the path of any checkout [default: every repo]
    #[arg(long)]
    repo: Option<String>,
    /// Where you are editing: that checkout is brought up to date first and stands in for the main one of its repo
    #[arg(long, conflicts_with = "db")]
    cwd: Option<PathBuf>,
    /// Index file [default: one per repo under ~/.cache/siso-codegraphd/index]
    #[arg(long)]
    db: Option<PathBuf>,
    #[arg(long)]
    json: bool,
    /// Do not start an update when the index is older than 60 s
    #[arg(long)]
    no_refresh: bool,
}

#[derive(Subcommand)]
enum Cmd {
    /// Bring the index up to date; only changed files are parsed
    #[command(alias = "reindex")]
    Index {
        #[command(flatten)]
        at: Target,
        /// Every repo in the list, one after the other
        #[arg(long, conflicts_with_all = ["repo", "db", "cwd"])]
        every: bool,
        /// Parse every file again
        #[arg(long)]
        full: bool,
        /// Low priority, two threads, and nothing at all when another run is busy
        #[arg(long)]
        background: bool,
    },
    /// Symbols by name, or by a few words saying what the code does
    Find {
        #[arg(required = true)]
        query: Vec<String>,
        #[command(flatten)]
        at: Target,
        #[arg(long)]
        kind: Option<String>,
        #[arg(long, default_value_t = 20)]
        limit: usize,
    },
    /// Call sites and importers of a symbol
    Callers {
        symbol: String,
        #[command(flatten)]
        at: Target,
        #[arg(long, default_value_t = 1)]
        depth: usize,
        #[arg(long, default_value_t = 30)]
        limit: usize,
    },
    /// Files a change to this file or symbol can reach, the tests among them, and the files that mention it by name
    Blast {
        /// relpath, repo:relpath, /abs/path or a symbol; or a repo and then the path in it
        #[arg(required = true, num_args = 1..=2)]
        target: Vec<String>,
        #[command(flatten)]
        at: Target,
        #[arg(long, default_value_t = 2)]
        depth: usize,
        #[arg(long, default_value_t = 40)]
        limit: usize,
    },
    /// Just the lines of: symbol | file:start-end | file:line | file:symbol
    Slice {
        target: String,
        #[command(flatten)]
        at: Target,
        #[arg(long, default_value_t = 2)]
        context: u32,
        #[arg(long, default_value_t = 5)]
        with_callers: usize,
        /// Whole body even for a big class
        #[arg(long)]
        full: bool,
        #[arg(long, default_value_t = 400)]
        max_lines: usize,
    },
    /// Functions and classes nothing mentions
    Dead {
        #[command(flatten)]
        at: Target,
        #[arg(long, default_value_t = 15)]
        min_lines: u32,
        #[arg(long, default_value_t = 30)]
        top: usize,
    },
    /// Counts, size, age, and what changed on disk since
    Status {
        #[command(flatten)]
        at: Target,
    },
    /// The MCP server, over stdio
    Serve,
}

impl Target {
    /// The checkout someone is editing, or the one we are in when its repo is not in the list.
    fn own(&self) -> Result<Option<Repo>> {
        if let Some(cwd) = &self.cwd {
            let root = repos::checkout_of(cwd).with_context(|| format!("{} is not in a git checkout", cwd.display()))?;
            return Repo::at(&root, None).map(Some);
        }
        let here = repos::checkout_of(Path::new(".")).and_then(|root| Repo::at(&root, None).ok());
        Ok(here.filter(|here| repos::registry().iter().all(|r| r.name != here.name)))
    }

    /// The one repo to ask, or None for all of them.
    fn one(&self, target: &str) -> Result<Option<Repo>> {
        if let (None, Some(db)) = (&self.repo, &self.db) {
            let root = repos::checkout_of(Path::new(".")).context("not in a git checkout; pass --repo")?;
            return Repo::at(&root, Some(db)).map(Some);
        }
        let own = if self.cwd.is_some() { self.own()? } else { None };
        let named = |name: &str| {
            if Path::new(name).is_absolute() || (name.contains(['/', '.']) && Path::new(name).is_dir()) {
                return Repo::at(Path::new(name), self.db.as_deref());
            }
            let repo = repos::by_name_or_path(name)?;
            let repo = own.clone().filter(|own| own.name == repo.name).unwrap_or(repo);
            Ok(Repo { db: self.db.clone().unwrap_or(repo.db), ..repo })
        };
        match &self.repo {
            Some(name) => named(name).map(Some),
            None => server::named_in(target, named),
        }
    }

    fn open(&self, repo: &Repo) -> Result<Connection> {
        let con = repo.open()?;
        if self.no_refresh {
            return Ok(con);
        }
        if self.cwd.is_some() && self.own()?.as_ref() == Some(repo) {
            if let Err(e) = indexer::index_repo(&repo.root, &repo.db, false) {
                eprintln!("siso-codegraphd: this answer is from the last saved index: {e:#}");
            }
        } else {
            repo.refresh_behind(&con);
        }
        Ok(con)
    }

    fn all(&self, ask: impl Fn(&Graph<'_>) -> Result<Value> + Sync) -> Result<(every::Answers, Vec<String>)> {
        let mut own = self.own()?;
        if let Some(e) = own.as_ref().and_then(|own| self.open(own).err()) {
            eprintln!("siso-codegraphd: left out the checkout you are in, the others are answered: {e:#}");
            own = None;
        }
        let repos = every::repos(own);
        if repos.is_empty() {
            bail!("no repo is indexed, and this is not a git checkout; pass --repo");
        }
        if !self.no_refresh {
            repos::refresh_all_behind(&repos);
        }
        Ok(every::ask(&repos, ask))
    }

    /// The best `limit` hits, of one repo or of all.
    fn list(&self, limit: usize, ask: impl Fn(&Graph<'_>) -> Result<Value> + Sync) -> Result<Value> {
        if let Some(repo) = self.one("")? {
            return ask(&Graph::new(&self.open(&repo)?)?);
        }
        let (answers, missing) = self.all(ask)?;
        every::merge(answers, missing, limit)
    }

    /// The answer about one file or symbol, from the repo that has it.
    fn place(&self, target: &str, ask: impl Fn(&Graph<'_>) -> Result<Value> + Sync) -> Result<Value> {
        if let Some(repo) = self.one(target)? {
            return ask(&Graph::new(&self.open(&repo)?)?);
        }
        let (answers, missing) = self.all(ask)?;
        every::first(answers, &missing, target)
    }

    fn show(&self, result: &Value, text: fn(&Value) -> String) {
        use std::io::Write;
        let out = if self.json { result.to_string() } else { text(result) };
        // `| head` closing the pipe is not a failure
        let _ = writeln!(std::io::stdout(), "{out}");
    }
}

fn index(at: &Target, every: bool, full: bool, background: bool) -> Result<()> {
    if background {
        unsafe { libc::nice(10) };
        rayon::ThreadPoolBuilder::new().num_threads(2).build_global()?;
    }
    if every {
        let Some(_lock) = indexer::lock(&repos::home().join("every"), !background)? else { return Ok(()) };
        let mut extra = Vec::new();
        extra.extend(full.then_some("--full"));
        extra.extend(background.then_some("--background"));
        every::index(&extra)?;
        at.show(&every::status(&every::repos(None)), format::status_all);
        return Ok(());
    }
    let here = || Repo::at(&repos::checkout_of(Path::new(".")).context("not in a git checkout; pass --repo")?, None);
    let repo = at.one("")?.or(at.own()?).map_or_else(here, Ok)?;
    if !repo.db.exists() {
        repos::prune();
    }
    let Some(_lock) = indexer::lock(&repo.db, !background)? else { return Ok(()) };
    at.show(&indexer::index_locked(&repo.root, &repo.db, full)?.to_json(), format::index);
    Ok(())
}

fn run(cmd: Cmd) -> Result<()> {
    match cmd {
        Cmd::Index { at, every, full, background } => index(&at, every, full, background)?,
        Cmd::Find { query, at, kind, limit } => {
            let query = query.join(" ");
            at.show(&at.list(limit, |g| g.find(&query, kind.as_deref(), limit))?, format::find);
        }
        Cmd::Callers { symbol, at, depth, limit } => {
            at.show(&at.list(limit, |g| g.callers(&symbol, depth, limit))?, format::callers);
        }
        Cmd::Blast { target, at, depth, limit } => {
            let target = target.join(":");
            at.show(&at.place(&target, |g| g.blast(&target, depth, limit))?, format::blast);
        }
        Cmd::Slice { target, at, context, with_callers, full, max_lines } => {
            at.show(&at.place(&target, |g| g.slice(&target, context, with_callers, full, max_lines))?, format::slice);
        }
        Cmd::Dead { at, min_lines, top } => {
            let here = at.own()?;
            let repo = at.one("")?.or(here).context("say which repo: --repo")?;
            at.show(&Graph::new(&at.open(&repo)?)?.dead(min_lines, top)?, format::dead);
        }
        Cmd::Status { at } => match at.one("")? {
            Some(repo) => at.show(&Graph::new(&repo.open()?)?.status(&repo.db)?, format::status),
            None => at.show(&every::status(&every::repos(at.own()?)), format::status_all),
        },
        Cmd::Serve => server::serve(&mut std::io::stdin().lock(), std::io::stdout())?,
    }
    Ok(())
}

/// `siso-codegraph --no-refresh find x` is `find x --no-refresh`: agents write both.
fn options_after_the_verb(args: impl Iterator<Item = OsString>) -> Vec<OsString> {
    let mut args: Vec<OsString> = args.collect();
    let first = args.iter().skip(1).take_while(|a| ["--json", "--no-refresh"].iter().any(|o| *a == o)).count();
    if args.len() > first + 1 {
        args[1..first + 2].rotate_left(first);
    }
    args
}

fn main() -> ExitCode {
    let cli = Cli::parse_from(options_after_the_verb(std::env::args_os()));
    match walls::load().and_then(|_| run(cli.cmd)) {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("siso-codegraphd: {e:#}");
            ExitCode::FAILURE
        }
    }
}
