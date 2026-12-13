"""Image fingerprinting and pixel-diff helpers (Pillow only)."""

from __future__ import annotations

import base64
import hashlib
import io
import os

from PIL import Image, ImageChops


def fingerprint(img: Image.Image) -> str:
    """Stable sha256 of the RGB pixels plus the image size."""
    rgb = img.convert("RGB")
    digest = hashlib.sha256()
    digest.update(f"{rgb.width}x{rgb.height}:".encode("ascii"))
    digest.update(rgb.tobytes())
    return digest.hexdigest()


def load_image(source: str) -> Image.Image:
    """Load an image from an absolute path, a data: URL, or raw base64."""
    src = (source or "").strip()
    if not src:
        raise ValueError("empty image source; pass a file path, data: URL, or base64 image")
    if src.startswith("data:"):
        _, _, payload = src.partition(",")
        try:
            raw = base64.b64decode(payload, validate=True)
            return Image.open(io.BytesIO(raw))
        except Exception as exc:
            raise ValueError(f"cannot decode data: URL image: {exc}") from exc
    if os.path.isfile(src):
        try:
            return Image.open(src)
        except Exception as exc:
            raise ValueError(f"cannot open image file {src!r}: {exc}") from exc
    try:
        raw = base64.b64decode(src, validate=True)
        return Image.open(io.BytesIO(raw))
    except Exception as exc:
        raise ValueError(
            f"cannot read image source {src[:80]!r}; pass an absolute file path, "
            "data: URL, or base64 image"
        ) from exc


def diff(a: str, b: str, threshold: int = 16) -> dict:
    """Per-pixel diff of two images; returns changed ratio and union bbox.

    A pixel counts as changed when the largest RGB channel delta exceeds
    ``threshold`` (0-254). ``bbox`` is [left, top, right, bottom] in image
    pixels, or None when nothing changed.
    """
    threshold = max(0, min(int(threshold), 254))
    img_a = load_image(a).convert("RGB")
    img_b = load_image(b).convert("RGB")
    if img_a.size != img_b.size:
        raise ValueError(
            f"image sizes differ: {img_a.size[0]}x{img_a.size[1]} vs "
            f"{img_b.size[0]}x{img_b.size[1]}; capture both with the same region "
            "and max_side"
        )
    width, height = img_a.size
    total = width * height
    delta = ImageChops.difference(img_a, img_b)
    red, green, blue = delta.split()
    largest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    # 0 stays 0; values above threshold become 255, so histogram()[0] is unchanged.
    mask = largest.point([0] * (threshold + 1) + [255] * (255 - threshold))
    histogram = mask.histogram()
    changed = total - histogram[0]
    bbox = mask.getbbox()
    mean = sum(i * count for i, count in enumerate(largest.histogram())) / total
    return {
        "changed_ratio": round(changed / total, 4),
        "changed_pixels": changed,
        "total_pixels": total,
        "bbox": list(bbox) if bbox else None,
        "size": [width, height],
        "threshold": threshold,
        "mean_abs_diff": round(mean, 2),
    }
