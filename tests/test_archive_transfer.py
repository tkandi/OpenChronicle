import hashlib
import os

import pytest
from cryptography.exceptions import InvalidTag

from openchronicle.capture import library, scheduler, transfer, wire


def test_authenticated_standalone_restore(ac_root, tmp_path, monkeypatch):
    monkeypatch.setattr(library, "RESERVE", 0)
    ac_root.chmod(0o700)
    (ac_root / ".offline-copy").write_bytes(b"isolated-v1\n")
    primary = {"image_base64": "A" * 2048}
    data = {"timestamp": "2026-02-03T10:11:12+08:00", "visible_text": "unique phrase",
            "screenshots": [primary], "screenshot": primary}
    a = scheduler._write_capture(data)
    b = scheduler._write_capture(dict(data, visible_text="second"))
    batch = {p.stem: hashlib.sha256(p.read_bytes()).hexdigest() for p in (a, b)}
    assert library.mirror_batch(ac_root, batch) == 2
    volume = tmp_path / "part"
    tmp_path.chmod(0o700)
    key = os.urandom(32)
    digest = transfer.export_volume(ac_root, list(batch), volume, key)
    raw = volume.read_bytes()
    assert b"unique phrase" not in raw and a.stem.encode() not in raw
    with pytest.raises(ValueError):
        transfer.export_volume(ac_root, list(batch), volume, key)
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(tmp_path / "empty"))
    destination = tmp_path / "independent"
    with pytest.raises(InvalidTag):
        transfer.restore_volume(volume, digest, destination, os.urandom(32))
    for bad in (raw[:-1], raw + b"!", raw[:-1] + bytes([raw[-1] ^ 1])):
        volume.write_bytes(bad)
        with pytest.raises(ValueError):
            transfer.restore_volume(volume, digest, destination, key)
        with pytest.raises((ValueError, InvalidTag)):
            transfer.restore_volume(volume, hashlib.sha256(bad).hexdigest(), destination, key)
        assert not destination.exists()
    volume.write_bytes(raw)
    assert transfer.restore_volume(volume, digest, destination, key) == 2
    with pytest.raises(ValueError):
        transfer.restore_volume(volume, digest, destination, key)
    assert not (tmp_path / "empty").exists()
    out = tmp_path / "legacy"
    assert transfer.restore_volume(volume, digest, out, key, legacy=True) == 2
    for path in (a, b):
        assert (destination / "capture-buffer" / path.name).read_bytes() == path.read_bytes()
        assert (out / "capture-buffer" / path.name).read_bytes() == wire.legacy(path.read_bytes())
