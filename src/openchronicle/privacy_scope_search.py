"""Ephemeral local discovery over the encrypted alias vault.

Relevance changes presentation only. It never assigns ownership or permits PII.
Queries and decrypted values are not persisted, echoed, or sent to a detector.
"""
from __future__ import annotations

import re

from . import content_privacy as privacy
from . import paths
from . import privacy_scope as scope

PAGE_SIZE = 20
VIEWS = {"related", "all", "pending", "protected", "unrelated"}


def _references(policy):
    values = []
    for member in policy.data["members"]:
        values.extend(("private_person", scope._canonical(v), member["id"]) for v in member["names"])
        for label, entries in member["identifiers"].items():
            values.extend((label, scope._canonical(v), member["id"]) for v in entries)
    return values


def _relevance(label, raw, references, unrelated, policy):
    value = scope._canonical(raw)
    for _, original, member_id in references:
        if value == original:
            return "protected", "registered", member_id, 100
    if policy.protected_literal(raw):
        return "protected", "contains_registered", "", 95
    if value in unrelated:
        return "unrelated", "confirmed_unrelated", "", 0
    for kind, original, member_id in references:
        # Deliberately modest hints, not a claim that two people are identical.
        if kind == label == "private_person":
            short, long = sorted((value, original), key=len)
            if len(short) >= 2 and len(short) / len(long) >= .6 and short in long:
                return "related", "name_overlap", member_id, 80
        if kind == label == "private_phone" and re.fullmatch(r"\d{8,15}", value) and re.fullmatch(r"\d{8,15}", original) and value[-7:] == original[-7:]:
            return "related", "phone_suffix", member_id, 70
        if kind == label == "private_email" and "@" in value and "@" in original:
            local = value.split("@", 1)[0]
            if len(local) >= 4 and local == original.split("@", 1)[0]:
                return "related", "email_account", member_id, 70
    return "pending", "unconfirmed", "", 20


def search(*, query="", label="all", view="related", offset=0, snapshot=0):
    if (not isinstance(query, str) or len(query) > 100 or any(ord(c) < 32 for c in query)
            or not isinstance(label, str) or label not in (privacy.LABELS - {"secret"}) | {"all"}
            or not isinstance(view, str) or view not in VIEWS
            or type(offset) is not int or not 0 <= offset <= 2**63-1
            or type(snapshot) is not int or not 0 <= snapshot <= 2**63-1):
        raise scope.ScopeError("scope_invalid")
    policy = scope.load()
    needle = scope._canonical(query)
    if query.strip() and not needle:
        raise scope.ScopeError("scope_invalid")
    result = {"revision": policy.revision, "items": [], "total": 0, "next": None,
              "snapshot": snapshot, "offset": offset, "skipped": 0,
              "needs_setup": view == "related" and not policy.data["members"]}
    if result["needs_setup"] or not (paths.root()/"private/content-privacy/aliases.sqlite3").exists():
        return result
    references = _references(policy)
    unrelated = {scope._canonical(v) for v in policy.data["unrelated"]}
    # Take an encrypted snapshot briefly under the vault lock. Expensive local
    # decryption/ranking does not hold up capture writes or persist a search index.
    with privacy._VAULT_LOCK:
        conn, cipher, key = privacy._vault()
        try:
            if not snapshot:
                snapshot = conn.execute("SELECT coalesce(max(rowid),0) FROM aliases").fetchone()[0]
            rows = conn.execute("SELECT rowid,alias,value FROM aliases WHERE rowid<=?", (snapshot,)).fetchall()
        finally:
            conn.close()
    matches = []
    for row_id, alias, encrypted in rows:
        try:
            kind, value = scope._decode_original(alias, encrypted, cipher, key)
        except scope.ScopeError:
            result["skipped"] += 1
            continue
        if label != "all" and label != kind:
            continue
        canonical = scope._canonical(value)
        if needle and needle not in canonical:
            continue
        status, reason, member_id, rank = _relevance(kind, value, references, unrelated, policy)
        if view == "related" and status not in {"related", "protected"}:
            continue
        if view not in {"all", "related"} and status != view and not (view == "pending" and status == "related"):
            continue
        matches.append((rank + (150 if needle == canonical else 0), row_id,
                        {"alias": alias, "label": kind, "characters": len(value),
                         "status": status, "reason": reason, "suggested_member_id": member_id}))
    if scope.load().revision != policy.revision:
        raise scope.ScopeError("scope_changed")
    matches.sort(key=lambda row: (-row[0], -row[1]))
    total = len(matches)
    # A confirmation/filter change can shrink the result while on a later page.
    offset = min(offset, max(0, (total-1)//PAGE_SIZE*PAGE_SIZE))
    result.update(items=[row[2] for row in matches[offset:offset+PAGE_SIZE]], total=total,
                  offset=offset, snapshot=snapshot,
                  next=offset+PAGE_SIZE if offset+PAGE_SIZE < total else None)
    return result
