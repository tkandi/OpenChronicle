"""Bounded, byte-preserving capture frames. No JSON reserialization or image codec."""
from __future__ import annotations

import base64
import hashlib
import re
import struct
import zlib

# A failed or oversize pack leaves the original intact.
LIMIT = 64 * 1024 * 1024
_HEADER = struct.Struct(">4sI32s")
_LENGTH = struct.Struct(">I")
_IMAGE = re.compile(rb'"image_base64"\s*:\s*"([+/a-zA-Z0-9]{64,}={0,2})"')
_MAX_PARTS = 256


def digest(stem: str, raw: bytes) -> bytes:
    h = hashlib.sha256(stem.encode("utf-8") + b"\0")
    h.update(raw)
    return h.digest()


def _literal(data: bytes) -> bytes:
    return _LENGTH.pack(len(data)) + data


def pack(stem: str, raw: bytes) -> bytes:
    """Split canonical Base64 spans only. Keep noncanonical fields verbatim."""
    if not raw or len(raw) > LIMIT:
        raise ValueError("unsupported capture size")
    cursor = 0
    images: dict[bytes, int] = {}
    spans = []
    for match in _IMAGE.finditer(raw):
        if len(spans) >= _MAX_PARTS:
            break
        text = match[1]
        if text not in images:
            try:
                binary = base64.b64decode(text, validate=True)
            except ValueError:
                continue
            if base64.b64encode(binary) != text:
                continue
            images[text] = len(images)
            spans.append(_literal(raw[cursor:match.start(1)]) + b"I" + _literal(binary))
        else:
            spans.append(_literal(raw[cursor:match.start(1)]) + b"R" + bytes([images[text]]))
        cursor = match.end(1)
    spans.append(_literal(raw[cursor:]) + b"E")
    encoded = b"".join(spans)
    if not images:
        encoded = zlib.compress(raw, 1)
    kind = b"I" if images else b"Z"
    if len(encoded) >= len(raw):
        kind, encoded = b"L", raw
    return _HEADER.pack(b"OC1" + kind, len(raw), digest(stem, raw)) + encoded


def _expand(payload: bytes, length: int) -> bytes:
    pos = 0
    output = bytearray()
    images = []

    def take(n):
        nonlocal pos
        if pos + n > len(payload):
            raise ValueError("truncated frame")
        data = payload[pos:pos+n]
        pos += n
        return data

    def literal():
        return take(_LENGTH.unpack(take(4))[0])

    for _ in range(_MAX_PARTS + 1):
        data = literal()
        if len(data) > length - len(output):
            raise ValueError("oversize literal")
        output.extend(data)
        code = take(1)
        if code == b"E" and pos == len(payload):
            return bytes(output)
        if code == b"I":
            binary = literal()
            if (len(binary) + 2) // 3 * 4 > length - len(output):
                raise ValueError("oversize image")
            image = base64.b64encode(binary)
            images.append(image)
        elif code == b"R" and (i := take(1)[0]) < len(images):
            image = images[i]
        else:
            raise ValueError("invalid image reference")
        if len(image) > length - len(output):
            raise ValueError("image exceeds frame")
        output.extend(image)
    raise ValueError("too many images")


def unpack(stem: str, frame: bytes) -> bytes:
    if not _HEADER.size < len(frame) <= LIMIT + _HEADER.size:
        raise ValueError("invalid frame length")
    kind, length, expected = _HEADER.unpack_from(frame)
    if not 0 < length <= LIMIT:
        raise ValueError("invalid raw length")
    payload = frame[_HEADER.size:]
    if kind == b"OC1I":
        raw = _expand(payload, length)
    elif kind == b"OC1L":
        raw = payload
    elif kind == b"OC1Z":
        reader = zlib.decompressobj()
        try:
            raw = reader.decompress(payload, length + 1)
        except zlib.error as exc:
            raise ValueError("invalid compressed data") from exc
        if not reader.eof or reader.unused_data:
            raise ValueError("truncated or trailing data")
    else:
        raise ValueError("unknown capture format")
    if len(raw) != length or digest(stem, raw) != expected:
        raise ValueError("capture integrity mismatch")
    return raw
