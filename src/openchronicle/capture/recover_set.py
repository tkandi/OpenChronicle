"""Verify local encrypted capture sets or restore to a fresh private destination."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path

from . import library, offline, transfer, wire


def verify(medium: Path, scratch: Path, key: bytes, expected: str):
    """Validate every byte with at most one bounded batch on the recovery disk."""
    transfer._check_volume(scratch / "probe")
    manifest = medium / "volumes.oc"
    transfer._check_volume(manifest)
    if library._check_file(manifest).st_size > 16 << 20:
        raise ValueError("oversize manifest")
    index = manifest.read_bytes()
    if hashlib.sha256(index).hexdigest() != expected:
        raise ValueError("wrong manifest")
    volumes = json.loads(transfer._open(transfer._key(key), index, b"volume-index"))
    if not volumes:
        raise ValueError("empty set")
    total = 0
    seen = set()
    for i, (digest, checksum, expected_count) in enumerate(volumes):
        with tempfile.TemporaryDirectory(dir=scratch) as tmp:
            target = Path(tmp) / "fresh"
            count = transfer.restore_volume(medium / f"{i:06d}.ocv", digest, target, key)
            records = []
            for file in sorted((target / "capture-buffer").iterdir(), key=lambda f: f.stem):
                if file.stem in seen:
                    raise ValueError("duplicate identity")
                seen.add(file.stem)
                raw = file.read_bytes()
                wire.legacy(raw)
                records.append([file.stem, hashlib.sha256(raw).hexdigest()])
            if count != expected_count or offline._set_digest(records) != checksum:
                raise ValueError("unexpected recovered volume")
            total += count
    return total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("verify", "restore", "legacy"))
    parser.add_argument("medium", type=Path)
    parser.add_argument("key_file", type=Path)
    parser.add_argument("manifest_sha256")
    parser.add_argument("target", type=Path)
    args = parser.parse_args()
    medium, key_path, target = (p.absolute() for p in (args.medium, args.key_file, args.target))
    info = library._check_file(key_path)
    if (info.st_size != 32 or info.st_mode & 0o077 or key_path.resolve() != key_path
            or key_path.is_relative_to(medium) or target.is_relative_to(medium)
            or target.is_relative_to((Path.home() / ".openchronicle").resolve())):
        parser.error("Use a private, separate key and an independent recovery target")
    os.umask(0o077)
    key = key_path.read_bytes()
    if args.action == "verify":
        count = verify(medium, target, key, args.manifest_sha256)
    else:
        count = offline.restore_set(medium, target, key, args.manifest_sha256,
                                    legacy=args.action == "legacy")
    print(json.dumps({"action": args.action, "verified": count}))


if __name__ == "__main__":
    main()
