"""Build square FUTERA covers from the photo selected for a news story."""

from __future__ import annotations

import asyncio
import io
import logging
import re
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from .cards import _open, _vertical_fade, brand_font, score_font
from .sources import SOURCE_BY_KEY
from .storage import NewsRecord
from .textutil import fold, truncate

log = logging.getLogger(__name__)

ASSETS = Path(__file__).resolve().parent / "assets"
SIZE = 1200
INK = (9, 13, 24)
RED = (234, 13, 48)
WHITE = (248, 249, 252)
PHOTO_HEIGHT = 900


def _read_asset(path: Path) -> bytes | None:
    try:
        return path.read_bytes() if path.is_file() else None
    except OSError:
        log.warning("Не удалось открыть файл обложки %s", path.name)
        return None


def _named_art(directory: Path, title: str) -> bytes | None:
    """Pick a supplied asset only when a single complete name occurs in the source title."""
    if not directory.is_dir():
        return None
    text = " ".join(re.findall(r"\w+", fold(title)))
    paths = []
    for path in directory.glob("*.png"):
        name = " ".join(re.findall(r"\w+", fold(path.stem)))
        if name and f" {name} " in f" {text} ":
            paths.append(path)
    return _read_asset(paths[0]) if len(paths) == 1 else None


def _fit_label(text: str, font_factory, size: int, max_width: int) -> ImageFont.FreeTypeFont:
    font = font_factory(size)
    width = font.getlength(text)
    return font_factory(max(1, int(size * max_width / width))) if width > max_width else font


def _headline_layout(text: str, width: int) -> tuple[list[str], ImageFont.FreeTypeFont]:
    # Emoji are already visible in the Telegram caption; the cover uses the supplied font.
    text = "".join(char for char in text if unicodedata.category(char) not in {"So", "Sk"}
                   and char not in "\u200d\ufe0e\ufe0f")
    clean = re.sub(r'^[^\w«„“"]+', "", " ".join(text.split())).upper()
    words = truncate(clean or "ФУТБОЛЬНЫЕ НОВОСТИ", 155).split()
    # Give a two-line headline priority over a larger three-line headline.
    two_lines = [(" ".join(words[:split]), " ".join(words[split:]))
                 for split in range(1, len(words))]
    joined = " ".join(words)
    for size in range(72, 49, -2):
        font = score_font(size)
        if font.getlength(joined) <= width:
            return [joined], font
        if two_lines:
            pair = min(two_lines, key=lambda row: max(font.getlength(line) for line in row))
            if all(font.getlength(line) <= width for line in pair):
                return list(pair), font
    for size in range(72, 33, -2):
        font = score_font(size)
        lines: list[str] = []
        line = ""
        for word in words:
            candidate = f"{line} {word}" if line else word
            if line and font.getlength(candidate) > width:
                lines.append(line)
                line = word
            else:
                line = candidate
        lines.append(line)
        if len(lines) <= 3 and all(font.getlength(row) <= width for row in lines):
            return lines, font
    return [joined], _fit_label(joined, score_font, 34, width)


def render_news_cover(headline: str, source: str, brand: str, *, photo: bytes,
                      logo: bytes | None = None, badge: bytes | None = None) -> bytes | None:
    picture = _open(photo)
    if picture is None:
        return None
    canvas = Image.new("RGBA", (SIZE, SIZE), INK + (255,))
    hero_box = (SIZE, PHOTO_HEIGHT)
    if picture.width * PHOTO_HEIGHT > picture.height * SIZE:
        # Keep the full width of a landscape photo, including people near the edges.
        backdrop = ImageOps.fit(picture, hero_box).filter(ImageFilter.GaussianBlur(44))
        canvas.alpha_composite(backdrop)
        foreground = ImageOps.contain(picture, hero_box, Image.Resampling.LANCZOS)
        top = _vertical_fade(foreground.size, 0, 32, INK).getchannel("A")
        bottom = _vertical_fade(foreground.size, foreground.height - 110, foreground.height - 1,
                                INK, reverse=True).getchannel("A")
        foreground.putalpha(ImageChops.darker(top, bottom))
        canvas.alpha_composite(foreground, (0, min(65, (PHOTO_HEIGHT - foreground.height) // 2)))
    else:
        canvas.alpha_composite(ImageOps.fit(picture, hero_box, Image.Resampling.LANCZOS,
                                           centering=(0.5, 0.25)))
    crest = _open(badge)
    if crest is not None:
        crest.thumbnail((310, 310), Image.Resampling.LANCZOS)
        canvas.alpha_composite(crest, (1120 - crest.width, 220))
    canvas.alpha_composite(_vertical_fade(canvas.size, 600, PHOTO_HEIGHT, INK))
    canvas.alpha_composite(_vertical_fade((SIZE, 190), 0, 190, INK, reverse=True, max_alpha=205))
    draw = ImageDraw.Draw(canvas)
    brand_logo = _open(logo)
    if brand_logo is not None:
        brand_logo.thumbnail((300, 76), Image.Resampling.LANCZOS)
        canvas.alpha_composite(brand_logo, (56, 34))
    else:
        label = (brand.strip() or "FUTERA").upper()
        draw.text((56, 69), label, font=_fit_label(label, brand_font, 48, 500),
                  fill=WHITE, anchor="lm")

    lines, font = _headline_layout(headline, SIZE - 120)
    step = font.size + 9
    first = 914 + (2 - len(lines)) * step // 2
    for index, line in enumerate(lines):
        draw.text((60, first + index * step), line, font=font, fill=WHITE, anchor="ls")

    draw.rectangle((0, 1072, SIZE, 1138), fill=RED)
    label = source.strip().upper() or "ФУТБОЛЬНЫЕ НОВОСТИ"
    draw.text((SIZE // 2, 1105), label, font=_fit_label(label, score_font, 36, SIZE - 112),
              fill=WHITE, anchor="mm")
    output = io.BytesIO()
    canvas.convert("RGB").save(output, "JPEG", quality=92, optimize=True)
    return output.getvalue()


class NewsCoverMaker:
    def __init__(self, *, brand: str, assets: Path = ASSETS) -> None:
        self._brand = brand
        self._assets = assets
        self._logo = _read_asset(assets / "brand.png")

    async def make(self, record: NewsRecord, headline: str, photo: bytes) -> bytes | None:
        source = SOURCE_BY_KEY.get(record.source)
        name = source.name if source else urlsplit(record.url).hostname or "Футбольные новости"

        def render() -> bytes | None:
            badge = _named_art(self._assets / "news-badges", record.title)
            return render_news_cover(headline or record.title, name, self._brand,
                                     photo=photo, logo=self._logo, badge=badge)

        return await asyncio.to_thread(render)
