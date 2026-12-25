"""Opt-in OpenChronicle transport headers for the local durable queue."""

import hashlib
import json
import os
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


def selected(base):
    expected = os.environ.get("PA_OC_QUEUE_URL", "http://127.0.0.1:18747/v1").rstrip("/")
    if not expected or (base or "").rstrip("/") != expected:
        return False
    url = urlsplit(expected)
    if (url.scheme != "http" or url.hostname != "127.0.0.1" or url.port is None or url.path != "/v1"
            or url.username or url.password or url.query or url.fragment):
        raise ValueError("The durable OpenChronicle queue must be on local loopback")
    return True


def add_headers(kwargs, stage, revision):
    if not selected(kwargs.get("api_base")):
        return
    scope = revision or "off"
    request = {k: v for k, v in kwargs.items() if k not in ("api_base", "api_key", "extra_headers")}
    identity = json.dumps({"stage": stage, "scope": scope, "request": request}, ensure_ascii=False,
                          sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    kwargs["extra_headers"] = {**kwargs.get("extra_headers", {}), "X-OC-Privacy-Revision": scope,
                               "Idempotency-Key": hashlib.sha256(identity).hexdigest()}


def probe(base, key, timeout):
    # Watch the upstream catalogue without inserting a model request into the durable backlog.
    headers = {"Authorization": "Bearer " + key} if key else {}
    request = Request(base.rstrip("/") + "/models", headers=headers)
    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None
    with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=timeout) as response:
        items = json.load(response).get("data", [])
    return any(m.get("id") == "pa-agent" for m in items)
