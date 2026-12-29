#!/usr/bin/env python3
"""Sign skill packs with an Ed25519 key kept outside the repository.

    python3 -B runtime/skills/sign.py --key KEY.pem [--key-id ID] [--pack NAME ...]
    python3 -B runtime/skills/sign.py --key KEY.pem --new-key

Signs only packs that already pass verify.py, so a stale digest or toxic text is never signed.
Records the public half in keyring.json.
The key must be a private (mode 0600) PEM file outside any Git checkout. Needs openssl.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import verify  # noqa: E402

ROOT = Path(__file__).resolve().parent
KEYRING = ROOT / "keyring.json"


def write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def check_key(path: Path) -> Path:
    """Refuse a key that Git could pick up or that other users can read."""
    path = path.expanduser().resolve()
    if any((parent / ".git").exists() for parent in path.parents):
        raise ValueError("the signing key must live outside every Git checkout")
    if path.exists() and path.stat().st_mode & 0o077:
        raise ValueError("the signing key must be mode 0600")
    return path


def public_pem(key: Path) -> str:
    return subprocess.run(["openssl", "pkey", "-in", str(key), "-pubout"],
                          check=True, capture_output=True, text=True).stdout


def openssl_sign(key: Path, message: bytes) -> bytes:
    with tempfile.NamedTemporaryFile() as payload:
        payload.write(message)
        payload.flush()
        return subprocess.run(["openssl", "pkeyutl", "-sign", "-rawin", "-inkey", str(key), "-in", payload.name],
                              check=True, capture_output=True).stdout


def enrol(keyring: Path, key_id: str, pem: str) -> None:
    """Add the public key once. A changed key needs a new id, so old signatures never change meaning."""
    ring = json.loads(keyring.read_text(encoding="utf-8")) if keyring.is_file() else {
        "schema": verify.KEYRING_SCHEMA, "keys": []}
    known = next((k for k in ring["keys"] if k["key_id"] == key_id), None)
    if known is None:
        ring["keys"].append({"key_id": key_id, "algorithm": "ed25519", "status": "active", "public_key_pem": pem})
        write_json(keyring, ring)
    elif known.get("public_key_pem") != pem or known.get("status") != "active":
        raise ValueError(f"{key_id!r} is already enrolled with another key or is not active; use a new --key-id")


def sign_pack(pack_dir: Path, key: Path, key_id: str) -> str:
    path = pack_dir / "pack.json"
    pack = json.loads(path.read_text(encoding="utf-8"))
    problems = [f for f in verify.verify_pack(pack_dir)["findings"] if not f["rule"].startswith("signature/")]
    if problems:
        raise ValueError(f"{pack_dir.name}: {problems[0]['file']}: {problems[0]['message']}")
    signature = openssl_sign(key, verify.canonical_signing_payload(pack["id"], pack["version"], pack["content_sha256"]))
    pack["signatures"] = [{"algorithm": "ed25519", "key_id": key_id,
                           "signature_b64": base64.b64encode(signature).decode("ascii")}]
    write_json(path, pack)
    return pack["content_sha256"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--key", type=Path, required=True, help="private PEM key outside Git")
    parser.add_argument("--key-id", default="siso-skills-2026")
    parser.add_argument("--new-key", action="store_true", help="create the key file, then stop")
    parser.add_argument("--pack", action="append", dest="packs", help="sign only this pack (repeatable)")
    args = parser.parse_args(argv)
    try:
        key = check_key(args.key)
        if args.new_key:
            fd = os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as out:
                out.write(subprocess.run(["openssl", "genpkey", "-algorithm", "Ed25519"],
                                         check=True, capture_output=True).stdout)
            print(f"created {key.name}")
            return 0
        names = sorted(args.packs or verify.DISTRIBUTION_PACKS)
        unknown = sorted(set(names) - verify.DISTRIBUTION_PACKS)
        if unknown:
            raise ValueError(f"unknown packs: {unknown}")
        enrol(KEYRING, args.key_id, public_pem(key))
        for name in names:
            print(f"signed {name} {sign_pack(ROOT / name, key, args.key_id)[:12]}")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"skills-sign: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
