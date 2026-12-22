"""Compare same-sized local Chrome captures without disclosing pixels to the model."""

from __future__ import annotations

from io import BytesIO

from .state import MissionError


def compare(before: bytes, after: bytes, size: tuple[int, int], limit: int | None):
    from PIL import Image, ImageChops, ImageOps

    if size not in ((1280, 800), (390, 844)):
        raise MissionError("Ogiltig skärmstorlek för bildjämförelse.")
    try:
        with (
            Image.open(BytesIO(before), formats=["PNG"]) as first,
            Image.open(BytesIO(after), formats=["PNG"]) as last,
        ):
            if first.size != size or last.size != size:
                raise MissionError("Bildernas mått skiljer sig från skärmstorleken.")
            current = last.convert("RGB")
            red, green, blue = ImageChops.difference(first.convert("RGB"), current).split()
    except (OSError, Image.DecompressionBombError):
        raise MissionError("Skärmbilderna kunde inte jämföras.") from None
    peak = ImageChops.lighter(red, ImageChops.lighter(green, blue))
    # A small channel tolerance suppresses antialiasing noise. Enforce the
    # percentage against exact counts, independently of display rounding.
    mask = peak.point([0] * 16 + [255] * 240)
    count = mask.histogram()[255]
    total = size[0] * size[1]
    stats = dict(
        pixels=count,
        total=total,
        percent=round(100 * count / total, 4),
        bounds=mask.getbbox(),
        within_limit=limit is None or count * 100 <= limit * total,
    )
    if not count:
        return stats, None
    overlay = ImageOps.grayscale(current).convert("RGB")
    overlay.paste((225, 23, 96), mask=mask)
    output = BytesIO()
    overlay.save(output, format="PNG")
    return stats, output.getvalue()
