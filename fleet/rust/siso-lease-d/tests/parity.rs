//! Asks `leases.py` and this program the same questions. `parity.py` does the work and prints what it compared.
#[test]
fn answers_like_leases_py() {
    let script = concat!(env!("CARGO_MANIFEST_DIR"), "/tests/parity.py");
    let done = std::process::Command::new("python3").args(["-B", script, env!("CARGO_BIN_EXE_siso-lease-d")]).status();
    assert!(done.expect("python3 runs").success());
}
