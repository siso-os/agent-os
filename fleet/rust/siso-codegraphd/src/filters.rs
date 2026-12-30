//! What never enters the index: the same walls as `tools/codegraph/filters.py` (no secrets, no client data),
//! plus its noise list. A file that passes the path rules is still dropped when its text looks like it holds a credential.

use std::path::Path;
use std::sync::OnceLock;

use memchr::memmem;
use regex::Regex;

use crate::walls::walls;

pub const MAX_CODE_BYTES: u64 = 1536 * 1024;

pub const SKIP_DIRS: &[&str] = &[
    "node_modules",
    ".git",
    "_archive",
    "third_party",
    "third-party",
    "dist",
    "build",
    ".out",
    "out",
    ".next",
    ".turbo",
    ".cache",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "coverage",
    ".credentials",
    "credentials",
    ".secrets",
    "secrets",
    "personal",
    ".SystemDB",
    "vendor",
    ".svelte-kit",
    ".vercel",
    ".wrangler",
    "_reference",
    ".reference",
    ".parcel-cache",
    "target",
    ".gradle",
    "Pods",
    "DerivedData",
    ".idea",
    ".vscode",
    "bower_components",
    "clients",
    "client-data",
    "client_data",
    "customer-data",
    "customer_data",
    ".agents-cache",
    "transcripts",
    "__snapshots__",
    "snapshots",
    "__fixtures__",
    "fixtures",
    ".expo",
    ".output",
    ".nuxt",
    ".docusaurus",
    "storybook-static",
    ".repos",
    "generated",
    "__generated__",
    ".pnpm-store",
    "vendored",
    "vendor-dumps",
    "vendor_dumps",
    "21st-dev",
    "21st_dev",
    "astra-evidence",
    "astra_evidence",
    "fp-ref",
    "fp_ref",
];

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Lang {
    TypeScript,
    Tsx,
    JavaScript,
    Python,
    Rust,
    Shell,
}

impl Lang {
    pub fn as_str(self) -> &'static str {
        match self {
            Lang::TypeScript | Lang::Tsx => "ts",
            Lang::JavaScript => "js",
            Lang::Python => "py",
            Lang::Rust => "rs",
            Lang::Shell => "sh",
        }
    }

    pub fn from_path(relpath: &str) -> Option<Self> {
        let ext = Path::new(relpath).extension()?.to_str()?.to_ascii_lowercase();
        match ext.as_str() {
            "ts" | "mts" | "cts" => Some(Lang::TypeScript),
            "tsx" => Some(Lang::Tsx),
            "js" | "jsx" | "mjs" | "cjs" => Some(Lang::JavaScript),
            "py" | "pyi" => Some(Lang::Python),
            "rs" => Some(Lang::Rust),
            "sh" | "bash" | "zsh" => Some(Lang::Shell),
            _ => None,
        }
    }

    /// An extensionless script says its language on the `#!` line.
    pub fn from_shebang(head: &[u8]) -> Option<Self> {
        let line = head.strip_prefix(b"#!")?.split(|&b| b == b'\n').next()?;
        let has = |word: &[u8]| memmem::find(line, word).is_some();
        if has(b"python") {
            Some(Lang::Python)
        } else if has(b"node") || has(b"bun") || has(b"deno") {
            Some(Lang::JavaScript)
        } else if has(b"sh") {
            Some(Lang::Shell)
        } else {
            None
        }
    }
}

/// No extension and not a dotfile: may be a script, only its first line tells.
pub fn may_be_script(relpath: &str) -> bool {
    let base = relpath.rsplit('/').next().unwrap_or(relpath);
    !base.contains('.')
}

pub fn skip_dir(name: &str) -> bool {
    if name.starts_with(".env") {
        return true;
    }
    SKIP_DIRS.contains(&name) || walls().skips_dir(name)
}

fn skip_path_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            &[r"(?i)(^|/)(", &walls().also_paths(), r"live[-_]proofs?|private|\.?credentials|data/recordings?|recordings?[-_]offbox|21st[-_]dev|astra[-_]evidence|fp[-_]ref|library/banks/component[-_]b[^/]*)(/|$)"].concat(),
        )
        .expect("valid skip_path regex")
    })
}

fn skip_name_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            &[r"(?i)^(", &walls().also_names(), r"\.env(\..*)?|.*\.env|\.npmrc|\.netrc|\.pypirc|\.htpasswd|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|known_hosts|.*\.(pem|key|p12|pfx|jks|keystore|crt|cer|der|gpg|asc|kdbx)|.*secret.*|.*credential.*|.*password.*|.*\.(min|bundle|chunk)\.(js|mjs|cjs|css)|.*\.map|.*\.lock|pnpm-lock\.yaml|package-lock\.json|yarn\.lock|bun\.lockb|.*\.sqlite3?|.*\.db|.*\.duckdb|.*\.parquet|.*\.arrow|.*\.wasm|.*\.tar(\.gz|\.zst|\.bz2)?|.*\.tgz|.*\.zip|.*\.pyc|.*\.snap|.*\.tsbuildinfo|.*\.gen\.(ts|js)|.*generated\.(ts|tsx|js))$"].concat(),
        )
        .expect("valid skip_name regex")
    })
}

fn test_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(^|/)(tests?|__tests__|spec|specs|fixtures?|__fixtures__|__mocks__|e2e)(/|$)|(^|/)(test_[^/]*\.py|[^/]*_test\.py|[^/]*_test\.rs|[^/]*\.(test|spec)\.[a-z]+|conftest\.py)$",
        )
        .expect("valid test regex")
    })
}

fn secret_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bsk-ant-[A-Za-z0-9_\-]{20,}|\bsk-(proj-)?[A-Za-z0-9]{32,}|\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}|\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[A-Za-z0-9\-]{20,}|\bAIza[0-9A-Za-z_\-]{35}\b|\bglpat-[A-Za-z0-9_\-]{20,}",
        )
        .expect("valid secret regex")
    })
}

pub fn path_allowed(relpath: &str) -> bool {
    let parts: Vec<&str> = relpath.split('/').collect();
    if parts.is_empty() {
        return false;
    }
    for d in &parts[..parts.len() - 1] {
        if skip_dir(d) {
            return false;
        }
    }
    if skip_path_re().is_match(relpath) {
        return false;
    }
    if let Some(name) = parts.last() {
        if skip_name_re().is_match(name) {
            return false;
        }
    }
    true
}

pub fn is_test(relpath: &str) -> bool {
    test_re().is_match(relpath)
}

pub fn is_binary(data: &[u8]) -> bool {
    data.iter().take(8192).any(|&b| b == 0)
}

pub fn has_secret(data: &[u8]) -> bool {
    const HINTS: &[&[u8]] = &[
        b"PRIVATE KEY",
        b"sk-",
        b"ghp_",
        b"gho_",
        b"ghu_",
        b"ghs_",
        b"ghr_",
        b"github_pat_",
        b"AKIA",
        b"xox",
        b"AIza",
        b"glpat-",
    ];
    let has_hint = HINTS.iter().any(|h| memmem::find(data, h).is_some());
    if !has_hint {
        return false;
    }
    secret_re().is_match(&String::from_utf8_lossy(data))
}

/// macOS hands out names with their accents as separate marks; a wall is written with the letter as one.
fn composed(text: &str) -> String {
    const MARKS: &str = "\u{300}\u{301}\u{302}\u{303}\u{308}";
    const LETTERS: &str = "àáâãäèéêẽëìíîĩïòóôõöùúûũü";
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        let last = out.chars().next_back();
        let one = last.zip(MARKS.chars().position(|m| m == c)).and_then(|(letter, mark)| {
            let vowel = "aeiou".find(letter.to_ascii_lowercase())?;
            let one = LETTERS.chars().nth(vowel * MARKS.chars().count() + mark)?;
            Some(if letter.is_uppercase() { one.to_uppercase().next()? } else { one })
        });
        if one.is_some() {
            out.pop();
        }
        out.push(one.unwrap_or(c));
    }
    out
}

/// Whole checkouts that are never indexed, whoever asks: those behind the overlay's walls, by path or branch.
pub fn root_allowed(root: &Path) -> bool {
    let dot_git = root.join(".git");
    let git = std::fs::read_to_string(&dot_git).ok().and_then(|l| Some(root.join(l.strip_prefix("gitdir:")?.trim())));
    let head = std::fs::read_to_string(git.unwrap_or(dot_git).join("HEAD")).unwrap_or_default();
    let branch = head.trim().strip_prefix("ref: refs/heads/").unwrap_or("");
    walls().allow(&composed(&root.to_string_lossy()), branch)
}

#[cfg(test)]
mod tests {
    use super::composed;

    #[test]
    fn accents_as_separate_marks_become_one_letter() {
        assert_eq!(composed("/x/Bo\u{302}A/e\u{301}te\u{301}"), "/x/BôA/été");
        assert_eq!(composed("O\u{308}/x\u{301}/\u{301}"), "Ö/x\u{301}/\u{301}");
    }
}
