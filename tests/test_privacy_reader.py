from __future__ import annotations

import hashlib
import json
import sqlite3
import time

import pytest
from mcp.server import MCPServer
from starlette.testclient import TestClient

from openchronicle import content_privacy as privacy
from openchronicle import paths, privacy_audit, privacy_console, privacy_reader
from openchronicle.config import CaptureConfig, Config
from openchronicle.store import fts
from openchronicle.timeline import store as timeline_store


@pytest.fixture
def reader(ac_root, monkeypatch):
    cfg = Config(capture=CaptureConfig(content_privacy_enabled=True))
    monkeypatch.setattr(privacy, "_rpc", lambda *a, **kw: pytest.fail("reader must never contact a model"))
    name = privacy._alias("private_person", "SYNTHETIC Alice Example")
    phone = privacy._alias("private_phone", "13800138000")
    unknown = "[PRIVATE_PERSON_" + "0"*20 + "]"
    body = f"{name} will contact {phone}. Credentials: [SECRET]. Unknown: {unknown}"
    with fts.cursor() as conn:
        fts.insert_entry(conn, id="20261009-1200-aabbcc", path="event-SYNTHETIC-Alice.md", prefix="event", timestamp="2026-10-09T12:00:00+08:00", tags="session", content=body)
        fts.insert_entry(conn, id="20261009-1201-abcabc", path="person-SYNTHETIC-Alice.md", prefix="person", timestamp="2026-10-09T12:01:00+08:00", tags="", content=body)
        fts.insert_entry(conn, id="20261009-1202-abcdef", path="event-old.md", prefix="event", timestamp="2026-10-09T12:02:00+08:00", tags="", content="OLD_PRIVATE_BODY", superseded=1)
        timeline_store.ensure_schema(conn)
        conn.execute("INSERT INTO timeline_blocks VALUES (?,?,?,?,?,?,?,?)", ("tlb-synthetic", "2026-10-09T12:00:00+08:00", "2026-10-09T12:01:00+08:00", "Asia/Shanghai", json.dumps([body]), "[]", 1, "2026-10-09T12:01:00+08:00"))
    server=MCPServer("reader-test")
    privacy_console.register(server,cfg)
    app=server.streamable_http_app(stateless_http=True)
    with TestClient(app,base_url=privacy_console.origin(cfg),client=("127.0.0.1",12345)) as client:
        yield cfg,client,body,app


def login(cfg, client):
    grant=privacy_console.open_url(cfg).split("#grant=",1)[1]
    response=client.post("/privacy/api/login",json={"grant":grant},headers={"Origin":privacy_console.origin(cfg)})
    assert response.status_code==200
    return {"Origin":privacy_console.origin(cfg),"X-OC-CSRF":response.json()["csrf"]}


def open_first(client, headers, kind="summary"):
    listing=client.get("/privacy/api/reader",params={"kind":kind}).json()
    assert len(listing["items"])==1
    assert "SYNTHETIC Alice" not in json.dumps(listing)
    assert all(set(item)=={"ref","kind","time","chars","readable"} for item in listing["items"])
    response=client.post("/privacy/api/reader/open",json={"ref":listing["items"][0]["ref"]},headers=headers)
    assert response.status_code==200
    return response.json(),listing["items"][0]["ref"]


@pytest.mark.parametrize("kind",["summary","timeline","memory"])
def test_local_reveal_leaves_index_and_audit_sanitized(reader,kind):
    cfg,client,body,_=reader
    headers=login(cfg,client)
    before=hashlib.sha256(paths.index_db().read_bytes()).hexdigest()
    opened,_=open_first(client,headers,kind)
    assert "SYNTHETIC Alice Example" not in opened["body"] and "13800138000" not in opened["body"]
    result=client.post("/privacy/api/reader/reveal",json={"token":opened["reveal_token"]},headers=headers)
    assert result.status_code==200
    revealed=result.json()
    assert "SYNTHETIC Alice Example" in revealed["body"] and "13800138000" in revealed["body"]
    assert "[SECRET]" in revealed["body"] and revealed["unresolved"]==1 and revealed["restored"]==2
    assert revealed["visible_seconds"]==30 and result.headers["cache-control"]=="no-store"
    assert result.headers["cross-origin-resource-policy"]=="same-origin"
    assert hashlib.sha256(paths.index_db().read_bytes()).hexdigest()==before
    assert privacy.sanitize_payload(revealed["body"],cfg,_local_only=True)==opened["body"]
    audit=json.dumps(privacy_audit.history())
    for secret in ("SYNTHETIC Alice Example","13800138000",body,opened["body"]):
        assert secret not in audit
    assert all(x["component"]=="rules" for x in privacy_audit.history()["items"])


def test_reveal_requires_current_local_session_csrf_and_record_handle(reader):
    cfg,client,_,_=reader
    assert client.get("/privacy/api/reader").status_code==401
    assert client.post("/privacy/api/reader/reveal",json={"text":"anything"}).status_code==401
    headers=login(cfg,client)
    opened,ref=open_first(client,headers)
    assert client.post("/privacy/api/reader/open",json={"ref":ref}).status_code==403
    assert client.post("/privacy/api/reader/reveal",json={"token":opened["reveal_token"]}).status_code==403
    assert client.post("/privacy/api/reader/reveal",json={"text":"anything"},headers=headers).status_code==400
    assert client.post("/privacy/api/reader/reveal",json={"token":ref},headers=headers).status_code==409
    assert client.post("/privacy/api/reader/reveal",json={"token":opened["reveal_token"][:-1]+"x"},headers=headers).status_code==409
    assert client.post("/privacy/api/reader/reveal",json={"token":opened["reveal_token"]},headers={**headers,"Origin":"https://outside.invalid"}).status_code==403
    client.cookies.clear()
    other=login(cfg,client)
    assert client.post("/privacy/api/reader/reveal",json={"token":opened["reveal_token"]},headers=other).status_code==409


def test_reveal_refuses_changed_or_deleted_records(reader):
    cfg,client,_,_=reader
    headers=login(cfg,client)
    opened,_=open_first(client,headers)
    with fts.cursor() as conn:
        conn.execute("UPDATE entries SET content=content||' updated' WHERE id=?",("20261009-1200-aabbcc",))
    response=client.post("/privacy/api/reader/reveal",json={"token":opened["reveal_token"]},headers=headers)
    assert response.status_code==409 and response.json()["error"]=="reader_record_changed"
    with fts.cursor() as conn:
        conn.execute("DELETE FROM entries WHERE id=?",("20261009-1200-aabbcc",))
    assert client.post("/privacy/api/reader/reveal",json={"token":opened["reveal_token"]},headers=headers).status_code==404


def test_reference_expiry_purpose_and_no_arbitrary_path(reader):
    cfg,client,_,_=reader
    login(cfg,client)
    assert client.get("/privacy/api/reader",params={"kind":"../../private"}).status_code==400
    key=b"synthetic-key"
    expired=privacy_reader._sign({"purpose":"open","kind":"memory","id":"test","expires":time.time()-1},key)
    with pytest.raises(privacy_reader.ReaderUnavailable,match="reader_reference_expired"):
        privacy_reader.open_record(expired,cfg,key=key)
    cfg.capture.content_privacy_enabled=False
    assert client.get("/privacy/api/reader").status_code==403


def test_legacy_badly_labelled_credentials_stay_hidden_and_html_is_only_text(ac_root):
    bad=privacy._alias("private_person","sk-"+"syntheticcredential"*4)
    html=privacy._alias("private_person","<b>SYNTHETIC Alice</b>")
    text,count,missing=privacy.restore_for_local_display(f"{bad} {html} 接口密钥：[SECRET]")
    assert "syntheticcredential" not in text and "[SECRET]" in text
    assert "<b>SYNTHETIC Alice</b>" in text and count==2 and missing==0
    assert text.endswith("接口密钥：[SECRET]") and "[SECRET]]" not in text


def test_display_expansion_is_bounded_and_bad_mapping_fails_closed(ac_root):
    alias=privacy._alias("private_person","A"*1000)
    with pytest.raises(privacy.PrivacyBlocked) as error:
        privacy.restore_for_local_display(alias*200)
    assert error.value.code=="payload_too_large"
    conn,cipher,_=privacy._vault()
    with conn:
        conn.execute("UPDATE aliases SET value=? WHERE alias=?",(cipher.encrypt(b"incorrect mapping"),alias))
    conn.close()
    with pytest.raises(privacy.PrivacyBlocked) as error:
        privacy.restore_for_local_display(alias)
    assert error.value.code=="vault_unavailable"


def test_unreadable_database_errors_do_not_echo_body_or_path(reader,monkeypatch):
    cfg,client,_,_=reader
    headers=login(cfg,client)
    opened,_=open_first(client,headers)
    def broken(*a):
        raise sqlite3.OperationalError("SYNTHETIC_PRIVATE_ERROR_BODY")
    monkeypatch.setattr(privacy_reader,"_load",broken)
    result=client.post("/privacy/api/reader/reveal",json={"token":opened["reveal_token"]},headers=headers)
    assert result.status_code==503 and "PRIVATE_ERROR" not in result.text
