"""One competition's match day as a FUTERA card: fixtures with kickoff times, live scores
and results.

The tournament's name is the big title (its logo beside it), the weekday, date and stage
below; every match is a row of two team panels, two crest tiles and a time / score box in
the middle. One card per competition, so each can be posted to the channel on its own.

Everything here is synchronous and CPU-bound: call it through ``asyncio.to_thread``.
"""

from __future__ import annotations

import io
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, tzinfo
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageOps

from .cards import (
    FUTERA_INK, FUTERA_RED, FUTERA_WHITE, _contain, _fit_label, _open, _paste_center,
    _vertical_fade, brand_font, condensed, score_font,
)
from .config import MOSCOW_TZ
from .espn import Match
from .render import _score, format_day, stage_label, team_name, unplayed_label, weekday

WIDTH = 1200
MARGIN = 56
HEADER = 304  # the first row starts here
FOOTER = 92
CENTER_WIDTH = 176
TILE_GAP = 8
LOGO_TILE = 118  # the tournament logo's tile in the top-right corner
SS = 3  # supersampling for rounded shapes (Pillow draws them without antialiasing)

ASSETS = Path(__file__).resolve().parent / "assets"
BACKGROUNDS = ASSETS / "day-backgrounds"  # optional <league key>.jpg / .png per competition
WHITE = (255, 255, 255)

RGB = tuple[int, int, int]


def _mix(a: RGB, b: RGB, t: float) -> RGB:
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class Theme:
    """A competition's colours: every card of one tournament looks like a series."""

    base: RGB  # background
    glow: RGB  # the big light in the top-right corner
    glow2: RGB  # a softer light in the bottom-left corner
    accent: RGB  # subtitle, panel stripes, live marks
    score: RGB  # the box of a finished match
    pattern: str = "pitch"  # "pitch" | "stars"

    @property
    def panel(self) -> RGB:
        return _mix(self.base, WHITE, 0.05)

    @property
    def panel_top(self) -> RGB:
        return _mix(_mix(self.base, WHITE, 0.08), self.glow, 0.16)

    @property
    def line(self) -> RGB:
        return _mix(_mix(self.base, WHITE, 0.14), self.glow, 0.3)

    @property
    def tile(self) -> RGB:
        return _mix(self.base, WHITE, 0.08)

    @property
    def tile_line(self) -> RGB:
        return _mix(_mix(self.base, WHITE, 0.22), self.glow, 0.35)

    @property
    def muted(self) -> RGB:
        return _mix((176, 184, 200), self.accent, 0.18)

    @property
    def live(self) -> RGB:
        return _mix(self.base, self.score, 0.32)


FUTERA_THEME = Theme(base=FUTERA_INK, glow=(157, 13, 47), glow2=(120, 10, 38),
                     accent=(255, 82, 108), score=FUTERA_RED)
THEMES: dict[str, Theme] = {
    "ucl": Theme(base=(5, 8, 32), glow=(38, 56, 200), glow2=(0, 110, 255),
                 accent=(125, 200, 255), score=(36, 78, 220), pattern="stars"),
    "uel": Theme(base=(13, 9, 6), glow=(255, 105, 0), glow2=(190, 55, 0),
                 accent=(255, 152, 52), score=(236, 98, 0)),
    "uecl": Theme(base=(3, 16, 11), glow=(0, 200, 95), glow2=(0, 120, 70),
                  accent=(70, 235, 140), score=(0, 160, 82)),
    "unl": Theme(base=(4, 14, 28), glow=(0, 150, 200), glow2=(30, 190, 120),
                 accent=(92, 226, 212), score=(0, 132, 168)),
    "epl": Theme(base=(20, 4, 30), glow=(132, 30, 205), glow2=(0, 190, 115),
                 accent=(0, 255, 140), score=(112, 24, 168)),
    "laliga": Theme(base=(22, 8, 4), glow=(255, 85, 20), glow2=(215, 30, 40),
                    accent=(255, 166, 72), score=(230, 78, 18)),
    "bundesliga": Theme(base=(20, 5, 7), glow=(215, 10, 30), glow2=(110, 0, 20),
                        accent=(255, 98, 108), score=(205, 14, 36)),
    "seriea": Theme(base=(3, 12, 30), glow=(0, 120, 255), glow2=(0, 195, 230),
                    accent=(92, 186, 255), score=(0, 104, 226)),
    "ligue1": Theme(base=(6, 10, 26), glow=(44, 72, 192), glow2=(235, 185, 30),
                    accent=(255, 206, 72), score=(196, 142, 12)),
}


@dataclass(frozen=True, slots=True)
class Layout:
    """Row geometry: roomy for a few matches, compact for a long European evening."""

    row: int
    gap: int
    tile: int  # crest tiles are a little taller than the row
    crest: int
    name: int  # team name font size
    time: int  # kickoff / score font size

    @property
    def step(self) -> int:
        return self.row + self.gap


ROOMY = Layout(row=84, gap=16, tile=98, crest=66, name=40, time=48)
COMPACT = Layout(row=68, gap=12, tile=80, crest=54, name=34, time=40)
COMPACT_FROM = 11  # matches on one card from which the compact rows are used


def _layout(count: int) -> Layout:
    return COMPACT if count >= COMPACT_FROM else ROOMY


def _columns(layout: Layout) -> dict[str, tuple[int, int]]:
    """Left and right x of each part of a row."""
    center_left = (WIDTH - CENTER_WIDTH) // 2
    center_right = center_left + CENTER_WIDTH
    home_tile = (center_left - TILE_GAP - layout.tile, center_left - TILE_GAP)
    away_tile = (center_right + TILE_GAP, center_right + TILE_GAP + layout.tile)
    return {
        "home_panel": (MARGIN, home_tile[0] - TILE_GAP),
        "home_tile": home_tile,
        "center": (center_left, center_right),
        "away_tile": away_tile,
        "away_panel": (away_tile[1] + TILE_GAP, WIDTH - MARGIN),
    }


# ------------------------------------------------------------------------- labels

def _timezone_label(day: date, tz: tzinfo) -> str:
    if tz == MOSCOW_TZ:
        return "ВРЕМЯ МСК"
    start = datetime.combine(day, time.min, tzinfo=tz).strftime("%z")
    end = datetime.combine(day, time.max, tzinfo=tz).strftime("%z")
    if start != end:
        return str(tz)
    return f"UTC{start[:3]}:{start[3:5]}" if start and start != "+0000" else "UTC"


def _match_badge(match: Match, tz: tzinfo) -> tuple[str, str]:
    """The big label in the middle of a row and the small note under it."""
    if match.is_cancelled:
        return unplayed_label(match).upper(), ""
    if match.is_final:
        score = f"{_score(match.home)}:{_score(match.away)}"
        if match.on_penalties and match.home.shootout is not None and match.away.shootout is not None:
            return score, f"ПЕН. {match.home.shootout}:{match.away.shootout}"
        return score, "ДОП. ВРЕМЯ" if match.after_extra_time else ""
    if match.is_live:
        clock = "ПЕРЕРЫВ" if match.status_name == "STATUS_HALFTIME" else match.clock or "ИДЁТ"
        return f"{_score(match.home)}:{_score(match.away)}", clock
    if match.state == "post":
        return "ЖДЁМ ИТОГ", ""
    return match.kickoff.astimezone(tz).strftime("%H:%M"), ""


def _subtitle(day: date, matches: Sequence[Match]) -> str:
    finished = all(m.is_final or m.is_cancelled for m in matches)
    parts = ["ИТОГИ ДНЯ"] if finished else []
    parts += [weekday(day).upper(), format_day(day).upper()]
    stage = stage_label(matches)
    if stage:
        parts.append(stage.upper())
    return "  •  ".join(parts)


# ------------------------------------------------------------------------- shapes

def _rounded(size: tuple[int, int], radius: int, fill: tuple[int, int, int],
             outline: tuple[int, int, int] | None = None, width: int = 2,
             top: tuple[int, int, int] | None = None, opacity: float = 1.0) -> Image.Image:
    """An antialiased rounded box; ``top`` lightens its upper part a little."""
    big = (size[0] * SS, size[1] * SS)
    mask = Image.new("L", big)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, big[0] - 1, big[1] - 1), radius * SS, fill=255)
    box = Image.new("RGBA", big, fill + (255,))
    if top is not None:
        box.alpha_composite(_vertical_fade(big, 0, big[1], top, reverse=True, max_alpha=170))
    if outline is not None:
        ImageDraw.Draw(box).rounded_rectangle(
            (0, 0, big[0] - 1, big[1] - 1), radius * SS, outline=outline + (255,),
            width=width * SS)
    box.putalpha(mask if opacity >= 1 else mask.point(lambda a: int(a * opacity)))
    return box.resize(size, Image.Resampling.LANCZOS)


@lru_cache(maxsize=32)
def _row_parts(layout: Layout, theme: Theme) -> dict[str, Image.Image]:
    cols = _columns(layout)
    panel_width = cols["home_panel"][1] - cols["home_panel"][0]
    panel = _rounded((panel_width, layout.row), 14, theme.panel, theme.line,
                     top=theme.panel_top, opacity=0.9)
    # a thin stripe in the competition's colour on the outer edge of each team panel
    stripe = Image.new("RGBA", (5, layout.row - 28), theme.accent + (255,))
    home = panel.copy()
    home.alpha_composite(stripe, (0, 14))
    tile = _rounded((layout.tile, layout.tile), 18, theme.tile, theme.tile_line,
                    top=theme.panel_top, opacity=0.94)
    center_size = (CENTER_WIDTH, layout.tile)
    return {
        "home": home,
        "away": ImageOps.mirror(home),
        "tile": tile,
        "time": _rounded(center_size, 18, theme.panel, theme.line, top=theme.panel_top,
                         opacity=0.94),
        "live": _rounded(center_size, 18, theme.live, theme.score, width=3),
        "final": _rounded(center_size, 18, theme.score, _mix(theme.score, WHITE, 0.45),
                          top=_mix(theme.score, WHITE, 0.25)),
    }


def _custom_background(key: str, size: tuple[int, int]) -> Image.Image | None:
    """A picture supplied for the competition (bot/assets/day-backgrounds/<key>.jpg|png)."""
    for suffix in (".jpg", ".jpeg", ".png", ".webp"):
        path = BACKGROUNDS / f"{key}{suffix}"
        if path.is_file():
            picture = _open(path.read_bytes())
            if picture is not None:
                return ImageOps.fit(picture, size, Image.Resampling.LANCZOS, centering=(0.5, 0))
    return None


def _stars(canvas: Image.Image, color: RGB) -> None:
    """Scattered points of light (the Champions League's starry night)."""
    rng = random.Random(7)
    layer = Image.new("RGBA", canvas.size)
    draw = ImageDraw.Draw(layer)
    for _ in range(140):
        x, y = rng.randrange(canvas.width), rng.randrange(min(canvas.height, 900))
        radius = rng.choice((1, 1, 1, 2, 2, 3))
        alpha = rng.randrange(40, 150) if radius < 3 else 70
        draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=color + (alpha,))
    canvas.alpha_composite(layer.filter(ImageFilter.GaussianBlur(0.6)))


def _pitch(canvas: Image.Image, color: RGB) -> None:
    pitch = Image.new("RGBA", (452, 274))
    draw = ImageDraw.Draw(pitch)
    marking = color + (40,)
    draw.rectangle((6, 6, 445, 267), outline=marking, width=3)
    draw.line((226, 6, 226, 267), fill=marking, width=3)
    draw.ellipse((179, 90, 273, 184), outline=marking, width=3)
    for left, right in ((6, 79), (372, 445)):
        draw.rectangle((left, 64, right, 209), outline=marking, width=3)
    canvas.alpha_composite(pitch.rotate(22, Image.Resampling.BICUBIC, expand=True), (700, -150))


def _watermark(canvas: Image.Image, logo: Image.Image | None) -> None:
    """The tournament's logo, huge and barely visible, behind the top-right corner."""
    if logo is None:
        return
    mark = _contain(logo, (500, 500))
    alpha = mark.getchannel("A").point(lambda a: int(a * 0.06))
    white = Image.new("RGBA", mark.size, WHITE + (0,))
    white.putalpha(alpha)
    canvas.alpha_composite(white, (WIDTH - mark.width + 110, -90))


def _background(height: int, theme: Theme, key: str, logo: Image.Image | None) -> Image.Image:
    size = (WIDTH, height)
    canvas = Image.new("RGBA", size, theme.base + (255,))
    custom = _custom_background(key, size)
    if custom is not None:
        canvas.alpha_composite(custom)
        shade = Image.new("RGBA", size, theme.base + (110,))  # keeps the rows readable
        canvas.alpha_composite(shade)
        return canvas

    glow = Image.new("RGBA", size)
    draw = ImageDraw.Draw(glow)
    draw.ellipse((540, -280, 1520, 320), fill=theme.glow + (165,))
    draw.ellipse((-440, height - 260, 540, height + 320), fill=theme.glow2 + (80,))
    draw.ellipse((-200, 380, 400, 980), fill=theme.glow + (26,))
    canvas.alpha_composite(glow.filter(ImageFilter.GaussianBlur(100)))
    if theme.pattern == "stars":
        _stars(canvas, _mix(theme.accent, WHITE, 0.6))
    else:
        _pitch(canvas, _mix(theme.accent, WHITE, 0.55))
    _watermark(canvas, logo)

    slashes = Image.new("RGBA", size)
    draw = ImageDraw.Draw(slashes)
    draw.polygon([(1100, 0), (1152, 0), (980, 270), (928, 270)], fill=theme.glow + (60,))
    draw.polygon([(1166, 0), (1178, 0), (1006, 270), (994, 270)], fill=theme.accent + (70,))
    canvas.alpha_composite(slashes)
    return canvas


def _glow_text(canvas: Image.Image, xy: tuple[int, int], text: str, font,
               fill: tuple[int, int, int], glow: tuple[int, int, int, int]) -> None:
    """Text with a soft halo, like a scoreboard."""
    layer = Image.new("RGBA", canvas.size)
    ImageDraw.Draw(layer).text(xy, text, font=font, fill=glow, anchor="mm")
    canvas.alpha_composite(layer.filter(ImageFilter.GaussianBlur(9)))
    ImageDraw.Draw(canvas).text(xy, text, font=font, fill=fill, anchor="mm")


# -------------------------------------------------------------------------- parts

def _draw_header(canvas: Image.Image, theme: Theme, brand: str, brand_logo: Image.Image | None,
                 title: str, league_logo: Image.Image | None, subtitle: str,
                 zone_label: str) -> None:
    draw = ImageDraw.Draw(canvas)
    draw.polygon([(MARGIN, 70), (MARGIN + 15, 43), (MARGIN + 24, 43), (MARGIN + 9, 70)],
                 fill=FUTERA_RED)
    if brand_logo is None:
        draw.text((MARGIN + 35, 57), brand, fill=FUTERA_WHITE, anchor="lm",
                  font=_fit_label(brand, brand_font, 40, 420))
    else:
        canvas.alpha_composite(brand_logo, (MARGIN + 35, 57 - brand_logo.height // 2))

    right = WIDTH - MARGIN
    title_width = right - MARGIN
    if league_logo is not None:
        tile = _rounded((LOGO_TILE, LOGO_TILE), 24, theme.tile, theme.tile_line,
                        top=theme.panel_top)
        canvas.alpha_composite(tile, (right - LOGO_TILE, 96))
        _paste_center(canvas, league_logo, (right - LOGO_TILE // 2, 96 + LOGO_TILE // 2))
        title_width -= LOGO_TILE + 28
    font = _fit_label(title, brand_font, 92, title_width)
    draw.text((MARGIN - 4, 170), title, font=font, fill=FUTERA_WHITE, anchor="lm")

    draw.text((MARGIN, 248), subtitle, font=_fit_label(subtitle, score_font, 26, title_width),
              fill=theme.accent, anchor="lm")
    if zone_label:
        draw.text((right, 248), zone_label, font=condensed(24, 650), fill=theme.muted,
                  anchor="rm")
    draw.line((MARGIN, 278, right, 278), fill=theme.line, width=2)
    draw.line((MARGIN, 278, MARGIN + 150, 278), fill=theme.accent, width=4)


def _draw_match(canvas: Image.Image, match: Match, top: int, layout: Layout, theme: Theme,
                crests: Mapping[str, Image.Image], tz: tzinfo) -> None:
    parts, cols = _row_parts(layout, theme), _columns(layout)
    draw = ImageDraw.Draw(canvas)
    middle = top + layout.row // 2
    tile_top = middle - layout.tile // 2
    canvas.alpha_composite(parts["home"], (cols["home_panel"][0], top))
    canvas.alpha_composite(parts["away"], (cols["away_panel"][0], top))

    for team, side in ((match.home, "home"), (match.away, "away")):
        left, right = cols[f"{side}_tile"]
        canvas.alpha_composite(parts["tile"], (left, tile_top))
        crest = crests.get(team.logo or "")
        if crest is not None:
            _paste_center(canvas, crest, ((left + right) // 2, middle))
        name = team_name(team.name).upper()
        panel_left, panel_right = cols[f"{side}_panel"]
        room = panel_right - panel_left - 44
        font = _fit_label(name, _team_font, layout.name, room)
        if side == "home":
            draw.text((panel_right - 22, middle), name, font=font, fill=FUTERA_WHITE, anchor="rm")
        else:
            draw.text((panel_left + 22, middle), name, font=font, fill=FUTERA_WHITE, anchor="lm")

    live = match.is_live and not match.is_cancelled
    box = "final" if match.is_final else "live" if live else "time"
    canvas.alpha_composite(parts[box], (cols["center"][0], tile_top))
    label, note = _match_badge(match, tz)
    center = WIDTH // 2
    label_y = middle - 12 if note else middle
    font = _fit_label(label, score_font, layout.time, CENTER_WIDTH - 26)
    if box == "time" and ":" in label:
        _glow_text(canvas, (center, label_y), label, font, FUTERA_WHITE, (255, 255, 255, 90))
    else:
        draw.text((center, label_y), label, font=font, fill=FUTERA_WHITE, anchor="mm")
    if note:
        small = _fit_label(note, _team_font, 20, CENTER_WIDTH - 30)
        ink = theme.accent if live else FUTERA_WHITE
        if live:
            dot = center - int(small.getlength(note)) // 2 - 7
            draw.ellipse((dot - 4, middle + 20, dot + 3, middle + 27), fill=ink)
            center += 5
        draw.text((center, middle + 24), note, font=small, fill=ink, anchor="mm")


def _team_font(size: int):
    return condensed(size, 700)


# ------------------------------------------------------------------------- render

def render_league_card(day: date, title: str, matches: Sequence[Match], tz: tzinfo,
                       crest_bytes: Mapping[str, bytes | None], *, brand: str,
                       brand_logo: bytes | None, league_logo: bytes | None,
                       key: str = "") -> bytes:
    """One competition's matches of the day, in kickoff order, as a JPEG.

    ``key`` (the competition's key, «ucl», «epl»…) picks its colours and its own background
    picture from bot/assets/day-backgrounds/ when one is supplied."""
    theme = THEMES.get(key, FUTERA_THEME)
    ordered = sorted(matches, key=lambda match: (match.kickoff, match.id))
    layout = _layout(len(ordered))
    crests = {url: _contain(image, (layout.crest, layout.crest))
              for url, data in crest_bytes.items() if (image := _open(data)) is not None}
    logo = _open(brand_logo)
    if logo is not None:
        logo = _contain(logo, (240, 50))
    league_full = _open(league_logo)
    league = _contain(league_full, (88, 88)) if league_full is not None else None

    last_row = HEADER + max(1, len(ordered)) * layout.step - layout.gap
    height = last_row + FOOTER
    canvas = _background(height, theme, key, league_full)
    finished = all(m.is_final or m.is_cancelled for m in ordered)
    _draw_header(canvas, theme, (brand.strip() or "FUTERA").upper(), logo, title.upper(), league,
                 _subtitle(day, ordered), "" if finished else _timezone_label(day, tz))
    for index, match in enumerate(ordered):
        _draw_match(canvas, match, HEADER + index * layout.step, layout, theme, crests, tz)

    draw = ImageDraw.Draw(canvas)
    line = last_row + 26
    draw.line((MARGIN, line, WIDTH - MARGIN, line), fill=theme.line, width=2)
    draw.text((MARGIN, line + 28), "ДАННЫЕ ESPN", font=condensed(21, 600), fill=theme.muted,
              anchor="lm")
    draw.rectangle((0, height - 7, WIDTH, height), fill=FUTERA_RED)
    result = io.BytesIO()
    canvas.convert("RGB").save(result, "JPEG", quality=92, optimize=True)
    return result.getvalue()
