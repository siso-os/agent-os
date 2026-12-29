//! Which version of each JS hook the rules here were proven against. siso-seats wires a hook to this program only while the hook's
//! files are these. `python3 pin.py` writes rules.json again, after tests/parity.rs has passed on the new files.
pub const NAME: &str = "siso-hook-fast";
const TEXT: &str = include_str!("../rules.json");

/// FNV-1a of rules.json: names this set of rules on a wired command line.
pub fn id() -> String {
    let hash = TEXT.bytes().fold(0xcbf2_9ce4_8422_2325_u64, |h, b| (h ^ u64::from(b)).wrapping_mul(0x0100_0000_01b3));
    format!("{hash:016x}")
}

pub fn listed() -> String {
    format!("{{\"id\":\"{}\",\"hooks\":{}}}", id(), TEXT.trim())
}
