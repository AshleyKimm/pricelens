"""Profile pictures (Layer 6): any real image in, a clean 256x256 JPEG out.

Re-encoding with Pillow does three jobs: it refuses anything that isn't an image (a renamed script, an HTML file),
it caps the size, and it drops all metadata, including the GPS location phones put in photos. Stored by the hash
of the cleaned file, so the URL changes when the picture does (no stale cached avatar).
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

MAX_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 40_000_000          # refuse "decompression bombs": tiny files that expand to huge images
SIZE = 256


class AvatarError(ValueError):
    pass


def _open(data: bytes) -> Image.Image:
    """Decode an upload safely into an upright RGB image, or raise AvatarError with a readable reason."""
    if not data:
        raise AvatarError("choose a picture first")
    if len(data) > MAX_BYTES:
        raise AvatarError("that picture is over 5 MB")
    try:
        with Image.open(io.BytesIO(data)) as probe:
            if probe.width * probe.height > MAX_PIXELS:
                raise AvatarError("that picture is too large")
            probe.verify()                                   # structural check, before decoding pixels
        with Image.open(io.BytesIO(data)) as im:
            im = ImageOps.exif_transpose(im)                 # phone photos: honour the rotation flag, then drop it
            return im.convert("RGB")
    except AvatarError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        raise AvatarError("that file isn't a picture Pillow can read (try a JPEG or PNG)")


def _jpeg(im: Image.Image) -> bytes:
    out = io.BytesIO()
    im.save(out, "JPEG", quality=88, optimize=True)          # no exif= argument: nothing carried over
    return out.getvalue()


def clean(data: bytes) -> bytes:
    """A profile picture: validated, centre-cropped to a 256x256 square, re-encoded without metadata."""
    return _jpeg(ImageOps.fit(_open(data), (SIZE, SIZE), Image.LANCZOS))


PHOTO_MAX = 1280


def photo(data: bytes) -> bytes:
    """A post or recipe photo (Layer 7): same checks, keeps its shape, long side at most 1280 px."""
    im = _open(data)
    im.thumbnail((PHOTO_MAX, PHOTO_MAX), Image.LANCZOS)
    return _jpeg(im)


def save(data: bytes, folder: Path) -> str:
    """Store a cleaned picture by its hash; returns the hash."""
    sha = hashlib.sha256(data).hexdigest()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{sha}.jpg"
    if not path.exists():
        path.write_bytes(data)
    return sha


PALETTE = ((91, 80, 240), (8, 145, 178), (217, 70, 143), (217, 119, 6), (6, 122, 85), (196, 40, 47))


def generated(initial: str, slot: int) -> bytes:
    """A simple picture for the demo's fake users: a colour gradient with an initial. Deterministic."""
    top = PALETTE[slot % len(PALETTE)]
    bottom = PALETTE[(slot + 1) % len(PALETTE)]
    im = Image.new("RGB", (SIZE, SIZE))
    draw = ImageDraw.Draw(im)
    for y in range(SIZE):
        t = y / (SIZE - 1)
        draw.line([(0, y), (SIZE, y)], fill=tuple(round(a + (b - a) * t) for a, b in zip(top, bottom)))
    font = ImageFont.load_default(size=128)
    draw.text((SIZE / 2, SIZE / 2), initial.upper()[:1], font=font, fill=(255, 255, 255), anchor="mm")
    out = io.BytesIO()
    im.save(out, "JPEG", quality=90)
    return out.getvalue()
