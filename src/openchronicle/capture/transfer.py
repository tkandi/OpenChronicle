"""Offline encrypted volumes for the local library. The key stays outside the volume."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import struct
import tempfile
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .. import paths
from ..queue_guard import cold_root
from . import catalog, library, packing, wire

_MAGIC = b"OpenChronicle/capture-v1/"
_INDEX = struct.Struct(">I")


def _key(key):
    if not isinstance(key, bytes) or len(key) != 32:
        raise ValueError("a 32-byte recovery key is required")
    return AESGCM(key)


def _read(stream, n):
    data = stream.read(n)
    if len(data) != n:
        raise ValueError("incomplete recovery volume")
    return data


def _seal(cipher, plaintext, context):
    nonce = os.urandom(12)
    return nonce + cipher.encrypt(nonce, plaintext, _MAGIC + context)


def _open(cipher, data, context):
    return cipher.decrypt(data[:12], data[12:], _MAGIC + context)


def _check_volume(path):
    if (path.resolve() != path or path.parent.stat().st_mode & 0o077
            or path.parent.stat().st_uid != os.getuid()):
        raise ValueError("expected private recovery medium")


def export_volume(root: Path, stems: list[str], output: Path, key: bytes):
    """Export at most one bounded batch to a new file. Return its transport digest."""
    if root != paths.root() or not 0 < len(stems) <= library.MAX_ITEMS or len(set(stems)) != len(stems):
        raise ValueError("invalid export batch")
    cold_root(root)
    _check_volume(output)
    if output.is_relative_to(root) or os.path.lexists(output):
        raise ValueError("expected new external volume")
    cipher = _key(key)
    records = []
    for stem in stems:
        catalog.locate(stem)
        row = library.record(stem)
        if row is None:
            raise ValueError("not an archived original")
        records.append([stem, *row])
    if (sum(r[2] for r in records) > library.MAX_BYTES
            or shutil.disk_usage(output.parent).free < library.RESERVE + sum(r[3]+64 for r in records)):
        raise ValueError("export exceeds resource limits")
    header = _seal(cipher, json.dumps(records, separators=(",", ":")).encode(), b"directory")
    binding = hashlib.sha256(header).digest()
    fd, tmp = tempfile.mkstemp(dir=output.parent, prefix=".export-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_INDEX.pack(len(header)))
            stream.write(header)
            for i, (stem, sha, size, packed, _) in enumerate(records):
                path = library.object_path(root, stem)
                if library._check_file(path).st_size != packed or packed > packing.LIMIT + 40:
                    raise ValueError("invalid archive size")
                frame = path.read_bytes()
                raw = packing.unpack(stem, frame)
                if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
                    raise ValueError("unverified export source")
                stream.write(_seal(cipher, frame, binding + _INDEX.pack(i)))
            stream.flush()
            os.fsync(stream.fileno())
        with open(tmp, "rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        catalog.publish_new(tmp, output)
    finally:
        Path(tmp).unlink(missing_ok=True)
    catalog._sync(output.parent)
    return digest


def _restore_name(stem):
    if (not isinstance(stem, str) or not stem or Path(stem).name != stem
            or "\\" in stem or "\x00" in stem or len(stem.encode()) > 245):
        raise ValueError("invalid recovery id")
    return stem + ".json"


def restore_volume(volume: Path, expected: str, destination: Path, key: bytes, *, legacy=False):
    """Standalone restore without the catalog, original buffer or serving process.

    Publish only the fully authenticated directory. Interrupted staging is never active.
    """
    _check_volume(volume)
    _check_volume(destination)
    library._check_file(volume)
    if os.path.lexists(destination):
        raise ValueError("expected a fresh destination")
    cipher = _key(key)
    with volume.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("volume checksum mismatch")
        stream.seek(0)
        length = _INDEX.unpack(_read(stream, 4))[0]
        if length > 1 << 20:
            raise ValueError("invalid directory size")
        header = _read(stream, length)
        binding = hashlib.sha256(header).digest()
        records = json.loads(_open(cipher, header, b"directory"))
        if not 0 < len(records) <= library.MAX_ITEMS or sum(r[2] for r in records) > library.MAX_BYTES:
            raise ValueError("invalid recovery batch")
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=destination.parent) as tmp:
            stage = Path(tmp) / "capture-buffer"
            stage.mkdir(mode=0o700)
            for i, (stem, sha, size, packed, modified) in enumerate(records):
                if not 40 < packed <= packing.LIMIT + 40:
                    raise ValueError("invalid record size")
                frame = _open(cipher, _read(stream, packed + 28), binding + _INDEX.pack(i))
                raw = packing.unpack(stem, frame)
                if len(raw) != size or hashlib.sha256(raw).hexdigest() != sha:
                    raise ValueError("invalid restored original")
                if legacy:
                    raw = wire.legacy(raw)
                if shutil.disk_usage(stage).free < library.RESERVE + len(raw):
                    raise ValueError("insufficient recovery space")
                target = stage / _restore_name(stem)
                library._publish(target, raw, modified)
                if target.read_bytes() != raw:
                    raise ValueError("restored version mismatch")
            if stream.read(1):
                raise ValueError("trailing volume data")
            # Never replace even an empty directory created by another writer.
            destination.mkdir(mode=0o700)
            stage.rename(destination / "capture-buffer")
            catalog._sync(destination)
            catalog._sync(destination.parent)
    return len(records)
