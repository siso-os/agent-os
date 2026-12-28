#!/usr/bin/env python3
"""Trunk-direct Git blob -> SQLite FTS5 indexer and search engine.

Reads committed tree blobs directly from a Git ref (`origin/main` or `HEAD`)
via `git ls-tree -r -l` and a single `git cat-file --batch` call so dirty
working-tree edits never contaminate trunk search results. Reuses the SQLite
index whenever the resolved commit SHA and index settings are unchanged.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any

SCHEMA = "agent-os.trunk-fts/1"
DEFAULT_MAX_BYTES = 250_000
DEFAULT_EXTENSIONS: frozenset[str] = frozenset({
    ".md", ".txt", ".rst", ".json", ".jsonl", ".toml", ".yml", ".yaml",
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".sh", ".sql",
    ".rs", ".go", ".c", ".h", ".css", ".html",
})
SKIP_DIRS: frozenset[str] = frozenset({
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", "target",
})
CODE_EXTS: frozenset[str] = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".sh", ".rs", ".go", ".c", ".h", ".sql",
})
CONFIG_EXTS: frozenset[str] = frozenset({".json", ".jsonl", ".toml", ".yml", ".yaml"})


def _git_env() -> dict[str, str]:
    return {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "TZ": "UTC",
    }


def _run_git(repo: Path, args: list[str], *, stdin_bytes: bytes | None = None, timeout: float = 15.0) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", "-C", str(repo), *args],
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=_git_env(),
        timeout=timeout,
    )


def resolve_ref(repo: Path, ref: str | None = None) -> tuple[str, str]:
    """Resolve a git ref to `(ref_label, commit_sha)`.

    When `ref` is omitted, prefers `refs/remotes/origin/main` so a local branch
    cannot spoof remote trunk, falling back to `HEAD`.
    """
    candidates: list[tuple[str, str]]
    if ref is None:
        candidates = [
            ("origin/main", "refs/remotes/origin/main^{commit}"),
            ("HEAD", "HEAD^{commit}"),
        ]
    elif ref == "origin/main":
        candidates = [
            ("origin/main", "refs/remotes/origin/main^{commit}"),
            ("origin/main", "origin/main^{commit}"),
        ]
    else:
        candidates = [(ref, f"{ref}^{{commit}}")]

    for label, rev in candidates:
        proc = _run_git(repo, ["rev-parse", "--verify", "--quiet", rev], timeout=5.0)
        if proc.returncode == 0:
            sha = proc.stdout.decode("utf-8", errors="replace").strip()
            if sha:
                return label, sha
    target = ref or "origin/main or HEAD"
    raise ValueError(f"cannot resolve git ref {target!r} in {repo}")


def list_tree_blobs(
    repo: Path,
    commit_sha: str,
    *,
    extensions: frozenset[str] = DEFAULT_EXTENSIONS,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> list[tuple[str, str, int]]:
    """Return `[(rel_path, blob_oid, size), ...]` for indexable blobs at `commit_sha`."""
    proc = _run_git(repo, ["ls-tree", "-r", "-l", commit_sha], timeout=15.0)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-tree failed for {commit_sha}: {err}")

    entries: list[tuple[str, str, int]] = []
    for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        meta, sep, rel = line.partition("\t")
        if not sep or not rel:
            continue
        parts = meta.split()
        if len(parts) < 4 or parts[1] != "blob" or not parts[3].isdigit():
            continue
        oid, size = parts[2], int(parts[3])
        if size <= 0 or size > max_bytes:
            continue
        path_parts = Path(rel).parts
        if any(part in SKIP_DIRS for part in path_parts):
            continue
        if Path(rel).suffix.lower() not in extensions:
            continue
        entries.append((rel, oid, size))
    entries.sort(key=lambda item: item[0])
    return entries


def read_blobs_batch(repo: Path, blob_specs: list[tuple[str, str]]) -> dict[str, str]:
    """Read many git blobs in a single `git cat-file --batch` invocation."""
    if not blob_specs:
        return {}
    stdin_bytes = "".join(f"{oid}\n" for _, oid in blob_specs).encode("ascii")
    proc = _run_git(repo, ["cat-file", "--batch"], stdin_bytes=stdin_bytes, timeout=30.0)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git cat-file --batch failed: {err}")

    buf = proc.stdout
    pos = 0
    total = len(buf)
    out: dict[str, str] = {}
    for rel, _oid in blob_specs:
        nl = buf.find(b"\n", pos)
        if nl < 0:
            break
        header = buf[pos:nl].decode("utf-8", errors="replace")
        pos = nl + 1
        tokens = header.split()
        if len(tokens) < 3 or tokens[1] != "blob" or not tokens[2].isdigit():
            continue
        size = int(tokens[2])
        if pos + size > total:
            break
        raw = buf[pos : pos + size]
        pos += size + 1  # consume trailing LF emitted by git cat-file --batch
        if b"\x00" in raw:
            continue  # skip binary content
        out[rel] = raw.decode("utf-8", errors="replace")
    return out


def _classify_kind(rel: str) -> str:
    suf = Path(rel).suffix.lower()
    if suf in CODE_EXTS:
        return "code"
    if suf in CONFIG_EXTS:
        return "config"
    return "docs"


def _chunk_document(rel: str, text: str) -> list[tuple[str, str, str, str, str]]:
    """Split a file into FTS rows: `(doc_id, kind, path, title, body)`."""
    clean = text.strip()
    if not clean:
        return []
    kind = _classify_kind(rel)
    suf = Path(rel).suffix.lower()
    if suf == ".md":
        sections = re.split(r"(?m)^(?=#{1,3} )", clean)
        if len(sections) > 1:
            rows: list[tuple[str, str, str, str, str]] = []
            for idx, sec in enumerate(sections):
                sec = sec.strip()
                if not sec:
                    continue
                heading = sec.splitlines()[0].lstrip("# ").strip() or Path(rel).name
                rows.append((f"{rel}#s{idx}", kind, rel, heading[:240], sec[:32_000]))
            if rows:
                return rows
    first_line = next((ln.strip() for ln in clean.splitlines() if ln.strip()), Path(rel).name)
    title = Path(rel).name if suf != ".md" else first_line.lstrip("# ").strip() or Path(rel).name
    return [(rel, kind, rel, title[:240], clean[:32_000])]


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(
            doc_id,
            kind,
            path,
            title,
            body,
            tokenize='porter unicode61'
        );
        """
    )


def _read_meta(db_path: Path) -> dict[str, str] | None:
    if not db_path.is_file():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        return dict(conn.execute("SELECT k, v FROM meta").fetchall())
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()


def _config_sig(extensions: frozenset[str], max_bytes: int) -> str:
    return f"{max_bytes}:{','.join(sorted(extensions))}"


def ensure_index(
    repo: Path,
    db_path: Path,
    *,
    ref: str | None = None,
    force: bool = False,
    extensions: frozenset[str] = DEFAULT_EXTENSIONS,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Ensure `db_path` holds a fresh FTS5 index for `repo` at `ref`.

    Reuses the cached SQLite index with zero blob reads whenever the resolved
    commit SHA, repo path, and indexing configuration match.
    """
    t0 = time.monotonic()
    repo_res = Path(repo).resolve()
    db_res = Path(db_path).resolve()
    ref_label, commit_sha = resolve_ref(repo_res, ref)
    cfg = _config_sig(extensions, max_bytes)

    if not force:
        meta = _read_meta(db_res)
        if (
            meta is not None
            and meta.get("schema") == SCHEMA
            and meta.get("repo") == str(repo_res)
            and meta.get("commit_sha") == commit_sha
            and meta.get("config_sig") == cfg
        ):
            return {
                "schema": SCHEMA,
                "repo": str(repo_res),
                "ref": ref_label,
                "commitSha": commit_sha,
                "db": str(db_res),
                "reindexed": False,
                "cacheHit": True,
                "totalDocs": int(meta.get("total_docs", "0")),
                "totalBlobs": int(meta.get("total_blobs", "0")),
                "elapsedMs": round((time.monotonic() - t0) * 1000, 2),
            }

    specs = list_tree_blobs(repo_res, commit_sha, extensions=extensions, max_bytes=max_bytes)
    blobs = read_blobs_batch(repo_res, [(rel, oid) for rel, oid, _ in specs])
    rows: list[tuple[str, str, str, str, str]] = []
    for rel, _oid, _size in specs:
        content = blobs.get(rel)
        if content:
            rows.extend(_chunk_document(rel, content))

    db_res.parent.mkdir(parents=True, exist_ok=True)
    tmp = db_res.with_name(f"{db_res.name}.{os.getpid()}.{time.time_ns()}.tmp")
    conn = sqlite3.connect(str(tmp))
    try:
        _init_schema(conn)
        conn.executemany(
            "INSERT INTO docs(doc_id, kind, path, title, body) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        meta_rows = [
            ("schema", SCHEMA),
            ("repo", str(repo_res)),
            ("ref", ref_label),
            ("commit_sha", commit_sha),
            ("config_sig", cfg),
            ("total_docs", str(len(rows))),
            ("total_blobs", str(len(blobs))),
            ("built_at", str(int(time.time()))),
        ]
        conn.executemany("INSERT OR REPLACE INTO meta(k, v) VALUES (?, ?)", meta_rows)
        conn.commit()
    except Exception:
        conn.close()
        tmp.unlink(missing_ok=True)
        raise
    else:
        conn.close()
    os.replace(tmp, db_res)

    return {
        "schema": SCHEMA,
        "repo": str(repo_res),
        "ref": ref_label,
        "commitSha": commit_sha,
        "db": str(db_res),
        "reindexed": True,
        "cacheHit": False,
        "totalDocs": len(rows),
        "totalBlobs": len(blobs),
        "elapsedMs": round((time.monotonic() - t0) * 1000, 2),
    }


def sanitize_fts_query(query: str, *, mode: str = "and") -> str:
    """Turn arbitrary user text into a safe SQLite FTS5 MATCH expression."""
    tokens = re.findall(r"[A-Za-z0-9_]+", query)
    if not tokens:
        return ""
    joiner = " OR " if mode == "or" else " AND "
    return joiner.join(f'"{tok}"' for tok in tokens[:16])


def search(
    repo: Path,
    db_path: Path,
    query: str,
    *,
    ref: str | None = None,
    kind: str | None = None,
    limit: int = 20,
    force_reindex: bool = False,
    mode: str = "and",
) -> dict[str, Any]:
    """Ensure the trunk FTS5 index is current for `ref`, then run a BM25-ranked query."""
    index_info = ensure_index(repo, db_path, ref=ref, force=force_reindex)
    fts_query = sanitize_fts_query(query, mode=mode)
    hits: list[dict[str, Any]] = []
    if fts_query:
        conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
        try:
            sql = (
                "SELECT doc_id, kind, path, title, "
                "bm25(docs, 0.0, 0.0, 2.0, 4.0, 1.0) AS rank_score, "
                "snippet(docs, 4, '[', ']', '...', 24) AS snip "
                "FROM docs WHERE docs MATCH ? "
            )
            params: list[Any] = [fts_query]
            if kind:
                sql += "AND kind = ? "
                params.append(kind)
            sql += "ORDER BY rank_score ASC, path ASC, doc_id ASC LIMIT ?"
            params.append(max(1, int(limit)))
            for doc_id, row_kind, rel_path, title, rank_score, snip in conn.execute(sql, params).fetchall():
                hits.append({
                    "docId": doc_id,
                    "kind": row_kind,
                    "path": rel_path,
                    "title": title,
                    "score": round(float(rank_score), 6),
                    "snippet": snip,
                })
        finally:
            conn.close()

    return {
        "schema": SCHEMA,
        "repo": index_info["repo"],
        "ref": index_info["ref"],
        "commitSha": index_info["commitSha"],
        "cacheHit": index_info["cacheHit"],
        "reindexed": index_info["reindexed"],
        "query": query,
        "ftsQuery": fts_query,
        "totalHits": len(hits),
        "hits": hits,
    }


def index_status(db_path: Path) -> dict[str, Any]:
    meta = _read_meta(Path(db_path).resolve())
    if meta is None:
        return {"exists": False, "db": str(Path(db_path).resolve())}
    return {"exists": True, "db": str(Path(db_path).resolve()), "meta": meta}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Trunk-direct Git blob -> SQLite FTS5 search CLI.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_idx = sub.add_parser("index", help="Build or verify the FTS5 index for a Git ref.")
    p_idx.add_argument("--repo", type=Path, default=Path("."))
    p_idx.add_argument("--db", type=Path, required=True)
    p_idx.add_argument("--ref", default=None)
    p_idx.add_argument("--force", action="store_true")
    p_idx.add_argument("--json", action="store_true")

    p_q = sub.add_parser("search", help="Query the trunk-direct FTS5 index.")
    p_q.add_argument("query")
    p_q.add_argument("--repo", type=Path, default=Path("."))
    p_q.add_argument("--db", type=Path, required=True)
    p_q.add_argument("--ref", default=None)
    p_q.add_argument("--kind", choices=("docs", "code", "config"), default=None)
    p_q.add_argument("--limit", type=int, default=20)
    p_q.add_argument("--mode", choices=("and", "or"), default="and")
    p_q.add_argument("--force", action="store_true")
    p_q.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status", help="Inspect cached index metadata.")
    p_st.add_argument("--db", type=Path, required=True)
    p_st.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.cmd == "index":
        res = ensure_index(args.repo, args.db, ref=args.ref, force=args.force)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            state = "cache-hit" if res["cacheHit"] else "reindexed"
            print(f"{state} {res['ref']}@{res['commitSha'][:12]} ({res['totalDocs']} docs from {res['totalBlobs']} blobs in {res['elapsedMs']}ms)")
        return 0
    if args.cmd == "search":
        res = search(
            args.repo,
            args.db,
            args.query,
            ref=args.ref,
            kind=args.kind,
            limit=args.limit,
            force_reindex=args.force,
            mode=args.mode,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"{res['totalHits']} hits at {res['ref']}@{res['commitSha'][:12]} (cacheHit={res['cacheHit']})")
            for hit in res["hits"]:
                print(f"  [{hit['kind']}] {hit['path']} :: {hit['title']} (bm25={hit['score']})")
                print(f"      {hit['snippet']}")
        return 0
    res = index_status(args.db)
    print(json.dumps(res, indent=2))
    return 0 if res["exists"] else 1


if __name__ == "__main__":
    sys.exit(main())
