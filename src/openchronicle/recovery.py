"""Explicit offline maintenance. No defaults for state, no live relay controls."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
from pathlib import Path


def execute(root, action, *, timezone=None, manifest=None, destination=None, policy=None):
    from . import paths
    from .capture import archive, catalog
    from .queue_evidence import correlate
    from .queue_guard import cold_root, isolate
    from .store.reconcile import reconcile

    root = cold_root(root, "index.db")
    if not os.environ.get("OPENCHRONICLE_ROOT") or paths.root() != root:
        raise ValueError("bind an explicit offline root")
    if action == "migrate":
        if not timezone:
            raise ValueError("original timezone required")
        return {"queue": isolate(root), "evidence": correlate(root, timezone),
                "memory": reconcile(root), "captures": catalog.inventory(root)}
    if action == "seal" and policy:
        hours, images, mb = policy
        return {"manifest": archive.seal(root, hours=hours, image_hours=images, max_mb=mb)}
    if not manifest:
        raise ValueError("expected verified archive digest")
    if action == "coverage":
        report = archive.coverage(root, manifest)
        return {k: v for k, v in report.items() if k != "intervals"}
    if action == "fork-generation" and destination:
        from .capture.generation import fork
        return fork(root, manifest, destination)
    if action == "resolve-floor":
        archive.resolve_floor(root, manifest)
        return {"review_required": True}
    if action == "review-batch":
        return archive.review_batch(root, manifest)
    if action == "restore" and destination:
        return {"restored": archive.restore_fresh(root, manifest, destination)}
    raise ValueError("incomplete action")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("action", choices=("migrate", "seal", "coverage", "resolve-floor",
                                            "review-batch", "fork-generation", "restore"))
    parser.add_argument("--timezone")
    parser.add_argument("--manifest")
    parser.add_argument("--destination", type=Path)
    parser.add_argument("--policy", nargs=3, type=int, metavar=("HOURS", "IMAGE_HOURS", "MAX_MB"))
    args = parser.parse_args()
    try:
        result = execute(**vars(args))
    except (OSError, TypeError, ValueError, KeyError, sqlite3.Error, RuntimeError) as exc:
        parser.exit(1, f"Review stopped ({type(exc).__name__}). Preserve this copy and its sealed source.\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
