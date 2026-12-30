# siso-lease-d

The lease coordinator of [`leases.py`](../../tools/control_plane/leases.py) and the command line of
[`siso-lease-plane`](../../bin/siso-lease-plane) as one Rust program. It has the same HTTP answers, commands, output, exit
codes and database file, so either program can stand in for the other. `leases.py` stays the specification:
[`tests/parity.py`](tests/parity.py) puts the same questions to both and fails on any difference.

Nothing runs it yet. `siso-lease-plane` still starts the Python code.

```
cargo build --release
target/release/siso-lease-d serve [--bind HOST[:PORT]] [--host 127.0.0.1|tailscale] [--port 18441] [--token-file FILE] [--db FILE]
target/release/siso-lease-d claim --owner me --repo acme/app --paths 'src/**,README.md' --goal "Add a login page"
target/release/siso-lease-d check --repo acme/app --paths src/a.py
target/release/siso-lease-d list --json
target/release/siso-lease-d release --owner me
```

`--help` lists every flag. Settings come from the same places: `--db`, `--url`, `SISO_LEASE_*`, `SISO_CONTROL_TOKEN`, and
`~/.config/siso-control/lease-client.json`. It needs no crates, and uses the SQLite library of the system (`libsqlite3`).

## Swapping it in, and back

1. Stop the Python server.
2. Start `siso-lease-d serve` with the same `--db`, `--host`, `--port` and `--token-file`.
3. To go back, stop it and start `siso-lease-plane serve` again.

There is nothing to convert, and the coordinator keeps its id, because that is in the file. `siso-lease-plane --db` may
write to the file while this server runs. Clients of either kind work with either server.

## Measured

Linux on aarch64, 10 processors, Python 3.14.10, 30 Dec 2026, load 25 to 50, from [`bench-receipt.json`](bench-receipt.json).
Each agent claims five paths, lists, checks and releases, ten times over, with a new connection for each request and 20
other leases on the list. Nine turns, the servers taking turns; each figure is the median of the turns.

| 50 agents | Python p50 / p95 | Rust p50 / p95 | Faster at p50 / p95 |
|---|---|---|---|
| claim | 79.7 / 187.9 ms | 2.85 / 40.2 ms | 28.0x / 4.7x |
| list | 230.3 / 551.1 ms | 0.59 / 3.9 ms | 388.9x / 141.5x |
| check | 196.1 / 394.6 ms | 0.33 / 3.4 ms | 596.0x / 117.1x |
| release | 95.3 / 214.2 ms | 3.02 / 41.8 ms | 31.5x / 5.1x |
| all four | 126.8 / 421.9 ms | 0.63 / 31.8 ms | 200.6x / 13.3x |
| requests per second | 289 | 7,620 | 26.4x |

| One command | Python p50 / p95 | Rust p50 / p95 | Faster at p50 / p95 | An empty program |
|---|---|---|---|---|
| `list --json` | 82.1 / 162.2 ms | 1.73 / 8.1 ms | 47.5x / 20.0x | 0.56 / 4.7 ms |
| `check` | 76.8 / 134.7 ms | 1.11 / 10.6 ms | 69.2x / 12.7x | 0.74 / 6.9 ms |

- **200 agents** (Rust only): 5,503 requests per second, 2.0 ms at p50 and 171.8 ms at p95, none of 72,000 failed.
- **Claims and releases wait for the disk.** The machine was busy with other work, and single turns went from 1,654 to
  24,954 requests per second. In separate runs with the file kept in memory, p95 was several times lower.
- **Memory.** This server takes more than the Python one: 64.5 MiB at most, after 200 agents, against 40.8 MiB after 50.

`cargo build --release && cargo build --release --example load && python3 bench.py --out bench-receipt.json` measures again.

## How it works

- The list is kept in memory, and every change is committed to SQLite before the answer goes out. `kill -9` loses no
  claim that was answered.
- Before each call it asks SQLite whether another process has changed the file, and reads it again if so.
- A list or a check does not wait for a claim that is being written; it answers with what was committed last.
- Emptying SQLite's write-ahead log waits for the disk, so a thread of its own does that and not a caller.

## Differences from Python

- **Leases beyond the year 9999** are refused with a 400. Python stores some of them and then fails on every list.
- **Requests Python hangs up on.** Some wrong types raise an error it does not catch, and the caller gets no answer. Here
  they get a JSON 400.
- **Malformed JSON values.** Half a surrogate pair, a body that is not UTF-8 or not an object, and nesting over 100 deep are a
  400. `NaN` as an id is a 400 that stores nothing; Python answers 400 as well and keeps a claim without an id. A
  fraction given as text, such as `"pr": 0.1234567890123456789`, may be stored with other last digits.
- **The client** does not support `https://` addresses or `http_proxy`.
- **`serve`** also takes `--bind` and its own `--db`.
- **Usage text** differs from that of `argparse`. The exit code is 2 for both.
- **HTTP details.** There is no `Date` header, an unknown method gets a JSON 501 and not an HTML page, and a request has ten
  seconds to arrive.

## Tests

`cargo test` runs the unit tests and `tests/parity.py`, which needs `python3` and takes about half a minute. The parity test
starts both servers on 127.0.0.1 with temporary databases and never reads your own settings. It compares some 75,000 answers:
48,180 pairs of paths and patterns, 2,800 requests, 440 commands, both programs writing to one file, 50 agents racing for one
path, 200 agents at once, and every claim held through three `kill -9`. Ids and times are compared by their form.
`python3 -B tests/parity.py target/release/siso-lease-d --seed N` tries other inputs.
