#!/usr/bin/env python3
"""Build the public seat archive from a commit. Print one SHA256SUMS line."""
import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import tarfile

HERE = Path(__file__).resolve()
SEATS = runpy.run_path(str(HERE.parents[1] / "bin/siso-seats"))


def build(repo: Path, ref: str, output: Path) -> str:
    roots = SEATS["BUNDLE_ROOTS"]
    source = subprocess.check_output(["git", "archive", "--format=tar", ref, "--", *roots], cwd=repo)
    hashes = {}
    with tarfile.open(fileobj=io.BytesIO(source)) as tree, output.open("wb") as raw, \
            gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode="w") as archive:
        for member in tree:
            if member.isdir():
                continue
            if not member.isfile():
                raise ValueError(f"expected a regular file: {member.name}")
            data = tree.extractfile(member).read()
            hashes[member.name] = hashlib.sha256(data).hexdigest()
            archive.addfile(member, io.BytesIO(data))
        for root in roots:
            if not any(name.startswith(root + "/") for name in hashes):
                raise ValueError(f"empty release tree: {root}")
        manifest = tarfile.TarInfo(SEATS["BUNDLE_MANIFEST"])
        body = json.dumps(hashes, sort_keys=True).encode()
        manifest.size = len(body)
        archive.addfile(manifest, io.BytesIO(body))
    return hashlib.sha256(output.read_bytes()).hexdigest()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--ref", default="HEAD")
    args = parser.parse_args()
    print(f"{build(HERE.parents[3], args.ref, args.output)}  {args.output.name}")
