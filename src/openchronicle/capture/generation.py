"""An independent offline generation never changes its frozen predecessor."""
from __future__ import annotations

import json
import sqlite3
from contextlib import closing

from ..queue_guard import cold_root
from . import archive, retention

MARK = ".frozen-predecessor"


def fork(root, expected, destination):
    """Create an empty review-only sibling. Do not inherit the old queue or progress."""
    report = archive.coverage(root, expected)
    doc = archive.verified(root, expected)
    state = doc["state"]
    if report["eligible"] or state["count"] or state["oldest"] is not None:
        raise ValueError("freeze unresolved drained generations only")
    if (destination.parent != root.parent or destination.exists() or destination.is_symlink()
            or destination.resolve() != destination):
        raise ValueError("new private sibling required")
    archive._verify_all(root, doc, {})
    destination.mkdir(mode=0o700)
    (destination / "capture-buffer").mkdir(mode=0o700)
    proof = dict(parent=root.name, manifest=expected, start=state["scan"])
    retention.atomic(destination / MARK, json.dumps(proof).encode())
    retention.atomic(destination / ".retention-guard.json", b'{"blocked":true,"reason":"separate_generation"}')
    retention.atomic(destination / ".offline-copy", b"isolated-v1\n")
    return {"frozen": True, "inherited_requests": 0}


def boundary(root):
    marker = root / MARK
    if not marker.exists() and not marker.is_symlink():
        return None
    cold_root(root, MARK)
    ref = json.loads(marker.read_bytes())
    older = root.parent / ref["parent"]
    if older.parent != root.parent or older == root:
        raise ValueError("invalid frozen generation")
    cold_root(older, archive.CATALOG, archive.PENDING, ".review-archive/manifest")
    path = older / ".review-archive/manifest"
    if archive._digest(path) != ref["manifest"]:
        raise ValueError("predecessor manifest changed")
    doc = json.loads(path.read_bytes())
    if ref["start"] != doc["state"]["scan"]:
        raise ValueError("generation boundary changed")
    for name in (archive.CATALOG, archive.PENDING):
        if archive._digest(older / name) != doc["databases"][name]:
            raise ValueError("frozen generation changed")
    return ref


def check(root, manifest, doc):
    ref = boundary(root)
    if ref != doc.get("predecessor"):
        raise ValueError("generation binding changed")
    if ref is None:
        return
    if any(v[3] < ref["start"] for v in doc["items"].values()):
        raise ValueError("earlier data must remain frozen")
    report = archive.coverage(root, manifest, generation_start=ref["start"])
    if not report["eligible"]:
        raise ValueError("new generation lacks independent coverage")
    # Recheck live work in this cold copy even after prior bounded removals.
    with closing(sqlite3.connect((root / archive.CATALOG).as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("SELECT 1 FROM classifier_pending_writes LIMIT 1").fetchone():
            raise ValueError("outstanding classification")
        db.execute("ATTACH DATABASE ? AS sealed",
                   ((root / ".review-archive" / archive.CATALOG).as_uri() + "?mode=ro&immutable=1",))
        for table in ("sessions", "timeline_blocks", "timeline_progress", "classifier_pending_writes"):
            for a, b in (("main", "sealed"), ("sealed", "main")):
                if db.execute(f"SELECT * FROM {a}.{table} EXCEPT SELECT * FROM {b}.{table} LIMIT 1").fetchone():
                    raise ValueError("generation work changed")
        if db.execute("SELECT * FROM main.captures EXCEPT SELECT * FROM sealed.captures LIMIT 1").fetchone():
            raise ValueError("generation index changed")
