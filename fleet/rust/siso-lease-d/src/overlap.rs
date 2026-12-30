//! Which claims clash. The rules are those of `paths_overlap`, `same_repo` and `goal_similarity` in `leases.py`.
use crate::util::strip;

pub const GOAL_THRESHOLD: f64 = 0.45;
const HOSTS_REPO_NAMES: [&str; 3] = ["siso-os", "siso-omarchy", "siso-hosts"];
const HOSTS_STORED: (&str, &str) = ("example-org", "siso-hosts");
const STOP: [&str; 34] = [
    "the", "and", "for", "with", "that", "this", "from", "into", "onto", "are", "was", "were", "has", "have", "had",
    "add", "fix", "use", "new", "make", "update", "using", "via", "per", "our", "your", "its", "not", "but", "all",
    "any", "can", "will", "just",
];

/// `(org, name)` in lower case. The org is empty when the spelling does not say.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Repo {
    pub org: String,
    pub name: String,
}

impl Repo {
    pub fn new(repo: &str) -> Repo {
        let r = strip(repo).replace('\\', "/");
        let r = r.trim_end_matches('/');
        let r = r.strip_suffix(".git").unwrap_or(r);
        let lower = r.replace(':', "/").to_lowercase();
        let mut parts = lower.rsplit('/');
        let name = parts.next().unwrap_or("");
        let org = if r.starts_with(['/', '~', '.']) { "" } else { parts.next().unwrap_or("") };
        let (org, name) =
            if HOSTS_REPO_NAMES.contains(&name) && matches!(org, "" | "example-org") { HOSTS_STORED } else { (org, name) };
        Repo { org: org.into(), name: name.into() }
    }

    /// Agents write one repo as "acme-app", "ACME/acme-app" or its URL. All of them must clash.
    pub fn same(&self, other: &Repo) -> bool {
        !self.name.is_empty()
            && self.name == other.name
            && (self.org.is_empty() || other.org.is_empty() || self.org == other.org)
    }
}

/// The one spelling that is stored.
pub fn norm_repo(repo: &str) -> String {
    let key = Repo::new(repo);
    match (key.org.as_str(), key.name.as_str()) {
        (_, "") => strip(repo).to_string(),
        ("", name) => name.to_string(),
        (org, name) => format!("{org}/{name}"),
    }
}

/// `posixpath.normpath` over a path with one kind of slash and no doubled ones. An empty path stays empty.
pub fn norm_path(path: &str) -> String {
    let p = strip(path).replace('\\', "/");
    if p.is_empty() {
        return p;
    }
    let absolute = p.starts_with('/');
    let mut parts: Vec<&str> = Vec::new();
    for part in p.split('/') {
        match part {
            "" | "." => {}
            ".." if parts.last().is_some_and(|last| *last != "..") => {
                parts.pop();
            }
            ".." if absolute => {}
            _ => parts.push(part),
        }
    }
    let joined = parts.join("/");
    match (absolute, joined.is_empty()) {
        (true, _) => format!("/{joined}"),
        (false, true) => ".".into(),
        (false, false) => joined,
    }
}

/// Every `[set]` becomes `*`: it may be a folder's own name or a set of letters.
/// Follows the regular expression `\[!?\]?[^\]]*\]`, where a `]` right after the opening belongs to the set if another ends it.
fn open_sets(p: &str) -> String {
    let mut out = String::with_capacity(p.len());
    let mut rest = p;
    while let Some(open) = rest.find('[') {
        out.push_str(&rest[..open]);
        let inner = &rest[open + 1..];
        let inner = inner.strip_prefix('!').unwrap_or(inner);
        let end = match inner.strip_prefix(']') {
            Some(more) => Some(more.find(']').map_or(1, |n| n + 2)),
            None => inner.find(']').map(|n| n + 1),
        };
        match end {
            Some(end) => {
                out.push('*');
                rest = &inner[end..];
            }
            None => {
                out.push('[');
                rest = &rest[open + 1..];
            }
        }
    }
    out + rest
}

/// One claimed path, made ready to compare: only `*` (anything, `/` too) and `?` (one character) are special.
#[derive(Clone, Debug)]
pub struct Pattern {
    text: String,
    /// Length of the text before the first wildcard. Every path the claim covers starts with it.
    fixed: usize,
}

impl Pattern {
    pub fn new(path: &str) -> Pattern {
        let p = norm_path(path);
        let text = if p.is_empty() || p == "." { "*".into() } else { open_sets(&p).to_lowercase() };
        let fixed = text.find(['*', '?']).unwrap_or(text.len());
        Pattern { text, fixed }
    }

    pub fn start(&self) -> &str {
        &self.text[..self.fixed]
    }

    pub fn absolute(&self) -> bool {
        self.text.starts_with('/')
    }

    /// Is there a path that both cover? A claim covers what it matches and everything under that.
    pub fn clashes(&self, other: &Pattern) -> bool {
        let (a, b) = (&self.text, &other.text);
        match (self.absolute(), other.absolute()) {
            // Nobody says where the repo is: a full path may end in the short one, or hold the repo.
            (true, false) => return search(a, &format!("*/{b}")),
            (false, true) => return search(&format!("*/{a}"), b),
            _ => {}
        }
        let (pa, pb) = (self.start(), other.start());
        if !(pa.starts_with(pb) || pb.starts_with(pa)) {
            return false;
        }
        if self.fixed == a.len() && other.fixed == b.len() {
            let holds = |dir: &str, p: &str| p.strip_prefix(dir).is_some_and(|rest| rest.starts_with('/'));
            return a == b || holds(a, b) || holds(b, a);
        }
        search(a, b)
    }
}

fn search(a: &str, b: &str) -> bool {
    let plain = |s: &str| s.chars().collect::<Vec<_>>();
    let under = |s: &str| s.chars().chain(['/', '*']).collect::<Vec<_>>();
    let (pa, pb) = (plain(a), plain(b));
    some_path_fits_both(&pa, &pb) || some_path_fits_both(&under(a), &pb) || some_path_fits_both(&pa, &under(b))
}

/// Walks both patterns side by side. `here[j]` says that some text is matched by the first `i` characters of `p` and the
/// first `j` of `q`. Work is at most the product of the two lengths.
fn some_path_fits_both(p: &[char], q: &[char]) -> bool {
    let mut here = vec![false; q.len() + 1];
    let mut next = here.clone();
    here[0] = true;
    for i in 0..=p.len() {
        let a = p.get(i);
        let mut alive = false;
        for j in 0..=q.len() {
            if !here[j] {
                continue;
            }
            match (a, q.get(j)) {
                (None, None) => return true,
                (Some('*'), b) => {
                    next[j] = true;
                    alive = true;
                    if b.is_some() {
                        here[j + 1] = true;
                    }
                }
                (a, Some('*')) => {
                    here[j + 1] = true;
                    if a.is_some() {
                        next[j] = true;
                        alive = true;
                    }
                }
                (Some(a), Some(b)) if a == b || *a == '?' || *b == '?' => {
                    next[j + 1] = true;
                    alive = true;
                }
                _ => {}
            }
        }
        if !alive {
            return false;
        }
        std::mem::swap(&mut here, &mut next);
        next.fill(false);
    }
    false
}

pub fn paths_overlap(a: &str, b: &str) -> bool {
    Pattern::new(a).clashes(&Pattern::new(b))
}

/// All clashing pairs `(i, j)` with `i < j`. Sorted by their fixed starts, the patterns that can clash with one stand right
/// behind it; only a full path and a short one are compared whatever they start with.
pub fn clashing_pairs(patterns: &[&Pattern], mut wanted: impl FnMut(usize, usize) -> bool) -> Vec<(usize, usize)> {
    let mut order: Vec<usize> = (0..patterns.len()).collect();
    order.sort_unstable_by_key(|n| patterns[*n].start());
    let mut found = Vec::new();
    let mut compare = |x: usize, y: usize| {
        let (i, j) = (x.min(y), x.max(y));
        if wanted(i, j) && patterns[i].clashes(patterns[j]) {
            found.push((i, j));
        }
    };
    for (n, &x) in order.iter().enumerate() {
        for &y in order[n + 1..].iter().take_while(|y| patterns[**y].start().starts_with(patterns[x].start())) {
            if patterns[x].absolute() == patterns[y].absolute() {
                compare(x, y);
            }
        }
    }
    let (full, short): (Vec<usize>, Vec<usize>) = order.iter().partition(|n| patterns[**n].absolute());
    for &x in &full {
        for &y in &short {
            compare(x, y);
        }
    }
    found.sort_unstable();
    found
}

/// The words of a goal that carry meaning, sorted.
pub fn goal_words(goal: &str) -> Vec<String> {
    let lower = goal.to_lowercase();
    let mut words: Vec<String> = lower
        .split(|c: char| !c.is_ascii_lowercase() && !c.is_ascii_digit())
        .filter(|w| w.len() >= 3 && !STOP.contains(w))
        .map(str::to_string)
        .collect();
    words.sort_unstable();
    words.dedup();
    words
}

/// Shared words over all words, for two sorted lists.
pub fn similarity<T: Ord>(a: &[T], b: &[T]) -> f64 {
    let (mut i, mut j, mut both) = (0, 0, 0);
    while i < a.len() && j < b.len() {
        match a[i].cmp(&b[j]) {
            std::cmp::Ordering::Less => i += 1,
            std::cmp::Ordering::Greater => j += 1,
            std::cmp::Ordering::Equal => {
                both += 1;
                i += 1;
                j += 1;
            }
        }
    }
    if both == 0 { 0.0 } else { both as f64 / (a.len() + b.len() - both) as f64 }
}

/// `round(x, 2)`
pub fn round2(x: f64) -> f64 {
    format!("{x:.2}").parse().unwrap_or(x)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn table() {
        for (a, b, want) in [
            ("src/a.py", "src/a.py", true),
            ("src/a.py", "src/a.pyi", false),
            ("src", "src/deep/x.py", true),
            ("src", "srcs", false),
            ("src/**", "src/a/b.py", true),
            ("src/*.py", "src/a.rs", true), // a folder may be called a.rs
            ("src/a?.py", "src/ab.rs", false),
            ("src/*", "lib/*", false),
            ("SRC/A.py", "src/a.PY", true),
            ("app/[id]/page.tsx", "app/42/page.tsx", true),
            ("a?c", "abc", true),
            ("a?c", "abbc", false),
            ("/work/app/src/a.py", "src/a.py", true),
            ("/work/app", "src/a.py", true),
            (".", "anything", true),
            ("./src/../lib", "lib/x", true),
            ("../x", "x", false),
        ] {
            assert_eq!(paths_overlap(a, b), want, "{a} {b}");
            assert_eq!(paths_overlap(b, a), want, "{b} {a}");
        }
    }

    #[test]
    fn sets_follow_the_regular_expression() {
        for (p, want) in [("a[id]b", "a*b"), ("[]", "*"), ("[]x]y", "*y"), ("[]x", "*x"), ("[!]", "*"), ("[!]x]", "*"),
                          ("[x", "[x"), ("[[a]]", "*]"), ("[!", "[!"), ("[a/b]c[d]", "*c*")] {
            assert_eq!(open_sets(p), want, "{p}");
        }
    }

    #[test]
    fn the_sorted_sweep_finds_what_every_pair_finds() {
        let parts = ["src", "lib", "a", "A", "*", "**", "x*", "?", "[id]", "f.py", "*.py", "sr?"];
        let mut seed = 7u64;
        let mut roll = |n: usize| {
            seed = seed.wrapping_mul(6_364_136_223_846_793_005).wrapping_add(1_442_695_040_888_963_407);
            (seed >> 33) as usize % n
        };
        for _ in 0..200 {
            let patterns: Vec<Pattern> = (0..20)
                .map(|_| {
                    let lead = if roll(4) == 0 { "/" } else { "" };
                    let n = 1 + roll(4);
                    Pattern::new(&(lead.to_string() + &(0..n).map(|_| parts[roll(parts.len())]).collect::<Vec<_>>().join("/")))
                })
                .collect();
            let refs: Vec<&Pattern> = patterns.iter().collect();
            let mut want = Vec::new();
            for i in 0..20 {
                want.extend((i + 1..20).filter(|j| refs[i].clashes(refs[*j])).map(|j| (i, j)));
            }
            assert_eq!(clashing_pairs(&refs, |_, _| true), want);
        }
    }
}
