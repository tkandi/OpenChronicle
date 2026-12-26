import base64
import json
import os

import pytest

from openchronicle.capture import packing


def frame():
    images = [{"image_base64": base64.b64encode(os.urandom(i)).decode(), "order": i}
              for i in (2048, 1551)]
    return json.dumps({"screenshots": images, "screenshot": images[0],
                       "unknown": [1, "中文", True]}, indent=3, ensure_ascii=False).encode() + b"\r\n"


@pytest.mark.parametrize("raw", [frame(), b'{"x":1,"x":2}', b"x" * 50000,
                                 b'{"image_base64": "' + b"A" * 65 + b'"}',
                                 b'{"image_base64":"' + b"A"*65 + b'B=="}'])
def test_round_trip(raw):
    data = packing.pack("capture", raw)
    assert packing.unpack("capture", data) == raw
    assert packing.pack("capture", raw) == data
    for bad in (data[:-1], data + b"\0", data[:3], data[:4] + b"\xff"*4 + data[8:],
                data[:-1] + bytes([data[-1] ^ 1])):
        with pytest.raises(ValueError):
            packing.unpack("capture", bad)
    with pytest.raises(ValueError):
        packing.unpack("other", data)


def test_two_displays_store_primary_once():
    raw = frame()
    coded = packing.pack("capture", raw)
    assert coded.startswith(b"OC1I")
    assert len(coded) < .60 * len(raw)
    assert packing.unpack("capture", coded) == raw


def test_no_oversize_inflation(monkeypatch):
    frame = packing.pack("small", b"x" * 100000)
    monkeypatch.setattr(packing, "LIMIT", 512)
    with pytest.raises(ValueError):
        packing.unpack("small", frame)
    with pytest.raises(ValueError):
        packing.pack("small", b"x" * 1000)
