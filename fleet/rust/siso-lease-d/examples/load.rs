//! Many agents at once: `load URL AGENTS ROUNDS [--fill N]` prints one line of JSON.
//!
//! Every agent claims five paths, lists, checks and releases, ROUNDS times, with a new connection for each request as the
//! Python client does. `--fill` first claims N leases that stay for the length of the run, so that a list has something in it.
use siso_lease_d::client::Remote;
use siso_lease_d::json::{obj, Value};
use std::sync::{Arc, Barrier};
use std::time::{Duration, Instant};

const OPS: [&str; 4] = ["claim", "list", "check", "release"];

fn text(items: Vec<String>) -> Value {
    Value::Arr(items.into_iter().map(Value::from).collect())
}

fn claim(owner: &str, place: String) -> Value {
    let paths = (0..5).map(|n| format!("{place}/part{n}/**")).collect();
    obj([("owner", owner.into()), ("machine", "bench".into()), ("repo", "acme/bench".into()), ("paths", text(paths)), ("goal", "".into())])
}

/// Nearest rank, in milliseconds.
fn rank(sorted: &[f64], share: f64) -> Value {
    let at = ((share * sorted.len() as f64).ceil() as usize).max(1) - 1;
    ((sorted[at] * 1000.0).round() / 1000.0).into()
}

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let number = |n: usize| args[n].parse::<usize>().expect("a number");
    let (url, agents, rounds) = (args[0].clone(), number(1), number(2));
    let fill = if args.get(3).is_some_and(|a| a == "--fill") { number(4) } else { 0 };
    let remote = Arc::new(Remote::new(&url, None, None, Duration::from_secs(60)).expect("an http URL"));
    let standing = |k: usize| format!("standing{k}");
    for k in 0..fill {
        remote.ask("POST", "/claim", Some(&claim(&standing(k), format!("standing/{k}")))).expect("an answer");
    }
    let gate = Arc::new(Barrier::new(agents + 1));
    let crew: Vec<_> = (0..agents)
        .map(|k| {
            let (remote, gate) = (remote.clone(), gate.clone());
            std::thread::spawn(move || {
                let me = format!("agent{k}");
                let mut took: [Vec<f64>; 4] = Default::default();
                let mut failed = 0;
                gate.wait();
                for round in 0..rounds {
                    let inside = text(vec![format!("a{k}/r{round}/part1/x")]);
                    let check = obj([("repo", "acme/bench".into()), ("paths", inside), ("owner", me.as_str().into())]);
                    let release = obj([("owner", me.as_str().into())]);
                    let asked = [
                        ("POST", "/claim", Some(claim(&me, format!("a{k}/r{round}")))),
                        ("GET", "/leases", None),
                        ("POST", "/check", Some(check)),
                        ("POST", "/release", Some(release)),
                    ];
                    for (n, (method, path, body)) in asked.iter().enumerate() {
                        let begin = Instant::now();
                        let answer = remote.ask(method, path, body.as_ref());
                        took[n].push(begin.elapsed().as_secs_f64() * 1000.0);
                        failed += usize::from(!matches!(answer, Ok((200, _))));
                    }
                }
                (took, failed)
            })
        })
        .collect();
    gate.wait();
    let begin = Instant::now();
    let done: Vec<_> = crew.into_iter().map(|c| c.join().expect("an agent finishes")).collect();
    let seconds = begin.elapsed().as_secs_f64();
    for k in 0..fill {
        let _ = remote.ask("POST", "/release", Some(&obj([("owner", standing(k).into())])));
    }
    let failed: usize = done.iter().map(|(_, failed)| failed).sum();
    let requests = agents * rounds * OPS.len();
    let mut out = obj([
        ("requests", requests.into()),
        ("failed", failed.into()),
        ("per_second", (requests as f64 / seconds).round().into()),
    ]);
    let mut all = Vec::new();
    for (n, op) in OPS.iter().enumerate() {
        let mut ms: Vec<f64> = done.iter().flat_map(|(took, _)| took[n].iter().copied()).collect();
        all.extend_from_slice(&ms);
        ms.sort_by(f64::total_cmp);
        out.set(op, obj([("p50", rank(&ms, 0.5)), ("p95", rank(&ms, 0.95))]));
    }
    all.sort_by(f64::total_cmp);
    out.set("all", obj([("p50", rank(&all, 0.5)), ("p95", rank(&all, 0.95))]));
    println!("{}", out.dump());
}
