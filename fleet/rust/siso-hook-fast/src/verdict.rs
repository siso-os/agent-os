//! What a hook is known to say about one call.
use serde_json::{json, Value};

#[derive(Debug, Clone, PartialEq)]
pub enum Verdict {
    /// Proven: the JS hook prints nothing and changes nothing that has not been changed here.
    Silent,
    /// Proven: the JS hook prints this.
    Say(Value),
    /// Not proven, with why. The JS hook has to run.
    Unknown(&'static str),
}

pub fn deny(reason: String) -> Verdict {
    Verdict::Say(json!({ "hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason } }))
}
