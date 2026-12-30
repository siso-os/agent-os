//! The names of this fleet's clients and the walls around them. They stand in the private overlay, in the file that
//! `tools/codegraph/filters.py` reads too, and are found the same way. A private checkout whose file is missing, broken or
//! incomplete stops the program: an index made without its walls would take in a client's files, and nobody would see it.

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use anyhow::{Context, Result};
use regex::Regex;
use serde_json::Value;

const FILE: &str = "factory/overlay/tools-codegraph.json";

/// Every field must be there. Those that only Python uses are left to Python.
#[derive(Default)]
struct File {
    frozen_re: String,
    skip_dirs: Vec<String>,
    skip_path_re: String,
    skip_name_re: String,
    skip_discover_re: String,
    aliases: BTreeMap<String, String>,
}

pub struct Walls {
    file: File,
    frozen: Option<Regex>,
    private_folder: Option<Regex>,
    /// Changes with the file, so that an index made with other walls is made again.
    pub stamp: String,
}

impl File {
    fn parse(bytes: &[u8]) -> Result<Self> {
        let all: Value = serde_json::from_slice(bytes)?;
        let text = |v: &Value| v.as_str().map(str::to_string);
        let word = |key: &str| text(&all[key]).with_context(|| format!("no usable {key}"));
        let dirs = all["skip_dirs"].as_array().and_then(|l| l.iter().map(text).collect());
        let aliases = all["aliases"].as_object().and_then(|m| m.iter().map(|(k, v)| Some((k.clone(), text(v)?))).collect());
        Ok(File {
            frozen_re: word("frozen_re")?,
            skip_dirs: dirs.context("no usable skip_dirs")?,
            skip_path_re: word("skip_path_re")?,
            skip_name_re: word("skip_name_re")?,
            skip_discover_re: word("skip_discover_re")?,
            aliases: aliases.context("no usable aliases")?,
        })
    }
}

/// Where the overlay is, as `overlay_root` in tools/control_plane/overlay.py says.
fn root() -> Option<PathBuf> {
    let home = PathBuf::from(std::env::var_os("HOME").unwrap_or_default());
    if let Ok(named) = std::env::var("SISO_OVERLAY") {
        let named = named.trim();
        if ["", "0", "off", "none", "false", "no", "disabled"].contains(&named.to_lowercase().as_str()) {
            return None;
        }
        return Some(named.strip_prefix("~/").map_or_else(|| PathBuf::from(named), |rest| home.join(rest)));
    }
    // The launchers say where the Python half is: that checkout comes first. Without one, the checkout this was built from.
    let python = std::env::var("SISO_CODEGRAPH_PYTHON").ok();
    let beside = python.as_deref().and_then(|p| Path::new(p).parent()?.parent()).map(Path::to_path_buf);
    let built = Path::new(env!("CARGO_MANIFEST_DIR")).ancestors().nth(2).map(Path::to_path_buf);
    let usual = [home.join(".config/siso/overlay"), home.join("Projects/siso-os")];
    beside.into_iter().chain(built).chain(usual).find(|dir| dir.join("factory").is_dir())
}

fn read(root: &Path) -> Result<Walls> {
    let path = root.join(FILE);
    let refused = || format!("refused: the client walls in {} cannot be used", path.display());
    let bytes = fs::read(&path).with_context(refused)?;
    let file = File::parse(&bytes).with_context(refused)?;
    let pattern = |p: &str| if p.is_empty() { Ok(None) } else { Regex::new(&format!("(?i){p}")).map(Some) };
    for part in [&file.skip_path_re, &file.skip_name_re] {
        pattern(part).with_context(refused)?;
    }
    Ok(Walls {
        frozen: pattern(&file.frozen_re).with_context(refused)?,
        private_folder: pattern(&file.skip_discover_re).with_context(refused)?,
        stamp: format!("-{:x}", xxhash_rust::xxh3::xxh3_64(&bytes)),
        file,
    })
}

/// Read once. `main` asks first and stops with the reason when they cannot be used.
pub fn load() -> Result<&'static Walls> {
    static WALLS: OnceLock<Result<Walls, String>> = OnceLock::new();
    let none = || Walls { file: File::default(), frozen: None, private_folder: None, stamp: String::new() };
    let walls = WALLS.get_or_init(|| root().map_or_else(|| Ok(none()), |dir| read(&dir).map_err(|e| format!("{e:#}"))));
    walls.as_ref().map_err(|e| anyhow::anyhow!("{e}"))
}

pub fn walls() -> &'static Walls {
    load().unwrap_or_else(|e| panic!("{e}"))
}

impl Walls {
    pub fn skips_dir(&self, name: &str) -> bool {
        self.file.skip_dirs.iter().any(|d| d == name)
    }

    /// The overlay's part of a pattern that goes on with others, each after a `|`.
    fn also(part: &str) -> String {
        if part.is_empty() {
            String::new()
        } else {
            format!("{part}|")
        }
    }

    pub fn also_paths(&self) -> String {
        Self::also(&self.file.skip_path_re)
    }

    pub fn also_names(&self) -> String {
        Self::also(&self.file.skip_name_re)
    }

    pub fn alias(&self, name: &str) -> Option<&str> {
        self.file.aliases.get(name).map(String::as_str)
    }

    /// May this checkout be read at all? Not when its path or branch is frozen, nor inside a client's private folder.
    pub fn allow(&self, path: &str, branch: &str) -> bool {
        let frozen = |text: &str| self.frozen.as_ref().is_some_and(|re| re.is_match(text));
        let private = |text: &str| self.private_folder.as_ref().is_some_and(|re| text.split('/').any(|part| re.is_match(part)));
        ![path, branch].into_iter().any(|text| frozen(text) || private(text))
    }
}
