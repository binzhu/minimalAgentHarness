"""HEIC/HEIF: the phone-camera format the model backends cannot read.

An iPhone shoots HEIC by default, and the page now uploads images byte for
byte (no canvas re-encode), so the conversion has a home on this side. A HEIC
is decoded once at upload time and stored as JPEG at the original resolution —
quality 92, no downscale — so what arrives is what the model sees, and every
window can render `/image/<id>` without special-casing the format.

The size cap is checked against the bytes that arrived, not the converted
ones: the sender's limit is on their file.
"""

from __future__ import annotations

import io

from .protocol import AttachmentError

# ISO-BMFF brands that mean "this is HEIF". `mif1`/`msf1` are generic image
# containers and are not listed on purpose — an AVIF or a raw container that
# happens to sit next to a HEIC brand is still refused, not guessed at.
_HEIF_BRANDS = (
    b"heic", b"heix", b"hevc", b"hevx",   # still-image sequences
    b"heim", b"heis",                      # image sequences
    b"hevm", b"hevs",                      # volume-contained sequences
    b"heca", b"hecs", b"hecp", b"hech",   # coded attribute slices
)

# Registered lazily: the opener costs nothing on a server that never sees a
# HEIC, and importing pillow_heif at startup would make it a hard dependency
# of every boot instead of of this one path.
_registered = False


def is_heic(data: bytes) -> bool:
    """Magic-byte check, like every other format here — not the label."""
    if len(data) < 12 or data[4:8] != b"ftyp":
        return False
    window = data[8:24]
    return any(brand in window for brand in _HEIF_BRANDS)


def to_jpeg(data: bytes, quality: int = 92) -> bytes:
    """Decode a HEIC and re-encode it as JPEG, pixels unchanged.

    Alpha is composited onto white: JPEG has no alpha channel, and dropping it
    silently would turn a transparent logo into black.
    """
    global _registered
    try:
        import pillow_heif
        from PIL import Image
    except ImportError:
        raise AttachmentError(
            "this HEIC image cannot be read here: the server has no HEIC "
            "support installed (pip install pillow-heif)") from None
    if not _registered:
        pillow_heif.register_heif_opener()
        _registered = True
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        raise AttachmentError("could not decode that HEIC image") from None
    if img.mode in ("RGBA", "LA", "PA"):
        img = img.convert("RGBA")
        background = Image.new("RGBA", img.size, (255, 255, 255, 255))
        img = Image.alpha_composite(background, img)
    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=quality)
    return out.getvalue()