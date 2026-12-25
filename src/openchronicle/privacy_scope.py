"""Local, encrypted ownership policy layered over PII detection.

Uncertain ownership is always masked. Only explicit local confirmations can
permit unrelated entities; credentials and registered household identities win.
"""
from __future__ import annotations

import copy
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass

from . import content_privacy as privacy
from . import paths, privacy_boundaries

MAX_BYTES = 96_000
IDENTIFIERS = frozenset(privacy.LABELS - {"secret", "private_person"})
DEFAULT = {"mode": "all", "unknown_action": "mask", "members": [], "unrelated": []}


class ScopeError(RuntimeError):
    pass


def _file():
    return paths.root() / "private/content-privacy/scope-policy.enc"


def _cipher():
    conn, cipher, key = privacy._vault()
    conn.close()
    return cipher, key


def _strings(value, *, maximum, length):
    if not isinstance(value, list) or len(value) > maximum:
        raise ScopeError("scope_invalid")
    result = []
    for item in value:
        if not isinstance(item, str) or not 1 <= len(item.strip()) <= length or any(ord(c) < 32 for c in item):
            raise ScopeError("scope_invalid")
        item = item.strip()
        if not _normal(item):
            raise ScopeError("scope_invalid")
        if privacy.PLACEHOLDER_RE.search(item):
            raise ScopeError("scope_use_original_values")
        if any(label == "secret" for _, _, label in privacy.rule_spans(item)):
            raise ScopeError("scope_no_credentials")
        if item not in result:
            result.append(item)
    return result


def validate(value):
    if (not isinstance(value, dict) or set(value) != set(DEFAULT)
            or value["mode"] not in {"all", "personal"} or value["unknown_action"] != "mask"
            or not isinstance(value["members"], list) or len(value["members"]) > 16):
        raise ScopeError("scope_invalid")
    result = {"mode": value["mode"], "unknown_action": "mask", "members": [],
              "unrelated": _strings(value["unrelated"], maximum=1024, length=2048)}
    ids, self_count, protected_count = set(), 0, 0
    for member in value["members"]:
        if (not isinstance(member, dict) or set(member) != {"id", "role", "names", "identifiers"}
                or not isinstance(member["id"], str) or not re.fullmatch(r"[0-9a-f]{32}", member["id"])
                or member["id"] in ids or member["role"] not in {"self", "family"}
                or not isinstance(member["identifiers"], dict) or not set(member["identifiers"]) <= IDENTIFIERS):
            raise ScopeError("scope_invalid")
        names = _strings(member["names"], maximum=20, length=100)
        if not names or any(len(x) < 2 for x in names):
            raise ScopeError("scope_member_name_required")
        identifiers = {k: _strings(v, maximum=32, length=2048) for k, v in member["identifiers"].items()}
        protected_count += len(names) + sum(map(len, identifiers.values()))
        ids.add(member["id"])
        self_count += member["role"] == "self"
        result["members"].append({"id": member["id"], "role": member["role"], "names": names, "identifiers": identifiers})
    if self_count > 1 or protected_count > 512:
        raise ScopeError("scope_invalid")
    if result["mode"] == "personal" and self_count != 1:
        raise ScopeError("scope_self_required")
    return result


def _normal(value):
    return "".join(unicodedata.normalize("NFKC", c).casefold() for c in value if unicodedata.category(c) != "Cf").strip()


def _canonical(value):
    normalized = _normal(value)
    # Formatting differences in phone/account numbers must not lose ownership.
    if re.fullmatch(r"[+\d\s().-]+", normalized):
        digits = "".join(c for c in normalized if c.isdigit())
        return digits[2:] if re.fullmatch(r"861[3-9]\d{9}", digits) else digits
    return "".join(normalized.split())


def _prepared_text(text):
    normalized, positions = [], []
    for index, char in enumerate(text):
        if unicodedata.category(char) == "Cf":
            continue
        part = unicodedata.normalize("NFKC", char).casefold()
        normalized.append(part)
        positions.extend([index] * len(part))
    return {"normal": ("".join(normalized), positions)}


def _literal_spans(text, value, prepared=None):
    prepared = prepared if prepared is not None else _prepared_text(text)
    haystack, positions = prepared["normal"]
    needle = _normal(value)
    numeric = re.fullmatch(r"[+\d\s().-]+", needle)
    if numeric:
        needle = "".join(c for c in needle if c.isdigit())
    if not needle:
        return []
    variants = [needle]
    canonical = _canonical(needle)
    if numeric and re.fullmatch(r"1[3-9]\d{9}", canonical):
        variants = [canonical, "86"+canonical]
    separator = r"[\s().+\-]{0,4}" if numeric else r"\s{0,4}"
    pattern = "(?:" + "|".join(separator.join(re.escape(c) for c in item if not c.isspace()) for item in variants) + ")"
    if numeric:
        pattern = r"(?<!\d)" + pattern + r"(?!\d)"
    elif needle[0].isascii() and needle[0].isalnum():
        pattern = r"(?<![A-Za-z0-9_])" + pattern
    if not numeric and needle[-1].isascii() and needle[-1].isalnum():
        pattern += r"(?![A-Za-z0-9_])"
    return [(positions[m.start()], positions[m.end()-1]+1) for m in re.finditer(pattern, haystack)]


@dataclass
class Policy:
    data: dict
    revision: str

    def protected_values(self):
        for member in self.data["members"]:
            for value in member["names"]:
                yield "private_person", value
            for label, values in member["identifiers"].items():
                for value in values:
                    yield label, value

    def protected_literal(self, value):
        """Include full registered values inside an oversized detector span.

        Partial names/similarity are not ownership evidence. Use the same
        boundaries as pre-detector masking, including Latin/number boundaries.
        """
        values = list(self.protected_values())
        if not values:
            return False
        canonical = _canonical(value)
        if any(_canonical(v) == canonical for _, v in values):
            return True
        prepared = _prepared_text(value)
        return any(_literal_spans(value, original, prepared) for _, original in values)

    def unrelated_literal(self, value):
        canonical = _canonical(value)
        return not self.protected_literal(value) and any(_canonical(v) == canonical for v in self.data["unrelated"])

    def extra_spans(self, text):
        values = list(self.protected_values())
        if not values:
            return []
        prepared = _prepared_text(text)
        return [(a, b, label) for label, value in values for a, b in _literal_spans(text, value, prepared)]

    def person_anchors(self, text, protected):
        ranges = [(a, b) for a, b, label in protected if label == "private_person"]
        verified = {}
        for match in privacy.ALIAS_RE.finditer(text):
            alias = match[0]
            if not alias.startswith("[PRIVATE_PERSON_"):
                continue
            if alias not in verified:
                try:
                    kind, _ = _original(alias)
                    verified[alias] = kind == "private_person"
                except ScopeError:
                    verified[alias] = False
            if verified[alias]:
                ranges.append((match.start(), match.end()))
        return privacy_boundaries.merge_ranges(ranges)

    def _prepare_person_alias(self, alias, original):
        """Expose an ambiguous remainder in Mac RAM for mandatory reinspection.

        Full registered names stay opaque. This temporary text must never be
        returned or persisted until the caller's complete detector pass succeeds.
        """
        if privacy.PLACEHOLDER_RE.search(original):
            return alias
        anchors = privacy_boundaries.merge_ranges(
            [(a, b) for a, b, kind in self.extra_spans(original) if kind == "private_person"])
        if not anchors or anchors == [(0, len(original))]:
            return alias
        parts, position = [], 0
        for start, end in anchors:
            parts.extend((original[position:start], privacy._alias("private_person", original[start:end])))
            position = end
        parts.append(original[position:])
        return "".join(parts)

    def select(self, text, spans, protected):
        if self.data["mode"] == "all":
            return spans
        permitted = {_canonical(value) for value in self.data["unrelated"]}
        household = {_canonical(value) for _, value in self.protected_values()}
        selected = []
        for start, end, label in spans:
            # No decision inferred from mere proximity, pronouns, or not being
            # listed. Explicit household identities and credentials dominate.
            if label == "secret" or _canonical(text[start:end]) in household or any(a < end and start < b for a, b, _ in protected):
                selected.append((start, end, label))
            elif _canonical(text[start:end]) in permitted:
                continue
            else:
                selected.append((start, end, label))
        return selected

    def expand_confirmed(self, payload, *, reinspect_people=False):
        """Prepare aliases locally, without rewriting source files.

        Explicitly unrelated identities may become plaintext. When the caller
        guarantees full model reinspection, an oversized household-name alias
        becomes exact opaque name anchors plus an untrusted remainder in local
        memory. Offline/local-only callers keep those aliases fully opaque.
        """
        allow_unrelated = self.data["mode"] == "personal" and bool(self.data["unrelated"])
        if not allow_unrelated and not (reinspect_people and self.data["members"]):
            return payload
        cache = {}
        def text(value):
            parts, position, size = [], 0, 0
            for match in privacy.ALIAS_RE.finditer(value):
                alias = match[0]
                if alias not in cache:
                    try:
                        kind, original = _original(alias)
                        if allow_unrelated and self.unrelated_literal(original):
                            cache[alias] = original
                        elif reinspect_people and kind == "private_person" and self.protected_literal(original):
                            cache[alias] = self._prepare_person_alias(alias, original)
                        else:
                            cache[alias] = alias
                    except ScopeError:
                        cache[alias] = alias
                    except Exception:
                        raise privacy.PrivacyBlocked("vault_unavailable") from None
                replacement = cache[alias]
                prefix = value[position:match.start()]
                size += len(prefix)+len(replacement)
                if size > privacy.MAX_CHARS:
                    raise privacy.PrivacyBlocked("payload_too_large")
                parts.extend((prefix, replacement))
                position = match.end()
            if not parts:
                return value
            if size+len(value)-position > privacy.MAX_CHARS:
                raise privacy.PrivacyBlocked("payload_too_large")
            parts.append(value[position:])
            return "".join(parts)
        def visit(value):
            if isinstance(value, str):
                return text(value)
            if isinstance(value, list):
                return [visit(item) for item in value]
            if isinstance(value, dict):
                result = {}
                for key, item in value.items():
                    key = text(key) if isinstance(key, str) else key
                    if key in result:
                        raise privacy.PrivacyBlocked("unsupported_payload")
                    result[key] = visit(item)
                return result
            return value
        return visit(payload)

    def metadata(self):
        members = [{"id": m["id"], "role": m["role"], "name_count": len(m["names"]),
                    "identifier_count": sum(map(len, m["identifiers"].values()))} for m in self.data["members"]]
        return {"mode": self.data["mode"], "unknown_action": "mask", "revision": self.revision,
                "member_count": len(members), "members": members, "unrelated_count": len(self.data["unrelated"])}


def load():
    target = _file()
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if target.with_suffix(".required").exists():
            raise privacy.PrivacyBlocked("scope_unavailable") from None
        return Policy(copy.deepcopy(DEFAULT), "unset")
    except OSError:
        raise privacy.PrivacyBlocked("scope_unavailable") from None
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > MAX_BYTES*2:
                raise ValueError()
            encrypted = stream.read(MAX_BYTES*2+1)
        cipher, _ = _cipher()
        data = validate(json.loads(cipher.decrypt(encrypted)))
        return Policy(data, hashlib.sha256(encrypted).hexdigest())
    except Exception:
        raise privacy.PrivacyBlocked("scope_unavailable") from None


@contextmanager
def _update_lock():
    _cipher()  # Creates/checks the private directory before the lock file.
    fd = os.open(_file().with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _write(data):
    raw = json.dumps(data, ensure_ascii=False).encode()
    if len(raw) > MAX_BYTES:
        raise ScopeError("scope_invalid")
    cipher, _ = _cipher()
    encrypted = cipher.encrypt(raw)
    target = _file()
    # Once configured, a missing policy must not silently reset household rules.
    marker = os.open(target.with_suffix(".required"), os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    os.close(marker)
    temporary = target.with_name(".scope-"+secrets.token_hex(16))
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(encrypted)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return Policy(data, hashlib.sha256(encrypted).hexdigest())


def save(data, expected_revision):
    validated = validate(data)
    with _update_lock():
        if load().revision != expected_revision:
            raise ScopeError("scope_changed")
        return _write(validated).metadata()


def _original(alias):
    if not isinstance(alias, str) or not privacy.ALIAS_RE.fullmatch(alias):
        raise ScopeError("scope_invalid")
    with privacy._VAULT_LOCK:
        conn, cipher, key = privacy._vault()
        try:
            row = conn.execute("SELECT value FROM aliases WHERE alias=?", (alias,)).fetchone()
        finally:
            conn.close()
    if row is None:
        raise ScopeError("scope_entity_missing")
    return _decode_original(alias, row[0], cipher, key)


def _decode_original(alias, encrypted, cipher, key):
    if not isinstance(alias, str) or not privacy.ALIAS_RE.fullmatch(alias):
        raise ScopeError("scope_entity_invalid")
    try:
        value = cipher.decrypt(encrypted).decode()
    except Exception:
        raise ScopeError("scope_entity_invalid") from None
    label = alias[1:-1].rsplit("_", 1)[0].lower()
    digest = hmac.new(key, (label+"\0"+value).encode(), hashlib.sha256).hexdigest()[:20]
    if not hmac.compare_digest(alias, f"[{label.upper()}_{digest}]"):
        raise ScopeError("scope_entity_invalid")
    if len(value) > 2048 or any(kind == "secret" for _, _, kind in privacy.rule_spans(value)):
        raise ScopeError("scope_no_credentials")
    return label, value


def pending(*, before=0):
    if type(before) is not int or not 0 <= before <= 2**63-1:
        raise ScopeError("scope_invalid")
    policy = load()
    if not (paths.root()/"private/content-privacy/aliases.sqlite3").exists():
        return {"revision": policy.revision, "items": [], "next": None}
    with privacy._VAULT_LOCK:
        conn, _, _ = privacy._vault()
        try:
            rows = conn.execute("SELECT rowid,alias FROM aliases WHERE rowid<? ORDER BY rowid DESC LIMIT 100", (before or 2**63-1,)).fetchall()
        finally:
            conn.close()
    items, cursor = [], None
    for row_id, alias in rows:
        cursor = row_id
        try:
            label, value = _original(alias)
        except ScopeError:
            continue
        if not policy.protected_literal(value) and not policy.unrelated_literal(value):
            items.append({"alias": alias, "label": label, "characters": len(value)})
        if len(items) == 20:
            break
    return {"revision": policy.revision, "items": items, "next": cursor if rows and (len(items) == 20 or len(rows) == 100) else None}


def reveal(alias, revision):
    policy = load()
    if policy.revision != revision:
        raise ScopeError("scope_changed")
    label, value = _original(alias)
    return {"label": label, "value": value, "protected": policy.protected_literal(value)}


def confirm(alias, revision, action, member_id=""):
    if action not in {"unrelated", "member"}:
        raise ScopeError("scope_invalid")
    with _update_lock():
        policy = load()
        if policy.revision != revision:
            raise ScopeError("scope_changed")
        if policy.data["mode"] != "personal":
            raise ScopeError("scope_personal_setup_required")
        label, value = _original(alias)
        data = copy.deepcopy(policy.data)
        if action == "unrelated":
            if policy.protected_literal(value):
                raise ScopeError("scope_protected_conflict")
            if value not in data["unrelated"]:
                data["unrelated"].append(value)
        else:
            member = next((m for m in data["members"] if m["id"] == member_id), None)
            if member is None:
                raise ScopeError("scope_member_required")
            values = member["names"] if label == "private_person" else member["identifiers"].setdefault(label, [])
            if value not in values:
                values.append(value)
            data["unrelated"] = [v for v in data["unrelated"] if _canonical(v) != _canonical(value)]
        return _write(validate(data)).metadata()
