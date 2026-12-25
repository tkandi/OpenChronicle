"""Private server-to-server management; remote credentials never reach a browser."""
from __future__ import annotations

import os
import re
import stat
from urllib.parse import urlsplit

import httpx

from . import paths


class AdminUnavailable(RuntimeError):
    pass


def request(cfg, operation: str, *, action: str | None = None) -> dict:
    endpoint = getattr(cfg.capture, "content_privacy_endpoint", "")
    url = urlsplit(endpoint)
    if url.scheme != "https" or not url.hostname or not url.hostname.endswith(".ts.net") or url.username or url.password or url.port not in (None, 443, 8443):
        raise AdminUnavailable("management_not_configured")
    if operation not in {"status", "control"} or (action is not None and action not in {"start", "stop", "restart"}):
        raise AdminUnavailable("invalid_operation")
    key = paths.root() / "private/content-privacy/remote-admin-token"
    try:
        info = key.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise AdminUnavailable("management_credentials_unavailable")
        token = key.read_text().strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
            raise AdminUnavailable("management_credentials_unavailable")
        target = f"https://{url.netloc}/admin/v1/{operation}"
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=8) as client:
            response = client.post(target, json={"action": action} if action else {}, headers={"Authorization": "Bearer " + token})
        if response.status_code != 200 or len(response.content) > 64_000:
            raise AdminUnavailable("management_unavailable")
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise AdminUnavailable("management_unavailable")
        return payload
    except AdminUnavailable:
        raise
    except Exception:
        raise AdminUnavailable("management_unavailable") from None
