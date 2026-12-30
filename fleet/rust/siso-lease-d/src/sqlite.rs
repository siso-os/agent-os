//! The few SQLite calls the store needs, from the system's own library, found when a database is first opened.
//! The client talking to a server never loads it, and there is nothing to compile.
use crate::util::{bad, Error, Kind, Result};
use std::collections::HashMap;
use std::ffi::{c_char, c_int, c_void, CStr, CString};
use std::ptr::{null, null_mut};
use std::sync::OnceLock;

const LIBRARIES: [&CStr; 4] = [c"libsqlite3.so.0", c"libsqlite3.so", c"/usr/lib/libsqlite3.dylib", c"libsqlite3.dylib"];
const OPEN_READWRITE_CREATE_FULLMUTEX: c_int = 0x2 | 0x4 | 0x10000;
const RTLD_NOW: c_int = 2;
const ROW: c_int = 100;
const DONE: c_int = 101;

extern "C" {
    fn dlopen(name: *const c_char, flags: c_int) -> *mut c_void;
    fn dlsym(library: *mut c_void, name: *const c_char) -> *mut c_void;
}

macro_rules! api {
    ($($name:ident: fn($($arg:ty),*) -> $ret:ty;)*) => {
        #[allow(non_snake_case)]
        struct Api { $($name: unsafe extern "C" fn($($arg),*) -> $ret,)* }
        fn load() -> Option<Api> {
            // SAFETY: the library is never closed, and each type below is the one sqlite3.h declares for that name.
            unsafe {
                let library = LIBRARIES.iter().map(|n| dlopen(n.as_ptr(), RTLD_NOW)).find(|l| !l.is_null())?;
                Some(Api { $($name: {
                    let at = dlsym(library, concat!("sqlite3_", stringify!($name), "\0").as_ptr().cast());
                    if at.is_null() { return None }
                    std::mem::transmute::<*mut c_void, unsafe extern "C" fn($($arg),*) -> $ret>(at)
                },)* })
            }
        }
    };
}

api! {
    open_v2: fn(*const c_char, *mut *mut c_void, c_int, *const c_char) -> c_int;
    close_v2: fn(*mut c_void) -> c_int;
    busy_timeout: fn(*mut c_void, c_int) -> c_int;
    exec: fn(*mut c_void, *const c_char, *const c_void, *mut c_void, *mut *mut c_char) -> c_int;
    prepare_v2: fn(*mut c_void, *const c_char, c_int, *mut *mut c_void, *mut *const c_char) -> c_int;
    bind_text: fn(*mut c_void, c_int, *const c_char, c_int, *const c_void) -> c_int;
    bind_double: fn(*mut c_void, c_int, f64) -> c_int;
    bind_null: fn(*mut c_void, c_int) -> c_int;
    step: fn(*mut c_void) -> c_int;
    reset: fn(*mut c_void) -> c_int;
    finalize: fn(*mut c_void) -> c_int;
    column_text: fn(*mut c_void, c_int) -> *const u8;
    column_bytes: fn(*mut c_void, c_int) -> c_int;
    column_double: fn(*mut c_void, c_int) -> f64;
    column_int64: fn(*mut c_void, c_int) -> i64;
    last_insert_rowid: fn(*mut c_void) -> i64;
    get_autocommit: fn(*mut c_void) -> c_int;
}

static API: OnceLock<Option<Api>> = OnceLock::new();

fn api() -> Result<&'static Api> {
    API.get_or_init(load).as_ref().ok_or(Error {
        status: 503,
        message: "the system has no SQLite library (libsqlite3)".into(),
        kind: Kind::Lease,
    })
}

pub enum Arg<'a> {
    Text(&'a str),
    Maybe(Option<&'a str>),
    Real(f64),
}

pub struct Db {
    api: &'static Api,
    raw: *mut c_void,
    prepared: HashMap<&'static str, *mut c_void>,
}

// SAFETY: a connection may move between threads, and `&mut self` everywhere keeps it to one at a time.
unsafe impl Send for Db {}

/// One row of an answer, readable until the next step.
pub struct Row<'a> {
    api: &'a Api,
    statement: *mut c_void,
}

impl Row<'_> {
    pub fn text(&self, column: c_int) -> Option<String> {
        // SAFETY: the pointer is good until the next step, and `column_bytes` gives its length in UTF-8.
        unsafe {
            let at = (self.api.column_text)(self.statement, column);
            if at.is_null() {
                return None;
            }
            let len = (self.api.column_bytes)(self.statement, column) as usize;
            Some(String::from_utf8_lossy(std::slice::from_raw_parts(at, len)).into_owned())
        }
    }
    pub fn real(&self, column: c_int) -> f64 {
        // SAFETY: the statement is on a row.
        unsafe { (self.api.column_double)(self.statement, column) }
    }
    pub fn int(&self, column: c_int) -> i64 {
        // SAFETY: the statement is on a row.
        unsafe { (self.api.column_int64)(self.statement, column) }
    }
}

/// The class Python raises for a result code; "busy" gets its own answer on the wire.
fn error(code: c_int) -> Error {
    match code & 0xff {
        5 | 6 => Error { status: 503, message: "lease database busy; retry".into(), kind: Kind::Lease },
        11 | 26 => bad("DatabaseError"),
        19 => bad("IntegrityError"),
        _ => bad("OperationalError"),
    }
}

impl Db {
    pub fn open(path: &str, busy_ms: i32) -> Result<Db> {
        let api = api()?;
        let name = CString::new(path).map_err(|_| bad("ValueError"))?;
        let mut raw = null_mut();
        // SAFETY: `name` outlives the call. SQLite hands out a handle even when it fails, and Drop closes it.
        let code = unsafe { (api.open_v2)(name.as_ptr(), &mut raw, OPEN_READWRITE_CREATE_FULLMUTEX, null()) };
        let db = Db { api, raw, prepared: HashMap::new() };
        if code != 0 {
            return Err(error(code));
        }
        // SAFETY: the handle is open.
        unsafe { (api.busy_timeout)(db.raw, busy_ms) };
        Ok(db)
    }

    /// Runs statements that take no values and whose answers do not matter.
    pub fn exec(&mut self, sql: &CStr) -> Result<()> {
        // SAFETY: the handle is open and `sql` ends in a zero.
        match unsafe { (self.api.exec)(self.raw, sql.as_ptr(), null(), null_mut(), null_mut()) } {
            0 => Ok(()),
            code => Err(error(code)),
        }
    }

    /// Runs one statement, prepared the first time and kept, and calls `each` for every row.
    pub fn run(&mut self, sql: &'static str, args: &[Arg], mut each: impl FnMut(&Row) -> Result<()>) -> Result<()> {
        let statement = match self.prepared.get(sql) {
            Some(s) => *s,
            None => {
                let mut s = null_mut();
                // SAFETY: the length is given, so `sql` needs no zero at its end.
                let code = unsafe {
                    (self.api.prepare_v2)(self.raw, sql.as_ptr().cast(), sql.len() as c_int, &mut s, null_mut())
                };
                if code != 0 {
                    return Err(error(code));
                }
                self.prepared.insert(sql, s);
                s
            }
        };
        let mut result = Ok(());
        // SAFETY: the statement belongs to this connection. Texts are bound without a copy (null destructor): `args`
        // outlives this block, which ends in `reset`, and every later run binds all of its values again.
        unsafe {
            for (n, arg) in args.iter().enumerate() {
                let n = n as c_int + 1;
                let code = match arg {
                    Arg::Text(s) | Arg::Maybe(Some(s)) => {
                        (self.api.bind_text)(statement, n, s.as_ptr().cast(), s.len() as c_int, null())
                    }
                    Arg::Maybe(None) => (self.api.bind_null)(statement, n),
                    Arg::Real(x) => (self.api.bind_double)(statement, n, *x),
                };
                if code != 0 {
                    result = Err(error(code));
                }
            }
            while result.is_ok() {
                match (self.api.step)(statement) {
                    ROW => result = each(&Row { api: self.api, statement }),
                    DONE => break,
                    code => result = Err(error(code)),
                }
            }
            (self.api.reset)(statement);
        }
        result
    }

    pub fn one(&mut self, sql: &'static str, args: &[Arg]) -> Result<Option<String>> {
        let mut found = None;
        self.run(sql, args, |row| {
            found = row.text(0);
            Ok(())
        })?;
        Ok(found)
    }

    /// Changes whenever another connection, in any process, has changed the file.
    pub fn data_version(&mut self) -> Result<i64> {
        let mut version = 0;
        self.run("PRAGMA data_version", &[], |row| {
            version = row.int(0);
            Ok(())
        })?;
        Ok(version)
    }

    pub fn last_rowid(&self) -> i64 {
        // SAFETY: the handle is open.
        unsafe { (self.api.last_insert_rowid)(self.raw) }
    }

    pub fn in_transaction(&self) -> bool {
        // SAFETY: the handle is open.
        unsafe { (self.api.get_autocommit)(self.raw) == 0 }
    }
}

impl Drop for Db {
    fn drop(&mut self) {
        // SAFETY: nothing uses the statements or the handle after this; both calls accept null.
        unsafe {
            for statement in self.prepared.values() {
                (self.api.finalize)(*statement);
            }
            (self.api.close_v2)(self.raw);
        }
    }
}
