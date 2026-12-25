import pytest

from openchronicle import recovery


def test_unmarked_or_unbound_copy_fails(ac_root, monkeypatch):
    ac_root.chmod(0o700)
    (ac_root / "index.db").touch()
    with pytest.raises(FileNotFoundError):
        recovery.execute(ac_root, "migrate", timezone="UTC")
    (ac_root / ".offline-copy").write_bytes(b"isolated-v1\n")
    with pytest.raises(ValueError):
        recovery.execute(ac_root, "migrate")
    with pytest.raises(ValueError):
        recovery.execute(ac_root, "resolve-floor")
    monkeypatch.delenv("OPENCHRONICLE_ROOT")
    with pytest.raises(ValueError):
        recovery.execute(ac_root, "migrate", timezone="UTC")


def test_dispatcher_migrates_without_replay(ac_root, monkeypatch):
    from openchronicle import queue_guard, queue_evidence
    from openchronicle.capture import catalog
    from openchronicle.store import reconcile
    ac_root.chmod(0o700)
    (ac_root / "index.db").touch()
    (ac_root / ".offline-copy").write_bytes(b"isolated-v1\n")
    calls = []
    monkeypatch.setattr(queue_guard, "isolate", lambda root: calls.append("hold"))
    monkeypatch.setattr(queue_evidence, "correlate", lambda root, z: calls.append(z))
    monkeypatch.setattr(reconcile, "reconcile", lambda root: calls.append("memory"))
    monkeypatch.setattr(catalog, "inventory", lambda root: calls.append("inventory"))
    recovery.execute(ac_root, "migrate", timezone="UTC")
    assert calls == ["hold", "UTC", "memory", "inventory"]
