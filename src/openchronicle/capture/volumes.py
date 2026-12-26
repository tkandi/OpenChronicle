"""Pinned, read-only random access to existing encrypted recovery sets."""
from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType

from cryptography.exceptions import InvalidTag

from . import library, offline, packing, transfer

_SHA = re.compile("[0-9a-f]{64}")
_ERRORS = (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError, InvalidTag)


def _require(ok):
    if not ok:
        raise ValueError("invalid recovery directory")


def _signature(path):
    transfer._check_volume(path)
    info = library._check_file(path)
    _require(not getattr(info, "st_flags", 0) & 0x40000000)
    return library._stamp(info)


@contextmanager
def _checked(path, stamp):
    _require(_signature(path) == stamp)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "rb") as src:
        _require(library._stamp(os.fstat(src.fileno())) == stamp)
        yield src
        _require(library._stamp(os.fstat(src.fileno())) == stamp)
    _require(_signature(path) == stamp)


@dataclass(frozen=True)
class Part:
    manifest: Path
    version: tuple
    path: Path
    stamp: tuple
    binding: bytes

    def check(self):
        _require(_signature(self.manifest) == self.version and _signature(self.path) == self.stamp)


@dataclass(frozen=True)
class Entry:
    part: Part
    offset: int
    number: int
    row: tuple  # original sha256, original length, packed length, original mtime_ns


def _entries(folder, pin, cipher, stop, exhaustive):
    manifest = folder / "volumes.oc"
    version = _signature(manifest)
    _require(28 < version[2] <= 16 << 20)
    with _checked(manifest, version) as src:
        raw = transfer._read(src, version[2])
    _require(hashlib.sha256(raw).hexdigest() == pin)
    members = json.loads(transfer._open(cipher, raw, b"volume-index"))
    _require(isinstance(members, list) and members)
    for n, (digest, checksum, count) in enumerate(members):
        if stop is not None and stop.is_set():
            raise InterruptedError("verification interrupted")
        _require(type(count) is int and 0 < count <= library.MAX_ITEMS)
        path = folder / f"{n:06d}.ocv"
        stamp = _signature(path)
        _require(32 < stamp[2] <= library.MAX_BYTES + (2 << 20))
        with _checked(path, stamp) as stream:
            if exhaustive:
                _require(hashlib.file_digest(stream, "sha256").hexdigest() == digest)
                stream.seek(0)
            length = transfer._INDEX.unpack(transfer._read(stream, 4))[0]
            _require(28 < length <= 1 << 20)
            header = transfer._read(stream, length)
        records = json.loads(transfer._open(cipher, header, b"directory"))
        _require(isinstance(records, list) and len(records) == count)
        part = Part(manifest, version, path, stamp, hashlib.sha256(header).digest())
        offset = 4 + length
        sources = []
        for i, (stem, sha, size, packed, modified) in enumerate(records):
            transfer._restore_name(stem)
            _require(_SHA.fullmatch(sha) and all(type(v) is int for v in (size, packed, modified)))
            _require(0 < size <= packing.LIMIT and 40 < packed <= size + 40 and 0 <= modified < 2**63)
            sources.append([stem, sha])
            yield stem, Entry(part, offset, i, (sha, size, packed, modified))
            offset += packed + 28
        _require(sum(r[2] for r in records) <= library.MAX_BYTES and offset == stamp[2])
        _require(offline._set_digest(sorted(sources)) == checksum)


class Volumes:
    """Build entirely from independently pinned manifests. No hot files or exports."""

    def __init__(self, media, key: bytes, *, stop=None, expected_revision=None):
        try:
            self.exhaustive = expected_revision is None
            self._cipher = transfer._key(key)
            records = {}
            pins = []
            for folder, pin in media:
                _require(_SHA.fullmatch(pin) and pin not in pins)
                pins.append(pin)
                for stem, entry in _entries(Path(folder), pin, self._cipher, stop, self.exhaustive):
                    _require(stem not in records)
                    records[stem] = entry
            _require(bool(records))
            self.records = MappingProxyType(records)
            self.pins = tuple(pins)
            self.parts = frozenset(x.part for x in records.values())
            self.check()
            self.revision = hashlib.sha256(self.descriptor()).hexdigest()
            _require(self.exhaustive or self.revision == expected_revision)
        except InterruptedError:
            raise
        except _ERRORS:
            raise library.Unavailable("encrypted set could not be verified") from None

    def descriptor(self) -> bytes:
        """Rebuildable commitment. Export no file names, keys, or plaintext."""
        entries = hashlib.sha256()
        for stem, item in sorted(self.records.items()):
            row = [stem, item.part.binding.hex(), item.offset, item.number, item.row]
            entries.update(json.dumps(row, separators=(",", ":")).encode() + b"\n")
        return json.dumps(dict(schema=1, pins=self.pins, volumes=len(self.parts),
                               records=len(self.records), digest=entries.hexdigest()),
                          sort_keys=True, separators=(",", ":")).encode()

    def check(self):
        try:
            for part in self.parts:
                part.check()
        except _ERRORS:
            raise library.Unavailable("encrypted set changed") from None

    def read(self, stem: str) -> bytes:
        entry = self.records.get(stem)
        if entry is None:
            raise FileNotFoundError("unknown capture")
        part = entry.part
        expected, size, packed, _ = entry.row
        try:
            part.check()
            with _checked(part.path, part.stamp) as src:
                src.seek(entry.offset)
                blob = transfer._read(src, packed + 28)
            aad = part.binding + transfer._INDEX.pack(entry.number)
            raw = packing.unpack(stem, transfer._open(self._cipher, blob, aad))
            _require(len(raw) == size and hashlib.sha256(raw).hexdigest() == expected)
            _require(_signature(part.manifest) == part.version)
            return raw
        except _ERRORS:
            raise library.Unavailable("encrypted original unavailable") from None

    def summary(self):
        """Fast status by volume identity. Per-record verification still happens on read."""
        sizes = {"archived": len(self.records), "original_bytes": 0, "packed_bytes": 0,
                 "missing_or_wrong_size": 0}
        failed = set()
        for part in self.parts:
            try:
                part.check()
            except _ERRORS:
                failed.add(part)
        for item in self.records.values():
            sizes["original_bytes"] += item.row[1]
            sizes["packed_bytes"] += item.row[2]
            sizes["missing_or_wrong_size"] += int(item.part in failed)
        return sizes
