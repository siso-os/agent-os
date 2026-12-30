//! `siso-lease-d`: the lease plane of `fleet/tools/control_plane/leases.py` as one program.
//!
//! `leases.py` stays the specification. `tests/parity.py` asks both programs the same questions and fails on any
//! difference, so a rule changed there has to be changed here in the same pull request.
pub mod cli;
pub mod client;
pub mod json;
pub mod overlap;
pub mod server;
pub mod sqlite;
pub mod store;
pub mod util;
