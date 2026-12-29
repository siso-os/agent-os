//! The lines siso-seats and siso-hooks write, run with this build: see wiring.py.
use std::process::Command;

#[test]
fn seats_run_what_is_wired() {
    let script = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/wiring.py");
    let out = Command::new("python3").args(["-B", script, env!("CARGO_BIN_EXE_siso-hook-fast")]).output().unwrap();
    assert!(out.status.success(), "{}", String::from_utf8_lossy(&out.stderr));
}
