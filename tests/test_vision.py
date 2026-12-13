"""Fingerprint and pixel-diff tests (no screen capture needed)."""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image

from wincontrol_mcp import vision


def _png_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_fingerprint_is_stable_and_sensitive():
    img = Image.new("RGB", (20, 10), "black")
    assert vision.fingerprint(img) == vision.fingerprint(img.copy())
    changed = img.copy()
    changed.putpixel((0, 0), (255, 0, 0))
    assert vision.fingerprint(img) != vision.fingerprint(changed)


def test_diff_identical_is_zero():
    img = Image.new("RGB", (40, 30), "white")
    source = _data_url(img)
    result = vision.diff(source, source, threshold=16)
    assert result["changed_ratio"] == 0
    assert result["changed_pixels"] == 0
    assert result["bbox"] is None


def test_diff_bbox_and_ratio(tmp_path):
    before = Image.new("RGB", (100, 100), "black")
    after = before.copy()
    for y in range(20, 40):
        for x in range(10, 30):
            after.putpixel((x, y), (255, 255, 255))
    a = tmp_path / "a.png"
    b = tmp_path / "b.png"
    before.save(a)
    after.save(b)
    result = vision.diff(str(a), str(b), threshold=16)
    assert result["changed_pixels"] == 400
    assert result["changed_ratio"] == 0.04
    assert result["bbox"] == [10, 20, 30, 40]


def test_diff_threshold_filters_small_delta():
    before = Image.new("RGB", (10, 10), (100, 100, 100))
    after = Image.new("RGB", (10, 10), (110, 100, 100))  # delta 10
    assert vision.diff(_data_url(before), _data_url(after), threshold=16)["changed_ratio"] == 0
    assert vision.diff(_data_url(before), _data_url(after), threshold=5)["changed_ratio"] == 1


def test_diff_rejects_different_sizes():
    a = _data_url(Image.new("RGB", (10, 10), "black"))
    b = _data_url(Image.new("RGB", (10, 11), "black"))
    with pytest.raises(ValueError, match="sizes differ"):
        vision.diff(a, b)


def _data_url(img: Image.Image) -> str:
    return "data:image/png;base64," + base64.b64encode(_png_bytes(img)).decode()
