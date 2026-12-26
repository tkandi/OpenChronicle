"""Native capture JSON: multi-display pixels are stored only in the ordered list.

The legacy primary object is an alias for its first item. Only the producer's
exact final-field alias is eligible; other layouts are serialized unchanged.
"""
from __future__ import annotations

import hashlib
import json

_REF = "_openchronicle_primary_v1"
_TAIL = b'{"_openchronicle_primary_v1": "'


def encode(data: dict) -> bytes:
    return measured(data)[0]


def measured(data: dict) -> tuple[bytes, int]:
    shots = data.get("screenshots")
    first = data.get("screenshot")
    if (isinstance(shots, list) and shots and shots[0] is first and isinstance(first, dict)
            and list(data)[-2:] == ["screenshots", "screenshot"] and not data.get("screenshot_stripped")
            and isinstance(first.get("image_base64"), str) and len(first["image_base64"]) >= 1024):
        # Same serialization options and field order as the legacy writer.
        body = {k: v for k, v in data.items() if k not in ("screenshot", "screenshots")}
        head = json.dumps(body, ensure_ascii=False)[:-1].encode()
        images = [json.dumps(s, ensure_ascii=False).encode() for s in shots]
        prefix = (head + (b", " if body else b"") + b'"screenshots": [' + b", ".join(images)
                  + b'], "screenshot": ')
        ref = _TAIL + hashlib.sha256(prefix).hexdigest().encode() + b'"}}'
        return prefix + ref, len(images[0]) + 1 - len(ref)
    return json.dumps(data, ensure_ascii=False).encode(), 0


def decode(raw: bytes) -> dict:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("invalid capture")
    field = data.get("screenshot")
    if isinstance(field, dict) and _REF in field and "image_base64" not in field:
        prefix = raw[:-(len(_TAIL) + 67)]
        suffix = _TAIL + hashlib.sha256(prefix).hexdigest().encode() + b'"}}'
        shots = data.get("screenshots")
        if (not raw.endswith(suffix) or not isinstance(shots, list) or not shots
                or not isinstance(shots[0], dict) or not shots[0].get("image_base64")):
            raise ValueError("damaged primary image reference")
        data["screenshot"] = shots[0]
    return data


def legacy(raw: bytes) -> bytes:
    """Expand new records for an old reader. Never normalize arbitrary legacy JSON."""
    if _TAIL not in raw:
        return raw
    data = decode(raw)
    if not raw[-(len(_TAIL) + 67):].startswith(_TAIL):
        return raw
    return json.dumps(data, ensure_ascii=False).encode()
