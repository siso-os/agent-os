//! hooks/session-guard.mjs and context-guard.mjs, for as long as they have nothing to say. The count of the transcript's lines is
//! kept in the same file, so either program can take the next call.
use crate::{env, home, verdict::Verdict, write_private};
use serde_json::Value;
use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::os::unix::fs::MetadataExt;
use std::path::Path;
use Verdict::{Silent, Unknown};

const WARN_TOKENS: f64 = 280_000.0;
const MAX_ITEMS: u64 = 2000;
const STEP: u64 = 65_536;

pub fn context(payload: &Value) -> Verdict {
    let Some(path) = payload["transcript_path"].as_str() else { return Silent };
    let limit = match env("SISO_CONTEXT_WARN_BYTES").filter(|v| !v.is_empty()).map(|v| v.parse::<u64>()) {
        None => 4_000_000,
        Some(Ok(n)) if n > 0 => n,
        Some(_) => return Unknown("context-guard: an odd threshold"),
    };
    match std::fs::metadata(path) {
        Ok(m) if m.len() >= limit => Unknown("context-guard: a long transcript"),
        _ => Silent,
    }
}

pub fn session(payload: &Value) -> Verdict {
    if env("SISO_SESSION_GUARD").as_deref() == Some("0") {
        return Silent;
    }
    if ["SISO_SESSION_MAX_TOKENS", "SISO_SESSION_HARD_TOKENS", "SISO_SESSION_MAX_ITEMS"].iter().any(|k| env(k).is_some())
        || ["thread_items", "item_count", "turn_items"].iter().any(|k| payload.get(k).is_some()) {
        return Unknown("session-guard: its own ceilings or counts");
    }
    let text = |k: &str| match payload.get(k) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(s.as_str()).filter(|s| !s.is_empty())),
        Some(_) => Err(()),
    };
    let (Ok(session), Ok(agent), Ok(transcript)) = (text("session_id"), text("agent_id"), text("transcript_path")) else { return Unknown("session-guard: an odd payload") };
    let (Some(session), None, Some(transcript)) = (session, agent, transcript) else { return Silent };
    let Some(root) = state_root() else { return Unknown("session-guard: no home") };
    match under(Path::new(transcript), &root.join("session-guard"), &safe_id(session)) {
        Ok(()) => Silent,
        Err(why) => Unknown(why),
    }
}

pub fn state_root() -> Option<std::path::PathBuf> {
    env("SISO_STATE_HOME").filter(|v| !v.is_empty()).map(Into::into).or_else(|| Some(home()?.join(".siso")))
}

pub fn safe_id(id: &str) -> String {
    id.encode_utf16().map(|u| char::from_u32(u.into()).filter(|c| c.is_ascii_alphanumeric() || "._-".contains(*c)).unwrap_or('_')).take(120).collect()
}

/// Ok when the chat is under every ceiling and was so at the last call; then the count has moved on. Err writes nothing.
fn under(transcript: &Path, folder: &Path, id: &str) -> Result<(), &'static str> {
    if tokens(transcript)? >= WARN_TOKENS {
        return Err("session-guard: over the token ceiling");
    }
    if let Some(prev) = std::fs::read(folder.join(format!("{id}.json"))).ok().and_then(|t| serde_json::from_slice::<Value>(&t).ok()) {
        if prev["level"] != 0 || prev["itemBreached"] != false {
            return Err("session-guard: it spoke before");
        }
    }
    let Ok(meta) = std::fs::metadata(transcript) else { return Ok(()) };
    let (size, ino) = (meta.len(), meta.ino());
    if size == 0 {
        return Ok(());
    }
    if ino >= 1 << 53 {
        return Err("session-guard: a file number JS rounds");
    }
    let file = folder.join(format!("{id}.items.json"));
    let kept = std::fs::read(&file).ok().and_then(|t| serde_json::from_slice::<Value>(&t).ok()).and_then(|k| {
        let n = |key: &str| k[key].as_u64();
        (n("ino") == Some(ino) && n("offset")? <= size).then_some((n("offset")?, n("count")?, k["open"].as_bool()?))
    });
    let (mut offset, mut count, mut open) = kept.unwrap_or((0, 0, false));
    let mut chunk = Vec::new();
    if size > offset {
        let read = File::open(transcript).and_then(|mut f| { f.seek(SeekFrom::Start(offset))?; f.take(STEP.min(size - offset)).read_to_end(&mut chunk) });
        if read.is_err() {
            return Ok(());
        }
    }
    for b in &chunk {
        match b {
            b'\n' => { count += u64::from(open); open = false; }
            b'\r' | b' ' | b'\t' => {}
            _ => open = true,
        }
    }
    if count + u64::from(open) > MAX_ITEMS {
        return Err("session-guard: over the item ceiling");
    }
    if !chunk.is_empty() {
        offset += chunk.len() as u64;
        write_private(&file, &format!("{{\n  \"ino\": {ino},\n  \"offset\": {offset},\n  \"count\": {count},\n  \"open\": {open}\n}}\n"));
    }
    Ok(())
}

/// The tokens of the newest assistant turn, read from the end: 64 KB, then up to 1 MB. No turn in that much is not an answer.
fn tokens(transcript: &Path) -> Result<f64, &'static str> {
    let Ok(mut file) = File::open(transcript) else { return Ok(0.0) };
    let size = file.metadata().map_or(0, |m| m.len());
    for window in [STEP, 16 * STEP] {
        let len = size.min(window);
        let mut tail = Vec::with_capacity(len as usize);
        if file.seek(SeekFrom::Start(size - len)).is_err() || (&mut file).take(len).read_to_end(&mut tail).is_err() {
            return Err("session-guard: a transcript it could not read");
        }
        let mut lines: Vec<&[u8]> = tail.split(|b| *b == b'\n').collect();
        if size > len {
            lines.remove(0);
        }
        for line in lines.iter().rev().filter(|l| contains(l, b"\"usage\"")) {
            let Ok(turn) = serde_json::from_slice::<Value>(line) else {
                if std::str::from_utf8(line).is_err() || line.ends_with(b"}") {
                    return Err("session-guard: a line it could not read");
                }
                continue;
            };
            let message = &turn["message"];
            if turn["type"] != "assistant" || turn["isSidechain"] == true || !message["usage"].is_object() || message["model"] == "<synthetic>" {
                continue;
            }
            let mut used = 0.0;
            for key in ["input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"] {
                match &message["usage"][key] {
                    Value::Null => {}
                    Value::Number(n) => used += n.as_f64().unwrap_or(f64::INFINITY),
                    _ => return Err("session-guard: tokens that are no number"),
                }
            }
            if used > 0.0 {
                return Ok(used);
            }
        }
        if size <= window {
            return Ok(0.0);
        }
    }
    Err("session-guard: no turn near the end")
}

fn contains(text: &[u8], part: &[u8]) -> bool {
    text.windows(part.len()).any(|w| w == part)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn counts_and_stops_at_the_ceilings() {
        let dir = std::env::temp_dir().join(format!("siso-hook-fast-session-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let log = dir.join("t.jsonl");
        let turn = |n: u32| format!("{{\"type\":\"assistant\",\"message\":{{\"usage\":{{\"input_tokens\":{n}}}}}}}\n");
        std::fs::write(&log, turn(5).repeat(3)).unwrap();
        assert_eq!(under(&log, &dir, "a"), Ok(()));
        assert!(std::fs::read_to_string(dir.join("a.items.json")).unwrap().contains("\"count\": 3"));
        std::fs::write(&log, turn(280_000)).unwrap();
        assert!(under(&log, &dir, "b").is_err() && !dir.join("b.items.json").exists());
        std::fs::write(&log, "{}\n".repeat(2001)).unwrap();
        assert!(under(&log, &dir, "c").is_err());
        std::fs::remove_dir_all(&dir).unwrap();
    }
}
