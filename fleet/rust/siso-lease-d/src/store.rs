//! The claims list. Answers come from memory; every change is committed to the SQLite file of `leases.py` first.
//!
//! The file stays the truth: before each call the store asks SQLite whether another process has changed it, so
//! `siso-lease-plane --db` and this program can share one file, and either can take over from the other.
use crate::json::{obj, Value};
use crate::overlap::{
    clashing_pairs, goal_words, norm_path, norm_repo, round2, similarity, Pattern, Repo, GOAL_THRESHOLD,
};
use crate::sqlite::{Arg, Db};
use crate::util::{bad, env, expand_user, fail, float, hostname, iso, now, short_id, strip, Result};
use std::collections::{HashMap, HashSet};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering::Relaxed};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError, RwLock, TryLockError};

pub const VAULT: &str = "/Volumes/SISO-STORAGE-VAULT/siso-control";
pub const DEFAULT_TTL_MIN: f64 = 60.0;
pub const LOCAL_WARNING: &str = "local-only SQLite store; does not prove cross-machine exclusivity";
const MAX_GOAL: usize = 200;
const MAX_PATHS: usize = 64;
const MOST_PAIRS: usize = 5;
const BUSY_MS: i32 = 10_000;
const TIDY_AT: u64 = 4 << 20;
/// The end of the year 9999. `leases.py` stores a later date and then fails on every list; here it is refused.
const LAST_DATE: f64 = 253_402_300_799.0;
const SCHEMA: &std::ffi::CStr = c"
CREATE TABLE IF NOT EXISTS leases (
  id TEXT PRIMARY KEY, owner TEXT NOT NULL, machine TEXT NOT NULL, repo TEXT NOT NULL,
  paths TEXT NOT NULL, goal TEXT NOT NULL, branch TEXT, pr TEXT, kind TEXT NOT NULL DEFAULT 'claimed',
  created_at REAL NOT NULL, heartbeat_at REAL NOT NULL, expires_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS leases_repo_idx ON leases(repo, expires_at);
CREATE TABLE IF NOT EXISTS lease_links (
  lease_id TEXT PRIMARY KEY, work_id TEXT, thread_id TEXT);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY, value TEXT NOT NULL);
";

#[derive(Clone, Debug)]
struct Lease {
    rowid: i64,
    id: String,
    owner: String,
    machine: String,
    repo: String,
    paths: Vec<String>,
    goal: String,
    branch: Option<String>,
    pr: Option<String>,
    work_id: Option<String>,
    thread_id: Option<String>,
    kind: String,
    created: f64,
    heartbeat: f64,
    expires: f64,
    // Worked out once, because every claim is compared with every lease.
    key: Repo,
    patterns: Vec<Pattern>,
    words: Vec<String>,
}

impl Lease {
    fn public(&self, now: f64, links: bool) -> Value {
        let mut out = obj([
            ("id", self.id.as_str().into()),
            ("owner", self.owner.as_str().into()),
            ("machine", self.machine.as_str().into()),
            ("repo", self.repo.as_str().into()),
            ("paths", strings(&self.paths)),
            ("goal", self.goal.as_str().into()),
            ("branch", self.branch.clone().into()),
            ("pr", self.pr.clone().into()),
        ]);
        if links {
            out.set("work_id", self.work_id.clone());
            out.set("thread_id", self.thread_id.clone());
        }
        out.set("kind", self.kind.as_str());
        out.set("created_at_iso", iso(self.created));
        out.set("expires_at_iso", iso(self.expires));
        out.set("expires_in_s", (self.expires - now) as i64);
        out
    }
}

fn strings(items: &[String]) -> Value {
    Value::Arr(items.iter().map(|s| s.as_str().into()).collect())
}

/// Every lease in the file, by the name of its repo, each group in the order of `created_at, rowid`.
/// A writer makes a new one and swaps it in, so a reader works on the one it took and holds no lock while it does.
#[derive(Clone, Default)]
struct State {
    repos: HashMap<String, Arc<Vec<Arc<Lease>>>>,
}

impl State {
    /// The leases that may belong to `repo`, or all of them when no repo is named.
    fn of(&self, repo: Option<&Repo>) -> Vec<Arc<Lease>> {
        match repo {
            Some(want) => {
                let group = self.repos.get(&want.name).map_or(&[][..], |g| g.as_slice());
                group.iter().filter(|l| l.key.same(want)).cloned().collect()
            }
            None => {
                let mut all: Vec<_> = self.repos.values().flat_map(|g| g.iter().cloned()).collect();
                all.sort_by(|a, b| a.created.total_cmp(&b.created).then(a.rowid.cmp(&b.rowid)));
                all
            }
        }
    }

    fn active(&self, repo: Option<&Repo>, now: f64) -> Vec<Arc<Lease>> {
        let mut found = self.of(repo);
        found.retain(|l| l.expires > now);
        found
    }

    fn expired(&self, now: f64) -> usize {
        self.repos.values().flat_map(|g| g.iter()).filter(|l| l.expires <= now).count()
    }

    fn find(&self, id: &str) -> Option<&Arc<Lease>> {
        self.repos.values().flat_map(|g| g.iter()).find(|l| l.id == id)
    }

    fn drop_where(&mut self, gone: impl Fn(&Lease) -> bool) {
        self.repos.retain(|_, group| {
            if group.iter().any(|l| gone(l)) {
                Arc::make_mut(group).retain(|l| !gone(l));
            }
            !group.is_empty()
        });
    }

    fn put(&mut self, lease: Lease) {
        let group = Arc::make_mut(self.repos.entry(lease.key.name.clone()).or_default());
        let lease = Arc::new(lease);
        match group.iter_mut().find(|l| l.id == lease.id) {
            Some(old) => *old = lease,
            None => {
                let at = group.partition_point(|l| (l.created, l.rowid) <= (lease.created, lease.rowid));
                group.insert(at, lease);
            }
        }
    }
}

/// What a call wants written. It happens in one transaction, in this order, and only then shows in memory.
#[derive(Default)]
struct Changes {
    reap: Option<f64>,
    delete: Vec<String>,
    put: Option<Lease>,
}

impl Changes {
    fn none(&self) -> bool {
        self.reap.is_none() && self.delete.is_empty() && self.put.is_none()
    }
}

struct File {
    db: Db,
    is: Option<(u64, u64)>,
    version: i64,
}

pub struct Store {
    pub db_path: String,
    pub coordinator_id: String,
    file: Mutex<Option<File>>,
    /// Whether anything was written since `tidy` last looked.
    wrote: AtomicBool,
    state: RwLock<Arc<State>>,
}

fn is_mount(path: &Path) -> bool {
    let meta = |p: &Path| std::fs::metadata(p).ok();
    match (meta(path), path.parent().and_then(meta)) {
        (Some(at), Some(up)) => at.is_dir() && (at.dev() != up.dev() || at.ino() == up.ino()),
        _ => false,
    }
}

pub fn default_db_path() -> String {
    if let Some(path) = env("SISO_LEASE_DB") {
        return path;
    }
    let vault = Path::new(VAULT);
    if vault.parent().is_some_and(is_mount) && std::fs::create_dir_all(vault).is_ok() {
        return format!("{VAULT}/leases.sqlite");
    }
    expand_user("~/.local/state/siso-control/leases.sqlite")
}

fn identity(path: &str) -> Option<(u64, u64)> {
    std::fs::metadata(path).ok().map(|m| (m.dev(), m.ino()))
}

impl File {
    fn open(path: &str) -> Result<File> {
        let mut db = Db::open(path, BUSY_MS)?;
        if db.one("PRAGMA journal_mode=WAL", &[]).ok().flatten().as_deref() == Some("wal") {
            // Only where WAL took: there a crash of this process loses nothing, and no claim waits for the disk.
            // The log is normally emptied by `tidy`; SQLite does it by itself only when 64 MiB have piled up.
            db.exec(c"PRAGMA synchronous=NORMAL; PRAGMA wal_autocheckpoint=16384")?;
        }
        db.exec(SCHEMA)?;
        Ok(File { db, is: identity(path), version: -1 })
    }

    fn load(&mut self) -> Result<State> {
        self.version = self.db.data_version()?;
        let mut state = State::default();
        self.db.run(
            "SELECT l.rowid, l.id, l.owner, l.machine, l.repo, l.paths, l.goal, l.branch, l.pr, k.work_id, k.thread_id, \
             l.kind, l.created_at, l.heartbeat_at, l.expires_at FROM leases l \
             LEFT JOIN lease_links k ON k.lease_id = l.id ORDER BY l.created_at, l.rowid",
            &[],
            |row| {
                let text = |n| row.text(n).unwrap_or_default();
                let paths = crate::json::parse(text(5).as_bytes()).ok_or_else(|| bad("JSONDecodeError"))?;
                let paths: Vec<String> = paths.arr().iter().map(Value::text).collect();
                let (repo, goal) = (text(4), text(6));
                let lease = Lease {
                    rowid: row.int(0),
                    id: text(1),
                    owner: text(2),
                    machine: text(3),
                    key: Repo::new(&repo),
                    patterns: paths.iter().map(|p| Pattern::new(p)).collect(),
                    words: goal_words(&goal),
                    repo,
                    paths,
                    goal,
                    branch: row.text(7),
                    pr: row.text(8),
                    work_id: row.text(9),
                    thread_id: row.text(10),
                    kind: text(11),
                    created: row.real(12),
                    heartbeat: row.real(13),
                    expires: row.real(14),
                };
                let group = state.repos.entry(lease.key.name.clone()).or_default();
                Arc::make_mut(group).push(Arc::new(lease));
                Ok(())
            },
        )?;
        Ok(state)
    }

    /// Writes inside the transaction that is open, and gives back the new row's number.
    fn write(&mut self, changes: &Changes) -> Result<i64> {
        let none = |_: &crate::sqlite::Row| Ok(());
        if let Some(now) = changes.reap {
            self.db.run(
                "DELETE FROM lease_links WHERE lease_id IN (SELECT id FROM leases WHERE expires_at <= ?)",
                &[Arg::Real(now)],
                none,
            )?;
            self.db.run("DELETE FROM leases WHERE expires_at <= ?", &[Arg::Real(now)], none)?;
        }
        for id in &changes.delete {
            self.db.run("DELETE FROM lease_links WHERE lease_id=?", &[Arg::Text(id)], none)?;
            self.db.run("DELETE FROM leases WHERE id=?", &[Arg::Text(id)], none)?;
        }
        let Some(l) = &changes.put else { return Ok(0) };
        self.db.run(
            "INSERT INTO leases(id,owner,machine,repo,paths,goal,branch,pr,kind,created_at,heartbeat_at,expires_at) \
             VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET heartbeat_at=excluded.heartbeat_at, \
             expires_at=excluded.expires_at, branch=excluded.branch, pr=excluded.pr",
            &[
                Arg::Text(&l.id),
                Arg::Text(&l.owner),
                Arg::Text(&l.machine),
                Arg::Text(&l.repo),
                Arg::Text(&strings(&l.paths).dump()),
                Arg::Text(&l.goal),
                Arg::Maybe(l.branch.as_deref()),
                Arg::Maybe(l.pr.as_deref()),
                Arg::Text(&l.kind),
                Arg::Real(l.created),
                Arg::Real(l.heartbeat),
                Arg::Real(l.expires),
            ],
            none,
        )?;
        let rowid = if l.rowid == 0 { self.db.last_rowid() } else { l.rowid };
        if l.work_id.is_some() || l.thread_id.is_some() {
            self.db.run(
                "INSERT INTO lease_links(lease_id, work_id, thread_id) VALUES(?,?,?) ON CONFLICT(lease_id) \
                 DO UPDATE SET work_id=excluded.work_id, thread_id=excluded.thread_id",
                &[Arg::Text(&l.id), Arg::Maybe(l.work_id.as_deref()), Arg::Maybe(l.thread_id.as_deref())],
                none,
            )?;
        }
        Ok(rowid)
    }
}

impl Store {
    pub fn open(db_path: Option<&str>, coordinator_id: Option<&str>) -> Result<Store> {
        let db_path = db_path.filter(|p| !p.is_empty()).map_or_else(default_db_path, str::to_string);
        if let Some(dir) = Path::new(&db_path).parent().filter(|d| !d.as_os_str().is_empty()) {
            if let Err(e) = std::fs::create_dir_all(dir) {
                return fail(503, format!("cannot make the folder of {db_path}: {e}"));
            }
        }
        let mut file = File::open(&db_path)?;
        let given = coordinator_id.filter(|c| !c.is_empty()).map(str::to_string).or_else(|| env("SISO_LEASE_COORDINATOR_ID"));
        let want = strip(&given.unwrap_or_default()).to_string();
        let none = |_: &crate::sqlite::Row| Ok(());
        let coordinator_id = if want.is_empty() {
            let own = "SELECT value FROM meta WHERE key='coordinator_id'";
            match file.db.one(own, &[])?.filter(|v| !v.is_empty()) {
                Some(id) => id,
                None => {
                    let id = "coord-".to_string() + &new_id()?;
                    let add = "INSERT OR IGNORE INTO meta(key,value) VALUES('coordinator_id',?)";
                    file.db.run(add, &[Arg::Text(&id)], none)?;
                    file.db.one(own, &[])?.unwrap_or(id)
                }
            }
        } else {
            file.db.run(
                "INSERT INTO meta(key,value) VALUES('coordinator_id',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                &[Arg::Text(&want)],
                none,
            )?;
            want
        };
        let state = RwLock::new(Arc::new(file.load()?));
        Ok(Store { db_path, coordinator_id, file: Mutex::new(Some(file)), wrote: AtomicBool::new(false), state })
    }

    /// Moves the write-ahead log into the database file, which has to wait for the disk. A server does it here, on a
    /// connection of its own, about once a second and only when there is enough of it, so that no caller waits as well.
    pub fn tidy(&self) {
        let log = std::fs::metadata(self.db_path.clone() + "-wal").map_or(0, |m| m.len());
        if log < TIDY_AT || !self.wrote.swap(false, Relaxed) || identity(&self.db_path).is_none() {
            return;
        }
        if let Ok(mut db) = Db::open(&self.db_path, BUSY_MS) {
            let _ = db.exec(c"PRAGMA synchronous=NORMAL; PRAGMA wal_checkpoint(PASSIVE)");
        }
    }

    fn snapshot(&self) -> Arc<State> {
        self.state.read().unwrap_or_else(|p| p.into_inner()).clone()
    }

    fn publish(&self, state: State) {
        *self.state.write().unwrap_or_else(|p| p.into_inner()) = Arc::new(state);
    }

    /// The open file, with memory as new as the file is.
    fn fresh(&self) -> Result<MutexGuard<'_, Option<File>>> {
        let guard = self.file.lock().unwrap_or_else(|poisoned| self.recover(poisoned));
        self.refresh(guard)
    }

    /// A thread died in the middle of a change: forget the connection, which rolls it back.
    fn recover<'a>(&self, poisoned: PoisonError<MutexGuard<'a, Option<File>>>) -> MutexGuard<'a, Option<File>> {
        self.file.clear_poison();
        let mut guard = poisoned.into_inner();
        *guard = None;
        guard
    }

    fn refresh<'a>(&self, mut guard: MutexGuard<'a, Option<File>>) -> Result<MutexGuard<'a, Option<File>>> {
        if guard.as_ref().is_none_or(|f| f.is.is_none() || f.is != identity(&self.db_path)) {
            *guard = None;
            *guard = Some(File::open(&self.db_path)?);
        }
        let Some(file) = guard.as_mut() else { return Err(bad("OperationalError")) };
        let checked = file.db.data_version().and_then(|version| {
            if version != file.version {
                self.publish(file.load()?);
            }
            Ok(())
        });
        if let Err(e) = checked {
            *guard = None;
            return Err(e);
        }
        Ok(guard)
    }

    /// The claims as they are now, for calls that change nothing. While a change of our own waits for the disk the last
    /// committed ones are the answer: nobody else can commit then, because that change holds the file's write lock.
    fn read(&self) -> Result<Arc<State>> {
        let guard = match self.file.try_lock() {
            Ok(guard) => guard,
            Err(TryLockError::Poisoned(poisoned)) => self.recover(poisoned),
            Err(TryLockError::WouldBlock) => return Ok(self.snapshot()),
        };
        let _file = self.refresh(guard)?;
        Ok(self.snapshot())
    }

    /// `plan` looks at the claims and says what to write and what to answer. It runs again if another process got in first.
    fn write<T>(&self, plan: impl Fn(&State, f64) -> Result<(Changes, T)>, at: Option<f64>) -> Result<T> {
        let mut guard = self.fresh()?;
        let clock = || at.unwrap_or_else(now);
        let (changes, answer) = plan(&self.snapshot(), clock())?;
        if changes.none() {
            return Ok(answer);
        }
        let Some(file) = guard.as_mut() else { return Err(bad("OperationalError")) };
        let done = (|| {
            file.db.exec(c"BEGIN IMMEDIATE")?;
            let (changes, answer) = if file.db.data_version()? == file.version {
                (changes, answer)
            } else {
                self.publish(file.load()?);
                plan(&self.snapshot(), clock())?
            };
            let rowid = file.write(&changes)?;
            file.db.exec(c"COMMIT")?;
            Ok((changes, rowid, answer))
        })();
        match done {
            Ok((changes, rowid, answer)) => {
                let mut state = (*self.snapshot()).clone();
                if let Some(now) = changes.reap {
                    state.drop_where(|l| l.expires <= now);
                }
                if !changes.delete.is_empty() {
                    let gone: HashSet<&String> = changes.delete.iter().collect();
                    state.drop_where(|l| gone.contains(&l.id));
                }
                if let Some(lease) = changes.put {
                    state.put(Lease { rowid, ..lease });
                }
                self.publish(state);
                self.wrote.store(true, Relaxed);
                Ok(answer)
            }
            Err(e) => {
                *guard = None; // closing rolls back; the next call opens the file and reads it again
                Err(e)
            }
        }
    }

    // ------------------------------------------------------------ operations

    pub fn dispatch(&self, op: &str, p: &Value, at: Option<f64>) -> Result<Value> {
        let id = if p.get("id").truthy() { p.get("id") } else { p.get("lease_id") };
        match op {
            "claim" => self.claim(p, id, at),
            "check" => self.check(p, at),
            "heartbeat" => self.heartbeat(p, id, at),
            "release" => self.release(p, id),
            "list" => self.list(p.get("repo"), p.get("include_expired").truthy(), at),
            _ => fail(404, format!("unknown operation {op}")),
        }
        .map(|answer| with_scope(answer, self.scope_info()))
    }

    fn claim(&self, p: &Value, id: &Value, at: Option<f64>) -> Result<Value> {
        let ttl = ttl_seconds(p)?;
        if !p.get("owner").truthy() || !p.get("repo").truthy() {
            return fail(400, "owner and repo are required");
        }
        let repo = norm_repo(&hashable(p.get("repo"))?.text());
        let paths = split_paths(p.get("paths"))?;
        let goal: String = match p.get("goal") {
            Value::Str(goal) => strip(goal).chars().take(MAX_GOAL).collect(),
            other if !other.truthy() => String::new(),
            _ => return Err(bad("AttributeError")),
        };
        if paths.is_empty() {
            return fail(400, "at least one path (or '*') is required");
        }
        let id = if id.truthy() { Some(text_or_null(id)?.ok_or_else(|| bad("TypeError"))?) } else { None };
        // An owner that is not text equals none of those stored, as in Python; it is turned down when it has to be stored.
        let owner = p.get("owner").str();
        let force = p.get("force").truthy();
        let fresh_id = "ls-".to_string() + &new_id()?;
        let key = Repo::new(&repo);
        let patterns: Vec<Pattern> = paths.iter().map(|p| Pattern::new(p)).collect();
        let words = goal_words(&goal);

        let plan = |state: &State, now: f64| {
            let reaped = state.expired(now);
            let mut changes = Changes { reap: (reaped > 0).then_some(now), ..Changes::default() };
            let active = state.active(Some(&key), now);
            let existing = id.as_ref().and_then(|id| state.find(id)).filter(|l| l.expires > now);
            if let Some(taken) = existing.filter(|l| Some(l.owner.as_str()) != owner) {
                // Not an early return of the error: what has run out is taken off the list all the same.
                return Ok((changes, fail(409, format!("lease id {} already owned by {}", taken.id, taken.owner))));
            }
            let conflicts = conflicts(&active, &paths, &patterns, &words, owner, now);
            if existing.is_none() && !conflicts.is_empty() && !force {
                let answer = obj([
                    ("status", "conflict".into()),
                    ("reaped", reaped.into()),
                    ("conflicts", conflicts.into()),
                    ("lease", Value::Null),
                ]);
                return Ok((changes, Ok(answer)));
            }
            let stored = |key: &str| text_or_null(p.get(key));
            let machine = if p.get("machine").truthy() { stored("machine")? } else { Some(hostname()) };
            let (Some(stored_owner), Some(machine)) = (stored("owner")?, machine) else {
                return Err(bad("IntegrityError"));
            };
            let (branch, pr, work_id, thread_id) = (stored("branch")?, stored("pr")?, stored("work_id")?, stored("thread_id")?);
            if now + ttl > LAST_DATE {
                return Err(bad("OverflowError"));
            }
            let same = |l: &&Arc<Lease>| {
                Some(l.owner.as_str()) == owner && l.paths == paths && l.goal == goal && l.kind == "claimed"
            };
            let lease = match existing.or_else(|| active.iter().find(same)) {
                Some(old) => Lease {
                    heartbeat: now,
                    expires: now + ttl,
                    branch: branch.or_else(|| old.branch.clone()),
                    pr: pr.or_else(|| old.pr.clone()),
                    work_id: work_id.or_else(|| old.work_id.clone()),
                    thread_id: thread_id.or_else(|| old.thread_id.clone()),
                    ..(**old).clone()
                },
                None => Lease {
                    rowid: 0,
                    id: id.clone().unwrap_or_else(|| fresh_id.clone()),
                    owner: stored_owner,
                    machine,
                    repo: repo.clone(),
                    paths: paths.clone(),
                    goal: goal.clone(),
                    branch,
                    pr,
                    work_id,
                    thread_id,
                    kind: "claimed".into(),
                    created: now,
                    heartbeat: now,
                    expires: now + ttl,
                    key: key.clone(),
                    patterns: patterns.clone(),
                    words: words.clone(),
                },
            };
            let clashed = !conflicts.is_empty();
            let mut answer = obj([
                ("status", "ok".into()),
                ("reaped", reaped.into()),
                ("conflicts", conflicts.into()),
                ("lease", lease.public(now, true)),
            ]);
            if existing.is_some() {
                answer.set("idempotent", true);
            }
            if clashed && force {
                answer.set("forced", true);
            }
            changes.put = Some(lease);
            Ok((changes, Ok(answer)))
        };
        self.write(plan, at)?
    }

    fn check(&self, p: &Value, at: Option<f64>) -> Result<Value> {
        let (repo, goal) = (p.get("repo"), p.get("goal"));
        let state = self.read()?;
        let now = at.unwrap_or_else(now);
        let active = state.active(Some(&asked_repo(repo, &state)?), now);
        let mut paths = split_paths(p.get("paths"))?;
        if paths.is_empty() {
            paths.push("*".into());
        }
        let owner = p.get("owner").str().filter(|o| !o.is_empty());
        let goal: String = match goal {
            Value::Str(goal) => goal.chars().take(MAX_GOAL).collect(),
            other if !other.truthy() => String::new(),
            // Python takes a list this far, and fails when it compares the goal with one that is there.
            Value::Arr(_) if active.iter().all(|l| Some(l.owner.as_str()) == owner) => String::new(),
            _ => return Err(bad("TypeError")),
        };
        let patterns: Vec<Pattern> = paths.iter().map(|p| Pattern::new(p)).collect();
        let conflicts = conflicts(&active, &paths, &patterns, &goal_words(&goal), owner, now);
        let status = if conflicts.is_empty() { "ok" } else { "conflict" };
        Ok(obj([("status", status.into()), ("conflicts", conflicts.into())]))
    }

    fn heartbeat(&self, p: &Value, id: &Value, at: Option<f64>) -> Result<Value> {
        let ttl = ttl_seconds(p)?;
        let wanted = text_or_null(id)?;
        let plan = |state: &State, now: f64| {
            let found = wanted.as_ref().and_then(|id| state.find(id)).filter(|l| l.expires > now);
            let Some(old) = found else {
                return fail(404, format!("lease {} not found or expired", id.text()));
            };
            if now + ttl > LAST_DATE {
                return Err(bad("OverflowError"));
            }
            let lease = Lease { heartbeat: now, expires: now + ttl, ..(**old).clone() };
            let active = state.active(Some(&lease.key), now);
            let clashes = conflicts(&active, &lease.paths, &lease.patterns, &lease.words, Some(&lease.owner), now);
            let mut answer = obj([("status", "ok".into()), ("lease", lease.public(now, false))]);
            if !clashes.is_empty() {
                let mut owners: Vec<String> = clashes.iter().map(|c| c.get("owner").text()).collect();
                owners.sort_unstable();
                owners.dedup();
                let (n, owners) = (clashes.len(), owners.join(", "));
                answer.set("conflicts", clashes);
                answer.set("warning", format!("lease {} overlaps {n} active claim(s): {owners}", lease.id));
            }
            Ok((Changes { put: Some(lease), ..Changes::default() }, answer))
        };
        self.write(plan, at)
    }

    fn release(&self, p: &Value, id: &Value) -> Result<Value> {
        let (owner, repo) = (p.get("owner"), p.get("repo"));
        if !id.truthy() && !owner.truthy() {
            return fail(400, "release needs an id or an owner");
        }
        // What was given and is not text matches nothing.
        let fits = |asked: &Value, stored: &str| !asked.truthy() || asked.str() == Some(stored);
        let plan = |state: &State, _: f64| {
            let mut found = state.of(None);
            found.retain(|l| fits(id, &l.id) && fits(owner, &l.owner));
            if repo.truthy() && !found.is_empty() {
                let repo = Repo::new(&hashable(repo)?.text());
                found.retain(|l| l.key.same(&repo));
            }
            let gone: Vec<String> = found
                .iter()
                .map(|l| l.id.clone())
                .collect();
            let status = if gone.is_empty() { "not_found" } else { "ok" };
            let answer = obj([("status", status.into()), ("released", gone.len().into())]);
            Ok((Changes { delete: gone, ..Changes::default() }, answer))
        };
        self.write(plan, None)
    }

    fn list(&self, repo: &Value, include_expired: bool, at: Option<f64>) -> Result<Value> {
        let mut now = at.unwrap_or_else(now);
        let mut state = self.read()?;
        if !include_expired && state.expired(now) > 0 {
            let reap = |state: &State, now: f64| {
                Ok((Changes { reap: (state.expired(now) > 0).then_some(now), ..Changes::default() }, Value::Null))
            };
            self.write(reap, at)?;
            state = self.snapshot();
            now = at.unwrap_or_else(crate::util::now);
        }
        let repo = if repo.truthy() { Some(asked_repo(repo, &state)?) } else { None };
        let rows = if include_expired { state.of(repo.as_ref()) } else { state.active(repo.as_ref(), now) };
        let active: Vec<&Lease> = rows.iter().map(|l| &**l).filter(|l| l.expires > now).collect();
        let overlaps = overlaps(&active);
        let mut answer = obj([
            ("status", "ok".into()),
            ("count", rows.len().into()),
            ("leases", Value::Arr(rows.iter().map(|l| l.public(now, true)).collect())),
        ]);
        if !overlaps.is_empty() {
            let warning = format!("{} overlapping active claim(s)", overlaps.len());
            answer.set("overlaps", overlaps);
            answer.set("warning", warning);
        }
        Ok(answer)
    }

    pub fn scope_info(&self) -> Value {
        let path = std::path::absolute(&self.db_path).unwrap_or_default();
        obj([
            ("scope", "local_only".into()),
            ("shared", false.into()),
            ("authoritative", false.into()),
            ("warning", LOCAL_WARNING.into()),
            (
                "coordinator",
                obj([
                    ("kind", "sqlite".into()),
                    ("machine", hostname().into()),
                    ("id", self.coordinator_id.as_str().into()),
                    ("vault", path.starts_with(VAULT).into()),
                    ("lease_url_set", (env("SISO_LEASE_URL").is_some() || env("SISO_LEASE_URLS").is_some()).into()),
                ]),
            ),
        ])
    }
}

fn new_id() -> Result<String> {
    short_id().or_else(|e| fail(503, format!("no random numbers: {e}")))
}

/// What SQLite would store for this value in a text column.
fn text_or_null(v: &Value) -> Result<Option<String>> {
    match v {
        Value::Null => Ok(None),
        Value::Bool(b) => Ok(Some(if *b { "1" } else { "0" }.into())),
        Value::Str(s) => Ok(Some(s.clone())),
        Value::Num(n) => match n.as_str() {
            "NaN" => Ok(None),
            "Infinity" => Ok(Some("Inf".into())),
            "-Infinity" => Ok(Some("-Inf".into())),
            n if n.contains(['.', 'e']) || n.parse::<i64>().is_ok() => Ok(Some(n.into())),
            _ => Err(bad("OverflowError")),
        },
        Value::Arr(_) | Value::Obj(_) => Err(bad("ProgrammingError")),
    }
}

/// Python keeps the repo spellings it has seen in a table, which a list or an object cannot be put in.
fn hashable(repo: &Value) -> Result<&Value> {
    if matches!(repo, Value::Arr(_) | Value::Obj(_)) { Err(bad("TypeError")) } else { Ok(repo) }
}

/// The repo a read names. A wrong type shows only when there is a claim to compare it with.
fn asked_repo(repo: &Value, state: &State) -> Result<Repo> {
    if !state.repos.is_empty() {
        hashable(repo)?;
    }
    Ok(Repo::new(&if repo.truthy() { repo.text() } else { String::new() }))
}

fn ttl_seconds(p: &Value) -> Result<f64> {
    let minutes = match p.get("ttl_min") {
        Value::Null if p.has("ttl_min") => return Err(bad("TypeError")),
        Value::Null => DEFAULT_TTL_MIN,
        Value::Bool(b) => f64::from(u8::from(*b)),
        Value::Num(s) | Value::Str(s) => float(s).ok_or_else(|| bad("ValueError"))?,
        _ => return Err(bad("TypeError")),
    };
    Ok((minutes * 60.0).max(0.05))
}

fn split_paths(value: &Value) -> Result<Vec<String>> {
    let items: Vec<String> = match value {
        Value::Null => Vec::new(),
        Value::Arr(items) => items.iter().map(|v| norm_path(&v.text())).collect(),
        other => other.text().split(',').map(norm_path).collect(),
    };
    let mut seen = HashSet::new();
    let paths: Vec<String> = items.into_iter().filter(|p| !p.is_empty() && seen.insert(p.clone())).collect();
    if paths.len() > MAX_PATHS {
        let n = paths.len();
        return fail(400, format!("{n} paths in one claim, at most {MAX_PATHS}: name a folder, or claim the rest on its own"));
    }
    Ok(paths)
}

/// Every active claim of another owner that wants the same paths or the same goal. `active` is already of one repo.
fn conflicts(
    active: &[Arc<Lease>],
    paths: &[String],
    patterns: &[Pattern],
    words: &[String],
    owner: Option<&str>,
    now: f64,
) -> Vec<Value> {
    let mut found = Vec::new();
    for lease in active.iter().filter(|l| Some(l.owner.as_str()) != owner) {
        let pairs = patterns.iter().enumerate().flat_map(|(a, mine)| {
            let theirs = lease.patterns.iter().enumerate();
            theirs.filter(move |(_, p)| mine.clashes(p)).map(move |(b, _)| (a, b))
        });
        let shared: Vec<Value> = pairs
            .take(MOST_PAIRS)
            .map(|(a, b)| Value::Arr(vec![paths[a].as_str().into(), lease.paths[b].as_str().into()]))
            .collect();
        let alike = similarity(words, &lease.words);
        let mut reasons = Vec::new();
        if !shared.is_empty() {
            reasons.push(obj([("type", "path".into()), ("overlap", shared.into())]));
        }
        if alike >= GOAL_THRESHOLD {
            reasons.push(obj([("type", "goal".into()), ("similarity", round2(alike).into())]));
        }
        if !reasons.is_empty() {
            let mut item = lease.public(now, true);
            item.remove("id");
            item.set("lease_id", lease.id.as_str());
            item.set("reasons", reasons);
            found.push(item);
        }
    }
    found
}

/// Claims of different owners that clash although both are active, which `--force` allows.
fn overlaps(active: &[&Lease]) -> Vec<Value> {
    let rivals = |i: usize, j: usize| active[i].owner != active[j].owner && active[i].key.same(&active[j].key);
    let (mut patterns, mut from) = (Vec::new(), Vec::new());
    for (i, lease) in active.iter().enumerate() {
        for (k, pattern) in lease.patterns.iter().enumerate() {
            patterns.push(pattern);
            from.push((i, k));
        }
    }
    let mut shared: HashMap<(usize, usize), Vec<Value>> = HashMap::new();
    let wanted = |x: usize, y: usize| from[x].0 != from[y].0 && rivals(from[x].0, from[y].0);
    for (x, y) in clashing_pairs(&patterns, wanted) {
        let ((i, a), (j, b)) = (from[x], from[y]);
        let pairs = shared.entry((i, j)).or_default();
        if pairs.len() < MOST_PAIRS {
            pairs.push(Value::Arr(vec![active[i].paths[a].as_str().into(), active[j].paths[b].as_str().into()]));
        }
    }
    // Numbers in place of words: with many claims every goal meets every other goal here.
    let mut numbers: HashMap<&str, u32> = HashMap::new();
    let words: Vec<Vec<u32>> = active
        .iter()
        .map(|lease| {
            let mut ids = Vec::with_capacity(lease.words.len());
            for word in &lease.words {
                let next = numbers.len() as u32;
                ids.push(*numbers.entry(word).or_insert(next));
            }
            ids.sort_unstable();
            ids
        })
        .collect();
    let mut found = Vec::new();
    for i in 0..active.len() {
        for j in i + 1..active.len() {
            let alike = similarity(&words[i], &words[j]);
            if alike < GOAL_THRESHOLD && (shared.is_empty() || !shared.contains_key(&(i, j))) || !rivals(i, j) {
                continue;
            }
            let (a, b) = (active[i], active[j]);
            let both = |x: &str, y: &str| Value::Arr(vec![x.into(), y.into()]);
            let mut entry = obj([
                ("lease_ids", both(&a.id, &b.id)),
                ("owners", both(&a.owner, &b.owner)),
                ("machines", both(&a.machine, &b.machine)),
                ("repo", a.repo.as_str().into()),
            ]);
            if let Some(pairs) = shared.remove(&(i, j)) {
                entry.set("paths", pairs);
            }
            if alike >= GOAL_THRESHOLD {
                entry.set("goal_similarity", round2(alike));
            }
            found.push(entry);
        }
    }
    found
}

/// Adds who answered and how far the answer reaches. A shared list drops the warning a local one carries.
pub fn with_scope(mut answer: Value, scope: Value) -> Value {
    let before = answer.get("warning").clone();
    let drop_local = scope.get("scope").str() == Some("shared_remote");
    let after = scope.get("warning").clone();
    if let Value::Obj(items) = scope {
        for (key, value) in items {
            answer.set(&key, value);
        }
    }
    let mut parts: Vec<String> = Vec::new();
    for text in [&before, &after] {
        if !text.truthy() {
            continue;
        }
        let mut text = text.text();
        if drop_local {
            text = text.replace(LOCAL_WARNING, "");
        }
        for piece in text.split("; ").map(|p| p.trim_matches([';', ' '])) {
            if !piece.is_empty() && !parts.iter().any(|p| p == piece) {
                parts.push(piece.to_string());
            }
        }
    }
    if parts.is_empty() {
        answer.remove("warning");
    } else {
        answer.set("warning", parts.join("; "));
    }
    answer
}
