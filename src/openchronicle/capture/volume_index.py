"""Immutable catalog versions for an explicitly isolated local copy."""
from __future__ import annotations

import hashlib
import os

from .. import paths
from ..queue_guard import cold_root
from . import catalog, library, volumes


def _folder(root):
    if root != paths.root() or os.path.lexists(root / ".pid"):
        raise ValueError("offline root required")
    folder = cold_root(root) / ".volume-index"
    if os.path.lexists(folder) and (folder.resolve() != folder or not folder.is_dir()
                                   or folder.stat().st_uid != os.getuid()
                                   or folder.stat().st_mode & 0o077):
        raise library.Unavailable("unsafe version directory")
    return folder


def _read(path):
    stamp = volumes._signature(path)
    if stamp[2] > 1 << 20:
        raise library.Unavailable("oversized descriptor")
    with volumes._checked(path, stamp) as src:
        return src.read()


def publish(root, vault):
    """A crash can leave staging files but cannot overwrite an old version."""
    if not vault.exhaustive:
        raise ValueError("initial publication requires full volume verification")
    folder = _folder(root)
    folder.mkdir(mode=0o700, exist_ok=True)
    catalog._sync(root)
    vault.check()
    raw = vault.descriptor()
    if hashlib.sha256(raw).hexdigest() != vault.revision or len(raw) > 1 << 20:
        raise library.Unavailable("invalid volume generation")
    path = folder / vault.revision
    if not os.path.lexists(path):
        try:
            library._publish(path, raw)
        except FileExistsError:
            pass
    if _read(path) != raw:
        raise library.Unavailable("conflicting volume generation")
    return vault.revision


def reopen(root, media, key, revision):
    """Caller pins a reviewed revision independently of the local directory.

    Authenticate all indexes and directory headers, seek and verify each requested
    frame. A cold start need not rehash the entire medium. Rebuild by scanning
    Volumes(media, key) and publishing again with the same independent pins.
    """
    if not isinstance(revision, str) or not volumes._SHA.fullmatch(revision):
        raise ValueError("invalid generation")
    raw = _read(_folder(root) / revision)
    if hashlib.sha256(raw).hexdigest() != revision:
        raise library.Unavailable("unverified revision")
    return volumes.Volumes(media, key, expected_revision=revision)
